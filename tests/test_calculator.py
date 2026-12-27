from pathlib import Path
import pytest

from rossa_florist.calculator import BouquetCalculator

PRICING_YAML = Path(__file__).resolve().parents[1] / "config" / "pricing.yaml"


@pytest.fixture()
def calc() -> BouquetCalculator:
    return BouquetCalculator.from_yaml(PRICING_YAML)


def test_25_explorer_and_25_candlelight_with_5pct_bouquet_markup_and_gift_wording(calc: BouquetCalculator):
    # 25 Explorer (60 cm): (25 * 275 + 300) * 1.05 = 7175 * 1.05 = 7533.75 -> 7530 RUB
    q_exp = calc.quote("роза эксплорер", count=25)
    assert q_exp is not None
    assert q_exp.in_stock is True
    assert q_exp.primary.wrapped_bouquet_rub == 7530
    assert q_exp.primary.includes_free_gift_bundle is True
    assert q_exp.primary.delivery_fee_rub == 0
    assert "275" not in q_exp.prompt_instruction
    assert "в подарок" in q_exp.prompt_instruction
    assert "включен" not in q_exp.prompt_instruction.lower()

    # 25 Candlelight (60 cm): (25 * 300 + 300) * 1.05 = 7800 * 1.05 = 8190 RUB
    q_can = calc.quote("кэндилайт", count=25)
    assert q_can is not None
    assert q_can.primary.wrapped_bouquet_rub == 8190
    assert q_can.primary.includes_free_gift_bundle is True


def test_even_26_explorer_has_no_price_inversion(calc: BouquetCalculator):
    q = calc.quote("эксплорер", count=26)
    assert q is not None
    assert q.is_even_request is True
    assert q.primary.wrapped_bouquet_rub == 7820
    by_cnt = {opt.stem_count: opt.wrapped_bouquet_rub for opt in q.odd_alternatives}
    assert by_cnt[25] == 7530
    assert by_cnt[27] == 8110
    assert by_cnt[25] < q.primary.wrapped_bouquet_rub < by_cnt[27]


def test_height_variants_for_explorer_mandarin_and_candlelight(calc: BouquetCalculator):
    # Explorer: 50 cm = 275, 60 cm = 300, 70 cm = 325
    assert calc.quote("эксплорер 50 см", count=15).primary.wrapped_bouquet_rub == 4650
    assert calc.quote("эксплорер 60 см", count=15).primary.wrapped_bouquet_rub == 5040
    assert calc.quote("эксплорер 70 см", count=15).primary.wrapped_bouquet_rub == 5430

    # Mandarin X-Pression: 50 cm = 250, 60 cm = 325, 70 cm = 350
    assert calc.quote("мандарин экспрешн 50 см", count=15).primary.wrapped_bouquet_rub == 4250
    assert calc.quote("мандарин экспрешн 60 см", count=15).primary.wrapped_bouquet_rub == 5430
    assert calc.quote("мандарин экспрешн 70 см", count=15).primary.wrapped_bouquet_rub == 5830

    # Candlelight: 60 cm = 320, 70 cm = 350
    assert calc.quote("кэндилайт 60 см", count=11).primary.wrapped_bouquet_rub == 4010
    assert calc.quote("кэндилайт 70 см", count=11).primary.wrapped_bouquet_rub == 4360


def test_first_order_3500_vs_repeat_order_4500_free_delivery_threshold(calc: BouquetCalculator):
    # 11 Candlelight 60 cm = 4010 RUB -> >= 3500 (free on 1st order), < 4500 (+500 RUB on repeat order)
    q_first = calc.quote("кэндилайт 60 см", count=11, is_repeat_order=False)
    assert q_first.primary.wrapped_bouquet_rub == 4010
    assert q_first.primary.includes_free_gift_bundle is True
    assert q_first.primary.delivery_fee_rub == 0
    assert q_first.primary.total_with_delivery_rub == 4010

    q_repeat = calc.quote("кэндилайт 60 см", count=11, is_repeat_order=True)
    assert q_repeat.primary.wrapped_bouquet_rub == 4010
    assert q_repeat.primary.includes_free_gift_bundle is False
    assert q_repeat.primary.delivery_fee_rub == 500
    assert q_repeat.primary.total_with_delivery_rub == 4510

    # Below 3500 on 1st order: 7 Explorer 60 cm = (7*300+300)*1.05 = 2520 RUB
    q7_city = calc.quote("эксплорер", count=7)
    assert q7_city.primary.wrapped_bouquet_rub == 2520
    assert q7_city.primary.delivery_fee_rub == 500
    assert q7_city.primary.total_with_delivery_rub == 3020
    assert "в подарок" in q7_city.prompt_instruction
    assert "включая" not in q7_city.prompt_instruction.lower()

    q7_remote = calc.quote("эксплорер", count=7, district_text="в Трусово")
    assert q7_remote.is_remote_district is True
    assert q7_remote.primary.delivery_fee_rub == 800
    assert q7_remote.primary.total_with_delivery_rub == 3320


