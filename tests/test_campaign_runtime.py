"""Runtime evidence and baked GeoServer settings shared across campaign types."""

import base64
import importlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
aws = importlib.import_module("prepare-aws-compose")
capture = importlib.import_module("capture-runtime")
feature = importlib.import_module("run-feature-campaign")
replay = importlib.import_module("replay-raster-products")
runtime = importlib.import_module("honua_runtime")

OCI = {"org.opencontainers.image.revision": "a" * 40, "org.opencontainers.image.version": "1.0"}
LABELS = {**OCI, "honua.runtime.compilation": "native-aot", "honua.store.profile": "postgis"}
IMAGE = json.dumps([{"Config": {"Labels": {**LABELS, "honua.unrelated": "secret"}}}])
MAPS = "00400000-00500000 r-xp 00000000 08:02 1 /app/Honua.Server"
AUDIT_KEY = base64.b64encode(b'test' * 8).decode('ascii')


def container(name):
    return {
        "Id": name, "Image": "sha256:" + name,
        "Config": {"Image": "tag", "Cmd": [], "Labels": {**OCI, "honua.store.profile": "spoofed"},
                   "Env": ["Password=secret", "TileOptions__TileBuffer=108",
                           "AuditLog__ChainVerification__Key=" + AUDIT_KEY]},
        "State": {"Status": "running", "OOMKilled": False}, "RestartCount": 0,
        "HostConfig": {"NanoCpus": 4_000_000_000, "Memory": 4 * 1024**3},
    }


