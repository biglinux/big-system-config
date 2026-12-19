"""Big-Mount's settings files as the root helpers write them.

The expected files follow the format /usr/bin/bigmount reads at boot and the
documented helper statuses: 1 could not write, 2 bad arguments, 5 needs the
access helper. Every path is under tmp_path; nothing runs as root.
"""

import fcntl
import os
import stat
import threading

import pytest

import mount_settings as ms


@pytest.fixture
def etc(tmp_path, monkeypatch):
    etc = tmp_path / "etc"
    etc.mkdir()
    monkeypatch.setattr(ms, "SETTINGS_FILE", str(etc / "big-mount.conf"))
    monkeypatch.setattr(ms, "SETTINGS_DIR", str(etc / "big-mount.d"))
    monkeypatch.setattr(ms, "DISABLED_FLAG", str(etc / "bigmountall-no"))
    monkeypatch.setattr(ms, "LOCK_FILE", str(tmp_path / "settings.lock"))
    # systemctl records its arguments
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    systemctl = bin_dir / "systemctl"
    systemctl.write_text(
        f'#!/bin/sh\necho "$*" >> "{tmp_path}/systemctl.log"\n', encoding="utf-8"
    )
    systemctl.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    return etc


def status(argv, access=False):
    try:
        ms.apply(argv, access)
    except ms.Refused as error:
        return error.status
    return 0


def text(path):
    return path.read_text(encoding="utf-8")


def settings_lines(path):
    return [line for line in text(path).splitlines() if not line.startswith("#")]


def test_global_keeps_comments(etc):
    conf = etc / "big-mount.conf"
    conf.write_text(
        "# BigLinux defaults\nPERMISSIONS = owner   # for the family\n"
        "PERMISSIONS=private\n\n# end\n",
        encoding="utf-8",
    )
    assert status(["set", "global", "PERMISSIONS=shared", "NOSUID=no"], True) == 0
    # Order, comments and blank line kept; duplicate dropped; new key last
    assert text(conf) == (
        "# BigLinux defaults\nPERMISSIONS=shared # for the family\n\n# end\nNOSUID=no\n"
    )
    assert status(["set", "global", "NOSUID="], True) == 0
    assert "NOSUID" not in text(conf)
    assert stat.S_IMODE(conf.stat().st_mode) == 0o644


def test_partition_file_lifecycle(etc):
    conf = etc / "big-mount.d" / "38CE9483CE943AD8.conf"
    args = ["set", "38CE9483CE943AD8", "NAME=Meus Jogos", "MOUNT=no", "OWNER=bruno"]
    assert status(args, True) == 0
    # Keys in a fixed order, after a header
    assert settings_lines(conf) == ["MOUNT=no", "NAME=Meus Jogos", "OWNER=bruno"]
    assert stat.S_IMODE(conf.parent.stat().st_mode) == 0o755
    assert status(["set", "38CE9483CE943AD8", "MOUNT=", "NAME=", "OWNER="], True) == 0
    assert not conf.exists()
    assert status(["set", "AB12-CD34", "READONLY=yes"]) == 0
    assert status(["reset", "AB12-CD34"]) == 0
    assert not (etc / "big-mount.d" / "AB12-CD34.conf").exists()


def test_hand_edited_file_kept(etc):
    (etc / "big-mount.d").mkdir()
    conf = etc / "big-mount.d" / "HAND-1.conf"
    conf.write_text(
        "# my games disk\nNAME = Jogos   # do not change\nMOUNT=yes\nSOMETHING=odd\n",
        encoding="utf-8",
    )
    assert status(["set", "HAND-1", "NAME=Games", "READONLY=yes", "MOUNT="]) == 0
    assert text(conf) == (
        "# my games disk\nNAME=Games # do not change\nSOMETHING=odd\nREADONLY=yes\n"
    )


@pytest.mark.parametrize(
    "changes",
    [["NOSUID=no"], ["OWNER=bruno"], ["NOSUID="], ["MOUNT=no", "OWNER=bruno"]],
)
def test_access_keys_need_access_helper(etc, changes):
    assert status(["set", "AB12-CD34", *changes]) == ms.EXIT_NEEDS_ACCESS
    assert not (etc / "big-mount.d" / "AB12-CD34.conf").exists()


