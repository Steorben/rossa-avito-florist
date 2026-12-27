from __future__ import annotations

import json
from pathlib import Path
import re

from rossa_florist.domain import BouquetCatalogItem

PHOTO_REQUEST_RE = re.compile(
    r"(?:покаж[ите]*|скинь[те]*|пришл[ите]*|отправь[те]*|есть\s+(?:пример|фото|вариант)|какие\s+(?:есть\s+)?букеты|подбер[ите]*\s+букет)",
    re.I,
)

FLOWER_STEMS = (
    "пион",
    "гортенз",
    "эксплор",
    "кэндил",
    "кендил",
    "мандарин",
    "ред монст",
    "хризантем",
    "кустов",
    "пионовид",
    "диантус",
    "гипсофил",
    "хлопок",
    "эустом",
    "нобилис",
    "сини",
    "роз",
)

COLOR_STEMS = ("син", "голуб", "бордов", "красн", "бел", "кремов")


def customer_asked_for_bouquet_examples(text: str) -> bool:
    return bool(PHOTO_REQUEST_RE.search(text or ""))


class BouquetCatalog:
    """Deep module indexing local server bouquet photos with verified compositions and +5% prices."""

    def __init__(self, items: list[BouquetCatalogItem], photos_dir: Path) -> None:
        self._items = {it.id: it for it in items}
        self._photos_dir = photos_dir

    @classmethod
    def from_json(cls, json_path: str | Path, photos_dir: str | Path) -> BouquetCatalog:
        p = Path(json_path)
        if not p.exists():
            return cls([], Path(photos_dir))
        raw = json.loads(p.read_text(encoding="utf-8"))
        entries = raw.get("bouquets", raw) if isinstance(raw, dict) else raw
        items = [BouquetCatalogItem.model_validate(x) for x in entries]
        return cls(items, Path(photos_dir))

    def get(self, photo_id: str) -> BouquetCatalogItem | None:
        item = self._items.get(photo_id)
        if item and item.in_stock:
            return item
        return None

    def resolve_photo_path(self, photo_id: str) -> Path | None:
        item = self.get(photo_id)
        if not item:
            return None
        candidate = self._photos_dir / item.filename
        return candidate if candidate.exists() else None

    def match(
        self,
        query_text: str,
        *,
        target_budget_rub: int | None = None,
        exclude_ids: list[str] | None = None,
        limit: int = 4,
    ) -> list[BouquetCatalogItem]:
        excluded = set(exclude_ids or [])
        low_q = (query_text or "").lower()
        wanted_tokens = [tok for tok in FLOWER_STEMS if tok in low_q]
        wanted_colors = [c for c in COLOR_STEMS if c in low_q]

        scored: list[tuple[float, BouquetCatalogItem]] = []
        for item in self._items.values():
            if not item.in_stock or item.id in excluded:
                continue
            title_low = item.title.lower()
            hay = f"{title_low} {item.composition.lower()}"

            # Never confuse real peonies with peony-shaped spray roses
            if "пион" in wanted_tokens and "пионовид" not in low_q and not re.search(r"\bпион(?!овид)", hay):
                continue

            flower_score = 0.0
            for tok in wanted_tokens:
                if tok in hay:
                    flower_score += 25.0
                if tok in title_low:
                    flower_score += 20.0

            # Never return completely unrelated flowers (e.g. chrysanthemums for roses) just because price matches!
            if wanted_tokens and flower_score == 0.0:
                continue

            score = flower_score
            for col in wanted_colors:
                if col in hay:
                    score += 8.0

            if "бигуд" in low_q and "хризантем" in hay:
                if "одноголов" in hay or "кустов" in hay:
                    score += 18.0
                if any(m in hay for m in ("хлоп", "гортенз", "кэндил", "роза ")):
                    score -= 22.0

            if target_budget_rub and target_budget_rub > 0:
                diff_ratio = abs(item.price_rub - target_budget_rub) / float(target_budget_rub)
                if diff_ratio <= 0.25:
                    score += 30.0 * (1.0 - diff_ratio)
                elif item.price_rub > target_budget_rub * 1.35:
                    score -= 20.0

            if score > 0 or (not wanted_tokens and target_budget_rub):
                scored.append((score, item))

        scored.sort(key=lambda pair: (-pair[0], pair[1].price_rub))
        return [it for _, it in scored[:limit]]
