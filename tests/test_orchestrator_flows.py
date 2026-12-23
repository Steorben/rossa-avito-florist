from __future__ import annotations

from pathlib import Path
import pytest

from rossa_florist.avito_adapter import AvitoApiError
from rossa_florist.calculator import BouquetCalculator
from rossa_florist.domain import AgentDecision, DealState, ListingContext
from rossa_florist.florist_llm import sanitize_outgoing_reply
from rossa_florist.memory import SessionStore
from rossa_florist.orchestrator import FloristOrchestrator

PRICING_YAML = Path(__file__).resolve().parents[1] / "config" / "pricing.yaml"
SHOP_UID = 360332467


class FakeAvitoPort:
    def __init__(self, fail_with_402: bool = False) -> None:
        self.fail_with_402 = fail_with_402
        self.sent_messages: list[tuple[str, str]] = []
        self.sent_images: list[tuple[str, str]] = []
        self._seq = 100

    def send_text(self, chat_id: str, text: str) -> str:
        if self.fail_with_402:
            raise AvitoApiError(402, "Перейдите на подписку с API мессенджера")
        self._seq += 1
        msg_id = f"bot_msg_{self._seq}"
        self.sent_messages.append((chat_id, text))
        return msg_id

    def send_image(self, chat_id: str, image_path) -> str:
        self._seq += 1
        self.sent_images.append((chat_id, str(image_path)))
        return f"bot_img_{self._seq}"


class FakeCrmPort:
    def __init__(self) -> None:
        self.escalations: list[dict] = []
        self.orders: list[dict] = []

    def send_escalation(self, **kwargs) -> None:
        self.escalations.append(kwargs)

    def send_order_card(self, **kwargs) -> None:
        self.orders.append(kwargs)


class StubBrain:
    def __init__(self, decision: AgentDecision) -> None:
        self.decision = decision
        self.last_prompt_ctx: dict | None = None

    def decide(self, **kwargs) -> AgentDecision:
        self.last_prompt_ctx = kwargs
        return self.decision


def test_andrey_multiday_surprise_delivery_filters_system_banners_and_never_regreets(tmp_path: Path):
    """Exact reproduction of the Dec 21-22 Andrey bug:
    - Deal agreed for Jan 24 (3 800 RUB)
    - 20 minutes after bot reply, Andrey asks to give his girlfriend's phone so florist asks her address/time
    - Avito injects a type='system' warning banner
    - Bot MUST NOT say 'Здравствуйте!' again, MUST ignore system banner, and MUST persist ask_recipient_by_phone.
    """
    store = SessionStore(tmp_path / "sessions.db")
    calc = BouquetCalculator.from_yaml(PRICING_YAML)
    avito = FakeAvitoPort()
    crm = FakeCrmPort()

    chat_id = "u2i-andrey"
    listing = ListingContext(item_id=3569547937, title="Пионовидные розы букет", price_rub=500)
    store.ensure_session(chat_id, customer_name="Андрей", listing=listing)
    store.save_deal_state(
        chat_id,
        DealState(bouquet_summary="Букет пионовидных роз", agreed_price_rub=3800, delivery_date_text="24 января"),
    )
    # Record bot's own reply 20 minutes earlier
    t0 = 1_766_375_000
    store.record_bot_reply(chat_id, "bot_msg_1", "Записала на 24 января, букет 3 800 ₽. Напишите адрес?", created_ts=t0)

    raw_avito_msgs = [
        {"id": "bot_msg_1", "author_id": SHOP_UID, "type": "text", "created": t0, "content": {"text": "Записала на 24 января, букет 3 800 ₽. Напишите адрес?"}},
        {"id": "m_a1", "author_id": 999, "type": "text", "created": t0 + 1200, "content": {"text": "Получится так я вам номер телефона девушки скину вы у нее всё уточните?"}},
        {"id": "sys_1", "author_id": 999, "type": "system", "created": t0 + 1201, "content": {"text": "[Системное сообщение] Переходить в другие мессенджеры опасно"}},
        {"id": "m_a2", "author_id": 999, "type": "text", "created": t0 + 1210, "content": {"text": "Просто спросите доставка цветов куда и когда будет лучше?"}},
    ]

    # Even if LLM accidentally includes 'Здравствуйте!' at start, sanitizer strips it when already_greeted=True
    brain = StubBrain(
        AgentDecision(
            action="reply",
            reply_text="Здравствуйте! Конечно, так часто делаем: пришлите номер получательницы, и утром 24 января мы деликатно уточним у неё удобное время и адрес доставки.",
            updated_deal=DealState(
                bouquet_summary="Букет пионовидных роз",
                agreed_price_rub=3800,
                delivery_date_text="24 января",
                delivery_mode="ask_recipient_by_phone",
            ),
        )
    )
    orch = FloristOrchestrator(store=store, calculator=calc, brain=brain, avito=avito, crm=crm, shop_user_id=SHOP_UID)
    res = orch.process_chat(chat_id=chat_id, customer_name="Андрей", listing=listing, raw_messages=raw_avito_msgs, now_ts=t0 + 1220)

    assert res.status == "replied"
    sent_text = avito.sent_messages[-1][1]
    assert not sent_text.lower().startswith("здравствуйте")
    assert "24 января" in sent_text
    assert store.get_deal_state(chat_id).delivery_mode == "ask_recipient_by_phone"
    # System banner was never stored in message history
    stored_texts = [m.text for m in store.get_recent_messages(chat_id)]
    assert all("Системное сообщение" not in t for t in stored_texts)


