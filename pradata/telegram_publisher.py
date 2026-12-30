from __future__ import annotations

import json
import mimetypes
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import unicodedata
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

from pradata.publication_policy import editorial_hold


MAX_TELEGRAM_CAPTION = 1024
PUBLICATION_WINDOW_DAYS = 10
PRIORITY_ORDER = {
    "critica": 0,
    "alta": 1,
    "informativa": 2,
}

TOPIC_LABELS = {
    "administracio": "Administració",
    "contractacio": "Contractació",
    "govern": "Govern municipal",
    "municipi": "Vida al municipi",
    "personal": "Personal i ocupació",
    "pressupost": "Pressupost i fiscalitat",
    "subvencions": "Subvencions",
    "terminis_i_propietats": "Terminis i propietats",
    "territori": "Territori i medi ambient",
    "urbanisme_i_obres": "Urbanisme i obres",
}

THEMES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("tv-3223", "Carretera TV-3223", (r"\btv[\s-]?3223\b", r"\b3223\b")),
    ("n-420", "Carretera N-420", (r"\bn[\s-]?420\b",)),
    ("ferrocarril", "Ferrocarril", (r"ferrocarr", r"\badif\b", r"t[uú]nel")),
    ("energia", "Energia", (r"e[oò]lic", r"fotovolta", r"l[ií]nia el[eè]ctrica")),
    ("incendis", "Prevenció d’incendis", (r"incendi", r"forestal")),
    ("aigua", "Aigua i sanejament", (r"\baigua", r"sanejament", r"hidrogr")),
    ("pressupost", "Pressupost municipal", (r"pressupost", r"plantilla")),
    ("piscina", "Piscina municipal", (r"piscina",)),
    ("fiscalitat", "Fiscalitat municipal", (r"impost", r"fiscal", r"padr[oó]")),
    ("personal", "Personal i ocupació", (r"ocupaci[oó]", r"personal", r"convocat[oò]ria", r"pla[cç]a")),
)


def clean_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def parse_datetime(value: Any) -> datetime | None:
    text = clean_text(value)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def iso_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def read_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ValueError(f"{path} no conté un objecte JSON.")
    return payload


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def verified_record(record: Any) -> bool:
    if not isinstance(record, dict) or record.get("status") != "verificat":
        return False
    return all(clean_text(record.get(field)) for field in ("id", "title", "source_name", "detected_at")) and bool(
        clean_text(record.get("published_at") or record.get("date"))
    )


def publication_key(record: dict[str, Any]) -> str:
    """Return a durable key when an upstream source changes its record ID."""
    source_id = clean_text(record.get("source_id")).lower()
    title = unicodedata.normalize("NFD", clean_text(record.get("title")).lower())
    title = "".join(char for char in title if not unicodedata.combining(char))
    published = clean_text(record.get("published_at") or record.get("date"))[:10]
    raw_url = clean_text(record.get("url"))
    try:
        parsed = urllib.parse.urlsplit(raw_url)
        query = urllib.parse.urlencode(
            sorted(
                (key, value)
                for key, value in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
                if not key.lower().startswith("utm_")
            )
        )
        url = urllib.parse.urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), parsed.path, query, ""))
    except ValueError:
        url = raw_url
    return "|".join((source_id, published, title, url))


def same_source_publication(key: str) -> tuple[str, str, str] | None:
    """Identify the dated document in its own source, independent of title edits."""
    parts = key.split("|", 3)
    if len(parts) != 4 or not parts[0] or not parts[1] or not parts[3]:
        return None
    source, published, _title, url = parts
    parsed = urllib.parse.urlsplit(url)
    path = parsed.path.rstrip("/")
    if parsed.hostname in {"cido.diba.cat", "www.cido.diba.cat"}:
        match = re.match(r"^/(normativa_local|oposicions)/(\d+)(?:/|$)", path)
        if match:
            path = f"/{match.group(1)}/{match.group(2)}"
    return source, published, urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, ""))


def notification_date() -> date:
    return datetime.now(ZoneInfo("Europe/Madrid")).date()


def recent_publication(record: dict[str, Any], today: date) -> bool:
    published_at = parse_datetime(record.get("published_at") or record.get("date"))
    if published_at is None:
        return False
    return 0 <= (today - published_at.date()).days < PUBLICATION_WINDOW_DAYS


