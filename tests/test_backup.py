"""Tests for backup retention."""

from pathlib import Path

import pytest

from devctl.core import backup


@pytest.fixture
def backups_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    backups_dir = tmp_path / "backups"
    backups_dir.mkdir()
    monkeypatch.setattr(backup, "get_backups_dir", lambda: backups_dir)
    return backups_dir


def _make_backup(backups_dir: Path, slug: str, timestamp: str) -> Path:
    path = backups_dir / f"{slug}-{timestamp}"
    path.mkdir()
    (path / "marker.txt").write_text(timestamp)
    return path


def test_parse_backup_name() -> None:
    assert backup._parse_backup_name("org-repo-20260323T053124Z") == (
        "org-repo",
        "20260323T053124Z",
    )
    assert backup._parse_backup_name("WorkIndia-Private-wi-ai-collab-kit-20260713T060758Z") == (
        "WorkIndia-Private-wi-ai-collab-kit",
        "20260713T060758Z",
    )
    assert backup._parse_backup_name("not-a-backup") is None


def test_prune_backups_keeps_newest_per_slug(backups_home: Path) -> None:
    slug = "org-repo"
    oldest = _make_backup(backups_home, slug, "20260101T000000Z")
    second_oldest = _make_backup(backups_home, slug, "20260102T000000Z")
    keep_3 = _make_backup(backups_home, slug, "20260103T000000Z")
    keep_4 = _make_backup(backups_home, slug, "20260104T000000Z")
    newest = _make_backup(backups_home, slug, "20260105T000000Z")

    deleted = backup.prune_backups(slug=slug, env={"DEVCTL_BACKUP_RETENTION_COUNT": "3"})

    assert oldest in deleted
    assert second_oldest in deleted
    assert keep_3.exists()
    assert keep_4.exists()
    assert newest.exists()
    assert not oldest.exists()
    assert not second_oldest.exists()


def test_prune_backups_respects_slug_filter(backups_home: Path) -> None:
    old_a = _make_backup(backups_home, "repo-a", "20260101T000000Z")
    old_b = _make_backup(backups_home, "repo-b", "20260101T000000Z")
    _make_backup(backups_home, "repo-a", "20260102T000000Z")
    _make_backup(backups_home, "repo-b", "20260102T000000Z")

    deleted = backup.prune_backups(slug="repo-a", env={"DEVCTL_BACKUP_RETENTION_COUNT": "1"})

    assert deleted == [old_a]
    assert not old_a.exists()
    assert old_b.exists()


def test_prune_backups_disabled(backups_home: Path) -> None:
    old = _make_backup(backups_home, "org-repo", "20260101T000000Z")
    _make_backup(backups_home, "org-repo", "20260102T000000Z")

    deleted = backup.prune_backups(env={"DEVCTL_BACKUP_RETENTION_DISABLED": "1"})

    assert deleted == []
    assert old.exists()


def test_prune_backups_dry_run(backups_home: Path) -> None:
    old = _make_backup(backups_home, "org-repo", "20260101T000000Z")
    _make_backup(backups_home, "org-repo", "20260102T000000Z")

    deleted = backup.prune_backups(
        env={"DEVCTL_BACKUP_RETENTION_COUNT": "1"},
        dry_run=True,
    )

    assert deleted == [old]
    assert old.exists()


