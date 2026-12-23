"""SQL-source evidence for the pinned feature-query profiles."""
import hashlib
import re
from collections import Counter

from feature_contract import (
    CACHE_ASSISTED_PROFILES,
    honua_planner_settings,
    requires_exact_count,
)

HEADER = re.compile(r'^\d{4}-\d\d-\d\d .*?\[(?P<pid>\d+)\] ')
DETAIL = re.compile(r'DETAIL:\s+(.*)$')
EXECUTION = re.compile(r'LOG:\s+.*?(?:execute [^:]+|statement):\s*(.*)$')
TOKEN = re.compile(
    r"(?P<comment>--[^\n]*|/\*.*?\*/)"
    r"|(?P<string>'(?:''|\\.|[^'\\])*')"
    r"|(?P<dollar>(?P<tag>\$[A-Za-z_][A-Za-z_0-9]*\$|\$\$).*?(?P=tag))"
    r'|(?P<quoted>"(?:""|[^"])*")'
    r'|(?P<word>[A-Za-z_][A-Za-z_0-9$]*)'
    r'|(?P<punct>[.(),;])', re.DOTALL)


def one_line(sql):
    return ' '.join(sql.split())


def executed_records_with_binds(trace):
    """Read PostgreSQL duration-log executions with their DETAIL text, excluding parse and bind messages."""
    current = []
    detail = []
    backend = None
    target = current
    for line in trace.splitlines():
        header = HEADER.match(line)
        if header:
            bound = DETAIL.match(line, header.end())
            if bound and current and not detail and header['pid'] == backend:
                detail.append(bound[1])
                target = detail
                continue
            if current:
                yield backend, '\n'.join(current).strip(), '\n'.join(detail)
            match = EXECUTION.search(line)
            current = [match[1]] if match else []
            detail = []
            target = current
            backend = header['pid']
        elif current and line.startswith('\t'):
            target.append(line[1:])
    if current:
        yield backend, '\n'.join(current).strip(), '\n'.join(detail)


def executed_records(trace):
    for backend, statement, _ in executed_records_with_binds(trace):
        yield backend, statement


def executed_statements(trace):
    for _, statement in executed_records(trace):
        yield statement


def query_tokens(statement):
    # This is deliberately a recognizer for the pinned profiles, not a general
    # PostgreSQL parser. Strings/comments never provide table or function evidence.
    tokens = []
    for match in TOKEN.finditer(statement):
        kind, value = match.lastgroup, match[0]
        if kind == 'quoted':
            tokens.append(('identifier', value[1:-1].replace('""', '"')))
        elif kind == 'word':
            tokens.append(('word', value.lower()))
        elif kind == 'punct':
            tokens.append(('punct', value))
    return tokens


def is_distinct_from(tokens, index):
    """`a IS [NOT] DISTINCT FROM b` is a comparison, not a FROM clause."""
    return (index >= 2 and tokens[index - 1] == ('word', 'distinct') and
            tokens[index - 2] in {('word', 'is'), ('word', 'not')})


def relations(tokens):
    result = set()
    depth = 0
    from_depths = set()
    expecting_relation = False
    for index, token in enumerate(tokens):
        if token == ('punct', '('):
            depth += 1
            expecting_relation = False
        elif token == ('punct', ')'):
            from_depths.discard(depth)
            depth -= 1
            expecting_relation = False
        elif token == ('word', 'from') and not is_distinct_from(tokens, index):
            from_depths.add(depth)
            expecting_relation = True
        elif token == ('word', 'join') or (token == ('punct', ',') and depth in from_depths):
            expecting_relation = True
        elif token[0] == 'word' and token[1] in {'where', 'group', 'order', 'having', 'limit', 'offset', 'union', 'except', 'intersect', 'fetch', 'for'}:
            from_depths.discard(depth)
            expecting_relation = False
        elif expecting_relation and token not in {('word', 'only'), ('word', 'lateral')}:
            expecting_relation = False
            if token[0] not in {'word', 'identifier'}:
                raise ValueError('Unrecognized source relation syntax')
            name = (token[1],)
            while index + 2 < len(tokens) and tokens[index + 1] == ('punct', '.'):
                name += (tokens[index + 2][1],)
                index += 2
            # WMS decomposes a geometry with this set-returning function.
            # Keep scanning its arguments for nested reads and reject a table
            # named st_dump, including when the same query also calls ST_Dump.
            if token == ('word', 'st_dump') and tokens[index+1:index+2] == [('punct', '(')]:
                continue
            result.add(name)
    return result


GEOMETRY_ENCODERS = {'st_asbinary', 'st_asewkb', 'st_asgeojson', 'st_astext', 'st_asewkt', 'st_astwkb'}


def query_functions(tokens):
    return {token[1] for index, token in enumerate(tokens[:-1])
            if token[0] in {'word', 'identifier'} and tokens[index + 1] == ('punct', '(')}


def validate_honua_planner_profile(trace, profile, *, wms=False, nonpoint=False, gsr=False):
    """Require executed, transaction-local tuning followed by the matching source read.

    This recognizes the pinned Honua batch shapes, not arbitrary PostgreSQL SQL.
    Backend IDs keep concurrent health checks from breaking batch attribution.
    """
    name, profile = profile, CACHE_ASSISTED_PROFILES.get(profile, profile)
    # Only points require both automatic scopes. Ordered line and polygon
    # counts and pages can independently request serial planning under load.
    automatic = profile == 'automatic-bounded' and not nonpoint
    expected_settings = honua_planner_settings(profile)
    serial_counts = 'max_parallel_workers_per_gather' in expected_settings['count']
    serial_pages = 'max_parallel_workers_per_gather' in expected_settings['feature']
    if nonpoint and profile == 'automatic-bounded':
        expected_settings = honua_planner_settings('baseline')
    expected = {kind for kind, settings in expected_settings.items() if settings}
    # A GSR page never requests returnCountOnly. Automatic planning still
    # requires serial spatial reads, with each scope local to its backend.
    if automatic and gsr:
        expected.discard('count')
    # The automatic first-page plan always turns off both JIT and parallel
    # workers, independently of the settings for standalone count statements.
    first_page_settings = {'jit', 'max_parallel_workers_per_gather'}
    call = (r"(?:pg_catalog\.)?set_config\(\s*'(jit|max_parallel_workers_per_gather)'"
            r"\s*,\s*'(off|0)'\s*,\s*true\s*\)")
    setting_statement = re.compile(rf"SELECT\s+{call}(?:\s*,\s*{call})*\s*;?", re.IGNORECASE)
    setting_call = re.compile(call, re.IGNORECASE)
    pending = {}
    pending_ordered = {}
    pending_tiny = set()
    observed = Counter()
    ordered = Counter()
    for backend, statement in executed_records(trace):
        if statement.startswith(TINY_POINT_TAG) or backend in pending_tiny:
            if backend not in pending_tiny:
                raise ValueError('Missing paired Honua tiny point setting')
            pending_tiny.remove(backend)
            validate_tiny_point_page(statement, wms=wms)
            observed['feature'] += 1
            continue
        if statement.removesuffix(';') == TINY_POINT_SETTINGS:
            if not automatic or backend in pending or backend in pending_ordered:
                raise ValueError('Unexpected or unpaired Honua tiny point setting')
            pending_tiny.add(backend)
            continue
        if statement.startswith(ORDERED_TAGS) or backend in pending_ordered:
            allowed = pending_ordered.pop(backend, ())
            tag = next((marker for marker in allowed if statement.startswith(marker)), None)
            if not tag:
                raise ValueError('Missing paired custom plan setting or ordered viewport query')
            if ((tag == SERIAL_ORDERED_COUNT_TAG and not serial_counts) or
                    (tag == SERIAL_ORDERED_PAGE_TAG and not serial_pages)):
                raise ValueError('Unexpected serial Honua ordered viewport plan')
            kind = ordered_viewport_kind(statement, tag, gsr=gsr)
            if tag in (SERIAL_ORDERED_COUNT_TAG, SERIAL_ORDERED_PAGE_TAG) and kind in expected:
                observed[kind] += 1
            else:
                ordered[kind] += 1
            continue
        if 'plan_cache_mode' in statement.lower():
            tags = ORDERED_POLICIES.get(' '.join(statement.split()).removesuffix(';'))
            if tags:
                if not nonpoint or backend in pending:
                    raise ValueError('Unexpected or unpaired Honua custom plan setting')
                pending_ordered[backend] = tags
                continue
            # Reads of current_setting and settings quoted in log messages
            # are not evidence of a plan change.
            tokens = query_tokens(statement)
            if ('set_config' in query_functions(tokens) or ('word', 'set') in tokens or ('word', 'reset') in tokens):
                raise ValueError('Unrecognized or non-local Honua plan cache setting')
        if setting_statement.fullmatch(statement):
            pairs = [(name.lower(), value.lower()) for name, value in setting_call.findall(statement)]
            settings = {name for name, _ in pairs}
            valid = all((name, value) in {('jit', 'off'), ('max_parallel_workers_per_gather', '0')}
                        for name, value in pairs)
            if (not valid or len(settings) != len(pairs) or backend in pending or
                    (settings not in expected_settings.values() and
                     not (automatic and (settings == first_page_settings or (wms and settings == {'jit'}))))):
                raise ValueError('Unexpected or unpaired Honua planner setting')
            pending[backend] = settings
            continue
        if re.match(r"SELECT\s+(?:\w+\.)?set_config\(\s*'(?:jit|max_parallel_workers_per_gather)'|"
                    r"SET\s+(?:(?:LOCAL|SESSION)\s+)?(?:jit|max_parallel_workers_per_gather)\b",
                    statement, re.IGNORECASE):
            raise ValueError('Unrecognized or non-local Honua planner setting')
        if automatic and statement.startswith(HONUA_TOTAL_TAG):
            if pending.pop(backend, None) != first_page_settings:
                raise ValueError('Missing paired serial and JIT-off settings for Honua first-page total')
            validate_first_page(statement, wms=wms)
            observed.update(('count', 'feature'))
            continue
        if backend not in pending and not (automatic and gsr):
            continue
        tokens = query_tokens(statement)
        functions = query_functions(tokens)
        spatial = 'st_makeenvelope' in functions
        if backend not in pending:
            # A missing SELECT ALL marker cannot excuse an unscoped GSR
            # viewport. Unrelated SELECT ALL and nonspatial pages need no setting.
            if (spatial and ('public', 'bench_points') in relations(tokens) and
                    (functions & GEOMETRY_ENCODERS or honua_gsr_point(statement, tokens))):
                raise ValueError('Missing paired Honua planner setting for GSR viewport')
            continue
        settings = pending.pop(backend)
        kind = 'count' if 'count' in functions else 'feature'
        scoped = tokens[:2] == [('word', 'select'), ('word', 'all')]
        source = relations(tokens) == {('public', 'bench_points')}
        projection = (kind == 'count' or bool(functions & {'st_asbinary', 'st_asewkb'}) or
                      (gsr and honua_gsr_point(statement, tokens)))
        identity = True
        if kind == 'count' and 'max_parallel_workers_per_gather' in settings:
            tag = 'serial-jit-off-source-count' if 'jit' in settings else 'serial-source-count'
            # Fixed server-generated policy identities separate prepared counts.
            # The marker alone never proves a setting, source relation or predicate.
            identity = statement.startswith(f'SELECT ALL /* honua:{tag} */ COUNT(*)')
        # Projected WMS points run with transaction-local JIT off. Keep
        # the same backend, source, spatial and projection checks.
        projected = automatic and wms and statement.startswith('SELECT ALL /* honua:projected-point-viewport */')
        required = {'jit'} if projected and kind == 'feature' else expected_settings[kind]
        if not (scoped and source and spatial and projection and identity and settings == required):
            raise ValueError(f'Planner {kind} setting did not precede its scoped spatial source query')
        observed[kind] += 1
    if pending or pending_ordered or pending_tiny or set(observed) != expected:
        raise ValueError('Missing executed Honua planner-profile evidence')
    # Optional scopes count toward the existing summary, but cannot replace
    # settings required by the selected profile.
    observed.update(ordered)
    return {'profile': name, 'scoped_count_queries': observed['count'],
            'scoped_feature_queries': observed['feature']}