def eligible_records(
    payload: dict[str, Any],
    state: dict[str, Any],
    forced_record_ids: set[str] | None = None,
    approved_council_urls: Iterable[str] = (),
    retrospective_record_ids: set[str] | None = None,
) -> tuple[list[dict[str, Any]], list[str], int]:
    activation = parse_datetime(state.get("activation_at"))
    if activation is None:
        raise ValueError("L'estat de Telegram no conté una data d'activació vàlida.")

    acknowledged = {clean_text(item) for item in state.get("acknowledged_ids", []) if clean_text(item)}
    sent_record_ids = {
        clean_text(record_id)
        for sent_message in state.get("sent", [])
        if isinstance(sent_message, dict)
        for record_id in sent_message.get("record_ids", [])
        if clean_text(record_id)
    }
    already_published = acknowledged | sent_record_ids
    acknowledged_publications = {
        clean_text(item)
        for item in state.get("acknowledged_publication_keys", [])
        if clean_text(item)
    }
    acknowledged_documents = {identity for key in acknowledged_publications
                              if (identity := same_source_publication(key)) is not None}
    candidates: list[dict[str, Any]] = []
    ignored_before_activation: list[str] = []
    rejected = 0

    records = payload.get("records", [])
    if not isinstance(records, list):
        raise ValueError("La resposta verificada no conté una llista de registres.")

    forced_record_ids = forced_record_ids or set()
    today = notification_date()
    for record in records:
        # Les actes històriques recuperades s'incorporen a l'arxiu, sense avís.
        if (
            isinstance(record, dict)
            and record.get("source_id") == "aoc-actes-ple"
            and clean_text(record.get("id")) not in forced_record_ids
        ):
            continue
        if not verified_record(record) or editorial_hold(record, approved_council_urls):
            rejected += 1
            continue
        record_id = clean_text(record["id"])
        key = publication_key(record)
        identity = same_source_publication(key)
        if (record_id in already_published or key in acknowledged_publications
                or (identity is not None and identity in acknowledged_documents)):
            continue
        published_at = parse_datetime(record.get('published_at') or record.get('date'))
        approved_retrospective = (
            record_id in (retrospective_record_ids or set())
            and record.get('verification_method') == 'manual_document_review'
            and published_at is not None
            and published_at.date() <= today
        )
        if not recent_publication(record, today) and not approved_retrospective:
            continue
        detected_at = parse_datetime(record.get("detected_at"))
        if (detected_at is None or published_at is None
                or detected_at.astimezone(ZoneInfo("Europe/Madrid")).date() < published_at.date()):
            rejected += 1
            continue
        if detected_at < activation:
            ignored_before_activation.append(record_id)
            continue
        candidates.append(record)
        already_published.add(record_id)
        acknowledged_publications.add(key)
        if identity is not None:
            acknowledged_documents.add(identity)

    candidates.sort(
        key=lambda item: (
            PRIORITY_ORDER.get(clean_text(item.get("priority")), 9),
            clean_text(item.get("detected_at")),
            clean_text(item.get("id")),
        )
    )
    return candidates, ignored_before_activation, rejected


def theme_for(record: dict[str, Any]) -> tuple[str, str]:
    searchable = " ".join(
        clean_text(record.get(field)).lower()
        for field in ("title", "summary", "registry", "topic")
    )
    for key, label, patterns in THEMES:
        if any(re.search(pattern, searchable, flags=re.IGNORECASE) for pattern in patterns):
            return key, label
    topic = clean_text(record.get("topic"))
    return f"record:{clean_text(record['id'])}", TOPIC_LABELS.get(topic, "Informació pública")


def entry_url(record: dict[str, Any], base_url: str) -> str:
    entry_id = clean_text(record.get("public_entry_id")) or f"pradata-{clean_text(record['id'])}"
    entry_id = urllib.parse.quote(entry_id, safe="-._~")
    return (
        f"{base_url.rstrip('/')}/fitxa/{entry_id}"
        "?utm_source=telegram&utm_medium=channel&utm_campaign=pradata&preview=4"
    )


def display_date(value: Any) -> str:
    text = clean_text(value)
    match = re.match(r"^(\d{4})-(\d{2})-(\d{2})", text)
    if not match:
        return text or "no indicada"
    return f"{match.group(3)}.{match.group(2)}.{match.group(1)}"


def record_dates(record: dict[str, Any]) -> str:
    published = display_date(record.get("published_at") or record.get("date"))
    detected = display_date(record.get("detected_at"))
    return (f"Publicació oficial: {published} · Detectada: {detected}\n"
            f"Publicada a Telegram: {notification_date():%d.%m.%Y}")


