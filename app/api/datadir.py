"""资料目录（Library）类 API —— 查询位置 / 预检目标 / 执行迁移 / 轮询进度。

为什么单独成模块：资料目录是**程序（App）与用户数据（Library）的边界**，操作涉及
整棵 ``data/`` 的复制与重新挂载；它和「笔记内容」完全不是一回事（``library.py`` 管的是
后者），混在一起会让两边的失败语义互相污染。

这些接口刻意**不受激活门禁限制** —— 换一个地方放资料是用户对自己数据的基本处置权，
和 AI 问答 / 网页抓取这类「付费权益」无关。
"""
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from ..core import datadir as dd_mod
from ..core.i18n import get_lang, set_lang, t
from ..core.log_util import get_logger

if TYPE_CHECKING:
    from ..server import Handler

log = get_logger()


def handle_get(h: "Handler", path: str) -> bool:
    if path == "/api/datadir":
        info = dd_mod.library_info()
        info["busy"] = dd_mod.is_busy()
        h._send_json({"code": 200, "data": info})
        return True

    if path == "/api/datadir/progress":
        snapshot = dd_mod.progress_snapshot()
        snapshot["busy"] = snapshot["busy"] or h.server.switching_library
        h._send_json({"code": 200, "data": snapshot})
        return True

    if path == "/api/datadir/export":
        # 「U 盘会坏」的兜底：把用户资料打包成 zip 交给浏览器下载。
        res = dd_mod.export_package()
        if not res.get("ok"):
            h._send_json({"code": 500, "message": res.get("message", t("打包失败"))}, 500)
            return True
        try:
            h._send_file_stream(res["path"], "application/zip", res["name"])
        finally:
            # 临时包用完即删 —— 它落在系统临时目录，不留垃圾、更不会混进资料目录。
            try:
                Path(res["path"]).unlink(missing_ok=True)
            except OSError:
                pass
        return True
    return False


def handle_post(h: "Handler", path: str) -> bool:
    if path == "/api/datadir/precheck":
        body = h._read_json() or {}
        ck = dd_mod.precheck(str(body.get("target") or ""))
        if ck["ok"]:
            h._send_json({"code": 200, "message": t("预检通过"), "data": ck})
        else:
            # 400 而非 500：这是**用户的输入不合规**，不是服务故障。
            h._send_json({"code": 400, "message": "；".join(ck["errors"]),
                          "data": ck}, 400)
        return True

    if path == "/api/datadir/inspect":
        target = str((h._read_json() or {}).get("target") or "").strip()
        result = dd_mod.inspect_existing(target)
        if not result["ok"]:
            h._send_json({"code": 400, "message": result["message"]}, 400)
        else:
            h._send_json({"code": 200, "data": result})
        return True

    if path in ("/api/datadir/migrate", "/api/datadir/open"):
        body = h._read_json() or {}
        target = str(body.get("target") or "").strip()
        if not target:
            h._send_json({"code": 400, "message": t("请填写目标目录")}, 400)
            return True
        opening = path == "/api/datadir/open"
        identity = str(body.get("identity") or "")
        if opening and not identity:
            h._send_json({"code": 400, "message": t("请先核对资料库")}, 400)
            return True
        if dd_mod.is_busy():
            h._send_json({"code": 409, "message": t("已有迁移任务在进行中")}, 409)
            return True
        # 迁移可能持续几分钟到几十分钟（几十 GB + 机械/U 盘），**必须异步**；
        # 期间服务会短暂不可用（context 关闭再重开），前端靠 progress 轮询跟进度。
        # 迁移在后台线程跑：contextvar 不会自动继承 → 显式把语言带过去，
        # 否则进度/结果文案会固定回退中文（英文界面里中英混排）。
        lang = get_lang()

        def _migrate_worker() -> None:
            set_lang(lang)
            if opening:
                dd_mod.open_existing(target, identity)
            else:
                dd_mod.migrate(target)

        if not h.server.start_library_job(_migrate_worker):
            h._send_json({"code": 409, "message": t("其他任务正在运行，请稍后重试")}, 409)
            return True
        message = t("正在打开资料库…") if opening else t("资料迁移任务已启动，请留意进度提示")
        h._send_json({"code": 202, "message": message})
        return True
    return False