def test_specific_gallery_photo_question_triggers_honest_crm_escalation(tmp_path: Path):
    """When buyer asks 'сколько стоит букет на 2 фото в объявлении?', bot must NOT guess — it escalates to Telegram CRM."""
    store = SessionStore(tmp_path / "sessions.db")
    calc = BouquetCalculator.from_yaml(PRICING_YAML)
    avito = FakeAvitoPort()
    crm = FakeCrmPort()
    brain = StubBrain(AgentDecision(action="reply", reply_text="Этот букет стоит 3000 ₽"))  # should be intercepted!

    orch = FloristOrchestrator(store=store, calculator=calc, brain=brain, avito=avito, crm=crm, shop_user_id=SHOP_UID)
    listing = ListingContext(item_id=4433334690, title="Пионовидные розы букет", price_rub=500, url="https://avito.ru/item/4433334690")
    raw_msgs = [
        {"id": "m1", "author_id": 555, "type": "text", "created": 1_766_380_000, "content": {"text": "Здравствуйте! Сколько стоит букет как на 2 фото в вашем объявлении?"}}
    ]

    res = orch.process_chat(chat_id="u2i-photo2", customer_name="Елена", listing=listing, raw_messages=raw_msgs, now_ts=1_766_380_010)
    assert res.status == "escalated"
    assert len(crm.escalations) == 1
    assert "2 фото" in crm.escalations[0]["reason"] or "фото" in crm.escalations[0]["reason"].lower()
    assert store.is_paused_for_human("u2i-photo2", now_ts=1_766_380_020) is True