# Honua's change-feed reader polls its own change journal in the background. These reads
# never touch the benchmark source and are not feature projections of a request.
HONUA_CHANGE_FEED = ('honua', 'feature_changes')


PLAN = re.compile(r'LOG:\s+duration: [0-9.]+ ms\s+plan:')
ORDERED_COLUMNS = {
    'bench_parcels': '"area_sqm", "assessed_value"',
    'bench_roads': '"length_m", "speed_limit_kph"',
    'bench_admin_boundaries': '"area_sqkm", "population"',
}
NONPOINT_SOURCES = {('public', name) for name in ORDERED_COLUMNS}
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


# Honua's v1 deep page checks the live primary key before choosing a seek
# or OFFSET. Only this complete derived table can use the catalog and the
# local key_seek CTE. Both branches and the probe read the same source.
HONUA_PAGE_COLUMNS = '''
    SELECT "id", "geom", "feature_name", "category", "status", "priority",
           "temperature", "population", "created_at", "updated_at", "country_code",
           "description", "id" AS "__honua_page_order_0"'''
HONUA_PAGE_SELECT = f'''{HONUA_PAGE_COLUMNS.strip()}
    FROM "public"."bench_points"'''
PRIMARY_KEY_CHECK = '''SELECT FROM pg_catalog.pg_index i
            JOIN pg_catalog.pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[0]
            JOIN pg_catalog.pg_class r ON r.oid = i.indrelid
            WHERE i.indrelid = pg_catalog.to_regclass({table})
            AND i.indisprimary AND i.indisunique AND i.indisvalid AND i.indisready AND i.indimmediate
            AND i.indpred IS NULL AND i.indexprs IS NULL AND i.indnkeyatts = 1
            AND a.attname = {column} AND a.attnotnull
            AND a.atttypid IN ('pg_catalog.int2'::pg_catalog.regtype, 'pg_catalog.int4'::pg_catalog.regtype,
                                'pg_catalog.int8'::pg_catalog.regtype)
            AND r.relkind = 'r' AND NOT r.relhassubclass AND NOT r.relrowsecurity'''
LEGACY_SEEK_CHECK = '''SELECT FROM pg_catalog.pg_index i
                JOIN pg_catalog.pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[0]
                JOIN pg_catalog.pg_class r ON r.oid = i.indrelid
                WHERE i.indrelid = pg_catalog.to_regclass($3)
                  AND i.indisprimary AND i.indisvalid AND i.indisready AND i.indimmediate
                  AND i.indnkeyatts = 1 AND a.attname = $4
                  AND a.atttypid IN ('pg_catalog.int2'::pg_catalog.regtype, 'pg_catalog.int4'::pg_catalog.regtype, 'pg_catalog.int8'::pg_catalog.regtype)
                  AND r.relkind = 'r' AND NOT r.relhassubclass AND NOT r.relrowsecurity'''


def seek_page(guard, *, exact_total=False):
    forward = '(SELECT "id" FROM "public"."bench_points" ORDER BY "id" LIMIT 1 OFFSET $1)'
    anchor = f'FROM ( WITH key_seek AS MATERIALIZED ( SELECT {forward} AS start_key'
    projection = HONUA_PAGE_SELECT
    if exact_total:
        # One count supplies both the reverse offset and the response total,
        # including the ordinary OFFSET fallback when the key check fails.
        anchor = f'''FROM (WITH honua_exact_total(total_rows) AS MATERIALIZED (SELECT COUNT(*)::bigint FROM "public"."bench_points")
            , key_seek AS MATERIALIZED (
            SELECT CASE
                WHEN total_rows <= $1 THEN NULL
                WHEN total_rows - 1 - $1 < $1 THEN
                    (SELECT "id" FROM "public"."bench_points" ORDER BY "id" DESC LIMIT 1
                     OFFSET (SELECT total_rows - 1 - $1 FROM honua_exact_total))
                ELSE {forward}
            END AS start_key FROM honua_exact_total'''
        projection = f'''{HONUA_PAGE_COLUMNS.strip()}, (SELECT total_rows FROM honua_exact_total) AS __honua_matched_total
            FROM "public"."bench_points"'''
    return f'''{anchor}
            WHERE EXISTS (
                {guard}
            )
        )
        ({projection}
         WHERE EXISTS (SELECT FROM key_seek) AND "id" OPERATOR(pg_catalog.>=) (SELECT start_key FROM key_seek)
         ORDER BY "id" LIMIT $2)
        UNION ALL
        ({projection}
         WHERE NOT EXISTS (SELECT FROM key_seek)
         ORDER BY "id" LIMIT $2 OFFSET $1)
    ) AS page_source ORDER BY page_source."__honua_page_order_0" ASC'''


# Keep the earlier probe for replay. The current seek uses the same guard as
# first-page totals, with parameter positions specific to the seek statement.
HONUA_SEEK_PAGE = seek_page(LEGACY_SEEK_CHECK)
SEEK_CHECK = PRIMARY_KEY_CHECK.format(table='$3', column='$4')
GUARDED_SEEK_PAGE = seek_page(SEEK_CHECK)
EXACT_TOTAL_SEEK_PAGE = seek_page(SEEK_CHECK, exact_total=True)


def seek_suffixes(sql):
    # AppendPageOrder can close the derived table on the same line as OFFSET.
    suffix = ' '.join(sql.split())
    return suffix, suffix.replace(') ) AS page_source', ')) AS page_source')


def seek_layout(page):
    # The native attribute projection binds eleven parameters before the
    # four seek parameters. Match both fallback binds as well.
    native = re.sub(r'\$(\d+)', lambda m: f'${int(m[1]) + 11}', page)
    return query_tokens(page), tuple(' ' + suffix for sql in (page, native) for suffix in seek_suffixes(sql))


HONUA_SEEK_LAYOUTS = tuple(map(seek_layout, (HONUA_SEEK_PAGE, GUARDED_SEEK_PAGE)))
EXACT_TOTAL_SEEK_LAYOUT = seek_layout(EXACT_TOTAL_SEEK_PAGE)


