import inspect
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import patch

from scripts import install_windows as iw, setup_window as ui


class LocalPickerTests(TestCase):
    def test_no_shell_namespace(self):
        source = inspect.getsource(ui)
        self.assertNotIn("SHBrowseForFolderW", source, "Shell namespace loads third party extensions")
        self.assertNotIn("shell32", source.lower())

    def test_dedicated_folder_for_drive_level_apps(self):
        with patch.object(iw, '_looks_like_kavira_app', return_value=False), \
             patch.object(Path, 'iterdir', return_value=iter(())):
            apps = Path(Path.cwd().anchor) / 'Apps'
            self.assertEqual(iw._browse_target(apps), apps / 'Kavira' / 'App')

    def test_folder_listing(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            (base/'中文 路径').mkdir()
            (base/'abc').mkdir()
            (base/'abc'/'subdir').mkdir()
            (base/'ignore.txt').touch()
            self.assertEqual(ui._folders(base), [base/'abc', base/'中文 路径'])

    def test_no_directory_io_in_start_callback(self):
        self.assertNotIn("error = validate(selected)", inspect.getsource(ui.choose))

    def test_cancel_slow_listing(self):
        import threading
        wait = threading.Event()
        task = ui._Task()
        try:
            task.begin(lambda: wait.wait(3))
            self.assertIsNone(task.poll())
            task.deadline = 0
            self.assertIsInstance(task.poll()[1], TimeoutError)
        finally:
            wait.set()
