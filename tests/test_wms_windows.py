"""Replay sustained point-map WMS evidence independently of pixel inspection."""

import base64
import contextlib
import hashlib
import io
import json
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import feature_evidence as evidence
from feature_contract import DRAIN_SECONDS, MODES, request_url

RUNNER = runpy.run_path(str(ROOT / "scripts" / "run-feature-campaign.py"))


def write(path, value):
    path.write_text(json.dumps(value))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sample(request, phase, *, drain=False, validated=False):
    tags = {"request": request, "phase": phase, "scenario": "feature"}

    def emit(metric, value):
        return json.dumps({"type": "Point", "metric": metric, "data": {"value": value, "tags": tags}}) + "\n"

    body = emit("feature_started", 1)
    tags.update(phase="drain" if drain else phase, valid="true")
    body += emit("feature_completed", 1) + emit("feature_invalid", 0)
    if validated:
        body += emit("feature_validated_full", 1)
    if not drain:
        body += emit("feature_latency", 5) + emit("feature_http_req_duration", 4)
    return body


class WmsReplayTests(unittest.TestCase):
    mixed = "mixed:vus:100"

    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = self.directory / "pair1-geoserver"
        self.folder.mkdir()
        corpus = json.loads((ROOT / "config/raster-corpus-v1.json").read_text())
        self.fixed = corpus["requests"][0]["id"]
        self.plan = {"mode": "comparison", **MODES["comparison"], "protocol": "wms",
                     "isolated_generator": {"sut_host": "sut"}, "corpus": corpus, "corpus_key": "raster",
                     "validation_sample_rate": 100, "compression": "identity", "scenarios": [self.fixed, self.mixed]}
        config = {**corpus, "preflight_requests": [], "requests": []}
        checks = []
        for req in corpus["requests"]:
            url = request_url("geoserver", "wms", req, "http://sut:32478", corpus=corpus)
            config["requests"].append(dict(req, url=url, width=256, height=256))
            check = {key: req[key] for key in ("id", "operation", "crs")}
            check.update(encoding="identity", contentType="application/json", failure=None)
            if req["operation"] == "GetMap":
                data = req["id"].encode()
                check.update(contentType="image/png", png=base64.b64encode(data).decode(),
                             sha256=hashlib.sha256(data).hexdigest())
            else:
                check["feature_ids"] = req["required_ids"][:req["feature_count"]]
            checks.append(check)
        self.attempt = {"id": self.folder.name, "server": "geoserver", "status": "passed", "rows": {},
                        "response_contract": RUNNER["response_contract"]("wms", checks)}
        write(self.folder / "oracle.json", config)
        config.update(protocol="wms", duration=1, drain=DRAIN_SECONDS, phase="warmup", scenario=self.fixed,
                      vus=1, validation_sample_rate=1, compression="identity", require_exact_count=False)

        def fake_k6(config, name):
            write(self.folder / f"{name}-input.json", config)
            write(self.folder / f"{name}-preflight.json", checks)
            write(self.folder / f"{name}.log", {"msg": "PREFLIGHT " + json.dumps(checks)})
            raw = self.folder / f"{name}.jsonl"
            slots = config["mixed"] if config["scenario"] == "mixed" else [config["scenario"]]
            # First two full checks are iterations 0 and 100 for a fixed
            # request, or 0 and 94*7+6 for the seven-slot rotating mix.
            last = 664 if len(slots) == 7 else 100
            if name in ("preflight", "pressure-probe"):
                raw.write_text(sample(self.fixed, "warmup", validated=True))
            else:
                raw.write_text("".join(sample(slots[i % len(slots)], config["phase"], drain=i == last,
                                              validated=i in (0, last)) for i in range(last + 1)))
            write(self.folder / f"{name}-status.json", {"k6_status": 0, "points_sha256": digest(raw)})
            return raw, checks

        fake_k6(config, "preflight")
        config.update(duration=6, vus=10, validation_sample_rate=100)
        fake_k6({**config, "renderer_passes": 256}, "pressure-probe")
        with contextlib.redirect_stdout(io.StringIO()):
            RUNNER["execute_windows"](self.folder, self.plan, self.attempt, config,
                                      fake_k6, SimpleNamespace(), 100, lambda: None)
        self.rehash()

    def rehash(self):
        self.attempt["artifact_sha256"] = {str(p.relative_to(self.directory)): digest(p)
                                           for p in self.folder.iterdir()}

    def replay(self):
        evidence.replay_wms_attempt(self.directory, self.plan, self.attempt)

    def test_fixed_and_rotating_validation_include_drain(self):
        self.replay()
        row = self.attempt["rows"][self.mixed]
        self.assertEqual(row["counts"]["validated_full"], 1)
        self.assertEqual(row["counts"]["drain"], 1)
        row["warmup"]["throughput"] += 1
        with self.assertRaisesRegex(ValueError, "mismatched raw WMS"):
            self.replay()

    def test_rehashed_config_must_match_plan(self):
        for phase in ("warmup", "measurement"):
            path = self.folder / f"{self.mixed}-{phase}-input.json"
            config = json.loads(path.read_text())
            for field, value in (("vus", 1), ("duration", 2), ("phase", "drain"), ("drain", 0),
                                 ("validation_sample_rate", 1), ("rate", 10), ("mixed", config["mixed"][::-1])):
                with self.subTest(phase=phase, field=field):
                    write(path, {**config, field: value})
                    self.rehash()
                    with self.assertRaisesRegex(ValueError, "input differs"):
                        self.replay()
            write(path, config)

    def test_changing_target_in_every_input_and_oracle_cannot_redirect_traffic(self):
        for path in [self.folder / "oracle.json", *self.folder.glob("*-input.json")]:
            path.write_text(path.read_text().replace("http://sut:", "http://other:"))
        self.rehash()
        with self.assertRaisesRegex(ValueError, "oracle differs"):
            self.replay()

    def test_require_real_generator_status_and_indexed_receipts(self):
        path = self.folder / f"{self.fixed}-warmup-status.json"
        original = json.loads(path.read_text())
        for change in ({"k6_status": 99}, {"k6_status": False}, {"points_sha256": "f" * 64}):
            with self.subTest(change=change):
                write(path, {**original, **change})
                self.rehash()
                failures, _, _ = evidence._check_attempt(self.directory, self.plan, False, self.attempt)
                self.assertTrue(any("invalid window evidence" in reason and "failed WMS run" in reason
                                    for reason in failures), failures)
        write(path, original)
        self.rehash()
        del self.attempt["artifact_sha256"][str(path.relative_to(self.directory))]
        with self.assertRaisesRegex(ValueError, "missing WMS artifact hash"):
            self.replay()

    def test_rehashed_stream_requires_samples_and_correct_phase(self):
        for phase in ("warmup", "measurement"):
            name = f"{self.mixed}-{phase}"
            path = self.folder / f"{name}.jsonl"
            original = path.read_text()
            for metric, error in (("feature_validated_full", "sample differs"), ("feature_http_req_duration", "HTTP"),
                                  ("feature_completed", "undrained")):
                with self.subTest(phase=phase, metric=metric):
                    lines = original.splitlines(keepends=True)
                    del lines[max(i for i, line in enumerate(lines) if metric in line)]
                    path.write_text("".join(lines))
                    write(self.folder / f"{name}-status.json", {"k6_status": 0, "points_sha256": digest(path)})
                    self.rehash()
                    with self.assertRaisesRegex(ValueError, error):
                        self.replay()
            path.write_text(original)
            write(self.folder / f"{name}-status.json", {"k6_status": 0, "points_sha256": digest(path)})

    def test_rehashed_preflight_cannot_drop_semantic_checks(self):
        path = self.folder / f"{self.fixed}-measurement-preflight.json"
        checks = json.loads(path.read_text())
        checks[0]["failure"] = "PNG differs from preflight"
        write(path, checks)
        self.rehash()
        with self.assertRaisesRegex(ValueError, "invalid WMS preflight"):
            self.replay()

    def test_rehashed_preflight_cannot_hide_a_wrong_lookup(self):
        path = self.folder / f"{self.fixed}-measurement-preflight.json"
        original = path.read_text()
        for change, problem in ((lambda check: check.pop("feature_ids"), "no record"),
                                (lambda check: check.update(feature_ids=[]), "missed a feature"),
                                (lambda check: check["feature_ids"].append(1), "outside the lookup position")):
            checks = json.loads(original)
            change(next(check for check in checks if check["id"] == "wms-getfeatureinfo-medium"))
            write(path, checks)
            self.rehash()
            with self.subTest(problem=problem), self.assertRaisesRegex(ValueError, problem):
                self.replay()
