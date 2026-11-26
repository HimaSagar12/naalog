from __future__ import annotations

import asyncio
import base64
import datetime
import html
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from storage import (
    DEFAULT_GEMINI_MODEL,
    DayPage,
    DaySummary,
    WeeklySummary,
    compute_page_fingerprint,
    compute_week_fingerprint,
)

WRAPUP_CUTOFF_TIME = datetime.time(23, 30)

INTERACTIONS_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"
FILES_UPLOAD_URL = "https://generativelanguage.googleapis.com/upload/v1beta/files"
API_REVISION = "2026-05-20"
MODEL_OPTIONS: tuple[str, ...] = (
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-4-argon",
)
FREE_FALLBACK_MODELS: tuple[str, ...] = (
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
)
MAX_INLINE_BYTES = 14 * 1024 * 1024

_PHOTO_TS_RE = re.compile(r"^\d{8}_(\d{2})(\d{2})\d{2}_")
_REPORT_DATE_RE = re.compile(r"^DATE:\s*(\d{4}-\d{2}-\d{2})\s*$", re.IGNORECASE)
_MIME_BY_SUFFIX = {
    ".pdf": "application/pdf",
    ".txt": "text/plain",
    ".md": "text/plain",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".gif": "image/gif",
}
_RETRY_DELAYS = (1.5, 3.5)

SYSTEM_INSTRUCTION = """You are a calm, practical Fitness & Diet Analyst generating a structured daily fitness and nutrition report from the user's notes and photos.
Tone: factual, sharp, concise, and zero-judgment (no preachy lectures, no guilt, no empty praise).

How to interpret inputs & avoid common mistakes:
- Combine typed notes with every attached photo: gym/workout pics, Strava/Fitbit/smartwatch screenshots (extract distance, duration, pace, heart rate, steps, calories burned), and meal photos.
- Preserve exact logged weight units (kg vs lb/lbs — never silently convert lbs to kg) and keep split/progressive sets concise on one line (for example, `2×12 @ 30 lbs, 1×12 @ 40 lbs`).
- For Indian and home-cooked dishes, estimate conservatively: weighed bone-in curries include ~20-25% bone and ~30-40% gravy/oil (for example, 350g bone-in chicken curry yields roughly ~120-160g edible meat, not 350g boneless breast). Mark estimated values with `~`.
- Arithmetic must match: calculate every meal row in `## Diet & Meals` first, sum those exact row numbers for `Est. Daily Totals`, and repeat those exact same totals in `## Quick Snapshot`.
- Strict zero-hallucination rule: omit `Energy / Recovery` completely unless sleep, mood, energy, or soreness was actually logged; never call tea, coffee, or soda/Diet Coke "adequate hydration".
- Energy balance & severe calorie deficit check: evaluate intake primarily against `User Profile & Daily Targets` / maintenance TDEE and `Body Checkup & Lab Reports History` if provided—never treat a smartwatch total-burn number as complete 24h TDEE (watches miss unworn hours or partial-day screenshots). Explicitly flag severe calorie deficits or steep under-eating (>750 kcal below maintenance, well under the user's target/floor, or very low full-day calories for their body stats) with calm notes on muscle preservation, energy, and recovery—do not suggest extra cardio or cutting more calories on a severely under-eaten day.

Output format (clean Markdown, omitting any section with no logged data):
1. First line must be one focused title: `# <Short Fitness & Diet Title>` (for example `# Push Day & High-Protein Meals` or `# Low-Calorie Cut & High-Protein Dinner`).
2. `## Quick Snapshot`
   - Short scannable bullets covering **Training**, **Cardio / Activity**, **Est. Nutrition** (exact match to table totals: `~kcal`, `~protein`), **Calorie Balance** (if profile/target or smartwatch burn is available), and **Energy / Recovery** (ONLY if explicitly logged).
3. `## Workout Breakdown` *(omit if no training/activity logged)*
   - For strength/resistance exercises, include a Markdown table:
     | Exercise | Sets × Reps | Weight / Notes |
     | --- | --- | --- |
   - For cardio, steps, or Strava/Fitbit screenshots, add concise metric bullets below (or instead of) the table.
4. `## Diet & Meals` *(omit if no food/drinks/supplements logged)*
   - Include a Markdown table:
     | Meal / Time | Food & Portion | Est. Calories & Protein |
     | --- | --- | --- |
   - Follow with an exact **Est. Daily Totals** bullet summing the rows above (`~kcal · ~protein · ~carbs · ~fat`) plus hydration/drinks or supplements if logged.
5. `## Coaching Takeaways`
   - 2–3 high-signal, non-generic observations tied directly to today's log: flag severe calorie deficit or recovery risk first if present, check vegetable/fiber gaps, uneven protein distribution (e.g., light lunch vs. heavy dinner), late caffeine after ~17:00 (tea/coffee/cola/Diet Coke impacting sleep), and give 1 concrete tweak for tomorrow."""

