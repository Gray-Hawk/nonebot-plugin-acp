"""Read-only projections into the existing MemoryIngestor, not a transcript ledger."""
from dataclasses import dataclass
from hashlib import sha256
import re
from typing import Callable

from .ingest import IngestError, SummaryPage, SummaryPageItem, structural_filter
from .models import FactSource
from ..core.delivery_ledger import make_scope_key


@dataclass(frozen=True)
class CurrentSource:
    source: object
    current: Callable[[], bool]

    def require_current(self):
        if not self.current():
            raise IngestError('retired_source')
        if inner := getattr(self.source, 'require_current', None):
            inner()

    async def fetch(self, **kwargs):
        self.require_current()
        page = await self.source.fetch(**kwargs)
        self.require_current()
        return page


@dataclass(frozen=True)
class CapturedRows:
    key: str
    rows: tuple[SummaryPageItem, ...]

    async def fetch(self, *, session_key, after_id, limit):
        if session_key != self.key:
            raise IngestError('source_mismatch')
        remaining = [row for row in self.rows if row.row_id > after_id]
        page = tuple(remaining[:limit])
        return SummaryPage(page, len(remaining) > len(page), page[-1].row_id if page else after_id)


MEMORY_BATCH_THRESHOLD = 300
MEMORY_BATCH_MAX_CHARS = 12000
_MEDIA_ONLY_PLACEHOLDER_RE = re.compile(r'\[(?:表情包|图片|语音|视频|文件)\]')


def extractable_message_body(content: str) -> str:
    """滤除结构包装与纯媒体占位；无实质文本时返回空串。"""
    if not content:
        return ''
    body = structural_filter(content).text.strip()
    if not body:
        return ''
    if not _MEDIA_ONLY_PLACEHOLDER_RE.sub('', body).strip():
        return ''
    return body


def _is_ignored_memory_sender(
    adapter: str,
    group_id: str | None,
    user_id: str | None,
    is_bot: bool,
) -> bool:
    """黑名单账号与已知其他 bot 的发言不送入长期记忆抽取（机器人自身发言不受限）。"""
    if is_bot:
        return False
    uid = str(user_id or "").strip()
    if not uid:
        return False
    try:
        from ..core import user_lists

        return (
            user_lists.is_blacklisted(adapter, group_id, uid)
            or user_lists.is_known_bot(adapter, uid)
        )
    except Exception:  # noqa: BLE001 - 离线/无运行态配置时保守不拦截
        return False


def scope_batch_rows(
    store,
    *,
    key: str,
    adapter: str,
    is_private: bool,
    user_id: str,
    group_id: str | None,
    after_id: int = 0,
    upto_id: int | None = None,
    max_chars: int = MEMORY_BATCH_MAX_CHARS,
    limit: int = 1000,
) -> tuple[CapturedRows | None, int | None, int]:
    """把本 scope 在 after_id 之后的新消息聚合成有界摘要批次。

    返回 ``(source, max_row_id, raw_count)``：
    - ``raw_count``：剔除黑名单与已知 bot 后的有效原始行数；
    - ``max_row_id``：本批覆盖的最大 m:id（含跳过纯表情／黑名单／已知 bot 行的推进水位）；
    - ``source``：可喂给 ``MemoryIngestor`` 的聚合摘要块，无有效正文时为 None。
    """
    if store is None:
        return None, None, 0
    rows = store.get_scope_rows_after(
        adapter,
        None if is_private else group_id,
        owner_user_id=user_id if is_private else None,
        after_id=after_id,
        upto_id=upto_id,
        limit=limit,
    )
    if not rows:
        return None, None, 0
    max_row_id = rows[-1][0]
    scope_group = None if is_private else group_id
    items: list[SummaryPageItem] = []
    buf: list[str] = []
    buf_chars = 0
    last_mid = after_id
    kept_raw = 0
    for mid, uid, content, is_bot in rows:
        if _is_ignored_memory_sender(adapter, scope_group, uid, bool(is_bot)):
            continue
        kept_raw += 1
        body = extractable_message_body(content)
        if not body:
            continue
        role = 'bot' if is_bot else 'human'
        speaker = f' u:{uid}' if uid else ''
        line = f'm:{mid} {role}{speaker}: {body}'
        if buf and buf_chars + len(line) + 1 > max_chars:
            items.append(SummaryPageItem(last_mid, key, '\n'.join(buf)))
            buf = []
            buf_chars = 0
        buf.append(line)
        buf_chars += len(line) + 1
        last_mid = mid
    if buf:
        # 末块 row_id 对齐本批 max_row_id，确保纯表情或跳过尾巴也一并推进游标。
        items.append(SummaryPageItem(max_row_id, key, '\n'.join(buf)))
    source = CapturedRows(key, tuple(items)) if items else None
    return source, max_row_id, kept_raw


def committed_rows(store, key, scope, message_id):
    if store is None or not isinstance(message_id, str) or not re.fullmatch(r'm:[1-9][0-9]{0,18}(?:,[1-9][0-9]{0,18}){0,127}', message_id):
        return None
    ids = sorted(set(map(int, message_id[2:].split(','))))
    if ids[-1] >= 2**63:
        return None
    targets = store.get_message_targets(ids)
    rows = []
    for mid in ids:
        if mid not in targets:
            return None
        adapter, group, user = targets[mid]
        if make_scope_key(adapter, group is None, user, group) != scope:
            return None
        if _is_ignored_memory_sender(adapter, group, user, False):
            continue
        content = store.get_content(mid)
        if content and (body := structural_filter(content).text).strip():
            rows.append(SummaryPageItem(mid, key, f'm:{mid} {body}'))
    return CapturedRows(key, tuple(rows)) if rows else None


def compaction_rows(sid, cid, content):
    # Agent-owned opaque IDs are not numeric cursor positions. Namespace each
    # entity and use a fixed row slot; replay then deduplicates in SQLite.
    identity = sha256(repr((sid, cid)).encode('utf-8', errors='surrogatepass')).hexdigest()
    key = f'acp-v2:{identity}'
    return key, CapturedRows(key, (SummaryPageItem(1, key, content),))


_SOURCE_CATALOG_BATCH_SIZE = 500


def source_catalog(store, refs, scope):
    """A token printed by the model is not proof that the NB message exists."""
    ids = {int(ref[2:]): ref for ref in refs if re.fullmatch(r'm:[1-9][0-9]{0,18}', ref)}
    ids = {mid: ref for mid, ref in ids.items() if mid < 2**63}
    if store is None or not ids:
        return {}
    id_list = list(ids)
    catalog = {}
    for start in range(0, len(id_list), _SOURCE_CATALOG_BATCH_SIZE):
        batch = id_list[start : start + _SOURCE_CATALOG_BATCH_SIZE]
        targets = store.get_message_targets(batch)
        for mid, (adapter, group, user) in targets.items():
            if mid in ids and make_scope_key(adapter, group is None, user, group) == scope:
                catalog[ids[mid]] = FactSource(
                    message_id=ids[mid],
                    scope=scope,
                    speaker_id=str(user) if user else None,
                )
    return catalog
