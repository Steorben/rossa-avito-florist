from __future__ import annotations

import html
import httpx


class TelegramCrmNotifier:
    """Adapter for sending order cards and instant manual-attention alerts to @RossaCRM_BOT."""

    def __init__(self, bot_token: str, chat_ids: list[str | int]) -> None:
        self._token = (bot_token or "").strip()
        self._chat_ids = [str(c).strip() for c in chat_ids if str(c).strip()]

    def _broadcast_html(self, html_text: str) -> None:
        if not self._token or not self._chat_ids:
            return
        url = f"https://api.telegram.org/bot{self._token}/sendMessage"
        with httpx.Client(timeout=10.0) as http:
            for cid in self._chat_ids:
                try:
                    http.post(
                        url,
                        json={
                            "chat_id": cid,
                            "text": html_text,
                            "parse_mode": "HTML",
                            "disable_web_page_preview": True,
                        },
                    )
                except Exception:
                    continue

    def send_escalation(
        self,
        *,
        chat_id: str,
        customer_name: str,
        listing_title: str,
        listing_url: str,
        customer_text: str,
        reason: str,
        draft_reply: str = "",
    ) -> None:
        link_line = (
            f'🔗 <a href="{html.escape(listing_url)}">{html.escape(listing_title or "Объявление")}</a>\n'
            if listing_url
            else f"📌 Объявление: {html.escape(listing_title or '—')}\n"
        )
        draft_block = (
            f"\n📝 <b>Черновик ответа (можно скопировать):</b>\n<code>{html.escape(draft_reply)}</code>"
            if draft_reply
            else ""
        )
        msg = (
            "⚠️ <b>Авито — нужен ответ флориста вручную</b>\n"
            f"👤 Клиент: <b>{html.escape(customer_name or 'Гость')}</b> (<code>{html.escape(chat_id)}</code>)\n"
            f"{link_line}"
            f"❗ Причина: {html.escape(reason)}\n"
            f"💬 Сообщение клиента:\n<i>{html.escape(customer_text[:600])}</i>"
            f"{draft_block}"
        )
        self._broadcast_html(msg)

    def send_order_card(
        self,
        *,
        chat_id: str,
        customer_name: str,
        listing_title: str,
        order_summary: str,
    ) -> None:
        msg = (
            "🌸 <b>Новый согласованный заказ на Авито!</b>\n"
            f"👤 Клиент: <b>{html.escape(customer_name or 'Гость')}</b> (<code>{html.escape(chat_id)}</code>)\n"
            f"📌 Объявление: {html.escape(listing_title or '—')}\n"
            f"📋 Детали:\n{html.escape(order_summary)}"
        )
        self._broadcast_html(msg)
