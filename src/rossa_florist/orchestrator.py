from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import time
from typing import Any, Protocol

from rossa_florist.avito_adapter import AvitoApiError
from rossa_florist.calculator import BouquetCalculator
from rossa_florist.catalog import BouquetCatalog, customer_asked_for_bouquet_examples
from rossa_florist.domain import AgentDecision, ListingContext
from rossa_florist.florist_llm import is_sad_context, sanitize_outgoing_reply
from rossa_florist.memory import SessionStore

GALLERY_PHOTO_INDEX_RE = re.compile(
    r"(?:на|со|как\s+на|букет\s+на)\s*(?:[2-9]|втор[оаы][йм]|треть[еи][йм]|четверт[оы][йм]|пят[оы][йм]|последн[еи][йм])\s*(?:-\s*[йм]\s*)?(?:фот[оке]|картинк[еи]|слайд[еу])",
    re.I,
)
LIVE_FRIDGE_PHOTO_RE = re.compile(
    r"(?:сфотк[а-я]*|сфотограф[а-я]*|пришл[ите]+\s+жив[а-я]+\s+фото\s+(?:с\s+витрин|из\s+холодильник)|фото\s+из\s+холодильник|покаж[ите]+\s+что\s+сейчас\s+на\s+витрин)",
    re.I,
)
COMPLAINT_RE = re.compile(
    r"(?:увядш|завял[ио]?|осыпал[ися]*|верните\s+деньг|возврат|ужасн[а-я]+\s+букет|1\s*звезд|негативн[а-я]+\s+отзыв|разные\s+люди\s+отвечают)",
    re.I,
)
PAYMENT_STAGE_RE = re.compile(
    r"(?:куда\s+(?:оплат|перевод|перевест|скид)|реквизит|сбп|номер\s+для\s+перевод|готов[аы]?\s+оплат|беру[,\s!]|оформляйте)",
    re.I,
)
REPEAT_ORDER_RE = re.compile(
    r"(?:уже\s+(?:заказывал|покупал|брал)[аи]?\s+у\s+вас|повторн[а-я]+\s+заказ|второй\s+раз\s+у\s+вас)",
    re.I,
)
OVER_10PCT_DISCOUNT_RE = re.compile(
    r"(?:скидк[а-я]*|скин[ьте]+|дешевл[е]?)\D{0,18}\b(1[1-9]|[2-9]\d)\s*%|"
    r"\b(1[1-9]|[2-9]\d)\s*%\D{0,18}(?:скидк[а-я]*|скин[ьте]+|дешевл[е]?)|"
    r"(?:больше|свыше)\s*10\s*%",
    re.I,
)


class AvitoSendPort(Protocol):
    def send_text(self, chat_id: str, text: str) -> str: ...
    def send_image(self, chat_id: str, image_path: str | Path) -> str: ...


class CrmAlertPort(Protocol):
    def send_escalation(self, **kwargs: Any) -> None: ...
    def send_order_card(self, **kwargs: Any) -> None: ...


class BrainPort(Protocol):
    def decide(self, **kwargs: Any) -> AgentDecision: ...


@dataclass
class ProcessResult:
    status: str
    reply_text: str = ""
    provider: str = ""
    escalation_reason: str = ""
    sent_photo_ids: list[str] = field(default_factory=list)