def test_new_flower_varieties_and_bigudi_out_of_stock(calc: BouquetCalculator):
    # Groove = 500, Bombastic/Juliet = 500, Silva Pink = 500
    assert calc.quote("кустовая роза грув", count=7).primary.wrapped_bouquet_rub == 3990
    assert calc.quote("бомбастик", count=7).primary.wrapped_bouquet_rub == 3990
    assert calc.quote("джульетта", count=7).primary.wrapped_bouquet_rub == 3990
    assert calc.quote("сильва пинк", count=9).primary.wrapped_bouquet_rub == 5040

    # Country Blues = 320, Pink Floyd = 325, Eustoma = 350, Altai = 320, Single Chrysanthemum = 350, Cotton = 100
    assert calc.quote("кантри блю", count=11).primary.wrapped_bouquet_rub == 4010
    assert calc.quote("пинк флойд", count=11).primary.wrapped_bouquet_rub == 4070
    assert calc.quote("эустома", count=9).primary.wrapped_bouquet_rub == 3620
    assert calc.quote("хризантема кустовая алтай", count=9).primary.wrapped_bouquet_rub == 3340
    assert calc.quote("одноголовая хризантема", count=9).primary.wrapped_bouquet_rub == 3620
    assert calc.quote("хлопок", count=5).primary.ribbon_only_rub == 500

    # Bigudi is OUT OF STOCK
    q_bigudi = calc.quote("9 хризантем бигуди", count=9)
    assert q_bigudi is not None
    assert q_bigudi.in_stock is False
    assert "нет в наличии" in q_bigudi.prompt_instruction.lower()


def test_peonies_750_and_blue_roses_and_nobilis(calc: BouquetCalculator):
    # 7 peonies: (7 * 750 + 300) * 1.05 = 5550 * 1.05 = 5827.5 -> 5830 RUB
    q7 = calc.quote("розовые пионы", count=7)
    assert q7.flower_key == "peony"
    assert q7.primary.wrapped_bouquet_rub == 5830


def test_blue_and_sky_blue_peonies_800_do_not_break_regular_peonies(calc: BouquetCalculator):
    # 7 blue peonies: (7 * 800 + 300) * 1.05 = 5900 * 1.05 = 6195 -> 6200 RUB
    q_blue = calc.quote("синие пионы", count=7)
    assert q_blue is not None
    assert q_blue.flower_key == "blue_peony"
    assert q_blue.primary.wrapped_bouquet_rub == 6200

    # 25 sky-blue peonies: big bouquet discount (10%) and secateurs gift (>= 6500 RUB)
    q_sky = calc.quote("голубые пионы", count=25)
    assert q_sky is not None
    assert q_sky.flower_key == "blue_peony"
    assert "10%" in q_sky.prompt_instruction
    assert "секатор" in q_sky.prompt_instruction.lower()

    # Regular peonies must stay at 750 RUB/stem
    q_reg = calc.quote("розовые пионы", count=7)
    assert q_reg is not None
    assert q_reg.flower_key == "peony"
    assert q_reg.primary.wrapped_bouquet_rub == 5830

    # 51 blue roses NY pre-order: (51 * 320 + 300) * 1.05 = 16620 * 1.05 = 17451 -> 17450 RUB
    q51_pre = calc.quote("синие розы", count=51, is_preorder=True)
    assert q51_pre.requires_manager_quote is False
    assert q51_pre.primary.wrapped_bouquet_rub == 17450

    q51_today = calc.quote("синие розы", count=51, is_preorder=False)
    assert q51_today.requires_manager_quote is True

    # Nobilis branch (1000 RUB/branch) vs fixed NY composition (2500 RUB, no extra markup)
    q_branch = calc.quote("3 ветки нобилиса", count=3)
    assert q_branch.flower_key == "nobilis_branch"
    assert q_branch.primary.ribbon_only_rub == 3000
    assert q_branch.primary.wrapped_bouquet_rub == 3470

    q_comp = calc.quote("новогодняя композиция из нобилиса", count=1)
    assert q_comp.flower_key == "ny_nobilis"
    assert q_comp.primary.wrapped_bouquet_rub == 2500


