"""Baseline runs keep Honua's remembered table totals off. Other runs are never a win."""

import contextlib
import copy
import hashlib
import io
import json
import os
import re
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import feature_evidence
import full_suite_readiness
import full_suite_report
import table_total_evidence as evidence
from benchmark_config import CACHE_ASSISTED, OMITTED_TOTALS, REMEMBERED_TOTALS_REASON
from feature_contract import (
    CACHE_ASSISTED_PROFILES,
    HONUA_PROFILES,
    honua_planner_settings,
)
from honua_table_totals import binds
from point_query_evidence import POLICIES, count_policies
from postgres_statement_log import executed_statements
from table_total_probe import (
    SERVED_ROWS,
    SERVED_WINDOW,
    redact_probe_log,
    validate_total_probe,
)

SETTING = "Database__ReuseTableTotals"
LEDGER = runpy.run_path(str(ROOT / "scripts/generate-loss-ledger.py"))
REPORT = runpy.run_path(str(ROOT / "scripts/generate-report.py"))
AUDIT = runpy.run_path(str(ROOT / "scripts/audit-fairness.py"))


class ProfileTests(unittest.TestCase):
    def test_only_the_named_profiles_turn_reuse_on(self):
        self.assertEqual({"remembered-totals": "baseline", "automatic-bounded-remembered-totals": "automatic-bounded"},
                         CACHE_ASSISTED_PROFILES)
        for name, options in HONUA_PROFILES.items():
            self.assertEqual("true" if name in CACHE_ASSISTED_PROFILES else "false", options[SETTING], name)
        for name, base in CACHE_ASSISTED_PROFILES.items():
            self.assertEqual({**HONUA_PROFILES[base], SETTING: "true"}, HONUA_PROFILES[name])
            self.assertEqual(honua_planner_settings(base), honua_planner_settings(name))

    def test_compose_and_system_card_default_to_off(self):
        self.assertIn(f'{SETTING}: "${{HONUA_REUSE_TABLE_TOTALS:-false}}"', (ROOT / "docker-compose.yml").read_text())
        self.assertIs(json.loads((ROOT / "system-cards/honua.json").read_text())["tableTotalReuseEnabled"], False)

    def test_feature_report_declares_the_tier_on_every_row(self):
        manifest = {"mode": "diagnostic", "profile": "source", "repetitions": 1, "servers": ["honua", "geoserver"],
                    "scenarios": ["page"], "binding": "test", "corpus": {}}
        row = {"throughput": 1, "latency_ms": {"p50": 1, "p95": 1, "p99": 1}, "counts": {}}
        attempts = [{"id": s, "server": s, "repetition": 1, "status": "passed", "rows": {"page": row}} for s in manifest["servers"]]
        for profile in ("baseline", *CACHE_ASSISTED_PROFILES):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as temp:
                feature_evidence.report(temp, {**manifest, "honua_profile": profile}, copy.deepcopy(attempts))
                saved = json.loads((Path(temp) / "report.json").read_text())
                text = (Path(temp) / "report.md").read_text()
                rows = [saved, *saved["scenarios"]["page"].values(), *saved["paired_ratios"]]
                self.assertEqual(4, len(rows))
                for entry in rows:
                    if profile == "baseline":
                        self.assertNotIn("cache_tier", entry)
                    else:
                        self.assertEqual((CACHE_ASSISTED, REMEMBERED_TOTALS_REASON), (entry["cache_tier"], entry["cache_tier_reason"]))
                self.assertEqual(profile != "baseline", REMEMBERED_TOTALS_REASON in text)


class FullSuiteTests(unittest.TestCase):
    def test_review_excludes_assisted_feature_rows_from_equal_work(self):
        names = ("feature-ogc/page-deep", "feature-gsr/page-deep", "benchmark-pagination/deep")
        for profile, marked in (("automatic-bounded", 0), ("automatic-bounded-remembered-totals", 2)):
            with self.subTest(profile=profile), patch.dict(full_suite_report.suite.PLAN["feature"], {"honua_profile": profile}):
                cells = {name: {"status": "timed"} for name in names}
                full_suite_readiness.flag_comparability(cells, {})
                self.assertEqual([REMEMBERED_TOTALS_REASON] * marked,
                                 [row["diagnostic_reason"] for row in cells.values() if "diagnostic_reason" in row])
                tiers = [full_suite_report.cache_tier(name.split("/")[0]) for name in names]
                self.assertEqual([CACHE_ASSISTED if marked else "baseline"] * 2 + ["baseline"], tiers)
                lines = full_suite_report.table_lines({names[0]: {"status": "withheld", "clients": 1, "reason": "x", "cache_tier": tiers[0]}})
                self.assertEqual(bool(marked), any("Cache-assisted" in line for line in lines))

    def test_plan_pins_the_setting(self):
        for job in full_suite_report.suite.inventory()["jobs"]:
            if job["id"].startswith("benchmark-"):
                self.assertEqual("false", job["env"]["HONUA_REUSE_TABLE_TOTALS"])


GEOSERVER_RUNTIME, GEOSERVER_RECEIPT = evidence.runtime_name("geoserver"), evidence.requests_name("geoserver")
CAPTURED = list(executed_statements((ROOT / "tests/fixtures/honua-remembered-totals.log").read_text()))
COUNT = 'SELECT COUNT(*)::bigint FROM "public"."bench_points"'
NONCE = "0123456789abcdef" * 2
EXACT = {"OgcFeatures__NumberMatchedPolicy": "Exact", "Wfs20__NumberMatchedPolicy": "Exact"}
OMITTED = {"OgcFeatures__NumberMatchedPolicy": "OmitWhenExpensive", "Wfs20__NumberMatchedPolicy": "UnknownWhenExpensive"}
BASELINE = {"tier": "baseline", "reason": None, "count_policies": EXACT}
ASSISTED = {"tier": CACHE_ASSISTED, "reason": REMEMBERED_TOTALS_REASON, "count_policies": EXACT}
METADATA = {"run_nonce": NONCE, "servers": ["honua", "geoserver"], "runs": 1,
            "tests": {"pagination": {"cache_tier": "baseline", "selected_scenarios": ["shallow", "deep"],
                                     "page_offsets": {"shallow": 100, "deep": 90000}}},
            "server_tuning": {"honua": {"reuse_table_totals": False, "max_connection_pool_size": 2,
                                        "number_matched_policy": "Exact", "wfs_number_matched_policy": "Exact"}}}


