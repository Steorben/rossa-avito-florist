from __future__ import annotations

import argparse
import os
from pathlib import Path
import tempfile
import time

from rossa_florist.avito_adapter import AvitoAdapter, parse_listing_context
from rossa_florist.calculator import BouquetCalculator
from rossa_florist.catalog import BouquetCatalog
from rossa_florist.domain import DealState, ListingContext
from rossa_florist.florist_llm import FloristBrain
from rossa_florist.memory import SessionStore
from rossa_florist.orchestrator import FloristOrchestrator
from rossa_florist.telegram_crm import TelegramCrmNotifier


def _load_dotenv_if_present(env_path: Path) -> None:
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


class _ConsoleAvitoStub:
    def send_text(self, chat_id: str, text: str) -> str:
        return f"sim_{chat_id}_{int(time.time() * 1000)}"

    def send_image(self, chat_id: str, image_path: str | Path) -> str:
        print(f"  [AVITO PHOTO ATTACHED]: {Path(image_path).name}")
        return f"sim_img_{chat_id}_{int(time.time() * 1000)}"


class _ConsoleCrmStub:
    def send_escalation(self, **kwargs) -> None:
        print(f"  [TELEGRAM ALERT -> @RossaCRM_BOT]: {kwargs.get('reason')}")

    def send_order_card(self, **kwargs) -> None:
        print(f"  [TELEGRAM ORDER -> @RossaCRM_BOT]: {kwargs.get('order_summary')}")


