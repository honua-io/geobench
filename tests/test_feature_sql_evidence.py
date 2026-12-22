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
    HONUA_SEEK_PAGE,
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


if __name__ == '__main__':
    unittest.main()
