"""检索类 API（/api/search）。

只处理业务，响应统一走 Handler 的 ``_send_json`` 原语；不直接碰底层 HTTP 写入，
也不做安全校验 / 密钥脱敏。
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from ..core import search as search_mod

if TYPE_CHECKING:
    from ..server import Handler


def search(h: "Handler", q: dict) -> None:
    query = (q.get("q") or [""])[0]
    top_k = int((q.get("top_k") or ["5"])[0])
    model = h.ctx.embedder
    # 输入中的本地搜索不应向云端向量服务发送片段或查询词。
    if (q.get("local_only") or [""])[0] == "1" and getattr(model, "source", "") == "api":
        model = None
    res = search_mod.hybrid_search(h.ctx.db, model, query, top_k_parents=max(1, min(top_k, 50)))
    h._send_json(
        {
            "code": 200,
            "data": {
                "route": res.route,
                "counts": res.counts,
                "references": [r.__dict__ for r in res.references],
                "warnings": res.warnings,
                "related": vars(res.related) if res.related else None,
            },
        }
    )


def handle_get(h: "Handler", path: str) -> bool:
    q = h._query()
    if path == "/api/search":
        search(h, q)
        return True
    return False
