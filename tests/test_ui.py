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
from storage import PageStore, SettingsStore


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

    def add(self, *controls: object) -> None:
        self.controls.extend(controls)

    def update(self, *_: object) -> None:
        pass

    def show_dialog(self, dialog: object) -> None:
        self.dialogs.append(dialog)

    def pop_dialog(self) -> object | None:
        return self.dialogs.pop() if self.dialogs else None

    def run_task(self, handler, *args, **kwargs) -> _FakeFuture:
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
            fake_page.dialogs[-1].actions[0].on_click(None)

            # Settings dialog opens and persists values
            settings_btn.on_click(None)
            settings_dlg = fake_page.dialogs[-1]
            self.assertIsInstance(settings_dlg, ft.AlertDialog)
            dlg_controls = _walk_controls(settings_dlg)
            api_field = next(
                c for c in dlg_controls if isinstance(c, ft.TextField) and c.label == "Gemini API Key"
            )
            goal_field = next(
                c
                for c in dlg_controls
                if isinstance(c, ft.TextField) and c.label == "Fitness & Diet Goal (optional)"
            )
            api_field.value = "demo-api-key"
            goal_field.value = "135g protein + 5K training"
            settings_dlg.actions[1].on_click(None)  # Save
            saved_settings = SettingsStore(self.data_dir).load()
            self.assertEqual(saved_settings.gemini_api_key, "demo-api-key")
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
            pages_dlg.actions[0].on_click(None)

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


if __name__ == "__main__":
    unittest.main()
