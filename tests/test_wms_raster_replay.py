"""Validation and request controls for the source raster WMS comparison."""

import hashlib
import importlib
import io
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import full_suite as suite
import geoserver_logging

try:
    import numpy as np
    from PIL import Image
except ImportError:
    wms = None
else:
    wms = importlib.import_module("replay-wms-raster")


@unittest.skipIf(wms is None, "requires Pillow and NumPy")
class WmsRasterReplayTests(unittest.TestCase):
    def png(self, pixels):
        buffer = io.BytesIO()
        Image.fromarray(pixels.astype(np.uint8)).save(buffer, format="PNG")
        return buffer.getvalue()

    def test_aligned_requests(self):
        for product, (bbox, crs, size) in wms.WINDOWS.items():
            requests = [parse_qs(urlsplit(wms.route(arm, product)).query) for arm in wms.LAYERS]
            honua, geoserver = requests
            self.assertEqual(honua.pop("LAYERS"), ["default:bench_raster"])
            self.assertEqual(geoserver.pop("LAYERS"), ["geobench:bench_raster"])
            self.assertEqual(geoserver.pop("INTERPOLATIONS"), ["bilinear"])
            self.assertEqual(honua, geoserver)
            self.assertEqual(honua["CRS"], [crs])
            self.assertEqual(honua["WIDTH"], [str(size)])
            self.assertEqual(honua["HEIGHT"], [str(size)])
            if crs == "CRS:84":
                self.assertEqual(tuple(map(float, honua["BBOX"][0].split(","))), bbox)
            else:
                self.assertAlmostEqual(float(honua["BBOX"][0].split(",")[-1]), 8399737.89, places=2)

    def test_moving_bboxes_are_unique_and_paired_across_arms(self):
        offsets = [k for repeat in range(1, 5) for clients in (1, 4)
                   for k in wms.moving_offsets(repeat, clients, 32)]
        self.assertEqual(sorted(offsets), list(range(1, 257)))
        for product in wms.PRODUCTS:
            def bboxes(arm, product=product):
                return [parse_qs(urlsplit(wms.route(arm, product, k)).query)["BBOX"][0] for k in offsets]

            honua = bboxes("honua")
            self.assertEqual(len(set(honua)), len(offsets))
            self.assertEqual(honua, bboxes("geoserver"))

    def test_moving_uses_request_number_and_rejects_repeated_base_map(self):
        product = "mercator256"
        fixed = self.png(wms.expected_gray(product))
        new = self.png(wms.expected_gray(product, 2))
        rows = [{"body": body, "phase": phase, "request": index, "error": "", "status": 200}
                for body, phase, index in [(fixed, "warm", 1), (new, "measure", 2), (fixed, "measure", 1)]]
        wms.validate(rows, {"sha256": hashlib.sha256(fixed).hexdigest()}, product, [1, 2])
        self.assertEqual([row["error"] for row in rows], ["", "", "unexpected grayscale values"])

    def test_fixed_mercator_rejects_changed_png_and_http_200_exception(self):
        pixels = wms.expected_gray("mercator256").astype(np.uint8)
        good = self.png(pixels)
        pixels[0, 0] ^= 1
        wrong = self.png(pixels)
        payloads = [good, wrong, b"<ServiceExceptionReport/>", wrong]
        rows = [{"body": body, "phase": "warm" if index == 3 else "measure",
                 "request": index + 1, "error": "", "status": 200} for index, body in enumerate(payloads)]
        wms.validate(rows, {"sha256": hashlib.sha256(good).hexdigest()})
        self.assertEqual([row["error"] for row in rows], [""] + ["body differs from verified PNG"] * 3)
        self.assertEqual([row["sha256"] for row in rows], [hashlib.sha256(body).hexdigest() for body in payloads])

    def test_private_diagnostic_retains_only_failed_bodies_by_attempt_digest(self):
        fixed = self.png(wms.expected_gray("native256"))
        moved = self.png(wms.expected_gray("native256", 1))
        proof = {"sha256": hashlib.sha256(fixed).hexdigest()}
        bodies = [fixed, moved, fixed, b"<ServiceException/>", b"<ServiceException/>", b"unavailable"]
        rows = [{"body": body, "status": 503 if i == 5 else 200, "error": "", "phase": "measure" if i else "warm",
                 "request": i} for i, body in enumerate(bodies)]
        with TemporaryDirectory() as directory:
            dest = Path(directory) / "failed-bodies"
            wms.validate(rows, proof, "native256", [1, 2, 3, 4, 5], dest)
            self.assertEqual([bool(row["error"]) for row in rows], [False, False, True, True, True, True])
            self.assertEqual({p.read_bytes() for p in dest.iterdir()}, set(bodies[2:]))
            self.assertEqual(dest.stat().st_mode & 0o077, 0)
            for row, body in zip(rows[2:], bodies[2:]):
                self.assertEqual((dest / (row["sha256"] + ".body")).read_bytes(), body)
            self.assertEqual(rows[-1]["error"], "HTTP 503")

    def test_replay_decodes_every_control_even_if_lengths_and_digests_agree(self):
        images = {wms.route(arm, product): self.png(wms.expected_gray(product))
                  for product in wms.WINDOWS for arm in wms.LAYERS}

        def answer(base, route, *args, **kwargs):
            return [{"body": images[route], "error": "", "status": 200}]

        with TemporaryDirectory() as directory:
            root = Path(directory)
            proofs = wms.audit(wms.LAYERS, root, answer)
            suite.check_wms_proofs(root, proofs)
            extra = root / "extra.png"
            extra.touch()
            with self.assertRaisesRegex(ValueError, "extra WMS control"):
                suite.check_wms_proofs(root, proofs)
            extra.unlink()
            path = root / "edge_control-geoserver.png"
            path.write_bytes(self.png(wms.expected_gray("edge_control")[::-1]))
            proof = proofs["edge_control"]["arms"]["geoserver"]
            proof.update(sha256=suite.sha256(path), bytes=path.stat().st_size)
            with self.assertRaisesRegex(ValueError, "grayscale"):
                suite.check_wms_proofs(root, proofs)
            path.unlink()
            with self.assertRaisesRegex(ValueError, "missing or extra WMS control"):
                suite.check_wms_proofs(root, proofs)

    def test_cached_moving_pixels_are_bound_to_product_and_request_window(self):
        body = self.png(wms.expected_gray("native256", 1))
        row = {"sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body)}
        cache = set()
        images = suite.WmsMovingReplay(io.BytesIO(body), cache)
        images.check(row, "native256", 1)
        self.assertEqual(cache, {("native256", 1, row["sha256"])})
        for product, offset in (("native256", 5), ("zoom256", 1)):
            with self.subTest(product=product, offset=offset), self.assertRaisesRegex(ValueError, "grayscale"):
                images.check(row, product, offset)
        self.assertEqual(len(cache), 1)

    def test_moving_archive_replays_by_request_with_distinct_successes_and_separate_failures(self):
        product = "native256"
        spec = {"repetitions": 1, "products": [product], "clients": [2], "attempts": 4, "warm_per_client": 1}
        pngs = [self.png(wms.expected_gray(product, n)) for n in range(5)]
        proof = {"sha256": hashlib.sha256(pngs[0]).hexdigest(), "bytes": len(pngs[0])}
        proofs = {product: {"arms": dict.fromkeys(wms.LAYERS, proof)}}
        replay = {"order": wms.replay.order, "block_metrics": wms.replay.block_metrics}
        blocks, cache = [], set()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            ledger = root / "attempts.csv.gz"
            failures = root / "failed-bodies"
            store = wms.MovingBodies(root)
            schedule = wms.replay.order(1, products=[product], levels=[2])
            for duration, (rep, clients, name, arm) in enumerate(schedule, 10):
                labels = dict(repeat=rep, clients=clients, product=name, arm=arm)
                rows = []
                for worker in range(clients):
                    # Workers return their own rows together, not in request number order.
                    for index, request in enumerate((0, worker + 1, worker + 3)):
                        start = worker + index * 30
                        body = b"<ServiceException/>" if duration == 10 and request == 3 else pngs[request]
                        rows.append(dict(worker=worker, request=request or 1, phase="measure" if request else "warm",
                                         status=200, error="", start_ns=start, end_ns=start + duration, headers_ns=4,
                                         total_ns=duration, bytes=len(body), body=body))
                offsets = wms.moving_offsets(rep, clients, 4, [2])
                wms.validate(rows, proof, product, offsets, failures, moving_bodies=store)
                wms.replay.append_attempts(ledger, labels, rows)
                blocks.append({**labels, "offsets": list(offsets), **wms.replay.block_metrics(rows)})

            def verify():
                suite.check_wms_attempts(ledger, blocks, proofs, True, replay, spec, pixel_cache=cache)

            archive = root / "moving-bodies.bin"
            data = archive.read_bytes()
            self.assertEqual(data, b"".join(dict.fromkeys(pngs[i] for i in (1, 2, 4, 3))))
            self.assertEqual([b["passed"] for b in blocks], [3, 4])
            failed, = failures.iterdir()
            self.assertEqual(failed.read_bytes(), b"<ServiceException/>")
            verify()
            self.assertEqual(len(cache), 4)
            with patch.object(suite, "check_wms_png", side_effect=AssertionError("cache missed")):
                verify()
            with patch.dict(proof, bytes=1), self.assertRaisesRegex(ValueError, "fixed PNG"):
                verify()
            extra = failures / "extra.body"
            extra.touch()
            with self.assertRaisesRegex(ValueError, "failed body inventory"):
                verify()
            extra.unlink()
            for damaged in (data[:-1], data + b"extra", b"!" + data[1:]):
                archive.write_bytes(damaged)
                with self.assertRaisesRegex(ValueError, "WMS moving body"):
                    verify()
            archive.unlink()
            with self.assertRaisesRegex(ValueError, "diagnostic only"):
                verify()

    def test_replay_assigns_window_per_request_and_keeps_fixed_warmup(self):
        def record(conn, route, index, worker, phase, **options):
            return phase, index, route

        with patch.object(wms.replay, "get", side_effect=record):
            rows = wms.replay.block("http://localhost", "/warm", 2, 4, 1,
                                    measured_routes=["/1", "/2", "/3", "/4"])
        self.assertEqual(rows.count(("warm", 1, "/warm")), 2)
        self.assertEqual(sorted(row for row in rows if row[0] == "measure"),
                         [("measure", n, f"/{n}") for n in range(1, 5)])

    def test_expected_ramp_and_rejection_of_wrong_maps(self):
        gray = wms.expected_gray("native256")
        self.assertEqual((gray[0, 0], gray[-1, -1]), (188, 252))
        self.assertEqual(wms.audit_png(self.png(gray), "native256")["max_error"], 0)
        with self.assertRaisesRegex(ValueError, "incomplete"):
            wms.audit_png(self.png(gray)[:-12], "native256")
        self.assertGreater(wms.audit_png(self.png(gray[::-1]), "native256")["max_error"], 2)
        self.assertRaises(ValueError, wms.audit_png, self.png(gray[:100]), "native256")

    def test_transparent_pixels_disqualify_an_otherwise_correct_ramp(self):
        gray = wms.expected_gray("native256")
        alpha = np.full_like(gray, 255)
        alpha[0, 0] = 0
        row = {"body": self.png(np.dstack((gray, gray, gray, alpha))), "status": 200, "error": ""}
        with patch.object(wms.replay, "block", return_value=[row]), patch.object(Path, "write_bytes"):
            proof = wms.audit(wms.LAYERS, Path("."))["native256"]
        self.assertEqual(proof["verdict"], "Not comparable")
        self.assertEqual(proof["arms"]["honua"]["nonopaque_pixels"], 1)
        self.assertIn("unexpected transparency", proof["reason"])

    def test_control_interpolates_across_wrap_before_grayscale_conversion(self):
        self.assertNotIn("edge_control", wms.PRODUCTS)
        samples = wms.expected_gray("edge_control")[128, 111:116]
        np.testing.assert_allclose(samples, [245, 176, 107, 60, 30], atol=1)

    def scan_memory_logs(self, chunks, status=0):
        since = "2026-12-13T06:30:00+00:00"
        snapshot = {arm: {"container_id": arm + "-id"} for arm in wms.LAYERS}

        def popen(args, *, stdout, stderr):
            self.assertEqual(["docker", "logs", "--since", since], args[:-1])
            self.assertEqual((wms.subprocess.PIPE, wms.subprocess.STDOUT), (stdout, stderr))
            process = MagicMock()
            process.__enter__.return_value = process
            stream = iter([*chunks[args[-1]], b""])

            def read(size=-1):
                self.assertTrue(0 < size <= 1024 * 1024)
                return next(stream)

            def wait():
                self.assertIsNone(next(stream, None), "must drain logs before checking Docker exit")
                return status if args[-1] == "geoserver-id" else 0

            process.stdout.read.side_effect = read
            process.wait.side_effect = wait
            return process

        with (patch.object(wms.subprocess, "check_output", side_effect=AssertionError("whole log read")),
              patch.object(wms.subprocess, "Popen", side_effect=popen)):
            return wms.check_memory_logs(snapshot, since)

    def test_managed_heap_errors_in_logs_disqualify_responses(self):
        for marker in (b"OutOfMemoryError", b"OutOfMemoryException", b"Out of memory."):
            with self.subTest(marker=marker):
                logs = {"honua-id": [b"normal\xff", marker[:3]],
                        "geoserver-id": [marker[3:], b"java.lang." + marker[:2], marker[2:-1],
                                         marker[-1:] + b": Java heap space", b"more output"]}
                self.assertEqual(self.scan_memory_logs(logs), ["geoserver logged a memory failure during replay"])

    def test_memory_logs_keep_arms_separate_and_reject_failed_docker(self):
        split = {"honua-id": [b"OutOfMemory"], "geoserver-id": [b"Exception"]}
        self.assertEqual(self.scan_memory_logs(split), [])
        self.assertEqual(self.scan_memory_logs({"honua-id": [b"OutOfMemoryException", b"Out of memory."],
                                                "geoserver-id": []}), ["honua logged a memory failure during replay"])
        with self.assertRaises(wms.subprocess.CalledProcessError) as error:
            self.scan_memory_logs({**split, "geoserver-id": [b"OutOfMemoryError", b"late failure"]}, status=7)
        self.assertEqual(7, error.exception.returncode)

    def test_wms_heap_does_not_change_wcs_default(self):
        common = {"cpu_nanos": 4_000_000_000, "memory_bytes": 4 * 1024**3,
                  "state": "running", "oom_killed": False, "restarts": 0}
        db = dict(common, image_id="postgis", postgres_options=[])
        snapshot = {"honua": dict(common, settings=wms.replay.HONUA_SETTINGS),
                    "geoserver": dict(common, settings=wms.GS_SETTINGS, logging=geoserver_logging.expected_logging()),
                    "honua-db": db, "geoserver-db": db}
        self.assertIn("-Xmx2g", wms.GS_SETTINGS["EXTRA_JAVA_OPTS"])
        self.assertEqual(wms.replay.resource_errors(snapshot, geoserver_settings=wms.GS_SETTINGS), [])
        self.assertEqual(wms.replay.resource_errors(snapshot), ["unexpected app settings"])
        snapshot["geoserver"]["settings"] = wms.replay.GS_SETTINGS
        self.assertEqual(wms.replay.resource_errors(snapshot), [])
        snapshot["geoserver"]["logging"]["sha256"] = "0" * 64
        self.assertIn("logging", " ".join(wms.replay.resource_errors(snapshot)))
        del snapshot["geoserver"]["logging"]
        self.assertIn("logging", " ".join(wms.replay.resource_errors(snapshot)))

    def test_origin_must_match_inspected_loopback_port(self):
        snapshot = {"honua": {"container_id": "test"}}
        with patch.object(wms.subprocess, "check_output", return_value="127.0.0.1:38681\n") as ports:
            wms.check_origins({"honua": "http://localhost:38681"}, snapshot)
            ports.assert_called_once_with(["docker", "port", "test", "8080/tcp"], text=True)
            for origin in ("http://localhost:38680", "http://example.org:38681", "http://localhost:38681/wms"):
                with self.subTest(origin=origin), self.assertRaises(ValueError):
                    wms.check_origins({"honua": origin}, snapshot)

    def test_invalid_product_withheld_even_if_both_servers_agree(self):
        row = {"body": self.png(np.full((256, 256), 183)), "status": 200, "error": ""}
        with patch.object(wms.replay, "block", return_value=[row]), patch.object(Path, "write_bytes"):
            proofs = wms.audit(wms.LAYERS, Path("."))
        self.assertTrue(all(p["verdict"] == "Not comparable" for p in proofs.values()))

    def test_timed_body_must_match_verified_digest(self):
        proof = {"sha256": hashlib.sha256(b"verified").hexdigest()}
        rows = [{"body": b, "status": s, "error": ""} for b, s in (
            (b"verified", 200), (b"verified", 503), (b"<ServiceException/>", 200))]
        wms.validate(rows, proof)
        self.assertEqual([row["error"] for row in rows], ["", "HTTP 503", "body differs from verified PNG"])


@unittest.skipIf(wms is None, "requires Pillow and NumPy")
class RemoteReplayTests(unittest.TestCase):
    def test_three_levels_use_unique_offsets_and_balanced_order(self):
        levels = [1, 4, 16]
        schedule = list(wms.replay.order(6, products=wms.PRODUCTS, levels=levels))
        self.assertEqual(len(schedule), 6 * 3 * 5 * 2)
        offsets = [i for r in range(1, 7) for c in levels for i in wms.moving_offsets(r, c, 512, levels)]
        self.assertEqual(offsets, list(range(1, 6 * 3 * 512 + 1)))
        for c in levels:
            for product in wms.PRODUCTS:
                first = [a for _, level, p, a in schedule[::2] if c == level and p == product]
                self.assertEqual(first.count("geoserver"), 3)
                self.assertEqual(first.count("honua"), 3)

    def test_private_origins_require_both_bindings_or_a_wildcard(self):
        snapshot = {"honua": {"container_id": "test"}}
        bases = {"honua": "http://localhost:8081"}
        with patch.object(wms.socket, "socket"), patch.object(wms.subprocess, "check_output") as ports:
            ports.return_value = "0.0.0.0:8081\n"
            wms.check_origins(bases, snapshot, "10.1.1.1")
            with self.assertRaisesRegex(ValueError, "loopback port"):
                wms.check_origins(bases, snapshot)
            ports.return_value = "127.0.0.1:8081\n"
            with self.assertRaisesRegex(ValueError, "private Docker port"):
                wms.check_origins(bases, snapshot, "10.1.1.1")
            ports.return_value += "10.1.1.1:8081\n"
            wms.check_origins(bases, snapshot, "10.1.1.1")

    @unittest.skipUnless(sys.platform == "linux", "Worker requires Linux")
    def test_worker_transports_bytes_after_complete_block_and_rejects_same_host(self):
        import os
        import shlex
        import subprocess
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class Echo(BaseHTTPRequestHandler):
            def do_GET(self):
                body = b"\xff" + self.path.encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        worker = wms.Generator({"generator_host": "test", "cpus": 1, "memory_bytes": 4 << 30}, wms.replay)
        invoke = subprocess.check_output

        def transport(command, **kwargs):
            return invoke(shlex.split(command[-1]), stderr=subprocess.PIPE, **kwargs)

        with ThreadingHTTPServer(("127.0.0.1", 0), Echo) as httpd, patch.object(
                subprocess, "check_output", side_effect=transport):
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            try:
                args = (f"http://127.0.0.1:{httpd.server_port}", "/warm", 2, 4, 1)
                with self.assertRaises(subprocess.CalledProcessError) as failure:
                    worker.block(*args)
                self.assertIn(b"independent generator", failure.exception.stderr)
                worker.sut_boot = "other-host"
                rows = worker.block(*args, measured_routes=["/1", "/2", "/3", "/4"], accept="image/png")
            finally:
                httpd.shutdown()
        self.assertEqual(sorted(r["body"] for r in rows), [b"\xff/" + p for p in (b"1", b"2", b"3", b"4", b"warm", b"warm")])
        self.assertEqual(worker.metadata["identity"]["affinity"], [min(os.sched_getaffinity(0))])
