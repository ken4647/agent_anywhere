import asyncio
import base64
import hashlib
import json
import logging
import os
import stat
import tempfile
from pathlib import Path, PureWindowsPath
from uuid import uuid4

import httpx
from wechat_agent_sdk.account.storage import JsonFileStorage
from wechat_agent_sdk.api.auth import LoginResult, LoginStatus, check_login, request_login
from wechat_agent_sdk.api.client import ILinkBotClient, SessionExpiredError
from wechat_agent_sdk.media.cdn import CDN_BASE
from wechat_agent_sdk.media.crypto import decode_aes_key, decrypt, encrypt, generate_aes_key
from wechat_agent_sdk.transport import WeChatTransport
from wechat_agent_sdk.types import MediaInfo

from component.runtime import Attachment, UncertainDelivery

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp"}


class PrivateStorage(JsonFileStorage):
    def _load(self):
        # Fail closed on damaged credentials so a new scan cannot replace the bound owner.
        if self._data is None:
            self._data = json.loads(self._file.read_text()) if self._file.exists() else {}
        return self._data

    def _save(self):
        with tempfile.NamedTemporaryFile(mode="w", dir=self._state_dir, delete=False) as file:
            pending = Path(file.name)
            try:
                json.dump(self._data, file)
                file.flush()
                os.fsync(file.fileno())
                pending.replace(self._file)
            finally:
                pending.unlink(missing_ok=True)

    def bind(self, account: str, login: LoginResult) -> None:
        entry = self._get_account(account)
        entry.update(token=login.token, cursor="", meta={
            "user_id": login.user_id, "bot_id": login.bot_id, "base_url": login.base_url,
        })
        self._save()


async def download_attachment(media: MediaInfo, max_bytes: int) -> bytes:
    if not media.cdn_param:
        raise ValueError("The WeChat message is missing CDN download parameters")
    data = bytearray()
    async with httpx.AsyncClient(timeout=60.0) as client:
        async with client.stream(
            "GET", f"{CDN_BASE}/download", params={"encrypted_query_param": media.cdn_param}
        ) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > max_bytes + 16:
                    raise ValueError("The attachment exceeds the size limit")
                data.extend(chunk)
    if media.type == "image" and not (media.aes_key or media.aeskey_hex):
        result = bytes(data)
    else:
        result = decrypt(bytes(data), decode_aes_key(media.aes_key, media.aeskey_hex))
    if len(result) > max_bytes:
        raise ValueError("The attachment exceeds the size limit")
    return result


async def upload_and_send_attachment(
    client: ILinkBotClient, peer: str, context: str, name: str, data: bytes
) -> None:
    is_image = Path(name).suffix.lower() in IMAGE_SUFFIXES
    key = generate_aes_key()
    encrypted = encrypt(data, key)
    filekey = uuid4().hex
    ticket = await client.get_upload_url(
        filekey=filekey, media_type=1 if is_image else 3,
        to_user_id=peer, raw_size=len(data),
        raw_file_md5=hashlib.md5(data).hexdigest(), file_size=len(encrypted),
        aes_key_hex=key.hex(),
    )
    upload_url = ticket.get("upload_full_url")
    params = None
    if not upload_url:
        upload_param = ticket.get("upload_param")
        if not upload_param:
            raise RuntimeError("WeChat did not return a CDN upload URL")
        upload_url = f"{CDN_BASE}/upload"
        params = {"encrypted_query_param": upload_param, "filekey": filekey}
    if httpx.URL(upload_url).scheme != "https":
        raise RuntimeError("The WeChat CDN upload URL must use HTTPS")

    async with httpx.AsyncClient(timeout=120.0) as cdn:
        response = await cdn.post(
            upload_url, params=params, content=encrypted,
            headers={"Content-Type": "application/octet-stream"},
        )
        response.raise_for_status()
        download_param = response.headers.get("x-encrypted-param")
        if response.status_code != 200 or not download_param:
            raise RuntimeError("The WeChat CDN did not confirm the upload or return a download credential")

    media = {
        "encrypt_query_param": download_param,
        "aes_key": base64.b64encode(key.hex().encode("ascii")).decode("ascii"),
        "encrypt_type": 1,
    }
    if is_image:
        item = {"type": 2, "image_item": {"media": media, "mid_size": len(encrypted)}}
    else:
        item = {"type": 4, "file_item": {"media": media, "file_name": name, "len": str(len(data))}}
    await send_item(client, peer, context, item)


async def scan_wechat() -> LoginResult:
    try:
        import qrcode
    except ImportError:
        raise SystemExit("QR code login requires qrcode. Install it in the project virtual environment.") from None

    client = ILinkBotClient()
    try:
        session = await request_login(client)
        print("Scan this QR code with WeChat and confirm authorization on your phone.", flush=True)
        qr = qrcode.QRCode(border=2)
        qr.add_data(session.qr_url)
        qr.print_ascii(invert=True)
        try:
            async with asyncio.timeout(120):
                while True:
                    result = await check_login(client, session)
                    if result.status == LoginStatus.CONFIRMED:
                        if not result.token or not result.user_id:
                            raise SystemExit("WeChat did not return a login credential or user ID. Account linking failed.")
                        return result
                    if result.status in (LoginStatus.EXPIRED, LoginStatus.ERROR):
                        raise SystemExit("The WeChat QR code expired or authorization failed. Restart and try again.")
                    await asyncio.sleep(2)
        except TimeoutError:
            raise SystemExit("WeChat QR code login timed out. Restart and try again.") from None
    finally:
        await client.close()


