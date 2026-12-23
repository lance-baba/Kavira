"""随程序移动的标准资料库相对安装目录定位，独立资料库保留绝对路径。"""
from __future__ import annotations

import sys
import os
from pathlib import Path


def _detect_base_dir() -> Path:
    """定位 Kavira 安装根目录。

    冻结（PyInstaller/Nuitka）场景取可执行文件所在目录；源码场景取 app/core 的上两级。
    """
    if getattr(sys, "frozen", False):  # pragma: no cover - 冻结发行版专用分支
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


BASE_DIR: Path = _detect_base_dir()

#: Library 位置标记文件名 —— 与 ``scripts/install_windows.py`` 的 ``LIBRARY_MARKER``
#: **同名同位置同一约定**（都落在 BASE_DIR 下），安装器写、Core 读、设置页改写。
#: 此前 Core **只认环境变量**，导致「应用自己在设置页改资料目录」无处落盘 ——
#: 入口批处理不在（直接跑 launcher / 托盘拉起）时，Library 就悄悄退回 App 内的 data/。
LIBRARY_MARKER_NAME = "library_path.txt"
PORTABLE_LIBRARY = "../Kavira-Data"

APP_DIR: Path = BASE_DIR / "app"
CORE_DIR: Path = APP_DIR / "core"
WEB_DIR: Path = APP_DIR / "web"
VENDOR_DIR: Path = WEB_DIR / "vendor"


def read_library_marker(base: Path | None = None) -> Path | None:
    """保留旧绝对路径。相对路径只允许安装器写入的同盘兄弟目录。"""
    base = base or BASE_DIR
    try:
        text = (base / LIBRARY_MARKER_NAME).read_text(encoding="utf-8-sig").strip()
        if text == PORTABLE_LIBRARY:
            return base.parent / "Kavira-Data"
        path = Path(text)
        if path.is_absolute() and "\x00" not in text:
            return path
    except (OSError, ValueError):
        pass
    return None


def startup_problem(base: Path) -> str:
    """只读检查。日志初始化也会建目录，因此必须在首次打开日志之前判断。"""
    if os.environ.get("KAVIRA_LIBRARY", "").strip():
        return ""  # 用户显式指定的库优先于安装标记
    marker = base / LIBRARY_MARKER_NAME
    try:
        marker.stat()
    except FileNotFoundError:
        if (base / "start-windows.bat").is_file() and (base / "runtime/pythonw.exe").is_file():
            return "安装目录缺少资料库位置记录，请重新选择已有资料库。"
        return ""
    except OSError:
        return f"无法读取资料库位置记录：{marker}"
    marked = read_library_marker(base)
    if marked is None:
        return f"资料库位置记录无效：{marker}"
    sibling = base.parent / "Kavira-Data"
    if not marked.is_dir():
        return f"未找到原资料库：{marked}\n请连接原设备或选择已有资料库。"
    if marked != sibling and marked.name.lower() == sibling.name.lower() and sibling.is_dir():
        return f"发现两个可能的资料库，请核对后选择。\n原位置：{marked}\n随行位置：{sibling}"
    return ""


def _detect_data_dir(base: Path) -> Path:
    """资料库根的解析：环境变量 → **App 内 marker** → 程序目录下 data/。

    ⚠ 这是 **App 与 Library 的边界**：环境变量 ``KAVIRA_LIBRARY`` 可把资料库
    指到任意位置（另一块盘 / 另一台电脑），程序目录即使整个删除，
    资料库仍可被新程序接管。默认值保持向后兼容（不强行搬目录）。

    Windows 启动脚本不再注入 marker，所有入口都从这里读取同一条位置记录。
    """
    env = (os.environ.get("KAVIRA_LIBRARY") or "").strip()
    if env:
        return Path(env).expanduser().resolve()
    marked = read_library_marker(base)
    if marked is not None:
        return marked.resolve()
    return (base / "data").resolve()


DATA_DIR: Path = _detect_data_dir(BASE_DIR)
# 即使路径不变，重新绑定也可能对应另一块盘。只用于进程内缓存失效。
LIBRARY_GENERATION = 0
NOTES_DIR: Path = DATA_DIR / "notes"
SNAPSHOT_DIR: Path = DATA_DIR / "snapshots"
# 原文件留存：导入的 PDF/Office 原件、剪藏的原始 HTML。
# 让笔记界面能用浏览器原生查看器还原「原版」观感，而 Markdown 只承担可检索的职责。
ORIGINALS_DIR: Path = DATA_DIR / "originals"
# 网页存档的**共享资源池**：剪藏时把 CSS/图片/字体等子资源抓下来存这里，
# 按 URL 哈希命名 → 同一站点的样式与 logo 被多篇文章共用时只存一份。
# 这样「原版预览」才能在不联网的前提下还原版式（Local-First / 零外发）。
ASSETS_DIR: Path = DATA_DIR / "assets"
# 用户组织层（Collections / 类目 / 成员关系 / 显示标题 / 回收站）——
# 属 **durable 用户状态**，绝不可只存于可重建的 cache.db。
# 见 docs/COLLECTIONS_ARCHITECTURE.md（§8 durable metadata / §9 方案 A sidecar）。
METADATA_DIR: Path = DATA_DIR / "metadata"
CACHE_DB: Path = DATA_DIR / "cache.db"
WAL_FILE: Path = DATA_DIR / "cache.db-wal"
SHM_FILE: Path = DATA_DIR / "cache.db-shm"
CHROME_PROFILE_DIR: Path = DATA_DIR / "temp_chrome_profile"

