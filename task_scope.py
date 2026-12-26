# -*- coding: utf-8 -*-
"""Task-owned scratch space with Rust-style drop semantics.

Only paths under ``workspace/task_scope/<task_id>`` are ever deleted.  User
files, downloads, backups and secrets are outside this root and are never
touched.  Tools may explicitly promote a path; ``deliver_file`` marks its
source as delivered (the delivery layer has already copied it).
"""
from __future__ import annotations

import os
import shutil
import time
import uuid
from contextvars import ContextVar
from pathlib import Path
from typing import Dict, Optional

_PROJECT_ROOT = Path(os.environ.get("PROJECT_ROOT") or Path(__file__).resolve().parent)
_SCOPE_ROOT = _PROJECT_ROOT / "workspace" / "task_scope"
_CURRENT = ContextVar("hcq_task_scope", default=None)


def current_scope():
    return _CURRENT.get()


class TaskScope:
    def __init__(self, task_id: str = "", session_id: str = ""):
        safe_id = str(task_id or ("task-" + uuid.uuid4().hex[:12]))
        safe_id = "".join(ch for ch in safe_id if ch.isalnum() or ch in "-_.")[:80] or "task"
        self.task_id = safe_id
        self.session_id = str(session_id or "")
        self.root = _SCOPE_ROOT / safe_id
        self.tmp = self.root / "tmp"
        self.evidence = self.root / "evidence"
        self.out = self.root / "out"
        self._tracked: Dict[str, str] = {}
        self._token = None
        self.tmp.mkdir(parents=True, exist_ok=True)
        self.evidence.mkdir(parents=True, exist_ok=True)
        self.out.mkdir(parents=True, exist_ok=True)
        try:
            (self.root / ".active").write_text(str(time.time()), encoding="utf-8")
        except Exception:
            pass
        self._sweep_stale()

    def __enter__(self):
        self._token = _CURRENT.set(self)
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            self.cleanup()
        finally:
            if self._token is not None:
                _CURRENT.reset(self._token)
        return False

    def _owned(self, path) -> Optional[Path]:
        try:
            p = Path(str(path)).expanduser().resolve()
            p.relative_to(self.root.resolve())
            return p
        except Exception:
            return None

    def track(self, path, kind: str = "ephemeral") -> Optional[Path]:
        """Track an owned path.  Outside the task root this is a no-op."""
        p = self._owned(path)
        if p is None:
            return None
        self._tracked[str(p)] = kind if kind in ("ephemeral", "delivered", "keep") else "ephemeral"
        return p

    def promote(self, path, delivered: bool = False) -> Optional[Path]:
        """Mark a tracked source as kept, or as delivered (source can be removed)."""
        p = self._owned(path)
        if p is None:
            return None
        if str(p) not in self._tracked:
            self._tracked[str(p)] = "ephemeral"
        self._tracked[str(p)] = "delivered" if delivered else "keep"
        return p

    def env(self) -> dict:
        """Environment for child shells: temporary files land inside this scope."""
        env = dict(os.environ)
        env["HCQ_TASK_DIR"] = str(self.root)
        env["HCQ_TASK_TMP"] = str(self.tmp)
        env["TMPDIR"] = str(self.tmp)
        env["TMP"] = str(self.tmp)
        env["TEMP"] = str(self.tmp)
        return env

    def cleanup(self) -> dict:
        deleted = []
        kept = []
        for raw, kind in list(self._tracked.items()):
            p = Path(raw)
            try:
                if not p.exists():
                    continue
                if kind == "keep":
                    kept.append(str(p))
                    continue
                if p.is_dir():
                    shutil.rmtree(p, ignore_errors=True)
                else:
                    p.unlink()
                deleted.append(str(p))
            except Exception:
                kept.append(str(p))

        try:
            (self.root / ".active").unlink(missing_ok=True)
        except Exception:
            pass
        if not kept:
            shutil.rmtree(self.root, ignore_errors=True)
            try:
                _SCOPE_ROOT.rmdir()
            except Exception:
                pass
        # P5：任务回收时顺带清理超过 7 天的文件快照（只清 workspace/snapshots 内过期轮次）
        try:
            from plugins.core_utils.file_snapshot import gc as _snapshot_gc
            _snapshot_gc()
        except Exception:
            pass
        return {
            "task_id": self.task_id,
            "session_id": self.session_id,
            "deleted": len(deleted),
            "kept": len(kept),
            "deleted_paths": deleted[:20],
        }

    @classmethod
    def _sweep_stale(cls, max_age_hours: float = 24.0) -> int:
        """Remove crashed task dirs older than max_age_hours; never user roots."""
        if not _SCOPE_ROOT.exists():
            return 0
        cutoff = time.time() - max_age_hours * 3600
        removed = 0
        try:
            for child in _SCOPE_ROOT.iterdir():
                if not child.is_dir():
                    continue
                try:
                    if child.stat().st_mtime >= cutoff:
                        continue
                    shutil.rmtree(child, ignore_errors=True)
                    removed += 1
                except Exception:
                    continue
        except Exception:
            return removed
        return removed


def track_artifact(path, kind: str = "ephemeral"):
    scope = current_scope()
    return scope.track(path, kind) if scope else None


def promote_artifact(path, delivered: bool = False):
    scope = current_scope()
    return scope.promote(path, delivered=delivered) if scope else None


def task_env() -> Optional[dict]:
    scope = current_scope()
    return scope.env() if scope else None
