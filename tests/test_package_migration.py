"""Package rename biglinux-settings -> big-system-config.

Regression: removing the old package saved the user's /etc/biglinux/sleep.conf
as sleep.conf.pacsave and installed the default (every handler off). The
Realtek Wi-Fi protection was silently disabled and the adapter did not come
back after the next suspend. post_install must restore the user's choices.
"""

import configparser
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTLET = ROOT / "pkgbuild/big-system-config.install"

DEFAULT = """# BigLinux Sleep Handler Configuration
[handlers]
backlight=false
network=false
"""

pytestmark = pytest.mark.skipif(
    os.geteuid() == 0, reason="the test-only path override is ignored as root"
)


def run_post_install(conf: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", f'. "{SCRIPTLET}"; post_install'],
        env={"PATH": "/usr/bin:/bin", "BIG_SYSTEM_CONFIG_SLEEP_CONF": str(conf)},
        capture_output=True,
        text=True,
        timeout=30,
    )


def handlers(conf: Path) -> dict[str, str]:
    values = {}
    for line in conf.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def test_restores_wifi_protection_from_pacsave(tmp_path):
    conf = tmp_path / "sleep.conf"
    conf.write_text(DEFAULT)
    # The file saved from the user's machine: Wi-Fi protection on
    (tmp_path / "sleep.conf.pacsave").write_text(
        "[handlers]\nbacklight=false\nnetwork=true\ngnome=false\n"
    )

    result = run_post_install(conf)

    assert result.returncode == 0, result.stderr
    assert handlers(conf) == {"backlight": "false", "network": "true"}
    assert not (tmp_path / "sleep.conf.pacsave").exists()
    assert (tmp_path / "sleep.conf.pacsave.migrated").exists()
    assert "restored suspend options" in result.stdout


def test_reads_only_the_handlers_section_and_tolerates_formatting(tmp_path):
    conf = tmp_path / "sleep.conf"
    conf.write_text(DEFAULT)
    (tmp_path / "sleep.conf.pacsave").write_text(
        "[other]\nnetwork=false\n[handlers]\n  BackLight = TRUE  # on\nNetwork=true\n"
    )
    assert run_post_install(conf).returncode == 0
    assert handlers(conf) == {"backlight": "true", "network": "true"}


def hook_reads(text: str) -> bool | None:
    """network as the sleep hook's ConfigParser reads it; None when it finds no usable value."""
    config = configparser.ConfigParser(strict=False, inline_comment_prefixes=("#", ";"))
    config.read_string(text)
    try:
        return config.getboolean("handlers", "network")
    except (configparser.Error, ValueError):
        return None


@pytest.mark.parametrize(
    "saved_text",
    [
        "[handlers]\nnetwork=yes\n",
        "[handlers]\nnetwork=On\n",
        "[handlers]\nnetwork=1\n",
        "[handlers]\nnetwork=no\n",
        "[handlers]\nnetwork=OFF\n",
        "[handlers]\nnetwork=0\n",
        "[handlers]\nNetwork = TRUE  # on\n",
        "[handlers]\nnetwork=off ; note\n",
        "[handlers]\nnetwork=on#comment\n",
        "[handlers]\nnetwork=o n\n",
        "[handlers]\nnetwork=true;x\n",
        "[handlers] # saved settings\nnetwork=on\n",
        "[HANDLERS]\nnetwork=on\n",
        "[handlers]\nnetwork=on\nnetwork:off\n",
    ],
)
def test_migration_agrees_with_the_hook(tmp_path, saved_text):
    expected = hook_reads(saved_text)
    conf = tmp_path / "sleep.conf"
    # A value no migration writes, so neither a skipped nor a wrong rewrite passes by chance
    before = {True: "false", False: "true", None: "untouched"}[expected]
    conf.write_text(DEFAULT.replace("network=false", f"network={before}"))
    (tmp_path / "sleep.conf.pacsave").write_text(saved_text)

    assert run_post_install(conf).returncode == 0

    if expected is None:
        assert handlers(conf)["network"] == before
    else:
        assert handlers(conf)["network"] == str(expected).lower()


def test_without_pacsave_nothing_changes(tmp_path):
    conf = tmp_path / "sleep.conf"
    conf.write_text(DEFAULT)
    assert run_post_install(conf).returncode == 0
    assert conf.read_text() == DEFAULT


def test_invalid_saved_values_are_ignored(tmp_path):
    conf = tmp_path / "sleep.conf"
    conf.write_text(DEFAULT)
    saved = tmp_path / "sleep.conf.pacsave"
    saved.write_text("[handlers]\nnetwork=maybe\n")
    assert run_post_install(conf).returncode == 0
    assert conf.read_text() == DEFAULT
    assert saved.exists()  # nothing migrated: keep it for the user


def test_pkgbuild_ships_the_scriptlet():
    pkgbuild = (ROOT / "pkgbuild/PKGBUILD").read_text()
    assert "install=big-system-config.install" in pkgbuild
    assert "backup=('etc/biglinux/sleep.conf')" in pkgbuild
