import importlib
import sys
import unittest
from pathlib import Path

DRIVER = Path(__file__).resolve().parents[1] / "scripts/honua-performance/follow-up/metadata"
sys.path.insert(0, str(DRIVER))
bbox_window = importlib.import_module("bbox_window")

sys.path.remove(str(DRIVER))


def snapshot(rows, info="same"):
    return {"container": "dedicated", "info": info, "entries": {
        key: {**dict.fromkeys(bbox_window.COUNTERS, 0), "since": since, "group": group, "calls": n}
        for key, since, group, n in rows
    }}


class BboxStatementWindowTests(unittest.TestCase):
    def test_distinguishes_page_and_two_count_shapes(self):
        table = 'FROM "public"."bench_points"'
        page = 'SELECT "id", ST_AsEWKB("geom") ' + table + ' ORDER BY "id" ASC LIMIT $1'
        bounded = f'SELECT count(*) AS gt_result_ FROM (SELECT * {table} LIMIT $1) gt_limited_'
        full = f'SELECT COUNT(*)::bigint {table} WHERE ST_Intersects(geom, $1)'
        self.assertEqual([bbox_window.category(sql) for sql in (page, bounded, full)],
                         ["source_page", "source_bounded_count", "source_full_count"])

    def test_combined_mask_statement_is_distinct_from_execution_check(self):
        table = "FROM honua.rbac_field_mask_policies WHERE service = $1"
        combined = f'SELECT attribute COLLATE pg_catalog."C", bool_or(role = $2) {table}'
        role = f'SELECT policy_id, role, attribute {table} AND (role = $2 OR role = $3)'
        all_masks = f'SELECT policy_id, role, attribute {table}'
        self.assertEqual([bbox_window.category(sql) for sql in (combined, role, all_masks)],
                         ["combined_masks", "role_masks", "all_masks"])

    def test_new_and_existing_statement_ids_are_summed_within_the_same_group(self):
        before = snapshot([("x", "t0", "source_page", 3)])
        after = snapshot([("x", "t0", "source_page", 8), ("y", "t1", "source_page", 2)])
        self.assertEqual(bbox_window.difference(before, after)["source_page"]["calls"], 7)

    def test_rejects_replacements_dropped_entries_resets_and_decreasing_counters(self):
        before = snapshot([("x", "t0", "source_page", 3)])
        for after in (snapshot([("x", "t1", "source_page", 8)]), snapshot([]),
                      snapshot([("x", "t0", "source_page", 8)], info="reset"),
                      snapshot([("x", "t0", "source_page", 2)])):
            with self.subTest(after=after), self.assertRaises(ValueError):
                bbox_window.difference(before, after)
