#!/usr/bin/env python3
"""AGY 工具间隙 steer 钩子脚本：在工具间隙原子消费信箱纸条并避让 finish 收尾调用。

设计约束：
- 仅使用 Python 标准库，无第三方依赖，冷启动快且可在受限子进程环境中运行。
- 由 AGY 通过 ``.agents/hooks.json`` 的 ``PreInvocation`` 与 ``PostToolUse``（匹配 ``finish``）
  事件拉起，stdin 接收 JSON 载荷（含 ``conversationId``），stdout 输出钩子响应 JSON。
- 部分会话在执行完 ``finish`` 工具后会发起一次禁止继续调用工具的收尾总结调用；
  ``PostToolUse(finish)`` 写入本轮步骤标记，紧随其后的 ``PreInvocation`` 跳过认领并保留
  信箱纸条，交由轮尾 ``drain_unconsumed`` 原子回收补发，避免在无工具出口的总结调用中吞消息。
- 原子认领（``os.replace`` 改名后读取并删除）：与宿主的 ``drain_unconsumed`` 并发时
  保证每条纸条至多被一方持有，不重复注入也不静默丢弃。
- 返回的 ``injectSteps[].systemMessage`` 严格不附带 ``metadata`` 字段。
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path

_SAFE_SID_RE = re.compile(r"[^A-Za-z0-9._-]+")
_PENDING_SUFFIX = ".pending.json"
_CLAIMED_SUFFIX = ".claimed.json"
_FINISH_MARKER_NAME = ".finish-step.json"

_INJECT_HEADER = (
    "[本轮执行期间收到附带新消息]\n"
    "以下消息在当前任务执行间隙到达。请先保持当前主任务完整推进，"
    "必要时结合新消息一并回应或按其要求调整方向：\n\n"
)


def _safe_dir_name(conversation_id: str) -> str:
    cleaned = _SAFE_SID_RE.sub("_", conversation_id.strip())
    return cleaned or "_empty"


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _remove_if_empty(path: Path) -> None:
    try:
        path.rmdir()
    except OSError:
        pass


def _unlink_finish_marker(session_dir: Path) -> None:
    try:
        (session_dir / _FINISH_MARKER_NAME).unlink()
    except OSError:
        pass
    _remove_if_empty(session_dir)


def _write_finish_marker(session_dir: Path, step_idx: int | None) -> None:
    try:
        session_dir.mkdir(parents=True, exist_ok=True)
        handle, temp_name = tempfile.mkstemp(
            dir=str(session_dir), prefix=".finish-step.", suffix=".tmp",
        )
        payload = json.dumps({"step_idx": step_idx}, ensure_ascii=False)
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                stream.write(payload)
                stream.flush()
            os.replace(temp_name, session_dir / _FINISH_MARKER_NAME)
        except BaseException:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise
    except OSError:
        pass


def _consume_finish_skip(session_dir: Path, event: dict) -> bool:
    """检查并消费本轮 finish 标记：返回 True 表示处于 finish 后收尾调用，应跳过信箱认领。"""
    marker_path = session_dir / _FINISH_MARKER_NAME
    if not marker_path.is_file():
        return False

    invocation_num = event.get("invocationNum")
    if _is_int(invocation_num) and invocation_num == 0:
        # 新轮首次调用：清除上一轮残留标记，正常放行。
        _unlink_finish_marker(session_dir)
        return False

    finish_step_idx: int | None = None
    try:
        raw = marker_path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, dict) and _is_int(data.get("step_idx")):
            finish_step_idx = data["step_idx"]
    except (OSError, ValueError):
        pass
    finally:
        _unlink_finish_marker(session_dir)

    initial_num_steps = event.get("initialNumSteps")
    if finish_step_idx is not None and _is_int(initial_num_steps):
        return finish_step_idx < initial_num_steps
    return True


def _claim_mailbox_texts(session_dir: Path) -> list[str]:
    if not session_dir.is_dir():
        return []
    try:
        entries = sorted(
            name for name in os.listdir(session_dir) if name.endswith(_PENDING_SUFFIX)
        )
    except OSError:
        return []
    if not entries:
        return []

    texts: list[str] = []
    for name in entries:
        pending_path = session_dir / name
        claimed_path = session_dir / f"{name[:-len(_PENDING_SUFFIX)]}{_CLAIMED_SUFFIX}"
        try:
            os.replace(pending_path, claimed_path)
        except FileNotFoundError:
            # 已被并发的轮尾回收或另一钩子进程认领。
            continue
        except OSError:
            continue
        try:
            raw = claimed_path.read_text(encoding="utf-8")
            payload = json.loads(raw)
            text = str(payload.get("text") or "").strip() if isinstance(payload, dict) else ""
            if text:
                texts.append(text)
        except (OSError, ValueError):
            pass
        finally:
            try:
                claimed_path.unlink()
            except OSError:
                pass
    return texts


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        sys.stdout.write("{}\n")
        return 0

    mailbox_root = Path(args[0])
    try:
        raw_stdin = sys.stdin.read()
        event = json.loads(raw_stdin) if raw_stdin.strip() else {}
    except (OSError, ValueError):
        sys.stdout.write("{}\n")
        return 0

    if not isinstance(event, dict):
        sys.stdout.write("{}\n")
        return 0

    conversation_id = str(event.get("conversationId") or "").strip()
    if not conversation_id:
        sys.stdout.write("{}\n")
        return 0

    session_dir = mailbox_root / _safe_dir_name(conversation_id)
    hook_event = str(event.get("hookEventName") or "PreInvocation").strip()
    if hook_event == "PostToolUse":
        tool_call = event.get("toolCall")
        tool_name = str(tool_call.get("name") or "").strip() if isinstance(tool_call, dict) else ""
        if tool_name == "finish":
            raw_step = event.get("stepIdx")
            _write_finish_marker(session_dir, raw_step if _is_int(raw_step) else None)
        sys.stdout.write("{}\n")
        return 0
    if hook_event != "PreInvocation":
        sys.stdout.write("{}\n")
        return 0

    if _consume_finish_skip(session_dir, event):
        sys.stdout.write("{}\n")
        return 0

    texts = _claim_mailbox_texts(session_dir)
    if not texts:
        sys.stdout.write("{}\n")
        return 0

    merged = "\n\n".join(texts)
    response = {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": f"{_INJECT_HEADER}{merged}",
                }
            }
        ]
    }
    sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
