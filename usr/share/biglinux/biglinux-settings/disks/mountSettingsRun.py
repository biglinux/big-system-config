#!/usr/bin/python3 -IB
"""Writes Big-Mount's settings for the Disks and partitions page, as root.

Started through pkexec (polkit action
org.biglinux.big-system-config.disks-settings, which keeps the authorization
for a while). Refuses OWNER and NOSUID: mountAccessRun.py changes them.

    set global|UUID KEY=VALUE...   KEY= removes the setting
    reset UUID                     removes every setting of that partition
    turn-on                        enables big-mount.service, removes
                                   /etc/bigmountall-no

Exit statuses: 0 written, 1 could not write, 2 bad arguments, 5 needs
mountAccessRun.py. Changes take effect at the next boot.
"""

import sys

# -I keeps the caller's directory and environment out of sys.path
sys.path.insert(0, "/usr/share/biglinux/biglinux-settings")
import mount_settings  # noqa: E402

sys.exit(mount_settings.helper_main(sys.argv[1:], access=False))
