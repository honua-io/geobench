import importlib
import sys
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
bridge = importlib.import_module("replay-honua-raster-bridge")


class HonuaRasterBridgeTests(unittest.TestCase):
    def test_all_cells_have_adjacent_crossovers_with_equal_global_order(self):
        schedule = list(bridge.replay.order(3, bridge.PRODUCTS, bridge.ARMS))
        self.assertEqual(len(schedule), 84)
        by_cell = {}
        for left, right in zip(schedule[::2], schedule[1::2], strict=True):
            self.assertEqual(left[:3], right[:3])
            self.assertEqual({left[3], right[3]}, set(bridge.ARMS))
            by_cell.setdefault(left[1:3], []).append(left[3])
        self.assertEqual(len(by_cell), 14)
        for arms in by_cell.values():
            self.assertEqual(len(arms), 3)
            self.assertEqual(set(arms), set(bridge.ARMS))
        self.assertEqual(Counter(r[3] for r in schedule[::2]), {"baseline": 21, "candidate": 21})

    def test_database_counts_require_measured_calls_for_both_expected_stages(self):
        sample = {"export": {"111": {"calls": 24, "total_exec_time": 120.0}},
                  "selection": {"222": {"calls": 24, "total_exec_time": 72.0}}, "primary_info": {},
                  "tables": {"raster_data": {"toast_blks_hit": 48, "toast_blks_read": 1}}}
        m = bridge.database_metrics(sample, "cog-export/medium", 24)
        self.assertTrue(m["expected_stage_counts"])
        self.assertEqual(m["stages"]["selection"]["exec_ms_per_attempt"], 3.0)
        self.assertEqual(m["parent_toast_hits_per_attempt"], 2)
        self.assertFalse(bridge.database_metrics(sample, "wcs/medium", 24)["expected_stage_counts"])
        sample["selection"]["222"]["calls"] = 32
        self.assertFalse(bridge.database_metrics(sample, "cog-export/medium", 24)["expected_stage_counts"])

    def test_warmups_all_precede_snapshot_and_snapshot_precedes_measured_calls(self):
        events = []

        def request(conn, route, index, worker, phase):
            events.append(phase)
            return {"phase": phase}

        with patch.object(bridge.replay, "get", side_effect=request):
            rows = bridge.replay.block("http://localhost", "/", 4, 12, 2, lambda: events.append("snapshot"))
        self.assertEqual(events, ["warm"] * 8 + ["snapshot"] + ["measure"] * 12)
        self.assertEqual(len(rows), 20)
