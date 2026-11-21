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

from storage import DEFAULT_GEMINI_MODEL, DayPage

INTERACTIONS_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"
FILES_UPLOAD_URL = "https://generativelanguage.googleapis.com/upload/v1beta/files"
API_REVISION = "2026-05-20"
MODEL_OPTIONS: tuple[str, ...] = (
    "gemini-4-hydrogen",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
)
MAX_INLINE_BYTES = 14 * 1024 * 1024

_PHOTO_TS_RE = re.compile(r"^\d{8}_(\d{2})(\d{2})\d{2}_")
_MIME_BY_SUFFIX = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".gif": "image/gif",
}
_RETRY_DELAYS = (1.5, 3.5)

SYSTEM_INSTRUCTION = """You summarize a user's personal daily fitness, nutrition, and activity log.
Be calm, clear, factual, and zero-judgment (never preachy or overly enthusiastic).
Combine the user's typed notes and every attached photo (including meal photos, gym/running photos, and Strava/Fitbit/smartwatch screenshots).
Extract concrete numbers you can clearly see (distance, time, pace, heart rate, steps, calories, exercises, sets/reps/weight) without inventing details you cannot read.
Format the response as clean Markdown:
- Start with one short H1 title line: `# <Short Day Summary>` (for example `# Push Day & 5K Run` or `# Meals & Easy Walk`).
- Group relevant items under concise `##` headings (such as `## Workouts & Activity`, `## Cardio & Stats`, `## Meals`, `## Notes`) — omit any section that has nothing logged.
- Use concise `- ` bullet points inside each section."""


class GeminiError(Exception):
    """Raised when Gemini fails to generate a daily summary."""


@dataclass(slots=True)
class SummaryResult:
    title: str
    markdown: str
    html: str
    model: str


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


def build_multimodal_input(
    day_page: DayPage,
    photo_paths: list[Path],
    uploaded_uris: dict[Path, tuple[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Build the Gemini Interactions API input blocks for a single day's log."""
    notes = day_page.text.strip() or "(No typed notes — analyze the attached photos.)"
    blocks: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": f"Date: {_format_long_date(day_page.date)}\n\nDaily notes:\n{notes}",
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
) -> tuple[str, str]:
    raw = path.read_bytes()
    mime = _guess_mime_type(path)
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
        raise GeminiError(f"Could not start photo upload ({start_resp.status_code}).")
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
        raise GeminiError(f"Photo upload failed ({fin_resp.status_code}).")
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
    escaped = re.sub(
        r"`([^`]+)`",
        r'<code style="background:#f1f4f8;padding:1px 5px;border-radius:4px;font-size:90%;">\1</code>',
        escaped,
    )
    escaped = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<em>\1</em>", escaped)
    return escaped


def render_summary_html(
    date_str: str,
    title: str,
    markdown_text: str,
    photo_embeds: list[tuple[str, str]] | None = None,
) -> str:
    """Render a summary's Markdown into an inline-styled HTML page/email body."""
    h1_style = "font-size:22px;margin:0 0 16px 0;color:#161b22;line-height:1.3;"
    h2_style = (
        "font-size:16px;margin:20px 0 8px 0;color:#2d5a4c;"
        "border-bottom:1px solid #edf0f4;padding-bottom:4px;"
    )
    h3_style = "font-size:14px;margin:14px 0 6px 0;color:#364152;"
    ul_style = "margin:6px 0 12px 0;padding-left:20px;"
    li_style = "margin:4px 0;"
    p_style = "margin:8px 0;"

    body_parts: list[str] = []
    in_list = False
    paragraph_lines: list[str] = []

    def _flush_paragraph() -> None:
        if paragraph_lines:
            joined = " ".join(paragraph_lines)
            body_parts.append(f'<p style="{p_style}">{_format_inline_md(joined)}</p>')
            paragraph_lines.clear()

    def _close_list() -> None:
        nonlocal in_list
        if in_list:
            body_parts.append("</ul>")
            in_list = False

    for raw_line in markdown_text.splitlines():
        line = raw_line.strip()
        if not line:
            _flush_paragraph()
            _close_list()
            continue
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
            if not in_list:
                body_parts.append(f'<ul style="{ul_style}">')
                in_list = True
            body_parts.append(f'<li style="{li_style}">{_format_inline_md(line[2:].strip())}</li>')
        else:
            _close_list()
            paragraph_lines.append(line)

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
    safe_date = html.escape(date_str, quote=True)
    content_html = "\n      ".join(body_parts)

    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1.0">\n'
        f"  <title>{safe_date} — {safe_title}</title>\n"
        "</head>\n"
        '<body style="margin:0;padding:0;background:#f5f7f9;color:#1f242d;'
        "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;"
        'line-height:1.55;">\n'
        '  <div style="background:#f5f7f9;padding:20px;">\n'
        '    <div style="max-width:640px;margin:0 auto;background:#ffffff;'
        'border:1px solid #e2e6ec;border-radius:12px;padding:24px;">\n'
        f'      <div style="font-size:13px;color:#647082;margin-bottom:6px;">{safe_date}</div>\n'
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
    models = [clean]
    for item in MODEL_OPTIONS:
        if item not in models:
            models.append(item)
    return models


async def summarize_day(
    api_key: str,
    model: str,
    day_page: DayPage,
    photo_paths: list[Path],
    client: httpx.AsyncClient | None = None,
    sleep_fn: Any = asyncio.sleep,
) -> SummaryResult:
    """Summarize a day's text notes and photos using the Gemini Interactions API."""
    clean_key = api_key.strip()
    if not clean_key:
        raise GeminiError("Missing Gemini API key. Add it in Settings first.")

    existing_photos = [p for p in photo_paths if p.is_file()]
    if not day_page.text.strip() and not existing_photos:
        raise GeminiError("Nothing to summarize yet — add some notes or a photo first.")

    headers = {
        "x-goog-api-key": clean_key,
        "Content-Type": "application/json",
        "Api-Revision": API_REVISION,
    }

    owns_client = client is None
    active_client = client or httpx.AsyncClient(timeout=httpx.Timeout(45.0, connect=15.0))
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
            day_page, existing_photos, uploaded_uris=uploaded_uris
        )
        candidates = _candidate_models(model)
        last_error = "Gemini could not generate a summary right now. Please try again."

        for candidate in candidates:
            body: dict[str, Any] = {
                "model": candidate,
                "system_instruction": SYSTEM_INSTRUCTION,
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
                    last_error = f"Gemini is temporarily busy ({resp.status_code}): {_extract_error_message(resp)}"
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
                    raise GeminiError(err_msg or "Gemini failed to complete this summary.")

                markdown_text = extract_output_text(payload)
                if not markdown_text:
                    raise GeminiError("Gemini returned an empty summary.")

                title = extract_title(markdown_text)
                html_text = render_summary_html(day_page.date, title, markdown_text)
                return SummaryResult(
                    title=title,
                    markdown=markdown_text,
                    html=html_text,
                    model=candidate,
                )

        raise GeminiError(last_error)
    finally:
        if owns_client:
            await active_client.aclose()