class FloristOrchestrator:
    """Coordinates memory, deterministic +5% pricing, server photo catalog, LLM decision, Avito & Telegram CRM."""

    def __init__(
        self,
        *,
        store: SessionStore,
        calculator: BouquetCalculator,
        brain: BrainPort,
        avito: AvitoSendPort,
        crm: CrmAlertPort,
        shop_user_id: int,
        catalog: BouquetCatalog | None = None,
        human_pause_seconds: int = 12 * 3600,
        dry_run: bool = False,
    ) -> None:
        self._store = store
        self._calc = calculator
        self._brain = brain
        self._avito = avito
        self._crm = crm
        self._catalog = catalog
        self._shop_uid = int(shop_user_id)
        self._human_pause_sec = human_pause_seconds
        self._dry_run = dry_run

    def process_chat(
        self,
        *,
        chat_id: str,
        customer_name: str,
        listing: ListingContext,
        raw_messages: list[dict[str, Any]],
        now_ts: int | None = None,
    ) -> ProcessResult:
        now = now_ts if now_ts is not None else int(time.time())
        self._store.ensure_session(chat_id, customer_name=customer_name, listing=listing)

        human_intervened = self._store.ingest_avito_messages(
            chat_id,
            raw_messages,
            shop_user_id=self._shop_uid,
            human_pause_seconds=self._human_pause_sec,
            now_ts=now,
        )
        if human_intervened or self._store.is_paused_for_human(chat_id, now_ts=now):
            return ProcessResult(status="paused_by_human")

        history = self._store.get_recent_messages(chat_id, limit=30)
        if not history or history[-1].role != "customer":
            return ProcessResult(status="no_unread_customer_turn")

        trailing_customer: list[str] = []
        for m in reversed(history):
            if m.role == "customer":
                if m.text:
                    trailing_customer.append(m.text)
            else:
                break
        latest_text = "\n".join(reversed(trailing_customer)).strip() or "[Клиент отправил изображение без текста]"

        already_greeted = self._store.already_greeted_recently(chat_id, now_ts=now)
        deal = self._store.get_deal_state(chat_id)
        if REPEAT_ORDER_RE.search(latest_text) and not deal.is_repeat_customer:
            deal.is_repeat_customer = True
            self._store.save_deal_state(chat_id, deal)

        hard_reason = self._check_hard_escalation(latest_text)
        if hard_reason:
            ack = self._polite_handoff_line(latest_text, already_greeted=already_greeted, customer_name=customer_name)
            return self._deliver_and_escalate(
                chat_id=chat_id,
                customer_name=customer_name,
                listing=listing,
                customer_text=latest_text,
                ack_text=ack,
                reason=hard_reason,
                now_ts=now,
            )

        hist_messages = [m.text for m in history[:-1] if m.text]
        hist_blob = " ".join(hist_messages[-8:])
        detected_budget = self._calc.extract_budget_rub(latest_text)
        if detected_budget and deal.target_budget_rub != detected_budget:
            deal.target_budget_rub = detected_budget
            self._store.save_deal_state(chat_id, deal)

        quotes = self._calc.extract_quotes_from_text(
            latest_text,
            listing_title=listing.title,
            history_text=hist_blob,
            is_repeat_order=deal.is_repeat_customer,
            active_flower_hint=deal.bouquet_summary,
            history_messages=hist_messages[-12:],
        )

        # When buyer gives a budget without locking an exact stem count, compute in-budget + discounted bigger-volume upsell
        budget_upsell_note = ""
        if deal.target_budget_rub and not quotes:
            flower_ctx = f"{latest_text} {deal.bouquet_summary} {hist_blob} {listing.title}"
            budget_upsell_note = self._calc.build_budget_upsell_instruction(
                deal.target_budget_rub,
                flower_query=flower_ctx,
                is_repeat_order=deal.is_repeat_customer,
            )

        delivery_note = ""
        if not quotes:
            eff_price = deal.agreed_price_rub
            delivery_note = self._calc.build_delivery_instruction(
                latest_text,
                agreed_price_rub=eff_price,
                is_repeat_order=deal.is_repeat_customer,
            )

        # Keep catalog search aligned with the flower discussed in recent turns (not an unrelated listing title)
        cat_query = latest_text
        if not self._calc.match_flower_key(latest_text):
            fallback_hint = deal.bouquet_summary or (hist_messages[-1] if hist_messages else listing.title)
            cat_query = f"{latest_text} {fallback_hint}"

        allow_photo_attach = customer_asked_for_bouquet_examples(latest_text)
        catalog_matches = (
            self._catalog.match(
                cat_query,
                target_budget_rub=deal.target_budget_rub,
                exclude_ids=deal.sent_photo_ids,
                limit=4,
            )
            if self._catalog is not None
            else []
        )

        ast_dt = datetime.fromtimestamp(now, tz=timezone(timedelta(hours=4)))
        now_str = ast_dt.strftime("%d.%m.%Y %H:%M")
        is_open = 10 <= ast_dt.hour < 21

        decision = self._brain.decide(
            customer_name=customer_name,
            listing=listing,
            deal=deal,
            history=history,
            latest_customer_text=latest_text,
            quotes=quotes,
            already_greeted=already_greeted,
            catalog_matches=catalog_matches,
            allow_photo_attach=allow_photo_attach,
            budget_upsell_note=budget_upsell_note,
            delivery_note=delivery_note,
            now_str=now_str,
            is_open_now=is_open,
        )

        if decision.updated_deal is not None:
            # Guard against LLM storing a bare stem count (e.g. "26") as delivery_date_text
            dtxt = (decision.updated_deal.delivery_date_text or "").strip()
            if dtxt and re.fullmatch(r"\d{1,2}", dtxt):
                decision.updated_deal.delivery_date_text = deal.delivery_date_text
            # Guard against stale agreed_price_rub when bouquet_summary changed
            if (
                decision.updated_deal.bouquet_summary
                and deal.bouquet_summary
                and decision.updated_deal.bouquet_summary != deal.bouquet_summary
                and decision.updated_deal.agreed_price_rub == deal.agreed_price_rub
            ):
                decision.updated_deal.agreed_price_rub = None
            # If a single explicit quote was computed and LLM left agreed_price_rub empty, persist it so follow-up delivery questions know the threshold!
            if len(quotes) == 1 and quotes[0].in_stock and decision.updated_deal.agreed_price_rub is None:
                decision.updated_deal.agreed_price_rub = quotes[0].discounted_10pct_rub or quotes[0].primary.wrapped_bouquet_rub
            self._store.save_deal_state(chat_id, decision.updated_deal)
            deal = decision.updated_deal

        if decision.action == "escalate_silent" or not decision.reply_text:
            reason = decision.escalation_reason or "Требуется ручной ответ флориста"
            # Short 5-min pause on transient LLM outage instead of locking the chat for 12 hours
            pause_sec = 300 if "временно недоступны" in reason.lower() else self._human_pause_sec
            self._store.pause_for_human(chat_id, duration_sec=pause_sec, now_ts=now)
            self._crm.send_escalation(
                chat_id=chat_id,
                customer_name=customer_name,
                listing_title=listing.title,
                listing_url=listing.url,
                customer_text=latest_text,
                reason=reason,
            )
            return ProcessResult(status="escalated", escalation_reason=reason, provider=decision.provider_used)

        allow_sbp = bool(
            PAYMENT_STAGE_RE.search(latest_text)
            or (deal.delivery_date_text and (deal.delivery_address or deal.delivery_mode in ("pickup", "ask_recipient_by_phone")))
        )
        sad_flag = is_sad_context(latest_text) or is_sad_context(hist_blob)
        clean_reply = sanitize_outgoing_reply(
            decision.reply_text,
            already_greeted=already_greeted,
            allow_sbp_phone=allow_sbp,
            sad_context=sad_flag,
        )
        # Deterministically mention the 6 500 RUB gift bonus cleanly BEFORE any trailing question (no "? —" or extra ")")
        has_secateurs_tier = (
            decision.action == "reply"
            and (
                any((q.discounted_10pct_rub or q.primary.wrapped_bouquet_rub) >= 6500 for q in quotes)
                or ("секатор" in budget_upsell_note.lower())
            )
        )
        if has_secateurs_tier and "секатор" not in clean_reply.lower():
            bonus_sent = "А ещё положим секатор и доп. средство для ухода в подарок."
            q_match = re.search(r"([.!)])(\s+[^.!?]+\?)$", clean_reply)
            if q_match:
                idx = q_match.start(2)
                clean_reply = f"{clean_reply[:idx].rstrip(' .?!')}. {bonus_sent}{clean_reply[idx:]}"
            elif clean_reply.endswith("?"):
                prev_end = max(clean_reply.rfind(". "), clean_reply.rfind(") "), clean_reply.rfind("! "))
                if prev_end != -1:
                    clean_reply = f"{clean_reply[:prev_end + 1]} {bonus_sent} {clean_reply[prev_end + 2:]}"
                else:
                    clean_reply = f"{clean_reply} {bonus_sent}"
            else:
                clean_reply = f"{clean_reply.rstrip(' .)')}. {bonus_sent}"
            clean_reply = sanitize_outgoing_reply(clean_reply, already_greeted=False, allow_sbp_phone=allow_sbp, sad_context=sad_flag)

        if self._dry_run:
            return ProcessResult(
                status="dry_run",
                reply_text=clean_reply,
                provider=decision.provider_used,
                sent_photo_ids=list(decision.attach_photo_ids),
            )

        try:
            sent_id = self._avito.send_text(chat_id, clean_reply)
            self._store.record_bot_reply(chat_id, sent_id, clean_reply, created_ts=now)
        except AvitoApiError as err:
            reason = f"Ошибка отправки в Авито (HTTP {err.status_code}): {err.detail}"
            # Pause chat for 15 min so polling loop never spams Telegram every 20s on HTTP 402
            self._store.pause_for_human(chat_id, duration_sec=900, now_ts=now)
            self._crm.send_escalation(
                chat_id=chat_id,
                customer_name=customer_name,
                listing_title=listing.title,
                listing_url=listing.url,
                customer_text=latest_text,
                reason=reason,
                draft_reply=clean_reply,
            )
            return ProcessResult(
                status="send_failed_escalated",
                reply_text=clean_reply,
                provider=decision.provider_used,
                escalation_reason=reason,
            )

        sent_photos: list[str] = []
        if self._catalog is not None and decision.attach_photo_ids and hasattr(self._avito, "send_image"):
            for pid in decision.attach_photo_ids[:2]:
                img_path = self._catalog.resolve_photo_path(pid)
                if img_path is None:
                    continue
                try:
                    img_msg_id = self._avito.send_image(chat_id, img_path)
                    self._store.record_bot_reply(chat_id, img_msg_id, f"[Фото букета {pid}]", created_ts=now)
                    sent_photos.append(pid)
                except AvitoApiError as img_err:
                    self._crm.send_escalation(
                        chat_id=chat_id,
                        customer_name=customer_name,
                        listing_title=listing.title,
                        listing_url=listing.url,
                        customer_text=latest_text,
                        reason=f"Текст отправлен, но фото {pid} не загрузилось (HTTP {img_err.status_code}): {img_err.detail}",
                    )
            if sent_photos:
                deal.sent_photo_ids = list(dict.fromkeys([*deal.sent_photo_ids, *sent_photos]))
                self._store.save_deal_state(chat_id, deal)

        has_confirmed_logistics = bool(
            deal.delivery_date_text
            and (deal.delivery_address or deal.recipient_phone or deal.delivery_mode == "pickup")
        )
        if decision.order_ready_summary and has_confirmed_logistics:
            self._crm.send_order_card(
                chat_id=chat_id,
                customer_name=customer_name,
                listing_title=listing.title,
                order_summary=decision.order_ready_summary,
            )

        if decision.action == "escalate_after_reply" or any(q.requires_manager_quote for q in quotes):
            reason = decision.escalation_reason or "Нужно подтверждение цены/фото от живого флориста"
            self._store.pause_for_human(chat_id, duration_sec=self._human_pause_sec, now_ts=now)
            self._crm.send_escalation(
                chat_id=chat_id,
                customer_name=customer_name,
                listing_title=listing.title,
                listing_url=listing.url,
                customer_text=latest_text,
                reason=reason,
                draft_reply=clean_reply,
            )
            return ProcessResult(
                status="escalated",
                reply_text=clean_reply,
                provider=decision.provider_used,
                escalation_reason=reason,
                sent_photo_ids=sent_photos,
            )

        return ProcessResult(
            status="replied",
            reply_text=clean_reply,
            provider=decision.provider_used,
            sent_photo_ids=sent_photos,
        )

    def _check_hard_escalation(self, text: str) -> str:
        if COMPLAINT_RE.search(text):
            return "Претензия / негатив клиента — подключитесь лично"
        if GALLERY_PHOTO_INDEX_RE.search(text):
            return "Клиент спрашивает стоимость по конкретному номеру фото из карусели объявления (бот не видит всю галерею)"
        if LIVE_FRIDGE_PHOTO_RE.search(text):
            return "Клиент просит живое фото цветов из холодильника / витрины прямо сейчас"
        if OVER_10PCT_DISCOUNT_RE.search(text):
            return "Клиент просит скидку больше 10% — нужно согласование руководства"
        return ""

    def _polite_handoff_line(self, text: str, *, already_greeted: bool, customer_name: str) -> str:
        prefix = "" if already_greeted else f"Здравствуйте{f', {customer_name}' if customer_name else ''}! "
        if COMPLAINT_RE.search(text):
            return f"{prefix}Очень жаль, что так вышло. Уже передала ваш чат руководителю салона — сейчас подключимся и всё решим."
        if GALLERY_PHOTO_INDEX_RE.search(text):
            return f"{prefix}Сейчас сверю именно это фото из объявления с витриной и через пару минут напишу точную цену)"
        if OVER_10PCT_DISCOUNT_RE.search(text):
            return f"{prefix}Скидку до 10% могу сделать сразу, а по большей скидке сейчас уточню у руководства и сразу отпишусь)"
        return f"{prefix}Сейчас сфотографируем цветы с витрины и сразу пришлю вам сюда)"

    def _deliver_and_escalate(
        self,
        *,
        chat_id: str,
        customer_name: str,
        listing: ListingContext,
        customer_text: str,
        ack_text: str,
        reason: str,
        now_ts: int,
    ) -> ProcessResult:
        clean_ack = sanitize_outgoing_reply(ack_text, already_greeted=self._store.already_greeted_recently(chat_id, now_ts=now_ts))
        self._store.pause_for_human(chat_id, duration_sec=self._human_pause_sec, now_ts=now_ts)

        if not self._dry_run:
            try:
                sent_id = self._avito.send_text(chat_id, clean_ack)
                self._store.record_bot_reply(chat_id, sent_id, clean_ack, created_ts=now_ts)
            except AvitoApiError as err:
                reason = f"{reason} + ошибка отправки HTTP {err.status_code}: {err.detail}"

        self._crm.send_escalation(
            chat_id=chat_id,
            customer_name=customer_name,
            listing_title=listing.title,
            listing_url=listing.url,
            customer_text=customer_text,
            reason=reason,
            draft_reply=clean_ack,
        )
        return ProcessResult(status="escalated", reply_text=clean_ack, escalation_reason=reason)
