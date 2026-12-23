"""Run separately with python -m tests.test_short_note_search. Synthetic libraries only."""
import math
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests import test_env

ROOT = test_env.activate_test_library()
test_env.assert_test_library_safe(ROOT)
from app.api import search as search_api
from app.core import collections, config, context, indexer, llm, paths, search


class ShortNoteTests(unittest.TestCase):
    query = "能不能换个说法试试看"

    def setUp(self):
        directory = Path(tempfile.mkdtemp(dir=ROOT))
        paths.rebind(directory / "library")
        self.addCleanup(paths.rebind, ROOT)
        paths.ensure_dirs()
        config.load(directory / "config.ini")
        config.update({"AI": {"provider": "offline", "ollama_autostart": "0", "embedding_source": "none"}})
        ctx = context.AppContext()
        ctx.boot(start_syncer=False, probe_ollama=False)
        self.addCleanup(ctx.shutdown)
        self.db = ctx.db
        self.model = SimpleNamespace(source="local_onnx",
                                     resource=SimpleNamespace(id="multilingual-e5-small-int8"))
        self.gw = llm.Gateway(self.db, self.model)
        self.first = self.add("a", "藏品登记", "琥珀陈列于橡木匣。")
        self.other = self.add("b", "演出安排", "剧院正门悬挂灯笼。")
        self.knn = self.enterContext(patch.object(search, "_vec_search"))
        self.distances()

    def add(self, name, title, body):
        note = paths.NOTES_DIR / (name + ".md")
        note.write_text(f"# {title}\n\n{body}", encoding="utf-8")
        self.assertTrue(indexer.index_file(self.db, note)["ok"])
        return self.db.query_one(
            "SELECT c.* FROM chunks c JOIN documents d USING(doc_id) WHERE d.rel_path=?",
            ("notes/" + note.name,))

    def distances(self, top=.90, second=.83):
        self.knn.return_value = [(row["chunk_id"], math.sqrt(2 * (1 - score)))
                                 for row, score in [(self.first, top), (self.other, second)]]

    def test_corroborated_paraphrase_and_negative_controls(self):
        for question, text, supported in (
            ("外派公干的开支能报吗", "出差费用可以报销。", True),
            ("爬山之前在哪儿碰头", "登山活动。集合点在车站西门。", True),
            ("外派公干的开支能报吗", "出差安排已定。住宿费不予报销。", False),
            ("爬山之前在哪儿碰头", "登山活动。游泳队集合点在车站西门。", False),
            ("北区爬山之前在哪儿碰头", "南区登山活动。集合点在车站西门。", False),
            ("爬山之前在哪儿碰头", "登山活动。集合地点待定。", False),
        ):
            with self.subTest(question=question, text=text):
                item = self.add("p", "备忘", text)
                def results(a, b):
                    return [(row["chunk_id"], math.sqrt(2 * (1 - score)))
                            for row, score in [(item, a), (self.other, b)]]
                for a, b, valid in [(.91, .83, supported), (.879, .82, False), (.91, .907, False)]:
                    self.knn.side_effect = [results(.87, .84), results(a, b)]
                    res = self.gw.retrieve(question)
                    self.assertEqual(bool(res.references), valid)
                    if valid:
                        self.assertIn("short-note", res.route)
                        self.assertGreaterEqual(self.knn.call_count, 2)

    def related(self, q=None):
        return getattr(self.gw.retrieve(q or self.query), "related", None)

    def test_browsable_but_never_a_citation_or_prompt(self):
        r = self.gw.retrieve(self.query)
        self.assertFalse(r.references)
        self.assertFalse(r.parents)
        self.assertNotIn("橡木匣", self.gw.build_prompt(self.query, r, None))
        self.assertIsNotNone(getattr(r, "related", None))
        self.assertEqual(r.related.path, "notes/a.md")
        self.assertEqual(r.related.parent_id, self.first["parent_id"])
        self.assertIn("橡木匣", r.related.snippet)
        self.assertGreater(r.related.source_start_line, 0)
        self.knn.assert_called_once()

    def test_notes_api_separates_related_and_exact_hits(self):
        payloads = []
        h = SimpleNamespace(ctx=SimpleNamespace(db=self.db, embedder=self.model),
                            _send_json=payloads.append)
        search_api.search(h, {"q": [self.query], "local_only": ["1"]})
        data = payloads[-1]["data"]
        self.assertEqual(data["references"], [])
        self.assertEqual((data.get("related") or {}).get("path"), "notes/a.md")
        search_api.search(h, {"q": ["橡木匣"]})
        self.assertTrue(payloads[-1]["data"]["references"])
        self.assertFalse(payloads[-1]["data"].get("related"))

    def test_no_generation_from_suggestion(self):
        for provider in ("offline", "ollama", "api"):
            with self.subTest(provider=provider), \
                    patch.object(self.gw, "resolve_provider", return_value=(provider, [])), \
                    patch.object(self.gw, "_stream_ollama", return_value=[]) as local, \
                    patch.object(self.gw, "_stream_api", return_value=[]) as cloud:
                frames = list(self.gw.stream_chat(self.query))
                self.assertEqual(frames[0]["refs"], [])
                self.assertEqual(frames[-1]["type"], "done")
                self.assertTrue(frames[1].get("related"))
                reply = "".join(x["content"] for x in frames if x["type"] == "delta")
                self.assertIn("资料不足", reply)
                self.assertNotIn("橡木匣", reply)
                local.assert_not_called()
                cloud.assert_not_called()

    def test_retrieval_error_is_not_an_empty_library(self):
        with patch.object(self.gw, "resolve_provider", return_value=("api", [])), \
                patch.object(self.gw, "retrieve", side_effect=RuntimeError("private-test-path")), \
                patch.object(self.gw, "_stream_api", return_value=[]) as cloud:
            reply = self.gw.chat_once(self.query)
            self.assertIn("检索失败", str(reply["warnings"]))
            self.assertNotIn("private-test-path", str(reply))
            self.assertFalse(reply["answer"])
            cloud.assert_not_called()

    def test_low_score_or_near_tie(self):
        for scores in [(.84, .80), (.91, .91), (.91, .905)]:
            self.distances(*scores)
            self.assertIsNone(self.related())

    def test_disabled_stricter_and_nonlocal(self):
        for setting in [{"allow_semantic_only": "0"}, {"allow_semantic_only": "1", "semantic_floor": "0.95"}]:
            config.update({"SEARCH": setting}, persist=False)
            self.assertIsNone(self.related())
        config.update({"SEARCH": {"semantic_floor": "0.84"}}, persist=False)
        for self.model.source in ("api", "ollama", "local_hash"):
            self.assertIsNone(self.related())
        self.model.source = "local_onnx"
        self.model.resource.id = "different-model"
        self.assertIsNone(self.related())

    def test_no_relaxation_for_specific_codes_or_compilations(self):
        for q in ["QW-312 现在何处", "X67531 现在何处", "列出所有功能有哪些", "字"]:
            with self.subTest(q=q):
                self.assertIsNone(self.related(q))

    def test_document_must_have_only_one_chunk_in_library(self):
        self.first = self.add("long", "长文", ("湖水清澈，远方层峦叠嶂。\n\n" * 220))
        self.assertGreater(self.db.query_one("SELECT count(*) AS n FROM chunks WHERE doc_id=?",
                                             (self.first["doc_id"],))["n"], 1)
        self.distances()
        self.assertIsNone(self.related())

    def test_trash_even_if_knn_is_stale(self):
        did = self.first["doc_id"]
        self.assertIsNotNone(self.related())
        collections.trash_doc(did)
        self.assertIsNone(self.related())
        collections.restore_doc(did)
        self.assertIsNotNone(self.related())

    def test_chat_rechecks_trash_after_retrieval(self):
        r = self.gw.retrieve(self.query)
        self.assertIsNotNone(getattr(r, "related", None))
        collections.trash_doc(self.first["doc_id"])
        with patch.object(self.gw, "retrieve", return_value=r):
            self.assertNotIn("橡木匣", str(list(self.gw.stream_chat(self.query))))

    def test_no_generation_without_evidence(self):
        self.distances(.60, .59)
        with patch.object(self.gw, "resolve_provider", return_value=("api", [])), \
                patch.object(self.gw, "_stream_api", return_value=[]) as cloud:
            reply = self.gw.chat_once(self.query)
            cloud.assert_not_called()
            self.assertIn("资料不足", reply["answer"])
            self.assertFalse(reply["references"])
            self.assertFalse(reply.get("related"))

    def test_measurement_without_support_is_not_semantic_evidence(self):
        config.update({"SEARCH": {"semantic_min_corroboration": "1"}}, persist=False)
        self.first = self.add("event", "资料", "2021 年开始，海拔 320 米。")
        self.distances()
        for q in ["保质期是多少年？", "邮费需要多少元？", "等待几分钟？"]:
            with self.subTest(q=q):
                self.assertFalse(self.gw.retrieve(q).references)

    def test_measured_values_keep_semantic_evidence(self):
        config.update({"SEARCH": {"semantic_min_corroboration": "1"}}, persist=False)
        self.first = self.add("time", "资料", "期限为三年。金额 60 元。耗时为十五分钟。")
        self.distances()
        for q in ["保质期是多少年？", "邮费需要多少元？", "等待几分钟？"]:
            with self.subTest(q=q):
                self.assertEqual(self.gw.retrieve(q).references[0].doc_id, self.first["doc_id"])

    def test_same_code_prefers_the_matching_qualifier(self):
        other = self.add("other", "盘点", "冷库项目仪器 TP-26 归任玲，TP-26 状态良好。TP-26 归档。TP-26 待查。")
        target = self.add("target", "盘点", "车间项目仪器 TP-26 归赵群。")
        self.knn.return_value = []
        r = self.gw.retrieve("车间 TP-26 归谁？")
        self.assertEqual(r.references[0].doc_id, target["doc_id"])
        both = self.gw.retrieve("车间和冷库的 TP-26 归谁？")
        self.assertEqual({v.doc_id for v in both.references}, {target["doc_id"], other["doc_id"]})

    def test_deleted_project_cannot_be_replaced_by_another_using_the_same_code(self):
        self.knn.return_value = []
        self.add("other", "记录", "白鹭项目测点 RP-55 温度为八度。")
        correct = self.add("target", "记录", "云杉项目测点 RP-55 温度为十一度。")
        q = "云杉 RP-55 温度多少？"
        self.assertEqual([r.doc_id for r in self.gw.retrieve(q).references], [correct["doc_id"]])
        collections.trash_doc(correct["doc_id"])
        with patch.object(self.gw, "resolve_provider", return_value=("api", [])), \
                patch.object(self.gw, "_stream_api", return_value=[]) as cloud:
            for question in (q, "请问云杉项目的 RP-55 温度多少？"):
                reply = self.gw.chat_once(question)
                self.assertFalse(reply["references"])
                self.assertIn("资料不足", reply["answer"])
            cloud.assert_not_called()
        collections.restore_doc(correct["doc_id"])
        self.assertEqual(self.gw.retrieve(q).references[0].doc_id, correct["doc_id"])

    def test_generic_identifier_queries_do_not_require_a_project(self):
        self.knn.return_value = []
        target = self.add("target", "记录", "白鹭项目测点 RP-55 温度为八度。")
        for prefix in ["", "请问", "测点", "查询", "编号", "哪个项目", "查一下"]:
            with self.subTest(prefix=prefix):
                r = self.gw.retrieve(prefix + " RP-55 温度多少？")
                self.assertEqual(r.references[0].doc_id, target["doc_id"])

    def test_explicit_project_cannot_fall_back_to_other_project(self):
        self.add("other", "盘点", "夜莺项目仪器 TP-36 暂存一层。")
        self.knn.return_value = []
        r = self.gw.retrieve("夜鹰项目 TP-36 存放在哪？")
        self.assertFalse(r.references)
        self.assertFalse(r.parents)
        self.assertIn("资料不足", self.gw.chat_once("夜鹰项目 TP-36 存放在哪？")["answer"])

    def test_existing_semantic_policy_is_preserved(self):
        config.update({"SEARCH": {"semantic_min_corroboration": "1"}}, persist=False)
        r = self.gw.retrieve(self.query)
        self.assertEqual(r.references[0].match_mode, "semantic-only")
        self.assertFalse(getattr(r, "related", None))


if __name__ == "__main__":
    unittest.main(verbosity=2)