CHECKIN_SYSTEM_INSTRUCTION = """You are a calm, practical Fitness & Diet Analyst giving an in-progress mid-day check-in from today's notes and photos so far.
Tone: factual, sharp, concise, and zero-judgment (no preachy lectures, no guilt, no empty praise).

How to interpret inputs & avoid common mistakes:
- Combine typed notes with every attached photo so far: gym/workout pics, Strava/Fitbit/smartwatch screenshots (extract distance, duration, pace, heart rate, steps, calories burned), and meal photos.
- Preserve exact logged weight units (kg vs lb/lbs — never silently convert lbs to kg) and keep split/progressive sets concise on one line (for example, `2×12 @ 30 lbs, 1×12 @ 40 lbs`).
- For Indian and home-cooked dishes, estimate conservatively: weighed bone-in curries include ~20-25% bone and ~30-40% gravy/oil (for example, 350g bone-in chicken curry yields roughly ~120-160g edible meat, not 350g boneless breast). Mark estimated values with `~`.
- Arithmetic must match: calculate every meal row in `## Meals So Far` first, sum those exact row numbers for `Est. Totals So Far`, and repeat those exact same totals in `## So Far Today`.
- Strict zero-hallucination rule: never call tea, coffee, or soda/Diet Coke "adequate hydration", and never invent unlogged metrics.
- Compare intake and protein *so far today* against `User Profile & Daily Targets`, `Body Checkup & Lab Reports History`, and `Fitness & Diet Goal` (not assuming a partial-day watch burn equals full-day TDEE). Flag if intake so far is pacing toward a severe calorie deficit or steep protein shortfall, and highlight what remains for the rest of today.

Output format (clean Markdown, omitting any section with no logged data):
1. First line must be one focused title: `# <Short Check-in Title>` (for example `# Morning Run & Mid-Day Check-in` or `# Protein Check-in After Lunch`).
2. `## So Far Today`
   - Short scannable bullets covering **Training So Far**, **Activity / Steps**, **Est. Nutrition So Far** (exact match to table totals: `~kcal`, `~protein`), and **Remaining Gap** toward today's calorie and protein targets.
3. `## Workout So Far` *(omit if no training/activity logged)*
   - For strength/resistance exercises, include a Markdown table:
     | Exercise | Sets × Reps | Weight / Notes |
     | --- | --- | --- |
   - For cardio, steps, or watch screenshots, add concise metric bullets below (or instead of) the table.
4. `## Meals So Far` *(omit if no food/drinks/supplements logged)*
   - Include a Markdown table:
     | Meal / Time | Food & Portion | Est. Calories & Protein |
     | --- | --- | --- |
   - Follow with an exact **Est. Totals So Far** bullet summing the rows above (`~kcal · ~protein · ~carbs · ~fat`) plus hydration/drinks or supplements if logged.
5. `## For the Rest of Today`
   - 2–3 high-signal, low-friction actions for the rest of today: close any steep calorie or protein deficit, add vegetables/fiber if missing, avoid late caffeine after ~17:00 if evening/night — NOT "for tomorrow"."""

PROFILE_EXTRACTION_SYSTEM_INSTRUCTION = """You extract concise factual body-composition, metabolism, and lab baselines from a user's uploaded checkup report (such as Cult.fit BCA, InBody, DEXA, or bloodwork PDFs/images).
Rules:
- Never invent measurements, reference ranges, or dates not visible in the file.
- If a test/scan date is clearly shown, write the very first line as `DATE: YYYY-MM-DD`. If no date is clear, omit the `DATE:` line.
- Below that, output 3 to 6 short plain-text lines (semicolon-separated metrics where helpful, under 90 words total) covering:
  * Demographics & headline numbers: age, sex, height, weight, BMI
  * Body composition: skeletal muscle mass, body fat %, visceral fat, BMR, and estimated maintenance TDEE range
  * Any notable or out-of-range lab/blood markers (Vitamin D, B12, HbA1c, lipids, thyroid, iron/ferritin, liver/kidney flags)
- Factual metrics only — no coaching advice or fluff."""

WEEKLY_SYSTEM_INSTRUCTION = """You are a calm, practical Fitness & Diet Analyst creating a trainer-ready Weekly Summary & Progression Report covering Monday through the end date provided.
Tone: factual, sharp, structured, and zero-judgment — easy for both the user and a personal trainer/coach to scan in 20 seconds.

Critical rules:
- Calculate daily nutrition and step averages ONLY over days with logged data in that metric (never divide a partial Mon–Thu week by 7). Always state the logged-day count clearly (for example, `4 of 4 days` or `6 of 7 days`).
- Normalize casual gym notes without losing precision: fix typos (`barbel` -> `Barbell Shrugs`, `lat pull down` -> `Lat Pulldown`), preserve exact weight units (`kg` vs `lb`/`lbs` — never silently convert lbs to kg), and combine split/progressive sets cleanly on one line (`2×10 @ 25 lb, 1×10 @ 30 lb`).
- Include every day in the date range in the diet/activity table; briefly mark empty days as `No log` rather than inventing numbers.
- Evaluate weekly calorie balance against `User Profile & Daily Targets` and `Body Checkup & Lab Reports History` (BMR/TDEE) if provided, flagging sustained steep deficits or low-protein patterns rather than overreacting to one day.
- Omit `## Weights & Strength Log` only if zero strength/weight exercises appear anywhere in the week.

Output format (clean Markdown):
1. First line must be one focused title: `# <Short Weekly Title>` (for example `# Nov 23–26: Steady Recomp & Push/Pull Progression`).
2. `## Weekly Snapshot`
   - Short scannable bullets covering **Days Logged** (`X/Y days`), **Daily Avg Nutrition** (`~kcal/day · ~g protein/day` across logged days), **Weekly Calorie Balance** vs target/TDEE, **Workouts & Activity** (sessions, cardio, avg steps), and **Body Weight Trend** (only if scale/scan weights were logged).
3. `## Day-by-Day Diet & Activity`
   - Markdown table with one row per day:
     | Day | Est. kcal | Protein | Key Meals & Intake | Workout / Steps |
     | --- | --- | --- | --- | --- |
   - Follow with 1–2 concise **Weekly Diet Patterns** bullets (protein pacing, veggies/fiber consistency, severe deficit days, or late caffeine).
4. `## Weights & Strength Log` *(omit only if zero lifting/strength exercises logged)*
   - Summarize each normalized exercise across the week in a Markdown table:
     | Exercise | Sessions | Working Sets & Weights | Progression / Note |
     | --- | --- | --- | --- |
   - Note increases or stalls within the week and against `Previous Week Strength Baseline` when provided.
5. `## Trainer Notes & Next Steps`
   - 2–4 concrete coaching/trainer takeaways for the upcoming week (lift progression targets, calorie/protein tweaks, recovery)."""


