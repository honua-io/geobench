import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from feature_sql_evidence import validate_source_trace


def execution(sql, pid=42, phase='execute _auto0'):
    return f'2026-12-16 12:00:00 UTC [{pid}] LOG: duration: 1.0 ms {phase}: {sql}\n'


def one_line(sql):
    return ' '.join(sql.split())


SETTING = ("SELECT CASE WHEN pg_catalog.current_setting('plan_cache_mode') = 'auto' "
           "THEN pg_catalog.set_config('plan_cache_mode', 'force_custom_plan', true) END")
TAG = 'SELECT ALL /* honua:custom-ordered-viewport */'
COUNT = (f'{TAG} COUNT(*)::bigint FROM "public"."bench_parcels" '
         'WHERE (ST_Intersects("geom"::geometry, ST_MakeEnvelope($1, $2, $3, $4, 4326)))')
SERIAL_WORKERS = ", pg_catalog.set_config('max_parallel_workers_per_gather', '0', true)"
JIT_OFF = ", pg_catalog.set_config('jit', 'off', true)"
SERIAL_SETTING = SETTING + SERIAL_WORKERS + JIT_OFF
SERIAL_TAG = 'SELECT ALL /* honua:serial-ordered-viewport-count */'
SERIAL_COUNT = COUNT.replace(TAG, SERIAL_TAG)
SERIAL_PAGE_TAG = 'SELECT ALL /* honua:serial-ordered-viewport-page */'
INSIDE_COUNT = one_line('''
    SELECT ALL /* honua:custom-ordered-viewport */ COUNT(*)::bigint FROM "public"."bench_parcels"
    WHERE (("geom"::geometry @ ST_MakeEnvelope($5, $6, $7, $8, 4326)
    AND ST_SRID("geom"::geometry) = 4326 AND NOT ST_IsEmpty("geom"::geometry)
    AND CASE GeometryType("geom"::geometry)
    WHEN 'LINESTRING' THEN ST_Length("geom"::geometry) WHEN 'MULTILINESTRING' THEN ST_Length("geom"::geometry)
    WHEN 'POLYGON' THEN ST_Perimeter("geom"::geometry) WHEN 'MULTIPOLYGON' THEN ST_Perimeter("geom"::geometry)
    ELSE 'Infinity'::float8 END < 'Infinity'::float8)
    OR ST_Intersects("geom"::geometry, ST_MakeEnvelope($1, $2, $3, $4, 4326)))
''')
OVERLAP_COUNT = one_line('''
    SELECT ALL /* honua:custom-ordered-viewport */ COUNT(*)::bigint FROM "public"."bench_parcels"
    WHERE (("geom"::geometry && ST_MakeEnvelope($1, $2, $3, $4, 4326)
    AND CASE WHEN "geom"::geometry @ ST_MakeEnvelope($5, $6, $7, $8, 4326)
    AND ST_SRID("geom"::geometry) = 4326 THEN CASE GeometryType("geom"::geometry)
    WHEN 'LINESTRING' THEN ST_Length("geom"::geometry) WHEN 'MULTILINESTRING' THEN ST_Length("geom"::geometry)
    WHEN 'POLYGON' THEN ST_Perimeter("geom"::geometry) WHEN 'MULTIPOLYGON' THEN ST_Perimeter("geom"::geometry)
    ELSE 'Infinity'::float8 END < 'Infinity'::float8 ELSE FALSE END)
    OR ST_Intersects("geom"::geometry, ST_MakeEnvelope($1, $2, $3, $4, 4326)))
''')
# Outer SELECT lists from the v2 source-query diagnostics. Expand the repeated
# type checks and the two Web Mercator point cases without copying whole logs.
NATIVE = one_line('''
    "id"::bigint AS objectid, ST_AsBinary(CASE WHEN CASE ST_GeometryType("geom"::geometry)
    WHEN 'ST_Point' THEN COALESCE((ST_X("geom"::geometry) + ST_Y("geom"::geometry) +
    COALESCE(ST_Z("geom"::geometry), 0) + COALESCE(ST_M("geom"::geometry), 0)) * 0, 0) = 0
    ELSE COALESCE((ST_3DPerimeter("geom"::geometry) + ST_3DLength("geom"::geometry) +
    ST_XMin("geom"::geometry) + ST_XMax("geom"::geometry) + ST_YMin("geom"::geometry) +
    ST_YMax("geom"::geometry) + ST_ZMin("geom"::geometry) + ST_ZMax("geom"::geometry) +
    CASE ST_GeometryType("geom"::geometry) WHEN 'ST_MultiPoint' THEN ST_X(ST_Centroid("geom"::geometry))
    + ST_Y(ST_Centroid("geom"::geometry)) ELSE 0 END) * 0, 0) = 0 END THEN "geom"::geometry END)
''')
POINT = one_line('''
    CASE ST_Zmflag({g})
    WHEN 0 THEN ST_SetSRID(ST_MakePoint(ST_X({g}), LEAST(GREATEST(ST_Y({g}), -85.0511287798066), 85.0511287798066)), 4326)
    WHEN 1 THEN ST_SetSRID(ST_MakePointM(ST_X({g}), LEAST(GREATEST(ST_Y({g}), -85.0511287798066), 85.0511287798066), ST_M({g})), 4326)
    WHEN 2 THEN ST_SetSRID(ST_MakePoint(ST_X({g}), LEAST(GREATEST(ST_Y({g}), -85.0511287798066), 85.0511287798066), ST_Z({g})), 4326)
    ELSE ST_SetSRID(ST_MakePoint(ST_X({g}), LEAST(GREATEST(ST_Y({g}), -85.0511287798066), 85.0511287798066), ST_Z({g}), ST_M({g})), 4326) END
''')
MERCATOR = NATIVE.removesuffix('"geom"::geometry END)') + one_line('''
    ST_Transform(CASE ST_GeometryType("geom"::geometry) WHEN 'ST_Point' THEN {point}
    WHEN 'ST_MultiPoint' THEN (SELECT ST_Multi(ST_Collect({part})) FROM ST_Dump("geom"::geometry) AS pt)
    ELSE ST_ClipByBox2D("geom"::geometry, ST_MakeEnvelope(-180, -85.0511287798066, 180, 85.0511287798066, 4326)) END, 3857) END)
''').format(point=POINT.format(g='"geom"::geometry'), part=POINT.format(g='pt.geom'))
FIELDS = ['id', 'feature_name', 'category', 'status', 'priority', 'assessed_value', 'country_code', 'description']
TYPES = ', '.join(f"'pg_catalog.{t}'::pg_catalog.regtype" for t in ('text', 'varchar', 'bpchar', 'bool', 'int2', 'int4', 'int8'))
ATTRIBUTES = ('((jsonb_build_object($1::text, "area_sqm", $2::text, "created_at", $3::text, "updated_at"))' +
              ''.join(f''' || CASE WHEN pg_catalog.pg_typeof("{field}") OPERATOR(pg_catalog.=) ANY (ARRAY[ {TYPES}]) '''
                      f'''THEN '{{}}'::jsonb ELSE jsonb_build_object(${position}::text, "{field}") END'''
                      for position, field in enumerate(FIELDS, 4)) +
              ') AS attributes' +
              ''.join(f', "{field}" AS __honua_native_attribute_{i}' for i, field in enumerate(FIELDS)))
