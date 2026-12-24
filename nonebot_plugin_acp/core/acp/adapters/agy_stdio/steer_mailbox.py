"""AGY PreInvocation 工具间隙 steer 信箱管理。

负责：
1. 在适配器私有目录（不侵入用户 ``AGENT_ACP_CWD`` 与全局用户配置）内维护
   ``.agents/hooks.json``，供 ``agy acp --add-dir <hook_dir>`` 加载 ``PreInvocation`` 钩子；
2. 按 live ``conversationId`` 原子写入待投递纸条（``*.pending.json``）；
3. 轮尾原子回收仍未被钩子消费的纸条（返回未消费 ``deferred_id`` 集合，供宿主回队列补发）；
4. 会话取消、``/clear`` 或客户端关闭时清理本实例触碰过的会话信箱，防旧纸条串代。
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4

_SAFE_SID_RE = re.compile(r"[^A-Za-z0-9._-]+")
_PENDING_SUFFIX = ".pending.json"
_DRAINED_SUFFIX = ".drained.json"
_FINISH_MARKER_NAME = ".finish-step.json"
_HOOK_ENTRY_NAME = "nonebot-acp-steer"
_HOOK_SCRIPT = Path(__file__).resolve().with_name("steer_hook.py")


def _safe_dir_name(live_sid: str) -> str:
    cleaned = _SAFE_SID_RE.sub("_", live_sid.strip())
    return cleaned or "_empty"


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(
        dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp",
    )
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, target)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


class AgySteerMailbox:
    """per-client 的 AGY PreInvocation 信箱与钩子配置管理器。"""

    def __init__(self, base_dir: Path, *, python_executable: str | None = None) -> None:
        self._base_dir = Path(base_dir)
        self.hook_dir = self._base_dir / "acp-steer-hook"
        self.mailbox_dir = self._base_dir / "acp-steer-mailbox"
        self._python = python_executable or sys.executable
        self._seq = 0
        self._touched_sids: set[str] = set()

    @property
    def hooks_json_path(self) -> Path:
        return self.hook_dir / ".agents" / "hooks.json"

    def session_dir(self, live_sid: str) -> Path:
        return self.mailbox_dir / _safe_dir_name(live_sid)

    def ensure_hook_installed(self) -> Path:
        """确保私有 hook 目录与 ``.agents/hooks.json`` 原子就位，返回可传给 ``--add-dir`` 的目录。"""
        self.mailbox_dir.mkdir(parents=True, exist_ok=True)
        command = " ".join(
            shlex.quote(part)
            for part in (self._python, str(_HOOK_SCRIPT), str(self.mailbox_dir))
        )
        payload = {
            _HOOK_ENTRY_NAME: {
                "enabled": True,
                "PostToolUse": [
                    {
                        "matcher": "finish",
                        "hooks": [
                            {
                                "type": "command",
                                "command": command,
                                "timeout": 10,
                            }
                        ],
                    }
                ],
                "PreInvocation": [
                    {
                        "type": "command",
                        "command": command,
                        "timeout": 10,
                    }
                ],
            }
        }
        _atomic_write_text(
            self.hooks_json_path,
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        )
        return self.hook_dir

    def deposit(self, live_sid: str, text: str) -> str:
        """原子投递一条待消费纸条，返回唯一 ``deferred_id``。"""
        sid = str(live_sid or "").strip()
        if not sid:
            raise ValueError("live_sid must be non-empty")
        cleaned = str(text or "").strip()
        if not cleaned:
            raise ValueError("steer text must be non-empty")
        self._seq += 1
        item_id = f"st-{uuid4().hex[:12]}"
        target_dir = self.session_dir(sid)
        target_dir.mkdir(parents=True, exist_ok=True)
        self._touched_sids.add(sid)
        target_file = target_dir / f"{self._seq:06d}-{item_id}{_PENDING_SUFFIX}"
        body = json.dumps(
            {"id": item_id, "text": cleaned, "ts": int(time.time() * 1000)},
            ensure_ascii=False,
        )
        _atomic_write_text(target_file, body)
        return item_id

    def drain_unconsumed(self, live_sid: str) -> set[str]:
        """原子回收该会话信箱中尚未被钩子读走的纸条，返回未消费的 ``deferred_id`` 集合。"""
        sid = str(live_sid or "").strip()
        if not sid:
            return set()
        target_dir = self.session_dir(sid)
        if not target_dir.is_dir():
            return set()
        try:
            entries = sorted(
                name for name in os.listdir(target_dir) if name.endswith(_PENDING_SUFFIX)
            )
        except OSError:
            return set()

        unconsumed: set[str] = set()
        for name in entries:
            pending_path = target_dir / name
            drained_path = target_dir / f"{name[:-len(_PENDING_SUFFIX)]}{_DRAINED_SUFFIX}"
            try:
                os.replace(pending_path, drained_path)
            except FileNotFoundError:
                # 刚被 PreInvocation 钩子原子认领，按已消费处理。
                continue
            except OSError:
                continue
            try:
                raw = drained_path.read_text(encoding="utf-8")
                payload = json.loads(raw)
                item_id = str(payload.get("id") or "").strip() if isinstance(payload, dict) else ""
                if item_id:
                    unconsumed.add(item_id)
            except (OSError, ValueError):
                pass
            finally:
                try:
                    drained_path.unlink()
                except OSError:
                    pass
        try:
            (target_dir / _FINISH_MARKER_NAME).unlink()
        except OSError:
            pass
        self._remove_if_empty(target_dir)
        return unconsumed

    def discard(self, live_sid: str) -> None:
        """清空该会话信箱里的全部纸条（用于新轮开始前、取消、/clear 或会话退役）。"""
        sid = str(live_sid or "").strip()
        if not sid:
            return
        self._touched_sids.discard(sid)
        target_dir = self.session_dir(sid)
        if not target_dir.is_dir():
            return
        try:
            for name in os.listdir(target_dir):
                try:
                    (target_dir / name).unlink()
                except OSError:
                    pass
        except OSError:
            pass
        self._remove_if_empty(target_dir)

    def discard_touched(self) -> None:
        """仅清理本客户端实例触碰过的会话信箱，不波及并发运行的其他实例。"""
        for sid in tuple(self._touched_sids):
            self.discard(sid)

    @staticmethod
    def _remove_if_empty(path: Path) -> None:
        try:
            path.rmdir()
        except OSError:
            pass
