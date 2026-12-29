from __future__ import annotations

import base64
import json
import re
import time
from typing import Any
import httpx

from rossa_florist.domain import (
    AgentDecision,
    BouquetCatalogItem,
    ChatMessage,
    DealState,
    ListingContext,
    PriceQuote,
)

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
    r"(?:https?://\S+|t\.me/\S+|wa\.me/\S+|vk\.com/\S+|@[a-zA-Z0-9_]{3,}|"
    r"\b[a-z0-9\-]{2,}\.(?:ru|com|рф|net|org|me|su|shop)\b|"
    r"\b(?:telegram|телеграм[а-я]*|tele[\s\-]+gram|тг|whatsapp|ватс\s*апп?[а-я]*|whats[\s\-]+app|вайбер|viber|инстаграм[а-я]*|instagram|вк|vk)\b)",
    re.I,
)

ANY_PHONE_RE = re.compile(r"(?:\+?7|8)[\s\-()]*\d{3}[\s\-()]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}")

SAD_CONTEXT_RE = re.compile(r"умер\w*|похорон\w*|скончал\w*|смерт\w*|болеет|реанимаци\w*|госпитал\w*|трагеди\w*", re.I)

ROBOTIC_FLUFF_RE = re.compile(
    r"(?:это\s+отличн[а-я]+\s+(?:вариант|выбор|решение)(?:\s+для\s+сюрприза)?[!.,\s]*|"
    r"прекрасн[а-я]+\s+выбор[!.,\s]*|великолепн[а-я]+\s+выбор[!.,\s]*)",
    re.I,
)

INCLUDED_IN_PRICE_RE = re.compile(
    r"(?:([.,;!?]\s*|\A)\s*)?(?:в\s+(?:эту\s+)?(?:стоимость|цену|сумму)\s+(?:уже\s+)?(?:включен[аыо]?|вход[ия]т)\s+([^.!?\n]+)|"
    r"включен[аыо]?\s+ли\s+([^.!?\n]+)\??\s*(?:да!?)?|"
    r"([^,.!?\n]*?(?:упаковк|доставк)[^,.!?\n]*?)\s+(?:уже\s+)?(?:включен[аыо]?|вход[ия]т)\s+в\s+(?:эту\s+)?(?:стоимость|цену|сумму))",
    re.I,
)


def detect_customer_doubt(text: str) -> bool:
    return bool(DOUBT_RE.search(text or ""))


def is_sad_context(text: str) -> bool:
    return bool(SAD_CONTEXT_RE.search(text or ""))


def _rewrite_included_to_gift(match: re.Match[str]) -> str:
    sep = match.group(1) or ""
    items = (match.group(2) or match.group(3) or match.group(4) or "упаковка и доставка по городу").strip(" ,.!?")
    is_plural = bool(re.search(r"\bи\b|,", items))
    verb = "будут" if is_plural else "будет"
    if sep.startswith((".", "!", "?")) or not sep:
        prefix = f"{sep.rstrip()} " if sep.startswith((".", "!", "?")) else ""
        return f"{prefix}{items[0].upper() + items[1:] if items else ''} {verb} вам в подарок"
    return f", а {items} {verb} вам в подарок"


