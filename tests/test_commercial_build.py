"""Use only temporary release roots. No real executable or private library."""
import io
import json
import shutil
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.version import APP_VERSION
from scripts import build_release as builder, install_windows as installer


class ReleaseChecks(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name)
        self.root = self.out / f"Kavira-v{APP_VERSION}-win-x64-zh"
        self.log = io.StringIO()
        self.enterContext(redirect_stdout(self.log))
        self.enterContext(redirect_stderr(self.log))

    def build_zip(self, lang="zh"):
        with patch.object(sys, "argv", ["builder", "--lang", lang, "--zip", "--output", str(self.out)]), \
                patch.object(builder, "EMBEDDING_CACHE", self.out / "absent"):
            return builder.main()

    def test_previous_directory_survives_even_if_strict_fails(self):
        self.root.mkdir()
        old = self.root / "previous.txt"
        old.write_text("retained")
        with patch.object(builder, "_stage_payload", return_value=False), self.assertRaises(SystemExit):
            builder.build("win-x64", self.out, strict=True, lang="zh")
        self.assertTrue(old.is_file())
        self.assertEqual(old.read_text(), "retained")

    def test_existing_zip_not_replaced(self):
        old = self.out / (self.root.name + ".zip")
        old.write_bytes(b"previous")
        with self.assertRaises(SystemExit):
            self.build_zip()
        self.assertEqual(old.read_bytes(), b"previous")
        self.assertFalse(self.root.exists())

    def test_both_languages_preflight_before_first_write(self):
        en = self.out / (self.root.name[:-2] + "en")
        en.mkdir()
        with self.assertRaises(SystemExit):
            self.build_zip("both")
        self.assertFalse(self.root.exists())

    def test_zip_only_current_output(self):
        unrelated = self.out / "archive"
        unrelated.mkdir()
        (unrelated / "BUILD_INFO.json").write_text("{}")
        (unrelated / "marker.txt").write_text("other")
        self.assertEqual(self.build_zip(), 0)
        self.assertFalse((self.out / "archive.zip").exists())
        with zipfile.ZipFile(self.out / (self.root.name + ".zip")) as z:
            self.assertIsNone(z.testzip())
            self.assertIn(self.root.name + "/BUILD_INFO.json", z.namelist())

    def test_shallow_check_never_claims_hash_matching(self):
        check = SimpleNamespace(ok=True, build_info={}, file_count=5, warnings=[])
        with patch.object(installer, "verify_release", return_value=check):
            self.assertEqual(installer.verify_cmd(self.root, deep=False), 0)
        self.assertNotIn("SHA256 全部匹配", self.log.getvalue())

    def model_gate(self, model):
        for rel in ("payload/app", "payload/python-runtime", "installer", "payload/embedding"):
            (self.root / rel).mkdir(parents=True, exist_ok=True)
        for rel in ("payload/python-runtime/python.exe", "installer/install.py",
                    "installer/install.bat", "installer/uninstall.bat", "SHA256SUMS",
                    "payload/embedding/artifact.json", "payload/embedding/model.onnx",
                    "payload/embedding/tokenizer.json"):
            (self.root / rel).touch()
        info = dict(git_commit="a"*40, python_version="3.11", dependency_lock_sha256="b"*64, embedding=model)
        builder._strict_gate(self.root, True, info, dict(inventory_complete=True, summary={}),
                             dict(files=[1]), SimpleNamespace(ok=True, code="OK", failures=[]), 2,
                             dict(staged=True, code=builder.EMB_OK, build_info=model))

    def test_only_matching_model_provenance_qualifies(self):
        model = json.loads(builder.EMBEDDING_CONTRACT.read_bytes())
        licenses = builder.REPO / "vendor/licenses"
        dest = self.root / "LICENSES/models"
        shutil.copytree(licenses / "bge-small-zh-v1.5", dest / "bge-small-zh-v1.5")
        with self.assertRaises(SystemExit):
            self.model_gate(model)
        self.assertIn("EMBEDDING_LICENSE_MISSING", self.log.getvalue())

    def test_matching_model_suffices_and_modified_bytes_are_rejected(self):
        model = json.loads(builder.EMBEDDING_CONTRACT.read_bytes())
        name = model['base_model'].split('/')[-1]
        dest = self.root / "LICENSES/models" / name
        shutil.copytree(builder.REPO / "vendor/licenses" / name, dest)
        self.model_gate(model)
        with self.assertRaises(SystemExit):
            self.model_gate(dict(model, artifact_revision="wrong"))
        (dest / "LICENSE").write_bytes(b"changed")
        with self.assertRaises(SystemExit):
            self.model_gate(model)


if __name__ == "__main__":
    unittest.main(verbosity=2)
