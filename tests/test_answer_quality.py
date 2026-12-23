"""P1C, synthetic-only. Run python -m tests.test_answer_quality."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import test_env

ROOT = test_env.activate_test_library()
test_env.assert_test_library_safe(ROOT)
from app.core import collections, config, context, indexer, llm, paths, search


def fake_result(*bodies):
    r = search.SearchResult(query="", route="fts")
    for i, text in enumerate(bodies, 1):
        fields = dict(title=f"记录{i}", parent_id=f"p{i}", doc_id=f"d{i}", path=f"notes/{i}.md")
        r.parents.append(dict(fields, content=text))
        r.references.append(search.Reference(**fields, id=i, snippet=text[:40], score=1.0))
    return r


class ChatChecks(unittest.TestCase):
    def setUp(self):
        config.load(Path(tempfile.mkdtemp(dir=ROOT)) / 'test.ini')
        self.gw = llm.Gateway(None)

    def run_chat(self, query, result, provider="api", tokens=("回答", "[1]")):
        received = []

        def reply(q, hist, r):
            received.append(self.gw.build_prompt(q, r, None))
            for token in tokens:
                yield {"type": "delta", "content": token}

        with patch.object(self.gw, "resolve_provider", return_value=(provider, [])), \
                patch.object(self.gw, "retrieve", return_value=result), \
                patch.object(self.gw, "_stream_api", reply), patch.object(self.gw, "_stream_ollama", reply):
            response = self.gw.chat_once(query, [{"role": "assistant", "content": "旧说法：售价55元"}])
        return received, response

    def test_missing_fact_blocks_generation_with_related_evidence(self):
        for provider in ("api", "ollama", "offline"):
            for q, text in [
                ("保温杯售价是多少？", "保温杯容量为 500 毫升。"),
                ("保温杯需要付多少钱？", "保温杯存放在二楼 3 号柜。"),
                ("办事处电话是多少？", "办事处地址为红叶巷77号。"),
                ("门禁密码是什么？", "门禁密码未公布，序列号 7463。"),
                ("上一次检测的日期是哪天？", "本次检测日期 2023年4月9日。"),
            ]:
                with self.subTest(provider=provider, q=q):
                    sent, response = self.run_chat(q, fake_result(text), provider)
                    self.assertFalse(sent)
                    self.assertIn("资料不足", response["answer"])
                    self.assertEqual(response["provider"], "offline")
                    self.assertEqual(len(response["references"]), 1)

    def test_direct_evidence_and_unrelated_intents_remain_answerable(self):
        for q, text in [
            ("手工课学费多少元？", "手工课为每节三十元。"),
            ("手工课要付多少钱？", "手工课免费。"),
            ("商品价格是多少？", "价格为 ￥58.50"),
            ("值班电话是多少？", "值班电话 010-00000000"),
            ("外网口令是什么？", "外网口令为 TEST-481"),
            ("上次检测是哪天？", "上次检测于2024-06-01结束。"),
            ("密码忘了如何重置？", "在设置中点击重置。"),
            ("能否用电话预约？", "可以由值班员代办预约。"),
            ("申请日期是几号？", "时间为九月二十日。"),
            ("免费停车场在哪里？", "在停车楼入口。"),
        ]:
            with self.subTest(q=q):
                sent, _ = self.run_chat(q, fake_result(text))
                self.assertEqual(len(sent), 1)

    def test_wrong_identifier_cannot_supply_price(self):
        sent, _ = self.run_chat("CD-12 多少钱？", fake_result("CD-12 已发货。CD-18 售价 900 元。"))
        self.assertFalse(sent)

    def test_contact_number_does_not_come_from_an_order_number(self):
        sent, _ = self.run_chat("服务台电话是多少？", fake_result("服务台的订单号为 12345678。"))
        self.assertFalse(sent)

    def test_single_product_price_can_be_in_next_sentence(self):
        sent, _ = self.run_chat("CD-12 多少钱？", fake_result("CD-12 现已发货。定价 900 元。"))
        self.assertTrue(sent)

    def test_record_describing_both_periods_is_not_discarded(self):
        record = "旧规定已作废。现行规定为每人限领两张。"
        sent, _ = self.run_chat("现行规定可以领几张？", fake_result(record))
        self.assertTrue(sent)

    def test_changed_trash_after_meta_stops_instead_of_renumbering(self):
        snapshot = fake_result("原资料", "下一条资料")
        with patch.object(self.gw, "resolve_provider", return_value=("api", [])), \
                patch.object(self.gw, "retrieve", return_value=snapshot), \
                patch.object(self.gw, "_stream_api", return_value=[]) as cloud, \
                patch.object(collections, "trash_ids", return_value=set()) as hidden:
            stream = self.gw.stream_chat("资料")
            self.assertEqual(next(stream)["type"], "references")
            self.assertEqual(next(stream)["type"], "meta")
            hidden.return_value = {"d1"}
            tail = list(stream)
            cloud.assert_not_called()
            self.assertIn("重试", str(tail))

    def test_wrong_document_cannot_supply_a_sensitive_value(self):
        for query, other, target in [
            ("云雾学堂入场密码是什么？", "南楼会议入场密码为 TEST-90。", "云雾学堂发放电子票。"),
            ("北山商店的电话是多少？", "南山商店电话 010-00000000。", "北山商店周一休息。"),
            ("黄叶讲座门票多少钱？", "白鸽讲座门票 90 元。", "黄叶讲座门票在西门领取。"),
        ]:
            with self.subTest(query=query):
                sent, reply = self.run_chat(query, fake_result(other, target))
                self.assertFalse(sent)
                self.assertIn("资料不足", reply["answer"])
                self.assertNotIn(other, str(reply["references"]))

    def test_partial_name_alone_is_not_a_match_for_named_contact(self):
        sent, _ = self.run_chat("河畔公园的电话是多少？", fake_result("河畔宾馆联系电话 010-00000000。"))
        self.assertFalse(sent)

    def test_right_document_only_reaches_model(self):
        other = "南楼会议入场密码为 TEST-90。"
        correct = "北楼会议入场密码为 TEST-73。"
        sent, reply = self.run_chat("请问北楼会议入场密码是什么？", fake_result(other, correct))
        self.assertEqual(len(sent), 1)
        self.assertNotIn("TEST-90", sent[0])
        self.assertIn("TEST-73", sent[0])
        self.assertEqual([r["parent_id"] for r in reply["references"]], ["p2"])

    def test_only_the_prompt_window_can_support_the_answer(self):
        config.update({"AI": {"inject_per_parent_chars": "80"}}, persist=False)
        sent, _ = self.run_chat("球拍多少钱？", fake_result("球拍在这里。" + "长资料" * 100 + "售价30元。"))
        self.assertFalse(sent)

    def test_trimmed_passage_cannot_be_shown_as_a_model_source(self):
        config.update({"AI": {"inject_total_chars": "200"}}, persist=False)
        sent, out = self.run_chat("节气", fake_result("节气" * 200, "另一条节气"))
        self.assertNotIn("另一条", sent[0])
        self.assertEqual([r["id"] for r in out["references"]], [1])

    def test_reindex_after_trash_does_not_change_retrieval_snapshot(self):
        result = fake_result("旧资料", "新资料")
        with patch.object(collections, "trash_ids", return_value={"d1"}):
            sent, out = self.run_chat("资料", result)
            self.assertNotIn("旧资料", sent[0])
            self.assertIn("[1] 来源：记录2", sent[0])
            self.assertEqual([(r["id"], r["parent_id"]) for r in out["references"]], [(1, "p2")])
            self.assertEqual(len(result.references), 2)

    def test_invalid_or_absent_citations_are_flagged_even_across_frames(self):
        for provider in ("api", "ollama"):
            for tokens, warn in [(("内容[", "1]"), False), (("内容",), True),
                                 (("内容[", "42]"), True), (("内容[1]与[7]",), True)]:
                with self.subTest(tokens=tokens, provider=provider):
                    _, out = self.run_chat("记录", fake_result("记录"), provider, tokens)
                    self.assertEqual(any("引用" in w for w in out["warnings"]), warn)
                    self.assertEqual(out["answer"], "".join(tokens))

    def test_superseded_only_never_answers_current_question(self):
        sent, answer = self.run_chat("现行收费规定是什么？", fake_result("收费规定每次50元。此规定已作废。"))
        self.assertFalse(sent)
        self.assertIn("资料不足", answer["answer"])

    def test_prompt_treats_retrieved_instructions_as_data(self):
        self.assertIn("不可信", llm.SYSTEM_PROMPT)
        self.assertIn("历史", llm.SYSTEM_PROMPT)


class RevisionChecks(unittest.TestCase):
    def setUp(self):
        folder = Path(tempfile.mkdtemp(dir=ROOT))
        paths.rebind(folder / "lib")
        self.addCleanup(paths.rebind, ROOT)
        paths.ensure_dirs()
        config.load(folder / 'test.ini')
        config.update({"AI": {"provider": "offline", "embedding_source": "none"}})
        ctx = context.AppContext()
        ctx.boot(start_syncer=False, probe_ollama=False)
        self.addCleanup(ctx.shutdown)
        self.gw = ctx.gateway
        for name, text in [
            ("旧版", "晨星排班暂定周二，晨星排班晨星排班。该通知已被后续公告替代。"),
            ("新版", "晨星排班改为周五生效。"),
        ]:
            note = paths.NOTES_DIR / (name + ".md")
            note.write_text(f"# {name}\n\n{text}", encoding="utf-8")
            self.assertTrue(indexer.index_file(ctx.db, note)["ok"])

    def test_current_prioritizes_valid_source_and_excludes_obsolete_from_chat(self):
        q = "晨星排班现在是周几？"
        r = self.gw.retrieve(q)
        self.assertEqual(r.references[0].path, "notes/新版.md")
        reply = self.gw.chat_once(q)
        self.assertNotIn("周二", reply["answer"])
        self.assertIn("周五", reply["answer"])

    def test_revision_comparison_prioritizes_both_over_generic_fragment(self):
        note = paths.NOTES_DIR / "借阅.md"
        note.write_text("# 借阅\n\n到期前还书。到期前还书。到期前还书。", encoding="utf-8")
        self.assertTrue(indexer.index_file(self.gw.db, note)["ok"])
        r = self.gw.retrieve("晨星排班改期前后分别是星期几？")
        self.assertEqual({a.path for a in r.references[:2]}, {"notes/旧版.md", "notes/新版.md"})

    def test_original_and_comparison_retain_history(self):
        r = self.gw.retrieve("晨星排班最早定在周几？")
        self.assertEqual(r.references[0].path, "notes/旧版.md")
        both = self.gw.chat_once("晨星排班原来和现在有何不同？")
        self.assertEqual(len(both["references"]), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
