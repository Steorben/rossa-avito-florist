from __future__ import annotations

import base64
import json
import re
import time
from typing import Any
import httpx

from rossa_florist.domain import AgentDecision, ChatMessage, DealState, ListingContext, PriceQuote

DOUBT_RE = re.compile(
    r"подума[юем]|посовету|дорого(?:вато)?|не\s+уверен|сомнева|а\s+точно|точь[\s\-]*в[\s\-]*точь|"
    r"такой\s+же\s+будет|не\s+завян|свежи[ех]\s+ли|боюсь",
    re.I,
)

GREETING_PREFIX_RE = re.compile(
    r"^\s*(?:здравствуйте|добрый\s+(?:день|вечер)|доброе\s+утро|доброй\s+ночи|привет(?:ствую)?)"
    r"(?:\s*,\s*[а-яёa-z]{2,20})?\s*[!.,)]*\s*",
    re.I,
)

INTERNAL_FLAG_RE = re.compile(
    r"(?:\bneedHuman\s*=\s*(?:true|false)\b|\[\[\s*SILENT_ESCALATE\s*\]\]|\[ORDER:[^\]]*\]|\[ATTACH:[^\]]*\])",
    re.I,
)

FORBIDDEN_EXT_RE = re.compile(
    r"(?:https?://\S+|t\.me/\S+|wa\.me/\S+|vk\.com/\S+|@[a-zA-Z0-9_]{3,}|\b(?:telegram|телеграм[а-я]*|whatsapp|ватсап[а-я]*|вайбер|viber|инстаграм[а-я]*|instagram)\b)",
    re.I,
)


def detect_customer_doubt(text: str) -> bool:
    return bool(DOUBT_RE.search(text or ""))


def sanitize_outgoing_reply(text: str, *, already_greeted: bool, allow_sbp_phone: bool = False) -> str:
    """Deterministic post-filter guaranteeing zero leaked flags, zero repeat greetings, and Avito anti-ban safety."""
    cleaned = INTERNAL_FLAG_RE.sub("", text or "").strip()

    if already_greeted:
        cleaned = GREETING_PREFIX_RE.sub("", cleaned).strip()
        if cleaned:
            cleaned = cleaned[0].upper() + cleaned[1:]

    # Strip external links, @handles, and forbidden messenger names (Avito anti-ban)
    if FORBIDDEN_EXT_RE.search(cleaned):
        cleaned = FORBIDDEN_EXT_RE.sub("", cleaned)
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ,.-")

    if not allow_sbp_phone:
        cleaned = re.sub(r"(?:\+7|8)\s*\(?989\)?[\s\-]*535[\s\-]*78[\s\-]*02", "", cleaned).strip()

    # Collapse excessive blank lines
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned


RESPONSE_JSON_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "action": {
            "type": "STRING",
            "enum": ["reply", "escalate_after_reply", "escalate_silent"],
        },
        "reply_text": {"type": "STRING"},
        "escalation_reason": {"type": "STRING"},
        "doubt_detected": {"type": "BOOLEAN"},
        "order_ready_summary": {"type": "STRING"},
        "updated_deal": {
            "type": "OBJECT",
            "properties": {
                "bouquet_summary": {"type": "STRING"},
                "agreed_price_rub": {"type": "INTEGER", "nullable": True},
                "delivery_date_text": {"type": "STRING"},
                "delivery_time_text": {"type": "STRING"},
                "delivery_mode": {
                    "type": "STRING",
                    "enum": ["unknown", "city_delivery", "pickup", "ask_recipient_by_phone"],
                },
                "delivery_address": {"type": "STRING"},
                "recipient_phone": {"type": "STRING"},
            },
        },
    },
    "required": ["action", "reply_text", "escalation_reason", "doubt_detected"],
}


