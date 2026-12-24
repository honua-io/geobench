import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from feature_contract import CACHE_ASSISTED_PROFILES, HONUA_PROFILES
from feature_evidence import report
from feature_sql_evidence import (
    record_source_oids,
    source_trace_options,
    validate_source_trace,
)
from honua_page_sql import EXACT_TOTAL_SEEK_PAGE, GUARDED_SEEK_PAGE, HONUA_SEEK_PAGE
from honua_table_totals import COUNTING_COLUMNS, may_use_kept_total, whole_table_count
from postgres_statement_log import executed_statements


def execution(sql, phase='execute <unnamed>'):
    return f'2026-09-28 12:00:00.000 UTC [42] LOG:  duration: 1.0 ms  {phase}: {sql}\n'


COUNT = execution('SELECT count(*) FROM "public"."bench_points"')
FEATURES = execution('SELECT ST_AsBinary(geom) FROM (SELECT geom FROM "public"."bench_points" LIMIT 100) page')
# Captured from one server (see the file header): count, page at a small offset, store, deep seek page, repeated count.
CAPTURED = (Path(__file__).parent / 'fixtures' / 'honua-remembered-totals.log').read_text()
TOTAL, OFFSET_PAGE, STORE, SEEK_PAGE, _ = executed_statements(CAPTURED)
NATIVE_COLUMNS = ''.join(f', "{name}" AS __honua_native_attribute_{index}' for index, name in enumerate(
    ('id', 'feature_name', 'category', 'status', 'priority', 'population', 'country_code', 'description')))
# The captured outer columns, whose attributes bind the first eleven parameters.
PROJECTION = ' '.join(SEEK_PAGE.split()).partition(' AS attributes, ')[0] + ' AS attributes, page_source.__honua_matched_total' + NATIVE_COLUMNS
EXACT_SEEK = PROJECTION + ' ' + re.sub(r'\$(\d)', lambda match: f'${int(match[1]) + 11}', ' '.join(EXACT_TOTAL_SEEK_PAGE.split()))
SUMMED_ORDINATES = (
    '"id"::bigint AS objectid, ST_AsBinary(CASE WHEN COALESCE((ST_3DPerimeter("geom"::geometry) + '
    'ST_3DLength("geom"::geometry) + ST_XMin("geom"::geometry) + ST_XMax("geom"::geometry) + '
    'ST_YMin("geom"::geometry) + ST_YMax("geom"::geometry) + ST_ZMin("geom"::geometry) + ST_ZMax("geom"::geometry) + '
    "CASE ST_GeometryType(\"geom\"::geometry) WHEN 'ST_Point' THEN ST_X(\"geom\"::geometry) + ST_Y(\"geom\"::geometry) + "
    'COALESCE(ST_Z("geom"::geometry), 0) + COALESCE(ST_M("geom"::geometry), 0) '
    "WHEN 'ST_MultiPoint' THEN ST_X(ST_Centroid(\"geom\"::geometry)) + ST_Y(ST_Centroid(\"geom\"::geometry)) "
    'ELSE 0 END) * 0, 0) = 0 THEN "geom"::geometry END)')