# The v1 first page reads matched IDs and their count in a single statement.
# Only the pinned derived table can refer to matched. Keep parameters,
# operators and literals intact when comparing the exact viewport predicates.
MATCHED_TOTAL = '__honua_matched_total'
HONUA_TOTAL_TAG = 'SELECT ALL /* honua:first-page-total */'
ENVELOPE = 'ST_MakeEnvelope($12, $13, $14, $15, 4326)'
INTERSECTS = f'ST_Intersects("geom"::geometry, {ENVELOPE})'
SMALL_VIEWPORT = f'''
    "geom"::geometry && {ENVELOPE}
    AND CASE WHEN GeometryType("geom"::geometry) = 'POINT' AND ST_SRID("geom"::geometry) = 4326
    THEN ST_X("geom"::geometry) >= $12 AND ST_Y("geom"::geometry) >= $13
     AND ST_X("geom"::geometry) <= $14 AND ST_Y("geom"::geometry) <= $15
    ELSE {INTERSECTS} END'''.strip()
HONUA_TOTAL_PAGES = tuple(' '.join(f'''
    FROM (WITH matched AS MATERIALIZED (SELECT "id" FROM "public"."bench_points" WHERE ({predicate}) LIMIT 100001)
    {HONUA_PAGE_COLUMNS}, (SELECT COUNT(*) FROM matched) AS __honua_matched_total
    FROM "public"."bench_points" JOIN (SELECT "id" FROM matched ORDER BY "id" ASC LIMIT {limit} OFFSET {offset})
    AS page_keys USING ("id")) AS page_source ORDER BY page_source."__honua_page_order_0" ASC'''.split())
    for predicate, limit, offset in (
        (INTERSECTS, '$16', '$17'), (SMALL_VIEWPORT, '$16', '$17'),
        ('ST_Intersects("geom"::geometry, $12::geometry)', '$13', '$14'),
    ))


# Tiny point pages pair the serial setting and an auto-only plan preference
# with one plain spatial page. Keep the predicate and all bind positions fixed.
TINY_POINT_TAG = 'SELECT ALL /* honua:tiny-point-page */'
TINY_POINT_SETTINGS = (
    "SELECT pg_catalog.set_config('max_parallel_workers_per_gather', '0', true), "
    "CASE WHEN pg_catalog.current_setting('plan_cache_mode') = 'auto' "
    "THEN pg_catalog.set_config('plan_cache_mode', 'force_generic_plan', true) END"
)
TINY_POINT_PAGE = ' '.join(f'''FROM ({HONUA_PAGE_SELECT} WHERE ({SMALL_VIEWPORT})
    ORDER BY "__honua_page_order_0" ASC LIMIT $16 OFFSET $17)
    AS page_source ORDER BY page_source."__honua_page_order_0" ASC'''.split())
# GetFeatureInfo always requests the first rows in the default order.
# It omits both ASC keywords and the offset. No other protocol can omit them.
WMS_TINY_POINT_PAGE = TINY_POINT_PAGE.replace(' ASC LIMIT $16 OFFSET $17)', ' LIMIT $16)').removesuffix(' ASC')


def validate_tiny_point_page(statement, *, wms):
    page = WMS_TINY_POINT_PAGE if wms else TINY_POINT_PAGE
    expected = query_tokens(page)
    tokens = query_tokens(statement)
    prefix = tokens[:-len(expected)]
    if (not statement.startswith(TINY_POINT_TAG) or
            not ' '.join(statement.split()).endswith(' ' + page) or
            tokens[-len(expected):] != expected or
            ('punct', ';') in prefix or relations(prefix) or 'st_asbinary' not in query_functions(prefix)):
        raise ValueError('Unexpected Honua tiny point projection or viewport')


# WMS GetFeatureInfo uses the same point viewport without an offset
# or an explicit outer ASC. Match just that full pinned query shape.
WMS_TOTAL_PAGE = HONUA_TOTAL_PAGES[1].replace('LIMIT $16 OFFSET $17)', 'LIMIT $16)').removesuffix(' ASC')


# Honua returns GSR point coordinates as a PostgreSQL point. Recognize the
# guarded projection only with the pinned v1 pages, including the deep seek.
GSR_POINT = '''AS attributes,
    CASE WHEN GeometryType("geom"::geometry) = 'POINT' THEN (CASE WHEN
    COALESCE((ST_X("geom"::geometry) + ST_Y("geom"::geometry) + COALESCE(ST_Z("geom"::geometry), 0)
    + COALESCE(ST_M("geom"::geometry), 0)) * 0, 0) = 0 THEN "geom"::geometry END)::pg_catalog.point END AS xy'''


# FiniteGeometrySql.OmittedPointUnless returns a sentinel for an omitted
# geometry on newer Honua versions. Match the entire projection, including
# the null distinction and both casts, for these same source pages.
GSR_OMITTED_POINT = '''AS attributes,
    CASE WHEN GeometryType("geom"::geometry) = 'POINT' THEN CASE WHEN
    COALESCE((ST_X("geom"::geometry) + ST_Y("geom"::geometry) + COALESCE(ST_Z("geom"::geometry), 0)
    + COALESCE(ST_M("geom"::geometry), 0)) * 0, 0) = 0 THEN ("geom"::geometry)::pg_catalog.point
    WHEN "geom"::geometry IS NOT NULL THEN '(NaN,NaN)'::pg_catalog.point END END AS xy'''

# Zeroing each ordinate before addition avoids overflow on large finite points.
GSR_OVERFLOW_SAFE_POINT = '''AS attributes,
    CASE WHEN GeometryType("geom"::geometry) = 'POINT' THEN CASE WHEN
    COALESCE(ST_X("geom"::geometry) * 0 + ST_Y("geom"::geometry) * 0
    + COALESCE(ST_Z("geom"::geometry), 0) * 0 + COALESCE(ST_M("geom"::geometry), 0) * 0, 0) = 0
    THEN ("geom"::geometry)::pg_catalog.point
    WHEN "geom"::geometry IS NOT NULL THEN '(NaN,NaN)'::pg_catalog.point END END AS xy'''


def gsr_point_pages():
    yield from seek_suffixes(HONUA_SEEK_PAGE)
    yield from seek_suffixes(GUARDED_SEEK_PAGE)
    filters = [
        ('(TRUE)', 'ASC', 1), ('(TRUE)', 'DESC', 1),
        ('(("category")::text = $1)', 'ASC', 2),
        ('(("feature_name")::text LIKE $1)', 'ASC', 2),
        ('((("temperature")::double precision >= $1 AND ("temperature")::double precision <= $2))', 'ASC', 3),
    ]
    for viewport in (INTERSECTS, SMALL_VIEWPORT):
        # The GSR projection omits the eleven attribute bind positions.
        predicate = re.sub(r'\$(\d+)', lambda m: f'${int(m[1]) - 11}', viewport)
        filters.append((f'(TRUE) AND ({predicate})', 'ASC', 5))
    for predicate, order, limit in filters:
        yield f'''FROM ({HONUA_PAGE_SELECT} WHERE {predicate}
            ORDER BY "__honua_page_order_0" {order} LIMIT ${limit} OFFSET ${limit + 1})
            AS page_source ORDER BY page_source."__honua_page_order_0" {order}'''


GSR_POINT_SUFFIXES = tuple((' '.join(sql.split()), query_tokens(sql))
                           for projection in (GSR_POINT, GSR_OMITTED_POINT, GSR_OVERFLOW_SAFE_POINT)
                           for sql in (projection + ' ' + page for page in gsr_point_pages()))


def honua_gsr_point(statement, tokens):
    if ('word', 'xy') not in tokens and ('word', 'point') not in tokens:
        return False
    sql = ' '.join(statement.split())
    # Check literal values and bind positions in the SQL. Also match executed
    # tokens so a comment or string cannot supply the expected suffix.
    for suffix, page_tokens in GSR_POINT_SUFFIXES:
        if sql.endswith(suffix) and tokens[-len(page_tokens):] == page_tokens:
            prefix = tokens[:-len(page_tokens)]
            if ('punct', ';') not in prefix and not relations(prefix):
                return True
    raise ValueError('Unexpected Honua GSR point projection or source page')


# A cached positive key probe is advisory. Newer servers check the key again
# inside the statement and bound the rejoin. Only this catalog predicate may
# contribute extra relations. Do not exempt arbitrary pg_catalog references.
def guarded_first_page(predicate, index, *, wms=False):
    table, column, limit, offset, bound = (f'${n}' for n in range(index, index + 5))
    page = f'LIMIT {limit} OFFSET {offset}' if not wms else f'LIMIT {limit}'
    rejoin = bound if not wms else offset
    order = ' ASC' if not wms else ''
    return ' '.join(f'''
        FROM (WITH matched AS MATERIALIZED (SELECT "id" FROM "public"."bench_points" WHERE ({predicate}) LIMIT 100001)
        {HONUA_PAGE_COLUMNS}, (SELECT COUNT(*) FROM matched) AS __honua_matched_total
        FROM "public"."bench_points" AS page_rows JOIN (SELECT "id" FROM matched WHERE EXISTS (
            {PRIMARY_KEY_CHECK.format(table=table, column=column)}
        ) ORDER BY "id" ASC {page}) AS page_keys USING ("id") LIMIT {rejoin})
        AS page_source ORDER BY page_source."__honua_page_order_0"{order}'''.split())


