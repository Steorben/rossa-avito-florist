from __future__ import annotations

from pathlib import Path
import re
import time
from typing import Any
import httpx

from rossa_florist.domain import ListingContext


class AvitoApiError(RuntimeError):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(f"Avito API HTTP {status_code}: {message}")
        self.status_code = status_code
        self.detail = message


def parse_listing_context(chat_obj: dict[str, Any]) -> ListingContext:
    ctx = (chat_obj or {}).get("context") or {}
    val = ctx.get("value") or {}
    price_str = str(val.get("price_string") or "")
    digits = re.sub(r"\D", "", price_str)
    price_rub = int(digits) if digits else None

    images = val.get("images") or {}
    main_dict = images.get("main") or {}
    main_url = ""
    if isinstance(main_dict, dict) and main_dict:
        main_url = str(list(main_dict.values())[0])

    return ListingContext(
        item_id=val.get("id"),
        title=str(val.get("title") or "").strip(),
        price_rub=price_rub,
        url=str(val.get("url") or "").strip(),
        main_image_url=main_url,
    )


class AvitoAdapter:
    """Adapter at the Avito Messenger API seam (OAuth token refresh, chat reads, text/photo sends)."""

    def __init__(self, client_id: str, client_secret: str, user_id: int) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self.user_id = int(user_id)
        self._token: str = ""
        self._token_exp: float = 0.0

    def _get_token(self, http: httpx.Client) -> str:
        if self._token and time.monotonic() < self._token_exp:
            return self._token
        r = http.post(
            "https://api.avito.ru/token/",
            data={
                "grant_type": "client_credentials",
                "client_id": self._client_id,
                "client_secret": self._client_secret,
            },
            timeout=12.0,
        )
        if r.status_code != 200:
            raise AvitoApiError(r.status_code, r.text[:240])
        data = r.json()
        self._token = str(data["access_token"])
        self._token_exp = time.monotonic() + int(data.get("expires_in", 3600)) - 120
        return self._token

    def list_unread_chats(self, limit: int = 30) -> list[dict[str, Any]]:
        with httpx.Client(timeout=15.0) as http:
            tok = self._get_token(http)
            r = http.get(
                f"https://api.avito.ru/messenger/v2/accounts/{self.user_id}/chats",
                params={"unread_only": "true", "limit": limit},
                headers={"Authorization": f"Bearer {tok}"},
            )
            if r.status_code != 200:
                raise AvitoApiError(r.status_code, r.text[:240])
            return list(r.json().get("chats") or [])

    def get_chat_messages(self, chat_id: str, limit: int = 35) -> list[dict[str, Any]]:
        with httpx.Client(timeout=15.0) as http:
            tok = self._get_token(http)
            r = http.get(
                f"https://api.avito.ru/messenger/v3/accounts/{self.user_id}/chats/{chat_id}/messages/",
                params={"limit": limit},
                headers={"Authorization": f"Bearer {tok}"},
            )
            if r.status_code != 200:
                raise AvitoApiError(r.status_code, r.text[:240])
            return list(reversed(r.json().get("messages") or []))

    def mark_read(self, chat_id: str) -> bool:
        with httpx.Client(timeout=10.0) as http:
            tok = self._get_token(http)
            r = http.post(
                f"https://api.avito.ru/messenger/v1/accounts/{self.user_id}/chats/{chat_id}/read",
                headers={"Authorization": f"Bearer {tok}"},
            )
            return r.status_code in (200, 201, 204)

    def send_text(self, chat_id: str, text: str) -> str:
        with httpx.Client(timeout=15.0) as http:
            tok = self._get_token(http)
            r = http.post(
                f"https://api.avito.ru/messenger/v1/accounts/{self.user_id}/chats/{chat_id}/messages",
                headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                json={"type": "text", "message": {"text": text}},
            )
            if r.status_code not in (200, 201):
                raise AvitoApiError(r.status_code, r.text[:300])
            return str(r.json().get("id") or f"sent_{int(time.time())}")

    def send_image(self, chat_id: str, image_path: str | Path) -> str:
        path = Path(image_path)
        mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
        with httpx.Client(timeout=25.0) as http:
            tok = self._get_token(http)
            up = http.post(
                f"https://api.avito.ru/messenger/v1/accounts/{self.user_id}/images",
                headers={"Authorization": f"Bearer {tok}"},
                files={"uploadfile[]": (f"bouquet{path.suffix.lower() or '.jpg'}", path.read_bytes(), mime)},
            )
            if up.status_code not in (200, 201):
                raise AvitoApiError(up.status_code, f"Image upload failed: {up.text[:240]}")
            up_data = up.json()
            if not isinstance(up_data, dict) or not up_data or "error" in up_data:
                raise AvitoApiError(502, f"Invalid image upload payload from Avito: {str(up_data)[:200]}")
            image_id = str(next(iter(up_data.keys())))
            if not image_id or image_id.lower() in ("error", "message", "status"):
                raise AvitoApiError(502, f"Suspicious image_id from Avito: {image_id}")

            sent = http.post(
                f"https://api.avito.ru/messenger/v1/accounts/{self.user_id}/chats/{chat_id}/messages/image",
                headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                json={"image_id": image_id},
            )
            if sent.status_code not in (200, 201):
                raise AvitoApiError(sent.status_code, f"Image send failed: {sent.text[:240]}")
            return str(sent.json().get("id") or f"img_{image_id}")
