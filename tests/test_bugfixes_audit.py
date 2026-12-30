from __future__ import annotations

import json
from pathlib import Path
import pytest

from rossa_florist.calculator import BouquetCalculator
from rossa_florist.catalog import BouquetCatalog
from rossa_florist.domain import AgentDecision, DealState, ListingContext
from rossa_florist.florist_llm import FloristBrain, sanitize_outgoing_reply
from rossa_florist.memory import SessionStore
from rossa_florist.orchestrator import FloristOrchestrator
from rossa_florist.avito_adapter import AvitoApiError

PRICING_YAML = Path(__file__).resolve().parents[1] / "config" / "pricing.yaml"
CATALOG_JSON = Path(__file__).resolve().parents[1] / "config" / "bouquets_catalog.json"
SHOP_UID = 360332467


@pytest.fixture()
def calc() -> BouquetCalculator:
    return BouquetCalculator.from_yaml(PRICING_YAML)


def test_bug01_bug14_non_stem_numbers_never_become_flowers(calc: BouquetCalculator):
    cases = [
        ("ул. Автомобильная, 4", "Пионы по 750"),
        ("Декабристов 8", "Пышные гортензии"),
        ("Южная 24 корпус 1", "Пионы"),
        ("доставка в 14:30", "Пионы"),
        ("в 11:00", "Синие розы"),
        ("позвоните на +7 927 555 12 34", "Пионы"),
        ("50% предоплата?", "Пионы"),
        ("скидка 10% действует?", "Эксплорер"),
        ("2000 рублей", "Эксплорер"),
        ("Хочу букет до 3000 руб на завтра", "Красные розы Эксплорер"),
        ("Бюджет до 10т.р", "Пионы"),
        ("в пределах 5тыс", "Синие розы"),
        ("Сегодня вечером 5-10 тыс", "Пионовидные розы"),
        ("около 1000-1500", "Пионы"),
        ("дом 15", "Эксплорер"),
        ("квартира 25", "Эксплорер"),
        ("подъезд 3 этаж 9", "Пионы"),
        ("3 букета", "Пионы"),
    ]
    for txt, title in cases:
        qs = calc.extract_quotes_from_text(txt, listing_title=title)
        assert qs == [], f"Unexpected quotes for {txt!r}: {qs}"


def test_bug01_address_plus_real_flower_parses_only_the_flower(calc: BouquetCalculator):
    q_blue = calc.extract_quotes_from_text("на 27 число 3 синие розы", listing_title="Синие розы предзаказ НГ")
    assert [(q.flower_key, q.requested_count) for q in q_blue] == [("blue_rose", 3)]

    q_white = calc.extract_quotes_from_text(
        "Адмирала Нахимова 125, кв 15, букет белых роз 15 штук",
        listing_title="Свежий белый букет",
    )
    assert [(q.flower_key, q.requested_count) for q in q_white] == [("candlelight", 15)]

    q_bord = calc.extract_quotes_from_text("15 бордовых роз", listing_title="Монобукет синих роз")
    assert [(q.flower_key, q.requested_count) for q in q_bord] == [("explorer", 15)]

    q_two = calc.extract_quotes_from_text("2 букета по 7 роз Эксплорер", listing_title="Эксплорер")
    assert [(q.flower_key, q.requested_count) for q in q_two] == [("explorer", 14)]


def test_bug06_extract_budget_rub_colloquial_formats(calc: BouquetCalculator):
    assert calc.extract_budget_rub("в пределах 5тыс") == 5000
    assert calc.extract_budget_rub("Сегодня вечером 5-10 тыс") == 10000
    assert calc.extract_budget_rub("Бюджет до 10т.р") == 10000
    assert calc.extract_budget_rub("около 1000-1500") == 1500
    assert calc.extract_budget_rub("До 3000 руб") == 3000
    assert calc.extract_budget_rub("до 5к") == 5000


def test_bug19_no_packaging_flag_omits_300_rub_fee(calc: BouquetCalculator):
    qs = calc.extract_quotes_from_text("3 синие розы без упаковки самовывоз", listing_title="Синие розы предзаказ НГ")
    assert len(qs) == 1
    assert qs[0].flower_key == "blue_rose"
    # Pre-order 3 * 399 = 1197 * 1.05 = 1256.85 -> 1260 RUB (NO +300 packaging!)
    assert qs[0].primary.wrapped_bouquet_rub == 1260
    assert "упаковка" not in qs[0].prompt_instruction.lower() or "без упаковки" in qs[0].prompt_instruction.lower()