GUARDED_TOTAL_PAGES = (
    guarded_first_page(INTERSECTS, 16),
    guarded_first_page(SMALL_VIEWPORT, 16),
    guarded_first_page('ST_Intersects("geom"::geometry, $12::geometry)', 13),
)
WMS_TOTAL_PAGES = (WMS_TOTAL_PAGE, guarded_first_page(SMALL_VIEWPORT, 16, wms=True))


def validate_first_page(statement, *, wms=False):
    projection, start, rest = statement.partition(' FROM (WITH matched ')
    page = ' '.join((start + rest).split())
    if page not in HONUA_TOTAL_PAGES + GUARDED_TOTAL_PAGES and not (wms and page in WMS_TOTAL_PAGES):
        raise ValueError('Unexpected Honua first-page total source or viewport')
    validate_total_projection(projection, wms=wms)


def projects_plain_total(projection):
    # Use the raw top-level field. Relation tokens omit signs, arithmetic and constants.
    start = depth = 0
    for match in TOKEN.finditer(projection + ','):
        if match[0] == '(':
            depth += 1
        elif match[0] == ')':
            depth -= 1
        elif match[0] == ',' and depth == 0:
            if projection[start:match.start()].strip() == 'page_source.__honua_matched_total':
                return True
            start = match.end()
    return False


# Outer SELECT list of a point page with a total, from captured server logs. As
# above, SHA-256 covers whitespace-normalized text. Nothing can precede, follow
# or join these columns except the total and its basis.
POINT_ATTRIBUTES = {
    'c5e5ba9e3203740af043a2b379e10d2dfd9437b2c456810a59ae65eeae20d9bd',
    'ab68cf7727d6a818219796bd3916c30dd73cfb78d49dde4c40fab50547f4d1b4',  # with the per-page row type check
}
POINT_NATIVE_COLUMNS = ''.join(
    f', "{column}" AS __honua_native_attribute_{index}' for index, column in enumerate(
        ('id', 'feature_name', 'category', 'status', 'priority', 'population', 'country_code', 'description')))


def is_pinned_point_projection(projection, total=None):
    """Match every outer column of a point page. The total is the raw text after the attributes, if there is one."""
    sql = one_line(projection)
    suffix = f' AS attributes{f", {total}" if total else ""}{POINT_NATIVE_COLUMNS}'
    head = sql.removeprefix(HONUA_TOTAL_TAG).removeprefix('SELECT').lstrip()
    geometry, separator, attributes = head.removesuffix(suffix).partition(' AS geometry, ')
    return (sql.startswith('SELECT ') and head.endswith(suffix) and bool(separator) and
            hashlib.sha256(geometry.encode()).hexdigest() in
            ORIGINAL_GEOMETRY | SENTINEL_GEOMETRY | SHARED_BOUNDS_GEOMETRY | OVERFLOW_SAFE_GEOMETRY and
            hashlib.sha256(attributes.encode()).hexdigest() in POINT_ATTRIBUTES)


def validate_total_projection(projection, *, wms=False):
    if not wms and not is_pinned_point_projection(projection, f'page_source.{MATCHED_TOTAL}'):
        raise ValueError('Unexpected Honua page total projection')
    tokens = query_tokens(projection)
    if (relations(tokens) or ('punct', ';') in tokens or 'st_asbinary' not in query_functions(tokens) or
            not projects_plain_total(projection)):
        raise ValueError('Unexpected Honua page total projection')


# The optional v2 policy keeps ordered viewport queries on separate prepared statements.
ORDERED_SETTING = ("SELECT CASE WHEN pg_catalog.current_setting('plan_cache_mode') = 'auto' "
                   "THEN pg_catalog.set_config('plan_cache_mode', 'force_custom_plan', true) END")
ORDERED_TAG = 'SELECT ALL /* honua:custom-ordered-viewport */'
SERIAL_ORDERED_COUNT_SETTING = (
    ORDERED_SETTING + ", pg_catalog.set_config('max_parallel_workers_per_gather', '0', true)"
    ", pg_catalog.set_config('jit', 'off', true)"
)
SERIAL_ORDERED_COUNT_TAG = 'SELECT ALL /* honua:serial-ordered-viewport-count */'
SERIAL_ORDERED_PAGE_TAG = 'SELECT ALL /* honua:serial-ordered-viewport-page */'
ORDERED_POLICIES = {
    ORDERED_SETTING: (ORDERED_TAG,),
    SERIAL_ORDERED_COUNT_SETTING: (SERIAL_ORDERED_COUNT_TAG, SERIAL_ORDERED_PAGE_TAG),
}
ORDERED_TAGS = tuple(tag for tags in ORDERED_POLICIES.values() for tag in tags)
# Pin the v2 source-query SELECT lists, including operators, literals and binds
# that query_tokens omits. SHA-256 covers the two whitespace-normalized parts
# on either side of ' AS geometry, '. See test_feature_ordered_viewport for
# the SQL captured for each shape. Geometry is independent of the source table.
ORIGINAL_GEOMETRY = {
    '941999c3f0165b657c0cb70eb29885c79068444519d7f718b237934fbf5f3113',  # id and native geometry
    '2f6b9da9a035db8422a8dc5d4314037de0da99a4df6321421c34892854b81752',  # id and EPSG:3857 geometry
}
SENTINEL_GEOMETRY = {
    # The same finite-geometry checks with Honua's empty bytea sentinel for
    # omitted, non-null geometries. Pin the guard and fallback as well.
    '4b2a8e1cdb6f93addfa020065fa1c6f3b3441a63c7cde97bfc2b9c19868fc342',  # native
    '677d33f23c9cf85212c5e094b1dc218d4df4e68a768518a3413c7df8732573c6',  # EPSG:3857
}
SHARED_BOUNDS_GEOMETRY = {
    # Same sentinel, with one correlated box3d for all six extrema.
    'a7b6b4de7d7f201ab7129c45fa07ee8c7a1f4c4307f3d125ffbc89f8575da4ce',  # native
    '930ccccc0bfc457265015f6a65e50b117124c164a40cebfb264f391d98cba22f',  # EPSG:3857
}
OVERFLOW_SAFE_GEOMETRY = {
    # Each ordinate or measure is multiplied by zero before the sum.
    'e66b0fe48cee2f06cd9d05577b1012dbfcb60be836a19814d360135ded5ab332',  # native
    'eb5ec8e77f8fe87dd3a2d10d22db8c454b07fb491bc232e10a37ba6d13606085',  # native, shared bounds
    '38a1fc57785424665b413bc119cdc4ecad1da5994b9b9898c4b36c2638e6b5f7',  # EPSG:3857
    '412b2c36ffd2deb527686ed895f1cbc7b40bba013b8ec3217eb9e8988b7905ee',  # EPSG:3857, shared bounds
}
ORDERED_ATTRIBUTES = {
    'bench_parcels': 'cfed2a13579326a9f157419d82e4385b49b67eb8547ffcce300aafa3a9763e83',
    'bench_roads': 'd0be895a80cd685e2b99938eb796d5b11714af64b65735dea8b4e330be288ff2',
    'bench_admin_boundaries': '1fbf9504cbf2f181f0c8a9e1fb41ed9c0f3010e66d4c48fa5a7205049b81dba9',
}
# These include the full per-page row type check and its per-row JSON fallback.
TYPED_ATTRIBUTES = {
    'bench_parcels': '69dccd1a560aa09f63ea7fd882b5355ae634955da5b7357b571f1eafea85e680',
    'bench_roads': 'b3ab2a0f3b44a8ea3da3691c19d02e2eed20216907e6912e6ad1a657ab3f59c9',
    'bench_admin_boundaries': 'c7b010b40a51fa8775ffe838627a97832b415ad7cad71feb04114732a7668e1f',
}
# Retain both inset count variants for replay alongside plain exact counts.
# Both shapes retain an independent ST_Intersects on the exact box.
COUNT_ENVELOPE = 'ST_MakeEnvelope($1, $2, $3, $4, 4326)'
COUNT_INTERSECTS = f'ST_Intersects("geom"::geometry, {COUNT_ENVELOPE})'
INSET_TEST = '"geom"::geometry @ ST_MakeEnvelope($5, $6, $7, $8, 4326) AND ST_SRID("geom"::geometry) = 4326'
FINITE_MEASURE = (
    'CASE GeometryType("geom"::geometry) '
    "WHEN 'LINESTRING' THEN ST_Length(\"geom\"::geometry) "
    "WHEN 'MULTILINESTRING' THEN ST_Length(\"geom\"::geometry) "
    "WHEN 'POLYGON' THEN ST_Perimeter(\"geom\"::geometry) "
    "WHEN 'MULTIPOLYGON' THEN ST_Perimeter(\"geom\"::geometry) "
    "ELSE 'Infinity'::float8 END < 'Infinity'::float8"
)
CONTAINED_COUNTS = (
    f'({INSET_TEST} AND NOT ST_IsEmpty("geom"::geometry) AND {FINITE_MEASURE}) OR {COUNT_INTERSECTS}',
    (f'("geom"::geometry && {COUNT_ENVELOPE} AND CASE WHEN {INSET_TEST} '
     f'THEN {FINITE_MEASURE} ELSE FALSE END) OR {COUNT_INTERSECTS}'),
)


