from __future__ import annotations

import datetime
import html
import io
import json
import re
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path

from gemini_service import (
    _format_inline_md,
    _is_table_separator,
    _split_table_row,
    photo_time_hint,
)
from pdf_writer import PdfDocument
from storage import DayPage, DaySummary, PageStore

_DIET_SECTION_RE = re.compile(r"\b(diet|meal|meals|nutrition|food|macro|macros|calorie|calories)\b", re.IGNORECASE)
_WORKOUT_SECTION_RE = re.compile(
    r"\b(workout|workouts|training|exercise|exercises|strength|weights?|cardio|activity|steps)\b",
    re.IGNORECASE,
)
_SNAPSHOT_SECTION_RE = re.compile(r"\b(snapshot|so far today|overview)\b", re.IGNORECASE)
_COACHING_SECTION_RE = re.compile(r"\b(takeaway|takeaways|coaching|rest of today|notes)\b", re.IGNORECASE)

_SNAPSHOT_DIET_LABEL_RE = re.compile(
    r"^\s*(?:[-*]\s+)?(?:\*\*)?(?:est\.?\s*nutrition|est\.?\s*totals|nutrition|calorie|calories|macro|macros|diet|meals?|intake|remaining gap|hydration|protein|beverages?)\b",
    re.IGNORECASE,
)
_SNAPSHOT_WORKOUT_LABEL_RE = re.compile(
    r"^\s*(?:[-*]\s+)?(?:\*\*)?(?:training|workouts?|cardio|activity|steps|exercises?|strength|lifting)\b",
    re.IGNORECASE,
)

_DIET_KW_RE = re.compile(
    r"\b(calorie|calories|kcal|protein|carb|carbs|carbohydrate|fat|fats|meal|meals|"
    r"lunch|dinner|breakfast|snack|snacks|fiber|vegetable|vegetables|veggie|veggies|"
    r"fruit|fruits|caffeine|tea|coffee|soda|diet coke|hydration|water|deficit|"
    r"intake|macro|macros|roti|rotis|rice|dal|egg|eggs|chicken|curd|yogurt|sugar|oil|"
    r"nutrition|eating|food)\b",
    re.IGNORECASE,
)
_WORKOUT_KW_RE = re.compile(
    r"\b(workout|workouts|training|exercise|exercises|lift|lifting|lifts|sets?|reps?|"
    r"weights?|bench|squat|deadlift|press|pulldown|shrugs?|cardio|treadmill|run|running|"
    r"walk|walking|steps|heart points|move min|push|pull|legs|strength|progressive|"
    r"overload|rest day)\b",
    re.IGNORECASE,
)
_INLINE_NUM_SPLIT_RE = re.compile(r"\s+(?=\d+\.\s+)")
_ORDERED_LINE_RE = re.compile(r"^\d+\.\s+(.+)$")


@dataclass(slots=True)
class ExportOptions:
    start_date: str
    end_date: str
    fmt: str = "pdf"
    include_images: bool = True
    include_diet: bool = True
    include_workouts: bool = True


@dataclass(slots=True)
class ExportDayData:
    date: str
    page: DayPage
    summary: DaySummary | None
    photo_paths: list[Path]


@dataclass(slots=True)
class ExportStats:
    days_logged: int
    summaries_count: int
    unsummarized_count: int
    photo_count: int
    photo_bytes: int


@dataclass(slots=True)
class ExportResult:
    filename: str
    mime_type: str
    data: bytes
    days_exported: int
    photos_exported: int


def validate_export_options(options: ExportOptions) -> ExportOptions:
    valid_start = PageStore.validate_date(options.start_date)
    valid_end = PageStore.validate_date(options.end_date)
    if valid_start > valid_end:
        raise ValueError("Start date must be on or before end date.")
    fmt_clean = options.fmt.strip().lower()
    if fmt_clean not in ("pdf", "zip"):
        raise ValueError(f"Unsupported export format: {options.fmt!r}")
    if not (options.include_diet or options.include_workouts or options.include_images):
        raise ValueError("Select at least one data category (Diet, Workouts, or Images).")
    return ExportOptions(
        start_date=valid_start,
        end_date=valid_end,
        fmt=fmt_clean,
        include_images=bool(options.include_images),
        include_diet=bool(options.include_diet),
        include_workouts=bool(options.include_workouts),
    )


