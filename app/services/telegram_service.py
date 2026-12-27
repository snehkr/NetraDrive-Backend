import asyncio
import logging
import time
from collections import OrderedDict
from contextlib import aclosing
from typing import AsyncGenerator, Optional

import pyrogram
from pyrogram import Client, raw
from pyrogram.crypto import aes as pyrogram_aes
from pyrogram.types import Message

from app.config import settings
from app.services.transfer_manager import TransferCancelled, transfer_manager
from app.utils.progress import progress

logger = logging.getLogger(__name__)

CHUNK_SIZE = 1024 * 1024  # Pyrogram streams in 1 MiB chunks
CAPTION_LIMIT = 1024
DELETE_BATCH = 100  # Telegram accepts at most 100 ids per delete call
MESSAGE_CACHE_SIZE = 256
MESSAGE_CACHE_TTL_SECONDS = 60.0

def _build_client() -> Client:
    # Tuned for a headless storage client using Kurigram (MTProto fork of Pyrogram).
    return Client(
        name="netradrive_memory",
        api_id=settings.telegram_api_id,
        api_hash=settings.telegram_api_hash,
        session_string=settings.telegram_session_string,
        in_memory=True,
        no_updates=True,
        skip_updates=True,
        workers=1,
        sleep_threshold=15,
        retries=10,
        retry_delay=1,
        timeout=15,
        max_concurrent_transmissions=settings.telegram_max_transmissions,
        max_message_cache_size=MESSAGE_CACHE_SIZE,
        max_topic_cache_size=1,
        max_sticker_set_name_cache_size=1,
        fetch_replies=False,
        fetch_topics=False,
        fetch_stories=False,
        fetch_stickers=False,
    )


# Telegram service class
class TelegramService:
    def __init__(self, client: Optional[Client] = None):
        self.client: Optional[Client] = client
        self.chat_id = settings.telegram_storage_chat_id
        # Avoid an extra Telegram RPC round-trip on every Range seek.
        self._message_cache: OrderedDict[int, tuple[float, Message]] = OrderedDict()

    def _get_cached_message(self, message_id: int) -> Optional[Message]:
        entry = self._message_cache.get(message_id)
        if not entry:
            return None
        expires_at, message = entry
        if time.monotonic() >= expires_at:
            self._message_cache.pop(message_id, None)
            return None
        self._message_cache.move_to_end(message_id)
        return message

    def _cache_message(self, message_id: int, message: Message):
        self._message_cache[message_id] = (
            time.monotonic() + MESSAGE_CACHE_TTL_SECONDS,
            message,
        )
        self._message_cache.move_to_end(message_id)
        while len(self._message_cache) > MESSAGE_CACHE_SIZE:
            self._message_cache.popitem(last=False)

    def invalidate_messages(self, message_ids: list[int]):
        for message_id in message_ids:
            self._message_cache.pop(message_id, None)

    def _require_client(self) -> Client:
        if self.client is None:
            raise RuntimeError("Telegram client has not been started")
        return self.client

    async def start(self):
        if self.client is None:
            self.client = _build_client()

        if not self.client.is_connected:
            backend = getattr(pyrogram_aes._crypto_backend, "__name__", "unknown")
            logger.info(
                "Connecting Kurigram %s (layer %s, crypto=%s, in-memory)...",
                pyrogram.__version__,
                raw.all.layer,
                backend,
            )
            await self.client.start()

            try:
                await self.client.get_chat(self.chat_id)
                logger.info("Storage chat '%s' successfully cached.", self.chat_id)
            except Exception as e:
                logger.warning("%s. Fetching dialogs to populate peer database...", e)
                try:
                    async for _ in self.client.get_dialogs(limit=50):
                        pass
                    logger.info("Peer database populated successfully.")
                except Exception as ex:
                    logger.error("Failed to fetch dialogs: %s", ex)

    async def stop(self):
        self._message_cache.clear()
        if self.client is not None and self.client.is_connected:
            await self.client.stop()

    # -------------------------
    # Upload file to Telegram
    # -------------------------
    async def upload_file(
        self,
        file_path: str,
        file_name: str,
        user_id: str,
        task_id: Optional[str] = None,
    ) -> dict:
        task_id = transfer_manager.start_task(file_name, user_id, task_id)

        async def coro():
            client = self._require_client()
            msg: Message | None = await client.send_document(
                chat_id=self.chat_id,
                document=file_path,
                caption=file_name[:CAPTION_LIMIT],
                file_name=file_name,
                # Otherwise Telegram may turn GIFs and videos into media
                # messages, which are re-encoded and no longer documents.
                force_document=True,
                disable_notification=True,
                progress=progress,
                progress_args=(task_id,),
            )
            if msg is None:  # How Pyrogram reports StopTransmission
                raise TransferCancelled()
            return {"task_id": task_id, "chat_id": msg.chat.id, "message_id": msg.id}

        return await transfer_manager.run_task(task_id, coro(), defer_completion=True)

    # -------------------------
    # Find a stored file
    # -------------------------
    async def get_media_message(
        self, message_id: int, *, use_cache: bool = True
    ) -> Optional[Message]:
        """The message holding a file, or None if it's gone from Telegram."""
        if use_cache:
            cached = self._get_cached_message(message_id)
            if cached is not None:
                return cached
        message = await self._require_client().get_messages(
            self.chat_id, message_id, replies=0
        )
        if not message or message.empty or not message.media:
            self._message_cache.pop(message_id, None)
            return None
        self._cache_message(message_id, message)
        return message

    # -------------------------
    # Stream file (Zero Latency & Range Support)
    # -------------------------
    async def stream_file(
        self, message: Message, start_byte: int, end_byte: int
    ) -> AsyncGenerator[bytes, None]:
        """
        Yields bytes start_byte..end_byte (inclusive) directly from Telegram.
        """
        remaining = end_byte - start_byte + 1
        if remaining <= 0:
            return
        first_chunk = start_byte // CHUNK_SIZE
        chunk_count = end_byte // CHUNK_SIZE - first_chunk + 1
        skip = start_byte % CHUNK_SIZE

        # aclosing: an open stream holds one of the few transmission slots, so
        # it has to be released the moment the client goes away.
        async with aclosing(
            self._require_client().stream_media(message, limit=chunk_count, offset=first_chunk)
        ) as stream:
            async for chunk in stream:
                chunk = chunk[skip : skip + remaining]
                skip = 0
                remaining -= len(chunk)
                yield chunk
                if remaining <= 0:
                    break

    async def read_file(self, message: Message, size: int) -> bytes:
        """Load a (small) file into memory."""
        data = bytearray()
        async with aclosing(self.stream_file(message, 0, size - 1)) as stream:
            async for chunk in stream:
                data += chunk
        return bytes(data)

    # -------------------------
    # Edit message caption
    # -------------------------
    async def edit_message_caption(self, message_id: int, new_caption: str):
        await self._require_client().edit_message_caption(
            chat_id=self.chat_id,
            message_id=message_id,
            caption=new_caption[:CAPTION_LIMIT],
        )
        self.invalidate_messages([message_id])

    # -------------------------
    # Delete file(s) from Telegram
    # -------------------------
    async def delete_messages(self, message_ids: list[int]):
        self.invalidate_messages(message_ids)
        for i in range(0, len(message_ids), DELETE_BATCH):
            await self._require_client().delete_messages(
                self.chat_id, message_ids[i : i + DELETE_BATCH]
            )


telegram_service = TelegramService()