def test_reset_with_owner_needs_access(etc):
    conf = etc / "big-mount.d" / "AB12-CD34.conf"
    assert status(["set", "AB12-CD34", "OWNER=bruno", "READONLY=yes"], True) == 0
    assert settings_lines(conf) == ["READONLY=yes", "OWNER=bruno"]
    assert status(["reset", "AB12-CD34"]) == ms.EXIT_NEEDS_ACCESS
    assert conf.exists()
    assert status(["reset", "AB12-CD34"], True) == 0
    assert not conf.exists()


def test_reset_checks_under_lock(etc):
    """A reset waiting on the lock sees the OWNER written meanwhile."""
    conf = etc / "big-mount.d" / "AB12-CD34.conf"
    assert status(["set", "AB12-CD34", "READONLY=yes"]) == 0
    fd = os.open(ms.LOCK_FILE, os.O_WRONLY)
    fcntl.flock(fd, fcntl.LOCK_EX)
    result = []
    waiting = threading.Thread(
        target=lambda: result.append(status(["reset", "AB12-CD34"]))
    )
    waiting.start()
    conf.write_text("READONLY=yes\nOWNER=maria\n", encoding="utf-8")
    os.close(fd)
    waiting.join()
    assert result == [ms.EXIT_NEEDS_ACCESS]
    assert "OWNER=maria" in text(conf)


def test_shipped_conf_round_trip(etc):
    """What the helper writes into Big-Mount's documented file reads back."""
    conf = etc / "big-mount.conf"
    shipped = "# AUTOMOUNT: yes or no\n#\nPERMISSIONS=shared\n#\n# NOSUID: yes\n"
    conf.write_text(shipped, encoding="utf-8")
    assert status(["set", "global", "NOSUID=no", "PERMISSIONS=owner"], True) == 0
    assert text(conf).count("#") == shipped.count("#")
    assert ms.read(str(conf), "global") == {"NOSUID": "no", "PERMISSIONS": "owner"}
    args = [
        "set",
        "AB12-CD34",
        "NAME=Jogos  Steam",
        "NTFS_DRIVER=kernel",
        "IGNORE_CASE=yes",
    ]
    assert status(args) == 0
    assert ms.read(str(etc / "big-mount.d" / "AB12-CD34.conf"), "partition") == {
        "NAME": "Jogos  Steam",
        "NTFS_DRIVER": "kernel",
        "IGNORE_CASE": "yes",
    }


@pytest.mark.parametrize(
    "argv",
    [
        ["set", "../../etc/x", "MOUNT=no"],
        ["set", "-", "MOUNT=no"],
        ["set", "-AB12", "MOUNT=no"],
        ["set", "AB12-CD34", "MOUNT=maybe"],
        ["set", "AB12-CD34", "AUTOMOUNT=no"],
        ["set", "global", "MOUNT=no"],
        ["set", "AB12-CD34", "NAME=a/b"],
        ["set", "AB12-CD34", "NAME=.."],
        ["set", "AB12-CD34", "OWNER=Root"],
        ["set", "AB12-CD34", "PERMISSIONS=shared", "garbage"],
        ["set", "AB12-CD34"],
        ["reset", "global"],
        ["chmod", "AB12-CD34"],
        ["set", "global", "=yes"],
        ["set", "global", "automount=no"],
        ["set", "global", "AUTOMOUNT PERMISSIONS=no"],
        ["set", "AB12-CD34", "NAME=a\\b"],
        ["set", "AB12-CD34", "NAME=   "],
        ["set", "AB12-CD34", "NAME= lead"],
        ["set", "AB12-CD34", "NAME=trail "],
        ["set", "AB12-CD34", "NAME=user-mount"],
        ["set", "AB12-CD34", "NAME=x\udcffy"],
        ["set", "AB12-CD34", "NAME=x\x85y"],
        # Unassigned: glibc's [:print:] refuses it, so the boot would too
        ["set", "AB12-CD34", "NAME=a\u0378b"],
        ["set", "AB12-CD34", "NAME=two\nlines"],
        ["set", "AB12-CD34", "NAME=" + "ã" * 101],
        ["set", "AB12-CD34", "MOUNT=no", "NAME=bad#name"],
        ["turn-on", "extra"],
    ],
)
def test_bad_input_writes_nothing(etc, argv):
    assert status(argv) == ms.EXIT_INVALID
    assert not any(path.is_file() for path in etc.rglob("*"))


