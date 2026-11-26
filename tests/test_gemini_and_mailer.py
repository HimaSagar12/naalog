from __future__ import annotations

import asyncio
import datetime
import json
import smtplib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

import gemini_service
import mailer
from storage import AppSettings, DayPage, DaySummary, NoteEntry, WeeklySummary, compute_page_fingerprint


class GeminiServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_photo_time_hint_and_multimodal_input(self) -> None:
        self.assertEqual(gemini_service._photo_time_hint("20261121_131542_abc123.jpg"), "13:15")
        self.assertEqual(gemini_service._photo_time_hint("plain.png"), "")

        img = self.root / "20261121_083010_ab12cd.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\n")
        page = DayPage(date="2026-11-21", text="5km morning run")

        blocks = gemini_service.build_multimodal_input(
            page, [img], fitness_goal="Fat loss + 130g protein"
        )
        self.assertEqual(blocks[0]["type"], "text")
        self.assertIn("Fitness & Diet Goal: Fat loss + 130g protein", str(blocks[0]["text"]))
        self.assertIn("5km morning run", str(blocks[0]["text"]))
        self.assertIn("added around 08:30", str(blocks[1]["text"]))
        self.assertEqual(blocks[2]["type"], "image")
        self.assertEqual(blocks[2]["mime_type"], "image/png")

    def test_multimodal_input_formats_locked_entries_and_draft(self) -> None:
        page = DayPage(
            date="2026-11-21",
            text="Breakfast: eggs\n\nWalk 30m\n\nDinner: soup",
            locked_entries=[
                NoteEntry(text="Breakfast: eggs", created_at="2026-11-21T08:45:10+05:30"),
                NoteEntry(text="Walk 30m", created_at=None),
            ],
            draft_text="Dinner: soup",
        )
        blocks = gemini_service.build_multimodal_input(page, [])
        body = str(blocks[0]["text"])
        self.assertIn("[08:45] Breakfast: eggs", body)
        self.assertIn("\n\nWalk 30m\n\nDinner: soup", body)

    def test_extract_output_text_and_render_html_escaping(self) -> None:
        payload = {
            "status": "completed",
            "steps": [
                {"type": "thought", "signature": "abc"},
                {
                    "type": "model_output",
                    "content": [{"type": "text", "text": "# Run & Lunch\n\n## Cardio\n- 5 km in **28m**\n"}],
                },
            ],
        }
        md = gemini_service.extract_output_text(payload)
        self.assertTrue(md.startswith("# Run & Lunch"))

        html_doc = gemini_service.render_summary_html(
            "2026-11-21",
            "Run <script>alert(1)</script>",
            (
                "# Run <script>\n\n"
                "| Meal / Time | Food & Portion | Est. Calories & Protein |\n"
                "| --- | --- | --- |\n"
                "| Chest Press | 2 x 12<br>1 x 12 | 30 lbs<br/>40 lbs |\n"
                "| Lunch · 13:15 | Dal + <b>rice</b> | ~550 kcal · ~22g |\n\n"
                "- **5 km** *easy* `zone 2`\n\n"
                "1. First takeaway\n"
                "2. Second takeaway"
            ),
            photo_embeds=[("cid-1@dailylog.local", "Photo 1 · 08:30")],
        )
        self.assertIn("&lt;script&gt;", html_doc)
        self.assertNotIn("<script>alert(1)</script>", html_doc)
        self.assertIn("&lt;b&gt;rice&lt;/b&gt;", html_doc)
        self.assertIn("2 x 12<br>1 x 12", html_doc)
        self.assertIn("30 lbs<br>40 lbs", html_doc)
        self.assertIn("<ol style=", html_doc)
        self.assertIn("First takeaway</li>", html_doc)
        self.assertIn("Second takeaway</li>", html_doc)
        self.assertIn("<table style=", html_doc)
        self.assertIn("<th style=", html_doc)
        self.assertIn("<td style=", html_doc)
        self.assertIn("Fitness &amp; Diet · 2026-11-21", html_doc)
        self.assertIn("<strong>5 km</strong>", html_doc)
        self.assertIn("<em>easy</em>", html_doc)
        self.assertIn("<code style=", html_doc)
        self.assertIn("<h1 style=", html_doc)
        self.assertIn('src="cid:cid-1@dailylog.local"', html_doc)
        self.assertIn("Photo 1 · 08:30", html_doc)

    def test_summarize_day_happy_path(self) -> None:
        img = self.root / "20261121_120000_aaaaaa.jpg"
        img.write_bytes(b"\xff\xd8\xff\xe0jpg")
        page = DayPage(date="2026-11-21", text="Bench press 60kg 3x8")
        captured_bodies: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.headers.get("x-goog-api-key"), "test-key")
            self.assertEqual(request.headers.get("Api-Revision"), gemini_service.API_REVISION)
            body = json.loads(request.content.decode("utf-8"))
            captured_bodies.append(body)
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "steps": [
                        {
                            "type": "model_output",
                            "content": [
                                {
                                    "type": "text",
                                    "text": "# Push Day\n\n## Workouts & Activity\n- Bench press: 60 kg, 3x8\n",
                                }
                            ],
                        }
                    ],
                },
            )

        async def _run() -> gemini_service.SummaryResult:
            transport = httpx.MockTransport(handler)
            async with httpx.AsyncClient(transport=transport) as client:
                return await gemini_service.summarize_day(
                    "test-key", "gemini-3.5-flash-lite", page, [img], client=client
                )

        res = asyncio.run(_run())
        self.assertEqual(res.title, "Push Day")
        self.assertEqual(res.model, "gemini-3.5-flash-lite")
        self.assertIn("Bench press", res.markdown)
        self.assertIn("Push Day</h1>", res.html)
        self.assertIn("<h1 style=", res.html)
        self.assertFalse(captured_bodies[0]["store"])

    def test_summarize_day_retries_503_and_falls_back_on_404(self) -> None:
        self.assertNotIn("gemini-4-argon", gemini_service._candidate_models("gemini-3.8-flash"))
        self.assertEqual(gemini_service._candidate_models("gemini-4-hydrogen")[0], "gemini-3.8-flash")
        page = DayPage(date="2026-11-21", text="20m walk")
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            model = body["model"]
            calls.append(model)
            if model == "gemini-4-argon":
                return httpx.Response(503, json={"error": {"message": "busy"}})
            if len([m for m in calls if m == "gemini-3.8-flash"]) == 1:
                return httpx.Response(503, json={"error": {"message": "retry once"}})
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "steps": [{"type": "model_output", "content": [{"type": "text", "text": "# Walk\n- 20m walk"}]}],
                },
            )

        async def noop_sleep(_: float) -> None:
            return None

        async def _run() -> gemini_service.SummaryResult:
            transport = httpx.MockTransport(handler)
            async with httpx.AsyncClient(transport=transport) as client:
                return await gemini_service.summarize_day(
                    "test-key", "gemini-4-argon", page, [], client=client, sleep_fn=noop_sleep
                )

        res = asyncio.run(_run())
        self.assertEqual(res.model, "gemini-3.8-flash")
        self.assertEqual(calls, ["gemini-4-argon"] * 3 + ["gemini-3.8-flash"] * 2)

    def test_summarize_day_auth_failure_does_not_retry(self) -> None:
        page = DayPage(date="2026-11-21", text="Walk")
        attempts = 0

        def handler(_: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            return httpx.Response(403, json={"error": {"message": "invalid key"}})

        async def _run() -> None:
            transport = httpx.MockTransport(handler)
            async with httpx.AsyncClient(transport=transport) as client:
                await gemini_service.summarize_day("bad-key", "gemini-3.5-flash-lite", page, [], client=client)

        with self.assertRaises(gemini_service.GeminiError):
            asyncio.run(_run())
        self.assertEqual(attempts, 1)

    def test_determine_summary_mode_stale_check_and_checkin_prompt(self) -> None:
        self.assertEqual(
            gemini_service.determine_summary_mode(
                "2026-11-20",
                now=datetime.datetime(2026, 11, 21, 10, 0),
            ),
            "wrapup",
        )
        self.assertEqual(
            gemini_service.determine_summary_mode(
                "2026-11-21",
                now=datetime.datetime(2026, 11, 21, 23, 29),
            ),
            "checkin",
        )
        self.assertEqual(
            gemini_service.determine_summary_mode(
                "2026-11-21",
                now=datetime.datetime(2026, 11, 21, 23, 30),
            ),
            "wrapup",
        )

        page = DayPage(date="2026-11-21", text="Oats + 2 eggs", updated_at="2026-11-21T10:00:00")
        fp = compute_page_fingerprint(page, fitness_goal="130g protein")
        checkin_summary = DaySummary(
            date="2026-11-21",
            title="Morning Check-in",
            markdown="# Check-in",
            html="<html></html>",
            model="gemini-3.5-flash-lite",
            generated_at="2026-11-21T12:00:00",
            mode="checkin",
            source_hash=fp,
        )
        self.assertFalse(
            gemini_service.is_summary_stale(
                page, checkin_summary, expected_mode="checkin", fitness_goal="130g protein"
            )
        )
        # Past 23:30 cutoff -> upgrades checkin to wrapup
        self.assertTrue(
            gemini_service.is_summary_stale(
                page, checkin_summary, expected_mode="wrapup", fitness_goal="130g protein"
            )
        )
        # Changing content marks checkin stale
        self.assertTrue(
            gemini_service.is_summary_stale(
                DayPage(date="2026-11-21", text="Oats + 2 eggs\n\nLunch dal"),
                checkin_summary,
                expected_mode="checkin",
                fitness_goal="130g protein",
            )
        )
        # Legacy summary without source_hash falls back to updated_at vs generated_at
        legacy_wrapup = DaySummary(
            date="2026-11-20",
            title="Wrap",
            markdown="# Wrap",
            html="<html></html>",
            model="gemini-3.5-flash-lite",
            generated_at="2026-11-20T22:00:00",
            mode="wrapup",
            source_hash="",
        )
        self.assertFalse(
            gemini_service.is_summary_stale(
                DayPage(date="2026-11-20", text="Run", updated_at="2026-11-20T21:00:00"),
                legacy_wrapup,
                expected_mode="wrapup",
            )
        )
        self.assertTrue(
            gemini_service.is_summary_stale(
                DayPage(date="2026-11-20", text="Run", updated_at="2026-11-20T23:00:00"),
                legacy_wrapup,
                expected_mode="wrapup",
            )
        )

        captured_bodies: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured_bodies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "steps": [
                        {
                            "type": "model_output",
                            "content": [{"type": "text", "text": "# Mid-Day Check-in\n- On track"}],
                        }
                    ],
                },
            )

        async def _run_checkin() -> gemini_service.SummaryResult:
            transport = httpx.MockTransport(handler)
            async with httpx.AsyncClient(transport=transport) as client:
                return await gemini_service.summarize_day(
                    "test-key",
                    "gemini-3.8-flash",
                    page,
                    [],
                    client=client,
                    now=datetime.datetime(2026, 11, 21, 14, 15),
                    body_profile="28M, 178cm, 78kg, TDEE ~2500 kcal",
                )

        res = asyncio.run(_run_checkin())
        self.assertEqual(res.mode, "checkin")
        self.assertEqual(captured_bodies[0]["system_instruction"], gemini_service.CHECKIN_SYSTEM_INSTRUCTION)
        prompt_text = captured_bodies[0]["input"][0]["text"]
        self.assertIn("Mid-day check-in (current time: 14:15", prompt_text)
        self.assertIn("User Profile & Daily Targets: 28M, 178cm, 78kg, TDEE ~2500 kcal", prompt_text)
        for instr in (gemini_service.SYSTEM_INSTRUCTION, gemini_service.CHECKIN_SYSTEM_INSTRUCTION):
            self.assertIn("bone-in", instr)
            self.assertIn("severe calorie deficit", instr)
            self.assertIn("sum those exact row numbers", instr)
            self.assertIn("caffeine", instr)

        # Reports context triggers staleness and embeds into multimodal prompt
        self.assertTrue(
            gemini_service.is_summary_stale(
                page,
                checkin_summary,
                expected_mode="checkin",
                fitness_goal="130g protein",
                reports_context="- [2026-11-10 (Latest) · cult.pdf] Weight 78kg, BF 21.5%",
            )
        )
        blocks_with_reports = gemini_service.build_multimodal_input(
            page,
            [],
            reports_context="- [2026-11-10 (Latest) · cult.pdf] Weight 78kg, BF 21.5%",
        )
        self.assertIn("Body Checkup & Lab Reports History:", str(blocks_with_reports[0]["text"]))
        self.assertIn("Weight 78kg, BF 21.5%", str(blocks_with_reports[0]["text"]))

    def test_extract_profile_report_supports_pdf_image_and_txt(self) -> None:
        pdf_path = self.root / "cult_checkup.pdf"
        pdf_path.write_bytes(b"%PDF-1.4\nfake pdf")
        img_path = self.root / "scan.png"
        img_path.write_bytes(b"\x89PNG\r\n\x1a\n")
        txt_path = self.root / "notes.txt"
        txt_path.write_text("BMR: 1710 kcal\nWeight: 78 kg", encoding="utf-8")

        captured_inputs: list[list[dict]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            captured_inputs.append(body["input"])
            idx = len(captured_inputs)
            if idx == 1:
                text = "DATE: 2026-10-18\nWeight 78.4 kg; BF 21.6%\nBMR 1715 kcal; Est TDEE ~2500 kcal"
            else:
                text = "Vitamin D 19 ng/mL (Low)"
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "steps": [{"type": "model_output", "content": [{"type": "text", "text": text}]}],
                },
            )

        async def _run_all() -> tuple[
            gemini_service.ProfileExtractionResult,
            gemini_service.ProfileExtractionResult,
            gemini_service.ProfileExtractionResult,
        ]:
            transport = httpx.MockTransport(handler)
            async with httpx.AsyncClient(transport=transport) as client:
                r1 = await gemini_service.extract_profile_report(
                    "test-key", "gemini-3.8-flash", pdf_path, "application/pdf", client=client
                )
                r2 = await gemini_service.extract_profile_report(
                    "test-key", "gemini-3.8-flash", img_path, "image/png", client=client
                )
                r3 = await gemini_service.extract_profile_report(
                    "test-key", "gemini-3.8-flash", txt_path, "text/plain", client=client
                )
                return r1, r2, r3

        res_pdf, res_img, res_txt = asyncio.run(_run_all())
        self.assertEqual(res_pdf.report_date, "2026-10-18")
        self.assertEqual(res_pdf.summary, "Weight 78.4 kg; BF 21.6%\nBMR 1715 kcal; Est TDEE ~2500 kcal")
        self.assertEqual(captured_inputs[0][1]["type"], "document")
        self.assertEqual(captured_inputs[0][1]["mime_type"], "application/pdf")

        self.assertIsNone(res_img.report_date)
        self.assertEqual(captured_inputs[1][1]["type"], "image")
        self.assertEqual(captured_inputs[1][1]["mime_type"], "image/png")

        self.assertEqual(captured_inputs[2][0]["type"], "text")
        self.assertIn("BMR: 1710 kcal", captured_inputs[2][0]["text"])

    def test_weekly_input_stale_summarize_week_and_whatsapp_format(self) -> None:
        from storage import compute_week_fingerprint

        day_records = [
            ("2026-11-23", "# Mon Wrap\n- ~1850 kcal · ~130g protein", "Eggs + chicken", 1),
            ("2026-11-24", "", "", 0),
            ("2026-11-25", "", "barbel shrugs\n20 kg 3 sets 10 reps each\nlat pull 25 lbs 2x10", 0),
        ]
        fp_entries = [
            ("2026-11-23", "Eggs + chicken", ["a.jpg"]),
            ("2026-11-24", "", []),
            ("2026-11-25", "barbel shrugs\n20 kg 3 sets 10 reps each\nlat pull 25 lbs 2x10", []),
        ]
        prev_md = "# Earlier Week\n\n## Weights & Strength Log\n- Barbell Shrugs: 15 kg 3x10"
        blocks = gemini_service.build_weekly_input(
            "2026-11-23",
            "2026-11-25",
            day_records,
            fitness_goal="Lean recomp",
            body_profile="70.1kg, TDEE ~2164",
            reports_context="- [2026-11-10 (Latest) · inbody.pdf] SMM 32kg",
            previous_week_markdown=prev_md,
        )
        prompt_body = str(blocks[0]["text"])
        self.assertIn("2026-11-23 (Mon) to 2026-11-25 (3 days in window)", prompt_body)
        self.assertIn("Previous Week Strength Baseline:", prompt_body)
        self.assertIn("Barbell Shrugs: 15 kg 3x10", prompt_body)
        self.assertIn("(No log)", prompt_body)
        self.assertIn("barbel shrugs", prompt_body)

        fp = compute_week_fingerprint(
            "2026-11-23",
            "2026-11-25",
            fp_entries,
            "Lean recomp",
            "70.1kg, TDEE ~2164",
            "- [2026-11-10 (Latest) · inbody.pdf] SMM 32kg",
        )
        cached = WeeklySummary(
            week_start="2026-11-23",
            week_end="2026-11-25",
            title="Mon-Wed Wrap",
            markdown="# Mon-Wed Wrap\n\n## Weights & Strength Log\n| Exercise | Sessions | Working Sets & Weights |\n| --- | --- | --- |\n| **Barbell Shrugs** | 1 | 3×10 @ 20 kg |",
            html="<html></html>",
            model="gemini-3.8-flash",
            generated_at="2026-11-25T21:00:00",
            source_hash=fp,
            days_logged=2,
        )
        self.assertFalse(
            gemini_service.is_weekly_stale(
                "2026-11-23",
                "2026-11-25",
                cached,
                fp_entries,
                fitness_goal="Lean recomp",
                body_profile="70.1kg, TDEE ~2164",
                reports_context="- [2026-11-10 (Latest) · inbody.pdf] SMM 32kg",
            )
        )
        # Moving to Thursday (new week_end) triggers staleness
        self.assertTrue(
            gemini_service.is_weekly_stale(
                "2026-11-23",
                "2026-11-26",
                cached,
                fp_entries,
                fitness_goal="Lean recomp",
                body_profile="70.1kg, TDEE ~2164",
                reports_context="- [2026-11-10 (Latest) · inbody.pdf] SMM 32kg",
            )
        )

        wa_text = gemini_service.format_weekly_for_whatsapp(cached)
        self.assertIn("*Weekly Fitness & Diet (2026-11-23 to 2026-11-25)*", wa_text)
        self.assertIn("*Weights & Strength Log*", wa_text)
        self.assertIn("• *Barbell Shrugs*", wa_text)
        self.assertIn("3×10 @ 20 kg", wa_text)
        self.assertNotIn("| --- |", wa_text)

        captured_bodies: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured_bodies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "steps": [
                        {
                            "type": "model_output",
                            "content": [
                                {"type": "text", "text": "# Mon–Wed Progression\n\n## Weekly Snapshot\n- 2/3 days"}
                            ],
                        }
                    ],
                },
            )

        async def _run_week() -> gemini_service.WeeklyResult:
            transport = httpx.MockTransport(handler)
            async with httpx.AsyncClient(transport=transport) as client:
                return await gemini_service.summarize_week(
                    "test-key",
                    "gemini-3.8-flash",
                    "2026-11-23",
                    "2026-11-25",
                    day_records,
                    client=client,
                    fitness_goal="Lean recomp",
                )

        res = asyncio.run(_run_week())
        self.assertEqual(res.title, "Mon–Wed Progression")
        self.assertEqual(res.days_logged, 2)
        self.assertEqual(captured_bodies[0]["system_instruction"], gemini_service.WEEKLY_SYSTEM_INSTRUCTION)
        self.assertIn("Weekly Fitness &amp; Diet · 2026-11-23 to 2026-11-25", res.html)


class MailerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.summary = DaySummary(
            date="2026-11-21",
            title="Easy 5K",
            markdown="# Easy 5K\n\n- 5 km jog",
            html="<html><body><h1>Easy 5K</h1></body></html>",
            model="gemini-3.5-flash-lite",
            generated_at="2026-11-21T12:00:00+05:30",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_build_summary_email_embeds_inline_html_and_cid_photos_without_attachments(self) -> None:
        photo = self.root / "20261121_071500_run.jpg"
        photo.write_bytes(b"jpeg-bytes")

        settings_plain = AppSettings(
            smtp_host="smtp.gmail.com",
            smtp_port=465,
            smtp_username="me@gmail.com",
            smtp_password="app-password",
            recipient_email="",
            attach_photos_to_email=False,
        )
        msg_plain = mailer.build_summary_email(settings_plain, self.summary, [photo])
        self.assertEqual(msg_plain["To"], "me@gmail.com")
        self.assertEqual(msg_plain["Subject"], "Fitness & Diet — 2026-11-21: Easy 5K")
        self.assertEqual(msg_plain.get_content_type(), "multipart/alternative")
        self.assertEqual(list(msg_plain.iter_attachments()), [])

        settings_with_photo = AppSettings(
            smtp_host="smtp.gmail.com",
            smtp_port=587,
            smtp_username="me@gmail.com",
            smtp_password="abcd efgh ijkl mnop",
            recipient_email="dest@gmail.com",
            attach_photos_to_email=True,
        )
        msg_embedded = mailer.build_summary_email(settings_with_photo, self.summary, [photo])
        self.assertEqual(msg_embedded["To"], "dest@gmail.com")
        self.assertEqual(msg_embedded.get_content_type(), "multipart/alternative")
        self.assertEqual(list(msg_embedded.iter_attachments()), [])

        html_part = msg_embedded.get_body(preferencelist=("html",))
        self.assertIsNotNone(html_part)
        assert html_part is not None
        html_body = html_part.get_content()

        image_parts = [p for p in msg_embedded.walk() if p.get_content_maintype() == "image"]
        self.assertEqual(len(image_parts), 1)
        self.assertEqual(image_parts[0].get_content_disposition(), "inline")
        cid = image_parts[0]["Content-ID"]
        self.assertIsNotNone(cid)
        self.assertIn(f'src="cid:{cid[1:-1]}"', html_body)
        self.assertIn("Photo 1 · 07:15", html_body)

        checkin_summary = DaySummary(
            date="2026-11-21",
            title="Afternoon Protein",
            markdown="# Afternoon Protein",
            html="<html><body><h1>Afternoon Protein</h1></body></html>",
            model="gemini-3.5-flash-lite",
            generated_at="2026-11-21T14:00:00+05:30",
            mode="checkin",
        )
        msg_checkin = mailer.build_summary_email(settings_plain, checkin_summary)
        self.assertEqual(msg_checkin["Subject"], "Fitness & Diet Check-in — 2026-11-21: Afternoon Protein")

    def test_send_summary_email_uses_ssl_and_starttls_and_validates_creds(self) -> None:
        with self.assertRaises(mailer.MailError):
            asyncio.run(mailer.send_summary_email(AppSettings(), self.summary))

        ssl_settings = AppSettings(
            smtp_host="smtp.gmail.com",
            smtp_port=465,
            smtp_username="me@gmail.com",
            smtp_password="abcd efgh ijkl mnop",
        )
        with mock.patch("smtplib.SMTP_SSL") as ssl_cls:
            asyncio.run(mailer.send_summary_email(ssl_settings, self.summary))
            server = ssl_cls.return_value.__enter__.return_value
            server.login.assert_called_once_with("me@gmail.com", "abcdefghijklmnop")
            server.send_message.assert_called_once()

        tls_settings = AppSettings(
            smtp_host="smtp.gmail.com",
            smtp_port=587,
            smtp_username="me@gmail.com",
            smtp_password="wrong",
        )
        with mock.patch("smtplib.SMTP") as smtp_cls:
            smtp_cls.return_value.__enter__.return_value.login.side_effect = smtplib.SMTPAuthenticationError(
                535, b"Bad creds"
            )
            with self.assertRaises(mailer.MailError):
                asyncio.run(mailer.send_summary_email(tls_settings, self.summary))

    def test_build_and_send_weekly_email(self) -> None:
        weekly = WeeklySummary(
            week_start="2026-11-23",
            week_end="2026-11-26",
            title="Steady Push & Recomp",
            markdown="# Steady Push & Recomp\n\n- Avg 1,920 kcal",
            html="<html></html>",
            model="gemini-3.8-flash",
            generated_at="2026-11-26T18:00:00+05:30",
            days_logged=4,
        )
        settings = AppSettings(
            smtp_host="smtp.gmail.com",
            smtp_port=465,
            smtp_username="me@gmail.com",
            smtp_password="abcd efgh ijkl mnop",
        )
        msg = mailer.build_weekly_email(settings, weekly)
        self.assertEqual(
            msg["Subject"],
            "Weekly Fitness & Diet (2026-11-23 to 2026-11-26): Steady Push & Recomp",
        )
        html_part = msg.get_body(preferencelist=("html",))
        self.assertIsNotNone(html_part)
        assert html_part is not None
        self.assertIn("Weekly Fitness &amp; Diet · 2026-11-23 to 2026-11-26", html_part.get_content())

        with mock.patch("smtplib.SMTP_SSL") as ssl_cls:
            asyncio.run(mailer.send_weekly_email(settings, weekly))
            server = ssl_cls.return_value.__enter__.return_value
            server.login.assert_called_once_with("me@gmail.com", "abcdefghijklmnop")
            server.send_message.assert_called_once()


if __name__ == "__main__":
    unittest.main()
