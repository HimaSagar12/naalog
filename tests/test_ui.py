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
from storage import PageStore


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

            all_controls = []
            for ctrl in fake_page.controls:
                all_controls.extend(_walk_controls(ctrl))

            text_fields = [c for c in all_controls if isinstance(c, ft.TextField)]
            self.assertEqual(len(text_fields), 1)
            notes_field = text_fields[0]
            self.assertTrue(notes_field.multiline)
            self.assertTrue(notes_field.expand)
            self.assertTrue(notes_field.fit_parent_size)

            buttons = [c for c in all_controls if isinstance(c, ft.FilledTonalButton)]
            pages_btn = next(b for b in buttons if b.content == "Pages")
            photos_btn = next(b for b in buttons if b.content == "Photos")
            prev_btn = next(
                c for c in all_controls if isinstance(c, ft.IconButton) and c.tooltip == "Previous day"
            )
            next_btn = next(
                c for c in all_controls if isinstance(c, ft.IconButton) and c.tooltip == "Next day"
            )
            date_pill = next(
                c
                for c in all_controls
                if isinstance(c, ft.Container)
                and isinstance(c.content, ft.Text)
                and c.content.value == expected_label
            )

            # Empty pages dialog opens and closes cleanly
            pages_btn.on_click(None)
            self.assertIsInstance(fake_page.dialogs[-1], ft.AlertDialog)
            fake_page.dialogs[-1].actions[0].on_click(None)

            # Typing + switching dates flushes pending text and reloads it
            notes_field.value = "20m jog\nStretch"
            notes_field.on_change(None)
            prev_btn.on_click(None)
            self.assertEqual(notes_field.value, "")
            next_btn.on_click(None)
            self.assertEqual(notes_field.value, "20m jog\nStretch")

            # Date picker opens cleanly
            date_pill.on_click(None)
            self.assertIsInstance(fake_page.dialogs[-1], ft.DatePicker)
            fake_page.pop_dialog()

            # Photo thumbnails render and open preview dialog cleanly
            store = PageStore(self.data_dir)
            store.add_photo_bytes(today_str, b"fake-jpeg", ext=".jpg")
            prev_btn.on_click(None)
            next_btn.on_click(None)
            self.assertEqual(photos_btn.content, "Photos (1)")

            refreshed_controls = []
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

            # Populated pages dialog renders a ListTile
            pages_btn.on_click(None)
            pages_dlg = fake_page.dialogs[-1]
            self.assertIsInstance(pages_dlg, ft.AlertDialog)
            self.assertTrue(any(isinstance(c, ft.ListTile) for c in _walk_controls(pages_dlg)))
            pages_dlg.actions[0].on_click(None)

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
