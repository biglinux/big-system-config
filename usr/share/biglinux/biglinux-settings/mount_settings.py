"""The settings of Big-Mount, the boot automount of internal partitions.

    /etc/big-mount.conf           global: AUTOMOUNT PERMISSIONS NOSUID
                                  NTFS_DRIVER OWNER
    /etc/big-mount.d/<UUID>.conf  one partition: MOUNT NAME READONLY
                                  PERMISSIONS NOSUID NTFS_DRIVER OWNER
                                  IGNORE_CASE

Lines are KEY=value; blanks around the key and the value are dropped and "#"
starts a comment. A key missing from a partition's file takes the global
value; one missing from both takes the default. /usr/bin/bigmount reads these
files at boot with the same rules, in bash: a change to a key, a value or a
default lands there too.

The Disks and partitions page reads the files with `read`. Only the root
helpers in disks/ write them, through `helper_main`, which validates every
argument again: they run as root with arguments from the person's session.
This module uses only the standard library and imports nothing of the page.
"""

import fcntl
import os
import re
import subprocess
import sys
import tempfile
import time
import unicodedata

SETTINGS_FILE = "/etc/big-mount.conf"
SETTINGS_DIR = "/etc/big-mount.d"
# Present: Big-Mount mounts nothing at startup
DISABLED_FLAG = "/etc/bigmountall-no"
LOCK_FILE = "/run/lock/big-mount-settings.lock"
LOCK_TIMEOUT_S = 10

GLOBAL_KEYS = ("AUTOMOUNT", "PERMISSIONS", "NOSUID", "NTFS_DRIVER", "OWNER")
PARTITION_KEYS = (
    "MOUNT",
    "NAME",
    "READONLY",
    "PERMISSIONS",
    "NOSUID",
    "NTFS_DRIVER",
    "OWNER",
    "IGNORE_CASE",
)
# Who owns the files, and whether programs stored there run with special
# privileges: written only by the access helper, whose polkit action asks the
# password every time
ACCESS_KEYS = ("NOSUID", "OWNER")

YES_NO_KEYS = ("AUTOMOUNT", "MOUNT", "NOSUID", "READONLY", "IGNORE_CASE")
PERMISSION_VALUES = ("shared", "owner", "private")
DRIVER_VALUES = ("lowntfs-3g", "ntfs-3g", "kernel")
DEFAULTS = {
    "AUTOMOUNT": "yes",
    "MOUNT": "yes",
    "NOSUID": "yes",
    "READONLY": "no",
    "IGNORE_CASE": "no",
    "PERMISSIONS": "shared",
    # The kernel driver of Linux 7.3 cannot delete or rename a name with
    # ? * < > or ", and makes the volume read-only when asked to
    "NTFS_DRIVER": "lowntfs-3g",
    "OWNER": "last-login",
}
NAME_MAX_BYTES = 200
# The compatibility link /mnt/user-mount -> /run/media
RESERVED_FOLDERS = (".", "..", "user-mount")
# The blanks the boot's reader drops around keys and values
BLANKS = " \t\n\r\f\v"

ACCOUNT_RE = re.compile(r"[a-z_][a-z0-9_-]{0,31}", re.ASCII)
# A UUID becomes a file name: never an option, never "-"
UUID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}", re.ASCII)

# helper_main exit statuses
EXIT_FAILED = 1
EXIT_INVALID = 2
EXIT_NEEDS_ACCESS = 5


def keys(scope):
    return GLOBAL_KEYS if scope == "global" else PARTITION_KEYS


def uuid_valid(text):
    return UUID_RE.fullmatch(text) is not None


def name_fault(name):
    """Why NAME cannot be a folder under /mnt, as a word, or None.

    No "\\": the mount table writes it as \\134, so the folder would never
    look taken. No blank at either end: the reader drops them.
    """
    if not name:
        return "empty"
    if name in (".", ".."):
        return "dot"
    if name in RESERVED_FOLDERS:
        return "reserved"
    for char, fault in (("/", "slash"), ("#", "hash"), ("\\", "backslash")):
        if char in name:
            return fault
    if name != name.strip():
        return "blank"
    # Controls (C1 included), bytes that are not UTF-8, line separators and
    # unassigned code points: what glibc's [:print:] refuses at boot
    if any(unicodedata.category(c) in ("Cc", "Cs", "Cn", "Zl", "Zp") for c in name):
        return "control"
    if len(name.encode("utf-8", "surrogateescape")) > NAME_MAX_BYTES:
        return "long"
    return None