def test_backup_target_creates_snapshot(backups_home: Path, tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (target / "rules").mkdir()
    (target / "rules" / "a.md").write_text("rule")

    result = backup.backup_target(target, "org-repo")

    assert result is not None
    assert result.exists()
    assert (result / "rules" / "a.md").read_text() == "rule"


def test_apply_protocols_prunes_old_backups(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from devctl.core.protocol_engine import apply_protocols

    backups_dir = tmp_path / "backups"
    backups_dir.mkdir()
    monkeypatch.setattr(backup, "get_backups_dir", lambda: backups_dir)

    slug = "test-slug"
    for ts in ("20260101T000000Z", "20260102T000000Z", "20260103T000000Z", "20260104T000000Z"):
        _make_backup(backups_dir, slug, ts)

    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "file.txt").write_text("new")
    target = tmp_path / "target"
    target.mkdir()
    (target / "existing.txt").write_text("old")
    (repo / "protocol.yaml").write_text(
        f"""
version: v1
protocols:
  - name: test
    type: file_sync
    source: src
    target: {target}
"""
    )

    apply_protocols(repo, slug, do_backup=True)

    remaining = sorted(p.name for p in backups_dir.iterdir() if p.is_dir())
    assert len(remaining) == 3
    assert "test-slug-20260101T000000Z" not in remaining
    assert "test-slug-20260102T000000Z" not in remaining
    assert any(name.startswith("test-slug-2026") and name.endswith("Z") for name in remaining)


@pytest.fixture
def frozen_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every backup in the test start in the same UTC second."""
    from datetime import UTC, datetime

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: ANN001, ANN206
            return datetime(2026, 12, 11, 8, 58, 19, tzinfo=UTC)

    monkeypatch.setattr(backup, "datetime", _FrozenDatetime)


def _make_target(parent: Path, name: str, marker: str) -> Path:
    target = parent / name
    (target / "skills").mkdir(parents=True)
    (target / "skills" / "marker.txt").write_text(marker)
    return target


def test_backup_target_two_targets_same_second(
    backups_home: Path, tmp_path: Path, frozen_clock: None
) -> None:
    """Two protocols backed up within one second must not collide (Errno 17)."""
    cursor = _make_target(tmp_path / "home", ".cursor", "cursor")
    claude = _make_target(tmp_path / "home", ".claude", "claude")

    cursor_backup = backup.backup_target(cursor, "org-repo")
    claude_backup = backup.backup_target(claude, "org-repo")

    run_dir = backups_home / "org-repo-20261211T085819Z"
    assert cursor_backup == run_dir / ".cursor"
    assert claude_backup == run_dir / ".claude"
    assert (cursor_backup / "skills" / "marker.txt").read_text() == "cursor"
    assert (claude_backup / "skills" / "marker.txt").read_text() == "claude"
    assert [p.name for p in backups_home.iterdir()] == [run_dir.name]


def test_backup_target_same_name_targets_same_second(
    backups_home: Path, tmp_path: Path, frozen_clock: None
) -> None:
    """Targets that share a folder name in the same second get separate sub-folders."""
    first = _make_target(tmp_path / "a", "skills", "first")
    second = _make_target(tmp_path / "b", "skills", "second")

    first_backup = backup.backup_target(first, "org-repo")
    second_backup = backup.backup_target(second, "org-repo")

    assert first_backup != second_backup
    assert first_backup.parent == second_backup.parent
    assert (first_backup / "skills" / "marker.txt").read_text() == "first"
    assert (second_backup / "skills" / "marker.txt").read_text() == "second"


def test_prune_backups_counts_runs_with_multiple_targets(
    backups_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retention counts timestamp folders; a folder can hold several targets' backups."""
    from datetime import UTC, datetime

    for second in range(5):
        class _Clock(datetime):
            @classmethod
            def now(cls, tz=None, _s=second):  # noqa: ANN001, ANN206
                return datetime(2026, 12, 11, 8, 58, _s, tzinfo=UTC)

        monkeypatch.setattr(backup, "datetime", _Clock)
        backup.backup_target(_make_target(tmp_path / f"run{second}", ".cursor", "c"), "org-repo")
        backup.backup_target(_make_target(tmp_path / f"run{second}", ".claude", "c"), "org-repo")

    backup.prune_backups("org-repo")

    kept = sorted(p.name for p in backups_home.iterdir())
    assert kept == [f"org-repo-20261211T08580{s}Z" for s in (2, 3, 4)]
    for name in kept:
        assert sorted(p.name for p in (backups_home / name).iterdir()) == [".claude", ".cursor"]
