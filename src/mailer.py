from __future__ import annotations

import asyncio
import mimetypes
import smtplib
from email.message import EmailMessage
from pathlib import Path

from storage import AppSettings, DaySummary

MAX_TOTAL_ATTACHMENT_BYTES = 18 * 1024 * 1024


class MailError(Exception):
    """Raised when sending the daily summary email fails."""


def build_summary_email(
    settings: AppSettings,
    summary: DaySummary,
    photo_paths: list[Path] | None = None,
) -> EmailMessage:
    """Build a multipart plain-text + HTML email for a generated DaySummary."""
    host = settings.smtp_host.strip()
    username = settings.smtp_username.strip()
    password = settings.smtp_password.strip()
    recipient = settings.recipient_email.strip() or username

    if not host:
        raise MailError("Missing SMTP host in Settings.")
    if not username or not password:
        raise MailError("Add your email address and App Password in Settings first.")
    if not (1 <= int(settings.smtp_port) <= 65535):
        raise MailError("Invalid SMTP port in Settings.")

    msg = EmailMessage()
    msg["From"] = username
    msg["To"] = recipient
    msg["Subject"] = f"Daily Log — {summary.date}: {summary.title}"
    msg.set_content(summary.markdown)
    msg.add_alternative(summary.html, subtype="html")

    if settings.attach_photos_to_email and photo_paths:
        total_bytes = 0
        for path in photo_paths:
            if not path.is_file():
                continue
            raw = path.read_bytes()
            if total_bytes + len(raw) > MAX_TOTAL_ATTACHMENT_BYTES:
                break
            total_bytes += len(raw)
            mime, _ = mimetypes.guess_type(str(path))
            maintype, subtype = (mime or "image/jpeg").split("/", 1)
            msg.add_attachment(
                raw,
                maintype=maintype,
                subtype=subtype,
                filename=path.name,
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
    msg = build_summary_email(settings, summary, photo_paths=photo_paths)
    await asyncio.to_thread(
        _send_blocking,
        settings.smtp_host.strip(),
        int(settings.smtp_port),
        settings.smtp_username.strip(),
        settings.smtp_password.strip(),
        msg,
    )