def test_extract_two_varieties_in_one_message_ignores_conflicting_listing_title(calc: BouquetCalculator):
    quotes = calc.extract_quotes_from_text(
        "Добрый день! Сколько выйдут 25 роз Ред Монстер и 25 роз Эксплорер?",
        listing_title="Розы Ред Монстер красные пионовидные Эквадор",
    )
    by_key = {q.flower_key: q.primary.wrapped_bouquet_rub for q in quotes}
    # 25 Red Monster: (25 * 335 + 300) * 1.05 = 8675 * 1.05 = 9108.75 -> 9110
    # 25 Explorer: (25 * 275 + 300) * 1.05 = 7175 * 1.05 = 7533.75 -> 7530
    assert by_key == {"red_monster": 9110, "explorer": 7530}


def test_extract_two_heights_for_same_flower_in_one_message(calc: BouquetCalculator):
    """Regression: '11 роз Мандарин Экспрешн 50 см и 11 шт 70 см' used to collapse both to 50 cm."""
    quotes = calc.extract_quotes_from_text(
        "Привет, уже заказывал у вас! Сколько 11 роз Мандарин Экспрешн 50 см и 11 шт 70 см? Доставка бесплатная?",
        listing_title="Розы Мандарин Экспрешн пионовидные Эквадор",
        is_repeat_order=True,
    )
    by_h = {q.height_cm: (q.primary.wrapped_bouquet_rub, q.primary.delivery_fee_rub) for q in quotes if q.flower_key == "mandarin"}
    # 11 * 250 + 300 = 3050 * 1.05 = 3202.5 -> 3200 (+500 repeat delivery)
    # 11 * 350 + 300 = 4150 * 1.05 = 4357.5 -> 4360 (+500 repeat delivery because repeat threshold is 4500!)
    assert by_h == {50: (3200, 500), 70: (4360, 500)}


def test_extract_nobilis_branches_and_uncounted_ny_composition(calc: BouquetCalculator):
    """Regression: standalone 'готовая новогодняя композиция' without '1 шт' should also yield 2500 RUB."""
    quotes = calc.extract_quotes_from_text(
        "Здравствуйте! Сколько стоят 3 ветки нобилиса отдельно и сколько готовая новогодняя композиция?",
        listing_title="Новогодняя композиция из нобилиса в коробке",
    )
    by_key = {q.flower_key: q.primary.wrapped_bouquet_rub for q in quotes}
    assert by_key == {"nobilis_branch": 3470, "ny_nobilis": 2500}


def test_bare_followup_51_keeps_conversation_flower_over_peony_listing_title(calc: BouquetCalculator):
    """Regression from live test chat: listing was 'Пионы по 750', user discussed roses, then wrote '51'."""
    quotes = calc.extract_quotes_from_text(
        "51",
        listing_title="Пионы по 750 21/31/51 доставка Астрахань",
        history_text="Здравствуйте! Сколько стоят 25 роз Ред Монстер? | 25 роз Ред Монстер — 9 110 ₽",
    )
    assert len(quotes) == 1
    assert quotes[0].flower_key == "red_monster"
    assert quotes[0].requested_count == 51
    assert "скидк" in quotes[0].prompt_instruction.lower()
    assert "10%" in quotes[0].prompt_instruction


def test_bare_followup_51_uses_active_deal_summary_and_keeps_blue_roses_and_explorer(calc: BouquetCalculator):
    q_exp = calc.extract_quotes_from_text(
        "а 51?",
        listing_title="Пионы по 750 21/31/51 доставка Астрахань",
        active_flower_hint="Букет из 25 роз Эксплорер 60 см",
    )
    assert len(q_exp) == 1
    assert q_exp[0].flower_key == "explorer"
    assert q_exp[0].requested_count == 51
    # 51 Explorer 60 cm volume tier: (51 * 275 + 300) * 1.05 = 15041.25 -> 15040 RUB
    # Retail 10% off: (51 * 300 + 300) * 1.05 * 0.90 = 16380 * 0.90 = 14742 -> 14740 RUB (even better!)
    assert "14740" in q_exp[0].prompt_instruction or "14 740" in q_exp[0].prompt_instruction

    q_bigudi = calc.extract_quotes_from_text(
        "а 51 тогда",
        listing_title="Пионы по 750",
        history_text="Есть хризантемы Бигуди? | К сожалению, хризантем Бигуди сейчас нет в наличии",
    )
    assert len(q_bigudi) == 1
    assert q_bigudi[0].flower_key == "chrysanthemum_bigudi"
    assert q_bigudi[0].in_stock is False