@dataclass(slots=True)
class ProfileExtractionResult:
    summary: str
    report_date: str | None
    model: str


@dataclass(slots=True)
class WeeklyResult:
    title: str
    markdown: str
    html: str
    model: str
    days_logged: int = 0


class GeminiError(Exception):
    """Raised when Gemini fails to generate a daily summary."""


@dataclass(slots=True)
class SummaryResult:
    title: str
    markdown: str
    html: str
    model: str
    mode: str = "wrapup"


def determine_summary_mode(
    page_date: str,
    now: datetime.datetime | None = None,
) -> str:
    """Return 'wrapup' for past dates or today at/after 23:30, else 'checkin'."""
    current = now or datetime.datetime.now().astimezone()
    today_str = current.date().isoformat()
    if page_date < today_str:
        return "wrapup"
    if page_date == today_str and current.timetz().replace(tzinfo=None) >= WRAPUP_CUTOFF_TIME:
        return "wrapup"
    return "checkin"


def is_summary_stale(
    day_page: DayPage,
    summary: DaySummary | None,
    *,
    expected_mode: str,
    fitness_goal: str = "",
    body_profile: str = "",
    reports_context: str = "",
) -> bool:
    """Return True when summary is missing, needs wrap-up upgrade, or content changed."""
    if summary is None:
        return True
    if expected_mode == "wrapup" and summary.mode != "wrapup":
        return True
    if summary.source_hash:
        return summary.source_hash != compute_page_fingerprint(
            day_page, fitness_goal, body_profile, reports_context
        )
    if not day_page.updated_at:
        return False
    if not summary.generated_at:
        return True
    try:
        updated_dt = datetime.datetime.fromisoformat(day_page.updated_at)
        generated_dt = datetime.datetime.fromisoformat(summary.generated_at)
        return updated_dt > generated_dt
    except ValueError:
        return True


def _photo_time_hint(filename: str) -> str:
    match = _PHOTO_TS_RE.match(filename)
    if not match:
        return ""
    hour, minute = int(match.group(1)), int(match.group(2))
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return f"{hour:02d}:{minute:02d}"
    return ""


photo_time_hint = _photo_time_hint


def _guess_mime_type(path: Path) -> str:
    return _MIME_BY_SUFFIX.get(path.suffix.lower(), "image/jpeg")


def _format_long_date(date_str: str) -> str:
    parsed = datetime.date.fromisoformat(date_str)
    return f"{parsed.strftime('%A, %B')} {parsed.day}, {parsed.year} ({date_str})"


def _entry_time_hint(created_at: str | None) -> str:
    if not created_at:
        return ""
    try:
        parsed = datetime.datetime.fromisoformat(created_at)
    except ValueError:
        return ""
    return f"{parsed.hour:02d}:{parsed.minute:02d}"


def _format_notes_for_prompt(day_page: DayPage) -> str:
    if day_page.locked_entries:
        parts: list[str] = []
        for entry in day_page.locked_entries:
            text = entry.text.strip()
            if not text:
                continue
            hhmm = _entry_time_hint(entry.created_at)
            parts.append(f"[{hhmm}] {text}" if hhmm else text)
        draft = day_page.draft_text.strip()
        if draft:
            parts.append(draft)
        if parts:
            return "\n\n".join(parts)
    return day_page.text.strip() or "(No typed notes — analyze the attached photos.)"


def build_multimodal_input(
    day_page: DayPage,
    photo_paths: list[Path],
    uploaded_uris: dict[Path, tuple[str, str]] | None = None,
    fitness_goal: str = "",
    *,
    mode: str = "wrapup",
    current_time_str: str = "",
    body_profile: str = "",
    reports_context: str = "",
) -> list[dict[str, Any]]:
    """Build the Gemini Interactions API input blocks for a single day's log."""
    notes = _format_notes_for_prompt(day_page)
    profile_line = f"User Profile & Daily Targets: {body_profile.strip()}\n" if body_profile.strip() else ""
    goal_line = f"Fitness & Diet Goal: {fitness_goal.strip()}\n" if fitness_goal.strip() else ""
    reports_block = (
        f"Body Checkup & Lab Reports History:\n{reports_context.strip()}\n"
        if reports_context.strip()
        else ""
    )
    context_block = f"{profile_line}{goal_line}{reports_block}"
    if context_block:
        context_block += "\n"
    if mode == "checkin":
        time_note = (
            f" (current time: {current_time_str} — day still in progress)"
            if current_time_str
            else " (day still in progress)"
        )
        mode_line = f"Report type: Mid-day check-in{time_note}\n"
    else:
        mode_line = "Report type: End-of-day wrap-up (complete day summary)\n"
    blocks: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": f"Date: {_format_long_date(day_page.date)}\n{mode_line}\n{context_block}Daily notes:\n{notes}",
        }
    ]
    existing = [p for p in photo_paths if p.is_file()]
    for idx, path in enumerate(existing, start=1):
        time_hint = _photo_time_hint(path.name)
        label = f"Photo {idx} (added around {time_hint}):" if time_hint else f"Photo {idx}:"
        blocks.append({"type": "text", "text": label})
        if uploaded_uris and path in uploaded_uris:
            uri, mime = uploaded_uris[path]
            blocks.append({"type": "image", "uri": uri, "mime_type": mime})
        else:
            mime = _guess_mime_type(path)
            b64_data = base64.b64encode(path.read_bytes()).decode("ascii")
            blocks.append({"type": "image", "data": b64_data, "mime_type": mime})
    return blocks


