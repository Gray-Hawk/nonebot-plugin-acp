"""本地表情库的检索工具（大库超限时按需检索，不提供预览工具）。"""

from __future__ import annotations

import csv
import io

from nonebot import logger
from pydantic import BaseModel

from ...core.sticker_library import StickerLibrary


class StickerSearchResult(BaseModel):
    ok: bool
    csv: str
    total: int
    count: int
    error: str | None = None


def search_sticker_library_impl(
    query: str,
    limit: int,
    *,
    library: StickerLibrary,
) -> StickerSearchResult:
    """只返回 CSV 数据字段，绝不把库在主机上的绝对路径交给模型。"""
    try:
        rows, total = library.search(query, limit=limit)
    except Exception as exc:
        logger.warning(f"[STICKER] 检索失败: {type(exc).__name__}: {exc}")
        return StickerSearchResult(ok=False, csv="", total=0, count=0, error="library_unavailable")
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(["id", "kind", "file", "note"])
    for row in rows:
        writer.writerow([row.id, row.kind, row.file, row.note])
    return StickerSearchResult(
        ok=True,
        csv=output.getvalue(),
        total=total,
        count=len(rows),
    )