def caption_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def shorten_caption_field(text: str, limit: int) -> str:
    if caption_length(text) <= limit:
        return text
    prefix = text.encode("utf-16-le")[: (limit - 1) * 2].decode("utf-16-le", errors="ignore")
    if text[len(prefix):] and not text[len(prefix):].startswith(" "):
        prefix = prefix.rpartition(" ")[0] or prefix
    return prefix.rstrip() + "…"


def render_notification(
    record: dict[str, Any], base_url: str, channel_url: str, *, retrospective: bool = False,
) -> tuple[str, str]:
    url = entry_url(record, base_url)
    title = shorten_caption_field(clean_text(record["title"]), 200)
    source = shorten_caption_field(clean_text(record["source_name"]), 120)
    recovery = "\nRecuperada en la revisió retrospectiva de 7 dies." if record.get("recovered") else ""
    notice = "🟢 Document oficial recuperat" if retrospective else "🟢 Nova publicació verificada"
    dates = (
        f"Publicat a la font oficial: {display_date(record.get('published_at') or record.get('date'))}\n"
        f"Localitzat el {display_date(record.get('detected_at'))} en una revisió retrospectiva.\n"
        f"Publicada a Telegram: {notification_date():%d.%m.%Y}"
        if retrospective else record_dates(record)
    )
    heading = (
        f"{notice}\n\n"
        f"{title}\n\n"
        f"{dates}\n"
        f"Font: {source}{recovery}\n\n"
    )
    footer = (
        f"\n\n👉 Veure la publicació a Pradell360:\n{url}"
        f"\n\n📲 Rep totes les novetats al canal de Telegram:\n{channel_url}"
    )
    budget = MAX_TELEGRAM_CAPTION - caption_length(heading + footer)
    if budget < 1:
        raise ValueError("Els enllaços i les dades del registre superen la mida del peu de foto de Telegram.")
    summary = clean_text(record.get("summary")) or "Consulta la fitxa per veure'n el detall."
    return heading + shorten_caption_field(summary, budget) + footer, url


