"""Unified MCP reply + control tool for `output_mode: tool`."""

from __future__ import annotations

from typing import Any, Literal

from nonebot import logger
from pydantic import BaseModel, Field, model_validator

from ...core import control_intent, delivery_plan
from ...core.outbound import _STICKER_MARKER_RE
from ...core.reply_sections import MAX_BODY_CHARS, TextUnitsError, validate_body_length
from ...core.routing import CallerScope
from ...core.session import session_domain
from ...core.sticker_library import default_sticker_library, sticker_feature_enabled
from ...core.tool_output import ToolOutputRegistry, tool_output_registry
from ..auth import private_scope_refusal, scope_refusal


class SendReplyInput(BaseModel):
    adapter: str = Field(..., description="Adapter name (lowercased), e.g. 'milky' or 'ob11'")
    user_id: str | None = Field(
        default=None,
        description="Private-chat target user id (mutually exclusive with group_id)",
    )
    group_id: str | None = Field(
        default=None,
        description="Group id (mutually exclusive with user_id)",
    )
    messages: list[str] = Field(
        default_factory=list,
        description=(
            "Ordered list of reply bubbles to send to this chat. "
            "Pass an empty list (or omit) to stay silent or apply silent controls."
        ),
    )
    reply_to: str | None = Field(
        default=None,
        description='Quote one message of this conversation by its plugin m:id, e.g. "m:123" (applied to the first bubble)',
    )
    should_exit_active: bool | None = Field(
        default=None,
        description="true = leave the active window after this batch is sent",
    )
    pin_anchor: bool | None = Field(
        default=None,
        description="commission judgement turns only: true pins the current request into <pinned_tasks>",
    )
    release_anchor: str | None = Field(
        default=None,
        description='commissioner user_id or "all" to unpin finished task anchors',
    )
    answer_anchor: str | None = Field(
        default=None,
        description='commissioner user_id or "all": this reply answers that pinned task',
    )
    anchor_merge: str | None = Field(
        default=None,
        description="starter user_id of a pinned task this message belongs to (merge instead of pinning)",
    )
    not_final: bool | None = Field(
        default=None,
        description=(
            "Mark this reply batch as a receipt rather than the final result. "
            "NB can schedule a bounded follow-up after delivery."
        ),
    )

    @model_validator(mode="after")
    def _exactly_one_target(self) -> "SendReplyInput":
        if bool(self.user_id) == bool(self.group_id):
            raise ValueError("exactly one of user_id / group_id must be given")
        return self


class SendReplyResult(BaseModel):
    ok: bool
    error: str | None = None
    scope: Literal["private", "group"]
    target_id: str
    domain: str
    queued: int = 0
    silent: bool = False
    fields: list[str] = Field(default_factory=list)
    ignored_fields: list[str] = Field(default_factory=list)


def _normalize_messages(raw_messages: list[str]) -> list[tuple[str, bool]]:
    """过滤空串与纯换行／制表符；严格保留纯空格消息（如 `" "`），因为 QQ 允许发送纯空格。"""
    kept: list[tuple[str, bool]] = []
    for raw in raw_messages:
        if raw == "":
            continue
        if not raw.strip():
            if set(raw) == {" "}:
                kept.append((raw, True))
            continue
        kept.append((raw, False))
    return kept


def _validate_messages(items: list[tuple[str, bool]]) -> str | None:
    """入队前同步校验字数上限、表情 ID 与可投递性；任一条不合法整批 fail-closed。"""
    check_sticker = sticker_feature_enabled()
    library = default_sticker_library() if check_sticker else None
    for idx, (body, preserve_spaces) in enumerate(items):
        try:
            validate_body_length(body, max_body_chars=MAX_BODY_CHARS)
        except TextUnitsError as exc:
            return f"messages[{idx}] exceeds max length ({exc.reason})"
        if preserve_spaces:
            continue
        stripped = body.strip()
        if check_sticker and library is not None:
            match = _STICKER_MARKER_RE.fullmatch(stripped)
            if match is not None:
                sticker_id = match.group(1)
                if library.get(sticker_id) is None:
                    return f"messages[{idx}] references unknown sticker id: {sticker_id}"
        if delivery_plan._text_unit(stripped) is None:
            return f"messages[{idx}] contains no deliverable text, media, or file"
    return None


