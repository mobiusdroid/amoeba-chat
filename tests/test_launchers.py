"""Check both installed console scripts through their public interface."""

import subprocess
import sysconfig
from pathlib import Path

from amoeba.repl import HELP


def test_console_help():
    """Both scripts show current usage and only the legacy script warns."""
    scripts = Path(sysconfig.get_path("scripts"))
    current = subprocess.run([scripts / "amoeba-chat", "--help"], capture_output=True,
                             text=True, check=True)
    legacy = subprocess.run([scripts / "amoeba", "--help"], capture_output=True,
                            text=True, check=True)
    assert current.stdout.startswith("usage: amoeba-chat ")
    assert "amoeba-chat --help" in HELP and "amoeba --help" not in HELP
    assert not current.stderr
    assert legacy.stdout == current.stdout
    assert "deprecated" in legacy.stderr and "v1.0.0" in legacy.stderr
    assert "amoeba-chat" in legacy.stderr
