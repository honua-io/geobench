import sys
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from feature_contract import request_url
from feature_sql_evidence import source_trace_options, validate_source_trace
from honua_page_sql import GUARDED_SEEK_PAGE, HONUA_SEEK_PAGE

SETTING = "SELECT pg_catalog.set_config('max_parallel_workers_per_gather', '0', true)"
POINT = '''"id"::bigint AS objectid, NULL::text AS public_id, NULL::text AS attributes,
    CASE WHEN GeometryType("geom"::geometry) = 'POINT' THEN (CASE WHEN
    COALESCE((ST_X("geom"::geometry) + ST_Y("geom"::geometry) + COALESCE(ST_Z("geom"::geometry), 0)
    + COALESCE(ST_M("geom"::geometry), 0)) * 0, 0) = 0 THEN "geom"::geometry END)::pg_catalog.point END AS xy'''
VIEWPORT = f'''SELECT ALL {POINT}
    FROM (SELECT "id", "geom", "feature_name", "category", "status", "priority", "temperature",
          "population", "created_at", "updated_at", "country_code", "description", "id" AS "__honua_page_order_0"
          FROM "public"."bench_points" WHERE (TRUE) AND (ST_Intersects("geom"::geometry, ST_MakeEnvelope($1, $2, $3, $4, 4326)))
          ORDER BY "__honua_page_order_0" ASC LIMIT $5 OFFSET $6)
    AS page_source ORDER BY page_source."__honua_page_order_0" ASC'''
SEEK = f'SELECT {POINT} {HONUA_SEEK_PAGE}'
GSR = source_trace_options({'protocol': 'gsr', 'corpus': {'version': 1}})


def execution(statement, pid=42):
    sql = ' '.join(statement.split())
    return f'2026-12-15 10:43:33.000 UTC [{pid}] LOG: duration: 1.0 ms execute <unnamed>: {sql}\n'


BATCH = execution(SETTING) + execution(VIEWPORT)


