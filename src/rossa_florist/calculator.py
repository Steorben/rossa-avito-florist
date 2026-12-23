from __future__ import annotations

from pathlib import Path
import re
from typing import Any
import yaml

from rossa_florist.domain import PriceOption, PriceQuote

HEIGHT_CM_RE = re.compile(r"\b(50|60|70)\s*(?:см|cm)\b", re.I)
BUDGET_RE = re.compile(
    r"(?:бюджет\w*|до|на|в\s+районе|около|до\s+суммы|рассчитыва\w+\s+на|уложиться\s+в)\s*"
    r"(\d{1,2}(?:[.,]\d)?)\s*(?:к\b|k\b|тыс\.?(?:\s*руб\w*)?)|"
    r"(?:бюджет\w*|до|на|в\s+районе|около|рассчитыва\w+\s+на|уложиться\s+в)\s*"
    r"(\d{1,3}(?:[\s\u00a0]\d{3})+|\d{4,6})(?:\s*(?:₽|руб\w*|р\.?(?!\w)))?|"
    r"(?<!\d)(\d{1,3}(?:[\s\u00a0]\d{3})+|\d{4,6})\s*(?:₽|руб\w*|р\.?(?!\w))",
    re.I,
)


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

        # Up to 10% discount may be offered confidently on big bouquets (25+ / 51+), incl. peonies from 25+
        big_disc_allowed = bool(spec.get("allow_volume_discount", True)) or count >= int(
            spec.get("allow_big_bouquet_discount_from_qty", 999999)
        )
        discounted_10pct_rub: int | None = None
        if (
            not is_fixed
            and big_disc_allowed
            and count >= self._big_disc_min_qty
            and self._max_auto_disc_pct > 0
        ):
            pack_fee = int(self._delivery.get("packaging_fee_rub", 300))
            markup_on = bool(spec.get("apply_bouquet_markup", True))
            if key == "blue_rose":
                retail_unit = int(spec["preorder_retail_rub"] if is_preorder else spec["retail_rub"])
            else:
                heights = spec.get("heights_rub")
                if isinstance(heights, dict) and height_cm is not None:
                    retail_unit = {int(k): int(v) for k, v in heights.items()}.get(height_cm, int(spec.get("retail_rub", 0)))
                else:
                    retail_unit = int(spec.get("retail_rub", 0))
            retail_wrapped = self.apply_bouquet_markup(count * retail_unit + pack_fee, enabled=markup_on)
            cand_disc = round_half_up_10(retail_wrapped * (1.0 - self._max_auto_disc_pct / 100.0))
            discounted_10pct_rub = min(cand_disc, primary.wrapped_bouquet_rub)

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
            discounted_10pct_rub=discounted_10pct_rub,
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

    def _gift_bundle_phrase(self, bouquet_rub: int, *, is_repeat_order: bool, include_delivery_hint: bool = True) -> str:
        threshold = self._free_threshold_rub(is_repeat_order)
        sec_threshold = int(self._delivery.get("secateurs_gift_threshold_rub", 6500))
        if bouquet_rub >= sec_threshold:
            return "упаковка, доставка по основной черте города, секатор и доп. средство для ухода будут вам в подарок"
        if bouquet_rub >= threshold:
            return "упаковка, средство для ухода и доставка по основной черте города будут вам в подарок"
        if not include_delivery_hint:
            return "упаковка и средство для ухода будут вам в подарок"
        order_hint = f"от {threshold} ₽" if is_repeat_order else f"на первый заказ от {threshold} ₽"
        city_fee = int(self._delivery.get("city_fee_below_threshold_rub", 500))
        return f"упаковка и средство для ухода будут вам в подарок; доставка по городу +{city_fee} ₽ ({order_hint} доставка тоже в подарок)"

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
        discounted_10pct_rub: int | None = None,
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

        gift_tail = " — " + self._gift_bundle_phrase(primary.wrapped_bouquet_rub, is_repeat_order=is_repeat_order)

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

        if discounted_10pct_rub is not None:
            parts.append(
                f"На большой букет от {self._big_disc_min_qty} шт. смело предлагай скидку 10%: "
                f"выйдет {discounted_10pct_rub} ₽ (если клиент просит скидку больше 10% — только по согласованию с руководством)."
            )

        if is_remote:
            parts.append(
                f"С учётом доставки в отдалённый район итого к оплате: {primary.total_with_delivery_rub} ₽."
            )
        if note:
            parts.append(note)
        return " ".join(parts)

    def extract_budget_rub(self, text: str) -> int | None:
        m = BUDGET_RE.search(text or "")
        if not m:
            return None
        if m.group(1):
            val = int(round(float(m.group(1).replace(",", ".")) * 1000))
        else:
            raw = (m.group(2) or m.group(3) or "").replace(" ", "").replace("\u00a0", "")
            val = int(raw) if raw.isdigit() else 0
        return val if 1000 <= val <= 150000 else None

    def build_budget_upsell_instruction(
        self,
        budget_rub: int,
        flower_query: str = "",
        *,
        is_repeat_order: bool = False,
    ) -> str:
        """Build exact in-budget + discounted bigger-volume (1.2x..1.5x budget) upsell options."""
        if budget_rub < 1000:
            return ""
        key = self.match_flower_key(flower_query) or "explorer"
        spec = self._flowers.get(key)
        if not spec or spec.get("in_stock", True) is False or "fixed_item_rub" in spec:
            return ""
        height_cm = self._resolve_height_cm(spec, flower_query)
        label = f"{spec['title']}{f' ({height_cm} см)' if height_cm else ''}"

        # Pick largest odd stem count fitting budget (+4% tolerance so 5040 fits "5000")
        fit_opt: PriceOption | None = None
        for n in range(3, 152, 2):
            opt = self._build_option(key, spec, n, is_remote=False, is_preorder=False, is_repeat_order=is_repeat_order, height_cm=height_cm)
            if opt.wrapped_bouquet_rub <= int(budget_rub * 1.04):
                fit_opt = opt
            elif fit_opt is not None:
                break
        if fit_opt is None:
            return ""

        # Pick biggest odd stem count whose price (with up to 10% bigger-volume discount when allowed) lands in [1.2x, 1.55x] budget
        lo_target = int(budget_rub * 1.20)
        hi_target = int(budget_rub * 1.55)
        best_up: tuple[int, int, bool] | None = None  # (stem_count, final_price, has_10pct_disc)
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
        # 1. Explicit active deal summary
        if active_flower_hint:
            k = self.match_flower_key(active_flower_hint)
            if k:
                return k
        # 2. Recent conversation turns, NEWEST first (never let an unrelated listing title override the chat!)
        chunks: list[str] = []
        if history_messages:
            chunks.extend(history_messages)
        elif history_text:
            chunks.extend(re.split(r"[\n|]+", history_text))
        for msg in reversed(chunks):
            k = self.match_flower_key(msg)
            if k:
                return k
        # 3. Last fallback: listing title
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
        quotes: list[PriceQuote] = []
        ctx_flower_key: str | None = None
        ctx_flower_alias: str = ""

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
