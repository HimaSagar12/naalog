from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from storage import (
    AppSettings,
    DayPage,
    NoteEntry,
    PageStore,
    ProfileReportStore,
    SettingsStore,
    WeeklyReportStore,
    compute_page_fingerprint,
    compute_week_fingerprint,
    resolve_data_dir,
    week_bounds,
)


class PageStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = PageStore(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_load_unsaved_date_returns_empty_page(self) -> None:
        page = self.store.load_page("2026-11-20")
        self.assertEqual(page.date, "2026-11-20")
        self.assertEqual(page.text, "")
        self.assertEqual(page.photos, [])
        self.assertIsNone(page.updated_at)

    def test_save_text_persists_json_and_notes_and_cleans_blank_page(self) -> None:
        saved = self.store.save_text("2026-11-20", "30 min walk\n15 pushups")
        self.assertEqual(saved.text, "30 min walk\n15 pushups")
        self.assertIsNotNone(saved.updated_at)

        pdir = self.store.page_dir("2026-11-20")
        self.assertTrue((pdir / "page.json").is_file())
        self.assertEqual((pdir / "notes.txt").read_text(encoding="utf-8"), "30 min walk\n15 pushups")

        reloaded = self.store.load_page("2026-11-20")
        self.assertEqual(reloaded.text, "30 min walk\n15 pushups")

        # Clearing text with no photos deletes the empty directory
        cleared = self.store.save_text("2026-11-20", "   \n  ")
        self.assertEqual(cleared.text, "")
        self.assertFalse(pdir.exists())

    def test_add_photo_file_copies_uniquely_and_survives_source_deletion(self) -> None:
        src_dir = self.root / "incoming"
        src_dir.mkdir()
        src = src_dir / "workout.jpg"
        src.write_bytes(b"fake-jpeg-1")

        name1 = self.store.add_photo_file("2026-11-20", src)
        src.write_bytes(b"fake-jpeg-2")
        name2 = self.store.add_photo_file("2026-11-20", src)
        src.unlink()

        self.assertNotEqual(name1, name2)
        self.assertEqual(self.store.photo_path("2026-11-20", name1).read_bytes(), b"fake-jpeg-1")
        self.assertEqual(self.store.photo_path("2026-11-20", name2).read_bytes(), b"fake-jpeg-2")

        page = self.store.load_page("2026-11-20")
        self.assertEqual(page.photos, [name1, name2])

    def test_add_photo_bytes_writes_file_and_persists(self) -> None:
        fname = self.store.add_photo_bytes("2026-11-19", b"\xff\xd8\xff\xe0test", ext=".jpg")
        self.assertTrue(fname.endswith(".jpg"))
        self.assertEqual(self.store.photo_path("2026-11-19", fname).read_bytes(), b"\xff\xd8\xff\xe0test")

        page = self.store.load_page("2026-11-19")
        self.assertEqual(page.photos, [fname])

    def test_remove_photo_deletes_file_and_cleans_empty_dir(self) -> None:
        fname = self.store.add_photo_bytes("2026-11-18", b"img-bytes", ext="png")
        photo_file = self.store.photo_path("2026-11-18", fname)
        self.assertTrue(photo_file.is_file())

        after = self.store.remove_photo("2026-11-18", fname)
        self.assertEqual(after.photos, [])
        self.assertFalse(photo_file.exists())
        self.assertFalse(self.store.page_dir("2026-11-18").exists())

        # With text present, removing the photo preserves the text and directory
        self.store.save_text("2026-11-18", "Stretching")
        fname2 = self.store.add_photo_bytes("2026-11-18", b"img2")
        after2 = self.store.remove_photo("2026-11-18", fname2)
        self.assertEqual(after2.text, "Stretching")
        self.assertEqual(after2.photos, [])
        self.assertTrue(self.store.page_dir("2026-11-18").exists())

    def test_load_page_drops_stale_missing_photo_entries(self) -> None:
        fname1 = self.store.add_photo_bytes("2026-11-17", b"one")
        fname2 = self.store.add_photo_bytes("2026-11-17", b"two")
        self.store.photo_path("2026-11-17", fname1).unlink()

        page = self.store.load_page("2026-11-17")
        self.assertEqual(page.photos, [fname2])

    def test_list_pages_sorted_newest_first_and_excludes_empty(self) -> None:
        self.store.save_text("2026-11-10", "\n  Bench press 3x8  \nSquats 3x5")
        self.store.save_text("2026-11-15", "Morning run " + ("x" * 100))
        self.store.add_photo_bytes("2026-11-12", b"photo")
        self.store.save_text("2026-11-14", "   ")  # empty, ignored

        pages = self.store.list_pages()
        self.assertEqual([p.date for p in pages], ["2026-11-15", "2026-11-12", "2026-11-10"])
        self.assertLessEqual(len(pages[0].snippet), 70)
        self.assertTrue(pages[0].snippet.endswith("..."))
        self.assertEqual(pages[1].snippet, "")
        self.assertEqual(pages[1].photo_count, 1)
        self.assertEqual(pages[2].snippet, "Bench press 3x8")
        self.assertEqual(pages[2].photo_count, 0)
        self.assertFalse(pages[2].has_summary)

    def test_save_and_load_summary_persists_and_survives_blank_text(self) -> None:
        self.assertIsNone(self.store.load_summary("2026-11-21"))
        self.store.save_text("2026-11-21", "5k easy jog")
        saved = self.store.save_summary(
            "2026-11-21",
            title="5K Easy Jog",
            markdown="# 5K Easy Jog\n\n- 5 km jog",
            html="<html><body><h1>5K Easy Jog</h1></body></html>",
            model="gemini-3.5-flash-lite",
        )
        self.assertEqual(saved.title, "5K Easy Jog")
        self.assertTrue(self.store.summary_json_path("2026-11-21").is_file())
        self.assertTrue(self.store.summary_md_path("2026-11-21").is_file())
        self.assertTrue(self.store.summary_html_path("2026-11-21").is_file())

        reloaded = self.store.load_summary("2026-11-21")
        self.assertIsNotNone(reloaded)
        assert reloaded is not None
        self.assertEqual(reloaded.title, "5K Easy Jog")
        self.assertEqual(reloaded.model, "gemini-3.5-flash-lite")

        # Clearing notes while a summary exists keeps the summary and updates text to empty
        self.store.save_text("2026-11-21", "")
        self.assertEqual(self.store.load_page("2026-11-21").text, "")
        self.assertIsNotNone(self.store.load_summary("2026-11-21"))

        listed = self.store.list_pages()
        self.assertEqual(len(listed), 1)
        self.assertTrue(listed[0].has_summary)

    def test_settings_store_defaults_and_round_trip(self) -> None:
        settings_store = SettingsStore(self.root)
        defaults = settings_store.load()
        self.assertEqual(defaults.gemini_api_key, "")
        self.assertEqual(defaults.gemini_model, "gemini-3.8-flash")
        self.assertEqual(defaults.body_profile, "")
        self.assertEqual(defaults.fitness_goal, "")
        self.assertEqual(defaults.smtp_port, 465)
        self.assertTrue(defaults.attach_photos_to_email)

        updated = AppSettings(
            gemini_api_key="test-key",
            gemini_model="gemini-4-argon",
            body_profile="28M, 178cm, 78kg, TDEE ~2500 kcal, target 1900 kcal",
            fitness_goal="Lean cut, 130g protein",
            smtp_host="smtp.example.com",
            smtp_port=587,
            smtp_username="me@example.com",
            smtp_password="app-password",
            recipient_email="dest@example.com",
            attach_photos_to_email=False,
        )
        settings_store.save(updated)
        reloaded = settings_store.load()
        self.assertEqual(reloaded, updated)

        # Legacy gemini-4-hydrogen model upgrades automatically to default gemini-3.8-flash
        legacy_settings = AppSettings(gemini_api_key="test-key", gemini_model="gemini-4-hydrogen")
        settings_store.save(legacy_settings)
        migrated_settings = settings_store.load()
        self.assertEqual(migrated_settings.gemini_model, "gemini-3.8-flash")

    def test_rejects_invalid_dates_and_path_traversal(self) -> None:
        for bad_date in ["../evil", "20261120", "2026-02-30", "2026-11-20/extra", ""]:
            with self.assertRaises(ValueError):
                self.store.validate_date(bad_date)

        for bad_name in ["../photo.jpg", "sub/photo.jpg", "..", ".", "", "a\\b.jpg"]:
            with self.assertRaises(ValueError):
                self.store.photo_path("2026-11-20", bad_name)

    def test_resolve_data_dir_respects_flet_env_var(self) -> None:
        with mock.patch.dict(os.environ, {"FLET_APP_STORAGE_DATA": "/tmp/flet_android_data"}):
            self.assertEqual(resolve_data_dir(), Path("/tmp/flet_android_data"))
        with mock.patch.dict(os.environ, {"FLET_APP_STORAGE_DATA": ""}, clear=False):
            resolved = resolve_data_dir()
            self.assertEqual(resolved.name, "local_data")

    def test_commit_draft_update_locked_entry_and_legacy_migration(self) -> None:
        date_str = "2026-11-21"
        p1 = self.store.commit_draft(date_str, "Breakfast: 3 eggs")
        self.assertEqual(len(p1.locked_entries), 1)
        self.assertEqual(p1.locked_entries[0].text, "Breakfast: 3 eggs")
        self.assertIsNotNone(p1.locked_entries[0].created_at)
        self.assertEqual(p1.draft_text, "")
        self.assertEqual(p1.text, "Breakfast: 3 eggs")

        p2 = self.store.commit_draft(date_str, "Lunch: paneer bowl")
        self.assertEqual([e.text for e in p2.locked_entries], ["Breakfast: 3 eggs", "Lunch: paneer bowl"])
        self.assertEqual(p2.text, "Breakfast: 3 eggs\n\nLunch: paneer bowl")

        p3 = self.store.save_draft(date_str, "Snacks: apple")
        self.assertEqual([e.text for e in p3.locked_entries], ["Breakfast: 3 eggs", "Lunch: paneer bowl"])
        self.assertEqual(p3.draft_text, "Snacks: apple")
        self.assertEqual(p3.text, "Breakfast: 3 eggs\n\nLunch: paneer bowl\n\nSnacks: apple")

        # Photo add/remove preserves both locked_entries and draft_text
        fname = self.store.add_photo_bytes(date_str, b"img-data", ext=".jpg")
        after_add = self.store.load_page(date_str)
        self.assertEqual(after_add.photos, [fname])
        self.assertEqual(len(after_add.locked_entries), 2)
        self.assertEqual(after_add.draft_text, "Snacks: apple")

        after_remove = self.store.remove_photo(date_str, fname)
        self.assertEqual(after_remove.photos, [])
        self.assertEqual(len(after_remove.locked_entries), 2)
        self.assertEqual(after_remove.draft_text, "Snacks: apple")

        # Update locked entry preserves created_at and draft_text
        original_ts = after_remove.locked_entries[1].created_at
        updated = self.store.update_locked_entry(date_str, 1, "Lunch: dal + paneer")
        self.assertEqual(updated.locked_entries[1].text, "Lunch: dal + paneer")
        self.assertEqual(updated.locked_entries[1].created_at, original_ts)
        self.assertEqual(updated.draft_text, "Snacks: apple")

        # Empty update removes only that locked block
        removed = self.store.update_locked_entry(date_str, 0, "   ")
        self.assertEqual([e.text for e in removed.locked_entries], ["Lunch: dal + paneer"])
        self.assertEqual(removed.draft_text, "Snacks: apple")

        with self.assertRaises(IndexError):
            self.store.update_locked_entry(date_str, 5, "Nope")

        # Legacy v0.2.x page.json without locked_entries migrates on load
        legacy_date = "2026-11-16"
        legacy_dir = self.store.page_dir(legacy_date)
        legacy_dir.mkdir(parents=True, exist_ok=True)
        (legacy_dir / "page.json").write_text(
            json.dumps(
                {
                    "date": legacy_date,
                    "text": "Legacy dinner notes",
                    "photos": [],
                    "updated_at": "2026-11-16T21:15:00+05:30",
                }
            ),
            encoding="utf-8",
        )
        migrated = self.store.load_page(legacy_date)
        self.assertEqual(migrated.text, "Legacy dinner notes")
        self.assertEqual(
            migrated.locked_entries,
            [NoteEntry(text="Legacy dinner notes", created_at="2026-11-16T21:15:00+05:30")],
        )
        self.assertEqual(migrated.draft_text, "")

    def test_summary_metadata_mark_emailed_and_fingerprint_stability(self) -> None:
        date_str = "2026-11-21"
        draft_page = self.store.save_draft(date_str, "20m run + paneer bowl")
        fp_draft = compute_page_fingerprint(draft_page, fitness_goal="130g protein")
        locked_page = self.store.commit_draft(date_str)
        fp_locked = compute_page_fingerprint(locked_page, fitness_goal="130g protein")
        self.assertEqual(fp_draft, fp_locked)

        changed_page = self.store.save_draft(date_str, "300ml milk")
        self.assertNotEqual(fp_locked, compute_page_fingerprint(changed_page, fitness_goal="130g protein"))
        self.assertNotEqual(fp_locked, compute_page_fingerprint(locked_page, fitness_goal="150g protein"))
        self.assertNotEqual(
            fp_locked,
            compute_page_fingerprint(locked_page, fitness_goal="130g protein", body_profile="TDEE 2500 kcal"),
        )
        self.assertNotEqual(
            fp_locked,
            compute_page_fingerprint(locked_page, fitness_goal="130g protein", reports_context="BF 22%"),
        )

        saved = self.store.save_summary(
            date_str,
            title="Mid-Day Check-in",
            markdown="# Check-in\n- Running",
            html="<html><body>Check-in</body></html>",
            model="gemini-3.5-flash-lite",
            mode="checkin",
            source_hash=fp_locked,
        )
        self.assertEqual(saved.mode, "checkin")
        self.assertEqual(saved.source_hash, fp_locked)
        self.assertIsNone(saved.emailed_at)

        emailed = self.store.mark_summary_emailed(date_str)
        self.assertIsNotNone(emailed)
        assert emailed is not None
        self.assertIsNotNone(emailed.emailed_at)
        reloaded = self.store.load_summary(date_str)
        self.assertEqual(reloaded, emailed)

        # Legacy summary.json without mode/source_hash/emailed_at loads safely
        legacy_date = "2026-11-15"
        legacy_dir = self.store.page_dir(legacy_date)
        legacy_dir.mkdir(parents=True, exist_ok=True)
        (legacy_dir / "summary.json").write_text(
            json.dumps(
                {
                    "date": legacy_date,
                    "title": "Rest Day",
                    "markdown": "# Rest Day",
                    "html": "<html></html>",
                    "model": "gemini-3.5-flash-lite",
                    "generated_at": "2026-11-15T22:00:00+05:30",
                }
            ),
            encoding="utf-8",
        )
        legacy_summary = self.store.load_summary(legacy_date)
        self.assertIsNotNone(legacy_summary)
        assert legacy_summary is not None
        self.assertEqual(legacy_summary.mode, "wrapup")
        self.assertEqual(legacy_summary.source_hash, "")
        self.assertIsNone(legacy_summary.emailed_at)


class ProfileReportStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.reports = ProfileReportStore(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_multi_file_dedupe_replace_extract_context_and_remove(self) -> None:
        pdf_src = self.root / "cult_bca.pdf"
        pdf_src.write_bytes(b"%PDF-1.4\nbody composition oct")
        oct_rep, status1 = self.reports.add_report_file(pdf_src)
        self.assertEqual(status1, "added")
        self.assertEqual(oct_rep.mime_type, "application/pdf")

        # Identical SHA-256 re-upload skips duplication
        dup_rep, status_dup = self.reports.add_report_bytes("renamed_copy.pdf", b"%PDF-1.4\nbody composition oct")
        self.assertEqual(status_dup, "duplicate")
        self.assertEqual(dup_rep.id, oct_rep.id)
        self.assertEqual(len(self.reports.list_reports()), 1)

        # Adding more files is unlimited (PNG + TXT)
        img_rep, status_img = self.reports.add_report_bytes("blood_test.png", b"\x89PNG\r\n\x1a\nlab")
        self.assertEqual(status_img, "added")
        self.assertEqual(img_rep.mime_type, "image/png")

        txt_rep, status_txt = self.reports.add_report_bytes("dexa_summary.txt", b"BF 21.8%\nBMR 1720")
        self.assertEqual(status_txt, "added")
        self.assertEqual(txt_rep.mime_type, "text/plain")
        self.assertEqual(len(self.reports.list_reports()), 3)

        # Save extracted summaries with chronological dates
        self.reports.save_extraction(
            img_rep.id,
            "Vitamin D 18 ng/mL (Low); HbA1c 5.2%",
            "gemini-3.8-flash",
            report_date="2026-11-10",
        )
        self.reports.save_extraction(
            oct_rep.id,
            "Weight 79.6 kg · BF 23.1% · BMR 1705 kcal",
            "gemini-3.8-flash",
            report_date="2026-10-15",
        )
        ctx = self.reports.build_reports_context()
        oct_pos = ctx.index("2026-10-15")
        nov_pos = ctx.index("2026-11-10")
        self.assertLess(oct_pos, nov_pos)
        self.assertIn("[2026-11-10 (Latest) · blood_test.png]", ctx)

        # Same-filename new bytes cleanly replace old stored file and clear stale extraction
        old_oct_path = self.reports.report_path(oct_rep.stored_name)
        self.assertTrue(old_oct_path.is_file())
        replaced, status_rep = self.reports.add_report_bytes("cult_bca.pdf", b"%PDF-1.4\nupdated oct report")
        self.assertEqual(status_rep, "replaced")
        self.assertFalse(old_oct_path.exists())
        self.assertEqual(replaced.extracted_summary, "")
        self.assertNotIn("Weight 79.6 kg", self.reports.build_reports_context())

        # Remove deletes disk copy and context entry
        self.assertTrue(self.reports.remove_report(img_rep.id))
        self.assertFalse(self.reports.remove_report("nonexistent-id"))
        self.assertEqual(self.reports.build_reports_context(), "")

    def test_rejects_invalid_extensions_and_path_traversal(self) -> None:
        with self.assertRaises(ValueError):
            self.reports.add_report_bytes("bad.exe", b"mz")
        with self.assertRaises(ValueError):
            self.reports.report_path("../evil.pdf")


class WeeklyReportStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.weekly = WeeklyReportStore(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_week_bounds_fingerprint_and_weekly_round_trip(self) -> None:
        import datetime

        today = datetime.date(2026, 11, 26)  # Thursday
        self.assertEqual(
            week_bounds("2026-11-25", today=today),
            ("2026-11-23", "2026-11-26", "2026-11-29"),
        )
        # Past week spans full Monday -> Sunday
        self.assertEqual(
            week_bounds("2026-11-18", today=today),
            ("2026-11-16", "2026-11-22", "2026-11-22"),
        )

        fp1 = compute_week_fingerprint(
            "2026-11-23",
            "2026-11-26",
            [("2026-11-25", "Bench 60kg 3x8", [])],
            fitness_goal="135g protein",
        )
        fp2 = compute_week_fingerprint(
            "2026-11-23",
            "2026-11-26",
            [("2026-11-25", "Bench 65kg 3x8", [])],
            fitness_goal="135g protein",
        )
        self.assertNotEqual(fp1, fp2)

        saved = self.weekly.save_weekly(
            "2026-11-23",
            "2026-11-26",
            "Push & Recomp Week",
            "# Push & Recomp Week\n\n- 1 session",
            "<html><body><h1>Push</h1></body></html>",
            "gemini-3.8-flash",
            source_hash=fp1,
            days_logged=3,
        )
        self.assertEqual(saved.days_logged, 3)
        self.assertIsNone(saved.emailed_at)
        self.assertTrue(self.weekly.summary_md_path("2026-11-23").is_file())
        self.assertTrue(self.weekly.summary_html_path("2026-11-23").is_file())

        emailed = self.weekly.mark_weekly_emailed("2026-11-23")
        self.assertIsNotNone(emailed)
        assert emailed is not None
        self.assertIsNotNone(emailed.emailed_at)
        self.assertEqual(self.weekly.load_weekly("2026-11-23"), emailed)

        self.weekly.save_weekly("2026-11-16", "2026-11-22", "Earlier", "# Earlier", "<html></html>", "m")
        self.assertEqual(self.weekly.list_weeks(), ["2026-11-23", "2026-11-16"])


if __name__ == "__main__":
    unittest.main()
