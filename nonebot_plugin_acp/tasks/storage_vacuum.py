"""定时清理：消息日志、图片缓存、临时抓图目录和已结束的投递记录。"""

from __future__ import annotations

import os
from pathlib import Path
import time

from nonebot import logger, require

require("nonebot_plugin_apscheduler")
from nonebot_plugin_apscheduler import scheduler

from .. import mcp as _mcp  # lazy access to runtime singletons
from ..config import resolve_custom_dir
from ..core.misc_config import load_misc_config

_SCRATCH_SUBDIRS = ("web_images", "booru")
_SCRATCH_TTL_SEC = 24 * 3600
_SCRATCH_MAX_BYTES = 256 * 1024 * 1024


def vacuum_scratch_dirs(
    scratch_root: Path | None = None,
    *,
    now: float | None = None,
    ttl_sec: float = _SCRATCH_TTL_SEC,
    max_bytes: int = _SCRATCH_MAX_BYTES,
) -> tuple[int, int]:
    """清理 scratch/web_images 与 scratch/booru 中的过期和超配额文件。

    只删除常规文件，不删除子目录本身；目录不存在时静默跳过。
    返回 ``(files_deleted, bytes_evicted)``。
    """
    if scratch_root is None:
        custom = resolve_custom_dir()
        if custom is None:
            return 0, 0
        scratch_root = custom / "scratch"
    now_ts = time.time() if now is None else float(now)
    cutoff = now_ts - max(0.0, float(ttl_sec))
    limit_bytes = max(0, int(max_bytes))

    files_deleted = 0
    bytes_evicted = 0
    survivors: list[tuple[float, int, Path]] = []

    for subdir in _SCRATCH_SUBDIRS:
        target_dir = scratch_root / subdir
        if not target_dir.is_dir():
            continue
        try:
            with os.scandir(target_dir) as it:
                entries = list(it)
        except OSError:
            continue
        for entry in entries:
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            path = Path(entry.path)
            if st.st_mtime < cutoff:
                try:
                    path.unlink()
                    files_deleted += 1
                    bytes_evicted += st.st_size
                except OSError:
                    continue
            else:
                survivors.append((st.st_mtime, st.st_size, path))

    total_bytes = sum(size for _mtime, size, _path in survivors)
    if total_bytes > limit_bytes:
        survivors.sort(key=lambda item: (item[0], str(item[2])))
        for _mtime, size, path in survivors:
            if total_bytes <= limit_bytes:
                break
            try:
                path.unlink()
                files_deleted += 1
                bytes_evicted += size
                total_bytes -= size
            except OSError:
                continue

    return files_deleted, bytes_evicted


def register_storage_vacuum() -> None:
    """每小时整点过 37 分跑一次。

    错峰避开 expire_active_sessions(那个跑秒级 interval),且 :37 是个安静时段
    (与各种整点报告 / 业务监控错开)。

    注:apscheduler 的 @scheduled_job 装饰器内部已经在 add_job 时硬编码
    replace_existing=True(base.py:560 的 positional True),如果我们再传一遍
    kwarg 会撞 `multiple values for argument` —— 启动直接挂。同样不要传 `replace_existing`。
    """

    @scheduler.scheduled_job("cron", minute=37, id="acp_storage_vacuum")
    async def _vacuum() -> None:
        misc_cfg = load_misc_config()
        retention_sec = misc_cfg.storage_message_retention_days * 86400
        now = time.time()
        msg_deleted = img_bytes_evicted = deliveries_deleted = 0
        if (store := _mcp.message_store) is not None:
            msg_deleted = store.vacuum(min_ts=int((now - retention_sec) * 1000),
                                       max_rows=misc_cfg.storage_message_max_rows)
        if (cache := _mcp.image_cache) is not None:
            img_bytes_evicted = cache.evict_if_over_quota()
        if (ledger := _mcp.delivery_ledger) is not None:
            deliveries_deleted = ledger.prune_delivery_ledger(retention_sec=retention_sec, now=now)['deliveries']
        scratch_files_deleted, scratch_bytes_evicted = vacuum_scratch_dirs(now=now)
        if msg_deleted or img_bytes_evicted or deliveries_deleted or scratch_files_deleted:
            logger.info(
                f"[storage-vacuum] messages_deleted={msg_deleted} image_bytes_evicted={img_bytes_evicted} "
                f"deliveries_deleted={deliveries_deleted} scratch_files_deleted={scratch_files_deleted} "
                f"scratch_bytes_evicted={scratch_bytes_evicted}"
            )
