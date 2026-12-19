#!/usr/bin/python3 -IB
"""Writes Big-Mount's settings, OWNER and NOSUID included, as root.

Who owns the files of a partition, and whether programs stored there run
with special privileges: started through pkexec (polkit action
org.biglinux.big-system-config.disks-access, the password every time). Same
commands and exit statuses as mountSettingsRun.py.
"""

import sys

# -I keeps the caller's directory and environment out of sys.path
sys.path.insert(0, "/usr/share/biglinux/biglinux-settings")
import mount_settings  # noqa: E402

sys.exit(mount_settings.helper_main(sys.argv[1:], access=True))