def test_bug02_bug04_remote_delivery_with_agreed_price_and_even_50_discount(calc: BouquetCalculator):
    d_note = calc.build_delivery_instruction("в Трусово доставка сколько выйдет?", agreed_price_rub=8550, is_repeat_order=False)
    assert "300" in d_note
    assert "800" not in d_note

    d_low = calc.build_delivery_instruction("в Трусово доставка сколько выйдет?", agreed_price_rub=2500, is_repeat_order=False)
    assert "800" in d_low

    q50 = calc.quote("эксплорер 60 см", count=50, district_text="в Бабаевского")
    assert q50 is not None
    # Retail 50*300+300=15300 * 1.05 = 16065 -> 16070; -10% = 14463 -> 14460; +300 remote = 14760
    assert q50.discounted_10pct_rub == 14460
    assert "14760" in q50.prompt_instruction or "14 760" in q50.prompt_instruction


def test_bug13_catalog_never_returns_chrysanthemums_for_roses():
    cat = BouquetCatalog.from_json(CATALOG_JSON, Path(__file__).resolve().parents[1] / "bouquet_photos")
    for q in ("синие розы", "15 бордовых роз", "белые розы", "розы эксплорер"):
        res = cat.match(q, target_budget_rub=7500)
        for item in res:
            hay = f"{item.title} {item.composition}".lower()
            assert "роз" in hay, f"Query {q!r} returned non-rose item: {item.title} ({item.composition})"


def test_bug15_sanitizer_antiban_grammar_and_sad_context():
    assert "79895357802" not in sanitize_outgoing_reply("Переведите на 79895357802", already_greeted=True, allow_sbp_phone=False)
    assert "927" not in sanitize_outgoing_reply("Скидывайте на +7-927-111-22-33", already_greeted=True, allow_sbp_phone=False)
    assert "rossa-flowers.ru" not in sanitize_outgoing_reply("Напишите на rossa-flowers.ru", already_greeted=True, allow_sbp_phone=False)
    assert "тг" not in sanitize_outgoing_reply("Пишите в тг или в ватс апп", already_greeted=True, allow_sbp_phone=False).lower()
    assert "whats-app" not in sanitize_outgoing_reply("Напишите на Whats-App", already_greeted=True, allow_sbp_phone=False).lower()

    g1 = sanitize_outgoing_reply("Конечно! 25 роз — 7 370 ₽. В цену включена доставка", already_greeted=False)
    assert ".," not in g1
    assert "включена" not in g1.lower()
    assert "в подарок" in g1.lower()

    g2 = sanitize_outgoing_reply("В стоимость уже включены упаковка, открытка и доставка!", already_greeted=False)
    assert not g2.startswith(",")
    assert "в подарок" in g2.lower()

    g3 = sanitize_outgoing_reply("Забирайте за 7 370 ₽. Включена ли доставка? Да!", already_greeted=False)
    assert "включен" not in g3.lower()

    assert "роскошн" not in sanitize_outgoing_reply("Соберём роскошный букет!", already_greeted=True).lower()
    assert "пышненьк" not in sanitize_outgoing_reply("Букет пышненький и свеженький)", already_greeted=True).lower()

    sad = sanitize_outgoing_reply("Поняла вас, очень хорошая идея)", already_greeted=True, sad_context=True)
    assert ")" not in sad