PAGE = (f'{TAG} {NATIVE} AS geometry, {ATTRIBUTES} '
        'FROM (SELECT "id", "geom", "feature_name", "category", "status", "priority", "area_sqm", '
        '"assessed_value", "created_at", "updated_at", "country_code", "description", "id" AS "__honua_page_order_0" '
        'FROM "public"."bench_parcels" WHERE (ST_Intersects("geom"::geometry, ST_MakeEnvelope($12, $13, $14, $15, 4326))) '
        'ORDER BY "__honua_page_order_0" ASC LIMIT $16 OFFSET $17) AS page_source '
        'ORDER BY page_source."__honua_page_order_0" ASC')
LEGACY = execution(COUNT.replace(TAG, 'SELECT')) + execution(PAGE.replace(TAG, 'SELECT'))
SOURCES = [('bench_parcels', 'area_sqm', 'assessed_value'),
           ('bench_roads', 'length_m', 'speed_limit_kph'),
           ('bench_admin_boundaries', 'area_sqkm', 'population')]


def with_sentinel(projection):
    return (projection.replace('ST_AsBinary(', 'COALESCE(ST_AsBinary(')
            + """, CASE WHEN "geom" IS NOT NULL THEN ''::bytea END)""")


# Prepared statements from mapped, ordered pages on the three complex schemas.
# The 1,000-row counted stream shares a box. A direct 1,001-row stream does not.
SHARED_CHECK = one_line('''
    (SELECT COALESCE((ST_3DPerimeter(checked.shape) + ST_3DLength(checked.shape) +
    ST_XMin(checked.bounds) + ST_XMax(checked.bounds) + ST_YMin(checked.bounds) +
    ST_YMax(checked.bounds) + ST_ZMin(checked.bounds) + ST_ZMax(checked.bounds) +
    CASE ST_GeometryType(checked.shape) WHEN 'ST_MultiPoint' THEN ST_X(ST_Centroid(checked.shape))
    + ST_Y(ST_Centroid(checked.shape)) ELSE 0 END) * 0, 0) = 0
    FROM (SELECT "geom"::geometry AS shape, "geom"::geometry::box3d AS bounds OFFSET 0) AS checked)
''')
NONPOINT_CHECK = NATIVE.split(' ELSE ', 1)[1].split(' END THEN ', 1)[0]
POINT_CHECK = NATIVE.split(' THEN ', 1)[1].split(' ELSE ', 1)[0]
SAFE_POINT_CHECK = one_line('''
    COALESCE(ST_X("geom"::geometry) * 0 + ST_Y("geom"::geometry) * 0
    + COALESCE(ST_Z("geom"::geometry), 0) * 0 + COALESCE(ST_M("geom"::geometry), 0) * 0, 0) = 0
''')
SAFE_NONPOINT_CHECK = one_line('''
    COALESCE(ST_3DPerimeter({g}) * 0 + ST_3DLength({g}) * 0 +
    ST_XMin({b}) * 0 + ST_XMax({b}) * 0 + ST_YMin({b}) * 0 +
    ST_YMax({b}) * 0 + ST_ZMin({b}) * 0 + ST_ZMax({b}) * 0 +
    CASE ST_GeometryType({g}) WHEN 'ST_MultiPoint' THEN ST_X(ST_Centroid({g})) * 0
    + ST_Y(ST_Centroid({g})) * 0 ELSE 0 END, 0) = 0
''')
FIELD_TYPES = ', '.join(f'pg_catalog.pg_typeof((NULL::"public"."bench_parcels")."{field}")' for field in FIELDS)
TYPED_ATTRIBUTES = (f'CASE WHEN (SELECT ARRAY[{FIELD_TYPES}] OPERATOR(pg_catalog.<@) ARRAY[ {TYPES}]) '
                    'THEN (jsonb_build_object($1::text, "area_sqm", $2::text, "created_at", $3::text, "updated_at")) '
                    'ELSE ' + ATTRIBUTES.replace(' AS attributes', ' END AS attributes'))


