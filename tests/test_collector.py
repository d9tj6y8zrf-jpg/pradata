from __future__ import annotations

import json
import unittest
import urllib.error
from datetime import date, datetime
from unittest.mock import patch

from pradata.collector import (
    FetchResult,
    classify_priority,
    classify_topic,
    collect_source,
    coverage_counts,
    extract_boe_records,
    extract_borme_province_item,
    extract_borme_records,
    extract_bopt_publication_dates,
    extract_bopt_records,
    extract_aoc_datastore_records,
    extract_link_records,
    fetch_source_page,
    matches_geographic_scope,
    merge_results,
    source_page_variants,
    stable_record_id,
)


class CollectorTests(unittest.TestCase):
    def test_changed_publication_date_resets_detection_of_the_current_document(self) -> None:
        old = {"id": "budget", "title": "Pressupost", "date": "2026-11-09",
               "published_at": "2026-11-09", "detected_at": "2026-11-10T15:56:15+01:00",
               "source_id": "aoc", "source_name": "AOC", "url": "https://example.test/1"}
        observed = {**old, "date": "2026-12-28", "published_at": "2026-12-28",
                    "detected_at": "2026-12-30T15:24:47+01:00"}
        status = {"id": "aoc", "name": "AOC", "state": "ok", "url": "https://example.test/"}
        doc, _, _, _ = merge_results({"records": [old]}, {}, {"sources": {"aoc": {}}},
                                     [([observed], status)], datetime.fromisoformat(observed["detected_at"]))
        item = doc["records"][0]
        self.assertEqual(item["detected_at"], "2026-12-30T15:24:47+01:00")
        self.assertEqual(item["first_detected_at"], "2026-11-10T15:56:15+01:00")
        next_observation = {**observed, "detected_at": "2026-12-31T15:24:47+01:00"}
        later, _, _, _ = merge_results(doc, {}, {"sources": {"aoc": {}}},
                                       [([next_observation], status)], datetime.fromisoformat(next_observation["detected_at"]))
        self.assertEqual(later["records"][0]["detected_at"], "2026-12-30T15:24:47+01:00")

    def test_coverage_separates_complete_and_partial_sources(self) -> None:
        statuses = [
            {"state": "ok"},
            {"state": "warning"},
            {"state": "error"},
        ]

        self.assertEqual(
            coverage_counts(statuses),
            {
                "source_count": 3,
                "successful_sources": 1,
                "responsive_sources": 2,
            },
        )

    def test_stable_id_is_deterministic(self) -> None:
        first = stable_record_id("font", "https://example.test/a", "Títol")
        second = stable_record_id("font", "https://example.test/a", "Títol")
        self.assertEqual(first, second)

    def test_source_page_variants_keep_fallbacks_only_on_primary_page(self) -> None:
        source = {
            "url": "https://example.test/noticies",
            "fallback_urls": ["https://example.test/"],
            "page_urls": [
                "https://example.test/ordenances",
                "https://example.test/noticies",
            ],
        }

        variants = source_page_variants(source)

        self.assertEqual([item["url"] for item in variants], [
            "https://example.test/noticies",
            "https://example.test/ordenances",
        ])
        self.assertEqual(variants[0]["fallback_urls"], ["https://example.test/"])
        self.assertEqual(variants[1]["fallback_urls"], [])
        self.assertEqual(variants[1]["fetch_attempts"], 1)
        self.assertFalse(variants[1]["curl_fallback"])

    def test_classification_surfaces_deadlines(self) -> None:
        title = "Informació pública amb termini d'al·legacions i béns afectats"
        self.assertEqual(classify_priority(title), "critica")
        self.assertEqual(classify_topic(title), "terminis_i_propietats")

    def test_accepts_teixeta_only_with_relevant_territorial_context(self) -> None:
        self.assertTrue(
            matches_geographic_scope(
                "Obres de seguretat a l'N-420 al coll de la Teixeta",
                ["Pradell de la Teixeta", "Pradell"],
                ["Teixeta"],
                ["coll", "carretera", "N-420"],
            )
        )
        self.assertFalse(
            matches_geographic_scope(
                "Restaurant La Teixeta presenta un nou menú",
                ["Pradell de la Teixeta", "Pradell"],
                ["Teixeta"],
                ["coll", "carretera", "N-420"],
            )
        )

    def test_rejects_a_street_named_after_pradell_in_another_municipality(self) -> None:
        self.assertFalse(
            matches_geographic_scope(
                "Modificació urbanística al carrer Pradell de la Teixeta de Reus",
                ["Pradell de la Teixeta", "Pradell"],
                ["Teixeta"],
                ["urbanística"],
                ["carrer Pradell de la Teixeta"],
            )
        )

    @patch("pradata.collector.fetch")
    def test_bopt_queries_pradell_and_teixeta(self, mocked_fetch) -> None:
        calendar = FetchResult(
            url="https://aplicacions.dipta.cat/bopt/",
            status=200,
            content_type="text/html",
            body=b'<a href="/bopt/web/anteriors/2026-08-10">Avui</a>',
        )
        results = FetchResult(
            url="https://aplicacions.dipta.cat/bopt/web/anteriors/2026-08-10",
            status=200,
            content_type="text/html",
            body=b"<html></html>",
        )
        mocked_fetch.side_effect = [calendar, results, results]
        source = {
            "id": "bopt",
            "name": "BOPT",
            "kind": "bopt_recent",
            "url": "https://aplicacions.dipta.cat/bopt/",
            "url_template": "https://example.test/{date}?q={term}",
            "search_terms": ["Pradell", "Teixeta"],
            "days": 1,
            "topic": "administracio",
        }
        config = {
            "keywords": ["Pradell de la Teixeta", "Pradell"],
            "related_keywords": ["Teixeta"],
            "related_context_keywords": ["coll", "carretera"],
            "excluded_phrases": ["carrer Pradell de la Teixeta"],
        }

        collect_source(source, config, datetime.fromisoformat("2026-08-10T08:00:00+02:00"))

        self.assertEqual(mocked_fetch.call_count, 3)
        requested_urls = [call.args[0] for call in mocked_fetch.call_args_list]
        self.assertTrue(any("q=Pradell" in url for url in requested_urls))
        self.assertTrue(any("q=Teixeta" in url for url in requested_urls))

    def test_extracts_bopt_publication_dates_from_catalan_and_spanish_links(self) -> None:
        body = (
            b'<a href="/bopt/web/anteriors/2026-08-24">Avui</a>'
            b'<a href="/bopt/web/anteriores/2026-08-21/2">Pagina 2</a>'
            b'<time datetime="2026-08-20">Dijous</time>'
        )

        self.assertEqual(
            extract_bopt_publication_dates(body),
            {date(2026, 8, 24), date(2026, 8, 21), date(2026, 8, 20)},
        )

    def test_extracts_only_allowed_links(self) -> None:
        body = b"""
        <html><body>
          <a href="/ca/noticies/nova-publicacio">Nova publicaci\xc3\xb3</a>
          <a href="/ca/contacte">Contacte</a>
        </body></html>
        """
        source = {
            "id": "web",
            "name": "Web",
            "url": "https://example.test/ca",
            "topic": "municipi",
            "path_prefixes": ["/ca/noticies/"],
        }
        records = extract_link_records(body, source, "2026-07-29T08:00:00+02:00")
        self.assertEqual(len(records), 1)
        self.assertIn("Nova publicació", records[0]["title"])

    def test_ignores_generic_news_index_link(self) -> None:
        body = b'<a href="/ca/noticies/noticies">Not\xc3\xadcies</a>'
        source = {
            "id": "web",
            "name": "Web",
            "url": "https://example.test/ca",
            "topic": "municipi",
            "path_prefixes": ["/ca/noticies/"],
        }
        self.assertEqual(extract_link_records(body, source, "2026-09-29T08:00:00+02:00"), [])

    @patch("pradata.collector.time.sleep", return_value=None)
    @patch("pradata.collector.fetch")
    def test_source_page_retries_after_temporary_error(self, mocked_fetch, _sleep) -> None:
        expected = FetchResult(
            url="https://example.test/ca",
            status=200,
            content_type="text/html",
            body=b"<html></html>",
        )
        mocked_fetch.side_effect = [urllib.error.URLError("temporal"), expected]
        source = {"url": "https://example.test/ca", "fetch_attempts": 3}

        self.assertEqual(fetch_source_page(source), expected)
        self.assertEqual(mocked_fetch.call_count, 2)

    @patch("pradata.collector.time.sleep", return_value=None)
    @patch("pradata.collector.fetch")
    def test_source_page_uses_fallback_after_retries(self, mocked_fetch, _sleep) -> None:
        expected = FetchResult(
            url="https://alternative.example.test/ca",
            status=200,
            content_type="text/html",
            body=b"<html></html>",
        )
        mocked_fetch.side_effect = [
            urllib.error.URLError("temporal"),
            urllib.error.URLError("temporal"),
            expected,
        ]
        source = {
            "url": "https://example.test/ca",
            "fallback_urls": ["https://alternative.example.test/ca"],
            "fetch_attempts": 2,
        }

        self.assertEqual(fetch_source_page(source), expected)
        self.assertEqual(mocked_fetch.call_args_list[-1].args[0], "https://alternative.example.test/ca")

    @patch("pradata.collector.fetch")
    def test_source_page_tries_official_fallback_after_missing_url(self, mocked_fetch) -> None:
        primary = "https://seu.example.test/old"
        alternative = "https://seu.example.test/new"
        response = FetchResult(alternative, 200, "text/html", b"<html></html>")
        mocked_fetch.side_effect = [
            urllib.error.HTTPError(primary, 404, "Not Found", {}, None),
            response,
        ]
        self.assertEqual(fetch_source_page({"url": primary, "fallback_urls": [alternative]}), response)
        self.assertEqual([call.args[0] for call in mocked_fetch.call_args_list], [primary, alternative])

    @patch("pradata.collector.fetch_source_page")
    def test_source_records_http_failure_without_marking_it_success(self, mocked_fetch) -> None:
        url = "https://seu.example.test/"
        mocked_fetch.side_effect = urllib.error.HTTPError(url, 503, "Unavailable", {}, None)
        records, status = collect_source(
            {"id": "seu", "name": "Seu", "url": url, "kind": "links"},
            {},
            datetime(2026, 12, 7),
        )
        self.assertEqual(records, [])
        self.assertEqual(status["state"], "error")
        self.assertEqual(status["http_status"], 503)
        self.assertIn("HTTP 503", status["message"])

    def test_extracts_bopt_card(self) -> None:
        body = """
        <div class="card bg-white mb-4">
          <div class="card-body">
            <h3><a href="/bopt/web/anunci/1/exemple">AJUNTAMENT PRADELL DE LA TEIXETA</a></h3>
            <p>Pressupost general per a 2026. Aprovació definitiva.</p>
            <ul>
              <li>Registre: 2026-00001</li>
              <li>Data de publicació: 29/07/2026</li>
            </ul>
          </div>
        </div>
        """.encode()
        source = {
            "id": "bopt",
            "name": "BOPT",
            "url": "https://aplicacions.dipta.cat/bopt/",
            "topic": "administracio",
        }
        records = extract_bopt_records(
            body,
            "https://aplicacions.dipta.cat/bopt/web/anteriors/2026-07-29",
            source,
            ["Pradell de la Teixeta"],
            "2026-07-29T08:00:00+02:00",
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["registry"], "2026-00001")
        self.assertEqual(records[0]["date"], "2026-07-29")
        self.assertEqual(records[0]["priority"], "alta")

    def test_extracts_boe_item(self) -> None:
        body = b"""<?xml version="1.0" encoding="utf-8"?>
        <response><data><sumario><diario><seccion><item>
          <identificador>BOE-B-2026-1</identificador>
          <titulo>Anuncio referit a Pradell de la Teixeta</titulo>
          <url_html>https://www.boe.es/diario_boe/txt.php?id=BOE-B-2026-1</url_html>
        </item></seccion></diario></sumario></data></response>"""
        source = {
            "id": "boe",
            "name": "BOE",
            "url": "https://www.boe.es/",
            "topic": "administracio",
        }
        records = extract_boe_records(
            body,
            source,
            ["Pradell de la Teixeta"],
            "2026-07-29T08:00:00+02:00",
            "2026-07-29",
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["registry"], "BOE-B-2026-1")

    def test_extracts_verified_borme_item_for_pradell(self) -> None:
        summary = b"""<?xml version="1.0" encoding="utf-8"?>
        <response><data><sumario><diario><seccion>
          <item>
            <identificador>BORME-A-2026-170-43</identificador>
            <titulo>TARRAGONA</titulo>
            <url_html>https://www.boe.es/diario_borme/txt.php?id=BORME-A-2026-170-43</url_html>
            <url_xml>https://www.boe.es/diario_borme/xml.php?id=BORME-A-2026-170-43</url_xml>
          </item>
        </seccion></diario></sumario></data></response>"""
        document = extract_borme_province_item(summary, "TARRAGONA")
        self.assertIsNotNone(document)

        province = """<?xml version="1.0" encoding="utf-8"?>
        <document>
          <p class="articulo">403340 - AGROPECUARIA LES BASSES, SOCIEDAD LIMITADA.</p>
          <p class="parrafo">Constitución. Comienzo de operaciones: 4.08.26. Objeto social: Explotación avícola y agrícola.- Domicilio: C/ MAJOR, 7 1º (PRADELL DE LA TEIXETA). Capital: 577.877,00 Euros. Datos registrales. S 8, H T 66894, I/A 1.</p>
          <p class="articulo">403341 - ALTRA EMPRESA, SOCIEDAD LIMITADA.</p>
          <p class="parrafo">Domicilio: TARRAGONA. Capital: 3.000,00 Euros.</p>
        </document>""".encode()
        source = {
            "id": "borme",
            "name": "BORME · Registre Mercantil",
            "url": "https://www.boe.es/datosabiertos/api/api.php",
            "topic": "economia",
        }
        records = extract_borme_records(
            province,
            source,
            document or {},
            ["Pradell de la Teixeta", "Pradell"],
            "2026-09-09T14:00:00+02:00",
            date(2026, 9, 3),
            date(2026, 9, 9),
        )

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["title"], "Agropecuaria Les Basses, SL: constitució")
        self.assertEqual(records[0]["status"], "verificat")
        self.assertEqual(records[0]["date"], "2026-09-03")
        self.assertEqual(records[0]["registry"], "BORME-A-2026-170-43 · 403340")
        self.assertIn("activitat avícola i agrícola", records[0]["summary"])
        self.assertNotIn("577.877", records[0]["summary"])
        self.assertNotIn("capital social", records[0]["summary"])
        self.assertTrue(records[0]["recovered"])

    def test_extracts_recent_verified_aoc_record_for_the_official_entity(self) -> None:
        body = json.dumps(
            {
                "success": True,
                "result": {
                    "records": [
                        {
                            "_id": 1,
                            "RESUM": "Pressupost i plantilla per a l'any 2027",
                            "DATA_PUB": "2026-08-09T00:00:00",
                            "ENLLA?": "https://cido.diba.cat/normativa_local/999",
                            "CODI_ENS": "4311530008",
                            "NOM_ENS": "Ajuntament de Pradell de la Teixeta",
                        },
                        {
                            "_id": 2,
                            "RESUM": "Registre d'un altre municipi",
                            "DATA_PUB": "2026-08-10T00:00:00",
                            "ENLLA?": "https://cido.diba.cat/normativa_local/1000",
                            "CODI_ENS": "9999999999",
                            "NOM_ENS": "Un altre ajuntament",
                        },
                    ]
                },
            },
            ensure_ascii=False,
        ).encode()
        source = {
            "id": "aoc-pressupostos",
            "name": "AOC · Pressupostos",
            "url": "https://dadesobertes.seu-e.cat/api/action/datastore_search",
            "entity_code": "4311530008",
            "days": 8,
            "kind": "aoc_datastore",
            "topic": "pressupost",
            "section": "plens",
            "exclude_from_top10": True,
        }
        records = extract_aoc_datastore_records(
            body,
            source,
            "2026-08-11T08:00:00+02:00",
            datetime.fromisoformat("2026-08-11T08:00:00+02:00").date(),
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["status"], "verificat")
        self.assertEqual(records[0]["date"], "2026-08-09")
        self.assertTrue(records[0]["recovered"])
        self.assertEqual(records[0]["section"], "plens")
        self.assertTrue(records[0]["exclude_from_top10"])
        self.assertEqual(records[0]["verification_method"], "structured_official_dataset")


if __name__ == "__main__":
    unittest.main()
