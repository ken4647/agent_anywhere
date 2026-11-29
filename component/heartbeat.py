import asyncio
import json
import logging
import math
import tempfile
from pathlib import Path

from backend import Backend, Execution
from component.runtime import MEMORY_LIMIT, long_term_context, memory_version, save_long_term_memory

DEFAULT_INTERVAL = 3600
DEFAULT_PROMPT = "Review the current workspace and outstanding tasks. Provide a short summary. Do not modify files or disclose sensitive information."


def interval_seconds(value: object) -> float:
    if isinstance(value, bool):
        raise ValueError("heartbeat_interval_seconds must be a nonnegative number")
    try:
        interval = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("heartbeat_interval_seconds must be a nonnegative number") from exc
    if not math.isfinite(interval) or interval < 0:
        raise ValueError("heartbeat_interval_seconds must be a finite nonnegative number")
    return interval


def settings(config: dict) -> tuple[float, str]:
    interval = interval_seconds(config.get("heartbeat_interval_seconds", DEFAULT_INTERVAL))
    if not interval:
        return interval, ""
    prompt = config.get("heartbeat_prompt", DEFAULT_PROMPT)
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("heartbeat_prompt must be nonempty when the heartbeat is enabled")
    return interval, prompt


async def run_once(prompt: str, backend: Backend, workspace: Path, memory: Path) -> bool:
    original_memory = memory_version(memory)
    request = (
        f"{long_term_context(memory)}\n\nHeartbeat task:\n{prompt}\n\n"
        "Organize long-term memory. Merge duplicates, improve the structure, and preserve confirmed facts, preferences, and sources. "
        "Keep unresolved conflicts and uncertainties. Do not infer new memories from this check. "
        "Work from the existing file. If the preview is incomplete, read the full file before revising it. "
        'Return exactly one JSON object in this format: {"summary":"heartbeat summary","memory":null}. '
        f"If an update is needed, set memory to the complete Markdown text, up to {MEMORY_LIMIT} characters. "
        "Leave memory as null if no changes are needed or if you cannot verify the entire source."
    )
    with tempfile.TemporaryDirectory(prefix="agent-anywhere-heartbeat-") as output:
        result = await backend.run(Execution(request, workspace, Path(output), (), None, read_only=True))
    response = json.loads(result.text)
    if not isinstance(response, dict) or "memory" not in response:
        raise ValueError("invalid heartbeat response")
    content = response["memory"]
    if content is None:
        return False
    if not isinstance(content, str):
        raise ValueError("invalid heartbeat memory update")
    return save_long_term_memory(memory, content, original_memory)


async def run(
    interval: float, prompt: str, backend: Backend, workspace: Path, lock: asyncio.Lock, name: str,
    *, memory: Path,
) -> None:
    if interval == 0:
        return
    clock = asyncio.get_running_loop().time
    deadline = clock() + interval
    while True:
        await asyncio.sleep(max(0, deadline - clock()))
        try:
            async with lock:
                logging.info("heartbeat backend=%s status=started", name)
                updated = await run_once(prompt, backend, workspace, memory)
            logging.info("heartbeat backend=%s status=succeeded memory_updated=%s", name, updated)
        except Exception as exc:
            logging.error("heartbeat backend=%s status=failed error=%s", name, type(exc).__name__)
        deadline += interval
        now = clock()
        if deadline <= now:
            deadline = now + interval