def fetch_json(url: str, timeout: int = 30) -> dict[str, Any]:
    separator = "&" if "?" in url else "?"
    request = urllib.request.Request(
        f"{url}{separator}v={int(time.time())}",
        headers={
            "Accept": "application/json",
            "Cache-Control": "no-cache",
            "User-Agent": "PRADATA-Telegram/1.0",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.load(response)
    if not isinstance(payload, dict):
        raise ValueError("L'API verificada no ha retornat un objecte JSON.")
    return payload


def wait_for_payload(
    api_url: str,
    expected_updated_at: str,
    wait_seconds: int,
    poll_seconds: int,
) -> dict[str, Any]:
    expected = parse_datetime(expected_updated_at)
    deadline = time.monotonic() + max(0, wait_seconds)
    detail = "sense resposta"

    while True:
        seconds_left = deadline - time.monotonic()
        try:
            payload = fetch_json(api_url, timeout=max(1, min(30, seconds_left)))
            last_updated = clean_text(payload.get("meta", {}).get("updated_at"))
            current = parse_datetime(last_updated)
            if expected is None or (current is not None and current >= expected):
                return payload
            detail = f"versió disponible: {last_updated or 'sense data'}"
        except (OSError, ValueError) as error:
            detail = clean_text(error)
        seconds_left = deadline - time.monotonic()
        if seconds_left <= 0:
            raise RuntimeError(
                f"Pradell360 no confirma l’actualització {expected_updated_at} ({detail})."
            )
        time.sleep(min(max(1, poll_seconds), seconds_left))


class EntryMetadata(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.canonical = ""
        self.image = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "link" and "canonical" in (values.get("rel") or "").lower().split():
            self.canonical = values.get("href") or ""
        if tag == "meta" and values.get("property") == "og:image":
            self.image = values.get("content") or ""


def entry_page_ready(html: str, url: str) -> bool:
    metadata = EntryMetadata()
    metadata.feed(html.split("</head>", 1)[0])
    try:
        requested = urllib.parse.urlsplit(url)
        canonical = urllib.parse.urlsplit(metadata.canonical)
        image = urllib.parse.urlsplit(metadata.image)
    except ValueError:
        return False

    hostname = (requested.hostname or "").removeprefix("www.")
    return (
        canonical.scheme == image.scheme == "https"
        and (canonical.hostname or "").removeprefix("www.") == hostname
        and (image.hostname or "").removeprefix("www.") == hostname
        and canonical.path.rstrip("/") == requested.path.rstrip("/")
        and bool(image.path.strip("/"))
    )


def wait_for_entry_page(url: str, wait_seconds: int, poll_seconds: int) -> None:
    deadline = time.monotonic() + max(0, wait_seconds)
    last_error = ""
    while True:
        try:
            separator = "&" if "?" in url else "?"
            request = urllib.request.Request(
                f"{url}{separator}v={int(time.time())}",
                headers={
                    "Cache-Control": "no-cache",
                    "User-Agent": "Mozilla/5.0 (compatible; PRADATA/1.0; +https://pradell360.cat/)",
                },
            )
            with urllib.request.urlopen(request, timeout=30) as response:
                html = response.read().decode("utf-8", errors="replace")
                if response.status == 200 and entry_page_ready(html, url):
                    return
                last_error = f"HTTP {response.status} o metadades incompletes"
        except (OSError, UnicodeError) as error:
            last_error = clean_text(error)
        if time.monotonic() >= deadline:
            raise RuntimeError(
                "La fitxa de Pradell360 encara no és publicable i Telegram no enviarà l’avís: "
                f"{url} ({last_error or 'sense resposta'})."
            )
        time.sleep(max(1, poll_seconds))


def telegram_photo_caption(text: str) -> str:
    if caption_length(text) > MAX_TELEGRAM_CAPTION:
        raise ValueError("El peu de foto de Telegram supera el límit de 1024 caràcters.")
    return text


def fetch_telegram_photo(photo_url: str) -> tuple[bytes, str, str]:
    request = urllib.request.Request(
        photo_url,
        headers={"User-Agent": "Mozilla/5.0 (compatible; PRADATA/1.0)"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        body = response.read()
        content_type = clean_text(response.headers.get("Content-Type")).split(";", 1)[0]
    if not body or not content_type.startswith("image/"):
        raise RuntimeError("La foto configurada per a Telegram no és una imatge vàlida.")
    extension = mimetypes.guess_extension(content_type) or ".jpg"
    return body, content_type, f"pradell360{extension}"


def send_telegram_photo(
    token: str,
    channel: str,
    text: str,
    photo_url: str,
) -> int:
    caption = telegram_photo_caption(text)
    photo, content_type, filename = fetch_telegram_photo(photo_url)
    boundary = f"----PRADATA{int(time.time() * 1000)}"
    parts: list[bytes] = []

    def field(name: str, value: str) -> None:
        parts.extend(
            [
                f"--{boundary}\r\n".encode(),
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(),
                value.encode("utf-8"),
                b"\r\n",
            ]
        )

    field("chat_id", channel)
    field("caption", caption)
    field("show_caption_above_media", "false")
    parts.extend(
        [
            f"--{boundary}\r\n".encode(),
            (
                f'Content-Disposition: form-data; name="photo"; filename="{filename}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n"
            ).encode(),
            photo,
            b"\r\n",
            f"--{boundary}--\r\n".encode(),
        ]
    )
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendPhoto",
        data=b"".join(parts),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as error:
        description = ""
        try:
            description = clean_text(json.loads(error.read().decode("utf-8")).get("description"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            pass
        raise RuntimeError(
            f"Telegram ha respost HTTP {error.code}: {description or 'error no detallat'}"
        ) from None
    result = payload.get("result")
    if not payload.get("ok") or not isinstance(result, dict) or not result.get("photo"):
        raise RuntimeError("Telegram no ha confirmat l'enviament de la foto.")
    message_id = result.get("message_id")
    if not isinstance(message_id, int):
        raise RuntimeError("Telegram no ha retornat l'identificador del missatge amb foto.")
    return message_id


def delete_telegram_message(token: str, channel: str, message_id: int) -> None:
    body = json.dumps({"chat_id": channel, "message_id": message_id}).encode("utf-8")
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/deleteMessage",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        payload = json.load(response)
    if not payload.get("ok") or payload.get("result") is not True:
        raise RuntimeError(f"Telegram no ha confirmat l'eliminació del missatge {message_id}.")


def edit_telegram_photo(token: str, channel: str, message_id: int, text: str, photo_url: str) -> int:
    body = json.dumps(
        {
            "chat_id": channel,
            "message_id": message_id,
            "media": {
                "type": "photo",
                "media": photo_url,
                "caption": telegram_photo_caption(text),
                "show_caption_above_media": False,
            },
        },
        ensure_ascii=False,
    ).encode("utf-8")
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/editMessageMedia",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as error:
        description = ""
        try:
            description = clean_text(json.loads(error.read().decode("utf-8")).get("description"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            pass
        if error.code == 400 and "message is not modified" in description.lower():
            return message_id
        raise RuntimeError(f"Telegram ha respost HTTP {error.code}: {description or 'error no detallat'}") from None
    except urllib.error.URLError as error:
        raise RuntimeError(f"No s'ha pogut contactar amb Telegram: {clean_text(error.reason)}") from None

    result = payload.get("result")
    if (not payload.get("ok") or not isinstance(result, dict)
            or result.get("message_id") != message_id or not result.get("photo")):
        raise RuntimeError("Telegram no ha confirmat l’edició amb foto del missatge.")
    return message_id


def publish_payload(
    payload: dict[str, Any],
    config: dict[str, Any],
    state_path: Path,
    send: Callable[[str, str, str], int],
    *,
    verify_entry: Callable[[str], None] | None = None,
    dry_run: bool = False,
    defer_unavailable: bool = False,
) -> dict[str, Any]:
    state = read_json(state_path)
    forced_record_ids = {
        clean_text(value)
        for value in config.get("forced_record_ids", [])
        if clean_text(value)
    }
    retrospective_record_ids = {
        clean_text(value)
        for value in config.get("retrospective_record_ids", [])
        if clean_text(value)
    }
    candidates, ignored, rejected = eligible_records(
        payload, state, forced_record_ids, config.get("approved_council_urls", []),
        retrospective_record_ids=retrospective_record_ids,
    )
    limit = max(1, int(config.get("max_messages_per_run", 3)))
    notifications = candidates[:limit]
    base_url = clean_text(config.get("pradell360_base_url"))
    channel = clean_text(config.get("channel"))
    channel_url = clean_text(config.get("channel_url"))
    if not base_url.startswith("https://"):
        raise ValueError("L'adreça base de Pradell360 ha de ser HTTPS.")
    if not channel.startswith("@"):
        raise ValueError("El canal de Telegram ha de tenir el format @nomdelcanal.")
    if not channel_url:
        channel_url = f"https://t.me/{channel.removeprefix('@')}"
    if not channel_url.startswith("https://t.me/"):
        raise ValueError("L'enllaç de subscripció ha de ser una adreça HTTPS de t.me.")

    result = {
        "verified": sum(1 for item in payload.get("records", []) if verified_record(item)),
        "eligible": len(candidates),
        "ignored_before_activation": len(ignored),
        "rejected": rejected,
        "notifications": len(notifications),
        "sent": 0,
        "deferred": [],
    }
    if dry_run:
        result["messages"] = [render_notification(record, base_url, channel_url, retrospective=record['id'] in retrospective_record_ids)[0] for record in notifications]
        return result

    acknowledged = {clean_text(item) for item in state.get("acknowledged_ids", []) if clean_text(item)}
    acknowledged_publications = {
        clean_text(item)
        for item in state.get("acknowledged_publication_keys", [])
        if clean_text(item)
    }
    acknowledged.update(ignored)
    state["acknowledged_ids"] = sorted(acknowledged)
    state["last_checked_at"] = iso_now()
    state["source_updated_at"] = clean_text(payload.get("meta", {}).get("updated_at"))
    if ignored:
        write_json_atomic(state_path, state)

    sent_log = state.setdefault("sent", [])
    if not isinstance(sent_log, list):
        sent_log = []
        state["sent"] = sent_log

    for record in notifications:
        text, preview_url = render_notification(record, base_url, channel_url, retrospective=record['id'] in retrospective_record_ids)
        if verify_entry is not None:
            try:
                verify_entry(preview_url)
            except RuntimeError:
                if not defer_unavailable:
                    raise
                result["deferred"].append({"id": clean_text(record["id"])})
                continue
        message_id = send(channel, text, preview_url)
        sent_at = iso_now()
        record_id = clean_text(record["id"])
        key = publication_key(record)
        acknowledged.add(record_id)
        acknowledged_publications.add(key)
        sent_log.append(
            {
                "sent_at": sent_at,
                "message_id": message_id,
                "record_ids": [record_id],
                "publication_keys": [key],
                "theme": theme_for(record)[0],
            }
        )
        state["acknowledged_ids"] = sorted(acknowledged)
        state["acknowledged_publication_keys"] = sorted(acknowledged_publications)
        state["sent"] = sent_log[-2000:]
        state["last_sent_at"] = sent_at
        write_json_atomic(state_path, state)
        result["sent"] += 1

    state["acknowledged_ids"] = sorted(acknowledged)
    state["acknowledged_publication_keys"] = sorted(acknowledged_publications)
    state["last_checked_at"] = iso_now()
    state["deferred_record_ids"] = [item["id"] for item in result["deferred"]]
    if not result["deferred"]:
        state["last_success_at"] = state["last_checked_at"]
    state["source_updated_at"] = clean_text(payload.get("meta", {}).get("updated_at"))
    write_json_atomic(state_path, state)
    return result
