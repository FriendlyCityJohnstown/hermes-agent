"""Full archive regressions for the Hermes-managed Chromium CDP profile."""

import os
import zipfile
from datetime import UTC, datetime

from hermes_cli.backup import _iter_backup_files, create_pre_update_backup


def test_prunes_chrome_debug_gpu_cache_at_profile_roots_only(tmp_path):
    root = tmp_path / "hermes"
    gpu_cache = "chrome-debug/GPUPersistentCache/DawnGraphiteCache/cache.db"
    discarded = [gpu_cache, f"profiles/coder/{gpu_cache}"]
    preserved = [
        "chrome-debug/Default/Network/Cookies",
        "profiles/coder/chrome-debug/Default/Login Data",
        f"skills/example/{gpu_cache}",
    ]
    for rel in discarded + preserved:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"data")

    files = {rel.as_posix() for _, rel in _iter_backup_files(root, tmp_path / "out.zip")}
    assert files == set(preserved)


def test_pre_update_archive_retains_files_with_pre_1980_mtime(tmp_path):
    home = tmp_path / "hermes"
    rel_path = "chrome-debug/Default/Extensions/example/LICENSE"
    extension_file = home / rel_path
    extension_file.parent.mkdir(parents=True)
    extension_file.write_bytes(b"extension license")
    mtime = datetime(1979, 12, 30, tzinfo=UTC).timestamp()
    os.utime(extension_file, (mtime, mtime))

    archive_path = create_pre_update_backup(home)
    assert archive_path is not None
    with zipfile.ZipFile(archive_path) as archive:
        assert archive.read(rel_path) == b"extension license"
