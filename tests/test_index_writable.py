"""索引库可写性守卫（2026-11-04 实机故障回归）。

真实故障：装到另一台电脑上，**笔记能写、cache.db 写不进去**，于是
  · 启动弹 `[初始化异常] attempt to write a readonly database`；
  · 剪藏落盘成功却在界面上永远停在「导入中」。

本文件锁定四条行为：
  A. 可写目录 → 探针通过（正常路径不受影响）；
  B. cache.db 只有只读属性 → **就地自愈**，不删文件、不降级；
  C. cache.db 被 ACL 拒绝（管理员属主）→ **降级到本机索引缓存**，资料库不动；
  D. 整个资料库目录不可写 → **明确失败并给出人话原因**（绝不假装成功）；
  E. bind_index_db 必须同步 CACHE_DB / WAL / SHM 三者。

风格与 ``tests/test_pooling.py`` 一致（check / section / run_*_tests）。
所有用例只在临时目录内操作，不碰真实资料库与真实 %LOCALAPPDATA%。
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from app.core import db as db_mod      # noqa: E402
from app.core import log_util          # noqa: E402
from app.core import paths             # noqa: E402

PASS: list[str] = []
FAIL: list[str] = []
SKIP: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> bool:
    (PASS if cond else FAIL).append(name if cond else f"{name} :: {detail}")
    print(("  ✅ " if cond else "  ❌ ") + name + ("" if cond else f"  [{detail}]"))
    return cond


def section(title: str) -> None:
    print("\n-- " + title)


class _sandbox:
    """临时隔离：把 CACHE_DB 指向临时目录，把降级目录也指向临时目录。

    ⚠ 必须同时隔离 ``default_index_fallback``，否则用例会写到开发机的真实
      ``%LOCALAPPDATA%\\Kavira\\cache`` —— 那属于「测试污染真实环境」。
    """

    def __init__(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="kavira-idxguard-"))
        self.lib = self.root / "library"
        self.fb = self.root / "fallback"
        self.lib.mkdir()
        self.fb.mkdir()
        self._orig_override = paths.INDEX_DB_OVERRIDE
        self._orig_fb = db_mod.default_index_fallback

    def __enter__(self):
        paths.bind_index_db(self.lib / "cache.db")
        db_mod.default_index_fallback = lambda: self.fb
        return self

    def __exit__(self, *exc):
        db_mod.default_index_fallback = self._orig_fb
        paths.bind_index_db(self._orig_override)   # None → 回到 DATA_DIR/cache.db
        shutil.rmtree(self.root, ignore_errors=True)
        return False


def _deny_write(p: Path) -> bool:
    """用 ACL 拒绝当前用户写入（模拟「文件属主是管理员」）。返回是否成功施加。"""
    user = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    if not user or os.name != "nt":
        return False
    try:
        r = subprocess.run(["icacls", str(p), "/deny", f"{user}:(W)"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           check=False)
        return r.returncode == 0
    except OSError:
        return False


def _undo_deny(p: Path) -> None:
    user = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    if not user or os.name != "nt":
        return
    subprocess.run(["icacls", str(p), "/remove:d", user],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


def run_index_writable_tests() -> None:
    section("索引库可写性守卫")

    # ---- A. 正常目录 ----
    with _sandbox() as sb:
        ok, reason = paths.probe_writable(sb.lib)
        check("A1 可写目录探针通过", ok is True, reason)
        r = db_mod.resolve_index_db()
        check("A2 正常路径不降级（索引仍在资料库）",
              r["ok"] is True and r["relocated"] is False
              and Path(r["db_path"]) == sb.lib / "cache.db", str(r))

    # ---- B. 只读属性 → 就地自愈 ----
    with _sandbox() as sb:
        p = sb.lib / "cache.db"
        p.write_bytes(b"x" * 4096)
        os.chmod(p, stat.S_IREAD)
        r = db_mod.resolve_index_db()
        check("B1 只读 cache.db 被就地修复（不降级）",
              r["ok"] is True and r["relocated"] is False
              and r["action"] in ("repaired", "quarantined"), str(r))
        check("B2 修复后原文件仍存在（不删用户数据）", p.exists())
        try:
            with open(p, "r+b"):
                writable = True
        except OSError:
            writable = False
        check("B3 修复后主库真的可写", writable)

    # ---- C. ACL 拒绝 → 降级到本机缓存 ----
    with _sandbox() as sb:
        p = sb.lib / "cache.db"
        p.write_bytes(b"x" * 4096)
        Path(str(p) + "-wal").write_bytes(b"w" * 64)
        denied = _deny_write(p)
        try:
            if not denied:
                # 同时模拟首次写入和后续修复被拒绝。只影响 db 模块的测试文件。
                from unittest.mock import patch

                def denied_open(path, mode, *args, **kwargs):
                    if path == p and mode == "r+b":
                        raise PermissionError(13, "Access is denied")
                    return open(path, mode, *args, **kwargs)

                with patch.object(db_mod, "open", denied_open, create=True), \
                     patch.object(db_mod, "_clear_readonly_and_retry", return_value=False), \
                     patch.object(Path, "rename", side_effect=PermissionError(13, "Access is denied")):
                    r = db_mod.resolve_index_db()
            else:
                r = db_mod.resolve_index_db()
            check("C1 ACL 拒绝时降级到本机索引缓存",
                  r["ok"] is True and r["relocated"] is True
                  and Path(r["db_path"]).parent == sb.fb, str(r))
            check("C2 降级后资料库里的笔记目录未被改动",
                  sb.lib.is_dir() and p.parent == sb.lib)
            bind = paths.bind_index_db(r["db_path"])
            check("C3 bind 后 CACHE_DB/WAL/SHM 同步",
                  bind == Path(r["db_path"])
                  and str(paths.WAL_FILE) == str(bind) + "-wal"
                  and str(paths.SHM_FILE) == str(bind) + "-shm")
        finally:
            if denied:
                _undo_deny(p)

    # ---- D. 整个目录不可写 → 明确失败 ----
    with _sandbox() as sb:
        _orig_probe = paths.probe_writable
        paths.probe_writable = lambda t: (False, f"目录不可写：{t}（模拟）")
        try:
            r = db_mod.resolve_index_db()
        finally:
            paths.probe_writable = _orig_probe
        check("D1 目录不可写时返回明确失败（不假装成功）",
              r["ok"] is False and "不可写" in str(r.get("reason") or ""), str(r))
        check("D2 失败原因里带真实路径（用户可自助处理）",
              str(sb.lib) in str(r.get("reason") or ""))

    # ---- E. 日志兜底 ----
    fb = log_util._fallback_log_path()
    check("E1 日志兜底落在 App 内（资料库不可写时仍有日志）",
          str(fb).startswith(str(paths.BASE_DIR)) and fb.name == "kavira.log", str(fb))