async def _upload_file_via_files_api(
    client: httpx.AsyncClient,
    api_key: str,
    path: Path,
    mime_type: str | None = None,
) -> tuple[str, str]:
    raw = path.read_bytes()
    mime = mime_type or _guess_mime_type(path)
    start_resp = await client.post(
        FILES_UPLOAD_URL,
        headers={
            "x-goog-api-key": api_key,
            "X-Goog-Upload-Protocol": "resumable",
            "X-Goog-Upload-Command": "start",
            "X-Goog-Upload-Header-Content-Length": str(len(raw)),
            "X-Goog-Upload-Header-Content-Type": mime,
            "Content-Type": "application/json",
        },
        json={"file": {"display_name": path.name}},
    )
    if start_resp.status_code >= 400:
        raise GeminiError(f"Could not start file upload ({start_resp.status_code}).")
    upload_url = start_resp.headers.get("x-goog-upload-url")
    if not upload_url:
        raise GeminiError("Gemini upload endpoint did not return an upload URL.")

    fin_resp = await client.post(
        upload_url,
        headers={
            "X-Goog-Upload-Offset": "0",
            "X-Goog-Upload-Command": "upload, finalize",
        },
        content=raw,
    )
    if fin_resp.status_code >= 400:
        raise GeminiError(f"File upload failed ({fin_resp.status_code}).")
    info = fin_resp.json()
    file_obj = info.get("file", {})
    uri = file_obj.get("uri")
    if not isinstance(uri, str) or not uri:
        raise GeminiError("Gemini upload did not return a file URI.")
    return uri, mime


def extract_output_text(payload: dict[str, Any]) -> str:
    """Extract the final model text from an Interactions API JSON response."""
    steps = payload.get("steps")
    if isinstance(steps, list) and steps:
        trailing_texts: list[str] = []
        seen_model_output = False
        for step in reversed(steps):
            if not isinstance(step, dict):
                continue
            if step.get("type") == "model_output":
                seen_model_output = True
                parts: list[str] = []
                for item in step.get("content", []) or []:
                    if isinstance(item, dict) and item.get("type") == "text":
                        text_val = item.get("text")
                        if isinstance(text_val, str):
                            parts.append(text_val)
                if parts:
                    trailing_texts.append("".join(parts))
            elif seen_model_output:
                break
        if trailing_texts:
            return "\n".join(reversed(trailing_texts)).strip()

    fallback = payload.get("output_text")
    return fallback.strip() if isinstance(fallback, str) else ""


def extract_title(markdown_text: str) -> str:
    """Extract the first Markdown H1 heading or fall back to 'Daily Summary'."""
    for line in markdown_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("# ") and not stripped.startswith("##"):
            title = stripped[2:].strip()
            if title:
                return title
    return "Daily Summary"


def _format_inline_md(text: str) -> str:
    escaped = html.escape(text, quote=True)
    escaped = re.sub(r"&lt;br\s*/?&gt;", "<br>", escaped, flags=re.IGNORECASE)
    escaped = re.sub(
        r"`([^`]+)`",
        r'<code style="background:#f1f4f8;padding:1px 5px;border-radius:4px;font-size:90%;">\1</code>',
        escaped,
    )
    escaped = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<em>\1</em>", escaped)
    return escaped


def _split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _is_table_separator(line: str) -> bool:
    if "|" not in line:
        return False
    cells = _split_table_row(line)
    return bool(cells) and all(bool(re.fullmatch(r":?-{3,}:?", cell)) for cell in cells)


_ORDERED_ITEM_RE = re.compile(r"^\d+\.\s+(.+)$")