def overflow_safe_projection(projection, shared):
    if shared:
        check = SAFE_NONPOINT_CHECK.format(g='checked.shape', b='checked.bounds')
        check = f'(SELECT {check} FROM (SELECT "geom"::geometry AS shape, "geom"::geometry::box3d AS bounds OFFSET 0) AS checked)'
    else:
        check = SAFE_NONPOINT_CHECK.format(g='"geom"::geometry', b='"geom"::geometry')
    return with_sentinel(projection.replace(POINT_CHECK, SAFE_POINT_CHECK).replace(NONPOINT_CHECK, check))


def planner(trace, source='bench_parcels', profile='automatic-bounded', **options):
    return validate_source_trace(trace, profile, {('public', source)}, **options)['planner_profile']


class OrderedViewportTests(unittest.TestCase):
    def test_typed_pages_match_the_source_and_both_bounded_geometry_plans(self):
        for source, first, second in SOURCES:
            for projection in (NATIVE, MERCATOR):
                for plan, geometry in (
                    ('direct', with_sentinel(projection)),
                    ('shared', with_sentinel(projection.replace(NONPOINT_CHECK, SHARED_CHECK))),
                    ('safe-direct', overflow_safe_projection(projection, False)),
                    ('safe-shared', overflow_safe_projection(projection, True)),
                ):
                    page = PAGE.replace(NATIVE, geometry).replace(ATTRIBUTES, TYPED_ATTRIBUTES)
                    page = page.replace('area_sqm', first).replace('assessed_value', second)
                    for setting, tag in ((SETTING, TAG), (SERIAL_SETTING, SERIAL_PAGE_TAG)):
                        trace = execution(SETTING) + execution(COUNT) + execution(setting) + execution(page.replace(TAG, tag))
                        with self.subTest(table=source, mercator=projection == MERCATOR, plan=plan, tag=tag):
                            summary = planner(trace.replace('bench_parcels', source), source)
                            self.assertEqual(1, summary['scoped_feature_queries'])

    def test_overflow_safe_pages_require_each_guard_and_typed_attributes(self):
        for shared in (False, True):
            page = PAGE.replace(NATIVE, overflow_safe_projection(NATIVE, shared)).replace(ATTRIBUTES, TYPED_ATTRIBUTES)
            for before, after in ((SAFE_POINT_CHECK, POINT_CHECK), (' * 0', ''),
                                  ('ST_YMax', 'ST_XMax'), ('END, 0) = 0', 'END, 1) = 0'),
                                  (TYPED_ATTRIBUTES, ATTRIBUTES)):
                with self.subTest(shared=shared, change=before[:30]), self.assertRaisesRegex(ValueError, 'projection'):
                    planner(execution(SETTING) + execution(COUNT) + execution(SETTING) + execution(page.replace(before, after, 1)))

    def test_typed_pages_reject_altered_bounds_fallback_or_record_type(self):
        shared = with_sentinel(NATIVE.replace(NONPOINT_CHECK, SHARED_CHECK))
        page = PAGE.replace(NATIVE, shared).replace(ATTRIBUTES, TYPED_ATTRIBUTES)
        for before, after in (('ST_ZMax(checked.bounds)', 'ST_YMax(checked.bounds)'),
                              ('AS bounds OFFSET 0', 'AS bounds OFFSET 1'),
                              ('::box3d', '::box2d'),
                              ('NULL::"public"."bench_parcels"', 'NULL::"public"."bench_roads"'),
                              ('OPERATOR(pg_catalog.<@)', 'OPERATOR(pg_catalog.@>)'),
                              ('$3::text', '$2::text'), ('$11::text', '$1::text'),
                              ('LIMIT $16', 'LIMIT $17'), (TYPED_ATTRIBUTES, ATTRIBUTES),
                              (shared, NATIVE)):
            with self.subTest(change=after[:70]), self.assertRaises(ValueError):
                planner(execution(SETTING) + execution(COUNT) + execution(SETTING) + execution(page.replace(before, after, 1)))

    def test_ordered_pages_distinguish_omitted_geometry_from_null(self):
        for projection in (NATIVE, MERCATOR):
            page = PAGE.replace(NATIVE, with_sentinel(projection))
            for setting, tag in ((SETTING, TAG), (SERIAL_SETTING, SERIAL_PAGE_TAG)):
                trace = LEGACY + execution(setting) + execution(page.replace(TAG, tag))
                with self.subTest(tag=tag, transformed=projection == MERCATOR):
                    self.assertEqual(1, planner(trace)['scoped_feature_queries'])
                    for before, after in (('IS NOT NULL', 'IS NULL'), ("''::bytea", "'0'::bytea"),
                                          ('"geom" IS NOT NULL', '"id" IS NOT NULL'),
                                          ('COALESCE(ST_AsBinary(', 'COALESCE(NULL, ST_AsBinary(')):
                        with self.subTest(change=after), self.assertRaisesRegex(ValueError, 'geometry projection'):
                            planner(trace.replace(before, after))

    def test_counts_and_pages_can_be_scoped_independently_on_interleaved_backends(self):
        pair = execution(SETTING, 42) + execution(SETTING, 99) + execution('SELECT 1', 73)
        pair += execution(PAGE, 99) + execution(COUNT, 42)
        mixed = execution(SERIAL_SETTING, 74) + pair + execution(SERIAL_COUNT, 74)
        for source, first, second in SOURCES:
            for trace, counts in [(LEGACY, (0, 0)), (LEGACY + pair, (1, 1)),
                                  (mixed, (2, 1)),
                                  (LEGACY + execution(SETTING) + execution(COUNT), (1, 0)),
                                  (LEGACY + execution(SETTING) + execution(PAGE), (0, 1))]:
                with self.subTest(source=source, counts=counts):
                    trace = trace.replace('area_sqm', first).replace('assessed_value', second)
                    summary = planner(trace.replace('bench_parcels', source), source)
                    self.assertEqual(counts, (summary['scoped_count_queries'], summary['scoped_feature_queries']))

    def test_input_and_output_transforms_and_unfiltered_gsr_pages(self):
        transformed = (execution(SETTING) + execution(COUNT) + execution(SETTING) + execution(PAGE))
        transformed = transformed.replace('ST_MakeEnvelope(', 'ST_Transform(ST_MakeEnvelope(')
        transformed = transformed.replace('4326)', '3857), 4326)')
        self.assertEqual(1, planner(transformed, profile='baseline')['scoped_count_queries'])
        serial = transformed.replace(SETTING, SERIAL_SETTING, 1).replace(TAG, SERIAL_TAG, 1)
        self.assertEqual(1, planner(serial)['scoped_count_queries'])
        page = PAGE.replace(NATIVE, MERCATOR)
        self.assertEqual(1, planner(execution(SETTING) + execution(page),
                                    gsr=True, require_counts=False)['scoped_feature_queries'])
        filtered = page.replace('WHERE (', 'WHERE (TRUE) AND (')
        planner(execution(filtered.replace(TAG, 'SELECT')), gsr=True, require_counts=False)
        for setting, tag in ((SETTING, TAG), (SERIAL_SETTING, SERIAL_PAGE_TAG)):
            trace = execution(setting) + execution(filtered.replace(TAG, tag))
            self.assertEqual(1, planner(trace, gsr=True, require_counts=False)['scoped_feature_queries'])
            with self.assertRaises(ValueError):
                planner(LEGACY + trace)
            for before, after in (('(TRUE)', '(FALSE)'), (' AND (ST_', ' OR (ST_'),
                                  ('(TRUE)', '(TRUE) AND ("id" > 1)'), ('ASC', 'DESC'),
                                  ('LIMIT $16', 'LIMIT $17'), ('"id"::bigint', '1::bigint')):
                with self.subTest(tag=tag, change=after), self.assertRaises(ValueError):
                    planner(trace.replace(before, after), gsr=True, require_counts=False)

    def test_serial_pages_require_their_own_policy_and_exact_query(self):
        page = PAGE.replace(TAG, SERIAL_PAGE_TAG)
        trace = LEGACY + execution(SERIAL_SETTING) + execution(page)
        for profile in ('automatic-bounded', 'serial-reads'):
            self.assertEqual(1, planner(trace, profile=profile)['scoped_feature_queries'])
        for profile in ('baseline', 'serial-counts', 'serial-reads-counts'):
            with self.subTest(profile=profile), self.assertRaises(ValueError):
                planner(trace, profile=profile)
        for invalid in (execution(page), execution(SETTING) + execution(page),
                        execution(SERIAL_SETTING, 99) + execution(page),
                        execution(SERIAL_SETTING) + execution(COUNT.replace(TAG, SERIAL_PAGE_TAG)),
                        execution(SERIAL_SETTING) + execution(page.replace('LIMIT $16', 'LIMIT 1')),
                        execution(SERIAL_SETTING) + execution(page.replace(' ASC', ' DESC')),
                        execution(SERIAL_SETTING) + execution(page.replace('ST_Intersects', 'ST_Touches'))):
            with self.subTest(trace=invalid), self.assertRaises(ValueError):
                planner(LEGACY + invalid)
        both = trace + execution(SERIAL_SETTING) + execution(SERIAL_COUNT)
        summary = planner(both, profile='serial-reads-counts')
        self.assertEqual((1, 1), (summary['scoped_feature_queries'], summary['scoped_count_queries']))

    def test_tag_and_exact_guarded_setting_must_execute_consecutively_on_the_same_backend(self):
        for statement in (PAGE, COUNT):
            for before in ('', execution(SETTING, 99), execution(SETTING) + execution('SELECT 1'),
                           execution(SETTING, phase='bind _auto0'), execution(SETTING, phase='parse _auto0'),
                           execution(SETTING) * 2, execution(SETTING.replace('true', 'false')),
                           execution(SETTING.replace("'auto'", "'force_generic_plan'")),
                           execution(SETTING.replace('force_custom_plan', 'force_generic_plan')),
                           execution("SELECT pg_catalog.set_config('plan_cache_mode', 'force_custom_plan', true)")):
                with self.subTest(before=before, statement=statement), self.assertRaises(ValueError):
                    planner(LEGACY + before + execution(statement))
            with self.assertRaises(ValueError):
                planner(LEGACY + execution(SETTING) + execution(statement.replace(TAG, 'SELECT ALL')))

    def test_unpaired_or_nonlocal_plan_mode_changes_are_rejected_without_a_tag(self):
        for sql in (SETTING, SERIAL_SETTING, SETTING.replace('true', 'false'),
                    'SET LOCAL plan_cache_mode = force_custom_plan',
                    "SELECT set_config('plan_cache_mode', 'force_custom_plan', false)",
                    "SET SESSION plan_cache_mode = force_custom_plan", 'RESET plan_cache_mode'):
            with self.subTest(sql=sql), self.assertRaises(ValueError):
                planner(LEGACY + execution(sql))
        planner(LEGACY + execution("SELECT current_setting('plan_cache_mode')"))
        planner(LEGACY + execution("SELECT 1 /* SET LOCAL plan_cache_mode = force_custom_plan */"))

    def test_tagged_count_starting_on_a_continuation_line_requires_the_selected_corpus(self):
        for setting, count in ((SETTING, COUNT), (SERIAL_SETTING, SERIAL_COUNT)):
            before = LEGACY + execution(setting)
            self.assertEqual(1, planner(before + execution('\n\t' + count))['scoped_count_queries'])
            with self.assertRaises(ValueError):
                planner(before + execution('\n\t' + count.replace('bench_parcels', 'bench_roads')))

    def test_serial_count_requires_exact_local_settings_on_the_same_backend(self):
        for before in ('', execution(SETTING), execution(SERIAL_SETTING, 99),
                       execution(SERIAL_SETTING, phase='bind _auto0'), execution(SERIAL_SETTING) * 2,
                       execution(SERIAL_SETTING) + execution('COMMIT'),
                       execution(SERIAL_SETTING) + execution('SELECT 1'),
                       execution(SERIAL_SETTING.replace("'off', true", "'off', false")),
                       execution(SERIAL_SETTING.replace("'0', true", "'0', false")),
                       execution(SERIAL_SETTING.replace("'0'", "'1'")),
                       execution(SETTING + SERIAL_WORKERS), execution(SETTING + JIT_OFF),
                       execution(SETTING + JIT_OFF + SERIAL_WORKERS)):
            with self.subTest(before=before), self.assertRaises(ValueError):
                planner(LEGACY + before + execution(SERIAL_COUNT))

    def test_contained_counts_keep_the_exact_fallback_and_backend_settings(self):
        for source in ('bench_parcels', 'bench_roads', 'bench_admin_boundaries'):
            for tag, setting in [(TAG, SETTING), (SERIAL_TAG, SERIAL_SETTING)]:
                for count in (INSIDE_COUNT, OVERLAP_COUNT):
                    trace = LEGACY + execution(setting) + execution(count.replace(TAG, tag))
                    with self.subTest(source=source, tag=tag, overlap=count == OVERLAP_COUNT):
                        summary = planner(trace.replace('bench_parcels', source), source)
                        self.assertEqual(1, summary['scoped_count_queries'])
                        self.assertEqual(0, summary['scoped_feature_queries'])

    def test_contained_counts_reject_other_sources_binds_shortcuts_or_markers(self):
        for count in (INSIDE_COUNT, OVERLAP_COUNT):
            for sql in (count.replace('bench_parcels', 'bench_points'),
                        count.replace('$5', '$1'), count.replace('$4, 4326)))', '$8, 4326)))'),
                        count.replace(' @ ', ' && '), count.replace(' = 4326', ' = 3857'),
                        count.replace('ST_Perimeter', 'ST_Area'),
                        count.replace('< ', '<= '), count.replace('ST_Intersects', 'ST_Touches'),
                        count.split(' OR ST_Intersects')[0] + ')', count + ' OR TRUE'):
                with self.subTest(sql=sql), self.assertRaises(ValueError):
                    planner(LEGACY + execution(SETTING) + execution(sql))
            for tag, setting in [(TAG, SERIAL_SETTING), (SERIAL_TAG, SETTING), (SERIAL_PAGE_TAG, SERIAL_SETTING)]:
                with self.subTest(tag=tag, overlap=count == OVERLAP_COUNT), self.assertRaises(ValueError):
                    planner(LEGACY + execution(setting) + execution(count.replace(TAG, tag)))

    def test_contained_counts_require_each_versions_complete_guard(self):
        overlap = '"geom"::geometry && ST_MakeEnvelope($1, $2, $3, $4, 4326) AND '
        for sql in (INSIDE_COUNT.replace('NOT ST_IsEmpty', 'ST_IsEmpty'),
                    OVERLAP_COUNT.replace(overlap, ''), OVERLAP_COUNT.replace(' && ', ' @ '),
                    OVERLAP_COUNT.replace('$1', '$5', 1), OVERLAP_COUNT.replace(' AND CASE', ' OR CASE'),
                    OVERLAP_COUNT.replace('ELSE FALSE', 'ELSE TRUE')):
            with self.subTest(sql=sql), self.assertRaises(ValueError):
                planner(LEGACY + execution(SETTING) + execution(sql))

    def test_serial_setting_requires_its_own_exact_count_and_never_a_page(self):
        for sql in (COUNT, PAGE, PAGE.replace(TAG, SERIAL_TAG), SERIAL_COUNT.replace(SERIAL_TAG, 'SELECT'),
                    SERIAL_COUNT.replace('COUNT(*)', 'COUNT(id)'), SERIAL_COUNT.replace('$4', '$1'),
                    SERIAL_COUNT.replace('ST_Intersects', 'ST_Touches'), SERIAL_COUNT + ' AND TRUE'):
            with self.subTest(sql=sql), self.assertRaises(ValueError):
                planner(LEGACY + execution(SERIAL_SETTING) + execution(sql))

    def test_serial_ordered_counts_respect_count_opt_out_and_other_profile_requirements(self):
        trace = LEGACY + execution(SERIAL_SETTING) + execution(SERIAL_COUNT)
        for profile in ('automatic-bounded', 'serial-counts', 'count-jit-off-serial-counts'):
            with self.subTest(profile=profile):
                self.assertEqual(1, planner(trace, profile=profile)['scoped_count_queries'])
        for profile in ('baseline', 'count-jit-off', 'serial-reads', 'serial-reads-counts'):
            with self.subTest(profile=profile), self.assertRaises(ValueError):
                planner(trace, profile=profile)
        with self.assertRaises(ValueError):
            planner(LEGACY + execution(SETTING) + execution(COUNT), profile='serial-counts')
        with self.assertRaises(ValueError):
            planner(trace.replace('bench_parcels', 'bench_points'), 'bench_points')

    def test_outer_projection_must_preserve_ids_geometry_and_attribute_binds(self):
        for original, altered in (('"id"::bigint', '0 * "id"::bigint'),
                                  ('END THEN "geom"::geometry END)', 'END THEN ST_Centroid("geom"::geometry) END)'),
                                  (NATIVE, '"id"::bigint AS objectid, ST_AsBinary(ST_Centroid("geom"::geometry))'),
                                  (ATTRIBUTES.split(' AS attributes')[0], 'NULL'),
                                  ('$11::text', '$1::text'),
                                  (NATIVE, MERCATOR.replace('END, 3857)', 'END, 4326)'))):
            field = 'attribute' if original in ATTRIBUTES and original not in NATIVE else 'ID or geometry'
            with self.subTest(altered=altered[:50]), self.assertRaisesRegex(ValueError, field):
                planner(LEGACY + execution(SETTING) + execution(PAGE.replace(original, altered)))

    def test_tagged_reads_require_a_pure_source_envelope_and_ordered_page_or_exact_count(self):
        for statement in (PAGE.replace('ST_AsBinary', 'ST_Area'), PAGE.replace(' ASC', ' DESC'),
                          PAGE.replace('LIMIT $16', 'LIMIT 1'), PAGE.replace('"id" AS', '"category" AS'),
                          PAGE.replace('"category", ', ''), PAGE.replace('ST_AsBinary', 'COUNT(*), ST_AsBinary'),
                          PAGE.replace('AS attributes', 'AS distance'),
                          PAGE.replace(ATTRIBUTES, '(SELECT 1 FROM "public"."bench_parcels") AS attributes'),
                          PAGE.replace('WHERE (', 'WHERE (ST_DWithin(geom, $18, $19)) AND ('),
                          COUNT.replace('COUNT(*)', 'COUNT(id)'), COUNT.replace('bench_parcels', 'bench_roads'),
                          COUNT.replace('ST_Intersects', 'ST_Touches'), COUNT.replace('$4', '$1'),
                          PAGE.replace('WHERE (', 'WHERE (TRUE) OR ('),
                          COUNT.replace('WHERE (', 'WHERE TRUE /* (') + ' */',
                          PAGE.replace('WHERE (', 'WHERE "category" = $18 AND (')):
            with self.subTest(statement=statement), self.assertRaises(ValueError):
                planner(LEGACY + execution(SETTING) + execution(statement))

    def test_new_setting_cannot_satisfy_point_or_required_serial_evidence(self):
        trace = LEGACY + execution(SETTING) + execution(PAGE)
        with self.assertRaises(ValueError):
            planner(trace, profile='serial-reads')
        with self.assertRaises(ValueError):
            planner(trace.replace('bench_parcels', 'bench_points'), 'bench_points', profile='baseline')
