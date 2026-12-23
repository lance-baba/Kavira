"""P1E regressions. No model download, network or user data."""
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from tests import test_env
test_env.activate_test_library()
from app.core import config, context, llm, ollama_runtime
from scripts import build_release


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        config.load(self.root / "config.ini")
        config.update({"AI": {"provider": "ollama", "ollama_chat_model": "sample"}})
        self.gw = llm.Gateway()
        self.enterContext(patch.object(self.gw, "ollama_status"))
        self.gw.state.ollama_checked_at = 1

    def test_open_database_is_not_ready_while_boot_checks_license(self):
        ctx = context.AppContext()
        ctx.db = object()  # DB is published before startup has verified activation.
        with ctx._boot_lock:
            self.assertFalse(ctx.status()["ready"])
        ctx.boot_error = "startup interrupted"
        self.assertEqual(ctx.status(), {"ready": False, "boot_error": "startup interrupted"})

    def test_distinguish_unreachable_from_undetected(self):
        for exe, expected in [(None, False), (Path("installed"), True)]:
            with patch.object(ollama_runtime, "find_ollama_exe", return_value=exe):
                self.assertIs(self.gw.ai_readiness()["runtime_detected"], expected)

    def test_empty_reply_error_recovery_and_model_scope(self):
        self.gw.state.ollama_healthy = True
        self.gw.state.ollama_models = ["sample", "other"]
        self.enterContext(patch.object(self.gw, "list_ollama_models", return_value={
            "available": True, "models": [{"name": n} for n in self.gw.state.ollama_models]}))
        with patch.object(llm.net_util, "http_post_json") as post:
            for response in [(200, {}), (500, {"error": "out of memory"})]:
                post.return_value = response
                self.assertFalse(self.gw.test_ollama()["ok"])
                self.assertEqual(self.gw.ai_readiness()["generation_check"], "failed")
                self.assertEqual(self.gw.resolve_provider()[0], "ollama")  # allow retry
                config.update({"AI": {"ollama_chat_model": "other"}})
                self.assertEqual(self.gw.ai_readiness()["generation_check"], "untested")
                config.update({"AI": {"ollama_chat_model": "sample"}})
            post.return_value = 200, {"message": {"content": "可用"}}
            self.assertTrue(self.gw.test_ollama()["ok"])
            self.assertEqual(self.gw.ai_readiness()["generation_check"], "passed")

    def test_explicit_relations_in_prompt(self):
        for query, text, hint in [
            ("公干的开支能报吗", "# 费用说明\n出差费用可以报销。", "出差 费用 报销"),
            ("公干的开支能报吗", "出差费用可以报销。", "出差 费用 报销"),
            ("北方公干的开支能报吗", "出差费用可以报销。", ""),
            ("谁联络研讨会？", "本届研讨会协调人为柳洋。", "协调人"),
            ("AB-824 对应什么物品？", "双筒望远镜的登记编号是 AB-824。", "反向"),
            ("CD-206 对应什么物品？", "展厅存有望远镜。CD-206 已撤销。", ""),
        ]:
            with self.subTest(query=query):
                result = llm.search_mod.SearchResult(query=query, route="like")
                result.parents = [dict(content=text, title="摘录", path="notes/doc.md", parent_id="abc", doc_id="a")]
                prompt = self.gw.build_prompt(query, result, [])
                if hint:
                    self.assertIn(hint, prompt.split("【资料片段】")[0])
                else:
                    self.assertNotIn("反向", prompt)
                    self.assertNotIn("同义", prompt)

    def test_grouped_citation_validation_across_frames(self):
        refs = [{"id": 1}, {"id": 2}]
        check = llm._citation_notices
        self.assertFalse(list(check(["记录[1,", " 2]"], refs)))
        self.assertTrue(list(check(["有效[1]，混合[2，9]"], refs)))

    def test_archive_excludes_interpreter_cache(self):
        d = self.root / "candidate"
        (d / "__pycache__").mkdir(parents=True)
        (d / "BUILD_INFO.json").write_text("{}")
        (d / "__pycache__/probe.pyc").touch()
        (d / "startup.pyo").touch()
        with zipfile.ZipFile(build_release._zip_packages([d])[0]) as z:
            self.assertEqual(z.namelist(), ["candidate/BUILD_INFO.json"])
