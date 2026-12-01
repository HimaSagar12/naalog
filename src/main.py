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
from exporter import (  # noqa: E402
    ExportOptions,
    build_export,
    compute_export_stats,
    get_all_data_bounds,
)
from gemini_service import (  # noqa: E402
    MODEL_OPTIONS,
    GeminiError,
    _entry_time_hint,
    determine_summary_mode,
    extract_profile_report,
    format_weekly_for_whatsapp,
    is_summary_stale,
    is_weekly_stale,
    summarize_day,
    summarize_week,
)
from mailer import MailError, send_summary_email, send_weekly_email  # noqa: E402
from storage import (  # noqa: E402
    DEFAULT_GEMINI_MODEL,
    AppSettings,
    DayPage,
    DaySummary,
    PageStore,
    ProfileReportStore,
    SettingsStore,
    WeeklyReportStore,
    WeeklySummary,
    compute_page_fingerprint,
    compute_week_fingerprint,
    week_bounds,
)

BG_COLOR = "#15171C"
SURFACE_COLOR = "#1C2028"
LOCKED_BG = "#222832"
LOCKED_TEXT = "#CBD3DC"
EDITING_BG = "#191D24"
BORDER_COLOR = "#2A303B"
ACCENT_COLOR = "#7FA99B"
TEXT_COLOR = "#E6EAEF"
MUTED_COLOR = "#8E97A4"
DANGER_COLOR = "#D97777"
MAX_UNDO_STEPS = 25
_LOCK_LIFECYCLE_STATES = {
    ft.AppLifecycleState.PAUSE,
    ft.AppLifecycleState.HIDE,
    ft.AppLifecycleState.DETACH,
}


def _format_date_label(date_str: str) -> str:
    parsed = datetime.date.fromisoformat(date_str)
    return f"{parsed.strftime('%a, %b')} {parsed.day}, {parsed.year}"


def _format_week_range_label(week_start: str, week_end: str) -> str:
    start_d = datetime.date.fromisoformat(week_start)
    end_d = datetime.date.fromisoformat(week_end)
    if start_d.month == end_d.month and start_d.year == end_d.year:
        return f"{start_d.strftime('%b')} {start_d.day}–{end_d.day}"
    return f"{start_d.strftime('%b')} {start_d.day} – {end_d.strftime('%b')} {end_d.day}"


def _format_bytes(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.0f} KB"
    return f"{num_bytes / (1024 * 1024):.1f} MB"


async def auto_email_previous_day(
    store: PageStore,
    settings: AppSettings,
    *,
    today: datetime.date | None = None,
    summarize_fn: object = summarize_day,
    send_fn: object = send_summary_email,
    report_store: ProfileReportStore | None = None,
) -> str | None:
    """Generate (if missing/stale/non-wrapup) and email yesterday's wrap-up once."""
    if (
        not settings.gemini_api_key.strip()
        or not settings.smtp_username.strip()
        or not settings.smtp_password.strip()
    ):
        return None

    target_day = (today or datetime.date.today()) - datetime.timedelta(days=1)
    yesterday_str = target_day.isoformat()
    y_page = store.load_page(yesterday_str)
    photo_paths = [store.photo_path(yesterday_str, fn) for fn in y_page.photos]
    existing_photos = [p for p in photo_paths if p.is_file()]
    if not y_page.text.strip() and not existing_photos:
        return None

    reports_context = report_store.build_reports_context() if report_store is not None else ""
    y_summary = store.load_summary(yesterday_str)
    needs_refresh = is_summary_stale(
        y_page,
        y_summary,
        expected_mode="wrapup",
        fitness_goal=settings.fitness_goal,
        body_profile=settings.body_profile,
        reports_context=reports_context,
    )
    if (
        y_summary is not None
        and y_summary.mode == "wrapup"
        and y_summary.emailed_at
        and not needs_refresh
    ):
        return None

    if needs_refresh:
        result = await summarize_fn(  # type: ignore[operator]
            settings.gemini_api_key,
            settings.gemini_model,
            y_page,
            existing_photos,
            fitness_goal=settings.fitness_goal,
            body_profile=settings.body_profile,
            reports_context=reports_context,
            mode="wrapup",
        )
        y_summary = store.save_summary(
            yesterday_str,
            result.title,
            result.markdown,
            result.html,
            result.model,
            mode=result.mode,
            source_hash=compute_page_fingerprint(
                y_page, settings.fitness_goal, settings.body_profile, reports_context
            ),
        )

    if y_summary is None:
        return None

    await send_fn(settings, y_summary, photo_paths=existing_photos)  # type: ignore[operator]
    store.mark_summary_emailed(yesterday_str)
    return yesterday_str


