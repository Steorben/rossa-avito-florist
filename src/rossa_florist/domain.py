from __future__ import annotations

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field


DeliveryMode = Literal["unknown", "city_delivery", "pickup", "ask_recipient_by_phone"]
ActionKind = Literal["reply", "escalate_after_reply", "escalate_silent"]


class ListingContext(BaseModel):
    """Metadata of the Avito listing from which the customer opened the chat."""

    model_config = ConfigDict(extra="ignore")

    item_id: int | str | None = None
    title: str = ""
    price_rub: int | None = None
    url: str = ""
    main_image_url: str = ""
    main_image_vision_note: str = ""


class ChatMessage(BaseModel):
    """Normalized chat message (Avito system warning banners are excluded upstream)."""

    model_config = ConfigDict(extra="ignore")

    msg_id: str
    role: Literal["customer", "florist"]
    text: str = ""
    image_urls: list[str] = Field(default_factory=list)
    image_vision_note: str = ""
    created_ts: int = 0


class DealState(BaseModel):
    """Long-lived per-chat memory persisted in SQLite across days and weeks."""

    model_config = ConfigDict(extra="ignore")

    bouquet_summary: str = ""
    agreed_price_rub: int | None = None
    target_budget_rub: int | None = None
    delivery_date_text: str = ""
    delivery_time_text: str = ""
    delivery_mode: DeliveryMode = "unknown"
    delivery_address: str = ""
    district_is_remote: bool = False
    is_repeat_customer: bool = False
    recipient_phone: str = ""
    reference_photo_notes: list[str] = Field(default_factory=list)
    sent_photo_ids: list[str] = Field(default_factory=list)
    off_hours_notice_date: str = ""


class PriceOption(BaseModel):
    """A concrete calculated stem-count option."""

    stem_count: int
    wrapped_bouquet_rub: int
    ribbon_only_rub: int
    delivery_fee_rub: int
    total_with_delivery_rub: int
    includes_free_gift_bundle: bool


class PriceQuote(BaseModel):
    """Deterministic calculation output passed into the LLM prompt so AI never does mental math."""

    flower_key: str
    flower_title: str
    requested_count: int
    in_stock: bool = True
    height_cm: int | None = None
    is_even_request: bool = False
    is_remote_district: bool = False
    is_preorder: bool = False
    is_repeat_order: bool = False
    requires_manager_quote: bool = False
    discounted_10pct_rub: int | None = None
    stock_or_preorder_note: str = ""
    primary: PriceOption
    odd_alternatives: list[PriceOption] = Field(default_factory=list)
    prompt_instruction: str = ""


class BouquetCatalogItem(BaseModel):
    """A real ROSSA bouquet photo stored locally on the server with verified composition and +5% price."""

    model_config = ConfigDict(extra="ignore")

    id: str
    filename: str
    title: str
    composition: str
    price_rub: int
    in_stock: bool = True
    gdrive_file_id: str = ""


class AgentDecision(BaseModel):
    """Strict structured output from the FloristBrain module (zero leaked flags in reply_text)."""

    model_config = ConfigDict(extra="ignore")

    action: ActionKind = "reply"
    reply_text: str = ""
    escalation_reason: str = ""
    doubt_detected: bool = False
    attach_photo_ids: list[str] = Field(default_factory=list)
    order_ready_summary: str = ""
    updated_deal: DealState | None = None
    provider_used: str = ""
