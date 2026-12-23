#!/usr/bin/env python3
"""SSD 安装器（Windows）—— 事务化安装 + 回滚。

职责（A2 范围）：
  1. 校验 payload 完整性（缺 app/ 或 python-runtime/python.exe → 明确失败）
  2. 事务化安装：
       payload 校验 → 复制到 staging → 验证 staging → 旧 App 备份
       → staging 交换为正式 App → 安装后 smoke（可选 --verify）→ 清理 backup
  3. 任意阶段失败 → 回滚到旧 App；首装失败则清理半成品，绝不留下可误启动的 App
  4. Library 为不可触碰边界：安装/更新/回滚全程不碰 Kavira-Data
  5. 仅给启动进程设置进程级 KAVIRA_LIBRARY（不写系统全局环境变量）
  6. 用户双击入口 start-windows.bat 不含 --no-browser（自动开浏览器）；
     --no-browser 仅用于测试/CI/调试
  7. 卸载安全收口（2026-09-19）：默认只删 App + 桌面快捷方式、**保留 Library**；
     彻底清场需 `--delete-library --yes`（或交互选 2 并**逐字输入 DELETE**）。
     自定义 App 安装目录 + 用户级 install_state.json 记录真实安装位置 ——
     卸载/重装/快捷方式一律按真实位置，绝不假定默认目录。

硬性边界（V1 Freeze / A2 范围）：
  - 纯标准库实现，零 pip、零联网、零外部二进制下载。
  - 不为「把架构做完整」提前决定 Ollama / GGUF / ONNX / LLM 来源。
  - 不实现 Repair Engine / LICENSES / BUILD_INFO(最终) / SHA256SUMS(最终)。

设计要点：嵌入式 Python 的 ._pth 只含 exe 目录，app 模块靠「以 app/launcher.py
为脚本启动时把脚本目录加入 sys.path[0]」被发现；安装器把 payload/python-runtime
映射到 App/runtime，使 paths.py 的 BASE_DIR(__file__.parents[2]) 与
RUNTIME_DIR(BASE_DIR/runtime) 零改动即可工作。
"""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import datetime
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

APP_DIRNAME = "App"
STAGING_SUFFIX = ".staging"
BACKUP_SUFFIX = ".backup"
LAUNCHER_NAME = "start-windows.bat"
#: 资料目录标记（App 内）—— 与 ``app/core/paths.py`` 的 ``LIBRARY_MARKER_NAME`` 同一约定
LIBRARY_MARKER = "library_path.txt"
#: 资料目录名：装本机默认位置时落在 Documents 下，装自定义位置时落在 App 的兄弟目录
LIBRARY_DIRNAME = "Kavira-Data"

#: 用户级安装记录（跨会话定位真实安装位置，独立于 App 目录，卸载 App 后仍存在）
STATE_DIRNAME = "Kavira"
STATE_FILENAME = "install_state.json"

#: 稳定错误码：介质损坏（缺文件 / size 不符 / hash 不符 / manifest 损坏）
MEDIA_CORRUPTED_RC = 4

#: 界面语言（由 ``--lang`` 在 main() dispatch 前设置；默认中文）。
#: 只影响**给人看的文案**，不影响任何路径 / 事务 / 校验逻辑。
_LANG = "zh"


def T(zh: str, en: str) -> str:
    """按当前界面语言取文案（en 仅在 ``_LANG == "en"`` 时生效）。"""
    return en if _LANG == "en" else zh


def _load_integrity():
    """加载介质校验唯一实现。

    发布态它在 installer/ 与 install.py 同目录；仓库态在 scripts/ 同目录。
    两边都是「本文件所在目录」，因此统一把该目录挂到 sys.path 再 import。
    """
    here = Path(__file__).resolve().parent
    if str(here) not in sys.path:
        sys.path.insert(0, str(here))
    import release_integrity  # noqa: PLC0415
    return release_integrity


def _default_release_root() -> Path:
    here = Path(__file__).resolve().parent
    # 发布态：installer/install.py → 上一级即发布根（含 payload/ 与 RELEASE_MANIFEST.json）
    return here.parent if (here.parent / "payload").is_dir() else here


# ---------------------------------------------------------------------------
# 路径解析
# ---------------------------------------------------------------------------
def _default_app_target() -> Path:
    # 冻结决策 #2：App 默认落 LOCALAPPDATA\Kavira\App（SSD 安装态）
    local = os.environ.get("LOCALAPPDATA")
    base = Path(local) / "Kavira" if local else Path.home() / "Kavira"
    return base / APP_DIRNAME


def _documents_dir() -> Path:
    """Windows 下优先用 Known Folder API 取真实 Documents 目录。

    覆盖 OneDrive 重定向 / 企业策略 / Documents 被迁移的情况；
    取不到再 fallback 到 %USERPROFILE%\\Documents。纯标准库，无第三方依赖。
    """
    try:
        return _known_folder_documents()
    except Exception:
        return Path.home() / "Documents"


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_ulong),
        ("Data2", ctypes.c_ushort),
        ("Data3", ctypes.c_ushort),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    def __init__(self, uuid_str: str):
        parts = uuid_str.replace("-", "")
        super().__init__(
            Data1=int(parts[0:8], 16),
            Data2=int(parts[8:12], 16),
            Data3=int(parts[12:16], 16),
            Data4=(ctypes.c_ubyte * 8)(
                *[int(parts[16 + i * 2:18 + i * 2], 16) for i in range(8)]
            ),
        )


def _known_folder(guid_str: str) -> Path:
    """通用 Known Folder 读取（纯 ctypes，无第三方依赖）。"""
    guid = GUID(guid_str)
    ppath = ctypes.c_wchar_p()
    shell32 = ctypes.windll.shell32
    shell32.SHGetKnownFolderPath.argtypes = [
        ctypes.POINTER(GUID), ctypes.c_uint32, ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_wchar_p),
    ]
    shell32.SHGetKnownFolderPath.restype = ctypes.c_long
    hr = shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(ppath))
    if hr != 0 or not ppath.value:
        raise OSError(f"SHGetKnownFolderPath 失败 hr={hr}")
    try:
        return Path(ppath.value)
    finally:
        ctypes.windll.ole32.CoTaskMemFree(ppath)


def _known_folder_documents() -> Path:
    # FOLDERID_Documents = {FDD39AD0-238F-46AF-ADB4-6C85480369C7}
    return _known_folder("FDD39AD0-238F-46AF-ADB4-6C85480369C7")


def _desktop_dir() -> Path:
    """真实桌面目录（覆盖 OneDrive 重定向 / 企业策略迁移）。"""
    # FOLDERID_Desktop = {B4BFCC3A-DB2C-424C-B029-7FE99A87C641}
    try:
        return _known_folder("B4BFCC3A-DB2C-424C-B029-7FE99A87C641")
    except Exception:
        return Path.home() / "Desktop"


