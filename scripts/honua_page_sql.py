"""Pinned SQL of the feature pages that Honua reads from the source tables."""
import hashlib
import re

from postgres_statement_log import (
    TOKEN,
    one_line,
    query_functions,
    query_tokens,
    relations,
)

ORDERED_COLUMNS = {
    'bench_parcels': '"area_sqm", "assessed_value"',
    'bench_roads': '"length_m", "speed_limit_kph"',
    'bench_admin_boundaries': '"area_sqkm", "population"',
}
NONPOINT_SOURCES = {('public', name) for name in ORDERED_COLUMNS}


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
            hashlib.sha256(geometry.encode()).hexdigest() in POINT_GEOMETRY and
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
SUMMED_ORDINATES_GEOMETRY = {
    # One sum of every ordinate and measure is multiplied by zero, for points as well.
    '3251b4b6bab669064802527dc44ec9523deb288a1d2a07b1365d536ad8578935',  # native
}
POINT_GEOMETRY = (ORIGINAL_GEOMETRY | SENTINEL_GEOMETRY | SHARED_BOUNDS_GEOMETRY | OVERFLOW_SAFE_GEOMETRY |
                  SUMMED_ORDINATES_GEOMETRY)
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
