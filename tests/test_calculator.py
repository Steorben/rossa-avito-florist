from pathlib import Path
import pytest

from rossa_florist.calculator import BouquetCalculator

PRICING_YAML = Path(__file__).resolve().parents[1] / "config" / "pricing.yaml"


@pytest.fixture()
def calc() -> BouquetCalculator:
    return BouquetCalculator.from_yaml(PRICING_YAML)


def test_25_explorer_and_25_candlelight_exact_bundle_prices(calc: BouquetCalculator):
    q_exp = calc.quote("роза эксплорер", count=25)
    assert q_exp is not None
    assert q_exp.primary.wrapped_bouquet_rub == 7175
    assert q_exp.primary.includes_free_gift_bundle is True
    assert q_exp.primary.delivery_fee_rub == 0
    assert "275" not in q_exp.prompt_instruction  # never leak unit discount or +300 formula

    q_can = calc.quote("кэндилайт", count=25)
    assert q_can is not None
    assert q_can.primary.wrapped_bouquet_rub == 7800
    assert q_can.primary.includes_free_gift_bundle is True


def test_even_26_explorer_has_no_price_inversion(calc: BouquetCalculator):
    """Regression for old bug where 25 Explorer (8250) cost MORE than 27 Explorer (7725)."""
    q = calc.quote("эксплорер", count=26)
    assert q is not None
    assert q.is_even_request is True
    assert q.primary.wrapped_bouquet_rub == 7450  # exact symbolic 26
    by_cnt = {opt.stem_count: opt.wrapped_bouquet_rub for opt in q.odd_alternatives}
    assert by_cnt[25] == 7175
    assert by_cnt[27] == 7725
    assert by_cnt[25] < q.primary.wrapped_bouquet_rub < by_cnt[27]


def test_15_explorer_and_small_7_explorer_delivery_thresholds(calc: BouquetCalculator):
    q15 = calc.quote("красные розы эксплорер", count=15)
    assert q15 is not None
    assert q15.primary.wrapped_bouquet_rub == 4800
    assert q15.primary.delivery_fee_rub == 0
    assert q15.primary.includes_free_gift_bundle is True

    q7_city = calc.quote("эксплорер", count=7)
    assert q7_city is not None
    assert q7_city.primary.wrapped_bouquet_rub == 2400
    assert q7_city.primary.delivery_fee_rub == 500
    assert q7_city.primary.total_with_delivery_rub == 2900
    assert q7_city.primary.includes_free_gift_bundle is False

    q7_remote = calc.quote("эксплорер", count=7, district_text="в Трусово")
    assert q7_remote is not None
    assert q7_remote.is_remote_district is True
    assert q7_remote.primary.delivery_fee_rub == 800
    assert q7_remote.primary.total_with_delivery_rub == 3200


def test_mandarin_and_red_monster_with_remote_district(calc: BouquetCalculator):
    q_mand_11 = calc.quote("мандарин экспрешн", count=11, district_text="Трусово")
    assert q_mand_11 is not None
    assert q_mand_11.primary.wrapped_bouquet_rub == 3875
    assert q_mand_11.primary.delivery_fee_rub == 300
    assert q_mand_11.primary.total_with_delivery_rub == 4175

    q_mand_25 = calc.quote("мандарин экспрешн", count=25, district_text="Трусово")
    assert q_mand_25 is not None
    assert q_mand_25.primary.wrapped_bouquet_rub == 8425
    assert q_mand_25.primary.total_with_delivery_rub == 8725

    q_rm_25 = calc.quote("ред монстер", count=25)
    assert q_rm_25 is not None
    assert q_rm_25.primary.wrapped_bouquet_rub == 8675


def test_peonies_750_strictly_no_volume_discount_and_not_confused_with_peony_roses(calc: BouquetCalculator):
    q7 = calc.quote("розовые пионы", count=7)
    assert q7 is not None
    assert q7.flower_key == "peony"
    assert q7.primary.wrapped_bouquet_rub == 5550

    q15 = calc.quote("пионы", count=15)
    assert q15 is not None
    assert q15.primary.wrapped_bouquet_rub == 11550

    q_spray = calc.quote("пионовидные розы кустовые", count=7)
    assert q_spray is not None
    assert q_spray.flower_key == "spray_rose_peony"


def test_blue_roses_today_vs_preorder_rules(calc: BouquetCalculator):
    q51_pre = calc.quote("синие розы", count=51, is_preorder=True)
    assert q51_pre is not None
    assert q51_pre.requires_manager_quote is False
    assert q51_pre.primary.wrapped_bouquet_rub == 16620

    q51_today = calc.quote("синие розы", count=51, is_preorder=False)
    assert q51_today is not None
    assert q51_today.requires_manager_quote is True

    q31_pre = calc.quote("синие розы", count=31, is_preorder=True)
    assert q31_pre is not None
    assert q31_pre.primary.wrapped_bouquet_rub == 11615
    assert q31_pre.requires_manager_quote is True  # any discount/volume question <51 needs manager confirmation


def test_extract_two_varieties_in_one_message_ignores_conflicting_listing_title(calc: BouquetCalculator):
    quotes = calc.extract_quotes_from_text(
        "Добрый день! Сколько выйдут 25 роз Ред Монстер и 25 роз Эксплорер?",
        listing_title="Розы Ред Монстер красные пионовидные Эквадор",
    )
    by_key = {q.flower_key: q.primary.wrapped_bouquet_rub for q in quotes}
    assert by_key == {"red_monster": 8675, "explorer": 7175}


def test_nobilis_branch_1000_vs_ny_composition_2500(calc: BouquetCalculator):
    q_branch = calc.quote("3 ветки нобилиса", count=3)
    assert q_branch is not None
    assert q_branch.flower_key == "nobilis_branch"
    assert q_branch.primary.ribbon_only_rub == 3000
    assert q_branch.primary.wrapped_bouquet_rub == 3300

    q_comp = calc.quote("новогодняя композиция из нобилиса", count=1)
    assert q_comp is not None
    assert q_comp.flower_key == "ny_nobilis"
    assert q_comp.primary.wrapped_bouquet_rub == 2500


