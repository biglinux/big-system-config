"""Data side of the Disks and partitions page.

Big-Mount mounts the internal partitions at startup. This module reads what
the page shows, as the person: the decision for each partition from
`bigmount --plan` (the boot code itself), the devices from lsblk, what the
last boot did from /run/big-mount/status and the settings through
mount_settings. It builds the argv of the root helpers in disks/, started
with pkexec, and turns states and exit statuses into the words the page
shows. It never touches GTK, so the page logic is tested without a display.

On screen a partition is a "disk", mounted is "available" and read-only is
"view only": the words of the people this page is for. The technical terms
stay in the advanced rows and in the copyable technical details.
"""

import grp
import json
import os
import pwd
import re
import shutil
import subprocess

import mount_settings as settings
from config import BASE_DIR, _, ngettext

HELPER = os.path.join(BASE_DIR, "disks", "mountSettingsRun.py")
# OWNER and NOSUID, and a reset of a partition that has them, go through this
# one: its polkit action asks the password every time, and the settings
# helper refuses them
ACCESS_HELPER = os.path.join(BASE_DIR, "disks", "mountAccessRun.py")
# Runs ntfsfix (polkit action org.biglinux.big-system-config.disks-ntfsfix)
NTFSFIX_HELPER = os.path.join(BASE_DIR, "disks", "ntfsfixRun.sh")
STATUS_FILE = "/run/big-mount/status"
LIST_TIMEOUT_S = 30
# pkexec ends with 126 when the person cancels the password dialog and 127
# when the authorization is refused or the agent is missing
PKEXEC_CANCELLED = (126, 127)

# Filesystems whose owner and permissions come from the mount options; others
# (ext4, Btrfs, XFS...) keep the owner and permissions stored on the disk
OPTION_PERMISSION_FS = ("ntfs", "vfat", "exfat")

# Read-only reasons Big-Mount records for an NTFS volume Windows left open
WINDOWS_OPEN_REASONS = ("ntfs-hibernated", "ntfs-unclean")
# The only state the repair helps: mounted view only, readable, with the mark.
# ntfs-3g.probe refuses an inconsistent volume, so the helper would not repair
# it (exit 8): the page sends it to Windows instead.
NTFSFIX_REASONS = ("ntfs-readonly",)
# Partitions whose settings the boot applies
MANAGED_DECISIONS = ("mount", "disabled")
UNMANAGED_DECISIONS = ("fstab", "external", "hidden", "no-udev")
# The polkit default rule (50-default.rules) makes this group administrators
ADMIN_GROUP = "wheel"
# Top-level names "Contains" leaves out: system entries, not the person's files
HIDDEN_ENTRIES = ("System Volume Information", "lost+found")
CONTAINS_SHOWN = 4


class ListError(Exception):
    """The disks could not be read.

    The message is the technical detail; `needs_update` is true when the
    installed Big-Mount is older than this page.
    """

    def __init__(self, detail, needs_update=False):
        super().__init__(detail)
        self.needs_update = needs_update


def bigmount_path():
    """The bigmount command, or None when Big-Mount is not installed."""
    return shutil.which("bigmount")


