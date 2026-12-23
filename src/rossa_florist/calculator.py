from __future__ import annotations

from pathlib import Path
import re
from typing import Any
import yaml

from rossa_florist.domain import PriceOption, PriceQuote

HEIGHT_CM_RE = re.compile(r"\b(50|60|70)\s*(?:см|cm)\b", re.I)


def round_half_up_10(value: float) -> int:
    return int((value + 5.0) // 10.0) * 10


class BouquetCalculator:
    """Deep module for deterministic ROSSA bouquet (+5% Avito markup) and delivery pricing."""

    def __init__(self, config: dict[str, Any]) -> None:
        self._cfg = config
        self._shop = config.get("shop", {})
        self._delivery = config.get("delivery", {})
        self._flowers: dict[str, dict[str, Any]] = config.get("flowers", {})
        self._markup_pct = float(self._shop.get("avito_bouquet_markup_pct", 5.0))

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
    ) -> PriceOption:
        threshold = self._free_threshold_rub(is_repeat_order)
        pack_fee = int(self._delivery.get("packaging_fee_rub", 300))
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
        # Resolve stem height strictly from this flower phrase, never from the full sentence/history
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
        )

        odd_alts: list[PriceOption] = []
        if is_even:
            odd_alts = [
                self._build_option(
                    key,
                    spec,
                    max(1, count - 1),
                    is_remote=is_remote,
                    is_preorder=is_preorder,
                    is_repeat_order=is_repeat_order,
                    height_cm=height_cm,
                ),
                self._build_option(
                    key,
                    spec,
                    count + 1,
                    is_remote=is_remote,
                    is_preorder=is_preorder,
                    is_repeat_order=is_repeat_order,
                    height_cm=height_cm,
                ),
            ]

        note = str(spec.get("preorder_only_note") or spec.get("check_stock_note") or "")
        height_label = f" ({height_cm} см)" if height_cm else ""
        instruction = self._format_prompt_instruction(
            title=f"{spec['title']}{height_label}",
            primary=primary,
            odd_alts=odd_alts,
            is_even=is_even,
            is_remote=is_remote,
            is_preorder=is_preorder,
            is_repeat_order=is_repeat_order,
            needs_mgr=needs_mgr,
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
            stock_or_preorder_note=note,
            primary=primary,
            odd_alternatives=odd_alts,
            prompt_instruction=instruction,
        )

    def _format_prompt_instruction(
        self,
        *,
        title: str,
        primary: PriceOption,
        odd_alts: list[PriceOption],
        is_even: bool,
        is_remote: bool,
        is_preorder: bool,
        is_repeat_order: bool,
        needs_mgr: bool,
        note: str,
    ) -> str:
        parts: list[str] = []
        if needs_mgr:
            parts.append(
                f"По позиции «{title}» ({primary.stem_count} шт.) базовая сумма {primary.wrapped_bouquet_rub} ₽, "
                "но спеццену на такой объём синих роз обязательно уточняем у руководства "
                "(не обещай скидку от себя, передай запрос флористу)."
            )
            return " ".join(parts)

        threshold = self._free_threshold_rub(is_repeat_order)
        if primary.includes_free_gift_bundle:
            gift_tail = " — упаковка, средство для ухода и доставка по основной черте города будут вам в подарок"
        else:
            order_hint = f"от {threshold} ₽" if is_repeat_order else f"на первый заказ от {threshold} ₽"
            gift_tail = (
                f" — упаковка и средство для ухода будут вам в подарок; доставка по городу +{primary.delivery_fee_rub} ₽ "
                f"({order_hint} доставка тоже в подарок)"
            )

        if is_even and len(odd_alts) == 2:
            low_o, high_o = odd_alts
            parts.append(
                f"Запрошено чётное число ({primary.stem_count} шт. «{title}»). "
                f"Мягко предложи нечётные варианты: {low_o.stem_count} шт. — {low_o.wrapped_bouquet_rub} ₽ "
                f"или {high_o.stem_count} шт. — {high_o.wrapped_bouquet_rub} ₽ "
                f"(если нужно ровно {primary.stem_count} шт. к дате — {primary.wrapped_bouquet_rub} ₽){gift_tail}."
            )
        else:
            mode_tag = " по предзаказу" if is_preorder else ""
            parts.append(
                f"Точный расчёт «{title}» ({primary.stem_count} шт.{mode_tag}): "
                f"готовый букет — {primary.wrapped_bouquet_rub} ₽{gift_tail}."
            )

        if is_remote:
            parts.append(
                f"С учётом доставки в отдалённый район итого к оплате: {primary.total_with_delivery_rub} ₽."
            )
        if note:
            parts.append(note)
        return " ".join(parts)

    def extract_quotes_from_text(
        self,
        text: str,
        listing_title: str = "",
        history_text: str = "",
        is_repeat_order: bool = False,
    ) -> list[PriceQuote]:
        combined_ctx = f"{text} {listing_title} {history_text}"
        is_preorder = bool(re.search(r"предзаказ|к\s+3[01]\s+дек|на\s+нов[а-я]+\s+год|на\s+\d{1,2}\s+январ", combined_ctx, re.I))
        quotes: list[PriceQuote] = []

        for m in re.finditer(
            r"(?<!\d)(\d{1,3})\s*(?:шт\.?|штук|веток|роз[аыу]?|пион[аовы]*|хризантем[аыу]*|гортензи[ийяю]*|эустом[аыу]*)?\s*([^\d\n,.?!;:]{0,36})(?:\s*((?:50|60|70)\s*(?:см|cm)\b))?",
            text,
            re.I,
        ):
            n = int(m.group(1))
            if n < 1 or n > 301:
                continue
            tail = (m.group(2) or "").strip()
            if re.match(
                r"^(?:январ|феврал|март|апрел|ма[йя]|июн|июл|август|сентябр|октябр|ноябр|декабр|час|мин|дня|дней|рубл|₽|р\b|см\b)",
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
            )
            if q is None and listing_title:
                # Keep height token from customer phrase while borrowing flower alias from listing title
                q = self.quote(
                    f"{phrase} {listing_title}",
                    count=n,
                    district_text=combined_ctx,
                    is_preorder=is_preorder,
                    is_repeat_order=is_repeat_order,
                )
            if q and not any(
                existing.flower_key == q.flower_key
                and existing.requested_count == q.requested_count
                and existing.height_cm == q.height_cm
                for existing in quotes
            ):
                quotes.append(q)

        # Standalone fixed-price NY nobilis composition asked without an explicit "1 шт" count
        if (
            re.search(r"(?:новогодн|зимн)[а-яё]+\s+композици", text, re.I)
            and not any(q.flower_key == "ny_nobilis" for q in quotes)
        ):
            q_ny = self.quote("новогодняя композиция из нобилиса", count=1, district_text=combined_ctx, is_preorder=is_preorder, is_repeat_order=is_repeat_order)
            if q_ny:
                quotes.append(q_ny)
        return quotes
