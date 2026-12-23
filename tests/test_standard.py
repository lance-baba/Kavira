import unittest
from unittest.mock import patch
from tests import test_env
test_env.activate_test_library()
from app.core import llm, bundled_ai as ba, search, config


class StandardTests(unittest.TestCase):
    def test_standard_prompt(self):
        with patch.object(ba, 'STANDARD', True, create=True):
            r = search.SearchResult(query="何时开馆", route='like')
            r.parents = [dict(path="notes/secret.md", title="备忘", content="上午八点开馆。")]
            text = llm.Gateway.build_prompt(r.query, r, None, compact=True)
            self.assertIn("八点", text)
            self.assertNotIn("secret.md", text)

    def test_old(self):
        docs = [dict(content="原计划去码头，已被新通知取代。"), dict(content="新通知改去车站。")]
        self.assertEqual(llm._focus("最早去哪？", docs), docs[:1])
        self.assertEqual(llm._focus("改期前后去哪？", docs), docs)

    def test_meeting(self):
        docs = [dict(content="野餐带水。"), dict(content="舞蹈队在车站集合。")]
        self.assertEqual(llm._focus("野餐小组在哪儿集合？", docs), docs[:1])

    def test_identifier(self):
        self.assertIn("资产号", llm._short_instruction("相机的编号是多少？", "资产号 AB-141 的相机。"))
        self.assertNotIn("资产号", llm._short_instruction("相机型号是多少？", "资产号 AB-141 的相机。"))

    def test_no_path_delta(self):
        frames = [{"type":"delta","content":x} for x in "西门[1]。\n来源：notes/secret.md"]
        frames.append({"type":"ollama_done"})
        result = list(llm._checked_short(frames, ["西门。"]))
        self.assertEqual("".join(x.get("content","") for x in result), "西门[1]。")

    def test_id_hallucination(self):
        self.assertFalse(llm._short_text("标号 RT-111[1]。", ["标号 RT-112。"]))

    def test_invalid_citation(self):
        self.assertFalse(llm._short_text("青色[2]。", ["青色。"]))

    def test_refusal(self):
        self.assertNotIn("[", llm._short_text("现有资料没有明确说明。另一个小组在东门[2]。", ["待定","东门"]))

    def test_path_only(self):
        self.assertFalse(llm._short_text("文件在 C:\\Private\\memo.md [1]", ["笔记。"]))

    def test_short_compound(self):
        self.assertIn("周五", llm._short_text("原定周二[1]。改到周五[2]。", ["周二", "周五"]))

    def test_single_fragment(self):
        self.assertNotIn("因为",llm._short_text("蓝色[1]。\n\n因为是蓝色。",["蓝色。"]))

    def test_count_scope(self):
        q = "南楼一共几台冰箱？"
        self.assertNotIn("北楼", llm._focus_body(q, "南楼有三台冰箱，北楼有六台冰箱。"))
        self.assertIn("北楼", llm._focus_body("南楼和北楼共有几台？", "南楼有三台冰箱，北楼有六台冰箱。"))

    def test_reading_scope(self):
        self.assertNotIn("M-897", llm._focus_body("M-898是多少？", "本组 M-898 为七米，M-897 为三米。"))

    def test_heading_reference(self):
        self.assertEqual(llm._short_text("黄色。[HZ11]", ["# HZ11 台账 黄色。"]), "黄色。[1]")
        self.assertFalse(llm._short_text("黄色。[HZ11]", ["# HZ11 甲", "# HZ11 乙"]))

    def test_reject_before_citing(self):
        self.assertEqual(llm._short_text("地点未在资料中提及。另一个小组在西门[2]。",["无","西门"]), "资料不足，现有资料没有明确说明。")

    def test_history_second_lookup(self):
        from unittest.mock import Mock
        gateway = llm.Gateway()
        gateway.builtin = Mock()
        current = search.SearchResult(query="书法班原定在哪里？", route="like")
        current.parents = [dict(content="书法班最新通知，改在东区。")]
        old = search.SearchResult(query="书法班", route="like")
        old.parents = [dict(content="书法班原计划在西区，已被新通知取代。")]
        with patch.object(ba,"STANDARD",True), patch.object(ba,"want_builtin",return_value=True), patch.object(
                search, "hybrid_search", side_effect=[current,old]) as lookup:
            r = gateway.retrieve(current.query)
            self.assertEqual(r.query,current.query)
            self.assertEqual(r.parents,old.parents)
            self.assertEqual(lookup.call_count,2)

    def test_do_not_replace_with_unrelated_old(self):
        self.assertIsNone(llm._original_topic("新版和旧版有何区别？"))
        self.assertIsNone(llm._original_topic("最早几点开门？"))
        self.assertIsNone(llm._original_topic("体检原定和现在分别在哪里？"))

    def test_historical_request_ignores_new_status(self):
        msg = llm._short_instruction("话剧社原定在哪里演出？","话剧社原计划在礼堂演出，已被其他通知取代。")
        self.assertIn("仅回答原安排", msg)
        self.assertNotIn("仅回答原安排", llm._short_instruction("话剧社现在在哪里？","原通知已取消。"))

    def test_refusal_after_commentary(self):
        self.assertEqual(llm._short_text("根据资料[1]，已排班，但未提供具体工位。因此现有资料没有明确说明。", ["已排班。"]),
                         "资料不足，现有资料没有明确说明。")

    def test_standard_package_labels_and_tooltips(self):
        from pathlib import Path
        from scripts import build_release as build
        root = Path(__file__).resolve().parents[1]
        text = build._standard_ui((root/'app/web/app.js').read_text('utf8'))
        self.assertIn("内置 LFM3 已就绪",text)
        self.assertNotIn("内置 Qwen",text)
        self.assertIn("const STANDARD_EDITION = true;",text)
        self.assertIn("STANDARD_EDITION ? ",text)
        self.assertIn('attr("path", ref.path',text)
