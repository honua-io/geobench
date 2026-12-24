import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from feature_contract import HONUA_PROFILES
from feature_evidence import report
from feature_sql_evidence import validate_honua_planner_profile, validate_source_trace
from postgres_statement_log import executed_statements


def execution(sql, pid=42, phase='execute <unnamed>'):
    return f'2026-09-29 12:00:00.000 UTC [{pid}] LOG: duration: 1.0 ms {phase}: {sql}\n'


COUNT_SETTING = "SELECT pg_catalog.set_config('jit', 'off', true)"
READ_SETTING = "SELECT set_config('max_parallel_workers_per_gather', '0', true)"
WHERE = ' FROM "public"."bench_points" WHERE ST_Intersects(geom, ST_MakeEnvelope($1,$2,$3,$4,4326))'
COUNT = 'SELECT ALL COUNT(*)' + WHERE
READ = 'SELECT ALL ST_AsBinary(geom)' + WHERE + ' ORDER BY id LIMIT 100'
COUNT_BATCH = execution(COUNT_SETTING) + execution(COUNT)
READ_BATCH = execution(READ_SETTING) + execution(READ)
SERIAL_COUNT = COUNT.replace('SELECT ALL', 'SELECT ALL /* honua:serial-source-count */')
SERIAL_COUNT_BATCH = execution(READ_SETTING) + execution(SERIAL_COUNT)
COMBINED_SETTING = COUNT_SETTING + ", pg_catalog.set_config('max_parallel_workers_per_gather', '0', true)"
COMBINED_COUNT = COUNT.replace('SELECT ALL', 'SELECT ALL /* honua:serial-jit-off-source-count */')
COMBINED_COUNT_BATCH = execution(COMBINED_SETTING) + execution(COMBINED_COUNT)
ENVELOPE = 'ST_MakeEnvelope($12, $13, $14, $15, 4326)'
INTERSECTS = f'ST_Intersects("geom"::geometry, {ENVELOPE})'
BOUND = 'ST_Intersects("geom"::geometry, $12::geometry)'
SMALL = (f'''"geom"::geometry && {ENVELOPE} AND CASE WHEN GeometryType("geom"::geometry) = 'POINT' '''
         'AND ST_SRID("geom"::geometry) = 4326 THEN ST_X("geom"::geometry) >= $12 AND ST_Y("geom"::geometry) >= $13 '
         f'AND ST_X("geom"::geometry) <= $14 AND ST_Y("geom"::geometry) <= $15 ELSE {INTERSECTS} END')


# The outer columns the server was captured sending, which bind the first eleven parameters.
CAPTURED_PAGE = ' '.join(list(executed_statements(
    (Path(__file__).parent / 'fixtures' / 'honua-remembered-totals.log').read_text()))[3].split())
POINT_COLUMNS = CAPTURED_PAGE.removeprefix('SELECT ').partition(' AS attributes, ')[0] + ' AS attributes'
NATIVE_COLUMNS = ''.join(f', "{name}" AS __honua_native_attribute_{index}' for index, name in enumerate(
    ('id', 'feature_name', 'category', 'status', 'priority', 'population', 'country_code', 'description')))


def first_page(predicate=BOUND):
    limit, offset = ('$13', '$14') if predicate == BOUND else ('$16', '$17')
    return f'''SELECT ALL /* honua:first-page-total */ {POINT_COLUMNS},
\tpage_source.__honua_matched_total{NATIVE_COLUMNS} FROM (WITH matched AS MATERIALIZED (SELECT "id" FROM "public"."bench_points" WHERE ({predicate}) LIMIT 100001)
\tSELECT "id", "geom", "feature_name", "category", "status", "priority", "temperature", "population", "created_at", "updated_at", "country_code", "description", "id" AS "__honua_page_order_0", (SELECT COUNT(*) FROM matched) AS __honua_matched_total
\tFROM "public"."bench_points" JOIN (SELECT "id" FROM matched ORDER BY "id" ASC LIMIT {limit} OFFSET {offset}) AS page_keys USING ("id")) AS page_source ORDER BY page_source."__honua_page_order_0" ASC'''


