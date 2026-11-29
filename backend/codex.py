import json
import tempfile
from pathlib import Path
from uuid import UUID

from backend import BackendSettings, Execution, Result, isolation_command, run_cli


class Codex:
    def __init__(self, settings: BackendSettings):
        self.settings = settings

    def isolation(self) -> list[str]:
        return isolation_command(self.settings)

    async def run(self, request: Execution) -> Result:
        with tempfile.TemporaryDirectory(prefix="agent-anywhere-") as directory:
            reply = Path(directory) / "reply.txt"
            command = self.isolation() + [
                "--", self.settings.executable, "--sandbox", "read-only" if request.read_only else "workspace-write",
                "--ask-for-approval", "never",
            ]
            if not request.read_only:
                # Codex retains writable roots when resuming a thread.
                command.extend(["--add-dir", str(request.output.parent)])
            command.append("exec")
            if request.thread:
                command.append("resume")
            command.extend(["--skip-git-repo-check", "--json", "--output-last-message", str(reply)])
            command.extend(f"--image={path}" for path in request.images)
            command.append("--")
            if request.thread:
                command.append(str(UUID(request.thread)))
            stdout = await run_cli(
                command + ["-"], request.workspace, self.settings.timeout, "Codex", request.prompt.encode()
            )
            thread = request.thread
            for line in stdout.splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get("type") == "thread.started":
                    returned = str(UUID(event["thread_id"]))
                    if thread and thread != returned:
                        raise RuntimeError("Codex returned another thread ID")
                    thread = returned
            if not thread:
                raise RuntimeError("Codex did not return a thread ID")
            if not reply.is_file() and not any(request.output.iterdir()):
                raise RuntimeError("Codex did not return a reply")
            return Result(reply.read_text(encoding="utf-8").strip() if reply.is_file() else "", thread)