def get_all_data_bounds(store: PageStore) -> tuple[str, str] | None:
    pages = store.list_pages()
    if not pages:
        return None
    dates = [p.date for p in pages]
    return min(dates), max(dates)


def collect_export_days(store: PageStore, start_date: str, end_date: str) -> list[ExportDayData]:
    valid_start = PageStore.validate_date(start_date)
    valid_end = PageStore.validate_date(end_date)
    if valid_start > valid_end:
        raise ValueError("Start date must be on or before end date.")
    if not store.pages_dir.is_dir():
        return []

    matched_dates: list[str] = []
    for entry in store.pages_dir.iterdir():
        if not entry.is_dir():
            continue
        try:
            valid = store.validate_date(entry.name)
        except ValueError:
            continue
        if valid_start <= valid <= valid_end:
            matched_dates.append(valid)

    matched_dates.sort()
    days: list[ExportDayData] = []
    for d_str in matched_dates:
        page = store.load_page(d_str)
        summary = store.load_summary(d_str)
        photo_paths = [
            store.photo_path(d_str, fn)
            for fn in page.photos
            if store.photo_path(d_str, fn).is_file()
        ]
        if not page.text.strip() and not photo_paths and summary is None:
            continue
        days.append(
            ExportDayData(
                date=d_str,
                page=page,
                summary=summary,
                photo_paths=photo_paths,
            )
        )
    return days


def compute_export_stats(store: PageStore, start_date: str, end_date: str) -> ExportStats:
    days = collect_export_days(store, start_date, end_date)
    days_logged = len(days)
    summaries_count = sum(1 for d in days if d.summary is not None)
    unsummarized_count = days_logged - summaries_count
    photo_count = sum(len(d.photo_paths) for d in days)
    photo_bytes = 0
    for d in days:
        for p in d.photo_paths:
            try:
                photo_bytes += p.stat().st_size
            except OSError:
                pass
    return ExportStats(
        days_logged=days_logged,
        summaries_count=summaries_count,
        unsummarized_count=unsummarized_count,
        photo_count=photo_count,
        photo_bytes=photo_bytes,
    )


def _classify_coaching_item(text: str) -> tuple[bool, bool]:
    """Return (has_diet, has_workout) signals for a coaching takeaway line."""
    sanitized = re.sub(r"\bbody weight\b", "", text, flags=re.IGNORECASE)
    return bool(_DIET_KW_RE.search(sanitized)), bool(_WORKOUT_KW_RE.search(sanitized))


def _filter_snapshot_lines(
    body_lines: list[str],
    *,
    include_diet: bool,
    include_workouts: bool,
) -> list[str]:
    kept: list[str] = []
    for line in body_lines:
        stripped = line.strip()
        if not stripped:
            continue
        if _SNAPSHOT_DIET_LABEL_RE.match(stripped):
            if include_diet:
                kept.append(line)
        elif _SNAPSHOT_WORKOUT_LABEL_RE.match(stripped):
            if include_workouts:
                kept.append(line)
        else:
            kept.append(line)
    return kept


