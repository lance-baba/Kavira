"""Tests for the private offline pipeline. No real profiles or downloads."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from tests import test_env
test_env.activate_test_library()
from app.core import llm, bundled_ai as ba, config, search


def frames(*pieces):
    for piece in pieces:
        yield {"type": "delta", "content": piece}
    yield {"type": "ollama_done"}


def output(stream):
    return "".join(f["content"] for f in stream if f["type"] == "delta")


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        config.load(Path(self.temp.name)/'config.ini', force=True)

    def test_scope_expense_only_excludes_unrelated_policy(self):
        texts = ["外派出差费用可报销。", "日常通勤车费不予报销。", "夜间通勤车费可报销。"]
        parents = [dict(content=x) for x in texts]
        self.assertEqual(llm._scope_expense("上班的交通费能报销吗？", parents), parents[1:])
        self.assertEqual(llm._scope_expense("上班的交通费能报销吗？", parents[:1]), parents[:1])
        self.assertEqual(llm._scope_expense("比较出差和通勤的报销政策", parents), parents)
        other = dict(content="通勤另有例外，见附件。")
        self.assertIn(other, llm._scope_expense("上班的交通费能报销吗？", parents+[other]))

    def test_closed_lookup_asks_for_sentence(self):
        q = "WR-549 是什么物品？"
        r = search.SearchResult(query=q, route='like')
        r.parents = [dict(content="编号为 WR-549 的金属支架交给仓管。",title="登记",path="a.md")]
        self.assertIn("完整句子", llm.Gateway.build_prompt(q, r, []))

    def test_fragmented_citation_alone_retries_once(self):
        retry = Mock(return_value=frames("木柄锤", "[1]"))
        text = output(llm._local_answer(frames("[","1","]"), ["仓库有木柄锤。"], retry))
        self.assertEqual(text, "木柄锤[1]")
        retry.assert_called_once()

    def test_no_fake_answer_after_second_citation_only(self):
        retry = Mock(return_value=frames("[2]"))
        result = list(llm._local_answer(frames("[1]"), ["甲。","乙。"], retry))
        self.assertTrue(any(x.get("type")=="error" for x in result))
        self.assertFalse(output(result))
        retry.assert_called_once()

    def test_prefix_citation_with_text_not_retried(self):
        retry = Mock()
        self.assertEqual(output(llm._local_answer(frames("[","1] ","正文"), ["正文。"], retry)), "[1] 正文")
        retry.assert_not_called()

    def test_anchor_only_unique_full_sentence(self):
        quote = "仓库周末暂停营业"
        def ask(docs):
            return output(llm._local_answer(frames(quote+"。"), docs, Mock()))
        self.assertEqual(ask(["馆内照常开门。",quote+"。"]),quote+"。[2]")
        for docs in [[quote+"。", quote+"。"], ["并非"+quote+"。"], [quote+"，节日除外。"]]:
            self.assertEqual(ask(docs), quote+"。")

    def test_recurrence_does_not_leak_into_one_off(self):
        def ask(body):
            return output(llm._local_answer(frames("开幕时间为","每","周","日","早上。[1]"), [body], Mock()))
        self.assertEqual(ask("开幕定于周日早上。"),"开幕时间为周日早上。[1]")
        self.assertEqual(ask("每周日早上开幕。"),"开幕时间为每周日早上。[1]")

    def test_interrupted_stream_never_adds_citation(self):
        original = [dict(type='delta',content='服务点今天不开门'),dict(type='error',message='timeout')]
        self.assertEqual(list(llm._local_answer(iter(original),['服务点今天不开门。'],Mock())),original)

    def test_private_probe_retries_transient_response(self):
        b = ba.Builtin(Path(self.temp.name))
        b.port=100
        with patch.object(ba, "_local", side_effect=[ConnectionResetError(), {"message":{"content":"完成"}}]) as call:
            b._warm(100)
        self.assertEqual((call.call_count,b.phase),(2,'ready'))

    def test_warm_after_cancellation_cannot_change_new_run(self):
        b = ba.Builtin(Path(self.temp.name))
        b.port=100
        import threading
        previous=threading.Event()
        previous.set()
        with patch.object(ba,'_local') as call:
            b._warm(100, previous)
        call.assert_not_called()
        self.assertEqual(b.phase,'idle')

    def test_retry_metadata_until_ready_without_accepting_mismatch(self):
        b=ba.Builtin(Path(self.temp.name))
        tag=dict(name=ba.MODEL,digest="actual")
        runner=Mock()
        runner.poll.return_value=None
        with patch.object(ba,'_local',side_effect=[{'version':ba.VERSION}, ConnectionResetError(), {'version':ba.VERSION},{'models':[tag]}]):
            b._await_service(runner,100,'actual')
        with patch.object(ba,'_local',side_effect=[{'version':ba.VERSION},{'models':[tag]}]):
            with self.assertRaises(ValueError):
                b._await_service(runner,100,'other')

    def test_no_change_to_qualified_or_negative_recurrence(self):
        for parts in [("并不是", "每周", "六都开放。"), ("资料未写明","每","周六是否开门。")]:
            self.assertEqual(output(llm._local_answer(frames(*parts), ["周六开放。"], Mock())), "".join(parts))
        for source in ("每个周六都有活动。", "每星期六和周六都有登记。", "每两周一次，周六开放。"):
            self.assertEqual(output(llm._local_answer(frames("每周六开放。[1]"), [source], Mock())), "每周六开放。[1]")

    def test_bad_citations_do_not_disable_live_runner(self):
        g=llm.Gateway()
        g.builtin=ba.Builtin(Path(self.temp.name))
        g.builtin.port=23001
        g.builtin.phase="ready"
        q="海边活动在哪里集合？"
        r=search.SearchResult(query=q,route="like")
        r.parents=[dict(content="海边活动在钟塔下集合。", title="活动", path="a.md",doc_id="d",parent_id="p")]
        r.references=[search.Reference(1,"活动","a.md","海边活动在钟塔下集合。","p","d",1.)]
        with patch.object(g,"resolve_provider",return_value=("ollama",[])), \
             patch.object(ba,"want_builtin",return_value=True), \
             patch.object(g,"retrieve",return_value=r), \
             patch.object(g,"_stream_ollama",side_effect=[frames("[1]"),frames("[1]")]), \
             patch.object(g,"_stream_api",side_effect=AssertionError("cloud")):
            response=list(g.stream_chat(q))
        self.assertEqual(g.builtin.phase,"ready")
        self.assertTrue(any(v.get("kind")=="excerpt" for v in response))
        self.assertEqual(response[-1]["type"],"done")

    def test_exit_waits_for_process_signals_after_active_count_zero(self):
        api = Mock()
        import struct
        order=[]
        def query(job,kind,buffer,size,result):
            if kind==3:
                struct.pack_into("IIQQ",buffer,0,2,2,411,422)
            else:
                self.assertEqual(kind,1)
                struct.pack_into("I",buffer,40,0)
                order.append("empty")
            return 1
        api.QueryInformationJobObject.side_effect=query
        api.OpenProcess.side_effect=[991,992]
        def member(handle, job, ptr):
            ptr._obj.value=1
            return 1
        api.IsProcessInJob.side_effect=member
        api.WaitForSingleObject.side_effect=lambda h,ms:order.append(h.value) or 0
        ba._stop_job(api,117)
        self.assertEqual(order,["empty",991,992])
        api.TerminateJobObject.assert_called_once_with(117,0)
        self.assertEqual(api.CloseHandle.call_count,2)

    def test_exit_timeout_releases_handles_and_reports_failure(self):
        api=Mock()
        with patch.object(ba,"_job_members",return_value=[10,11]), \
             patch.object(ba,"_drain_job"):
            api.WaitForSingleObject.return_value=258
            with self.assertRaises(TimeoutError):
                ba._stop_job(api,117)
            self.assertEqual(api.CloseHandle.call_count,2)

    def test_only_private_runner_uses_reproducible_sampling(self):
        for local in (True, False):
            g=llm.Gateway()
            if local:
                g.builtin=ba.Builtin(Path(self.temp.name))
                g.builtin.port=23456
            with patch.object(ba,'want_builtin',return_value=True), \
                 patch.object(g,'build_prompt',return_value="问题"), \
                 patch.object(llm.net_util,'http_post_stream',return_value=[]) as post:
                list(g._stream_ollama('问题',[],None))
                options=post.call_args.args[1]['options']
                if local:
                    self.assertEqual(options["seed"],42)
                    self.assertEqual(options["top_k"],20)
                    self.assertEqual(options["top_p"],.95)
                else:
                    self.assertNotIn("seed",options)
                    self.assertNotIn("top_k",options)