def guarded_page(predicate=BOUND, *, wms=False):
    index = 13 if predicate == BOUND else 16
    source = first_page(predicate).partition(' JOIN (SELECT "id" FROM matched')[0]
    sql = f'''{source} AS page_rows JOIN (SELECT "id" FROM matched WHERE EXISTS (
\tSELECT FROM pg_catalog.pg_index i JOIN pg_catalog.pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[0]
\tJOIN pg_catalog.pg_class r ON r.oid = i.indrelid WHERE i.indrelid = pg_catalog.to_regclass(${index})
\tAND i.indisprimary AND i.indisunique AND i.indisvalid AND i.indisready AND i.indimmediate
\tAND i.indpred IS NULL AND i.indexprs IS NULL AND i.indnkeyatts = 1 AND a.attname = ${index+1} AND a.attnotnull
\tAND a.atttypid IN ('pg_catalog.int2'::pg_catalog.regtype, 'pg_catalog.int4'::pg_catalog.regtype, 'pg_catalog.int8'::pg_catalog.regtype)
\tAND r.relkind = 'r' AND NOT r.relhassubclass AND NOT r.relrowsecurity ) ORDER BY "id" ASC LIMIT ${index+2}'''
    if wms:
        return sql + f') AS page_keys USING ("id") LIMIT ${index+3}) AS page_source ORDER BY page_source."__honua_page_order_0"'
    return sql + f' OFFSET ${index+3}) AS page_keys USING ("id") LIMIT ${index+4}) AS page_source ORDER BY page_source."__honua_page_order_0" ASC'


def tiny_point_batch():
    setting = ("SELECT pg_catalog.set_config('max_parallel_workers_per_gather', '0', true), "
               "CASE WHEN pg_catalog.current_setting('plan_cache_mode') = 'auto' "
               "THEN pg_catalog.set_config('plan_cache_mode', 'force_generic_plan', true) END")
    tag = 'SELECT ALL /* honua:tiny-point-page */'
    page = f'''{tag} ST_AsBinary("geom"::geometry) AS geometry FROM (SELECT "id", "geom", "feature_name", "category", "status", "priority", "temperature", "population", "created_at", "updated_at", "country_code", "description", "id" AS "__honua_page_order_0" FROM "public"."bench_points" WHERE ({SMALL}) ORDER BY "__honua_page_order_0" ASC LIMIT $16 OFFSET $17) AS page_source ORDER BY page_source."__honua_page_order_0" ASC'''
    return setting, tag, page