@pytest.mark.parametrize("name", ["Jogos é 日本", "ã" * 100])
def test_unicode_names_accepted(etc, name):
    assert status(["set", "AB12-CD34", "NAME=" + name]) == 0


def test_one_folder_per_name(etc):
    assert status(["set", "AB12-CD34", "NAME=Jogos  Steam"]) == 0
    # Blanks become "_", so this gives the same folder
    with pytest.raises(ms.Refused, match="AB12-CD34"):
        ms.apply(["set", "1111-2222", "NAME=Jogos__Steam"], False)
    assert not (etc / "big-mount.d" / "1111-2222.conf").exists()
    assert status(["set", "AB12-CD34", "NAME=Jogos  Steam", "READONLY=no"]) == 0
    assert status(["set", "1111-2222", "NAME=Outro"]) == 0


def test_non_regular_target_refused(etc):
    (etc / "big-mount.d" / "DIRX.conf").mkdir(parents=True)
    assert status(["set", "DIRX", "MOUNT=no"]) == ms.EXIT_FAILED
    assert not any((etc / "big-mount.d" / "DIRX.conf").iterdir())


def test_linked_folder_refused(etc, tmp_path):
    (tmp_path / "elsewhere").mkdir()
    (etc / "big-mount.d").symlink_to(tmp_path / "elsewhere")
    assert status(["set", "AB12-CD34", "MOUNT=no"]) == ms.EXIT_FAILED
    assert not any((tmp_path / "elsewhere").iterdir())


def test_lock_is_private(etc):
    old = os.umask(0)
    try:
        os.close(ms._lock())
    finally:
        os.umask(old)
    assert stat.S_IMODE(os.stat(ms.LOCK_FILE).st_mode) == 0o600


def test_turn_on(etc, tmp_path):
    (etc / "bigmountall-no").touch()
    assert status(["turn-on"]) == 0
    assert text(tmp_path / "systemctl.log") == "enable big-mount.service\n"
    assert not (etc / "bigmountall-no").exists()


def test_needs_root(etc):
    if os.geteuid() == 0:
        pytest.skip("runs as root")
    assert ms.helper_main(["set", "global", "AUTOMOUNT=no"], False) == ms.EXIT_FAILED
    assert not (etc / "big-mount.conf").exists()


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("MOUNT=no", {"MOUNT": "no"}),
        ("  MOUNT =  no  # comment", {"MOUNT": "no"}),
        ("MOUNT=maybe", {}),
        ("mount=no", {}),
        ("AUTOMOUNT=no", {}),
        ("MOUNT", {}),
        ("# MOUNT=no", {}),
        ("NAME=a#b", {"NAME": "a"}),
        # The boot drops ASCII blanks only
        ("\u3000NOSUID=no", {}),
        ("OWNER=root\u3000", {}),
    ],
)
def test_reader_skips_what_boot_skips(tmp_path, line, expected):
    path = tmp_path / "x.conf"
    path.write_text(line + "\n", encoding="utf-8")
    assert ms.read(str(path), "partition") == expected


def test_in_force_falls_back():
    assert ms.in_force({}, {"AUTOMOUNT": "no"}, "MOUNT") == "no"
    assert ms.in_force({"MOUNT": "yes"}, {"AUTOMOUNT": "no"}, "MOUNT") == "yes"
    assert ms.in_force({}, {}, "PERMISSIONS") == "shared"
    assert ms.in_force({}, {}, "NAME") == ""
