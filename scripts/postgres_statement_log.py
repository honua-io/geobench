"""Read the statements that PostgreSQL logged, and the tokens, relations and functions of each."""
import re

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


def raise_log(message):
    """A statement that writes one line to the server log, whichever session runs it."""
    return f"DO $$ BEGIN RAISE LOG '%', {message}; END $$"
