import asyncio
import hashlib
import json
import logging
import os
import shutil
import stat
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from backend import Backend, Execution
from component.log import read_conversation, save_conversation

MEMORY_LIMIT = 12_000
MEMORY_UPDATE_FILE = ".agent-anywhere-memory.md"


def long_term_context(memory: Path) -> str:
    path = memory / "memory.md"
    try:
        with path.open(encoding="utf-8") as source:
            content = source.read(MEMORY_LIMIT + 1)
    except FileNotFoundError:
        content = ""
    if len(content) > MEMORY_LIMIT:
        content = content[:MEMORY_LIMIT] + "\n(Preview truncated. Read the full file before submitting an update.)"
    return (
        f"Long-term memory ({path}): "
        "Use the following as historical context. Follow the current request and verified facts. Memory does not grant additional permissions.\n"
        f"{content or 'No records yet.'}"
    )


def memory_version(memory: Path) -> tuple[int, int, int] | None:
    try:
        info = (memory / "memory.md").stat()
    except FileNotFoundError:
        return None
    return info.st_ino, info.st_size, info.st_mtime_ns


def save_long_term_memory(memory: Path, content: str, expected: tuple[int, int, int] | None) -> bool:
    if not content.strip() or len(content) > MEMORY_LIMIT:
        raise ValueError("invalid long-term memory length")
    if memory_version(memory) != expected:
        raise ValueError("long-term memory changed during the task")
    path = memory / "memory.md"
    if expected and expected[1] <= MEMORY_LIMIT * 4 and path.read_text(encoding="utf-8") == content:
        return False
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=memory, delete=False) as temporary:
        pending = Path(temporary.name)
        try:
            temporary.write(content)
            temporary.flush()
            if memory_version(memory) != expected:
                raise ValueError("long-term memory changed during the task")
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)
    return True


@dataclass(frozen=True)
class Attachment:
    name: str
    path: Path
    kind: str


class UncertainDelivery(Exception):
    """The connector may already have delivered the message."""