class GeoServicesPageTests(unittest.TestCase):
    def test_matched_limits_offsets_and_order(self):
        for server in ('honua', 'geoserver'):
            for order, offset in [('asc', 0), ('asc', 1000), ('asc', 50000), ('desc', 0)]:
                with self.subTest(server=server, order=order, offset=offset):
                    request = {'order': order, 'offset': offset}
                    query = parse_qs(urlsplit(request_url(server, 'gsr', request, 'http://sut')).query)
                    self.assertEqual(query['orderByFields'], [f'id {order.upper()}'])
                    self.assertEqual(query['resultRecordCount'], ['100'])
                    self.assertEqual(query['resultOffset'], [str(offset)])
                    self.assertNotIn('returnCountOnly', query)

    def test_automatic_point_viewport_and_deep_seek_without_count(self):
        result = validate_source_trace(BATCH + execution(SEEK), 'automatic-bounded', **GSR)
        self.assertEqual(result['feature_queries'], 2)
        self.assertIn('native PostgreSQL point', result['scope'])
        self.assertEqual(result['source_count_queries'], 0)
        self.assertEqual(result['feature_relations'], ['public.bench_points'])
        self.assertEqual(result['planner_profile'], {'profile': 'automatic-bounded',
                         'scoped_feature_queries': 1, 'scoped_count_queries': 0})

    def test_compact_deep_seek_preserves_gsr_binds_and_guard(self):
        for template in (HONUA_SEEK_PAGE, GUARDED_SEEK_PAGE):
            page = ' '.join(template.split()).replace(') ) AS page_source', ')) AS page_source')
            seek = f'SELECT {POINT} {page}'
            with self.subTest(page=page):
                result = validate_source_trace(BATCH + execution(seek), 'automatic-bounded', **GSR)
                self.assertEqual(result['feature_queries'], 2)
                self.assertEqual(result['source_count_queries'], 0)
                for bad in (seek.replace('i.indisvalid', 'TRUE'), seek.replace('OFFSET $1', 'OFFSET $12')):
                    with self.assertRaises(ValueError):
                        validate_source_trace(BATCH + execution(bad), 'automatic-bounded', **GSR)

    def test_omitted_point_sentinel_is_specific_to_the_pinned_guard_and_page(self):
        point = POINT.replace('THEN (CASE', 'THEN CASE').replace(
            'THEN "geom"::geometry END)::pg_catalog.point END',
            '''THEN ("geom"::geometry)::pg_catalog.point
            WHEN "geom"::geometry IS NOT NULL THEN '(NaN,NaN)'::pg_catalog.point END END''')
        self.assert_omitted_point_pages(point)

    def test_omitted_point_with_each_ordinate_zeroed_before_addition(self):
        point = '''"id"::bigint AS objectid, NULL::text AS public_id, NULL::text AS attributes,
            CASE WHEN GeometryType("geom"::geometry) = 'POINT' THEN CASE WHEN
            COALESCE(ST_X("geom"::geometry) * 0 + ST_Y("geom"::geometry) * 0
            + COALESCE(ST_Z("geom"::geometry), 0) * 0 + COALESCE(ST_M("geom"::geometry), 0) * 0, 0) = 0
            THEN ("geom"::geometry)::pg_catalog.point
            WHEN "geom"::geometry IS NOT NULL THEN '(NaN,NaN)'::pg_catalog.point END END AS xy'''
        self.assert_omitted_point_pages(point)

    def assert_omitted_point_pages(self, point):
        sql = VIEWPORT.replace(POINT, point)
        seek = SEEK.replace(POINT, point)
        self.assertIn('(NaN,NaN)', seek)
        result = validate_source_trace(execution(SETTING) + execution(sql) + execution(seek),
                                       'automatic-bounded', **GSR)
        self.assertEqual(result['feature_queries'], 2)
        self.assertEqual(result['planner_profile']['scoped_feature_queries'], 1)
        for bad in (sql.replace(' * 0', '', 1), sql.replace('IS NOT NULL', 'IS NULL'), sql.replace('NaN,NaN', '0,0'),
                    sql.replace('ST_M', 'ST_Z'), sql.replace('LIMIT $5', 'LIMIT 0'),
                    seek.replace('i.indisvalid', 'TRUE'), sql.replace('pg_catalog.point', 'other.point', 1)):
            with self.subTest(sql=bad), self.assertRaises(ValueError):
                validate_source_trace(execution(seek) + execution(bad), 'baseline', **GSR)

    def test_point_projection_is_specific_to_honua_gsr_and_pinned_source(self):
        for profile, options in [
            (None, GSR), ('baseline', {'require_counts': False}),
            ('baseline', source_trace_options({'protocol': 'wms'})),
            ('baseline', {**GSR, 'allowed_tables': {('public', 'bench_parcels')}}),
            ('baseline', {**GSR, 'require_counts': True}),
        ]:
            with self.subTest(profile=profile, options=options), self.assertRaises(ValueError):
                validate_source_trace(execution(SEEK), profile, **options)

    def test_corrupt_projection_or_page_fails_even_beside_valid_seek(self):
        for sql in [
            VIEWPORT.replace('POINT', 'LINESTRING'), VIEWPORT.replace('ST_X', 'ST_Y'),
            VIEWPORT.replace('pg_catalog.point', 'other.point'), VIEWPORT.replace('LIMIT $5', 'LIMIT 0'),
            VIEWPORT.replace('"public"', '"other"'),
            VIEWPORT.replace('NULL::text AS attributes', '(SELECT v FROM public.cached) AS attributes'),
            VIEWPORT.replace('ST_X', 'ST_AsBinary'),
            SEEK.replace('i.indisvalid', 'TRUE'), SEEK.replace('OFFSET $1', 'OFFSET $2'),
        ]:
            with self.subTest(sql=sql), self.assertRaises(ValueError):
                validate_source_trace(execution(SEEK) + execution(sql), 'baseline', **GSR)

    def test_non_executed_text_is_not_a_projection(self):
        for trace in [execution('SELECT 1 -- ' + VIEWPORT), execution('SELECT $$' + VIEWPORT + '$$'),
                      execution(VIEWPORT).replace('execute <unnamed>', 'parse <unnamed>')]:
            with self.subTest(trace=trace), self.assertRaises(ValueError):
                validate_source_trace(trace, 'baseline', **GSR)

    def test_every_automatic_serial_read_needs_its_own_same_backend_setting(self):
        with self.assertRaisesRegex(ValueError, 'planner-profile'):
            validate_source_trace(execution(SEEK), 'automatic-bounded', **GSR)
        unscoped = VIEWPORT.replace('SELECT ALL', 'SELECT')
        ewkb = 'SELECT ST_AsEWKB(geom) FROM public.bench_points WHERE geom && ST_MakeEnvelope($1,$2,$3,$4,4326)'
        for sql in (unscoped, ewkb):
            with self.subTest(sql=sql), self.assertRaisesRegex(ValueError, 'Missing paired'):
                validate_source_trace(BATCH + execution(sql), 'automatic-bounded', **GSR)
            with self.subTest(sql=sql), self.assertRaisesRegex(ValueError, 'scoped spatial'):
                validate_source_trace(BATCH + execution(SETTING) + execution(sql), 'automatic-bounded', **GSR)
            validate_source_trace(execution(sql), 'baseline', **GSR)
        for prior in ['', execution(SETTING, 77), execution(SETTING) + execution('SELECT 1'),
                      execution(SETTING.replace('true', 'false'))]:
            with self.subTest(prior=prior), self.assertRaises(ValueError):
                validate_source_trace(BATCH + prior + execution(VIEWPORT), 'automatic-bounded', **GSR)

    def test_encoded_only_gsr_receipts_keep_their_original_scope(self):
        trace = execution('SELECT ST_AsBinary(geom) FROM public.bench_points')
        self.assertEqual(validate_source_trace(trace, 'baseline', **GSR)['scope'],
                         'Executed geometry-encoding SELECT statements in the pinned source-backed profiles')

    def test_unrelated_select_all_and_nonspatial_reads_do_not_require_a_setting(self):
        trace = BATCH + execution('SELECT ALL 1') + execution(SEEK)
        trace += execution('SELECT ALL ST_AsBinary(geom) FROM public.bench_points')
        result = validate_source_trace(trace, 'automatic-bounded', **GSR)
        self.assertEqual(result['planner_profile']['scoped_feature_queries'], 1)