def ordered_viewport_kind(statement, tag, *, gsr=False):
    """Match the pinned v2 SQL, including binds. The log omits actual limit and offset values."""
    sql = ' '.join(statement.split()).removesuffix(';')
    tables = relations(query_tokens(statement))
    if len(tables) != 1 or not tables <= NONPOINT_SOURCES:
        raise ValueError('Unexpected ordered viewport source')
    table = next(iter(tables))[1]
    if tag != SERIAL_ORDERED_PAGE_TAG:
        for predicate in CONTAINED_COUNTS:
            if sql == f'{tag} COUNT(*)::bigint FROM "public"."{table}" WHERE ({predicate})':
                return 'count'
    transformed = INTERSECTS.replace(ENVELOPE, 'ST_Transform(ST_MakeEnvelope($12, $13, $14, $15, 3857), 4326)')
    for predicate in (INTERSECTS, transformed):
        source = f'FROM "public"."{table}" WHERE ({predicate})'
        # Counts omit the eleven attribute binds. Serial count and page
        # markers share the settings but cannot stand in for each other.
        count_source = re.sub(r'\$(\d+)', lambda m: f'${int(m[1]) - 11}', source)
        if tag != SERIAL_ORDERED_PAGE_TAG and sql == f'{tag} COUNT(*)::bigint {count_source}':
            return 'count'
        if tag == SERIAL_ORDERED_COUNT_TAG:
            continue
        # GeoServices REST can retain its explicit where=1=1 filter.
        # Match only the exact folded constant in the inner page query.
        if gsr and 'WHERE (TRUE) AND (' in sql:
            source = f'FROM "public"."{table}" WHERE (TRUE) AND ({predicate})'
        suffix = ('FROM (SELECT "id", "geom", "feature_name", "category", "status", "priority", '
                  f'{ORDERED_COLUMNS[table]}, "created_at", "updated_at", "country_code", "description", '
                  f'"id" AS "__honua_page_order_0" {source} ORDER BY "__honua_page_order_0" ASC '
                  'LIMIT $16 OFFSET $17) AS page_source ORDER BY page_source."__honua_page_order_0" ASC')
        if sql.endswith(' ' + suffix):
            projection = sql.removeprefix(tag + ' ').removesuffix(' ' + suffix)
            geometry, separator, attributes = projection.partition(' AS geometry, ')
            shape = hashlib.sha256(geometry.encode()).hexdigest()
            if shape in ORIGINAL_GEOMETRY:
                allowed = (ORDERED_ATTRIBUTES[table],)
            elif shape in SENTINEL_GEOMETRY:
                # A direct stream can include a probe in the requested size.
                allowed = (ORDERED_ATTRIBUTES[table], TYPED_ATTRIBUTES[table])
            elif shape in SHARED_BOUNDS_GEOMETRY or shape in OVERFLOW_SAFE_GEOMETRY:
                allowed = (TYPED_ATTRIBUTES[table],)
            else:
                raise ValueError(f'Unexpected Honua ordered viewport ID or geometry projection for {table}')
            if not separator or hashlib.sha256(attributes.encode()).hexdigest() not in allowed:
                raise ValueError(f'Unexpected Honua ordered viewport attribute projection for {table}')
            return 'feature'
    raise ValueError('Unexpected Honua ordered viewport projection, predicate or page')


# Newer Honua servers can keep the exact total of a whole table on the database
# session that counted it. The statement returns that total only for the same
# backend and snapshot, and otherwise falls back to the count of the source.
# These exact fragments are folded back into the plain count they replace, so
# every page and projection check below still applies to the rest of the SQL.
REMEMBERED_TOTAL_MARKERS = ('honua.table_total_', '__honua_total_basis')
STORE_REMEMBERED_TOTAL = one_line("""
    SELECT pg_catalog.set_config(pg_catalog.concat('honua.table_total_', $1::pg_catalog.text), $2, false)
    WHERE pg_catalog.pg_current_xact_id_if_assigned() IS NULL
      AND EXISTS (
            SELECT FROM pg_catalog.pg_class r JOIN pg_catalog.pg_am storage ON storage.oid = r.relam
            WHERE r.oid = $1::pg_catalog.oid
              AND r.relkind = 'r' AND NOT r.relhassubclass AND NOT r.relrowsecurity
              AND storage.amname = 'heap'
              AND pg_catalog.pg_relation_size(r.oid::pg_catalog.regclass) >= 262144)""")
REUSE_NOT_ALLOWED = 'Remembered table total in a Honua run that must not reuse totals'
EXACT_TOTAL_START = 'honua_exact_total(total_rows) AS MATERIALIZED ('


# The log holds the same SQL whether PostgreSQL ran the fallback count or not,
# and the preflight plans carry no execution counts.
REMEMBERED_TOTAL_RESOLUTION = (
    'count_capable_queries may each reuse a total remembered on the session. The log does not show '
    'which ones scanned the source, so source_count_queries excludes them')


def remembered_total_sql(table):
    """The plain count, its remembered form and both basis columns for one quoted table."""
    oid = f"'{table}'::pg_catalog.regclass::pg_catalog.oid"
    same_name = f"pg_catalog.to_regclass('{table}')::pg_catalog.oid = {oid}"
    remembered = f"""(SELECT CASE
        WHEN pg_catalog.split_part(remembered.total, ' ', 1) = pg_catalog.pg_backend_pid()::pg_catalog.text
         AND pg_catalog.split_part(remembered.total, ' ', 2) = pg_catalog.pg_current_snapshot()::pg_catalog.text
         AND {same_name}
        THEN pg_catalog.split_part(remembered.total, ' ', 3)::pg_catalog.int8 END
        FROM (SELECT pg_catalog.current_setting(pg_catalog.concat('honua.table_total_', {oid}), true) AS total) AS remembered)"""
    count = f'SELECT COUNT(*)::bigint FROM {table}'
    store = (f"THEN pg_catalog.concat({oid}, ' ', pg_catalog.pg_backend_pid(), ' ', "
             'pg_catalog.pg_current_snapshot()) END) AS __honua_total_basis')
    # Earlier servers return NULL both for a remembered total and for one that
    # cannot be stored. Newer ones return an empty string for a remembered total.
    bases = (f""", (SELECT CASE
        WHEN NOT pg_catalog.pg_is_in_recovery()
         AND {same_name}
         AND {remembered} IS NULL
        {store}""", f""", (SELECT CASE
        WHEN {remembered} IS NOT NULL THEN ''
        WHEN NOT pg_catalog.pg_is_in_recovery() AND {same_name}
        {store}""")
    return count, f'SELECT COALESCE({" ".join(remembered.split())}, ({count}))', tuple(map(one_line, bases))


def lexemes(sql):
    return [match[0] for match in TOKEN.finditer(sql)]


def replace_once(sql, fragment, replacement):
    """Replace one executed fragment. Text in a string or comment does not qualify."""
    before, found, after = sql.partition(fragment)
    if (not found or fragment in after or
            lexemes(before) + lexemes(fragment) + lexemes(after) != lexemes(sql)):
        return None
    return before + replacement + after


def mentions_remembered_total(statement, tokens, source_names):
    # A renamed setting must not turn an unpinned lookup into count evidence.
    return (any(marker in statement for marker in REMEMBERED_TOTAL_MARKERS) or
            ({'current_setting', 'count'} <= query_functions(tokens) and
             any(value in source_names for _, value in tokens)))


# Unfiltered point pages below the seek offset. A first page counts only when
# its last requested row exists, and binds that row number before the limit.
UNFILTERED_PAGE = re.compile(re.escape(' '.join(f"""
    FROM ({HONUA_PAGE_SELECT} ORDER BY "__honua_page_order_0" ASC""".split())) +
    r' LIMIT \$(\d+)(?: OFFSET \$(\d+))?' + re.escape(
        ') AS page_source ORDER BY page_source."__honua_page_order_0" ASC'))


def fold_unfiltered_page(sql, count, remembered, basis):
    projection, start, rest = sql.rpartition(' FROM (SELECT "id", ')
    page = UNFILTERED_PAGE.fullmatch((start + rest).strip())
    if not page:
        return None
    limit = int(page[1])
    if page[2] and int(page[2]) != limit + 1:
        return None
    lead, column = '(', f') AS {MATCHED_TOTAL}'
    if f', CASE WHEN ROW_NUMBER() OVER () = ${limit - 1} THEN ({remembered})' in projection:
        lead, column = f'CASE WHEN ROW_NUMBER() OVER () = ${limit - 1} THEN (', f') ELSE 0 END AS {MATCHED_TOTAL}'
    elif not page[2]:
        return None
    total = lead + remembered + column + basis
    if not is_pinned_point_projection(projection, total):
        return None
    return replace_once(sql, total, lead + count + column)


# Newer Honua servers can count a whole table with a scan that skips the
# aggregate for most rows. OFFSET still reads each skipped row in the same
# statement, and the plain count runs when no row follows them. The bound number
# only sets how many rows skip. The server picks the column of a single-column
# btree index, so only the ones the dataset generators create are allowed.
COUNTING_COLUMNS = {
    ('public', 'bench_points'): ('id', 'category', 'status', 'temperature', 'feature_name'),
    ('public', 'bench_parcels'): ('id', 'category', 'country_code', 'feature_name'),
    ('public', 'bench_roads'): ('id', 'category', 'country_code'),
    ('public', 'bench_admin_boundaries'): ('id', 'category', 'country_code'),
}
SKIPPED_ROWS_OFFSET = re.compile(r'\bOFFSET\s+\$\d+\s*::', re.IGNORECASE)
BIND = re.compile(rf'{TOKEN.pattern}|\$(?P<bind>\d+)', re.DOTALL)