class PlannerProfileTests(unittest.TestCase):
    def test_only_the_paired_tiny_viewport_can_prefer_a_generic_plan(self):
        setting, tag, page = tiny_point_batch()
        before = execution(COMBINED_SETTING) + execution(first_page())
        scoped = execution(setting) + execution('SELECT 1', 77) + execution(page)
        result = validate_source_trace(before + scoped, 'automatic-bounded')
        self.assertEqual(2, result['planner_profile']['scoped_feature_queries'])
        for invalid in (
            execution(page), execution(setting), execution(setting) + execution(page, 77),
            execution(setting) + execution('SELECT 1') + execution(page),
            scoped.replace('force_generic_plan', 'force_custom_plan'), scoped.replace('true', 'false'),
            scoped.replace("'auto'", "'force_custom_plan'"), scoped.replace(tag, 'SELECT ALL'),
            scoped.replace('$16', '$15'), scoped.replace('ST_X', 'ST_Y'),
            scoped.replace('ST_AsBinary', 'ST_AsEWKB'),
            scoped.replace(' AS geometry', ' AS geometry, (SELECT id FROM other.records)'),
        ):
            with self.subTest(invalid=invalid[:100]), self.assertRaises(ValueError):
                validate_source_trace(before + invalid, 'automatic-bounded')
        with self.assertRaises(ValueError):
            validate_source_trace(scoped, 'baseline')

    def test_only_get_feature_info_allows_a_tiny_point_page_without_offset_or_asc(self):
        setting, _, page = tiny_point_batch()
        info = page.replace(" ASC LIMIT $16 OFFSET $17)", " LIMIT $16)").removesuffix(" ASC")
        first = execution(COMBINED_SETTING) + execution(guarded_page(SMALL, wms=True))
        scoped = execution(setting) + execution(info)
        result = validate_source_trace(first + scoped, 'automatic-bounded', wms=True)
        self.assertEqual(2, result['planner_profile']['scoped_feature_queries'])
        ordinary = execution(COMBINED_SETTING) + execution(first_page())
        with self.assertRaises(ValueError):
            validate_source_trace(ordinary + scoped, 'automatic-bounded')
        for invalid in (execution(setting) + execution(page), execution(info),
                        scoped.replace('LIMIT $16', 'LIMIT $17'), scoped.replace('ST_X', 'ST_Y'),
                        scoped.replace('LIMIT $16', 'DESC LIMIT $16'), scoped.replace('bench_points', 'other')):
            with self.subTest(invalid=invalid[-100:]), self.assertRaises(ValueError):
                validate_source_trace(first + invalid, 'automatic-bounded', wms=True)

    def test_guarded_page_only_permits_exact_primary_key_checks_and_rejoin_bounds(self):
        for predicate in (INTERSECTS, SMALL, BOUND):
            trace = execution(COMBINED_SETTING) + execution(guarded_page(predicate))
            with self.subTest(predicate=predicate):
                result = validate_source_trace(trace, 'automatic-bounded')
                self.assertEqual(['public.bench_points'], result['feature_relations'])
                self.assertEqual((1, 1), (result['feature_queries'], result['source_count_queries']))
        trace = execution(COMBINED_SETTING) + execution(guarded_page(BOUND))
        for old, new in (
                ('pg_catalog.pg_index', 'public.pg_index'),
                ('i.indisvalid', 'true'), ('NOT r.relrowsecurity', 'true'),
                ('i.indnkeyatts = 1', 'i.indnkeyatts = 2'),
                ('pg_catalog.to_regclass($13)', 'pg_catalog.to_regclass($14)'),
                ('AND a.attname = $14', 'AND a.attname = $13'),
                ('LIMIT $17)', ')'), ('LIMIT $17)', 'LIMIT $16)'),
                ('WHERE EXISTS', 'WHERE true OR EXISTS'),
                ('page_source.__honua_matched_total', '(SELECT id FROM pg_catalog.pg_class), page_source.__honua_matched_total')):
            self.assertIn(old, trace)
            with self.subTest(old=old), self.assertRaises(ValueError):
                validate_source_trace(trace.replace(old, new), 'automatic-bounded')

    def test_only_wms_accepts_the_guarded_page_without_offset(self):
        trace = execution(COMBINED_SETTING) + execution(guarded_page(SMALL, wms=True))
        validate_source_trace(trace, 'automatic-bounded', wms=True)
        with self.assertRaises(ValueError):
            validate_source_trace(trace, 'automatic-bounded')
        with self.assertRaises(ValueError):
            validate_source_trace(trace.replace('LIMIT $19)', 'LIMIT $20)'), 'automatic-bounded', wms=True)

    def test_only_wms_accepts_the_unpaged_info_query_and_jit_off_projected_points(self):
        info = first_page(SMALL).replace(" OFFSET $17", "").removesuffix(" ASC")
        projected = READ.replace("SELECT ALL", "SELECT ALL /* honua:projected-point-viewport */")
        trace = execution(COMBINED_SETTING) + execution(info) + execution(COUNT_SETTING) + execution(projected)
        verified = validate_source_trace(trace, "automatic-bounded", wms=True)
        self.assertEqual((2, 1), (verified["feature_queries"], verified["source_count_queries"]))
        with self.assertRaises(ValueError):
            validate_source_trace(trace, "automatic-bounded")
        for altered in (trace.replace("LIMIT $16", "LIMIT 0"), trace.replace("projected-point-viewport", "unrelated"),
                        trace.replace("ST_AsBinary(geom)", "1")):
            with self.assertRaises(ValueError):
                validate_source_trace(altered, "automatic-bounded", wms=True)

    def test_automatic_serial_planning_is_not_applied_to_v2_nonpoint_sources(self):
        for source in ("bench_parcels", "bench_roads", "bench_admin_boundaries"):
            sources = {("public", source)}
            trace = (execution(READ) + execution(COUNT)).replace("bench_points", source)
            planner = validate_source_trace(trace, "automatic-bounded", sources)["planner_profile"]
            self.assertEqual({"profile": "automatic-bounded", "scoped_count_queries": 0,
                              "scoped_feature_queries": 0}, planner)
            for wrong in (execution(READ_SETTING) + trace, trace.replace(source, "bench_points"),
                          trace.replace("ST_AsBinary", "st_area")):
                with self.assertRaises(ValueError):
                    validate_source_trace(wrong, "automatic-bounded", sources)
        with self.assertRaises(ValueError):
            validate_source_trace(execution(READ) + execution(COUNT), "automatic-bounded")

    def test_twkb_point_projection_still_requires_correct_relation(self):
        trace = execution(READ.replace("ST_AsBinary", "ST_AsTWKB"))
        self.assertEqual(1, validate_source_trace(trace, require_counts=False)["feature_queries"])
        with self.assertRaises(ValueError):
            validate_source_trace(trace.replace("bench_points", "other"), require_counts=False)

    def test_automatic_first_page_binds_geometry_or_builds_envelope_and_counts_matched_keys(self):
        for predicate in (INTERSECTS, SMALL, BOUND):
            with self.subTest(predicate=predicate):
                trace = execution(COMBINED_SETTING) + execution('SELECT 1', 77) + execution(first_page(predicate))
                result = validate_source_trace(trace, 'automatic-bounded')
                self.assertEqual(['public.bench_points'], result['feature_relations'])
                self.assertEqual((1, 1), (result['feature_queries'], result['source_count_queries']))
                planner = result['planner_profile']
                self.assertEqual((1, 1), (planner['scoped_feature_queries'], planner['scoped_count_queries']))
                with self.assertRaises(ValueError):
                    validate_source_trace(trace, 'automatic-bounded', allowed_tables={('public', 'other')})

    def test_first_page_requires_both_settings_scoped_to_same_backend_and_automatic_profile(self):
        page = execution(first_page())
        for prior in ('', execution(READ_SETTING), execution(COUNT_SETTING), execution(COMBINED_SETTING, 77),
                      execution(COMBINED_SETTING) + execution('SELECT 1')):
            with self.subTest(prior=prior), self.assertRaises(ValueError):
                validate_source_trace(READ_BATCH + SERIAL_COUNT_BATCH + prior + page, 'automatic-bounded')
        for profile in (None, 'baseline', 'serial-reads-counts', 'count-jit-off-serial-reads-counts'):
            with self.subTest(profile=profile), self.assertRaises(ValueError):
                validate_source_trace(execution(COMBINED_SETTING) + page, profile)

    def test_first_page_pins_every_outer_column(self):
        for page in (first_page(), guarded_page()):
            for old, new in ((NATIVE_COLUMNS, NATIVE_COLUMNS + ', honua.cached_total($3) AS real_total'),
                             (NATIVE_COLUMNS, NATIVE_COLUMNS + ', cached_total($3) AS real_total'), (NATIVE_COLUMNS, ''),
                             ('"feature_name" AS', '"category" AS')):
                self.assertIn(old, page)
                with self.subTest(old=old[:40], new=new[-40:]), self.assertRaises(ValueError):
                    validate_source_trace(execution(COMBINED_SETTING) + execution(page.replace(old, new)), 'automatic-bounded')

    def test_first_page_does_not_exempt_other_sources_or_spoofed_predicates_and_counts(self):
        for old, replacement in [
            ('first-page-total', 'serial-jit-off-source-count'),
            ('ST_AsBinary', 'other_function'),
            ('page_source.__honua_matched_total', '(SELECT COUNT(*) FROM matched)'),
            ('page_source.__honua_matched_total', "'x, page_source.__honua_matched_total, y'"),
            ('page_source.__honua_matched_total', '1 /* , page_source.__honua_matched_total, */'),
            ('AS geometry,', 'AS geometry, (SELECT id FROM other.cached_points),'),
            ('"bench_points" WHERE', '"cached_points" WHERE'),
            ('"bench_points" JOIN', '"cached_points" JOIN'),
            (BOUND, 'true /* ' + BOUND + ' */'),
            (BOUND, 'ST_Intersects("geom"::geometry, "geom"::geometry)'),
            ('COUNT(*) FROM matched', 'COUNT("id") FROM matched'),
            ('FROM matched ORDER', 'FROM other.matched ORDER'),
            ('LIMIT 100001', 'LIMIT 1'),
        ]:
            with self.subTest(old=old, replacement=replacement), self.assertRaises(ValueError):
                validate_source_trace(execution(COMBINED_SETTING) + execution(first_page().replace(old, replacement)),
                                      'automatic-bounded')

    def test_automatic_profile_sets_no_planner_flag_and_requires_executed_serial_batches(self):
        self.assertEqual({'Database__ReuseTableTotals': 'false'}, HONUA_PROFILES['automatic-bounded'])
        result = validate_source_trace(READ_BATCH + SERIAL_COUNT_BATCH, 'automatic-bounded')['planner_profile']
        self.assertEqual((1, 1), (result['scoped_count_queries'], result['scoped_feature_queries']))
        for trace in (execution(READ) + execution(COUNT), READ_BATCH + execution(COUNT),
                      execution(READ) + SERIAL_COUNT_BATCH, READ_BATCH + COMBINED_COUNT_BATCH):
            with self.subTest(trace=trace), self.assertRaises(ValueError):
                validate_honua_planner_profile(trace, 'automatic-bounded')

    def test_legacy_profiles_pin_independent_serial_options_against_default_drift(self):
        keys = {'Database__PreferSerialBoundedSpatialReads', 'Database__PreferSerialSourceSpatialCounts'}
        for profile, options in HONUA_PROFILES.items():
            if profile.startswith('automatic-bounded'):
                continue
            with self.subTest(profile=profile):
                self.assertTrue(keys <= options.keys())
                self.assertTrue(all(options[key] in {'true', 'false'} for key in keys))
        self.assertEqual({key: 'false' for key in (*keys, 'Database__ReuseTableTotals')}, HONUA_PROFILES['baseline'])
        result = validate_source_trace(execution(READ) + execution(COUNT), 'baseline')['planner_profile']
        self.assertEqual((0, 0), (result['scoped_count_queries'], result['scoped_feature_queries']))
        with self.assertRaises(ValueError):
            validate_honua_planner_profile(READ_BATCH + SERIAL_COUNT_BATCH, 'baseline')

    def test_separate_and_combined_profiles_require_their_executed_batch_shapes(self):
        for profile, trace, counts in [
            ('baseline', execution(COUNT) + execution(READ), (0, 0)),
            ('count-jit-off', COUNT_BATCH + execution(READ), (1, 0)),
            ('serial-reads', execution(COUNT) + READ_BATCH, (0, 1)),
            ('count-jit-off-serial-reads', COUNT_BATCH + READ_BATCH, (1, 1)),
            ('serial-counts', SERIAL_COUNT_BATCH + execution(READ), (1, 0)),
            ('count-jit-off-serial-counts', COMBINED_COUNT_BATCH + execution(READ), (1, 0)),
            ('serial-reads-counts', SERIAL_COUNT_BATCH + READ_BATCH, (1, 1)),
            ('count-jit-off-serial-reads-counts', COMBINED_COUNT_BATCH + READ_BATCH, (1, 1)),
        ]:
            with self.subTest(profile=profile):
                result = validate_source_trace(trace, profile)['planner_profile']
                self.assertEqual(counts, (result['scoped_count_queries'], result['scoped_feature_queries']))

    def test_ignored_options_and_missing_half_of_combined_profile_fail(self):
        for profile, trace in [
            ('count-jit-off', execution(COUNT) + execution(READ)),
            ('serial-reads', execution(COUNT) + execution(READ)),
            ('count-jit-off-serial-reads', COUNT_BATCH + execution(READ)),
            ('count-jit-off-serial-reads', execution(COUNT) + READ_BATCH),
            ('serial-reads-counts', SERIAL_COUNT_BATCH + execution(READ)),
            ('serial-reads-counts', execution(COUNT) + READ_BATCH),
            ('count-jit-off-serial-reads-counts', COMBINED_COUNT_BATCH + execution(READ)),
            ('count-jit-off-serial-reads-counts', SERIAL_COUNT_BATCH + READ_BATCH),
            ('count-jit-off-serial-reads-counts', COUNT_BATCH + READ_BATCH),
            ('count-jit-off-serial-reads-counts', COUNT_BATCH + SERIAL_COUNT_BATCH + READ_BATCH),
            ('serial-reads-counts', COMBINED_COUNT_BATCH + READ_BATCH),
            ('baseline', COUNT_BATCH + READ_BATCH),
            ('unknown', COUNT_BATCH),
        ]:
            with self.subTest(profile=profile, trace=trace), self.assertRaises(ValueError):
                validate_honua_planner_profile(trace, profile)

    def test_nonlocal_settings_and_wrong_query_targets_fail(self):
        for trace in [
            execution(COUNT_SETTING.replace('true', 'false')) + execution(COUNT),
            execution('SET LOCAL jit=off') + execution(COUNT),
            execution(COUNT_SETTING) + execution(READ),
            execution(COUNT_SETTING) + execution(COUNT.replace('SELECT ALL', 'SELECT')),
            execution(COUNT_SETTING) + execution(COUNT.replace('"public"."bench_points"', 'honua.features')),
            execution(COUNT_SETTING) + execution('SELECT ALL COUNT(*) FROM public.bench_points'),
            execution(COUNT_SETTING),
        ]:
            with self.subTest(trace=trace), self.assertRaises(ValueError):
                validate_honua_planner_profile(trace, 'count-jit-off')
        with self.assertRaises(ValueError):
            validate_honua_planner_profile(execution(READ_SETTING) + execution(COUNT), 'serial-reads')

    def test_interleaved_backends_do_not_steal_scoped_query_evidence(self):
        trace = execution(COUNT_SETTING, 42) + execution(READ_SETTING, 99)
        trace += execution('SELECT 1', 100) + execution(COUNT, 42) + execution(READ, 99)
        result = validate_honua_planner_profile(trace, 'count-jit-off-serial-reads')
        self.assertEqual(1, result['scoped_count_queries'])
        self.assertEqual(1, result['scoped_feature_queries'])
        with self.assertRaises(ValueError):
            validate_honua_planner_profile(execution(COUNT_SETTING, 42) + execution(COUNT, 99), 'count-jit-off')
        with self.assertRaises(ValueError):
            validate_honua_planner_profile(execution(COUNT_SETTING) + execution('SELECT 1') + execution(COUNT), 'count-jit-off')

    def test_parse_bind_comments_and_literals_do_not_prove_tuning(self):
        for fake in [execution(COUNT_SETTING, phase='parse <unnamed>'),
                     execution(COUNT_SETTING, phase='bind <unnamed>'),
                     execution('SELECT 1 /* ' + COUNT_SETTING + ' */'),
                     execution('SELECT $$' + COUNT_SETTING + '$$')]:
            with self.subTest(fake=fake), self.assertRaises(ValueError):
                validate_honua_planner_profile(fake + execution(COUNT), 'count-jit-off')

    def test_combined_read_count_settings_stay_on_their_own_backends(self):
        trace = execution(COMBINED_SETTING, 42) + execution(READ_SETTING, 99)
        trace += execution(READ, 99) + execution(COMBINED_COUNT, 42)
        result = validate_honua_planner_profile(trace, 'count-jit-off-serial-reads-counts')
        self.assertEqual(1, result['scoped_count_queries'])
        self.assertEqual(1, result['scoped_feature_queries'])
        swapped = execution(COMBINED_SETTING, 42) + execution(READ_SETTING, 99)
        swapped += execution(COMBINED_COUNT, 99) + execution(READ, 42)
        with self.assertRaises(ValueError):
            validate_honua_planner_profile(swapped, 'count-jit-off-serial-reads-counts')

    def test_serial_count_setting_cannot_be_substituted_for_feature_setting(self):
        for profile, trace in [
            ('serial-counts', READ_BATCH),
            ('serial-reads', SERIAL_COUNT_BATCH),
            ('count-jit-off', SERIAL_COUNT_BATCH),
            ('count-jit-off-serial-counts', SERIAL_COUNT_BATCH),
            ('count-jit-off-serial-counts', COUNT_BATCH),
            ('count-jit-off-serial-counts', COUNT_BATCH + SERIAL_COUNT_BATCH),
            ('serial-counts', COMBINED_COUNT_BATCH),
            ('serial-counts', execution(READ_SETTING) + execution(COUNT)),
            ('count-jit-off-serial-counts', execution(COMBINED_SETTING) + execution(SERIAL_COUNT)),
            ('serial-counts', execution(READ_SETTING) + execution(COMBINED_COUNT)),
            ('baseline', SERIAL_COUNT_BATCH),
        ]:
            with self.subTest(profile=profile, trace=trace), self.assertRaises(ValueError):
                validate_honua_planner_profile(trace, profile)

    def test_combined_count_settings_must_belong_to_the_same_executed_batch(self):
        for trace in [
            execution(COMBINED_SETTING, 42) + execution(COMBINED_COUNT, 99),
            execution(COMBINED_SETTING) + execution('SELECT 1') + execution(COMBINED_COUNT),
            execution(COMBINED_SETTING.replace('true', 'false')) + execution(COMBINED_COUNT),
            execution(COMBINED_SETTING.replace("'0'", "'2'")) + execution(COMBINED_COUNT),
            execution(COMBINED_SETTING + ", pg_catalog.set_config('jit', 'off', true)") + execution(COMBINED_COUNT),
            execution(COMBINED_SETTING, phase='parse <unnamed>') + execution(COMBINED_COUNT),
            execution(COMBINED_SETTING, phase='bind <unnamed>') + execution(COMBINED_COUNT),
            execution(COMBINED_SETTING) + execution(COMBINED_COUNT.replace('"public"."bench_points"', 'honua.features')),
            execution(COMBINED_SETTING),
        ]:
            with self.subTest(trace=trace), self.assertRaises(ValueError):
                validate_honua_planner_profile(trace, 'count-jit-off-serial-counts')

    def test_report_rejects_profile_receipt_when_raw_trace_shows_ignored_option(self):
        manifest = {'mode': 'diagnostic', 'profile': 'source', 'honua_profile': 'serial-reads',
                    'repetitions': 1, 'servers': ['honua'], 'scenarios': [], 'binding': 'test'}
        attempt = {'id': 'pair1-honua', 'server': 'honua', 'repetition': 1, 'status': 'passed', 'rows': {}}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / attempt['id']
            path.mkdir()
            claimed = validate_source_trace(execution(COUNT) + READ_BATCH, 'serial-reads')
            (path / 'source-query.json').write_text(json.dumps(claimed))
            (path / 'source-query.log').write_text(execution(COUNT) + execution(READ))
            result = report(temp, manifest, [attempt])
            self.assertTrue(any('invalid executed source-query evidence' in error for error in result['failures']))


if __name__ == '__main__':
    unittest.main()
