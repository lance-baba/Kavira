"""Synthetic P1F tests. No external servers, buyer data or licenses."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import test_env
test_env.activate_test_library()
from app.core import config, llm, search


class OfflineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        config.load(self.path / "config.ini")
        self.gw = llm.Gateway()

    def test_recurring_and_one_off_are_distinct(self):
        for txt, expected in [("花市开放时间为周六早上。", True),
                              ("花市每周六早上开放。", False)]:
            result = search.SearchResult(query="花市什么时候开放？", route="like")
            result.parents = [dict(title="花市", path="a.md", content=txt)]
            prompt = self.gw.build_prompt(result.query, result, [])
            self.assertEqual("重复频率" in prompt, expected)

    def test_code_before_object_with_negative_controls(self):
        q = "GD-535 是什么工具？"
        for txt, expected in [("标签为 GD-535 的角尺由仓库保管。", True),
                              ("标签为 GD-533 的角尺与 GD-535 无关。", False),
                              ("标签为 GD-535。隔壁有锯子。", False)]:
            result = search.SearchResult(query=q, route="like")
            result.parents = [dict(title="仓库", path="a.md", content=txt)]
            self.assertEqual("反向" in self.gw.build_prompt(q, result, []), expected)

    def test_automatic_bundle_is_opt_out_and_preserves_users(self):
        from app.core import bundled_ai as ba
        self.assertTrue(ba.want_builtin())
        for k,v in (("ollama_chat_model","existing"),("provider","api"),("provider","offline"),
                    ("ollama_host","http://localhost:33111"),("ollama_autostart","0"),("api_key","test-placeholder")):
            with self.subTest(k=k,v=v):
                old = config.get_str("AI", k, "")
                config.update({"AI":{k:v}})
                self.assertFalse(ba.want_builtin())
                config.update({"AI":{k:old}})

    def test_no_bundle_does_not_activate_or_write_config(self):
        from app.core import bundled_ai as ba
        self.assertIsNone(ba.discover(self.path))
        self.assertFalse(self.gw.using_builtin)
        self.assertEqual(config.get_str("AI", "ollama_chat_model", ""), "")

    def test_missing_payload_fails_closed_without_spawn(self):
        from app.core import bundled_ai as ba
        b=ba.Builtin(self.path)
        with patch("subprocess.Popen") as popen:
            b.start()
            b.worker.join(5)
            self.assertEqual(b.snapshot()["phase"], "failed")
            popen.assert_not_called()
            b.stop()

    def test_loading_or_failed_never_calls_cloud(self):
        from app.core import bundled_ai as ba
        self.gw.builtin=ba.Builtin(self.path)
        config.update({"AI":{"provider":"builtin","api_key":"test-placeholder"}})
        with patch.object(self.gw,"_probe_tags",side_effect=AssertionError("no external calls")):
            self.assertEqual(self.gw.resolve_provider()[0],"offline")
            self.assertFalse(self.gw.ai_readiness()["chat_ready"])
            self.assertEqual(self.gw._degrade_target(),"offline")
        self.gw.builtin.stop()

    def test_private_env_is_loopback_and_offline(self):
        from app.core import bundled_ai as ba
        with patch.dict("os.environ",{"OLLAMA_ORIGINS":"*", "OLLAMA_MODELS":"unrelated",
                                      "HTTPS_PROXY":"http://example.invalid","API_KEY":"dummy"}):
            env = ba.environment(self.path, self.path / "profile", 12341)
        self.assertEqual(env["OLLAMA_HOST"], "127.0.0.1:12341")
        self.assertEqual(env["OLLAMA_NO_CLOUD"],"1")
        self.assertFalse(Path(env["OLLAMA_MODELS"]).is_absolute())
        self.assertEqual((self.path/"runner"/env["OLLAMA_MODELS"]).resolve(), self.path/"models")
        self.assertNotIn("APPDATA", env)
        self.assertNotIn("LOCALAPPDATA", env)
        self.assertNotIn("OLLAMA_ORIGINS",env)
        self.assertNotIn("API_KEY",env)
        self.assertNotIn("HTTPS_PROXY",env)

    def test_offline_builder_rejects_partial_resource(self):
        from scripts import build_release as br
        with self.assertRaises((RuntimeError, SystemExit, ValueError)):
            br.stage_local_ai(self.path,self.path/"empty")

    def test_chinese_model_path_does_not_require_junction(self):
        from app.core import bundled_ai as ba
        d = self.path / "测试 路径"
        (d/"runner").mkdir(parents=True)
        (d/"models").mkdir()
        env = ba.environment(d, d/"profile", 12341)
        self.assertTrue(env["OLLAMA_MODELS"].isascii())
        self.assertEqual((d/"runner"/env["OLLAMA_MODELS"]).resolve(), d/"models")
        self.assertEqual(env["USERPROFILE"], str(d/"profile"))

    def test_runner_failure_is_visible_and_local_only(self):
        from app.core import bundled_ai as ba
        self.gw.builtin = ba.Builtin(self.path)
        self.gw.builtin.phase = "ready"
        self.gw._record_generation((self.gw.ollama_host,self.gw.ollama_model), False)
        self.assertEqual(self.gw.ai_readiness()["generation_check"], "failed")
        self.assertEqual(self.gw.resolve_provider()[0], "offline")

    def test_scoped_event_queries_require_subject_condition_and_outcome(self):
        cases = [
            ("图书馆几时闭馆？", "图书馆每周五闭馆。", True),
            ("美术馆哪天不开放？", "美术馆星期五闭馆。", True),
            ("展览馆哪天不开放？", "音乐厅周二不开门。", False),
            ("南门美术馆哪天不开放？", "北门美术馆周一闭馆。", False),
            ("图书馆哪天不开门？", "图书馆工作日开门。剧院星期一闭馆。", False),
            ("拍完照多久能收到精修照片？", "拍摄完成三天后交付精修照片。", True),
            ("拍完照多久能收到精修照片？", "拍摄完成后交付底片。预约需提前三天。", False),
            ("拍完照多久能收到精修照片？", "拍摄完成五天后提供未精修照片。", False),
            ("快递没取超过三天怎么办？", "快递逾期超过七十二小时将收取保管费。", True),
            ("快递没取超过三天怎么办？", "快递逾期超过五天将收取保管费。", False),
            ("快递没取超过三天怎么办？", "快递逾期超过三天。租借物品超时需退还。", False),
            ("快递没取超过三天怎么办？", "快递逾期超过三天退回。快递超时四天丢弃。", False),
        ]
        for question, body, allowed in cases:
            with self.subTest(question=question, body=body):
                self.assertEqual(bool(search.scoped_paraphrase(question, body)), allowed)

    def test_upgrade_carries_only_settings_of_existing_app(self):
        from scripts import install_windows as installer
        app, staging = self.path/"installed", self.path/"staging"
        app.mkdir()
        staging.mkdir()
        cfg = app/"config.ini"
        cfg.write_bytes(b"[AI]\nprovider=ollama\nollama_chat_model=local-demo\n")
        installer._retain_settings(app, staging)
        self.assertFalse((staging/"config.ini").exists())
        (app/"app").mkdir()
        (app/"app/launcher.py").touch()
        (app/"private.txt").touch()
        installer._retain_settings(app, staging)
        self.assertEqual(list(staging.iterdir()), [staging/"config.ini"])
        self.assertEqual(cfg.read_bytes(), (staging/"config.ini").read_bytes())

    def test_packaging_rejects_same_size_corruption(self):
        from scripts import build_release as br
        src = self.path/"src"
        src.mkdir()
        (src/"fake").write_bytes(b"x")
        with patch.object(br.json, "loads", return_value={"fake":{"size":1, "sha256":"0"*64}}):
            with self.assertRaisesRegex(ValueError,"校验失败"):
                br.stage_local_ai(self.path/"bad",src)

    def test_stream_fixture_reads_complete_request_before_close(self):
        import http.server
        import threading
        from tests.test_p0_stream_ux import _Handler
        from app.core.net_util import http_post_stream

        with http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler) as srv:
            worker = threading.Thread(target=srv.serve_forever)
            worker.start()
            try:
                for n in (2, 256 * 1024, 1024 * 1024):
                    lines = list(http_post_stream(f"http://127.0.0.1:{srv.server_port}/fast",
                                                  {"body": "x" * n}, with_proxy=False))
                    self.assertEqual(json.loads(lines[0]), {"x": 1})
            finally:
                srv.shutdown()
                worker.join(5)
                self.assertFalse(worker.is_alive())

    def test_extract_object_only_for_object_questions(self):
        for query, expected in [
            ("NP-503 修的是什么？", True), ("NP-503 对应什么设备？", True),
            ("NP-503 的故障是什么？", False), ("NP-503 的价格是什么？", False),
            ("NP-503 修过什么部件？", False), ("NP-503 是什么品牌？", False),
        ]:
            result = search.SearchResult(query=query, route="like")
            result.parents = [dict(title="修理单", path="a.md", content="紫色耳机的维修单号是 NP-503。")]
            prompt = self.gw.build_prompt(query, result, [])
            self.assertEqual("只输出物品名称" in prompt.split(query)[-1], expected, query)

    def test_notice_date_not_used_as_event_date(self):
        body = "6月1日初稿。讨论暂定在周二。已被6月3日通知替代。6月3日生效。讨论改在6月7日周五。"
        for query, show_notice_dates in [
            ("讨论改期前后是星期几？", False), ("讨论现在什么时候开？", False),
            ("通知何时生效？", True), ("初稿是什么日期？", True),
            ("6月3日的通知说讨论在周几？", True),
        ]:
            result = search.SearchResult(query=query, route="like")
            result.parents = [dict(title="讨论日程", path="schedule.md", content=body)]
            prompt = self.gw.build_prompt(query, result, [])
            for date in ("6月1日","6月3日"):
                self.assertEqual(date in prompt, show_notice_dates, query)
            self.assertIn("6月7日周五",prompt)
            self.assertIn("周二",prompt)
            self.assertEqual(result.parents[0]["content"], body)

    def test_shutdown_waits_for_whole_private_job(self):
        import struct
        from app.core import bundled_ai as ba
        from unittest.mock import Mock
        api = Mock()
        counts = iter((2, 1, 0))

        def read(job, kind, buf, size, result):
            self.assertEqual((job,kind,size), (117,1,48))
            struct.pack_into("I",buf,40,next(counts))
            return 1

        api.QueryInformationJobObject.side_effect = read
        ba._drain_job(api,117)
        api.TerminateJobObject.assert_called_once_with(117,0)
        self.assertEqual(api.QueryInformationJobObject.call_count,3)
