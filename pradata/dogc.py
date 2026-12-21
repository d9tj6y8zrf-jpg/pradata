"""Read the DOGC portal's official calendar and issue tables of contents."""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from typing import Any, Iterator

HOST = "portaldogc.gencat.cat"
API = f"https://{HOST}/eadop-rest/api/dogc/"


def request(endpoint: str, **fields: Any) -> dict[str, Any]:
    req = urllib.request.Request(
        API + endpoint,
        data=urllib.parse.urlencode({"language": "ca", **fields}).encode("ascii"),
        headers={"Accept": "application/json", "Origin": "https://dogc.gencat.cat",
                 "User-Agent": "PRADATA public DOGC source"},
    )
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=9) as response:
                obj = json.load(response)
            if not isinstance(obj, dict):
                raise ValueError("Format de resposta inesperat")
            return obj
        except urllib.error.HTTPError as error:
            if attempt or error.code not in {408, 429, 500, 502, 503, 504}:
                raise
        except (urllib.error.URLError, TimeoutError):
            if attempt:
                raise
    raise AssertionError("El reintent hauria d'haver acabat")


def documents(node: Any) -> Iterator[dict[str, Any]]:
    if isinstance(node, dict):
        if "linkDownloadDocumentPDF" in node and "title" in node:
            yield node
        for child in node.values():
            if isinstance(child, (list, dict)):
                yield from documents(child)
    elif isinstance(node, list):
        for child in node:
            yield from documents(child)


def extract_candidates(
    obj: dict[str, Any], issue: str, published: date, terms: list[str]
) -> list[dict[str, str]]:
    expected_date = published.strftime("%d/%m/%Y")
    summaries = obj.get("sumaris")
    if not isinstance(summaries, list) or not summaries or not any(
        isinstance(row, dict) and str(row.get("numDOGC")) == issue
        and row.get("dateDOGC") == expected_date
        and isinstance(row.get("section"), list) and row["section"]
        for row in summaries
    ):
        raise ValueError(f"Sumari {issue} buit o amb data inesperada")
    issues = [row for row in summaries if isinstance(row, dict) and row.get("dateDOGC") == expected_date]
    docs = list(documents(issues))
    if not docs:
        raise ValueError(f"Sumari {issue} sense documents llegibles")
    pattern = re.compile(r"(?<!\w)(?:" + "|".join(re.escape(term) for term in terms) + r")(?!\w)", re.I)
    results = {}
    for item in docs:
        if not isinstance(item["title"], str) or not pattern.search(item["title"]):
            continue
        url = urllib.parse.urlsplit(str(item["linkDownloadDocumentPDF"]))
        ids = urllib.parse.parse_qs(url.query).get("documentId", [])
        if (url.scheme, url.netloc, url.path) != (
            "https", HOST, "/utilsEADOP/AppJava/PdfProviderServlet"
        ) or len(ids) != 1 or not ids[0].isdigit():
            raise ValueError(f"Enllaç inesperat en una coincidència del DOGC {issue}")
        doc_id = ids[0]
        results[doc_id] = {
            "id": "dogc-" + doc_id, "issue": issue, "date": published.isoformat(),
            # No titles or personal data in the public health report. Editorial checks the original.
            "url": f"https://{HOST}/utilsEADOP/AppJava/PdfProviderServlet?documentId={doc_id}&type=01&language=ca_ES",
        }
    return list(results.values())


def inspect(source: dict[str, Any], now: datetime) -> dict[str, Any]:
    terms = source.get("search_terms", ["Pradell", "Trucafort", "Teixeta"])
    window = {now.date() - timedelta(days=i) for i in range(max(1, min(int(source.get("days", 8)), 14)))}
    months = sorted({(day.year, day.month) for day in window})
    published, errors, calendars_ok, issues_ok, candidates = {}, [], 0, 0, {}
    last_http_error = None

    def warn(label: str, error: BaseException) -> None:
        nonlocal last_http_error
        if isinstance(error, urllib.error.HTTPError):
            last_http_error = error.code
            detail = f"HTTP {error.code}"
        elif isinstance(error, urllib.error.URLError):
            detail = type(error).__name__
        else:
            detail = str(error) if isinstance(error, ValueError) else type(error).__name__
        errors.append(f"{label}: {detail[:120]}.")

    for year, month in months:
        try:
            obj = request("calendarDOGC", year=year, month=month)
            days = obj.get("calendar")
            if not isinstance(days, list) or not days:
                raise ValueError("calendari buit")
            expected = {day for day in window if (day.year, day.month) == (year, month)}
            seen, found = set(), {}
            for row in days:
                if not isinstance(row, dict):
                    raise ValueError("fila de calendari inesperada")
                d = datetime.strptime(str(row.get("date", "")), "%d/%m/%Y").date()
                if d not in expected:
                    continue
                has_issue = row.get("hasDOGC")
                if not isinstance(has_issue, bool):
                    raise ValueError("entrada de calendari sense estat")
                seen.add(d)
                if has_issue:
                    query = urllib.parse.urlsplit(str(row.get("linkDOGC") or "")).query
                    if not query and str(row.get("linkDOGC", "")).startswith("?"):
                        query = str(row["linkDOGC"])[1:]
                    nums = urllib.parse.parse_qs(query).get("numDOGC", [])
                    if len(nums) != 1 or not nums[0].isdigit():
                        raise ValueError("número DOGC absent")
                    found[d] = nums[0]
            if seen != expected:
                raise ValueError("calendari incomplet per al període")
            calendars_ok += 1
            published.update(found)
        except (ValueError, urllib.error.URLError, TimeoutError) as error:
            warn(f"Calendari {year:04}-{month:02}", error)

    for d, issue in sorted(published.items(), reverse=True):
        try:
            obj = request("summaryDOGC", numDOGC=issue)
            for hit in extract_candidates(obj, issue, d, terms):
                candidates[hit["id"]] = hit
            issues_ok += 1
        except (ValueError, urllib.error.URLError, TimeoutError) as error:
            warn(f"Sumari {issue} ({d.isoformat()})", error)

    readable = issues_ok > 0 or bool(calendars_ok and not published)
    state = ("warning" if errors else "ok") if readable else "error"
    detail = f"Sumaris llegits: {issues_ok}/{len(published)}. Coincidències al títol: {len(candidates)} (pendents de comprovació editorial)."
    return {
        "id": source["id"], "name": source["name"], "url": source["url"],
        "state": state, "checked_at": now.isoformat(timespec="seconds"),
        "http_status": 200 if readable else last_http_error or "",
        "message": f"{detail} {' '.join(errors)}".strip(), "item_count": len(candidates),
        "fingerprint": "", "track_fingerprint": False, "candidates": list(candidates.values()),
    }