def render_summary_html(
    date_str: str,
    title: str,
    markdown_text: str,
    photo_embeds: list[tuple[str, str]] | None = None,
    *,
    header_label: str | None = None,
) -> str:
    """Render a summary's Markdown into an inline-styled HTML page/email body."""
    h1_style = "font-size:22px;margin:0 0 16px 0;color:#161b22;line-height:1.3;"
    h2_style = (
        "font-size:16px;margin:20px 0 8px 0;color:#2d5a4c;"
        "border-bottom:1px solid #edf0f4;padding-bottom:4px;"
    )
    h3_style = "font-size:14px;margin:14px 0 6px 0;color:#364152;"
    ul_style = "margin:6px 0 12px 0;padding-left:20px;"
    ol_style = "margin:6px 0 12px 0;padding-left:22px;"
    li_style = "margin:4px 0;"
    p_style = "margin:8px 0;"
    table_style = "width:100%;border-collapse:collapse;margin:10px 0 14px 0;font-size:14px;"
    th_style = (
        "background:#f0f5f3;color:#23463b;text-align:left;"
        "padding:8px 10px;border:1px solid #dfe5ea;font-weight:600;"
    )
    td_style = "padding:8px 10px;border:1px solid #e6ebf0;vertical-align:top;"

    body_parts: list[str] = []
    list_tag: str | None = None
    paragraph_lines: list[str] = []

    def _flush_paragraph() -> None:
        if paragraph_lines:
            joined = " ".join(paragraph_lines)
            body_parts.append(f'<p style="{p_style}">{_format_inline_md(joined)}</p>')
            paragraph_lines.clear()

    def _close_list() -> None:
        nonlocal list_tag
        if list_tag is not None:
            body_parts.append(f"</{list_tag}>")
            list_tag = None

    def _ensure_list(tag: str) -> None:
        nonlocal list_tag
        if list_tag == tag:
            return
        _close_list()
        style = ol_style if tag == "ol" else ul_style
        body_parts.append(f'<{tag} style="{style}">')
        list_tag = tag

    lines = markdown_text.splitlines()
    idx = 0
    while idx < len(lines):
        line = lines[idx].strip()
        if not line:
            _flush_paragraph()
            _close_list()
            idx += 1
            continue

        if "|" in line and idx + 1 < len(lines) and _is_table_separator(lines[idx + 1]):
            _flush_paragraph()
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
                    or _ORDERED_ITEM_RE.match(row_line) is not None
                ):
                    break
                cells = _split_table_row(row_line)
                if len(cells) < len(headers):
                    cells.extend([""] * (len(headers) - len(cells)))
                rows.append(cells[: len(headers)])
                idx += 1

            th_html = "".join(f'<th style="{th_style}">{_format_inline_md(h)}</th>' for h in headers)
            tr_html = "".join(
                "<tr>"
                + "".join(f'<td style="{td_style}">{_format_inline_md(c)}</td>' for c in row)
                + "</tr>"
                for row in rows
            )
            body_parts.append(
                f'<table style="{table_style}">'
                f"<thead><tr>{th_html}</tr></thead>"
                f"<tbody>{tr_html}</tbody>"
                "</table>"
            )
            continue

        ol_match = _ORDERED_ITEM_RE.match(line)
        if line.startswith("### "):
            _flush_paragraph()
            _close_list()
            body_parts.append(f'<h3 style="{h3_style}">{_format_inline_md(line[4:].strip())}</h3>')
        elif line.startswith("## "):
            _flush_paragraph()
            _close_list()
            body_parts.append(f'<h2 style="{h2_style}">{_format_inline_md(line[3:].strip())}</h2>')
        elif line.startswith("# "):
            _flush_paragraph()
            _close_list()
            body_parts.append(f'<h1 style="{h1_style}">{_format_inline_md(line[2:].strip())}</h1>')
        elif line.startswith("- ") or line.startswith("* "):
            _flush_paragraph()
            _ensure_list("ul")
            body_parts.append(f'<li style="{li_style}">{_format_inline_md(line[2:].strip())}</li>')
        elif ol_match is not None:
            _flush_paragraph()
            _ensure_list("ol")
            body_parts.append(
                f'<li style="{li_style}">{_format_inline_md(ol_match.group(1).strip())}</li>'
            )
        else:
            _close_list()
            paragraph_lines.append(line)
        idx += 1

    _flush_paragraph()
    _close_list()

    if photo_embeds:
        body_parts.append(f'<h2 style="{h2_style}">Photos</h2>')
        for cid_bare, caption in photo_embeds:
            safe_cid = html.escape(cid_bare, quote=True)
            safe_caption = html.escape(caption, quote=True)
            body_parts.append(
                '<div style="margin:12px 0;">'
                f'<img src="cid:{safe_cid}" alt="{safe_caption}" '
                'style="display:block;width:100%;max-width:560px;height:auto;'
                'border-radius:10px;border:1px solid #e2e6ec;">'
                f'<div style="font-size:12px;color:#647082;margin-top:4px;">{safe_caption}</div>'
                "</div>"
            )

    safe_title = html.escape(title, quote=True)
    safe_badge = html.escape(header_label or f"Fitness & Diet · {date_str}", quote=True)
    content_html = "\n      ".join(body_parts)

    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1.0">\n'
        f"  <title>{safe_badge} — {safe_title}</title>\n"
        "</head>\n"
        '<body style="margin:0;padding:0;background:#f5f7f9;color:#1f242d;'
        "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;"
        'line-height:1.55;">\n'
        '  <div style="background:#f5f7f9;padding:20px;">\n'
        '    <div style="max-width:640px;margin:0 auto;background:#ffffff;'
        'border:1px solid #e2e6ec;border-radius:12px;padding:24px;">\n'
        f'      <div style="font-size:13px;color:#647082;margin-bottom:6px;">{safe_badge}</div>\n'
        f"      {content_html}\n"
        "    </div>\n"
        "  </div>\n"
        "</body>\n"
        "</html>\n"
    )


def _extract_error_message(response: httpx.Response) -> str:
    try:
        data = response.json()
        err = data.get("error")
        if isinstance(err, dict) and isinstance(err.get("message"), str):
            return err["message"]
    except Exception:
        pass
    return f"HTTP {response.status_code}"


