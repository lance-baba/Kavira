r"""Collections（资料集）—— 用户对文档的组织层（durable 用户状态）。

设计依据：``docs/COLLECTIONS_ARCHITECTURE.md``（架构冻结）。
一句话：**Collections organize knowledge. Retrieval finds knowledge.**

本模块职责（**只管用户组织，不碰检索**）：

* 类目（Collection）的增 / 改 / 删；
* 文档 ↔ 类目的多对多成员关系（membership）；
* 文档的**显示标题**覆盖（只存此处，**不改** ``notes/*.md`` 文件）；
* 软删除标记（回收站）：删除 ≠ 物理删除，文件保留、可恢复。

存储：``<Library>/metadata/collections.json``（开放 JSON，原子写）。
经 ``atomic_io`` 落盘 → 断电 / 拔盘不会写出半截文件。

## 不变量（与 ADR 一致）

1. 分类不改变检索范围，回收站中的文档不参与新检索。
2. 删除类目**绝不删除文档**（只清 membership）。
3. 用户组织状态属 durable 数据，只存这里（可重建的 ``cache.db`` 不放）。
4. ``doc_id`` 由 ``chunker.doc_id_for(rel_path)`` 决定（现有最可用身份）；
   文档改名 / 移动会使成员关系失效 —— 失效项**只保留、不自动清理**。
"""
from __future__ import annotations

import json
import threading
from functools import wraps
import time
import uuid
from pathlib import Path

from . import paths
from .atomic_io import atomic_write_text
from .i18n import t

SCHEMA_VERSION = 1
STORE_NAME = "collections.json"


class StoreCorruptedError(RuntimeError):
    """``collections.json`` 存在但无法解析。"""


class CollectionNotFound(KeyError):
    """引用了不存在的类目 id。"""


def store_path() -> Path:
    """``<Library>/metadata/collections.json``。"""
    return paths.METADATA_DIR / STORE_NAME


def _empty_store() -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "collections": [],     # [{"id", "name", "created_at"}]
        "membership": {},      # {doc_id: [collection_id, ...]}  —— 多对多
        "display_titles": {},  # {doc_id: "自定义显示标题"}
        "trash": [],           # [doc_id, ...]  软删除（回收站）
    }


def _normalize(data: object) -> dict:
    """归一化 JSON，回收站结构异常时停止读取，避免已删除资料重新可见。

    只保证顶层字段齐全、类型正确；**不改写**已有条目的语义。
    """
    store = _empty_store()
    if not isinstance(data, dict):
        raise StoreCorruptedError("资料分类文件无效")
    trash = data.get("trash", [])
    if not isinstance(trash, list) or not all(isinstance(d, str) for d in trash):
        raise StoreCorruptedError("回收站记录无效")
    cols = data.get("collections")
    if isinstance(cols, list):
        store["collections"] = [
            {
                "id": str(c.get("id")),
                "name": str(c.get("name")),
                "created_at": int(c.get("created_at") or 0),
            }
            for c in cols
            if isinstance(c, dict) and c.get("id") and c.get("name")
        ]
    mem = data.get("membership")
    if isinstance(mem, dict):
        store["membership"] = {
            str(k): [str(x) for x in v]
            for k, v in mem.items()
            if isinstance(v, list)
        }
    titles = data.get("display_titles")
    if isinstance(titles, dict):
        store["display_titles"] = {str(k): str(v) for k, v in titles.items()}
    trash = data.get("trash")
    if isinstance(trash, list):
        store["trash"] = [str(x) for x in trash]
    ver = data.get("schema_version")
    if isinstance(ver, int):
        store["schema_version"] = ver
    return store


