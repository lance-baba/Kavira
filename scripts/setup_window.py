"""Native setup windows. No Tk, browser, PowerShell, network or third-party packages."""
import ctypes as c
from ctypes import wintypes as w
from pathlib import Path
import struct
import os
import queue
import threading
import time

# Standard dialog units scale with the system font. Control IDs 1/2 are OK/Cancel.
BUTTON, EDIT, LABEL = 0x80, 0x81, 0x82
TAB, DEFAULT = 0x10000, 1
READONLY = 0x800 | 0x80 | 0x800000 | TAB


def _wide(s):
    return (s + '\0').encode('utf-16le')


def _template(title, height, controls):
    # DLGTEMPLATE, followed by DWORD-aligned DLGITEMTEMPLATE records.
    data = struct.pack('<IIHhhhhHH', 0x80C808C0, 0, len(controls), 0, 0, 326, height, 0, 0)
    data += _wide(title) + struct.pack('<H', 10) + _wide('Microsoft YaHei UI')
    for kind, uid, text, x, y, width, h, style in controls:
        data += bytes(-len(data) % 4)
        data += struct.pack('<IIhhhhHHH', 0x50000000 | style, 0, x, y, width, h, uid, 0xffff, kind)
        data += _wide(text) + b'\0\0'
    return data


