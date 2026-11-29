import asyncio
import os
import shutil
import signal
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

BACKEND_NAMES = ("codex", "pi")


@dataclass(frozen=True)
class BackendSettings:
    executable: str
    private: Path
    state: Path
    timeout: float
    bwrap: str


@dataclass(frozen=True)
class Execution:
    prompt: str
    workspace: Path
    output: Path
    images: tuple[Path, ...]
    thread: str | None
    read_only: bool = False


@dataclass(frozen=True)
class Result:
    text: str
    thread: str


class Backend(Protocol):
    def isolation(self) -> list[str]: ...
    async def run(self, request: Execution) -> Result: ...


class BackendFactory:
    def __init__(self, config: dict, root: Path, *, private: Path, state: Path):
        self.config = config
        self.root = root
        self.private = private
        self.state = state
        self.timeout = float(config.get("execution_timeout_seconds", 600))
        if not 0 < self.timeout < float("inf"):
            raise ValueError("execution_timeout_seconds must be a finite positive number")
        self.bwrap = self._executable("bwrap")

    @staticmethod
    def _executable(name: str) -> str:
        path = shutil.which(name)
        if not path:
            raise RuntimeError(f"Executable not found: {name}")
        return path

    def create(self, name: str) -> Backend:
        if name not in BACKEND_NAMES:
            raise ValueError(f"Unknown backend: {name}")
        settings = BackendSettings(
            executable=self._executable(self.config.get(name, name)),
            private=self.private,
            state=self.state,
            timeout=self.timeout,
            bwrap=self.bwrap,
        )
        if name == "codex":
            from .codex import Codex
            return Codex(settings)

        from .pi import Pi
        location = self.config.get("pi_agent_dir") or os.getenv("PI_CODING_AGENT_DIR")
        agent_dir = (self.root / Path(location).expanduser()).resolve() if location else None
        return Pi(settings, agent_dir=agent_dir, model=self.config.get("pi_model"))


def isolation_command(
    settings: BackendSettings, *, read_only_root: bool = False, writable: tuple[Path, ...] = ()
) -> list[str]:
    command = [
        settings.bwrap, "--die-with-parent", "--unshare-pid",
        "--ro-bind" if read_only_root else "--bind", "/", "/",
        "--proc", "/proc", "--dev", "/dev",
    ]
    for directory in dict.fromkeys(writable):
        command.extend(["--bind", str(directory), str(directory)])
    for directory in (settings.private, settings.state):
        command.extend(["--tmpfs", str(directory), "--remount-ro", str(directory)])
    return command


async def run_cli(command: list[str], cwd: Path, timeout: float, name: str, data: bytes | None = None) -> bytes:
    process = await asyncio.create_subprocess_exec(
        *command, cwd=cwd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, start_new_session=True,
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(data), timeout)
    except (TimeoutError, asyncio.CancelledError):
        if process.returncode is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        await process.wait()
        raise
    if process.returncode:
        raise RuntimeError(f"{name} exited with status {process.returncode}")
    return stdout