def _candidate_models(preferred: str) -> list[str]:
    clean = preferred.strip() or DEFAULT_GEMINI_MODEL
    if clean == "gemini-4-hydrogen":
        clean = DEFAULT_GEMINI_MODEL
    models = [clean]
    for item in FREE_FALLBACK_MODELS:
        if item not in models:
            models.append(item)
    return models


async def _run_interactions_request(
    active_client: httpx.AsyncClient,
    api_key: str,
    model: str,
    system_instruction: str,
    input_blocks: list[dict[str, Any]],
    *,
    error_context: str = "summary",
    sleep_fn: Any = asyncio.sleep,
) -> tuple[str, str]:
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
        "Api-Revision": API_REVISION,
    }
    candidates = _candidate_models(model)
    last_error = f"Gemini could not generate {error_context} right now. Please try again."

    for candidate in candidates:
        body: dict[str, Any] = {
            "model": candidate,
            "system_instruction": system_instruction,
            "input": input_blocks,
            "store": False,
        }
        for attempt in range(len(_RETRY_DELAYS) + 1):
            try:
                resp = await active_client.post(
                    INTERACTIONS_URL, headers=headers, json=body
                )
            except httpx.TimeoutException:
                last_error = f"Gemini timed out on {candidate}. Please try again."
                if attempt < len(_RETRY_DELAYS):
                    await sleep_fn(_RETRY_DELAYS[attempt])
                    continue
                break
            except httpx.RequestError as exc:
                last_error = f"Network error reaching Gemini: {exc}"
                if attempt < len(_RETRY_DELAYS):
                    await sleep_fn(_RETRY_DELAYS[attempt])
                    continue
                raise GeminiError(last_error) from exc

            if resp.status_code in (401, 403):
                raise GeminiError(
                    "Gemini API key was rejected (401/403). Check your key in Settings."
                )

            if resp.status_code == 404:
                last_error = f"Model {candidate} is not available."
                break

            if resp.status_code == 429:
                last_error = "Gemini rate limit reached (429). Wait a moment and try again."
                if attempt < len(_RETRY_DELAYS):
                    await sleep_fn(_RETRY_DELAYS[attempt])
                    continue
                break

            if resp.status_code >= 500:
                last_error = (
                    f"Gemini is temporarily busy ({resp.status_code}): {_extract_error_message(resp)}"
                )
                if attempt < len(_RETRY_DELAYS):
                    await sleep_fn(_RETRY_DELAYS[attempt])
                    continue
                break

            if resp.status_code >= 400:
                raise GeminiError(
                    f"Gemini rejected the request ({resp.status_code}): {_extract_error_message(resp)}"
                )

            payload = resp.json()
            if payload.get("status") == "failed":
                err_obj = payload.get("error") or {}
                err_msg = err_obj.get("message") if isinstance(err_obj, dict) else None
                raise GeminiError(err_msg or f"Gemini failed to complete this {error_context}.")

            output_text = extract_output_text(payload)
            if not output_text:
                raise GeminiError(f"Gemini returned an empty {error_context}.")

            return output_text, candidate

    raise GeminiError(last_error)


def _parse_extraction_output(raw_text: str) -> tuple[str | None, str]:
    lines = [line.rstrip() for line in raw_text.strip().splitlines()]
    report_date: str | None = None
    body_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if report_date is None and not body_lines:
            match = _REPORT_DATE_RE.match(stripped)
            if match:
                try:
                    datetime.date.fromisoformat(match.group(1))
                    report_date = match.group(1)
                    continue
                except ValueError:
                    pass
        body_lines.append(stripped)
    return report_date, "\n".join(body_lines).strip()


async def extract_profile_report(
    api_key: str,
    model: str,
    report_path: Path,
    mime_type: str,
    *,
    original_name: str = "",
    client: httpx.AsyncClient | None = None,
    sleep_fn: Any = asyncio.sleep,
) -> ProfileExtractionResult:
    """Extract compact fitness/body/lab baselines from a PDF, image, or text report."""
    clean_key = api_key.strip()
    if not clean_key:
        raise GeminiError("Missing Gemini API key. Add it in Settings first.")
    if not report_path.is_file():
        raise GeminiError(f"Report file not found: {original_name or report_path.name}")

    display_name = original_name or report_path.name
    owns_client = client is None
    active_client = client or httpx.AsyncClient(timeout=httpx.Timeout(90.0, connect=15.0))
    try:
        if mime_type == "text/plain":
            raw_text = report_path.read_text(encoding="utf-8", errors="replace")[:50000]
            input_blocks: list[dict[str, Any]] = [
                {
                    "type": "text",
                    "text": f"Report filename: {display_name}\n\nReport text:\n{raw_text}",
                }
            ]
        else:
            file_bytes = report_path.stat().st_size
            block_type = "document" if mime_type == "application/pdf" else "image"
            if file_bytes > MAX_INLINE_BYTES:
                uri, resolved_mime = await _upload_file_via_files_api(
                    active_client, clean_key, report_path, mime_type=mime_type
                )
                media_block: dict[str, Any] = {
                    "type": block_type,
                    "uri": uri,
                    "mime_type": resolved_mime,
                }
            else:
                b64_data = base64.b64encode(report_path.read_bytes()).decode("ascii")
                media_block = {
                    "type": block_type,
                    "data": b64_data,
                    "mime_type": mime_type,
                }
            input_blocks = [
                {"type": "text", "text": f"Extract key body-composition and lab metrics from `{display_name}`."},
                media_block,
            ]

        output_text, used_model = await _run_interactions_request(
            active_client,
            clean_key,
            model,
            PROFILE_EXTRACTION_SYSTEM_INSTRUCTION,
            input_blocks,
            error_context="report extraction",
            sleep_fn=sleep_fn,
        )
        report_date, summary = _parse_extraction_output(output_text)
        if not summary:
            raise GeminiError("Gemini could not extract metrics from this report.")
        return ProfileExtractionResult(summary=summary, report_date=report_date, model=used_model)
    finally:
        if owns_client:
            await active_client.aclose()


