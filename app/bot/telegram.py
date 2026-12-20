"""Минимальный асинхронный клиент Telegram Bot API (только то, что нужно боту)."""

from typing import Any

import httpx


class TelegramError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class TelegramClient:
    def __init__(self, token: str, *, api_url: str = "https://api.telegram.org", timeout: float = 40.0) -> None:
        self._http = httpx.AsyncClient(base_url=f"{api_url.rstrip('/')}/bot{token}/", timeout=timeout)

    async def _call(self, method: str, **params: Any) -> Any:
        payload = {k: v for k, v in params.items() if v is not None}
        try:
            response = await self._http.post(method, json=payload)
        except httpx.HTTPError as exc:
            # Текст исключения httpx может содержать URL с токеном — не пробрасываем его.
            raise TelegramError(f"Telegram недоступен ({type(exc).__name__})") from None
        try:
            body = response.json()
        except ValueError:
            raise TelegramError(f"Telegram вернул HTTP {response.status_code}", status=response.status_code) from None
        if not body.get("ok"):
            raise TelegramError(body.get("description") or "ошибка Telegram", status=body.get("error_code"))
        return body.get("result")

    async def get_updates(self, offset: int | None, timeout: int = 25) -> list[dict]:
        return await self._call(
            "getUpdates", offset=offset, timeout=timeout, allowed_updates=["message", "callback_query"]
        )

    async def send_message(self, chat_id: int | str, text: str, reply_markup: dict | None = None) -> dict:
        return await self._call("sendMessage", chat_id=chat_id, text=text, reply_markup=reply_markup)

    async def answer_callback(self, callback_id: str, text: str | None = None) -> None:
        await self._call("answerCallbackQuery", callback_query_id=callback_id, text=text)

    async def set_commands(self, commands: list[tuple[str, str]]) -> None:
        await self._call("setMyCommands", commands=[{"command": c, "description": d} for c, d in commands])

    async def aclose(self) -> None:
        await self._http.aclose()
