"""系统 / 生命周期类 API（状态、重建、安全退出）。

只处理业务，所有响应通过 Handler 的统一原语发出；不直接碰
``send_response`` / ``send_header`` / ``wfile.write``，也不做安全校验与密钥脱敏。
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from ..core.i18n import render, t
from ..core.log_util import get_logger

if TYPE_CHECKING:
    from ..server import Handler

log = get_logger()


def _rebuild_worker(h: "Handler", recreate_vec: bool = False) -> None:
    """后台重建索引（从 server.Handler 迁出）。"""
    try:
        report = h.ctx.rebuild_index(recreate_vec=recreate_vec)
        log.info("重建任务完成: %s", report)
    except Exception as exc:  # noqa: BLE001
        log.error("重建任务异常: %s", exc)


def handle_get(h: "Handler", path: str) -> bool:
    if path == "/api/index/status":
        # 剪藏 / 导入后的索引进度（后台队列 + 目录增量同步）。
        # 文案在**响应边界**才过 t()：后台线程没有请求语言上下文。
        data = h.ctx.index_status()
        pending = int(data.get("pending") or 0)
        if pending <= 0:
            message = t("索引已完成")
        elif data.get("current"):
            message = t("正在索引：{current}（剩余 {n} 个文件）",
                        current=data["current"], n=pending)
        else:
            message = t("等待索引：剩余 {n} 个文件", n=pending)
        data["message"] = message
        h._send_json({"code": 200, "message": message, "data": data})
        return True
    if path == "/api/status":
        # ?probe=1：绕过 60s 健康缓存现场重探（顶部「刷新」按钮专用）。
        # 不带 probe 时 ai_readiness 也会在缓存过期后自动重探（TTL 门控）。
        probe = h.query_flag("probe") == "1"
        data = h.ctx.status(probe=probe)
        # 启动期产出的 warnings / notes 不在请求线程里生成（那时语言未定）：
        # 固定串在这里过 t()，延后格式化对象（DeferredMsg）在这里才真正渲染成定稿。
        for _key in ("warnings", "notes"):
            if isinstance(data.get(_key), list):
                data[_key] = [render(_v) for _v in data[_key]]
        h._send_json({"code": 200, "data": data})
        return True
    return False


def handle_post(h: "Handler", path: str) -> bool:
    if path == "/api/system/rebuild-index":
        h._read_json()
        h.server.start_job("rebuild-index", _rebuild_worker, h)
        h._send_json({"code": 202, "message": t("索引全量重建任务已在后台启动")})
        return True

    if path == "/api/system/rebuild-vectors":
        h._read_json()
        h.server.start_job("rebuild-vectors", _rebuild_worker, h, recreate_vec=True)
        h._send_json({"code": 202, "message": t("向量索引重建任务已在后台启动")})
        return True

    if path == "/api/system/shutdown":
        h._read_json()
        if not h.server.drain(from_request=True):
            h._send_json({"code": 409, "message": t("正在退出，请勿拔盘")}, 409)
            return True
        try:
            report = h.ctx.shutdown()
            if report["db"] and not report["db"].get("checkpoint"):
                h._send_json({"code": 503, "message": t(
                    "未确认数据库写入完成，请勿拔盘。请关闭其他占用程序，重新打开资料库核对后再退出。"
                )}, 503)
            else:
                h._send_json({"code": 200, "message": t("资料库已关闭，请等待进程退出后使用系统安全弹出")})
        finally:
            # 客户端断开也要让服务和启动器收尾。
            h.server.request_shutdown()
        return True

    return False
