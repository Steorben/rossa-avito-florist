from __future__ import annotations

from pathlib import Path
import re
from typing import Any
import yaml

from rossa_florist.domain import PriceOption, PriceQuote


class BouquetCalculator:
    """Deep module for deterministic ROSSA bouquet and delivery pricing.

    Interface:
      - from_yaml(path) -> BouquetCalculator
      - quote(flower_query, count, district_text="", is_preorder=False) -> PriceQuote | None
      - extract_quotes_from_text(text, context_text="") -> list[PriceQuote]
    """

    def __init__(self, config: dict[str, Any]) -> None:
        self._cfg = config
        self._delivery = config.get("delivery", {})
        self._flowers: dict[str, dict[str, Any]] = config.get("flowers", {})

    @classmethod
    def from_yaml(cls, path: str | Path) -> BouquetCalculator:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        return cls(data)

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

    def _unit_price_for(self, key: str, spec: dict[str, Any], count: int, is_preorder: bool) -> tuple[int, bool]:
        """Return (unit_rub, requires_manager_quote)."""
        if key == "blue_rose":
            for tier in spec.get("preorder_only_volume_tiers", []):
                if is_preorder and count >= int(tier["min_qty"]):
                    return int(tier["unit_rub"]), False
            base = int(spec["preorder_retail_rub"] if is_preorder else spec["retail_rub"])
            needs_mgr = count >= int(spec.get("manager_quote_min_qty", 25))
            return base, needs_mgr

        unit = int(spec.get("retail_rub", 0))
        if spec.get("allow_volume_discount", True):
            for tier in sorted(spec.get("volume_tiers", []), key=lambda t: int(t["min_qty"])):
                if count >= int(tier["min_qty"]):
                    unit = int(tier["unit_rub"])
        return unit, False

    def _build_option(self, key: str, spec: dict[str, Any], n: int, is_remote: bool, is_preorder: bool) -> PriceOption:
        threshold = int(self._delivery.get("free_threshold_rub", 3500))
        pack_fee = int(self._delivery.get("packaging_fee_rub", 300))
        hidden_fee = int(self._delivery.get("hidden_bundle_fee_from_threshold_rub", 300))
        city_fee = int(self._delivery.get("city_fee_below_threshold_rub", 500))
        remote_fee = int(self._delivery.get("remote_surcharge_rub", 300))

        if "fixed_item_rub" in spec:
            fixed_total = int(spec["fixed_item_rub"]) * max(1, n)
            free_bundle = fixed_total >= threshold
            deliv = (0 if free_bundle else city_fee) + (remote_fee if is_remote else 0)
            return PriceOption(
                stem_count=max(1, n),
                wrapped_bouquet_rub=fixed_total,
                ribbon_only_rub=fixed_total,
                delivery_fee_rub=deliv,
                total_with_delivery_rub=fixed_total + deliv,
                includes_free_gift_bundle=free_bundle,
            )

        unit_rub, _ = self._unit_price_for(key, spec, n, is_preorder=is_preorder)
        stems_rub = n * unit_rub
        tentative_wrapped = stems_rub + pack_fee
        if tentative_wrapped >= threshold:
            wrapped = stems_rub + hidden_fee
            free_bundle = True
            deliv = remote_fee if is_remote else 0
        else:
            wrapped = tentative_wrapped
            free_bundle = False
            deliv = city_fee + (remote_fee if is_remote else 0)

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
    ) -> PriceQuote | None:
        if count <= 0 or count > 501:
            return None
        key = self.match_flower_key(flower_query)
        if not key:
            return None
        spec = self._flowers[key]
        is_remote = self.is_remote_district(district_text)
        is_fixed = "fixed_item_rub" in spec
        is_even = (not is_fixed) and (count % 2 == 0)

        _, needs_mgr = self._unit_price_for(key, spec, count, is_preorder=is_preorder)
        primary = self._build_option(key, spec, count, is_remote=is_remote, is_preorder=is_preorder)

        odd_alts: list[PriceOption] = []
        if is_even:
            low_n = max(1, count - 1)
            high_n = count + 1
            odd_alts = [
                self._build_option(key, spec, low_n, is_remote=is_remote, is_preorder=is_preorder),
                self._build_option(key, spec, high_n, is_remote=is_remote, is_preorder=is_preorder),
            ]

        note = str(spec.get("preorder_only_note") or spec.get("check_stock_note") or "")
        instruction = self._format_prompt_instruction(
            title=spec["title"],
            primary=primary,
            odd_alts=odd_alts,
            is_even=is_even,
            is_remote=is_remote,
            is_preorder=is_preorder,
            needs_mgr=needs_mgr,
            note=note,
        )

        return PriceQuote(
            flower_key=key,
            flower_title=spec["title"],
            requested_count=count,
            is_even_request=is_even,
            is_remote_district=is_remote,
            is_preorder=is_preorder,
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
        needs_mgr: bool,
        note: str,
    ) -> str:
        parts: list[str] = []
        if needs_mgr:
            parts.append(
                f"По позиции «{title}» ({primary.stem_count} шт.) базовая сумма {primary.wrapped_bouquet_rub} ₽, "
                "но спеццену/скидку на такой объём синих роз обязательно уточняем у руководства "
                "(не обещай скидку от себя, передай запрос флористу)."
            )
            return " ".join(parts)

        gift_tail = (
            " (доставка по основной черте города, матовая упаковка и средство для ухода — в подарок; "
            "никогда не упоминай скрытые +300 ₽ и внутренний тариф за стебель)"
            if primary.includes_free_gift_bundle
            else f" (включая матовую упаковку; доставка по городу +{primary.delivery_fee_rub} ₽)"
        )

        if is_even and len(odd_alts) == 2:
            low_o, high_o = odd_alts
            parts.append(
                f"Запрошено чётное число ({primary.stem_count} шт. «{title}»). "
                f"Мягко предложи нечётные варианты: {low_o.stem_count} шт. — {low_o.wrapped_bouquet_rub} ₽ "
                f"или {high_o.stem_count} шт. — {high_o.wrapped_bouquet_rub} ₽"
                f" (а если круглое число нужно к символической дате — ровно {primary.stem_count} шт. за {primary.wrapped_bouquet_rub} ₽){gift_tail}."
            )
        else:
            mode_tag = " по предзаказу" if is_preorder else ""
            parts.append(
                f"Точный расчёт «{title}» ({primary.stem_count} шт.{mode_tag}): "
                f"готовый букет в упаковке — {primary.wrapped_bouquet_rub} ₽{gift_tail}."
            )

        if is_remote:
            parts.append(
                f"С учётом доставки в отдалённый район итого к оплате: {primary.total_with_delivery_rub} ₽."
            )
        if note:
            parts.append(note)
        return " ".join(parts)

    def extract_quotes_from_text(self, text: str, listing_title: str = "", history_text: str = "") -> list[PriceQuote]:
        combined_ctx = f"{text} {listing_title} {history_text}"
        is_preorder = bool(re.search(r"предзаказ|к\s+3[01]\s+дек|на\s+нов[а-я]+\s+год|на\s+\d{1,2}\s+январ", combined_ctx, re.I))
        quotes: list[PriceQuote] = []

        # Match explicit "<count> <flower words>" patterns in the latest customer message
        for m in re.finditer(
            r"(?<!\d)(\d{1,3})\s*(?:шт\.?|штук|веток|роз[аыу]?|пион[аовы]*|хризантем[аыу]*|гортензи[ийяю]*)?\s*([^\d\n,.?!;:]{0,32})",
            text,
            re.I,
        ):
            n = int(m.group(1))
            if n < 1 or n > 301:
                continue
            # Avoid matching times/dates like "24 января", "14:00", "31 декабря"
            tail = (m.group(2) or "").strip()
            if re.match(
                r"^(?:январ|феврал|март|апрел|ма[йя]|июн|июл|август|сентябр|октябр|ноябр|декабр|час|мин|дня|дней|рубл|₽|р\b|см\b)",
                tail,
                re.I,
            ):
                continue
            # Match customer's explicit flower phrase FIRST; fall back to listing_title only if unspecified
            q = self.quote(m.group(0), count=n, district_text=combined_ctx, is_preorder=is_preorder)
            if q is None and listing_title:
                q = self.quote(f"{m.group(0)} {listing_title}", count=n, district_text=combined_ctx, is_preorder=is_preorder)
            if q and not any(
                existing.flower_key == q.flower_key and existing.requested_count == q.requested_count
                for existing in quotes
            ):
                quotes.append(q)
        return quotes
