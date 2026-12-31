"""Telethon userbot listener (read-only). Never sends anything from the personal account."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from telethon import TelegramClient, events, utils
from telethon.errors import RPCError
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


class Listener:
    """Reads the configured groups. The panel may change them while it runs."""

    def __init__(
        self,
        client: TelegramClient,
        groups: list[str | int],
        handle: Callable[[IncomingMessage], Awaitable[object]],
    ):
        self.client = client
        self.groups = groups
        self.handle = handle
        self.entities: dict[str | int, object] = {}  # resolved groups; Telegram limits lookups
        self.errors: dict[str | int, str] = {}
        self.ready = False
        self.login_problem: str | None = None
        self.tasks: set[asyncio.Task] = set()

    @property
    def problem(self) -> str | None:
        """What stops messages from arriving, in words for the panel."""
        if self.login_problem:
            return self.login_problem
        if not self.ready:
            return "Conectando ao Telegram…"
        if not self.client.is_connected():
            return "Telegram desconectado; tentando reconectar."
        if not any(g in self.entities for g in self.groups):
            return "Nenhum grupo válido. Adicione um grupo para receber ofertas."
        return None

    def title(self, group: str | int) -> str | None:
        entity = self.entities.get(group)
        return (utils.get_display_name(entity) or str(group)) if entity else None

    def chat_titles(self) -> dict[str, str]:
        """Chat id as stored in the audit log -> group title."""
        return {str(utils.get_peer_id(e)): self.title(g) for g, e in self.entities.items()}

    async def resolve(self, group: str | int):
        """Raises ValueError with the reason if this account cannot find the group."""
        try:
            if isinstance(group, int):
                await self.client.get_dialogs()  # a fresh session only knows ids it has seen
            return await self.client.get_entity(group)
        except (ValueError, TypeError, RPCError) as e:
            log.error("Grupo não encontrado", extra={"fields": {"group": group, "error": str(e)}})
            raise ValueError("Sua conta não encontrou este grupo no Telegram.") from e

    async def resolve_all(self, groups: list[str | int]) -> None:
        for g in groups:
            if g in self.entities:
                continue
            try:
                self.entities[g] = await self.resolve(g)
                self.errors.pop(g, None)
            except ValueError as e:
                self.errors[g] = str(e)
                continue
            log.info("Conectado ao grupo", extra={"fields": {"group": g, "title": self.title(g)}})

    def apply(self, groups: list[str | int]) -> None:
        """Listen to exactly these groups (the ones already resolved)."""
        self.groups = groups
        self.client.remove_event_handler(self._on_new)
        self.client.remove_event_handler(self._on_edit)
        chats = [self.entities[g] for g in groups if g in self.entities]
        if chats:  # an empty filter would mean "every chat of the account"
            # incoming=True drops messages sent by this account.
            self.client.add_event_handler(
                self._on_new, events.NewMessage(chats=chats, incoming=True)
            )
            self.client.add_event_handler(
                self._on_edit, events.MessageEdited(chats=chats, incoming=True)
            )
        log.info("Escutando mensagens", extra={"fields": {"groups": len(chats)}})

    def _spawn(self, event, edited: bool) -> None:
        # Never block Telethon's update loop; pipeline errors are handled inside handle().
        task = asyncio.create_task(self.handle(to_incoming(event, edited)))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _on_new(self, event) -> None:
        self._spawn(event, edited=False)

    async def _on_edit(self, event) -> None:
        self._spawn(event, edited=True)

    async def run(self) -> None:
        await self.client.connect()
        if not await self.client.is_user_authorized():
            self.login_problem = "Conta do Telegram sem login."
        elif (await self.client.get_me()).bot:
            self.login_problem = "A sessão do Telegram é de um bot, que não lê canais."
        if self.login_problem:
            self.login_problem += " Refaça o login no terminal (ver README) e reinicie o serviço."
            log.error(self.login_problem)
            await self.client.disconnect()  # releases the session file for the login command
            await asyncio.Event().wait()  # keep the service (and the panel) up
        await self.resolve_all(self.groups)
        self.apply(self.groups)  # read again: the panel may have removed one meanwhile
        self.ready = True
        await self.client.run_until_disconnected()
