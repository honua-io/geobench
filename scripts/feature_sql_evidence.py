"""SQL-source evidence for the pinned feature-query profiles."""
import re
from collections import Counter

from feature_contract import (
    CACHE_ASSISTED_PROFILES,
    honua_planner_settings,
    requires_exact_count,
)
from honua_page_sql import (
    HONUA_TOTAL_TAG,
    NONPOINT_SOURCES,
    ORDERED_POLICIES,
    ORDERED_TAGS,
    SERIAL_ORDERED_COUNT_TAG,
    SERIAL_ORDERED_PAGE_TAG,
    TINY_POINT_SETTINGS,
    TINY_POINT_TAG,
    honua_gsr_point,
    ordered_viewport_kind,
    validate_first_page,
    validate_tiny_point_page,
)
from honua_table_totals import (
    REMEMBERED_TOTAL_RESOLUTION,
    REUSE_NOT_ALLOWED,
    STORE_REMEMBERED_TOTAL,
    count_planning_kind,
    fold_aggregate_skipping_count,
    fold_remembered_total,
    may_use_kept_total,
    mentions_remembered_total,
    projection_relations,
    reads_unfiltered_page,
    skips_aggregate,
    whole_table_count,
)
from postgres_statement_log import (
    GEOMETRY_ENCODERS,
    HEADER,
    TOKEN,
    executed_records,
    executed_records_with_binds,
    query_functions,
    query_tokens,
    raise_log,
    relations,
)

# The automatic first-page plan always turns off both JIT and parallel
# workers, independently of the settings for standalone count statements.
FIRST_PAGE_SETTINGS = {'jit', 'max_parallel_workers_per_gather'}
PLANNER_CALL = (r"(?:pg_catalog\.)?set_config\(\s*'(jit|max_parallel_workers_per_gather)'"
                r"\s*,\s*'(off|0)'\s*,\s*true\s*\)")
PLANNER_SETTING = re.compile(rf"SELECT\s+{PLANNER_CALL}(?:\s*,\s*{PLANNER_CALL})*\s*;?", re.IGNORECASE)
UNRECOGNIZED_PLANNER_SETTING = re.compile(
    r"SELECT\s+(?:\w+\.)?set_config\(\s*'(?:jit|max_parallel_workers_per_gather)'|"
    r"SET\s+(?:(?:LOCAL|SESSION)\s+)?(?:jit|max_parallel_workers_per_gather)\b", re.IGNORECASE)


