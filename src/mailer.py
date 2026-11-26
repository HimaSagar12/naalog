from __future__ import annotations

import asyncio
import mimetypes
import smtplib
from email.message import EmailMessage
from email.utils import make_msgid
from pathlib import Path

from gemini_service import photo_time_hint, render_summary_html
from storage import AppSettings, DaySummary, WeeklySummary

MAX_TOTAL_ATTACHMENT_BYTES = 18 * 1024 * 1024


class MailError(Exception):
    """Raised when sending the daily summary email fails."""


def _normalize_password(host: str, password: str) -> str:
    clean = password.strip()
    if host.lower() == "smtp.gmail.com":
        return clean.replace(" ", "")
    return clean


def build_summary_email(
    settings: AppSettings,
    summary: DaySummary,
    photo_paths: list[Path] | None = None,
) -> EmailMessage:
    """Build an embedded HTML email with optional inline CID photos (no attachments)."""
    host = settings.smtp_host.strip()
    username = settings.smtp_username.strip()
    password = _normalize_password(host, settings.smtp_password)
    recipient = settings.recipient_email.strip() or username

    if not host:
        raise MailError("Missing SMTP host in Settings.")
    if not username or not password:
        raise MailError("Add your email address and App Password in Settings first.")
    if not (1 <= int(settings.smtp_port) <= 65535):
        raise MailError("Invalid SMTP port in Settings.")

    photo_embeds: list[tuple[str, str]] = []
    inline_parts: list[tuple[bytes, str, str, str, str]] = []

    if settings.attach_photos_to_email and photo_paths:
        total_bytes = 0
        idx = 0
        for path in photo_paths:
            if not path.is_file():
                continue
            raw = path.read_bytes()
            if total_bytes + len(raw) > MAX_TOTAL_ATTACHMENT_BYTES:
                break
            total_bytes += len(raw)
            idx += 1
            cid_header = make_msgid(domain="dailylog.local")
            cid_bare = cid_header[1:-1]
            hint = photo_time_hint(path.name)
            caption = f"Photo {idx} · {hint}" if hint else f"Photo {idx}"
            mime, _ = mimetypes.guess_type(str(path))
            maintype, subtype = (mime or "image/jpeg").split("/", 1)
            photo_embeds.append((cid_bare, caption))
            inline_parts.append((raw, maintype, subtype, cid_header, path.name))

    email_html = render_summary_html(
        summary.date,
        summary.title,
        summary.markdown,
        photo_embeds=photo_embeds or None,
    )

    subject_prefix = "Fitness & Diet Check-in" if summary.mode == "checkin" else "Fitness & Diet"
    msg = EmailMessage()
    msg["From"] = username
    msg["To"] = recipient
    msg["Subject"] = f"{subject_prefix} — {summary.date}: {summary.title}"
    msg.set_content(summary.markdown)
    msg.add_alternative(email_html, subtype="html")

    if inline_parts:
        html_part = msg.get_body(preferencelist=("html",))
        if html_part is not None:
            for raw, maintype, subtype, cid_header, filename in inline_parts:
                html_part.add_related(
                    raw,
                    maintype=maintype,
                    subtype=subtype,
                    cid=cid_header,
                    filename=filename,
                    disposition="inline",
                )

    return msg


def _send_blocking(host: str, port: int, username: str, password: str, msg: EmailMessage) -> None:
    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=30) as server:
                server.login(username, password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=30) as server:
                server.ehlo()
                server.starttls()
                server.ehlo()
                server.login(username, password)
                server.send_message(msg)
    except smtplib.SMTPAuthenticationError as exc:
        raise MailError(
            "Email login rejected. For Gmail, create and use a 16-character Google App Password."
        ) from exc
    except (OSError, smtplib.SMTPException) as exc:
        raise MailError(f"Could not send email: {exc}") from exc


async def send_summary_email(
    settings: AppSettings,
    summary: DaySummary,
    photo_paths: list[Path] | None = None,
) -> None:
    """Send the daily summary email asynchronously off the UI event loop."""
    host = settings.smtp_host.strip()
    password = _normalize_password(host, settings.smtp_password)
    msg = build_summary_email(settings, summary, photo_paths=photo_paths)
    await asyncio.to_thread(
        _send_blocking,
        host,
        int(settings.smtp_port),
        settings.smtp_username.strip(),
        password,
        msg,
    )


def build_weekly_email(
    settings: AppSettings,
    summary: WeeklySummary,
) -> EmailMessage:
    """Build an embedded HTML email for the trainer-ready weekly report."""
    host = settings.smtp_host.strip()
    username = settings.smtp_username.strip()
    password = _normalize_password(host, settings.smtp_password)
    recipient = settings.recipient_email.strip() or username

    if not host:
        raise MailError("Missing SMTP host in Settings.")
    if not username or not password:
        raise MailError("Add your email address and App Password in Settings first.")
    if not (1 <= int(settings.smtp_port) <= 65535):
        raise MailError("Invalid SMTP port in Settings.")

    range_label = f"{summary.week_start} to {summary.week_end}"
    email_html = render_summary_html(
        range_label,
        summary.title,
        summary.markdown,
        header_label=f"Weekly Fitness & Diet · {range_label}",
    )

    msg = EmailMessage()
    msg["From"] = username
    msg["To"] = recipient
    msg["Subject"] = f"Weekly Fitness & Diet ({range_label}): {summary.title}"
    msg.set_content(summary.markdown)
    msg.add_alternative(email_html, subtype="html")
    return msg


async def send_weekly_email(
    settings: AppSettings,
    summary: WeeklySummary,
) -> None:
    """Send the weekly summary email asynchronously off the UI event loop."""
    host = settings.smtp_host.strip()
    password = _normalize_password(host, settings.smtp_password)
    msg = build_weekly_email(settings, summary)
    await asyncio.to_thread(
        _send_blocking,
        host,
        int(settings.smtp_port),
        settings.smtp_username.strip(),
        password,
        msg,
    )