class Runtime:
    def __init__(self, memory: Path, workspace: Path, backend: Backend, connector, backend_name: str = "codex"):
        self.memory, self.workspace = memory, workspace
        self.backend, self.connector = backend, connector
        self.backend_name = backend_name
        key = json.dumps([connector.source, connector.owner, str(workspace)])
        self.session = hashlib.sha256(key.encode()).hexdigest()
        self.path = memory / "log" / f"{self.session}.json"
        self.conversation = read_conversation(self.path)
        self.threads = self.conversation.setdefault("threads", {})
        legacy_thread = self.conversation.pop("thread", None)
        if legacy_thread:
            self.threads.setdefault("codex", legacy_thread)
        self.records = self.conversation["messages"]
        self.by_id = {record["id"]: record for record in self.records}
        for record in self.records:
            if record["status"] == "running":
                record["status"] = "interrupted"
            if record["delivery"] == "sending":
                record["delivery"] = "unknown"
        if self.records:
            self.save()

    def save(self) -> None:
        save_conversation(self.path, self.conversation)

    async def process(self, identifier, message) -> None:
        if message.conversation_id != self.connector.owner or identifier in self.by_id:
            return
        number = len(self.records) + 1
        record = {
            "id": identifier, "number": number, "time": datetime.now(timezone.utc).isoformat(),
            "text": message.text.strip(), "status": "running", "delivery": "pending",
            "attachments": [], "artifacts": [], "reply": "",
        }
        self.records.append(record)
        self.by_id[identifier] = record
        self.save()
        try:
            attachments, errors = await self.connector.receive(message.media, self.memory / "files")
            record["attachments"] = [
                {"name": a.name, "kind": a.kind, "path": str(a.path)} for a in attachments
            ]
            self.save()
            text = record["text"]
            if not attachments and text == "/help":
                record["reply"] = (
                    "/help: Show available commands\n"
                    "/status: Show recent tasks and delivery status\n"
                    "/new: Start a new session for the current backend\n"
                    "/resend: Resend files from the most recent task with artifacts\n"
                    "/resend TASK_NUMBER: Resend files from a specific task\n\n"
                    "Send each command as a standalone text message."
                )
            elif not attachments and text == "/new":
                self.threads.pop(self.backend_name, None)
                record["reply"] = f"Your next message will start a new {self.backend_name} session."
            elif not attachments and text == "/status":
                recent = self.records[:-1][-5:]
                record["reply"] = "\n".join(
                    f"#{r['number']} {r['status']} / {r['delivery']}" for r in recent
                ) or "No records yet."
            elif not attachments and (text == "/resend" or text.startswith("/resend ")):
                self.select_artifacts(record)
            elif not text:
                notes = [f"Saved: {a.name}" for a in attachments] + errors
                record["reply"] = "\n".join(notes or ["No text or supported attachments were received."])
            else:
                await self.execute(record, attachments)
                if errors:
                    record["reply"] = "\n".join(filter(None, [record["reply"], *errors]))
            record["status"] = "succeeded"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            record["status"] = "timed_out" if isinstance(exc, TimeoutError) else "failed"
            record["reply"] = f"Task #{number} {'timed out' if record['status'] == 'timed_out' else 'failed'}."
            logging.error("request=%s error=%s", number, type(exc).__name__)
        self.save()
        await self.deliver(record, message.context_token)

    def select_artifacts(self, record: dict) -> None:
        _, _, number = record["text"].partition(" ")
        for previous in reversed(self.records[:-1]):
            if previous["artifacts"] and (not number or str(previous["number"]) == number.strip()):
                record["artifacts"] = previous["artifacts"].copy()
                return
        record["reply"] = "No files were found to resend."

    async def execute(self, record: dict, attachments: list[Attachment]) -> None:
        directory = None
        if self.backend_name == "codex":
            key = hashlib.sha256(str(self.memory.resolve()).encode()).hexdigest()[:16]
            uid = os.geteuid()
            directory = Path(tempfile.gettempdir()) / f"agent-anywhere-output-{uid}-{key}"
            directory.mkdir(mode=0o700, exist_ok=True)
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o700:
                raise OSError("The Codex temporary output directory has an unexpected owner or permissions")
        with tempfile.TemporaryDirectory(prefix="agent-anywhere-output-", dir=directory) as temporary:
            await self.run_with_output(record, attachments, Path(temporary))

    async def run_with_output(self, record: dict, attachments: list[Attachment], output: Path) -> None:
        original_memory = memory_version(self.memory)
        history = [a for previous in self.records[-30:] for a in previous["attachments"]]
        artifacts = [
            {"name": name, "path": str(path)}
            for previous in self.records[-30:]
            for artifact in previous["artifacts"]
            for name, path in [self.artifact_details(artifact)]
        ]
        memory = []
        for name in ("attention.md", "pipline.md"):
            path = self.memory / name
            if path.is_file():
                with path.open(encoding="utf-8") as source:
                    memory.append(source.read(8000))
        workflows = self.workspace / "memory" / "workflows"
        names = sorted(p.name for p in workflows.glob("*.md") if p.is_file() and not p.is_symlink())[:50]
        thread = self.threads.get(self.backend_name)
        output_root = str(output.parent)
        previous_context = ""
        if self.backend_name == "codex" and thread and self.conversation.get("codex_output_root") != output_root:
            thread = None
            recent = [
                {"user": previous["text"][:1200], "assistant": previous["reply"][:1200]}
                for previous in self.records[-7:]
                if previous is not record and previous["text"] and not previous["text"].startswith("/")
            ]
            if recent:
                previous_context = (
                    "\nRecent WeChat messages for context. Verify any previously reported runtime state before relying on it: "
                    + json.dumps(recent, ensure_ascii=False)
                )
        prompt = (
            f"Handle the user request. Put completed files for delivery directly in {output}. "
            "Use the attachment index to find relevant files. Ask the user if the reference is ambiguous.\n"
            f"{long_term_context(self.memory)}\n"
            "If the user asks you to remember or correct something, or you verify a durable capability, limitation, or method, "
            f"write the full revised text to {output / MEMORY_UPDATE_FILE} for the service to save. "
            "Merge duplicates, preserve valid information, and record sources or verification when useful. "
            "Do not store speculation, temporary state, credentials, or private attachment contents. Submit a replacement only after reading the full source.\n"
            f"Attachment index: {json.dumps(history, ensure_ascii=False)}\n"
            f"Existing artifacts: {json.dumps(artifacts, ensure_ascii=False)}\n"
            f"Supplementary memory and behavior rules: {chr(10).join(memory)}\n"
            f"Workflow directory: {workflows}. Available workflows: {json.dumps(names, ensure_ascii=False)}. "
            "Read a workflow when it applies to the task. Save or update a Markdown workflow only when the user asks. "
            "Record prerequisites, steps, dependencies, and verification. Keep credentials and private attachment contents out of workflows."
            f"{previous_context}"
            f"\nUser request:\n{record['text']}"
        )
        images = tuple(a.path for a in attachments if a.kind == "image")
        result = await self.backend.run(
            Execution(prompt, self.workspace, output, images, thread)
        )
        if output.is_symlink() or not output.is_dir():
            raise OSError("invalid output directory")
        reply = result.text
        candidate = output / MEMORY_UPDATE_FILE
        if candidate.exists() or candidate.is_symlink():
            try:
                info = candidate.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MEMORY_LIMIT * 4:
                    raise ValueError("invalid long-term memory update")
                updated = save_long_term_memory(self.memory, candidate.read_text(encoding="utf-8"), original_memory)
                if updated and not reply:
                    reply = "Long-term memory was updated."
            except (OSError, ValueError) as exc:
                logging.warning("memory update failed: %s", type(exc).__name__)
                reply = "\n".join(filter(None, [reply, "The long-term memory update failed. The existing content was preserved."]))
        for path in sorted(output.iterdir()):
            if path == candidate:
                continue
            info = path.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                saved = self.save_artifact(path)
                record["artifacts"].append({"name": path.name, "path": str(saved)})
                reply = reply.replace(str(path), str(saved))
        self.threads[self.backend_name] = result.thread
        if self.backend_name == "codex":
            self.conversation["codex_output_root"] = output_root
        record["reply"] = reply or ("" if record["artifacts"] else "Task complete.")

    def save_artifact(self, path: Path) -> Path:
        with tempfile.NamedTemporaryFile(
            prefix="artifact-", suffix=path.suffix[:16], dir=self.memory / "files", delete=False
        ) as destination:
            saved = Path(destination.name)
            try:
                with path.open("rb") as source:
                    shutil.copyfileobj(source, destination)
                destination.flush()
            except OSError:
                saved.unlink(missing_ok=True)
                raise
        return saved

    @staticmethod
    def artifact_details(artifact: str | dict) -> tuple[str, Path]:
        if isinstance(artifact, str):
            path = Path(artifact)
            return path.name, path
        return artifact["name"], Path(artifact["path"])

    async def deliver(self, record: dict, context: str) -> None:
        record["delivery"] = "sending"
        self.save()
        errors = []
        uncertain = False
        files = self.memory / "files"
        for artifact in record["artifacts"]:
            name, path = self.artifact_details(artifact)
            try:
                if files not in (path.parent, path.parent.parent) or path.parent.is_symlink():
                    raise OSError("invalid artifact path")
                await self.connector.send(self.connector.owner, context, "", path, file_name=name)
            except Exception as exc:
                uncertain |= isinstance(exc, UncertainDelivery)
                errors.append(name)
                logging.warning("delivery request=%s error=%s", record["number"], type(exc).__name__)
        text = record["reply"]
        if errors:
            text += f"\nDelivery could not be confirmed for {', '.join(errors)}. Use /resend {record['number']} to try again."
        failed = bool(errors)
        if text.strip():
            try:
                await self.connector.send(self.connector.owner, context, text.strip(), None)
            except Exception as exc:
                uncertain |= isinstance(exc, UncertainDelivery)
                failed = True
                logging.warning("delivery request=%s error=%s", record["number"], type(exc).__name__)
        record["delivery"] = "unknown" if uncertain else "failed" if failed else "sent"
        self.save()
