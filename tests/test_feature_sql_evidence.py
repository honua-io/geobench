import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from feature_evidence import report
from feature_sql_evidence import (
    EXACT_TOTAL_SEEK_PAGE,
    GUARDED_SEEK_PAGE,
    HONUA_PAGE_SELECT,
    HONUA_SEEK_PAGE,
    executed_statements,
    source_trace_options,
    validate_source_trace,
)


def execution(sql, phase='execute <unnamed>'):
    return f'2026-09-28 12:00:00.000 UTC [42] LOG:  duration: 1.0 ms  {phase}: {sql}\n'


COUNT = execution('SELECT count(*) FROM "public"."bench_points"')
FEATURES = execution('SELECT ST_AsBinary(geom) FROM (SELECT geom FROM "public"."bench_points" LIMIT 100) page')
EXACT_SEEK = 'SELECT ST_AsBinary(geom), page_source.__honua_matched_total ' + ' '.join(EXACT_TOTAL_SEEK_PAGE.split())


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
        native = EXACT_SEEK.replace(' FROM (WITH', ', "category" FROM (WITH')
        for index in range(1, 5):
            native = native.replace(f'${index}', f'${index + 11}')
        self.assertEqual(result, validate_source_trace(execution(native), 'baseline'))
        # The server appends the derived table's closing parenthesis directly to the OFFSET branch.
        for statement in (EXACT_SEEK, native):
            compact = statement.replace(') ) AS page_source', ')) AS page_source')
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
            ('ST_AsBinary(geom)', 'NULL'),
            ('page_source.__honua_matched_total', '0 /* , page_source.__honua_matched_total, */'),
            ('page_source.__honua_matched_total', 'page_source.__honua_matched_total + 1'),
            ('page_source.__honua_matched_total', '-page_source.__honua_matched_total'),
            ('page_source.__honua_matched_total', 'greatest(1, page_source.__honua_matched_total, 2)'),
            ('ST_AsBinary(geom)', 'ST_AsBinary(geom), (SELECT id FROM pg_catalog.pg_class)'),
            ('page_source.__honua_matched_total', 'page_source.__honua_matched_total, 0 -- note\n\t, (SELECT count(*) FROM other.cached_points)'),
            ('COUNT(*)::bigint', 'COUNT(*)::bigint + 1'),
            ('total_rows <= $1', 'total_rows < $1'),
            ('total_rows - 1 - $1 < $1', 'total_rows - 1 - $1 < $2'),
            ('DESC LIMIT 1', 'ASC LIMIT 1'),
            ('OFFSET (SELECT total_rows - 1 - $1', 'OFFSET (SELECT total_rows - $1'),
            ('LIMIT 1 OFFSET $1', 'LIMIT 1 OFFSET $12'),
            ('AND i.indisunique', ''),
            ('to_regclass($3)', 'to_regclass($4)'),
            ('(SELECT total_rows FROM honua_exact_total) AS', '0 AS'),
            ('LIMIT $2 OFFSET $1', 'LIMIT $2 OFFSET $2'),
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
            self.assertTrue(any('invalid executed source-query evidence' in value for value in result['failures']))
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


CAPTURED = (Path(__file__).parent / 'fixtures' / 'honua-remembered-totals.log').read_text()
# Captured from one server: count, page at a small offset, store, deep seek page, repeated count.
TOTAL, OFFSET_PAGE, STORE, SEEK_PAGE, _ = executed_statements(CAPTURED)
SOURCE = '"public"."bench_points"'


def logged(sql):
    return execution(sql.replace('\n', '\n\t'))


def first_page():
    """The first-page variant from the server source. The capture has no saturated first page."""
    page = OFFSET_PAGE.replace(', (SELECT COALESCE(', ', CASE WHEN ROW_NUMBER() OVER () = $12 THEN (SELECT COALESCE(')
    page = page.replace(') AS __honua_matched_total', ') ELSE 0 END AS __honua_matched_total')
    return page.replace('LIMIT $12 OFFSET $13', 'LIMIT $13 OFFSET $14')