def _filter_coaching_lines(
    body_lines: list[str],
    *,
    include_diet: bool,
    include_workouts: bool,
) -> list[str]:
    items: list[str] = []
    for raw in body_lines:
        stripped = raw.strip()
        if not stripped:
            continue
        if re.search(r"\s+\d+\.\s+", stripped) and _ORDERED_LINE_RE.match(stripped):
            parts = _INLINE_NUM_SPLIT_RE.split(stripped)
            items.extend(part.strip() for part in parts if part.strip())
        else:
            items.append(stripped)

    kept: list[str] = []
    for item in items:
        has_diet, has_workout = _classify_coaching_item(item)
        if not include_diet and has_diet and not has_workout:
            continue
        if not include_workouts and has_workout and not has_diet:
            continue
        kept.append(item)

    if kept and all(_ORDERED_LINE_RE.match(item) for item in kept):
        renumbered: list[str] = []
        for idx, item in enumerate(kept, start=1):
            match = _ORDERED_LINE_RE.match(item)
            if match is not None:
                renumbered.append(f"{idx}. {match.group(1)}")
        return renumbered
    return kept


def filter_summary_markdown(
    markdown_text: str,
    *,
    include_diet: bool,
    include_workouts: bool,
) -> str:
    """Filter a day's Markdown summary according to Diet / Workouts toggles."""
    cleaned = markdown_text.strip()
    if not cleaned or (not include_diet and not include_workouts):
        return ""
    if include_diet and include_workouts:
        return cleaned

    h1_line: str | None = None
    preamble: list[str] = []
    sections: list[tuple[str, list[str]]] = []
    current_heading: str | None = None
    current_lines: list[str] = []

    for line in cleaned.splitlines():
        stripped = line.strip()
        if h1_line is None and current_heading is None and stripped.startswith("# ") and not stripped.startswith("##"):
            h1_line = stripped
            continue
        if stripped.startswith("## "):
            if current_heading is not None:
                sections.append((current_heading, current_lines))
            current_heading = stripped[3:].strip()
            current_lines = []
        elif current_heading is None:
            preamble.append(line)
        else:
            current_lines.append(line)

    if current_heading is not None:
        sections.append((current_heading, current_lines))

    kept_sections: list[tuple[str, list[str]]] = []
    for heading, body_lines in sections:
        if _DIET_SECTION_RE.search(heading):
            if include_diet:
                kept_sections.append((heading, body_lines))
        elif _WORKOUT_SECTION_RE.search(heading):
            if include_workouts:
                kept_sections.append((heading, body_lines))
        elif _SNAPSHOT_SECTION_RE.search(heading):
            filtered_lines = _filter_snapshot_lines(
                body_lines,
                include_diet=include_diet,
                include_workouts=include_workouts,
            )
            if filtered_lines:
                kept_sections.append((heading, filtered_lines))
        elif _COACHING_SECTION_RE.search(heading):
            filtered_lines = _filter_coaching_lines(
                body_lines,
                include_diet=include_diet,
                include_workouts=include_workouts,
            )
            if filtered_lines:
                kept_sections.append((heading, filtered_lines))
        else:
            if any(line.strip() for line in body_lines):
                kept_sections.append((heading, body_lines))

    preamble_text = "\n".join(preamble).strip()
    if not kept_sections and not preamble_text:
        return ""

    out_parts: list[str] = []
    if h1_line:
        out_parts.append(h1_line)
    if preamble_text:
        out_parts.append(preamble_text)
    for heading, body_lines in kept_sections:
        block = f"## {heading}\n" + "\n".join(body_lines).strip()
        out_parts.append(block.strip())
    return "\n\n".join(part for part in out_parts if part.strip()).strip()


def build_export_filename(options: ExportOptions) -> str:
    date_part = (
        options.start_date
        if options.start_date == options.end_date
        else f"{options.start_date}_to_{options.end_date}"
    )
    if options.include_diet and options.include_workouts:
        tag = ""
    elif options.include_diet:
        tag = "_diet"
    elif options.include_workouts:
        tag = "_workouts"
    else:
        tag = "_photos"
    return f"fitness-log_{date_part}{tag}.{options.fmt}"


def _format_photo_caption(filename: str) -> str:
    hhmm = photo_time_hint(filename)
    return f"{hhmm} · {filename}" if hhmm else filename