DIMINUTIVE_MAP: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bцветочков\b", re.I), "цветов"),
    (re.compile(r"\bцветочки\b", re.I), "цветы"),
    (re.compile(r"\bцветочек\b", re.I), "цветок"),
    (re.compile(r"\bбукетика\b", re.I), "букета"),
    (re.compile(r"\bбукетике\b", re.I), "букете"),
    (re.compile(r"\bбукетики\b", re.I), "букеты"),
    (re.compile(r"\bбукетик\b", re.I), "букет"),
    (re.compile(r"\bрозочек\b", re.I), "роз"),
    (re.compile(r"\bрозочки\b", re.I), "розы"),
    (re.compile(r"\bрозочка\b", re.I), "роза"),
    (re.compile(r"\bпиончиков\b", re.I), "пионов"),
    (re.compile(r"\bпиончики\b", re.I), "пионы"),
    (re.compile(r"\bхризантемок\b", re.I), "хризантем"),
    (re.compile(r"\bхризантемки\b", re.I), "хризантемы"),
    (re.compile(r"\bоткрыточку\b", re.I), "открытку"),
    (re.compile(r"\bоткрыточка\b", re.I), "открытка"),
    (re.compile(r"\bленточку\b", re.I), "ленту"),
    (re.compile(r"\bленточка\b", re.I), "лента"),
    (re.compile(r"\bкоробочку\b", re.I), "коробку"),
    (re.compile(r"\bкоробочка\b", re.I), "коробка"),
    (re.compile(r"\bподарочек\b", re.I), "подарок"),
    (re.compile(r"\bрубликов\b", re.I), "рублей"),
    (re.compile(r"\bроскошн(?:ый|ая|ое|ые|ых|ым|ому)\b", re.I), "пышный"),
    (re.compile(r"\bпышненьк(?:ий|ая|ое|ие)\b", re.I), "пышный"),
    (re.compile(r"\bсвеженьк(?:ий|ая|ое|ие)\b", re.I), "свежий"),
)


def _limit_closing_brackets(text: str) -> str:
    """Keep at most 1 unpaired ')' emoticon (the last one) so replies feel human, not spammy."""
    positions: list[int] = []
    depth = 0
    for i, ch in enumerate(text):
        if ch == "(":
            depth += 1
        elif ch == ")":
            if depth > 0:
                depth -= 1
            else:
                positions.append(i)
    if len(positions) <= 1:
        return text
    chars = list(text)
    for idx in positions[:-1]:
        chars[idx] = "."
    return re.sub(r"\.\s*\.", ".", "".join(chars))


def sanitize_outgoing_reply(
    text: str,
    *,
    already_greeted: bool,
    allow_sbp_phone: bool = False,
    sad_context: bool = False,
) -> str:
    """Deterministic post-filter guaranteeing live tone, gift framing, zero diminutives/flags, and Avito anti-ban safety."""
    cleaned = INTERNAL_FLAG_RE.sub("", text or "").strip()

    cleaned = ROBOTIC_FLUFF_RE.sub("", cleaned).strip()
    cleaned = re.sub(r"\bделикатно\s+(свяжемся|уточним|позвоним|напишем)\b", r"\1", cleaned, flags=re.I)

    for pat, repl in DIMINUTIVE_MAP:
        cleaned = pat.sub(repl, cleaned)

    cleaned = INCLUDED_IN_PRICE_RE.sub(_rewrite_included_to_gift, cleaned)
    cleaned = re.sub(r"\s*(?:с\s+уч[её]том|включая)\s+(?:сборки|оформления|упаковки)\b", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\?\s*\.", "?", cleaned)
    cleaned = re.sub(r"\.\s*,", ".", cleaned)
    # Never let LLM hallucinate the SBP recipient's name
    if allow_sbp_phone and "989" in cleaned and "535" in cleaned:
        cleaned = re.sub(
            r"(получатель\s+)[А-ЯЁ][а-яё]+(?:\s+[А-ЯЁ]\.?)?",
            r"\1Кучерявенко К.",
            cleaned,
            flags=re.I,
        )
    cleaned = re.sub(r"\s+,", ",", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    cleaned = cleaned.lstrip(" ,.-")

    if already_greeted:
        cleaned = GREETING_PREFIX_RE.sub("", cleaned).strip()

    if FORBIDDEN_EXT_RE.search(cleaned):
        cleaned = FORBIDDEN_EXT_RE.sub("", cleaned)
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ,.-")

    if not allow_sbp_phone:
        cleaned = ANY_PHONE_RE.sub("", cleaned).strip()
    else:
        def _keep_only_sbp(m: re.Match[str]) -> str:
            digits = re.sub(r"\D", "", m.group(0))
            return m.group(0) if digits.endswith("9895357802") else ""
        cleaned = ANY_PHONE_RE.sub(_keep_only_sbp, cleaned).strip()

    if sad_context:
        cleaned = re.sub(r"\s*\)", ".", cleaned)
        cleaned = re.sub(r"\.\.+", ".", cleaned)
    else:
        cleaned = _limit_closing_brackets(cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    cleaned = cleaned.lstrip(" ,.-")
    if cleaned:
        cleaned = cleaned[0].upper() + cleaned[1:]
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
        "attach_photo_ids": {
            "type": "ARRAY",
            "items": {"type": "STRING"},
        },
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
                "is_repeat_customer": {"type": "BOOLEAN"},
            },
        },
    },
    "required": ["action", "reply_text", "escalation_reason", "doubt_detected"],
}


