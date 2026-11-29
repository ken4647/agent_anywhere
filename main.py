import argparse
import asyncio
import fcntl
import json
import os
import signal
import tempfile
from contextlib import suppress
from pathlib import Path

from backend import BACKEND_NAMES, Backend, BackendFactory
from component import check, heartbeat, log, proxy
from component.runtime import Runtime

ROOT = Path(__file__).resolve().parent


def load_config(path: Path) -> dict:
    content = path.read_text(encoding="utf-8")
    try:
        settings = json.loads(content)
    except json.JSONDecodeError:
        import yaml
        settings = yaml.safe_load(content)
    if not isinstance(settings, dict):
        raise ValueError("The configuration file must contain a mapping")
    return settings


def backend_choices(config: dict) -> tuple[str, str | None]:
    backend = config.get("backend", "codex")
    if backend not in BACKEND_NAMES:
        raise ValueError("backend must be codex or pi")
    interval, _ = heartbeat.settings(config)
    selected = config.get("heartbeat_backend")
    if selected is not None and selected not in BACKEND_NAMES:
        raise ValueError("heartbeat_backend must be codex, pi, or null")
    return backend, (selected or backend) if interval else None


async def serve(
    config: dict, backends: dict[str, Backend], workspace: Path, private: Path
) -> None:
    from connector.wechat import WeChat

    loop = asyncio.get_running_loop()
    current = asyncio.current_task()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, current.cancel)
    max_bytes = int(config.get("attachment_limit_mib", 25)) * 1024 * 1024
    if max_bytes <= 0:
        raise ValueError("attachment_limit_mib must be greater than zero")
    connector, storage, account = await WeChat.open(private, max_bytes)
    try:
        backend_name, heartbeat_name = backend_choices(config)
        runtime = Runtime(ROOT / "memory", workspace, backends[backend_name], connector, backend_name)

        interval, prompt = heartbeat.settings(config)
        lock = asyncio.Lock()
        heartbeat_task = (
            asyncio.create_task(heartbeat.run(
                interval, prompt, backends[heartbeat_name], workspace, lock, heartbeat_name, memory=runtime.memory,
            ))
            if heartbeat_name else None
        )
        print("Agent Anywhere is running. Send a message from the linked WeChat chat.", flush=True)
        try:
            async for identifier, message in connector.messages(storage, account):
                async with lock:
                    await runtime.process(identifier, message)
        finally:
            if heartbeat_task is not None:
                heartbeat_task.cancel()
                with suppress(asyncio.CancelledError):
                    await heartbeat_task
    finally:
        await connector.transport.client.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Agent Anywhere WeChat service")
    parser.add_argument("--config", type=Path, default=ROOT / "config.yaml")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Check the local environment without signing in to WeChat")
    mode.add_argument("--status", action="store_true", help="Show recent tasks and delivery issues")
    args = parser.parse_args()
    os.umask(0o077)
    log.configure()
    try:
        config = load_config(args.config)
        requested = dict.fromkeys(name for name in backend_choices(config) if name)
        state = ROOT / "memory" / "log"
        if args.status:
            for path in sorted(state.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
                for record in log.read_conversation(path)["messages"][-10:]:
                    print(f"{path.stem[:8]} #{record['number']} {record['status']} / {record['delivery']}")
            return
        private = ROOT / "config" / "private"
        workspace = (ROOT / config.get("workspace", ".")).resolve(strict=True)
        if not workspace.is_dir():
            raise ValueError("workspace must be a directory")
        proxy.configure(config.get("proxy"))

        def build_backends(credentials: Path, logs: Path) -> dict[str, Backend]:
            factory = BackendFactory(config, ROOT, private=credentials, state=logs)
            backends = {name: factory.create(name) for name in requested}
            for backend in backends.values():
                check.isolation([*backend.isolation(), "--"], credentials, logs)
            return backends

        if args.check:
            import connector.wechat
            import qrcode
            with tempfile.TemporaryDirectory() as tmp:
                credentials = Path(tmp) / "private"
                credentials.mkdir(mode=0o700)
                logs = state if state.is_dir() else Path(tmp) / "log"
                logs.mkdir(mode=0o700, exist_ok=True)
                build_backends(credentials, logs)
            print(f"Workspace: {workspace}\nBackend dependencies ({', '.join(requested)}), WeChat dependencies, and isolation checks passed.")
            return
        lock = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            private.mkdir(mode=0o700, parents=True, exist_ok=True)
            private.chmod(0o700)
            state.mkdir(mode=0o700, parents=True, exist_ok=True)
            (state.parent / "files").mkdir(mode=0o700, exist_ok=True)
            backends = build_backends(private, state)
            from wechat_agent_sdk.api.client import SessionExpiredError
            try:
                asyncio.run(serve(config, backends, workspace, private))
            except SessionExpiredError:
                parser.exit(1, "WeChat login expired. Restart and scan the QR code again.\n")
        finally:
            os.close(lock)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    except BlockingIOError:
        parser.exit(1, "Agent Anywhere is already running.\n")
    except (OSError, ValueError, RuntimeError, ImportError) as exc:
        parser.exit(1, f"Startup failed: {exc}\n")


if __name__ == "__main__":
    main()
