"""SP-02 — mount table parsing & queries (synthetic /proc/mounts text only)."""
from __future__ import annotations

import ast
import os
import sys
from pathlib import Path

import pytest

import hf_analyst.models as models_mod
import hf_analyst.scanner as scanner_mod
from hf_analyst.scanner import (
    DEFAULT_PROC_MOUNTS,
    MountInfo,
    MountTable,
    find_mount,
    read_mounts,
)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def write_mounts_file(tmp_path: Path, text: str) -> Path:
    p = tmp_path / "mounts.txt"
    p.write_text(text, encoding="utf-8")
    return p


def info(device: str, mp: str, fstype: str = "ext4", options: tuple[str, ...] = ("rw",)) -> MountInfo:
    return MountInfo(device=device, mountpoint=Path(mp), fstype=fstype, options=options,
                     read_only="ro" in options)


# --------------------------------------------------------------------------- #
# req. 1 — parsing
# --------------------------------------------------------------------------- #
def test_parses_fields_and_octal_escapes(tmp_path):
    text = (
        "/dev/sdb1 /data ext4 rw,relatime,discard 0 0\n"
        r"/dev/disk\134one /mnt/back\040slash ext4 rw 0 0" + "\n"
        r"tmpfs /run/x tmpfs rw,nosuid,no\137exec\040me 0 0" + "\n"
    )
    table = read_mounts(write_mounts_file(tmp_path, text))
    assert len(table) == 3
    assert table.warnings == []

    by_mp = {str(i.mountpoint): i for i in table}
    a = by_mp["/data"]
    assert (a.device, a.fstype) == ("/dev/sdb1", "ext4")
    assert a.options == ("rw", "relatime", "discard")  # dump/pass ignored
    assert not a.read_only

    b = by_mp["/mnt/back slash"]              # \040 -> space in mountpoint
    assert b.device == "/dev/disk\\one"       # \134 -> backslash

    c = by_mp["/run/x"]
    assert c.options == ("rw", "nosuid", "no_exec me")  # escapes decoded inside options too


def test_read_only_from_ro_option_not_substring(tmp_path):
    text = (
        "/dev/sdc1 /cold ext4 ro,noatime 0 0\n"
        "/dev/sdd1 /rwext ext4 rw,relatime,errors=remount-ro 0 0\n"
    )
    table = read_mounts(write_mounts_file(tmp_path, text))
    by_mp = {str(i.mountpoint): i for i in table}
    assert by_mp["/cold"].read_only is True
    # 'ro' inside 'remount-ro' must NOT count — options are comma-membership.
    assert by_mp["/rwext"].read_only is False


def test_later_line_overrides_same_mountpoint(tmp_path):
    text = (
        "/dev/sdb1 /data ext4 rw 0 0\n"
        "/dev/nvme0n1p1 /solo ext4 rw 0 0\n"
        "/dev/xfs1 /data xfs rw 0 0\n"   # same mountpoint again → wins
    )
    table = read_mounts(write_mounts_file(tmp_path, text))
    assert len(table) == 2
    got = table.for_path("/data/models--a--b")
    assert got is not None and got.device == "/dev/xfs1" and got.fstype == "xfs"
    assert sorted(str(p) for p in table.mountpoints()) == ["/data", "/solo"]


def test_malformed_and_blank_lines(tmp_path):
    text = (
        "\n"
        "   \n"
        "garbage\n"                       # 1 field  → malformed
        "one two three\n"                 # 3 fields → malformed
        "/dev/sdb1 /data ext4 rw 0 0\n"  # the only good line
    )
    table = read_mounts(write_mounts_file(tmp_path, text))
    assert len(table) == 1
    assert len(table.warnings) == 2  # blank lines are silent, malformed ones reported
    assert all("malformed" in w for w in table.warnings)
    assert any(":4:" in w for w in table.warnings)  # line numbers included


def test_missing_file_yields_empty_table_with_warning(tmp_path):
    table = read_mounts(tmp_path / "no-such-mounts-file")
    assert len(table) == 0
    assert len(table.warnings) == 1
    assert "cannot read" in table.warnings[0]


def test_unreadable_file_directory_as_source(tmp_path):
    # open() on a directory raises IsADirectoryError (an OSError) — must not escape.
    table = read_mounts(tmp_path)
    assert len(table) == 0
    assert len(table.warnings) == 1


