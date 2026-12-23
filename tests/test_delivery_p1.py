"""Run in its own process. Only temporary synthetic libraries are used."""
import os
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests import test_env

ROOT = test_env.activate_test_library()
test_env.assert_test_library_safe(ROOT)
from app.core import (atomic_io, chunker, collections, config, context, crawler,
                      datadir, db, index_bg, indexer, library, llm, net_util, paths, search, sync)
from scripts import install_windows as installer


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(dir=ROOT))
        self.app = self.home / '移动 盘' / 'App'
        self.app.mkdir(parents=True)
        self.src = self.home / '旧 库'
        self.dst = self.home / '新 库'
        self.enterContext(patch.object(paths, 'BASE_DIR', self.app))
        self.enterContext(patch.dict(os.environ, KAVIRA_LIBRARY=str(self.src)))
        self.addCleanup(paths.rebind, ROOT)
        paths.rebind(self.src)
        paths.ensure_dirs()
        config.load(self.home / 'config.ini')
        config.update({'AI': {'provider':'offline', 'ollama_autostart':'0', 'embedding_source':'none'}})
        datadir.invalidate_stats_cache()
        self.ctx = context.AppContext()
        self.enterContext(patch.object(context, '_ctx', self.ctx))
        self.addCleanup(self.ctx.shutdown)

    def test_portable_reassigned(self):
        old = installer._default_library_target(self.app)
        old.mkdir()
        (old / 'flag').write_text('old')
        installer._write_launcher(self.app, old)
        moved = self.home / '新盘'
        self.app.parent.rename(moved)
        old.mkdir(parents=True)
        (old / 'flag').write_text('wrong')
        os.environ.pop('KAVIRA_LIBRARY')
        for path in [paths._detect_data_dir(moved / 'App'), installer._read_marker_library(moved / 'App')]:
            self.assertEqual((path / 'flag').read_text(), 'old')

    def test_launcher_does_not_override(self):
        installer._write_launcher(self.app, self.src)
        cmd = (self.app / installer.LAUNCHER_NAME).read_text()
        self.assertNotIn('set /p KAVIRA_LIBRARY', cmd)
        self.assertEqual(paths._detect_data_dir(self.app), self.src)
        os.environ.pop('KAVIRA_LIBRARY')
        self.assertEqual(paths._detect_data_dir(self.app), self.src)

    def test_missing_marker_target_stops(self):
        marker = self.app / paths.LIBRARY_MARKER_NAME
        marker.write_text(str(self.dst))
        os.environ.pop('KAVIRA_LIBRARY')
        self.assertTrue(paths.startup_problem(self.app))
        self.assertFalse(self.dst.exists())

    def test_old_portable_collision_requires_choice(self):
        old = self.src / 'Kavira-Data'
        for f in [old, self.app.parent / 'Kavira-Data']:
            (f / 'notes').mkdir(parents=True)
            (f / 'notes/id.md').write_text(str(f), encoding='utf8')
        (self.app / paths.LIBRARY_MARKER_NAME).write_text(str(old), encoding='utf8')
        os.environ.pop('KAVIRA_LIBRARY')
        self.assertTrue(paths.startup_problem(self.app))
        os.environ['KAVIRA_LIBRARY'] = str(self.src)
        self.assertFalse(paths.startup_problem(self.app))

    def test_atomic_marker_error(self):
        marker = self.app / paths.LIBRARY_MARKER_NAME
        marker.write_text(str(self.src), encoding='utf8')
        with patch.object(atomic_io, 'atomic_write_text', side_effect=OSError('full')):
            with self.assertRaises(OSError):
                paths.write_library_marker(self.dst)
        self.assertEqual(paths.read_library_marker(), self.src)

    def test_migration_live_wal(self):
        self.ctx.boot(start_syncer=True, probe_ollama=False)
        crawler.save_manual_note('迁移', '迁移编号 AX-452', self.ctx.db)
        index_bg._QUEUE.join()
        self.assertTrue(paths.WAL_FILE.exists())
        self.assertTrue(datadir.precheck(str(self.dst))['ok'])
        r = datadir.migrate(str(self.dst))
        self.assertTrue(r['ok'], r)
        self.assertEqual(paths.DATA_DIR, self.dst)
        self.assertTrue(self.ctx.gateway.retrieve('AX-452').references)
        self.assertEqual(len(list((self.src/'notes').glob('*.md'))), 1)

    def test_checkpoint_failure_blocks_switch(self):
        self.ctx.boot(start_syncer=False, probe_ollama=False)
        real = self.ctx.shutdown
        def blocked():
            report = real()
            report['db']['checkpoint'] = False
            return report
        with patch.object(self.ctx, 'shutdown', blocked):
            r = datadir.migrate(str(self.dst))
        self.assertFalse(r['ok'])
        self.assertFalse(self.dst.exists())
        self.assertEqual(paths.DATA_DIR, self.src)
        self.assertIsNotNone(self.ctx.db)

    def test_equal_total_attachment_corruption(self):
        (paths.ORIGINALS_DIR/'first.pdf').write_bytes(b'abc')
        (paths.ORIGINALS_DIR/'second.pdf').write_bytes(b'xyz')
        shutil.copytree(self.src, self.dst)
        (self.dst/'originals/first.pdf').write_bytes(b'ab')
        (self.dst/'originals/second.pdf').write_bytes(b'xyzz')
        self.assertTrue(datadir._verify(self.src, self.dst))

    def test_unpacked_backup_opens_without_merging(self):
        item = crawler.import_document('内容.txt', '恢复凭证'.encode())
        library.Library(self.src).ensure(created_by='1.4.1')
        r = datadir.export_package(self.home/'zip')
        with zipfile.ZipFile(r['path']) as z:
            z.extractall(self.dst)
        crawler.save_manual_note('旧文件', '这里不能被合并')
        self.assertFalse(datadir.precheck(str(self.dst))['ok'])
        before = (self.dst/item.file_path).read_bytes()
        preview = datadir.inspect_existing(str(self.dst))
        self.assertTrue(preview['ok'], preview)
        self.assertEqual(preview['notes'], 1)
        self.ctx.boot(start_syncer=False, probe_ollama=False)
        result = datadir.open_existing(str(self.dst), preview['identity'])
        self.assertTrue(result['ok'], result)
        self.assertEqual(paths.DATA_DIR, self.dst)
        self.assertEqual((self.dst/item.file_path).read_bytes(), before)
        self.assertEqual(len(list(paths.NOTES_DIR.glob('*.md'))), 1)
        self.assertEqual(len(list((self.src/'notes').glob('*.md'))), 2)
        self.assertEqual(paths.read_library_marker(), self.dst)

    def test_reject_incompatible_or_swapped_library(self):
        self.dst.mkdir()
        self.assertFalse(datadir.inspect_existing(str(self.dst))['ok'])
        notes = self.dst/'notes'
        notes.mkdir()
        (notes/'a.md').write_text('v1')
        preview = datadir.inspect_existing(str(self.dst))
        self.assertTrue(preview['ok'])
        (notes/'a.md').write_text('longer')
        self.assertFalse(datadir.open_existing(str(self.dst), preview['identity'])['ok'])
        for text in ('{','{}','{"format":"kavira-library","data_version":999}', '{"format":"other"}'):
            (self.dst/'library.json').write_text(text)
            self.assertFalse(datadir.inspect_existing(str(self.dst))['ok'])
        self.assertEqual(paths.DATA_DIR, self.src)
        self.assertFalse((self.dst/'cache.db').exists())

    def test_failed_reopen_restores_source(self):
        shutil.copytree(self.src, self.dst)
        (self.dst/'notes/a.md').write_text('ok')
        self.ctx.boot(start_syncer=False, probe_ollama=False)
        boot = self.ctx.boot
        def selective(*a, **kw):
            if paths.DATA_DIR == self.dst:
                raise OSError('synthetic')
            return boot(*a, **kw)
        with patch.object(self.ctx, 'boot', selective):
            result = datadir.open_existing(str(self.dst),datadir.inspect_existing(str(self.dst))['identity'])
        self.assertFalse(result['ok'])
        self.assertTrue(result['rolled_back'])
        self.assertEqual(paths.DATA_DIR, self.src)
        self.assertEqual(Path(os.environ['KAVIRA_LIBRARY']), self.src)
        self.assertIsNotNone(self.ctx.db)
        self.assertFalse((self.app/paths.LIBRARY_MARKER_NAME).exists())

    def test_search_identifier_after_removal(self):
        self.ctx.boot(start_syncer=False, probe_ollama=False)
        d = self.ctx.db
        for i,code in enumerate(['TX-420','TX-0420','TX-024','TX-042']):
            p = paths.NOTES_DIR/f'{i}.md'
            p.write_text(f'设备编号 {code} 存放在第{i}层。', encoding='utf8')
            indexer.index_file(d,p)
        gw = self.ctx.gateway
        did = chunker.doc_id_for(paths.rel_to_data(p))
        q = 'tx-042 存放在哪层？'
        self.assertEqual([v.doc_id for v in gw.retrieve(q).references],[did])
        collections.trash_doc(did)
        self.assertFalse(gw.retrieve(q).references)
        with patch.object(gw, 'resolve_provider', return_value=('api', [])), \
                patch.object(net_util, 'http_post_stream',return_value=[]) as send:
            config.update({'AI':{'provider':'api','api_key':'synthetic'}}, persist=False)
            answer = gw.chat_once(q)
            send.assert_not_called()
            self.assertIn('编号', answer['answer'])
        collections.restore_doc(did)
        self.assertTrue(gw.retrieve(q).references)

    def test_tail_change(self):
        self.ctx.boot(start_syncer=False, probe_ollama=False)
        note = paths.NOTES_DIR / 'long.md'
        prefix = '共同开头。\n\n' * 350
        note.write_text(prefix + '数字 12345', encoding='utf8')
        indexer.index_file(self.ctx.db, note)
        for step, value in [(6, '98765'), (1, '53241'), (-1, '11357')]:
            stamp = note.stat().st_mtime + step
            note.write_text(prefix + '数字 ' + value, encoding='utf8')
            os.utime(note, (stamp, stamp))
            syncer = sync.NoteSyncer(self.ctx.db)
            syncer.seed_from_db()
            self.assertEqual(syncer.scan_once()['updated'], 1)
            self.assertIn(value, self.ctx.gateway.retrieve(value).references[0].snippet)
            self.assertEqual(syncer.scan_once()['unchanged'], 1)

    def test_web_update(self):
        url = 'https://example.invalid/a'
        note = crawler.save_markdown('页', 'first', url, {}, 'success', html_text='first')
        original = crawler.find_original(str(note))
        crawler.save_markdown('页', 'second', url, {}, 'success', html_text='second', target_path=note)
        self.assertEqual(original.read_bytes(), b'second')
        self.assertIn('second', note.read_text(encoding='utf8'))
        self.assertEqual(len(list(paths.ORIGINALS_DIR.glob('*.html'))), 1)

    def test_failed_preview_update_preserves_both(self):
        url = 'https://example.invalid/a'
        note = crawler.save_markdown('页', 'first', url, {}, 'success', html_text='first')
        original = crawler.find_original(str(note))
        before = note.read_bytes()
        write = atomic_io.atomic_write_bytes
        def fail(path, *args, **kwargs):
            if Path(path) == original:
                raise OSError('synthetic full')
            return write(path, *args, **kwargs)
        with patch.object(atomic_io, 'atomic_write_bytes', side_effect=fail):
            with self.assertRaises(OSError):
                crawler.save_markdown('页', 'second', url, {}, 'success', html_text='second', target_path=note)
        self.assertEqual(original.read_bytes(), b'first')
        self.assertEqual(note.read_bytes(), before)

    def test_local_search_does_not_send_input_to_cloud(self):
        from app.api.search import search as search_api
        self.ctx.boot(start_syncer=False, probe_ollama=False)
        note = paths.NOTES_DIR / 'a.md'
        note.write_text('测试内容 ABC3456789', encoding='utf8')
        indexer.index_file(self.ctx.db, note)
        sent = []
        model = SimpleNamespace(source='api', embed_query=lambda q: sent.append(q))
        result = []
        h = SimpleNamespace(ctx=SimpleNamespace(db=self.ctx.db, embedder=model), _send_json=result.append)
        with patch.object(search, 'hybrid_search', wraps=search.hybrid_search) as hybrid:
            search_api(h, {'q':['ABC3456789'], 'local_only':['1']})
            self.assertIsNone(hybrid.call_args.args[1])
            self.assertFalse(sent)
            self.assertTrue(result[0]['data']['references'])

    def test_nested_files_with_runtime_names_are_preserved(self):
        attachment = Path('originals/temp_chrome_profile/kavira.log')
        (self.src / attachment).parent.mkdir()
        (self.src / attachment).write_bytes(b'user attachment')
        datadir._copy_tree(self.src, self.dst)
        self.assertEqual((self.dst / attachment).read_bytes(), b'user attachment')
        (self.dst / attachment).write_bytes(b'fake attachment')
        self.assertTrue(datadir._verify(self.src, self.dst))

    def test_code_not_supported_by_filename_alone(self):
        self.ctx.boot(start_syncer=False, probe_ollama=False)
        p = paths.NOTES_DIR / 'TX-540.md'
        p.write_text('# 领用记录\n\n设备编号 TX-504 归王宁。', encoding='utf8')
        indexer.index_file(self.ctx.db, p)
        self.assertFalse(self.ctx.gateway.retrieve('TX-540 归谁？').references)

    def test_failed_markdown_update_restores_preview(self):
        url = 'https://example.invalid/a'
        p = crawler.save_markdown('页', 'first', url, {}, 'success', html_text='first')
        before = p.read_bytes()
        with patch.object(atomic_io, 'atomic_write_text', side_effect=OSError('full')):
            with self.assertRaises(OSError):
                crawler.save_markdown('页', 'second', url, {}, 'success', html_text='second', target_path=p)
        self.assertEqual(p.read_bytes(), before)
        self.assertEqual(crawler.find_original(str(p)).read_bytes(), b'first')

    def test_failed_web_update_rejects_other_source(self):
        p = crawler.save_markdown('页', 'first', 'https://example.invalid/a', {}, 'success', html_text='first')
        before = p.read_bytes()
        with self.assertRaises(OSError):
            crawler.save_markdown('页', 'second', 'https://example.invalid/b', {}, 'success',
                                  html_text='second', target_path=p)
        self.assertEqual(p.read_bytes(), before)
        self.assertEqual(crawler.find_original(str(p)).read_bytes(), b'first')

    def test_offset_beyond_500(self):
        self.ctx.boot(start_syncer=False, probe_ollama=False)
        c = self.ctx.db.conn()
        c.executemany('INSERT INTO documents(doc_id,rel_path,title,status,file_size,mtime,indexed_at) VALUES(?,?,?,?,?,?,?)',
                      [(str(i),f'notes/{i}.md',str(i),'success',1,1,1) for i in range(501)])
        c.commit()
        first = search.rank_documents(self.ctx.db, limit=500)
        last = search.rank_documents(self.ctx.db, limit=500, offset=500)
        self.assertEqual(len(last),1)
        self.assertEqual(len({r['doc_id'] for r in first+last}),501)


if __name__ == '__main__':
    unittest.main(verbosity=2)
