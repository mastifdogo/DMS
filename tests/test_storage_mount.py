from pathlib import Path

from docwiki import storage


def test_is_mount_reads_the_mount_table(tmp_path):
    assert storage.is_mount(Path("/proc")) is True
    assert storage.is_mount(tmp_path) is False
    assert storage.is_mount(tmp_path / "missing") is False
