"""Editorial rules for public records and Telegram notices."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit


REMOVED_ENTRY_IDS = frozenset({
    "agenda-pradell-desembre-anunciada-novembre-2026",
    "avaria-aigua-pou-2026-11-30",
    "resultats-eleccions-generals-29n-2026",
    "premi-paisatge-priorat-montsant-siurana-2026",
    "casal-nadal-falset-transport-pradell-2026",
})
COUNCIL_NAME = re.compile(r"\bconsell comarcal (?:del )?priorat\b", re.IGNORECASE)
COUNCIL_BOPT_SLUG = re.compile(r"\bconsell-comarcal-(?:del-)?priorat\b", re.IGNORECASE)


def editorial_hold(record: dict[str, Any], approved_council_urls: Iterable[str] = ()) -> str:
    ids = {str(record.get(key) or "").removeprefix("pradata-")
           for key in ("id", "public_entry_id")}
    if ids & REMOVED_ENTRY_IDS:
        return "retirada"

    source_id = str(record.get("source_id") or "")
    sources = " ".join(str(record.get(key) or "")
                       for key in ("source_name", "source_label", "publisher"))
    if re.search(r"\bpregons?\b", sources, re.IGNORECASE):
        return "prego"

    urls = [str(record.get(key) or "").strip().rstrip("/")
            for key in ("url", "primary_source_url", "source_url")]
    attributed_to_council = str(record.get("summary") or "").split("atribuïda a ", 1)
    council = source_id == "consell-priorat" or bool(COUNCIL_NAME.search(sources))
    council = council or (
        len(attributed_to_council) == 2 and bool(COUNCIL_NAME.match(attributed_to_council[1]))
    )
    for url in urls:
        try:
            parsed = urlsplit(url)
        except ValueError:
            continue
        host = (parsed.hostname or "").removeprefix("www.")
        path = parsed.path.lower()
        parts = path.strip("/").split("/")
        if parts[:1] == ["s"]:
            parts = parts[1:]
        if host in {"t.me", "telegram.me", "telegram.dog"} and parts[:1] == ["pregonspradell"]:
            return "prego"
        if host == "pradelldelateixeta.cat" and "pregons" in path.split("/"):
            return "prego"
        if (host in {"priorat.cat", "priorat.eadministracio.cat"}
                or COUNCIL_BOPT_SLUG.search(path)):
            council = True

    if council:
        approved = {url.strip().rstrip("/") for url in approved_council_urls if isinstance(url, str)}
        if not any(url in approved for url in urls[:2] if url):
            return "aprovacio_consell"
    return ""
