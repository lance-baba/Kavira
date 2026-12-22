"""P0 delivery regressions. Run in a fresh process with python -m tests.test_delivery_p0."""
import os
import sqlite3
import tempfile
import threading
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
import shutil
from unittest.mock import patch

from tests import test_env

ROOT = test_env.activate_test_library()
test_env.assert_test_library_safe(ROOT)
from app.api import config as config_api
from app.core import (analyzer, atomic_io, chunker, collections, config, crawler,
                      datadir, db, embedder, index_bg, indexer, llm, net_util, paths, search)


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(dir=ROOT))
        paths.bind_index_db(None)
        paths.rebind(self.folder / '中文 库')
        paths.ensure_dirs()
        config.load(self.folder / 'config.ini')
        self.gateway = llm.Gateway()
        self.addCleanup(paths.rebind, ROOT)

    def test_manual_unique_concurrent(self):
        with patch.object(crawler, 'datetime') as clock:
            clock.now.return_value = datetime(2026, 1, 1)
            with ThreadPoolExecutor(8) as pool:
                results = list(pool.map(lambda i: crawler.save_manual_note('同名', f'编号{i:03}'), range(24)))
        self.assertEqual(len({r.file_path for r in results}), 24)
        for i, r in enumerate(results):
            self.assertIn(f'编号{i:03}', Path(r.abs_path).read_text(encoding='utf-8'))

    def test_import_collision(self):
        with patch.object(crawler, 'datetime') as clock:
            clock.now.return_value = datetime(2026, 1, 1)
            rs = [crawler.import_document('同名.txt', str(i).encode()) for i in range(4)]
        self.assertTrue(all(r.ok for r in rs))
        self.assertEqual(len({r.file_path for r in rs}), 4)

    def test_backup_cannot_skip_file(self):
        (paths.NOTES_DIR / 'must.md').write_text('must')
        dest = self.folder / 'out'
        with patch.object(zipfile.ZipFile, 'write', side_effect=PermissionError('denied')):
            r = datadir.export_package(dest)
        self.assertFalse(r['ok'])
        self.assertFalse(list(dest.glob('*.zip')))

    def test_separate_backup_paths(self):
        r1 = datadir.export_package(self.folder / 'out')
        r2 = datadir.export_package(self.folder / 'out')
        self.assertNotEqual(r1['path'], r2['path'])
        for r in (r1, r2):
            with zipfile.ZipFile(r['path']) as zf:
                self.assertIsNone(zf.testzip())

    def test_fallback_isolated_even_when_path_reused(self):
        def check(p):
            return {'ok': p.parent.name == 'pc', 'reason': 'synthetic', 'moved': []}
        with patch.object(db, 'ensure_db_writable', check), patch.object(
                db, 'default_index_fallback', return_value=self.folder / 'pc'):
            first = db.resolve_index_db()['db_path']
            paths.bind_index_db(first)
            paths.rebind(self.folder / 'other')
            self.assertNotEqual(paths.CACHE_DB, first)
            second = db.resolve_index_db()['db_path']
            self.assertNotEqual(first, second)
            self.assertNotEqual(second, self.folder / 'pc/cache.db')

    def test_same_metadata_stat_different_library(self):
        collections.create_collection('库甲')
        first = collections.store_path()
        paths.rebind(self.folder / 'other')
        paths.ensure_dirs()
        second = collections.store_path()
        second.write_bytes(first.read_bytes().replace('库甲'.encode(), '库乙'.encode()))
        os.utime(second, ns=(first.stat().st_atime_ns, first.stat().st_mtime_ns))
        collections.create_collection('新类')
        self.assertIn('库乙', second.read_text(encoding='utf-8'))

    def test_same_path_rebound_to_other_library(self):
        collections.create_collection('库甲')
        f = collections.store_path()
        before = f.stat()
        f.write_bytes(f.read_bytes().replace('库甲'.encode(), '库乙'.encode()))
        os.utime(f, ns=(before.st_atime_ns, before.st_mtime_ns))
        paths.rebind(paths.DATA_DIR)
        self.assertEqual(collections.list_all()['collections'][0]['name'], '库乙')

    def test_trash_before_topk_and_prompt(self):
        d = db.Database(paths.CACHE_DB)
        d.init_schema()
        self.addCleanup(d.checkpoint_and_close)
        config.update({'AI': {'provider':'offline'}}, persist=False)
        gw = llm.Gateway(d)
        ids = []
        for n in range(9):
            path = paths.NOTES_DIR / f'{n}.md'
            path.write_text(f'测试资产编号 唯一证据{n}', encoding='utf-8')
            indexer.index_file(d, path)
            ids.append(chunker.doc_id_for(paths.rel_to_data(path)))
        old = gw.retrieve('测试资产编号')
        for did in ids[:-1]:
            collections.trash_doc(did)
        r = search.hybrid_search(d, None, '测试资产编号', candidates=1, top_k_parents=1)
        self.assertEqual([ref.doc_id for ref in r.references], ids[-1:])
        self.assertNotIn('唯一证据0', gw.build_prompt('测试资产编号', old, []))
        self.assertNotIn('唯一证据0', gw.chat_once('测试资产编号', [])['answer'])
        collections.restore_doc(ids[0])
        self.assertIn(ids[0], [ref.doc_id for ref in gw.retrieve('测试资产编号').references])

    def test_no_cloud_summary(self):
        config.update({'AI': {'provider': 'auto', 'api_key': 'dummy'}}, persist=False)
        with patch.object(self.gateway, 'ollama_status', return_value=False), \
                patch.object(net_util, 'http_post_json', return_value=(200, {})) as post:
            self.assertEqual(analyzer.summarize('正文', '标题', self.gateway), '')
            post.assert_not_called()

    def test_no_implicit_cloud_vectors(self):
        config.update({'AI': {'provider': 'auto', 'api_key': 'dummy'}}, persist=False)
        with patch.object(embedder, 'load_embedding_resource', return_value=(None, 'test', 'missing')), \
                patch.object(net_util, 'http_post_json', return_value=(200, {})) as post:
            res = embedder.resolve(config.get, ollama_healthy=lambda: False)
            self.assertEqual(res.source, 'none')
            post.assert_not_called()

    def test_vector_revocation(self):
        config.update({'AI': {'provider': 'auto', 'embedding_source': 'api', 'api_key': 'dummy'}}, persist=False)
        with patch.object(net_util, 'http_post_json', return_value=(200, {'data':[{'embedding':[1, 0]}]})) as post:
            e = embedder.resolve(config.get).embedder
            self.assertEqual(e.embed_query('许可'), [1, 0])
            post.reset_mock()
            config.update({'AI': {'embedding_source': 'local_onnx'}}, persist=False)
            with self.assertRaises(RuntimeError):
                e.embed_query('取消')
            post.assert_not_called()

    def test_pure_offline_beats_api_embedding(self):
        config.update({'AI': {'provider':'offline', 'embedding_source':'api', 'api_key':'dummy'}}, persist=False)
        with patch.object(net_util, 'http_post_json', return_value=(200, {})) as post:
            self.assertEqual(embedder.resolve(config.get).source, 'none')
            post.assert_not_called()

    def test_no_key_in_config_response(self):
        results = []
        h = SimpleNamespace(_read_json=lambda: {'AI': {'api_key':'dummy-synthetic-secret'}},
                            _send_json=lambda data, *args: results.append(data))
        config_api.handle_post(h, '/api/config')
        self.assertNotIn('dummy-synthetic-secret', str(results))

    def test_config_failure_visible_and_cloud_blocked(self):
        config.update({'AI': {'provider':'auto', 'api_key':'dummy'}})
        results = []
        h = SimpleNamespace(_read_json=lambda: {'AI': {'provider':'offline'}},
                            _send_json=lambda data, *args: results.append(data))
        with patch.object(atomic_io, 'atomic_write_text', side_effect=OSError('full')):
            config_api.handle_post(h, '/api/config')
        self.assertNotEqual(results[0]['code'], 200)
        with patch.object(self.gateway, 'ollama_status', return_value=False):
            self.assertNotEqual(self.gateway.resolve_provider()[0], 'api')
        config.reload()
        self.assertEqual(config.get_str('AI','provider'), 'auto')

    def test_checkpoint_busy_is_not_success(self):
        d = db.Database(paths.CACHE_DB)
        d.init_schema()
        c = sqlite3.connect(str(paths.CACHE_DB))
        try:
            c.execute('BEGIN')
            c.execute('SELECT * FROM documents').fetchall()
            d.set_meta('probe','1')
            d.conn().execute('PRAGMA busy_timeout=10')
            result = d.checkpoint_and_close()
            self.assertFalse(result['checkpoint'])
            self.assertTrue(paths.WAL_FILE.exists())
        finally:
            c.close()

    def test_shutdown_waits_for_active_index_write(self):
        started, release, done = threading.Event(), threading.Event(), threading.Event()
        def busy(*args):
            started.set()
            release.wait(3)
        with patch.object(index_bg, '_run_one', busy):
            index_bg.submit(object(), paths.NOTES_DIR / 'synthetic.md')
            self.assertTrue(started.wait(1))
            worker = threading.Thread(target=lambda: (index_bg.stop(), done.set()))
            worker.start()
            try:
                self.assertFalse(done.wait(.1))
            finally:
                release.set()
                worker.join(3)
            self.assertTrue(done.is_set())

    def test_backup_changes_during_export(self):
        note = paths.NOTES_DIR / 'moving.md'
        note.write_text('one')
        original = zipfile.ZipFile.write
        def change(z, filename, *args, **kwargs):
            original(z, filename, *args, **kwargs)
            if Path(filename) == note:
                note.write_text('two versions')
        with patch.object(zipfile.ZipFile, 'write', change):
            self.assertFalse(datadir.export_package(self.folder / 'out')['ok'])

    def test_backup_missing_config_denied(self):
        conf = self.folder / 'config.ini'
        conf.write_text('[AI]\nprovider = offline\n')
        original = Path.read_text
        def read(p, *a, **kw):
            if p == conf:
                raise PermissionError("synthetic")
            return original(p, *a, **kw)
        with patch.object(paths, "CONFIG_FILE", conf), patch.object(Path, "read_text", read):
            self.assertFalse(datadir.export_package(self.folder / 'out')['ok'])

    def test_installer_contains_safe_stop(self):
        from scripts import build_release, install_windows
        source = self.folder / 'build'
        (source / 'app').mkdir(parents=True)
        root = Path(__file__).resolve().parents[1]
        shutil.copy2(root / 'stop-windows.bat', source)
        with patch.object(build_release, 'REPO', source):
            build_release._stage_payload(self.folder / 'media')
        payload = self.folder / 'media/payload'
        (payload / 'python-runtime').mkdir()
        stage = self.folder / 'stage'
        install_windows._copy_to_staging(payload, stage)
        script = stage / 'stop-windows.bat'
        self.assertTrue(script.is_file())
        cmd = script.read_text(encoding='ascii').lower()
        self.assertIn('/api/system/shutdown', cmd)
        self.assertNotIn('taskkill', cmd)

    def test_unreadable_trash_stops_retrieval(self):
        collections.store_path().parent.mkdir(exist_ok=True)
        collections.store_path().write_text('{"trash":"bad"}')
        with self.assertRaises(collections.StoreCorruptedError):
            collections.load_store()

    def test_trash_vector_top_one(self):
        d = db.Database(paths.CACHE_DB, embedding_dim=2)
        d.init_schema()
        self.addCleanup(d.checkpoint_and_close)
        if not d.vec_table_ready:
            self.skipTest('requires sqlite-vec')
        for n in range(3):
            path = paths.NOTES_DIR / f'{n}.md'
            path.write_text(f'资产{n}', encoding='utf-8')
            indexer.index_file(d, path)
            did = chunker.doc_id_for(paths.rel_to_data(path))
            cid = d.query_one('SELECT chunk_id FROM chunks WHERE doc_id = ?', (did,))['chunk_id']
            d.conn().execute('INSERT INTO chunks_vec(chunk_id,embedding) VALUES(?,?)',
                             (cid, search._serialize_vector([float(n), 0.])))
            if n < 2:
                collections.trash_doc(did)
        d.conn().commit()
        model = SimpleNamespace(embed_query=lambda _: [0., 0.])
        self.assertEqual(search._vec_search(d, model, '资产', 1), [(cid, 2.)])

    def test_exit_rejects_busy_checkpoint(self):
        from app.api import system
        reply = []
        h = SimpleNamespace(_read_json=lambda: {}, _send_json=lambda data,*a:reply.append(data),
                            server=SimpleNamespace(drain=lambda **kw: True, request_shutdown=lambda: None),
                            ctx=SimpleNamespace(shutdown=lambda: {'db':{'checkpoint':False}}))
        system.handle_post(h, '/api/system/shutdown')
        self.assertNotEqual(reply[0]['code'], 200)

    def test_client_context_is_per_server(self):
        from app.server import Handler
        h = object.__new__(Handler)
        h.server = SimpleNamespace(ctx='a')
        self.assertEqual(getattr(h,'ctx',None), 'a')

    def test_local_summary_success(self):
        config.update({'AI': {'provider': 'auto', 'ollama_host':'http://127.0.0.1:11434',
                              'ollama_chat_model':'synthetic'}}, persist=False)
        with patch.object(self.gateway, 'resolve_provider', return_value=('ollama', [])), \
                patch.object(net_util, 'http_post_json', return_value=(200, {'message':{'content':'本机结果'}})) as post:
            self.assertEqual(analyzer.summarize('正文', '标题', self.gateway), '本机结果')
            self.assertEqual(post.call_args.args[0], 'http://127.0.0.1:11434/api/chat')

    def test_save_retry_restores_explicit_cloud(self):
        config.update({'AI':{'provider':'api','api_key':'dummy'}})
        with patch.object(atomic_io, 'atomic_write_text', side_effect=OSError('full')):
            with self.assertRaises(OSError):
                config.update({'AI':{'provider':'offline'}})
        self.assertFalse(self.gateway.api_key)
        config.update({'AI':{'provider':'api'}})
        self.assertTrue(self.gateway.api_key)


if __name__ == '__main__':
    unittest.main(verbosity=2)