def valid(scope, key, value):
    if key not in keys(scope):
        return False
    if key in YES_NO_KEYS:
        return value in ("yes", "no")
    if key == "PERMISSIONS":
        return value in PERMISSION_VALUES
    if key == "NTFS_DRIVER":
        return value in DRIVER_VALUES
    if key == "OWNER":
        return value == "last-login" or ACCOUNT_RE.fullmatch(value) is not None
    return name_fault(value) is None


def folder_name(text):
    """The folder under /mnt that a NAME or label gives, or "" when none."""
    folder = "".join(
        "_" if c in "/ \\" or ord(c) < 32 or ord(c) == 127 else c for c in text
    )
    if folder in RESERVED_FOLDERS:
        return ""
    if len(folder.encode("utf-8", "surrogateescape")) > NAME_MAX_BYTES:
        return ""
    return folder


def _lines(path):
    """The lines of PATH, bytes that are not UTF-8 kept as they are."""
    with open(path, encoding="utf-8", errors="surrogateescape", newline="\n") as f:
        text = f.read()
    return text.split("\n")[:-1] if text.endswith("\n") else text.split("\n")


def read(path, scope):
    """The valid settings of PATH; a missing file has none. Any other error
    propagates: an unreadable file must not look like the defaults."""
    try:
        lines = _lines(path)
    except FileNotFoundError:
        return {}
    settings = {}
    for line in lines:
        line = line.split("#", 1)[0]
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(BLANKS), value.strip(BLANKS)
        if valid(scope, key, value):
            settings[key] = value
    return settings


def in_force(partition, global_settings, key):
    """The value a partition gets: its own, the global one, else the default.

    MOUNT falls back to the global AUTOMOUNT.
    """
    global_key = "AUTOMOUNT" if key == "MOUNT" else key
    return (
        partition.get(key) or global_settings.get(global_key) or DEFAULTS.get(key, "")
    )


# --- the root helpers -----------------------------------------------------------


class Refused(Exception):
    def __init__(self, message, status=EXIT_INVALID):
        super().__init__(message)
        self.status = status


def _parse(argv):
    """(verb, target, scope, path, changes) of a command, checked."""
    usage = "usage: set global|UUID KEY=VALUE... | reset UUID | turn-on"
    if len(argv) < 2:
        raise Refused(usage)
    verb, target, rest = argv[0], argv[1], argv[2:]
    if target == "global":
        scope, path = "global", SETTINGS_FILE
    elif uuid_valid(target):
        scope, path = "partition", os.path.join(SETTINGS_DIR, target + ".conf")
    else:
        raise Refused("not a partition UUID")
    changes = {}
    if verb == "set":
        if not rest:
            raise Refused("nothing to set")
        for argument in rest:
            if "=" not in argument:
                raise Refused(f"not KEY=VALUE: {argument!r}")
            key, value = argument.split("=", 1)
            if value and not valid(scope, key, value):
                raise Refused(f"not a valid setting: {argument!r}")
            if not value and key not in keys(scope):
                raise Refused(f"not a setting: {key!r}")
            changes[key] = value
    elif verb == "reset":
        if scope != "partition" or rest:
            raise Refused("usage: reset UUID")
    else:
        raise Refused(f"unknown command: {verb!r}")
    return verb, target, scope, path, changes


