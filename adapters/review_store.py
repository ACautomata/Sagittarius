"""Atomic, flock-protected file adapter for review-loop cursor state.

Stores only loop cursor records under CLAUDE_PLUGIN_DATA using same-directory temp
files + os.replace with preserved permissions. Read snapshots take a shared lock
(never creating lock files or directories) and never write.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import stat
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from review.model import (
    LoopStoreSnapshot,
    ReviewLoop,
    ReviewPortError,
    ReviewStateCorruptedError,
)

STATE_FILENAME = "review-loops.json"
LOCK_FILENAME = "review-loops.lock"
STATE_VERSION = 1


class FileLoopStateStore:
    """Implements LoopStateStore over a single JSON document in CLAUDE_PLUGIN_DATA."""

    def __init__(self, data_dir: Path | None) -> None:
        self.data_dir = data_dir

    @classmethod
    def from_environment(cls) -> FileLoopStateStore:
        raw = os.environ.get("CLAUDE_PLUGIN_DATA")
        data_dir = Path(raw).expanduser() if raw and raw.strip() else None
        return cls(data_dir)

    def snapshot(self) -> LoopStoreSnapshot:
        if self.data_dir is None:
            return LoopStoreSnapshot()
        lock_path = self.data_dir / LOCK_FILENAME
        fd: int | None = None
        try:
            try:
                fd = os.open(str(lock_path), os.O_RDONLY)
            except FileNotFoundError:
                fd = None
            if fd is not None:
                fcntl.flock(fd, fcntl.LOCK_SH)
            try:
                return self._read_unlocked()
            finally:
                if fd is not None:
                    with contextlib.suppress(OSError):
                        fcntl.flock(fd, fcntl.LOCK_UN)
        except ReviewPortError:
            raise
        except OSError as exc:
            raise ReviewPortError("read review state", str(exc)) from exc
        finally:
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)

    def save_loop(self, loop: ReviewLoop) -> None:
        self.save_batch((loop,))

    def save_batch(self, loops: Sequence[ReviewLoop]) -> None:
        """Persist several loop records and session slot mappings in one exclusive-lock replace.

        Applied in sequence order: for the same session, later entries win `session_owners`.
        """

        batch = tuple(loops)

        def apply(doc: dict[str, dict[str, Any]], owners: dict[str, str]) -> None:
            for loop in batch:
                doc[loop.loop_key] = loop.to_dict()
                if loop.occupies_slot:
                    owners[loop.session_id] = loop.loop_key
                elif owners.get(loop.session_id) == loop.loop_key:
                    owners.pop(loop.session_id, None)

        self._mutate_exclusive(apply)

    def release_session_slot(self, session_id: str) -> None:
        def apply(doc: dict[str, dict[str, Any]], owners: dict[str, str]) -> None:
            owners.pop(session_id, None)

        self._mutate_exclusive(apply)

    def _mutate_exclusive(self, mutator: Any) -> None:
        if self.data_dir is None:
            raise ReviewPortError(
                "persist review state",
                "CLAUDE_PLUGIN_DATA 未设置，拒绝在非插件持久数据目录写入评审循环状态",
            )
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(self.data_dir / LOCK_FILENAME), os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:
            raise ReviewPortError("open review state lock", str(exc)) from exc
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                snap = self._read_unlocked()
                doc: dict[str, dict[str, Any]] = {item.loop_key: item.to_dict() for item in snap.loops}
                owners = dict(snap.session_owners)
                mutator(doc, owners)
                self._atomic_write(doc, owners)
            finally:
                with contextlib.suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
        except (ReviewStateCorruptedError, ReviewPortError):
            raise
        except OSError as exc:
            raise ReviewPortError("write review state", str(exc)) from exc
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)

    def _read_unlocked(self) -> LoopStoreSnapshot:
        if self.data_dir is None:
            return LoopStoreSnapshot()
        state_path = self.data_dir / STATE_FILENAME
        try:
            raw = state_path.read_bytes()
        except FileNotFoundError:
            return LoopStoreSnapshot()
        except OSError as exc:
            raise ReviewPortError("read review state", str(exc)) from exc
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ReviewStateCorruptedError(
                f"本地评审循环状态文件损坏（非合法 JSON: {state_path}）；已拒绝读取或覆盖，请人工检查"
            ) from exc
        if not isinstance(parsed, dict):
            raise ReviewStateCorruptedError(f"本地评审循环状态文件损坏（根节点不是对象: {state_path}）")
        version = parsed.get("version", STATE_VERSION)
        if type(version) is not int or version != STATE_VERSION:
            raise ReviewStateCorruptedError(
                f"本地评审循环状态文件版本不受支持（version={version!r}）；已拒绝覆盖"
            )
        loops_raw = parsed.get("loops", {})
        owners_raw = parsed.get("session_owners", {})
        if not isinstance(loops_raw, dict) or not isinstance(owners_raw, dict):
            raise ReviewStateCorruptedError(f"本地评审循环状态文件损坏（loops/session_owners 结构非法: {state_path}）")
        loops: list[ReviewLoop] = []
        by_key: dict[str, ReviewLoop] = {}
        for key, item in loops_raw.items():
            if not isinstance(key, str):
                raise ReviewStateCorruptedError(f"本地评审循环状态文件损坏（非法 loop key）: {key!r}")
            try:
                loop = ReviewLoop.from_dict(item)
            except (ValueError, KeyError, TypeError) as exc:
                raise ReviewStateCorruptedError(
                    f"本地评审循环状态文件损坏（记录 {key} 字段校验失败: {exc}）；已拒绝覆盖"
                ) from exc
            if loop.loop_key != key:
                raise ReviewStateCorruptedError(
                    f"本地评审循环状态文件损坏（key {key} 与记录身份 {loop.loop_key} 不一致）"
                )
            loops.append(loop)
            by_key[key] = loop
        owners: dict[str, str] = {}
        for sid, target in owners_raw.items():
            if not isinstance(sid, str) or not isinstance(target, str) or target not in by_key:
                raise ReviewStateCorruptedError(
                    f"本地评审循环状态文件损坏（session_owners 指向不存在的循环: {sid!r} -> {target!r}）"
                )
            owners[sid] = target
        return LoopStoreSnapshot(tuple(loops), owners)

    def _atomic_write(self, doc: dict[str, dict[str, Any]], owners: dict[str, str]) -> None:
        assert self.data_dir is not None
        state_path = self.data_dir / STATE_FILENAME
        payload = (json.dumps({"version": STATE_VERSION, "session_owners": owners, "loops": doc}, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(dir=str(self.data_dir), prefix=".review-loops-", suffix=".tmp")
        try:
            mode = stat.S_IMODE(state_path.stat().st_mode) if state_path.exists() else 0o600
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_name, mode)
            os.replace(tmp_name, state_path)
            dir_fd = os.open(str(self.data_dir), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except BaseException as exc:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            if isinstance(exc, OSError):
                raise ReviewPortError("atomic replace review state", str(exc)) from exc
            raise


class FileWaitLockStore:
    """Non-blocking flock per (root session_id, PR) held for a waiter's lifetime."""

    def __init__(self, data_dir: Path | None) -> None:
        self.data_dir = data_dir
        self.fds: dict[str, int] = {}

    @classmethod
    def from_environment(cls) -> FileWaitLockStore:
        raw = os.environ.get("CLAUDE_PLUGIN_DATA")
        data_dir = Path(raw).expanduser() if raw and raw.strip() else None
        return cls(data_dir)

    def acquire(self, key: str) -> bool:
        if self.data_dir is None or not key or key in self.fds:
            return False
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
            lock_path = self.data_dir / f"review-wait-{digest}.lock"
            fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:
            raise ReviewPortError("open wait lock", str(exc)) from exc
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            with contextlib.suppress(OSError):
                os.close(fd)
            return False
        except OSError as exc:
            with contextlib.suppress(OSError):
                os.close(fd)
            raise ReviewPortError("acquire wait lock", str(exc)) from exc
        self.fds[key] = fd
        return True

    def release(self, key: str) -> None:
        fd = self.fds.pop(key, None)
        if fd is None:
            return
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)