def _format_long_date_short(date_str: str) -> str:
    parsed = datetime.date.fromisoformat(date_str)
    return f"{parsed.strftime('%a, %b')} {parsed.day}, {parsed.year}"


def _format_range_human(start_date: str, end_date: str) -> str:
    if start_date == end_date:
        return _format_long_date_short(start_date)
    return f"{_format_long_date_short(start_date)} to {_format_long_date_short(end_date)}"


def _describe_filters(options: ExportOptions) -> str:
    parts = [
        f"Diet: {'Yes' if options.include_diet else 'No'}",
        f"Workouts: {'Yes' if options.include_workouts else 'No'}",
        f"Images: {'Yes' if options.include_images else 'No'}",
    ]
    return " · ".join(parts)


def _strip_leading_h1(markdown_text: str) -> tuple[str | None, str]:
    lines = markdown_text.splitlines()
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("# ") and not stripped.startswith("##"):
            title = stripped[2:].strip()
            remainder = "\n".join(lines[idx + 1 :]).strip()
            return title, remainder
        break
    return None, markdown_text.strip()


def build_export_markdown(
    days: list[ExportDayData],
    options: ExportOptions,
    *,
    body_profile: str = "",
    fitness_goal: str = "",
) -> str:
    photo_total = sum(len(d.photo_paths) for d in days) if options.include_images else 0
    lines: list[str] = [
        f"# Daily Log Export · {options.start_date} to {options.end_date}",
        "",
        f"- **Window:** {_format_range_human(options.start_date, options.end_date)} ({len(days)} day(s))",
        f"- **Filters:** {_describe_filters(options)}",
    ]
    if options.include_images:
        lines.append(f"- **Photos Included:** {photo_total}")
    if body_profile.strip():
        lines.append(f"- **Profile:** {body_profile.strip()}")
    if fitness_goal.strip():
        lines.append(f"- **Goal:** {fitness_goal.strip()}")

    include_text_data = options.include_diet or options.include_workouts
    filtered_mode = options.include_diet != options.include_workouts

    for day in days:
        if not include_text_data and not day.photo_paths:
            continue
        lines.extend(["", "---", "", f"## {_format_long_date_short(day.date)} ({day.date})"])
        if include_text_data:
            if day.summary is not None:
                filtered_md = filter_summary_markdown(
                    day.summary.markdown,
                    include_diet=options.include_diet,
                    include_workouts=options.include_workouts,
                )
                title, body = _strip_leading_h1(filtered_md)
                if title:
                    lines.extend(["", f"### {title}"])
                if body:
                    lines.extend(["", body])
                else:
                    lines.extend(["", "_No entries matching the selected Diet / Workouts filters._"])
            elif day.page.text.strip():
                if filtered_mode:
                    lines.extend(
                        [
                            "",
                            "_No AI summary saved for this day; raw uncategorized log shown below:_",
                        ]
                    )
                else:
                    lines.extend(["", "_Raw daily notes (no AI summary generated yet):_"])
                lines.extend(["", day.page.text.strip()])
            else:
                lines.extend(["", "_No written notes for this day._"])

        if options.include_images and day.photo_paths:
            lines.extend(["", "### Photos"])
            for p in day.photo_paths:
                lines.append(f"- {_format_photo_caption(p.name)}")

    return "\n".join(lines).strip() + "\n"