def test_avito_http_402_error_alerts_telegram_crm_with_draft_reply(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions.db")
    calc = BouquetCalculator.from_yaml(PRICING_YAML)
    avito = FakeAvitoPort(fail_with_402=True)
    crm = FakeCrmPort()
    brain = StubBrain(AgentDecision(action="reply", reply_text="Здравствуйте! 25 роз Эксплорер — 7 175 ₽, доставка, упаковка и средство для ухода в подарок."))

    orch = FloristOrchestrator(store=store, calculator=calc, brain=brain, avito=avito, crm=crm, shop_user_id=SHOP_UID)
    listing = ListingContext(item_id=8546462632, title="Красные розы Эксплорер", price_rub=300)
    raw_msgs = [
        {"id": "m1", "author_id": 777, "type": "text", "created": 1_766_381_000, "content": {"text": "Сколько стоят 25 роз Эксплорер?"}}
    ]

    res = orch.process_chat(chat_id="u2i-402", customer_name="Дмитрий", listing=listing, raw_messages=raw_msgs, now_ts=1_766_381_010)
    assert res.status == "send_failed_escalated"
    assert len(crm.escalations) == 1
    assert "402" in crm.escalations[0]["reason"]
    assert "7 175" in crm.escalations[0]["draft_reply"]


def test_human_florist_reply_from_phone_locks_chat_from_bot_interference(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions.db")
    calc = BouquetCalculator.from_yaml(PRICING_YAML)
    avito = FakeAvitoPort()
    crm = FakeCrmPort()
    brain = StubBrain(AgentDecision(action="reply", reply_text="Не должен отправиться"))

    orch = FloristOrchestrator(store=store, calculator=calc, brain=brain, avito=avito, crm=crm, shop_user_id=SHOP_UID)
    t0 = 1_766_382_000
    raw_msgs = [
        {"id": "m_in_1", "author_id": 888, "type": "text", "created": t0, "content": {"text": "Есть пионы?"}},
        # Outgoing message from SHOP_UID that is NOT in bot's recorded IDs -> human wrote from Avito app!
        {"id": "human_out_1", "author_id": SHOP_UID, "type": "text", "created": t0 + 60, "content": {"text": "Добрый день, сейчас пришлю фото из холодильника"}},
        {"id": "m_in_2", "author_id": 888, "type": "text", "created": t0 + 120, "content": {"text": "Жду, спасибо"}},
    ]

    res = orch.process_chat(chat_id="u2i-human", customer_name="Ольга", listing=ListingContext(), raw_messages=raw_msgs, now_ts=t0 + 130)
    assert res.status == "paused_by_human"
    assert avito.sent_messages == []


def test_sanitizer_strips_internal_flags_and_blocks_external_messengers():
    dirty = "Здравствуйте! Извините за ситуацию, передаю руководителю.\n\nneedHuman=true"
    clean = sanitize_outgoing_reply(dirty, already_greeted=True, allow_sbp_phone=False)
    assert "needHuman" not in clean
    assert not clean.lower().startswith("здравствуйте")

    leaked_tg = "Напишите нам в Telegram @rossa_bot или https://t.me/rossa"
    safe = sanitize_outgoing_reply(leaked_tg, already_greeted=True, allow_sbp_phone=False)
    assert "telegram" not in safe.lower()
    assert "@rossa_bot" not in safe
    assert "t.me" not in safe


def test_sanitizer_rewrites_included_in_price_to_gift_and_removes_robotic_surprise_cliches():
    robotic = (
        "Это отличный вариант для сюрприза! Мы деликатно свяжемся с получателем и всё уточним. "
        "Букет выйдет 5 040 ₽, в эту стоимость уже включена упаковка и доставка по городу."
    )
    live = sanitize_outgoing_reply(robotic, already_greeted=True, allow_sbp_phone=False)
    assert "отличный вариант для сюрприза" not in live.lower()
    assert "деликатно" not in live.lower()
    assert "включен" not in live.lower()
    assert "в подарок" in live.lower()


def test_catalog_matches_in_stock_bouquets_and_attaches_server_photo(tmp_path: Path):
    import json
    from rossa_florist.catalog import BouquetCatalog

    photos_dir = tmp_path / "bouquet_photos"
    photos_dir.mkdir()
    img_ok = photos_dir / "001_Пионы_7шт_5830руб.jpg"
    img_ok.write_bytes(b"\xff\xd8\xff\xe0fakejpeg")
    img_bigudi = photos_dir / "002_Бигуди_9шт_НЕТ_В_НАЛИЧИИ.jpg"
    img_bigudi.write_bytes(b"\xff\xd8\xff\xe0fakejpeg")

    cat_json = tmp_path / "bouquets_catalog.json"
    cat_json.write_text(
        json.dumps(
            [
                {
                    "id": "bq_001",
                    "filename": img_ok.name,
                    "title": "Пионовый комплимент (7 шт.)",
                    "composition": "Пионы розовые — 7 шт., эвкалипт",
                    "price_rub": 5830,
                    "in_stock": True,
                },
                {
                    "id": "bq_002",
                    "filename": img_bigudi.name,
                    "title": "Букет из хризантем Бигуди (9 шт.)",
                    "composition": "Хризантема Бигуди — 9 шт.",
                    "price_rub": 3000,
                    "in_stock": False,
                },
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    catalog = BouquetCatalog.from_json(cat_json, photos_dir)
    matches = catalog.match("покажите примеры букетов из пионов", target_budget_rub=5800)
    assert [m.id for m in matches] == ["bq_001"]
    assert catalog.get("bq_002") is None  # out-of-stock Bigudi never returned

    store = SessionStore(tmp_path / "sessions.db")
    calc = BouquetCalculator.from_yaml(PRICING_YAML)
    avito = FakeAvitoPort()
    crm = FakeCrmPort()
    brain = StubBrain(
        AgentDecision(
            action="reply",
            reply_text="Здравствуйте! Можем собрать вот такой букет из 7 розовых пионов за 5 830 ₽, упаковка и доставка по городу будут вам в подарок)",
            attach_photo_ids=["bq_001"],
        )
    )
    orch = FloristOrchestrator(
        store=store,
        calculator=calc,
        brain=brain,
        avito=avito,
        crm=crm,
        catalog=catalog,
        shop_user_id=SHOP_UID,
    )
    raw_msgs = [{"id": "m1", "author_id": 321, "type": "text", "created": 1_766_390_000, "content": {"text": "Покажите фото букетов с пионами"}}]
    res = orch.process_chat(chat_id="u2i-cat", customer_name="Анна", listing=ListingContext(title="Пионы по 750"), raw_messages=raw_msgs, now_ts=1_766_390_005)

    assert res.status == "replied"
    assert res.sent_photo_ids == ["bq_001"]
    assert len(avito.sent_images) == 1
    assert avito.sent_images[0][1].endswith("001_Пионы_7шт_5830руб.jpg")


def test_sanitizer_strips_diminutives_and_limits_closing_brackets():
    text = "Конечно, свежие) Перед сборкой скинем живое фото цветочков и букетика) Если что, пишите)"
    clean = sanitize_outgoing_reply(text, already_greeted=True, allow_sbp_phone=False)
    assert "цветочков" not in clean.lower()
    assert "цветов" in clean.lower()
    assert "букетика" not in clean.lower()
    assert "букета" in clean.lower()
    # At most 1 unpaired closing ')' emoticon per message
    assert clean.count(")") == 1


def test_transient_llm_outage_uses_short_pause_not_12h_human_lock(tmp_path: Path):
    """Regression: temporary Gemini 429 must NOT lock a chat for 12 hours."""
    store = SessionStore(tmp_path / "sessions.db")
    calc = BouquetCalculator.from_yaml(PRICING_YAML)
    avito = FakeAvitoPort()
    crm = FakeCrmPort()
    brain = StubBrain(AgentDecision(action="escalate_silent", escalation_reason="Все модели ИИ временно недоступны (HTTP 429)"))
    orch = FloristOrchestrator(store=store, calculator=calc, brain=brain, avito=avito, crm=crm, shop_user_id=SHOP_UID)

    t0 = 1_766_395_000
    raw = [{"id": "m1", "author_id": 444, "type": "text", "created": t0, "content": {"text": "Есть пионы?"}}]
    res = orch.process_chat(chat_id="u2i-429", customer_name="Нина", listing=ListingContext(title="Пионы"), raw_messages=raw, now_ts=t0)
    assert res.status == "escalated"
    # Locked immediately, but unlocked automatically after 5 minutes (not 12 hours!)
    assert store.is_paused_for_human("u2i-429", now_ts=t0 + 60) is True
    assert store.is_paused_for_human("u2i-429", now_ts=t0 + 360) is False


def test_premature_order_card_suppressed_until_delivery_details_ready(tmp_path: Path):
    """Regression: LLM must not trigger Telegram order card when customer only asked a price or hasn't sent phone/address."""
    store = SessionStore(tmp_path / "sessions.db")
    calc = BouquetCalculator.from_yaml(PRICING_YAML)
    avito = FakeAvitoPort()
    crm = FakeCrmPort()
    brain = StubBrain(
        AgentDecision(
            action="reply",
            reply_text="15 роз Эксплорер — 5 040 ₽ с учетом сборки, упаковка и доставка в подарок.",
            order_ready_summary="15 роз Эксплорер 60 см",
            updated_deal=DealState(bouquet_summary="15 роз Эксплорер 60 см", agreed_price_rub=5040),
        )
    )
    orch = FloristOrchestrator(store=store, calculator=calc, brain=brain, avito=avito, crm=crm, shop_user_id=SHOP_UID)
    raw = [{"id": "m1", "author_id": 777, "type": "text", "created": 1_766_400_000, "content": {"text": "Сколько 15 Эксплорер?"}}]
    res = orch.process_chat(chat_id="u2i-ord", customer_name="Максим", listing=ListingContext(title="Эксплорер"), raw_messages=raw, now_ts=1_766_400_005)
    assert res.status == "replied"
    assert crm.orders == []
    assert "с учетом сборки" not in res.reply_text.lower()


def test_bigudi_photo_request_prefers_chrysanthemum_bouquet_over_cotton_mix(tmp_path: Path):
    import json
    from rossa_florist.catalog import BouquetCatalog

    cat_json = tmp_path / "cat.json"
    cat_json.write_text(
        json.dumps(
            [
                {
                    "id": "bq_mix",
                    "filename": "mix.jpg",
                    "title": "Букет «Сливочный десерт» с хлопком",
                    "composition": "3 розы Кэндилайт, 2 белые хризантемы, хлопок",
                    "price_rub": 2060,
                    "in_stock": True,
                },
                {
                    "id": "bq_chrys",
                    "filename": "chrys.jpg",
                    "title": "Микс из одноголовых хризантем",
                    "composition": "11 одноголовых хризантем (белые, розовые)",
                    "price_rub": 4360,
                    "in_stock": True,
                },
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    cat = BouquetCatalog.from_json(cat_json, tmp_path)
    matches = cat.match("Есть 9 хризантем Бигуди? Покажите фото если есть", limit=2)
    assert matches[0].id == "bq_chrys"


def test_over_10pct_discount_request_escalates_to_manager(tmp_path: Path):
    """Policy: up to 10% discount may be offered freely; >10% requires manager approval."""
    store = SessionStore(tmp_path / "sessions.db")
    calc = BouquetCalculator.from_yaml(PRICING_YAML)
    avito = FakeAvitoPort()
    crm = FakeCrmPort()
    brain = StubBrain(AgentDecision(action="reply", reply_text="Хорошо, сделаю скидку 20%!"))
    orch = FloristOrchestrator(store=store, calculator=calc, brain=brain, avito=avito, crm=crm, shop_user_id=SHOP_UID)

    raw = [{"id": "m1", "author_id": 555, "type": "text", "created": 1_766_400_100, "content": {"text": "А скидку 20% сделаете на 51 розу?"}}]
    res = orch.process_chat(chat_id="u2i-disc20", customer_name="Олег", listing=ListingContext(title="Розы"), raw_messages=raw, now_ts=1_766_400_105)
    assert res.status == "escalated"
    assert len(crm.escalations) == 1
    assert "10%" in res.reply_text
    assert "20%" not in res.reply_text


def test_orchestrator_passes_conversation_history_newest_first_to_avoid_peony_override(tmp_path: Path):
    """End-to-end check: listing is 'Пионы по 750', previous turn discussed roses, latest turn is bare '51'."""
    store = SessionStore(tmp_path / "sessions.db")
    calc = BouquetCalculator.from_yaml(PRICING_YAML)
    avito = FakeAvitoPort()
    crm = FakeCrmPort()
    brain = StubBrain(AgentDecision(action="reply", reply_text="51 роза Эксплорер — 14 740 ₽ со скидкой 10%"))
    orch = FloristOrchestrator(store=store, calculator=calc, brain=brain, avito=avito, crm=crm, shop_user_id=SHOP_UID)

    t0 = 1_766_401_000
    raw = [
        {"id": "m1", "author_id": 999, "type": "text", "created": t0, "content": {"text": "Сколько 25 роз Эксплорер?"}},
        {"id": "m2", "author_id": SHOP_UID, "type": "text", "created": t0 + 10, "content": {"text": "25 роз Эксплорер — 7 530 ₽"}},
        {"id": "m3", "author_id": 999, "type": "text", "created": t0 + 20, "content": {"text": "51"}},
    ]
    store.ensure_session("u2i-51", customer_name="Кирилл", listing=ListingContext(title="Пионы по 750"))
    store.record_bot_reply("u2i-51", "m2", "25 роз Эксплорер — 7 530 ₽", created_ts=t0 + 10)
    orch.process_chat(chat_id="u2i-51", customer_name="Кирилл", listing=ListingContext(title="Пионы по 750"), raw_messages=raw, now_ts=t0 + 25)

    assert brain.last_prompt_ctx is not None
    quotes = brain.last_prompt_ctx["quotes"]
    assert len(quotes) == 1
    assert quotes[0].flower_key == "explorer"
    assert quotes[0].requested_count == 51


def test_first_touch_prompt_requires_budget_and_date_only_when_missing():
    from rossa_florist.florist_llm import FloristBrain

    brain = FloristBrain(api_keys=["dummy"])
    p_empty = brain.build_system_prompt(
        customer_name="Иван",
        listing=ListingContext(title="Букеты"),
        deal=DealState(),
        history=[],
        quotes=[],
        catalog_matches=None,
        allow_photo_attach=False,
        already_greeted=False,
        doubt_flag=False,
        now_str="23.12.2026 14:00",
        is_open_now=True,
    )
    assert "бюджет" in p_empty.lower()
    assert "на когда" in p_empty.lower()

    p_dated = brain.build_system_prompt(
        customer_name="Иван",
        listing=ListingContext(title="Букеты"),
        deal=DealState(delivery_date_text="24 января", agreed_price_rub=3990),
        history=[],
        quotes=[],
        catalog_matches=None,
        allow_photo_attach=False,
        already_greeted=True,
        doubt_flag=False,
        now_str="23.12.2026 14:00",
        is_open_now=True,
    )
    assert "паттерн первого касания" not in p_dated.lower()


def test_orchestrator_guarantees_secateurs_bonus_on_6500_quote(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions.db")
    calc = BouquetCalculator.from_yaml(PRICING_YAML)
    avito = FakeAvitoPort()
    crm = FakeCrmPort()
    brain = StubBrain(AgentDecision(action="reply", reply_text="25 роз Эксплорер — 7 370 ₽ со скидкой 10%."))
    orch = FloristOrchestrator(store=store, calculator=calc, brain=brain, avito=avito, crm=crm, shop_user_id=SHOP_UID)

    raw = [{"id": "m1", "author_id": 111, "type": "text", "created": 1_766_402_000, "content": {"text": "Сколько 25 роз Эксплорер?"}}]
    res = orch.process_chat(chat_id="u2i-sec", customer_name="Оля", listing=ListingContext(title="Эксплорер"), raw_messages=raw, now_ts=1_766_402_005)
    assert "секатор" in res.reply_text.lower()
    assert "доп" in res.reply_text.lower()







