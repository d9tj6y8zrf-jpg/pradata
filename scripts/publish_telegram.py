from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pradata.telegram_publisher import (  # noqa: E402
    clean_text,
    entry_url,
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


def pending_batch_records(config, payload, state_path):
    batch = config.get("publication_batch")
    if not batch:
        return []
    state = read_json(state_path)
    sent = {
        record_id
        for message in state.get("sent", [])
        for record_id in message.get("record_ids", [])
    }
    pending = [record_id for record_id in batch["record_ids"] if record_id not in sent]
    if not pending:
        return []
    records = {record["id"]: record for record in payload.get("records", []) if record.get("id")}
    missing = [record_id for record_id in pending if record_id not in records]
    if missing:
        raise RuntimeError("Les fitxes de la publicació encara no són al conjunt verificat: " + ", ".join(missing))
    return [records[record_id] for record_id in pending]


def verify_batch_documents(records):
    urls = {
        url
        for record in records
        for url in [record["url"], *(source["url"] for source in record.get("related_sources", []))]
        if url.startswith("https://d9tj6y8zrf-jpg.github.io/pradata/documents/ftn-2023/") and url.endswith(".pdf")
    }
    if len({record["url"] for record in records} - urls):
        raise RuntimeError("La publicació té un annex principal sense verificar.")
    for url in sorted(urls):
        with urlopen(url, timeout=30) as response:
            if response.read(5) != b"%PDF-":
                raise RuntimeError("El PDF encara no està disponible: " + url)


def publish_batch(records, payload, config, state_path, send, verify_entry, dry_run):
    batches = [{**payload, "records": [record]} for record in records]
    simulations = [
        publish_payload(batch, config, state_path, send, dry_run=True)
        for batch in batches
    ]
    if any(item["notifications"] != 1 for item in simulations):
        raise RuntimeError("Hi ha una fitxa del lot que no és elegible per a Telegram.")
    if not dry_run:
        verify_batch_documents(records)
        for record in records:
            verify_entry(entry_url(record, config["pradell360_base_url"]))
        results = [publish_payload(batch, config, state_path, send) for batch in batches]
    else:
        results = simulations
    counts = ("verified", "eligible", "ignored_before_activation", "rejected", "notifications", "sent")
    return {
        **{key: sum(item[key] for item in results) for key in counts},
        "deferred": [value for item in results for value in item.get("deferred", [])],
        "messages": [value for item in results for value in item.get("messages", [])],
    }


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

    batch_records = pending_batch_records(config, payload, args.state)
    if batch_records:
        config["photo_url"] = config["publication_batch"]["photo_url"]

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
            clean_text(config.get("photo_url")),
        )

    def verify_entry(url: str) -> None:
        wait_for_entry_page(
            url,
            int(config.get("entry_wait_seconds", 300)),
            int(config.get("entry_poll_seconds", 10)),
        )

    if batch_records:
        result = publish_batch(
            batch_records, payload, config, args.state, send, verify_entry, args.dry_run,
        )
    else:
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