def _render_md_fragment_to_html(markdown_text: str) -> str:
    h1_style = "font-size:18px;margin:10px 0 8px 0;color:#161b22;line-height:1.3;"
    h2_style = (
        "font-size:15px;margin:16px 0 6px 0;color:#2d5a4c;"
        "border-bottom:1px solid #edf0f4;padding-bottom:3px;"
    )
    h3_style = "font-size:14px;margin:12px 0 4px 0;color:#364152;"
    ul_style = "margin:6px 0 10px 0;padding-left:20px;"
    ol_style = "margin:6px 0 10px 0;padding-left:22px;"
    li_style = "margin:3px 0;"
    p_style = "margin:6px 0;"
    table_style = "width:100%;border-collapse:collapse;margin:8px 0 12px 0;font-size:13px;"
    th_style = (
        "background:#f0f5f3;color:#23463b;text-align:left;"
        "padding:7px 9px;border:1px solid #dfe5ea;font-weight:600;"
    )
    td_style = "padding:7px 9px;border:1px solid #e6ebf0;vertical-align:top;"

    parts: list[str] = []
    list_tag: str | None = None
    para_lines: list[str] = []

    def _flush_para() -> None:
        if para_lines:
            parts.append(f'<p style="{p_style}">{_format_inline_md(" ".join(para_lines))}</p>')
            para_lines.clear()

    def _close_list() -> None:
        nonlocal list_tag
        if list_tag is not None:
            parts.append(f"</{list_tag}>")
            list_tag = None

    def _ensure_list(tag: str) -> None:
        nonlocal list_tag
        if list_tag == tag:
            return
        _close_list()
        parts.append(f'<{tag} style="{ol_style if tag == "ol" else ul_style}">')
        list_tag = tag

    lines = markdown_text.splitlines()
    idx = 0
    while idx < len(lines):
        line = lines[idx].strip()
        if not line:
            _flush_para()
            _close_list()
            idx += 1
            continue

        if line in ("---", "***", "___"):
            _flush_para()
            _close_list()
            parts.append('<hr style="border:none;border-top:1px solid #e2e6ec;margin:12px 0;">')
            idx += 1
            continue

        if "|" in line and idx + 1 < len(lines) and _is_table_separator(lines[idx + 1]):
            _flush_para()
            _close_list()
            headers = _split_table_row(line)
            idx += 2
            rows: list[list[str]] = []
            while idx < len(lines):
                row_line = lines[idx].strip()
                if (
                    not row_line
                    or "|" not in row_line
                    or row_line.startswith("#")
                    or row_line.startswith("- ")
                    or row_line.startswith("* ")
                    or _ORDERED_LINE_RE.match(row_line) is not None
                ):
                    break
                cells = _split_table_row(row_line)
                if len(cells) < len(headers):
                    cells.extend([""] * (len(headers) - len(cells)))
                rows.append(cells[: len(headers)])
                idx += 1
            th_html = "".join(f'<th style="{th_style}">{_format_inline_md(h)}</th>' for h in headers)
            tr_html = "".join(
                "<tr>" + "".join(f'<td style="{td_style}">{_format_inline_md(c)}</td>' for c in row) + "</tr>"
                for row in rows
            )
            parts.append(
                f'<table style="{table_style}"><thead><tr>{th_html}</tr></thead>'
                f"<tbody>{tr_html}</tbody></table>"
            )
            continue

        ol_match = _ORDERED_LINE_RE.match(line)
        if line.startswith("### "):
            _flush_para()
            _close_list()
            parts.append(f'<h3 style="{h3_style}">{_format_inline_md(line[4:].strip())}</h3>')
        elif line.startswith("## "):
            _flush_para()
            _close_list()
            parts.append(f'<h2 style="{h2_style}">{_format_inline_md(line[3:].strip())}</h2>')
        elif line.startswith("# "):
            _flush_para()
            _close_list()
            parts.append(f'<h1 style="{h1_style}">{_format_inline_md(line[2:].strip())}</h1>')
        elif line.startswith("- ") or line.startswith("* "):
            _flush_para()
            _ensure_list("ul")
            parts.append(f'<li style="{li_style}">{_format_inline_md(line[2:].strip())}</li>')
        elif ol_match is not None:
            _flush_para()
            _ensure_list("ol")
            parts.append(f'<li style="{li_style}">{_format_inline_md(ol_match.group(1).strip())}</li>')
        else:
            _close_list()
            para_lines.append(line)
        idx += 1

    _flush_para()
    _close_list()
    return "\n".join(parts)