def run_simulation(root: Path) -> int:
    keys = [k for k in os.environ.get("GEMINI_API_KEYS", "").split(",") if k.strip()]
    models = [m for m in os.environ.get("GEMINI_MODELS", "").split(",") if m.strip()] or None
    if not keys:
        print("ERROR: GEMINI_API_KEYS is required to run --simulate")
        return 1

    calc = BouquetCalculator.from_yaml(root / "config" / "pricing.yaml")
    catalog = BouquetCatalog.from_json(
        root / "config" / "bouquets_catalog.json",
        root / os.environ.get("ROSSA_PHOTOS_DIR", "bouquet_photos"),
    )
    brain = FloristBrain(api_keys=keys, models=models)

    with tempfile.TemporaryDirectory() as tmp:
        store = SessionStore(Path(tmp) / "sim.sqlite3")
        orch = FloristOrchestrator(
            store=store,
            calculator=calc,
            brain=brain,
            avito=_ConsoleAvitoStub(),
            crm=_ConsoleCrmStub(),
            catalog=catalog,
            shop_user_id=360332467,
        )

        scenarios = [
            {
                "title": "1. Кейс Андрея: живой стиль без клише + память на 24 января + доставка-сюрприз по номеру девушки",
                "chat_id": "sim_andrey",
                "customer": "Андрей",
                "listing": ListingContext(item_id=4433334690, title="Пионовидные розы букет / бесплатная доставка", price_rub=500),
                "preset_deal": DealState(bouquet_summary="Букет кустовых пионовидных роз Грув", agreed_price_rub=3990, delivery_date_text="24 января"),
                "turns": [
                    "Хорошо 24 января. И надо будет доставку сделать",
                    "Надо будет еще уточнить ну скорее всего в районе обеда. Получится так я вам номер телефона девушки скину вы у нее всё уточните? Просто спросите доставка цветов куда и когда будет лучше?",
                ],
            },
            {
                "title": "2. Наценка +5% и упаковка/доставка В ПОДАРОК: 25 Ред Монстер и 25 Эксплорер",
                "chat_id": "sim_roses",
                "customer": "Дмитрий",
                "listing": ListingContext(item_id=8644881461, title="Розы Ред Монстер красные пионовидные Эквадор", price_rub=335),
                "preset_deal": None,
                "turns": [
                    "Добрый день! Сколько выйдут 25 роз Ред Монстер и 25 роз Эксплорер?",
                    "А точно Ред Монстер будут свежие и с зелёной серединкой как на фото? Немного сомневаюсь, подумаю до вечера",
                ],
            },
            {
                "title": "3. Бигуди нет в наличии -> предложение Алтай (320 ₽) / одноголовой (350 ₽)",
                "chat_id": "sim_bigudi",
                "customer": "Ирина",
                "listing": ListingContext(item_id=4464680029, title="Хризантема шаровидная букет", price_rub=350),
                "preset_deal": None,
                "turns": [
                    "Здравствуйте! Есть 9 хризантем Бигуди?",
                ],
            },
            {
                "title": "4. Пионы 750 ₽ + 5% на букет без скидок на объём",
                "chat_id": "sim_peony",
                "customer": "Марина",
                "listing": ListingContext(item_id=3889126608, title="Пионы по 750 21/31/51 доставка Астрахань", price_rub=750),
                "preset_deal": None,
                "turns": [
                    "Здравствуйте! Сколько будут стоить 7 пионов? А на 15 штук сделаете скидку?",
                ],
            },
        ]

        ts = 1_766_400_000
        for sc in scenarios:
            print("\n" + "=" * 72)
            print(sc["title"])
            cid = sc["chat_id"]
            store.ensure_session(cid, customer_name=sc["customer"], listing=sc["listing"])
            if sc["preset_deal"]:
                store.save_deal_state(cid, sc["preset_deal"])
            raw_feed: list[dict] = []
            for idx, user_msg in enumerate(sc["turns"], 1):
                ts += 600
                raw_feed.append({"id": f"{cid}_u{idx}", "author_id": 1001, "type": "text", "created": ts, "content": {"text": user_msg}})
                if cid == "sim_andrey" and idx == 2:
                    raw_feed.append({"id": f"{cid}_sys", "author_id": 1001, "type": "system", "created": ts + 1, "content": {"text": "[Системное сообщение] Переходить в другие мессенджеры опасно"}})
                print(f"\n[Клиент]: {user_msg}")
                res = orch.process_chat(
                    chat_id=cid,
                    customer_name=sc["customer"],
                    listing=sc["listing"],
                    raw_messages=raw_feed,
                    now_ts=ts + 5,
                )
                print(f"[Флорист | status={res.status} | model={res.provider or 'hard-rule'}]: {res.reply_text}")
                print(f"  [Память DealState]: {store.get_deal_state(cid).model_dump_json()}")
                if res.reply_text:
                    raw_feed.append({"id": f"sim_{cid}_{idx}", "author_id": 360332467, "type": "text", "created": ts + 6, "content": {"text": res.reply_text}})
                    store.record_bot_reply(cid, f"sim_{cid}_{idx}", res.reply_text, created_ts=ts + 6)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="ROSSA Avito AI Florist v2")
    parser.add_argument("--simulate", action="store_true", help="Run multi-turn sandbox dialogs without touching Avito")
    parser.add_argument("--once", action="store_true", help="Process current unread Avito chats once and exit")
    parser.add_argument("--daemon", action="store_true", help="Run continuous polling loop")
    parser.add_argument("--dry-run", action="store_true", help="Read chats and generate replies without sending to Avito")
    args = parser.parse_args()

    root = Path(__file__).resolve().parents[2]
    _load_dotenv_if_present(root / ".env")

    if args.simulate:
        return run_simulation(root)

    dry_run = args.dry_run or os.environ.get("ROSSA_DRY_RUN", "true").lower() in ("1", "true", "yes")
    uid = int(os.environ.get("AVITO_USER_ID", "360332467"))
    avito = AvitoAdapter(
        client_id=os.environ["AVITO_CLIENT_ID"],
        client_secret=os.environ["AVITO_CLIENT_SECRET"],
        user_id=uid,
    )
    crm = TelegramCrmNotifier(
        bot_token=os.environ.get("TELEGRAM_BOT_TOKEN", ""),
        chat_ids=os.environ.get("TELEGRAM_CRM_CHAT_IDS", "").split(","),
    )
    store = SessionStore(root / os.environ.get("ROSSA_DB_PATH", "data/florist_sessions.sqlite3"))
    calc = BouquetCalculator.from_yaml(root / os.environ.get("ROSSA_PRICING_PATH", "config/pricing.yaml"))
    catalog = BouquetCatalog.from_json(
        root / os.environ.get("ROSSA_CATALOG_PATH", "config/bouquets_catalog.json"),
        root / os.environ.get("ROSSA_PHOTOS_DIR", "bouquet_photos"),
    )
    brain = FloristBrain(
        api_keys=os.environ.get("GEMINI_API_KEYS", "").split(","),
        models=[m for m in os.environ.get("GEMINI_MODELS", "").split(",") if m.strip()] or None,
    )
    orch = FloristOrchestrator(
        store=store,
        calculator=calc,
        brain=brain,
        avito=avito,
        crm=crm,
        catalog=catalog,
        shop_user_id=uid,
        dry_run=dry_run,
    )

    poll_sec = int(os.environ.get("ROSSA_POLL_INTERVAL_SEC", "20"))
    while True:
        for ch in avito.list_unread_chats():
            cid = str(ch.get("id") or "")
            if not cid:
                continue
            listing = parse_listing_context(ch)
            if listing.main_image_url:
                cached = store.get_cached_vision(listing.main_image_url)
                if cached is None:
                    cached = brain.describe_image(listing.main_image_url)
                    if cached:
                        store.save_cached_vision(listing.main_image_url, cached)
                listing.main_image_vision_note = cached or ""
            cust_name = next(
                (str(u.get("name") or "") for u in (ch.get("users") or []) if int(u.get("id") or 0) != uid),
                "",
            )
            msgs = avito.get_chat_messages(cid, limit=35)
            # Pre-cache Vision notes for recent incoming customer photos so FloristBrain sees what the buyer sent
            for m in msgs[-5:]:
                if m.get("type") == "image" and int(m.get("author_id") or 0) != uid:
                    sizes = ((m.get("content") or {}).get("image") or {}).get("sizes") or {}
                    if isinstance(sizes, dict) and sizes:
                        def _area(kv):
                            parts = str(kv[0]).lower().split("x")
                            return int(parts[0]) * int(parts[1]) if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit() else 0
                        url = str(max(sizes.items(), key=_area)[1])
                        if store.get_cached_vision(url) is None:
                            note = brain.describe_image(url)
                            if note:
                                store.save_cached_vision(url, note)
            res = orch.process_chat(chat_id=cid, customer_name=cust_name, listing=listing, raw_messages=msgs)
            print(f"[{cid}] {cust_name}: status={res.status} provider={res.provider} reply={res.reply_text[:90]}")
            if not dry_run and res.status in ("replied", "escalated"):
                avito.mark_read(cid)
        if args.once or not args.daemon:
            break
        time.sleep(poll_sec)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
