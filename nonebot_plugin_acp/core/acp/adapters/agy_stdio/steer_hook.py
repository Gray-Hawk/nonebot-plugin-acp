#!/usr/bin/env python3
"""AGY PreInvocation 钩子脚本：在工具间隙原子消费信箱里的 steer 纸条。

设计约束：
- 仅使用 Python 标准库，无第三方依赖，冷启动快且可在受限子进程环境中运行。
- 由 AGY 通过 ``.agents/hooks.json`` 的 ``PreInvocation`` 事件拉起，stdin 接收
  JSON 载荷（含 ``conversationId``），stdout 输出钩子响应 JSON。
- 原子认领（``os.replace`` 改名后读取并删除）：与宿主的 ``drain_unconsumed`` 并发时
  保证每条纸条至多被一方持有，不重复注入也不静默丢弃。
- 返回的 ``injectSteps[].systemMessage`` 严格不附带 ``metadata`` 字段。
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

_SAFE_SID_RE = re.compile(r"[^A-Za-z0-9._-]+")
_PENDING_SUFFIX = ".pending.json"
_CLAIMED_SUFFIX = ".claimed.json"

_INJECT_HEADER = (
    "[本轮执行期间收到附带新消息]\n"
    "以下消息在当前任务执行间隙到达。请先保持当前主任务完整推进，"
    "必要时结合新消息一并回应或按其要求调整方向：\n\n"
)


def _safe_dir_name(conversation_id: str) -> str:
    cleaned = _SAFE_SID_RE.sub("_", conversation_id.strip())
    return cleaned or "_empty"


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
