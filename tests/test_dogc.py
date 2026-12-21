from datetime import date, datetime
import unittest
from unittest.mock import patch
from urllib.error import URLError

from pradata.collector import collect_source
from pradata.dogc import extract_candidates, inspect

SOURCE = {"id": "dogc", "name": "DOGC", "kind": "dogc_calendar",
          "url": "https://dogc.gencat.cat/ca/inici/", "days": 2,
          "search_terms": ["Pradell", "Trucafort", "Teixeta"]}
NOW = datetime.fromisoformat("2026-11-18T16:43:02+01:00")
DOGC = "https://portaldogc.gencat.cat/utilsEADOP/AppJava/PdfProviderServlet"

def example():
    return {"sumaris": [{"numDOGC": "9797", "dateDOGC": "18/11/2026",
        "section": [{"header": [{"subheader": [{"document": [
            {"title": "TER/4149/2026: Pradell de la Teixeta, Trucafort",
             "linkDownloadDocumentPDF": DOGC + "?documentId=1059486&type=01&language=ca_ES"},
            {"title": "Pradellenc", "linkDownloadDocumentPDF": DOGC + "?documentId=123"},
        ]}]}]}]}]}

def calendar(both=False):
    return {"calendar": [
        {"date": "17/11/2026", "hasDOGC": both,
         "linkDOGC": "?numDOGC=9796" if both else None},
        {"date": "18/11/2026", "hasDOGC": True, "linkDOGC": "?numDOGC=9797"}
    ]}

class DogcSourceTests(unittest.TestCase):
    def test_calendar_and_titles_do_not_publish_without_review(self):
        with patch("pradata.dogc.request", side_effect=[calendar(), example()]):
            records, status = collect_source(SOURCE, {}, NOW)
        self.assertEqual(records, [])
        self.assertEqual(status["state"], "ok")
        self.assertEqual(status["item_count"], 1)
        self.assertEqual(status["candidates"][0]["id"], "dogc-1059486")
        self.assertEqual(status["candidates"][0]["date"], "2026-11-18")
        self.assertNotIn("title", status["candidates"][0])

    def test_one_missing_issue_is_partial(self):
        with patch("pradata.dogc.request", side_effect=[calendar(True), example(), URLError("unavailable")]):
            status = inspect(SOURCE, NOW)
        self.assertEqual(status["state"], "warning")
        self.assertIn("1/2", status["message"])

    def test_calendar_alone_is_not_success_when_no_sumari_is_read(self):
        with patch("pradata.dogc.request", side_effect=[calendar(), URLError("unavailable")]):
            status = inspect(SOURCE, NOW)
        self.assertEqual(status["state"], "error")

    def test_calendar_without_editions_is_distinct_from_an_invalid_calendar(self):
        no_issues = {"calendar": [{"date": row["date"], "hasDOGC": False}
                                  for row in calendar()["calendar"]]}
        with patch("pradata.dogc.request", return_value=no_issues):
            self.assertEqual(inspect(SOURCE, NOW)["state"], "ok")
        with patch("pradata.dogc.request", return_value={"calendar": no_issues["calendar"][:1]}):
            self.assertEqual(inspect(SOURCE, NOW)["state"], "error")

    def test_bad_issue_cannot_be_treated_as_no_news(self):
        with self.assertRaises(ValueError):
            extract_candidates(example(), "9796", date(2026, 11, 18), SOURCE["search_terms"])