class PlannerScopes:
    """Pair each transaction-local planner setting with the source read that follows it on its backend."""

    def __init__(self, profile, *, wms, nonpoint, gsr):
        self.wms, self.nonpoint, self.gsr = wms, nonpoint, gsr
        # Only points require both automatic scopes. Ordered line and polygon
        # counts and pages can independently request serial planning under load.
        self.automatic = profile == 'automatic-bounded' and not nonpoint
        settings = honua_planner_settings(profile)
        self.serial_counts = 'max_parallel_workers_per_gather' in settings['count']
        self.serial_pages = 'max_parallel_workers_per_gather' in settings['feature']
        self.expected_settings = (honua_planner_settings('baseline') if nonpoint and profile == 'automatic-bounded'
                                  else settings)
        self.expected = {kind for kind, names in self.expected_settings.items() if names}
        # A GSR page never requests returnCountOnly. Automatic planning still
        # requires serial spatial reads, with each scope local to its backend.
        if self.automatic and gsr:
            self.expected.discard('count')
        self.pending = {}
        self.pending_ordered = {}
        self.pending_tiny = set()
        self.observed = Counter()
        self.ordered = Counter()

    def read(self, backend, statement):
        if not (self.reads_tiny_point(backend, statement) or self.reads_ordered_viewport(backend, statement) or
                self.sets_plan_cache(backend, statement) or self.sets_planner(backend, statement) or
                self.reads_first_page(backend, statement)):
            self.read_source(backend, statement)

    def reads_tiny_point(self, backend, statement):
        if statement.startswith(TINY_POINT_TAG) or backend in self.pending_tiny:
            if backend not in self.pending_tiny:
                raise ValueError('Missing paired Honua tiny point setting')
            self.pending_tiny.remove(backend)
            validate_tiny_point_page(statement, wms=self.wms)
            self.observed['feature'] += 1
            return True
        if statement.removesuffix(';') == TINY_POINT_SETTINGS:
            if not self.automatic or backend in self.pending or backend in self.pending_ordered:
                raise ValueError('Unexpected or unpaired Honua tiny point setting')
            self.pending_tiny.add(backend)
            return True
        return False

    def reads_ordered_viewport(self, backend, statement):
        if not statement.startswith(ORDERED_TAGS) and backend not in self.pending_ordered:
            return False
        allowed = self.pending_ordered.pop(backend, ())
        tag = next((marker for marker in allowed if statement.startswith(marker)), None)
        if not tag:
            raise ValueError('Missing paired custom plan setting or ordered viewport query')
        if ((tag == SERIAL_ORDERED_COUNT_TAG and not self.serial_counts) or
                (tag == SERIAL_ORDERED_PAGE_TAG and not self.serial_pages)):
            raise ValueError('Unexpected serial Honua ordered viewport plan')
        kind = ordered_viewport_kind(statement, tag, gsr=self.gsr)
        if tag in (SERIAL_ORDERED_COUNT_TAG, SERIAL_ORDERED_PAGE_TAG) and kind in self.expected:
            self.observed[kind] += 1
        else:
            self.ordered[kind] += 1
        return True

    def sets_plan_cache(self, backend, statement):
        if 'plan_cache_mode' not in statement.lower():
            return False
        tags = ORDERED_POLICIES.get(' '.join(statement.split()).removesuffix(';'))
        if tags:
            if not self.nonpoint or backend in self.pending:
                raise ValueError('Unexpected or unpaired Honua custom plan setting')
            self.pending_ordered[backend] = tags
            return True
        # Reads of current_setting and settings quoted in log messages
        # are not evidence of a plan change.
        tokens = query_tokens(statement)
        if ('set_config' in query_functions(tokens) or ('word', 'set') in tokens or ('word', 'reset') in tokens):
            raise ValueError('Unrecognized or non-local Honua plan cache setting')
        return False

    def sets_planner(self, backend, statement):
        if PLANNER_SETTING.fullmatch(statement):
            pairs = [(name.lower(), value.lower()) for name, value in re.findall(PLANNER_CALL, statement, re.IGNORECASE)]
            settings = {name for name, _ in pairs}
            valid = all(pair in {('jit', 'off'), ('max_parallel_workers_per_gather', '0')} for pair in pairs)
            if (not valid or len(settings) != len(pairs) or backend in self.pending or
                    (settings not in self.expected_settings.values() and
                     not (self.automatic and (settings == FIRST_PAGE_SETTINGS or (self.wms and settings == {'jit'}))))):
                raise ValueError('Unexpected or unpaired Honua planner setting')
            self.pending[backend] = settings
            return True
        if UNRECOGNIZED_PLANNER_SETTING.match(statement):
            raise ValueError('Unrecognized or non-local Honua planner setting')
        return False

    def reads_first_page(self, backend, statement):
        if not self.automatic or not statement.startswith(HONUA_TOTAL_TAG):
            return False
        if self.pending.pop(backend, None) != FIRST_PAGE_SETTINGS:
            raise ValueError('Missing paired serial and JIT-off settings for Honua first-page total')
        validate_first_page(statement, wms=self.wms)
        self.observed.update(('count', 'feature'))
        return True

    def read_source(self, backend, statement):
        if backend not in self.pending and not (self.automatic and self.gsr):
            return
        tokens = query_tokens(statement)
        functions = query_functions(tokens)
        spatial = 'st_makeenvelope' in functions
        if backend not in self.pending:
            # A missing SELECT ALL marker cannot excuse an unscoped GSR
            # viewport. Unrelated SELECT ALL and nonspatial pages need no setting.
            if (spatial and ('public', 'bench_points') in relations(tokens) and
                    (functions & GEOMETRY_ENCODERS or honua_gsr_point(statement, tokens))):
                raise ValueError('Missing paired Honua planner setting for GSR viewport')
            return
        settings = self.pending.pop(backend)
        kind = 'count' if 'count' in functions else 'feature'
        scoped = tokens[:2] == [('word', 'select'), ('word', 'all')]
        source = relations(tokens) == {('public', 'bench_points')}
        projection = (kind == 'count' or bool(functions & {'st_asbinary', 'st_asewkb'}) or
                      (self.gsr and honua_gsr_point(statement, tokens)))
        identity = True
        if kind == 'count' and 'max_parallel_workers_per_gather' in settings:
            tag = 'serial-jit-off-source-count' if 'jit' in settings else 'serial-source-count'
            # Fixed server-generated policy identities separate prepared counts.
            # The marker alone never proves a setting, source relation or predicate.
            identity = statement.startswith(f'SELECT ALL /* honua:{tag} */ COUNT(*)')
        # Projected WMS points run with transaction-local JIT off. Keep
        # the same backend, source, spatial and projection checks.
        projected = self.automatic and self.wms and statement.startswith('SELECT ALL /* honua:projected-point-viewport */')
        required = {'jit'} if projected and kind == 'feature' else self.expected_settings[kind]
        if not (scoped and source and spatial and projection and identity and settings == required):
            raise ValueError(f'Planner {kind} setting did not precede its scoped spatial source query')
        self.observed[kind] += 1

    def scoped_queries(self):
        if self.pending or self.pending_ordered or self.pending_tiny or set(self.observed) != self.expected:
            raise ValueError('Missing executed Honua planner-profile evidence')
        # Optional scopes count toward the summary, but cannot replace
        # settings required by the selected profile.
        return self.observed + self.ordered