# The planner check that precedes such a scan reads no table rows.
COUNT_PLAN_PROBE = 'EXPLAIN (FORMAT JSON) SELECT COUNT(*)::bigint FROM '
COUNT_INDEX_LOOKUP = one_line("""
    SELECT a.attname::pg_catalog.text
    FROM pg_catalog.pg_index i
    JOIN pg_catalog.pg_class x ON x.oid = i.indexrelid
    JOIN pg_catalog.pg_am m ON m.oid = x.relam
    JOIN pg_catalog.pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[0]
    WHERE i.indrelid = pg_catalog.to_regclass($1) AND x.relname = $2 AND m.amname = 'btree' AND i.indnatts = 1""")
COUNT_INDEX_LOOKUP_START = 'SELECT a.attname::pg_catalog.text FROM pg_catalog.pg_index '


def count_planning_kind(statement, tokens, sources, honua_profile):
    """Classify the pinned planner check. Reject its variants and any use by the other server."""
    sql = ' '.join(statement.split())
    if tokens[0] == ('word', 'explain'):
        if honua_profile is None:
            if sql.lower().startswith(COUNT_PLAN_PROBE.lower()):
                raise ValueError('Unexpected Honua count plan probe')
            return None
        if sql not in {f'{COUNT_PLAN_PROBE}"{schema}"."{name}"' for schema, name in sources}:
            raise ValueError('Unexpected EXPLAIN in a Honua trace')
        return 'plan'
    if sql.startswith(COUNT_INDEX_LOOKUP_START):
        if honua_profile is None or sql != COUNT_INDEX_LOOKUP:
            raise ValueError('Unexpected Honua counting index lookup')
        return 'index'
    return None


def skips_aggregate(statement, tokens, source_names, honua_profile):
    functions = query_functions(tokens)
    if 'count' not in functions:
        return False
    if 'num_nonnulls' in functions or SKIPPED_ROWS_OFFSET.search(statement):
        return True
    # Every other pinned Honua count is COUNT(*), whose star is not a token.
    # A renamed aggregate argument must not pass as a plain count.
    return (honua_profile is not None and any(value in source_names for _, value in tokens) and
            any(token[1] == 'count' and tokens[index + 1] == ('punct', '(') and tokens[index + 2] != ('punct', ')')
                for index, token in enumerate(tokens[:-2])))


def binds(sql):
    return [int(match['bind']) for match in BIND.finditer(sql) if match['bind']]


def aggregate_skipping_count(table, columns):
    names = '|'.join(map(re.escape, columns))
    source = re.escape(table)
    return re.compile(
        r'SELECT CASE WHEN tail\.remaining > 0 THEN \$(?P<rows>[1-9]\d*)::pg_catalog\.int8 \+ tail\.remaining '
        rf'ELSE \(SELECT COUNT\(\*\)::bigint FROM {source}\) END '
        rf'FROM \(SELECT COUNT\(pg_catalog\.num_nonnulls\(rest\."(?P<column>{names})"\)\) AS remaining '
        rf'FROM \(SELECT "(?P=column)" FROM {source} OFFSET \$(?P=rows)::pg_catalog\.int8\) AS rest\) AS tail')


def fold_aggregate_skipping_count(statement, sources):
    """Return the same SQL with one pinned aggregate-skipping scan as the plain count it replaces."""
    sql = ' '.join(statement.split())
    if lexemes(sql) == lexemes(statement):
        for source in sorted(sources & COUNTING_COLUMNS.keys()):
            table = '"{}"."{}"'.format(*source)
            count = f'SELECT COUNT(*)::bigint FROM {table}'
            scan = aggregate_skipping_count(table, COUNTING_COLUMNS[source]).search(sql)
            if not scan:
                continue
            rows = int(scan['rows'])
            before, after = sql[:scan.start()], sql[scan.end():]
            # The server binds the skipped rows where the scan appears. Take that
            # position out again so the page checks see their own bind numbers.
            if max(binds(before), default=0) != rows - 1 or min(binds(after), default=rows + 1) <= rows:
                break
            if replace_once(sql, scan[0], count) is None:
                break
            after = BIND.sub(lambda match: f"${int(match['bind']) - 1}" if match['bind'] else match[0], after)
            folded = before + count + after
            if any(marker in folded for marker in REMEMBERED_TOTAL_MARKERS):
                return fold_remembered_total(folded, sources)
            if folded == count:
                return folded
            if source == ('public', 'bench_points'):
                # The exact-total check pins the rest of a seek page and its projection.
                seek = f'{EXACT_TOTAL_START}{count})'
                page = replace_once(folded, seek, seek) or fold_unfiltered_page(folded, count, count, '')
                if page:
                    return page
            break
    raise ValueError('Unexpected Honua aggregate-skipping count')


def fold_remembered_total(statement, sources):
    """Return the equivalent plain-count SQL for one pinned remembered-total statement."""
    sql = ' '.join(statement.split())
    if lexemes(sql) == lexemes(statement):
        for schema, name in sorted(sources):
            count, remembered, bases = remembered_total_sql(f'"{schema}"."{name}"')
            for basis in bases:
                if sql == remembered + basis:
                    return count
                if (schema, name) != ('public', 'bench_points'):
                    continue
                if EXACT_TOTAL_START in sql:
                    folded = replace_once(sql, f'{EXACT_TOTAL_START}{remembered})', f'{EXACT_TOTAL_START}{count})')
                    total = f'page_source.{MATCHED_TOTAL}'
                    folded = folded and replace_once(folded, total + basis, total)
                else:
                    folded = fold_unfiltered_page(sql, count, remembered, basis)
                if folded and not any(marker in folded for marker in REMEMBERED_TOTAL_MARKERS):
                    return folded
    raise ValueError('Unexpected Honua remembered table total')


QUALIFIED_CALL = re.compile(r'("(?:[^"]|"")+"|\w+)\s*\.\s*(?:"(?:[^"]|"")+"|\w+)\s*\(')


def calls_foreign_function(statement):
    """Every pinned Honua source read calls only unqualified or pg_catalog functions."""
    # Tokens omit operators, so `a.b / (c)` would look like a call. Check the text without strings and comments.
    code = TOKEN.sub(lambda match: match[0] if match.lastgroup in {'quoted', 'word', 'punct'} else
                     ' ' if match[0].startswith(('--', '/*')) else "''", statement)
    return any(match[1].strip('"').lower() != 'pg_catalog' for match in QUALIFIED_CALL.finditer(code))


# The harness writes these lines with RAISE LOG while it traces statements.
SOURCE_OID = re.compile(r'LOG:\s+geobench source table (?P<table>\w+) has OID (?P<oid>\d+)$', re.MULTILINE)
PROBE_MARK = re.compile(rf'{HEADER.pattern}LOG:\s+geobench table total probe run (?P<run>[0-9a-f]{{32}}) (?P<route>[\w-]+/[\w-]+) request (?P<number>\d+)$', re.MULTILINE)
PROBE_END = 'end/end'
STORED_TOTAL = re.compile(r"Parameters: \$1 = '(?P<oid>\d+)', \$2 = '(?P<pid>\d+) (?P<snapshot>\d+:\d+:[\d,]*) \d+'", re.IGNORECASE)


def raise_log(message):
    """A statement that writes one line to the server log, whichever session runs it."""
    return f"DO $$ BEGIN RAISE LOG '%', {message}; END $$"


def record_source_oids(tables):
    return [raise_log(f"'geobench source table {name} has OID ' || '{schema}.{name}'::regclass::oid") for schema, name in tables]


SETTING_CALL = re.compile(r'\b(?:current_setting|set_config)"?\s*\(\s*')
BUILTIN_SETTING = re.compile(r"'[a-z_]+'\s*[,)]")
CUSTOM_SET = re.compile(r'(?:^|;)\s*(?:set|reset|show)\s+(?:(?:local|session)\s+)?"?\w+"?\s*\.')
TOTALS_RELATION = re.compile(r'\b(?:from|join)\s+(?:only\s+)?(?:"?\w+"?\s*\.\s*)?"?(\w*total\w*)')
SETTINGS_CATALOG = re.compile(r'\b(?:pg_settings|pg_show_all_settings|pg_db_role_setting)\b')


def may_use_kept_total(statement):
    """Whether any statement reads or writes state that could hold a total between requests.

    PostgreSQL only accepts a new setting whose name contains a dot. The name
    must be a literal without one, whatever the case, verb or position.
    """
    code = TOKEN.sub(lambda match: ' ' if match.lastgroup == 'comment' else match[0], statement).lower()
    return ('table_total' in code or '__honua_total_basis' in code or
            CUSTOM_SET.search(code) is not None or SETTINGS_CATALOG.search(code) is not None or
            any(not BUILTIN_SETTING.match(code, call.end()) for call in SETTING_CALL.finditer(code)) or
            any(match[1] != 'honua_exact_total' for match in TOTALS_RELATION.finditer(code)))