#: 索引库位置覆盖（``None`` = 用 Library 根下的 cache.db）。
#:
#: 只有一种情况会非空：Library 里的 index 文件**写不进去**（属主/ACL/只读/占用），
#: 启动器把它降级到本机 ``%LOCALAPPDATA%\Kavira\cache``。
#: 索引是可全量重建的派生物，没有任何理由因为它而让整机不可用（2026-11-04 实机）。
INDEX_DB_OVERRIDE: Path | None = None


def bind_index_db(target: Path | None) -> Path:
    """把索引库切到 ``target``（``None`` = 回到 Library 根），同步 ``-wal``/``-shm``。

    ⚠ 必须三个一起改：只改 ``CACHE_DB`` 不改侧车路径，诊断/清理/自愈都会指着旧位置。
    """
    global CACHE_DB, WAL_FILE, SHM_FILE, INDEX_DB_OVERRIDE
    INDEX_DB_OVERRIDE = Path(target) if target else None
    CACHE_DB = INDEX_DB_OVERRIDE or (DATA_DIR / "cache.db")
    WAL_FILE = Path(str(CACHE_DB) + "-wal")
    SHM_FILE = Path(str(CACHE_DB) + "-shm")
    return CACHE_DB

RUNTIME_DIR: Path = BASE_DIR / "runtime"

# --- 随包本地嵌入资源（属于 App，**不属于 Library**）---
# 可随程序重装 / 覆盖 / rollback / 从 U 盘恢复；Library 不受影响。
#
# ⚠ **不写死任何模型文件名**。资源由 `resources/embedding/artifact.json` 描述，
#   Core 只认识「id / artifact 路径 / tokenizer 路径 / 维度 / 精度 / hash」——
#   换 artifact 只需换资源目录里的字节与清单，不需要改代码
#   （此前 `ONNX_MODEL_FILE = .../bge-small-zh-q4.onnx` 把发布文件名焊死在 Core 里）。
EMBEDDING_ARTIFACT_NAME = "artifact.json"


def _detect_embedding_dir(base: Path) -> Path:
    """嵌入资源目录的解析。

    默认 ``<App>/resources/embedding``（安装态由安装器铺好）。
    ``KAVIRA_EMBEDDING_DIR`` 可覆盖：开发机指向 ``vendor/cache/embedding``，
    测试指向临时资源目录。**该目录缺失是正常状态**（未随包 / 未取件），
    由 embedder 报告 `local_onnx unavailable` 并按契约降级，不在这里偷偷创建。
    """
    env = (os.environ.get("KAVIRA_EMBEDDING_DIR") or "").strip()
    if env:
        return Path(env).expanduser().resolve()
    return (base / "resources" / "embedding").resolve()


EMBEDDING_DIR: Path = _detect_embedding_dir(BASE_DIR)
EMBEDDING_ARTIFACT_JSON: Path = EMBEDDING_DIR / EMBEDDING_ARTIFACT_NAME

def _detect_config_file(base: Path) -> Path:
    """配置文件路径；``KAVIRA_CONFIG`` 可覆盖（测试必须指向临时文件）。

    此前写死 ``BASE_DIR / "config.ini"`` 且**无任何覆盖手段**，导致
    ``tests/test_suite.py::test_no_absolute_paths``（注释声称"路径已隔离到临时目录"）
    实际 ``unlink`` 并重新生成的是**用户真实配置**（2026-10-24 踩到：974 字节的
    精简配置被 7KB 完整模板顶掉）。测试隔离必须能覆盖到这个路径。
    """
    env = (os.environ.get("KAVIRA_CONFIG") or "").strip()
    if env:
        return Path(env).expanduser().resolve()
    return base / "config.ini"


CONFIG_FILE: Path = _detect_config_file(BASE_DIR)
LOG_FILE: Path = DATA_DIR / "kavira.log"

# 相对 data/ 的展示前缀（写入 Markdown frontmatter / API 返回值时统一使用）
NOTES_REL_PREFIX = "notes"


def ensure_dirs() -> None:
    """确保运行期必需的目录存在（含曾被清理过的 data 树）。

    刻意**不**创建 ``EMBEDDING_DIR``：嵌入资源是否存在是事实信息，
    空目录会让「未随包」与「随包但文件缺失」看起来一样。
    """
    for d in (DATA_DIR, NOTES_DIR, SNAPSHOT_DIR, ORIGINALS_DIR, ASSETS_DIR, METADATA_DIR, RUNTIME_DIR):
        d.mkdir(parents=True, exist_ok=True)