def _build_decisions(
    items: list[tuple[str, bool]],
    control: dict[str, Any],
) -> list[dict[str, Any]]:
    """将校验后的消息列表与控制字段组装成下游既有 decision 列表。"""
    if not items:
        if not control:
            return []
        silent_dec: dict[str, Any] = {
            "body": "",
            "should_reply": False,
            "_control_bound": True,
            "_control": dict(control),
            "reply_to": str(control.get("reply_to") or ""),
        }
        if control.get("not_final"):
            silent_dec["not_final"] = True
        return [silent_dec]

    first_ctl = {"reply_to": control["reply_to"]} if "reply_to" in control else {}
    tail_ctl = {k: v for k, v in control.items() if k != "reply_to"}
    decisions: list[dict[str, Any]] = []
    last_idx = len(items) - 1
    for idx, (body, preserve_spaces) in enumerate(items):
        item_ctl: dict[str, Any] = {}
        if idx == 0 and first_ctl:
            item_ctl.update(first_ctl)
        if idx == last_idx and tail_ctl:
            item_ctl.update(tail_ctl)
        dec: dict[str, Any] = {
            "body": body,
            "should_reply": True,
            "_control_bound": True,
            "reply_to": str(item_ctl.get("reply_to") or ""),
        }
        if item_ctl:
            dec["_control"] = item_ctl
        if item_ctl.get("not_final"):
            dec["not_final"] = True
        if preserve_spaces:
            dec["_preserve_spaces"] = True
        decisions.append(dec)
    return decisions


def send_reply_impl(
    inp: SendReplyInput,
    *,
    scope: CallerScope | None,
    interface: str,
    registry: ToolOutputRegistry | None = None,
) -> SendReplyResult:
    """校验权限、正文与控制字段，并将本批决策原子送入当前活跃轮出站队列。"""
    is_private = inp.user_id is not None
    scope_kind: Literal["private", "group"] = "private" if is_private else "group"
    target_id: str = inp.user_id if is_private else inp.group_id  # type: ignore[assignment]
    domain = session_domain(inp.adapter)

    def _fail(error: str, *, ignored_fields: list[str] | None = None) -> SendReplyResult:
        return SendReplyResult(
            ok=False,
            error=error,
            scope=scope_kind,
            target_id=target_id,
            domain=domain,
            ignored_fields=list(ignored_fields or ()),
        )

    if (
        interface not in ("acp-standard", "acp-standard_stdio", "acp-agy_stdio")
        or scope is None
        or scope.acp is None
        or scope.acp_session_id is None
    ):
        return _fail("send_reply requires an attached ACP session for this chat")

    if is_private:
        if (refusal := private_scope_refusal(inp.adapter, target_id, scope)) is not None:
            return _fail(refusal)
    else:
        if (refusal := scope_refusal(inp.adapter, target_id, scope)) is not None:
            return _fail(refusal)

    try:
        control = control_intent.build_control(
            reply_to=inp.reply_to,
            should_exit_active=inp.should_exit_active,
            pin_anchor=inp.pin_anchor,
            release_anchor=inp.release_anchor,
            answer_anchor=inp.answer_anchor,
            anchor_merge=inp.anchor_merge,
            not_final=inp.not_final,
        )
    except control_intent.ControlIntentError as exc:
        logger.info(f"[MCP send_reply] 拒绝控制: {exc} (adapter={inp.adapter})")
        return _fail(str(exc))

    ignored_fields: list[str] = []
    if control and not control_intent.task_anchor_enabled():
        control, ignored_fields = control_intent.drop_anchor_fields(control)
        if ignored_fields:
            logger.info(
                f"[MCP send_reply] 任务锚开关关闭，丢弃锚字段 scope={scope_kind} "
                f"adapter={inp.adapter} target={target_id} ignored={ignored_fields}"
            )

    items = _normalize_messages(inp.messages)
    if not items and not control and ignored_fields:
        return _fail(
            "task anchors are disabled (chat_config.yaml task_anchor_enabled=false); "
            f"anchor control {ignored_fields} was not applied",
            ignored_fields=ignored_fields,
        )

    if items:
        validation_error = _validate_messages(items)
        if validation_error is not None:
            logger.info(f"[MCP send_reply] 拒绝正文: {validation_error} (adapter={inp.adapter})")
            return _fail(validation_error, ignored_fields=ignored_fields)

    decisions = _build_decisions(items, control)
    target_registry = registry if registry is not None else tool_output_registry
    submit_error = target_registry.submit(
        session_key=scope.acp.session_key,
        delivery_generation=scope.acp.generation,
        scope_kind=scope_kind,
        target_id=target_id,
        domain=domain,
        decisions=decisions,
    )
    if submit_error is not None:
        logger.warning(
            f"[MCP send_reply] 入队被拒: {submit_error} scope={scope_kind} "
            f"adapter={inp.adapter} target={target_id}"
        )
        return _fail(submit_error, ignored_fields=ignored_fields)

    silent = len(items) == 0
    logger.info(
        f"[MCP send_reply] queued={len(items)} silent={silent} scope={scope_kind} "
        f"adapter={inp.adapter} target={target_id} fields={sorted(control)}"
        + (f" ignored={ignored_fields}" if ignored_fields else "")
    )
    return SendReplyResult(
        ok=True,
        scope=scope_kind,
        target_id=target_id,
        domain=domain,
        queued=len(items),
        silent=silent,
        fields=sorted(control),
        ignored_fields=ignored_fields,
    )