def _run(title, height, items, handler, *, parent=None, init=None, tick=None):
    user = c.WinDLL('user32', use_last_error=True)
    user.DialogBoxIndirectParamW.restype = c.c_ssize_t
    callback = c.WINFUNCTYPE(c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
    errors = []

    @callback
    def proc(hwnd, msg, wp, lp):
        owner = w.HWND(hwnd)
        try:
            if msg == 0x110:  # WM_INITDIALOG
                if init:
                    init(user, owner)
                if tick and not user.SetTimer(owner, 1, 75, None):
                    raise c.WinError(c.get_last_error())
                user.SetForegroundWindow(owner)
                return 1
            if tick and msg == 0x113 and wp == 1:  # WM_TIMER
                if tick(user, owner):
                    user.EndDialog(owner, 1)
                return 1
            if msg not in (0x111, 0x10):  # WM_COMMAND / WM_CLOSE
                return 0
            uid = 2 if msg == 0x10 else wp & 0xffff
            if uid == 2:
                user.EndDialog(owner, 2)
                return 1
            if uid == 12 and wp >> 16 == 2:  # LBN_DBLCLK
                uid = 3
            elif wp >> 16 or uid not in (1, 3, 4):
                return 0
            if handler(user, owner, uid):
                user.EndDialog(owner, uid)
            return 1
        except Exception as exc:
            errors.append(exc)
            user.EndDialog(owner, 2)
            return 1

    buf = c.create_string_buffer(_template(title, height, items))
    result = user.DialogBoxIndirectParamW(None, buf, parent, proc, 0)
    if errors:
        raise errors[0]
    if result < 0:
        raise c.WinError(c.get_last_error())
    return result


class _Task:
    """One outstanding request per dialog. Only the GUI thread touches controls."""
    def __init__(self):
        self.pending = None

    def begin(self, fn):
        results = queue.SimpleQueue()
        self.pending = results
        self.deadline = time.monotonic() + 12

        def work():
            try:
                results.put((fn(), None))
            except Exception as exc:
                results.put((None, exc))

        threading.Thread(target=work, daemon=True).start()

    def poll(self):
        if self.pending is None:
            return None
        try:
            result = self.pending.get_nowait()
        except queue.Empty:
            if time.monotonic() < self.deadline:
                return None
            result = None, TimeoutError("目录响应超时。请换一个位置，或使用推荐位置。")
        self.pending = None
        return result


def _folders(path):
    if path is None:
        kernel = c.WinDLL('kernel32', use_last_error=True)
        mask = kernel.GetLogicalDrives()
        roots = [Path(chr(65+i) + ':\\') for i in range(26) if mask & (1 << i)]
        return [p for p in roots if kernel.GetDriveTypeW(str(p)) in (2, 3, 6)]
    with os.scandir(path) as entries:
        return sorted((Path(e.path) for e in entries if e.is_dir(follow_symlinks=False)
                       and not (getattr(e.stat(follow_symlinks=False), "st_file_attributes", 0) & 0x406)),
                      key=lambda p: p.name.casefold())


def _enabled(user, owner, ids, enabled):
    user.GetDlgItem.restype = w.HWND
    for uid in ids:
        user.EnableWindow(w.HWND(user.GetDlgItem(owner, uid)), int(enabled))


def _browse(owner):
    # Plain Win32 controls. Do not load the Explorer namespace or icon handlers.
    items = [
        (LABEL, 20, '双击磁盘或文件夹进入，也可以单击选中后点“选择此位置”。', 12, 9, 306, 16, 0),
        (EDIT, 10, '本机磁盘', 12, 28, 233, 17, READONLY),
        (BUTTON, 4, '上一级', 250, 27, 64, 19, TAB),
        (0x83, 12, '', 12, 53, 302, 120, TAB | 0x800000 | 0x200000 | 0x101),
        (LABEL, 21, '', 12, 178, 302, 26, 0),
        (BUTTON, 3, '打开', 12, 210, 58, 20, TAB | DEFAULT),
        (BUTTON, 1, '选择此位置', 162, 210, 86, 20, TAB),
        (BUTTON, 2, '取消', 254, 210, 60, 20, TAB),
    ]
    task = _Task()
    current, chosen, rows = None, None, []

    def load(user, hwnd, path):
        nonlocal current
        current = path
        rows.clear()
        user.SendDlgItemMessageW(hwnd, 12, 0x184, 0, 0)  # LB_RESETCONTENT
        user.SetDlgItemTextW(hwnd, 10, str(path) if path else '本机磁盘')
        user.SetDlgItemTextW(hwnd, 21, '正在读取…')
        _enabled(user, hwnd, (1, 3, 4), False)
        task.begin(lambda: _folders(path))

    def tick(user, hwnd):
        result = task.poll()
        if result is None:
            return False
        paths, error = result
        _enabled(user, hwnd, (4,), current is not None)
        if error:
            user.SetDlgItemTextW(hwnd, 21, str(error))
            return False
        rows.extend(paths)
        for p in rows:
            user.SendDlgItemMessageW(hwnd, 12, 0x180, 0, p.name or str(p))
        _enabled(user, hwnd, (1,), bool(rows or current))
        _enabled(user, hwnd, (3,), bool(rows))
        user.SetDlgItemTextW(hwnd, 21, '只显示本机磁盘和普通文件夹。可移动盘请先确认已连接。'
                            if rows else '没有可显示的子文件夹。可选择当前位置或返回上一级。')
        return False

    def clicked(user, hwnd, uid):
        nonlocal chosen
        if task.pending is not None:
            return False
        if uid == 4:
            load(user, hwnd, current.parent if current and current.parent != current else None)
            return False
        index = user.SendDlgItemMessageW(hwnd, 12, 0x188, 0, 0)  # LB_GETCURSEL
        folder = rows[index] if 0 <= index < len(rows) else None
        if uid == 1 and (folder or current):
            chosen = folder or current
            return True
        if folder:
            load(user, hwnd, folder)
        else:
            user.SetDlgItemTextW(hwnd, 21, '请先选中磁盘或文件夹。')
        return False

    result = _run('选择本机文件夹', 242, items, clicked, parent=owner,
                  init=lambda u, h: load(u, h, None), tick=tick)
    return chosen if result == 1 else None



def choose(default, preview, validate, normalize):
    selected = default
    items = [
        (LABEL, 20, '选择安装位置', 14, 12, 290, 13, 0),
        (LABEL, 21, '首次使用建议保留推荐位置。如需换盘，请点击“浏览”。', 14, 29, 302, 16, 0),
        (EDIT, 10, str(default), 14, 49, 239, 17, READONLY),
        (BUTTON, 3, '浏览…', 259, 48, 53, 19, TAB),
        (LABEL, 22, '资料库位置', 14, 77, 140, 13, 0),
        (EDIT, 11, '正在读取…', 14, 92, 298, 17, READONLY),
        (LABEL, 23, '安装过程中请勿关闭进度窗口。', 14, 118, 298, 24, 0),
        (BUTTON, 4, '恢复推荐位置', 14, 151, 84, 20, TAB),
        (BUTTON, 1, '开始安装', 178, 151, 70, 20, TAB | DEFAULT),
        (BUTTON, 2, '取消', 254, 151, 58, 20, TAB),
    ]

    task = _Task()
    checking = False
    ready = False

    def start(user, hwnd, fn, check=False):
        nonlocal checking
        checking = check
        _enabled(user, hwnd, (1, 3, 4), False)
        user.SetDlgItemTextW(hwnd, 23, '正在检查安装位置和写入权限…' if check else '正在读取资料库位置…')
        task.begin(fn)

    def tick(user, hwnd):
        nonlocal selected, ready
        result = task.poll()
        if result is None:
            return False
        value, error = result
        if checking and not error and not value:
            return True
        if error or checking:
            note = str(error or value)
        else:
            selected, location = value
            user.SetDlgItemTextW(hwnd, 10, str(selected))
            user.SetDlgItemTextW(hwnd, 11, str(location))
            ready = True
            note = '确认位置后点击“开始安装”。请等到出现安装结果再关闭窗口。'
        _enabled(user, hwnd, (3, 4), True)
        _enabled(user, hwnd, (1,), ready)
        user.SetDlgItemTextW(hwnd, 23, note)
        if error or checking:
            user.MessageBoxW(hwnd, note, '请检查安装位置', 0x30)
        return False

    def clicked(user, owner, uid):
        if task.pending is not None:
            return False
        if uid == 1 and ready:
            start(user, owner, lambda: validate(selected), True)
        elif uid == 4:
            start(user, owner, lambda: (default, preview(default)))
        elif uid == 3:
            folder = _browse(owner)
            if folder is not None:
                def load():
                    target = normalize(folder)
                    return target, preview(target)
                start(user, owner, load)
        return False

    result = _run('安装 Kavira', 184, items, clicked, tick=tick,
                  init=lambda u, h: clicked(u, h, 4))
    return selected if result == 1 else None



def uninstall_choice(app, library):
    items = [
        (LABEL, 20, '卸载前请先在 Kavira 中点击“安全退出”。', 14, 12, 300, 16, 0),
        (LABEL, 21, '程序目录', 14, 33, 295, 12, 0),
        (EDIT, 10, str(app), 14, 48, 298, 17, READONLY),
        (LABEL, 22, '资料库位置', 14, 74, 295, 12, 0),
        (EDIT, 11, str(library), 14, 89, 298, 17, READONLY),
        (LABEL, 23, '建议保留资料，重新安装后可继续打开。', 14, 115, 298, 15, 0),
        (BUTTON, 1, '卸载并保留资料', 14, 140, 105, 21, TAB | DEFAULT),
        (BUTTON, 3, '同时删除资料…', 127, 140, 100, 21, TAB),
        (BUTTON, 2, '取消', 251, 140, 61, 21, TAB),
    ]
    return {1: 1, 3: 2}.get(_run('卸载 Kavira', 174, items, lambda *_: True), 0)


def confirm_delete(library):
    items = [
        (LABEL, 20, '永久删除以下资料库及全部原件？此操作不可恢复。', 14, 12, 299, 18, 0),
        (EDIT, 10, str(library), 14, 35, 298, 17, READONLY),
        (LABEL, 21, '若确定永久删除，请输入大写 DELETE。', 14, 63, 298, 16, 0),
        (EDIT, 11, '', 14, 82, 298, 17, TAB | 0x800000),
        (BUTTON, 1, '永久删除', 159, 111, 74, 20, TAB),
        (BUTTON, 2, '取消', 240, 111, 72, 20, TAB | DEFAULT),
    ]

    def clicked(user, owner, uid):
        text = c.create_unicode_buffer(16)
        user.GetDlgItemTextW(owner, 11, text, len(text))
        if text.value != 'DELETE':
            user.MessageBoxW(owner, '输入不匹配。未删除资料。', '请核对', 0x30)
            return False
        return True

    return _run('确认永久删除', 143, items, clicked) == 1