def validate_honua_planner_profile(trace, profile, *, wms=False, nonpoint=False, gsr=False):
    """Require executed, transaction-local tuning followed by the matching source read.

    This recognizes the pinned Honua batch shapes, not arbitrary PostgreSQL SQL.
    Backend IDs keep concurrent health checks from breaking batch attribution.
    """
    scopes = PlannerScopes(CACHE_ASSISTED_PROFILES.get(profile, profile), wms=wms, nonpoint=nonpoint, gsr=gsr)
    for backend, statement in executed_records(trace):
        scopes.read(backend, statement)
    scoped = scopes.scoped_queries()
    return {'profile': profile, 'scoped_count_queries': scoped['count'],
            'scoped_feature_queries': scoped['feature']}


# Honua's change-feed reader polls its own change journal in the background. These reads
# never touch the benchmark source and are not feature projections of a request.
HONUA_CHANGE_FEED = ('honua', 'feature_changes')


PLAN = re.compile(r'LOG:\s+duration: [0-9.]+ ms\s+plan:')
SOURCE_SCAN = re.compile(r'(?m)\bon (?:"?public"?\.)?"?(?:bench_points|bench_parcels|bench_roads|bench_admin_boundaries)"?(?:\s|$)')
GATHER = re.compile(r'(?m)^\s*(?:->\s+)?Gather(?: Merge)?\s')


def explained_plans(trace):
    """Read auto_explain plan records (the plan text that follows each plan header)."""
    current = None
    for line in trace.splitlines():
        if HEADER.match(line):
            if current is not None:
                yield '\n'.join(current)
            current = [] if PLAN.search(line) else None
        elif current is not None and line.startswith('\t'):
            current.append(line[1:])
    if current is not None:
        yield '\n'.join(current)


def source_plan_shapes(trace):
    """Count logged plans that scan the source table and how many use parallel workers."""
    plans = [plan for plan in explained_plans(trace) if SOURCE_SCAN.search(plan)]
    return len(plans), sum(1 for plan in plans if GATHER.search(plan))


QUALIFIED_CALL = re.compile(r'("(?:[^"]|"")+"|\w+)\s*\.\s*(?:"(?:[^"]|"")+"|\w+)\s*\(')


