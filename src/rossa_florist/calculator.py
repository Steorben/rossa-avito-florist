from __future__ import annotations

from pathlib import Path
import re
from typing import Any
import yaml

from rossa_florist.domain import PriceOption, PriceQuote

HEIGHT_CM_RE = re.compile(r"\b(50|60|70)\s*(?:см|cm)\b", re.I)

NO_PACK_RE = re.compile(
    r"(?:без\s+упаковк|чисто\s+(?:розы|цветы|пионы|хризантем)|под\s+(?:атласную\s+)?лент|только\s+(?:цветы|стебл|розы))",
    re.I,
)

# Budget extraction: supports "до 3000 руб", "в пределах 5тыс", "5-10 тыс", "до 10т.р", "около 1000-1500", "5к"
_BUDGET_RANGE_K_RE = re.compile(r"\b\d{1,2}\s*[-–]\s*(\d{1,2}(?:[.,]\d)?)\s*(?:к\b|k\b|тыс\.?|т\.?\s*р\.?)", re.I)
_BUDGET_RANGE_RUB_RE = re.compile(r"\b\d{4,6}\s*[-–]\s*(\d{4,6})(?:\s*(?:₽|руб\w*|р\.?(?!\w)))?", re.I)
_BUDGET_SINGLE_K_RE = re.compile(
    r"(?:бюджет\w*|до|на|в\s+районе|в\s+пределах|около|рассчитыва\w+\s+на|уложиться\s+в)?\s*"
    r"(\d{1,2}(?:[.,]\d)?)\s*(?:к\b|k\b|тыс\.?(?:\s*руб\w*)?|т\.?\s*р\.?)",
    re.I,
)
_BUDGET_SINGLE_RUB_RE = re.compile(
    r"(?:бюджет\w*|до|на|в\s+районе|в\s+пределах|около|рассчитыва\w+\s+на|уложиться\s+в)\s*"
    r"(\d{1,3}(?:[\s\u00a0]\d{3})+|\d{4,6})(?:\s*(?:₽|руб\w*|р\.?(?!\w)))?|"
    r"(?<!\d)(\d{1,3}(?:[\s\u00a0]\d{3})+|\d{4,6})\s*(?:₽|руб\w*|р\.?(?!\w))",
    re.I,
)

# Pre-strip noise numbers so times, phones, percentages, prices, dates, and addresses never turn into flowers
_NOISE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:\+7|8)[\s\-()]*\d{3}[\s\-()]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}"),
    re.compile(r"\b\d{1,2}:\d{2}\b"),
    re.compile(r"\b\d{1,3}(?:[.,]\d+)?\s*%"),
    re.compile(r"\b\d{1,2}\s*[-–]\s*\d{1,2}\s*(?:к\b|k\b|тыс\.?|т\.?\s*р\.?)", re.I),
    re.compile(r"\b\d{4,6}\s*[-–]\s*\d{4,6}(?:\s*(?:₽|руб\w*|р\.?(?!\w)))?", re.I),
    re.compile(r"\b\d[\d\s\u00a0]*(?:[.,]\d+)?\s*(?:₽|руб\w*|р\.?(?!\w)|т\.?\s*р\.?|тыс\.?|к\b|k\b)", re.I),
    re.compile(
        r"\b\d{1,2}\s*(?:числ\w*|январ\w*|феврал\w*|март\w*|апрел\w*|ма[йя]|июн\w*|июл\w*|август\w*|сентябр\w*|октябр\w*|ноябр\w*|декабр\w*)\b",
        re.I,
    ),
    re.compile(
        r"\b(?:ул\.?|улица|пр-?кт|проспект|пер\.?|переулок|бульвар|шоссе|наб\.?|пл\.?)\s+[а-яёa-z\-]+(?:\s+[а-яёa-z\-]+)?\s*,?\s*\d{1,4}[а-яёa-z]?(?:\s*/\s*\d{1,3})?",
        re.I,
    ),
    re.compile(
        r"\b(?:адрес\s+)?(?:декабристов|южная|автомобильн\w*|бумажников|урицкого|нахимова|адмирала\s+нахимова|кубанск\w*|ленина|кирова|савушкина|богдана\s+хмельницкого|бабаевск\w*|солянк\w*)\s*,?\s*\d{1,4}[а-яёa-z]?",
        re.I,
    ),
    re.compile(
        r"\b(?:дом|д\.?|корпус|корп\.?|квартира|кв\.?|подъезд|под\.?|этаж|эт\.?|офис|оф\.?|строение|стр\.?|мкр\.?|мкрн\.?)\s*\d{1,4}[а-яёa-z]?\b",
        re.I,
    ),
    re.compile(r"\b\d{4,}\b"),
)