def without_memo(sql):
    """The captured page as a server that reuses no totals sends it."""
    sql = re.sub(r", \(SELECT CASE\n    WHEN NOT .*? AS __honua_total_basis", "", sql, flags=re.DOTALL)
    return re.sub(r"SELECT COALESCE\(\(SELECT CASE.*? AS remembered\), \((SELECT COUNT\(\*\)::bigint FROM [^)]*)\)\)", r"\1", sql, flags=re.DOTALL)


COUNTED_PAGE, COUNTED_SEEK = without_memo(CAPTURED[1]), without_memo(CAPTURED[3])
PLAIN_PAGE = COUNTED_PAGE.replace(f", ({COUNT}) AS __honua_matched_total", "")


def line(pid, text):
    return f"2026-12-23 12:00:00.000 UTC [{pid}] LOG:  {text}\n"


def executed(sql, pid=50):
    return line(pid, "duration: 1.0 ms  execute <unnamed>: " + sql.replace("\n", "\n\t"))


def served(sql):
    """The page of a server that reads one more row to find the next page. From the server source, not captured."""
    sql = re.sub(r"\$(\d+)", lambda match: f"${int(match[1]) + 1}", sql)
    for old, new in (("AS objectid,\n       ", f"AS objectid,\n       {SERVED_ROWS}"), (" AS geometry,\n       ", f" END AS geometry,\n       {SERVED_ROWS}"),
                     (" AS attributes", " END AS attributes"), (" AS page_source ORDER", f" AS page_source{SERVED_WINDOW} ORDER")):
        assert sql.count(old) == 1, old
        sql = sql.replace(old, new)
    return sql


COUNTED = executed(PLAIN_PAGE) + executed(COUNT)


def probe_log(routes, requests=4, statements=lambda route, number: COUNTED, run=NONCE):
    """Derived from a captured page and the server source, not captured from a probe of a running server."""
    return "".join(line(9, f"geobench table total probe run {run} {route} request {number}") + statements(route, number)
                   for route in routes for number in range(1, requests + 1)) + line(9, f"geobench table total probe run {run} end/end request 0")


class RunEvidence:
    """The receipts that one benchmark run leaves behind."""

    def write(self, *, reuse=False, metadata=METADATA, log=None, policies=EXACT, geoserver=None, **receipt):
        routes = evidence.required_routes(metadata)
        log = probe_log(routes) if log is None else log
        requested = {"HONUA_PORT": "8081", "HONUA_URL": "http://localhost:8081", "GEOSERVER_URL": "http://127.0.0.1:8082"}
        with patch.dict(os.environ, requested):
            urls = {server: evidence.request_urls(metadata, server) for server in ("honua", "geoserver")}
        common = {"routes": routes, "requests_per_route": 4, "run_nonce": NONCE, "geobench_commit": "c" * 40}
        for name, data in (("benchmark-metadata.json", metadata),
                           (evidence.RUNTIME, {"geobench_commit": "c" * 40, "containers": {"honua": "honua-1"}, "services": {"honua": {
                               "image_id": "sha256:a", "reuse_table_totals": reuse, "count_policies": policies}}}),
                           (GEOSERVER_RUNTIME, {"geobench_commit": "c" * 40, "containers": {"geoserver": "geoserver-1"}}),
                           (GEOSERVER_RECEIPT, {**common, "container_id": "geoserver-1", "urls": urls["geoserver"], **(geoserver or {})}),
                           (evidence.PROBE_RECEIPT, {
                               **common, "container_id": "honua-1", "urls": urls["honua"], "honua_image_id": "sha256:a",
                               "count_policies": {route: policies[POLICIES["HONUA_WFS_NUMBER_MATCHED_POLICY" if route.startswith("wfs")
                                                                           else "HONUA_NUMBER_MATCHED_POLICY"]] for route in routes},
                               "returned_totals": {route: policies["OgcFeatures__NumberMatchedPolicy"] == "Exact" for route in routes},
                               "log_sha256": hashlib.sha256(log.encode()).hexdigest(), **receipt})):
            (self.root / name).write_text(json.dumps(data))
        (self.root / evidence.PROBE_LOG).write_text(log)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def reason(self, metadata=METADATA):
        found = evidence.verify(self.root, metadata)
        self.assertEqual("unverified", found["tier"])
        return found["reason"]