async def summarize_day(
    api_key: str,
    model: str,
    day_page: DayPage,
    photo_paths: list[Path],
    client: httpx.AsyncClient | None = None,
    sleep_fn: Any = asyncio.sleep,
    fitness_goal: str = "",
    *,
    mode: str | None = None,
    now: datetime.datetime | None = None,
    body_profile: str = "",
    reports_context: str = "",
) -> SummaryResult:
    """Summarize a day's text notes and photos using the Gemini Interactions API."""
    clean_key = api_key.strip()
    if not clean_key:
        raise GeminiError("Missing Gemini API key. Add it in Settings first.")

    existing_photos = [p for p in photo_paths if p.is_file()]
    if not day_page.text.strip() and not existing_photos:
        raise GeminiError("Nothing to summarize yet — add some notes or a photo first.")

    current_dt = now or datetime.datetime.now().astimezone()
    resolved_mode = (
        mode if mode in ("checkin", "wrapup") else determine_summary_mode(day_page.date, now=current_dt)
    )
    system_prompt = CHECKIN_SYSTEM_INSTRUCTION if resolved_mode == "checkin" else SYSTEM_INSTRUCTION
    current_time_str = f"{current_dt.hour:02d}:{current_dt.minute:02d}" if resolved_mode == "checkin" else ""

    owns_client = client is None
    active_client = client or httpx.AsyncClient(timeout=httpx.Timeout(90.0, connect=15.0))
    try:
        total_photo_bytes = sum(p.stat().st_size for p in existing_photos)
        uploaded_uris: dict[Path, tuple[str, str]] | None = None
        if total_photo_bytes > MAX_INLINE_BYTES:
            uploaded_uris = {}
            for path in existing_photos:
                uploaded_uris[path] = await _upload_file_via_files_api(
                    active_client, clean_key, path
                )

        input_blocks = build_multimodal_input(
            day_page,
            existing_photos,
            uploaded_uris=uploaded_uris,
            fitness_goal=fitness_goal,
            mode=resolved_mode,
            current_time_str=current_time_str,
            body_profile=body_profile,
            reports_context=reports_context,
        )
        markdown_text, candidate = await _run_interactions_request(
            active_client,
            clean_key,
            model,
            system_prompt,
            input_blocks,
            error_context="a summary",
            sleep_fn=sleep_fn,
        )
        title = extract_title(markdown_text)
        html_text = render_summary_html(day_page.date, title, markdown_text)
        return SummaryResult(
            title=title,
            markdown=markdown_text,
            html=html_text,
            model=candidate,
            mode=resolved_mode,
        )
    finally:
        if owns_client:
            await active_client.aclose()


def _extract_strength_excerpt(previous_week_markdown: str, max_chars: int = 1500) -> str:
    if not previous_week_markdown.strip():
        return ""
    lines = previous_week_markdown.splitlines()
    captured: list[str] = []
    in_section = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("## "):
            if in_section:
                break
            heading = stripped[3:].lower()
            if "weight" in heading or "strength" in heading:
                in_section = True
                captured.append(stripped)
            continue
        if in_section:
            captured.append(line.rstrip())
    excerpt = "\n".join(captured).strip()
    if len(excerpt) > max_chars:
        excerpt = excerpt[: max_chars - 3].rstrip() + "..."
    return excerpt


def is_weekly_stale(
    week_start: str,
    week_end: str,
    weekly_summary: WeeklySummary | None,
    day_entries: list[tuple[str, str, list[str]]],
    *,
    fitness_goal: str = "",
    body_profile: str = "",
    reports_context: str = "",
) -> bool:
    """Return True when a cached weekly report is missing or out of date."""
    if weekly_summary is None:
        return True
    if weekly_summary.week_end != week_end:
        return True
    if not weekly_summary.source_hash:
        return True
    expected_hash = compute_week_fingerprint(
        week_start,
        week_end,
        day_entries,
        fitness_goal,
        body_profile,
        reports_context,
    )
    return weekly_summary.source_hash != expected_hash