_MULTI_BOUQUET_RE = re.compile(r"\b(\d{1,2})\s*букет\w*\s+по\s+(\d{1,3})\s*(.*)$", re.I)


def round_half_up_10(value: float) -> int:
    return int((value + 5.0) // 10.0) * 10


def _strip_non_stem_numbers(text: str) -> str:
    cleaned = text or ""
    for pat in _NOISE_PATTERNS:
        cleaned = pat.sub(" ", cleaned)
    return re.sub(r"\s{2,}", " ", cleaned).strip()


class BouquetCalculator:
    """Deep module for deterministic ROSSA bouquet (+5% Avito markup) and delivery pricing."""

    def __init__(self, config: dict[str, Any]) -> None:
        self._cfg = config
        self._shop = config.get("shop", {})
        self._delivery = config.get("delivery", {})
        self._flowers: dict[str, dict[str, Any]] = config.get("flowers", {})
        self._markup_pct = float(self._shop.get("avito_bouquet_markup_pct", 5.0))
        self._big_disc_min_qty = int(self._shop.get("big_bouquet_discount_min_qty", 25))
        self._max_auto_disc_pct = float(self._shop.get("max_auto_discount_pct", 10.0))

    @classmethod
    def from_yaml(cls, path: str | Path) -> BouquetCalculator:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        return cls(data)

    def apply_bouquet_markup(self, raw_bouquet_rub: int, *, enabled: bool = True) -> int:
        if not enabled or self._markup_pct <= 0 or raw_bouquet_rub <= 0:
            return raw_bouquet_rub
        return round_half_up_10(raw_bouquet_rub * (1.0 + self._markup_pct / 100.0))

    def is_remote_district(self, text: str) -> bool:
        low = (text or "").lower()
        return any(kw in low for kw in self._delivery.get("remote_keywords", []))

    def match_flower_key(self, query: str) -> str | None:
        low = (query or "").lower().strip()
        if not low:
            return None
        best_key: str | None = None
        best_len = 0
        for key, spec in self._flowers.items():
            excludes = [e.lower() for e in spec.get("exclude_aliases", [])]
            if any(ex in low for ex in excludes):
                continue
            for alias in spec.get("aliases", []):
                al = alias.lower()
                if al in low and len(al) > best_len:
                    best_key = key
                    best_len = len(al)
        return best_key

    def _resolve_height_cm(self, spec: dict[str, Any], query_text: str) -> int | None:
        heights = spec.get("heights_rub")
        if not isinstance(heights, dict) or not heights:
            return None
        norm_heights = {int(k): int(v) for k, v in heights.items()}
        m = HEIGHT_CM_RE.search(query_text or "")
        if m:
            req_h = int(m.group(1))
            if req_h in norm_heights:
                return req_h
        default_h = spec.get("default_height_cm")
        if default_h is not None and int(default_h) in norm_heights:
            return int(default_h)
        return sorted(norm_heights.keys())[0]

    def _unit_price_for(
        self,
        key: str,
        spec: dict[str, Any],
        count: int,
        *,
        is_preorder: bool,
        height_cm: int | None,
    ) -> tuple[int, bool]:
        if key == "blue_rose":
            for tier in spec.get("preorder_only_volume_tiers", []):
                if is_preorder and count >= int(tier["min_qty"]):
                    return int(tier["unit_rub"]), False
            base = int(spec["preorder_retail_rub"] if is_preorder else spec["retail_rub"])
            needs_mgr = count >= int(spec.get("manager_quote_min_qty", 25))
            return base, needs_mgr

        heights = spec.get("heights_rub")
        if isinstance(heights, dict) and height_cm is not None:
            norm_heights = {int(k): int(v) for k, v in heights.items()}
            unit = norm_heights.get(height_cm, int(spec.get("retail_rub", 0)))
        else:
            unit = int(spec.get("retail_rub", 0))

        if spec.get("allow_volume_discount", True):
            for tier in sorted(spec.get("volume_tiers", []), key=lambda t: int(t["min_qty"])):
                allowed_h = tier.get("only_heights_cm")
                if allowed_h and height_cm is not None and height_cm not in [int(x) for x in allowed_h]:
                    continue
                if count >= int(tier["min_qty"]):
                    unit = int(tier["unit_rub"])
        return unit, False

    def _free_threshold_rub(self, is_repeat_order: bool) -> int:
        if is_repeat_order:
            return int(self._delivery.get("free_repeat_order_threshold_rub", 4500))
        return int(
            self._delivery.get(
                "free_first_order_threshold_rub",
                self._delivery.get("free_threshold_rub", 3500),
            )
        )

    def _discounted_10pct_for(
        self,
        key: str,
        spec: dict[str, Any],
        n: int,
        *,
        is_preorder: bool,
        height_cm: int | None,
        packed: bool,
        current_wrapped: int,
    ) -> int | None:
        if "fixed_item_rub" in spec or n < self._big_disc_min_qty or self._max_auto_disc_pct <= 0:
            return None
        big_disc_allowed = bool(spec.get("allow_volume_discount", True)) or n >= int(
            spec.get("allow_big_bouquet_discount_from_qty", 999999)
        )
        if not big_disc_allowed:
            return None
        pack_fee = int(self._delivery.get("packaging_fee_rub", 300)) if packed else 0
        markup_on = bool(spec.get("apply_bouquet_markup", True))
        if key == "blue_rose":
            retail_unit = int(spec["preorder_retail_rub"] if is_preorder else spec["retail_rub"])
        else:
            heights = spec.get("heights_rub")
            if isinstance(heights, dict) and height_cm is not None:
                retail_unit = {int(k): int(v) for k, v in heights.items()}.get(height_cm, int(spec.get("retail_rub", 0)))
            else:
                retail_unit = int(spec.get("retail_rub", 0))
        retail_wrapped = self.apply_bouquet_markup(n * retail_unit + pack_fee, enabled=markup_on)
        cand_disc = round_half_up_10(retail_wrapped * (1.0 - self._max_auto_disc_pct / 100.0))
        return min(cand_disc, current_wrapped)

    def _build_option(
        self,
        key: str,
        spec: dict[str, Any],
        n: int,
        *,
        is_remote: bool,
        is_preorder: bool,
        is_repeat_order: bool,
        height_cm: int | None,
        packed: bool = True,
    ) -> PriceOption:
        threshold = self._free_threshold_rub(is_repeat_order)
        pack_fee = int(self._delivery.get("packaging_fee_rub", 300)) if packed else 0
        city_fee = int(self._delivery.get("city_fee_below_threshold_rub", 500))
        remote_fee = int(self._delivery.get("remote_surcharge_rub", 300))
        markup_on = bool(spec.get("apply_bouquet_markup", True))

        if "fixed_item_rub" in spec:
            raw_fixed = int(spec["fixed_item_rub"]) * max(1, n)
            fixed_total = self.apply_bouquet_markup(raw_fixed, enabled=markup_on)
            free_bundle = fixed_total >= threshold
            deliv = (0 if free_bundle else city_fee) + (remote_fee if is_remote else 0)
            return PriceOption(
                stem_count=max(1, n),
                wrapped_bouquet_rub=fixed_total,
                ribbon_only_rub=raw_fixed,
                delivery_fee_rub=deliv,
                total_with_delivery_rub=fixed_total + deliv,
                includes_free_gift_bundle=free_bundle,
            )

        unit_rub, _ = self._unit_price_for(key, spec, n, is_preorder=is_preorder, height_cm=height_cm)
        stems_rub = n * unit_rub
        wrapped = self.apply_bouquet_markup(stems_rub + pack_fee, enabled=markup_on)
        free_bundle = wrapped >= threshold
        deliv = (remote_fee if is_remote else 0) if free_bundle else (city_fee + (remote_fee if is_remote else 0))

        return PriceOption(
            stem_count=n,
            wrapped_bouquet_rub=wrapped,
            ribbon_only_rub=stems_rub,
            delivery_fee_rub=deliv,
            total_with_delivery_rub=wrapped + deliv,
            includes_free_gift_bundle=free_bundle,
        )

    def quote(
        self,
        flower_query: str,
        count: int,
        district_text: str = "",
        is_preorder: bool = False,
        is_repeat_order: bool = False,
        packed: bool = True,
    ) -> PriceQuote | None:
        if count <= 0 or count > 501:
            return None
        key = self.match_flower_key(flower_query)
        if not key:
            return None
        spec = self._flowers[key]

        if spec.get("in_stock", True) is False:
            out_note = str(
                spec.get("out_of_stock_note")
                or f"Позиции «{spec['title']}» сейчас нет в наличии — предложи близкую свежую замену."
            )
            zero_opt = PriceOption(
                stem_count=count,
                wrapped_bouquet_rub=0,
                ribbon_only_rub=0,
                delivery_fee_rub=0,
                total_with_delivery_rub=0,
                includes_free_gift_bundle=False,
            )
            return PriceQuote(
                flower_key=key,
                flower_title=spec["title"],
                requested_count=count,
                in_stock=False,
                stock_or_preorder_note=out_note,
                primary=zero_opt,
                prompt_instruction=out_note,
            )

        is_remote = self.is_remote_district(district_text)
        height_cm = self._resolve_height_cm(spec, flower_query)
        is_fixed = "fixed_item_rub" in spec
        is_even = (not is_fixed) and (count % 2 == 0)

        _, needs_mgr = self._unit_price_for(key, spec, count, is_preorder=is_preorder, height_cm=height_cm)
        primary = self._build_option(
            key,
            spec,
            count,
            is_remote=is_remote,
            is_preorder=is_preorder,
            is_repeat_order=is_repeat_order,
            height_cm=height_cm,
            packed=packed,
        )
        discounted_10pct_rub = self._discounted_10pct_for(
            key, spec, count, is_preorder=is_preorder, height_cm=height_cm, packed=packed, current_wrapped=primary.wrapped_bouquet_rub
        )

        odd_alts: list[PriceOption] = []
        odd_disc_map: dict[int, int | None] = {}
        if is_even:
            for alt_n in (max(1, count - 1), count + 1):
                alt_opt = self._build_option(
                    key,
                    spec,
                    alt_n,
                    is_remote=is_remote,
                    is_preorder=is_preorder,
                    is_repeat_order=is_repeat_order,
                    height_cm=height_cm,
                    packed=packed,
                )
                odd_alts.append(alt_opt)
                odd_disc_map[alt_n] = self._discounted_10pct_for(
                    key, spec, alt_n, is_preorder=is_preorder, height_cm=height_cm, packed=packed, current_wrapped=alt_opt.wrapped_bouquet_rub
                )

        note = str(spec.get("preorder_only_note") or spec.get("check_stock_note") or "")
        height_label = f" ({height_cm} см)" if height_cm else ""
        instruction = self._format_prompt_instruction(
            title=f"{spec['title']}{height_label}",
            primary=primary,
            odd_alts=odd_alts,
            odd_disc_map=odd_disc_map,
            is_even=is_even,
            is_remote=is_remote,
            is_preorder=is_preorder,
            is_repeat_order=is_repeat_order,
            needs_mgr=needs_mgr,
            discounted_10pct_rub=discounted_10pct_rub,
            packed=packed,
            note=note,
        )

        return PriceQuote(
            flower_key=key,
            flower_title=spec["title"],
            requested_count=count,
            in_stock=True,
            height_cm=height_cm,
            is_even_request=is_even,
            is_remote_district=is_remote,
            is_preorder=is_preorder,
            is_repeat_order=is_repeat_order,
            requires_manager_quote=needs_mgr,
            discounted_10pct_rub=discounted_10pct_rub,
            stock_or_preorder_note=note,
            primary=primary,
            odd_alternatives=odd_alts,
            prompt_instruction=instruction,
        )

    def _gift_bundle_phrase(
        self,
        bouquet_rub: int,
        *,
        is_repeat_order: bool,
        include_delivery_hint: bool = True,
        packed: bool = True,
    ) -> str:
        threshold = self._free_threshold_rub(is_repeat_order)
        sec_threshold = int(self._delivery.get("secateurs_gift_threshold_rub", 6500))
        lead = "упаковка, " if packed else ""
        if bouquet_rub >= sec_threshold:
            return f"{lead}доставка по основной черте города, секатор и доп. средство для ухода будут вам в подарок"
        if bouquet_rub >= threshold:
            return f"{lead}средство для ухода и доставка по основной черте города будут вам в подарок"
        if not include_delivery_hint:
            return f"{lead}средство для ухода будут вам в подарок" if packed else "средство для ухода будет вам в подарок"
        order_hint = f"от {threshold} ₽" if is_repeat_order else f"на первый заказ от {threshold} ₽"
        city_fee = int(self._delivery.get("city_fee_below_threshold_rub", 500))
        verb = "будут" if packed else "будет"
        return f"{lead}средство для ухода {verb} вам в подарок; доставка по городу +{city_fee} ₽ ({order_hint} доставка тоже в подарок)"

    def _format_prompt_instruction(
        self,
        *,
        title: str,
        primary: PriceOption,
        odd_alts: list[PriceOption],
        odd_disc_map: dict[int, int | None],
        is_even: bool,
        is_remote: bool,
        is_preorder: bool,
        is_repeat_order: bool,
        needs_mgr: bool,
        discounted_10pct_rub: int | None = None,
        packed: bool = True,
        note: str,
    ) -> str:
        parts: list[str] = []
        if needs_mgr:
            disc_hint = (
                f" Скидку 10% можешь предложить сразу ({discounted_10pct_rub} ₽)."
                if discounted_10pct_rub is not None
                else ""
            )
            parts.append(
                f"По позиции «{title}» ({primary.stem_count} шт.) базовая сумма {primary.wrapped_bouquet_rub} ₽.{disc_hint} "
                "Если нужна скидка больше 10% или спеццена на крупный объём синих роз — обязательно уточняем у руководства "
                "(передай запрос флористу)."
            )
            return " ".join(parts)

        eff_price = discounted_10pct_rub if discounted_10pct_rub is not None else primary.wrapped_bouquet_rub
        gift_tail = " — " + self._gift_bundle_phrase(eff_price, is_repeat_order=is_repeat_order, packed=packed)
        pack_tag = " без упаковки (чисто стебли под ленту)" if not packed else ""

        if is_even and len(odd_alts) == 2:
            def _fmt_opt(o: PriceOption) -> str:
                d = odd_disc_map.get(o.stem_count)
                return f"{o.stem_count} шт. — {d} ₽ со скидкой 10% (обычно {o.wrapped_bouquet_rub} ₽)" if d is not None else f"{o.stem_count} шт. — {o.wrapped_bouquet_rub} ₽"
            parts.append(
                f"Запрошено чётное число ({primary.stem_count} шт. «{title}»{pack_tag}). "
                f"Мягко предложи нечётные варианты: {_fmt_opt(odd_alts[0])} или {_fmt_opt(odd_alts[1])} "
                f"(если нужно ровно {primary.stem_count} шт. к дате — {primary.wrapped_bouquet_rub} ₽){gift_tail}."
            )
        else:
            mode_tag = " по предзаказу" if is_preorder else ""
            parts.append(
                f"Точный расчёт «{title}» ({primary.stem_count} шт.{mode_tag}{pack_tag}): "
                f"итого — {primary.wrapped_bouquet_rub} ₽{gift_tail}."
            )

        if discounted_10pct_rub is not None:
            parts.append(
                f"На большой букет от {self._big_disc_min_qty} шт. смело предлагай скидку 10%: "
                f"выйдет {discounted_10pct_rub} ₽ (если клиент просит скидку больше 10% — только по согласованию с руководством)."
            )

        if is_remote:
            remote_fee = int(self._delivery.get("remote_surcharge_rub", 300))
            threshold = self._free_threshold_rub(is_repeat_order)
            deliv_s = remote_fee if eff_price >= threshold else (int(self._delivery.get("city_fee_below_threshold_rub", 500)) + remote_fee)
            parts.append(
                f"С учётом доставки в отдалённый район (+{deliv_s} ₽) итого к оплате: {eff_price + deliv_s} ₽."
            )
        if note:
            parts.append(note)
        return " ".join(parts)

    def build_delivery_instruction(
        self,
        text: str,
        *,
        agreed_price_rub: int | None,
        is_repeat_order: bool = False,
    ) -> str:
        """Return exact delivery surcharge instruction when buyer asks only about a district/delivery."""
        if not self.is_remote_district(text):
            return ""
        threshold = self._free_threshold_rub(is_repeat_order)
        city_fee = int(self._delivery.get("city_fee_below_threshold_rub", 500))
        remote_fee = int(self._delivery.get("remote_surcharge_rub", 300))
        if agreed_price_rub and agreed_price_rub >= threshold:
            return (
                f"Точный расчёт доставки в отдалённый район: так как заказ ({agreed_price_rub} ₽) уже выше порога {threshold} ₽, "
                f"основная черта города в подарок — итоговая доплата за отдалённый район ровно {remote_fee} ₽."
            )
        return (
            f"Точный расчёт доставки в отдалённый район: до {threshold} ₽ — {city_fee + remote_fee} ₽ "
            f"(от {threshold} ₽ город в подарок, доплата за отдалённый район +{remote_fee} ₽)."
        )

    def extract_budget_rub(self, text: str) -> int | None:
        s = text or ""
        for pat, is_k in (
            (_BUDGET_RANGE_K_RE, True),
            (_BUDGET_RANGE_RUB_RE, False),
            (_BUDGET_SINGLE_K_RE, True),
            (_BUDGET_SINGLE_RUB_RE, False),
        ):
            m = pat.search(s)
            if not m:
                continue
            if is_k:
                val = int(round(float(m.group(1).replace(",", ".")) * 1000))
            else:
                raw = next((g for g in m.groups() if g), "").replace(" ", "").replace("\u00a0", "")
                val = int(raw) if raw.isdigit() else 0
            if 1000 <= val <= 150000:
                return val
        return None

    def build_budget_upsell_instruction(
        self,
        budget_rub: int,
        flower_query: str = "",
        *,
        is_repeat_order: bool = False,
    ) -> str:
        """Build exact in-budget + discounted bigger-volume (1.2x..1.55x budget) upsell options."""
        if budget_rub < 1000:
            return ""
        key = self.match_flower_key(flower_query) or "explorer"
        spec = self._flowers.get(key)
        if not spec or spec.get("in_stock", True) is False or "fixed_item_rub" in spec:
            return ""
        height_cm = self._resolve_height_cm(spec, flower_query)
        label = f"{spec['title']}{f' ({height_cm} см)' if height_cm else ''}"

        fit_opt: PriceOption | None = None
        for n in range(3, 152, 2):
            opt = self._build_option(key, spec, n, is_remote=False, is_preorder=False, is_repeat_order=is_repeat_order, height_cm=height_cm)
            if opt.wrapped_bouquet_rub <= int(budget_rub * 1.04):
                fit_opt = opt
            elif fit_opt is not None:
                break
        if fit_opt is None:
            return ""

        lo_target = int(budget_rub * 1.20)
        hi_target = int(budget_rub * 1.55)
        best_up: tuple[int, int, bool] | None = None
        pack_fee = int(self._delivery.get("packaging_fee_rub", 300))
        markup_on = bool(spec.get("apply_bouquet_markup", True))
        allow_peony_from = int(spec.get("allow_big_bouquet_discount_from_qty", 999999))

        for n in range(fit_opt.stem_count + 2, 152, 2):
            opt = self._build_option(key, spec, n, is_remote=False, is_preorder=False, is_repeat_order=is_repeat_order, height_cm=height_cm)
            can_disc = (bool(spec.get("allow_volume_discount", True)) or n >= allow_peony_from) and self._max_auto_disc_pct > 0
            if can_disc:
                retail_u = (
                    int(spec["preorder_retail_rub"])
                    if key == "blue_rose"
                    else ({int(k): int(v) for k, v in spec.get("heights_rub", {}).items()}.get(height_cm, int(spec.get("retail_rub", 0))) if height_cm else int(spec.get("retail_rub", 0)))
                )
                retail_w = self.apply_bouquet_markup(n * retail_u + pack_fee, enabled=markup_on)
                disc_p = min(round_half_up_10(retail_w * (1.0 - self._max_auto_disc_pct / 100.0)), opt.wrapped_bouquet_rub)
                eff_p = disc_p
            else:
                eff_p = opt.wrapped_bouquet_rub
            if lo_target <= eff_p <= hi_target:
                best_up = (n, eff_p, can_disc)

        if best_up is None:
            return f"Вариант строго под бюджет {budget_rub} ₽ по «{label}»: {fit_opt.stem_count} шт. — {fit_opt.wrapped_bouquet_rub} ₽."

        up_n, up_p, has_disc = best_up
        extra_stems = up_n - fit_opt.stem_count
        extra_rub = up_p - fit_opt.wrapped_bouquet_rub
        disc_tail = " (посчитаем со скидкой 10% за больший объём)" if has_disc else ""
        gift_line = self._gift_bundle_phrase(up_p, is_repeat_order=is_repeat_order)
        return (
            f"АПСЕЛЛ ПОД БЮДЖЕТ {budget_rub} ₽ (ОБЯЗАТЕЛЬНО ПРЕДЛОЖИ ОБА ВАРИАНТА): "
            f"1) В бюджет: {fit_opt.stem_count} шт. «{label}» — {fit_opt.wrapped_bouquet_rub} ₽; "
            f"2) Больше и пышнее: {up_n} шт. — {up_p} ₽{disc_tail} — "
            f"всего за +{extra_rub} ₽ клиент получит на {extra_stems} шт. больше, букет будет заметно объёмнее и эффектнее! "
            f"Для второго варианта {gift_line}."
        )

    def _resolve_context_flower_key(
        self,
        *,
        active_flower_hint: str,
        history_messages: list[str] | None,
        history_text: str,
        listing_title: str,
    ) -> str | None:
        if active_flower_hint:
            k = self.match_flower_key(active_flower_hint)
            if k:
                return k
        chunks: list[str] = []
        if history_messages:
            chunks.extend(history_messages)
        elif history_text:
            chunks.extend(re.split(r"[\n|]+", history_text))
        for msg in reversed(chunks):
            k = self.match_flower_key(msg)
            if k:
                return k
        if listing_title:
            return self.match_flower_key(listing_title)
        return None

    def extract_quotes_from_text(
        self,
        text: str,
        listing_title: str = "",
        history_text: str = "",
        is_repeat_order: bool = False,
        active_flower_hint: str = "",
        history_messages: list[str] | None = None,
    ) -> list[PriceQuote]:
        combined_ctx = f"{text} {active_flower_hint} {history_text} {listing_title}"
        is_preorder = bool(re.search(r"предзаказ|к\s+3[01]\s+дек|на\s+нов[а-я]+\s+год|на\s+\d{1,2}\s+январ", combined_ctx, re.I))
        packed = not bool(NO_PACK_RE.search(text or ""))
        cleaned_text = _strip_non_stem_numbers(text)

        # Handle "2 букета по 7 роз Эксплорер" as 14 stems (not 2 + 7)
        multi_m = _MULTI_BOUQUET_RE.search(cleaned_text)
        if multi_m:
            total_n = int(multi_m.group(1)) * int(multi_m.group(2))
            rest = multi_m.group(3)
            q_multi = self.quote(rest, count=total_n, district_text=combined_ctx, is_preorder=is_preorder, is_repeat_order=is_repeat_order, packed=packed)
            if q_multi is None:
                ctx_k = self._resolve_context_flower_key(
                    active_flower_hint=active_flower_hint,
                    history_messages=history_messages,
                    history_text=history_text,
                    listing_title=listing_title,
                )
                if ctx_k:
                    al = str((self._flowers[ctx_k].get("aliases") or [""])[0])
                    q_multi = self.quote(f"{rest} {al}", count=total_n, district_text=combined_ctx, is_preorder=is_preorder, is_repeat_order=is_repeat_order, packed=packed)
            return [q_multi] if q_multi else []

        quotes: list[PriceQuote] = []
        ctx_flower_key: str | None = None
        ctx_flower_alias: str = ""

        for m in re.finditer(
            r"(?<!\d)(\d{1,3})(?!\d)\s*(?:шт\.?|штук|веток|роз[аыу]?|пион[аовы]*|хризантем[аыу]*|гортензи[ийяю]*|эустом[аыу]*)?\s*([^\d\n,.?!;:]{0,36})(?:\s*((?:50|60|70)\s*(?:см|cm)\b))?",
            cleaned_text,
            re.I,
        ):
            n = int(m.group(1))
            if n < 1 or n > 301:
                continue
            tail = (m.group(2) or "").strip()
            if re.match(
                r"^(?:см\b|час|мин|дня|дней|букет\w*\s*$)",
                tail,
                re.I,
            ):
                continue
            phrase = m.group(0)
            q = self.quote(
                phrase,
                count=n,
                district_text=combined_ctx,
                is_preorder=is_preorder,
                is_repeat_order=is_repeat_order,
                packed=packed,
            )
            if q is None:
                # Russian word order often puts flower before count: "букет белых роз 15 штук"
                # Strip heights from prev_ctx so a previous bouquet's height never overrides this phrase's height
                prev_ctx = HEIGHT_CM_RE.sub(" ", cleaned_text[max(0, m.start() - 32):m.start()])
                if prev_ctx.strip():
                    q = self.quote(
                        f"{prev_ctx} {phrase}",
                        count=n,
                        district_text=combined_ctx,
                        is_preorder=is_preorder,
                        is_repeat_order=is_repeat_order,
                        packed=packed,
                    )
            if q is None:
                if ctx_flower_key is None:
                    ctx_flower_key = self._resolve_context_flower_key(
                        active_flower_hint=active_flower_hint,
                        history_messages=history_messages,
                        history_text=history_text,
                        listing_title=listing_title,
                    )
                    if ctx_flower_key:
                        aliases = self._flowers[ctx_flower_key].get("aliases") or []
                        ctx_flower_alias = str(aliases[0]) if aliases else ""
                if ctx_flower_alias:
                    q = self.quote(
                        f"{phrase} {ctx_flower_alias}",
                        count=n,
                        district_text=combined_ctx,
                        is_preorder=is_preorder,
                        is_repeat_order=is_repeat_order,
                        packed=packed,
                    )
            if q and not any(
                existing.flower_key == q.flower_key
                and existing.requested_count == q.requested_count
                and existing.height_cm == q.height_cm
                for existing in quotes
            ):
                quotes.append(q)

        if (
            re.search(r"(?:новогодн|зимн)[а-яё]+\s+композици", text, re.I)
            and not any(q.flower_key == "ny_nobilis" for q in quotes)
        ):
            q_ny = self.quote("новогодняя композиция из нобилиса", count=1, district_text=combined_ctx, is_preorder=is_preorder, is_repeat_order=is_repeat_order)
            if q_ny:
                quotes.append(q_ny)
        return quotes
