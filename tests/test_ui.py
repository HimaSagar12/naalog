from __future__ import annotations

import asyncio
import datetime
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import flet as ft

import camera
import main
from gemini_service import SummaryResult
from storage import (
    AppSettings,
    PageStore,
    ProfileReportStore,
    SettingsStore,
    WeeklyReportStore,
    compute_page_fingerprint,
    compute_week_fingerprint,
    week_bounds,
)


class _FakeFuture:
    def done(self) -> bool:
        return True

    def cancel(self) -> bool:
        return False


class _FakePage:
    def __init__(self) -> None:
        self.title = ""
        self.bgcolor = None
        self.theme_mode = None
        self.padding = None
        self.spacing = None
        self.controls: list[object] = []
        self.dialogs: list[object] = []
        self.on_app_lifecycle_state_change = None
        self.scheduled_tasks: list[str] = []

    def add(self, *controls: object) -> None:
        self.controls.extend(controls)

    def update(self, *_: object) -> None:
        pass

    def show_dialog(self, dialog: object) -> None:
        self.dialogs.append(dialog)

    def pop_dialog(self) -> object | None:
        return self.dialogs.pop() if self.dialogs else None

    def run_task(self, handler, *args, **kwargs) -> _FakeFuture:
        self.scheduled_tasks.append(getattr(handler, "__name__", str(handler)))
        coro = handler(*args, **kwargs)
        coro.close()
        return _FakeFuture()


def _walk_controls(root: object) -> list[object]:
    visited: set[int] = set()
    found: list[object] = []
    stack = [root]
    while stack:
        node = stack.pop()
        if node is None or id(node) in visited:
            continue
        visited.add(id(node))
        found.append(node)
        content = getattr(node, "content", None)
        if content is not None and not isinstance(content, str):
            stack.append(content)
        title = getattr(node, "title", None)
        if title is not None and not isinstance(title, str):
            stack.append(title)
        controls = getattr(node, "controls", None)
        if isinstance(controls, list):
            stack.extend(controls)
        actions = getattr(node, "actions", None)
        if isinstance(actions, list):
            stack.extend(actions)
    return found


def _find_bar_button(all_controls: list[object], label: str) -> ft.Container:
    for ctrl in all_controls:
        if isinstance(ctrl, ft.Container) and isinstance(ctrl.content, ft.Column) and ctrl.on_click is not None:
            texts = [c for c in ctrl.content.controls if isinstance(c, ft.Text)]
            if texts and texts[0].value == label:
                return ctrl
    raise AssertionError(f"Bottom bar button {label!r} not found")


class UISmokeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_main_builds_ui_and_exercises_dialogs(self) -> None:
        fake_page = _FakePage()
        today_str = datetime.date.today().isoformat()
        expected_label = main._format_date_label(today_str)

        with mock.patch.dict(os.environ, {"FLET_APP_STORAGE_DATA": str(self.data_dir)}):
            main.main(fake_page)

            all_controls: list[object] = []
            for ctrl in fake_page.controls:
                all_controls.extend(_walk_controls(ctrl))

            text_fields = [c for c in all_controls if isinstance(c, ft.TextField)]
            self.assertEqual(len(text_fields), 1)
            notes_field = text_fields[0]
            self.assertTrue(notes_field.multiline)
            self.assertTrue(notes_field.expand)
            self.assertFalse(notes_field.fit_parent_size)
            self.assertEqual(notes_field.min_lines, 12)
            self.assertIsNone(notes_field.max_lines)

            pages_btn = _find_bar_button(all_controls, "Pages")
            photos_btn = _find_bar_button(all_controls, "Photos")
            summary_btn = _find_bar_button(all_controls, "Summary")
            prev_btn = next(
                c for c in all_controls if isinstance(c, ft.IconButton) and c.tooltip == "Previous day"
            )
            next_btn = next(
                c for c in all_controls if isinstance(c, ft.IconButton) and c.tooltip == "Next day"
            )
            settings_btn = next(
                c for c in all_controls if isinstance(c, ft.IconButton) and c.tooltip == "Settings"
            )
            date_pill = next(
                c
                for c in all_controls
                if isinstance(c, ft.Container)
                and isinstance(c.content, ft.Text)
                and c.content.value == expected_label
            )

            # Empty summary triggers calm SnackBar
            summary_btn.on_click(None)
            self.assertIsInstance(fake_page.dialogs[-1], ft.SnackBar)
            fake_page.pop_dialog()

            # Empty pages dialog opens and closes cleanly
            pages_btn.on_click(None)
            self.assertIsInstance(fake_page.dialogs[-1], ft.AlertDialog)
            self.assertEqual(fake_page.dialogs[-1].actions[0].content, "Weekly Report")
            fake_page.dialogs[-1].actions[1].on_click(None)  # Close

            # Settings dialog opens and persists values
            settings_btn.on_click(None)
            settings_dlg = fake_page.dialogs[-1]
            self.assertIsInstance(settings_dlg, ft.AlertDialog)
            dlg_controls = _walk_controls(settings_dlg)
            self.assertTrue(
                any(isinstance(c, ft.TextButton) and c.content == "Add Files" for c in dlg_controls)
            )
            api_field = next(
                c for c in dlg_controls if isinstance(c, ft.TextField) and c.label == "Gemini API Key"
            )
            profile_field = next(
                c
                for c in dlg_controls
                if isinstance(c, ft.TextField) and c.label == "Body Profile & Daily Targets (optional)"
            )
            goal_field = next(
                c
                for c in dlg_controls
                if isinstance(c, ft.TextField) and c.label == "Fitness & Diet Goal (optional)"
            )
            api_field.value = "demo-api-key"
            profile_field.value = "28M, 178cm, 78kg, TDEE ~2500 kcal"
            goal_field.value = "135g protein + 5K training"
            settings_dlg.actions[1].on_click(None)  # Save
            saved_settings = SettingsStore(self.data_dir).load()
            self.assertEqual(saved_settings.gemini_api_key, "demo-api-key")
            self.assertEqual(saved_settings.body_profile, "28M, 178cm, 78kg, TDEE ~2500 kcal")
            self.assertEqual(saved_settings.fitness_goal, "135g protein + 5K training")

            # Typing + switching dates auto-locks today's draft so returning doesn't expose it to backspace
            notes_field.value = "20m jog\nStretch"
            notes_field.on_change(None)
            prev_btn.on_click(None)
            self.assertEqual(notes_field.value, "")
            next_btn.on_click(None)
            self.assertEqual(notes_field.value, "")
            locked_controls: list[object] = []
            for ctrl in fake_page.controls:
                locked_controls.extend(_walk_controls(ctrl))
            detectors = [c for c in locked_controls if isinstance(c, ft.GestureDetector)]
            self.assertEqual(len(detectors), 1)
            self.assertEqual(detectors[0].content.content.value, "20m jog\nStretch")

            # Date picker opens cleanly
            date_pill.on_click(None)
            self.assertIsInstance(fake_page.dialogs[-1], ft.DatePicker)
            fake_page.pop_dialog()

            # Photo thumbnails render and open preview dialog cleanly
            store = PageStore(self.data_dir)
            store.add_photo_bytes(today_str, b"fake-jpeg", ext=".jpg")
            store.save_summary(
                today_str,
                title="Morning Jog",
                markdown=(
                    "# Morning Jog\n\n"
                    "| Exercise | Sets × Reps | Weight / Notes |\n"
                    "| --- | --- | --- |\n"
                    "| Jog | 1 | 20m easy |"
                ),
                html="<html><body><h1>Morning Jog</h1></body></html>",
                model="gemini-3.5-flash-lite",
            )
            prev_btn.on_click(None)
            next_btn.on_click(None)
            photos_text = next(c for c in photos_btn.content.controls if isinstance(c, ft.Text))
            self.assertEqual(photos_text.value, "Photos (1)")

            # Summary dialog renders saved Markdown cleanly
            summary_btn.on_click(None)
            summary_dlg = fake_page.dialogs[-1]
            self.assertIsInstance(summary_dlg, ft.AlertDialog)
            self.assertTrue(any(isinstance(c, ft.Markdown) for c in _walk_controls(summary_dlg)))
            summary_dlg.actions[2].on_click(None)  # Close

            refreshed_controls: list[object] = []
            for ctrl in fake_page.controls:
                refreshed_controls.extend(_walk_controls(ctrl))
            thumb = next(
                c
                for c in refreshed_controls
                if isinstance(c, ft.Container) and c.width == 72 and c.height == 72 and c.on_click is not None
            )
            thumb.on_click(None)
            preview_dlg = fake_page.dialogs[-1]
            self.assertIsInstance(preview_dlg, ft.AlertDialog)
            self.assertTrue(any(isinstance(c, ft.Image) for c in _walk_controls(preview_dlg)))
            preview_dlg.actions[1].on_click(None)

            # Populated pages dialog renders a ListTile with Summary indicator
            pages_btn.on_click(None)
            pages_dlg = fake_page.dialogs[-1]
            self.assertIsInstance(pages_dlg, ft.AlertDialog)
            tiles = [c for c in _walk_controls(pages_dlg) if isinstance(c, ft.ListTile)]
            self.assertEqual(len(tiles), 1)
            self.assertIn("Summary", tiles[0].subtitle.value)
            pages_dlg.actions[1].on_click(None)  # Close

            # Weekly report opens from Summary and renders cached Mon -> Today report with Copy & Email
            today_d = datetime.date.today()
            w_start, w_end, _ = week_bounds(today_d, today=today_d)
            day_entries: list[tuple[str, str, list[str]]] = []
            cursor = datetime.date.fromisoformat(w_start)
            end_d = datetime.date.fromisoformat(w_end)
            while cursor <= end_d:
                p = store.load_page(cursor.isoformat())
                day_entries.append((cursor.isoformat(), p.text, list(p.photos)))
                cursor += datetime.timedelta(days=1)
            w_fp = compute_week_fingerprint(
                w_start,
                w_end,
                day_entries,
                fitness_goal="135g protein + 5K training",
                body_profile="28M, 178cm, 78kg, TDEE ~2500 kcal",
            )
            WeeklyReportStore(self.data_dir).save_weekly(
                w_start,
                w_end,
                "Weekly Recomp & Training",
                "# Weekly Recomp & Training\n\n- 1 logged day",
                "<html><body>Weekly</body></html>",
                "gemini-3.8-flash",
                source_hash=w_fp,
                days_logged=1,
            )
            summary_btn.on_click(None)
            summary_dlg = fake_page.dialogs[-1]
            weekly_shortcut = next(
                c
                for c in _walk_controls(summary_dlg)
                if isinstance(c, ft.TextButton) and c.content == "Weekly"
            )
            weekly_shortcut.on_click(None)
            weekly_dlg = fake_page.dialogs[-1]
            self.assertIsInstance(weekly_dlg, ft.AlertDialog)
            weekly_controls = _walk_controls(weekly_dlg)
            self.assertTrue(any(isinstance(c, ft.Markdown) for c in weekly_controls))
            copy_btn = next(
                c for c in weekly_controls if isinstance(c, ft.TextButton) and c.content == "Copy"
            )
            self.assertFalse(copy_btn.disabled)
            weekly_dlg.actions[3].on_click(None)  # Close

            # Navigating via Pages -> Weekly Report into an empty previous week renders calm empty state
            pages_btn.on_click(None)
            pages_dlg2 = fake_page.dialogs[-1]
            pages_dlg2.actions[0].on_click(None)  # Weekly Report
            weekly_dlg2 = fake_page.dialogs[-1]
            prev_week_btn = next(
                c
                for c in _walk_controls(weekly_dlg2)
                if isinstance(c, ft.IconButton) and c.tooltip == "Previous week"
            )
            prev_week_btn.on_click(None)
            self.assertTrue(
                any(
                    isinstance(c, ft.Text) and "No logs recorded" in (c.value or "")
                    for c in _walk_controls(weekly_dlg2)
                )
            )
            weekly_dlg2.actions[3].on_click(None)  # Close

    def test_auto_lock_double_tap_unlock_and_draft_undo(self) -> None:
        fake_page = _FakePage()
        today_str = datetime.date.today().isoformat()

        def walk_all(page_obj: _FakePage) -> list[object]:
            items: list[object] = []
            for ctrl in page_obj.controls:
                items.extend(_walk_controls(ctrl))
            return items

        with mock.patch.dict(os.environ, {"FLET_APP_STORAGE_DATA": str(self.data_dir)}):
            main.main(fake_page)
            controls = walk_all(fake_page)
            draft_field = next(c for c in controls if isinstance(c, ft.TextField))
            undo_btn = next(c for c in controls if isinstance(c, ft.IconButton) and c.tooltip == "Undo")
            lock_btn = next(c for c in controls if isinstance(c, ft.IconButton) and c.tooltip == "Lock entry")

            self.assertFalse(undo_btn.visible)
            self.assertFalse(lock_btn.visible)

            # Type, edit, accidentally clear, then undo back cleanly
            draft_field.value = "10:00 Oats"
            draft_field.on_change(None)
            self.assertTrue(undo_btn.visible)
            self.assertTrue(lock_btn.visible)

            draft_field.value = "10:00 Oats + typo"
            draft_field.on_change(None)
            draft_field.value = ""
            draft_field.on_change(None)
            self.assertTrue(undo_btn.visible)
            self.assertFalse(lock_btn.visible)

            undo_btn.on_click(None)
            self.assertEqual(draft_field.value, "10:00 Oats + typo")
            undo_btn.on_click(None)
            self.assertEqual(draft_field.value, "10:00 Oats")

            # Manual lock button moves active draft into a locked block
            lock_btn.on_click(None)
            self.assertEqual(draft_field.value, "")
            self.assertFalse(undo_btn.visible)
            self.assertFalse(lock_btn.visible)

            # App lifecycle background pause auto-locks the next draft
            draft_field.value = "13:00 Lunch"
            draft_field.on_change(None)
            self.assertIsNotNone(fake_page.on_app_lifecycle_state_change)
            fake_page.on_app_lifecycle_state_change(
                ft.AppLifecycleStateChangeEvent(
                    name="change",
                    control=fake_page,
                    state=ft.AppLifecycleState.PAUSE,
                )
            )
            self.assertEqual(draft_field.value, "")
            controls = walk_all(fake_page)
            scroll_col = next(
                c
                for c in controls
                if isinstance(c, ft.Column) and c.expand and c.scroll == ft.ScrollMode.AUTO
            )
            self.assertIsNotNone(scroll_col)
            locked_col = next(c for c in controls if isinstance(c, ft.Column) and c.tight and c.scroll is None)
            detectors = list(locked_col.controls)
            self.assertEqual([d.content.content.value for d in detectors], ["10:00 Oats", "13:00 Lunch"])

            # Double-tap first block to unlock inline, edit, and lock back via Check button
            detectors[0].on_double_tap(None)
            controls = walk_all(fake_page)
            inline_field = next(c for c in controls if isinstance(c, ft.TextField) and c is not draft_field)
            self.assertEqual(inline_field.value, "10:00 Oats")
            done_btn = next(
                c for c in controls if isinstance(c, ft.IconButton) and c.tooltip == "Lock edited block"
            )
            inline_field.value = "10:00 Oats + berries"
            done_btn.on_click(None)

            detectors = list(locked_col.controls)
            self.assertEqual(
                [d.content.content.value for d in detectors],
                ["10:00 Oats + berries", "13:00 Lunch"],
            )

            # Double-tap second block, clear it, and focus draft_field to delete that block cleanly
            detectors[1].on_double_tap(None)
            controls = walk_all(fake_page)
            inline_field = next(c for c in controls if isinstance(c, ft.TextField) and c is not draft_field)
            inline_field.value = "   "
            draft_field.on_focus(None)

            store = PageStore(self.data_dir)
            saved = store.load_page(today_str)
            self.assertEqual([e.text for e in saved.locked_entries], ["10:00 Oats + berries"])
            self.assertEqual(saved.draft_text, "")

            # Leftover draft on disk is auto-locked on app startup
            store.save_draft(today_str, "19:30 Evening walk")
            restarted_page = _FakePage()
            main.main(restarted_page)
            restarted_controls = walk_all(restarted_page)
            restarted_draft = next(c for c in restarted_controls if isinstance(c, ft.TextField))
            self.assertEqual(restarted_draft.value, "")
            restarted_col = next(
                c for c in restarted_controls if isinstance(c, ft.Column) and c.tight and c.scroll is None
            )
            self.assertEqual(
                [d.content.content.value for d in restarted_col.controls],
                ["10:00 Oats + berries", "19:30 Evening walk"],
            )

    def test_previous_day_auto_email_and_stale_summary_guard(self) -> None:
        store = PageStore(self.data_dir)
        today_date = datetime.date(2026, 11, 21)
        yesterday_str = "2026-11-20"
        today_str = datetime.date.today().isoformat()

        # Missing credentials or empty yesterday -> no calls
        summarize_calls: list[dict] = []
        send_calls: list[dict] = []

        async def fake_summarize(
            api_key, model, page, photos, fitness_goal="", body_profile="", reports_context="", mode=None
        ):
            summarize_calls.append(
                {"date": page.date, "mode": mode, "text": page.text, "reports_context": reports_context}
            )
            return SummaryResult(
                title="Evening Wrap",
                markdown=f"# Evening Wrap\n\n{page.text}",
                html=f"<h1>Evening Wrap</h1><p>{page.text}</p>",
                model=model,
                mode=mode or "wrapup",
            )

        async def fake_send(settings, summary, photo_paths=None):
            send_calls.append({"date": summary.date, "mode": summary.mode, "title": summary.title})

        incomplete_settings = AppSettings(gemini_api_key="k", smtp_username="", smtp_password="")
        self.assertIsNone(
            asyncio.run(
                main.auto_email_previous_day(
                    store,
                    incomplete_settings,
                    today=today_date,
                    summarize_fn=fake_summarize,
                    send_fn=fake_send,
                )
            )
        )

        full_settings = AppSettings(
            gemini_api_key="demo-key",
            gemini_model="gemini-3.5-flash-lite",
            fitness_goal="130g protein",
            smtp_username="me@gmail.com",
            smtp_password="app-password",
        )
        # Empty yesterday -> returns None
        self.assertIsNone(
            asyncio.run(
                main.auto_email_previous_day(
                    store,
                    full_settings,
                    today=today_date,
                    summarize_fn=fake_summarize,
                    send_fn=fake_send,
                )
            )
        )
        self.assertEqual(summarize_calls, [])
        self.assertEqual(send_calls, [])

        # Populated yesterday with afternoon checkin already saved -> upgrades to wrapup and emails
        y_page = store.commit_draft(yesterday_str, "Breakfast: eggs\nDinner: paneer")
        y_fp = compute_page_fingerprint(y_page, full_settings.fitness_goal)
        store.save_summary(
            yesterday_str,
            title="Mid-Day Check-in",
            markdown="# Check-in",
            html="<h1>Check-in</h1>",
            model="gemini-3.5-flash-lite",
            mode="checkin",
            source_hash=y_fp,
            emailed_at="2026-11-20T14:00:00+05:30",
        )

        sent = asyncio.run(
            main.auto_email_previous_day(
                store,
                full_settings,
                today=today_date,
                summarize_fn=fake_summarize,
                send_fn=fake_send,
            )
        )
        self.assertEqual(sent, yesterday_str)
        self.assertEqual(len(summarize_calls), 1)
        self.assertEqual(summarize_calls[0]["mode"], "wrapup")
        self.assertEqual(len(send_calls), 1)
        self.assertEqual(send_calls[0]["mode"], "wrapup")
        saved_summary = store.load_summary(yesterday_str)
        self.assertIsNotNone(saved_summary)
        assert saved_summary is not None
        self.assertEqual(saved_summary.mode, "wrapup")
        self.assertIsNotNone(saved_summary.emailed_at)

        # Second call skips duplicate email
        second = asyncio.run(
            main.auto_email_previous_day(
                store,
                full_settings,
                today=today_date,
                summarize_fn=fake_summarize,
                send_fn=fake_send,
            )
        )
        self.assertIsNone(second)
        self.assertEqual(len(summarize_calls), 1)
        self.assertEqual(len(send_calls), 1)

        # Adding late entry to yesterday triggers fresh wrap-up + email on next open (and includes report context)
        reports = ProfileReportStore(self.data_dir)
        rep, _ = reports.add_report_bytes("cult.pdf", b"%PDF-1.4\nbca")
        reports.save_extraction(rep.id, "BF 22% · BMR 1700", "gemini-3.8-flash", report_date="2026-11-15")
        store.commit_draft(yesterday_str, "Late walk 20m")
        third = asyncio.run(
            main.auto_email_previous_day(
                store,
                full_settings,
                today=today_date,
                summarize_fn=fake_summarize,
                send_fn=fake_send,
                report_store=reports,
            )
        )
        self.assertEqual(third, yesterday_str)
        self.assertEqual(len(summarize_calls), 2)
        self.assertIn("BF 22% · BMR 1700", summarize_calls[1]["reports_context"])
        self.assertEqual(len(send_calls), 2)

        # UI stale-summary guard triggers regeneration when notes changed after prior summary
        SettingsStore(self.data_dir).save(full_settings)
        today_page = store.commit_draft(today_str, "Morning oats")
        store.save_summary(
            today_str,
            title="Oats",
            markdown="# Oats",
            html="<h1>Oats</h1>",
            model="gemini-3.5-flash-lite",
            mode="wrapup",
            source_hash=compute_page_fingerprint(
                today_page,
                full_settings.fitness_goal,
                full_settings.body_profile,
                reports.build_reports_context(),
            ),
        )
        fake_page = _FakePage()
        with mock.patch.dict(os.environ, {"FLET_APP_STORAGE_DATA": str(self.data_dir)}):
            main.main(fake_page)
            self.assertIn("run_previous_day_auto_email", fake_page.scheduled_tasks)
            all_controls: list[object] = []
            for ctrl in fake_page.controls:
                all_controls.extend(_walk_controls(ctrl))
            summary_btn = _find_bar_button(all_controls, "Summary")
            draft_field = next(c for c in all_controls if isinstance(c, ft.TextField))

            # Unchanged -> renders saved summary immediately without calling Gemini
            fake_page.scheduled_tasks.clear()
            summary_btn.on_click(None)
            self.assertEqual(fake_page.scheduled_tasks, [])
            summary_dlg = fake_page.dialogs[-1]
            self.assertTrue(any(isinstance(c, ft.Markdown) for c in _walk_controls(summary_dlg)))
            summary_dlg.actions[2].on_click(None)

            # Edit notes after summary -> opening Summary detects stale fingerprint and regenerates
            draft_field.value = "Evening whey + walk"
            draft_field.on_change(None)
            fake_page.scheduled_tasks.clear()
            summary_btn.on_click(None)
            self.assertIn("run_generation", fake_page.scheduled_tasks)
            stale_dlg = fake_page.dialogs[-1]
            self.assertTrue(any(isinstance(c, ft.ProgressRing) for c in _walk_controls(stale_dlg)))
            stale_dlg.actions[2].on_click(None)

    def test_camera_dialog_constructs_and_handles_missing_camera(self) -> None:
        fake_page = _FakePage()
        unavailable_messages: list[str] = []

        asyncio.run(
            camera.open_camera_dialog(
                fake_page,
                on_photo_captured=lambda _: None,
                on_unavailable=unavailable_messages.append,
            )
        )

        self.assertEqual(len(unavailable_messages), 1)
        self.assertEqual(fake_page.dialogs, [])

    def test_export_dialog_custom_window_toggles_and_pdf_zip_download_share(self) -> None:
        store = PageStore(self.data_dir)
        today_d = datetime.date.today()
        old_d = (today_d - datetime.timedelta(days=12)).isoformat()
        recent_d = (today_d - datetime.timedelta(days=1)).isoformat()
        today_str = today_d.isoformat()

        store.commit_draft(old_d, "Older oats + pushups")
        store.commit_draft(recent_d, "3 boiled eggs\nSquats 3x10 40kg")
        store.save_summary(
            recent_d,
            title="Legs & Eggs",
            markdown=(
                "# Legs & Eggs\n\n"
                "## Quick Snapshot\n"
                "- **Training:** Squats 3x10 @ 40 kg\n"
                "- **Est. Nutrition:** ~450 kcal · ~25g protein\n\n"
                "## Workout Breakdown\n"
                "| Exercise | Sets × Reps | Weight / Notes |\n"
                "| --- | --- | --- |\n"
                "| Squats | 3 × 10 | 40 kg |\n\n"
                "## Diet & Meals\n"
                "| Meal / Time | Food & Portion | Est. Calories & Protein |\n"
                "| --- | --- | --- |\n"
                "| Breakfast | 3 boiled eggs | ~210 kcal · ~18g P |\n"
            ),
            html="<h1>Legs</h1>",
            model="gemini-3.8-flash",
        )
        store.commit_draft(today_str, "Chicken rice")
        store.add_photo_bytes(today_str, b"fake-jpeg-not-fatal", ext=".webp")

        saved_calls: list[dict] = []
        shared_calls: list[dict] = []

        async def fake_save_file(self_picker, **kwargs):
            saved_calls.append(kwargs)
            return f"/downloads/{kwargs['file_name']}"

        async def fake_share_files(self_share, files, **kwargs):
            shared_calls.append({"files": files, "kwargs": kwargs})
            return None

        fake_page = _FakePage()
        with (
            mock.patch.dict(os.environ, {"FLET_APP_STORAGE_DATA": str(self.data_dir)}),
            mock.patch.object(ft.FilePicker, "save_file", fake_save_file),
            mock.patch.object(ft.Share, "share_files", fake_share_files),
        ):
            main.main(fake_page)
            all_controls: list[object] = []
            for ctrl in fake_page.controls:
                all_controls.extend(_walk_controls(ctrl))

            # Open Export from Saved Pages header button
            pages_btn = _find_bar_button(all_controls, "Pages")
            pages_btn.on_click(None)
            pages_dlg = fake_page.dialogs[-1]
            export_from_pages = next(
                c
                for c in _walk_controls(pages_dlg)
                if isinstance(c, ft.TextButton) and c.content == "Export"
            )
            export_from_pages.on_click(None)
            export_dlg = fake_page.dialogs[-1]
            self.assertIsInstance(export_dlg, ft.AlertDialog)
            self.assertEqual(export_dlg.title.value, "Export Data")

            # Close and also verify Settings -> Export PDF / ZIP opens the same dialog
            export_dlg.actions[2].on_click(None)  # Close
            settings_btn = next(
                c for c in all_controls if isinstance(c, ft.IconButton) and c.tooltip == "Settings"
            )
            settings_btn.on_click(None)
            settings_dlg = fake_page.dialogs[-1]
            export_from_settings = next(
                c
                for c in _walk_controls(settings_dlg)
                if isinstance(c, ft.TextButton) and c.content == "Export PDF / ZIP"
            )
            export_from_settings.on_click(None)
            export_dlg = fake_page.dialogs[-1]
            dlg_controls = _walk_controls(export_dlg)

            # Tap "All" preset chip and verify range expands to old_d..today_str
            all_chip = next(
                c
                for c in dlg_controls
                if isinstance(c, ft.Container)
                and isinstance(c.content, ft.Text)
                and c.content.value == "All"
            )
            all_chip.on_click(None)
            self.assertTrue(
                any(
                    isinstance(c, ft.Text) and c.value == main._format_date_label(old_d)
                    for c in dlg_controls
                )
            )
            self.assertTrue(
                any(
                    isinstance(c, ft.Text) and "3 days" in (c.value or "")
                    for c in dlg_controls
                )
            )

            # Custom "From" DatePicker narrows window to recent_d..today_str
            from_pill = next(
                c for c in dlg_controls if isinstance(c, ft.Container) and c.tooltip == "Start date"
            )
            from_pill.on_click(None)
            picker = fake_page.dialogs[-1]
            self.assertIsInstance(picker, ft.DatePicker)
            picker.value = datetime.date.fromisoformat(recent_d)
            picker.on_change(ft.ControlEvent(name="change", control=picker))
            fake_page.pop_dialog()
            self.assertTrue(
                any(
                    isinstance(c, ft.Text) and "2 days" in (c.value or "")
                    for c in dlg_controls
                )
            )

            # Toggle switches: turning all 3 off disables Download & Share
            diet_sw = next(
                c for c in dlg_controls if isinstance(c, ft.Switch) and c.tooltip == "Include Diet & Meals"
            )
            wo_sw = next(
                c
                for c in dlg_controls
                if isinstance(c, ft.Switch) and c.tooltip == "Include Workouts & Activity"
            )
            img_sw = next(
                c for c in dlg_controls if isinstance(c, ft.Switch) and c.tooltip == "Include Images / Photos"
            )
            share_btn = export_dlg.actions[0]
            download_btn = export_dlg.actions[1]

            diet_sw.value = False
            diet_sw.on_change(None)
            wo_sw.value = False
            wo_sw.on_change(None)
            img_sw.value = False
            img_sw.on_change(None)
            self.assertTrue(download_btn.disabled)
            self.assertTrue(share_btn.disabled)

            # Turn Workouts back on (Diet=No, Workouts=Yes, Images=Yes) and Download PDF
            wo_sw.value = True
            wo_sw.on_change(None)
            img_sw.value = True
            img_sw.on_change(None)
            self.assertFalse(download_btn.disabled)
            asyncio.run(download_btn.on_click(None))
            self.assertEqual(len(saved_calls), 1)
            self.assertTrue(saved_calls[0]["file_name"].endswith("_workouts.pdf"))
            self.assertTrue(saved_calls[0]["src_bytes"].startswith(b"%PDF-1.4\n"))

            # Switch format to ZIP, enable Diet, disable Images, and Share ZIP
            zip_card = next(
                c
                for c in dlg_controls
                if isinstance(c, ft.Container)
                and isinstance(c.content, ft.Column)
                and any(isinstance(t, ft.Text) and t.value == "ZIP" for t in c.content.controls)
            )
            zip_card.on_click(None)
            diet_sw.value = True
            diet_sw.on_change(None)
            img_sw.value = False
            img_sw.on_change(None)
            asyncio.run(share_btn.on_click(None))
            self.assertEqual(len(shared_calls), 1)
            shared_file = shared_calls[0]["files"][0]
            self.assertTrue(shared_file.name.endswith(".zip"))
            self.assertEqual(shared_file.mime_type, "application/zip")
            self.assertTrue(shared_file.data.startswith(b"PK"))

            export_dlg.actions[2].on_click(None)  # Close


if __name__ == "__main__":
    unittest.main()
