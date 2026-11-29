import subprocess
import sys
from pathlib import Path


def isolation(command: list[str], private: Path, state: Path) -> None:
    probe = [
        *command, "/bin/sh", "-c",
        'test -z "$(ls -A "$1")" && test -z "$(ls -A "$2")"',
        "check", str(private), str(state),
    ]
    result = subprocess.run(probe, check=False, capture_output=True, timeout=10)
    if result.returncode:
        raise RuntimeError("Could not enable backend filesystem isolation. Check Bubblewrap and user namespace support.")

    terminal = subprocess.run(
        [*command, sys.executable, "-c", "import os; master, slave = os.openpty(); os.close(master); os.close(slave)"],
        check=False, capture_output=True, timeout=10,
    )
    if terminal.returncode:
        raise RuntimeError("Could not allocate a pseudoterminal in the backend sandbox. Check the Bubblewrap /dev mount.")
