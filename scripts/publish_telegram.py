from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pradata.telegram_publisher import (  # noqa: E402
    clean_text,
    publish_payload,
    read_json,
    send_telegram_photo,
    wait_for_entry_page,
    wait_for_payload,
)


def arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Publica a Telegram només les novetats verificades de Pradell360."
    )
    parser.add_argument("--config", type=Path, default=ROOT / "config" / "telegram.json")
    parser.add_argument("--state", type=Path, default=ROOT / "data" / "telegram-state.json")
    parser.add_argument("--expected-data", type=Path, default=ROOT / "data" / "records.json")
    parser.add_argument("--pages-url", default="")
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args()


def notification_photo_url(config: dict, today: date | None = None) -> str:
    """Use the corrected seasonal artwork through Epiphany, then restore the default."""
    today = today or datetime.now(ZoneInfo("Europe/Madrid")).date()
    base_url = clean_text(config.get("pradell360_base_url")).rstrip("/")
    if base_url == "https://pradell360.cat" and date(2026, 12, 12) <= today < date(2027, 1, 7):
        return f"{base_url}/pradell360-nadal-degradat-escut-2026.png"
    return clean_text(config.get("photo_url"))


def main() -> int:
    args = arguments()
    config = read_json(args.config)
    editorial_path = ROOT / "config" / "editorial.json"
    if editorial_path.is_file():
        config["approved_council_urls"] = read_json(editorial_path).get("approved_council_urls", [])
    if not config.get("enabled", False) and not args.dry_run:
        print("Telegram desactivat a config/telegram.json; no s'envia res.")
        return 0
    if not config.get("enabled", False):
        print("Telegram desactivat; la simulació continua sense enviar res.")

    expected = read_json(args.expected_data)
    expected_updated_at = clean_text(expected.get("meta", {}).get("updated_at"))
    try:
        payload = wait_for_payload(
            clean_text(config.get("verified_api_url")),
            expected_updated_at,
            int(config.get("api_wait_seconds", 60)),
            int(config.get("api_poll_seconds", 10)),
        )
    except RuntimeError as error:
        if not args.pages_url.strip():
            raise
        print(f"::warning::{error} Es consultaran els registres verificats de GitHub Pages.")
        payload = expected

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token and not args.dry_run:
        raise RuntimeError(
            "Falta el secret TELEGRAM_BOT_TOKEN. El publicador no ha enviat cap missatge."
        )

    def send(channel: str, text: str, _preview_url: str) -> int:
        return send_telegram_photo(
            token,
            channel,
            text,
            notification_photo_url(config),
        )

    def verify_entry(url: str) -> None:
        wait_for_entry_page(
            url,
            int(config.get("entry_wait_seconds", 300)),
            int(config.get("entry_poll_seconds", 10)),
        )

    result = publish_payload(
        payload,
        config,
        args.state,
        send,
        verify_entry=verify_entry if not args.dry_run else None,
        dry_run=args.dry_run,
        defer_unavailable=True,
    )
    if not args.dry_run and args.pages_url.strip():
        state = read_json(args.state)
        state["pages_url"] = args.pages_url.strip()
        state["pages_verified_at"] = state.get("last_success_at", "")
        args.state.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        "Telegram · "
        f"{result['verified']} registres verificats, "
        f"{result['eligible']} novetats elegibles, "
        f"{result['notifications']} missatges preparats, "
        f"{result['sent']} enviats, "
        f"{result['ignored_before_activation']} anteriors a l'activació ignorats, "
        f"{result['rejected']} registres descartats."
    )
    for item in result.get("deferred", []):
        print(f"::warning::Avís pendent: {item['id']}. La fitxa pública encara no s’ha pogut confirmar.")
    if args.dry_run and result.get("messages"):
        for index, message in enumerate(result["messages"], start=1):
            print(f"\n--- Simulació {index} ---\n{message}")
    if args.dry_run:
        print("Simulació completada: no s'ha enviat res ni s'ha modificat l'estat.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as error:
        print(f"ERROR Telegram: {error}", file=sys.stderr)
        raise SystemExit(1)