class HonuaRuntimeTests(unittest.TestCase):
    def cold_start(self, root, failure=""):
        scripts = root / "scripts"
        scripts.mkdir()
        harness = scripts / "measure-cold-start.sh"
        harness.write_bytes((Path(runtime.__file__).parent / harness.name).read_bytes())
        (scripts / "honua_key_provider.py").write_text("print('base.yml:keys.yml')")
        docker = root / "docker"
        docker.write_text("""#!/bin/sh
echo "$COMPOSE_PROJECT_NAME" >> projects
echo "$COMPOSE_FILE" >> compose-files
case "$*" in
    *" up -d honua") echo "$GEOBENCH_AUDIT_CHAIN_KEY" >> keys ;;
    *" ps "*) echo honua ;;
    *" stop honua") [ "$FAIL" != stop ] ;;
    *" down -v "*) echo done >> cleanup; [ "$FAIL" != down ] ;;
esac
""")
        curl = root / "curl"
        curl.write_text("""#!/bin/sh
case "$*" in
    */healthz/live*) exit 0 ;;
    */ogc/features/collections*) echo get >> requests ;;
    *) exit 22 ;;
esac
case "$FAIL" in
    request) exit 22 ;;
    redirect) echo '{"collections":[{}]}'; echo 302 ;;
    empty) echo '{"collections":[]}'; echo 200 ;;
    *) echo '{"collections":[{"id":"points"}]}'; echo 200 ;;
esac
""")
        docker.chmod(0o700)
        curl.chmod(0o700)
        env = {"PATH": f"{root}:{os.environ['PATH']}", "COLD_START_RUNS": "2", "FAIL": failure,
               "COMPOSE_PROJECT_NAME": "unrelated", "COLD_START_OUTPUT": str(root / "sample.json")}
        return subprocess.run(["bash", str(harness)], env=env, cwd=root,
                              capture_output=True, text=True, timeout=10)

    def test_cold_starts_keep_seed_key_and_dispose_only_their_project(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            result = self.cold_start(root)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(len(json.loads((root / "sample.json").read_text())["raw"]), 2)
            self.assertEqual((root / "requests").read_text().splitlines(), ["get", "get"])
            keys = (root / "keys").read_text().splitlines()
            self.assertEqual(len(keys), 3)
            self.assertEqual(len(set(keys)), 1)
            self.assertEqual(len(base64.b64decode(keys[0], validate=True)), 32)
            self.assertNotIn(keys[0], result.stdout + result.stderr)
            projects = set((root / "projects").read_text().splitlines())
            self.assertEqual(len(projects), 1)
            self.assertNotIn("unrelated", projects)
            self.assertEqual({"base.yml:keys.yml"}, set((root / "compose-files").read_text().splitlines()))
            self.assertEqual((root / "cleanup").read_text().splitlines(), ["done"])

    def test_cold_start_rejects_failed_or_invalid_requests_and_failed_cleanup(self):
        for failure in ("request", "redirect", "empty", "stop", "down"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                result = self.cold_start(root, failure)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual((root / "cleanup").read_text().splitlines(), ["done"])
                self.assertFalse((root / "sample.json").exists())
                if failure == "down":
                    self.assertIn((root / "projects").read_text().splitlines()[0], result.stderr)
                elif failure != "stop":
                    self.assertEqual((root / "requests").read_text().splitlines(), ["get"])

    def assert_receipt(self, services):
        self.assertEqual(services["honua"]["oci_labels"], LABELS)
        self.assertIs(services["honua"]["coreclr_mapped"], False)
        self.assertNotIn("secret", json.dumps(services))
        self.assertNotIn(AUDIT_KEY, json.dumps(services))
        self.assertNotIn("/app/Honua.Server", json.dumps(services))

    def test_reject_invalid_audit_key_without_showing_material(self):
        prefix = "AuditLog__ChainVerification__Key="
        for entries in ([], [prefix], [prefix + "private"], [prefix + "YQ=="],
                        [prefix + AUDIT_KEY, prefix.lower() + AUDIT_KEY]):
            with self.assertRaisesRegex(ValueError, "audit") as exc:
                runtime.require_audit_chain_key(entries)
            self.assertNotIn("private", str(exc.exception))
            self.assertNotIn(AUDIT_KEY, str(exc.exception))

    def test_standard_and_geotiff_capture(self):
        def command(*args):
            if args[:2] == ("docker", "compose"):
                return args[-1]
            if args[:2] == ("docker", "inspect"):
                return json.dumps([container(args[-1])])
            if args[:3] == ("docker", "image", "inspect"):
                return IMAGE
            return "" if args[:2] == ("git", "status") else "b" * 64

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "runtime.json"
            with (patch.object(sys, "argv", ["capture", "--server", "honua", "--output", str(output)]),
                  patch.object(capture, "command", side_effect=command),
                  patch.object(runtime, "read_process_file", return_value=MAPS) as read):
                capture.main()
            services = json.loads(output.read_text())["services"]
        read.assert_called_once_with("honua", "/proc/1/maps", "sha256:postgis-honua")
        self.assert_receipt(services)
        self.assertEqual(services["honua"]["tile_settings"], {"TileOptions__TileBuffer": "108"})
        for service in ("postgis-honua", "k6"):
            self.assertEqual(services[service]["oci_labels"], OCI)
            self.assertNotIn("coreclr_mapped", services[service])

    def test_cpu_model_is_recorded_when_the_platform_names_one(self):
        with tempfile.TemporaryDirectory() as directory:
            cpuinfo = Path(directory) / "cpuinfo"
            self.assertIsNone(capture.cpu_model(cpuinfo))
            cpuinfo.write_text("processor\t: 0\nmodel name\t: Example CPU 1\nprocessor\t: 1\nmodel name\t: Example CPU 1\n")
            self.assertEqual("Example CPU 1", capture.cpu_model(cpuinfo))

    def test_wms_resource_snapshot(self):
        records = json.dumps([container("app"), container("db")])
        with (patch.object(subprocess, "check_output", side_effect=[records, IMAGE]) as command,
              patch.object(runtime, "read_process_file", return_value=MAPS) as read):
            services = replay.resource_snapshot({"honua": "app-name", "honua-db": "db-name"})
        command.assert_called_with(["docker", "image", "inspect", "sha256:app"])
        read.assert_called_once_with("app", "/proc/1/maps", "sha256:db")
        self.assert_receipt(services)
        self.assertEqual(services["honua"]["source_revision"], "a" * 40)

    def test_clr_libraries_are_recorded_and_contradict_native_aot(self):
        for library in ("libcoreclr.so", "libclrjit.so"):
            maps = MAPS + "\n00500000-00600000 r-xp 00000000 08:02 2 /app/" + library
            with self.subTest(library=library), patch.object(runtime, "read_process_file", return_value=maps):
                self.assertIs(runtime.coreclr_mapped("app", "db", {}), True)
                with self.assertRaisesRegex(ValueError, "Native AOT"):
                    runtime.coreclr_mapped("app", "db", LABELS)

    def test_missing_process_evidence_fails_closed(self):
        for maps in ("", "unavailable", MAPS.replace("r-xp", "r--p")):
            with (
                self.subTest(maps=maps),
                patch.object(runtime, "read_process_file", return_value=maps),
                self.assertRaisesRegex(ValueError, "executable mappings"),
            ):
                runtime.coreclr_mapped("app", "db", LABELS)
        with (
            patch.object(runtime, "read_process_file", side_effect=subprocess.CalledProcessError(1, "cat")),
            self.assertRaises(subprocess.CalledProcessError),
        ):
            runtime.coreclr_mapped("app", "db", LABELS)


class BakedGeoServerTests(unittest.TestCase):
    def test_actual_geoserver_process_environment_can_disqualify_standard_and_raster(self):
        def command(*args):
            if args[:2] == ("docker", "compose"):
                return args[-1]
            if args[:2] == ("docker", "inspect"):
                app = container(args[-1])
                if args[-1] == "geoserver":
                    app["Config"]["Env"].append("JAVA_TOOL_OPTIONS=-DRELINQUISH_LOG4J_CONTROL=true")
                    app["NetworkSettings"] = {
                        "Ports": {"8080/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8082"}]}}
                return json.dumps([app])
            if args[:3] == ("docker", "image", "inspect"):
                return IMAGE
            return "" if args[:2] == ("git", "status") else "b" * 64

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "runtime.json"
            with (patch.object(sys, "argv", ["capture", "--server", "geoserver", "--output", str(output)]),
                  patch.object(capture, "command", side_effect=command),
                  patch.object(capture, "runtime_jars", return_value=None),
                  self.assertRaisesRegex(ValueError, "logging")):
                capture.main()
            self.assertFalse(output.exists())
        with (patch.object(subprocess, "check_output", return_value=command("docker", "inspect", "geoserver")),
              patch.object(replay, "runtime_jars", return_value=None),
              patch.object(replay, "geoserver_logging", return_value={}),
              self.assertRaisesRegex(ValueError, "logging")):
            replay.resource_snapshot({"geoserver": "name"})

    def test_raster_logging_verified_on_inspected_ipv4_port_without_secret_in_receipt(self):
        record = container("geoserver")
        ports = [{"HostIp": "::", "HostPort": "8099"}, {"HostIp": "0.0.0.0", "HostPort": "8123"}]
        record["NetworkSettings"] = {"Ports": {"8080/tcp": ports}}
        with (patch.object(subprocess, "check_output", side_effect=lambda *_: json.dumps([record])),
              patch.object(replay, "runtime_jars", return_value=None),
              patch.dict(os.environ, {"GS_PASS": "secret", "GS_USER": "custom"}),
              patch.object(replay, "geoserver_logging", return_value={"checked": True}) as read):
            snapshot = replay.resource_snapshot({"geoserver": "name"})
            read.assert_called_once_with("http://127.0.0.1:8123", password="secret", user="custom")
            self.assertEqual(snapshot["geoserver"]["logging"], {"checked": True})
            self.assertNotIn("secret", json.dumps(snapshot))
            read.reset_mock()
            for bindings in ([], [{"HostIp": "192.0.2.1", "HostPort": "8080"}],
                             [*ports, {"HostIp": "127.0.0.1", "HostPort": "8124"}]):
                record["NetworkSettings"]["Ports"]["8080/tcp"] = bindings
                with self.subTest(bindings=bindings), self.assertRaisesRegex(ValueError, "port"):
                    replay.resource_snapshot({"geoserver": "name"})
            read.assert_not_called()

    def test_feature_compose_overrides_interpolated_extension_defaults(self):
        env = {"INSTALL_EXTENSIONS": "true", "STABLE_EXTENSIONS": "ogcapi-features",
               "COMMUNITY_EXTENSIONS": "gsr", "keep": "value"}
        original = {"services": {"geoserver": {"environment": env}, "postgis-geoserver": {}, "k6": {}}}
        with patch.object(feature, "command", return_value=json.dumps(original)):
            for corpus in ("v1", "raster"):
                config = feature.make_compose("owned", "geoserver", {}, corpus_key=corpus)
                rendered = config["services"]["geoserver"]["environment"]
                self.assertEqual({key: rendered[key] for key in env}, {
                    "INSTALL_EXTENSIONS": "false", "STABLE_EXTENSIONS": "", "COMMUNITY_EXTENSIONS": "",
                    "keep": "value",
                })

    def test_aws_overlay_explicitly_clears_both_lists(self):
        base = "arn:aws:kms:eu-north-1:111111111111:key/aaaa1111-1111-1111-1111-11111111111"
        env = {"PRIVATE_SUT_IP": "10.0.0.2", "GEOBENCH_AWS_KMS_KEYRING_ARN": base + "1",
               "GEOBENCH_AWS_KMS_CONNECTION_ARN": base + "2"}
        for raster in (True, False):
            section = aws.render(env, raster).split("  geoserver:\n")[1].split("  postgis-honua:")[0]
            self.assertIn('INSTALL_EXTENSIONS: "false"', section)
            self.assertIn('STABLE_EXTENSIONS: ""', section)
            self.assertIn('COMMUNITY_EXTENSIONS: ""', section)
