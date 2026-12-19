"""disks/ntfsfixRun.sh, the root helper that clears an NTFS check mark.

The script runs with every path it touches moved under tmp_path and every
command that could reach a disk replaced by a stub in fixtures/ntfsfix-stubs;
/dev/null stands for the partition, a real path that is never written.
Expected exit statuses are the ones documented in the script's header.
"""

import subprocess
from pathlib import Path

import pytest

HELPER = (
    Path(__file__).parent.parent
    / "usr/share/biglinux/biglinux-settings/disks/ntfsfixRun.sh"
)
STUBS = Path(__file__).parent / "fixtures" / "ntfsfix-stubs"


def patched_helper(root):
    """The helper with its paths under ROOT and the root check passed."""
    text = HELPER.read_text(encoding="utf-8")
    for old, new in (
        ("/run/big-mount", f"{root}/run/big-mount"),
        ("/proc/mounts", f"{root}/proc/mounts"),
        ("/etc/bigmountall-no", f"{root}/etc/bigmountall-no"),
        ("/usr/bin/ntfsfix ", f"{STUBS}/ntfsfix "),
        ("/usr/bin/ntfs-3g.probe ", f"{STUBS}/ntfs-3g.probe "),
        ("export PATH=", f"export PATH={STUBS}:"),
        ('[ "$EUID" -eq 0 ]', "true"),
        ('[ -b "$dev" ]', '[ -e "$dev" ]'),
        ("[[ $smp == /mnt/", f"[[ $smp == {root}/mnt/"),
    ):
        assert old in text, old
        text = text.replace(old, new)
    script = root / "ntfsfixRun.sh"
    script.write_text(text, encoding="utf-8")
    return script


@pytest.fixture
def root(tmp_path):
    """A view-only NTFS partition the boot run mounted at ROOT/mnt/Win, which
    the service mounts again when restarted."""
    (tmp_path / "run/big-mount").mkdir(parents=True)
    (tmp_path / "proc").mkdir()
    (tmp_path / "etc").mkdir()
    (tmp_path / "mnt/Win").mkdir(parents=True)
    (tmp_path / "fake-blkid").write_text("ntfs\n", encoding="utf-8")
    line = f"/dev/null {tmp_path}/mnt/Win lowntfs-3g rw 0 0\n"
    (tmp_path / "proc/mounts").write_text(line, encoding="utf-8")
    (tmp_path / "remount").write_text(line, encoding="utf-8")
    (tmp_path / "run/big-mount/status").write_text(
        f"/dev/null\tU1\t{tmp_path}/mnt/Win\tro\tntfs-readonly\n", encoding="utf-8"
    )
    for log in ("mount.log", "ntfsfix.log", "systemctl.log"):
        (tmp_path / log).touch()
    return tmp_path


def run(root, device="/dev/null", lang="C", **env):
    result = subprocess.run(
        ["bash", str(patched_helper(root)), device],
        env={"TESTROOT": str(root), "PATH": "/usr/bin:/bin", "LANG": lang, **env},
        capture_output=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    return result.returncode, result.stderr


def log(root, name):
    return (root / name).read_text(encoding="utf-8")


def restarted(root):
    return "restart big-mount.service\n" in log(root, "systemctl.log")


def test_repair_clears_and_remounts(root):
    assert run(root)[0] == 0
    assert log(root, "ntfsfix.log") == (
        "ntfs-3g.probe --readwrite /dev/null\nntfsfix -d /dev/null\n"
    )
    assert log(root, "mount.log") == f"umount -- {root}/mnt/Win\n"
    assert restarted(root)


@pytest.mark.parametrize(
    ("env", "remount", "status", "repaired", "words"),
    [
        # Windows still holds the volume: never changed
        ({"PROBE_RC": "14"}, True, 5, False, ""),
        ({"PROBE_RC": "13"}, True, 8, False, ""),
        ({"NTFSFIX_RC": "1"}, True, 7, True, ""),
        ({}, False, 6, True, "not mounted again"),
        ({"PROBE_RC": "15"}, False, 9, False, ""),
    ],
)
def test_outcome_statuses(root, env, remount, status, repaired, words):
    if not remount:
        (root / "remount").unlink()
    code, stderr = run(root, **env)
    assert code == status
    assert ("ntfsfix -d" in log(root, "ntfsfix.log")) is repaired
    # However it ends, the service is asked to mount it again
    assert restarted(root)
    assert words in stderr


def test_busy_changes_nothing(root):
    assert run(root, UMOUNT_FAIL="1")[0] == 4
    assert not log(root, "ntfsfix.log")
    assert not log(root, "systemctl.log")


def untouched(root):
    return not any(
        log(root, name) for name in ("mount.log", "ntfsfix.log", "systemctl.log")
    )


@pytest.mark.parametrize(
    ("change", "status"),
    [
        ("not-in-status", 3),
        ("mounted-elsewhere", 3),
        ("also-mounted-elsewhere", 3),
        ("mounted-over", 3),
        ("mounted-rw-by-boot", 3),
        ("not-ntfs", 2),
    ],
)
def test_refused_before_anything(root, change, status):
    mounts = root / "proc/mounts"
    status_file = root / "run/big-mount/status"
    if change == "not-in-status":
        status_file.write_text("", encoding="utf-8")
    elif change == "mounted-elsewhere":
        mounts.write_text("/dev/null /home ntfs3 rw 0 0\n", encoding="utf-8")
    elif change == "also-mounted-elsewhere":
        with mounts.open("a", encoding="utf-8") as f:
            f.write("/dev/null /var/tmp/copy ntfs3 ro 0 0\n")
    elif change == "mounted-over":
        with mounts.open("a", encoding="utf-8") as f:
            f.write(f"fuse {root}/mnt/Win fuse rw 0 0\n")
    elif change == "mounted-rw-by-boot":
        status_file.write_text(
            status_file.read_text(encoding="utf-8").replace("\tro\t", "\trw\t"),
            encoding="utf-8",
        )
    else:
        (root / "fake-blkid").write_text("vfat\n", encoding="utf-8")
    assert run(root)[0] == status
    assert untouched(root)


def test_accented_device_name_refused(root):
    # pkexec keeps the caller's LANG; in pt_BR [A-Za-z] would match "á"
    code, stderr = run(root, device="/dev/nulá", lang="pt_BR.UTF-8")
    assert code == 2
    assert "not a device name" in stderr
    assert untouched(root)