def build_export_html(
    days: list[ExportDayData],
    options: ExportOptions,
    *,
    body_profile: str = "",
    fitness_goal: str = "",
) -> str:
    include_text_data = options.include_diet or options.include_workouts
    filtered_mode = options.include_diet != options.include_workouts
    photo_total = sum(len(d.photo_paths) for d in days) if options.include_images else 0

    meta_parts = [
        _format_range_human(options.start_date, options.end_date),
        f"{len(days)} day(s)",
        _describe_filters(options),
    ]
    if options.include_images:
        meta_parts.append(f"{photo_total} photo(s)")
    safe_badge = html.escape("Daily Log Export", quote=True)
    safe_title = html.escape(f"{options.start_date} to {options.end_date}", quote=True)

    sections: list[str] = [
        '<div style="background:#23463b;color:#ffffff;border-radius:10px;padding:18px 20px;margin-bottom:16px;">',
        '<div style="font-size:20px;font-weight:700;margin-bottom:4px;">Daily Log Export</div>',
        f'<div style="font-size:13px;color:#dcebe4;">{html.escape(" · ".join(meta_parts))}</div>',
        "</div>",
    ]
    if (body_profile.strip() or fitness_goal.strip()) and include_text_data:
        sections.append(
            '<div style="background:#f0f5f3;border:1px solid #dfe5ea;border-radius:8px;padding:12px 14px;margin-bottom:16px;font-size:13px;">'
        )
        if body_profile.strip():
            sections.append(f"<div><strong>Profile:</strong> {html.escape(body_profile.strip())}</div>")
        if fitness_goal.strip():
            sections.append(f"<div><strong>Goal:</strong> {html.escape(fitness_goal.strip())}</div>")
        sections.append("</div>")

    for day in days:
        if not include_text_data and not day.photo_paths:
            continue
        day_label = html.escape(f"{_format_long_date_short(day.date)} ({day.date})")
        mode_tag = "Summary" if day.summary is not None else "Raw Notes"
        sections.append(
            '<div style="border:1px solid #e2e6ec;border-radius:10px;padding:16px 18px;margin-bottom:18px;">'
        )
        sections.append(
            '<div style="background:#f0f5f3;border-left:4px solid #2d5a4c;padding:8px 12px;'
            'margin-bottom:10px;display:flex;justify-content:space-between;align-items:center;">'
            f'<span style="font-weight:700;color:#23463b;">{day_label}</span>'
            f'<span style="font-size:12px;color:#647082;">{html.escape(mode_tag)}</span>'
            "</div>"
        )
        if include_text_data:
            if day.summary is not None:
                filtered_md = filter_summary_markdown(
                    day.summary.markdown,
                    include_diet=options.include_diet,
                    include_workouts=options.include_workouts,
                )
                if filtered_md.strip():
                    sections.append(_render_md_fragment_to_html(filtered_md))
                else:
                    sections.append(
                        '<p style="color:#647082;font-style:italic;">No entries matching the selected filters.</p>'
                    )
            elif day.page.text.strip():
                if filtered_mode:
                    sections.append(
                        '<p style="font-size:12px;color:#647082;font-style:italic;">'
                        "No AI summary saved for this day; raw uncategorized log shown below:</p>"
                    )
                else:
                    sections.append(
                        '<p style="font-size:12px;color:#647082;font-style:italic;">'
                        "Raw daily notes (no AI summary generated yet):</p>"
                    )
                sections.append(
                    f'<pre style="white-space:pre-wrap;font-family:inherit;background:#fafbfd;'
                    f'border:1px solid #e6ebf0;border-radius:6px;padding:10px;">'
                    f"{html.escape(day.page.text.strip())}</pre>"
                )
            else:
                sections.append('<p style="color:#647082;font-style:italic;">No written notes for this day.</p>')

        if options.include_images and day.photo_paths:
            sections.append(
                '<h2 style="font-size:15px;margin:14px 0 8px 0;color:#2d5a4c;'
                'border-bottom:1px solid #edf0f4;padding-bottom:3px;">Photos</h2>'
            )
            sections.append('<div style="display:flex;flex-wrap:wrap;gap:12px;">')
            for p in day.photo_paths:
                rel_src = html.escape(f"days/{day.date}/photos/{p.name}", quote=True)
                cap = html.escape(_format_photo_caption(p.name))
                sections.append(
                    '<div style="width:260px;">'
                    f'<img src="{rel_src}" alt="{cap}" style="width:100%;border-radius:8px;border:1px solid #e2e6ec;">'
                    f'<div style="font-size:11px;color:#647082;margin-top:3px;">{cap}</div>'
                    "</div>"
                )
            sections.append("</div>")
        sections.append("</div>")

    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n<head>\n  <meta charset="utf-8">\n'
        f"  <title>{safe_badge} — {safe_title}</title>\n</head>\n"
        '<body style="margin:0;padding:20px;background:#f5f7f9;color:#1f242d;'
        "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;line-height:1.55;\">\n"
        '  <div style="max-width:720px;margin:0 auto;background:#ffffff;border:1px solid #e2e6ec;'
        'border-radius:12px;padding:24px;">\n'
        + "\n".join(sections)
        + "\n  </div>\n</body>\n</html>\n"
    )