def calls_foreign_function(statement):
    """Every pinned Honua source read calls only unqualified or pg_catalog functions."""
    # Tokens omit operators, so `a.b / (c)` would look like a call. Check the text without strings and comments.
    code = TOKEN.sub(lambda match: match[0] if match.lastgroup in {'quoted', 'word', 'punct'} else
                     ' ' if match[0].startswith(('--', '/*')) else "''", statement)
    return any(match[1].strip('"').lower() != 'pg_catalog' for match in QUALIFIED_CALL.finditer(code))


# The harness writes these lines with RAISE LOG while it traces statements.
SOURCE_OID = re.compile(r'LOG:\s+geobench source table (?P<table>\w+) has OID (?P<oid>\d+)$', re.MULTILINE)
STORED_TOTAL = re.compile(r"Parameters: \$1 = '(?P<oid>\d+)', \$2 = '(?P<pid>\d+) (?P<snapshot>\d+:\d+:[\d,]*) \d+'", re.IGNORECASE)


def record_source_oids(tables):
    return [raise_log(f"'geobench source table {name} has OID ' || '{schema}.{name}'::regclass::oid") for schema, name in tables]


def source_trace_options(manifest):
    """Use the same protocol and source checks during capture and report replay."""
    corpus = manifest.get('corpus') or {}
    default_table = corpus.get('table', 'bench_points')
    tables = {('public', name) for name in corpus.get('tables', {})}
    # A diagnostic subset keeps metadata for layers outside the selected requests.
    requested = {('public', request.get('table', default_table)) for request in corpus.get('requests', ())}
    # Preflight sends each request, and one more unfiltered page in reverse order.
    unfiltered = Counter(('public', request.get('table', default_table))
                         for request in (*corpus.get('requests', ()), {'id': 'ordering-desc'})
                         if not request.keys() & {'bbox', 'filter', 'spatial_predicate', 'boundary_id'})
    return {'allowed_tables': tables or {('public', default_table)},
            'required_tables': requested,
            'require_counts': requires_exact_count(manifest),
            'unfiltered_totals': unfiltered if requires_exact_count(manifest) and corpus.get('requests') else {},
            'wms': manifest.get('protocol') == 'wms', 'gsr': manifest.get('protocol') == 'gsr'}