def _default_library_target(app_target: Path | None = None) -> Path:
    """资料目录（Library）的默认值 —— **跟随 App 安装位置**（2026-10-02 决策）。

    为什么要改：此前无论程序装到哪（包括装进 U 盘），资料一律落
    ``Documents\\Kavira-Data``。于是「把 Kavira 装到 U 盘随身携带」实际是把
    资料留在了 C 盘 —— 换台电脑插同一根 U 盘看不到任何东西；而安装过程又从不
    告诉用户资料在哪，属于**静默失效**。

    现在的判定：
      · 装到**默认位置**（``%LOCALAPPDATA%\\Kavira\\App``，本机常规安装）
        → 资料仍落 ``Documents\\Kavira-Data``（**保持不变**，已这样装的用户不该被搬家）
      · 装到**自定义位置**（另一块盘 / U 盘）→ 资料落到 App 的**兄弟目录**
        ``<父目录>\\Kavira-Data``，让程序与资料同行、整根 U 盘拔走即用
    """
    if app_target is None:
        return _documents_dir() / LIBRARY_DIRNAME
    app = Path(app_target).resolve()
    try:
        if app == _default_app_target().resolve():
            return _documents_dir() / LIBRARY_DIRNAME
    except OSError:          # 盘符不可用等极端情况 —— 退回本机文档库
        return _documents_dir() / LIBRARY_DIRNAME
    return app.parent / LIBRARY_DIRNAME


def _read_marker_library(app_target: Path) -> Path | None:
    """从已装 App 的 library_path.txt 反查真实 Library 路径（优先于默认路径）。

    安装时 _write_launcher 把用户实际选择的 Library 写进 App 内 marker，
    卸载时据此精确清理，避免误删默认路径以外的资料。
    """
    marker = app_target / LIBRARY_MARKER
    if marker.is_file():
        try:
            text = marker.read_text(encoding="utf-8-sig").strip()
            if text == "../Kavira-Data":
                return app_target.parent / LIBRARY_DIRNAME
            p = Path(text)
            if p.is_absolute():
                return p
        except Exception:
            pass
    return None


# ---------------------------------------------------------------------------
# 用户级安装记录（install_state.json）—— 跨会话定位真实安装位置
# ---------------------------------------------------------------------------
def _uncertain_marker(app_target: Path, marked: Path | None) -> bool:
    if not (app_target / LIBRARY_MARKER).exists():
        return False
    sibling = app_target.parent / LIBRARY_DIRNAME
    return (not marked or not marked.is_dir() or
            (marked != sibling and marked.name.lower() == sibling.name.lower() and sibling.is_dir()))