def _lock():
    """One writer at a time: each one reads, merges and replaces a whole file."""
    try:
        fd = os.open(LOCK_FILE, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as error:
        raise Refused(f"cannot open the lock: {error}", EXIT_FAILED) from None
    deadline = time.monotonic() + LOCK_TIMEOUT_S
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if time.monotonic() > deadline:
                raise Refused(
                    "another change is still being written", EXIT_FAILED
                ) from None
            time.sleep(0.1)


def merged_lines(path, scope, target, changes):
    """The file's lines with CHANGES applied, keeping what a person wrote.

    A changed key replaces its line and keeps the comment at its end, a
    removed one loses it, a new one goes at the end in key order.
    """
    written = set()
    lines = []
    try:
        existing = _lines(path)
    except FileNotFoundError:
        existing = None
    if existing is None:
        if scope == "partition":
            lines.append(f"# Settings of partition {target} for big-mount")
        existing = []
    for line in existing:
        setting = line.split("#", 1)[0]
        key = setting.split("=", 1)[0].strip(BLANKS)
        if "=" in setting and key in changes:
            if key not in written and changes[key]:
                comment = " #" + line.split("#", 1)[1] if "#" in line else ""
                lines.append(f"{key}={changes[key]}{comment}")
            written.add(key)
        else:
            lines.append(line)
    lines += [
        f"{k}={changes[k]}" for k in keys(scope) if changes.get(k) and k not in written
    ]
    return lines


def _replace(path, lines):
    """Replace PATH whole, readable by every account. Settings are program
    state: no fsync, a power cut costs at most this change."""
    directory = os.path.dirname(path)
    try:
        fd, temporary = tempfile.mkstemp(prefix=".big-mount.", dir=directory)
    except OSError as error:
        raise Refused(f"cannot write in {directory}: {error}", EXIT_FAILED) from None
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape") as f:
            f.write("".join(line + "\n" for line in lines))
            os.fchmod(f.fileno(), 0o644)
        os.replace(temporary, path)
    except OSError as error:
        os.unlink(temporary)
        raise Refused(f"cannot write {path}: {error}", EXIT_FAILED) from None


def apply(argv, access):
    """Run one helper command; raises Refused. ACCESS: the caller is the
    access helper, so ACCESS_KEYS may change."""
    if argv == ["turn-on"]:
        if subprocess.run(
            ["systemctl", "enable", "big-mount.service"], check=False
        ).returncode:
            raise Refused("cannot enable big-mount.service", EXIT_FAILED)
        try:
            os.unlink(DISABLED_FLAG)
        except FileNotFoundError:
            pass
        return
    verb, target, scope, path, changes = _parse(argv)
    lock = _lock()
    try:
        # Checked under the lock: the access helper may write these keys
        # while a reset waits for it
        if not access:
            for key in ACCESS_KEYS:
                if key in changes:
                    raise Refused(
                        f"{key} is changed through the access helper", EXIT_NEEDS_ACCESS
                    )
                if verb == "reset" and key in read(path, scope):
                    raise Refused(
                        f"it has {key}: reset it through the access helper",
                        EXIT_NEEDS_ACCESS,
                    )
        # Two partitions with one NAME would want the same folder, and at
        # every boot the one with the lower UUID would take it from the other
        if changes.get("NAME"):
            folder = folder_name(changes["NAME"])
            for entry in (
                sorted(os.listdir(SETTINGS_DIR)) if os.path.isdir(SETTINGS_DIR) else []
            ):
                other = os.path.join(SETTINGS_DIR, entry)
                if (
                    not entry.endswith(".conf")
                    or other == path
                    or not os.path.isfile(other)
                ):
                    continue
                name = read(other, "partition").get("NAME")
                if name and folder_name(name) == folder:
                    raise Refused(
                        f"the folder name is already used by partition {entry[:-5]}"
                    )
        directory = os.path.dirname(path)
        for link in (directory, path):
            if os.path.islink(link):
                raise Refused(f"{link} is a link", EXIT_FAILED)
        if os.path.lexists(path) and not os.path.isfile(path):
            raise Refused(f"{path} is not a regular file", EXIT_FAILED)
        lines = [] if verb == "reset" else merged_lines(path, scope, target, changes)
        if scope == "partition" and not any(
            "=" in line.split("#", 1)[0] for line in lines
        ):
            # A partition left without settings has no file
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            return
        if not os.path.isdir(directory):
            os.mkdir(directory)
            # The page reads the settings as the person; umask is 077 here
            os.chmod(directory, 0o755)
        _replace(path, lines)
    except OSError as error:
        raise Refused(str(error), EXIT_FAILED) from None
    finally:
        os.close(lock)


def helper_main(argv, access):
    """Entry of the root helpers. Exit statuses: 0 written, 1 could not
    write, 2 bad arguments, 5 needs the access helper."""
    program = os.path.basename(sys.argv[0])
    if os.geteuid() != 0:
        print(f"{program}: must run as root", file=sys.stderr)
        return EXIT_FAILED
    # What it creates is private unless made readable on purpose: a lock
    # others could open would let any account hold every change back
    os.umask(0o077)
    try:
        apply(argv, access)
    except Refused as error:
        print(f"{program}: {error}", file=sys.stderr)
        return error.status
    return 0