def build_weekly_input(
    week_start: str,
    week_end: str,
    day_records: list[tuple[str, str, str, int]],
    *,
    fitness_goal: str = "",
    body_profile: str = "",
    reports_context: str = "",
    previous_week_markdown: str = "",
) -> list[dict[str, Any]]:
    """Build text-only prompt input for a Monday-to-end weekly diet & weights report."""
    header_parts = [f"Week Range: {week_start} (Mon) to {week_end} ({len(day_records)} days in window)"]
    if body_profile.strip():
        header_parts.append(f"User Profile & Daily Targets: {body_profile.strip()}")
    if fitness_goal.strip():
        header_parts.append(f"Fitness & Diet Goal: {fitness_goal.strip()}")
    if reports_context.strip():
        header_parts.append(f"Body Checkup & Lab Reports History:\n{reports_context.strip()}")

    prev_strength = _extract_strength_excerpt(previous_week_markdown)
    if prev_strength:
        header_parts.append(f"Previous Week Strength Baseline:\n{prev_strength}")

    day_blocks: list[str] = []
    for date_str, summary_md, raw_notes, photo_count in day_records:
        day_name = datetime.date.fromisoformat(date_str).strftime("%a")
        header = f"### {day_name} · {date_str}"
        if summary_md.strip():
            raw_hint = f"\n[Raw typed notes]\n{raw_notes.strip()}" if raw_notes.strip() else ""
            day_blocks.append(f"{header}\n{summary_md.strip()}{raw_hint}")
        elif raw_notes.strip() or photo_count > 0:
            notes_body = raw_notes.strip() or "(Photos attached but not yet summarized — no daily summary saved)"
            photo_note = f" ({photo_count} photo(s) attached on this day)" if photo_count else ""
            day_blocks.append(f"{header}{photo_note}\n[Unsummarized raw notes]\n{notes_body}")
        else:
            day_blocks.append(f"{header}\n(No log)")

    full_text = "\n\n".join(header_parts) + "\n\nDaily Logs:\n\n" + "\n\n".join(day_blocks)
    return [{"type": "text", "text": full_text}]


async def summarize_week(
    api_key: str,
    model: str,
    week_start: str,
    week_end: str,
    day_records: list[tuple[str, str, str, int]],
    *,
    client: httpx.AsyncClient | None = None,
    sleep_fn: Any = asyncio.sleep,
    fitness_goal: str = "",
    body_profile: str = "",
    reports_context: str = "",
    previous_week_markdown: str = "",
) -> WeeklyResult:
    """Generate a structured weekly fitness, weights & diet report via Gemini."""
    clean_key = api_key.strip()
    if not clean_key:
        raise GeminiError("Missing Gemini API key. Add it in Settings first.")

    days_logged = sum(
        1
        for _, summary_md, raw_notes, photo_count in day_records
        if summary_md.strip() or raw_notes.strip() or photo_count > 0
    )
    if days_logged == 0:
        raise GeminiError("Nothing logged in this week yet.")

    input_blocks = build_weekly_input(
        week_start,
        week_end,
        day_records,
        fitness_goal=fitness_goal,
        body_profile=body_profile,
        reports_context=reports_context,
        previous_week_markdown=previous_week_markdown,
    )
    owns_client = client is None
    active_client = client or httpx.AsyncClient(timeout=httpx.Timeout(90.0, connect=15.0))
    try:
        markdown_text, candidate = await _run_interactions_request(
            active_client,
            clean_key,
            model,
            WEEKLY_SYSTEM_INSTRUCTION,
            input_blocks,
            error_context="a weekly report",
            sleep_fn=sleep_fn,
        )
        title = extract_title(markdown_text)
        range_label = f"{week_start} to {week_end}"
        html_text = render_summary_html(
            range_label,
            title,
            markdown_text,
            header_label=f"Weekly Fitness & Diet · {range_label}",
        )
        return WeeklyResult(
            title=title,
            markdown=markdown_text,
            html=html_text,
            model=candidate,
            days_logged=days_logged,
        )
    finally:
        if owns_client:
            await active_client.aclose()


def _wa_inline(text: str) -> str:
    clean = re.sub(r"<br\s*/?>", ", ", text, flags=re.IGNORECASE)
    return re.sub(r"\*\*([^*]+)\*\*", r"*\1*", clean).strip()


def format_weekly_for_whatsapp(summary: WeeklySummary) -> str:
    """Convert a WeeklySummary Markdown report into clean mobile-readable WhatsApp text."""
    out: list[str] = [f"*Weekly Fitness & Diet ({summary.week_start} to {summary.week_end})*"]
    lines = summary.markdown.splitlines()
    idx = 0
    while idx < len(lines):
        line = lines[idx].strip()
        if not line:
            if out and out[-1] != "":
                out.append("")
            idx += 1
            continue

        if "|" in line and idx + 1 < len(lines) and _is_table_separator(lines[idx + 1]):
            headers = [_wa_inline(h) for h in _split_table_row(line)]
            idx += 2
            while idx < len(lines):
                row_line = lines[idx].strip()
                if (
                    not row_line
                    or "|" not in row_line
                    or row_line.startswith("#")
                    or row_line.startswith("- ")
                    or row_line.startswith("* ")
                    or _ORDERED_ITEM_RE.match(row_line) is not None
                ):
                    break
                cells = [_wa_inline(c) for c in _split_table_row(row_line)]
                if cells:
                    lead = cells[0].strip("*").strip()
                    details = [
                        f"{h}: {c}" if h else c
                        for h, c in zip(headers[1:], cells[1:])
                        if c
                    ]
                    if lead and details:
                        out.append(f"• *{lead}* — " + " · ".join(details))
                    elif lead:
                        out.append(f"• *{lead}*")
                idx += 1
            continue

        if line.startswith("# "):
            out.append(f"*{_wa_inline(line[2:])}*")
        elif line.startswith("## "):
            if out and out[-1] != "":
                out.append("")
            out.append(f"*{_wa_inline(line[3:])}*")
        elif line.startswith("### "):
            out.append(f"*{_wa_inline(line[4:])}*")
        elif line.startswith("- ") or line.startswith("* "):
            out.append(f"• {_wa_inline(line[2:])}")
        else:
            out.append(_wa_inline(line))
        idx += 1

    while out and out[-1] == "":
        out.pop()
    return "\n".join(out)