def _state_dir() -> Path:
    """Kavira 自己的用户级配置区。

    刻意**与 App 目录解耦**：默认 App 落 ``%LOCALAPPDATA%\\Kavira\\App``，
    但自定义安装可把 App 放到任意盘符；安装记录必须始终落在一个**固定**位置，
    这样卸载/重装/诊断才能找到真实安装位置，而不是假定默认目录。
    """
    # 测试隔离钩子：显式覆盖安装记录目录（正式运行不设置此变量）。
    override = (os.environ.get("KAVIRA_STATE_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    local = os.environ.get("LOCALAPPDATA")
    base = Path(local) if local else (Path.home() / ".kavira")
    return base / STATE_DIRNAME


def _state_file() -> Path:
    return _state_dir() / STATE_FILENAME


def _write_state(app_target: Path, library_target: Path,
                 app_version: str | None = None) -> None:
    """安装成功后写安装记录（App 路径 + Library 路径）。纯标准库、仅用户级。"""
    try:
        d = _state_dir()
        d.mkdir(parents=True, exist_ok=True)
        data = {
            "app_path": str(Path(app_target).resolve()),
            "library_path": str(Path(library_target).resolve()),
            "install_time_utc": datetime.datetime.now(datetime.timezone.utc)
            .strftime("%Y-%m-%dT%H:%M:%SZ"),
            "app_version": app_version or "",
        }
        _state_file().write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except Exception as e:  # 安装记录失败**不算安装失败**（非 BLOCKER）
        print(f"[install] {T('提示：安装记录写入失败（不影响安装）：', 'Note: failed to write install record (installation unaffected): ')}{e}")


def _read_state() -> dict | None:
    f = _state_file()
    if not f.is_file():
        return None
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _state_app_target() -> Path | None:
    """从安装记录读回真实 App 目录（供重装 / 启动 / 诊断复用）。"""
    state = _read_state()
    if state and state.get("app_path"):
        try:
            return Path(state["app_path"]).resolve()
        except Exception:
            return None
    return None


def _state_library_target() -> Path | None:
    """从安装记录读回真实 Library 目录。"""
    state = _read_state()
    if state and state.get("library_path"):
        try:
            return Path(state["library_path"]).resolve()
        except Exception:
            return None
    return None


# ---------------------------------------------------------------------------
# 自定义 App 安装目录：安全校验 + 解析
# ---------------------------------------------------------------------------
def _looks_like_kavira_app(p: Path) -> bool:
    """目标目录是否已是一个 Kavira App（允许 reinstall / transactional upgrade）。"""
    p = Path(p)
    return ((p / "app" / "launcher.py").is_file()
            or (p / LAUNCHER_NAME).is_file()
            or (p / LIBRARY_MARKER).is_file()
            or (p / "runtime" / "python.exe").is_file())


def _volume_missing(p: Path) -> bool:
    return bool(p.anchor and not Path(p.anchor).is_dir())


def _validate_app_target(path: Path, release_root: Path | None = None) -> str | None:
    """校验自定义 App 安装目录。合法返回 ``None``，否则返回**人话**错误描述。

    安全红线：路径合法 / 父目录可创建可写 / 不是文件 / 不装进发布介质 /
    不指向 Windows 系统目录 / 已存在目录只能是 Kavira App。

    ⚠ 绝不为了「腾位置」删除未知文件 —— 目录已存在其它文件时直接拒绝，
      让用户另选空目录。
    """
    try:
        p = Path(path).expanduser().resolve()
    except Exception as e:
        return f"路径无法解析（{e}）"
    if p == Path(p.anchor):
        return "请选择盘符下的独立程序目录"
    if _volume_missing(p):
        return f"盘符不可用，请重新接入设备或改选本机目录：{p.anchor}"
    if p.is_file():
        return "目标是一个文件，不是目录"
    # 不能装进发布介质（解压目录 / payload）内 —— 否则卸载会把源一起删掉
    if release_root is not None:
        try:
            p.relative_to(Path(release_root).resolve())
            return "不能把程序安装到发布介质目录内（避免卸载误删安装源）"
        except ValueError:
            pass
    # 不能指向 Windows 系统目录
    sysroot = os.environ.get("SystemRoot")
    if sysroot:
        try:
            sr = Path(sysroot).resolve()
            if p == sr or p.relative_to(sr):
                return "不能安装到 Windows 系统目录"
        except ValueError:
            pass
    # 父目录必须可创建且可写（真写一个探针文件再删，比 os.access 可靠）
    parent = p.parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=parent):
            pass
    except Exception as e:
        return f"父目录不可写（{e}）"
    # 已存在目录：只允许是 Kavira App（reinstall）；否则拒绝（绝不删未知文件腾位置）
    if p.is_dir() and any(p.iterdir()) and not _looks_like_kavira_app(p):
        return (f"目录已存在且里面有其它文件：{p}\n"
                "        为避免误删你的文件，安装器不会覆盖它。\n"
                "        请换一个**尚不存在或为空**的目录")
    return None


def _normalize_user_path(raw: str) -> str:
    """规整用户手输/粘贴的路径。

    常见粘贴形态：`"D:\\Apps\\Kavira"`（带引号）、首尾空白、末尾多余分隔符。
    必须剥掉引号再交给 Path，否则会得到一个含引号的非法路径（WinError 123）——
    实测这正是「输入自定义目录后立刻失败」的一个真实成因。
    """
    s = (raw or "").strip()
    # 反复剥掉成对的引号（含中文书名号/全角引号，粘贴自聊天工具时的常见形态）
    while len(s) >= 2 and s[0] in ("\"", "'", "“", "‘") and s[-1] in ("\"", "'", "”", "’"):
        s = s[1:-1].strip()
    s = s.strip().strip("\"'“”‘’").strip()
    return s


def _windows_ui():
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    import setup_window
    return setup_window


def _browse_target(folder):
    if _looks_like_kavira_app(folder):
        return folder
    if folder == Path(folder.anchor) or folder.parent == Path(folder.anchor) or any(folder.iterdir()):
        return folder / APP_DIRNAME if folder.name.lower() == "kavira" else folder / "Kavira" / APP_DIRNAME
    return folder


def _prior_library(app):
    recorded = _state_app_target()
    if recorded and (recorded == app or _volume_missing(recorded)):
        return _state_library_target()
    return None


def _choose_app(default, release_root):
    def preview(app):
        return _read_marker_library(app) or _prior_library(app) or _default_library_target(app)

    def validate(app):
        err = _validate_app_target(app, release_root)
        if err:
            return err
        if _uncertain_marker(app, _read_marker_library(app)):
            return "原资料库位置无法确认。请接回原盘，或启动旧版核对资料位置。"
        if not _read_marker_library(app) and _prior_library(app) and not preview(app).is_dir():
            return f"找不到原资料库：{preview(app)}。请接回原盘，或先恢复资料库。"
        return None

    return _windows_ui().choose(default, preview, validate, _browse_target)


def _resolve_app_target(explicit: str | None, *, interactive: bool,
                        release_root: Path | None = None) -> Path:
    """解析最终 App 安装目录：CLI 显式 > 交互输入 > 默认值。

    交互式**仅在 stdin 为 TTY** 时启用：双击 .bat / CI 管道（无 TTY）自动落默认，
    绝不因等不到输入而卡住。交互 / CLI / CI 三条入口最终共用同一 ``install()``。

    交互输入最多重试 3 次：输错（目录非空 / 带引号 / 指向介质内 …）会**打印原因并让你重输**，
    而不是直接退出 —— 否则用户只看到窗口一闪而过。
    """
    if explicit:
        err = _validate_app_target(Path(_normalize_user_path(explicit)), release_root)
        if err:
            fail(f"自定义安装目录无效：{err}")
        return Path(_normalize_user_path(explicit)).expanduser().resolve()

    # 无显式目标时，**优先沿用安装记录里的真实位置** —— 这样双击 install.bat 重装
    # 会原地事务升级（而不是又装一份到默认目录），符合「重装使用真实安装路径」。
    prior = _state_app_target()
    if interactive and prior and _volume_missing(prior):
        print(f"上次的程序盘不可用：{prior}。下面显示的是本机建议位置。")
        prior = None
    default = prior or _default_app_target()
    if interactive and _interactive_setup() and _LANG == "zh":
        choice = _choose_app(default, release_root)
        if choice is None:
            print("已取消安装。")
            raise SystemExit(0)
        return choice.resolve()
    if not (interactive and sys.stdin is not None and sys.stdin.isatty()):
        return default

    print("Kavira 安装程序\n")
    print(f"程序将安装到（默认）：\n  {default}\n")
    for _ in range(3):
        print("直接回车 = 使用上面的默认位置；或输入其它安装目录：")
        try:
            ans = input("> ")
        except EOFError:
            fail("安装输入已关闭，未继续安装。", rc=130)
        except KeyboardInterrupt:
            fail("已取消安装。", rc=130)
        ans = _normalize_user_path(ans)
        if not ans:
            return default
        err = _validate_app_target(Path(ans), release_root)
        if err is None:
            return Path(ans).expanduser().resolve()
        print(f"\n[目录不可用] {err}\n")
    fail("自定义安装目录连续 3 次无效，已取消安装。", rc=3)


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------
def fail(msg: str, rc: int = 2) -> "None":
    print(f"[install] {T('失败：', 'ERROR: ')}{msg}", file=sys.stderr)
    raise SystemExit(rc)


def validate_payload(payload: Path) -> None:
    app_dir = payload / "app"
    rt_exe = payload / "python-runtime" / "python.exe"
    if not app_dir.is_dir():
        fail(f"payload 缺少 app/ 目录（发布包不完整）：{app_dir}")
    if not rt_exe.is_file():
        fail(f"payload 缺少嵌入式 Python（python-runtime/python.exe）：{rt_exe}")


def _staging_dir(app_target: Path) -> Path:
    return app_target.parent / (app_target.name + STAGING_SUFFIX)


def _backup_dir(app_target: Path) -> Path:
    return app_target.parent / (app_target.name + BACKUP_SUFFIX)


def _rmtree(p: Path) -> None:
    if p.exists():
        shutil.rmtree(p, ignore_errors=True)


def _move(src: Path, dst: Path) -> None:
    # 同父目录下 rename，原子性较好；确保目标不存在
    if dst.exists():
        _rmtree(dst)
    shutil.move(str(src), str(dst))


# ---------------------------------------------------------------------------
# 事务各阶段
# ---------------------------------------------------------------------------
def _copy_to_staging(payload: Path, staging: Path) -> None:
    _rmtree(staging)
    staging.mkdir(parents=True, exist_ok=True)
    shutil.copytree(payload / "app", staging / "app")
    shutil.copytree(payload / "python-runtime", staging / "runtime")
    stop = payload / "stop-windows.bat"
    if stop.is_file():  # 兼容旧安装介质
        shutil.copy2(stop, staging / stop.name)
    # 应用图标（若随包提供）→ App 根，供桌面快捷方式引用其 IconLocation
    ico = payload / "Kavira.ico"
    if ico.is_file():
        shutil.copy2(ico, staging / "Kavira.ico")
    # 随包嵌入资源 → App/resources/embedding/（**属于 App，不属于 Library**）
    #   → 可重装 / 可覆盖 / 可 rollback / 可从 U 盘恢复；Library 完全不受影响。
    #   资源目录缺失不阻断安装：那是「未随包」的正常状态，运行时会降级为纯 FTS。
    emb_src = payload / "embedding"
    if emb_src.is_dir():
        shutil.copytree(emb_src, staging / "resources" / "embedding")
    local_ai = payload / "local-ai"
    if local_ai.is_dir():
        specs = json.loads((staging / "app/core/offline_payload.json").read_text("utf8"))
        needed = sum(v["size"] for v in specs.values())
        if shutil.disk_usage(staging).free < needed + 16 * 1024 * 1024:
            raise OSError(f"剩余空间不足，请为模型预留至少 {needed/1e9 + .1:.1f} GB。")
        dest = staging / "resources/local-ai"
        model = "LFM3" if (staging / "app/core/standard.json").is_file() else "Qwen"
        print(f"[install] 正在复制内置 {model} 和运行时（约 {needed/1e9:.1f} GB）…", flush=True)
        shutil.copytree(local_ai, dest)
        print("[install] 正在检查写入的模型文件…", flush=True)
        integrity = _load_integrity()
        for name, spec in specs.items():
            if integrity.sha256_file(dest / name) != spec["sha256"]:
                raise ValueError(f"写入校验失败 {name}")


def _retain_settings(old_app: Path, staging: Path) -> None:
    """Upgrade only. Preserve the installed user's settings inside the local transaction."""
    cfg = old_app / "config.ini"
    if not (old_app / "app/launcher.py").is_file() or not cfg.is_file():
        return
    if cfg.is_symlink() or cfg.resolve().parent != old_app.resolve():
        raise ValueError("原配置为外部链接，请先备份并检查配置。")
    shutil.copyfile(cfg, staging / "config.ini")


def _write_launcher(app_dir: Path, library_target: Path) -> None:
    # 用户双击入口：自动开浏览器（**不含 --no-browser**）
    # 只有程序旁边的标准随行库会随 App 移动。独立资料库仍记录绝对位置。
    portable = library_target.resolve() == app_dir.resolve().parent / LIBRARY_DIRNAME
    location = "../Kavira-Data" if portable else str(library_target.resolve())
    (app_dir / LIBRARY_MARKER).write_text(location, encoding="utf-8")
    # 用 pythonw.exe 启动 → **不弹出控制台窗口**（客户版核心体验）。
    # Python 直接读取 UTF-8 标记，保留调用者主动指定的环境覆盖。
    lines = [
        "@echo off",
        "setlocal",
        "cd /d \"%~dp0\"",
        "set PYTHONUTF8=1",
        "set PYTHONIOENCODING=utf-8",
        "set PYTHONDONTWRITEBYTECODE=1",
        "start \"\" runtime\\pythonw.exe app\\launcher.py %*",
        "",
    ]
    (app_dir / LAUNCHER_NAME).write_bytes("\r\n".join(lines).encode("utf-8"))


def _verify_staging(staging: Path) -> None:
    if not (staging / "app").is_dir():
        raise RuntimeError("staging 缺少 app/")
    if not (staging / "runtime" / "python.exe").is_file():
        raise RuntimeError("staging 缺少 runtime/python.exe")
    if not (staging / "app" / "launcher.py").is_file():
        raise RuntimeError("staging 缺少 app/launcher.py")


def _can_smoke(app_target: Path, env: dict[str, str] | None = None) -> bool:
    """这个 App 是否具备**真正做启动验证**的条件。

    ⚠ 探测方式必须匹配嵌入式运行时的加载机制，否则门禁会「永远通过」：
    嵌入式 Python 带 `python311._pth`，它会**接管 sys.path**、不再把 cwd 放进
    `sys.path[0]`，因此 `python.exe -c "import app.launcher"` 在 `._pth` 运行时里
    **必然** `ModuleNotFoundError: No module named 'app'` —— 早期版本据此判断「运行时
    不完整」直接返回 0，等于安装后 smoke 从未真正执行（比没有门禁更危险）。
    真实启动路径是 `python.exe app/launcher.py`（脚本目录会被加入 path），
    所以探针也显式把 App 根加入 sys.path，与真实启动语义一致。
    """
    if sys.platform != "win32":
        return False
    exe = app_target / "runtime" / "python.exe"
    if not exe.is_file():
        return False
    try:
        probe = subprocess.run(
            [str(exe), "-c",
             "import sys; sys.path.insert(0, '.'); import app.launcher"],
            cwd=str(app_target), env=env, capture_output=True, timeout=120)
        return probe.returncode == 0
    except Exception:
        return False


def _post_install_smoke(app_target: Path, library_target: Path, port: int) -> int:
    """仅验证本次安装的程序。旧资料库和用户配置不得被验证进程打开。"""
    if sys.platform != "win32":
        print("[install] " + T("非 Windows，未执行安装后启动验证。",
                               "Non-Windows host. Launch verification skipped."))
        return 0
    with tempfile.TemporaryDirectory(prefix="kavira-install-") as folder:
        root = Path(folder)
        cfg = root / "config.ini"
        cfg.write_text("[AI]\nprovider = offline\nollama_autostart = 0\n", encoding="utf-8")
        env = {**os.environ, "KAVIRA_LIBRARY": str(root / "Library"),
               "KAVIRA_STATE_DIR": str(root / "state"), "KAVIRA_CONFIG": str(cfg),
               "KAVIRA_EMBEDDING_DIR": str(app_target / "resources" / "embedding"),
               "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        if not _can_smoke(app_target, env):
            print("[install] " + T("内置运行时无法加载 Kavira，请检查安装包和运行库。",
                                   "The bundled runtime could not load Kavira. Check the package and runtime."),
                  file=sys.stderr)
            return 2
        return _verify_launch(app_target, port, env)


def _child_port(app_target: Path, proc: subprocess.Popen) -> int | None:
    # 启动器会自动避让端口。绝不能向原端口上的其它程序发送退出请求。
    if proc.poll() is not None:
        return None
    try:
        pid, port = (app_target / "kavira.pid").read_text(encoding="ascii").splitlines()
        if int(pid) == proc.pid and 0 < int(port) <= 65535:
            return int(port)
    except (OSError, ValueError):
        pass  # 子进程可能仍在写入
    return None


def _verify_launch(app_target: Path, port: int, env: dict[str, str]) -> int:
    proc = subprocess.Popen(
        [str(app_target / "runtime" / "python.exe"), "app/launcher.py",
         "--no-browser", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(app_target), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)

    def request(method: str, path: str) -> dict:
        actual = _child_port(app_target, proc)
        if actual is None:
            return {}
        conn = http.client.HTTPConnection("127.0.0.1", actual, timeout=4)
        try:
            conn.request(method, path, body=b"{}" if method == "POST" else None,
                         headers={"Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status == 200:
                data = json.loads(response.read())
                if isinstance(data, dict):
                    return data
        except (OSError, ValueError, http.client.HTTPException):
            pass
        finally:
            conn.close()
        return {}

    try:
        for _ in range(60):
            if proc.poll() is not None:
                return 1
            if request("GET", "/healthz").get("ok"):
                break
            time.sleep(1)
        else:
            return 1
        ready = False
        for _ in range(90):
            if proc.poll() is not None:
                return 1
            status = request("GET", "/api/status")
            data = status.get("data") or {}
            # ready 在打开数据库时就会变真。boot 报告在模型初始化、索引检查结束后才生成。
            if data.get("boot_error"):
                break
            if data.get("ready") and data.get("boot"):
                ready = True
                break
            time.sleep(1)
        closed = request("POST", "/api/system/shutdown").get("code") == 200
        try:
            rc = proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            return 1
        return 0 if ready and closed and rc == 0 else 1
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=15)


SHORTCUT_NAME = "Kavira.lnk"


@contextlib.contextmanager
def _shell_link():
    """Use Windows Shell directly, independent of PATH, PowerShell and WScript policy."""
    ole = ctypes.OleDLL("ole32")
    ole.CoInitializeEx(None, 2)
    link, persist = ctypes.c_void_p(), ctypes.c_void_p()

    def method(obj, slot, *types):
        table = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        return ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, *types)(table[slot])

    try:
        clsid = GUID("00021401-0000-0000-C000-000000000046")
        iid = GUID("000214F9-0000-0000-C000-000000000046")  # IShellLinkW
        file_iid = GUID("0000010b-0000-0000-C000-000000000046")  # IPersistFile
        ole.CoCreateInstance(ctypes.byref(clsid), None, 1, ctypes.byref(iid), ctypes.byref(link))
        method(link, 0, ctypes.c_void_p, ctypes.c_void_p)(
            link, ctypes.byref(file_iid), ctypes.byref(persist))
        yield method, link, persist
    finally:
        for obj in (persist, link):
            if obj.value:
                method(obj, 2)(obj)  # IUnknown.Release
        ctypes.WinDLL("ole32").CoUninitialize()


def _link_target(path: Path) -> Path:
    with _shell_link() as (method, link, persist):
        method(persist, 5, ctypes.c_wchar_p, ctypes.c_uint)(persist, str(path), 0)  # Load
        buf = ctypes.create_unicode_buffer(32768)
        method(link, 3, ctypes.c_wchar_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint)(
            link, buf, len(buf), None, 4)  # GetPath, SLGP_RAWPATH
        if not buf.value:
            raise OSError("无法读取快捷方式目标")
        return Path(os.path.expandvars(buf.value)).resolve()


def _save_link(path: Path, target: Path):
    with _shell_link() as (method, link, persist):
        string = ctypes.c_wchar_p
        method(link, 20, string)(link, str(target))  # SetPath
        method(link, 9, string)(link, str(target.parent))  # SetWorkingDirectory
        method(link, 15, ctypes.c_int)(link, 7)  # SW_SHOWMINNOACTIVE
        icon = target.parent / "Kavira.ico"
        if icon.is_file():
            method(link, 17, string, ctypes.c_int)(link, str(icon), 0)
        method(persist, 6, string, ctypes.c_int)(persist, str(path), 1)  # Save


def create_desktop_shortcut(app_target: Path,
                            desktop_dir: Path | None = None) -> bool:
    """在桌面创建 Kavira.lnk → 正式 App 的 start-windows.bat（Pilot P0-2）。

    设计约束：
      - 复用同一 lnk 文件（验证后原子替换），重装绝不产生 (1)(2) 副本；
      - 只允许在 App swap **成功之后**调用 → 永远指向正式安装目录，
        绝不指向 staging / backup 临时目录；
      - 任何失败都**不算安装失败**：返回 False 并打印手动启动路径（非 BLOCKER）。
    """
    manual = str(Path(app_target) / LAUNCHER_NAME)
    try:
        target = Path(app_target) / LAUNCHER_NAME
        if not target.is_file():
            print(f"[install] {T('桌面快捷方式创建失败，可从以下位置启动：', 'Failed to create desktop shortcut; start from here instead: ')}{manual}")
            return False
        desktop = Path(desktop_dir) if desktop_dir else _desktop_dir()
        desktop.mkdir(parents=True, exist_ok=True)
        lnk = desktop / SHORTCUT_NAME
        # Verify a fresh link before replacing a previous shortcut.
        with tempfile.TemporaryDirectory(dir=desktop, prefix=".kavira-") as folder:
            tmp = Path(folder) / SHORTCUT_NAME
            _save_link(tmp, target)
            if _link_target(tmp) != target.resolve():
                raise OSError("快捷方式指向错误")
            os.replace(tmp, lnk)
        if _link_target(lnk) != target.resolve():
            raise OSError("无法确认桌面快捷方式")
        print(f"[install] {T('已创建桌面快捷方式：', 'Desktop shortcut created: ')}{lnk}")
        return True
    except Exception as e:
        print(f"[install] {T('桌面快捷方式创建失败（不影响安装），', 'Desktop shortcut failed (installation unaffected); ')}"
              f"{T('可从以下位置启动：', 'start from here instead: ')}{manual}{T('（', ' (')}{e}{T('）', ')')}")
        return False


def ensure_library(library_target: Path) -> None:
    # Library 为不可触碰边界：已存在则接管，绝不覆盖/删除/移动
    if library_target.exists():
        print(f"[install] {T('检测到已有 Library，直接接管（不覆盖、不删除）：', 'Existing library detected; taking it over (not overwritten, not deleted): ')}{library_target}")
    else:
        library_target.mkdir(parents=True, exist_ok=True)
        print(f"[install] {T('已创建 Library：', 'Library created: ')}{library_target}")


def _run(app_target: Path, library_target: Path, port: int, no_browser: bool) -> int:
    exe = app_target / "runtime" / "python.exe"
    if not exe.is_file():
        fail(f"嵌入式 Python 不存在：{exe}")
    # 仅给本启动进程设置 KAVIRA_LIBRARY（进程级，不写全局）
    env = {**os.environ, "KAVIRA_LIBRARY": str(library_target),
           "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    args = [str(exe), "app/launcher.py"]
    if no_browser:
        args.append("--no-browser")
    args += ["--port", str(port)]
    proc = subprocess.Popen(args, cwd=str(app_target), env=env)
    try:
        proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
    return proc.returncode


# ---------------------------------------------------------------------------
# 事务化安装主流程
# ---------------------------------------------------------------------------
def fail_media(failures: list[str]) -> "None":
    """介质损坏 —— **稳定错误码** + 明确中止。

    调用点必须在创建 staging / 删除或重命名任何旧 App **之前**，
    因此这里可以断言：已中止且未改动任何已有 App / Library。
    """
    print(f"[install] {T('MEDIA_CORRUPTED：发布介质校验未通过（', 'MEDIA_CORRUPTED: release media verification failed (')}{len(failures)}{T(' 项）', ' item(s))')}",
          file=sys.stderr)
    for item in failures[:20]:
        print(f"  - {item}", file=sys.stderr)
    if len(failures) > 20:
        print(T(f"  … 其余 {len(failures) - 20} 项", f"  ... {len(failures) - 20} more"), file=sys.stderr)
    print(f"[install] {T('已中止：未改动任何已有 App / Library。', 'Aborted: no existing App / Library was modified.')}", file=sys.stderr)
    raise SystemExit(MEDIA_CORRUPTED_RC)


def verify_release(root: Path, *, deep: bool = True):
    """只读校验发布介质（安装前闸门与 verify 命令共用同一实现）。"""
    return _load_integrity().verify_media(root, deep=deep)


def _prompt_menu(app_target: Path, library_target: Path) -> int:
    """交互卸载菜单：返回 1（保留资料，默认）或 2（彻底删除）。"""
    if _interactive_setup() and _LANG == "zh":
        return _windows_ui().uninstall_choice(app_target, library_target)
    print("Kavira 卸载程序\\n")
    print(f"程序目录：\n  {app_target}\n")
    print(f"资料目录：\n  {library_target}\n")
    print("请选择：\n")
    print("  [1] 仅卸载程序，保留我的资料（推荐）")
    print("  [2] 卸载程序，并永久删除全部 Kavira 资料\n")
    print("  [0] 取消卸载")
    try:
        ans = input("选择（1/2/0，直接回车 = 1）：").strip()
    except (EOFError, KeyboardInterrupt):
        return 0
    return {"": 1, "1": 1, "2": 2}.get(ans, 0)


def _prompt_delete_confirm(library_target: Path) -> bool:
    """彻底卸载的二次确认：必须**逐字**输入 ``DELETE``（不接受 y/yes）。"""
    if _interactive_setup() and _LANG == "zh":
        return _windows_ui().confirm_delete(library_target)
    print(f"\\n即将永久删除：\n  {library_target}\n")
    print("其中包含你导入、保存和创建的全部资料。\n")
    print("此操作不可恢复。请输入：\n")
    print("  DELETE\n")
    print("继续永久删除（输入其它内容即取消）：")
    try:
        ans = input("> ").strip()
    except (EOFError, KeyboardInterrupt):
        ans = ""
    if ans == "DELETE":
        return True
    print("已取消，未做任何改动。")
    return False


def uninstall(*, app_target_cli: Path | None = None,
              library_target_cli: Path | None = None,
              desktop_dir: Path | None = None, assume_yes: bool = False,
              delete_library: bool = False) -> int:
    """卸载。产品原则：**默认只删程序，保留用户资料**。

      · 默认（交互选 1）/ ``--yes``        → 删 App + 桌面快捷方式，**保留 Library**
      · 交互选 2 / ``--delete-library --yes`` → 彻底清场（App + Library + 快捷方式 + 安装记录）
      · 彻底卸载必须二次确认：交互需逐字输入 DELETE，CLI 需显式 ``--delete-library``

    安装位置优先从**用户级安装记录**（install_state.json）反查，其次 App 内
    library_path.txt，最后回退默认目录 —— 绝不因「默认目录不存在」就误判未安装。
    纯标准库、零联网、零新依赖。
    """
    state = _read_state()
    if app_target_cli is not None:
        app_target = Path(app_target_cli).resolve()
    elif state and state.get("app_path"):
        app_target = Path(state["app_path"]).resolve()
    else:
        app_target = _default_app_target()

    # Library 解析优先级：App 内 marker（运行时真实记录）> 安装记录 > CLI > 默认。
    # ⚠ marker 优先于 CLI：marker 是**已装 App 自己记录的真实资料路径**；
    #   若让 CLI 覆盖，一次传错的 --library-target 就可能删掉无关目录 / 漏删真实资料。
    marker = _read_marker_library(app_target)
    if _uncertain_marker(app_target, marker):
        print(T("资料库位置无法确认，已中止卸载。请先启动程序核对位置。",
                "Library location is uncertain. Start Kavira and confirm the folder before uninstalling."))
        return 2
    if marker is not None:
        library_target: Path = marker
    elif state and state.get("library_path") and _state_app_target() == app_target:
        library_target = Path(state["library_path"]).resolve()
    elif library_target_cli is not None:
        library_target = Path(library_target_cli).resolve()
    else:
        library_target = _default_library_target()

    desk = Path(desktop_dir) if desktop_dir else _desktop_dir()
    lnk = desk / SHORTCUT_NAME

    app_exists = app_target.exists()
    lib_exists = library_target.exists()
    lnk_exists = lnk.exists()

    if _volume_missing(app_target):
        print(f"程序所在的盘不可用，请先接入设备后重试：{app_target}")
        return 2
    if app_exists and (not _looks_like_kavira_app(app_target)
                       or library_target.resolve().is_relative_to(app_target.resolve())):
        print(f"无法安全识别程序和资料目录，请核对后重试：{app_target}")
        return 2
    if lnk_exists and sys.platform == "win32":
        try:
            dest = _link_target(lnk)
        except OSError as exc:
            print(f"无法确认快捷方式指向，请先核对 {lnk}：{exc}")
            return 2
        if dest != (app_target / LAUNCHER_NAME).resolve():
            print(f"快捷方式指向另一处，已保留：{dest}")
            if not app_exists:
                return 2
            lnk_exists = False

    if not (app_exists or lib_exists or lnk_exists):
        print(f"[uninstall] {T('未发现已安装的 Kavira，无需卸载。', 'No Kavira installation found; nothing to uninstall.')}")
        return 0

    # --- 决定模式：keep（保留资料）/ thorough（彻底清场）/ cancel（取消）---
    if assume_yes:
        mode = "thorough" if delete_library else "keep"
    elif delete_library:
        mode = "thorough" if _prompt_delete_confirm(library_target) else "cancel"
    else:
        choice = _prompt_menu(app_target, library_target)
        if choice == 0:
            mode = "cancel"
        elif choice == 2:
            mode = "thorough" if _prompt_delete_confirm(library_target) else "cancel"
        else:
            mode = "keep"

    if mode == "cancel":
        print(f"[uninstall] {T('已取消，未做任何改动。', 'Cancelled; nothing was changed.')}")
        return 0

    # Keep the record on failure so a retry can locate the same installation.
    try:
        if app_exists:
            # Move the whole program first. A busy installation should remain intact.
            pending = app_target.with_name(app_target.name + ".uninstalling")
            if pending.exists():
                raise OSError(f"请先核对上次未清理的目录：{pending}")
            app_target.rename(pending)
            try:
                shutil.rmtree(pending)
                if pending.exists():
                    raise OSError(f"目录仍有文件：{pending}")
            except OSError:
                if pending.exists() and not app_target.exists():
                    pending.rename(app_target)
                raise
            print(f"[uninstall] {T('已删除程序：', 'Application removed: ')}{app_target}")
        if lnk_exists:
            lnk.unlink()
            print(f"[uninstall] {T('已删除快捷方式：', 'Shortcut removed: ')}{lnk}")
        if mode == "thorough" and lib_exists:
            shutil.rmtree(library_target)
            print(f"[uninstall] {T('已删除资料库：', 'Library removed: ')}{library_target}")
        if _state_app_target() == app_target:
            _state_file().unlink(missing_ok=True)
    except OSError as exc:
        print(f"卸载未完成。请安全退出 Kavira，关闭占用文件的窗口后重试。"
              f"\n程序目录：{app_target}\n详情：{exc}", file=sys.stderr)
        return 3
    if mode == "thorough":
        print(f"[uninstall] {T('已彻底卸载，并清除 Kavira 安装记录。', 'Fully uninstalled; Kavira install record cleared.')}")
    else:
        # 保留资料：清除安装记录（App 已不存在），资料库原样保留
        print(f"[uninstall] {T('程序已卸载。', 'Application uninstalled.')}\n")
        print("你的资料仍保存在：")
        print(f"  {library_target}\n")
        print("以后重新安装 Kavira 可以继续使用这些资料。")
    return 0


def install(release_root: Path, app_target: Path, library_target: Path,
           launch: bool = False, port: int = 28988, smoke: bool = False,
           desktop_dir: Path | None = None, offer: bool = False) -> int:
    release_root = Path(release_root)
    # 0) 介质完整性 —— 必须在任何写操作之前（否则可能出现「坏文件 + 半覆盖 App」）
    print("[install] 正在校验安装包，请稍候…", flush=True)
    check = verify_release(release_root)
    if not check.ok:
        fail_media(check.failures)
    for warning in check.warnings:
        print(f"[install] {T('提示：', 'Note: ')}{warning}")

    payload = release_root / "payload"
    validate_payload(payload)
    staging = _staging_dir(app_target)
    backup = _backup_dir(app_target)
    for folder in (app_target, staging, backup):
        if library_target.resolve().is_relative_to(folder.resolve()):
            fail(f"资料库不能位于程序或临时目录内，请另选程序目录：{library_target}")
    for leftover in (staging, backup):
        if leftover.exists():
            fail(f"发现上次安装的临时目录，请先核对并备份后改名，再重新安装：{leftover}")
    ensure_library(library_target)

    had_old = app_target.exists()
    try:
        # 1) staging
        print("[install] 正在复制程序文件…", flush=True)
        _copy_to_staging(payload, staging)
        if had_old:
            _retain_settings(app_target, staging)
        _write_launcher(staging, library_target)
        _verify_staging(staging)

        # 2) backup 旧 App
        if had_old:
            _move(app_target, backup)

        # 3) swap：staging → 正式 App
        try:
            _move(staging, app_target)
        except Exception:
            if had_old and backup.exists() and not app_target.exists():
                _move(backup, app_target)  # swap 失败，恢复旧 App
            raise

        # 4) 安装后 smoke（可选）
        if smoke:
            print("[install] 正在验证启动，请勿关闭窗口…", flush=True)
            rc = _post_install_smoke(app_target, library_target, port)
            if rc != 0:
                raise RuntimeError(T(f"启动验证失败（代码 {rc}），请检查运行库、端口和安装目录权限。",
                                     f"Launch check failed ({rc}). Check the runtime, ports and folder permissions."))

        # 5) 成功：清理 backup
        _rmtree(backup)
        if backup.exists():
            print(f"旧程序备份目录仍有文件，请安全退出后核对：{backup}")
        print(f"[install] {T('程序已安装到：', 'Installed to: ')}{app_target}")
        # ⚠ 资料目录**必须显式告知**：此前只打印程序路径，用户以为「装进 U 盘 = 资料
        # 也在 U 盘」，换台电脑插上才发现资料留在了上一台的 C 盘里。
        _lib_note = (T("（便携：程序与资料同盘，请安全退出后用系统弹出 U 盘）",
                       " (portable: exit Kavira and safely eject the drive before unplugging)")
                     if not str(library_target).lower().startswith(
                         str(_documents_dir()).lower()) else "")
        print(f"[install] {T('资料目录：', 'Library folder: ')}{library_target} {_lib_note}")
        # 5.5) 桌面快捷方式（P0-2）：swap 已成功才调用 → 只指正式 App；
        #      失败仅提示手动启动路径，绝不影响安装结果。
        print("[install] 正在创建桌面快捷方式…", flush=True)
        linked = create_desktop_shortcut(app_target, desktop_dir=desktop_dir)
        # 5.6) 用户级安装记录：记住真实 App / Library 位置，供重装/卸载/诊断反查。
        #      自定义安装目录时尤其关键 —— 卸载不得再假定默认目录。
        _write_state(app_target, library_target)
    except Exception as e:
        # 回滚：恢复旧 App / 首装失败清理半成品 / 绝不碰 Library
        if had_old and backup.exists():
            if app_target.exists():
                _rmtree(app_target)
            _move(backup, app_target)
        elif not had_old and app_target.exists():
            _rmtree(app_target)  # 首装失败：清理半成品，不留可误启动 App
        if staging.exists():
            _rmtree(staging)
        fail(f"安装失败，请检查程序是否已安全退出及目录是否可写：{e}", rc=3)

    # UI and launch failures must never roll back a successful installation.
    if launch:
        return _run(app_target, library_target, port, no_browser=False)
    if offer:
        _offer_launch(app_target, library_target, linked)
    return 0


def _dialog(text, flags):
    try:
        return ctypes.windll.user32.MessageBoxW(None, text, "Kavira", flags | 0x10000)
    except (AttributeError, OSError):
        return 0


def _offer_launch(app, lib, linked):
    start = str(app / LAUNCHER_NAME)
    status = T("已创建桌面快捷方式。", "Desktop shortcut created.") if linked else T(
        "未能创建桌面快捷方式，请使用下方启动文件。", "Shortcut unavailable. Use the launcher below.")
    message = T(f"安装成功。\n{status}\n\n启动文件：{start}\n资料目录：{lib}\n\n现在打开 Kavira 吗？",
                f"Installation complete.\n{status}\n\nLauncher: {start}\nLibrary: {lib}\n\nOpen Kavira now?")
    choice = _dialog(message, 0x104 | (0x40 if linked else 0x30))  # Yes/No, default No
    if not choice:
        try:
            choice = 6 if input(message + " [y/N] ").strip().lower() == "y" else 7
        except (EOFError, KeyboardInterrupt):
            return
    if choice == 6:
        try:
            os.startfile(start)
        except OSError as exc:
            note = f"启动失败，请手动打开：{start}\n{exc}"
            print(note)
            _dialog(note, 0x30)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def verify_cmd(release_root: Path, *, as_json: bool = False, deep: bool = True) -> int:
    """只读校验 U 盘发布介质。

    只读保证：不建 Library、不写 App、不联网、不落任何日志文件。
    输出**仅含相对文件路径** —— 不泄露客户目录结构。
    """
    check = verify_release(release_root, deep=deep)

    if as_json:
        print(json.dumps(check.as_dict(), ensure_ascii=False, indent=2))
        return 0 if check.ok else MEDIA_CORRUPTED_RC

    if check.ok:
        level = "SHA256 全部匹配" if deep else "仅核对文件存在和大小，未校验 SHA256"
        print(f"OK — 发布介质清单校验通过（{check.file_count} 个文件，{level}）")
        info = check.build_info or {}
        if info:
            commit = str(info.get("git_commit") or "")
            print(f"  版本 {info.get('app_version')} / 提交 {commit[:12]}"
                  f" / 平台 {info.get('platform')} / 构建 {info.get('build_time_utc')}")
        for warning in check.warnings:
            print(f"  提示：{warning}")
        return 0

    print(f"MEDIA_CORRUPTED — 发布介质校验未通过（{len(check.failures)} 项）")
    for item in check.failures[:30]:
        print(f"  - {item}")
    if len(check.failures) > 30:
        print(f"  … 其余 {len(check.failures) - 30} 项")
    print("提示：请重新获取一份完整的发布介质；本命令未改动任何文件。")
    return MEDIA_CORRUPTED_RC


def _parse(argv: list[str]):
    default_root = _default_release_root()

    ap = argparse.ArgumentParser(description="Kavira SSD 安装器（介质校验 + 事务化）")
    sub = ap.add_subparsers(dest="cmd")

    pinstall = sub.add_parser("install", help="事务化安装到 SSD")
    pinstall.add_argument("--release", default=str(default_root),
                          help="发布根目录（含 payload/ 与 RELEASE_MANIFEST.json）")
    pinstall.add_argument("--app-target", default=None,
                          help="App 安装目录（默认 LOCALAPPDATA\\Kavira\\App）")
    pinstall.add_argument("--library-target", default=None,
                          help="Library 目录（默认 文档\\Kavira-Data）")
    pinstall.add_argument("--launch", action="store_true",
                          help="安装后启动（自动开浏览器）")
    pinstall.add_argument("--verify", action="store_true", default=True,
                          help="安装后做启动验证（默认开；不可用运行时自动跳过）")
    pinstall.add_argument("--no-verify", dest="verify", action="store_false",
                          help="跳过安装后启动验证")
    pinstall.add_argument("--port", type=int, default=28988)
    pinstall.add_argument("--desktop-dir", default=None,
                          help=argparse.SUPPRESS)  # 测试注入：重定向桌面目录
    pinstall.add_argument("--lang", choices=["zh", "en"], default="zh",
                          help="安装器界面语言（默认 zh；仅影响提示文案）")

    pverify = sub.add_parser("verify", help="只读校验发布介质（不装、不改、不联网）")
    pverify.add_argument("--release", default=str(default_root),
                         help="发布根目录（含 RELEASE_MANIFEST.json）")
    pverify.add_argument("--json", action="store_true", help="输出 JSON")
    pverify.add_argument("--shallow", action="store_true",
                         help="只校验存在性与大小，跳过 SHA256（大介质快速体检）")
    pverify.add_argument("--lang", choices=["zh", "en"], default="zh",
                         help="安装器界面语言（默认 zh；仅影响提示文案）")

    prun = sub.add_parser("run", help="仅启动（需先 install）")
    prun.add_argument("--app-target", default=None)
    prun.add_argument("--library-target", default=None)
    prun.add_argument("--port", type=int, default=28988)
    prun.add_argument("--no-browser", action="store_true",
                      help="不自动打开浏览器（调试/CI）")

    puninstall = sub.add_parser(
        "uninstall", help="卸载（默认只删程序、保留资料；--delete-library 才清资料）")
    puninstall.add_argument("--app-target", default=None,
                            help="App 目录（默认读安装记录，其次 LOCALAPPDATA\\Kavira\\App）")
    puninstall.add_argument("--library-target", default=None,
                            help="Library 目录（默认读安装记录 / App 内记录 / 文档\\Kavira-Data）")
    puninstall.add_argument("--desktop-dir", default=None, help=argparse.SUPPRESS)
    puninstall.add_argument("--delete-library", dest="delete_library", action="store_true",
                            help="彻底卸载：连同 Library 一起删除（破坏性；需配 --yes 或交互确认 DELETE）")
    puninstall.add_argument("--yes", action="store_true",
                            help="非交互（自动化/测试用）。注意：--yes 单独使用**只删程序、保留资料**；"
                                 "彻底清场需再加 --delete-library")
    puninstall.add_argument("--lang", choices=["zh", "en"], default="zh",
                            help="安装器界面语言（默认 zh；仅影响提示文案）")

    args = ap.parse_args(argv)
    if args.cmd is None:
        # 双击 install.bat 不带参数 ⇒ 默认安装
        args.cmd = "install"
        args.lang = "zh"
        args.release = str(default_root)
        args.app_target = None
        args.library_target = None
        args.launch = False
        args.verify = True
        args.port = 28988
    return args


def main(argv: list[str] | None = None) -> int:
    global _LANG

    args = _parse(sys.argv[1:] if argv is None else argv)
    # 界面语言必须在任何文案输出之前设定（T() 读模块级 _LANG）
    _LANG = getattr(args, "lang", "zh")

    if args.cmd == "verify":
        return verify_cmd(Path(args.release).resolve(),
                          as_json=getattr(args, "json", False),
                          deep=not getattr(args, "shallow", False))

    if args.cmd == "uninstall":
        return uninstall(
            app_target_cli=(Path(args.app_target).resolve() if args.app_target else None),
            library_target_cli=(Path(args.library_target).resolve()
                                if args.library_target else None),
            desktop_dir=(Path(args.desktop_dir).resolve()
                         if getattr(args, "desktop_dir", None) else None),
            assume_yes=getattr(args, "yes", False),
            delete_library=getattr(args, "delete_library", False),
        )

    if args.cmd == "run":
        # 启动也按**真实安装位置**：显式 > 安装记录 > 默认（自定义安装后不得找默认目录）
        app_target = _resolve_app_target(getattr(args, "app_target", None),
                                         interactive=False)
        # marker 是这个 App **自己记下的真实资料位置**，优先于安装记录与默认值。
        library_target = (Path(args.library_target).resolve() if args.library_target
                          else (_read_marker_library(app_target)
                                or (_state_library_target() if _state_app_target() == app_target else None)
                                or _default_library_target(app_target)))
        if not args.library_target and _uncertain_marker(app_target, _read_marker_library(app_target)):
            print(T("请先双击程序目录中的 start-windows.bat 选择资料库。",
                    "Run start-windows.bat to locate your library."))
            return 2
        nb = getattr(args, "no_browser", False)
        return _run(app_target, library_target, args.port, no_browser=nb)

    release_root = Path(args.release).resolve()
    # 交互 / CLI / CI 三条入口共用同一解析：
    #   显式 --app-target → 校验后使用；否则 TTY 下可交互输入；否则**已装位置**/默认。
    app_target = _resolve_app_target(getattr(args, "app_target", None),
                                     interactive=True, release_root=release_root)
    error = _validate_app_target(app_target, release_root)
    if error:
        fail(error)
    marked = _read_marker_library(app_target)
    if not args.library_target and _uncertain_marker(app_target, marked):
        print(T("旧资料库位置不确定，请先打开程序重新选择或指定 --library-target。",
                "Confirm your existing library first or specify --library-target."))
        return 2
    prior = _prior_library(app_target)
    if not args.library_target and not marked and prior and not prior.is_dir():
        print(f"上次的资料库无法访问：{prior}。请接回原盘或恢复资料库后重试，未创建空库。")
        return 2
    library_target = (Path(args.library_target).resolve() if args.library_target
                      else (marked or prior or _default_library_target(app_target)))
    return install(
        release_root, app_target, library_target,
        launch=getattr(args, "launch", False),
        offer=_interactive_setup(),
        port=args.port,
        smoke=getattr(args, "verify", True),
        desktop_dir=(Path(args.desktop_dir).resolve()
                     if getattr(args, "desktop_dir", None) else None),
    )


def _interactive_setup():
    return (sys.platform == "win32"
            and (os.environ.get("KAVIRA_SETUP_UI") == "1"
                 or (sys.stdin is not None and sys.stdin.isatty()))
            and len(sys.argv) > 1 and sys.argv[1] in ("install", "uninstall")
            and "--yes" not in sys.argv and "--app-target" not in sys.argv)


class _SetupOutput:
    def __init__(self, stream, log):
        self.stream, self.log = stream, log
        self.tail = ""

    def write(self, text):
        self.tail = (self.tail + text)[-1200:]
        if self.log:
            try:
                self.log.write(text)
                self.log.flush()
            except OSError:
                self.log = None
        return self.stream.write(text)

    def flush(self):
        self.stream.flush()


def _entry():
    if not _interactive_setup():
        return main()
    with contextlib.ExitStack() as stack:
        try:
            log = stack.enter_context(tempfile.NamedTemporaryFile(
                mode="w", prefix="Kavira-setup-", suffix=".log", encoding="utf8", delete=False))
            print(f"安装与卸载记录：{log.name}")
        except OSError:
            log = None
        output = _SetupOutput(sys.stdout, log)
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            try:
                rc = main()
            except SystemExit as exc:
                rc = exc.code or 0
            except (Exception, KeyboardInterrupt) as exc:
                print(f"操作中止：{exc}")
                rc = 3
        if rc or sys.argv[1] == "uninstall":
            heading = f"操作未完成（代码 {rc}）" if rc else "卸载结果"
            detail = f"\n\n日志：{log.name}" if log else ""
            _dialog(heading + "\n\n" + output.tail.strip()[-640:] + detail, 0x30 if rc else 0x40)
        return rc


if __name__ == "__main__":
    raise SystemExit(_entry())