class FloristBrain:
    """Deep LLM decision module with casual-live human persona, gift framing, and fast Gemini cascade."""

    def __init__(
        self,
        api_keys: list[str],
        models: list[str] | None = None,
        shop_cfg: dict[str, Any] | None = None,
    ) -> None:
        self._keys = [k.strip() for k in api_keys if k and k.strip()]
        self._models = models or [
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite-preview",
            "gemini-helium",
            "gemini-3.8-flash",
            "gemini-3.5-flash",
            "gemini-3-flash-preview",
        ]
        self._shop = shop_cfg or {}
        self._cooldown_until: dict[tuple[str, str], float] = {}

    def _is_on_cooldown(self, api_key: str, model: str) -> bool:
        return self._cooldown_until.get((api_key, model), 0.0) > time.monotonic()

    def _set_cooldown(self, api_key: str, model: str, seconds: float) -> None:
        self._cooldown_until[(api_key, model)] = time.monotonic() + seconds

    def describe_image(self, image_url: str) -> str:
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
                for key in self._keys:
                    for m in (
                        "gemini-3.5-flash-lite",
                        "gemini-3.1-flash-lite-preview",
                        "gemini-3-flash-preview",
                        "gemini-3.5-flash",
                    ):
                        r = client.post(
                            f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent",
                            params={"key": key},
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
        catalog_matches: list[BouquetCatalogItem] | None,
        allow_photo_attach: bool,
        budget_upsell_note: str = "",
        delivery_note: str = "",
        already_greeted: bool,
        doubt_flag: bool,
        now_str: str,
        is_open_now: bool,
    ) -> str:
        greet_rule = (
            "СТРОГО НЕ здоровайся повторно («Здравствуйте», «Добрый день» запрещены) — переписка уже идёт, отвечай сразу по делу."
            if already_greeted
            else f"Поздоровайся один раз («Здравствуйте{f', {customer_name}' if customer_name else ''}!») и сразу отвечай по делу."
        )
        doubt_rule = (
            "\nКЛИЕНТ СОМНЕВАЕТСЯ ИЛИ ПИШЕТ «ПОДУМАЮ»: ответь легко, по-человечески и без давления. "
            "Успокой простым фактом: перед отправкой скинем сюда живое фото и видео именно вашего букета, "
            "или предложи 2 понятных варианта по бюджету."
            if doubt_flag
            else ""
        )
        quotes_block = (
            "\nТОЧНЫЕ РАСЧЁТЫ КАЛЬКУЛЯТОРА (называй строго эти суммы с учётом +5% на букет, НЕ пересчитывай сам):\n- "
            + "\n- ".join(q.prompt_instruction for q in quotes)
            if quotes
            else ""
        )
        upsell_block = f"\n{budget_upsell_note}\n" if budget_upsell_note else ""
        delivery_block = f"\n{delivery_note}\n" if delivery_note else ""
        catalog_block = ""
        if catalog_matches:
            lines = [
                f"- ID `{b.id}`: {b.title} ({b.composition}) — **{b.price_rub} ₽**"
                for b in catalog_matches
            ]
            attach_note = (
                "Клиент попросил показать варианты/фото — можешь выбрать 1–2 подходящих ID и передать их в `attach_photo_ids` (назови их точную цену из списка)."
                if allow_photo_attach
                else "Клиент НЕ просил присылать фото — оставь `attach_photo_ids` пустым `[]`."
            )
            catalog_block = "\nГОТОВЫЕ БУКЕТЫ НА СЕРВЕРЕ (живые фото РОССА):\n" + "\n".join(lines) + f"\n{attach_note}\n"

        listing_note = (
            f"Объявление клиента: «{listing.title}» (цена в шапке: {listing.price_rub or '?'} ₽)."
            + (f" На обложке: {listing.main_image_vision_note}" if listing.main_image_vision_note else "")
        )
        hours_note = (
            f"Сейчас в Астрахани {now_str}, салон открыт (10:00–21:00)."
            if is_open_now
            else f"Сейчас в Астрахани {now_str} (вне часов 10:00–21:00 — если речь о доставке рано утром, максимум 1 раз упомяни открытие в 10:00)."
        )

        last_florist_msg = next((m.text.lower() for m in reversed(history) if m.role == "florist"), "")
        already_asked_qual = bool(re.search(r"бюджет|на\s+какую\s+сумму|на\s+когда|на\s+какое\s+число", last_florist_msg))
        missing_qual: list[str] = []
        if not deal.target_budget_rub and not deal.agreed_price_rub and not quotes:
            missing_qual.append("бюджет")
        if not deal.delivery_date_text:
            missing_qual.append("на когда (дату/время) нужен букет")
        qual_rule = (
            f"\nПАТТЕРН ПЕРВОГО КАСАНИЯ (ИЗ РЕАЛЬНЫХ ПРОДАЖ РОССА): клиент ещё не назвал {', '.join(missing_qual)}. "
            f"Коротко ответь на его вопрос (без воды!) и **сразу мягко уточни {', '.join(missing_qual)}** — "
            "например: «Подскажите, на какой бюджет примерно рассчитываете и на когда нужен букет?» "
            "(НЕ переспрашивай то, что клиент уже указал в чате или в `DealState`).\n"
            if (missing_qual and not already_asked_qual)
            else ""
        )

        return (
            "Ты — живая флористка цветочного салона «РОССА» в Астрахани (ул. Автомобильная, 4, в здании «Пятёрочки»), отвечаешь покупателю с рабочего телефона в чате Авито.\n"
            f"{hours_note}\n"
            f"{greet_rule}\n"
            f"{qual_rule}\n"
            "КАК ОБЩАТЬСЯ ЖИВО (СТИЛЬ РЕАЛЬНЫХ ПРОДАЮЩИХ ЧАТОВ РОССА):\n"
            "- Пиши просто и коротко, как живой флорист в чате: 1–2 коротких предложения (редко 3), не больше ОДНОЙ лёгкой скобки «)» на всё сообщение.\n"
            "- Без уменьшительно-ласкательных слов: только «цветы», «букет», «розы», «пионы», «хризантемы», «открытка», «лента» (НИКАКИХ «цветочков», «букетиков», «розочек», «рубликов»).\n"
            "- КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНЫ нейросетевые штампы: «Это отличный вариант для сюрприза», «Мы деликатно свяжемся», «Прекрасный выбор», «С радостью подготовим», «Безупречный», «Готовы оформить заказ?».\n"
            "- Рабочие живые приёмы из закрытых сделок салона (используй к месту, не все разом):\n"
            "  • После ответа по цене/наличию веди к подбору: «Вы кому дарите, если не секрет?», «Соберём ярче или нежнее?», «Что думаете?».\n"
            "  • Когда состав выбран — уточни время и оформление: «К скольки?», «По цвету упаковки — на наш вкус или есть пожелания?».\n"
            "  • Для доверия перед оплатой и сборкой: «Как соберём — пришлём фото сюда, оставляем так?)».\n"
            "  • Короткие естественные подтверждения: «Сможем собрать», «Да, без проблем», «Конечно, свяжемся с получателем и всё уточним) Время и адрес доставки.».\n"
            "- КРИТИЧЕСКОЕ ПРАВИЛО ПРО УПАКОВКУ И ДОСТАВКУ: НИКОГДА не пиши «в эту стоимость уже включена упаковка и доставка», «упаковка входит в цену» или «с учётом сборки» (иначе просят скидку без упаковки/сборки!). Просто назови цену и скажи, что **упаковка, средство для ухода (и доставка по городу от порога) будут вам в подарок**!\n"
            "- Никогда не признавайся, что ты бот/ИИ. Запрещены ссылки, @ники и слова Telegram/WhatsApp/ВК/Instagram.\n\n"
            "АКТУАЛЬНЫЕ ЦЕНЫ ЗА СТЕБЕЛЬ (при сборке букета действует наценка +5% к букету; хризантемы Бигуди НЕТ в наличии):\n"
            "- Нобилис ветка: 1 000 ₽ | Новогодняя композиция из нобилиса: 2 500 ₽ | Пионы: 750 ₽ (без скидок на объём) | Гортензия: 800 ₽\n"
            "- Кустовые розы Грув, Бомбастик, Джульетта, Сильва Пинк: по 500 ₽/ветка | Кустовая 50 см: 450 ₽\n"
            "- Эксплорер: 50 см — 275 ₽, 60 см — 300 ₽ (от 25+ шт. — 275 ₽), 70 см — 325 ₽\n"
            "- Мандарин Экспрешн: 50 см — 250 ₽, 60 см — 325 ₽, 70 см — 350 ₽ | Кэндилайт: 60 см — 320 ₽ (от 25+ — 300 ₽), 70 см — 350 ₽\n"
            "- Ред Монстер: 335 ₽ | Пинк Флойд: 325 ₽ | Кантри Блюз: 320 ₽ | Синие розы: 399 ₽ (предзаказ 385 ₽, 51+ по предзаказу 370 ₽)\n"
            "- Хризантема одноголовая: 350 ₽ | Хризантема кустовая Алтай: 320 ₽ | Эустома: 350 ₽ | Гипсофила: 250 ₽ | Диантус: 150 ₽ | Хлопок и статица: 100 ₽\n"
            "- БЕСПЛАТНАЯ ДОСТАВКА В ПОДАРОК ПО ГОРОДУ: на 1-й заказ от **3 500 ₽** (на повторные заказы — от **4 500 ₽**). Ниже порога — 500 ₽ по городу (+300 ₽ Трусово, Бабаевского, Солянка, 30-ка, за 1-ю Котельную). **От 6 500 ₽** дополнительно кладём **секатор и доп. средство для ухода в подарок**!\n"
            "- СКИДКА НА БОЛЬШИЕ БУКЕТЫ (25+ И 51+): кроме фиксированных новогодних композиций и пионов до 24 шт., **смело предлагай скидку 10%** сразу (включая 25+ пионов!), называя и обычную сумму, и сумму со скидкой 10% строго по цифрам калькулятора. Если клиент просит **скидку больше 10%** — НЕ обещай её сам, поставь action='escalate_after_reply' и скажи, что 10% можно сразу, а больше уточним у руководства.\n"
            "- АПСЕЛЛ НА БОЛЬШИЙ ОБЪЁМ: когда клиент называет бюджет (например 5 000 ₽), предложи вариант **в бюджет** и сразу **второй вариант на 20–50% выше (например 6 000–7 500 ₽) с акцентом на объём** — посчитаем большее количество со скидкой 10%, за небольшую доплату букет будет заметно пышнее и эффектнее.\n"
            "- КОНТЕКСТ ДИАЛОГА: всегда держи цветок из последних сообщений переписки (даже если шапка объявления про другой цветок!). Если обсуждали розы и клиент написал просто «51» — считай **51 розу**, а НЕ 51 пион! Не подменяй запрошенное количество (51, 35, 101) на 25.\n\n"
            "ПАМЯТЬ СДЕЛКИ И ЭСКАЛАЦИЯ:\n"
            f"- {listing_note}\n"
            f"- Память по этому клиенту (держи дату и договорённости!): {deal.model_dump_json()}\n"
            "- СЮРПРИЗ ПО НОМЕРУ ПОЛУЧАТЕЛЯ: если заказчик даёт телефон получателя, чтобы мы сами узнали время и адрес — подтверди живо («Конечно, свяжемся с получателем и всё уточним) Время и адрес доставки»), поставь delivery_mode='ask_recipient_by_phone' и адрес у заказчика НЕ проси.\n"
            "- ОПЛАТА СБП: +7 (989) 535-78-02 (Сбербанк или Альфа-Банк, Кучерявенко К., предоплата 50% для брони, остаток после живого фото готового букета) — ТОЛЬКО когда букет, дата и доставка/самовывоз согласованы. Поле `order_ready_summary` оставляй ПУСТЫМ `\"\"`, пока клиент явно не подтвердил заказ и не прислал адрес, самовывоз или номер получателя!\n"
            "- ЧЕСТНАЯ ЭСКАЛАЦИЯ: ставь action='escalate_after_reply' ТОЛЬКО если клиент просит **живое фото с витрины/холодильника прямо сейчас**, спрашивает конкретное фото №2/№3 из объявления, жалуется или просит скидку больше 10% (коротко ответь: «Сейчас уточню у флориста у витрины и сразу отпишусь)» и укажи escalation_reason). На обычную просьбу показать примеры из каталога НЕ эскалируй — используй `attach_photo_ids`.\n"
            "- ПРЕДЗАКАЗ СИНИХ РОЗ: цена предзаказа 385 ₽/шт. (от 51+ шт. со скидкой — 370 ₽/шт.), бронь по предоплате 50%, розы поступают уже готового насыщенного синего оттенка (из наличия на сегодня — 399 ₽/шт.)."
            f"{doubt_rule}"
            f"{quotes_block}"
            f"{upsell_block}"
            f"{delivery_block}"
            f"{catalog_block}\n"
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
        catalog_matches: list[BouquetCatalogItem] | None = None,
        allow_photo_attach: bool = False,
        budget_upsell_note: str = "",
        delivery_note: str = "",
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
            catalog_matches=catalog_matches,
            allow_photo_attach=allow_photo_attach,
            budget_upsell_note=budget_upsell_note,
            delivery_note=delivery_note,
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
                candidates = [m for m in self._models if not self._is_on_cooldown(api_key, m)]
                if not candidates and self._models:
                    # Never silently skip everything when all cooldowns overlap — probe the earliest-expiring model once
                    candidates = [min(self._models, key=lambda m: self._cooldown_until.get((api_key, m), 0.0))]
                for idx, model in enumerate(candidates):
                    timeout_s = 12.0 if idx == 0 else 15.0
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
                                if attempt < max_attempts:
                                    time.sleep(1.5)
                                    continue
                                self._set_cooldown(api_key, model, 20.0)
                                last_err = f"{model} HTTP 503"
                                break
                            if resp.status_code == 429:
                                body_txt = resp.text[:300]
                                if "PerDay" in body_txt:
                                    self._set_cooldown(api_key, model, 900.0)
                                    last_err = f"{model} HTTP 429 (PerDay)"
                                    break
                                if attempt < max_attempts:
                                    time.sleep(2.5)
                                    continue
                                self._set_cooldown(api_key, model, 8.0)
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
                                if isinstance(ud.get("is_repeat_customer"), bool):
                                    updated_deal.is_repeat_customer = ud["is_repeat_customer"]

                            raw_attach = parsed.get("attach_photo_ids") or []
                            attach_ids = [str(x).strip() for x in raw_attach if str(x).strip()][:2] if allow_photo_attach else []

                            return AgentDecision(
                                action=parsed.get("action", "reply"),
                                reply_text=str(parsed.get("reply_text") or "").strip(),
                                escalation_reason=str(parsed.get("escalation_reason") or "").strip(),
                                doubt_detected=bool(parsed.get("doubt_detected") or doubt_flag),
                                attach_photo_ids=attach_ids,
                                order_ready_summary=str(parsed.get("order_ready_summary") or "").strip(),
                                updated_deal=updated_deal,
                                provider_used=model,
                            )
                        except Exception as exc:
                            if attempt < max_attempts:
                                time.sleep(1.5)
                                continue
                            if idx == 0:
                                self._set_cooldown(api_key, model, 20.0)
                            last_err = f"{model} error: {exc}"
                            break

        return AgentDecision(
            action="escalate_silent",
            escalation_reason=f"Все модели ИИ временно недоступны ({last_err}) — ответьте клиенту вручную.",
        )
