"""Native setup windows. No Tk, browser, PowerShell, network or third-party packages."""
import ctypes as c
from ctypes import wintypes as w
from pathlib import Path
import struct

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


def _run(title, height, items, handler):
    user = c.WinDLL('user32', use_last_error=True)
    user.DialogBoxIndirectParamW.restype = c.c_ssize_t
    callback = c.WINFUNCTYPE(c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
    errors = []

    @callback
    def proc(hwnd, msg, wp, lp):
        owner = w.HWND(hwnd)
        try:
            if msg == 0x110:  # WM_INITDIALOG
                user.SetForegroundWindow(owner)
                return 1
            if msg not in (0x111, 0x10):  # WM_COMMAND / WM_CLOSE
                return 0
            uid = 2 if msg == 0x10 else wp & 0xffff
            if uid == 2:
                user.EndDialog(owner, 2)
                return 1
            if wp >> 16 or uid not in (1, 3, 4):
                return 0
            if handler(user, owner, uid):
                user.EndDialog(owner, uid)
            return 1
        except Exception as exc:
            errors.append(exc)
            user.EndDialog(owner, 2)
            return 1

    buf = c.create_string_buffer(_template(title, height, items))
    result = user.DialogBoxIndirectParamW(None, buf, None, proc, 0)
    if errors:
        raise errors[0]
    if result < 0:
        raise c.WinError(c.get_last_error())
    return result


def _browse(owner):
    class BrowseInfo(c.Structure):
        _fields_ = [('owner', w.HWND), ('root', c.c_void_p), ('name', w.LPWSTR),
                    ('title', w.LPCWSTR), ('flags', w.UINT), ('callback', c.c_void_p),
                    ('data', w.LPARAM), ('image', c.c_int)]

    shell = c.WinDLL('shell32')
    shell.SHBrowseForFolderW.restype = c.c_void_p
    ole = c.WinDLL('ole32')
    hr = ole.OleInitialize(None)
    if hr < 0:
        raise OSError('Windows 无法初始化文件夹选择器')
    try:
        info = BrowseInfo(owner, None, None, '请选择安装位置。选择非空文件夹时将预览独立的子目录。', 0x51)
        item = c.c_void_p(shell.SHBrowseForFolderW(c.byref(info)))
        if not item.value:
            return None
        try:
            buf = c.create_unicode_buffer(32768)
            if not shell.SHGetPathFromIDListEx(item, buf, len(buf), 0):
                raise OSError('无法读取该文件夹，请选择本机磁盘。')
            return Path(buf.value)
        finally:
            ole.CoTaskMemFree(item)
    finally:
        ole.OleUninitialize()


def choose(default, preview, validate, normalize):
    selected = default
    items = [
        (LABEL, 20, '选择安装位置', 14, 12, 290, 13, 0),
        (LABEL, 21, '首次使用建议保留推荐位置。如需换盘，请点击“浏览”。', 14, 29, 302, 16, 0),
        (EDIT, 10, str(default), 14, 49, 239, 17, READONLY),
        (BUTTON, 3, '浏览…', 259, 48, 53, 19, TAB),
        (LABEL, 22, '资料库位置', 14, 77, 140, 13, 0),
        (EDIT, 11, str(preview(default)), 14, 92, 298, 17, READONLY),
        (LABEL, 23, '升级前请先备份并安全退出旧版。安装过程中请勿关闭进度窗口。', 14, 118, 298, 24, 0),
        (BUTTON, 4, '恢复推荐位置', 14, 151, 84, 20, TAB),
        (BUTTON, 1, '开始安装', 178, 151, 70, 20, TAB | DEFAULT),
        (BUTTON, 2, '取消', 254, 151, 58, 20, TAB),
    ]

    def clicked(user, owner, uid):
        nonlocal selected
        if uid == 1:
            error = validate(selected)
            if error:
                user.MessageBoxW(owner, str(error), '请检查安装位置', 0x30)
            return not error
        try:
            folder = default if uid == 4 else _browse(owner)
            if uid == 3 and folder is not None:
                folder = normalize(folder)
            if folder is not None:
                location = preview(folder)
                selected = folder
                user.SetDlgItemTextW(owner, 10, str(folder))
                user.SetDlgItemTextW(owner, 11, str(location))
        except OSError as exc:
            user.MessageBoxW(owner, str(exc), '无法选择此位置', 0x30)
        return False

    return selected if _run('安装 Kavira', 184, items, clicked) == 1 else None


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