class RememberedTotalTests(unittest.TestCase):
    def assert_rejected(self, sql, **options):
        with self.assertRaises(ValueError):
            validate_source_trace(COUNT + FEATURES + logged(sql), 'baseline', **options)

    def test_captured_trace_is_accepted_and_disclosed(self):
        result = validate_source_trace(CAPTURED, 'baseline')
        self.assertEqual(2, result['feature_queries'])
        self.assertEqual(0, result['source_count_queries'])
        self.assertEqual(4, result['count_capable_queries'])
        self.assertEqual(1, result['remembered_total_stores'])
        self.assertIn('does not show', result['remembered_total_resolution'])
        self.assertEqual(['public.bench_points'], result['feature_relations'])
        with self.assertRaisesRegex(ValueError, 'remembered table total'):
            validate_source_trace(CAPTURED)  # GeoServer

    def test_totals_that_may_all_be_remembered_do_not_prove_a_count(self):
        remembered = logged(TOTAL) + logged(OFFSET_PAGE) + logged(SEEK_PAGE)
        with self.assertRaisesRegex(ValueError, 'plain source count or a stored total'):
            validate_source_trace(remembered, 'baseline')
        for evidence, plain, stores in ((COUNT, 1, 0), (logged(STORE), 0, 1)):
            result = validate_source_trace(remembered + evidence, 'baseline')
            self.assertEqual((plain, 3, stores), (result['source_count_queries'], result['count_capable_queries'],
                                                  result['remembered_total_stores']))

    def test_session_settings_are_rejected_outside_the_pinned_totals(self):
        setting = "pg_catalog.current_setting('honua.anything')"
        for sql in (f'SELECT ST_AsBinary(geom), {setting} FROM {SOURCE}',
                    f'SELECT id FROM {SOURCE} WHERE id = {setting}::int',
                    OFFSET_PAGE.replace('SELECT ', f'SELECT {setting}, ', 1)):
            with self.subTest(sql=sql[:80]):
                self.assert_rejected(sql)
        # GeoServer and settings read without a source are unaffected.
        validate_source_trace(COUNT + FEATURES + logged(f'SELECT {setting}'), 'baseline')

    def test_each_page_alone_proves_its_projection_but_not_a_count(self):
        for page in (OFFSET_PAGE, first_page(), first_page().replace(' OFFSET $14', ''), SEEK_PAGE):
            with self.subTest(page=page[-120:]):
                result = validate_source_trace(logged(page), 'baseline', require_counts=False)
                self.assertEqual((1, 0, 1), (result['feature_queries'], result['source_count_queries'],
                                             result['count_capable_queries']))

    def test_plain_totals_from_older_servers_keep_their_receipt(self):
        plain = f'SELECT ST_AsBinary(geom), (SELECT COUNT(*)::bigint FROM {SOURCE}) AS __honua_matched_total '
        plain += f'FROM ({HONUA_PAGE_SELECT} ORDER BY "id" LIMIT $1 OFFSET $2) AS page_source'
        for trace in (COUNT + FEATURES, execution(EXACT_SEEK), logged(plain)):
            result = validate_source_trace(trace, 'baseline')
            self.assertEqual(1, result['source_count_queries'])
            self.assertFalse([key for key in result if key.startswith(('remembered', 'count_capable'))])

    def test_count_of_another_corpus_table_pins_that_table_throughout(self):
        tables = {('public', 'bench_points'), ('public', 'bench_roads')}
        roads = TOTAL.replace('bench_points', 'bench_roads')
        result = validate_source_trace(FEATURES + COUNT + logged(roads), 'baseline', allowed_tables=tables)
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
        result = validate_source_trace(COUNT + FEATURES + logged(STORE), 'baseline')
        self.assertEqual((1, 1), (result['feature_queries'], result['source_count_queries']))
        self.assertEqual((0, 1), (result['count_capable_queries'], result['remembered_total_stores']))
        with self.assertRaises(ValueError):
            validate_source_trace(logged(STORE), 'baseline')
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
                    'servers': ['honua'], 'scenarios': [], 'binding': 'test'}
        attempt = {'id': 'pair1-honua', 'server': 'honua', 'repetition': 1, 'status': 'passed', 'rows': {}}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / attempt['id']
            path.mkdir()
            (path / 'source-query.json').write_text(json.dumps(validate_source_trace(CAPTURED, 'baseline')))
            (path / 'source-query.log').write_text(CAPTURED)
            result = report(temp, manifest, [attempt])
            self.assertFalse([value for value in result['failures'] if 'source-query' in value])
            self.assertIn('4 Honua exact-total statements may reuse a session total', (Path(temp) / 'report.md').read_text())


if __name__ == '__main__':
    unittest.main()
