from __future__ import annotations

import io
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from pradata.telegram_publisher import (
    caption_length,
    eligible_records,
    entry_page_ready,
    entry_url,
    publish_payload,
    render_notification,
    send_telegram_photo,
)


def record(
    record_id: str,
    title: str,
    *,
    detected_at: str = "2026-08-13T15:00:00+02:00",
    published_at: str = "2026-08-13",
    status: str = "verificat",
    topic: str = "municipi",
    source_name: str = "BOPT · Diputació de Tarragona",
) -> dict[str, object]:
    return {
        "id": record_id,
        "title": title,
        "published_at": published_at,
        "date": published_at,
        "detected_at": detected_at,
        "source_name": source_name,
        "source_id": "bopt",
        "summary": f"Resum verificat de {title}.",
        "topic": topic,
        "priority": "informativa",
        "status": status,
        "registry": "2026-00001",
        "url": f"https://example.test/font-oficial/{record_id}",
    }


def state(
    acknowledged: list[str] | None = None,
    sent_record_ids: list[str] | None = None,
    acknowledged_publication_keys: list[str] | None = None,
) -> dict[str, object]:
    return {
        "version": 1,
        "activation_at": "2026-08-13T14:47:56+02:00",
        "acknowledged_ids": acknowledged or [],
        "acknowledged_publication_keys": acknowledged_publication_keys or [],
        "sent": (
            [
                {
                    "message_id": 45,
                    "record_ids": sent_record_ids,
                }
            ]
            if sent_record_ids
            else []
        ),
    }


CONFIG = {
    "channel": "@pradellteixeta",
    "channel_url": "https://t.me/pradellteixeta",
    "pradell360_base_url": "https://pradell360.cat",
    "max_messages_per_run": 3,
}


class TelegramPublisherTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("pradata.telegram_publisher.notification_date", return_value=date(2026, 8, 14)))

    def test_different_sources_are_allowed_but_inconsistent_dates_are_not(self) -> None:
        dossier = record("budget", "Pressupost i plantilla per a l'any 2026",
                         published_at="2026-12-28", detected_at="2026-12-30T15:24:47+01:00")
        dossier.update(source_id="aoc-pressupostos-plantilles",
                       url="https://cido.diba.cat/normativa_local/20850757",
                       verification_method="structured_official_dataset")
        invalid = record("invalid", "Anunci", published_at="2026-12-28",
                         detected_at="2026-11-10T15:56:15+01:00")
        official = record("official", "Modificació de crèdit", published_at="2026-12-28",
                          detected_at="2026-12-30T15:24:47+01:00")
        with patch("pradata.telegram_publisher.notification_date", return_value=date(2026, 12, 30)):
            candidates, _, rejected = eligible_records({"records": [dossier, invalid, official]}, state())
            caption, _ = render_notification(official, CONFIG["pradell360_base_url"], CONFIG["channel_url"])
        self.assertEqual([item["id"] for item in candidates], ["budget", "official"])
        self.assertEqual(rejected, 1)
        self.assertIn("Publicació oficial: 28.12.2026 · Detectada: 30.12.2026", caption)
        self.assertIn("Publicada a Telegram: 30.12.2026", caption)

    def test_deduplication_is_scoped_to_the_publication_source(self) -> None:
        first = record("first", "Anunci municipal")
        duplicate = {**first, "id": "second", "title": "Títol actualitzat"}
        other_source = {**first, "id": "third", "source_id": "cido", "source_name": "CIDO"}
        from pradata.telegram_publisher import publication_key
        candidates, _, _ = eligible_records({"records": [duplicate, other_source]},
                                            state(acknowledged_publication_keys=[publication_key(first)]))
        self.assertEqual([item["id"] for item in candidates], ["third"])
        candidates, _, _ = eligible_records({"records": [first, duplicate, other_source]}, state())
        self.assertEqual([item["id"] for item in candidates], ["first", "third"])

    def test_only_publications_from_the_last_ten_days_are_eligible(self) -> None:
        payload = {
            "records": [
                record("expired", "Arxiu", published_at="2026-11-21", detected_at="2026-12-01"),
                record("boundary", "Anunci de fa nou dies", published_at="2026-11-22", detected_at="2026-11-22"),
                record("today", "Anunci d'avui", published_at="2026-12-01", detected_at="2026-12-01"),
                record("future", "Anunci amb data futura", published_at="2026-12-02", detected_at="2026-12-01"),
            ]
        }
        queued = {**state(), "deferred_record_ids": ["expired"]}
        with patch("pradata.telegram_publisher.notification_date", return_value=date(2026, 12, 1)):
            candidates, _, _ = eligible_records(payload, queued, forced_record_ids={"expired"})

        self.assertEqual([item["id"] for item in candidates], ["boundary", "today"])

    def test_editorial_retrospective_keeps_original_date_and_sends_only_once(self) -> None:
        selected = record("dia", "Declaració ambiental", published_at="2026-07-01")
        selected["verification_method"] = "manual_document_review"
        other = {**selected, "id": "other", "title": "No autoritzat"}
        unreviewed = {**selected, "id": "unreviewed", "verification_method": "auto"}
        future = {**selected, "id": "future", "published_at": "2026-08-15"}
        config = {**CONFIG, "retrospective_record_ids": ["dia", "unreviewed", "future"]}
        sent = []
        def send(channel, text, url):
            sent.append(text)
            return 65
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "state.json"
            path.write_text(json.dumps(state()), encoding="utf-8")
            payload = {"records": [other, selected, unreviewed, future]}
            self.assertEqual(publish_payload(payload, config, path, send)["sent"], 1)
            self.assertEqual(publish_payload(payload, config, path, send)["sent"], 0)
        self.assertIn("Document oficial recuperat", sent[0])
        self.assertIn("Publicat a la font oficial: 01.07.2026", sent[0])
        self.assertIn("Localitzat el 13.08.2026 en una revisió retrospectiva.", sent[0])

    def test_long_caption_keeps_the_two_links_and_source(self) -> None:
        item = record("long", "Anunci municipal")
        item["summary"] = "La publicació tracta una qüestió municipal 🔎. " * 120
        caption, url = render_notification(item, CONFIG["pradell360_base_url"], CONFIG["channel_url"])

        self.assertLessEqual(caption_length(caption), 1024)
        self.assertTrue(caption.startswith("🟢 Nova publicació verificada\n\nAnunci municipal"))
        self.assertIn("Font: BOPT · Diputació de Tarragona", caption)
        self.assertTrue(caption.endswith(
            f"👉 Veure la publicació a Pradell360:\n{url}"
            f"\n\n📲 Rep totes les novetats al canal de Telegram:\n{CONFIG['channel_url']}"
        ))

    def test_photo_upload_uses_the_rendered_caption_below_the_image(self) -> None:
        item = record("photo", "Anunci municipal")
        caption, _url = render_notification(item, CONFIG["pradell360_base_url"], CONFIG["channel_url"])
        reply = io.BytesIO(b'{"ok": true, "result": {"message_id": 45, "photo": [{"file_id": "photo"}]}}')
        with (
            patch("pradata.telegram_publisher.fetch_telegram_photo", return_value=(b"image", "image/jpeg", "photo.jpg")),
            patch("pradata.telegram_publisher.urllib.request.urlopen", return_value=reply) as request,
        ):
            message_id = send_telegram_photo("test-token", CONFIG["channel"], caption, "https://example.test/photo.jpg")

        self.assertEqual(message_id, 45)

        upload = request.call_args.args[0]
        self.assertTrue(upload.full_url.endswith("/sendPhoto"))
        self.assertIn(b'name="photo"; filename="photo.jpg"', upload.data)
        self.assertIn(b'name="show_caption_above_media"\r\n\r\nfalse', upload.data)
        self.assertIn(caption.encode("utf-8"), upload.data)

    def test_only_new_verified_records_after_activation_are_eligible(self) -> None:
        payload = {
            "records": [
                record("already-seen", "Ja registrada"),
                record("pending", "Encara pendent", status="deteccio_automatica"),
                record("old", "Anterior", detected_at="2026-08-13T14:00:00+02:00"),
                record("new", "Nova publicació"),
            ]
        }
        candidates, ignored, rejected = eligible_records(payload, state(["already-seen"]))

        self.assertEqual([item["id"] for item in candidates], ["new"])
        self.assertEqual(ignored, ["old"])
        self.assertEqual(rejected, 1)

    def test_record_already_sent_to_telegram_is_not_repeated(self) -> None:
        payload = {
            "records": [
                record(
                    "dipta-impulsdipta-2026-0005675-pradell",
                    "Pla ImpulsDipta: bestreta per recondicionar edificis municipals",
                    published_at="2026-08-14",
                ),
                record("new", "Nova publicació"),
            ]
        }

        candidates, ignored, rejected = eligible_records(
            payload,
            state(sent_record_ids=["dipta-impulsdipta-2026-0005675-pradell"]),
        )

        self.assertEqual([item["id"] for item in candidates], ["new"])
        self.assertEqual(ignored, [])
        self.assertEqual(rejected, 0)

    def test_changed_upstream_id_does_not_repeat_an_acknowledged_publication(self) -> None:
        original = record("aoc-previous-id", "Pressupost i plantilla per a l'any 2026", published_at="2026-11-09")
        original["source_id"] = "aoc-pressupostos-plantilles"
        current = {**original, "id": "aoc-current-id"}
        from pradata.telegram_publisher import publication_key

        candidates, ignored, rejected = eligible_records(
            {"records": [current]},
            state(acknowledged_publication_keys=[publication_key(original)]),
        )

        self.assertEqual(candidates, [])
        self.assertEqual(ignored, [])
        self.assertEqual(rejected, 0)

    def test_only_explicitly_forced_historical_act_is_eligible(self) -> None:
        september = record("acta-setembre", "Acta del Ple de setembre")
        september["source_id"] = "aoc-actes-ple"
        june = record("acta-juny", "Acta del Ple de juny")
        june["source_id"] = "aoc-actes-ple"

        candidates, ignored, rejected = eligible_records(
            {"records": [september, june]},
            state(),
            {"acta-setembre"},
        )

        self.assertEqual([item["id"] for item in candidates], ["acta-setembre"])
        self.assertEqual(ignored, [])
        self.assertEqual(rejected, 0)

    def test_unapproved_council_news_and_pregons_are_never_sent(self) -> None:
        council = record("council", "Casal de Nadal", source_name="Consell Comarcal del Priorat")
        council["url"] = "https://www.priorat.cat/actualitat/casal"
        notice = record("notice", "Tall d'aigua")
        notice["url"] = "https://t.me/pregonspradell/3217"
        official = record("official", "Anunci municipal")
        payload = {"records": [council, notice, official]}
        allowed, _, rejected = eligible_records(payload, state())
        self.assertEqual([item["id"] for item in allowed], ["official"])
        self.assertEqual(rejected, 2)
        allowed, _, _ = eligible_records(payload, state(), approved_council_urls=[council["url"]])
        self.assertEqual([item["id"] for item in allowed], ["council", "official"])

    def test_editorial_article_id_is_the_public_telegram_link(self) -> None:
        item = record("source-id", "La licitació queda deserta")
        item["public_entry_id"] = "piscina-licitacio-deserta-2026"
        self.assertIn("/fitxa/piscina-licitacio-deserta-2026?", entry_url(item, "https://pradell360.cat"))

    def test_each_record_keeps_its_own_caption_and_overflow_is_not_marked_sent(self) -> None:
        items = [record(str(index), f"Carretera TV-3223 · Anunci {index}") for index in range(5)]
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            state_path.write_text(json.dumps(state()), encoding="utf-8")
            messages: list[str] = []

            def send(_channel: str, caption: str, _url: str) -> int:
                messages.append(caption)
                return 100 + len(messages)

            result = publish_payload({"records": items}, CONFIG, state_path, send)
            self.assertEqual(result["eligible"], 5)
            self.assertEqual(result["sent"], 3)
            saved = json.loads(state_path.read_text(encoding="utf-8"))

        self.assertEqual([item["record_ids"] for item in saved["sent"]], [["0"], ["1"], ["2"]])
        self.assertEqual(saved["acknowledged_ids"], ["0", "1", "2"])
        for index, caption in enumerate(messages):
            self.assertIn(f"\n\nCarretera TV-3223 · Anunci {index}\n\n", caption)
            self.assertEqual(caption.count("/fitxa/"), 1)

    def test_notifications_link_to_pradell360_not_the_official_source(self) -> None:
        item = record("bopt-123", "Nova publicació")
        message, preview = render_notification(
            item,
            "https://pradell360.cat",
            "https://t.me/pradellteixeta",
        )

        expected = (
            "https://pradell360.cat/fitxa/pradata-bopt-123"
            "?utm_source=telegram&utm_medium=channel&utm_campaign=pradata&preview=4"
        )
        self.assertEqual(entry_url(item, "https://pradell360.cat"), expected)
        self.assertEqual(preview, expected)
        self.assertIn(expected, message)
        self.assertNotIn("example.test/font-oficial", message)
        self.assertIn("Publicació oficial: 13.08.2026 · Detectada: 13.08.2026", message)
        self.assertIn("Publicada a Telegram: 14.08.2026", message)
        self.assertIn("Rep totes les novetats al canal de Telegram", message)
        self.assertEqual(message.count("https://t.me/pradellteixeta"), 1)

    def test_entry_page_requires_its_canonical_url_and_social_image(self) -> None:
        canonical = "https://pradell360.cat/fitxa/pradata-bopt-123"
        url = f"{canonical}?utm_source=telegram&utm_medium=channel&utm_campaign=pradata&preview=4"
        html = (
            f'<link rel="canonical" href="{canonical}"/>'
            '<meta property="og:image" content="https://pradell360.cat/pradell360-compartir-v4.jpg"/>'
        )
        self.assertTrue(entry_page_ready(html, url))
        self.assertFalse(entry_page_ready('<title>Error 404</title>', url))

    def test_does_not_send_until_every_pradell360_entry_has_been_verified(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            state_path.write_text(json.dumps(state()), encoding="utf-8")
            checked: list[str] = []

            def reject(url: str) -> None:
                checked.append(url)
                raise RuntimeError("fitxa no publicada")

            with self.assertRaisesRegex(RuntimeError, "fitxa no publicada"):
                publish_payload(
                    {"meta": {"updated_at": "2026-08-13T15:01:00+02:00"}, "records": [record("new", "Nova")]},
                    CONFIG,
                    state_path,
                    lambda *_args: self.fail("No pot enviar abans de verificar la fitxa"),
                    verify_entry=reject,
                )

            self.assertEqual(
                checked,
                [
                    "https://pradell360.cat/fitxa/pradata-new"
                    "?utm_source=telegram&utm_medium=channel&utm_campaign=pradata&preview=4"
                ],
            )

    def test_unavailable_entry_stays_pending_and_ready_entry_can_be_sent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            state_path.write_text(json.dumps(state()), encoding="utf-8")

            def verify(url: str) -> None:
                if "pradata-a?" in url:
                    raise RuntimeError("fitxa pendent")

            result = publish_payload(
                {"records": [record("a", "Entrada A"), record("b", "Entrada B")]},
                CONFIG,
                state_path,
                lambda *_args: 101,
                verify_entry=verify,
                defer_unavailable=True,
            )
            self.assertEqual(result["deferred"], [{"id": "a"}])
            self.assertEqual(result["sent"], 1)
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["acknowledged_ids"], ["b"])
            self.assertEqual(saved["deferred_record_ids"], ["a"])
            self.assertNotIn("last_success_at", saved)

    def test_dry_run_does_not_change_state_or_send(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            initial = state()
            state_path.write_text(json.dumps(initial), encoding="utf-8")

            result = publish_payload(
                {"meta": {"updated_at": "2026-08-13T15:01:00+02:00"}, "records": [record("new", "Nova")]},
                CONFIG,
                state_path,
                lambda *_args: self.fail("La simulació no pot enviar"),
                dry_run=True,
            )

            self.assertEqual(result["eligible"], 1)
            self.assertEqual(json.loads(state_path.read_text(encoding="utf-8")), initial)

    def test_successful_messages_are_saved_before_a_later_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            state_path.write_text(json.dumps(state()), encoding="utf-8")
            calls = 0

            def send(_channel: str, _text: str, _preview: str) -> int:
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise RuntimeError("fallada simulada")
                return 101

            payload = {
                "meta": {"updated_at": "2026-08-13T15:01:00+02:00"},
                "records": [
                    record("a", "Publicació A"),
                    record("b", "Publicació B"),
                ],
            }

            with self.assertRaisesRegex(RuntimeError, "fallada simulada"):
                publish_payload(payload, CONFIG, state_path, send)

            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(len(saved["acknowledged_ids"]), 1)
            self.assertEqual(len(saved["acknowledged_publication_keys"]), 1)
            self.assertEqual(len(saved["sent"]), 1)
            self.assertEqual(saved["sent"][0]["message_id"], 101)


if __name__ == "__main__":
    unittest.main()
