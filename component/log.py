import logging


def configure() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # HTTP client debug logs can contain signed CDN URLs.
    for name in ("httpx", "httpcore", "wechat_agent_sdk"):
        logging.getLogger(name).setLevel(logging.ERROR)


def read_conversation(path):
    import json

    if not path.exists():
        return {"threads": {}, "messages": []}
    return json.loads(path.read_text(encoding="utf-8"))


def save_conversation(path, conversation):
    import json
    import os
    import tempfile
    from pathlib import Path

    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        pending = Path(file.name)
        try:
            json.dump(conversation, file, ensure_ascii=False, indent=2)
            file.flush()
            os.fsync(file.fileno())
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)
