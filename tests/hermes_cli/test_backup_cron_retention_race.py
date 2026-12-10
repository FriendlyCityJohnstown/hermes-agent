"""The cron output retention task can run between a full archive's scan and write."""

import errno
import zipfile
from argparse import Namespace
from pathlib import Path

import pytest

from hermes_cli import backup


def _remove_after_backup_scan(monkeypatch, removed_path):
    original = backup._iter_backup_files

    def scan(*args, **kwargs):
        entries = list(original(*args, **kwargs))
        removed_path.unlink()
        yield from entries

    monkeypatch.setattr(backup, "_iter_backup_files", scan)


@pytest.mark.parametrize("home_name", [".", "profiles/coder"])
@pytest.mark.parametrize("automatic", [False, True], ids=["manual", "automatic"])
def test_backup_survives_expired_cron_output(home_name, automatic, tmp_path, monkeypatch):
    root = tmp_path / "hermes"
    output = root / home_name / "cron/output/example"
    output.mkdir(parents=True)
    expired = output / "2026-12-09_17-59-34.md"
    expired.write_text("old")
    retained = output / "2026-12-09_18-00-34.md"
    retained.write_text("new")
    _remove_after_backup_scan(monkeypatch, expired)

    if automatic:
        archive_path = backup.create_pre_update_backup(root)
        assert archive_path is not None
    else:
        monkeypatch.setenv("HERMES_HOME", str(root))
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        archive_path = tmp_path / "manual.zip"
        assert backup.run_backup(Namespace(output=str(archive_path)))

    with zipfile.ZipFile(archive_path) as archive:
        assert archive.read(retained.relative_to(root).as_posix()) == b"new"
        assert expired.relative_to(root).as_posix() not in archive.namelist()


@pytest.mark.parametrize("rel", [
    "cron/jobs.json",
    "cron/output/example/monitor-snapshot.json",
    "cron/output/example/notes.md",
    "skills/example/cron/output/job/2026-12-09_17-59-34.md",
])
def test_backup_reports_other_disappearing_files(rel, tmp_path, monkeypatch):
    root = tmp_path / "hermes"
    removed = root / rel
    removed.parent.mkdir(parents=True)
    removed.write_text("will disappear")
    (root / "config.yaml").write_text("model: {}")
    _remove_after_backup_scan(monkeypatch, removed)

    assert backup.create_pre_update_backup(root) is None
    assert len(list((root / "backups").glob("*.incomplete.zip"))) == 1


@pytest.mark.parametrize("error", [PermissionError, FileNotFoundError])
def test_backup_reports_other_errors_writing_cron_output(error, tmp_path, monkeypatch):
    root = tmp_path / "hermes"
    output = root / "cron/output/example/2026-12-09_17-59-34.md"
    output.parent.mkdir(parents=True)
    output.write_text("stored output")
    (root / "config.yaml").write_text("model: {}")
    write = backup._write_zip_file

    def write_zip_file(archive, path, name):
        if path == output:
            if error is PermissionError:
                raise PermissionError(errno.EACCES, "read denied", str(path))
            raise FileNotFoundError(errno.ENOENT, "destination missing", str(tmp_path / "other"))
        return write(archive, path, name)

    monkeypatch.setattr(backup, "_write_zip_file", write_zip_file)
    assert backup.create_pre_update_backup(root) is None
    assert len(list((root / "backups").glob("*.incomplete.zip"))) == 1