def build_export_pdf(
    days: list[ExportDayData],
    options: ExportOptions,
    *,
    body_profile: str = "",
    fitness_goal: str = "",
) -> bytes:
    doc = PdfDocument()
    include_text_data = options.include_diet or options.include_workouts
    filtered_mode = options.include_diet != options.include_workouts
    photo_total = sum(len(d.photo_paths) for d in days) if options.include_images else 0

    subtitle = f"{_format_range_human(options.start_date, options.end_date)} · {len(days)} day(s)"
    meta_parts = [_describe_filters(options)]
    if options.include_images:
        meta_parts.append(f"{photo_total} photo(s)")
    doc.draw_banner("Daily Log Export", subtitle, " · ".join(meta_parts))

    if include_text_data and (body_profile.strip() or fitness_goal.strip()):
        info_lines: list[str] = []
        if body_profile.strip():
            info_lines.append(f"**Profile:** {body_profile.strip()}")
        if fitness_goal.strip():
            info_lines.append(f"**Goal:** {fitness_goal.strip()}")
        doc.draw_info_box("Profile & Targets", info_lines)

    for day in days:
        if not include_text_data and not day.photo_paths:
            continue
        badge = ""
        if include_text_data:
            badge = "Summary" if day.summary is not None else "Raw Notes"
            if options.include_images and day.photo_paths:
                badge = f"{badge} · {len(day.photo_paths)} photo(s)"
        elif options.include_images:
            badge = f"{len(day.photo_paths)} photo(s)"
        doc.draw_day_header(_format_long_date_short(day.date), badge=badge)

        if include_text_data:
            if day.summary is not None:
                filtered_md = filter_summary_markdown(
                    day.summary.markdown,
                    include_diet=options.include_diet,
                    include_workouts=options.include_workouts,
                )
                if filtered_md.strip():
                    doc.draw_markdown(filtered_md)
                else:
                    doc.draw_paragraph("No entries matching the selected Diet / Workouts filters.", muted=True)
            elif day.page.text.strip():
                if filtered_mode:
                    doc.draw_paragraph(
                        "No AI summary saved for this day; raw uncategorized log shown below:",
                        font_size=8.5,
                        muted=True,
                    )
                else:
                    doc.draw_paragraph(
                        "Raw daily notes (no AI summary generated yet):",
                        font_size=8.5,
                        muted=True,
                    )
                for line in day.page.text.strip().splitlines():
                    if line.strip():
                        doc.draw_paragraph(line.strip())
            else:
                doc.draw_paragraph("No written notes for this day.", muted=True)

        if options.include_images and day.photo_paths:
            if include_text_data:
                doc.draw_heading(2, "Photos")
            doc.draw_photo_grid([(p, _format_photo_caption(p.name)) for p in day.photo_paths])

        doc.add_spacer(6.0)

    footer_left = f"Daily Log Export · {options.start_date} to {options.end_date}"
    return doc.build(footer_left=footer_left, title=f"Daily Log Export ({options.start_date} to {options.end_date})")