# --------------------------------------------------------------------------- #
# req. 2 — queries
# --------------------------------------------------------------------------- #
def test_for_path_longest_prefix_componentwise():
    table = MountTable(entries=[
        info("rootfs", "/"),
        info("devA", "/mnt-x/a"),
        info("devB", "/mnt-x/ab"),
    ])
    assert table.for_path("/mnt-x/ab/model.gguf").mountpoint == Path("/mnt-x/ab")
    assert table.for_path("/mnt-x/a/sub/deep/f").mountpoint == Path("/mnt-x/a")
    # component-wise: /home/a must not match /home/ab — here '/mnt-x/abc' vs '/mnt-x/ab'
    assert table.for_path("/mnt-x/abc/x").mountpoint == Path("/")
    assert table.for_path("/mnt-x/a").mountpoint == Path("/mnt-x/a")  # exact match

    partial = MountTable(entries=[info("devA", "/mnt-x/a")])
    assert partial.for_path("/mnt-x/ab/x") is None      # no '/' entry → unmatched
    assert partial.for_path("/elsewhere") is None


def test_for_path_handles_real_dirs_under_tmp(tmp_path):
    deep = tmp_path / "q" / "sub"
    deep.mkdir(parents=True)
    table = MountTable(entries=[info("tmpfsdev", str(tmp_path)), info("rootfs", "/")])
    got = table.for_path(deep / "file.bin")  # nonexistent tail is fine (strict=False)
    assert got is not None and got.mountpoint == tmp_path


def test_bind_detection_duplicate_device_and_fstype():
    table = MountTable(entries=[
        info("/dev/sdb1", "/data"),
        info("/dev/sdb1", "/data2"),      # same device twice → both bind
        info("/dev/nvme0n1p1", "/solo"),  # unique ext4 → not bind
        MountInfo(device="none-unique", mountpoint=Path("/bindy"), fstype="none",
                  options=("ro",), read_only=True),
    ])
    by_dev = {i.device: i for i in table}
    assert by_dev["/dev/sdb1"].is_bind is True
    assert [i.is_bind for i in table if i.mountpoint == Path("/data2")][0] is True
    assert by_dev["/dev/nvme0n1p1"].is_bind is False
    assert by_dev["none-unique"].is_bind is True  # fstype 'none' → bind per spec


def test_is_read_only_access_fallback_on_unknown_mount(tmp_path):
    empty = MountTable()
    writable = tmp_path / "rw-dir"
    writable.mkdir()
    assert empty.is_read_only(writable) is False          # access(W_OK) ok
    assert empty.is_read_only(tmp_path / "missing-dir") is False  # missing + unknown → False

    if os.geteuid() == 0:
        pytest.skip("root bypasses write-permission checks")
    ro_dir = tmp_path / "ro-dir"
    ro_dir.mkdir()
    os.chmod(ro_dir, 0o555)
    try:
        assert empty.is_read_only(ro_dir) is True         # no write bit → access fails
    finally:
        os.chmod(ro_dir, 0o755)


def test_is_mountpoint_table_match_or_kernel(monkeypatch):
    table = MountTable(entries=[info("devA", "/data")])
    monkeypatch.setattr("os.path.ismount", lambda p: False)
    assert table.is_mountpoint("/data") is True       # table match
    assert table.is_mountpoint("/data/x") is False
    assert table.is_mountpoint("/elsewhere") is False

    monkeypatch.setattr("os.path.ismount", lambda p: str(p) == "/fakekernel")
    assert table.is_mountpoint("/fakekernel") is True  # kernel says so, table doesn't know it


def test_find_mount_delegates_to_table(tmp_path):
    table = read_mounts(write_mounts_file(tmp_path, "/dev/sdb1 /data ext4 rw 0 0\n"))
    assert find_mount("/data/x", mounts=table) is not None
    assert find_mount("/data/x", mounts=table).device == "/dev/sdb1"
    # no table given → reads the real /proc/mounts once; must not raise.
    result = find_mount("/")
    assert result is None or isinstance(result, MountInfo)


# --------------------------------------------------------------------------- #
# module hygiene (acceptance: stdlib-only scanner)
# --------------------------------------------------------------------------- #
def test_scanner_imports_are_stdlib_only():
    src = Path(scanner_mod.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    allowed_local = {"hf_analyst", "__future__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:            # relative import inside the package
                continue
            names = [node.module or ""]
        else:
            continue
        for name in names:
            root_pkg = name.split(".")[0]
            assert root_pkg in sys.stdlib_module_names or root_pkg in allowed_local, (
                f"scanner.py must not import third-party {name!r}"
            )


def test_mount_info_is_the_models_contract_type():
    # SP-02 re-exports the SP-01 contract type; it must be the same object.
    assert scanner_mod.MountInfo is models_mod.MountInfo