def probe_writable(target: Path) -> tuple[bool, str]:
    """真实写入探针：在目录里建临时文件 → 写 → 删。

    为什么不能用 ``os.access(path, os.W_OK)``：Windows 上「只读属性」「ACL 拒绝」
    「OneDrive 按需占位」「UAC 虚拟化」都会让它给出**乐观**答案，而 SQLite 一写就抛
    ``attempt to write a readonly database``（2026-11-04 客户机实测）。只有真写一次
    才算证据。

    返回 ``(True, "")``，或 ``(False, 人类可读原因)`` —— 原因里必须带**完整路径**，
    否则用户无法自助处理。
    """
    d = Path(target)
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return False, f"目录无法创建：{d}（{exc.strerror or exc}）"
    probe = d / f".kavira-write-probe-{os.getpid()}"
    try:
        with open(probe, "w", encoding="utf-8") as f:
            f.write("ok")
        probe.unlink()
        return True, ""
    except OSError as exc:
        try:
            probe.unlink(missing_ok=True)
        except OSError:
            pass
        return False, f"目录不可写：{d}（{exc.strerror or exc}）"


def rel_to_data(p: Path) -> str:
    """把绝对路径转换成相对 ``data/`` 的 POSIX 风格路径，用于跨机器持久化。

    ⚠ **绝不返回绝对路径** —— 那会让资料库无法整盘搬移（Data Contract 第 6 条）。
    Library 根被重定向时（如恢复测试 / KAVIRA_LIBRARY），文件不在 DATA_DIR 下，
    此前 ``except ValueError`` 直接返回 ``p.as_posix()``（绝对路径），
    导致 CI 的换目录测试失败。现按优先级退回相对形式：
    data/ 相对 → notes/ 相对 → 仅文件名。
    """
    p = p.resolve()
    try:
        return p.relative_to(DATA_DIR.resolve()).as_posix()
    except ValueError:
        pass
    try:
        return "notes/" + p.relative_to(NOTES_DIR.resolve()).as_posix()
    except ValueError:
        pass
    return "notes/" + p.name


def write_library_marker(target: Path, base: Path | None = None) -> Path:
    """把 Library 新位置写进 BASE_DIR 的 marker（原子写，供下次任意入口读取）。

    返回 marker 路径。失败不吞 —— 迁移流程里「marker 没写成」必须让上层知道，
    否则会出现「数据搬走了、下次启动还读旧目录」的错位。
    """
    marker = (base or BASE_DIR) / LIBRARY_MARKER_NAME
    from .atomic_io import atomic_write_text

    base = base or BASE_DIR
    resolved = Path(target).resolve()
    text = PORTABLE_LIBRARY if resolved == base.parent / "Kavira-Data" else str(resolved)
    atomic_write_text(marker, text + "\n")
    os.environ["KAVIRA_LIBRARY"] = str(resolved)
    return marker


def library_source() -> str:
    """当前 Library 位置由哪种方式决定（诊断 / 设置页展示用，不带盘符信息）。"""
    if (os.environ.get("KAVIRA_LIBRARY") or "").strip():
        return "env"
    if read_library_marker() is not None:
        return "marker"
    return "default"


def rebind(new_library: Path) -> Path:
    """把 Library 根整组重绑到 *new_library* —— **迁移切换后免重启**的关键。

    为什么可以这样做（前提已核实）：全仓除 ``diagnostics.py`` 一处**函数内**
    ``from .paths import DATA_DIR``（每次调用都重新取值）外，其余一律以
    ``paths.X`` 属性方式访问，因此改模块属性即可全局生效；
    若将来有人图省事写成**模块级** ``from .paths import DATA_DIR``，
    那份快照会停止跟随 —— 新增导入时请沿用 ``from ..core import paths`` 写法。

    ⚠ 只负责路径常量，**不做任何 IO、不建目录、不动数据库**；
      调用顺序必须是：搬数据 → 写 marker → rebind → ensure_dirs → 重开上下文。
    """
    global DATA_DIR, NOTES_DIR, SNAPSHOT_DIR, ORIGINALS_DIR, ASSETS_DIR, LIBRARY_GENERATION
    global METADATA_DIR, CACHE_DB, WAL_FILE, SHM_FILE, CHROME_PROFILE_DIR, LOG_FILE
    DATA_DIR = Path(new_library).resolve()
    LIBRARY_GENERATION += 1
    NOTES_DIR = DATA_DIR / "notes"
    SNAPSHOT_DIR = DATA_DIR / "snapshots"
    ORIGINALS_DIR = DATA_DIR / "originals"
    ASSETS_DIR = DATA_DIR / "assets"
    METADATA_DIR = DATA_DIR / "metadata"
    # 换库后由 boot 重新探测，绝不沿用上一个库的本机索引。
    bind_index_db(None)
    CHROME_PROFILE_DIR = DATA_DIR / "temp_chrome_profile"
    LOG_FILE = DATA_DIR / "kavira.log"
    return DATA_DIR


def abs_from_data(rel: str) -> Path:
    """把 ``notes/xxx.md`` 之类的相对路径还原成本机绝对路径。"""
    rel = rel.replace("\\", "/").lstrip("/")
    if rel.startswith("data/"):
        rel = rel[5:]
    return (DATA_DIR / rel).resolve()