def build_export_zip(
    days: list[ExportDayData],
    options: ExportOptions,
    *,
    body_profile: str = "",
    fitness_goal: str = "",
) -> bytes:
    include_text_data = options.include_diet or options.include_workouts
    filtered_mode = options.include_diet != options.include_workouts
    photo_total = sum(len(d.photo_paths) for d in days) if options.include_images else 0

    manifest = {
        "app": "Daily Log",
        "exported_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "start_date": options.start_date,
        "end_date": options.end_date,
        "format": "zip",
        "filters": {
            "include_diet": options.include_diet,
            "include_workouts": options.include_workouts,
            "include_images": options.include_images,
        },
        "days_count": len(days),
        "photos_count": photo_total,
        "days": [d.date for d in days],
    }
    report_md = build_export_markdown(days, options, body_profile=body_profile, fitness_goal=fitness_goal)
    report_html = build_export_html(days, options, body_profile=body_profile, fitness_goal=fitness_goal)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
        zf.writestr("report.md", report_md)
        zf.writestr("report.html", report_html)

        for day in days:
            if not include_text_data and not day.photo_paths:
                continue
            day_prefix = f"days/{day.date}"
            if include_text_data and day.summary is not None:
                filtered_md = filter_summary_markdown(
                    day.summary.markdown,
                    include_diet=options.include_diet,
                    include_workouts=options.include_workouts,
                )
                if filtered_md.strip():
                    zf.writestr(f"{day_prefix}/summary.md", filtered_md + "\n")

            if options.include_diet and options.include_workouts:
                if day.page.text.strip():
                    zf.writestr(f"{day_prefix}/notes.txt", day.page.text.strip() + "\n")
                zf.writestr(
                    f"{day_prefix}/page.json",
                    json.dumps(asdict(day.page), indent=2, ensure_ascii=False) + "\n",
                )
            elif filtered_mode and day.summary is None and day.page.text.strip():
                zf.writestr(
                    f"{day_prefix}/notes.txt",
                    "# Note: No AI summary generated for this day; raw uncategorized log follows.\n\n"
                    + day.page.text.strip()
                    + "\n",
                )

            if options.include_images:
                for p in day.photo_paths:
                    zf.writestr(
                        f"{day_prefix}/photos/{p.name}",
                        p.read_bytes(),
                        compress_type=zipfile.ZIP_STORED,
                    )

    return buf.getvalue()


def build_export(
    store: PageStore,
    options: ExportOptions,
    *,
    body_profile: str = "",
    fitness_goal: str = "",
) -> ExportResult:
    valid_opts = validate_export_options(options)
    days = collect_export_days(store, valid_opts.start_date, valid_opts.end_date)
    if not days:
        raise ValueError("No logs found in the selected date range.")

    photos_count = sum(len(d.photo_paths) for d in days) if valid_opts.include_images else 0
    if not valid_opts.include_diet and not valid_opts.include_workouts and photos_count == 0:
        raise ValueError("No photos found in the selected date range.")

    filename = build_export_filename(valid_opts)
    if valid_opts.fmt == "pdf":
        data = build_export_pdf(
            days,
            valid_opts,
            body_profile=body_profile,
            fitness_goal=fitness_goal,
        )
        mime_type = "application/pdf"
    else:
        data = build_export_zip(
            days,
            valid_opts,
            body_profile=body_profile,
            fitness_goal=fitness_goal,
        )
        mime_type = "application/zip"

    return ExportResult(
        filename=filename,
        mime_type=mime_type,
        data=data,
        days_exported=len(days),
        photos_exported=photos_count,
    )