def whole_table_count(statement, sources):
    """The table that a statement counts without a filter, or None.

    The count must be the statement or the total column of a page. One that is
    only a fallback for something else does not show that PostgreSQL scanned.
    """
    sql = one_line(statement).removesuffix(';')
    for source in sorted(sources):
        table = '"{}"."{}"'.format(*source)
        count = f'SELECT COUNT(*)::bigint FROM {table}'
        if source in COUNTING_COLUMNS:
            sql = aggregate_skipping_count(table, COUNTING_COLUMNS[source]).sub(count, sql)
        if re.fullmatch(r'SELECT(?: ALL)?(?: /\* honua:[\w-]+ \*/)? COUNT\(\*\)(?:::bigint)?(?: AS "?\w+"?)? FROM '
                        + re.escape(table), sql, re.IGNORECASE):
            return source
        embedded = [f', ({count}) AS {MATCHED_TOTAL}', f'{EXACT_TOTAL_START}{count})']
        row = re.search(r', CASE WHEN ROW_NUMBER\(\) OVER \(\) = \$\d+ THEN \(', sql)
        if row:
            embedded.append(f'{row[0]}{count}) ELSE 0 END AS {MATCHED_TOTAL}')
        if any(replace_once(sql, fragment, fragment) for fragment in embedded):
            return source
    return None


def reads_unfiltered_page(statement, tokens):
    sql = one_line(statement)
    return (('word', 'honua_exact_total') in tokens or
            UNFILTERED_PAGE.search(sql) is not None or
            any(tokens[-len(page):] == page and sql.endswith(suffixes) for page, suffixes in HONUA_SEEK_LAYOUTS))


# A page without a total also reads one row more than it returns, to tell whether
# another page follows. Later pages then encode only the returned rows. This is
# the server source's text: the row limit binds first and moves every other bind.
SERVED_ROWS = 'CASE WHEN pg_catalog.row_number() OVER served <= $1 THEN '
SERVED_WINDOW = ' WINDOW served AS (ORDER BY page_source."__honua_page_order_0" ASC ROWS UNBOUNDED PRECEDING)'


def unwrap_served_rows(sql):
    """Return the page inside the pinned served-row guard, with its own bind numbers. Other SQL stays as it is."""
    if SERVED_WINDOW not in sql:
        return sql
    page = sql
    for fragment, inner in ((f'AS objectid, {SERVED_ROWS}', 'AS objectid, '), (f' END AS geometry, {SERVED_ROWS}', ' AS geometry, '),
                            (' END AS attributes,', ' AS attributes,'), (SERVED_WINDOW, '')):
        page = replace_once(page, fragment, inner)
        if page is None:
            raise ValueError('Unexpected Honua served-row guard')
    if 1 in binds(page):
        raise ValueError('Unexpected Honua served-row guard')
    return BIND.sub(lambda match: f"${int(match['bind']) - 1}" if match['bind'] else match[0], page)


def is_plain_page(sql):
    """Whether this is a pinned unfiltered page, with its pinned outer columns and binds, and no total."""
    ends = [suffix for _, suffixes in HONUA_SEEK_LAYOUTS for suffix in suffixes if sql.endswith(suffix)]
    page = UNFILTERED_PAGE.search(sql)
    if page and page.end() == len(sql) and page.groups() in (('12', None), ('12', '13')):
        ends.append(page[0])
    return bool(ends) and is_pinned_point_projection(sql.removesuffix(ends[0]))


def page_supplies_total(statement, sources):
    """Whether one unfiltered page counts the table for its own total column. None when the statement is no page.

    The page must have the pinned source and outer columns. An unused count
    beside a constant or renamed total is rejected, as in a feature campaign.
    """
    sql = unwrap_served_rows(one_line(statement))
    tokens = query_tokens(sql)
    has_total = any(value == MATCHED_TOTAL for _, value in tokens)
    if not has_total and not reads_unfiltered_page(sql, tokens):
        if query_functions(tokens) & GEOMETRY_ENCODERS and any(value in {name for _, name in sources} for _, value in tokens):
            raise ValueError('Unexpected Honua page layout')
        return None
    if SKIPPED_ROWS_OFFSET.search(sql):
        sql = fold_aggregate_skipping_count(sql, sources)
        tokens = query_tokens(sql)
    projection_relations(sql, tokens, 'baseline')
    if not has_total and not is_plain_page(sql):
        raise ValueError('Unexpected Honua page projection without a total')
    return has_total


def check_probe_request(records, sources, exact):
    """Require a pinned page, with a total that PostgreSQL counted for it or with none. Return the page sessions.

    Honua reads the page and any separate count of one request on one session.
    """
    counts = {backend for backend, statement in records if whole_table_count(statement, sources)}
    pages = [(backend, page_supplies_total(statement, sources)) for backend, statement in records]
    pages = [(backend, own_count) for backend, own_count in pages if own_count is not None]
    if not pages:
        raise ValueError('ran without a pinned source page')
    if exact and not all(own_count or backend in counts for backend, own_count in pages):
        raise ValueError('returned a total without a source count on the session of its page')
    if not exact and any(own_count for _, own_count in pages):
        raise ValueError('read a total that the count policy leaves out')
    return {backend for backend, _ in pages}


def validate_total_probe(trace, run, routes, requests):
    """Check every probe request of one run. routes maps each route to whether its responses hold an exact total.

    With a total, each request needs a source count for its own page, and one
    database session must answer the route at least twice. Without one, each
    request needs a page that carries no total. Neither may use a kept total.
    """
    marks = list(PROBE_MARK.finditer(trace))
    expected = [(route, number) for route in routes for number in range(1, requests + 1)]
    if not routes or requests < 2 or [(m['route'], int(m['number'])) for m in marks] != [*expected, (PROBE_END, 0)]:
        raise ValueError('Table total probe log does not hold every planned request')
    if {mark['run'] for mark in marks} != {run}:
        raise ValueError('Table total probe log belongs to another run')
    if any(may_use_kept_total(statement) for statement in executed_statements(trace)):
        raise ValueError(REUSE_NOT_ALLOWED)
    sources = {('public', 'bench_points')}
    sessions = {route: Counter() for route, exact in routes.items() if exact}
    for (route, number), start, end in zip(expected, marks, marks[1:], strict=False):
        records = list(executed_records(trace[start.end():end.start()]))
        try:
            answered = check_probe_request(records, sources, routes[route])
            if routes[route]:
                sessions[route].update(answered)
        except ValueError as exc:
            raise ValueError(f'{route} request {number}: {exc}') from exc
    for route, answered in sessions.items():
        if max(answered.values()) < 2:
            raise ValueError(f'No database session answered {route} twice')


NUMERIC_BIND = re.compile(r"(\$\d+ = )('-?\d+(?:\.\d+)?'|NULL|'(?:[^']|'')*')")
DURATION = re.compile(r'LOG:\s+duration: (\d+\.\d+ ms)  ')
TIMESTAMP = re.compile(r'\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d+ [A-Z]{1,5} \[\d+\] ')
REDACTED = 'LOG:  [redacted]'


def known_probe_statement(statement, sources):
    """Return the text of a pinned page, a pinned count or the pinned planning of one, or None for anything else."""
    sql = one_line(statement)
    try:
        if (page_supplies_total(statement, sources) is not None or
                count_planning_kind(statement, query_tokens(statement) or [('', '')], sources, 'baseline') is not None):
            return statement
    except ValueError:
        return None
    if source := whole_table_count(statement, sources):
        table = '"{}"."{}"'.format(*source)
        # Other spellings of the plain count can hold any alias, so log its pinned form.
        skipping = aggregate_skipping_count(table, COUNTING_COLUMNS[source]).fullmatch(sql)
        return statement if skipping else f'SELECT COUNT(*)::bigint FROM {table}'
    return None


def redact_probe_log(trace):
    """Keep the probe marks, the pinned statements and their numeric binds. Replace every other entry.

    The result holds no text that is not on this list, so it is safe to publish.
    Redacting a redacted log changes nothing.
    """
    sources = {('public', 'bench_points')}
    entries = []
    for line in trace.splitlines():
        if HEADER.match(line) or not entries:
            entries.append([line])
        else:
            entries[-1].append(line)
    kept, previous = [], None
    for entry in entries:
        text = '\n'.join(entry)
        header = TIMESTAMP.match(text)
        if not header:
            previous = None
            kept.append(REDACTED)
            continue
        mark = PROBE_MARK.fullmatch(text)
        records = list(executed_records(text))
        duration = DURATION.match(text, header.end())
        statement = known_probe_statement(records[0][1], sources) if records and duration else None
        bound = DETAIL.match(entry[0], header.end())
        if mark:
            body = f"LOG:  geobench table total probe run {mark['run']} {mark['route']} request {mark['number']}"
        elif statement:
            body = f'LOG:  duration: {duration[1]}  execute <unnamed>: ' + statement.replace('\n', '\n\t')
        elif bound and previous == header[0].rpartition('[')[2] and len(entry) == 1:
            values = [match[1] + ("'redacted'" if match[2][0] == "'" and not re.fullmatch(r"'-?\d+(\.\d+)?'", match[2]) else match[2])
                      for match in NUMERIC_BIND.finditer(bound[1])]
            body = 'DETAIL:  Parameters: ' + ', '.join(values)
        else:
            body = REDACTED
        previous = header[0].rpartition('[')[2] if statement else None
        kept.append(header[0] + body)
    return '\n'.join(kept) + '\n'