#: 内存缓存 —— store 是「每次操作都整份读写」的单文件 JSON，**必须缓存**。
#:
#: 为什么：membership 是 doc_id↔类目的多对多，10 万文档时这个 JSON 会有几十 MB。
#: 改造前每改一次分类都要「读几十 MB + 解析 + 改 + 写几十 MB」，
#: 前端每刷新一次笔记列表还会再全量读一遍。资料越多越卡，且**完全随规模劣化**。
#:
#: 失效判据用 ``(st_mtime_ns, st_size)``：任何外部改动（用户手改文件、另一进程写入）
#: 都会改变这两个值，因此不会读到过期内容。
_CACHE: dict = {"data": None, "mtime_ns": -1, "size": -1}


def _cache_valid(p: Path, st) -> bool:
    if _CACHE["data"] is None:
        return False
    return (_CACHE.get("path") == (paths.LIBRARY_GENERATION, p)
            and st.st_mtime_ns == _CACHE["mtime_ns"] and st.st_size == _CACHE["size"])


_store_lock = threading.RLock()


def _serialized(func):
    """把同一进程的读改写串起来，防止同时操作丢掉已写入的回收站标记。"""
    @wraps(func)
    def locked(*args, **kwargs):
        with _store_lock:
            return func(*args, **kwargs)
    return locked


def trash_ids() -> frozenset[str]:
    with _store_lock:
        return frozenset(load_store()["trash"])


@_serialized
def load_store() -> dict:
    """读取 store（命中内存缓存时不碰磁盘）。

    * 文件不存在 → 返回空结构（正常：新库还没建过类目）。
    * 文件存在但**无法解析** → 抛 :class:`StoreCorruptedError`
      （**不静默当空库**，否则会掩盖「用户类目丢了」这一事实）。

    ⚠ **返回的是共享对象**：改完它必须调用 :func:`save_store` 落盘，否则改动只存在于
    内存里、下次读盘就消失。所有写路径都是 ``data = load_store() … save_store(data)``
    这一对，调用方**不得**长期持有或跨请求缓存本函数的结果。
    """
    p = store_path()
    try:
        st = p.stat()
    except FileNotFoundError:
        _CACHE.update(data=None, mtime_ns=-1, size=-1)
        return _empty_store()
    except OSError as exc:
        raise StoreCorruptedError(str(exc)) from exc
    try:
        if _cache_valid(p, st):
            return _CACHE["data"]
        raw = p.read_text(encoding="utf-8")
        data = _normalize(json.loads(raw))
    except (OSError, ValueError) as exc:  # noqa: BLE001
        raise StoreCorruptedError(str(exc)) from exc
    _CACHE.update(path=(paths.LIBRARY_GENERATION, p), data=data, mtime_ns=st.st_mtime_ns, size=st.st_size)
    return data


@_serialized
def save_store(data: dict) -> None:
    """原子写回 store（同目录临时文件 → fsync → os.replace），并刷新内存缓存。"""
    text = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    p = store_path()
    try:
        atomic_write_text(p, text, newline="")
    except OSError:
        _CACHE.update(data=None, mtime_ns=-1, size=-1)
        raise
    # 写完立刻把缓存指到这份新数据：data 就是 load_store() 给的那个对象，
    # 下一次 load 命中缓存时看到的就是刚落盘的版本。
    try:
        st = p.stat()
        _CACHE.update(path=(paths.LIBRARY_GENERATION, p), data=data, mtime_ns=st.st_mtime_ns, size=st.st_size)
    except OSError:
        _CACHE.update(data=None, mtime_ns=-1, size=-1)


# --------------------------------------------------------------------------- #
# 类目 CRUD
# --------------------------------------------------------------------------- #
def list_all() -> dict:
    """返回完整 store（前端一次性拉取后本地 join / 筛选）。"""
    return load_store()


@_serialized
def create_collection(name: str) -> dict:
    name = (name or "").strip()
    if not name:
        raise ValueError(t("类目名不能为空"))
    data = load_store()
    item = {"id": uuid.uuid4().hex[:8], "name": name, "created_at": int(time.time())}
    data["collections"].append(item)
    save_store(data)
    return item


