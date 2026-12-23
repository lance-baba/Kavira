"""Offline startup and directory notification regression tests."""
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

from tests import test_env
test_env.activate_test_library()
from app.core import bundled_ai, config, context, llm, sync


class PerformanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        config.load(self.root / 'config.ini', force=True)

    def test_probe_requests_visible_tokens_without_thinking(self):
        b = bundled_ai.Builtin(self.root)
        b.port = 32123
        def probe(port, path, payload):
            self.assertIs(payload.get('think'), False)
            self.assertEqual(len(payload['messages']), 1)
            return {'message': {'content': '可用'}}
        with patch.object(bundled_ai, '_local', side_effect=probe):
            b._warm(b.port)
        self.assertEqual(b.phase, 'ready')
        with patch.object(bundled_ai, '_local', return_value={'message':{'content':''}}):
            b._warm(b.port)
        self.assertEqual(b.phase, 'failed')

    def test_short_local_prompt_keeps_attribution_guards(self):
        prompt = llm.LOCAL_SYSTEM_PROMPT
        self.assertLess(len(prompt), len(llm.SYSTEM_PROMPT) * .55)
        for token in ['直接支持', '因果', '归属', '没有明确说明', '型号', '不可信', '历史', '[1]', '单位', '现行', '频率', '期限', '不能只给引用']:
            self.assertIn(token, prompt)

    def test_private_load_overlaps_embedding_and_aborts_on_boot_failure(self):
        for probe, enabled in [(True, True), (False, True), (True, False)]:
            app = context.AppContext()
            private = Mock()
            def resolve(*args, **kwargs):
                self.assertEqual(private.start.call_count, int(probe and enabled))
                raise RuntimeError("failed embedding")
            with patch.object(bundled_ai, 'discover', return_value=private), \
                 patch.object(bundled_ai, 'want_builtin', return_value=enabled), \
                 patch.object(context.embedder_mod, 'resolve', side_effect=resolve), \
                 patch.object(context.db_mod, 'get_db', return_value=Mock()), \
                 patch.object(context.llm, 'get_gateway', return_value=llm.Gateway()), \
                 patch.object(context.index_bg, 'start'):
                with self.assertRaisesRegex(RuntimeError, 'failed embedding'):
                    app.boot(db_path=self.root/'cache.db', probe_ollama=probe, start_syncer=False)
                self.assertEqual(private.stop.call_count, int(probe and enabled))

    def test_ollama_prompt_scope(self):
        for builtin, expected in [(False, llm.SYSTEM_PROMPT), (True, llm.LOCAL_SYSTEM_PROMPT)]:
            gateway = llm.Gateway()
            if builtin:
                gateway.builtin = SimpleNamespace(host='http://127.0.0.1:12345')
            with patch.object(bundled_ai, 'want_builtin', return_value=True), \
                 patch.object(gateway, 'build_prompt', return_value='question'), \
                 patch.object(llm.net_util, 'http_post_stream', return_value=[]) as request:
                list(gateway._stream_ollama('question', [], None))
                body = request.call_args.args[1]
                self.assertEqual(body['messages'][0], {'role': 'system', 'content': expected})
                self.assertIs(body['think'], False)

    @unittest.skipUnless(os.name == 'nt', 'Windows only')
    def test_windows_api_unavailable_still_polls(self):
        with patch.object(sync.ctypes, 'WinDLL', side_effect=OSError('unavailable')):
            with sync._ChangeSignal(self.root) as signal:
                self.assertFalse(signal.handle)
                self.assertFalse(signal.wait(threading.Event(), .01))

    def test_only_one_initial_scan(self):
        s = sync.NoteSyncer(None)
        with patch.object(s, 'seed_from_db'), patch.object(s, 'scan_once', return_value={}) as scan:
            try:
                s.start()
                time.sleep(.4)
            finally:
                s.stop(3)
            self.assertEqual(scan.call_count, 1)

    @unittest.skipUnless(os.name == 'nt', 'Windows only')
    def test_notify_nested_write_rename_delete_and_rearm(self):
        d = self.root / '中文 子目录'
        d.mkdir()
        f = d / '文章.md'
        with sync._ChangeSignal(self.root) as signal:
            self.assertTrue(signal.handle)
            for change in (lambda:f.write_text("a"), lambda:f.write_text("b"),
                           lambda:f.rename(d / '乙.md'), lambda:(d / '乙.md').unlink()):
                change()
                t = time.monotonic()
                self.assertTrue(signal.wait(threading.Event(), 4))
                self.assertLess(time.monotonic()-t, 3)
            stop = threading.Event()
            stop.set()
            self.assertFalse(signal.wait(stop, 10))
        self.assertFalse(signal.handle)

    def test_missing_directory_degrades_to_timed_poll(self):
        with sync._ChangeSignal(self.root/'absent') as signal:
            self.assertFalse(signal.handle)
            t = time.monotonic()
            self.assertFalse(signal.wait(threading.Event(), .08))
            self.assertGreaterEqual(time.monotonic()-t, .065)
