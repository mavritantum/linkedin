"""Minimal async Telegram Bot API client (long polling)."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import httpx

log = logging.getLogger(__name__)

Buttons = list[list[tuple[str, str]]]  # rows of (text, callback_data)


class TelegramError(RuntimeError):
    pass


def keyboard(rows: Buttons | None) -> str | None:
    if not rows:
        return None
    return json.dumps(
        {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]},
        ensure_ascii=False,
    )


class Telegram:
    def __init__(self, token: str) -> None:
        self._api = f"https://api.telegram.org/bot{token}"
        self._file_api = f"https://api.telegram.org/file/bot{token}"
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(70.0, connect=10.0))

    async def close(self) -> None:
        await self._http.aclose()

    async def call(self, method: str, files: dict[str, Any] | None = None, **params: Any) -> Any:
        data = {k: v for k, v in params.items() if v is not None}
        if files:
            resp = await self._http.post(f"{self._api}/{method}", data=data, files=files)
        else:
            resp = await self._http.post(f"{self._api}/{method}", data=data)
        body = resp.json()
        if not body.get("ok"):
            raise TelegramError(f"{method}: {body.get('description', resp.status_code)}")
        return body["result"]

    async def get_updates(self, offset: int | None, timeout: int = 50) -> list[dict]:
        return await self.call(
            "getUpdates",
            offset=offset,
            timeout=timeout,
            allowed_updates=json.dumps(["message", "callback_query"]),
        )

    async def send(
        self, chat_id: int, text: str, buttons: Buttons | None = None, html: bool = True
    ) -> dict:
        try:
            return await self.call(
                "sendMessage",
                chat_id=chat_id,
                text=text,
                parse_mode="HTML" if html else None,
                reply_markup=keyboard(buttons),
                disable_web_page_preview="true",
            )
        except TelegramError as exc:
            if html and "parse" in str(exc).lower():
                log.warning("HTML rejected, resending as plain text: %s", exc)
                return await self.send(chat_id, _strip_tags(text), buttons, html=False)
            raise

    async def edit(self, chat_id: int, message_id: int, text: str, buttons: Buttons | None = None) -> None:
        try:
            await self.call(
                "editMessageText",
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                parse_mode="HTML",
                reply_markup=keyboard(buttons),
                disable_web_page_preview="true",
            )
        except TelegramError as exc:
            if "not modified" not in str(exc):
                log.debug("edit failed: %s", exc)

    async def delete(self, chat_id: int, message_id: int) -> None:
        try:
            await self.call("deleteMessage", chat_id=chat_id, message_id=message_id)
        except TelegramError:
            pass

    async def answer_callback(self, callback_id: str, text: str | None = None) -> None:
        try:
            await self.call("answerCallbackQuery", callback_query_id=callback_id, text=text)
        except TelegramError:
            pass

    async def typing(self, chat_id: int) -> None:
        try:
            await self.call("sendChatAction", chat_id=chat_id, action="typing")
        except (TelegramError, httpx.HTTPError):
            pass

    async def download(self, file_id: str, dest: Path) -> Path:
        info = await self.call("getFile", file_id=file_id)
        dest.parent.mkdir(parents=True, exist_ok=True)
        async with self._http.stream("GET", f"{self._file_api}/{info['file_path']}") as resp:
            resp.raise_for_status()
            with dest.open("wb") as fh:
                async for chunk in resp.aiter_bytes():
                    fh.write(chunk)
        return dest

    async def send_document(self, chat_id: int, path: Path, caption: str | None = None) -> None:
        with path.open("rb") as fh:
            await self.call(
                "sendDocument",
                files={"document": (path.name, fh)},
                chat_id=chat_id,
                caption=caption[:1000] if caption else None,
            )

    async def set_commands(self, commands: list[tuple[str, str]]) -> None:
        await self.call(
            "setMyCommands",
            commands=json.dumps([{"command": c, "description": d} for c, d in commands], ensure_ascii=False),
        )


def _strip_tags(text: str) -> str:
    import html
    import re

    return html.unescape(re.sub(r"<[^>]+>", "", text))
