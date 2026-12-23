"""Synthetic single-note and cross-topic regressions. Run in an isolated process."""
import math
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests import test_env

ROOT = test_env.activate_test_library()
test_env.assert_test_library_safe(ROOT)
from app.core import config, context, indexer, llm, paths, search


class TopicTests(unittest.TestCase):
    def setUp(self):
        folder = Path(tempfile.mkdtemp(dir=ROOT))
        paths.rebind(folder / "library")
        self.addCleanup(paths.rebind, ROOT)
        paths.ensure_dirs()
        config.load(folder / "config.ini")
        config.update({"AI": {"provider": "offline", "ollama_autostart": "0", "embedding_source": "none"}})
        ctx = context.AppContext()
        ctx.boot(start_syncer=False, probe_ollama=False)
        self.addCleanup(ctx.shutdown)
        self.db = ctx.db
        self.model = SimpleNamespace(source="local_onnx",
                                     resource=SimpleNamespace(id="multilingual-e5-small-int8"))
        self.gw = llm.Gateway(self.db, self.model)
        self.knn = self.enterContext(patch.object(search, "_vec_search", return_value=[]))

    def note(self, name, text):
        p = paths.NOTES_DIR / (name + ".md")
        p.write_text("# 备忘\n\n" + text, encoding="utf-8")
        self.assertTrue(indexer.index_file(self.db, p)["ok"])
        return self.db.query_one(
            "SELECT chunk_id FROM chunks JOIN documents USING(doc_id) WHERE rel_path=?",
            ("notes/" + p.name,))["chunk_id"]

    def scores(self, *rows):
        self.knn.return_value = [(cid, math.sqrt(2 * (1 - score))) for cid, score in rows]

    def generated(self, q):
        with patch.object(self.gw, "resolve_provider", return_value=("api", [])), \
                patch.object(self.gw, "_stream_api", return_value=[]) as send:
            self.gw.chat_once(q, [])
            return send.called

    def test_temporal_boundary_is_not_a_subject(self):
        self.note("old", "星海讲座原定周二举行。")
        self.note("new", "星海讲座改到周四举行。")
        self.note("other", "借阅到期前请办理续借。")
        q = "星海讲座延期前后分别是星期几？"
        result = self.gw.retrieve(q)
        self.assertEqual({p["path"] for p in result.parents}, {"notes/old.md", "notes/new.md"})
        self.assertNotIn("续借", self.gw.build_prompt(q, result, []))
        # 新文多命中一个三字词时，也不能用它替掉旧文。
        q = "星海讲座改期前后分别是星期几？"
        self.assertEqual({p["path"] for p in self.gw.retrieve(q).parents}, {"notes/old.md", "notes/new.md"})
        self.assertTrue(self.gw.retrieve("到期前如何续借？").references)

    def test_durations_are_not_the_subject(self):
        self.note("other", "浇花间隔两天。")
        self.assertFalse(self.generated("签收包裹超过两天会怎么样？"))
        self.assertTrue(self.gw.retrieve("两天").references)
        self.assertTrue(self.gw.retrieve("浇花间隔两天吗？").references)

    def test_auxiliary_verb_across_word_boundary(self):
        self.note("other", "音乐会开场请保持安静。")
        self.assertFalse(self.generated("植物园哪天不会开放？"))
        self.assertTrue(self.gw.retrieve("音乐会开场").references)

    def test_one_character_is_not_a_topic_in_a_long_question(self):
        self.note("other", "值班地点在图书馆旁边。")
        self.assertFalse(self.generated("绘完等几天能拿到高清的图？"))
        self.assertTrue(self.gw.retrieve("图").references)

    def test_stray_duration_does_not_hide_a_better_browsing_hint(self):
        wrong = self.note("other", "浇花间隔两天。")
        right = self.note("best", "快递逾期会退回发件人。")
        self.scores((right, .87), (wrong, .83))
        result = self.gw.retrieve("签收包裹超过两天会怎么样？")
        self.assertFalse(result.references)
        self.assertIsNotNone(result.related)
        self.assertEqual(result.related.path, "notes/best.md")
        self.assertFalse(self.generated("签收包裹超过两天会怎么样？"))

    def test_skipped_character_and_strong_local_support(self):
        right = self.note("right", "雪后滑行请走北坡。")
        other = self.note("other", "会员每天免费入馆。")
        self.scores((right, .92), (other, .84))
        q = "雪滑时去哪边比较好？"
        r = self.gw.retrieve(q)
        self.assertEqual([ref.path for ref in r.references], ["notes/right.md"])
        self.assertIsNone(r.related)
        self.assertEqual(r.references[0].match_mode, "semantic-only")
        self.assertIn("北坡", self.gw.build_prompt(q, r, []))
        self.assertTrue(self.generated(q))

    def test_duration_with_distributed_anchors(self):
        right = self.note("right", "报名以后五个自然日内提交签字表。")
        other = self.note("other", "退款期限为七个工作日。")
        self.scores((right, .90), (other, .892))
        q = "报完多久得把表交上去？"
        self.assertEqual([a.path for a in self.gw.retrieve(q).references], ["notes/right.md"])
        self.scores((right, .90), (other, .90))
        self.assertFalse(self.gw.retrieve(q).references)

    def test_ambiguous_or_weak_support_never_qualifies(self):
        right = self.note("right", "雪后滑行请走北坡。")
        other = self.note("other", "雪地滑道在南门。")
        q = "雪滑时去哪边比较好？"
        for high, low in [(.91, .905), (.91, .90), (.86, .81)]:
            self.scores((right, high), (other, low))
            self.assertFalse(self.gw.retrieve(q).references)
        self.scores((right, .95), (other, .81))
        for question in ("雪滑场的电话是多少？", "雪滑为什么事故频发？", "雪滑限重多少公斤？",
                         "雪滑去哪里等三天？", "雪滑地点代号 XK-76 是哪里？"):
            with self.subTest(question=question):
                self.assertFalse(self.generated(question))

    def test_user_settings_and_nonlocal_models_are_respected(self):
        right = self.note("right", "雪后滑行请走北坡。")
        other = self.note("other", "会员每天免费入馆。")
        self.scores((right, .92), (other, .84))
        q = "雪滑时去哪边比较好？"
        for k, v in (("semantic_floor", "0.96"), ("semantic_min_corroboration", "3"),
                     ("allow_semantic_only", "0")):
            old = config.get("SEARCH", k)
            config.update({"SEARCH": {k: v}}, persist=False)
            self.assertFalse(self.gw.retrieve(q).references)
            config.update({"SEARCH": {k: old}}, persist=False)
        self.model.source = "api"
        self.assertFalse(self.gw.retrieve(q).references)

    def test_missing_person_or_floor_never_triggers_generation(self):
        self.note("a", "医务室可预约体检，值班人员每天轮换。")
        for q in ("医务室的主任姓什么？", "医务室主任叫什么名字？", "医务室在哪一层楼？"):
            with self.subTest(question=q):
                self.assertFalse(self.generated(q))

    def test_generic_numbers_and_placeholders_are_not_values(self):
        for q, note in [("诊所的医生姓什么？", "医生姓名未知。"),
                        ("诊所的医生姓什么？", "医生姓氏保密。"),
                        ("诊所在哪层楼？", "诊所支持 USB3 读卡。"),
                        ("诊所在哪层楼？", "诊所使用双层式设计图。")]:
            with self.subTest(note=note):
                self.assertTrue(llm._missing_fact(q, [note]))

    def test_wrong_unit_or_unsupported_attribute_cannot_become_a_short_source(self):
        right = self.note("right", "雪后滑行需要交五十元。")
        other = self.note("other", "会员每天免费入馆。")
        self.scores((right, .92), (other, .84))
        self.assertFalse(self.gw.retrieve("雪滑一般要多久？").references)
        self.assertFalse(self.gw.retrieve("雪滑建议使用什么牌子？").related)
        self.assertFalse(self.gw.retrieve("雪滑优惠券怎么使用？").references)

    def test_overview_preserved_for_noun_ending_in_hui(self):
        self.assertTrue(search.is_section_overview("音乐会怎么样？"))
        self.assertFalse(search.is_section_overview("推迟两天会怎么样？"))

    def test_label_is_not_a_basement(self):
        self.note("a", "B27 车站寄存柜，二十四小时开放。")
        self.assertFalse(self.generated("车站寄存柜在哪层楼？"))
        self.assertFalse(llm._missing_fact("在哪层楼？", ["在B2层。"]))

    def test_unpriced_record_does_not_support_unit_price(self):
        self.note("a", "文具采购清单含打印纸。")
        self.assertFalse(self.generated("文具采购的单价是多少？"))

    def test_name_must_come_from_the_relevant_record(self):
        self.note("a", "工厂接待，司机每天轮换。")
        self.note("b", "海港司机姓傅。")
        self.assertFalse(self.generated("工厂司机姓什么？"))
        self.assertTrue(self.generated("海港司机姓什么？"))

    def test_opposite_directions_cannot_substitute_for_each_other(self):
        self.note("a", "港东仪器 VF-057 温度为三度。")
        self.note("b", "港西仪器 VF-057 温度为五度。")
        self.assertFalse(self.generated("港南 VF-057 温度多少？"))
        self.assertEqual([r.path for r in self.gw.retrieve("港西 VF-057 温度多少？").references],
                         ["notes/b.md"])
        self.assertEqual(len(self.gw.retrieve("港东和港西 VF-057 温度多少？").references), 2)
        self.assertEqual(len(self.gw.retrieve("VF-057 温度多少？").references), 2)

    def test_explicit_person_and_floor_remain_available(self):
        self.note("a", "医务室主任是程曦。医务室位于二楼。")
        for q in ("医务室主任姓什么？", "医务室主任叫什么名字？", "医务室在哪一层楼？"):
            with self.subTest(question=q):
                self.assertTrue(self.generated(q))


if __name__ == "__main__":
    unittest.main(verbosity=2)
