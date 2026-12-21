"""nb-acp 全屏 TUI 的独立“记忆管理”模块（向量记忆 + 全局绰号别名表）。

设计原则：
- 独立于 ``setup_tui.py``，避免配置主文件膨胀与耦合；复用其既有弹窗与 ``_Entry`` 契约；
- 优先通过 ``<cfg_dir>/memory/long_term/admin.sock`` 与运行中的 NoneBot 通信（单写者，
  SQLite 与 Qdrant 实时同步）；
- NoneBot 未运行时自动降级为离线模式：支持只读浏览向量事实、并安全读写纯 SQLite 的
  ``user_profiles`` / ``user_aliases`` 绰号表；向量库变更与重建索引则明确提示需在线执行。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from .aliases import MAX_ALIAS_CHARS, normalize_alias, normalize_user_id
from .cli import (
    ADMIN_SOCKET_RELATIVE,
    MissingDependency,
    RemoteError,
    ServiceUnavailable,
    _probe_socket,
    _request,
)
from .models import AliasStatus, FactKind
from .store import MemoryStore

__all__ = [
    "MemoryBackendError",
    "MemoryTuiBackend",
    "MemoryTuiController",
]

_FACTS_PAGE_SIZE = 30
_STATUS_LABELS = {
    "active": "活跃",
    "quarantined": "已隔离",
    "retracted": "已撤回",
}
_ALIAS_STATUS_LABELS = {
    "active": "已生效",
    "candidate": "待审核",
    "rejected": "已拉黑",
}
_KIND_OPTIONS = [
    ("人物信息（person）", FactKind.PERSON.value),
    ("个人偏好（preference）", FactKind.PREFERENCE.value),
    ("群聊事件（group_event）", FactKind.GROUP_EVENT.value),
    ("决定／约定（decision）", FactKind.DECISION.value),
    ("语录（quote）", FactKind.QUOTE.value),
]


class MemoryBackendError(RuntimeError):
    """TUI 展示用的可读错误信息。"""


def _fmt_ts(ts: Any) -> str:
    if not ts:
        return "—"
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError):
        return str(ts)


def _short_scope(scope: str) -> str:
    parts = str(scope or "").split(":", 2)
    if len(parts) == 3:
        kind = "群" if parts[1] == "group" else ("私聊" if parts[1] == "private" else parts[1])
        return f"{kind}:{parts[2]}"
    return str(scope or "—")


def _truncate(text: str, limit: int = 34) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[: limit - 1] + "…"


class MemoryTuiBackend:
    """记忆管理后端适配器：在线走 admin.sock，离线安全访问本地 facts.db。"""

    def __init__(self, cfg_dir: Path) -> None:
        self.cfg_dir = Path(cfg_dir)

    @property
    def data_dir(self) -> Path:
        return self.cfg_dir / "memory" / "long_term"

    @property
    def socket_path(self) -> Path:
        return self.cfg_dir / ADMIN_SOCKET_RELATIVE

    @property
    def db_path(self) -> Path:
        return self.data_dir / "facts.db"

    def mode(self) -> str:
        """返回 ``online`` | ``offline`` | ``missing``。"""
        try:
            _probe_socket(self.socket_path)
            return "online"
        except ServiceUnavailable:
            pass
        return "offline" if self.db_path.is_file() else "missing"

    def _call_online(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> Any:
        try:
            return _request(method, path, socket_path=self.socket_path, payload=payload, timeout=timeout)
        except (ServiceUnavailable, MissingDependency, RemoteError) as exc:
            raise MemoryBackendError(str(exc)) from exc

    def _open_store(self, *, create: bool = False) -> MemoryStore:
        if not create and not self.db_path.is_file():
            raise MemoryBackendError(f"尚未发现长期记忆库：{self.db_path}")
        return MemoryStore(self.db_path)

    # ---- 只读／双模式接口 ----

    def status(self) -> dict[str, Any]:
        mode = self.mode()
        if mode == "online":
            data = self._call_online("GET", "/v1/status")
            data["_mode"] = "online"
            return data
        if mode == "missing":
            return {
                "_mode": "missing",
                "facts": {"total": 0, "active": 0, "quarantined": 0, "retracted": 0, "indexed": 0},
                "aliases": {"profiles": 0, "active": 0, "candidate": 0, "rejected": 0},
                "jobs": {"pending": 0, "failed": 0},
                "scopes": [],
            }
        store = self._open_store()
        try:
            st = store.stats()
            ast = store.alias_stats()
            return {
                "_mode": "offline",
                "facts": {
                    "total": st.active + st.quarantined + st.retracted,
                    "active": st.active,
                    "quarantined": st.quarantined,
                    "retracted": st.retracted,
                    "indexed": st.indexed,
                },
                "aliases": {
                    "profiles": ast.profiles,
                    "active": ast.active,
                    "candidate": ast.candidate,
                    "rejected": ast.rejected,
                },
                "jobs": {"pending": st.pending_jobs, "failed": 0},
                "scopes": store.list_scopes(),
            }
        finally:
            store.close()

    def list_facts(
        self,
        *,
        scope: str | None = None,
        status: str | None = None,
        query: str | None = None,
        limit: int = _FACTS_PAGE_SIZE,
        offset: int = 0,
    ) -> dict[str, Any]:
        mode = self.mode()
        if mode == "online":
            params: dict[str, Any] = {"limit": limit, "offset": offset}
            if scope:
                params["scope"] = scope
            if status:
                params["status"] = status
            if query:
                params["q"] = query
            return self._call_online("GET", f"/v1/facts?{urlencode(params)}")
        if mode == "missing":
            return {"items": [], "total": 0, "scopes": []}
        store = self._open_store()
        try:
            facts, total = store.list_facts_page(
                scope=scope, status=status, query=query, limit=limit, offset=offset
            )
            return {
                "items": [
                    {
                        "fact_id": f.fact_id,
                        "scope": f.scope,
                        "subject_id": f.subject_id,
                        "kind": f.kind.value,
                        "text": f.text,
                        "confidence": f.confidence,
                        "status": f.status.value,
                        "status_reason": f.status_reason,
                        "visibility": f.visibility,
                        "revision": f.revision,
                        "indexed_at": f.indexed_at,
                        "created_at": f.created_at,
                        "updated_at": f.updated_at,
                        "recall_count": f.recall_count,
                    }
                    for f in facts
                ],
                "total": total,
                "scopes": store.list_scopes(),
            }
        finally:
            store.close()

    def show_fact(self, fact_id: str) -> dict[str, Any]:
        if self.mode() == "online":
            return self._call_online("GET", f"/v1/facts/{fact_id}")
        store = self._open_store()
        try:
            fact = store.get_fact(fact_id)
            if fact is None:
                raise MemoryBackendError(f"未找到事实：{fact_id}")
            sources = store.sources_for(fact_id)
            return {
                "fact": {
                    "fact_id": fact.fact_id,
                    "text": fact.text,
                    "scope": fact.scope,
                    "subject_id": fact.subject_id,
                    "kind": fact.kind.value,
                    "confidence": fact.confidence,
                    "status": fact.status.value,
                    "status_reason": fact.status_reason,
                    "visibility": fact.visibility,
                    "revision": fact.revision,
                    "indexed_at": fact.indexed_at,
                    "superseded_by": fact.superseded_by,
                },
                "sources": [
                    {
                        "message_id": s.message_id,
                        "scope": s.scope,
                        "speaker_id": s.speaker_id,
                        "quoted_text": s.quoted_text,
                        "source_kind": s.source_kind,
                    }
                    for s in sources
                ],
                "index": {
                    "state": "indexed" if fact.indexed_at else "pending",
                    "version": fact.embedding_fingerprint,
                },
            }
        finally:
            store.close()

    def list_aliases(
        self,
        *,
        user_id: str | None = None,
        status: str | None = None,
        query: str | None = None,
    ) -> dict[str, Any]:
        mode = self.mode()
        if mode == "online":
            params: dict[str, Any] = {}
            if user_id:
                params["user_id"] = user_id
            if status:
                params["status"] = status
            if query:
                params["q"] = query
            qs = f"?{urlencode(params)}" if params else ""
            return self._call_online("GET", f"/v1/aliases{qs}")
        if mode == "missing":
            return {
                "profiles": [],
                "aliases": [],
                "stats": {"profiles": 0, "active": 0, "candidate": 0, "rejected": 0},
            }
        store = self._open_store()
        try:
            profiles = (
                [p]
                if user_id and (p := store.get_user_profile(user_id)) is not None
                else ([] if user_id else store.list_user_profiles(query=query, limit=300))
            )
            aliases = store.list_aliases(user_id=user_id, status=status, query=query, limit=500)
            st = store.alias_stats()
            return {
                "profiles": [
                    {
                        "user_id": p.user_id,
                        "primary_name": p.primary_name,
                        "locked": p.locked,
                        "note": p.note,
                        "updated_at": p.updated_at,
                    }
                    for p in profiles
                ],
                "aliases": [
                    {
                        "user_id": a.user_id,
                        "alias": a.alias,
                        "alias_norm": a.alias_norm,
                        "status": a.status.value,
                        "source": a.source,
                        "locked": a.locked,
                        "confidence": a.confidence,
                        "hit_count": a.hit_count,
                        "window_keys": list(a.window_keys),
                        "source_groups": list(a.source_groups),
                        "evidence_refs": list(a.evidence_refs),
                        "reject_reason": a.reject_reason,
                        "updated_at": a.updated_at,
                    }
                    for a in aliases
                ],
                "stats": {
                    "profiles": st.profiles,
                    "active": st.active,
                    "candidate": st.candidate,
                    "rejected": st.rejected,
                },
            }
        finally:
            store.close()

    # ---- 向量事实写操作（要求在线，防止 SQLite 与 Qdrant 失步） ----

    def _require_online(self, action_label: str) -> None:
        if self.mode() != "online":
            raise MemoryBackendError(
                f"NoneBot 未运行或管理接口不可达，无法离线执行“{action_label}”（避免 SQLite 与向量索引失步）。"
                "请启动 NoneBot 后再试。"
            )

    def create_fact(
        self, *, scope: str, kind: str, text: str, subject_id: str | None = None, visibility: str = "private"
    ) -> dict[str, Any]:
        self._require_online("新增向量事实")
        return self._call_online(
            "POST",
            "/v1/facts",
            payload={
                "scope": scope,
                "kind": kind,
                "text": text,
                "subject_id": subject_id or None,
                "visibility": visibility,
            },
        )

    def correct_fact(self, fact_id: str, *, text: str, sources: list[dict[str, Any]]) -> dict[str, Any]:
        self._require_online("纠正事实")
        return self._call_online(
            "POST",
            f"/v1/facts/{fact_id}/correct",
            payload={"text": text, "sources": sources},
        )

    def retract_fact(self, fact_id: str, *, reason: str = "manual_tui") -> dict[str, Any]:
        self._require_online("撤回事实")
        return self._call_online("POST", f"/v1/facts/{fact_id}/retract", payload={"reason": reason})

    def delete_fact(self, fact_id: str) -> dict[str, Any]:
        self._require_online("删除事实")
        return self._call_online("POST", f"/v1/facts/{fact_id}/delete", payload={"confirm": True})

    def reindex(self) -> dict[str, Any]:
        self._require_online("重建向量索引")
        return self._call_online("POST", "/v1/reindex", payload={"confirm": True}, timeout=120.0)

    # ---- 绰号与别名表写操作（在线走 admin.sock，离线安全直写 SQLite） ----

    def upsert_user_profile(
        self, user_id: str, *, primary_name: str | None = None, locked: bool | None = None, note: str | None = None
    ) -> dict[str, Any]:
        if self.mode() == "online":
            payload: dict[str, Any] = {"user_id": user_id}
            if primary_name is not None:
                payload["primary_name"] = primary_name
            if locked is not None:
                payload["locked"] = locked
            if note is not None:
                payload["note"] = note
            return self._call_online("POST", "/v1/aliases/profile", payload=payload)
        store = self._open_store(create=True)
        try:
            p = store.upsert_user_profile(
                user_id, primary_name=primary_name, locked=locked, note=note, force=True
            )
            return {
                "user_id": p.user_id,
                "primary_name": p.primary_name,
                "locked": p.locked,
                "note": p.note,
            }
        finally:
            store.close()

    def delete_user_profile(self, user_id: str) -> dict[str, Any]:
        if self.mode() == "online":
            return self._call_online(
                "POST", "/v1/aliases/profile/delete", payload={"user_id": user_id, "confirm": True}
            )
        store = self._open_store()
        try:
            deleted = store.delete_user_profile(user_id)
            return {"user_id": normalize_user_id(user_id), "deleted": deleted}
        finally:
            store.close()

    def set_alias(
        self,
        user_id: str,
        alias: str,
        *,
        status: str = AliasStatus.ACTIVE.value,
        locked: bool = True,
        confidence: str | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        if self.mode() == "online":
            payload: dict[str, Any] = {
                "user_id": user_id,
                "alias": alias,
                "status": status,
                "locked": locked,
                "reason": reason,
            }
            if confidence is not None:
                payload["confidence"] = confidence
            return self._call_online("POST", "/v1/aliases", payload=payload)
        store = self._open_store(create=True)
        try:
            rec = store.set_alias_manual(
                user_id, alias, status=status, locked=locked, confidence=confidence, reason=reason
            )
            return {
                "user_id": rec.user_id,
                "alias": rec.alias,
                "status": rec.status.value,
                "locked": rec.locked,
                "confidence": rec.confidence,
            }
        finally:
            store.close()

    def delete_alias(self, user_id: str, alias: str) -> dict[str, Any]:
        if self.mode() == "online":
            return self._call_online(
                "POST", "/v1/aliases/delete", payload={"user_id": user_id, "alias": alias, "confirm": True}
            )
        store = self._open_store()
        try:
            deleted = store.delete_alias(user_id, alias)
            return {"user_id": normalize_user_id(user_id), "alias": alias, "deleted": deleted}
        finally:
            store.close()


@dataclass
class _FilterState:
    facts_scope: str = ""
    facts_status: str = "active"
    facts_query: str = ""
    facts_offset: int = 0
    aliases_status: str = ""
    aliases_query: str = ""


class MemoryTuiController:
    """挂载到 SetupTuiApp 的“记忆管理”控制器：集中管理筛选状态、条目构建与弹窗动作。"""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.state = _FilterState()

    @property
    def backend(self) -> MemoryTuiBackend:
        return MemoryTuiBackend(self.app.cfg_dir)

    def reset_for_instance_switch(self) -> None:
        self.state = _FilterState()

    # ---- UI 辅助引用（延迟导入，避免循环依赖） ----

    @staticmethod
    def _ui():
        from .. import setup_tui as st

        return st

    # ---- 路由条目构建 ----

    def build_tab_entries(self) -> tuple[str, list[Any]]:
        st = self._ui()
        _Entry = st._Entry
        meta = st._fmt_meta_rows
        be = self.backend
        try:
            snap = be.status()
        except MemoryBackendError as exc:
            return "记忆管理", [
                _Entry("info", "状态读取失败", _truncate(str(exc), 40), "val-off", meta([("错误", str(exc))]), str(exc)),
                _Entry("action", "重试刷新", "", "val-norm", meta([("操作", "刷新")]), "重新检测管理接口与本地数据库。", "mem_act:refresh"),
            ]

        mode = snap.get("_mode", "offline")
        mode_lbl, mode_cls = {
            "online": ("在线（admin.sock）", "val-on"),
            "offline": ("离线（本地 facts.db）", "val-norm"),
            "missing": ("未初始化", "val-muted"),
        }.get(mode, (mode, "val-muted"))
        facts = snap.get("facts") or {}
        aliases = snap.get("aliases") or {}
        jobs = snap.get("jobs") or {}

        rows = [
            _Entry("info", "连接模式", mode_lbl, mode_cls),
            _Entry("info", "记忆目录", str(be.data_dir), "val-muted"),
            _Entry(
                "info",
                "向量记忆统计",
                f"活跃 {facts.get('active', 0)} · 隔离 {facts.get('quarantined', 0)} · 撤回 {facts.get('retracted', 0)}",
                "val-norm",
            ),
            _Entry(
                "info",
                "索引与任务",
                f"已索引 {facts.get('indexed', 0)} · 待处理任务 {jobs.get('pending', 0)}",
                "val-muted",
            ),
            _Entry(
                "info",
                "绰号与别名表",
                f"主名 {aliases.get('profiles', 0)} · 生效 {aliases.get('active', 0)} · 候选 {aliases.get('candidate', 0)} · 拉黑 {aliases.get('rejected', 0)}",
                "val-norm",
            ),
            _Entry("sep", "管理入口（Enter 进入）"),
            _Entry(
                "sub",
                "▸ 向量记忆检索与管理",
                f"{facts.get('total', 0)} 条",
                "val-norm",
                meta([("模块", "向量记忆"), ("模式", mode_lbl)]),
                "按逻辑域、状态或关键词浏览向量记忆；在线模式下支持新增、纠正、撤回与删除事实。",
                ("mem:facts", "记忆管理 / 向量记忆"),
            ),
            _Entry(
                "sub",
                "▸ 绰号与别名表管理",
                f"{aliases.get('active', 0)} 生效 / {aliases.get('candidate', 0)} 候选",
                "val-norm",
                meta([("模块", "全局绰号表"), ("存储", "facts.db")]),
                "管理全局用户展示主名与多别名：审核自动抽取的候选词、锁定人工定稿、拉黑或删除错误绰号。",
                ("mem:aliases", "记忆管理 / 绰号与别名表"),
            ),
            _Entry("sep", "维护操作"),
            _Entry(
                "action",
                "刷新记忆状态",
                "",
                "val-norm",
                meta([("操作", "刷新")]),
                "重新探活 admin.sock 并刷新记忆统计。",
                "mem_act:refresh",
            ),
            _Entry(
                "action",
                "全量重建向量索引（在线）",
                "在线" if mode == "online" else "需启动 NB",
                "val-norm" if mode == "online" else "val-muted",
                meta([("操作", "全量重建索引"), ("前提", "NoneBot 运行中")]),
                "从 SQLite 权威库全量重新嵌入并切换向量索引版本，不丢失任何域的数据。",
                "mem_act:reindex",
            ),
        ]
        return "记忆管理", rows

    def build_route_entries(self, route: str, heading: str) -> tuple[str, list[Any]]:
        if route == "mem:facts":
            return heading, self._build_facts_entries()
        if route.startswith("mem:fact_detail:"):
            return heading, self._build_fact_detail_entries(route[len("mem:fact_detail:"):])
        if route == "mem:aliases":
            return heading, self._build_aliases_entries()
        if route.startswith("mem:alias_user:"):
            return heading, self._build_alias_user_entries(route[len("mem:alias_user:"):])
        return heading, []

    def _build_facts_entries(self) -> list[Any]:
        st = self._ui()
        _Entry = st._Entry
        meta = st._fmt_meta_rows
        s = self.state
        try:
            data = self.backend.list_facts(
                scope=s.facts_scope or None,
                status=s.facts_status or None,
                query=s.facts_query or None,
                limit=_FACTS_PAGE_SIZE,
                offset=s.facts_offset,
            )
        except MemoryBackendError as exc:
            return [_Entry("info", "读取失败", _truncate(str(exc), 36), "val-off", "", str(exc))]

        items = data.get("items") or []
        total = int(data.get("total") or 0)
        scope_disp = _short_scope(s.facts_scope) if s.facts_scope else "全部域"
        status_disp = _STATUS_LABELS.get(s.facts_status, "全部状态") if s.facts_status else "全部状态"
        query_disp = s.facts_query or "（无）"

        rows = [
            _Entry(
                "action",
                "搜索关键词",
                query_disp,
                "val-norm" if s.facts_query else "val-muted",
                meta([("筛选", "关键词"), ("当前", query_disp)]),
                "按正文、subject_id 或 fact_id 子串筛选；留空清除筛选。",
                "mem_act:facts_search",
            ),
            _Entry(
                "action",
                "筛选逻辑域",
                scope_disp,
                "val-norm" if s.facts_scope else "val-muted",
                meta([("筛选", "scope"), ("当前", s.facts_scope or "全部")]),
                "按群聊／私聊逻辑域筛选向量记忆。",
                "mem_act:facts_scope",
            ),
            _Entry(
                "action",
                "筛选状态",
                status_disp,
                "val-norm",
                meta([("筛选", "状态"), ("当前", status_disp)]),
                "在活跃（active）、隔离（quarantined）、已撤回（retracted）与全部之间切换。",
                "mem_act:facts_status",
            ),
            _Entry(
                "action",
                "+ 新增一条向量事实（在线）",
                "",
                "val-on",
                meta([("操作", "新增事实"), ("前提", "NoneBot 运行中")]),
                "手工向指定逻辑域写入一条原子事实并立刻触发向量嵌入。",
                "mem_act:facts_create",
            ),
            _Entry("sep", f"事实列表（共 {total} 条，显示 {s.facts_offset + 1}..{s.facts_offset + len(items)}；Enter 查看，Del 删除）"),
        ]

        if not items:
            rows.append(_Entry("info", "（无匹配记录）", "", "val-muted"))
        else:
            for item in items:
                fid = str(item.get("fact_id") or "")
                fstatus = str(item.get("status") or "")
                badge = _STATUS_LABELS.get(fstatus, fstatus)
                fscope = str(item.get("scope") or "")
                ftext = str(item.get("text") or "")
                h_meta = meta([
                    ("ID", fid),
                    ("逻辑域", fscope),
                    ("状态", f"{badge} ({fstatus})"),
                    ("类型／可见性", f"{item.get('kind', '')} / {item.get('visibility', 'private')}"),
                    ("主体", str(item.get("subject_id") or "（群级／无）")),
                    ("更新时间", _fmt_ts(item.get("updated_at"))),
                ])
                rows.append(
                    _Entry(
                        "mem_fact",
                        f"▸ [{badge}] {_truncate(ftext, 32)}",
                        _short_scope(fscope),
                        "val-norm" if fstatus == "active" else "val-muted",
                        h_meta,
                        ftext,
                        fid,
                    )
                )

        if s.facts_offset > 0 or s.facts_offset + len(items) < total:
            rows.append(_Entry("sep", "翻页"))
            if s.facts_offset > 0:
                rows.append(_Entry("action", "← 上一页", "", "val-norm", "", "返回上一页事实列表。", "mem_act:facts_prev"))
            if s.facts_offset + len(items) < total:
                rows.append(_Entry("action", "→ 下一页", "", "val-norm", "", "查看下一页事实列表。", "mem_act:facts_next"))
        return rows

    def _build_fact_detail_entries(self, fact_id: str) -> list[Any]:
        st = self._ui()
        _Entry = st._Entry
        meta = st._fmt_meta_rows
        try:
            data = self.backend.show_fact(fact_id)
        except MemoryBackendError as exc:
            return [_Entry("info", "读取失败", _truncate(str(exc), 36), "val-off", "", str(exc))]
        fact = data.get("fact") or {}
        sources = data.get("sources") or []
        idx_info = data.get("index") or {}
        src_text = "、".join(str(s.get("message_id") or "") for s in sources) or "（无）"
        full_body = str(fact.get("text") or "")
        detail_meta = meta([
            ("ID", str(fact.get("fact_id") or fact_id)),
            ("逻辑域", str(fact.get("scope") or "")),
            ("状态", str(fact.get("status") or "")),
            ("类型", str(fact.get("kind") or "")),
            ("主体", str(fact.get("subject_id") or "无")),
            ("索引", str(idx_info.get("state") or "")),
            ("来源", src_text),
        ])
        rows = [
            _Entry("info", "逻辑域", str(fact.get("scope") or ""), "val-muted", detail_meta, full_body),
            _Entry("info", "状态／修订", f"{fact.get('status', '')} · rev {fact.get('revision', 1)}", "val-norm", detail_meta, full_body),
            _Entry("info", "主体／类型", f"{fact.get('subject_id') or '无'} · {fact.get('kind', '')}", "val-muted", detail_meta, full_body),
            _Entry("info", "索引状态", str(idx_info.get("state") or "—"), "val-on" if idx_info.get("state") == "indexed" else "val-muted", detail_meta, full_body),
            _Entry("info", "来源证据", _truncate(src_text, 34), "val-muted", detail_meta, full_body),
            _Entry("info", "正文预览", _truncate(full_body, 34), "val-norm", detail_meta, full_body),
            _Entry("sep", "操作（在线模式生效）"),
            _Entry(
                "action",
                "纠正正文（生成新修订）",
                "",
                "val-norm",
                detail_meta,
                f"修改事实正文并生成新版本，旧版本自动标记 superseded。\n\n当前正文：\n{full_body}",
                f"mem_act:fact_correct:{fact_id}",
            ),
            _Entry(
                "action",
                "撤回该事实（retract）",
                "",
                "val-norm",
                detail_meta,
                "撤回后不再参与召回并从向量索引移除，但保留审计记录。",
                f"mem_act:fact_retract:{fact_id}",
            ),
            _Entry(
                "action",
                "彻底删除该事实（delete）",
                "需确认",
                "val-off",
                detail_meta,
                "从 SQLite 与向量索引中彻底物理删除该条事实。",
                f"mem_act:fact_delete:{fact_id}",
            ),
        ]
        return rows

    def _build_aliases_entries(self) -> list[Any]:
        st = self._ui()
        _Entry = st._Entry
        meta = st._fmt_meta_rows
        s = self.state
        try:
            data = self.backend.list_aliases(
                status=s.aliases_status or None,
                query=s.aliases_query or None,
            )
        except MemoryBackendError as exc:
            return [_Entry("info", "读取失败", _truncate(str(exc), 36), "val-off", "", str(exc))]

        profiles = {str(p["user_id"]): p for p in (data.get("profiles") or [])}
        aliases_by_user: dict[str, list[dict[str, Any]]] = {}
        for a in data.get("aliases") or []:
            uid = str(a["user_id"])
            aliases_by_user.setdefault(uid, []).append(a)

        all_uids = sorted(set(profiles) | set(aliases_by_user))
        status_disp = _ALIAS_STATUS_LABELS.get(s.aliases_status, "全部状态") if s.aliases_status else "全部状态"
        query_disp = s.aliases_query or "（无）"
        stats = data.get("stats") or {}

        rows = [
            _Entry(
                "action",
                "搜索 QQ 号或称呼",
                query_disp,
                "val-norm" if s.aliases_query else "val-muted",
                meta([("筛选", "关键词"), ("当前", query_disp)]),
                "按 QQ 号、主名或别名子串检索；留空清除筛选。",
                "mem_act:aliases_search",
            ),
            _Entry(
                "action",
                "筛选别名状态",
                status_disp,
                "val-norm",
                meta([("筛选", "状态"), ("当前", status_disp)]),
                "在全部、已生效（active）、待审核（candidate）、已拉黑（rejected）之间切换。",
                "mem_act:aliases_status",
            ),
            _Entry(
                "action",
                "+ 新增用户主名／别名",
                "",
                "val-on",
                meta([("操作", "新增条目"), ("说明", "自动锁定高置信")]),
                "按 QQ 号录入展示主名或常用别名（在线／离线均可写入）。",
                "mem_act:aliases_add",
            ),
            _Entry(
                "sep",
                f"用户列表（{len(all_uids)} 人 · 生效 {stats.get('active', 0)} · 候选 {stats.get('candidate', 0)} · 拉黑 {stats.get('rejected', 0)}）",
            ),
        ]

        if not all_uids:
            rows.append(_Entry("info", "（暂无记录，可点上方“新增用户主名／别名”）", "", "val-muted"))
            return rows

        for uid in all_uids:
            prof = profiles.get(uid) or {}
            u_aliases = aliases_by_user.get(uid) or []
            pname = str(prof.get("primary_name") or "").strip()
            act_n = sum(1 for x in u_aliases if x.get("status") == "active")
            cand_n = sum(1 for x in u_aliases if x.get("status") == "candidate")
            rej_n = sum(1 for x in u_aliases if x.get("status") == "rejected")
            right_parts = [f"生效 {act_n}"]
            if cand_n:
                right_parts.append(f"候选 {cand_n}")
            if rej_n:
                right_parts.append(f"拉黑 {rej_n}")
            display_name = pname or "（未设主名）"
            lock_tag = " [锁]" if prof.get("locked") else ""
            alias_lines = []
            for a in u_aliases:
                al_st = _ALIAS_STATUS_LABELS.get(str(a.get("status")), str(a.get("status")))
                conf = "已核实" if (a.get("locked") or a.get("confidence") == "high") else "低置信"
                groups = "、".join(a.get("source_groups") or []) or "无"
                alias_lines.append(f"- {a.get('alias')} [{al_st}｜{conf}｜来源群:{groups}]")
            body = (
                f"展示主名：{display_name}{lock_tag}\n"
                f"备注：{prof.get('note') or '无'}\n\n"
                "别名列表：\n" + ("\n".join(alias_lines) if alias_lines else "（暂无别名）")
            )
            rows.append(
                _Entry(
                    "sub",
                    f"▸ {display_name} ({uid})",
                    " · ".join(right_parts),
                    "val-norm" if (pname or act_n) else "val-muted",
                    meta([("QQ 号", uid), ("主名", display_name), ("锁定", "是" if prof.get("locked") else "否")]),
                    body,
                    (f"mem:alias_user:{uid}", f"记忆管理 / 用户 {uid}"),
                )
            )
        return rows

    def _build_alias_user_entries(self, uid: str) -> list[Any]:
        st = self._ui()
        _Entry = st._Entry
        meta = st._fmt_meta_rows
        try:
            data = self.backend.list_aliases(user_id=uid)
        except MemoryBackendError as exc:
            return [_Entry("info", "读取失败", _truncate(str(exc), 36), "val-off", "", str(exc))]

        prof = (data.get("profiles") or [None])[0] or {}
        u_aliases = data.get("aliases") or []
        pname = str(prof.get("primary_name") or "").strip()
        locked = bool(prof.get("locked"))
        note = str(prof.get("note") or "").strip()

        rows = [
            _Entry("info", "用户 QQ 号", uid, "val-muted"),
            _Entry(
                "action",
                "行头展示主名",
                pname or "（未设置，沿用 QQ 昵称）",
                "val-on" if pname else "val-muted",
                meta([("QQ 号", uid), ("字段", "primary_name")]),
                "仅用于消息行头展示；留空则沿用平台当前昵称。设置后默认锁定，防止自动覆盖。",
                f"mem_act:profile_edit_name:{uid}",
            ),
            _Entry(
                "action",
                "主名人工锁定",
                "已锁定" if locked else "未锁定",
                "val-on" if locked else "val-muted",
                meta([("QQ 号", uid), ("字段", "locked")]),
                "锁定后抽取模型不会改动该用户的展示主名。",
                f"mem_act:profile_toggle_lock:{uid}",
            ),
            _Entry(
                "action",
                "备注",
                note or "（无）",
                "val-norm" if note else "val-muted",
                meta([("QQ 号", uid), ("字段", "note")]),
                "人工备忘信息（仅在管理界面可见，不注入模型上下文）。",
                f"mem_act:profile_edit_note:{uid}",
            ),
            _Entry(
                "action",
                "+ 新增一条别名（已核实并锁定）",
                "",
                "val-on",
                meta([("QQ 号", uid), ("操作", "新增别名")]),
                "为该用户添加常用外号／别名；长度 >= 2 字符时将在正文命中时按需附带称呼对照。",
                f"mem_act:alias_add_for:{uid}",
            ),
            _Entry(
                "action",
                "删除该用户主名记录",
                "",
                "val-off",
                meta([("QQ 号", uid), ("操作", "删除主名")]),
                "移除 user_profiles 中的主名记录（不影响已有别名行）。",
                f"mem_act:profile_delete:{uid}",
            ),
            _Entry("sep", f"全部别名（{len(u_aliases)} 条；Enter 切换状态／拉黑／锁定，Del 彻底删除）"),
        ]

        if not u_aliases:
            rows.append(_Entry("info", "（暂无别名记录）", "", "val-muted"))
            return rows

        for a in u_aliases:
            al = str(a.get("alias") or "")
            ast = str(a.get("status") or "")
            al_lbl = _ALIAS_STATUS_LABELS.get(ast, ast)
            conf_lbl = "已核实" if (a.get("locked") or a.get("confidence") == "high") else "低置信"
            lock_lbl = "锁" if a.get("locked") else "未锁"
            right = f"{al_lbl} · {conf_lbl}"
            if ast == "candidate":
                right = f"待审核 · {len(a.get('window_keys') or [])}窗"
            r_cls = {"active": "val-on", "candidate": "val-norm", "rejected": "val-off"}.get(ast, "val-muted")
            groups = "、".join(a.get("source_groups") or []) or "无"
            refs = "、".join(a.get("evidence_refs") or []) or "无"
            h_meta = meta([
                ("别名", al),
                ("状态", f"{al_lbl} ({ast})"),
                ("来源／置信", f"{a.get('source', 'auto')} / {conf_lbl} ({lock_lbl})"),
                ("来源群", groups),
                ("命中次数", str(a.get("hit_count", 0))),
            ])
            body_lines = [
                f"溯源消息：{refs}",
                f"最近更新：{_fmt_ts(a.get('updated_at'))}",
            ]
            if a.get("reject_reason"):
                body_lines.append(f"拉黑原因：{a.get('reject_reason')}")
            rows.append(
                _Entry(
                    "mem_alias",
                    al,
                    right,
                    r_cls,
                    h_meta,
                    "\n".join(body_lines),
                    (uid, al, a),
                )
            )
        return rows

    # ---- 选中与按键事件分发 ----

    def handle_select(self, entry: Any, idx: int) -> bool:
        if entry.kind == "mem_fact":
            fid = str(entry.payload)
            self.app._stack.append((f"mem:fact_detail:{fid}", f"记忆管理 / 事实 {fid[:12]}", idx))
            self.app._render_current()
            return True
        if entry.kind == "mem_alias":
            uid, al, rec = entry.payload
            self._open_alias_action_modal(uid, al, rec, idx)
            return True
        if entry.kind == "action" and isinstance(entry.payload, str) and entry.payload.startswith("mem_act:"):
            self._run_mem_action(entry.payload[len("mem_act:"):], idx)
            return True
        return False

    def handle_delete(self, entry: Any, idx: int) -> bool:
        if entry.kind == "mem_fact":
            self._confirm_delete_fact(str(entry.payload), pop_after=False)
            return True
        if entry.kind == "mem_alias":
            uid, al, _ = entry.payload
            self._confirm_delete_alias(uid, al, idx)
            return True
        return False

    # ---- 具体交互动作 ----

    def _notify_err(self, title: str, exc: Exception) -> None:
        st = self._ui()
        self.app.push_screen(st.MessageModal(title, str(exc), is_error=True))

    def _run_mem_action(self, act: str, idx: int) -> None:
        st = self._ui()
        if act == "refresh":
            self.app._render_current(select_index=idx)
            self.app._set_status("已刷新记忆状态")
            return
        if act == "reindex":
            def on_confirm(choice: str | None) -> None:
                if choice != "go":
                    return
                try:
                    res = self.backend.reindex()
                except MemoryBackendError as exc:
                    self._notify_err("重建索引失败", exc)
                    return
                self.app._render_current(select_index=idx)
                self.app._set_status(f"索引已重建：{res.get('active_version') or res.get('state', 'ok')}")

            self.app.push_screen(
                st.MessageModal(
                    "确认全量重建向量索引",
                    "将基于 SQLite 权威库全量重新嵌入并切换向量集合版本（耗时取决于事实条数）。确认继续？",
                    choices=[("确认重建", "go"), ("取消", "cancel")],
                ),
                on_confirm,
            )
            return

        if act == "facts_search":
            def on_q(res: tuple[bool, Any] | None) -> None:
                if res and res[0]:
                    self.state.facts_query = str(res[1] or "").strip()
                    self.state.facts_offset = 0
                    self.app._render_current()

            self.app.push_screen(
                st.InputModal("搜索向量事实", self.state.facts_query, "输入正文／subject_id／fact_id 关键词，留空清除"),
                on_q,
            )
            return

        if act == "facts_scope":
            try:
                scopes = self.backend.status().get("scopes") or []
            except MemoryBackendError as exc:
                self._notify_err("读取域列表失败", exc)
                return
            options = [("全部逻辑域", "")] + [(f"{_short_scope(sc)} ({sc})", sc) for sc in scopes]

            def on_sc(res: tuple[bool, Any] | None) -> None:
                if res and res[0]:
                    self.state.facts_scope = str(res[1] or "")
                    self.state.facts_offset = 0
                    self.app._render_current()

            self.app.push_screen(st.OptionsModal("筛选逻辑域", options, self.state.facts_scope), on_sc)
            return

        if act == "facts_status":
            options = [
                ("活跃（active）", "active"),
                ("全部状态", ""),
                ("已隔离（quarantined）", "quarantined"),
                ("已撤回（retracted）", "retracted"),
            ]

            def on_st(res: tuple[bool, Any] | None) -> None:
                if res and res[0]:
                    self.state.facts_status = str(res[1] or "")
                    self.state.facts_offset = 0
                    self.app._render_current()

            self.app.push_screen(st.OptionsModal("筛选事实状态", options, self.state.facts_status), on_st)
            return

        if act == "facts_prev":
            self.state.facts_offset = max(0, self.state.facts_offset - _FACTS_PAGE_SIZE)
            self.app._render_current()
            return

        if act == "facts_next":
            self.state.facts_offset += _FACTS_PAGE_SIZE
            self.app._render_current()
            return

        if act == "facts_create":
            self._open_create_fact_flow()
            return

        if act.startswith("fact_correct:"):
            fid = act[len("fact_correct:"):]
            self._open_correct_fact_modal(fid)
            return

        if act.startswith("fact_retract:"):
            fid = act[len("fact_retract:"):]
            def on_retract(choice: str | None) -> None:
                if choice != "go":
                    return
                try:
                    self.backend.retract_fact(fid)
                except MemoryBackendError as exc:
                    self._notify_err("撤回失败", exc)
                    return
                self.app._render_current()
                self.app._set_status("已撤回该事实")

            self.app.push_screen(
                st.MessageModal(
                    "确认撤回事实",
                    f"撤回 {fid} 后它将退出向量索引且不再参与召回。确认撤回？",
                    choices=[("确认撤回", "go"), ("取消", "cancel")],
                ),
                on_retract,
            )
            return

        if act.startswith("fact_delete:"):
            self._confirm_delete_fact(act[len("fact_delete:"):], pop_after=True)
            return

        if act == "aliases_search":
            def on_aq(res: tuple[bool, Any] | None) -> None:
                if res and res[0]:
                    self.state.aliases_query = str(res[1] or "").strip()
                    self.app._render_current()

            self.app.push_screen(
                st.InputModal("搜索绰号与别名", self.state.aliases_query, "输入 QQ 号、主名或别名关键词，留空清除"),
                on_aq,
            )
            return

        if act == "aliases_status":
            options = [
                ("全部状态", ""),
                ("已生效（active）", "active"),
                ("待审核（candidate）", "candidate"),
                ("已拉黑（rejected）", "rejected"),
            ]

            def on_ast(res: tuple[bool, Any] | None) -> None:
                if res and res[0]:
                    self.state.aliases_status = str(res[1] or "")
                    self.app._render_current()

            self.app.push_screen(st.OptionsModal("筛选别名状态", options, self.state.aliases_status), on_ast)
            return

        if act == "aliases_add":
            def validate_pair(u: str, name: str) -> tuple[str, str]:
                uid = normalize_user_id(u)
                al = normalize_alias(name)
                if not uid or not uid.isdigit():
                    raise ValueError("请输入纯数字 QQ 号。")
                if not al or len(al) > MAX_ALIAS_CHARS:
                    raise ValueError(f"称呼须为 1..{MAX_ALIAS_CHARS} 个字符。")
                return uid, al

            def on_added(res: tuple[bool, Any] | None) -> None:
                if not (res and res[0]):
                    return
                uid, al = res[1]
                try:
                    # 新增时同步补齐主名（若尚无主名）并录入一条已核实锁定的活跃别名。
                    existing = self.backend.list_aliases(user_id=uid)
                    prof = (existing.get("profiles") or [None])[0]
                    if not prof or not str(prof.get("primary_name") or "").strip():
                        self.backend.upsert_user_profile(uid, primary_name=al, locked=True)
                    self.backend.set_alias(uid, al, status="active", locked=True, confidence="high")
                except (MemoryBackendError, ValueError) as exc:
                    self._notify_err("新增失败", exc)
                    return
                self.app._render_current()
                self.app._set_status(f"已添加：{uid} → {al}")

            self.app.push_screen(
                st.PairInputModal(
                    "新增用户主名／别名",
                    "用户 QQ 号",
                    "",
                    "常用称呼／别名",
                    "",
                    validate_pair,
                ),
                on_added,
            )
            return

        if act.startswith("profile_edit_name:"):
            uid = act[len("profile_edit_name:"):]
            cur_name = ""
            try:
                p = (self.backend.list_aliases(user_id=uid).get("profiles") or [None])[0]
                cur_name = str(p.get("primary_name") or "") if p else ""
            except MemoryBackendError:
                pass

            def on_name(res: tuple[bool, Any] | None) -> None:
                if not (res and res[0]):
                    return
                val = normalize_alias(res[1])
                if len(val) > MAX_ALIAS_CHARS:
                    self._notify_err("输入过长", ValueError(f"主名上限 {MAX_ALIAS_CHARS} 字符。"))
                    return
                try:
                    self.backend.upsert_user_profile(uid, primary_name=val, locked=bool(val))
                except (MemoryBackendError, ValueError) as exc:
                    self._notify_err("修改主名失败", exc)
                    return
                self.app._render_current(select_index=idx)
                self.app._set_status(f"已更新主名：{uid}")

            self.app.push_screen(
                st.InputModal(f"设置主展示名 ({uid})", cur_name, "留空表示取消主名、回退平台当前昵称"),
                on_name,
            )
            return

        if act.startswith("profile_toggle_lock:"):
            uid = act[len("profile_toggle_lock:"):]
            try:
                p = (self.backend.list_aliases(user_id=uid).get("profiles") or [None])[0]
                cur_locked = bool(p.get("locked")) if p else False
                self.backend.upsert_user_profile(uid, locked=not cur_locked)
            except (MemoryBackendError, ValueError) as exc:
                self._notify_err("切换锁定失败", exc)
                return
            self.app._render_current(select_index=idx)
            self.app._set_status("已切换主名锁定状态")
            return

        if act.startswith("profile_edit_note:"):
            uid = act[len("profile_edit_note:"):]
            cur_note = ""
            try:
                p = (self.backend.list_aliases(user_id=uid).get("profiles") or [None])[0]
                cur_note = str(p.get("note") or "") if p else ""
            except MemoryBackendError:
                pass

            def on_note(res: tuple[bool, Any] | None) -> None:
                if not (res and res[0]):
                    return
                try:
                    self.backend.upsert_user_profile(uid, note=str(res[1] or "").strip())
                except (MemoryBackendError, ValueError) as exc:
                    self._notify_err("修改备注失败", exc)
                    return
                self.app._render_current(select_index=idx)
                self.app._set_status("已更新备注")

            self.app.push_screen(
                st.InputModal(f"设置用户备注 ({uid})", cur_note, "仅管理界面可见，留空清除"),
                on_note,
            )
            return

        if act.startswith("profile_delete:"):
            uid = act[len("profile_delete:"):]
            def on_del(choice: str | None) -> None:
                if choice != "go":
                    return
                try:
                    self.backend.delete_user_profile(uid)
                except MemoryBackendError as exc:
                    self._notify_err("删除主名失败", exc)
                    return
                self.app._render_current()
                self.app._set_status(f"已删除 {uid} 主名记录")

            self.app.push_screen(
                st.MessageModal(
                    "确认删除主名记录",
                    f"确定移除 {uid} 的行头主名设置？（已有别名行不受影响）",
                    choices=[("确认删除", "go"), ("取消", "cancel")],
                ),
                on_del,
            )
            return

        if act.startswith("alias_add_for:"):
            uid = act[len("alias_add_for:"):]
            def validate_al(raw: str) -> str:
                val = normalize_alias(raw)
                if not val or len(val) > MAX_ALIAS_CHARS:
                    raise ValueError(f"别名须为 1..{MAX_ALIAS_CHARS} 个字符。")
                return val

            def on_al(res: tuple[bool, Any] | None) -> None:
                if not (res and res[0]):
                    return
                try:
                    self.backend.set_alias(uid, res[1], status="active", locked=True, confidence="high")
                except (MemoryBackendError, ValueError) as exc:
                    self._notify_err("新增别名失败", exc)
                    return
                self.app._render_current()
                self.app._set_status(f"已新增别名：{res[1]}")

            self.app.push_screen(
                st.InputModal(f"为 {uid} 新增别名", "", "输入常用外号／别名（将标为已核实并锁定）", validator=validate_al),
                on_al,
            )
            return

    def _open_create_fact_flow(self) -> None:
        st = self._ui()
        if self.backend.mode() != "online":
            self._notify_err(
                "需在线执行",
                MemoryBackendError("NoneBot 未运行，无法离线新增向量事实。请启动 NoneBot 后再试。"),
            )
            return
        default_scope = self.state.facts_scope or "qqtpc:private:"

        def validate_scope_text(sc: str, txt: str) -> tuple[str, str]:
            sc_s = sc.strip()
            txt_s = txt.strip()
            if not sc_s or ":" not in sc_s:
                raise ValueError("逻辑域格式示例：qqtpc:group:100001 或 qqtpc:private:100002")
            if not txt_s:
                raise ValueError("事实正文不能为空。")
            return sc_s, txt_s

        def on_pair(res: tuple[bool, Any] | None) -> None:
            if not (res and res[0]):
                return
            scope_val, text_val = res[1]

            def on_kind(kres: tuple[bool, Any] | None) -> None:
                if not (kres and kres[0]):
                    return
                kind_val = str(kres[1])
                try:
                    created = self.backend.create_fact(scope=scope_val, kind=kind_val, text=text_val)
                except MemoryBackendError as exc:
                    self._notify_err("新增事实失败", exc)
                    return
                self.app._render_current()
                self.app._set_status(f"已写入事实：{str(created.get('fact_id', ''))[:12]}")

            self.app.push_screen(st.OptionsModal("选择事实类型", _KIND_OPTIONS, FactKind.PERSON.value), on_kind)

        self.app.push_screen(
            st.PairInputModal(
                "新增一条向量事实",
                "逻辑域（scope）",
                default_scope,
                "事实正文（不超过 120 字）",
                "",
                validate_scope_text,
            ),
            on_pair,
        )

    def _open_correct_fact_modal(self, fact_id: str) -> None:
        st = self._ui()
        try:
            detail = self.backend.show_fact(fact_id)
        except MemoryBackendError as exc:
            self._notify_err("读取事实失败", exc)
            return
        cur_text = str((detail.get("fact") or {}).get("text") or "")
        sources = detail.get("sources") or []

        def validate_text(raw: str) -> str:
            t = raw.strip()
            if not t:
                raise ValueError("正文不能为空。")
            return t

        def on_done(res: tuple[bool, Any] | None) -> None:
            if not (res and res[0]):
                return
            src_payload = [
                {"message_id": str(s.get("message_id") or ""), "scope": str(s.get("scope") or "")}
                for s in sources
                if s.get("message_id")
            ]
            if not src_payload:
                src_payload = [{"message_id": f"manual:{fact_id[:12]}"}]
            try:
                updated = self.backend.correct_fact(fact_id, text=res[1], sources=src_payload)
            except MemoryBackendError as exc:
                self._notify_err("纠正失败", exc)
                return
            new_id = str(updated.get("fact_id") or fact_id)
            if self.app._stack:
                _, _, saved_idx = self.app._stack[-1]
                self.app._stack[-1] = (f"mem:fact_detail:{new_id}", f"记忆管理 / 事实 {new_id[:12]}", saved_idx)
            self.app._render_current()
            self.app._set_status(f"已生成修订版 rev {updated.get('revision', '')}")

        self.app.push_screen(
            st.InputModal("纠正事实正文", cur_text, "输入修订后的完整事实正文", validator=validate_text),
            on_done,
        )

    def _confirm_delete_fact(self, fact_id: str, *, pop_after: bool) -> None:
        st = self._ui()
        def on_del(choice: str | None) -> None:
            if choice != "go":
                return
            try:
                self.backend.delete_fact(fact_id)
            except MemoryBackendError as exc:
                self._notify_err("删除失败", exc)
                return
            if pop_after and self.app._stack:
                _, _, saved = self.app._stack.pop()
                self.app._render_current(select_index=saved)
            else:
                self.app._render_current()
            self.app._set_status("已删除事实")

        self.app.push_screen(
            st.MessageModal(
                "确认彻底删除事实",
                f"将从 SQLite 与向量索引中物理删除 {fact_id}，不可恢复。确认删除？",
                choices=[("确认删除", "go"), ("取消", "cancel")],
            ),
            on_del,
        )

    def _open_alias_action_modal(self, uid: str, alias: str, rec: dict[str, Any], idx: int) -> None:
        st = self._ui()
        cur_locked = bool(rec.get("locked"))
        options = [
            ("批准生效并锁定（已核实）", "approve_lock"),
            ("拉黑该错误称呼（防自动复录）", "reject"),
            ("解除人工锁定（允许抽取器维护）" if cur_locked else "加上人工锁定", "toggle_lock"),
            ("彻底物理删除该条", "delete"),
        ]

        def on_pick(res: tuple[bool, Any] | None) -> None:
            if not (res and res[0]):
                return
            op = str(res[1])
            try:
                if op == "approve_lock":
                    self.backend.set_alias(uid, alias, status="active", locked=True, confidence="high")
                    self.app._set_status(f"已核实并锁定：{alias}")
                elif op == "reject":
                    self.backend.set_alias(
                        uid, alias, status="rejected", locked=True, confidence="high", reason="manual_tui_reject"
                    )
                    self.app._set_status(f"已拉黑：{alias}")
                elif op == "toggle_lock":
                    new_lock = not cur_locked
                    self.backend.set_alias(
                        uid,
                        alias,
                        status=str(rec.get("status") or "active"),
                        locked=new_lock,
                        confidence="high" if new_lock else "low",
                    )
                    self.app._set_status("已锁定" if new_lock else "已解锁")
                elif op == "delete":
                    self._confirm_delete_alias(uid, alias, idx)
                    return
            except (MemoryBackendError, ValueError) as exc:
                self._notify_err("操作失败", exc)
                return
            self.app._render_current(select_index=idx)

        self.app.push_screen(st.OptionsModal(f"操作别名：{alias} ({uid})", options, "approve_lock"), on_pick)

    def _confirm_delete_alias(self, uid: str, alias: str, idx: int) -> None:
        st = self._ui()
        def on_del(choice: str | None) -> None:
            if choice != "go":
                return
            try:
                self.backend.delete_alias(uid, alias)
            except MemoryBackendError as exc:
                self._notify_err("删除别名失败", exc)
                return
            self.app._render_current(select_index=max(0, idx - 1))
            self.app._set_status(f"已删除别名：{alias}")

        self.app.push_screen(
            st.MessageModal(
                "确认删除别名",
                f"确定彻底删除 {uid} 的别名“{alias}”？（如希望防止后续再次自动提取，建议使用“拉黑”）",
                choices=[("确认删除", "go"), ("取消", "cancel")],
            ),
            on_del,
        )