def test_followup_height_change_keeps_active_flower_and_history_overrides_listing(calc: BouquetCalculator):
    quotes = calc.extract_quotes_from_text(
        "а 25 шт 70 см?",
        listing_title="Пионы по 750",
        history_text="Сколько 15 роз Мандарин Экспрешн 50 см? | 4 250 ₽",
    )
    assert len(quotes) == 1
    assert quotes[0].flower_key == "mandarin"
    assert quotes[0].height_cm == 70
    assert quotes[0].requested_count == 25
    assert "10%" in quotes[0].prompt_instruction


def test_peony_no_discount_below_25_and_10pct_from_25(calc: BouquetCalculator):
    q15 = calc.quote("пионы", count=15)
    assert q15 is not None
    assert q15.discounted_10pct_rub is None
    assert "без скидок" in q15.prompt_instruction.lower()

    q25 = calc.quote("пионы", count=25)
    assert q25 is not None
    assert q25.flower_key == "peony"
    assert q25.primary.wrapped_bouquet_rub == 20000  # (25 * 750 + 300) * 1.05 = 20002.5 -> 20000
    assert q25.discounted_10pct_rub == 18000  # 20000 * 0.90
    assert "18000" in q25.prompt_instruction or "18 000" in q25.prompt_instruction
    assert "10%" in q25.prompt_instruction


def test_extract_budget_rub_parses_common_formats_and_ignores_stem_counts(calc: BouquetCalculator):
    assert calc.extract_budget_rub("До 5000 руб, на завтра к вечеру") == 5000
    assert calc.extract_budget_rub("бюджет 3 500 ₽") == 3500
    assert calc.extract_budget_rub("в районе 5к") == 5000
    assert calc.extract_budget_rub("на 6,5 тыс") == 6500
    assert calc.extract_budget_rub("Сколько 51 роза Эксплорер?") is None
    assert calc.extract_budget_rub("25 роз 70 см на 24 января") is None


def test_budget_5000_upsell_offers_in_budget_and_discounted_6000_7500_bigger_volume(calc: BouquetCalculator):
    instr = calc.build_budget_upsell_instruction(5000, flower_query="роза эксплорер")
    assert instr != ""
    # In-budget Explorer 60 cm: 15 stems = 5040 RUB (or 13 = 4410); upsell: 25 stems with 10% off = 7370 RUB (within 6000..7500!)
    assert "15" in instr
    assert "25" in instr
    assert "7370" in instr
    assert "10%" in instr
    assert "пышнее" in instr.lower() or "больш" in instr.lower()

    # Peony under 25 stays without 10% discount even in upsell
    instr_p = calc.build_budget_upsell_instruction(5000, flower_query="пионы")
    assert "10%" not in instr_p


def test_secateurs_and_extra_care_gift_bonus_from_6500_rub(calc: BouquetCalculator):
    q_below = calc.quote("эксплорер 60 см", count=15)  # 5040 RUB
    assert q_below is not None
    assert "секатор" not in q_below.prompt_instruction.lower()

    q_above = calc.quote("эксплорер 60 см", count=25)  # 7530 RUB
    assert q_above is not None
    assert "секатор" in q_above.prompt_instruction.lower()
    assert "доп" in q_above.prompt_instruction.lower()

    upsell = calc.build_budget_upsell_instruction(5000, flower_query="роза эксплорер")
    assert "секатор" in upsell.lower()
    assert "доп" in upsell.lower()




def test_25_red_monster_and_51_blue_roses_offer_10pct_discount_rule(calc: BouquetCalculator):
    q_rm = calc.quote("ред монстер", count=25)
    assert q_rm is not None
    # Retail wrapped = (25 * 335 + 300) * 1.05 = 9108.75 -> 9110
    # 10% off = 9110 * 0.90 = 8199 -> 8200
    assert q_rm.primary.wrapped_bouquet_rub == 9110
    assert q_rm.discounted_10pct_rub == 8200
    assert "8200" in q_rm.prompt_instruction or "8 200" in q_rm.prompt_instruction
    assert "10%" in q_rm.prompt_instruction