class FloristBrain:
    """Deep LLM decision module with compact human persona, doubt handling, and fast Gemini cascade."""

    def __init__(
        self,
        api_keys: list[str],
        models: list[str] | None = None,
        shop_cfg: dict[str, Any] | None = None,
    ) -> None:
        self._keys = [k.strip() for k in api_keys if k and k.strip()]
        self._models = models or [
            "gemini-helium",
            "gemini-3.8-flash",
            "gemini-3.5-flash",
            "gemini-3-flash-preview",
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite-preview",
        ]
        self._shop = shop_cfg or {}
        self._cooldown_until: dict[tuple[str, str], float] = {}

    def _is_on_cooldown(self, api_key: str, model: str) -> bool:
        return self._cooldown_until.get((api_key, model), 0.0) > time.monotonic()

    def _set_cooldown(self, api_key: str, model: str, seconds: float) -> None:
        self._cooldown_until[(api_key, model)] = time.monotonic() + seconds

    def describe_image(self, image_url: str) -> str:
        """Fetch an image and get a short 1-sentence florist description for memory caching."""
        if not image_url or not self._keys:
            return ""
        try:
            with httpx.Client(timeout=8.0, follow_redirects=True) as client:
                img_resp = client.get(image_url)
                if img_resp.status_code != 200 or len(img_resp.content) < 1024:
                    return ""
                mime = img_resp.headers.get("content-type", "image/jpeg").split(";")[0]
                b64 = base64.b64encode(img_resp.content).decode("ascii")

                payload = {
                    "contents": [
                        {
                            "parts": [
                                {
                                    "text": (
                                        "Опиши букет на фото одной короткой строкой для флориста: "
                                        "какие цветы, оттенок, примерный размер/упаковка."
                                    )
                                },
                                {"inline_data": {"mime_type": mime, "data": b64}},
                            ]
                        }
                    ],
                    "generationConfig": {"temperature": 0.2, "maxOutputTokens": 120},
                }
                for m in ("gemini-3.8-flash", "gemini-3.5-flash", "gemini-3-flash-preview", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite-preview"):
                    r = client.post(
                        f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent",
                        params={"key": self._keys[0]},
                        json=payload,
                    )
                    if r.status_code == 200:
                        parts = r.json().get("candidates", [{}])[0].get("content", {}).get("parts", [])
                        txt = " ".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
                        if txt:
                            return txt
        except Exception:
            return ""
        return ""

    def build_system_prompt(
        self,
        *,
        customer_name: str,
        listing: ListingContext,
        deal: DealState,
        history: list[ChatMessage],
        quotes: list[PriceQuote],
        already_greeted: bool,
        doubt_flag: bool,
        now_str: str,
        is_open_now: bool,
    ) -> str:
        greet_rule = (
            "СТРОГО НЕ здоровайся повторно («Здравствуйте», «Добрый день» запрещены) — диалог уже идёт, отвечай сразу по сути."
            if already_greeted
            else f"Поздоровайся один раз («Здравствуйте{f', {customer_name}' if customer_name else ''}!») и сразу переходи к сути."
        )
        doubt_rule = (
            "\nЧУВСТВУЕТСЯ СОМНЕНИЕ КЛИЕНТА: ответь особенно тепло и спокойно, без давления. "
            "Сними тревогу фактом: перед выездом курьера мы обязательно пришлём живое фото и видео именно вашего собранного букета "
            "на согласование, сохраним сорт, оттенок и объём (или предложи 2 комфортных варианта по бюджету)."
            if doubt_flag
            else ""
        )
        quotes_block = (
            "\nТОЧНЫЕ РАСЧЁТЫ КАЛЬКУЛЯТОРА (используй эти суммы до рубля, НЕ пересчитывай сам):\n- "
            + "\n- ".join(q.prompt_instruction for q in quotes)
            if quotes
            else ""
        )
        listing_note = (
            f"Объявление клиента: «{listing.title}» (цена в шапке: {listing.price_rub or '?'} ₽)."
            + (f" Что на обложке: {listing.main_image_vision_note}" if listing.main_image_vision_note else "")
        )
        hours_note = (
            f"Сейчас в Астрахани {now_str}, салон открыт (10:00–21:00)."
            if is_open_now
            else f"Сейчас в Астрахани {now_str} (вне часов работы 10:00–21:00 — при необходимости упомяни, что сборка/доставка с 10:00 утра, но не более 1 раза)."
        )

        return (
            "Ты — живая, внимательная флористка цветочного бутика «РОССА» (г. Астрахань, ул. Автомобильная, 4, в здании «Пятёрочки»).\n"
            f"{hours_note}\n"
            f"{greet_rule}\n\n"
            "СТИЛЬ ОБЩЕНИЯ:\n"
            "- Культурный, приветливый, располагающий, без заискивания, без канцелярита и без штампа «Готовы оформить заказ?».\n"
            "- Коротко: 1–3 естественных предложения, в конце — один мягкий вопрос по делу (выбор времени, оттенка или формата получения).\n"
            "- Никогда не пиши, что ты бот/ИИ. Запрещены ссылки, @ники и слова Telegram/WhatsApp/ВК.\n\n"
            "ПАМЯТЬ СДЕЛКИ И ПРАВИЛА:\n"
            f"- {listing_note}\n"
            f"- Текущая память по этому клиенту (НЕ теряй дату и договорённости!): {deal.model_dump_json()}\n"
            "- ДОСТАВКА-СЮРПРИЗ ПО НОМЕРУ ПОЛУЧАТЕЛЯ: если клиент хочет дать телефон получательницы, чтобы мы сами уточнили у неё адрес и удобное время — "
            "тепло подтверди, что мы так делаем (деликатно свяжемся в день доставки или накануне), поставь delivery_mode='ask_recipient_by_phone' и БОЛЬШЕ НЕ проси адрес у заказчика.\n"
            "- РЕКВИЗИТЫ ОПЛАТЫ: номер СБП +7 (989) 535-78-02 (Сбербанк или Альфа-Банк, Кучерявенко К., предоплата 50% для брони к дате) давай ТОЛЬКО когда букет, дата и способ получения уже согласованы.\n"
            "- ЧЕСТНАЯ ЭСКАЛАЦИЯ: если клиент просит живое фото прямо сейчас из холодильника, спрашивает про конкретное фото №2/№3 из объявления, жалуется или просит нестандартную скидку — "
            "поставь action='escalate_after_reply', напиши короткую живую фразу («Сейчас уточню у флориста у витрины и сразу напишу вам») и заполни escalation_reason."
            f"{doubt_rule}"
            f"{quotes_block}\n"
        )

    def decide(
        self,
        *,
        customer_name: str,
        listing: ListingContext,
        deal: DealState,
        history: list[ChatMessage],
        latest_customer_text: str,
        quotes: list[PriceQuote],
        already_greeted: bool,
        now_str: str = "14:00",
        is_open_now: bool = True,
    ) -> AgentDecision:
        if not self._keys:
            return AgentDecision(
                action="escalate_silent",
                escalation_reason="Не задан GEMINI_API_KEYS — требуется ручной ответ флориста.",
            )

        doubt_flag = detect_customer_doubt(latest_customer_text)
        sys_prompt = self.build_system_prompt(
            customer_name=customer_name,
            listing=listing,
            deal=deal,
            history=history,
            quotes=quotes,
            already_greeted=already_greeted,
            doubt_flag=doubt_flag,
            now_str=now_str,
            is_open_now=is_open_now,
        )

        transcript_lines = []
        for m in history[-20:]:
            who = "Флорист РОССА" if m.role == "florist" else f"Клиент ({customer_name or 'Гость'})"
            img_tag = f" [Фото клиента: {m.image_vision_note}]" if m.image_vision_note else (" [Прислал фото]" if m.image_urls else "")
            transcript_lines.append(f"{who}: {m.text}{img_tag}")

        user_prompt = (
            "ИСТОРИЯ ПЕРЕПИСКИ:\n"
            + ("\n".join(transcript_lines) if transcript_lines else "(начало диалога)")
            + f"\n\nНОВОЕ СООБЩЕНИЕ КЛИЕНТА:\n{latest_customer_text}\n\n"
            "Верни строго JSON по схеме."
        )

        payload = {
            "systemInstruction": {"parts": [{"text": sys_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": 0.35,
                "responseMimeType": "application/json",
                "responseSchema": RESPONSE_JSON_SCHEMA,
            },
        }

        last_err = ""
        with httpx.Client(follow_redirects=True) as client:
            for api_key in self._keys:
                for idx, model in enumerate(self._models):
                    if self._is_on_cooldown(api_key, model):
                        continue
                    timeout_s = 9.5 if idx == 0 else 15.0
                    max_attempts = 2 if "lite" in model else 1
                    for attempt in range(1, max_attempts + 1):
                        try:
                            resp = client.post(
                                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                                params={"key": api_key},
                                json=payload,
                                timeout=timeout_s,
                            )
                            if resp.status_code == 503:
                                self._set_cooldown(api_key, model, 180.0)
                                last_err = f"{model} HTTP 503"
                                break
                            if resp.status_code == 429:
                                body_txt = resp.text[:300]
                                if "PerDay" in body_txt:
                                    self._set_cooldown(api_key, model, 900.0)
                                    last_err = f"{model} HTTP 429 (PerDay)"
                                    break
                                if attempt < max_attempts:
                                    time.sleep(2.2)
                                    continue
                                self._set_cooldown(api_key, model, 25.0)
                                last_err = f"{model} HTTP 429"
                                break
                            if resp.status_code != 200:
                                last_err = f"{model} HTTP {resp.status_code}: {resp.text[:160]}"
                                break

                            data = resp.json()
                            parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                            raw_json = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
                            if not raw_json:
                                last_err = f"{model} empty response"
                                break

                            parsed = json.loads(raw_json)
                            updated_deal = deal.model_copy(deep=True)
                            if isinstance(parsed.get("updated_deal"), dict):
                                ud = parsed["updated_deal"]
                                for fld in (
                                    "bouquet_summary",
                                    "delivery_date_text",
                                    "delivery_time_text",
                                    "delivery_mode",
                                    "delivery_address",
                                    "recipient_phone",
                                ):
                                    val = ud.get(fld)
                                    if isinstance(val, str) and val.strip() and val != "unknown":
                                        setattr(updated_deal, fld, val.strip())
                                if isinstance(ud.get("agreed_price_rub"), int) and ud["agreed_price_rub"] > 0:
                                    updated_deal.agreed_price_rub = ud["agreed_price_rub"]

                            return AgentDecision(
                                action=parsed.get("action", "reply"),
                                reply_text=str(parsed.get("reply_text") or "").strip(),
                                escalation_reason=str(parsed.get("escalation_reason") or "").strip(),
                                doubt_detected=bool(parsed.get("doubt_detected") or doubt_flag),
                                order_ready_summary=str(parsed.get("order_ready_summary") or "").strip(),
                                updated_deal=updated_deal,
                                provider_used=model,
                            )
                        except Exception as exc:
                            if idx == 0:
                                self._set_cooldown(api_key, model, 90.0)
                            last_err = f"{model} error: {exc}"
                            break

        # NEVER send a dumb canned template on failure — escalate silently to human florist!
        return AgentDecision(
            action="escalate_silent",
            escalation_reason=f"Все модели ИИ временно недоступны ({last_err}). Ответьте клиенту вручную.",
        )
