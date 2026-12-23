import os
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from tempfile import TemporaryDirectory

from scripts import install_windows as iw, build_release as br


class SetupTests(TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory()))
        self.app = self.base/'旧版 应用'
        self.lib = self.base/'资料库'
        self.desk = self.base/'桌面'
        self.enterContext(patch.dict(os.environ, {
            'LOCALAPPDATA': str(self.base/'local'),
            'KAVIRA_STATE_DIR': str(self.base/'state')}))

    def test_missing_drive(self):
        self.enterContext(patch('sys.stdin.isatty', return_value=False))
        missing = Path('Z:/App')
        with patch.object(iw, '_state_app_target', return_value=missing), \
             patch.object(iw, '_volume_missing', return_value=True):
            self.assertEqual(iw._resolve_app_target(None, interactive=True), iw._default_app_target())

    def test_library_offline(self):
        iw._write_state(self.app, self.lib)
        with patch.object(iw, 'install') as install, patch('sys.stdin.isatty',return_value=False):
            self.assertNotEqual(iw.main(['install']),0)
            install.assert_not_called()
        self.assertFalse(self.lib.exists())

    def test_uninstall_locked(self):
        self.app.mkdir()
        (self.app/iw.LAUNCHER_NAME).touch()
        self.lib.mkdir()
        iw._write_state(self.app,self.lib)
        with patch.object(iw.shutil, 'rmtree', return_value=None):
            self.assertNotEqual(iw.uninstall(desktop_dir=self.desk, assume_yes=True),0)
        self.assertTrue(iw._state_file().exists())
        self.assertTrue(self.lib.exists())

    def test_cancel_on_eof(self):
        with patch('builtins.input', side_effect=EOFError):
            self.assertEqual(iw._prompt_menu(self.app,self.lib),0)

    def test_root(self):
        br._stage_installer(self.base)
        for f in ('安装 Kavira.bat','卸载 Kavira.bat','installer/install.bat','installer/uninstall.bat'):
            data=(self.base/f).read_bytes()
            self.assertNotIn(b'\r\r\n',data)
            self.assertIn(b'pause',data)
            self.assertIn(b'\r\n',data)

    def test_real_shortcut(self):
        if os.name!='nt':
            self.skipTest('Windows Shell')
        self.app.mkdir()
        target=self.app/iw.LAUNCHER_NAME
        target.touch()
        with patch.dict(os.environ,{'PATH':''}):
            self.assertTrue(iw.create_desktop_shortcut(self.app,self.desk))
        self.assertEqual(iw._link_target(self.desk/iw.SHORTCUT_NAME),target)

    def test_optional_launch(self):
        with patch.object(iw,'_dialog',return_value=7),patch.object(iw.os,'startfile',create=True) as start:
            iw._offer_launch(self.app,self.lib,False)
            start.assert_not_called()
        with patch.object(iw,'_dialog',return_value=6),patch.object(iw.os,'startfile',create=True) as start:
            iw._offer_launch(self.app,self.lib,False)
            start.assert_called_once_with(str(self.app/iw.LAUNCHER_NAME))


    def test_real_locked_directory(self):
        if os.name != "nt":
            self.skipTest("Windows")
        self.app.mkdir()
        self.lib.mkdir()
        target = self.app / iw.LAUNCHER_NAME
        target.touch()
        iw._write_state(self.app, self.lib)
        with target.open("rb"):
            self.assertNotEqual(iw.uninstall(desktop_dir=self.desk, assume_yes=True), 0)
        self.assertTrue(target.exists())
        self.assertTrue(iw._state_file().exists())
        self.assertEqual(iw.uninstall(desktop_dir=self.desk, assume_yes=True), 0)
        self.assertTrue(self.lib.is_dir())

    def test_old_link_replaced(self):
        if os.name != "nt":
            self.skipTest("Windows")
        for app in (self.app, self.base/"新版"):
            app.mkdir()
            (app / iw.LAUNCHER_NAME).touch()
            self.assertTrue(iw.create_desktop_shortcut(app, self.desk))
            self.assertEqual(iw._link_target(self.desk / iw.SHORTCUT_NAME), app / iw.LAUNCHER_NAME)
        self.assertEqual(len(list(self.desk.iterdir())), 1)

    def test_preserve_unrelated_shortcut(self):
        if os.name != "nt":
            self.skipTest("Windows")
        self.app.mkdir()
        (self.app / iw.LAUNCHER_NAME).touch()
        self.desk.mkdir()
        self.lib.mkdir()
        other = self.base / "other.bat"
        other.touch()
        link = self.desk / iw.SHORTCUT_NAME
        iw._save_link(link, other)
        iw._write_state(self.app, self.lib)
        self.assertEqual(iw.uninstall(desktop_dir=self.desk, assume_yes=True), 0)
        self.assertEqual(iw._link_target(link), other)

    def test_error_dialog_and_log(self):
        with patch.object(iw, "_interactive_setup", return_value=True), \
             patch.object(iw, "main", side_effect=OSError("目录不可用")), \
             patch.object(iw, "_dialog") as dialog, patch.object(iw.tempfile, "tempdir", str(self.base)):
            self.assertEqual(iw._entry(), 3)
            self.assertIn("目录不可用", dialog.call_args.args[0])
            self.assertIn("目录不可用", next(self.base.glob("Kavira-setup-*.log")).read_text("utf8"))