def _output(argv):
    """Standard output of a command that must succeed; raises ListError."""
    try:
        result = subprocess.run(
            argv,
            capture_output=True,
            # A label that is not valid UTF-8 must not cost the whole page
            encoding="utf-8",
            errors="replace",
            timeout=LIST_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ListError(
            f"{' '.join(argv)} did not answer within {LIST_TIMEOUT_S} seconds"
        ) from None
    except OSError as error:
        raise ListError(str(error)) from None
    if result.returncode != 0:
        raise ListError(
            result.stderr.strip() or f"{argv[0]}: exit status {result.returncode}",
            # Big-Mount without --plan refuses the option
            needs_update=argv[-1] == "--plan" and result.returncode == 2,
        )
    return result.stdout


def _succeeds(argv):
    try:
        result = subprocess.run(
            argv, capture_output=True, timeout=LIST_TIMEOUT_S, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _kernel_ntfs():
    """The kernel has the read-write ntfs driver of Linux 7.1+; older ones
    name a read-only driver "ntfs" too."""
    try:
        result = subprocess.run(
            ["modinfo", "-F", "description", "ntfs"],
            capture_output=True,
            encoding="utf-8",
            timeout=LIST_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.stdout.strip() == "NTFS read-write filesystem driver"


def _people():
    """The accounts of people (UID_MIN..UID_MAX of /etc/login.defs), for OWNER."""
    limits = {"UID_MIN": 1000, "UID_MAX": 60000}
    try:
        with open("/etc/login.defs", encoding="utf-8", errors="replace") as defs:
            for line in defs:
                fields = line.split()
                if len(fields) >= 2 and fields[0] in limits and fields[1].isdigit():
                    limits[fields[0]] = int(fields[1])
    except FileNotFoundError:
        pass
    return [
        {"name": p.pw_name, "full_name": p.pw_gecos.split(",")[0], "uid": p.pw_uid}
        for p in pwd.getpwall()
        if limits["UID_MIN"] <= p.pw_uid <= limits["UID_MAX"]
        and settings.valid("partition", "OWNER", p.pw_name)
    ]


def _boot_status():
    """What the last boot run did, by device: (folder, state, reason)."""
    status = {}
    try:
        with open(STATUS_FILE, encoding="utf-8", errors="replace") as lines:
            for line in lines:
                fields = line.rstrip("\n").split("\t")
                if len(fields) == 5 and fields[0].startswith("/dev/"):
                    status[fields[0]] = (fields[2], fields[3], fields[4])
    except FileNotFoundError:
        # No boot run yet
        pass
    return status


def _partition(device, uuid, decision, planned, devices, boot, global_settings):
    """One partition of the page; DEVICE is "" when it is not connected."""
    block = devices.get(device, {}) if device else {}
    disk = device
    for _step in range(8):
        parent = devices.get(disk, {}).get("pkname")
        if not parent:
            break
        disk = parent
    mountpoints = [m for m in block.get("mountpoints") or [] if m]
    # The boot's word holds while the partition is still where it was put (a
    # failure, while it is not mounted at all)
    status = None
    if device in boot:
        folder, state, reason = boot[device]
        if (state == "failed" and not mountpoints) or folder in mountpoints:
            status = {"state": state, "reason": reason or "-"}
    stored = settings.read(
        os.path.join(settings.SETTINGS_DIR, uuid + ".conf"), "partition"
    )
    effective = {
        key: settings.in_force(stored, global_settings, key)
        for key in settings.PARTITION_KEYS
    }
    effective["NAME"] = stored.get("NAME", "")
    return {
        "uuid": uuid,
        "device": device,
        "label": block.get("label") or "",
        "partlabel": block.get("partlabel") or "",
        "fstype": block.get("fstype") or "",
        "disk": disk,
        "model": devices.get(disk, {}).get("model") or "",
        "decision": decision,
        "planned_mountpoint": planned if decision == "mount" else "",
        "size": block.get("size") or 0,
        "present": bool(device),
        "mountpoints": mountpoints,
        "status": status,
        "settings": stored,
        "effective": effective,
    }


def read_disks(command):
    """Everything the page shows, read again at each call."""
    plan = _output([command, "--plan"])
    listing = _output(
        [
            "lsblk",
            "--json",
            "--list",
            "--bytes",
            "--paths",
            "--output",
            "NAME,PKNAME,MODEL,LABEL,PARTLABEL,FSTYPE,SIZE,MOUNTPOINTS",
        ]
    )
    try:
        devices = {d["name"]: d for d in json.loads(listing)["blockdevices"]}
    except (ValueError, KeyError, TypeError) as error:
        raise ListError(f"lsblk answered something unreadable: {error}") from None
    # An unreadable settings or status file is an error, never the defaults
    try:
        boot = _boot_status()
        stored = settings.read(settings.SETTINGS_FILE, "global")
        partitions = []
        seen = set()
        for line in plan.splitlines():
            fields = line.split("\t")
            if len(fields) != 5 or fields[0] != "plan":
                continue
            _word, device, uuid, decision, planned = fields
            if not settings.uuid_valid(uuid):
                continue
            seen.add(uuid)
            partitions.append(
                _partition(device, uuid, decision, planned, devices, boot, stored)
            )
        # Settings kept for partitions that are not connected now
        try:
            entries = sorted(os.listdir(settings.SETTINGS_DIR))
        except FileNotFoundError:
            entries = []
        for entry in entries:
            uuid = entry.removesuffix(".conf")
            path = os.path.join(settings.SETTINGS_DIR, entry)
            if (
                entry.endswith(".conf")
                and settings.uuid_valid(uuid)
                and uuid not in seen
                and os.path.isfile(path)
            ):
                partitions.append(
                    _partition("", uuid, "absent", "", devices, boot, stored)
                )
        return {
            "automount_disabled_by_file": os.path.exists(settings.DISABLED_FLAG),
            "service_enabled": _succeeds(
                ["systemctl", "is-enabled", "--quiet", "big-mount.service"]
            ),
            "kernel_ntfs": _kernel_ntfs(),
            "global": {
                key: settings.in_force({}, stored, key) for key in settings.GLOBAL_KEYS
            },
            "global_stored": stored,
            "users": _people(),
            "partitions": partitions,
        }
    except OSError as error:
        raise ListError(str(error)) from None


def has_option_permissions(partition):
    """Owner and permissions of this filesystem come from the mount options."""
    return partition.get("fstype") in OPTION_PERMISSION_FS


def is_ntfs(partition):
    return partition.get("fstype") == "ntfs"


def driver_values(kernel_ntfs):
    """NTFS drivers offered: the kernel one only where the kernel has it."""
    return tuple(v for v in settings.DRIVER_VALUES if kernel_ntfs or v != "kernel")


def ignore_case_available(partition):
    """Case-insensitive names exist in lowntfs-3g and the kernel driver."""
    return is_ntfs(partition) and partition["effective"].get("NTFS_DRIVER") != "ntfs-3g"


def is_admin():
    """The account is in the group the default polkit rule makes administrators."""
    try:
        return grp.getgrnam(ADMIN_GROUP).gr_gid in os.getgroups()
    except KeyError:
        return False


def password_sentence(admin):
    if admin:
        return _(
            "Saving asks for the password of your account, the same one you use to "
            "log in to the computer."
        )
    return _(
        "Saving asks for the password of an administrator account of this computer."
    )


# --- names and titles ---------------------------------------------------------


def disk_name(partition):
    """The name a person knows the disk by: label, fixed folder name, GPT name."""
    return (
        partition.get("label")
        or partition.get("settings", {}).get("NAME")
        or partition.get("partlabel")
        or _("Unnamed disk")
    )


def disk_title(partition, size_text):
    """Title of a row: name, the partition's size and the model of its device.

    "on" keeps the partition's size from being read as the device's.
    """
    name = disk_name(partition)
    if partition.get("model"):
        return _("{name} — {size} on {model}").format(
            name=name, size=size_text, model=partition["model"]
        )
    if size_text:
        return _("{name} — {size}").format(name=name, size=size_text)
    return name


def technical_details(partition):
    """The identifiers a helper needs, copyable: filesystem, device, UUID."""
    parts = [
        partition.get("fstype") or "",
        partition.get("device") or "",
        f"UUID {partition['uuid']}" if partition.get("uuid") else "",
    ]
    return " · ".join(p for p in parts if p)


def report_text(partition):
    """What "Copy details" puts on the clipboard for whoever helps."""
    status = partition.get("status") or {}
    return (
        f"{partition.get('device', '')} {partition.get('fstype', '')} "
        f"UUID {partition.get('uuid', '')} state={status.get('state', '')} "
        f"reason={status.get('reason', '')}\njournalctl -b -u big-mount"
    )


# --- folder names -------------------------------------------------------------


def name_error(name):
    """Why NAME cannot be a folder name under /mnt, or None when it can."""
    fault = settings.name_fault(name)
    # No name is no fixed folder: the folder follows the disk's name
    if fault in (None, "empty"):
        return None
    return {
        "dot": _("“.” and “..” cannot be folder names."),
        "reserved": _("This name is used by the system. Choose another one."),
        "slash": _("The folder name cannot contain “/”."),
        "hash": _("The folder name cannot contain “#”."),
        "backslash": _("The folder name cannot contain “\\”."),
        "blank": _("The folder name cannot begin or end with a space."),
        "control": _(
            "The name has invisible characters that are not accepted. Type it again."
        ),
        "long": _("This name is too long. Use a shorter one."),
    }[fault]


def folder_owner(data, partition, folder):
    """Another partition that has FOLDER now or at the next startup, or None."""
    for other in data.get("partitions", []):
        if other["uuid"] == partition["uuid"]:
            continue
        if folder == other.get("planned_mountpoint") or folder in (
            other.get("mountpoints") or []
        ):
            return other
    return None


def name_holder(data, partition, name):
    """Another partition whose stored NAME gives the same folder, or None.

    Big-Mount refuses such a NAME: at every startup the partition with the
    lower UUID would take the folder from the other.
    """
    folder = folder_preview(name)
    for other in data.get("partitions", []):
        if other["uuid"] == partition["uuid"]:
            continue
        other_name = other.get("settings", {}).get("NAME")
        if other_name and folder_preview(other_name) == folder:
            return other
    return None


def folder_preview(name):
    """The folder Big-Mount creates for NAME: spaces become underscores."""
    return "/mnt/" + name.replace(" ", "_")


def current_folder(partition):
    """The folder the disk has now, or the one the next startup gives it."""
    return (partition.get("mountpoints") or [""])[0] or partition.get(
        "planned_mountpoint", ""
    )


def name_check(data, partition, name):
    """("error" | "warning" | "info", text) for the folder-name preview row."""
    error = name_error(name) if name else None
    if error is None and name:
        holder = name_holder(data, partition, name)
        if holder is not None:
            error = _("“{}” already uses this folder name. Choose another one.").format(
                disk_name(holder)
            )
    if error:
        return "error", error
    if not name:
        folder = current_folder(partition)
        if folder:
            return "info", _(
                "No fixed name: the folder follows the disk's name ({})."
            ).format(folder)
        return "info", _("No fixed name: the folder follows the disk's name.")
    folder = folder_preview(name)
    other = folder_owner(data, partition, folder)
    if other is None:
        return "info", _("Fixed folder: {}").format(folder)
    # A NAME comes before a label at startup, but a folder fstab mounts
    # stays where it is
    if other.get("decision") in MANAGED_DECISIONS and not other.get("settings", {}).get(
        "NAME"
    ):
        return "info", _(
            "Fixed folder: {folder}. Today it belongs to “{disk}”, which gets another "
            "folder after restarting."
        ).format(folder=folder, disk=disk_name(other))
    return "warning", _(
        "“{disk}” already uses {folder}. If you save this name, this disk gets a "
        "different folder after restarting. Choose another name."
    ).format(disk=disk_name(other), folder=folder)


def contains_text(path):
    """First-level names of a mounted disk, so a person recognizes it.

    Folders first, then files, alphabetical, at most four names. None when
    the folder cannot be read: it is an optional hint, not an error.
    """
    try:
        with os.scandir(path) as entries:
            items = [
                (
                    not entry.is_dir(follow_symlinks=False),
                    entry.name.casefold(),
                    entry.name,
                )
                for entry in entries
                if not entry.name.startswith((".", "$"))
                and entry.name not in HIDDEN_ENTRIES
            ]
    except OSError:
        return None
    if not items:
        return _("Nothing yet")
    items.sort()
    names = ", ".join(item[2] for item in items[:CONTAINS_SHOWN])
    more = len(items) - CONTAINS_SHOWN
    if more <= 0:
        return names
    return ngettext("{names} and {n} more", "{names} and {n} more", more).format(
        names=names, n=more
    )


# --- helpers' argv and outcomes -------------------------------------------------


def clones(data, partition):
    """Devices of the other partitions that share this one's settings.

    A cloned partition keeps the UUID of its source, and Big-Mount keeps the
    settings by UUID, so one file applies to all of them.
    """
    if partition.get("decision") not in MANAGED_DECISIONS:
        return []
    return [
        other["device"]
        for other in data.get("partitions", [])
        if other["uuid"] == partition["uuid"]
        and other.get("device") != partition.get("device")
        and other.get("decision") in MANAGED_DECISIONS
    ]


def device_order(partition):
    """Sort key for the device path in numeric order: sda2 before sda10."""
    return [
        int(part) if part.isdigit() else part
        for part in re.split(r"(\d+)", partition.get("device") or "")
    ]


def set_argv(target, changes):
    """pkexec argv for `set TARGET KEY=VALUE...`; an empty value removes it.

    TARGET is "global" or a partition UUID. The helper validates everything
    again: this is a client of the trust boundary, not the boundary.
    """
    access = any(key in settings.ACCESS_KEYS for key, _value in changes)
    return [
        "pkexec",
        ACCESS_HELPER if access else HELPER,
        "set",
        target,
        *(f"{key}={value}" for key, value in changes),
    ]


def reset_argv(partition):
    access = any(key in settings.ACCESS_KEYS for key in partition.get("settings", {}))
    return ["pkexec", ACCESS_HELPER if access else HELPER, "reset", partition["uuid"]]


def turn_on_argv():
    """Mount at startup again: enables the service, removes /etc/bigmountall-no."""
    return ["pkexec", HELPER, "turn-on"]


def ntfsfix_offered(partition):
    """Offer the repair: an NTFS disk here that the last startup made view
    only because it is marked for checking, and is still mounted, so its
    files can be copied first."""
    status = partition.get("status") or {}
    return (
        is_ntfs(partition)
        and partition.get("present", False)
        and bool(partition.get("device"))
        and bool(partition.get("mountpoints"))
        and status.get("state") == "ro"
        and status.get("reason") in NTFSFIX_REASONS
    )


def ntfsfix_argv(device):
    return ["pkexec", NTFSFIX_HELPER, device]


def run_helper(argv):
    """Run the helper and return (returncode, stderr)."""
    try:
        result = subprocess.run(
            argv, capture_output=True, encoding="utf-8", errors="replace", check=False
        )
    except OSError as error:
        return 1, str(error)
    return result.returncode, result.stderr.strip()


def outcome(returncode, stderr):
    """("saved" | "cancelled" | "invalid" | "failed", body, detail) of a write."""
    if returncode == 0:
        return "saved", "", ""
    if returncode in PKEXEC_CANCELLED:
        return "cancelled", _("Nothing changed: the password was not given."), ""
    if returncode == 2:
        return "invalid", _("This value was not accepted. Nothing changed."), stderr
    return (
        "failed",
        _("Try again.") + " " + keeps_happening(),
        stderr or f"exit status {returncode}",
    )


def keeps_happening():
    return _(
        "If it keeps happening, copy the technical details and show them to whoever "
        "looks after the computer, or ask for help on the BigLinux forum."
    )


def ntfsfix_outcome(returncode, stderr, name):
    """What the repair helper's exit status means for the person.

    ("reread" | "cancelled" | "alert", heading, body, detail); "reread": the
    repair ran and the page reads the state again before saying it worked.
    The statuses are the documented exit codes of disks/ntfsfixRun.sh.
    """
    blocked = _("Saving to “{}” is still blocked").format(name)
    if returncode == 0:
        return "reread", "", "", ""
    if returncode in PKEXEC_CANCELLED:
        return "cancelled", "", _("Nothing changed: the password was not given."), ""
    if returncode == 3:
        body = _(
            "This disk is no longer in the folder it was given when the computer "
            "started. Nothing was changed. Restart the computer and try again."
        )
    elif returncode == 4:
        body = _(
            "Something is using this disk. Nothing was changed. Close what is using "
            "it, such as Steam, a game or a file window open on it, and try again."
        )
    elif returncode == 5:
        body = (
            _(
                "Windows was not shut down completely, so only Windows can release "
                "this disk. Nothing was changed."
            )
            + "\n\n"
            + windows_now()
        )
    elif returncode == 6:
        return (
            "alert",
            _("The repair was made, but the disk is not available now"),
            _("Restart the computer for it to become available again."),
            stderr,
        )
    elif returncode == 7:
        body = (
            _(
                "The repair did not finish. The safest way now is to check the disk in Windows."
            )
            + " "
            + keeps_happening()
        )
    elif returncode == 8:
        body = (
            _(
                "The disk could not be examined. Nothing was changed. Try again in a moment."
            )
            + " "
            + keeps_happening()
        )
    elif returncode == 9:
        return (
            "alert",
            _("The disk is not available now"),
            _(
                "The repair was not made, and the disk did not come back. Restart the "
                "computer for it to become available again."
            ),
            stderr,
        )
    elif returncode == 25:
        body = (
            _(
                "A system program needed for this is missing. Nothing was changed. "
                "Update the system and try again."
            )
            + " "
            + keeps_happening()
        )
        stderr = stderr or "ntfsfix or ntfs-3g.probe not found (package ntfs-3g)"
    else:
        body = _("The repair could not start.") + " " + keeps_happening()
    return "alert", blocked, body, stderr or f"exit status {returncode}"


# --- states -------------------------------------------------------------------


def windows_now():
    return _(
        "Now: start Windows and shut it down while holding the Shift key as you "
        "click Shut down. Then start the computer in BigLinux."
    )


def _now_text(partition):
    status = partition.get("status") or {}
    state = status.get("state")
    reason = status.get("reason")
    mountpoints = partition.get("mountpoints") or []
    if state == "failed":
        return _("Did not become available the last time the computer started.")
    if state == "ro" and reason == "readonly-setting":
        return _("Protected against changes, in the folder {}.").format(
            current_folder(partition)
        )
    if state == "ro" and reason in WINDOWS_OPEN_REASONS:
        return _("View only: Windows was not shut down completely.")
    if state == "ro" and reason == "ntfs-readonly":
        if partition.get("effective", {}).get("NTFS_DRIVER") == "kernel":
            return _("View only: the disk needs to be checked.")
        return _(
            "View only: Windows was not shut down completely, or the computer lost power."
        )
    if state == "ro" and reason == "ntfs-inconsistent":
        return _("View only: the disk has errors that need to be checked.")
    if state == "ro" and reason == "linux-hibernated":
        return _("View only: another Linux on this computer is hibernated.")
    if state == "ro":
        return _("View only: the system could not open this disk for saving.")
    if mountpoints:
        return _("Available in the folder {}.").format(mountpoints[0])
    if partition.get("decision") == "disabled":
        return _("Does not become available when the computer starts.")
    return _(
        "Not available now. It becomes available the next time the computer starts."
    )


def status_text(partition):
    """What the disk is now, then what changes after restarting."""
    decision = partition.get("decision")
    if decision == "absent":
        # Its identifier is all that is left to tell it apart
        return (
            _("Not connected now. Its options are kept for when it comes back.")
            + " "
            + _("Identifier: {}.").format(partition.get("uuid", ""))
        )
    if decision in UNMANAGED_DECISIONS:
        return unmanaged_reason(partition)
    status = partition.get("status") or {}
    mountpoints = partition.get("mountpoints") or []
    planned = partition.get("planned_mountpoint", "")
    readonly = partition.get("effective", {}).get("READONLY") == "yes"
    sentences = [_now_text(partition)]
    if decision == "disabled":
        if mountpoints:
            sentences.append(_("After restarting: not available."))
    else:
        if planned and mountpoints and planned not in mountpoints:
            sentences.append(_("After restarting: folder {}.").format(planned))
        if mountpoints and readonly and status.get("reason") != "readonly-setting":
            sentences.append(_("After restarting: protected against changes."))
        if status.get("reason") == "readonly-setting" and not readonly:
            sentences.append(_("After restarting: it accepts changes again."))
    return " ".join(sentences)


def needs_attention(data, partition):
    """The row gets the warning sign: view only for a reason that is not the
    person's choice, did not mount, or a stored folder name another disk has."""
    status = partition.get("status") or {}
    state = status.get("state")
    if state == "failed" or (
        state == "ro" and status.get("reason") != "readonly-setting"
    ):
        return True
    name = partition.get("settings", {}).get("NAME")
    return bool(name) and name_holder(data, partition, name) is not None


def protected_by_choice(partition):
    status = partition.get("status") or {}
    return status.get("state") == "ro" and status.get("reason") == "readonly-setting"


def remedy(partition):
    """(title, text, copy_details) of the first row inside a disk with a
    problem, or None. Paragraphs are separated by a blank line."""
    status = partition.get("status") or {}
    state = status.get("state")
    reason = status.get("reason")
    still_there = _(
        "Your files are still on the disk and can be opened; only saving is blocked."
    )
    how = _("How to save files to this disk again")
    if reason == "ntfs-inconsistent" and state in ("ro", "failed"):
        return (
            how,
            _(
                "If you use Windows, check the disk there: right-click the disk, then "
                "Properties, Tools, Check. If there are important files on it without a "
                "copy, copy them to another disk first."
            ),
            False,
        )
    if state == "failed":
        return (
            _("What to do"),
            _(
                "Restart the computer to try again. If it still does not appear, copy "
                "the details and show them to whoever looks after the computer, or ask "
                "for help on the BigLinux forum."
            ),
            True,
        )
    if state != "ro" or reason == "readonly-setting":
        return None
    if reason in WINDOWS_OPEN_REASONS:
        return (
            how,
            "\n\n".join(
                [
                    _(
                        "Your files are still on the disk and can be opened; only saving "
                        "is blocked. It is not a defect: Windows does this to start faster."
                    ),
                    windows_now(),
                    _(
                        "To keep it from happening again: in Windows, open Control Panel, "
                        "Power Options, “Choose what the power buttons do”, and untick "
                        "“Turn on fast startup”."
                    ),
                ]
            ),
            False,
        )
    if reason == "ntfs-readonly":
        if partition.get("effective", {}).get("NTFS_DRIVER") == "kernel":
            advice = _(
                "If you use Windows: start it and let it check the disk. It usually "
                "offers this by itself; if not, right-click the disk, then Properties, "
                "Tools, Check."
            )
        else:
            advice = _(
                "If you use Windows: start it and shut it down while holding the Shift "
                "key as you click Shut down. Then start the computer in BigLinux."
            )
        return how, still_there + "\n\n" + advice, False
    if reason == "linux-hibernated":
        advice = _(
            "Now: start the other Linux and shut it down, without hibernating it. Then "
            "start the computer in BigLinux. The files it saved last may be missing here "
            "until then, and saving here before that could damage the ones it left open."
            "\n\n"
            "If that Linux is no longer on this computer, copy the details and ask for "
            "help on the BigLinux forum."
        )
        return how, still_there + "\n\n" + advice, True
    return (
        how,
        _(
            "Restart the computer. If it stays like this, the disk may be "
            "write-protected or damaged: copy the details and show them to whoever "
            "looks after the computer, or ask for help on the BigLinux forum."
        ),
        True,
    )


def unmanaged_reason(partition):
    """Why this page leaves the partition to something else."""
    decision = partition.get("decision")
    if decision == "fstab" and "/" in (partition.get("mountpoints") or []):
        return _("System disk: BigLinux is installed here.")
    reasons = {
        "fstab": _(
            "Set up in the system file /etc/fstab, which looks after it instead of this page."
        ),
        "external": _(
            "External or USB disk: it becomes available when you plug it in and open it."
        ),
        "hidden": _(
            "Reserved for the system (startup, recovery or another operating system). "
            "Hidden on purpose."
        ),
        # Decided by `bigmount --plan` when the page opens, not at startup
        "no-udev": _(
            "The system has not finished recognizing it. Open this page again in a "
            "moment; if it stays like this, restart the computer."
        ),
    }
    return reasons.get(decision, decision)