class ManifestSourceEvidenceTests(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[1] / 'config' / 'feature-corpus-v2.json'
        self.corpus = json.loads(path.read_text())
        self.pages = {req['table']: FEATURES.replace('bench_points', req['table'])
                      for req in self.corpus['requests']}

    def test_count_without_projection_does_not_prove_a_requested_layer(self):
        options = source_trace_options({'protocol': 'ogc', 'corpus': self.corpus})
        for missing in self.pages:
            trace = COUNT.replace('bench_points', missing)
            trace += ''.join(page for table, page in self.pages.items() if table != missing)
            for profile in (None, 'automatic-bounded'):
                with self.subTest(missing=missing, profile=profile), self.assertRaises(ValueError):
                    validate_source_trace(trace, profile, **options)

    def test_nested_count_does_not_prove_a_second_projection(self):
        options = source_trace_options({'protocol': 'ogc', 'corpus': self.corpus})
        combined = execution('SELECT ST_AsBinary(geom), (SELECT count(*) FROM "public"."bench_roads") '
                             'FROM "public"."bench_parcels"')
        with self.assertRaisesRegex(ValueError, 'bench_roads'):
            validate_source_trace(COUNT.replace('bench_points', 'bench_parcels')
                                  + self.pages['bench_admin_boundaries'] + combined, **options)

    def test_short_pages_need_no_separate_count_per_layer(self):
        options = source_trace_options({'protocol': 'ogc', 'corpus': self.corpus})
        trace = COUNT.replace('bench_points', 'bench_parcels') + ''.join(self.pages.values())
        result = validate_source_trace(trace, **options)
        self.assertEqual(1, result['source_count_queries'])
        self.assertEqual(sorted(f'public.{name}' for name in self.pages), result['feature_relations'])

    def test_subset_requires_only_requested_layers_even_with_full_table_metadata(self):
        roads = [req for req in self.corpus['requests'] if req['table'] == 'bench_roads']
        subset = {**self.corpus, 'table': 'bench_roads', 'requests': roads}
        options = source_trace_options({'protocol': 'ogc', 'corpus': subset})
        trace = COUNT.replace('bench_points', 'bench_roads') + self.pages['bench_roads']
        self.assertEqual(['public.bench_roads'], validate_source_trace(trace, **options)['feature_relations'])
        with self.assertRaises(ValueError):
            validate_source_trace(trace.replace('bench_roads', 'bench_parcels'), **options)

    def test_optional_counts_still_require_projections_of_every_requested_layer(self):
        for policy in ({'protocol': 'gsr'}, {'protocol': 'ogc', 'number_matched_policy': 'OmitWhenExpensive'}):
            with self.subTest(policy=policy):
                options = source_trace_options({**policy, 'corpus': self.corpus})
                result = validate_source_trace(''.join(self.pages.values()), **options)
                self.assertEqual(0, result['source_count_queries'])
                with self.assertRaises(ValueError):
                    validate_source_trace(self.pages['bench_parcels'], **options)

    def test_requests_inherit_the_corpus_table(self):
        corpus = {**self.corpus, 'table': 'bench_roads', 'requests': [{}]}
        options = source_trace_options({'protocol': 'ogc', 'corpus': corpus})
        validate_source_trace(COUNT.replace('bench_points', 'bench_roads') + self.pages['bench_roads'], **options)
        with self.assertRaisesRegex(ValueError, 'bench_roads'):
            validate_source_trace(COUNT.replace('bench_points', 'bench_parcels')
                                  + self.pages['bench_parcels'], **options)

    def test_legacy_single_table_manifest_without_requests(self):
        options = source_trace_options({'corpus': {'version': 1}})
        result = validate_source_trace(COUNT + FEATURES, **options)
        self.assertEqual(['public.bench_points'], result['feature_relations'])


class SourceEvidenceTests(unittest.TestCase):
    def test_source_count_cannot_hide_materialized_feature_reads(self):
        for table in ('honua.features', '"honua"."features"', 'public.cached_points', '"other"."bench_points"'):
            with self.subTest(table=table), self.assertRaises(ValueError):
                validate_source_trace(COUNT + execution(f'SELECT ST_AsBinary(geometry) FROM {table}'))

    def test_requires_executed_count_and_feature_reads(self):
        for trace in (COUNT, FEATURES, execution('SELECT ST_AsBinary(geom) FROM public.bench_points', 'parse <unnamed>') + COUNT):
            with self.assertRaises(ValueError):
                validate_source_trace(trace)

    def test_literal_comments_and_detail_text_do_not_prove_source_reads(self):
        for sql in ("SELECT ST_AsBinary(geom), 'FROM public.bench_points' FROM other.points",
                    'SELECT ST_AsBinary(geom) FROM other.points /* FROM public.bench_points */',
                    'SELECT ST_AsBinary(geom), $$FROM public.bench_points$$ FROM other.points'):
            with self.assertRaises(ValueError):
                validate_source_trace(COUNT + execution(sql))

    def test_records_source_relations_for_nested_and_geoserver_projections(self):
        geo = execution('SELECT id,encode(ST_AsEWKB(geom), \'base64\') AS geom\n\tFROM "public"."bench_points" LIMIT 100', 'execute <unnamed>/C_23')
        result = validate_source_trace(COUNT + FEATURES + geo)
        self.assertEqual(2, result['feature_queries'])
        self.assertEqual(1, result['source_count_queries'])
        self.assertEqual(['public.bench_points'], result['feature_relations'])

    def test_honua_seek_page_checks_the_source_in_both_branches(self):
        sql = 'SELECT ST_AsBinary(geom) ' + ' '.join(HONUA_SEEK_PAGE.split())
        # Native attribute projections consume the first eleven parameters.
        native_sql = sql
        for index in range(1, 5):
            native_sql = native_sql.replace(f'${index}', f'${index + 11}')
        trace = COUNT + execution(native_sql)
        result = validate_source_trace(trace, 'baseline')
        self.assertEqual(result, validate_source_trace(COUNT + execution(sql), 'baseline'))
        self.assertEqual(['public.bench_points'], result['feature_relations'])
        self.assertEqual(1, result['feature_queries'])
        self.assertEqual(1, result['source_count_queries'])
        with self.assertRaises(ValueError):
            validate_source_trace(trace)  # GeoServer
        with self.assertRaises(ValueError):
            validate_source_trace(trace, 'baseline', allowed_tables={('public', 'roads')})

        sources = sql.split('"public"."bench_points"')
        self.assertEqual(4, len(sources))  # Probe, seek and OFFSET fallback
        for index in range(1, len(sources)):
            changed = ('"public"."bench_points"'.join(sources[:index]) + 'other.cached_points'
                       + '"public"."bench_points"'.join(sources[index:]))
            with self.subTest(index=index), self.assertRaises(ValueError):
                validate_source_trace(COUNT + execution(changed), 'baseline')

    def test_seek_accepts_the_stricter_key_probe_as_a_unit_only(self):
        sql = 'SELECT ST_AsBinary(geom) ' + ' '.join(GUARDED_SEEK_PAGE.split())
        result = validate_source_trace(COUNT + execution(sql), 'baseline')
        self.assertEqual(['public.bench_points'], result['feature_relations'])
        for fragment in ('AND i.indisunique', 'AND i.indpred IS NULL', 'AND i.indexprs IS NULL',
                         'AND a.attnotnull', 'AND NOT r.relrowsecurity'):
            self.assertIn(fragment, sql)
            with self.subTest(fragment=fragment), self.assertRaises(ValueError):
                validate_source_trace(COUNT + execution(sql.replace(fragment, '')), 'baseline')

    def test_exact_seek_proves_both_the_page_and_count_in_one_execution(self):
        trace = execution(EXACT_SEEK)
        result = validate_source_trace(trace, 'baseline')
        self.assertEqual(1, result['feature_queries'])
        self.assertEqual(1, result['source_count_queries'])
        self.assertEqual(['public.bench_points'], result['feature_relations'])
        # The server appends the derived table's closing parenthesis directly to the OFFSET branch.
        compact = EXACT_SEEK.replace(') ) AS page_source', ')) AS page_source')
        self.assertIn(')) AS page_source', compact)
        self.assertEqual(result, validate_source_trace(execution(compact), 'baseline'))
        mixed = validate_source_trace(COUNT + FEATURES + trace, 'baseline')
        self.assertEqual(2, mixed['feature_queries'])
        self.assertEqual(2, mixed['source_count_queries'])
        with self.assertRaises(ValueError):
            validate_source_trace(trace)  # GeoServer
        with self.assertRaises(ValueError):
            validate_source_trace(trace, 'baseline', allowed_tables={('public', 'roads')})

    def test_exact_seek_requires_the_count_both_anchors_and_both_page_sources(self):
        source = '"public"."bench_points"'
        parts = EXACT_SEEK.split(source)
        self.assertEqual(6, len(parts))
        for index in range(1, len(parts)):
            changed = source.join(parts[:index]) + 'other.cached_points' + source.join(parts[index:])
            with self.subTest(source=index), self.assertRaises(ValueError):
                validate_source_trace(COUNT + FEATURES + execution(changed), 'baseline')

    def test_mixed_trace_cannot_hide_an_incorrect_exact_seek(self):
        for original, replacement in (
            ('COALESCE(ST_AsBinary(', 'COALESCE(ST_AsText('),
            ('page_source.__honua_matched_total', '0 /* , page_source.__honua_matched_total, */'),
            ('page_source.__honua_matched_total', 'page_source.__honua_matched_total + 1'),
            ('page_source.__honua_matched_total', '-page_source.__honua_matched_total'),
            ('page_source.__honua_matched_total', 'greatest(1, page_source.__honua_matched_total, 2)'),
            ('AS geometry,', 'AS geometry, (SELECT id FROM pg_catalog.pg_class),'),
            ('page_source.__honua_matched_total', 'page_source.__honua_matched_total, 0 -- note\n\t, (SELECT count(*) FROM other.cached_points)'),
            ('COUNT(*)::bigint', 'COUNT(*)::bigint + 1'),
            ('total_rows <= $12', 'total_rows < $12'),
            ('total_rows - 1 - $12 < $12', 'total_rows - 1 - $12 < $13'),
            ('DESC LIMIT 1', 'ASC LIMIT 1'),
            ('OFFSET (SELECT total_rows - 1 - $12', 'OFFSET (SELECT total_rows - $12'),
            ('LIMIT 1 OFFSET $12', 'LIMIT 1 OFFSET $15'),
            ('AND i.indisunique', ''),
            ('to_regclass($14)', 'to_regclass($15)'),
            ('(SELECT total_rows FROM honua_exact_total) AS', '0 AS'),
            ('LIMIT $13 OFFSET $12', 'LIMIT $13 OFFSET $13'),
        ):
            self.assertIn(original, EXACT_SEEK)
            changed = EXACT_SEEK.replace(original, replacement, 1)
            with self.subTest(original=original), self.assertRaises(ValueError):
                validate_source_trace(COUNT + FEATURES + execution(changed), 'baseline')

    def test_honua_seek_page_rejects_changed_guards_limits_and_bindings(self):
        sql = 'SELECT ST_AsBinary(geom) ' + ' '.join(HONUA_SEEK_PAGE.split())
        for original, replacement in (
            ('OPERATOR(pg_catalog.>=)', 'OPERATOR(pg_catalog.<=)'),
            ('i.indnkeyatts = 1', 'i.indnkeyatts = 2'),
            ('i.indkey[0]', 'i.indkey[1]'),
            ("r.relkind = 'r'", "r.relkind = 'v'"),
            ("'pg_catalog.int4'", "'pg_catalog.text'"),
            ('LIMIT 1 OFFSET $1', 'LIMIT 0 OFFSET $1'),
            ('LIMIT $2', 'LIMIT 0'),
            ('LIMIT $2 OFFSET $1', 'LIMIT $2 OFFSET $12'),
            ('LIMIT $2 OFFSET $1', 'LIMIT $1 OFFSET $2'),
            ('to_regclass($3)', 'to_regclass($4)'),
            ('a.attname = $4', 'a.attname = $15'),
        ):
            with self.subTest(replacement=replacement):
                self.assertIn(original, sql)
                changed = sql.replace(original, replacement, 1)
                with self.assertRaises(ValueError):
                    validate_source_trace(COUNT + execution(changed), 'baseline')

    def test_seek_metadata_and_cte_are_scoped_to_the_guarded_page(self):
        page = ' '.join(HONUA_SEEK_PAGE.split())
        for source in ('key_seek', 'pg_catalog.pg_class', 'pg_catalog.pg_index', 'other.cached_points'):
            for sql in (f'SELECT ST_AsBinary(geom), (SELECT id FROM {source}) {page}',
                        f'SELECT ST_AsBinary(geom) FROM public.bench_points JOIN {source} ON true',
                        'SELECT ST_AsBinary(geom) ' + page.replace('WHERE i.indrelid',
                                                                  f'JOIN {source} ON true WHERE i.indrelid')):
                with self.subTest(sql=sql), self.assertRaises(ValueError):
                    validate_source_trace(COUNT + execution(sql), 'baseline')

    def test_rejects_materialized_joins_and_unqualified_source(self):
        for sql in ('SELECT ST_AsBinary(p.geom) FROM public.bench_points p JOIN honua.features f ON f.id=p.id',
                    'SELECT ST_AsBinary(p.geom) FROM public.bench_points p, honua.features f',
                    'SELECT ST_AsBinary(p.geom) FROM public.bench_points p, other.cached_points f',
                    'SELECT ST_AsBinary(geom) FROM bench_points'):
            with self.assertRaises(ValueError):
                validate_source_trace(COUNT + execution(sql))

    def test_quoted_columns_and_literals_are_not_from_clauses(self):
        sql = '''SELECT "FROM", ST_AsBinary(geom), 'FROM honua.features', $tag$JOIN other.points$tag$
\tFROM "public"."bench_points" WHERE label = 'quote'' FROM honua.features' '''
        self.assertEqual(1, validate_source_trace(COUNT + execution(sql))['feature_queries'])

    def test_background_change_feed_polls_are_counted_not_treated_as_projections(self):
        poll = execution('''SELECT changes.generation, ST_AsEWKB(changes.committed_geometry),
\t    changes.operation = 2 AND ST_AsEWKB(changes.pre_geometry) IS DISTINCT FROM ST_AsEWKB(changes.committed_geometry)
\tFROM honua.feature_changes AS changes
\tLEFT JOIN LATERAL (SELECT entry.source_id FROM honua.feature_change_outbox AS entry LIMIT 1) AS outbox ON true
\tWHERE changes.generation > $1 ORDER BY changes.generation LIMIT $2''')
        result = validate_source_trace(COUNT + poll + FEATURES)
        self.assertEqual(1, result['feature_queries'])
        self.assertEqual(1, result['background_change_feed_reads'])
        self.assertNotIn('background_change_feed_reads', validate_source_trace(COUNT + FEATURES))

    def test_change_feed_cannot_hide_a_source_or_materialized_projection(self):
        for sql in ('SELECT ST_AsBinary(p.geom) FROM public.bench_points p JOIN honua.feature_changes c ON true',
                    'SELECT ST_AsBinary(geometry) FROM honua.features f JOIN other.feature_changes c ON true'):
            with self.subTest(sql=sql), self.assertRaises(ValueError):
                validate_source_trace(COUNT + FEATURES + execution(sql))

    def test_is_distinct_from_is_not_a_from_clause(self):
        sql = 'SELECT ST_AsBinary(geom) FROM public.bench_points WHERE label IS NOT DISTINCT FROM other_label'
        self.assertEqual(['public.bench_points'], validate_source_trace(COUNT + execution(sql))['feature_relations'])

    def test_report_revalidates_raw_sql_instead_of_trusting_a_passed_attempt(self):
        manifest = {'mode':'diagnostic','profile':'source','repetitions':1,
                    'servers':['honua'],'scenarios':[],'binding':'test'}
        attempt = {'id':'pair1-honua','server':'honua','repetition':1,'status':'passed','rows':{}}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / attempt['id']
            path.mkdir()
            (path / 'source-query.json').write_text(json.dumps(validate_source_trace(COUNT + FEATURES, 'baseline')))
            (path / 'source-query.log').write_text(COUNT + execution('SELECT ST_AsBinary(geometry) FROM honua.features'))
            result = report(temp, manifest, [attempt])
            self.assertTrue(any('invalid executed source-query evidence: Unexpected feature storage in SQL trace' in value
                                for value in result['failures']))
            (path / 'source-query.log').write_text(COUNT + FEATURES + FEATURES)
            result = report(temp, manifest, [attempt])
            self.assertTrue(any('source-query evidence mismatch' in value for value in result['failures']))


def plan(*nodes):
    body = ''.join(f'\t{node}\n' for node in nodes)
    return f'2026-09-28 12:00:00.000 UTC [42] LOG:  duration: 10.4 ms  plan:\n\tQuery Text: SELECT ...\n{body}'


PARALLEL = plan('Limit  (cost=1000.30..12363.08 rows=101 width=40)',
                '  ->  Gather Merge  (cost=1000.30..742281.19 rows=6589 width=40)',
                '        ->  Parallel Index Scan using bench_points_pkey on bench_points  (cost=0.29..740539.92)')
SERIAL = plan('Limit  (cost=0.29..19246.71 rows=101 width=40)',
              '  ->  Index Scan using bench_points_pkey on bench_points  (cost=0.29..1255657.56)')
OTHER = plan('Gather  (cost=1000.00..2000.00 rows=1 width=8)', '  ->  Parallel Seq Scan on feature_changes')


class SourcePlanShapeTests(unittest.TestCase):
    def test_counts_source_plans_and_parallel_workers(self):
        result = validate_source_trace(COUNT + FEATURES + PARALLEL + SERIAL + OTHER)
        self.assertEqual(result['source_plans'], 2)
        self.assertEqual(result['parallel_source_plans'], 1)

    def test_plan_text_does_not_count_as_an_executed_read(self):
        with self.assertRaises(ValueError):
            validate_source_trace(PARALLEL + SERIAL)

    def test_trace_without_plans_keeps_its_receipt(self):
        self.assertNotIn('source_plans', validate_source_trace(COUNT + FEATURES))


# Only the cache-assisted profiles may reuse totals.
REUSE = 'remembered-totals'
SOURCE = '"public"."bench_points"'


def logged(sql):
    return execution(sql.replace('\n', '\n\t'))


SOURCE_OIDS = ''.join(f'2026-09-28 12:00:00.000 UTC [9] LOG:  geobench source table {name} has OID {oid}\n'
                      for name, oid in (('bench_points', 16412), ('bench_roads', 16500)))


def stored(pid=42, oid=16412, snapshot='700:700:', session=None):
    """A store with its bound values, as PostgreSQL logs them. The capture has no DETAIL lines."""
    prefix = f'2026-09-28 12:00:00.000 UTC [{pid}] '
    values = f"Parameters: $1 = '{oid}', $2 = '{session or pid} {snapshot} 100000'"
    return logged(STORE).replace('[42]', f'[{pid}]') + f'{prefix}DETAIL:  {values}\n'


# Derived from the capture: the table OID and the bound values of the store are added.
BOUND_CAPTURE = SOURCE_OIDS + ''.join(map(logged, (TOTAL, OFFSET_PAGE))) + stored() + ''.join(map(logged, (SEEK_PAGE, TOTAL)))


def without_memo(sql):
    """The same statement from a server that does not reuse table totals."""
    sql = re.sub(r', \(SELECT CASE\n    WHEN NOT .*? AS __honua_total_basis', '', sql, flags=re.DOTALL)
    return re.sub(r'SELECT COALESCE\(\(SELECT CASE.*? AS remembered\), \((SELECT COUNT\(\*\)::bigint FROM [^)]*)\)\)',
                  r'\1', sql, flags=re.DOTALL)


def first_page():
    """The first-page variant from the server source. The capture has no saturated first page."""
    page = OFFSET_PAGE.replace(', (SELECT COALESCE(', ', CASE WHEN ROW_NUMBER() OVER () = $12 THEN (SELECT COALESCE(')
    page = page.replace(') AS __honua_matched_total', ') ELSE 0 END AS __honua_matched_total')
    return page.replace('LIMIT $12 OFFSET $13', 'LIMIT $13 OFFSET $14')


class RememberedTotalTests(unittest.TestCase):
    def assert_rejected(self, sql, **options):
        with self.assertRaises(ValueError):
            validate_source_trace(COUNT + FEATURES + logged(sql), REUSE, **options)

    def test_captured_trace_is_accepted_and_disclosed(self):
        result = validate_source_trace(BOUND_CAPTURE, REUSE)
        self.assertEqual(2, result['feature_queries'])
        self.assertEqual(0, result['source_count_queries'])
        self.assertEqual(4, result['count_capable_queries'])
        self.assertEqual(1, result['remembered_total_stores'])
        self.assertIn('does not show', result['remembered_total_resolution'])
        self.assertEqual(['public.bench_points'], result['feature_relations'])
        with self.assertRaisesRegex(ValueError, 'remembered table total'):
            validate_source_trace(BOUND_CAPTURE)  # GeoServer
        with self.assertRaisesRegex(ValueError, 'without a known table'):
            validate_source_trace(CAPTURED, REUSE)

    def test_totals_that_may_all_be_remembered_do_not_prove_a_count(self):
        remembered = logged(TOTAL) + logged(OFFSET_PAGE) + logged(SEEK_PAGE)
        with self.assertRaisesRegex(ValueError, 'plain source count or a stored total'):
            validate_source_trace(remembered, REUSE)
        for evidence, plain, stores in ((COUNT, 1, 0), (SOURCE_OIDS + stored(), 0, 1)):
            result = validate_source_trace(remembered + evidence, REUSE)
            self.assertEqual((plain, 3, stores), (result['source_count_queries'], result['count_capable_queries'],
                                                  result['remembered_total_stores']))

    def test_session_settings_are_rejected_outside_the_pinned_totals(self):
        setting = "pg_catalog.current_setting('honua.anything')"
        for sql in (f'SELECT ST_AsBinary(geom), {setting} FROM {SOURCE}',
                    f'SELECT id FROM {SOURCE} WHERE id = {setting}::int',
                    OFFSET_PAGE.replace('SELECT ', f'SELECT {setting}, ', 1)):
            with self.subTest(sql=sql[:80]):
                self.assert_rejected(sql)
        self.assert_rejected(f'SELECT {setting}')
        validate_source_trace(COUNT + FEATURES + logged(f'SELECT {setting}'))  # GeoServer

    def test_no_statement_may_keep_a_total_between_requests(self):
        lookup = "pg_catalog.current_setting('honua.table_total_16412', true)"
        for sql in (f'WITH kept AS (SELECT {lookup} AS total) SELECT total FROM kept', "SET honua.table_total_16412 = '100000'",
                    "SET LOCAL honua.kept = '1'", "BEGIN; SET SESSION \"honua\".\"kept\" = '1'", 'SHOW honua.kept', 'RESET honua.kept',
                    f'SELECT {lookup.upper()}', f'SELECT {lookup.replace("table_total_16412", "renamed")}',
                    'SELECT "current_setting"(\'honua.kept\')', "SELECT current_setting('honua' || '.kept')", 'SELECT current_setting($1)',
                    "SELECT set_config('honua.kept', $1, false)", "SELECT setting FROM pg_catalog.pg_settings WHERE name = $1",
                    'SELECT row_count FROM honua.table_totals', 'SELECT row_count FROM honua."LayerTotals"',
                    "UPDATE honua.layers SET n = pg_catalog.set_config('honua.kept', '1', false)::int"):
            for profile in ('baseline', 'automatic-bounded', REUSE):
                with self.subTest(sql=sql, profile=profile), self.assertRaisesRegex(ValueError, '(?i)total'):
                    validate_source_trace(COUNT + FEATURES + logged(sql), profile)
        for sql in ("SET application_name = 'x'", "SELECT pg_catalog.set_config('statement_timeout', $1, true)", 'SET LOCAL jit = off',
                    '/* honua.table_total_ */ SELECT 1',
                    'WITH s AS (SELECT 1 FROM honua.health) INSERT INTO honua.health (id, queue_total) SELECT 1, 2 FROM s'):
            self.assertFalse(may_use_kept_total(sql), sql)

    def test_each_unfiltered_request_needs_its_own_count(self):
        filtered = logged(f'{PLAIN_TOTAL} WHERE "category" = $1')
        options = {'unfiltered_totals': {('public', 'bench_points'): 2}}
        for count in (PLAIN_TOTAL, SKIPPING_TOTAL):
            validate_source_trace(FEATURES + filtered + logged(count) * 2, 'baseline', **options)
            with self.assertRaisesRegex(ValueError, 'fewer whole-table counts'):
                validate_source_trace(FEATURES + filtered * 3 + logged(count), 'baseline', **options)
        # A page in the log is a request too, even when the caller planned none.
        page = logged('SELECT ST_AsBinary(geom) ' + ' '.join(HONUA_SEEK_PAGE.split()))
        validate_source_trace(page + logged(PLAIN_TOTAL), 'baseline')
        with self.assertRaisesRegex(ValueError, 'fewer whole-table counts'):
            validate_source_trace(page + filtered, 'baseline')
        # A count that is only a fallback, or counts a part, is not a source count.
        for sql in (f'SELECT COALESCE((SELECT n FROM honua.kept), ({PLAIN_TOTAL}))', f'{PLAIN_TOTAL} LIMIT 1',
                    f'SELECT COUNT(*)::bigint FROM (SELECT 1 FROM {SOURCE} WHERE id < 5) AS part'):
            self.assertIsNone(whole_table_count(sql, {('public', 'bench_points')}))
        manifest = {'protocol': 'ogc', 'corpus': {'requests': [
            {'id': 'page', 'offset': 0}, {'id': 'box', 'bbox': [0, 0, 1, 1]}, {'id': 'edge', 'boundary_id': 1},
            {'id': 'equal', 'filter': 'id = 1'}]}}
        # The page and the reverse-order request that preflight adds.
        self.assertEqual({('public', 'bench_points'): 2}, source_trace_options(manifest)['unfiltered_totals'])
        self.assertEqual({}, source_trace_options({**manifest, 'protocol': 'gsr'})['unfiltered_totals'])

    def test_every_profile_that_keeps_reuse_off_rejects_each_remembered_statement(self):
        for profile in sorted(HONUA_PROFILES.keys() - CACHE_ASSISTED_PROFILES.keys()):
            for sql in (TOTAL, OFFSET_PAGE, first_page(), SEEK_PAGE, STORE, with_empty_basis(TOTAL), skipping(TOTAL, 1)):
                with self.subTest(profile=profile, sql=sql[:60]), self.assertRaisesRegex(ValueError, 'must not reuse totals'):
                    validate_source_trace(COUNT + FEATURES + logged(sql), profile)

    def test_store_needs_its_own_earlier_count_on_the_same_session(self):
        def on(pid, sql):
            return logged(sql).replace('[42]', f'[{pid}]')

        # The server only ever sends the lookup with its scan as the fallback, so that statement is the count.
        for count in (TOTAL, OFFSET_PAGE, SEEK_PAGE, skipping(TOTAL, 1), PLAIN_TOTAL, SKIPPING_TOTAL):
            base = SOURCE_OIDS + FEATURES
            validate_source_trace(base + on(7, count) + stored(7), REUSE)
            for trace in (stored(7), stored(7) + on(7, count), on(8, count) + stored(7),
                          on(7, count) + stored(7) + stored(7, snapshot='701:701:')):
                with self.subTest(count=count[:60]), self.assertRaisesRegex(ValueError, 'without an earlier count'):
                    validate_source_trace(base + trace, REUSE)
            # The second lookup can be a hit, unless another snapshot made it scan.
            validate_source_trace(base + (on(7, count) + stored(7)) + on(7, count) + stored(7, snapshot='701:705:702'), REUSE)
            with self.assertRaisesRegex(ValueError, 'twice in one database snapshot'):
                validate_source_trace(base + (on(7, count) + stored(7)) * 2, REUSE)

    def test_store_is_bound_to_the_table_that_was_counted(self):
        options = {'allowed_tables': {('public', 'bench_points'), ('public', 'bench_roads')}}
        roads = logged(TOTAL.replace('bench_points', 'bench_roads'))
        base = SOURCE_OIDS + FEATURES
        validate_source_trace(base + roads + stored(oid=16500), REUSE, **options)
        for trace in (roads + stored(), logged(TOTAL) + stored(oid=16500),
                      logged(f'{PLAIN_TOTAL} WHERE "category" = $1') + stored()):
            with self.assertRaisesRegex(ValueError, 'without an earlier count of its table'):
                validate_source_trace(base + trace, REUSE, **options)
        for trace in (base + logged(TOTAL) + stored(oid=99), base + logged(TOTAL) + stored(session=8),
                      base + logged(TOTAL) + logged(STORE), FEATURES + logged(TOTAL) + stored()):
            with self.assertRaisesRegex(ValueError, 'without a known table'):
                validate_source_trace(trace, REUSE, **options)
        # The statement that asks for the OID does not name one.
        for statement in record_source_oids([('public', 'bench_points')]):
            with self.assertRaisesRegex(ValueError, 'without a known table'):
                validate_source_trace(logged(statement) + FEATURES + logged(TOTAL) + stored(), REUSE)

    def test_automatic_profile_with_reuse_keeps_its_planner_checks(self):
        with self.assertRaisesRegex(ValueError, 'planner-profile'):
            validate_source_trace(BOUND_CAPTURE, 'automatic-bounded-remembered-totals')

    def test_outer_projection_is_pinned_for_every_page_and_mode(self):
        extra = ', honua.cached_total($3) AS real_total'
        for name, (sql, bind) in SHAPES.items():
            if name == 'count':
                continue
            for statement in (sql, without_memo(sql), skipping(sql, bind), skipping(without_memo(sql), bind)):
                last = '"description" AS __honua_native_attribute_7'
                for original, replacement in (
                    (last, last + extra), (last, last + ', cached_total($3) AS real_total'), (last, last + ', $3 AS real_total'),
                    (last, '"description" AS total'), (' AS attributes', ' AS attributes' + extra),
                    ('SELECT "id"::bigint AS objectid', 'SELECT "id"::bigint + 1 AS objectid'),
                    ("''::bytea", 'honua.cached_shape("id")'), ('$11::text', '$10::text'),
                ):
                    with self.subTest(shape=name, replacement=replacement):
                        self.assertIn(original, statement)
                        self.assert_rejected(statement.replace(original, replacement, 1))

    def test_summed_ordinate_geometry_is_accepted_only_as_captured(self):
        _, separator, rest = without_memo(OFFSET_PAGE).partition(' AS geometry,')
        summed = f'SELECT {SUMMED_ORDINATES}{separator}{rest}'
        validate_source_trace(logged(summed), REUSE)
        for original, replacement in (
            (') * 0, 0) = 0', ') * 0, 0) >= 0'), ('+ ST_ZMax("geom"::geometry)', ''),
            ('THEN "geom"::geometry END', 'THEN ST_Simplify("geom"::geometry, 1) END'),
            ('"id"::bigint AS objectid', '"id"::bigint + 1 AS objectid'),
        ):
            with self.subTest(replacement=replacement):
                self.assertIn(original, summed)
                self.assert_rejected(summed.replace(original, replacement, 1))

    def test_no_source_read_may_call_a_function_of_another_schema(self):
        for call in ('honua.cached_total($3)', '"honua"."cached_total"()'):
            for sql in (f'SELECT ST_AsBinary(geom), {call} FROM {SOURCE}', f'SELECT COUNT(*) FROM {SOURCE} WHERE id < {call}'):
                with self.subTest(sql=sql):
                    self.assert_rejected(sql)
        # A division by a parenthesized value is not a call.
        validate_source_trace(COUNT + logged(f"SELECT ST_AsBinary(geom), n.reach / (2), 'a.b(' FROM {SOURCE} AS n"), 'baseline')

    def test_each_page_alone_proves_its_projection_but_not_a_count(self):
        for page in (OFFSET_PAGE, first_page(), first_page().replace(' OFFSET $14', ''), SEEK_PAGE):
            with self.subTest(page=page[-120:]):
                result = validate_source_trace(logged(page), REUSE, require_counts=False)
                self.assertEqual((1, 0, 1), (result['feature_queries'], result['source_count_queries'],
                                             result['count_capable_queries']))

    def test_plain_totals_from_older_servers_keep_their_receipt(self):
        plain = without_memo(OFFSET_PAGE)
        for trace in (COUNT + FEATURES, execution(EXACT_SEEK), logged(plain)):
            result = validate_source_trace(trace, REUSE)
            self.assertEqual(1, result['source_count_queries'])
            self.assertFalse([key for key in result if key.startswith(('remembered', 'count_capable'))])

    def test_count_of_another_corpus_table_pins_that_table_throughout(self):
        tables = {('public', 'bench_points'), ('public', 'bench_roads')}
        roads = TOTAL.replace('bench_points', 'bench_roads')
        result = validate_source_trace(FEATURES + COUNT + logged(roads), REUSE, allowed_tables=tables)
        self.assertEqual(1, result['count_capable_queries'])
        self.assert_rejected(roads)
        parts = TOTAL.split('bench_points')
        for index in range(1, len(parts)):
            changed = 'bench_points'.join(parts[:index]) + 'bench_roads' + 'bench_points'.join(parts[index:])
            with self.subTest(index=index):
                self.assert_rejected(changed, allowed_tables=tables)

    def test_tampered_totals_are_rejected_in_every_shape(self):
        shapes = {'count': TOTAL, 'offset': OFFSET_PAGE, 'first': first_page(), 'seek': SEEK_PAGE}
        snapshot = ("     AND pg_catalog.split_part(remembered.total, ' ', 2) = "
                    "pg_catalog.pg_current_snapshot()::pg_catalog.text\n")
        for original, replacement in (
            (snapshot, ''),
            ('pg_catalog.pg_backend_pid()::pg_catalog.text', "'1'"),
            (f'SELECT COUNT(*)::bigint FROM {SOURCE}', 'SELECT COUNT(*)::bigint FROM other.cached_points'),
            (f'SELECT COUNT(*)::bigint FROM {SOURCE}', f'SELECT COUNT(*)::bigint FROM {SOURCE} JOIN pg_catalog.pg_class ON true'),
            (f'(SELECT COUNT(*)::bigint FROM {SOURCE})', '1000000'),
            (f'(SELECT COUNT(*)::bigint FROM {SOURCE})', f'1000000 /* (SELECT COUNT(*)::bigint FROM {SOURCE}) */'),
            ('AS total) AS remembered', 'AS total FROM pg_catalog.pg_class) AS remembered'),
            ("'honua.table_total_'", "'honua.other_total_'"),
            ('SELECT COUNT(*)::bigint', 'SELECT COUNT(*)::bigint + 1'),
            ('NOT pg_catalog.pg_is_in_recovery()', 'pg_catalog.pg_is_in_recovery()'),
            ('AS __honua_total_basis', 'AS __honua_total_basis, (SELECT relname FROM pg_catalog.pg_class LIMIT 1)'),
            ('(SELECT CASE\n    WHEN NOT', '-- note\n(SELECT CASE\n    WHEN NOT'),
        ):
            for name, sql in shapes.items():
                with self.subTest(shape=name, original=original, replacement=replacement):
                    self.assertIn(original, sql)
                    self.assert_rejected(sql.replace(original, replacement, 1))

    def test_renaming_every_marker_does_not_turn_a_lookup_into_count_evidence(self):
        self.assert_rejected(TOTAL.replace('honua.table_total_', 'x').replace('__honua_total_basis', 'x'))

    def test_page_source_and_binds_stay_pinned(self):
        for sql, original, replacement in (
            (OFFSET_PAGE, f'"__honua_page_order_0" FROM {SOURCE}', '"__honua_page_order_0" FROM other.cached_points'),
            (OFFSET_PAGE, f'"__honua_page_order_0" FROM {SOURCE}', f'"__honua_page_order_0" FROM {SOURCE} JOIN pg_catalog.pg_class ON true'),
            (OFFSET_PAGE, 'LIMIT $12 OFFSET $13', 'LIMIT $13 OFFSET $12'),
            (OFFSET_PAGE, 'LIMIT $12 OFFSET $13', 'LIMIT $12'),
            (first_page(), 'OVER () = $12', 'OVER () = $13'),
            (first_page(), 'ELSE 0 END AS __honua_matched_total', 'ELSE 1 END AS __honua_matched_total'),
            (SEEK_PAGE, 'total_rows <= $12', 'total_rows < $12'),
            (SEEK_PAGE, 'AND i.indisunique', ''),
            (SEEK_PAGE, 'page_source.__honua_matched_total', '-page_source.__honua_matched_total'),
        ):
            with self.subTest(original=original, replacement=replacement):
                self.assertIn(original, sql)
                self.assert_rejected(sql.replace(original, replacement, 1))

    def test_store_command_is_not_feature_or_count_evidence(self):
        result = validate_source_trace(SOURCE_OIDS + COUNT + FEATURES + stored(), REUSE)
        self.assertEqual((1, 1), (result['feature_queries'], result['source_count_queries']))
        self.assertEqual((0, 1), (result['count_capable_queries'], result['remembered_total_stores']))
        with self.assertRaises(ValueError):
            validate_source_trace(logged(STORE), REUSE)
        for original, replacement in (
            ('pg_catalog.pg_am storage', 'honua.features storage'),
            ("storage.amname = 'heap'", 'true'),
            ('$2, false)', '$2, false), (SELECT count(*) FROM public.bench_points)'),
        ):
            with self.subTest(original=original):
                self.assertIn(original, STORE)
                self.assert_rejected(STORE.replace(original, replacement, 1))

    def test_report_discloses_that_totals_may_be_remembered(self):
        manifest = {'mode': 'diagnostic', 'profile': 'source', 'repetitions': 1,
                    'servers': ['honua'], 'scenarios': [], 'binding': 'test', 'honua_profile': REUSE}
        attempt = {'id': 'pair1-honua', 'server': 'honua', 'repetition': 1, 'status': 'passed', 'rows': {}}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / attempt['id']
            path.mkdir()
            (path / 'source-query.json').write_text(json.dumps(validate_source_trace(BOUND_CAPTURE, REUSE)))
            (path / 'source-query.log').write_text(BOUND_CAPTURE)
            result = report(temp, manifest, [attempt])
            self.assertFalse([value for value in result['failures'] if 'source-query' in value])
            self.assertIn('4 Honua exact-total statements may reuse a session total', (Path(temp) / 'report.md').read_text())


FIXTURE = (Path(__file__).parent / 'fixtures' / 'honua-aggregate-skipping-counts.log').read_text()
PROBE, INDEX_LOOKUP, SKIPPING_TOTAL = executed_statements(FIXTURE)
PLAIN_TOTAL = f'SELECT COUNT(*)::bigint FROM {SOURCE}'


def skipping(sql, bind):
    """Bind the skipped rows at the scan, which moves every later bind up by one."""
    sql = re.sub(r'\$(\d+)', lambda match: f'${int(match[1]) + (int(match[1]) >= bind)}', sql)
    return sql.replace(PLAIN_TOTAL, SKIPPING_TOTAL.replace('$1:', f'${bind}:'), 1)


# Each statement and the bind position at which its count appears.
SHAPES = {'count': (TOTAL, 1), 'offset': (OFFSET_PAGE, 12), 'first': (first_page(), 13), 'seek': (SEEK_PAGE, 12)}


def with_empty_basis(sql):
    """The basis column of newer servers, from the server source: empty when the total was remembered."""
    old = re.compile(r"""WHEN NOT pg_catalog\.pg_is_in_recovery\(\)
     AND (?P<name>[^\n]*)
     AND (?P<remembered>\(SELECT CASE.*? AS remembered\)) IS NULL
""", re.DOTALL)
    changed, count = old.subn(lambda match: f"""WHEN {match['remembered']} IS NOT NULL THEN ''
    WHEN NOT pg_catalog.pg_is_in_recovery() AND {match['name']}
""", sql)
    assert count == 1
    return changed


class EmptyBasisTests(unittest.TestCase):
    def variants(self):
        for name, (sql, bind) in SHAPES.items():
            yield name, with_empty_basis(sql), 0
            yield f'{name}, skipped rows', with_empty_basis(skipping(sql, bind)), 1

    def test_new_basis_is_accepted_in_every_shape(self):
        for name, sql, skipped in self.variants():
            with self.subTest(shape=name):
                result = validate_source_trace(COUNT + FEATURES + logged(sql), REUSE)
                self.assertEqual((1, 1, skipped), (result['source_count_queries'], result['count_capable_queries'],
                                                   result.get('count_capable_aggregate_skipping_queries', 0)))
                with self.assertRaisesRegex(ValueError, 'Unexpected Honua'):
                    validate_source_trace(COUNT + FEATURES + logged(sql))  # GeoServer

    def test_tampered_new_basis_is_rejected_in_every_shape(self):
        for original, replacement in (
            ("AS remembered) IS NOT NULL THEN ''", "AS remembered) IS NULL THEN ''"),
            ("AS remembered) IS NOT NULL THEN ''", "AS remembered) IS NOT NULL THEN 'x'"),
            ("AS remembered) IS NOT NULL THEN ''", 'AS remembered) IS NOT NULL THEN NULL'),
            ('WHEN NOT pg_catalog.pg_is_in_recovery() AND ', 'WHEN '),
            ('WHEN NOT pg_catalog.pg_is_in_recovery() AND ', 'WHEN NOT pg_catalog.pg_is_in_recovery() OR '),
            ("""AS remembered) IS NOT NULL THEN ''\n    WHEN NOT""", 'AS remembered) IS NULL AND NOT'),
        ):
            for name, sql, _ in self.variants():
                with self.subTest(shape=name, original=original, replacement=replacement):
                    self.assertEqual(1, sql.count(original))
                    with self.assertRaises(ValueError):
                        validate_source_trace(COUNT + FEATURES + logged(sql.replace(original, replacement)), REUSE)


class AggregateSkippingCountTests(unittest.TestCase):
    def assert_rejected(self, sql, **options):
        with self.assertRaises(ValueError):
            validate_source_trace(COUNT + FEATURES + logged(sql), REUSE, **options)

    def variants(self):
        for name, (sql, bind) in SHAPES.items():
            yield f'{name}, memo on', skipping(sql, bind)
            yield f'{name}, memo off', skipping(without_memo(sql), bind)

    def test_every_shape_is_accepted_in_every_mode(self):
        for name, (sql, bind) in SHAPES.items():
            for memo in (True, False):
                for skip in (True, False):
                    with self.subTest(shape=name, memo=memo, skip=skip):
                        statement = sql if memo else without_memo(sql)
                        self.assertEqual(memo, 'honua.table_total_' in statement)
                        statement = skipping(statement, bind) if skip else statement
                        self.assertEqual(skip, 'num_nonnulls' in statement)
                        result = validate_source_trace(FEATURES + logged(statement), REUSE if memo else 'baseline', require_counts=not memo)
                        self.assertEqual(1 if name == 'count' else 2, result['feature_queries'])
                        self.assertEqual(int(not memo and not skip), result['source_count_queries'])
                        self.assertEqual(int(memo), result.get('count_capable_queries', 0))
                        self.assertEqual(int(skip and not memo), result.get('aggregate_skipping_count_queries', 0))
                        self.assertEqual(int(skip and memo), result.get('count_capable_aggregate_skipping_queries', 0))
                        self.assertEqual(skip, 'aggregate_skipping_count_queries' in result)

    def test_memo_off_count_is_the_text_the_server_tests_expect(self):
        self.assertEqual(PLAIN_TOTAL, without_memo(TOTAL))
        self.assertEqual(SKIPPING_TOTAL, skipping(without_memo(TOTAL), 1))

    def test_scan_behind_a_remembered_total_does_not_prove_a_count(self):
        with self.assertRaisesRegex(ValueError, 'plain source count or a stored total'):
            validate_source_trace(FEATURES + logged(skipping(TOTAL, 1)), REUSE)
        result = validate_source_trace(SOURCE_OIDS + FEATURES + logged(skipping(TOTAL, 1)) + stored(), REUSE)
        self.assertEqual(1, result['count_capable_aggregate_skipping_queries'])

    def test_columns_are_the_single_column_btree_indexes_of_the_generated_tables(self):
        root = Path(__file__).resolve().parents[1]
        text = ''.join((root / 'data' / name / 'generate.py').read_text() for name in ('small', 'complex'))
        indexes = {(table, 'id') for table in re.findall(r'CREATE TABLE (\w+) \(\s+id\s+SERIAL PRIMARY KEY', text)}
        indexes |= set(re.findall(r'ON (\w+) USING btree \((\w+)(?: varchar_pattern_ops)?\)', text))
        self.assertEqual(indexes, {(name, column) for (_, name), columns in COUNTING_COLUMNS.items() for column in columns})

    def test_each_table_accepts_only_its_own_indexed_columns(self):
        tables = set(COUNTING_COLUMNS)
        candidates = {column for columns in COUNTING_COLUMNS.values() for column in columns} | {'population', 'geom', 'length_m'}
        for (schema, name), columns in COUNTING_COLUMNS.items():
            for column in sorted(candidates):
                sql = SKIPPING_TOTAL.replace('bench_points', name).replace('"status"', f'"{column}"')
                with self.subTest(table=name, column=column):
                    if column in columns:
                        result = validate_source_trace(FEATURES + logged(sql), 'baseline', allowed_tables=tables)
                        self.assertEqual(1, result['aggregate_skipping_count_queries'])
                        if name != 'bench_points':
                            self.assert_rejected(sql)
                    else:
                        self.assert_rejected(sql, allowed_tables=tables)

    def test_tampered_scans_are_rejected_in_every_shape(self):
        scan = f'FROM (SELECT "status" FROM {SOURCE} OFFSET'
        fallback = f'ELSE ({PLAIN_TOTAL}) END'
        for original, replacement in (
            (scan, 'FROM (SELECT "status" FROM "public"."bench_roads" OFFSET'),
            (scan, 'FROM (SELECT "status" FROM other.cached_points OFFSET'),
            (scan, f'FROM (SELECT "status" FROM {SOURCE} WHERE "id" > 5 OFFSET'),
            (scan, f'FROM (SELECT "status" FROM {SOURCE} LIMIT 5 OFFSET'),
            (scan, f'FROM (SELECT "status" FROM {SOURCE} JOIN pg_catalog.pg_class ON true OFFSET'),
            (scan, f'FROM (SELECT "category" FROM {SOURCE} OFFSET'),
            (fallback, 'ELSE (SELECT COUNT(*)::bigint FROM "public"."bench_roads") END'),
            (fallback, f'ELSE ({PLAIN_TOTAL} WHERE "id" > 5) END'),
            (fallback, 'END'),
            (fallback, 'ELSE 1000000 END'),
            (fallback, f'ELSE 1000000 /* ({PLAIN_TOTAL}) */ END'),
            ('rest."status"', 'rest."country_code"'),
            ('pg_catalog.num_nonnulls(rest."status")', 'rest."status"'),
            ('pg_catalog.num_nonnulls(', 'pg_catalog.num_nulls('),
            ('tail.remaining > 0', 'tail.remaining >= 0'),
            ('::pg_catalog.int8 + tail.remaining', '::pg_catalog.int8 + tail.remaining + 1'),
            ('SELECT CASE WHEN tail', 'SELECT /* note */ CASE WHEN tail'),
        ):
            for name, sql in self.variants():
                with self.subTest(shape=name, original=original, replacement=replacement):
                    self.assertIn(original, sql)
                    self.assert_rejected(sql.replace(original, replacement, 1),
                                         allowed_tables={('public', 'bench_points'), ('public', 'bench_roads')})

    def test_skipped_rows_have_their_own_bind(self):
        for name, sql in self.variants():
            bind = int(re.search(r'THEN \$(\d+)::pg_catalog.int8', sql)[1])
            for original, changed in ((f'OFFSET ${bind}::', f'OFFSET ${bind + 1}::'), (f'${bind}::pg_catalog.int8', '1000::pg_catalog.int8'),
                                      (f'${bind}::pg_catalog.int8', f'${bind + 7}::pg_catalog.int8')):
                with self.subTest(shape=name, changed=changed):
                    self.assertIn(original, sql)
                    self.assert_rejected(sql.replace(original, changed))
        page = skipping(without_memo(OFFSET_PAGE), 12)
        self.assert_rejected(page.replace('LIMIT $13 OFFSET $14', 'LIMIT $12 OFFSET $13'))
        self.assert_rejected(page.replace('LIMIT $13 OFFSET $14', 'LIMIT $14 OFFSET $13'))

    def test_page_projection_and_source_stay_pinned_without_the_memo(self):
        for name in ('offset', 'first', 'seek'):
            sql, bind = SHAPES[name]
            sql = skipping(without_memo(sql), bind)
            page = 'AS __honua_matched_total FROM ' if name == 'seek' else '"__honua_page_order_0" FROM '
            for original, replacement in (
                (page + SOURCE, page + 'other.cached_points'),
                ('AS __honua_matched_total', '+ 1 AS __honua_matched_total'),
                ('SELECT "id"::bigint', 'SELECT (SELECT oid FROM pg_catalog.pg_class LIMIT 1), "id"::bigint'),
            ):
                with self.subTest(shape=name, original=original):
                    self.assertIn(original, sql)
                    self.assert_rejected(sql.replace(original, replacement, 1))

    def test_probe_and_index_lookup_are_neither_features_nor_counts(self):
        planning = logged(PROBE) + logged(INDEX_LOOKUP)
        result = validate_source_trace(COUNT + FEATURES + planning, 'baseline')
        self.assertEqual((1, 1, 1, 1), tuple(result[key] for key in (
            'feature_queries', 'source_count_queries', 'count_plan_probes', 'count_index_lookups')))
        for evidence in (COUNT, FEATURES):
            with self.assertRaises(ValueError):
                validate_source_trace(evidence + planning, 'baseline')
        self.assertNotIn('count_plan_probes', validate_source_trace(COUNT + FEATURES, 'baseline'))

    def test_other_explains_and_index_lookups_are_rejected(self):
        roads = PROBE.replace('bench_points', 'bench_roads')
        self.assert_rejected(roads)
        validate_source_trace(COUNT + FEATURES + logged(roads), 'baseline',
                              allowed_tables={('public', 'bench_points'), ('public', 'bench_roads')})
        for sql in (PROBE.replace('(FORMAT JSON)', '(ANALYZE, FORMAT JSON)'), PROBE + ' WHERE "id" > 5',
                    PROBE.replace(SOURCE, 'other.cached_points'), f'EXPLAIN SELECT "geom" FROM {SOURCE}',
                    '/* note */ ' + PROBE,
                    INDEX_LOOKUP.replace('i.indnatts = 1', 'i.indnatts = 2'),
                    INDEX_LOOKUP + f' AND EXISTS (SELECT FROM {SOURCE})'):
            with self.subTest(sql=sql):
                self.assert_rejected(sql)

    def test_geoserver_trace_rejects_every_new_shape(self):
        validate_source_trace(COUNT + FEATURES)
        for sql in (PROBE, INDEX_LOOKUP, *(sql for _, sql in self.variants())):
            with self.subTest(sql=sql[:80]), self.assertRaisesRegex(ValueError, 'Unexpected Honua'):
                validate_source_trace(COUNT + FEATURES + logged(sql))

    def test_report_lists_the_scans_and_probes(self):
        manifest = {'mode': 'diagnostic', 'profile': 'source', 'repetitions': 1,
                    'servers': ['honua'], 'scenarios': [], 'binding': 'test'}
        attempt = {'id': 'pair1-honua', 'server': 'honua', 'repetition': 1, 'status': 'passed', 'rows': {}}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / attempt['id']
            path.mkdir()
            (path / 'source-query.json').write_text(json.dumps(validate_source_trace(FIXTURE + FEATURES, 'baseline')))
            (path / 'source-query.log').write_text(FIXTURE + FEATURES)
            result = report(temp, manifest, [attempt])
            self.assertFalse([value for value in result['failures'] if 'source-query' in value])
            text = (Path(temp) / 'report.md').read_text()
            self.assertIn('1 Honua exact totals scanned every row but skipped the aggregate for most', text)
            self.assertIn('1 Honua count plan probes and 1 index lookups', text)


if __name__ == '__main__':
    unittest.main()