def main(page: ft.Page) -> None:
    store = PageStore()
    settings_store = SettingsStore()
    report_store = ProfileReportStore()
    weekly_store = WeeklyReportStore()
    current_date = datetime.date.today().isoformat()
    current_page_data = DayPage(date=current_date)
    save_task: object | None = None
    dirty = False
    editing_index: int | None = None
    editing_field: ft.TextField | None = None
    undo_stack: list[str] = []
    last_draft_snapshot = ""
    auto_email_in_flight: set[str] = set()

    page.title = "Daily Log"
    page.bgcolor = BG_COLOR
    page.theme_mode = ft.ThemeMode.DARK
    page.padding = 0
    page.spacing = 0

    file_picker = ft.FilePicker()
    clipboard = ft.Clipboard()
    share_service = ft.Share()

    date_text = ft.Text(
        _format_date_label(current_date),
        size=14,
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
                    duration=2800,
                )
            )
            page.update()
        except Exception:
            pass

    def update_today_chip() -> None:
        is_today = current_date == datetime.date.today().isoformat()
        today_chip.visible = not is_today

    def refresh_summary_badge() -> None:
        has_summary = store.load_summary(current_date) is not None
        summary_btn.border = ft.Border.all(1, ACCENT_COLOR if has_summary else BORDER_COLOR)
        summary_icon.color = ACCENT_COLOR if has_summary else TEXT_COLOR
        summary_label.color = ACCENT_COLOR if has_summary else TEXT_COLOR

    def update_editor_actions() -> None:
        has_draft = bool((draft_field.value or "").strip())
        has_undo = len(undo_stack) > 0
        undo_btn.visible = has_undo
        lock_btn.visible = has_draft
        editor_actions_row.visible = has_undo or has_draft

    def render_locked_entries() -> None:
        nonlocal editing_field
        editing_field = None
        entries = current_page_data.locked_entries
        controls: list[ft.Control] = []
        for idx, entry in enumerate(entries):
            if idx == editing_index:
                inline_field = ft.TextField(
                    value=entry.text,
                    multiline=True,
                    min_lines=1,
                    max_lines=6,
                    autofocus=True,
                    expand=True,
                    dense=True,
                    content_padding=ft.Padding.symmetric(horizontal=0, vertical=2),
                    border=ft.NoInputBorder(),
                    bgcolor=ft.Colors.TRANSPARENT,
                    color=TEXT_COLOR,
                    cursor_color=ACCENT_COLOR,
                    text_size=16,
                )
                editing_field = inline_field
                done_btn = ft.IconButton(
                    icon=ft.Icons.CHECK,
                    icon_color=ACCENT_COLOR,
                    icon_size=18,
                    width=32,
                    height=32,
                    padding=ft.Padding.all(4),
                    tooltip="Lock edited block",
                    on_click=lambda _: finish_editing_locked(),
                )
                controls.append(
                    ft.Container(
                        bgcolor=EDITING_BG,
                        border_radius=10,
                        border=ft.Border.all(1, ACCENT_COLOR),
                        padding=ft.Padding.symmetric(horizontal=10, vertical=6),
                        content=ft.Row(
                            spacing=6,
                            vertical_alignment=ft.CrossAxisAlignment.START,
                            controls=[inline_field, done_btn],
                        ),
                    )
                )
            else:
                controls.append(
                    ft.GestureDetector(
                        on_double_tap=lambda _, i=idx: start_editing_locked(i),
                        content=ft.Container(
                            bgcolor=LOCKED_BG,
                            border_radius=10,
                            padding=ft.Padding.symmetric(horizontal=10, vertical=8),
                            content=ft.Text(
                                entry.text,
                                size=16,
                                color=LOCKED_TEXT,
                                selectable=False,
                            ),
                        ),
                    )
                )
        locked_column.controls = controls
        locked_column.visible = len(controls) > 0

    def flush_pending_save() -> None:
        nonlocal save_task, dirty, current_page_data
        if save_task is not None and not save_task.done():
            save_task.cancel()
        save_task = None
        if dirty:
            current_page_data = store.save_draft(current_date, draft_field.value or "")
            dirty = False
            status_text.value = "Saved"

    def finish_editing_locked(save: bool = True, update_ui: bool = True) -> None:
        nonlocal editing_index, editing_field, current_page_data
        if editing_index is None:
            return
        idx = editing_index
        field = editing_field
        editing_index = None
        editing_field = None
        if save and field is not None:
            current_page_data = store.update_locked_entry(current_date, idx, field.value or "")
            status_text.value = "Saved"
        render_locked_entries()
        if update_ui:
            page.update()

    def start_editing_locked(index: int) -> None:
        nonlocal editing_index
        if editing_index == index:
            return
        if editing_index is not None:
            finish_editing_locked(update_ui=False)
        flush_pending_save()
        if not (0 <= index < len(current_page_data.locked_entries)):
            return
        editing_index = index
        render_locked_entries()
        page.update()

    def lock_current_draft(update_ui: bool = True) -> bool:
        nonlocal current_page_data, save_task, dirty, last_draft_snapshot
        finish_editing_locked(update_ui=False)
        if save_task is not None and not save_task.done():
            save_task.cancel()
        save_task = None
        raw_draft = draft_field.value or ""
        if not raw_draft.strip():
            if dirty:
                current_page_data = store.save_draft(current_date, "")
                dirty = False
            return False
        current_page_data = store.commit_draft(current_date, raw_draft)
        dirty = False
        draft_field.value = ""
        undo_stack.clear()
        last_draft_snapshot = ""
        status_text.value = "Saved"
        if update_ui:
            render_locked_entries()
            update_editor_actions()
            page.update()
        return True

    async def debounced_save(target_date: str, text_snapshot: str) -> None:
        nonlocal dirty, current_page_data
        try:
            await asyncio.sleep(0.35)
            saved = store.save_draft(target_date, text_snapshot)
            if target_date == current_date:
                current_page_data = saved
                dirty = False
                status_text.value = "Saved"
                page.update()
        except asyncio.CancelledError:
            return

    def schedule_draft_save() -> None:
        nonlocal save_task, dirty
        dirty = True
        status_text.value = "Saving..."
        update_editor_actions()
        page.update()
        if save_task is not None and not save_task.done():
            save_task.cancel()
        save_task = page.run_task(debounced_save, current_date, draft_field.value or "")

    def on_notes_change(_: object) -> None:
        nonlocal last_draft_snapshot
        new_val = draft_field.value or ""
        if new_val != last_draft_snapshot:
            undo_stack.append(last_draft_snapshot)
            if len(undo_stack) > MAX_UNDO_STEPS:
                del undo_stack[:-MAX_UNDO_STEPS]
            last_draft_snapshot = new_val
        schedule_draft_save()

    def handle_undo(_: object = None) -> None:
        nonlocal last_draft_snapshot
        if not undo_stack:
            return
        previous = undo_stack.pop()
        last_draft_snapshot = previous
        draft_field.value = previous
        schedule_draft_save()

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
            finish_editing_locked(update_ui=False)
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
        photos_label.value = f"Photos ({len(photos)})" if photos else "Photos"
        page.update()

    def load_date(date_str: str, auto_lock_existing_draft: bool = False) -> None:
        nonlocal current_date, current_page_data, dirty, editing_index, editing_field, last_draft_snapshot
        target_date = store.validate_date(date_str)
        if target_date != current_date:
            if not lock_current_draft(update_ui=False):
                flush_pending_save()
        editing_index = None
        editing_field = None
        current_date = target_date
        current_page_data = store.load_page(current_date)
        if auto_lock_existing_draft and current_page_data.draft_text.strip():
            current_page_data = store.commit_draft(current_date)
        dirty = False
        date_text.value = _format_date_label(current_date)
        draft_field.value = current_page_data.draft_text
        undo_stack.clear()
        last_draft_snapshot = current_page_data.draft_text
        status_text.value = "Saved"
        render_locked_entries()
        update_editor_actions()
        update_today_chip()
        refresh_summary_badge()
        refresh_photos()

    def step_day(delta_days: int) -> None:
        target = datetime.date.fromisoformat(current_date) + datetime.timedelta(days=delta_days)
        load_date(target.isoformat())

    def open_date_picker(_: object) -> None:
        finish_editing_locked()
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

    def open_settings_dialog(_: object = None) -> None:
        finish_editing_locked()
        flush_pending_save()
        current = settings_store.load()
        selected_model = current.gemini_model or DEFAULT_GEMINI_MODEL
        model_choices = list(MODEL_OPTIONS)
        if selected_model not in model_choices:
            model_choices.append(selected_model)

        api_key_field = ft.TextField(
            label="Gemini API Key",
            value=current.gemini_api_key,
            password=True,
            can_reveal_password=True,
            hint_text="Paste key from aistudio.google.com/apikey",
            border=ft.OutlineInputBorder(),
            border_color=BORDER_COLOR,
            focused_border_color=ACCENT_COLOR,
            color=TEXT_COLOR,
            text_size=14,
        )
        model_dropdown = ft.Dropdown(
            label="Gemini Model",
            value=selected_model,
            options=[ft.dropdown.Option(key=m, text=m) for m in model_choices],
            border_color=BORDER_COLOR,
            focused_border_color=ACCENT_COLOR,
            bgcolor=BG_COLOR,
            color=TEXT_COLOR,
            width=320,
        )
        profile_field = ft.TextField(
            label="Body Profile & Daily Targets (optional)",
            value=current.body_profile,
            multiline=True,
            min_lines=1,
            max_lines=3,
            hint_text="e.g. 28M, 178cm, 78kg, TDEE ~2500 kcal, target 1900 kcal / 130g protein",
            border=ft.OutlineInputBorder(),
            border_color=BORDER_COLOR,
            focused_border_color=ACCENT_COLOR,
            color=TEXT_COLOR,
            text_size=14,
        )
        goal_field = ft.TextField(
            label="Fitness & Diet Goal (optional)",
            value=current.fitness_goal,
            hint_text="e.g. Fat loss, 140g protein, 5K + strength",
            border=ft.OutlineInputBorder(),
            border_color=BORDER_COLOR,
            focused_border_color=ACCENT_COLOR,
            color=TEXT_COLOR,
            text_size=14,
        )
        smtp_user_field = ft.TextField(
            label="Sender Email",
            value=current.smtp_username,
            hint_text="you@gmail.com",
            border=ft.OutlineInputBorder(),
            border_color=BORDER_COLOR,
            focused_border_color=ACCENT_COLOR,
            color=TEXT_COLOR,
            text_size=14,
        )
        smtp_pass_field = ft.TextField(
            label="Email App Password",
            value=current.smtp_password,
            password=True,
            can_reveal_password=True,
            hint_text="16-char Google App Password",
            border=ft.OutlineInputBorder(),
            border_color=BORDER_COLOR,
            focused_border_color=ACCENT_COLOR,
            color=TEXT_COLOR,
            text_size=14,
        )
        recipient_field = ft.TextField(
            label="Send To Email (optional)",
            value=current.recipient_email,
            hint_text="Defaults to Sender Email",
            border=ft.OutlineInputBorder(),
            border_color=BORDER_COLOR,
            focused_border_color=ACCENT_COLOR,
            color=TEXT_COLOR,
            text_size=14,
        )
        smtp_host_field = ft.TextField(
            label="SMTP Host",
            value=current.smtp_host,
            expand=True,
            border=ft.OutlineInputBorder(),
            border_color=BORDER_COLOR,
            focused_border_color=ACCENT_COLOR,
            color=TEXT_COLOR,
            text_size=14,
        )
        smtp_port_field = ft.TextField(
            label="Port",
            value=str(current.smtp_port),
            width=92,
            border=ft.OutlineInputBorder(),
            border_color=BORDER_COLOR,
            focused_border_color=ACCENT_COLOR,
            color=TEXT_COLOR,
            text_size=14,
        )
        attach_photos_cb = ft.Checkbox(
            label="Embed photos in HTML email",
            value=current.attach_photos_to_email,
            active_color=ACCENT_COLOR,
        )

        settings_open = True
        reports_status = ft.Text("", size=11, color=MUTED_COLOR, visible=False)
        reports_list_col = ft.Column(spacing=6, tight=True)

        def refresh_reports_list() -> None:
            stored = report_store.list_reports()
            reanalyze_btn.visible = len(stored) > 0
            if not stored:
                reports_list_col.controls = [
                    ft.Text(
                        "No reports added yet (optional monthly Cult BCA, bloodwork, etc.).",
                        size=12,
                        color=MUTED_COLOR,
                    )
                ]
                return

            cards: list[ft.Control] = []
            for item in stored:
                date_tag = item.report_date or item.uploaded_at[:10]
                if item.extracted_summary.strip():
                    sub_text = f"{date_tag} · {item.extracted_summary}"
                    sub_color = MUTED_COLOR
                else:
                    sub_text = f"{date_tag} · Not analyzed yet (add API key & tap refresh)"
                    sub_color = ACCENT_COLOR

                cards.append(
                    ft.Container(
                        bgcolor=BG_COLOR,
                        border_radius=8,
                        border=ft.Border.all(1, BORDER_COLOR),
                        padding=ft.Padding.symmetric(horizontal=10, vertical=6),
                        content=ft.Column(
                            spacing=2,
                            tight=True,
                            controls=[
                                ft.Row(
                                    spacing=4,
                                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                                    controls=[
                                        ft.Text(
                                            item.original_name,
                                            size=12,
                                            weight=ft.FontWeight.W_500,
                                            color=TEXT_COLOR,
                                            expand=True,
                                            max_lines=1,
                                            overflow=ft.TextOverflow.ELLIPSIS,
                                        ),
                                        ft.IconButton(
                                            icon=ft.Icons.CLOSE,
                                            icon_color=MUTED_COLOR,
                                            icon_size=15,
                                            width=26,
                                            height=26,
                                            padding=ft.Padding.all(2),
                                            tooltip="Remove report",
                                            on_click=lambda _, rid=item.id: handle_remove_report(rid),
                                        ),
                                    ],
                                ),
                                ft.Text(
                                    sub_text,
                                    size=11,
                                    color=sub_color,
                                    max_lines=3,
                                    overflow=ft.TextOverflow.ELLIPSIS,
                                ),
                            ],
                        ),
                    )
                )
            reports_list_col.controls = cards

        async def _extract_reports(report_ids: list[str]) -> None:
            api_key = (api_key_field.value or "").strip()
            selected = (model_dropdown.value or DEFAULT_GEMINI_MODEL).strip()
            if not api_key:
                reports_status.value = "Saved locally — add Gemini API key and tap refresh to analyze."
                reports_status.visible = bool(report_ids)
                if settings_open:
                    page.update()
                return

            by_id = {r.id: r for r in report_store.list_reports()}
            targets = [by_id[rid] for rid in report_ids if rid in by_id]
            if not targets:
                return

            failures = 0
            for idx, item in enumerate(targets, start=1):
                reports_status.value = f"Analyzing {item.original_name} ({idx}/{len(targets)})..."
                reports_status.color = MUTED_COLOR
                reports_status.visible = True
                if settings_open:
                    page.update()
                try:
                    extracted = await extract_profile_report(
                        api_key,
                        selected,
                        report_store.report_path(item.stored_name),
                        item.mime_type,
                        original_name=item.original_name,
                    )
                    report_store.save_extraction(
                        item.id,
                        extracted.summary,
                        extracted.model,
                        report_date=extracted.report_date,
                    )
                except Exception:
                    failures += 1
                refresh_reports_list()
                if settings_open:
                    page.update()

            if failures:
                reports_status.value = f"Finished with {failures} analysis error(s)."
                reports_status.color = DANGER_COLOR
            else:
                reports_status.value = "Reports analyzed and ready for summaries."
                reports_status.color = ACCENT_COLOR
            reports_status.visible = True
            if settings_open:
                page.update()

        async def handle_upload_reports(_: object = None) -> None:
            try:
                picked_files = await file_picker.pick_files(
                    dialog_title="Add body checkup / lab reports",
                    file_type=ft.FilePickerFileType.CUSTOM,
                    allowed_extensions=["pdf", "png", "jpg", "jpeg", "webp", "heic", "txt"],
                    allow_multiple=True,
                )
            except Exception:
                show_message("Could not open file picker")
                return

            if not picked_files:
                return

            pending_ids: list[str] = []
            duplicates = 0
            for picked in picked_files:
                try:
                    if picked.path:
                        report, status = report_store.add_report_file(
                            picked.path, original_name=picked.name or None
                        )
                    elif picked.bytes:
                        report, status = report_store.add_report_bytes(
                            picked.name or "report.pdf", picked.bytes
                        )
                    else:
                        continue
                except Exception as exc:
                    show_message(f"Skipped file: {exc}")
                    continue

                if status == "duplicate":
                    duplicates += 1
                else:
                    pending_ids.append(report.id)

            refresh_reports_list()
            if duplicates and not pending_ids:
                reports_status.value = "Already uploaded (skipped duplicate file)."
                reports_status.color = MUTED_COLOR
                reports_status.visible = True
            if settings_open:
                page.update()
            if pending_ids:
                await _extract_reports(pending_ids)

        async def handle_reanalyze_reports(_: object = None) -> None:
            all_ids = [item.id for item in report_store.list_reports()]
            if not all_ids:
                return
            await _extract_reports(all_ids)

        def handle_remove_report(report_id: str) -> None:
            report_store.remove_report(report_id)
            reports_status.visible = False
            refresh_reports_list()
            if settings_open:
                page.update()

        reanalyze_btn = ft.IconButton(
            icon=ft.Icons.REFRESH,
            icon_color=MUTED_COLOR,
            icon_size=18,
            width=30,
            height=30,
            padding=ft.Padding.all(2),
            tooltip="Re-analyze all reports",
            visible=False,
            on_click=handle_reanalyze_reports,
        )
        upload_reports_btn = ft.TextButton(
            content="Add Files",
            icon=ft.Icons.UPLOAD_FILE,
            style=ft.ButtonStyle(color=ACCENT_COLOR),
            on_click=handle_upload_reports,
        )
        refresh_reports_list()

        def close_settings(_: object = None) -> None:
            nonlocal settings_open
            settings_open = False
            try:
                page.pop_dialog()
            except Exception:
                pass
            page.update()

        def handle_settings_dismiss(_: object = None) -> None:
            nonlocal settings_open
            settings_open = False

        def handle_save_settings(_: object = None) -> None:
            raw_port = (smtp_port_field.value or "465").strip()
            try:
                port_num = int(raw_port)
                if not (1 <= port_num <= 65535):
                    raise ValueError
            except ValueError:
                show_message("SMTP port must be a number between 1 and 65535.")
                return

            updated = AppSettings(
                gemini_api_key=(api_key_field.value or "").strip(),
                gemini_model=(model_dropdown.value or DEFAULT_GEMINI_MODEL).strip(),
                body_profile=(profile_field.value or "").strip(),
                fitness_goal=(goal_field.value or "").strip(),
                smtp_host=(smtp_host_field.value or "smtp.gmail.com").strip() or "smtp.gmail.com",
                smtp_port=port_num,
                smtp_username=(smtp_user_field.value or "").strip(),
                smtp_password=(smtp_pass_field.value or "").strip(),
                recipient_email=(recipient_field.value or "").strip(),
                attach_photos_to_email=bool(attach_photos_cb.value),
            )
            settings_store.save(updated)
            close_settings()
            show_message("Settings saved")

        def open_export_from_settings(_: object = None) -> None:
            close_settings()
            handle_open_export()

        dialog = ft.AlertDialog(
            modal=False,
            bgcolor=SURFACE_COLOR,
            title=ft.Text("Settings", size=17, color=TEXT_COLOR),
            content=ft.Container(
                width=340,
                height=430,
                content=ft.Column(
                    scroll=ft.ScrollMode.AUTO,
                    spacing=12,
                    controls=[
                        ft.Text("Gemini (On-Demand)", size=13, weight=ft.FontWeight.W_500, color=ACCENT_COLOR),
                        api_key_field,
                        model_dropdown,
                        profile_field,
                        goal_field,
                        ft.Row(
                            alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                            vertical_alignment=ft.CrossAxisAlignment.CENTER,
                            controls=[
                                ft.Text(
                                    "Body Reports (PDF / Images)",
                                    size=13,
                                    weight=ft.FontWeight.W_500,
                                    color=ACCENT_COLOR,
                                ),
                                ft.Row(spacing=2, controls=[reanalyze_btn, upload_reports_btn]),
                            ],
                        ),
                        reports_status,
                        reports_list_col,
                        ft.Divider(height=1, color=BORDER_COLOR),
                        ft.Text("Optional Email (SMTP)", size=13, weight=ft.FontWeight.W_500, color=MUTED_COLOR),
                        smtp_user_field,
                        smtp_pass_field,
                        recipient_field,
                        ft.Row(spacing=8, controls=[smtp_host_field, smtp_port_field]),
                        attach_photos_cb,
                        ft.Divider(height=1, color=BORDER_COLOR),
                        ft.Row(
                            alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                            vertical_alignment=ft.CrossAxisAlignment.CENTER,
                            controls=[
                                ft.Text("Data Export", size=13, weight=ft.FontWeight.W_500, color=MUTED_COLOR),
                                ft.TextButton(
                                    content="Export PDF / ZIP",
                                    icon=ft.Icons.DOWNLOAD,
                                    style=ft.ButtonStyle(color=ACCENT_COLOR),
                                    on_click=open_export_from_settings,
                                ),
                            ],
                        ),
                    ],
                ),
            ),
            actions=[
                ft.TextButton(
                    content="Cancel",
                    style=ft.ButtonStyle(color=MUTED_COLOR),
                    on_click=close_settings,
                ),
                ft.Button(
                    content="Save",
                    style=ft.ButtonStyle(bgcolor=ACCENT_COLOR, color="#111318"),
                    on_click=handle_save_settings,
                ),
            ],
            actions_alignment=ft.MainAxisAlignment.END,
            on_dismiss=handle_settings_dismiss,
        )
        page.show_dialog(dialog)
        page.update()

    def handle_open_summary(_: object = None) -> None:
        finish_editing_locked()
        flush_pending_save()
        day_page = store.load_page(current_date)
        current_summary: DaySummary | None = store.load_summary(current_date)

        if not day_page.text.strip() and not day_page.photos and current_summary is None:
            show_message("Write some notes or add a photo first.")
            return

        settings = settings_store.load()
        if current_summary is None and not settings.gemini_api_key.strip():
            open_settings_dialog()
            show_message("Add your Gemini API key in Settings first.")
            return

        expected_mode = determine_summary_mode(current_date)
        reports_context = report_store.build_reports_context()
        summary_stale = is_summary_stale(
            day_page,
            current_summary,
            expected_mode=expected_mode,
            fitness_goal=settings.fitness_goal,
            body_profile=settings.body_profile,
            reports_context=reports_context,
        )
        needs_auto_regen = summary_stale and bool(settings.gemini_api_key.strip())

        def _mode_heading(mode_name: str) -> str:
            return "Day Wrap-up" if mode_name == "wrapup" else "Check-in"

        def _loading_text_for(mode_name: str) -> str:
            if mode_name == "wrapup":
                return "Generating day wrap-up with Gemini..."
            return "Checking your day so far with Gemini..."

        dialog_open = True
        dialog_title = ft.Text(
            f"{_mode_heading(expected_mode if needs_auto_regen or current_summary is None else current_summary.mode)} · {_format_date_label(current_date)}",
            size=15,
            color=TEXT_COLOR,
            expand=True,
        )
        body_container = ft.Container(width=340, height=380)

        def close_summary(_: object = None) -> None:
            nonlocal dialog_open
            if not dialog_open:
                return
            dialog_open = False
            try:
                page.pop_dialog()
            except Exception:
                pass
            page.update()

        def handle_dismiss(_: object = None) -> None:
            nonlocal dialog_open
            dialog_open = False

        def render_summary_view(summary: DaySummary) -> None:
            dialog_title.value = f"{_mode_heading(summary.mode)} · {_format_date_label(current_date)}"
            mode_label = "Day Wrap-up" if summary.mode == "wrapup" else "Mid-day Check-in"
            meta_parts = [mode_label]
            if summary.model:
                meta_parts.append(summary.model)
            emailed_hhmm = _entry_time_hint(summary.emailed_at)
            if emailed_hhmm:
                meta_parts.append(f"Emailed {emailed_hhmm}")
            meta = " · ".join(meta_parts)
            body_container.content = ft.Column(
                scroll=ft.ScrollMode.AUTO,
                spacing=10,
                controls=[
                    ft.Markdown(
                        summary.markdown,
                        selectable=True,
                        extension_set=ft.MarkdownExtensionSet.GITHUB_WEB,
                    ),
                    ft.Text(meta, size=11, color=MUTED_COLOR),
                ],
            )
            regen_btn.disabled = False
            email_btn.disabled = False

        def render_loading_view(text: str, mode_name: str | None = None) -> None:
            if mode_name:
                dialog_title.value = f"{_mode_heading(mode_name)} · {_format_date_label(current_date)}"
            body_container.content = ft.Column(
                alignment=ft.MainAxisAlignment.CENTER,
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                spacing=14,
                controls=[
                    ft.ProgressRing(color=ACCENT_COLOR, width=32, height=32),
                    ft.Text(text, size=14, color=MUTED_COLOR, text_align=ft.TextAlign.CENTER),
                ],
            )
            regen_btn.disabled = True
            email_btn.disabled = True

        def render_error_view(message: str) -> None:
            body_container.content = ft.Column(
                alignment=ft.MainAxisAlignment.CENTER,
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                spacing=12,
                controls=[
                    ft.Text(message, size=14, color=DANGER_COLOR, text_align=ft.TextAlign.CENTER),
                ],
            )
            regen_btn.disabled = False
            email_btn.disabled = current_summary is None

        async def run_generation(mode_override: str | None = None) -> DaySummary | None:
            nonlocal current_summary
            latest_settings = settings_store.load()
            if not latest_settings.gemini_api_key.strip():
                close_summary()
                open_settings_dialog()
                show_message("Add your Gemini API key in Settings first.")
                return None

            target_mode = mode_override or determine_summary_mode(current_date)
            if dialog_open:
                render_loading_view(_loading_text_for(target_mode), mode_name=target_mode)
                page.update()

            try:
                latest_page = store.load_page(current_date)
                photo_paths = [store.photo_path(current_date, fn) for fn in latest_page.photos]
                reports_context = report_store.build_reports_context()
                result = await summarize_day(
                    latest_settings.gemini_api_key,
                    latest_settings.gemini_model,
                    latest_page,
                    photo_paths,
                    fitness_goal=latest_settings.fitness_goal,
                    body_profile=latest_settings.body_profile,
                    reports_context=reports_context,
                    mode=target_mode,
                )
                saved = store.save_summary(
                    current_date,
                    result.title,
                    result.markdown,
                    result.html,
                    result.model,
                    mode=result.mode,
                    source_hash=compute_page_fingerprint(
                        latest_page,
                        latest_settings.fitness_goal,
                        latest_settings.body_profile,
                        reports_context,
                    ),
                )
                current_summary = saved
                refresh_summary_badge()
                if dialog_open:
                    render_summary_view(saved)
                    page.update()
                return saved
            except GeminiError as exc:
                if dialog_open:
                    render_error_view(str(exc))
                    page.update()
                return None
            except Exception as exc:
                if dialog_open:
                    render_error_view(f"Could not generate summary: {exc}")
                    page.update()
                return None

        async def handle_email_click(_: object) -> None:
            nonlocal current_summary
            latest_settings = settings_store.load()
            if not latest_settings.smtp_username.strip() or not latest_settings.smtp_password.strip():
                close_summary()
                open_settings_dialog()
                show_message("Add email settings in Settings to send emails.")
                return

            latest_page = store.load_page(current_date)
            expected_email_mode = determine_summary_mode(current_date)
            reports_context = report_store.build_reports_context()
            needs_refresh = is_summary_stale(
                latest_page,
                current_summary,
                expected_mode=expected_email_mode,
                fitness_goal=latest_settings.fitness_goal,
                body_profile=latest_settings.body_profile,
                reports_context=reports_context,
            )
            if current_summary is None and not needs_refresh:
                return

            email_btn.disabled = True
            regen_btn.disabled = True
            if needs_refresh:
                if not latest_settings.gemini_api_key.strip():
                    email_btn.disabled = current_summary is None
                    regen_btn.disabled = False
                    show_message("Add your Gemini API key in Settings first.")
                    page.update()
                    return
                email_btn.content = "Updating..."
                page.update()
                refreshed = await run_generation(mode_override=expected_email_mode)
                if refreshed is None or not dialog_open:
                    if dialog_open:
                        email_btn.disabled = current_summary is None
                        email_btn.content = "Email"
                        regen_btn.disabled = False
                        page.update()
                    return

            if current_summary is None:
                return

            email_btn.disabled = True
            email_btn.content = "Sending..."
            regen_btn.disabled = True
            page.update()
            try:
                latest_page = store.load_page(current_date)
                photo_paths = [store.photo_path(current_date, fn) for fn in latest_page.photos]
                await send_summary_email(latest_settings, current_summary, photo_paths=photo_paths)
                marked = store.mark_summary_emailed(current_date)
                if marked is not None:
                    current_summary = marked
                    if dialog_open:
                        render_summary_view(current_summary)
                sent_msg = (
                    "Day wrap-up emailed!" if current_summary.mode == "wrapup" else "Summary emailed!"
                )
                show_message(sent_msg)
            except MailError as exc:
                show_message(str(exc))
            finally:
                if dialog_open:
                    email_btn.disabled = current_summary is None
                    email_btn.content = "Email"
                    regen_btn.disabled = False
                    page.update()

        regen_btn = ft.TextButton(
            content="Regenerate",
            icon=ft.Icons.REFRESH,
            style=ft.ButtonStyle(color=ACCENT_COLOR),
            on_click=lambda _: page.run_task(run_generation),
        )
        email_btn = ft.TextButton(
            content="Email",
            icon=ft.Icons.EMAIL_OUTLINED,
            style=ft.ButtonStyle(color=TEXT_COLOR),
            on_click=handle_email_click,
        )
        close_btn = ft.TextButton(
            content="Close",
            style=ft.ButtonStyle(color=MUTED_COLOR),
            on_click=close_summary,
        )

        if not needs_auto_regen and current_summary is not None:
            render_summary_view(current_summary)
        else:
            render_loading_view(_loading_text_for(expected_mode), mode_name=expected_mode)

        def open_weekly_from_summary(_: object) -> None:
            close_summary()
            handle_open_weekly(current_date)

        summary_weekly_btn = ft.TextButton(
            content="Weekly",
            icon=ft.Icons.DATE_RANGE,
            style=ft.ButtonStyle(color=ACCENT_COLOR),
            on_click=open_weekly_from_summary,
        )

        dialog = ft.AlertDialog(
            modal=False,
            bgcolor=SURFACE_COLOR,
            title=ft.Row(
                spacing=6,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                controls=[dialog_title, summary_weekly_btn],
            ),
            content=body_container,
            actions=[regen_btn, email_btn, close_btn],
            actions_alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
            on_dismiss=handle_dismiss,
        )
        page.show_dialog(dialog)
        page.update()

        if needs_auto_regen:
            page.run_task(run_generation)

    def collect_week_records(
        week_start: str,
        week_end: str,
    ) -> tuple[list[tuple[str, str, str, int]], list[tuple[str, str, list[str]]], int]:
        start_d = datetime.date.fromisoformat(week_start)
        end_d = datetime.date.fromisoformat(week_end)
        day_records: list[tuple[str, str, str, int]] = []
        fp_entries: list[tuple[str, str, list[str]]] = []
        days_logged = 0
        cursor = start_d
        while cursor <= end_d:
            d_str = cursor.isoformat()
            d_page = store.load_page(d_str)
            d_summary = store.load_summary(d_str)
            summary_md = d_summary.markdown if d_summary is not None else ""
            raw_notes = d_page.text
            photo_count = len(d_page.photos)
            if summary_md.strip() or raw_notes.strip() or photo_count > 0:
                days_logged += 1
            day_records.append((d_str, summary_md, raw_notes, photo_count))
            fp_entries.append((d_str, raw_notes, list(d_page.photos)))
            cursor += datetime.timedelta(days=1)
        return day_records, fp_entries, days_logged

    def handle_open_weekly(anchor_date_str: str | None = None) -> None:
        finish_editing_locked()
        flush_pending_save()

        today_d = datetime.date.today()
        _, _, current_week_sunday = week_bounds(today_d, today=today_d)
        week_start, week_end, week_sunday = week_bounds(anchor_date_str or current_date, today=today_d)
        current_weekly: WeeklySummary | None = weekly_store.load_weekly(week_start)
        weekly_open = True

        week_range_text = ft.Text(
            _format_week_range_label(week_start, week_end),
            size=15,
            weight=ft.FontWeight.W_500,
            color=TEXT_COLOR,
            expand=True,
            text_align=ft.TextAlign.CENTER,
        )
        body_container = ft.Container(width=340, height=380)

        def close_weekly(_: object = None) -> None:
            nonlocal weekly_open
            if not weekly_open:
                return
            weekly_open = False
            try:
                page.pop_dialog()
            except Exception:
                pass
            page.update()

        def handle_weekly_dismiss(_: object = None) -> None:
            nonlocal weekly_open
            weekly_open = False

        def render_weekly_view(summary: WeeklySummary) -> None:
            span = _format_week_range_label(summary.week_start, summary.week_end)
            meta_parts = [span, f"{summary.days_logged}d logged"]
            if summary.model:
                meta_parts.append(summary.model)
            emailed_hhmm = _entry_time_hint(summary.emailed_at)
            if emailed_hhmm:
                meta_parts.append(f"Emailed {emailed_hhmm}")
            body_container.content = ft.Column(
                scroll=ft.ScrollMode.AUTO,
                spacing=10,
                controls=[
                    ft.Markdown(
                        summary.markdown,
                        selectable=True,
                        extension_set=ft.MarkdownExtensionSet.GITHUB_WEB,
                    ),
                    ft.Text(" · ".join(meta_parts), size=11, color=MUTED_COLOR),
                ],
            )
            regen_btn.disabled = False
            copy_btn.disabled = False
            email_btn.disabled = False

        def render_weekly_empty(span_start: str, span_end: str) -> None:
            span = _format_week_range_label(span_start, span_end)
            body_container.content = ft.Column(
                alignment=ft.MainAxisAlignment.CENTER,
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                spacing=8,
                controls=[
                    ft.Text(
                        f"No logs recorded for {span}.",
                        size=14,
                        color=MUTED_COLOR,
                        text_align=ft.TextAlign.CENTER,
                    )
                ],
            )
            regen_btn.disabled = True
            copy_btn.disabled = True
            email_btn.disabled = True

        def render_weekly_loading(text: str) -> None:
            body_container.content = ft.Column(
                alignment=ft.MainAxisAlignment.CENTER,
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                spacing=14,
                controls=[
                    ft.ProgressRing(color=ACCENT_COLOR, width=32, height=32),
                    ft.Text(text, size=14, color=MUTED_COLOR, text_align=ft.TextAlign.CENTER),
                ],
            )
            regen_btn.disabled = True
            copy_btn.disabled = True
            email_btn.disabled = True

        def render_weekly_error(message: str) -> None:
            body_container.content = ft.Column(
                alignment=ft.MainAxisAlignment.CENTER,
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                spacing=12,
                controls=[
                    ft.Text(message, size=14, color=DANGER_COLOR, text_align=ft.TextAlign.CENTER),
                ],
            )
            regen_btn.disabled = False
            copy_btn.disabled = current_weekly is None
            email_btn.disabled = current_weekly is None

        async def run_weekly_generation(
            target_start: str | None = None,
            target_end: str | None = None,
        ) -> WeeklySummary | None:
            nonlocal current_weekly
            w_start = target_start or week_start
            w_end = target_end or week_end
            latest_settings = settings_store.load()
            if not latest_settings.gemini_api_key.strip():
                close_weekly()
                open_settings_dialog()
                show_message("Add your Gemini API key in Settings first.")
                return None

            day_records, fp_entries, days_logged = collect_week_records(w_start, w_end)
            if days_logged == 0:
                if weekly_open and w_start == week_start:
                    render_weekly_empty(w_start, w_end)
                    page.update()
                return None

            if weekly_open and w_start == week_start:
                render_weekly_loading("Building weekly report with Gemini...")
                page.update()

            try:
                reports_context = report_store.build_reports_context()
                prev_start = (datetime.date.fromisoformat(w_start) - datetime.timedelta(days=7)).isoformat()
                prev_weekly = weekly_store.load_weekly(prev_start)
                prev_md = prev_weekly.markdown if prev_weekly is not None else ""
                result = await summarize_week(
                    latest_settings.gemini_api_key,
                    latest_settings.gemini_model,
                    w_start,
                    w_end,
                    day_records,
                    fitness_goal=latest_settings.fitness_goal,
                    body_profile=latest_settings.body_profile,
                    reports_context=reports_context,
                    previous_week_markdown=prev_md,
                )
                if w_start != week_start:
                    return None
                source_hash = compute_week_fingerprint(
                    w_start,
                    w_end,
                    fp_entries,
                    latest_settings.fitness_goal,
                    latest_settings.body_profile,
                    reports_context,
                )
                saved = weekly_store.save_weekly(
                    w_start,
                    w_end,
                    result.title,
                    result.markdown,
                    result.html,
                    result.model,
                    source_hash=source_hash,
                    days_logged=result.days_logged,
                )
                current_weekly = saved
                if weekly_open and w_start == week_start:
                    render_weekly_view(saved)
                    page.update()
                return saved
            except GeminiError as exc:
                if weekly_open and w_start == week_start:
                    render_weekly_error(str(exc))
                    page.update()
                return None
            except Exception as exc:
                if weekly_open and w_start == week_start:
                    render_weekly_error(f"Could not generate weekly report: {exc}")
                    page.update()
                return None

        def load_week_into_dialog(anchor_str: str) -> None:
            nonlocal week_start, week_end, week_sunday, current_weekly
            week_start, week_end, week_sunday = week_bounds(anchor_str, today=today_d)
            week_range_text.value = _format_week_range_label(week_start, week_end)
            next_week_btn.disabled = week_sunday >= current_week_sunday

            latest_settings = settings_store.load()
            reports_context = report_store.build_reports_context()
            _, fp_entries, days_logged = collect_week_records(week_start, week_end)
            current_weekly = weekly_store.load_weekly(week_start)
            if days_logged == 0 and current_weekly is None:
                render_weekly_empty(week_start, week_end)
                page.update()
                return

            stale = is_weekly_stale(
                week_start,
                week_end,
                current_weekly,
                fp_entries,
                fitness_goal=latest_settings.fitness_goal,
                body_profile=latest_settings.body_profile,
                reports_context=reports_context,
            )
            if stale and latest_settings.gemini_api_key.strip():
                render_weekly_loading("Building weekly report with Gemini...")
                page.update()
                page.run_task(run_weekly_generation, week_start, week_end)
            elif current_weekly is not None:
                render_weekly_view(current_weekly)
                page.update()
            else:
                render_weekly_error("Add your Gemini API key in Settings first.")
                page.update()

        def step_week(delta_weeks: int) -> None:
            target = datetime.date.fromisoformat(week_start) + datetime.timedelta(days=delta_weeks * 7)
            load_week_into_dialog(target.isoformat())

        async def handle_copy_weekly(_: object) -> None:
            if current_weekly is None:
                return
            try:
                await clipboard.set(format_weekly_for_whatsapp(current_weekly))
                show_message("Weekly report copied!")
            except Exception as exc:
                show_message(f"Could not copy: {exc}")

        async def handle_email_weekly(_: object) -> None:
            nonlocal current_weekly
            latest_settings = settings_store.load()
            if not latest_settings.smtp_username.strip() or not latest_settings.smtp_password.strip():
                close_weekly()
                open_settings_dialog()
                show_message("Add email settings in Settings to send emails.")
                return

            reports_context = report_store.build_reports_context()
            _, fp_entries, days_logged = collect_week_records(week_start, week_end)
            if days_logged == 0 and current_weekly is None:
                show_message("Nothing logged in this week yet.")
                return

            needs_refresh = is_weekly_stale(
                week_start,
                week_end,
                current_weekly,
                fp_entries,
                fitness_goal=latest_settings.fitness_goal,
                body_profile=latest_settings.body_profile,
                reports_context=reports_context,
            )
            regen_btn.disabled = True
            copy_btn.disabled = True
            email_btn.disabled = True
            if needs_refresh:
                if not latest_settings.gemini_api_key.strip():
                    regen_btn.disabled = False
                    copy_btn.disabled = current_weekly is None
                    email_btn.disabled = current_weekly is None
                    show_message("Add your Gemini API key in Settings first.")
                    page.update()
                    return
                email_btn.content = "Updating..."
                page.update()
                refreshed = await run_weekly_generation(week_start, week_end)
                if refreshed is None or not weekly_open:
                    if weekly_open:
                        regen_btn.disabled = False
                        copy_btn.disabled = current_weekly is None
                        email_btn.disabled = current_weekly is None
                        email_btn.content = "Email"
                        page.update()
                    return

            if current_weekly is None:
                return

            regen_btn.disabled = True
            copy_btn.disabled = True
            email_btn.disabled = True
            email_btn.content = "Sending..."
            page.update()
            try:
                await send_weekly_email(latest_settings, current_weekly)
                marked = weekly_store.mark_weekly_emailed(week_start)
                if marked is not None:
                    current_weekly = marked
                    if weekly_open:
                        render_weekly_view(current_weekly)
                show_message("Weekly report emailed!")
            except MailError as exc:
                show_message(str(exc))
            finally:
                if weekly_open:
                    regen_btn.disabled = False
                    copy_btn.disabled = current_weekly is None
                    email_btn.disabled = current_weekly is None
                    email_btn.content = "Email"
                    page.update()

        prev_week_btn = ft.IconButton(
            icon=ft.Icons.CHEVRON_LEFT,
            icon_color=TEXT_COLOR,
            icon_size=20,
            width=30,
            height=30,
            padding=ft.Padding.all(2),
            tooltip="Previous week",
            on_click=lambda _: step_week(-1),
        )
        next_week_btn = ft.IconButton(
            icon=ft.Icons.CHEVRON_RIGHT,
            icon_color=TEXT_COLOR,
            icon_size=20,
            width=30,
            height=30,
            padding=ft.Padding.all(2),
            tooltip="Next week",
            disabled=week_sunday >= current_week_sunday,
            on_click=lambda _: step_week(1),
        )
        regen_btn = ft.IconButton(
            icon=ft.Icons.REFRESH,
            icon_color=ACCENT_COLOR,
            icon_size=20,
            width=34,
            height=34,
            padding=ft.Padding.all(4),
            tooltip="Regenerate weekly report",
            on_click=lambda _: page.run_task(run_weekly_generation, week_start, week_end),
        )
        copy_btn = ft.TextButton(
            content="Copy",
            icon=ft.Icons.COPY,
            style=ft.ButtonStyle(color=TEXT_COLOR),
            on_click=handle_copy_weekly,
        )
        email_btn = ft.TextButton(
            content="Email",
            icon=ft.Icons.EMAIL_OUTLINED,
            style=ft.ButtonStyle(color=TEXT_COLOR),
            on_click=handle_email_weekly,
        )
        close_btn = ft.TextButton(
            content="Close",
            style=ft.ButtonStyle(color=MUTED_COLOR),
            on_click=close_weekly,
        )

        # Prepare initial dialog state synchronously before displaying
        init_settings = settings_store.load()
        init_reports_ctx = report_store.build_reports_context()
        _, init_fp_entries, init_days_logged = collect_week_records(week_start, week_end)
        init_stale = is_weekly_stale(
            week_start,
            week_end,
            current_weekly,
            init_fp_entries,
            fitness_goal=init_settings.fitness_goal,
            body_profile=init_settings.body_profile,
            reports_context=init_reports_ctx,
        )
        should_auto_generate = False
        if init_days_logged == 0 and current_weekly is None:
            render_weekly_empty(week_start, week_end)
        elif not init_stale and current_weekly is not None:
            render_weekly_view(current_weekly)
        elif init_settings.gemini_api_key.strip():
            render_weekly_loading("Building weekly report with Gemini...")
            should_auto_generate = True
        elif current_weekly is not None:
            render_weekly_view(current_weekly)
        else:
            render_weekly_error("Add your Gemini API key in Settings first.")

        dialog = ft.AlertDialog(
            modal=False,
            bgcolor=SURFACE_COLOR,
            title=ft.Row(
                spacing=4,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                controls=[prev_week_btn, week_range_text, next_week_btn],
            ),
            content=body_container,
            actions=[regen_btn, copy_btn, email_btn, close_btn],
            actions_alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
            on_dismiss=handle_weekly_dismiss,
        )
        page.show_dialog(dialog)
        page.update()

        if should_auto_generate:
            page.run_task(run_weekly_generation, week_start, week_end)

    def handle_open_export(_: object = None) -> None:
        finish_editing_locked()
        flush_pending_save()

        today_d = datetime.date.today()
        init_start, init_end, _ = week_bounds(current_date, today=today_d)
        start_date = init_start
        end_date = init_end
        selected_fmt = "pdf"
        export_open = True
        busy = False

        from_date_text = ft.Text(
            _format_date_label(start_date),
            size=13,
            weight=ft.FontWeight.W_500,
            color=TEXT_COLOR,
        )
        to_date_text = ft.Text(
            _format_date_label(end_date),
            size=13,
            weight=ft.FontWeight.W_500,
            color=TEXT_COLOR,
        )

        def close_export(_: object = None) -> None:
            nonlocal export_open
            if not export_open:
                return
            export_open = False
            try:
                page.pop_dialog()
            except Exception:
                pass
            page.update()

        def handle_export_dismiss(_: object = None) -> None:
            nonlocal export_open
            export_open = False

        def open_bound_picker(which: str) -> None:
            if busy:
                return
            current_val = datetime.date.fromisoformat(start_date if which == "start" else end_date)

            def handle_picked(e: ft.ControlEvent) -> None:
                nonlocal start_date, end_date
                picked = e.control.value
                if isinstance(picked, datetime.datetime):
                    picked = picked.date()
                if not isinstance(picked, datetime.date):
                    return
                picked_str = picked.isoformat()
                if which == "start":
                    start_date = picked_str
                    if start_date > end_date:
                        end_date = start_date
                else:
                    end_date = picked_str
                    if end_date < start_date:
                        start_date = end_date
                if export_open:
                    refresh_preview()
                    page.update()

            picker = ft.DatePicker(
                value=current_val,
                first_date=datetime.date(2020, 1, 1),
                last_date=datetime.date(2035, 12, 31),
                on_change=handle_picked,
            )
            page.show_dialog(picker)
            page.update()

        from_pill = ft.Container(
            expand=True,
            bgcolor=BG_COLOR,
            border_radius=10,
            border=ft.Border.all(1, BORDER_COLOR),
            padding=ft.Padding.symmetric(horizontal=10, vertical=8),
            ink=True,
            tooltip="Start date",
            on_click=lambda _: open_bound_picker("start"),
            content=ft.Column(
                spacing=2,
                tight=True,
                controls=[
                    ft.Text("From", size=11, color=MUTED_COLOR),
                    from_date_text,
                ],
            ),
        )
        to_pill = ft.Container(
            expand=True,
            bgcolor=BG_COLOR,
            border_radius=10,
            border=ft.Border.all(1, BORDER_COLOR),
            padding=ft.Padding.symmetric(horizontal=10, vertical=8),
            ink=True,
            tooltip="End date",
            on_click=lambda _: open_bound_picker("end"),
            content=ft.Column(
                spacing=2,
                tight=True,
                controls=[
                    ft.Text("To", size=11, color=MUTED_COLOR),
                    to_date_text,
                ],
            ),
        )

        preset_specs = [
            ("week", "This Week"),
            ("7d", "Last 7d"),
            ("30d", "Last 30d"),
            ("all", "All"),
        ]
        preset_chips: list[tuple[str, ft.Container, ft.Text]] = []

        def _preset_range(key: str) -> tuple[str, str] | None:
            if key == "week":
                s, e_str, _ = week_bounds(today_d, today=today_d)
                return s, e_str
            if key == "7d":
                return (today_d - datetime.timedelta(days=6)).isoformat(), today_d.isoformat()
            if key == "30d":
                return (today_d - datetime.timedelta(days=29)).isoformat(), today_d.isoformat()
            return get_all_data_bounds(store)

        def apply_preset(key: str) -> None:
            nonlocal start_date, end_date
            if busy:
                return
            bounds = _preset_range(key)
            if bounds is None:
                start_date = today_d.isoformat()
                end_date = today_d.isoformat()
            else:
                start_date, end_date = bounds
            refresh_preview()
            page.update()

        for key, label in preset_specs:
            chip_label = ft.Text(label, size=11, color=TEXT_COLOR, weight=ft.FontWeight.W_500)
            chip_box = ft.Container(
                bgcolor=BG_COLOR,
                border_radius=14,
                border=ft.Border.all(1, BORDER_COLOR),
                padding=ft.Padding.symmetric(horizontal=10, vertical=5),
                ink=True,
                on_click=lambda _, k=key: apply_preset(k),
                content=chip_label,
            )
            preset_chips.append((key, chip_box, chip_label))

        pdf_title_txt = ft.Text("PDF", size=13, weight=ft.FontWeight.W_600, color=ACCENT_COLOR)
        pdf_sub_txt = ft.Text("Readable report", size=11, color=MUTED_COLOR)
        zip_title_txt = ft.Text("ZIP", size=13, weight=ft.FontWeight.W_600, color=TEXT_COLOR)
        zip_sub_txt = ft.Text("Files & backup", size=11, color=MUTED_COLOR)

        def select_fmt(fmt_val: str) -> None:
            nonlocal selected_fmt
            if busy:
                return
            selected_fmt = fmt_val
            refresh_preview()
            page.update()

        pdf_card = ft.Container(
            expand=True,
            bgcolor=LOCKED_BG,
            border_radius=10,
            border=ft.Border.all(1, ACCENT_COLOR),
            padding=ft.Padding.symmetric(horizontal=10, vertical=8),
            ink=True,
            on_click=lambda _: select_fmt("pdf"),
            content=ft.Column(spacing=2, tight=True, controls=[pdf_title_txt, pdf_sub_txt]),
        )
        zip_card = ft.Container(
            expand=True,
            bgcolor=BG_COLOR,
            border_radius=10,
            border=ft.Border.all(1, BORDER_COLOR),
            padding=ft.Padding.symmetric(horizontal=10, vertical=8),
            ink=True,
            on_click=lambda _: select_fmt("zip"),
            content=ft.Column(spacing=2, tight=True, controls=[zip_title_txt, zip_sub_txt]),
        )

        def _make_toggle_row(
            title: str,
            subtitle: str,
            tooltip_text: str,
        ) -> tuple[ft.Container, ft.Switch, ft.Text]:
            badge_txt = ft.Text(
                "Yes",
                size=12,
                weight=ft.FontWeight.W_500,
                color=ACCENT_COLOR,
                width=26,
                text_align=ft.TextAlign.RIGHT,
            )
            sw = ft.Switch(
                value=True,
                active_color=ACCENT_COLOR,
                tooltip=tooltip_text,
                on_change=lambda _: (refresh_preview(), page.update()),
            )
            row_box = ft.Container(
                bgcolor=BG_COLOR,
                border_radius=10,
                border=ft.Border.all(1, BORDER_COLOR),
                padding=ft.Padding.symmetric(horizontal=10, vertical=6),
                content=ft.Row(
                    spacing=8,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    controls=[
                        ft.Column(
                            spacing=1,
                            tight=True,
                            expand=True,
                            controls=[
                                ft.Text(title, size=13, weight=ft.FontWeight.W_500, color=TEXT_COLOR),
                                ft.Text(subtitle, size=11, color=MUTED_COLOR),
                            ],
                        ),
                        badge_txt,
                        sw,
                    ],
                ),
            )
            return row_box, sw, badge_txt

        diet_row, diet_switch, diet_badge = _make_toggle_row(
            "Diet & Meals",
            "Food logs, calories & macros",
            "Include Diet & Meals",
        )
        workouts_row, workouts_switch, workouts_badge = _make_toggle_row(
            "Workouts & Activity",
            "Weights, cardio & steps",
            "Include Workouts & Activity",
        )
        images_row, images_switch, images_badge = _make_toggle_row(
            "Images / Photos",
            "Embed photos in PDF / bundle in ZIP",
            "Include Images / Photos",
        )

        preview_text = ft.Text("", size=12, color=MUTED_COLOR)
        hint_text = ft.Text("", size=11, color=MUTED_COLOR, visible=False)

        share_btn = ft.TextButton(
            content="Share",
            icon=ft.Icons.SHARE,
            style=ft.ButtonStyle(color=TEXT_COLOR),
        )
        download_btn = ft.Button(
            content="Download",
            icon=ft.Icons.DOWNLOAD,
            style=ft.ButtonStyle(bgcolor=ACCENT_COLOR, color="#111318"),
        )
        close_btn = ft.TextButton(
            content="Close",
            style=ft.ButtonStyle(color=MUTED_COLOR),
            on_click=close_export,
        )

        def refresh_preview() -> None:
            from_date_text.value = _format_date_label(start_date)
            to_date_text.value = _format_date_label(end_date)

            for key, chip_box, chip_label in preset_chips:
                bounds = _preset_range(key)
                is_active = bounds is not None and bounds == (start_date, end_date)
                chip_box.border = ft.Border.all(1, ACCENT_COLOR if is_active else BORDER_COLOR)
                chip_box.bgcolor = LOCKED_BG if is_active else BG_COLOR
                chip_label.color = ACCENT_COLOR if is_active else TEXT_COLOR

            is_pdf = selected_fmt == "pdf"
            pdf_card.border = ft.Border.all(1, ACCENT_COLOR if is_pdf else BORDER_COLOR)
            pdf_card.bgcolor = LOCKED_BG if is_pdf else BG_COLOR
            pdf_title_txt.color = ACCENT_COLOR if is_pdf else TEXT_COLOR
            zip_card.border = ft.Border.all(1, ACCENT_COLOR if not is_pdf else BORDER_COLOR)
            zip_card.bgcolor = LOCKED_BG if not is_pdf else BG_COLOR
            zip_title_txt.color = ACCENT_COLOR if not is_pdf else TEXT_COLOR

            diet_on = bool(diet_switch.value)
            workouts_on = bool(workouts_switch.value)
            images_on = bool(images_switch.value)

            diet_badge.value = "Yes" if diet_on else "No"
            diet_badge.color = ACCENT_COLOR if diet_on else MUTED_COLOR
            workouts_badge.value = "Yes" if workouts_on else "No"
            workouts_badge.color = ACCENT_COLOR if workouts_on else MUTED_COLOR
            images_badge.value = "Yes" if images_on else "No"
            images_badge.color = ACCENT_COLOR if images_on else MUTED_COLOR

            diet_switch.disabled = busy
            workouts_switch.disabled = busy
            images_switch.disabled = busy

            stats = compute_export_stats(store, start_date, end_date)
            can_export = True
            hint_text.visible = False

            if stats.days_logged == 0:
                preview_text.value = "No logs recorded in this date window."
                preview_text.color = MUTED_COLOR
                can_export = False
            elif not (diet_on or workouts_on or images_on):
                preview_text.value = "Turn on at least one data toggle above."
                preview_text.color = DANGER_COLOR
                can_export = False
            elif not diet_on and not workouts_on and images_on and stats.photo_count == 0:
                preview_text.value = "No photos in selected date window."
                preview_text.color = MUTED_COLOR
                can_export = False
            else:
                d_noun = "day" if stats.days_logged == 1 else "days"
                s_noun = "summary" if stats.summaries_count == 1 else "summaries"
                parts = [f"{stats.days_logged} {d_noun}", f"{stats.summaries_count} {s_noun}"]
                if images_on:
                    p_noun = "photo" if stats.photo_count == 1 else "photos"
                    if stats.photo_count:
                        parts.append(f"{stats.photo_count} {p_noun} (~{_format_bytes(stats.photo_bytes)})")
                    else:
                        parts.append("0 photos")
                else:
                    parts.append("Photos excluded")
                preview_text.value = " · ".join(parts)
                preview_text.color = MUTED_COLOR

                if (diet_on != workouts_on) and stats.unsummarized_count > 0:
                    u_noun = "day" if stats.unsummarized_count == 1 else "days"
                    hint_text.value = (
                        f"{stats.unsummarized_count} unsummarized {u_noun} will export raw uncategorized notes."
                    )
                    hint_text.visible = True

            if busy:
                preview_text.value = f"Building {selected_fmt.upper()}..."
                preview_text.color = ACCENT_COLOR

            download_btn.disabled = busy or not can_export
            share_btn.disabled = busy or not can_export

        async def run_export(action: str) -> None:
            nonlocal busy
            if busy:
                return
            options = ExportOptions(
                start_date=start_date,
                end_date=end_date,
                fmt=selected_fmt,
                include_images=bool(images_switch.value),
                include_diet=bool(diet_switch.value),
                include_workouts=bool(workouts_switch.value),
            )
            busy = True
            refresh_preview()
            page.update()
            try:
                latest_settings = settings_store.load()
                result = await asyncio.to_thread(
                    build_export,
                    store,
                    options,
                    body_profile=latest_settings.body_profile,
                    fitness_goal=latest_settings.fitness_goal,
                )
                if action == "download":
                    saved_path = await file_picker.save_file(
                        dialog_title="Save data export",
                        file_name=result.filename,
                        file_type=ft.FilePickerFileType.CUSTOM,
                        allowed_extensions=[selected_fmt],
                        src_bytes=result.data,
                    )
                    if saved_path:
                        show_message(f"Saved {result.filename}")
                else:
                    await share_service.share_files(
                        [
                            ft.ShareFile(
                                data=result.data,
                                mime_type=result.mime_type,
                                name=result.filename,
                            )
                        ],
                        title="Daily Log Export",
                        subject=result.filename,
                    )
            except Exception as exc:
                show_message(f"Export failed: {exc}")
            finally:
                busy = False
                if export_open:
                    refresh_preview()
                    page.update()

        async def handle_share_click(_: object) -> None:
            await run_export("share")

        async def handle_download_click(_: object) -> None:
            await run_export("download")

        share_btn.on_click = handle_share_click
        download_btn.on_click = handle_download_click

        refresh_preview()

        dialog = ft.AlertDialog(
            modal=False,
            bgcolor=SURFACE_COLOR,
            title=ft.Text("Export Data", size=17, color=TEXT_COLOR),
            content=ft.Container(
                width=340,
                height=440,
                content=ft.Column(
                    scroll=ft.ScrollMode.AUTO,
                    spacing=10,
                    controls=[
                        ft.Text("Date Window", size=12, weight=ft.FontWeight.W_500, color=ACCENT_COLOR),
                        ft.Row(spacing=6, wrap=True, controls=[chip for _, chip, _ in preset_chips]),
                        ft.Row(spacing=8, controls=[from_pill, to_pill]),
                        ft.Text("Format", size=12, weight=ft.FontWeight.W_500, color=ACCENT_COLOR),
                        ft.Row(spacing=8, controls=[pdf_card, zip_card]),
                        ft.Text("Include in Export", size=12, weight=ft.FontWeight.W_500, color=ACCENT_COLOR),
                        diet_row,
                        workouts_row,
                        images_row,
                        ft.Divider(height=1, color=BORDER_COLOR),
                        preview_text,
                        hint_text,
                    ],
                ),
            ),
            actions=[share_btn, download_btn, close_btn],
            actions_alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
            on_dismiss=handle_export_dismiss,
        )
        page.show_dialog(dialog)
        page.update()

    async def handle_camera_click(_: object) -> None:
        finish_editing_locked()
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
        finish_editing_locked()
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
        finish_editing_locked()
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
                if item.has_summary:
                    parts.append("Summary")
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

        def open_weekly_from_pages(_: object) -> None:
            close_pages()
            handle_open_weekly(current_date)

        def open_export_from_pages(_: object) -> None:
            close_pages()
            handle_open_export()

        dialog = ft.AlertDialog(
            modal=False,
            bgcolor=SURFACE_COLOR,
            title=ft.Row(
                spacing=6,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                controls=[
                    ft.Text("Saved Pages", size=17, color=TEXT_COLOR, expand=True),
                    ft.TextButton(
                        content="Export",
                        icon=ft.Icons.DOWNLOAD,
                        style=ft.ButtonStyle(color=ACCENT_COLOR),
                        on_click=open_export_from_pages,
                    ),
                ],
            ),
            content=body,
            actions=[
                ft.TextButton(
                    content="Weekly Report",
                    icon=ft.Icons.DATE_RANGE,
                    style=ft.ButtonStyle(color=ACCENT_COLOR),
                    on_click=open_weekly_from_pages,
                ),
                ft.TextButton(
                    content="Close",
                    style=ft.ButtonStyle(color=TEXT_COLOR),
                    on_click=close_pages,
                ),
            ],
            actions_alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
        )
        page.show_dialog(dialog)
        page.update()

    today_chip = ft.Container(
        visible=False,
        bgcolor=SURFACE_COLOR,
        border_radius=14,
        border=ft.Border.all(1, ACCENT_COLOR),
        padding=ft.Padding.symmetric(horizontal=8, vertical=4),
        ink=True,
        on_click=lambda _: load_date(datetime.date.today().isoformat()),
        content=ft.Text("Today", size=11, color=ACCENT_COLOR, weight=ft.FontWeight.W_500),
    )

    settings_btn = ft.IconButton(
        icon=ft.Icons.SETTINGS,
        icon_color=MUTED_COLOR,
        icon_size=20,
        width=34,
        height=34,
        padding=ft.Padding.all(2),
        tooltip="Settings",
        on_click=open_settings_dialog,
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
                            width=32,
                            height=34,
                            padding=ft.Padding.all(2),
                            tooltip="Previous day",
                            on_click=lambda _: step_day(-1),
                        ),
                        ft.Container(
                            bgcolor=SURFACE_COLOR,
                            border_radius=18,
                            border=ft.Border.all(1, BORDER_COLOR),
                            padding=ft.Padding.symmetric(horizontal=10, vertical=6),
                            ink=True,
                            on_click=open_date_picker,
                            content=date_text,
                        ),
                        ft.IconButton(
                            icon=ft.Icons.CHEVRON_RIGHT,
                            icon_color=TEXT_COLOR,
                            icon_size=22,
                            width=32,
                            height=34,
                            padding=ft.Padding.all(2),
                            tooltip="Next day",
                            on_click=lambda _: step_day(1),
                        ),
                    ],
                ),
                ft.Row(
                    spacing=4,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    controls=[
                        today_chip,
                        status_text,
                        settings_btn,
                    ],
                ),
            ],
        ),
    )

    locked_column = ft.Column(
        spacing=6,
        tight=True,
        visible=False,
        horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
    )

    draft_field = ft.TextField(
        value="",
        multiline=True,
        min_lines=12,
        max_lines=None,
        expand=True,
        border=ft.NoInputBorder(),
        bgcolor=ft.Colors.TRANSPARENT,
        color=TEXT_COLOR,
        cursor_color=ACCENT_COLOR,
        text_size=16,
        dense=True,
        content_padding=ft.Padding.symmetric(horizontal=10, vertical=4),
        text_vertical_align=ft.VerticalAlignment.START,
        hint_text="Write what you did today...",
        hint_style=ft.TextStyle(color=MUTED_COLOR),
        on_focus=lambda _: finish_editing_locked(),
        on_change=on_notes_change,
    )

    draft_row = ft.Row(
        spacing=0,
        vertical_alignment=ft.CrossAxisAlignment.START,
        controls=[draft_field],
    )

    editor_scroll = ft.Column(
        expand=True,
        spacing=6,
        scroll=ft.ScrollMode.AUTO,
        horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
        controls=[
            locked_column,
            draft_row,
        ],
    )

    undo_btn = ft.IconButton(
        icon=ft.Icons.UNDO,
        icon_color=MUTED_COLOR,
        icon_size=18,
        width=32,
        height=32,
        padding=ft.Padding.all(4),
        tooltip="Undo",
        visible=False,
        on_click=handle_undo,
    )

    lock_btn = ft.IconButton(
        icon=ft.Icons.LOCK_OUTLINE,
        icon_color=MUTED_COLOR,
        icon_size=18,
        width=32,
        height=32,
        padding=ft.Padding.all(4),
        tooltip="Lock entry",
        visible=False,
        on_click=lambda _: lock_current_draft(),
    )

    editor_actions_row = ft.Row(
        alignment=ft.MainAxisAlignment.END,
        spacing=2,
        visible=False,
        controls=[undo_btn, lock_btn],
    )

    editor_box = ft.Container(
        expand=True,
        bgcolor=SURFACE_COLOR,
        border_radius=14,
        border=ft.Border.all(1, BORDER_COLOR),
        padding=ft.Padding.symmetric(horizontal=14, vertical=10),
        content=ft.Column(
            expand=True,
            spacing=0,
            horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
            controls=[
                editor_scroll,
                editor_actions_row,
            ],
        ),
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

    def _make_bar_button(
        icon_data: ft.IconData,
        label_text: str,
        on_click: object,
    ) -> tuple[ft.Container, ft.Icon, ft.Text]:
        icon_ctrl = ft.Icon(icon_data, size=20, color=TEXT_COLOR)
        label_ctrl = ft.Text(
            label_text,
            size=11,
            color=TEXT_COLOR,
            max_lines=1,
            overflow=ft.TextOverflow.ELLIPSIS,
        )
        btn = ft.Container(
            expand=True,
            height=54,
            bgcolor=SURFACE_COLOR,
            border_radius=12,
            border=ft.Border.all(1, BORDER_COLOR),
            ink=True,
            alignment=ft.Alignment.CENTER,
            on_click=on_click,
            content=ft.Column(
                spacing=2,
                alignment=ft.MainAxisAlignment.CENTER,
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                controls=[icon_ctrl, label_ctrl],
            ),
        )
        return btn, icon_ctrl, label_ctrl

    camera_btn, _, _ = _make_bar_button(ft.Icons.CAMERA_ALT, "Camera", handle_camera_click)
    photos_btn, _, photos_label = _make_bar_button(ft.Icons.PHOTO_LIBRARY, "Photos", handle_pick_photos)
    summary_btn, summary_icon, summary_label = _make_bar_button(
        ft.Icons.AUTO_AWESOME, "Summary", handle_open_summary
    )
    pages_btn, _, _ = _make_bar_button(ft.Icons.LIST_ALT, "Pages", handle_open_pages)

    bottom_bar = ft.Container(
        height=60,
        padding=ft.Padding.only(top=2, bottom=2),
        content=ft.Row(
            spacing=8,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
            controls=[camera_btn, photos_btn, summary_btn, pages_btn],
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

    async def run_previous_day_auto_email() -> None:
        yesterday_key = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
        if yesterday_key in auto_email_in_flight:
            return
        auto_email_in_flight.add(yesterday_key)
        try:
            sent_date = await auto_email_previous_day(
                store, settings_store.load(), report_store=report_store
            )
            if sent_date is not None:
                if sent_date == current_date:
                    refresh_summary_badge()
                    page.update()
                show_message(f"Emailed yesterday's wrap-up ({_format_date_label(sent_date)})")
        except (GeminiError, MailError) as exc:
            show_message(f"Yesterday's auto-email failed: {exc}")
        except Exception:
            pass
        finally:
            auto_email_in_flight.discard(yesterday_key)

    def on_lifecycle_change(e: ft.AppLifecycleStateChangeEvent) -> None:
        if e.state in _LOCK_LIFECYCLE_STATES:
            lock_current_draft()
        elif e.state == ft.AppLifecycleState.RESUME:
            page.run_task(run_previous_day_auto_email)

    page.on_app_lifecycle_state_change = on_lifecycle_change

    load_date(current_date, auto_lock_existing_draft=True)
    page.run_task(run_previous_day_auto_email)


if __name__ == "__main__":
    ft.run(main)
