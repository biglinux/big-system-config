"""The Disks and partitions page: what it reads and the words it shows.

The fixture has the shape `disks_model.read_disks` returns. Expected argv and
outcomes come from the root helpers' documented verbs and exit statuses (0
saved, 2 invalid, 1 failed, 126/127 from pkexec when the password is not
given).
"""

import json
import os
import stat
from pathlib import Path

import pytest

import disks_model as model
import mount_settings

FIXTURE = Path(__file__).parent / "fixtures" / "disks.json"


@pytest.fixture(autouse=True)
def source_language(monkeypatch):
    # The assertions read the English source texts, whatever the locale of
    # the machine running them
    monkeypatch.setenv("LANGUAGE", "C")


@pytest.fixture
def data():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def by_uuid(data, uuid):
    return next(p for p in data["partitions"] if p["uuid"] == uuid)


def fake_command(tmp_path, body, name="bigmount"):
    script = tmp_path / name
    script.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return str(script)


def test_fixture_parses_every_decision(data):
    decisions = {p["decision"] for p in data["partitions"]}
    assert decisions == {"mount", "disabled", "fstab", "external", "hidden", "absent"}


# lsblk --json --list --bytes --paths, as util-linux prints it
LSBLK = {
    "blockdevices": [
        {
            "name": "/dev/sdb",
            "pkname": None,
            "model": "WDC WD10EZEX",
            "label": None,
            "partlabel": None,
            "fstype": None,
            "size": 1000204886016,
            "mountpoints": [None],
        },
        {
            "name": "/dev/sdb1",
            "pkname": "/dev/sdb",
            "model": None,
            "label": "Win",
            "partlabel": "Basic data partition",
            "fstype": "ntfs",
            "size": 500000000000,
            "mountpoints": ["/mnt/Win"],
        },
        {
            "name": "/dev/sdb2",
            "pkname": "/dev/sdb",
            "model": None,
            "label": "Dados",
            "partlabel": None,
            "fstype": "ext4",
            "size": 400000000000,
            "mountpoints": [None],
        },
    ]
}


