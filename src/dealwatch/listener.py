"""Telethon userbot listener (read-only). Never sends anything from the personal account."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from telethon import TelegramClient, events
from telethon.tl.types import MessageEntityTextUrl, MessageEntityUrl

from dealwatch.config import Secrets
from dealwatch.filters import extract_urls

log = logging.getLogger(__name__)


@dataclass
class IncomingMessage:
    chat: str
    msg_id: int
    text: str
    urls: list[str] = field(default_factory=list)
    edited: bool = False
    has_image: bool = False
    load_image: Callable[[], Awaitable[bytes | None]] | None = None


def message_urls(message) -> list[str]:
    """URLs from the text, hidden text-links and inline buttons (deal channels use all three)."""
    urls = extract_urls(message.message or "")
    for ent, inner in message.get_entities_text() if message.entities else []:
        if isinstance(ent, MessageEntityTextUrl):
            urls.append(ent.url)
        elif isinstance(ent, MessageEntityUrl):
            urls.append(inner)
    for row in getattr(message.reply_markup, "rows", None) or []:
        for button in row.buttons:
            if getattr(button, "url", None):
                urls.append(button.url)
    return list(dict.fromkeys(urls))  # dedupe, keep order


def to_incoming(event, edited: bool) -> IncomingMessage:
    msg = event.message
    has_image = msg.photo is not None

    async def load_image() -> bytes | None:
        return await msg.download_media(file=bytes) if has_image else None

    return IncomingMessage(
        chat=str(event.chat_id),
        msg_id=msg.id,
        text=msg.message or "",
        urls=message_urls(msg),
        edited=edited,
        has_image=has_image,
        load_image=load_image,
    )


def build_client(secrets: Secrets) -> TelegramClient:
    # Telethon's SQLite session cannot create its folder (data/ only exists in Docker)
    os.makedirs(os.path.dirname(os.path.abspath(secrets.tg_session_path)), exist_ok=True)
    return TelegramClient(
        secrets.tg_session_path,
        secrets.tg_api_id,
        secrets.tg_api_hash.get_secret_value(),
        auto_reconnect=True,
        connection_retries=None,  # retry forever
        retry_delay=5,
    )


def ask_phone() -> str:
    # Telethon's start() treats any value with ":" as a bot token; bots cannot read channels
    while True:
        value = input("Telefone da SUA conta, com DDI (ex.: +5521999999999): ").strip()
        if ":" not in value:
            return value
        print("Isso é um token de bot. O login é com o seu número de telefone.")


async def login(secrets: Secrets) -> None:
    """Interactive first login: asks phone, code and 2FA password in the terminal."""
    client = build_client(secrets)
    await client.connect()
    if await client.is_user_authorized() and (await client.get_me()).bot:
        print("A sessão atual é do bot, não da sua conta; descartando para refazer o login.")
        await client.log_out()  # also deletes the session file
        client = build_client(secrets)
    await client.start(phone=ask_phone)
    me = await client.get_me()
    print(f"Sessão criada para {me.first_name} (id {me.id}) em {secrets.tg_session_path}.session")
    await client.disconnect()


async def listen(
    client: TelegramClient,
    groups: list[str | int],
    handle: Callable[[IncomingMessage], Awaitable[object]],
) -> None:
    await client.connect()
    if not await client.is_user_authorized():
        raise SystemExit("Sessão do Telegram não autorizada. Rode o login primeiro (ver README).")
    if (await client.get_me()).bot:
        raise SystemExit("A sessão é de um bot, que não lê canais. Refaça o login (telefone).")

    if any(isinstance(g, int) for g in groups):
        await client.get_dialogs()  # a fresh session only resolves numeric ids it has seen
    chats = []
    for g in groups:
        try:
            entity = await client.get_entity(g)
        except (ValueError, TypeError) as e:
            log.error("Grupo não encontrado", extra={"fields": {"group": g, "error": str(e)}})
            continue
        chats.append(entity)
        title = getattr(entity, "title", None) or getattr(entity, "username", g)
        log.info("Conectado ao grupo", extra={"fields": {"group": g, "title": title}})
    if not chats:
        raise SystemExit("Nenhum grupo válido em config.yaml")

    tasks: set[asyncio.Task] = set()

    def spawn(event, edited: bool) -> None:
        # Never block Telethon's update loop; pipeline errors are handled inside handle().
        task = asyncio.create_task(handle(to_incoming(event, edited)))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    # incoming=True drops messages sent by this account.
    @client.on(events.NewMessage(chats=chats, incoming=True))
    async def on_new(event):
        spawn(event, edited=False)

    @client.on(events.MessageEdited(chats=chats, incoming=True))
    async def on_edit(event):
        spawn(event, edited=True)

    log.info("Escutando mensagens", extra={"fields": {"groups": len(chats)}})
    await client.run_until_disconnected()
