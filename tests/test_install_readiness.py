"""Only fake media, local process doubles, and temporary targets."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import http.client
import json
import os
import subprocess
import tempfile
import unittest

from scripts import install_windows as iw
from tests import dist_fixture


class ReadinessTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.app, self.lib = self.root / "App", self.root / "已存在 资料库"
        self.app.mkdir()
        self.lib.mkdir()
        (self.lib / "proof").write_bytes(b"synthetic")
        self.enterContext(patch.dict(os.environ, {
            "KAVIRA_STATE_DIR": str(self.root / "state"),
            "KAVIRA_DEVICE_SEED": "test-only",
            "KAVIRA_CONFIG": str(self.lib / "private.ini"),
        }))
        # Simulate only this module's platform. No real Windows calls.
        self.enterContext(patch.object(iw, "sys", SimpleNamespace(platform="win32", path=iw.sys.path, stderr=iw.sys.stderr)))
        self.enterContext(patch.object(iw.time, "sleep"))
        self.probe = self.enterContext(patch.object(iw, "_can_smoke", return_value=True))
        self.start = self.enterContext(patch.object(iw.subprocess, "Popen"))
        self.child = self.start.return_value
        self.child.pid = 4321
        self.child.poll.return_value = None
        self.child.wait.return_value = 0
        self.http = self.enterContext(patch.object(http.client, "HTTPConnection"))
        resp = self.http.return_value.getresponse.return_value
        resp.status = 200
        resp.read.return_value = json.dumps({"ok": True, "code": 200, "data": {"ready": True, "boot": {"embedding_source": "local_onnx"}}}).encode()
        self.marker = self.app / "kavira.pid"
        self.marker.write_text("4321\n29001\n", encoding="ascii")

    def check_run(self):
        return iw._post_install_smoke(self.app, self.lib, 29000)

    def test_probe_failure_is_not_an_install_pass(self):
        self.probe.return_value = False
        self.assertNotEqual(self.check_run(), 0)
        self.start.assert_not_called()

    def test_child_selected_port_and_isolated_library(self):
        self.assertEqual(self.check_run(), 0)
        self.assertTrue(self.http.called)
        self.assertTrue(all(call.args[1] == 29001 for call in self.http.call_args_list))
        env = self.start.call_args.kwargs["env"]
        self.assertEqual(Path(env["KAVIRA_EMBEDDING_DIR"]), self.app / "resources" / "embedding")
        self.assertNotEqual(Path(env["KAVIRA_LIBRARY"]), self.lib)
        self.assertNotEqual(Path(env["KAVIRA_CONFIG"]), self.lib / "private.ini")
        self.assertFalse(Path(env["KAVIRA_LIBRARY"]).exists())

    def test_database_open_alone_is_not_a_completed_boot(self):
        resp = self.http.return_value.getresponse.return_value
        resp.read.return_value = b'{"ok":true,"code":200,"data":{"ready":true,"boot":{}}}'
        self.assertNotEqual(self.check_run(), 0)

    def test_foreign_pid_cannot_receive_shutdown(self):
        self.marker.write_text("124\n29000\n")
        self.assertNotEqual(self.check_run(), 0)
        self.http.assert_not_called()

    def test_child_exit_cannot_be_hidden_by_an_existing_server(self):
        self.child.poll.return_value = 1
        self.assertNotEqual(self.check_run(), 0)
        self.http.assert_not_called()

    def test_shutdown_error_requires_rollback(self):
        ok = self.http.return_value.getresponse.return_value
        failed = MagicMock(status=503)
        failed.read.return_value = b'{"code":503}'
        self.http.return_value.getresponse.side_effect = [ok, ok, failed]
        self.assertNotEqual(self.check_run(), 0)

    def test_hung_process_is_not_a_pass(self):
        self.child.wait.side_effect = [subprocess.TimeoutExpired("smoke", 1), 1]
        self.assertNotEqual(self.check_run(), 0)

    def test_nonzero_exit_is_not_a_pass(self):
        self.child.wait.return_value = 1
        self.assertNotEqual(self.check_run(), 0)

    def test_failed_probe_restores_previous_install(self):
        self.marker.unlink()
        (self.app / "app").mkdir()
        (self.app / "app" / "launcher.py").write_bytes(b"old-launcher")
        (self.app / "runtime").mkdir()
        (self.app / "runtime" / "python.exe").write_bytes(b"old-exe")
        self.probe.return_value = False
        media = dist_fixture.make_fake_release(self.root / "media", app_version="v2", marker="v2")
        with patch.object(iw, "create_desktop_shortcut"), self.assertRaises(SystemExit) as error:
            iw.install(media, self.app, self.lib, desktop_dir=self.root / "Desktop", smoke=True)
        self.assertEqual(error.exception.code, 3)
        self.assertEqual((self.app / "app" / "launcher.py").read_bytes(), b"old-launcher")
        self.assertEqual((self.lib / "proof").read_bytes(), b"synthetic")
        self.assertFalse((self.root / "App.backup").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
