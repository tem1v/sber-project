"""Асинхронный клиент backend CivicFlow (`/api/v1`) для бота."""

from typing import Any

import httpx


class BackendError(RuntimeError):
    def __init__(self, message: str, *, code: str | None = None, status: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


class BackendClient:
    def __init__(self, base_url: str, *, http: httpx.AsyncClient | None = None, timeout: float = 300.0) -> None:
        # Анализ через LLM может идти десятки секунд — таймаут с запасом.
        self._http = http or httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=timeout)

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            response = await self._http.request(method, f"/api/v1{path}", **kwargs)
        except httpx.HTTPError as exc:
            raise BackendError(f"backend недоступен ({type(exc).__name__})") from exc
        if response.status_code >= 400:
            try:
                body = response.json()
            except ValueError:
                body = {}
            raise BackendError(
                body.get("message") or f"HTTP {response.status_code}",
                code=body.get("code"),
                status=response.status_code,
            )
        return response.json()

    async def create_request(self, text: str, chat_id: int | str) -> dict:
        return await self._request(
            "POST", "/requests",
            json={"raw_text": text, "source_channel": "telegram", "citizen_chat_id": str(chat_id)},
        )

    async def analyze(self, request_id: int) -> dict:
        return await self._request("POST", f"/requests/{request_id}/analyze")

    async def my_requests(self, chat_id: int | str, limit: int = 10) -> list[dict]:
        body = await self._request("GET", "/requests", params={"citizen_chat_id": str(chat_id), "limit": limit})
        return body["items"]

    async def citizen_reply(self, request_id: int, chat_id: int | str, text: str) -> dict:
        return await self._request(
            "POST", f"/requests/{request_id}/citizen-reply",
            json={"citizen_chat_id": str(chat_id), "text": text},
        )

    async def citizen_message(self, request_id: int, chat_id: int | str, text: str) -> dict:
        return await self._request(
            "POST", f"/requests/{request_id}/messages/citizen",
            json={"citizen_chat_id": str(chat_id), "text": text},
        )

    async def pending_notifications(self, limit: int = 20) -> list[dict]:
        return await self._request("GET", "/notifications/pending", params={"channel": "telegram", "limit": limit})

    async def mark_sent(self, notification_id: int) -> None:
        await self._request("POST", f"/notifications/{notification_id}/sent")

    async def mark_failed(self, notification_id: int, error: str) -> None:
        await self._request("POST", f"/notifications/{notification_id}/failed", json={"error": error[:1000]})

    async def aclose(self) -> None:
        await self._http.aclose()