class ReceiptTests(RunEvidence, unittest.TestCase):
    def test_only_a_matching_receipt_and_probe_show_a_baseline_run(self):
        self.write()
        self.assertEqual(BASELINE, evidence.verify(self.root, METADATA))
        # A Compose override can replace the requested value.
        self.write(reuse=True)
        self.assertIn("requested table total reuse False but the Honua container received True", self.reason())
        self.write(reuse=None)
        self.assertIn("does not show", self.reason())
        requested = copy.deepcopy(METADATA)
        requested["server_tuning"]["honua"]["reuse_table_totals"] = True
        self.write(reuse=True, metadata=requested)
        self.assertEqual(ASSISTED, evidence.verify(self.root, requested))
        self.write(metadata=requested)
        self.assertIn("container received False", self.reason(requested))
        for changed in ({"routes": ["pagination/shallow"]}, {"requests_per_route": 2}, {"honua_image_id": "sha256:b"}):
            self.write(**changed)
            self.reason()
        for name in (evidence.RUNTIME, evidence.PROBE_RECEIPT, evidence.PROBE_LOG, GEOSERVER_RECEIPT, GEOSERVER_RUNTIME):
            self.write()
            (self.root / name).unlink()
            self.assertIn(name, self.reason())

    def test_receipts_belong_to_one_run(self):
        self.write()
        urls = json.loads((self.root / evidence.PROBE_RECEIPT).read_text())["urls"]
        other_page = {**urls, "pagination/deep": urls["pagination/deep"].replace("90000", "90")}
        other_host = {route: url.replace("localhost", "example.invalid") for route, url in urls.items()}
        for changed, message in (({"run_nonce": "f" * 32}, "run_nonce"), ({"container_id": "honua-2"}, "container_id"),
                                 ({"geobench_commit": "d" * 40}, "geobench_commit"), ({"log_sha256": "0" * 64}, "does not match its receipt"),
                                 ({"urls": other_page}, "other request URLs"), ({"urls": other_host}, "another host"), ({"urls": {}}, "other request URLs")):
            with self.subTest(changed=changed):
                self.write(**changed)
                self.assertIn(message, self.reason())
                if message != "does not match its receipt":
                    self.write(geoserver=changed)
                    self.reason()
        # A copied log and receipt, even with a corrected receipt, hold the nonce of their own run.
        self.write(log=probe_log(evidence.required_routes(METADATA), run="f" * 32))
        self.assertIn("belongs to another run", self.reason())
        for metadata in ({**METADATA, "run_nonce": None}, {**METADATA, "run_nonce": "f" * 32}):
            self.write()
            self.reason(metadata)

    def test_total_must_come_from_a_count_for_the_page(self):
        routes = evidence.required_routes(METADATA)
        page_total = f"({COUNT}) AS __honua_matched_total"
        for name, answer in {
            "separate count": COUNTED,
            "count in a page": executed(COUNTED_PAGE),
            "count in a seek page": executed(COUNTED_SEEK),
        }.items():
            with self.subTest(accepted=name):
                self.write(log=probe_log(routes, statements=lambda route, number, answer=answer: answer))
                self.assertEqual(BASELINE, evidence.verify(self.root, METADATA))
        for name, answer in {
            "unused count CTE beside a constant": executed(COUNTED_SEEK.replace("page_source.__honua_matched_total", "100000 AS __honua_matched_total")),
            "constant beside a separate count": executed(COUNTED_PAGE.replace(page_total, "100000 AS __honua_matched_total")) + executed(COUNT),
            "renamed constant": executed(PLAIN_PAGE.replace(' AS attributes', " AS attributes, 100000 AS total")) + executed(COUNT),
            "count on another session": executed(PLAIN_PAGE) + executed(COUNT, pid=51),
            "count without a page": executed(COUNT),
            "other page layout": COUNTED + executed('SELECT ST_AsBinary("geom"), 100000 AS total FROM "public"."bench_points" LIMIT 100'),
        }.items():
            with self.subTest(rejected=name):
                self.write(log=probe_log(routes, statements=lambda route, number, answer=answer: answer))
                self.assertIn("request 1", self.reason())

    def test_probe_fails_an_image_that_ignores_the_setting(self):
        routes = evidence.required_routes(METADATA)
        lookup, _, store, page, _ = CAPTURED
        for name, statements in {
            "lookup": lambda route, number: executed(lookup),
            "page": lambda route, number: executed(COUNT) + executed(page),
            "store": lambda route, number: executed(COUNT) + (executed(store) if number == 1 else ""),
            "upper case": lambda route, number: executed(COUNT) + executed("SELECT CURRENT_SETTING('HONUA.TABLE_TOTAL_1')"),
        }.items():
            with self.subTest(name=name):
                self.write(log=probe_log(routes, statements=statements))
                self.assertIn("must not reuse totals", self.reason())

    def test_probe_needs_a_source_count_for_every_request_and_a_repeated_session(self):
        routes = evidence.required_routes(METADATA)
        filtered = executed(PLAIN_PAGE) + executed(COUNT + ' WHERE "category" = $1')
        for skipped in range(1, 5):
            self.write(log=probe_log(routes, statements=lambda route, n, skipped=skipped: filtered if n == skipped else COUNTED))
            self.assertIn(f"request {skipped}: returned a total without a source count", self.reason())
        self.write(log=probe_log(routes, statements=lambda route, n: executed(COUNTED_PAGE, pid=50 + n)))
        self.assertIn("No database session answered", self.reason())
        complete = probe_log(routes)
        for log in ("", complete.replace(" request 3\n", " request 2\n"), complete[:complete.rindex("2026")], probe_log(routes[:1])):
            self.write(log=log)
            self.assertIn("does not hold every planned request", self.reason())

    def test_every_measured_total_is_probed(self):
        def routes(**tests):
            return evidence.required_routes({"tests": {name.replace("_", "-"): entry for name, entry in tests.items()}})

        self.assertEqual(["pagination/shallow", "pagination/deep"], evidence.required_routes(METADATA))
        self.assertEqual(["pagination/deep", "wfs-getfeature/base"],
                         routes(pagination={"selected_scenarios": ["deep"]}, wfs_getfeature={"selected_scenarios": ["small", "base"]}))
        self.assertEqual(["pagination/shallow"], routes(wms_getmap={}))
        for tests in ({"pagination": {}}, {"wfs_getfeature": {}}):
            with self.assertRaises(ValueError):
                routes(**tests)
        self.assertEqual("not_applicable", evidence.verify(self.root, {**METADATA, "tests": {"wmts": {}, "wcs": {}}})["tier"])
        self.assertEqual("unverified", evidence.verify(self.root, {**METADATA, "tests": {"wmts": {}, "wms-getmap": {}}})["tier"])

    def test_resume_needs_the_same_setting_and_proven_results(self):
        self.assertIsNone(evidence.check_resume(self.root, False, {}))
        (self.root / "honua-pagination-run1.json").write_text("{}")
        self.write()
        exact = dict.fromkeys(POLICIES, "Exact")
        self.assertEqual("sha256:a", evidence.check_resume(self.root, False, exact))
        self.assertEqual("sha256:a", evidence.check_resume(self.root, False, {}))
        for name, value in zip(POLICIES, ("OmitWhenExpensive", "UnknownWhenExpensive"), strict=True):
            with self.assertRaisesRegex(ValueError, "fresh result directory"):
                evidence.check_resume(self.root, False, {**exact, name: value})
        # The matching GeoServer requests may come later in the run.
        (self.root / GEOSERVER_RECEIPT).unlink()
        self.assertEqual("sha256:a", evidence.check_resume(self.root, False, exact))
        with self.assertRaisesRegex(ValueError, "fresh result directory"):
            evidence.check_resume(self.root, True, exact)
        self.write(reuse=True)
        with self.assertRaisesRegex(ValueError, "cannot be resumed"):
            evidence.check_resume(self.root, False, exact)
        self.write(log="")
        with self.assertRaisesRegex(ValueError, "cannot be resumed"):
            evidence.check_resume(self.root, False, exact)

    def probe(self, *, statements=lambda route, number: COUNTED, restored="-1", metadata=METADATA, total=100000, **options):
        calls, log = [], []
        state = {"threshold": "-1", "shown": 0}

        def run(*args, **_):
            calls.append(args)
            if args[:2] == ("docker", "compose"):
                return "database"
            if args[:2] == ("docker", "logs"):
                return "".join(log)
            if args[-1].startswith("SHOW"):
                state["shown"] += 1
                return "-1" if state["shown"] == 1 else restored
            mark = re.search(r"'(geobench table total probe run [0-9a-f]{32} (\S+) request (\d+))'", args[-1])
            if trace_end := re.search(r"'(geobench trace end \w+)'", args[-1]):
                log.append(line(9, trace_end[1]))
            if mark:
                log.append(line(9, mark[1]))
                state["request"] = mark[2], int(mark[3])
            return ""

        def urlopen(request, timeout):
            log.append(statements(*state["request"]))
            return self.response(total(*state["request"]) if callable(total) else total)

        with patch.object(evidence, "run", run), patch.object(evidence.urllib.request, "urlopen", urlopen):
            try:
                evidence.probe(self.root, metadata, **options)
            finally:
                self.calls = calls
        return calls

    @staticmethod
    def response(total):
        body = {"type": "FeatureCollection", "features": [{}], **({} if total is None else {"numberMatched": total})}
        response = io.BytesIO(json.dumps(body).encode())
        response.status = 200
        return response

    def omitting(self):
        metadata = copy.deepcopy(METADATA)
        metadata["server_tuning"]["honua"].update(evidence.requested_policies(
            {"HONUA_NUMBER_MATCHED_POLICY": "OmitWhenExpensive", "HONUA_WFS_NUMBER_MATCHED_POLICY": "UnknownWhenExpensive"}))
        metadata["tests"]["wfs-getfeature"] = {"cache_tier": "baseline", "selected_scenarios": ["base"]}
        self.write(policies=OMITTED, metadata=metadata,
                   log=probe_log(evidence.required_routes(metadata), statements=lambda route, number: executed(PLAIN_PAGE)))
        return metadata

    def test_every_comparison_path_defaults_to_exact_counts(self):
        compose = (ROOT / "docker-compose.yml").read_text()
        defaults = count_policies([f"{name}={value}" for name, value in re.findall(r'^      (\w+__NumberMatchedPolicy): "\$\{\w+:-(\w+)\}"$', compose, re.MULTILINE)])
        self.assertEqual(EXACT, defaults)
        self.assertEqual({"number_matched_policy": "Exact", "wfs_number_matched_policy": "Exact"}, evidence.requested_policies({}))
        workflow = (ROOT / ".github/workflows/benchmark-on-release.yml").read_text()
        for name in POLICIES:
            self.assertIn(f"{name}=Exact", workflow)
            for job in full_suite_report.suite.inventory()["jobs"]:
                if job["id"].startswith("benchmark-"):
                    self.assertEqual("Exact", job["env"][name])
        self.write()
        self.probe()
        self.assertEqual(BASELINE, evidence.verify(self.root, METADATA))

    def test_omitted_totals_need_a_pinned_page_without_a_total(self):
        metadata = self.omitting()
        for name, page in (("offset", PLAIN_PAGE), ("offset with a served-row guard", served(PLAIN_PAGE)),
                           ("first", PLAIN_PAGE.replace(" OFFSET $13", ""))):
            for total in (None, "unknown"):
                with self.subTest(page=name, total=total):
                    self.probe(statements=lambda route, number, page=page: executed(page), total=total, metadata=metadata)
                    receipt = json.loads((self.root / evidence.PROBE_RECEIPT).read_text())
                    self.assertEqual({"pagination/shallow": "OmitWhenExpensive", "pagination/deep": "OmitWhenExpensive",
                                      "wfs-getfeature/base": "UnknownWhenExpensive"}, receipt["count_policies"])
                    self.assertEqual({**BASELINE, "count_policies": OMITTED}, evidence.verify(self.root, metadata))
        table = '"public"."bench_points"'
        for name, sql in {
            "remembered": PLAIN_PAGE + "; " + CAPTURED[0], "counted page": COUNTED_PAGE, "nothing": None,
            "reverse scan": PLAIN_PAGE.replace('ORDER BY "__honua_page_order_0" ASC', 'ORDER BY "__honua_page_order_0" DESC'),
            "bookmark": PLAIN_PAGE.replace(f"FROM {table}", f'FROM {table} WHERE "id" > $1'),
            "total under another name": PLAIN_PAGE.replace(" AS attributes", " AS attributes, $11 AS n"),
            "one constant row": f"SELECT 1 FROM {table} LIMIT 1",
            "other binds": PLAIN_PAGE.replace("LIMIT $12 OFFSET $13", "LIMIT $12 OFFSET $11"),
            "guard with another limit": served(PLAIN_PAGE).replace(SERVED_ROWS, SERVED_ROWS.replace("$1", "$2"), 1),
            "guard on one column": served(PLAIN_PAGE).replace(SERVED_ROWS, "CASE WHEN true THEN ", 1),
            "total in a guarded page": served(PLAIN_PAGE).replace(" END AS attributes", " END AS attributes, $2 AS n"),
        }.items():
            with self.subTest(rejected=name), self.assertRaises(ValueError):
                self.probe(statements=lambda route, number, sql=sql: executed(sql) if sql else "", total=None, metadata=metadata)
        self.assertEqual(14, max(binds(served(PLAIN_PAGE))))

    def test_no_raw_statement_reaches_the_results_directory(self):
        """Raw statements may hold credentials, and a failed run's results are uploaded too."""
        noise = line(51, "duration: 1.0 ms  statement: SELECT 'hunter2'")
        seen = []

        def total(*_):
            seen.append([path.name for path in self.root.iterdir() if "hunter2" in path.read_text()])
            raise ValueError("request failed")

        self.write()
        for message, options in (
                ("request failed", {"total": total}),
                ("without a pinned source page", {"statements": lambda route, number: noise}),
                ("without a source count", {"statements": lambda route, number: noise + executed(PLAIN_PAGE)}),
                ("Statement logging", {"statements": lambda route, number: noise + COUNTED, "restored": "0"}),
                (None, {"statements": lambda route, number: noise + COUNTED})):
            (self.root / evidence.PROBE_LOG).unlink(missing_ok=True)
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message) if message else contextlib.nullcontext():
                self.probe(**{"statements": lambda route, number: noise + COUNTED, **options})
            self.assertIn("geobench table total probe run", (self.root / evidence.PROBE_LOG).read_text())
            self.assertEqual([], [path.name for path in self.root.iterdir() if "hunter2" in path.read_text()])
        self.assertEqual([[]], seen)
        with patch.object(evidence, "redact_probe_log", side_effect=RuntimeError("redaction")), self.assertRaises(RuntimeError):
            (self.root / evidence.PROBE_LOG).unlink()
            self.probe(statements=lambda route, number: noise + COUNTED)
        self.assertFalse((self.root / evidence.PROBE_LOG).exists())

    def test_a_total_returned_under_an_omitting_policy_needs_its_own_count(self):
        metadata = self.omitting()
        found = {**BASELINE, "count_policies": OMITTED}
        for statements in (COUNTED, executed(COUNTED_PAGE)):
            self.probe(statements=lambda route, number, sql=statements: sql, metadata=metadata)
            self.assertEqual(found, evidence.verify(self.root, metadata))
        # One route returns totals and the others leave them out.
        self.probe(statements=lambda route, number: COUNTED if route.startswith("wfs") else executed(PLAIN_PAGE),
                   total=lambda route, number: 100000 if route.startswith("wfs") else None, metadata=metadata)
        self.assertEqual(found, evidence.verify(self.root, metadata))
        path = self.root / evidence.PROBE_RECEIPT
        receipt = json.loads(path.read_text())
        self.assertEqual({"pagination/shallow": False, "pagination/deep": False, "wfs-getfeature/base": True}, receipt["returned_totals"])
        for totals in (None, {}, dict.fromkeys(receipt["returned_totals"], True), {**receipt["returned_totals"], "wfs-getfeature/base": "yes"}):
            path.write_text(json.dumps({**receipt, "returned_totals": totals}))
            self.assertEqual("unverified", evidence.verify(self.root, metadata)["tier"], totals)
        with self.assertRaisesRegex(ValueError, "without a source count"):
            self.probe(statements=lambda route, number: executed(PLAIN_PAGE), metadata=metadata)
        with self.assertRaisesRegex(ValueError, "read a total"):
            self.probe(statements=lambda route, number: executed(COUNTED_PAGE), total=None, metadata=metadata)
        with self.assertRaisesRegex(ValueError, "some responses"):
            self.probe(total=lambda route, number: 100000 if number == 2 else None, metadata=metadata)
        with self.assertRaisesRegex(ValueError, "No exact total"):
            self.probe(total="100000", metadata=metadata)

    def test_captured_probe_log_verifies_once_it_is_complete(self):
        log = (ROOT / "tests/fixtures/honua-table-total-probe.log").read_text()
        run, routes = "0123456789abcdef" * 2, ["pagination/shallow", "pagination/deep", "wfs-getfeature/base"]
        # The capture was read before its last lines arrived.
        with self.assertRaisesRegex(ValueError, "every planned request"):
            validate_total_probe(log, run, dict.fromkeys(routes, True), 2)
        log += line(9, f"geobench table total probe run {run} end/end request 0")
        validate_total_probe(log, run, dict.fromkeys(routes, True), 2)
        with self.assertRaisesRegex(ValueError, "read a total"):
            validate_total_probe(log, run, dict.fromkeys(routes, False), 2)
        self.assertEqual(log, redact_probe_log(log))

    def test_probe_keeps_only_pinned_statements_and_numeric_binds(self):
        self.write()
        secrets = ("hunter2", "eyJhbGciOi.eyJzdWIi.c2ln", "AKIAIOSFODNN7EXAMPLE", "Bearer abc123", "db7.internal", "fd00::12")
        noise = "".join(line(51, f"duration: 1.0 ms  statement: SELECT '{text}'") + line(51, f"connection received: {text}")
                        + line(51, f"duration: 0.1 ms  execute {text}: SELECT COUNT(*) AS \"{text}\" FROM \"public\".\"bench_roads\"")
                        + f"{text}\n" for text in secrets)
        noise += executed('SELECT COUNT(*) AS AKIAIOSFODNN7EXAMPLE FROM "public"."bench_points"')
        detail = line(50, "x").replace("LOG:  x", "DETAIL:  Parameters: $1 = 'hunter2', $2 = '100', $3 = NULL")
        self.probe(statements=lambda route, number: noise + executed(PLAIN_PAGE) + detail + executed(COUNT) + noise)
        log = (self.root / evidence.PROBE_LOG).read_text()
        for text in secrets:
            self.assertNotIn(text, log)
        self.assertIn("$1 = 'redacted', $2 = '100', $3 = NULL", log)
        self.assertEqual(log, redact_probe_log(log))
        self.assertEqual(BASELINE, evidence.verify(self.root, METADATA))

    def test_container_policy_must_be_known_and_match_the_request(self):
        for policies, message in ((OMITTED, "requested"), ({**EXACT, "OgcFeatures__NumberMatchedPolicy": "Estimated"}, "Unsupported")):
            self.write(policies=policies)
            self.assertIn(message, self.reason())
        self.write()
        runtime = json.loads((self.root / evidence.RUNTIME).read_text())
        runtime["services"]["honua"]["count_policies"] = {}
        (self.root / evidence.RUNTIME).write_text(json.dumps(runtime))
        self.assertIn("missing", self.reason())
        with self.assertRaisesRegex(ValueError, "missing"):
            self.probe()
        self.write()
        with self.assertRaisesRegex(ValueError, "No exact total"):
            self.probe(total=None)

    def test_geoserver_receives_the_same_requests(self):
        self.write()
        (self.root / GEOSERVER_RECEIPT).unlink()
        self.assertIn(GEOSERVER_RECEIPT, self.reason())
        sent = []

        def urlopen(request, timeout):
            sent.append(request.full_url)
            return self.response(None)

        with patch.object(evidence.urllib.request, "urlopen", urlopen), patch.object(evidence, "run", side_effect=AssertionError("traced")):
            evidence.match_requests(self.root, METADATA, "geoserver")
        self.assertEqual([100] * 4 + [90000] * 4, [int(re.search(r"startIndex=(\d+)", url)[1]) for url in sent])
        self.assertEqual(BASELINE, evidence.verify(self.root, METADATA))
        # Every other server of the run needs its own receipt.
        three = {**METADATA, "servers": ["honua", "geoserver", "qgis"]}
        self.assertIn("qgis-table-total-requests.json", self.reason(three))
        (self.root / "qgis-runtime.json").write_text(json.dumps({"geobench_commit": "c" * 40, "containers": {"qgis-server": "qgis-1"}}))
        sent.clear()
        with patch.object(evidence.urllib.request, "urlopen", urlopen):
            evidence.match_requests(self.root, three, "qgis")
        self.assertEqual([100] * 4 + [90000] * 4, [int(re.search(r"/wfs3/collections/bench_points/items.*&offset=(\d+)", url)[1]) for url in sent])
        self.assertEqual(BASELINE, evidence.verify(self.root, three))
        # A run without GeoServer needs no such receipt.
        (self.root / GEOSERVER_RECEIPT).unlink()
        self.assertEqual(BASELINE, evidence.verify(self.root, {**METADATA, "servers": ["honua"]}))

    def test_probe_traces_each_request_and_restores_logging(self):
        self.write()
        (self.root / evidence.PROBE_RECEIPT).unlink()
        calls = [args[-1] for args in self.probe()]
        self.assertLess(calls.index("ALTER SYSTEM SET log_min_duration_statement=0"),
                        calls.index("ALTER SYSTEM SET log_min_duration_statement='-1'"))
        self.assertEqual(BASELINE, evidence.verify(self.root, METADATA))
        urls = json.loads((self.root / evidence.PROBE_RECEIPT).read_text())["urls"]
        self.assertIn("offset=90000", urls["pagination/deep"])

    def test_probe_stops_the_run_on_any_gap(self):
        self.write()
        with self.assertRaisesRegex(ValueError, "without a source count"):
            self.probe(statements=lambda route, number: executed(PLAIN_PAGE))
        self.assertIn("ALTER SYSTEM SET log_min_duration_statement='-1'", [args[-1] for args in self.calls])
        with self.assertRaisesRegex(ValueError, "not restored"):
            self.probe(restored="0")
        with self.assertRaisesRegex(ValueError, "another image"):
            self.probe(resumed_image="sha256:b")
        self.write(reuse=True)
        with self.assertRaisesRegex(ValueError, "container received True"):
            self.probe()

    def test_runner_checks_before_metadata_and_probes_before_load(self):
        script = (ROOT / "scripts/run-benchmark.sh").read_text()
        order = [script.index(text) for text in ("table_total_evidence.py\" check-resume", "\nwrite_run_metadata\n", "capture-runtime.py\" --server",
                                                 "table_total_evidence.py\" probe", "table_total_evidence.py\" match-requests", "[3/4] Running benchmarks")]
        self.assertEqual(sorted(order), order)
        database = (ROOT / "docker-compose.yml").read_text().partition("  postgis-honua:")[2].partition("  postgis-geoserver:")[0]
        # A command-line value would override ALTER SYSTEM.
        self.assertNotIn('"log_min_duration_statement=', database)
        self.assertIn("init-logging.sh", database)


    def test_runner_sends_no_load_when_a_check_fails(self):
        stubs = {"curl": "", "jq": "echo pgdata-honua",
                 "docker": 'case "$*" in *" k6 k6 run "*) echo load >> events; exit 1 ;; *" port "*) echo 0.0.0.0:39127 ;; esac',
                 "python3": """case "$*" in
                     *table_total_evidence.py*"$FAIL"*) echo "$FAIL" >> events; exit 1 ;;
                     *run_metadata.py*) echo metadata >> events ;;
                 esac"""}
        for failing, expected in (("check-resume", ["check-resume"]), ("probe", ["metadata", "probe"]), ("nothing", ["metadata", "load"])):
            with self.subTest(failing=failing), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                (root / "scripts").mkdir()
                harness = root / "scripts/run-benchmark.sh"
                harness.write_bytes((ROOT / "scripts/run-benchmark.sh").read_bytes())
                for name, text in stubs.items():
                    (root / name).write_text("#!/bin/sh\n" + text + "\n")
                    (root / name).chmod(0o700)
                env = {"PATH": f"{root}:{os.defpath}", "SERVERS": "honua", "TESTS": "pagination", "RUNS": "1", "AUDIT_SHAPES": "0",
                       "RESULT_TIMESTAMP": "mock", "FAIL": failing}
                result = subprocess.run(["bash", harness], env=env, capture_output=True, text=True, timeout=30, check=False)
                self.assertNotEqual(0, result.returncode)
                self.assertEqual(expected, (root / "events").read_text().split(), result.stdout + result.stderr)


