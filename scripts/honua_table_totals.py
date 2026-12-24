"""Pinned SQL of the whole-table totals that Honua counts, or can remember on a session."""
import re

from honua_page_sql import (
    EXACT_TOTAL_SEEK_LAYOUT,
    HONUA_PAGE_SELECT,
    HONUA_SEEK_LAYOUTS,
    MATCHED_TOTAL,
    is_pinned_point_projection,
    validate_total_projection,
)
from postgres_statement_log import (
    TOKEN,
    one_line,
    query_functions,
    query_tokens,
    relations,
)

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
