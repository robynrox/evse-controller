"""Identify the running deployment without hand-maintained version strings.

A bare-metal checkout can use Git directly.  A container should not depend on
Git being installed or on ``.git`` being copied into the image, so the same
module also reads a small ``BUILD_INFO.json`` written at image-build time (or
equivalent environment variables).
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import json
import os
from pathlib import Path
import subprocess
from typing import Optional

from evse_controller.planner.version import SOLVER_VERSION


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_INFO_FILE = PROJECT_ROOT / "BUILD_INFO.json"


def _run_git(root: Path, *args: str) -> Optional[str]:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value or None


def _git_info(root: Path) -> Optional[dict]:
    commit = _run_git(root, "rev-parse", "HEAD")
    if commit is None:
        return None
    ref = _run_git(root, "rev-parse", "--abbrev-ref", "HEAD")
    status = _run_git(
        root, "status", "--porcelain", "--untracked-files=no"
    )
    return {
        "commit": commit,
        "ref": ref or "unknown",
        "dirty": bool(status),
        "built_at": None,
        "source": "git",
    }


def _file_info(path: Path) -> Optional[dict]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return None
    if not isinstance(payload, dict) or not payload.get("commit"):
        return None
    return payload


def _env_info() -> Optional[dict]:
    commit = os.environ.get("EVSE_BUILD_COMMIT")
    if not commit:
        return None
    dirty_value = os.environ.get("EVSE_BUILD_DIRTY", "").strip().lower()
    dirty: Optional[bool]
    if dirty_value in ("1", "true", "yes", "dirty"):
        dirty = True
    elif dirty_value in ("0", "false", "no", "clean"):
        dirty = False
    else:
        dirty = None
    return {
        "commit": commit,
        "ref": os.environ.get("EVSE_BUILD_REF") or "unknown",
        "dirty": dirty,
        "built_at": os.environ.get("EVSE_BUILD_TIME"),
        "source": "environment",
    }


@dataclass(frozen=True)
class BuildInfo:
    commit: str
    ref: str
    dirty: Optional[bool]
    built_at: Optional[str]
    source: str
    solver_version: str = SOLVER_VERSION

    @property
    def short_commit(self) -> str:
        return self.commit[:12]

    def as_dict(self) -> dict:
        return {
            "commit": self.commit,
            "short_commit": self.short_commit,
            "ref": self.ref,
            "dirty": self.dirty,
            "built_at": self.built_at,
            "source": self.source,
            "solver_version": self.solver_version,
        }

    def summary(self) -> str:
        dirty = "dirty" if self.dirty else "clean"
        if self.dirty is None:
            dirty = "dirty unknown"
        text = (
            f"commit={self.short_commit} ref={self.ref} "
            f"{dirty} source={self.source} "
            f"solver={self.solver_version}"
        )
        if self.built_at:
            text += f" built={self.built_at}"
        return text


def resolve_build_info(
    *,
    root: Optional[Path] = None,
    info_file: Optional[Path] = None,
    use_git: bool = True,
) -> BuildInfo:
    """Resolve deployment identity from the first available source.

    Order: explicit build-info file, environment variables, runtime Git, then
    an explicit unknown.  The file is what a container image should provide;
    Git is the convenient path for a bare-metal checkout.
    """
    base = Path(root) if root is not None else PROJECT_ROOT
    explicit_file = info_file
    if explicit_file is None:
        env_file = os.environ.get("EVSE_BUILD_INFO_FILE")
        explicit_file = Path(env_file) if env_file else base / "BUILD_INFO.json"

    payload = _file_info(explicit_file)
    if payload is None:
        payload = _env_info()
    if payload is None and use_git:
        payload = _git_info(base)
    if payload is None:
        payload = {
            "commit": "unknown",
            "ref": "unknown",
            "dirty": None,
            "built_at": None,
            "source": "unknown",
        }

    return BuildInfo(
        commit=str(payload.get("commit") or "unknown"),
        ref=str(payload.get("ref") or "unknown"),
        dirty=payload.get("dirty"),
        built_at=payload.get("built_at"),
        source=str(payload.get("source") or "unknown"),
    )


@lru_cache(maxsize=1)
def current_build_info() -> BuildInfo:
    """The deployment identity for this process."""
    return resolve_build_info()