@_serialized
def rename_collection(collection_id: str, name: str) -> dict:
    name = (name or "").strip()
    if not name:
        raise ValueError(t("类目名不能为空"))
    data = load_store()
    for c in data["collections"]:
        if c["id"] == collection_id:
            c["name"] = name
            save_store(data)
            return c
    raise CollectionNotFound(collection_id)


@_serialized
def delete_collection(collection_id: str) -> None:
    """删除类目 —— **只清 membership，绝不删除任何文档**。"""
    data = load_store()
    before = len(data["collections"])
    data["collections"] = [c for c in data["collections"] if c["id"] != collection_id]
    if len(data["collections"]) == before:
        raise CollectionNotFound(collection_id)
    for doc_id, cols in list(data["membership"].items()):
        kept = [x for x in cols if x != collection_id]
        if kept:
            data["membership"][doc_id] = kept
        else:
            data["membership"].pop(doc_id, None)
    save_store(data)


# --------------------------------------------------------------------------- #
# 成员关系（多对多）
# --------------------------------------------------------------------------- #
@_serialized
def assign(doc_id: str, collection_ids: list[str]) -> dict:
    """把文档的类目集合整体设为 ``collection_ids``（去重、过滤不存在的 id）。"""
    if not doc_id:
        raise ValueError(t("缺少 doc_id"))
    data = load_store()
    valid = {c["id"] for c in data["collections"]}
    cols = [x for x in dict.fromkeys(collection_ids or []) if x in valid]
    if cols:
        data["membership"][doc_id] = cols
    else:
        data["membership"].pop(doc_id, None)
    save_store(data)
    return {"doc_id": doc_id, "collection_ids": cols}


def members_of(collection_id: str) -> list[str]:
    data = load_store()
    return [d for d, cols in data["membership"].items() if collection_id in cols]


def collections_of(doc_id: str) -> list[str]:
    return list(load_store()["membership"].get(doc_id, []))


# --------------------------------------------------------------------------- #
# 显示标题（只存此处，不改文件）
# --------------------------------------------------------------------------- #
@_serialized
def set_display_title(doc_id: str, title: str) -> str:
    if not doc_id:
        raise ValueError(t("缺少 doc_id"))
    title = (title or "").strip()
    data = load_store()
    if title:
        data["display_titles"][doc_id] = title
    else:
        data["display_titles"].pop(doc_id, None)
    save_store(data)
    return title


# --------------------------------------------------------------------------- #
# 软删除 / 回收站（删除 ≠ 物理删除）
# --------------------------------------------------------------------------- #
@_serialized
def trash_doc(doc_id: str) -> None:
    if not doc_id:
        raise ValueError(t("缺少 doc_id"))
    data = load_store()
    if doc_id not in data["trash"]:
        data["trash"].append(doc_id)
    save_store(data)


@_serialized
def restore_doc(doc_id: str) -> None:
    data = load_store()
    data["trash"] = [x for x in data["trash"] if x != doc_id]
    save_store(data)


@_serialized
def purge_doc(doc_id: str) -> None:
    """彻底抹掉一个文档在 Collections 里的**全部痕迹**（回收站的最后一站）。

    与 :func:`restore_doc` 的区别：这里是给「笔记文件已被物理删除」之后用的。
    若只移除 trash 而留下 membership / display_titles，一旦用户把同名文件重新
    导入，旧的类目归属与自定义标题会「诈尸」挂到新文档上 —— 必须一次性抹干净。
    """
    if not doc_id:
        raise ValueError(t("缺少 doc_id"))
    data = load_store()
    data["trash"] = [x for x in data["trash"] if x != doc_id]
    data["membership"].pop(doc_id, None)
    data["display_titles"].pop(doc_id, None)
    save_store(data)


def is_trashed(doc_id: str) -> bool:
    return doc_id in load_store()["trash"]