class SourceReads:
    """What one server read from the source tables. honua_profile is None for the other server."""

    def __init__(self, trace, honua_profile, sources, *, wms, gsr):
        self.honua_profile, self.sources, self.wms, self.gsr = honua_profile, sources, wms, gsr
        self.assisted = honua_profile in CACHE_ASSISTED_PROFILES
        self.source_names = {table[-1] for table in sources}
        self.source_oids = {match['oid']: ('public', match['table']) for match in SOURCE_OID.finditer(trace)}
        self.counts = Counter()
        self.count_planning = Counter()
        self.native_points = False
        self.observed = set()
        self.projected_alone = set()
        self.whole_counts = Counter()
        self.unfiltered_pages = Counter()
        self.counted_since_stored = {}
        self.stored = set()
        for execution in executed_records_with_binds(trace):
            self.read(*execution)

    def read(self, backend, statement, detail):
        tokens = query_tokens(statement)
        if self.honua_profile is not None and not self.assisted and may_use_kept_total(statement):
            raise ValueError(REUSE_NOT_ALLOWED)
        planning = count_planning_kind(statement, tokens, self.sources, self.honua_profile) if tokens else None
        if planning:
            self.count_planning[planning] += 1
            return
        if not tokens or tokens[0] != ('word', 'select'):
            if self.assisted and may_use_kept_total(statement):
                raise ValueError('Unexpected Honua remembered table total')
            return
        if self.honua_profile is not None and ' '.join(statement.split()) == STORE_REMEMBERED_TOTAL:
            self.record_stored_total(backend, detail)
            return
        statement, tokens, count_forms = self.with_plain_count(statement, tokens)
        self.reject_unpinned_functions(statement, tokens)
        tables = self.source_tables(statement, tokens)
        if HONUA_CHANGE_FEED in tables and not (tables & self.sources):
            self.counts['change_feed_reads'] += 1
            return
        if any(table[-1] == 'features' or (table[-1] in self.source_names and table not in self.sources) for table in tables):
            raise ValueError(f'Unexpected feature storage in SQL trace: {sorted(tables)}')
        self.record_features(statement, tokens, tables)
        self.record_counts(backend, statement, tokens, tables, count_forms)

    def record_stored_total(self, backend, detail):
        """Record a session command over the catalog. It reads no feature storage.

        The server sends it only after a statement on the same session counted.
        """
        bound = STORED_TOTAL.fullmatch(detail)
        table = self.source_oids.get(bound['oid']) if bound else None
        if table is None or bound['pid'] != backend:
            raise ValueError('Stored table total without a known table and database session')
        if table not in self.counted_since_stored.get(backend, ()):
            raise ValueError('Stored table total without an earlier count of its table on its database session')
        # A lookup in the same snapshot would have returned the first total, so nothing shows a second scan.
        if (backend, table, bound['snapshot']) in self.stored:
            raise ValueError('Stored table total twice in one database snapshot')
        self.stored.add((backend, table, bound['snapshot']))
        self.counted_since_stored[backend].remove(table)
        self.counts['remembered_total_stores'] += 1

    def with_plain_count(self, statement, tokens):
        """Fold a pinned remembered or aggregate-skipping total into the plain count it replaces."""
        remembered = mentions_remembered_total(statement, tokens, self.source_names)
        if remembered and self.honua_profile is None:
            raise ValueError('Unexpected Honua remembered table total')
        skipping = skips_aggregate(statement, tokens, self.source_names, self.honua_profile)
        if skipping:
            if self.honua_profile is None:
                raise ValueError('Unexpected Honua aggregate-skipping count')
            # This also folds a remembered total around the scan.
            statement = fold_aggregate_skipping_count(statement, self.sources)
            tokens = query_tokens(statement)
        elif remembered:
            statement = fold_remembered_total(statement, self.sources)
            tokens = query_tokens(statement)
        if self.assisted and may_use_kept_total(statement):
            raise ValueError('Unexpected Honua remembered table total')
        return statement, tokens, (remembered, skipping)

    def reject_unpinned_functions(self, statement, tokens):
        if self.honua_profile is None or not any(value in self.source_names for _, value in tokens):
            return
        if 'current_setting' in query_functions(tokens):
            raise ValueError('Unexpected session setting in a Honua source read')
        if calls_foreign_function(statement):
            raise ValueError('Unexpected function in a Honua source read')

    def source_tables(self, statement, tokens):
        profile = CACHE_ASSISTED_PROFILES.get(self.honua_profile, self.honua_profile)
        if profile == 'automatic-bounded' and statement.startswith(HONUA_TOTAL_TAG):
            validate_first_page(statement, wms=self.wms)
            tables = {('public', 'bench_points')}
        else:
            tables = projection_relations(statement, tokens, self.honua_profile)
        if self.honua_profile is not None and statement.startswith(ORDERED_TAGS) and not tables <= self.sources:
            raise ValueError('Ordered viewport source outside the selected corpus')
        return tables

    def record_features(self, statement, tokens, tables):
        native_point = self.gsr and self.honua_profile is not None and honua_gsr_point(statement, tokens)
        self.native_points |= native_point
        if not (native_point or query_functions(tokens) & GEOMETRY_ENCODERS):
            return
        if not tables or not tables <= self.sources:
            raise ValueError(f'Feature projection did not read only allowed source tables: {sorted(tables)}')
        self.counts['feature_queries'] += 1
        self.observed.update(tables)
        # A nested count can mention another layer without projecting its geometry.
        if len(tables) == 1:
            self.projected_alone.update(tables)

    def record_counts(self, backend, statement, tokens, tables, count_forms):
        remembered, skipping = count_forms
        if self.honua_profile is not None:
            whole = whole_table_count(statement, self.sources)
            if whole:
                self.whole_counts[whole] += 1
                self.counted_since_stored.setdefault(backend, set()).add(whole)
            if reads_unfiltered_page(statement, tokens):
                self.unfiltered_pages[('public', 'bench_points')] += 1
        if remembered:
            self.counts['count_capable'] += 1
            self.counts['count_capable_skipping'] += skipping
        elif skipping:
            self.counts['skipping_counts'] += 1
        elif 'count' in query_functions(tokens) and tables and tables <= self.sources:
            self.counts['source_counts'] += 1
            if any(value == 'gt_limited_' for _, value in tokens):
                self.counts['bounded_count_probes'] += 1

    def require_complete(self, required_tables, require_counts, unfiltered_totals):
        found = self.counts
        if not require_counts and not found['feature_queries']:
            raise ValueError('SQL trace requires executed source feature projections')
        scanned = found['source_counts'] or found['skipping_counts'] or found['remembered_total_stores']
        if not found['feature_queries'] or (require_counts and not (scanned or found['count_capable'])):
            raise ValueError('SQL trace requires executed source feature projections and source counts')
        if require_counts and not scanned:
            # Every total could have come from the session. Nothing shows a scan.
            raise ValueError('SQL trace requires a plain source count or a stored total')
        if require_counts and self.honua_profile is not None:
            for table, pages in (Counter(unfiltered_totals or {}) | self.unfiltered_pages).items():
                if self.whole_counts[table] < pages:
                    raise ValueError(f'SQL trace has fewer whole-table counts than unfiltered total requests for {".".join(table)}')
        if missing := set(required_tables) - self.projected_alone:
            raise ValueError(f'Missing executed feature projections for requested sources: {sorted(missing)}')

    def summary(self):
        found = self.counts
        result = {'feature_queries': found['feature_queries'], 'source_count_queries': found['source_counts'],
                  'feature_relations': sorted('.'.join(table) for table in self.observed),
                  'scope': 'Executed geometry-encoding SELECT statements in the pinned source-backed profiles'}
        if self.native_points:
            result['scope'] = 'Executed source feature SELECT statements including native PostgreSQL point projections'
        if found['bounded_count_probes']:
            result['bounded_count_probes'] = found['bounded_count_probes']
        if found['count_capable'] or found['remembered_total_stores']:
            result['count_capable_queries'] = found['count_capable']
            result['remembered_total_stores'] = found['remembered_total_stores']
            result['remembered_total_resolution'] = REMEMBERED_TOTAL_RESOLUTION
        if found['skipping_counts'] or found['count_capable_skipping']:
            result['aggregate_skipping_count_queries'] = found['skipping_counts']
            result['count_capable_aggregate_skipping_queries'] = found['count_capable_skipping']
        if self.count_planning:
            result['count_plan_probes'] = self.count_planning['plan']
            result['count_index_lookups'] = self.count_planning['index']
        if found['change_feed_reads']:
            result['background_change_feed_reads'] = found['change_feed_reads']
        return result


def validate_source_trace(trace, honua_profile=None, allowed_tables=None, require_counts=True, *,
                          required_tables=(), unfiltered_totals=None, wms=False, gsr=False):
    """Check every executed source read of one server. honua_profile is None for the other server.

    Only the cache-assisted profiles may use a total remembered on the session.
    Honua must count a whole table at least once for each request in
    unfiltered_totals and for each unfiltered page in the log.
    """
    sources = set(allowed_tables) if allowed_tables else {('public', 'bench_points')}
    reads = SourceReads(trace, honua_profile, sources, wms=wms, gsr=gsr)
    reads.require_complete(required_tables, require_counts, unfiltered_totals)
    result = reads.summary()
    plans, parallel = source_plan_shapes(trace)
    if plans:
        # Diagnostic only: a parallel plan for a bounded page is a startup cost to explain.
        result['source_plans'] = plans
        result['parallel_source_plans'] = parallel
    if honua_profile is not None:
        result['planner_profile'] = validate_honua_planner_profile(
            trace, honua_profile, wms=wms, nonpoint=sources <= NONPOINT_SOURCES, gsr=gsr)
    return result
