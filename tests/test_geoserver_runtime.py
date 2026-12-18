"""GeoServer 3.0.3 receipts must match both the recipe and the running JVM's JARs."""

import hashlib
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import geoserver_plugins as plugins
import geoserver_runtime as runtime


def inventory(release):
    return sorted(f"{index:064x}  {runtime.LIB}/gs-{module}-{release}.jar"
                  for index, module in enumerate(("main", "ogcapi-features", "gsr", "vectortiles")))


class TestGeoServerRuntime(unittest.TestCase):
    def setUp(self):
        self.jars = inventory("3.0.3")
        self.digest = hashlib.sha256(("\n".join(self.jars) + "\n").encode()).hexdigest()
        self.marker = f"{self.digest}  {runtime.MANIFEST}"
        self.enterContext(patch.object(plugins, "GEOSERVER_303_JAR_COUNT", len(self.jars)))
        for module in (plugins, runtime):
            self.enterContext(patch.object(module, "GEOSERVER_303_JAR_MANIFEST_SHA256", self.digest))

    def capture(self, marker, jars, image="sha256:local", *, pinned_only=True):
        with patch("subprocess.check_output", return_value="\n".join([marker, *jars])) as command:
            result = runtime.runtime_jars("server", image, pinned_only=pinned_only)
            self.assertEqual(command.call_args.args[0][:3], ["docker", "exec", "server"])
            return result

    def test_reordered_receipts_on_immutable_image(self):
        self.assertEqual(self.capture(self.marker, reversed(self.jars)), self.jars)
        self.assertEqual(runtime.release_inventory(self.jars, "sha256:local"), self.jars)
        self.assertEqual(self.capture(self.marker, self.jars, pinned_only=False), self.jars)

    def test_recipe_or_classpath_drift(self):
        for marker, jars in (("absent", self.jars), ("wrong", self.jars), (self.marker, self.jars[:-1]),
                             (self.marker, ["a" + self.jars[0][1:], *self.jars[1:]]),
                             (self.marker, inventory("3.0.3-SNAPSHOT"))):
            with self.subTest(marker=marker, count=len(jars)), self.assertRaises(ValueError):
                self.capture(marker, jars)

    def test_missing_release_receipt_and_legacy_images(self):
        with self.assertRaises(ValueError):
            runtime.release_inventory(None, runtime.RECIPE)
        with self.assertRaises(ValueError):
            runtime.release_inventory([], "sha256:local", declared=True)
        old = inventory("3.0.2")[:2]
        self.assertIsNone(self.capture("absent", old))
        self.assertEqual(self.capture("absent", old, pinned_only=False), old)
        self.assertIsNone(runtime.release_inventory(None, "old"))
        with self.assertRaises(ValueError):
            self.capture("absent", old, runtime.RECIPE)

