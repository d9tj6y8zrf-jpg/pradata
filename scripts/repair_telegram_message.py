from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pradata.telegram_publisher import (  # noqa: E402
    Notification,
    clean_text,
    edit_telegram_photo,
    fetch_json,
    read_json,
    render_notification,
    theme_for,
    verified_record,
    wait_for_entry_page,
)


from pradata.publication_policy import editorial_hold  # noqa: E402


POOL_DESERT_NOTICE = {
    "id": "piscina-licitacio-deserta-2026",
    "public_entry_id": "piscina-licitacio-deserta-2026",
    "title": "La licitació de la nova piscina municipal queda deserta",
    "published_at": "2026-11-26",
    "detected_at": "2026-11-30",
    "source_name": "Contractació Pública · Ajuntament de Pradell de la Teixeta",
    "source_id": "contractacio",
    "url": "https://contractaciopublica.cat/ca/detall-publicacio/78fdfa2c-a6c2-4721-92c9-5239549fa4e9/300951850",
    "summary": (
        "L’Ajuntament declara deserta la licitació de 682.709,10 € amb IVA perquè "
        "no es va presentar cap oferta. El decret del 26 de novembre no fixa cap data "
        "per a una nova licitació."
    ),
    "topic": "piscina",
    "status": "verificat",
}


def arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Repara un avís existent perquè apunti a la fitxa de Pradell360.")
    parser.add_argument("--message-id", required=True, type=int)
    parser.add_argument("--record-id", required=True)
    parser.add_argument("--config", type=Path, default=ROOT / "config" / "telegram.json")
    return parser.parse_args()


def main() -> int:
    args = arguments()
    config = read_json(args.config)
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Falta el secret TELEGRAM_BOT_TOKEN.")
    if args.message_id == 82 and args.record_id == POOL_DESERT_NOTICE["id"]:
        record = POOL_DESERT_NOTICE
    else:
        payload = fetch_json(clean_text(config.get("verified_api_url")))
        record = next(
            (item for item in payload.get("records", [])
             if verified_record(item) and clean_text(item.get("id")) == args.record_id),
            None,
        )
    editorial_path = ROOT / "config" / "editorial.json"
    approved = read_json(editorial_path).get("approved_council_urls", []) if editorial_path.is_file() else []
    if record is None or editorial_hold(record, approved):
        raise RuntimeError(f"No s’ha trobat cap registre publicable amb l’identificador {args.record_id}.")
    theme, label = theme_for(record)
    notification = Notification(theme, label, (record,))
    text, preview_url = render_notification(
        notification,
        clean_text(config.get("pradell360_base_url")),
        clean_text(config.get("channel_url")),
    )
    wait_for_entry_page(
        preview_url,
        int(config.get("entry_wait_seconds", 300)),
        int(config.get("entry_poll_seconds", 10)),
    )
    edit_telegram_photo(
        token,
        clean_text(config.get("channel")),
        args.message_id,
        text,
        clean_text(config.get("photo_url")),
    )
    print(f"Missatge {args.message_id} reparat amb la fitxa {preview_url}.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError) as error:
        print(f"ERROR Telegram: {error}", file=sys.stderr)
        raise SystemExit(1)
