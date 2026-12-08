import contextlib
import io
import json
import os
import stat
import unittest
from unittest import mock

import node_probe


class NodeProbeTests(unittest.TestCase):
    def setUp(self):
        self.spec = {
            "node_id": "test-node",
            "tier": "worker",
            "capabilities": ["cpu", "gpio", "spi", "i2c", "canbus", "hardware-hil", "ollama"],
        }

    def load(self, spec=None, node="test-node"):
        contents = json.dumps(self.spec if spec is None else spec)
        with mock.patch("pathlib.Path.open", return_value=io.StringIO(contents)):
            return node_probe.load_spec(node)

    def make_heartbeat(self, devices=None, canbus=False, ollama=False, disk_free=5 * 1024**3):
        devices = devices or {}
        with (
            mock.patch.object(node_probe, "load_spec", return_value=(self.spec, 1)),
            mock.patch.object(node_probe, "accessible_device", side_effect=lambda pattern: devices.get(pattern, False)),
            mock.patch.object(node_probe, "canbus_available", return_value=canbus),
            mock.patch.object(node_probe, "ollama_models", return_value=["example"] if ollama else []),
            mock.patch.object(node_probe.shutil, "disk_usage", return_value=mock.Mock(free=disk_free, total=10 * 1024**3)),
        ):
            return node_probe.heartbeat("test-node")

    def test_load_spec_validates_node_and_minimum(self):
        self.assertEqual(self.load()[1], 1)
        for invalid in ("../test-node", "test.node", ""):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.load(node=invalid)
        for invalid in (-1, True, float("inf"), "2"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.load({**self.spec, "min_free_disk_gb": invalid})
        for invalid in (["cpu", 3], "cpu"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.load({**self.spec, "capabilities": invalid})
        with self.assertRaises(ValueError):
            self.load({**self.spec, "node_id": "different"})

    def test_missing_hardware_is_removed_and_no_capabilities_added(self):
        beat = self.make_heartbeat()
        self.assertEqual(beat["capabilities"], ["cpu"])
        self.assertEqual(beat["event"], "heartbeat")
        self.assertEqual(beat["node_id"], "test-node")
        self.assertEqual(beat["tier"], "worker")
        self.assertTrue(beat["ts"].endswith("Z"))

    def test_detected_hardware_and_ollama_are_retained(self):
        self.spec["capabilities"] = ["cpu", "spi", "hardware-hil", "ollama"]
        beat = self.make_heartbeat(devices={node_probe.DEVICE_PATTERNS["spi"][0]: True}, ollama=True)
        self.assertEqual(beat["capabilities"], ["cpu", "spi", "hardware-hil", "ollama"])
        self.assertEqual(beat["telemetry"]["ollama_models"], ["example"])

    def test_hil_requires_all_declared_hardware(self):
        beat = self.make_heartbeat(devices={node_probe.DEVICE_PATTERNS["spi"][0]: True})
        self.assertEqual(beat["capabilities"], ["cpu", "spi"])
        self.spec["capabilities"] = ["hardware-hil"]
        beat = self.make_heartbeat(devices={node_probe.DEVICE_PATTERNS["spi"][0]: True})
        self.assertEqual(beat["capabilities"], [])

    def test_gpiomem_enables_gpio(self):
        self.spec["capabilities"] = ["gpio"]
        beat = self.make_heartbeat(devices={"/dev/gpiomem": True})
        self.assertEqual(beat["capabilities"], ["gpio"])

    def test_detected_ollama_is_telemetry_not_an_unconfigured_claim(self):
        self.spec["capabilities"] = ["cpu"]
        beat = self.make_heartbeat(ollama=True)
        self.assertEqual(beat["capabilities"], ["cpu"])
        self.assertEqual(beat["telemetry"]["ollama_models"], ["example"])

    def test_low_disk_disables_all_capabilities(self):
        beat = self.make_heartbeat(canbus=True, ollama=True, disk_free=1024**3 - 1)
        self.assertEqual(beat["capabilities"], [])
        self.assertFalse(beat["telemetry"]["disk_ok"])

    def test_disk_error_disables_all_capabilities(self):
        with (
            mock.patch.object(node_probe, "load_spec", return_value=(self.spec, 0)),
            mock.patch.object(node_probe, "accessible_device", return_value=True),
            mock.patch.object(node_probe, "canbus_available", return_value=True),
            mock.patch.object(node_probe, "ollama_models", return_value=["example"]),
            mock.patch.object(node_probe.shutil, "disk_usage", side_effect=OSError("unavailable")),
        ):
            beat = node_probe.heartbeat("test-node")
        self.assertEqual(beat["capabilities"], [])
        self.assertIsNone(beat["telemetry"]["disk_free_bytes"])

    def test_devices_must_be_accessible_character_devices(self):
        with (
            mock.patch.object(node_probe.glob, "glob", return_value=["/dev/example"]),
            mock.patch.object(node_probe.os, "stat", return_value=mock.Mock(st_mode=stat.S_IFCHR)),
            mock.patch.object(node_probe.os, "access", return_value=True) as access,
        ):
            self.assertTrue(node_probe.accessible_device("/dev/example*"))
            access.assert_called_once_with("/dev/example", os.R_OK | os.W_OK)
            access.return_value = False
            self.assertFalse(node_probe.accessible_device("/dev/example*"))

    def test_ollama_needs_healthy_service_and_installed_model(self):
        with mock.patch.object(node_probe.http.client, "HTTPConnection") as factory:
            response = factory.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = b'{"models":[{"name":"example"}]}'
            self.assertEqual(node_probe.ollama_models(), ["example"])
            response.read.assert_called_with(1024 * 1024 + 1)
            response.read.return_value = b'{"models":[]}'
            self.assertEqual(node_probe.ollama_models(), [])
            response.read.return_value = b'not json'
            self.assertEqual(node_probe.ollama_models(), [])
            response.read.return_value = b" " * (1024 * 1024 + 1)
            self.assertEqual(node_probe.ollama_models(), [])
            response.status = 503
            self.assertEqual(node_probe.ollama_models(), [])
            factory.return_value.request.side_effect = OSError("down")
            self.assertEqual(node_probe.ollama_models(), [])

    def test_macos_memory_from_vm_stat(self):
        vm_stat = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                               100.
Pages active:                             900.
Pages inactive:                            50.
Pages speculative:                         20.
"""
        with (
            mock.patch.object(node_probe.platform, "system", return_value="Darwin"),
            mock.patch.object(node_probe.subprocess, "run", side_effect=[
                mock.Mock(stdout="10000000\n"), mock.Mock(stdout=vm_stat)
            ]),
        ):
            self.assertEqual(
                node_probe.memory_bytes(),
                {"total": 10000000, "available": 170 * 16384},
            )

    def test_cli_prints_one_json_object_or_error_to_stderr(self):
        output, error = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(node_probe, "heartbeat", return_value={"event": "heartbeat"}),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(error),
        ):
            self.assertEqual(node_probe.main(["--node", "test-node"]), 0)
        self.assertEqual(json.loads(output.getvalue()), {"event": "heartbeat"})
        self.assertEqual(error.getvalue(), "")
        output, error = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(node_probe, "heartbeat", side_effect=ValueError("bad spec")),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(error),
        ):
            self.assertEqual(node_probe.main(["--node", "test-node"]), 1)
        self.assertEqual(output.getvalue(), "")
        self.assertIn("bad spec", error.getvalue())


if __name__ == "__main__":
    unittest.main()