def test_bug05_secateurs_inserted_before_trailing_question_without_double_bracket(tmp_path: Path):
    class FakeAvito:
        def send_text(self, c, t): return "b1"
        def send_image(self, c, p): return "i1"

    class FakeCrm:
        def __init__(self): self.escs = []; self.ords = []
        def send_escalation(self, **kw): self.escs.append(kw)
        def send_order_card(self, **kw): self.ords.append(kw)

    class StubBrain:
        def decide(self, **kw):
            return AgentDecision(action="reply", reply_text="51 роза Ред Монстер со скидкой 10% — 16 430 ₽) Подскажите, на когда нужен букет?")

    store = SessionStore(tmp_path / "s.db")
    orch = FloristOrchestrator(
        store=store,
        calculator=BouquetCalculator.from_yaml(PRICING_YAML),
        brain=StubBrain(),
        avito=FakeAvito(),
        crm=FakeCrm(),
        shop_user_id=SHOP_UID,
    )
    raw = [{"id": "u1", "author_id": 100, "type": "text", "created": 1_766_800_000, "content": {"text": "51 роза Ред Монстер"}}]
    res = orch.process_chat(chat_id="c1", customer_name="Аня", listing=ListingContext(title="Розы"), raw_messages=raw, now_ts=1_766_800_005)
    assert "? —" not in res.reply_text
    assert res.reply_text.count(")") <= 1
    assert "секатор" in res.reply_text.lower()
    assert res.reply_text.endswith("?")


def test_bug16_send_failed_escalated_pauses_chat_to_stop_20s_spam(tmp_path: Path):
    class FailAvito:
        def send_text(self, c, t): raise AvitoApiError(402, "No API plan")
        def send_image(self, c, p): raise AvitoApiError(402, "No API plan")

    class FakeCrm:
        def __init__(self): self.escs = []
        def send_escalation(self, **kw): self.escs.append(kw)
        def send_order_card(self, **kw): pass

    class StubBrain:
        def decide(self, **kw):
            return AgentDecision(action="reply", reply_text="7 530 ₽")

    store = SessionStore(tmp_path / "s.db")
    orch = FloristOrchestrator(store=store, calculator=BouquetCalculator.from_yaml(PRICING_YAML), brain=StubBrain(), avito=FailAvito(), crm=FakeCrm(), shop_user_id=SHOP_UID)
    raw = [{"id": "u1", "author_id": 100, "type": "text", "created": 1_766_800_000, "content": {"text": "Сколько 25 Эксплорер?"}}]
    res1 = orch.process_chat(chat_id="c402", customer_name="Олег", listing=ListingContext(title="Эксплорер"), raw_messages=raw, now_ts=1_766_800_005)
    assert res1.status == "send_failed_escalated"
    assert store.is_paused_for_human("c402", now_ts=1_766_800_025) is True


def test_bug17_memory_largest_image_order_and_listing_switch_reset(tmp_path: Path):
    store = SessionStore(tmp_path / "m.db")
    store.ensure_session("c_mem", customer_name="Юля", listing=ListingContext(item_id=111, title="Розы"))
    store.save_deal_state("c_mem", DealState(bouquet_summary="15 роз", agreed_price_rub=5040, is_repeat_customer=True))

    # Switching to another listing item_id resets old bouquet/price while keeping repeat customer flag
    store.ensure_session("c_mem", customer_name="Юля", listing=ListingContext(item_id=222, title="Пионы"))
    ds = store.get_deal_state("c_mem")
    assert ds.agreed_price_rub is None
    assert ds.bouquet_summary == ""
    assert ds.is_repeat_customer is True

    raw = [
        {"id": "img1", "author_id": 100, "type": "image", "created": 1000, "content": {"image": {"sizes": {"150x110": "https://img/small.jpg", "1280x960": "https://img/big.jpg", "640x480": "https://img/mid.jpg"}}}},
        {"id": "loc1", "author_id": 100, "type": "location", "created": 1000, "content": {}},
    ]
    store.ingest_avito_messages("c_mem", raw, shop_user_id=SHOP_UID, now_ts=1010)
    msgs = store.get_recent_messages("c_mem")
    assert msgs[0].image_urls == ["https://img/big.jpg"]
    assert "геолокация" in msgs[1].text.lower()


def test_bug07_qual_rule_not_repeated_when_bot_already_asked():
    from rossa_florist.domain import ChatMessage

    brain = FloristBrain(api_keys=["dummy"])
    prompt = brain.build_system_prompt(
        customer_name="Иван",
        listing=ListingContext(title="Розы"),
        deal=DealState(),
        history=[ChatMessage(msg_id="b1", role="florist", text="Подскажите, на какой бюджет примерно рассчитываете и на когда нужен букет?")],
        quotes=[],
        catalog_matches=None,
        allow_photo_attach=False,
        already_greeted=True,
        doubt_flag=False,
        now_str="27.12.2026 14:00",
        is_open_now=True,
    )
    assert "паттерн первого касания" not in prompt.lower()
