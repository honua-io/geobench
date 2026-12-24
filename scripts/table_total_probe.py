"""Check and redact the log of the requests that prove Honua counts every table total."""
import re
from collections import Counter

from honua_page_sql import HONUA_SEEK_LAYOUTS, MATCHED_TOTAL, is_pinned_point_projection
from honua_table_totals import (
    BIND,
    COUNTING_COLUMNS,
    REUSE_NOT_ALLOWED,
    SKIPPED_ROWS_OFFSET,
    UNFILTERED_PAGE,
    aggregate_skipping_count,
    binds,
    count_planning_kind,
    fold_aggregate_skipping_count,
    may_use_kept_total,
    projection_relations,
    reads_unfiltered_page,
    replace_once,
    whole_table_count,
)
from postgres_statement_log import (
    DETAIL,
    GEOMETRY_ENCODERS,
    HEADER,
    executed_records,
    executed_statements,
    one_line,
    query_functions,
    query_tokens,
)

PROBE_MARK = re.compile(rf'{HEADER.pattern}LOG:\s+geobench table total probe run (?P<run>[0-9a-f]{{32}}) (?P<route>[\w-]+/[\w-]+) request (?P<number>\d+)$', re.MULTILINE)
PROBE_END = 'end/end'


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
