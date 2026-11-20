from __future__ import annotations

import asyncio
import datetime
import sys
from pathlib import Path

import flet as ft

_SRC_DIR = str(Path(__file__).resolve().parent)
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from camera import open_camera_dialog  # noqa: E402
from storage import DayPage, PageStore  # noqa: E402

BG_COLOR = "#15171C"
SURFACE_COLOR = "#1C2028"
BORDER_COLOR = "#2A303B"
ACCENT_COLOR = "#7FA99B"
TEXT_COLOR = "#E6EAEF"
MUTED_COLOR = "#8E97A4"
DANGER_COLOR = "#D97777"


def _format_date_label(date_str: str) -> str:
    parsed = datetime.date.fromisoformat(date_str)
    return parsed.strftime("%a, %b %-d, %Y") if sys.platform != "win32" else parsed.strftime("%a, %b %d, %Y")


def main(page: ft.Page) -> None:
    store = PageStore()
    current_date = datetime.date.today().isoformat()
    current_page_data = DayPage(date=current_date)
    save_task: asyncio.Task[None] | None = None
    dirty = False

    page.title = "Daily Log"
    page.bgcolor = BG_COLOR
    page.theme_mode = ft.ThemeMode.DARK
    page.padding = 0
    page.spacing = 0

    file_picker = ft.FilePicker()

    date_text = ft.Text(
        _format_date_label(current_date),
        size=15,
        weight=ft.FontWeight.W_500,
        color=TEXT_COLOR,
    )
    status_text = ft.Text("Saved", size=12, color=MUTED_COLOR)

    def show_message(message: str) -> None:
        try:
            page.show_dialog(
                ft.SnackBar(
                    content=ft.Text(message, color=TEXT_COLOR),
                    bgcolor=SURFACE_COLOR,
                    behavior=ft.SnackBarBehavior.FLOATING,
                    duration=2500,
                )
            )
            page.update()
        except Exception:
            pass

    def update_today_chip() -> None:
        is_today = current_date == datetime.date.today().isoformat()
        today_chip.visible = not is_today

    def flush_pending_save() -> None:
        nonlocal save_task, dirty
        if save_task is not None and not save_task.done():
            save_task.cancel()
        save_task = None
        if dirty:
            store.save_text(current_date, notes_field.value or "")
            dirty = False
            status_text.value = "Saved"

    async def debounced_save(target_date: str, text_snapshot: str) -> None:
        nonlocal dirty
        try:
            await asyncio.sleep(0.35)
            store.save_text(target_date, text_snapshot)
            if target_date == current_date:
                dirty = False
                status_text.value = "Saved"
                page.update()
        except asyncio.CancelledError:
            return

    def on_notes_change(_: object) -> None:
        nonlocal save_task, dirty
        dirty = True
        status_text.value = "Saving..."
        page.update()
        if save_task is not None and not save_task.done():
            save_task.cancel()
        save_task = page.run_task(debounced_save, current_date, notes_field.value or "")

    def open_photo_preview(filename: str) -> None:
        photo_file = store.photo_path(current_date, filename)
        if not photo_file.is_file():
            refresh_photos()
            return

        def close_preview(_: object = None) -> None:
            try:
                page.pop_dialog()
            except Exception:
                pass
            page.update()

        def handle_remove(_: object) -> None:
            flush_pending_save()
            store.remove_photo(current_date, filename)
            close_preview()
            refresh_photos()
            show_message("Photo removed")

        dialog = ft.AlertDialog(
            modal=False,
            bgcolor=SURFACE_COLOR,
            content=ft.Container(
                width=320,
                height=380,
                bgcolor="#111318",
                border_radius=12,
                clip_behavior=ft.ClipBehavior.HARD_EDGE,
                content=ft.Image(
                    src=str(photo_file),
                    fit=ft.BoxFit.CONTAIN,
                    width=320,
                    height=380,
                ),
            ),
            actions=[
                ft.TextButton(
                    content="Remove",
                    icon=ft.Icons.DELETE_OUTLINE,
                    style=ft.ButtonStyle(color=DANGER_COLOR),
                    on_click=handle_remove,
                ),
                ft.TextButton(
                    content="Close",
                    style=ft.ButtonStyle(color=TEXT_COLOR),
                    on_click=close_preview,
                ),
            ],
            actions_alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
        )
        page.show_dialog(dialog)
        page.update()

    def refresh_photos() -> None:
        nonlocal current_page_data
        current_page_data = store.load_page(current_date)
        photos = current_page_data.photos
        photo_row.controls = [
            ft.Container(
                width=72,
                height=72,
                border_radius=10,
                border=ft.Border.all(1, BORDER_COLOR),
                clip_behavior=ft.ClipBehavior.HARD_EDGE,
                ink=True,
                on_click=lambda _, fn=fname: open_photo_preview(fn),
                content=ft.Image(
                    src=str(store.photo_path(current_date, fname)),
                    width=72,
                    height=72,
                    fit=ft.BoxFit.COVER,
                ),
            )
            for fname in photos
        ]
        photo_strip.visible = len(photos) > 0
        photos_btn.content = f"Photos ({len(photos)})" if photos else "Photos"
        page.update()

    def load_date(date_str: str) -> None:
        nonlocal current_date, current_page_data, dirty
        if date_str != current_date:
            flush_pending_save()
        current_date = store.validate_date(date_str)
        current_page_data = store.load_page(current_date)
        dirty = False
        date_text.value = _format_date_label(current_date)
        notes_field.value = current_page_data.text
        status_text.value = "Saved"
        update_today_chip()
        refresh_photos()

    def step_day(delta_days: int) -> None:
        target = datetime.date.fromisoformat(current_date) + datetime.timedelta(days=delta_days)
        load_date(target.isoformat())

    def open_date_picker(_: object) -> None:
        flush_pending_save()

        def handle_date_change(e: ft.ControlEvent) -> None:
            picked = e.control.value
            if isinstance(picked, datetime.datetime):
                picked = picked.date()
            if isinstance(picked, datetime.date):
                load_date(picked.isoformat())

        picker = ft.DatePicker(
            value=datetime.date.fromisoformat(current_date),
            first_date=datetime.date(2020, 1, 1),
            last_date=datetime.date(2035, 12, 31),
            on_change=handle_date_change,
        )
        page.show_dialog(picker)
        page.update()

    async def handle_camera_click(_: object) -> None:
        flush_pending_save()

        def save_captured_photo(photo_bytes: bytes) -> None:
            store.add_photo_bytes(current_date, photo_bytes, ext=".jpg")
            refresh_photos()
            show_message("Photo saved")

        await open_camera_dialog(
            page,
            on_photo_captured=save_captured_photo,
            on_unavailable=show_message,
        )

    async def handle_pick_photos(_: object) -> None:
        flush_pending_save()
        try:
            picked_files = await file_picker.pick_files(
                dialog_title="Add photos",
                file_type=ft.FilePickerFileType.IMAGE,
                allow_multiple=True,
            )
        except Exception:
            show_message("Could not open photo picker")
            return

        if not picked_files:
            return

        added = 0
        for picked in picked_files:
            if picked.path:
                store.add_photo_file(current_date, picked.path)
                added += 1
            elif picked.bytes:
                ext = Path(picked.name).suffix or ".jpg"
                store.add_photo_bytes(current_date, picked.bytes, ext=ext)
                added += 1

        if added:
            refresh_photos()
            noun = "photo" if added == 1 else "photos"
            show_message(f"Added {added} {noun}")

    def handle_open_pages(_: object) -> None:
        flush_pending_save()
        summaries = store.list_pages()
        today_str = datetime.date.today().isoformat()

        def close_pages(_: object = None) -> None:
            try:
                page.pop_dialog()
            except Exception:
                pass
            page.update()

        def select_page(date_str: str) -> None:
            close_pages()
            load_date(date_str)

        if not summaries:
            body: ft.Control = ft.Container(
                width=320,
                padding=ft.Padding.symmetric(vertical=24, horizontal=8),
                content=ft.Text(
                    "No saved pages yet.\nStart typing or add a photo for any day.",
                    size=14,
                    color=MUTED_COLOR,
                    text_align=ft.TextAlign.CENTER,
                ),
            )
        else:
            tiles: list[ft.Control] = []
            for item in summaries:
                label = _format_date_label(item.date)
                if item.date == today_str:
                    label = f"{label} (Today)"
                parts: list[str] = []
                if item.snippet:
                    parts.append(item.snippet)
                elif item.photo_count:
                    parts.append("Photo only")
                if item.photo_count:
                    noun = "photo" if item.photo_count == 1 else "photos"
                    parts.append(f"{item.photo_count} {noun}")
                subtitle_text = " · ".join(parts)

                tiles.append(
                    ft.Container(
                        bgcolor=BG_COLOR if item.date == current_date else SURFACE_COLOR,
                        border_radius=10,
                        border=ft.Border.all(
                            1,
                            ACCENT_COLOR if item.date == current_date else BORDER_COLOR,
                        ),
                        content=ft.ListTile(
                            dense=True,
                            title=ft.Text(label, size=14, weight=ft.FontWeight.W_500, color=TEXT_COLOR),
                            subtitle=ft.Text(
                                subtitle_text,
                                size=12,
                                color=MUTED_COLOR,
                                max_lines=1,
                                overflow=ft.TextOverflow.ELLIPSIS,
                            ),
                            on_click=lambda _, d=item.date: select_page(d),
                        ),
                    )
                )

            body = ft.Container(
                width=340,
                height=360,
                content=ft.Column(
                    spacing=8,
                    scroll=ft.ScrollMode.AUTO,
                    controls=tiles,
                ),
            )

        dialog = ft.AlertDialog(
            modal=False,
            bgcolor=SURFACE_COLOR,
            title=ft.Text("Saved Pages", size=17, color=TEXT_COLOR),
            content=body,
            actions=[
                ft.TextButton(
                    content="Close",
                    style=ft.ButtonStyle(color=TEXT_COLOR),
                    on_click=close_pages,
                )
            ],
            actions_alignment=ft.MainAxisAlignment.END,
        )
        page.show_dialog(dialog)
        page.update()

    today_chip = ft.Container(
        visible=False,
        bgcolor=SURFACE_COLOR,
        border_radius=14,
        border=ft.Border.all(1, ACCENT_COLOR),
        padding=ft.Padding.symmetric(horizontal=10, vertical=4),
        ink=True,
        on_click=lambda _: load_date(datetime.date.today().isoformat()),
        content=ft.Text("Today", size=12, color=ACCENT_COLOR, weight=ft.FontWeight.W_500),
    )

    top_bar = ft.Container(
        height=44,
        content=ft.Row(
            alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
            controls=[
                ft.Row(
                    spacing=2,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    controls=[
                        ft.IconButton(
                            icon=ft.Icons.CHEVRON_LEFT,
                            icon_color=TEXT_COLOR,
                            icon_size=22,
                            width=34,
                            height=34,
                            padding=ft.Padding.all(2),
                            tooltip="Previous day",
                            on_click=lambda _: step_day(-1),
                        ),
                        ft.Container(
                            bgcolor=SURFACE_COLOR,
                            border_radius=18,
                            border=ft.Border.all(1, BORDER_COLOR),
                            padding=ft.Padding.symmetric(horizontal=12, vertical=6),
                            ink=True,
                            on_click=open_date_picker,
                            content=date_text,
                        ),
                        ft.IconButton(
                            icon=ft.Icons.CHEVRON_RIGHT,
                            icon_color=TEXT_COLOR,
                            icon_size=22,
                            width=34,
                            height=34,
                            padding=ft.Padding.all(2),
                            tooltip="Next day",
                            on_click=lambda _: step_day(1),
                        ),
                    ],
                ),
                ft.Row(
                    spacing=8,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    controls=[
                        today_chip,
                        status_text,
                    ],
                ),
            ],
        ),
    )

    notes_field = ft.TextField(
        value="",
        multiline=True,
        expands=True,
        border=ft.NoInputBorder(),
        bgcolor=ft.Colors.TRANSPARENT,
        color=TEXT_COLOR,
        cursor_color=ACCENT_COLOR,
        text_size=16,
        text_vertical_align=ft.VerticalAlignment.START,
        hint_text="Write what you did today...",
        on_change=on_notes_change,
    )

    editor_box = ft.Container(
        expand=True,
        bgcolor=SURFACE_COLOR,
        border_radius=14,
        border=ft.Border.all(1, BORDER_COLOR),
        padding=ft.Padding.symmetric(horizontal=14, vertical=10),
        content=notes_field,
    )

    photo_row = ft.Row(
        spacing=8,
        scroll=ft.ScrollMode.AUTO,
        vertical_alignment=ft.CrossAxisAlignment.CENTER,
    )

    photo_strip = ft.Container(
        height=84,
        visible=False,
        padding=ft.Padding.symmetric(vertical=4),
        content=photo_row,
    )

    button_style = ft.ButtonStyle(
        bgcolor=SURFACE_COLOR,
        color=TEXT_COLOR,
        shape=ft.RoundedRectangleBorder(radius=12),
        side=ft.BorderSide(width=1, color=BORDER_COLOR),
    )

    camera_btn = ft.FilledTonalButton(
        content="Camera",
        icon=ft.Icons.CAMERA_ALT,
        expand=True,
        height=48,
        style=button_style,
        on_click=handle_camera_click,
    )
    photos_btn = ft.FilledTonalButton(
        content="Photos",
        icon=ft.Icons.PHOTO_LIBRARY,
        expand=True,
        height=48,
        style=button_style,
        on_click=handle_pick_photos,
    )
    pages_btn = ft.FilledTonalButton(
        content="Pages",
        icon=ft.Icons.LIST_ALT,
        expand=True,
        height=48,
        style=button_style,
        on_click=handle_open_pages,
    )

    bottom_bar = ft.Container(
        height=60,
        padding=ft.Padding.only(top=2, bottom=2),
        content=ft.Row(
            spacing=10,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
            controls=[camera_btn, photos_btn, pages_btn],
        ),
    )

    page.add(
        ft.SafeArea(
            expand=True,
            content=ft.Container(
                expand=True,
                bgcolor=BG_COLOR,
                padding=ft.Padding.symmetric(horizontal=14, vertical=8),
                content=ft.Column(
                    expand=True,
                    spacing=8,
                    controls=[
                        top_bar,
                        editor_box,
                        photo_strip,
                        bottom_bar,
                    ],
                ),
            ),
        )
    )

    load_date(current_date)


if __name__ == "__main__":
    ft.run(main)