@pytest.fixture
def system(tmp_path, monkeypatch):
    """A machine of two partitions on scratch paths: lsblk, systemctl and
    modinfo are stubs on PATH; the settings, the flag and the status file
    live under tmp_path."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (tmp_path / "lsblk.json").write_text(json.dumps(LSBLK), encoding="utf-8")
    fake_command(bin_dir, f'cat "{tmp_path}/lsblk.json"\n', "lsblk")
    fake_command(bin_dir, "exit 0\n", "systemctl")
    fake_command(bin_dir, 'echo "NTFS read-write filesystem driver"\n', "modinfo")
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    etc = tmp_path / "etc"
    (etc / "big-mount.d").mkdir(parents=True)
    monkeypatch.setattr(mount_settings, "SETTINGS_FILE", str(etc / "big-mount.conf"))
    monkeypatch.setattr(mount_settings, "SETTINGS_DIR", str(etc / "big-mount.d"))
    monkeypatch.setattr(mount_settings, "DISABLED_FLAG", str(etc / "bigmountall-no"))
    monkeypatch.setattr(model, "STATUS_FILE", str(tmp_path / "status"))
    (tmp_path / "status").write_text(
        "# big-mount status v1: DEVICE UUID MOUNTPOINT STATE REASON\n"
        "/dev/sdb1\tAA11\t/mnt/Win\tro\tntfs-hibernated\n"
        "/dev/sdb2\tBB22\t/mnt/Dados\tfailed\tmount-exit-32\n",
        encoding="utf-8",
    )
    plan = "plan\t/dev/sdb1\tAA11\tmount\t/mnt/Win\nplan\t/dev/sdb2\tBB22\tdisabled\t\n"
    (tmp_path / "plan").write_text(plan, encoding="utf-8")
    return (
        tmp_path,
        etc,
        fake_command(tmp_path, f'[ "$1" = --plan ] && cat "{tmp_path}/plan"\n'),
    )


def test_read_disks_joins_every_source(system):
    tmp_path, etc, bigmount = system
    (etc / "big-mount.conf").write_text(
        "AUTOMOUNT=no\nOWNER=Bad Name\n", encoding="utf-8"
    )
    (etc / "big-mount.d" / "BB22.conf").write_text("MOUNT=no # off\n", encoding="utf-8")
    (etc / "big-mount.d" / "CC33.conf").write_text("NAME=Backup\n", encoding="utf-8")
    data = model.read_disks(bigmount)

    assert data["service_enabled"] is True
    assert data["automount_disabled_by_file"] is False
    assert data["kernel_ntfs"] is True
    # The invalid OWNER is ignored, as the boot ignores it
    assert data["global_stored"] == {"AUTOMOUNT": "no"}
    assert data["global"]["AUTOMOUNT"] == "no"
    assert data["global"]["OWNER"] == "last-login"

    win, dados, backup = data["partitions"]
    assert (win["device"], win["disk"], win["model"]) == (
        "/dev/sdb1",
        "/dev/sdb",
        "WDC WD10EZEX",
    )
    assert win["mountpoints"] == ["/mnt/Win"]
    assert win["planned_mountpoint"] == "/mnt/Win"
    assert win["status"] == {"state": "ro", "reason": "ntfs-hibernated"}
    # No file of its own: MOUNT follows the global AUTOMOUNT
    assert win["settings"] == {}
    assert win["effective"]["MOUNT"] == "no"
    assert win["effective"]["NAME"] == ""
    # Failed at boot and still not mounted: the boot's word holds
    assert dados["status"] == {"state": "failed", "reason": "mount-exit-32"}
    assert dados["planned_mountpoint"] == ""
    assert dados["settings"] == {"MOUNT": "no"}
    # Settings kept for a partition that is not connected
    assert backup["decision"] == "absent"
    assert (
        backup["present"] is False
        and backup["device"] == ""
        and backup["status"] is None
    )
    assert backup["settings"] == {"NAME": "Backup"}
    assert set(backup["effective"]) == set(mount_settings.PARTITION_KEYS)


@pytest.mark.parametrize(
    ("line", "mounted", "state"),
    [
        ("/dev/sdb1\tAA11\t/mnt/Win\tro\t-", ["/mnt/Win"], "ro"),
        ("/dev/sdb1\tAA11\t/mnt/Win\tro\t-", [None], None),
        ("/dev/sdb1\tAA11\t/mnt/Win\tro\t-", ["/run/media/u/Win"], None),
        ("/dev/sdb1\tAA11\t/mnt/Win\tfailed\tmount-exit-1", [None], "failed"),
        ("/dev/sdb1\tAA11\t/mnt/Win\tfailed\tmount-exit-1", ["/run/media/u/Win"], None),
    ],
)
def test_boot_state_only_while_true(system, line, mounted, state):
    tmp_path, _etc, bigmount = system
    (tmp_path / "status").write_text(line + "\n", encoding="utf-8")
    listing = json.loads(json.dumps(LSBLK))
    listing["blockdevices"][1]["mountpoints"] = mounted
    (tmp_path / "lsblk.json").write_text(json.dumps(listing), encoding="utf-8")
    status = model.read_disks(bigmount)["partitions"][0]["status"]
    assert (status or {}).get("state") == state


def test_plan_failure_carries_stderr(system, tmp_path):
    command = fake_command(tmp_path, 'echo "bigmount: broken" >&2; exit 1\n', "failing")
    with pytest.raises(model.ListError, match="bigmount: broken") as error:
        model.read_disks(command)
    assert not error.value.needs_update


def test_bigmount_without_plan_asks_update(system, tmp_path):
    command = fake_command(tmp_path, 'echo "usage: bigmount" >&2; exit 2\n', "old")
    with pytest.raises(model.ListError) as error:
        model.read_disks(command)
    assert error.value.needs_update


def test_empty_plan_lists_nothing(system, tmp_path):
    # Root on LUKS or LVM: no partition the boot would look at
    assert (
        model.read_disks(fake_command(tmp_path, "exit 0\n", "empty"))["partitions"]
        == []
    )


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
@pytest.mark.parametrize("name", ["big-mount.conf", "big-mount.d/BB22.conf", "status"])
def test_unreadable_file_is_error(system, name):
    tmp_path, etc, bigmount = system
    path = tmp_path / "status" if name == "status" else etc / name
    path.write_text("MOUNT=no\n" if name != "status" else "", encoding="utf-8")
    path.chmod(0)
    with pytest.raises(model.ListError, match="Permission denied"):
        model.read_disks(bigmount)


def test_missing_command_is_list_error(tmp_path):
    with pytest.raises(model.ListError):
        model.read_disks(str(tmp_path / "absent"))


def test_view_only_text_by_reason():
    def text(reason):
        return model.status_text(
            {
                "decision": "mount",
                "status": {"state": "ro", "reason": reason},
                "mountpoints": ["/mnt/Win"],
                "planned_mountpoint": "/mnt/Win",
                "effective": {"NTFS_DRIVER": "lowntfs-3g", "READONLY": "no"},
            }
        )

    # One text for Windows left open; its own for a power cut, for errors, for
    # another hibernated Linux, for any other driver choice and for protection
    # the person chose
    windows = text("ntfs-hibernated")
    assert text("ntfs-unclean") == windows
    texts = {
        windows,
        text("ntfs-readonly"),
        text("ntfs-inconsistent"),
        text("linux-hibernated"),
        text("readonly-fallback"),
        text("readonly-setting"),
    }
    assert len(texts) == 6
    # Only the chosen protection is not a problem, and it names the folder
    assert "/mnt/Win" in text("readonly-setting")


def test_folder_used_by_another_partition(data):
    jogos = by_uuid(data, "38CE9483CE943AD8")
    other = model.folder_owner(data, jogos, "/mnt/Windows")
    assert other is not None and other["uuid"] == "BE02A1C2A1C27E8F"
    assert model.folder_owner(data, jogos, "/mnt/Jogos") is None
    assert model.folder_owner(data, jogos, "/mnt/Nobody") is None


def test_permissions_only_option_filesystems(data):
    assert model.has_option_permissions(by_uuid(data, "38CE9483CE943AD8"))
    assert model.has_option_permissions(by_uuid(data, "ABCD-1234"))
    assert not model.has_option_permissions(
        by_uuid(data, "6f1c2d3e-0000-4a5b-9c8d-1234567890ab")
    )


def test_ignore_case_needs_case_driver(data):
    assert model.ignore_case_available(by_uuid(data, "38CE9483CE943AD8"))
    assert not model.ignore_case_available(by_uuid(data, "BE02A1C2A1C27E8F"))
    assert not model.ignore_case_available(by_uuid(data, "ABCD-1234"))


@pytest.mark.parametrize(
    "name",
    [
        ".",
        "..",
        "a/b",
        "a#b",
        "tab\there",
        "x" * 201,
        "é" * 101,
        "a\\b",
        " lead",
        "trail ",
        "   ",
        "user-mount",
        "c1\x85control",
    ],
)
def test_bad_folder_names_refused(name):
    assert model.name_error(name)


@pytest.mark.parametrize("name", ["Jogos", "Meus Jogos", "x" * 200, "Ação"])
def test_good_folder_names_accepted(name):
    assert model.name_error(name) is None


def test_folder_preview_replaces_spaces():
    assert model.folder_preview("Meus Jogos") == "/mnt/Meus_Jogos"


def test_set_argv_partition_and_removal():
    argv = model.set_argv("38CE9483CE943AD8", [("NAME", "Meus Jogos"), ("OWNER", "")])
    assert argv == [
        "pkexec",
        model.ACCESS_HELPER,
        "set",
        "38CE9483CE943AD8",
        "NAME=Meus Jogos",
        "OWNER=",
    ]


def test_global_and_reset_argv():
    assert model.set_argv("global", [("NOSUID", "no")]) == [
        "pkexec",
        model.ACCESS_HELPER,
        "set",
        "global",
        "NOSUID=no",
    ]
    assert model.reset_argv({"uuid": "ABCD-1234", "settings": {"MOUNT": "no"}}) == [
        "pkexec",
        model.HELPER,
        "reset",
        "ABCD-1234",
    ]


@pytest.mark.parametrize(
    ("changes", "helper"),
    [
        ([("MOUNT", "no")], model.HELPER),
        ([("NOSUID", "no")], model.ACCESS_HELPER),
        ([("OWNER", "")], model.ACCESS_HELPER),
        ([("MOUNT", "no"), ("OWNER", "bruno")], model.ACCESS_HELPER),
    ],
)
def test_owner_and_setuid_ask_every_time(changes, helper):
    # The settings helper refuses OWNER and NOSUID (exit 5): they go through
    # the helper whose action asks the password every time
    assert model.set_argv("AB12", changes)[1] == helper
    settings = dict(changes)
    assert model.reset_argv({"uuid": "AB12", "settings": settings})[1] == helper


@pytest.mark.parametrize(
    ("returncode", "stderr", "result"),
    [
        (0, "", "saved"),
        (126, "", "cancelled"),
        (127, "", "cancelled"),
        (2, "mountSettingsRun.py: not a valid setting", "invalid"),
        (1, "", "failed"),
    ],
)
def test_helper_exit_status_outcome(returncode, stderr, result):
    got, body, detail = model.outcome(returncode, stderr)
    assert got == result
    # The helper's words go to the technical details, never the main text
    assert stderr not in body or not stderr
    assert detail == (
        stderr or ("" if returncode in (0, 126, 127) else "exit status 1")
    )
    assert bool(body) == (result != "saved")


def test_run_helper_reports_stderr(tmp_path):
    script = fake_command(tmp_path, 'echo "refused" >&2; exit 2\n')
    assert model.run_helper([script]) == (2, "refused")


def test_status_names_the_folder(data):
    assert "/mnt/Jogos" in model.status_text(by_uuid(data, "38CE9483CE943AD8"))
    # Windows left open: the reason, then what to do in the remedy row
    windows = by_uuid(data, "BE02A1C2A1C27E8F")
    assert "Windows" in model.status_text(windows)
    assert "Shift" in model.remedy(windows)[1]


@pytest.mark.parametrize(
    ("changes", "after"),
    [
        ({"planned_mountpoint": "/mnt/Games"}, "/mnt/Games"),
        ({"effective": {"READONLY": "yes"}}, "protected"),
        ({"decision": "disabled"}, "not available"),
    ],
)
def test_status_says_what_restarting_changes(changes, after):
    partition = {
        "decision": "mount",
        "status": {"state": "rw", "reason": "-"},
        "mountpoints": ["/mnt/Jogos"],
        "planned_mountpoint": "/mnt/Jogos",
        "effective": {"READONLY": "no"},
    }
    partition.update(changes)
    text = model.status_text(partition)
    assert text.startswith("Available in the folder /mnt/Jogos.")
    assert "After restarting" in text and after in text


def test_protection_turned_off_says_so():
    partition = {
        "decision": "mount",
        "status": {"state": "ro", "reason": "readonly-setting"},
        "mountpoints": ["/mnt/Win"],
        "effective": {"READONLY": "no"},
    }
    assert "accepts changes again" in model.status_text(partition)
    assert model.protected_by_choice(partition)
    assert model.remedy(partition) is None


def test_status_differs_by_decision(data):
    texts = {
        model.status_text(by_uuid(data, uuid))
        for uuid in (
            "BE02A1C2A1C27E8F",
            "6f1c2d3e-0000-4a5b-9c8d-1234567890ab",
            "3aaad7b7-5946-46fe-ad52-0dc9cad53e57",
            "9A8B-7C6D",
            "2480-E31E",
            "11112222AAAABBBB",
        )
    }
    assert len(texts) == 6


def test_kernel_driver_texts():
    def partition(driver):
        return {
            "decision": "mount",
            "status": {"state": "ro", "reason": "ntfs-readonly"},
            "mountpoints": ["/mnt/Win"],
            "effective": {"NTFS_DRIVER": driver},
        }

    # The kernel driver left it view only because of the mark: check it in
    # Windows; with lowntfs-3g it was Windows or a power cut
    kernel, other = partition("kernel"), partition("lowntfs-3g")
    assert model.status_text(kernel) != model.status_text(other)
    assert "Check" in model.remedy(kernel)[1]
    assert "Shift" in model.remedy(other)[1]


def test_hibernated_linux_is_started_not_blamed():
    partition = {
        "decision": "mount",
        "status": {"state": "ro", "reason": "linux-hibernated"},
        "mountpoints": ["/mnt/Dados"],
        "effective": {"READONLY": "no"},
    }
    assert model.needs_attention({"partitions": [partition]}, partition)
    _title, advice, copy_details = model.remedy(partition)
    assert "other Linux" in advice
    generic = {**partition, "status": {"state": "ro", "reason": "readonly-fallback"}}
    assert advice != model.remedy(generic)[1]
    assert copy_details


def test_kernel_driver_only_where_available():
    assert model.driver_values(True) == ("lowntfs-3g", "ntfs-3g", "kernel")
    assert model.driver_values(False) == ("lowntfs-3g", "ntfs-3g")


@pytest.mark.parametrize(
    ("changes", "offered"),
    [
        ({}, True),
        # ntfs-3g.probe refuses an inconsistent volume: the helper would not repair it
        ({"status": {"state": "failed", "reason": "ntfs-inconsistent"}}, False),
        ({"status": {"state": "ro", "reason": "ntfs-inconsistent"}}, False),
        # Windows still holds it: the helper would refuse
        ({"status": {"state": "ro", "reason": "ntfs-hibernated"}}, False),
        ({"status": {"state": "rw", "reason": "-"}}, False),
        ({"mountpoints": []}, False),
        ({"fstype": "ext4"}, False),
        ({"present": False, "device": ""}, False),
    ],
)
def test_ntfsfix_offered(changes, offered):
    partition = {
        "fstype": "ntfs",
        "present": True,
        "device": "/dev/sdb1",
        "mountpoints": ["/mnt/Win"],
        "status": {"state": "ro", "reason": "ntfs-readonly"},
    }
    partition.update(changes)
    assert model.ntfsfix_offered(partition) is offered


def test_ntfsfix_outcome_follows_helper_codes():
    # The documented exit codes of disks/ntfsfixRun.sh
    assert model.ntfsfix_outcome(0, "", "Win")[0] == "reread"
    assert model.ntfsfix_outcome(126, "", "Win")[0] == "cancelled"
    bodies = {}
    for code in (3, 4, 5, 7, 8, 25, 1, 99):
        kind, heading, body, detail = model.ntfsfix_outcome(
            code, "helper said no", "Win"
        )
        assert kind == "alert" and "Win" in heading and detail == "helper said no"
        assert "helper said no" not in body
        bodies[code] = body
    # Each cause has its own advice; unknown codes share the generic one
    assert bodies[1] == bodies[99]
    assert len(set(bodies.values())) == 7
    assert "Steam" in bodies[4]
    assert "Shift" in bodies[5]
    # Repaired but not back, and not repaired and not back: their own headings
    assert (
        model.ntfsfix_outcome(6, "", "Win")[1] != model.ntfsfix_outcome(9, "", "Win")[1]
    )
    assert "Win" not in model.ntfsfix_outcome(9, "", "Win")[1]


def test_clones_share_settings():
    def part(device, uuid, decision="mount"):
        return {"device": device, "uuid": uuid, "decision": decision}

    jogos, clone, usb = (
        part("/dev/sdb2", "AA"),
        part("/dev/sdc2", "AA"),
        part("/dev/sdd1", "AA", "external"),
    )
    data = {"partitions": [jogos, clone, usb, part("/dev/sda1", "BB")]}
    # The external copy never reads the settings, so it is not named
    assert model.clones(data, jogos) == ["/dev/sdc2"]
    assert model.clones(data, usb) == []
    assert model.clones(data, data["partitions"][3]) == []


def test_name_holder_same_folder(data):
    windows = by_uuid(data, "BE02A1C2A1C27E8F")
    jogos = by_uuid(data, "38CE9483CE943AD8")
    assert model.name_holder(data, windows, "Jogos") is jogos
    # Spaces become "_", so these two give one folder
    jogos["settings"]["NAME"] = "Meus Jogos"
    assert model.name_holder(data, windows, "Meus_Jogos") is jogos
    # A disconnected partition keeps its NAME too
    assert model.name_holder(data, windows, "Backup")["uuid"] == "11112222AAAABBBB"
    assert model.name_holder(data, jogos, "Meus Jogos") is None
    assert model.name_holder(data, windows, "Livre") is None


def test_device_order_is_numeric():
    devices = ["/dev/sda10", "/dev/nvme0n1p2", "/dev/sda2", "/dev/sda1"]
    ordered = sorted(({"device": d} for d in devices), key=model.device_order)
    assert [p["device"] for p in ordered] == [
        "/dev/nvme0n1p2",
        "/dev/sda1",
        "/dev/sda2",
        "/dev/sda10",
    ]


def test_contains_shows_first_names(tmp_path):
    for name in ("Fotos", "Documentos", "Vídeos", "Músicas", "Livros"):
        (tmp_path / name).mkdir()
    for name in ("lista.txt", ".hidden", "$RECYCLE.BIN", "System Volume Information"):
        (tmp_path / name).touch()
    # Folders first, alphabetical; system entries left out
    assert (
        model.contains_text(str(tmp_path))
        == "Documentos, Fotos, Livros, Músicas and 2 more"
    )


def test_contains_empty_and_unreadable(tmp_path):
    assert model.contains_text(str(tmp_path)) == "Nothing yet"
    assert model.contains_text(str(tmp_path / "absent")) is None


def test_name_check_kinds(data):
    jogos = by_uuid(data, "38CE9483CE943AD8")
    windows = by_uuid(data, "BE02A1C2A1C27E8F")
    assert model.name_check(data, jogos, "") == (
        "info",
        "No fixed name: the folder follows the disk's name (/mnt/Jogos).",
    )
    # Fixing the current folder: no conflict
    assert model.name_check(data, jogos, "Jogos") == (
        "info",
        "Fixed folder: /mnt/Jogos",
    )
    assert model.name_check(data, jogos, "a/b")[0] == "error"
    # Another disk's stored name: refused by the helper, so an error here too
    assert model.name_check(data, windows, "Jogos")[0] == "error"


def test_needs_attention(data):
    assert not model.needs_attention(data, by_uuid(data, "38CE9483CE943AD8"))
    assert model.needs_attention(data, by_uuid(data, "BE02A1C2A1C27E8F"))
    assert model.needs_attention(data, by_uuid(data, "ABCD-1234"))


def test_system_disk_named(data):
    assert model.unmanaged_reason(
        by_uuid(data, "3aaad7b7-5946-46fe-ad52-0dc9cad53e57")
    ).startswith("System disk")


def test_disk_title_keeps_partition_size_apart_from_model():
    partition = {"label": "Fotos", "model": "WDC WD10EZEX"}
    assert model.disk_title(partition, "500 GB") == "Fotos — 500 GB on WDC WD10EZEX"
    assert model.disk_title({"label": "Fotos"}, "500 GB") == "Fotos — 500 GB"
    assert model.disk_title({}, "") == "Unnamed disk"


def test_password_sentence_depends_on_admin():
    assert "your account" in model.password_sentence(True)
    assert "administrator account" in model.password_sentence(False)
