from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
import tempfile
from scripts import install_windows as iw
from scripts import build_release as br


class WindowTests(TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(iw.os.environ, {'KAVIRA_STATE_DIR': str(self.base/'state')}))

    def test_existing_folder(self):
        (self.base/'保留.txt').touch()
        self.assertEqual(iw._browse_target(self.base), self.base/'Kavira'/'App')
        self.assertTrue((self.base/'保留.txt').exists())

    def test_empty_folder(self):
        self.assertEqual(iw._browse_target(self.base), self.base)

    def test_upgrade_folder(self):
        (self.base/iw.LAUNCHER_NAME).touch()
        self.assertEqual(iw._browse_target(self.base), self.base)

    def test_medium(self):
        br._stage_installer(self.base)
        ui = iw._windows_ui()
        self.assertTrue(ui._template('安装 Kavira', 184, []))
        self.assertTrue((self.base/'installer/setup_window.py').is_file())
        self.assertIn('KAVIRA_SETUP_UI', (self.base/'安装 Kavira.bat').read_text('ascii'))

    def test_cancel_install(self):
        with patch.object(iw, '_interactive_setup',return_value=True), \
             patch.object(iw, '_choose_app',return_value=None), \
             patch.object(iw, 'install') as install:
            with self.assertRaises(SystemExit) as ex:
                iw.main(['install'])
            self.assertEqual(ex.exception.code,0)
            install.assert_not_called()
