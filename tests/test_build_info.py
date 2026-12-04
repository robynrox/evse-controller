"""Runtime deployment identity from a file, environment or Git."""

import json
from pathlib import Path
import subprocess

from evse_controller.build_info import resolve_build_info


def test_build_info_file_wins_over_git(tmp_path):
    info_file = tmp_path / "BUILD_INFO.json"
    info_file.write_text(
        json.dumps(
            {
                "commit": "abcdef1234567890",
                "ref": "main",
                "dirty": False,
                "built_at": "2026-12-04T15:39:00Z",
                "source": "docker-build",
            }
        )
    )

    info = resolve_build_info(
        root=tmp_path, info_file=info_file, use_git=False
    )

    assert info.commit == "abcdef1234567890"
    assert info.short_commit == "abcdef123456"
    assert info.ref == "main"
    assert info.dirty is False
    assert info.source == "docker-build"
    assert "commit=abcdef123456" in info.summary()


def test_environment_can_supply_build_info(tmp_path, monkeypatch):
    monkeypatch.setenv("EVSE_BUILD_COMMIT", "1234567890abcdef")
    monkeypatch.setenv("EVSE_BUILD_REF", "release")
    monkeypatch.setenv("EVSE_BUILD_DIRTY", "true")
    monkeypatch.setenv("EVSE_BUILD_TIME", "2026-12-04T15:39:00Z")

    info = resolve_build_info(
        root=tmp_path,
        info_file=tmp_path / "missing.json",
        use_git=False,
    )

    assert info.commit == "1234567890abcdef"
    assert info.ref == "release"
    assert info.dirty is True
    assert info.source == "environment"


def test_git_fallback_reports_commit_and_dirty_state(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=tmp_path,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=tmp_path,
        check=True,
    )
    tracked = tmp_path / "app.py"
    tracked.write_text("print('hello')\n")
    subprocess.run(["git", "add", "app.py"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", "initial"], cwd=tmp_path, check=True
    )
    expected = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    info = resolve_build_info(
        root=tmp_path,
        info_file=tmp_path / "missing.json",
    )
    assert info.commit == expected
    assert info.dirty is False
    assert info.source == "git"

    tracked.write_text("print('changed')\n")
    dirty = resolve_build_info(
        root=tmp_path,
        info_file=tmp_path / "missing.json",
    )
    assert dirty.dirty is True


def test_unknown_when_no_source_is_available(tmp_path, monkeypatch):
    for name in (
        "EVSE_BUILD_COMMIT",
        "EVSE_BUILD_REF",
        "EVSE_BUILD_DIRTY",
        "EVSE_BUILD_TIME",
        "EVSE_BUILD_INFO_FILE",
    ):
        monkeypatch.delenv(name, raising=False)

    info = resolve_build_info(
        root=tmp_path,
        info_file=tmp_path / "missing.json",
        use_git=False,
    )

    assert info.commit == "unknown"
    assert info.source == "unknown"
    assert info.dirty is None
