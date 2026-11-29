import json
import tempfile
from pathlib import Path
from uuid import UUID, uuid4

from backend import BackendSettings, Execution, Result, isolation_command, run_cli


class Pi:
    def __init__(
        self, settings: BackendSettings, *, agent_dir: Path | None = None, model: str | None = None,
    ):
        self.settings = settings
        self.agent_dir = agent_dir if agent_dir is not None else Path.home() / ".pi" / "agent"
        if not self.agent_dir.is_dir():
            raise ValueError("The Pi configuration directory is missing. Start Pi and sign in to a model provider first.")
        if model is not None and (not isinstance(model, str) or not model.strip()):
            raise ValueError("pi_model must be a model name or null")
        self.model = model

    def isolation(self, writable: tuple[Path, ...] = ()) -> list[str]:
        return isolation_command(self.settings, read_only_root=True, writable=writable)

    async def run(self, request: Execution) -> Result:
        thread = str(UUID(request.thread)) if request.thread else str(uuid4())
        with tempfile.TemporaryDirectory(prefix="agent-anywhere-pi-") as scratch:
            directory = Path(scratch)
            prompt = directory / "prompt.md"
            prompt.write_text(request.prompt, encoding="utf-8")
            writable = (directory, self.agent_dir)
            if not request.read_only:
                writable += (request.workspace, request.output)
            command = self.isolation(writable) + [
                "--setenv", "TMPDIR", scratch, "--setenv", "PI_CODING_AGENT_DIR", str(self.agent_dir),
                "--", self.settings.executable, "--mode", "json", "--offline", "--no-approve",
                "--no-extensions", "--no-mcp", "--session-dir", str(self.agent_dir / "sessions"),
                "--session-id", thread,
            ]
            if request.read_only:
                command.extend(["--tools", "read,grep,find,ls"])
            if self.model:
                command.extend(["--model", self.model])
            command.extend(["--", f"@{prompt}"])
            command.extend(f"@{image}" for image in request.images)
            command.append("Follow the attached task instructions.")
            stdout = await run_cli(command, request.workspace, self.settings.timeout, "Pi")
        return parse_result(stdout, thread)


def parse_result(stdout: bytes, thread: str) -> Result:
    session = None
    final = None
    settled = False
    for line in stdout.split(b"\n"):
        if not line.strip():
            continue
        event = json.loads(line)
        kind = event.get("type")
        if kind == "session":
            session = event.get("id")
        elif kind == "message_end":
            message = event["message"]
            if message.get("role") == "assistant":
                final = message
        elif kind == "agent_settled":
            if event.get("aborted"):
                raise RuntimeError("Pi aborted the request")
            settled = True
    if session != thread:
        raise RuntimeError("Pi did not return the requested session ID")
    if not settled or final is None or final.get("stopReason") in {"error", "aborted"}:
        raise RuntimeError("Pi did not complete the request")
    text = "\n".join(block["text"] for block in final.get("content", []) if block.get("type") == "text")
    return Result(text.strip(), thread)