class BenchmarkRunTests(RunEvidence, unittest.TestCase):
    def rows(self, honua, *, tier="baseline", found=None, test="pagination", errors=(0, 0)):
        report = {"runs": 5, "invalid_rows": [], "results": {"honua": {test: {"deep": {**honua, "error_rate_pct": errors[0]}}},
                                         "geoserver": {test: {"deep": {"rps": 50, "p95": 5, "error_rate_pct": errors[1]}}}},
                  "run_metadata": {"tests": {test: {"cache_tier": tier}},
                                   # What the run requested never decides the tier.
                                   "server_tuning": {"honua": {"reuse_table_totals": False}},
                                   **({"verified_table_total_reuse": found} if found else {})},
                  "response_shape_audits": {s: [{"suite": test, "request": "deep", "status": 200}]
                                            for s in ("honua", "geoserver")}}
        return LEDGER["compare_report"](Path("run/report.json"), report, "honua", None, 0.02, True)

    def test_ledger_never_lists_a_win_with_reuse_on(self):
        for tier, found in ((CACHE_ASSISTED, BASELINE), ("baseline", ASSISTED), (CACHE_ASSISTED, None)):
            rows = self.rows({"rps": 100, "p95": 1}, tier=tier, found=found, errors=(0, 4))
            self.assertEqual({("diagnostic", None, CACHE_ASSISTED, REMEMBERED_TOTALS_REASON)},
                             {(r["status"], r["winner"], r["cache_tier"], r["notes"]) for r in rows})
        self.assertEqual({"win", "near-tie", "supported"}, {r["status"] for r in self.rows({"rps": 100, "p95": 1}, found=BASELINE)})

    def test_omitted_totals_are_a_diagnostic_configuration(self):
        omitted = {**BASELINE, "count_policies": {**EXACT, "OgcFeatures__NumberMatchedPolicy": "OmitWhenExpensive"}}
        for test in ("pagination", "attribute-filter", "spatial-bbox", "concurrent", "wfs-getfeature", "wfs-filtered"):
            for found in (omitted, {"tier": "baseline", "reason": None}):
                for speed in ({"rps": 100, "p95": 1}, {"rps": 50, "p95": 5}):
                    rows = self.rows(speed, found=found, test=test, errors=(0, 4))
                    self.assertEqual({("diagnostic", None, OMITTED_TOTALS)}, {(r["status"], r["winner"], r["cache_tier"]) for r in rows})
                self.assertEqual({"loss"}, {r["status"] for r in self.rows({"rps": 10, "p95": 20}, found=found, test=test) if r["metric"] in ("rps", "p95")})
            self.assertIn("win", {r["status"] for r in self.rows({"rps": 100, "p95": 1}, found=BASELINE, test=test)})
        self.assertEqual({"omitted-totals"}, {r["bottleneck_class"] for r in self.rows({"rps": 100, "p95": 1}, found=omitted)})
        self.assertEqual({"cache-tier"}, {r["bottleneck_class"] for r in self.rows({"rps": 100, "p95": 1}, found={**ASSISTED, "count_policies": OMITTED})})
        self.assertIn("OgcFeatures__NumberMatchedPolicy=OmitWhenExpensive", self.rows({"rps": 100, "p95": 1}, found=omitted)[0]["notes"])
        self.assertIn("win", {r["status"] for r in self.rows({"rps": 100, "p95": 1}, found=omitted, test="wms-getmap")})
        metadata = copy.deepcopy(METADATA)
        for policy, expected in (("Exact", []), ("OmitWhenExpensive", ["WARN"])):
            metadata["server_tuning"]["honua"]["number_matched_policy"] = policy
            self.write(metadata=metadata, policies={**EXACT, "OgcFeatures__NumberMatchedPolicy": policy},
                       log=None if policy == "Exact" else probe_log(["pagination/shallow", "pagination/deep"], statements=lambda *_: executed(PLAIN_PAGE)))
            findings = []
            AUDIT["audit_table_totals"](findings, self.root, metadata, ["honua", "geoserver"])
            self.assertEqual(expected, [severity for severity, _ in findings], findings)
            report = self.report(metadata)
            self.assertIs(True, report["valid"])
            self.assertEqual(OMITTED_TOTALS if expected else "baseline", report["cache_tiers"]["pagination"])
            self.assertEqual(OMITTED_TOTALS if expected else None, report["run_metadata"].get("diagnostic_configuration", {}).get("name"))
            self.assertEqual(bool(expected), "DIAGNOSTIC CONFIGURATION" in (self.root / "report.md").read_text())

    def test_ledger_never_lists_a_win_without_replayed_evidence(self):
        for found in (None, {"tier": "unverified", "reason": "probe failed"}):
            for test in ("pagination", "wms-getmap"):
                rows = self.rows({"rps": 100, "p95": 1}, found=found, test=test)
                self.assertEqual({("diagnostic", None, "unverified")}, {(r["status"], r["winner"], r["cache_tier"]) for r in rows})
            self.assertEqual({"loss"}, {r["status"] for r in self.rows({"rps": 10, "p95": 20}, found=found) if r["metric"] in ("rps", "p95")})
        self.assertIn("win", {r["status"] for r in self.rows({"rps": 100, "p95": 1}, test="wcs")})

    def test_ledger_keeps_losses_with_reuse_on(self):
        rows = [r for r in self.rows({"rps": 10, "p95": 20}, found=ASSISTED, errors=(3, 0)) if r["metric"] in ("rps", "p95", "error_rate_pct")]
        self.assertEqual([("loss", CACHE_ASSISTED, REMEMBERED_TOTALS_REASON)] * 3,
                         [(r["status"], r["cache_tier"], r["notes"]) for r in rows])

    def test_run_report_explains_the_tier(self):
        lines = []
        REPORT["add_cache_tier_section"](lines, {"tests": {"pagination": {"cache_tier": "baseline"}}, "verified_table_total_reuse": ASSISTED})
        self.assertIn(REMEMBERED_TOTALS_REASON, "\n".join(lines))

    def test_audit_rejects_reuse_in_a_baseline_result(self):
        for requested, actual, tier, expected in ((False, False, "baseline", 0), (True, True, CACHE_ASSISTED, 0), (True, True, "baseline", 1),
                                                  (False, False, CACHE_ASSISTED, 1), (False, True, "baseline", 1), (False, None, "baseline", 1)):
            metadata = copy.deepcopy(METADATA)
            metadata["tests"]["pagination"]["cache_tier"] = tier
            metadata["server_tuning"]["honua"]["reuse_table_totals"] = requested
            self.write(reuse=actual, metadata=metadata)
            findings = []
            AUDIT["audit_table_totals"](findings, self.root, metadata, ["honua"])
            self.assertEqual(["FAIL"] * expected, [severity for severity, _ in findings], (requested, actual, tier))
        self.assertIn("audit_table_totals(findings, results_dir, metadata, servers)", (ROOT / "scripts/audit-fairness.py").read_text())

    def report(self, metadata):
        aggregated = {"honua": {"pagination": {"deep": {"rps": 1.0, "p95": 1.0}}}}
        for name in ("honua-pagination-run1.json", "geoserver-pagination-run1.json"):
            (self.root / name).write_text("{}")
        with patch.dict(REPORT["generate_report"].__globals__, {
                "collect_results": lambda *_: (aggregated, {}, []), "integrity_failures": lambda *_, **__: [],
                "verified_tile_cache_tiers": lambda *_: {}}):
            REPORT["generate_report"](str(self.root), str(self.root / "report.md"), 1)
        return json.loads((self.root / "report.json").read_text())

    def test_report_is_invalid_without_the_evidence_or_with_another_tier(self):
        assisted = copy.deepcopy(METADATA)
        assisted["tests"]["pagination"]["cache_tier"] = CACHE_ASSISTED
        for metadata, broken, expected in ((METADATA, False, True), (METADATA, True, False), (assisted, False, False)):
            with self.subTest(broken=broken, expected=expected):
                self.write(metadata=metadata)
                if broken:
                    (self.root / evidence.PROBE_LOG).unlink()
                report = self.report(metadata)
                self.assertIs(expected, report["valid"], report["invalid_runs"])
                self.assertEqual([] if expected else ["honua-table-total-reuse"], list(report["invalid_runs"]))

    def test_runner_records_the_setting_and_its_tier(self):
        script = (ROOT / "scripts/run-benchmark.sh").read_text()
        body = script[script.index("write_run_metadata() {"):script.index("# ─── Main loop")]
        setup = re.search(r"# Remembered table totals.*?\nesac\n", script, re.DOTALL)[0]
        for value, tier in (("", "baseline"), ("false", "baseline"), ("true", CACHE_ASSISTED), ("yes", None)):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as temp:
                program = (f'set -eu\nPROJECT_DIR={ROOT}\nSCRIPT_DIR={ROOT}/scripts\nRESULTS_DIR={temp}\n'
                           'SERVERS=(honua)\nTESTS=(pagination wmts)\nRUNS=1\nAUDIT_SHAPES=0\nDIAGNOSTICS=0\n'
                           'RESUME_EXISTING=0\nCACHE_TIER_DEFAULT=baseline\nGEOSERVER_EXTRA_JAVA_OPTS=-Xmx2g\n'
                           'WMTS_CACHE_TIER=native_tile_delivery\nWMTS_CACHE_POLICY=warm\nRASTER_WINDOW_MODE=moving\n'
                           f'{setup}\n{body}\nwrite_run_metadata\ncopy_system_cards\n')
                env = {k: v for k, v in os.environ.items() if k != "HONUA_REUSE_TABLE_TOTALS"}
                if value:
                    env["HONUA_REUSE_TABLE_TOTALS"] = value
                result = subprocess.run(["bash", "-c", program], env=env, capture_output=True, text=True, check=False)
                if tier is None:
                    self.assertNotEqual(0, result.returncode)
                    self.assertIn("HONUA_REUSE_TABLE_TOTALS", result.stderr)
                    continue
                self.assertEqual(0, result.returncode, result.stderr)
                metadata = json.loads((Path(temp) / "benchmark-metadata.json").read_text())
                reuse = value == "true"
                self.assertIs(metadata["server_tuning"]["honua"]["reuse_table_totals"], reuse)
                self.assertRegex(metadata["run_nonce"], r"\A[0-9a-f]{32}\Z")
                self.assertEqual({"shallow": 100, "medium": 10000, "deep": 90000}, metadata["tests"]["pagination"]["page_offsets"])
                self.assertEqual(("Exact", "Exact"),
                                 tuple(metadata["server_tuning"]["honua"][key] for key in ("number_matched_policy", "wfs_number_matched_policy")))
                self.assertEqual(tier, metadata["tests"]["pagination"]["cache_tier"])
                self.assertEqual(REMEMBERED_TOTALS_REASON if reuse else None, metadata["tests"]["pagination"].get("cache_tier_reason"))
                self.assertEqual("native_tile_delivery", metadata["tests"]["wmts"]["cache_tier"])
                card = json.loads((Path(temp) / "system-cards/honua.json").read_text())
                self.assertIs(card["tableTotalReuseEnabled"], reuse)


if __name__ == "__main__":
    unittest.main()