async def send_item(client: ILinkBotClient, peer: str, context: str, item: dict) -> None:
    # The SDK's send helpers log API rejections without returning them.
    http = await client._ensure_client()
    try:
        response = await http.post(
            f"{client._base_url}/ilink/bot/sendmessage",
            json={"base_info": client._base_info(), "msg": {
                "from_user_id": "", "to_user_id": peer, "context_token": context,
                "client_id": f"agent-anywhere-{uuid4().hex}", "message_type": 2,
                "message_state": 2, "item_list": [item],
            }},
            timeout=30,
        )
    except httpx.TransportError as exc:
        raise UncertainDelivery from exc
    if response.status_code >= 500:
        raise UncertainDelivery
    response.raise_for_status()
    if response.content.strip():
        try:
            result = response.json()
        except ValueError as exc:
            raise UncertainDelivery from exc
        if not isinstance(result, dict):
            raise UncertainDelivery
        if result.get("ret", 0) or result.get("errcode", 0):
            raise RuntimeError("WeChat rejected the message")


def attachment_name(media: MediaInfo, data: bytes) -> str:
    name = PureWindowsPath(media.file_name or "").name
    name = "".join(char for char in name if char.isprintable())
    if name not in {"", ".", ".."} and len(name.encode()) <= 240:
        return name
    if media.type == "image":
        for prefix, suffix in ((b"\xff\xd8", ".jpg"), (b"\x89PNG", ".png"), (b"GIF8", ".gif"), (b"RIFF", ".webp")):
            if data.startswith(prefix):
                return "image" + suffix
    return "attachment"


class WeChat:
    def __init__(self, transport: WeChatTransport, owner: str, source: str, max_bytes: int):
        self.transport, self.owner, self.source, self.max_bytes = transport, owner, source, max_bytes

    @classmethod
    async def open(cls, private: Path, max_bytes: int):
        directory = private / "wechat"
        directory.mkdir(mode=0o700, exist_ok=True)
        directory.chmod(0o700)
        account = "agent-anywhere"
        storage = PrivateStorage(directory)
        account_file = directory / "accounts.json"
        if account_file.exists():
            account_file.chmod(0o600)
        token = await storage.load_token(account)
        meta = await storage.load_meta(account) or {}
        owner = meta.get("user_id")
        if not token or not owner:
            login = await scan_wechat()
            if owner and owner != login.user_id:
                raise PermissionError("Scan the QR code with the previously linked WeChat account")
            storage.bind(account, login)
            token, owner = login.token, login.user_id
            meta = await storage.load_meta(account)
        transport = WeChatTransport(account_id=account, storage=storage, token=token, api_base_url=meta.get("base_url") or "")
        await transport.connect()
        source = "wechat:" + (meta.get("bot_id") or account)
        return cls(transport, owner, source, max_bytes), storage, account

    async def messages(self, storage: PrivateStorage, account: str):
        cursor = await storage.load_cursor(account) or ""
        while True:
            try:
                messages, next_cursor = await self.transport.client.get_updates(cursor)
            except SessionExpiredError:
                await storage.save_token(account, "")
                raise
            except (httpx.HTTPError, RuntimeError) as exc:
                logging.warning("wechat_poll error=%s", type(exc).__name__)
                await asyncio.sleep(3)
                continue
            for raw in messages:
                parsed = self.transport.parse(raw)
                if not parsed or parsed.group_id or parsed.conversation_id != self.owner or not parsed.context_token:
                    continue
                if not parsed.text.strip() and not parsed.media:
                    continue
                identifier = parsed.message_id
                if not identifier:
                    payload = json.dumps(raw, sort_keys=True, ensure_ascii=False).encode()
                    identifier = "sha256:" + hashlib.sha256(payload).hexdigest()
                yield identifier, parsed
            if next_cursor and next_cursor != cursor:
                await storage.save_cursor(account, next_cursor)
                cursor = next_cursor

    async def receive(self, media: list[MediaInfo], root: Path) -> tuple[list[Attachment], list[str]]:
        attachments, errors = [], []
        directory = None
        for index, item in enumerate(media, 1):
            if item.type not in ("file", "image"):
                errors.append(f"Attachment {index} has an unsupported type.")
                continue
            try:
                data = await download_attachment(item, self.max_bytes)
                name = attachment_name(item, data)
                if directory is None:
                    root.mkdir(mode=0o700, exist_ok=True)
                    directory = Path(tempfile.mkdtemp(prefix="wechat-", dir=root))
                part = directory / str(index)
                part.mkdir(mode=0o700)
                pending = part / ".part"
                path = part / name
                pending.write_bytes(data)
                pending.replace(path)
                attachments.append(Attachment(name, path, item.type))
            except Exception as exc:
                logging.warning("wechat_download index=%s error=%s", index, type(exc).__name__)
                errors.append(f"Could not download or save attachment {index} ({type(exc).__name__}).")
        return attachments, errors

    async def send(
        self, peer: str, context: str, text: str, file: Path | None, *, file_name: str | None = None,
    ) -> None:
        if peer != self.owner:
            raise PermissionError("Unauthorized delivery destination")
        if file is None:
            await send_item(self.transport.client, peer, context, {"type": 1, "text_item": {"text": text}})
            return
        directory = os.open(file.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open(file.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > self.max_bytes:
                    raise ValueError("Invalid attachment file")
                data = stream.read(self.max_bytes + 1)
        finally:
            os.close(directory)
        if len(data) > self.max_bytes:
            raise ValueError("The attachment exceeds the size limit")
        await upload_and_send_attachment(self.transport.client, peer, context, file_name or file.name, data)