def projection_relations(statement, tokens, honua_profile):
    # Relation tokens alone omit comparisons, constants and bind positions.
    if honua_profile is not None:
        if ('word', 'honua_exact_total') in tokens:
            page, suffixes = EXACT_TOTAL_SEEK_LAYOUT
            projection, start, rest = statement.rpartition(' FROM (WITH honua_exact_total(')
            if (not start or tokens[-len(page):] != page or
                    ' ' + ' '.join((start + rest).split()) not in suffixes):
                raise ValueError('Unexpected Honua exact-total seek page')
            validate_total_projection(projection)
            return {('public', 'bench_points')}
        if any(value == MATCHED_TOTAL for _, value in tokens):
            count = remembered_total_sql('"public"."bench_points"')[0]
            if fold_unfiltered_page(one_line(statement), count, count, '') is None:
                raise ValueError('Unexpected Honua page with a table total')
            return {('public', 'bench_points')}
        for page, suffixes in HONUA_SEEK_LAYOUTS:
            if tokens[-len(page):] == page and ' '.join(statement.split()).endswith(suffixes):
                # Scan the outer projection separately so nested reads there
                # never inherit the exemption, even for the same relation.
                return relations(tokens[:-len(page)]) | relations(query_tokens(HONUA_PAGE_SELECT))
    return relations(tokens)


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


def validate_source_trace(trace, honua_profile=None, allowed_tables=None, require_counts=True, *,
                          required_tables=(), unfiltered_totals=None, wms=False, gsr=False):
    """Check every executed source read of one server. honua_profile is None for the other server.

    Only the cache-assisted profiles may use a total remembered on the session.
    Honua must count a whole table at least once for each request in
    unfiltered_totals and for each unfiltered page in the log.
    """
    assisted = honua_profile in CACHE_ASSISTED_PROFILES
    sources = set(allowed_tables) if allowed_tables else {('public', 'bench_points')}
    source_names = {table[-1] for table in sources}
    feature_queries = source_counts = bounded_count_probes = change_feed_reads = 0
    count_capable = remembered_total_stores = 0
    skipping_counts = count_capable_skipping = 0
    count_planning = Counter()
    native_points = False
    observed = set()
    missing = set(required_tables)
    whole_counts = Counter()
    unfiltered_pages = Counter()
    # Tables counted on each session since it last stored their total.
    counted = {}
    stored = set()
    source_oids = {match['oid']: ('public', match['table']) for match in SOURCE_OID.finditer(trace)}
    for backend, statement, detail in executed_records_with_binds(trace):
        tokens = query_tokens(statement)
        if honua_profile is not None and not assisted and may_use_kept_total(statement):
            raise ValueError(REUSE_NOT_ALLOWED)
        planning = count_planning_kind(statement, tokens, sources, honua_profile) if tokens else None
        if planning:
            count_planning[planning] += 1
            continue
        if not tokens or tokens[0] != ('word', 'select'):
            if assisted and may_use_kept_total(statement):
                raise ValueError('Unexpected Honua remembered table total')
            continue
        if honua_profile is not None and ' '.join(statement.split()) == STORE_REMEMBERED_TOTAL:
            # A session command over the catalog. It reads no feature storage. The
            # server sends it only after a statement on the same session counted.
            bound = STORED_TOTAL.fullmatch(detail)
            table = source_oids.get(bound['oid']) if bound else None
            if table is None or bound['pid'] != backend:
                raise ValueError('Stored table total without a known table and database session')
            if table not in counted.get(backend, ()):
                raise ValueError('Stored table total without an earlier count of its table on its database session')
            # A lookup in the same snapshot would have returned the first total, so nothing shows a second scan.
            if (backend, table, bound['snapshot']) in stored:
                raise ValueError('Stored table total twice in one database snapshot')
            stored.add((backend, table, bound['snapshot']))
            counted[backend].remove(table)
            remembered_total_stores += 1
            continue
        remembered = mentions_remembered_total(statement, tokens, source_names)
        if remembered and honua_profile is None:
            raise ValueError('Unexpected Honua remembered table total')
        skipping = skips_aggregate(statement, tokens, source_names, honua_profile)
        if skipping:
            if honua_profile is None:
                raise ValueError('Unexpected Honua aggregate-skipping count')
            # This also folds a remembered total around the scan.
            statement = fold_aggregate_skipping_count(statement, sources)
            tokens = query_tokens(statement)
        elif remembered:
            statement = fold_remembered_total(statement, sources)
            tokens = query_tokens(statement)
        if assisted and may_use_kept_total(statement):
            raise ValueError('Unexpected Honua remembered table total')
        if (honua_profile is not None and 'current_setting' in query_functions(tokens) and
                any(value in source_names for _, value in tokens)):
            raise ValueError('Unexpected session setting in a Honua source read')
        if (honua_profile is not None and any(value in source_names for _, value in tokens) and
                calls_foreign_function(statement)):
            raise ValueError('Unexpected function in a Honua source read')
        if CACHE_ASSISTED_PROFILES.get(honua_profile, honua_profile) == 'automatic-bounded' and statement.startswith(HONUA_TOTAL_TAG):
            validate_first_page(statement, wms=wms)
            tables = {('public', 'bench_points')}
        else:
            tables = projection_relations(statement, tokens, honua_profile)
        if honua_profile is not None and statement.startswith(ORDERED_TAGS) and not tables <= sources:
            raise ValueError('Ordered viewport source outside the selected corpus')
        if HONUA_CHANGE_FEED in tables and not (tables & sources):
            change_feed_reads += 1
            continue
        if any(table[-1] == 'features' or (table[-1] in source_names and table not in sources) for table in tables):
            raise ValueError(f'Unexpected feature storage in SQL trace: {sorted(tables)}')
        functions = query_functions(tokens)
        native_point = gsr and honua_profile is not None and honua_gsr_point(statement, tokens)
        native_points |= native_point
        if native_point or functions & GEOMETRY_ENCODERS:
            if not tables or not tables <= sources:
                raise ValueError(f'Feature projection did not read only allowed source tables: {sorted(tables)}')
            feature_queries += 1
            observed.update(tables)
            # A nested count can mention another layer without projecting its geometry.
            if len(tables) == 1:
                missing.difference_update(tables)
        counts_source = 'count' in functions and tables and tables <= sources
        if honua_profile is not None:
            whole = whole_table_count(statement, sources)
            if whole:
                whole_counts[whole] += 1
                counted.setdefault(backend, set()).add(whole)
            if reads_unfiltered_page(statement, tokens):
                unfiltered_pages[('public', 'bench_points')] += 1
        if remembered:
            count_capable += 1
            count_capable_skipping += skipping
        elif skipping:
            skipping_counts += 1
        elif counts_source:
            source_counts += 1
            if any(value == 'gt_limited_' for _, value in tokens):
                bounded_count_probes += 1
    if not require_counts and not feature_queries:
        raise ValueError('SQL trace requires executed source feature projections')
    scanned = source_counts or skipping_counts or remembered_total_stores
    if not feature_queries or (require_counts and not (scanned or count_capable)):
        raise ValueError('SQL trace requires executed source feature projections and source counts')
    if require_counts and not scanned:
        # Every total could have come from the session. Nothing shows a scan.
        raise ValueError('SQL trace requires a plain source count or a stored total')
    if require_counts and honua_profile is not None:
        for table, pages in (Counter(unfiltered_totals or {}) | unfiltered_pages).items():
            if whole_counts[table] < pages:
                raise ValueError(f'SQL trace has fewer whole-table counts than unfiltered total requests for {".".join(table)}')
    if missing:
        raise ValueError(f'Missing executed feature projections for requested sources: {sorted(missing)}')
    result = {'feature_queries': feature_queries, 'source_count_queries': source_counts,
              'feature_relations': sorted('.'.join(table) for table in observed),
              'scope': 'Executed geometry-encoding SELECT statements in the pinned source-backed profiles'}
    if native_points:
        result['scope'] = 'Executed source feature SELECT statements including native PostgreSQL point projections'
    if bounded_count_probes:
        result['bounded_count_probes'] = bounded_count_probes
    if count_capable or remembered_total_stores:
        result['count_capable_queries'] = count_capable
        result['remembered_total_stores'] = remembered_total_stores
        result['remembered_total_resolution'] = REMEMBERED_TOTAL_RESOLUTION
    if skipping_counts or count_capable_skipping:
        result['aggregate_skipping_count_queries'] = skipping_counts
        result['count_capable_aggregate_skipping_queries'] = count_capable_skipping
    if count_planning:
        result['count_plan_probes'] = count_planning['plan']
        result['count_index_lookups'] = count_planning['index']
    if change_feed_reads:
        result['background_change_feed_reads'] = change_feed_reads
    plans, parallel = source_plan_shapes(trace)
    if plans:
        # Diagnostic only: a parallel plan for a bounded page is a startup cost to explain.
        result['source_plans'] = plans
        result['parallel_source_plans'] = parallel
    if honua_profile is not None:
        result['planner_profile'] = validate_honua_planner_profile(
            trace, honua_profile, wms=wms, nonpoint=sources <= NONPOINT_SOURCES, gsr=gsr)
    return result
