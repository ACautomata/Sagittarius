"""External behavior tests for atomic file-backed review loop cursor store."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import stat
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from adapters.review_store import FileLoopStateStore
from review.model import (
    LoopStatus,
    PauseReason,
    ReviewLoop,
    ReviewPortError,
    ReviewStateCorruptedError,
)
from review.repository import LoopStateStore


class ReviewStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.data_dir = self.base / "plugin-data"
        self.now = 500.0

    def make_loop(
        self,
        session_id: str = "s1",
        pr_number: int = 10,
        status: LoopStatus = LoopStatus.WATCHING,
    ) -> ReviewLoop:
        return ReviewLoop(
            session_id=session_id,
            repo="acme/demo",
            repo_root=str(self.base / "repo"),
            worktree=str(self.base / "repo"),
            pr_number=pr_number,
            head_branch=f"feature/issue-{pr_number}-topic",
            base_branch="develop",
            head_sha="a" * 40,
            created_at=self.now,
            updated_at=self.now,
            status=status,
            standard_snapshot=None,
        )

    def tree_fingerprint(self, root: Path) -> dict[str, tuple[int, int, int, str]]:
        if not root.exists():
            return {}
        out: dict[str, tuple[int, int, int, str]] = {}
        for p in sorted(root.rglob("*")):
            st = p.lstat()
            digest = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else ""
            out[str(p.relative_to(root))] = (st.st_ino, st.st_mtime_ns, st.st_mode, digest)
        return out

    def test_atomic_replace_session_mapping_and_permissions(self) -> None:
        store = FileLoopStateStore(self.data_dir)
        self.assertEqual({}, dict(store.snapshot().session_owners))
        loop_a = self.make_loop("s1", 10)
        store.save_loop(loop_a)
        self.assertTrue((self.data_dir / "review-loops.json").is_file())
        self.assertTrue((self.data_dir / "review-loops.lock").is_file())

        state_file = self.data_dir / "review-loops.json"
        mode_default = stat.S_IMODE(state_file.stat().st_mode)
        self.assertEqual(0o600, mode_default)
        raw_doc = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertEqual(1, raw_doc["version"])
        self.assertEqual("s1#10", raw_doc["session_owners"]["s1"])

        inode_before = state_file.stat().st_ino
        os.chmod(state_file, 0o640)
        snap = store.snapshot()
        self.assertEqual(loop_a, snap.owner_loop("s1"))
        self.assertIsNotNone(snap.loop_by_key("s1#10"))

        # Save non-terminal loop for same session updates unique session mapping atomically.
        loop_b = self.make_loop("s1", 11, LoopStatus.PAUSED)
        loop_b.pause_reason = PauseReason.HUMAN_REVIEW
        store.save_loop(loop_b)
        snap2 = store.snapshot()
        self.assertEqual("s1#11", snap2.session_owners["s1"])
        self.assertEqual(11, snap2.owner_loop("s1").pr_number)
        self.assertEqual(2, len(snap2.loops), "historical loop retained for audit")

        inode_after = state_file.stat().st_ino
        self.assertNotEqual(inode_before, inode_after, "writes must use atomic os.replace")
        self.assertEqual(0o640, stat.S_IMODE(state_file.stat().st_mode), "existing file mode preserved")

        # Terminal transition releases session slot mapping without deleting audit record.
        loop_b.stop(self.now + 100)
        store.save_loop(loop_b)
        snap3 = store.snapshot()
        self.assertNotIn("s1", snap3.session_owners)
        stopped = snap3.loop_by_key("s1#11")
        assert stopped is not None
        self.assertEqual(LoopStatus.STOPPED, stopped.status)

        leftovers = [p.name for p in self.data_dir.iterdir() if p.suffix == ".tmp" or p.name.startswith(".review-loops-") and p.suffix != ".json"]
        self.assertEqual([], leftovers)
        # Store never writes outside the plugin data directory.
        self.assertFalse((self.base / "repo").exists())

    def test_save_batch_atomic_single_replace_and_owner_ordering(self) -> None:
        store = FileLoopStateStore(self.data_dir)
        old_loop = self.make_loop("s1", 10, LoopStatus.WATCHING)
        old_loop.lease_id = "lease-old"
        store.save_loop(old_loop)
        other = self.make_loop("s2", 20, LoopStatus.WATCHING)
        store.save_loop(other)

        state_file = self.data_dir / "review-loops.json"
        inode_before = state_file.stat().st_ino

        superseded = store.snapshot().loop_by_key("s1#10")
        assert superseded is not None
        superseded.pause(PauseReason.SUPERSEDED_BY_ATTACH, self.now + 10)
        new_loop = self.make_loop("s1", 11, LoopStatus.PENDING)
        store.save_batch((superseded, new_loop))

        inode_after = state_file.stat().st_ino
        self.assertNotEqual(inode_before, inode_after)
        snap = store.snapshot()
        self.assertEqual("s1#11", snap.session_owners["s1"])
        self.assertEqual("s2#20", snap.session_owners["s2"])
        saved_old = snap.loop_by_key("s1#10")
        assert saved_old is not None
        self.assertEqual(LoopStatus.PAUSED, saved_old.status)
        self.assertEqual(PauseReason.SUPERSEDED_BY_ATTACH, saved_old.pause_reason)
        self.assertEqual("", saved_old.lease_id)
        self.assertGreater(saved_old.lease_generation, 0)
        self.assertEqual(0o600, stat.S_IMODE(state_file.stat().st_mode))

        # A batch whose final entry for a session is terminal releases the slot in the same commit,
        # and stopping a non-current loop never clears the current owner's mapping.
        terminal_new = self.make_loop("s1", 11, LoopStatus.PENDING)
        terminal_new.stop(self.now + 20)
        store.save_batch((self.make_loop("s1", 12, LoopStatus.WATCHING), terminal_new))
        snap2 = store.snapshot()
        self.assertEqual("s1#12", snap2.session_owners["s1"])
        self.assertIsNotNone(snap2.loop_by_key("s1#11"))
        store.save_batch((terminal_new,))
        snap3 = store.snapshot()
        self.assertEqual("s1#12", snap3.session_owners["s1"])
        store.save_batch((self.make_loop("s1", 13, LoopStatus.WATCHING), self.make_loop("s1", 13, LoopStatus.STOPPED)))
        self.assertNotIn("s1", store.snapshot().session_owners)
        self.assertEqual("s2#20", store.snapshot().session_owners["s2"])
        leftovers = [p.name for p in self.data_dir.iterdir() if p.name.startswith(".review-loops-")]
        self.assertEqual([], leftovers)

    def test_concurrent_writers_under_exclusive_lock_lose_no_updates(self) -> None:
        def writer(idx: int) -> None:
            store = FileLoopStateStore(self.data_dir)
            for j in range(8):
                loop = self.make_loop(f"session-{idx}", idx * 100 + j + 1)
                store.save_loop(loop)

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(writer, range(8)))

        snap = FileLoopStateStore(self.data_dir).snapshot()
        self.assertEqual(64, len(snap.loops))
        self.assertEqual(8, len(snap.session_owners), "one unique loop slot mapping per root session")
        for idx in range(8):
            self.assertEqual(f"session-{idx}#{idx * 100 + 8}", snap.session_owners[f"session-{idx}"])
        leftovers = list(self.data_dir.glob("*.tmp")) + [
            p for p in self.data_dir.iterdir() if p.name.startswith(".review-loops-") and p.suffix != ".json"
        ]
        self.assertEqual([], leftovers)

    def test_read_snapshot_creates_nothing_and_never_touches_files_or_exclusive_lock(self) -> None:
        absent_store = FileLoopStateStore(self.data_dir / "never-created")
        self.assertEqual((), absent_store.snapshot().loops)
        self.assertFalse((self.data_dir / "never-created").exists(), "read must not mkdir")

        store = FileLoopStateStore(self.data_dir)
        store.save_loop(self.make_loop("s1", 10))
        before = self.tree_fingerprint(self.data_dir)
        for _ in range(5):
            self.assertEqual(1, len(store.snapshot().loops))
        self.assertEqual(before, self.tree_fingerprint(self.data_dir))

        # Shared lock held by another reader must not block snapshot (no exclusive write lock).
        lock_path = self.data_dir / "review-loops.lock"
        fd = os.open(str(lock_path), os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH)
            done: list[bool] = []

            def reader() -> None:
                assert FileLoopStateStore(self.data_dir).snapshot().loops
                done.append(True)

            t = threading.Thread(target=reader)
            t.start()
            t.join(timeout=3.0)
            self.assertEqual([True], done, "snapshot must not acquire exclusive write lock")
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

        # Even when only the JSON file exists (no lock file), snapshot works without creating a lock file.
        (self.data_dir / "review-loops.lock").unlink()
        self.assertEqual(1, len(store.snapshot().loops))
        self.assertFalse((self.data_dir / "review-loops.lock").exists())

    def test_corrupted_state_never_blindly_overwritten_and_snapshot_reports(self) -> None:
        store = FileLoopStateStore(self.data_dir)
        store.save_loop(self.make_loop("s1", 10))
        state_file = self.data_dir / "review-loops.json"

        for corrupt_bytes in (
            b"{not valid json",
            json.dumps({"version": 1, "loops": {"k": {"status": "bogus"}}}).encode(),
            json.dumps({"version": 1, "loops": "not-a-dict"}).encode(),
            json.dumps({"version": 1, "loops": {}, "session_owners": {"s1": "s1#404"}}).encode(),
        ):
            with self.subTest(corrupt=corrupt_bytes[:20]):
                state_file.write_bytes(corrupt_bytes)
                with self.assertRaises(ReviewStateCorruptedError):
                    store.snapshot()
                with self.assertRaises(ReviewStateCorruptedError):
                    store.save_loop(self.make_loop("s1", 99))
                self.assertEqual(corrupt_bytes, state_file.read_bytes(), "corrupt file untouched")

    def test_missing_plugin_data_dir_degrades_reads_safely_and_refuses_repo_writes(self) -> None:
        store = FileLoopStateStore(None)
        self.assertEqual((), store.snapshot().loops)
        with self.assertRaises(ReviewPortError):
            store.save_loop(self.make_loop("s1", 10))
        self.assertFalse(list(self.base.iterdir()))
        self.assertTrue(isinstance(FileLoopStateStore(self.data_dir), LoopStateStore))


if __name__ == "__main__":
    unittest.main()
