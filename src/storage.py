from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import shutil
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"


def resolve_data_dir() -> Path:
    """Return the persistent directory for daily pages and app settings.

    Uses Flet's FLET_APP_STORAGE_DATA when running as a packaged app
    (such as on Android), and falls back to ./local_data during local dev.
    """
    env_dir = os.environ.get("FLET_APP_STORAGE_DATA", "").strip()
    if env_dir:
        return Path(env_dir)
    return Path(__file__).resolve().parent.parent / "local_data"


def _now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp_path, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


@dataclass(slots=True)
class AppSettings:
    gemini_api_key: str = ""
    gemini_model: str = DEFAULT_GEMINI_MODEL
    body_profile: str = ""
    fitness_goal: str = ""
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 465
    smtp_username: str = ""
    smtp_password: str = ""
    recipient_email: str = ""
    attach_photos_to_email: bool = True


class SettingsStore:
    """Persists on-device app settings (API key, model, optional SMTP details)."""

    def __init__(self, base_dir: Path | str | None = None) -> None:
        self.base_dir = Path(base_dir) if base_dir is not None else resolve_data_dir()
        self.settings_path = self.base_dir / "settings.json"

    def load(self) -> AppSettings:
        if not self.settings_path.is_file():
            return AppSettings()
        try:
            raw = json.loads(self.settings_path.read_text(encoding="utf-8"))
        except Exception:
            return AppSettings()
        if not isinstance(raw, dict):
            return AppSettings()

        def _str(key: str, default: str) -> str:
            val = raw.get(key, default)
            return val if isinstance(val, str) else default

        port_val = raw.get("smtp_port", 465)
        try:
            smtp_port = int(port_val)
            if not (1 <= smtp_port <= 65535):
                smtp_port = 465
        except (TypeError, ValueError):
            smtp_port = 465

        attach = raw.get("attach_photos_to_email", True)
        saved_model = _str("gemini_model", DEFAULT_GEMINI_MODEL)
        if not saved_model or saved_model == "gemini-4-hydrogen":
            saved_model = DEFAULT_GEMINI_MODEL
        return AppSettings(
            gemini_api_key=_str("gemini_api_key", ""),
            gemini_model=saved_model,
            body_profile=_str("body_profile", ""),
            fitness_goal=_str("fitness_goal", ""),
            smtp_host=_str("smtp_host", "smtp.gmail.com") or "smtp.gmail.com",
            smtp_port=smtp_port,
            smtp_username=_str("smtp_username", ""),
            smtp_password=_str("smtp_password", ""),
            recipient_email=_str("recipient_email", ""),
            attach_photos_to_email=bool(attach),
        )

    def save(self, settings: AppSettings) -> AppSettings:
        _atomic_write_text(
            self.settings_path,
            json.dumps(asdict(settings), indent=2, ensure_ascii=False) + "\n",
        )
        return settings


@dataclass(slots=True)
class NoteEntry:
    text: str
    created_at: str | None = None


def _combine_notes(locked_entries: list[NoteEntry], draft_text: str) -> str:
    if not locked_entries:
        return draft_text
    parts = [entry.text for entry in locked_entries if entry.text.strip()]
    if draft_text.strip():
        parts.append(draft_text.strip())
    return "\n\n".join(parts)


@dataclass(slots=True)
class DayPage:
    date: str
    text: str = ""
    photos: list[str] = field(default_factory=list)
    updated_at: str | None = None
    locked_entries: list[NoteEntry] = field(default_factory=list)
    draft_text: str = ""


def compute_page_fingerprint(
    day_page: DayPage,
    fitness_goal: str = "",
    body_profile: str = "",
    reports_context: str = "",
) -> str:
    """Return a stable content hash so locking a draft does not falsely mark summaries stale."""
    payload = json.dumps(
        {
            "text": day_page.text.strip(),
            "photos": list(day_page.photos),
            "goal": fitness_goal.strip(),
            "profile": body_profile.strip(),
            "reports": reports_context.strip(),
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


@dataclass(slots=True)
class DaySummary:
    date: str
    title: str
    markdown: str
    html: str
    model: str
    generated_at: str
    mode: str = "wrapup"
    source_hash: str = ""
    emailed_at: str | None = None


@dataclass(slots=True)
class PageSummary:
    date: str
    snippet: str
    photo_count: int
    updated_at: str | None = None
    has_summary: bool = False


class PageStore:
    """Stores one folder per date containing notes, copied photos, and summaries."""

    def __init__(self, base_dir: Path | str | None = None) -> None:
        self.base_dir = Path(base_dir) if base_dir is not None else resolve_data_dir()
        self.pages_dir = self.base_dir / "pages"

    @staticmethod
    def validate_date(date_str: str) -> str:
        """Validate strict YYYY-MM-DD date strings to prevent path traversal."""
        if not isinstance(date_str, str) or not _DATE_RE.fullmatch(date_str):
            raise ValueError(f"Invalid date format (expected YYYY-MM-DD): {date_str!r}")
        parsed = datetime.date.fromisoformat(date_str)
        canonical = parsed.isoformat()
        if canonical != date_str:
            raise ValueError(f"Invalid calendar date: {date_str!r}")
        return canonical

    @staticmethod
    def _validate_filename(filename: str) -> str:
        if (
            not isinstance(filename, str)
            or not filename
            or filename in {".", ".."}
            or "/" in filename
            or "\\" in filename
            or Path(filename).name != filename
        ):
            raise ValueError(f"Invalid photo filename: {filename!r}")
        return filename

    def page_dir(self, date_str: str) -> Path:
        return self.pages_dir / self.validate_date(date_str)

    def photos_dir(self, date_str: str) -> Path:
        return self.page_dir(date_str) / "photos"

    def photo_path(self, date_str: str, filename: str) -> Path:
        return self.photos_dir(date_str) / self._validate_filename(filename)

    def summary_json_path(self, date_str: str) -> Path:
        return self.page_dir(date_str) / "summary.json"

    def summary_md_path(self, date_str: str) -> Path:
        return self.page_dir(date_str) / "summary.md"

    def summary_html_path(self, date_str: str) -> Path:
        return self.page_dir(date_str) / "summary.html"

    @staticmethod
    def _normalize_ext(ext: str) -> str:
        cleaned = re.sub(r"[^a-zA-Z0-9]", "", ext.lstrip("."))
        if not cleaned:
            return ".jpg"
        return f".{cleaned.lower()}"

    @classmethod
    def _unique_photo_filename(cls, ext: str) -> str:
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        token = uuid.uuid4().hex[:6]
        return f"{stamp}_{token}{cls._normalize_ext(ext)}"

    def _existing_photos(self, valid_date: str, raw_photos: object) -> list[str]:
        if not isinstance(raw_photos, list):
            return []
        result: list[str] = []
        for item in raw_photos:
            if not isinstance(item, str):
                continue
            try:
                candidate = self.photo_path(valid_date, item)
            except ValueError:
                continue
            if candidate.is_file():
                result.append(item)
        return result

    def load_page(self, date_str: str) -> DayPage:
        valid_date = self.validate_date(date_str)
        json_path = self.page_dir(valid_date) / "page.json"
        if not json_path.is_file():
            return DayPage(
                date=valid_date,
                text="",
                photos=[],
                updated_at=None,
                locked_entries=[],
                draft_text="",
            )

        data = json.loads(json_path.read_text(encoding="utf-8"))
        photos = self._existing_photos(valid_date, data.get("photos", []))
        updated_at = data.get("updated_at")
        if not isinstance(updated_at, str):
            updated_at = None

        if "locked_entries" in data and isinstance(data["locked_entries"], list):
            locked_entries: list[NoteEntry] = []
            for item in data["locked_entries"]:
                if not isinstance(item, dict):
                    continue
                entry_text = item.get("text", "")
                if not isinstance(entry_text, str) or not entry_text.strip():
                    continue
                created_at = item.get("created_at")
                if not isinstance(created_at, str):
                    created_at = None
                locked_entries.append(NoteEntry(text=entry_text.strip(), created_at=created_at))
            draft_text = data.get("draft_text", "")
            if not isinstance(draft_text, str):
                draft_text = ""
            combined_text = _combine_notes(locked_entries, draft_text)
        else:
            raw_text = data.get("text", "")
            if not isinstance(raw_text, str):
                raw_text = ""
            if raw_text.strip():
                locked_entries = [NoteEntry(text=raw_text.strip(), created_at=updated_at)]
            else:
                locked_entries = []
            draft_text = ""
            combined_text = raw_text

        return DayPage(
            date=valid_date,
            text=combined_text,
            photos=photos,
            updated_at=updated_at,
            locked_entries=locked_entries,
            draft_text=draft_text,
        )

    def _save_page_state(
        self,
        valid_date: str,
        locked_entries: list[NoteEntry],
        draft_text: str,
        photos: list[str],
    ) -> DayPage:
        pdir = self.page_dir(valid_date)
        cleaned_entries = [
            NoteEntry(text=entry.text.strip(), created_at=entry.created_at)
            for entry in locked_entries
            if entry.text.strip()
        ]
        combined_text = _combine_notes(cleaned_entries, draft_text)
        has_summary = self.summary_json_path(valid_date).is_file()
        if not cleaned_entries and draft_text.strip() == "" and not photos and not has_summary:
            if pdir.exists():
                shutil.rmtree(pdir)
            return DayPage(
                date=valid_date,
                text="",
                photos=[],
                updated_at=None,
                locked_entries=[],
                draft_text="",
            )

        updated_at = _now_iso()
        payload = {
            "date": valid_date,
            "text": combined_text,
            "locked_entries": [
                {"text": entry.text, "created_at": entry.created_at}
                for entry in cleaned_entries
            ],
            "draft_text": draft_text,
            "photos": list(photos),
            "updated_at": updated_at,
        }
        _atomic_write_text(
            pdir / "page.json",
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        )
        _atomic_write_text(pdir / "notes.txt", combined_text)
        return DayPage(
            date=valid_date,
            text=combined_text,
            photos=list(photos),
            updated_at=updated_at,
            locked_entries=cleaned_entries,
            draft_text=draft_text,
        )

    def save_notes_state(
        self,
        date_str: str,
        locked_entries: list[NoteEntry],
        draft_text: str,
    ) -> DayPage:
        page = self.load_page(date_str)
        return self._save_page_state(page.date, locked_entries, draft_text, page.photos)

    def save_draft(self, date_str: str, draft_text: str) -> DayPage:
        page = self.load_page(date_str)
        return self._save_page_state(page.date, page.locked_entries, draft_text, page.photos)

    def commit_draft(self, date_str: str, draft_text: str | None = None) -> DayPage:
        page = self.load_page(date_str)
        raw_draft = page.draft_text if draft_text is None else draft_text
        if not raw_draft.strip():
            return self._save_page_state(page.date, page.locked_entries, "", page.photos)
        new_entry = NoteEntry(text=raw_draft.strip(), created_at=_now_iso())
        return self._save_page_state(page.date, [*page.locked_entries, new_entry], "", page.photos)

    def update_locked_entry(self, date_str: str, index: int, new_text: str) -> DayPage:
        page = self.load_page(date_str)
        entries = list(page.locked_entries)
        if not (0 <= index < len(entries)):
            raise IndexError(f"Locked entry index {index} out of range for {page.date}")
        cleaned = new_text.strip()
        if cleaned:
            entries[index] = NoteEntry(text=cleaned, created_at=entries[index].created_at)
        else:
            entries.pop(index)
        return self._save_page_state(page.date, entries, page.draft_text, page.photos)

    def save_text(self, date_str: str, text: str) -> DayPage:
        return self.save_notes_state(date_str, [], text)

    def add_photo_file(self, date_str: str, source_path: str | Path) -> str:
        valid_date = self.validate_date(date_str)
        src = Path(source_path)
        if not src.is_file():
            raise FileNotFoundError(f"Source photo does not exist: {src}")

        filename = self._unique_photo_filename(src.suffix or ".jpg")
        dst = self.photo_path(valid_date, filename)
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp_dst = dst.parent / f".{filename}.{uuid.uuid4().hex[:8]}.tmp"
        try:
            shutil.copyfile(src, tmp_dst)
            os.replace(tmp_dst, dst)
        except Exception:
            if tmp_dst.exists():
                tmp_dst.unlink(missing_ok=True)
            raise

        page = self.load_page(valid_date)
        photos = [*page.photos, filename]
        self._save_page_state(valid_date, page.locked_entries, page.draft_text, photos)
        return filename

    def add_photo_bytes(self, date_str: str, data: bytes, ext: str = ".jpg") -> str:
        valid_date = self.validate_date(date_str)
        filename = self._unique_photo_filename(ext)
        dst = self.photo_path(valid_date, filename)
        _atomic_write_bytes(dst, data)

        page = self.load_page(valid_date)
        photos = [*page.photos, filename]
        self._save_page_state(valid_date, page.locked_entries, page.draft_text, photos)
        return filename

    def remove_photo(self, date_str: str, filename: str) -> DayPage:
        valid_date = self.validate_date(date_str)
        target = self.photo_path(valid_date, filename)
        if target.is_file():
            target.unlink()

        page = self.load_page(valid_date)
        remaining = [item for item in page.photos if item != filename]
        return self._save_page_state(valid_date, page.locked_entries, page.draft_text, remaining)

    def load_summary(self, date_str: str) -> DaySummary | None:
        valid_date = self.validate_date(date_str)
        json_path = self.summary_json_path(valid_date)
        if not json_path.is_file():
            return None
        try:
            data = json.loads(json_path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        markdown = data.get("markdown", "")
        if not isinstance(markdown, str) or not markdown.strip():
            return None
        title = data.get("title")
        html = data.get("html")
        model = data.get("model")
        generated_at = data.get("generated_at")
        raw_mode = data.get("mode")
        mode = "checkin" if raw_mode == "checkin" else "wrapup"
        source_hash = data.get("source_hash")
        emailed_at = data.get("emailed_at")
        return DaySummary(
            date=valid_date,
            title=title if isinstance(title, str) and title else "Daily Summary",
            markdown=markdown,
            html=html if isinstance(html, str) else "",
            model=model if isinstance(model, str) else "",
            generated_at=generated_at if isinstance(generated_at, str) else "",
            mode=mode,
            source_hash=source_hash if isinstance(source_hash, str) else "",
            emailed_at=emailed_at if isinstance(emailed_at, str) and emailed_at else None,
        )

    def save_summary(
        self,
        date_str: str,
        title: str,
        markdown: str,
        html: str,
        model: str,
        *,
        mode: str = "wrapup",
        source_hash: str = "",
        emailed_at: str | None = None,
    ) -> DaySummary:
        valid_date = self.validate_date(date_str)
        generated_at = _now_iso()
        normalized_mode = "checkin" if mode == "checkin" else "wrapup"
        summary = DaySummary(
            date=valid_date,
            title=title,
            markdown=markdown,
            html=html,
            model=model,
            generated_at=generated_at,
            mode=normalized_mode,
            source_hash=source_hash,
            emailed_at=emailed_at,
        )
        _atomic_write_text(
            self.summary_json_path(valid_date),
            json.dumps(asdict(summary), indent=2, ensure_ascii=False) + "\n",
        )
        _atomic_write_text(self.summary_md_path(valid_date), markdown)
        _atomic_write_text(self.summary_html_path(valid_date), html)
        return summary

    def mark_summary_emailed(self, date_str: str) -> DaySummary | None:
        valid_date = self.validate_date(date_str)
        existing = self.load_summary(valid_date)
        if existing is None:
            return None
        updated = DaySummary(
            date=existing.date,
            title=existing.title,
            markdown=existing.markdown,
            html=existing.html,
            model=existing.model,
            generated_at=existing.generated_at,
            mode=existing.mode,
            source_hash=existing.source_hash,
            emailed_at=_now_iso(),
        )
        _atomic_write_text(
            self.summary_json_path(valid_date),
            json.dumps(asdict(updated), indent=2, ensure_ascii=False) + "\n",
        )
        return updated

    @staticmethod
    def _make_snippet(text: str, max_len: int = 70) -> str:
        for line in text.splitlines():
            stripped = line.strip()
            if stripped:
                if len(stripped) <= max_len:
                    return stripped
                return stripped[: max_len - 3].rstrip() + "..."
        return ""

    def list_pages(self) -> list[PageSummary]:
        if not self.pages_dir.is_dir():
            return []
        summaries: list[PageSummary] = []
        for entry in self.pages_dir.iterdir():
            if not entry.is_dir():
                continue
            try:
                valid_date = self.validate_date(entry.name)
            except ValueError:
                continue
            page = self.load_page(valid_date)
            has_summary = self.summary_json_path(valid_date).is_file()
            if page.text.strip() == "" and not page.photos and not has_summary:
                continue
            summaries.append(
                PageSummary(
                    date=valid_date,
                    snippet=self._make_snippet(page.text),
                    photo_count=len(page.photos),
                    updated_at=page.updated_at,
                    has_summary=has_summary,
                )
            )
        summaries.sort(key=lambda s: s.date, reverse=True)
        return summaries


def compute_week_fingerprint(
    week_start: str,
    week_end: str,
    day_entries: list[tuple[str, str, list[str]]],
    fitness_goal: str = "",
    body_profile: str = "",
    reports_context: str = "",
) -> str:
    """Return a stable content hash across a week's logs, targets, and body reports."""
    payload = json.dumps(
        {
            "week_start": week_start,
            "week_end": week_end,
            "days": [
                {"date": d, "text": t.strip(), "photos": list(p)}
                for d, t, p in day_entries
            ],
            "goal": fitness_goal.strip(),
            "profile": body_profile.strip(),
            "reports": reports_context.strip(),
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def week_bounds(
    anchor_date: str | datetime.date,
    today: datetime.date | None = None,
) -> tuple[str, str, str]:
    """Return (week_start_monday, week_end, week_sunday) as ISO dates.

    When the target week contains `today`, `week_end` stops at `today`
    so weekly reports cover Monday -> Today rather than empty future days.
    """
    if isinstance(anchor_date, datetime.date):
        anchor = anchor_date
    else:
        anchor = datetime.date.fromisoformat(PageStore.validate_date(anchor_date))
    ref_today = today or datetime.date.today()
    week_start = anchor - datetime.timedelta(days=anchor.weekday())
    week_sunday = week_start + datetime.timedelta(days=6)
    if week_start <= ref_today <= week_sunday:
        week_end = min(week_sunday, ref_today)
    else:
        week_end = week_sunday
    return week_start.isoformat(), week_end.isoformat(), week_sunday.isoformat()


@dataclass(slots=True)
class WeeklySummary:
    week_start: str
    week_end: str
    title: str
    markdown: str
    html: str
    model: str
    generated_at: str
    source_hash: str = ""
    days_logged: int = 0
    emailed_at: str | None = None


class WeeklyReportStore:
    """Stores persisted Monday-to-Sunday/Today weekly reports under weekly_reports/."""

    def __init__(self, base_dir: Path | str | None = None) -> None:
        self.base_dir = Path(base_dir) if base_dir is not None else resolve_data_dir()
        self.weekly_dir = self.base_dir / "weekly_reports"

    def summary_json_path(self, week_start: str) -> Path:
        return self.weekly_dir / f"{PageStore.validate_date(week_start)}.json"

    def summary_md_path(self, week_start: str) -> Path:
        return self.weekly_dir / f"{PageStore.validate_date(week_start)}.md"

    def summary_html_path(self, week_start: str) -> Path:
        return self.weekly_dir / f"{PageStore.validate_date(week_start)}.html"

    def load_weekly(self, week_start: str) -> WeeklySummary | None:
        valid_start = PageStore.validate_date(week_start)
        json_path = self.summary_json_path(valid_start)
        if not json_path.is_file():
            return None
        try:
            data = json.loads(json_path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        markdown = data.get("markdown", "")
        if not isinstance(markdown, str) or not markdown.strip():
            return None
        week_end = data.get("week_end")
        if not isinstance(week_end, str):
            week_end = valid_start
        title = data.get("title")
        html = data.get("html")
        model = data.get("model")
        generated_at = data.get("generated_at")
        source_hash = data.get("source_hash")
        days_logged = data.get("days_logged", 0)
        emailed_at = data.get("emailed_at")
        try:
            days_count = int(days_logged)
        except (TypeError, ValueError):
            days_count = 0
        return WeeklySummary(
            week_start=valid_start,
            week_end=week_end,
            title=title if isinstance(title, str) and title else "Weekly Summary",
            markdown=markdown,
            html=html if isinstance(html, str) else "",
            model=model if isinstance(model, str) else "",
            generated_at=generated_at if isinstance(generated_at, str) else "",
            source_hash=source_hash if isinstance(source_hash, str) else "",
            days_logged=max(0, days_count),
            emailed_at=emailed_at if isinstance(emailed_at, str) and emailed_at else None,
        )

    def save_weekly(
        self,
        week_start: str,
        week_end: str,
        title: str,
        markdown: str,
        html: str,
        model: str,
        *,
        source_hash: str = "",
        days_logged: int = 0,
        emailed_at: str | None = None,
    ) -> WeeklySummary:
        valid_start = PageStore.validate_date(week_start)
        valid_end = PageStore.validate_date(week_end)
        summary = WeeklySummary(
            week_start=valid_start,
            week_end=valid_end,
            title=title,
            markdown=markdown,
            html=html,
            model=model,
            generated_at=_now_iso(),
            source_hash=source_hash,
            days_logged=max(0, int(days_logged)),
            emailed_at=emailed_at,
        )
        _atomic_write_text(
            self.summary_json_path(valid_start),
            json.dumps(asdict(summary), indent=2, ensure_ascii=False) + "\n",
        )
        _atomic_write_text(self.summary_md_path(valid_start), markdown)
        _atomic_write_text(self.summary_html_path(valid_start), html)
        return summary

    def mark_weekly_emailed(self, week_start: str) -> WeeklySummary | None:
        valid_start = PageStore.validate_date(week_start)
        existing = self.load_weekly(valid_start)
        if existing is None:
            return None
        updated = WeeklySummary(
            week_start=existing.week_start,
            week_end=existing.week_end,
            title=existing.title,
            markdown=existing.markdown,
            html=existing.html,
            model=existing.model,
            generated_at=existing.generated_at,
            source_hash=existing.source_hash,
            days_logged=existing.days_logged,
            emailed_at=_now_iso(),
        )
        _atomic_write_text(
            self.summary_json_path(valid_start),
            json.dumps(asdict(updated), indent=2, ensure_ascii=False) + "\n",
        )
        return updated

    def list_weeks(self) -> list[str]:
        if not self.weekly_dir.is_dir():
            return []
        weeks: list[str] = []
        for entry in self.weekly_dir.iterdir():
            if not entry.is_file() or entry.suffix != ".json":
                continue
            try:
                valid = PageStore.validate_date(entry.stem)
            except ValueError:
                continue
            weeks.append(valid)
        weeks.sort(reverse=True)
        return weeks


_REPORT_MIME_BY_EXT = {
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


@dataclass(slots=True)
class ProfileReport:
    id: str
    original_name: str
    stored_name: str
    mime_type: str
    sha256: str
    uploaded_at: str
    report_date: str | None = None
    extracted_summary: str = ""
    extracted_model: str = ""
    extracted_at: str | None = None


class ProfileReportStore:
    """Stores persistent body checkup / lab report files and their extracted summaries."""

    def __init__(self, base_dir: Path | str | None = None) -> None:
        self.base_dir = Path(base_dir) if base_dir is not None else resolve_data_dir()
        self.reports_dir = self.base_dir / "profile_docs"
        self.index_path = self.reports_dir / "reports.json"

    @staticmethod
    def _validate_stored_name(filename: str) -> str:
        if (
            not isinstance(filename, str)
            or not filename
            or "/" in filename
            or "\\" in filename
            or ".." in filename
            or filename in (".", "..")
        ):
            raise ValueError(f"Invalid report filename: {filename!r}")
        return filename

    def report_path(self, stored_name: str) -> Path:
        return self.reports_dir / self._validate_stored_name(stored_name)

    @staticmethod
    def _guess_report_mime(ext: str) -> str:
        norm = PageStore._normalize_ext(ext)
        if norm not in _REPORT_MIME_BY_EXT:
            raise ValueError(f"Unsupported report file type: {ext!r}")
        return _REPORT_MIME_BY_EXT[norm]

    def _load_entries(self) -> list[ProfileReport]:
        if not self.index_path.is_file():
            return []
        try:
            raw = json.loads(self.index_path.read_text(encoding="utf-8"))
        except Exception:
            return []
        if not isinstance(raw, list):
            return []
        items: list[ProfileReport] = []
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            stored_name = entry.get("stored_name", "")
            try:
                path = self.report_path(stored_name)
            except ValueError:
                continue
            if not path.is_file():
                continue
            report_id = entry.get("id")
            original_name = entry.get("original_name")
            mime_type = entry.get("mime_type")
            sha256 = entry.get("sha256")
            uploaded_at = entry.get("uploaded_at")
            if not all(
                isinstance(v, str) and v
                for v in (report_id, original_name, mime_type, sha256, uploaded_at)
            ):
                continue
            report_date = entry.get("report_date")
            if isinstance(report_date, str):
                try:
                    report_date = PageStore.validate_date(report_date)
                except ValueError:
                    report_date = None
            else:
                report_date = None
            extracted_summary = entry.get("extracted_summary")
            extracted_model = entry.get("extracted_model")
            extracted_at = entry.get("extracted_at")
            items.append(
                ProfileReport(
                    id=report_id,
                    original_name=original_name,
                    stored_name=stored_name,
                    mime_type=mime_type,
                    sha256=sha256,
                    uploaded_at=uploaded_at,
                    report_date=report_date,
                    extracted_summary=extracted_summary if isinstance(extracted_summary, str) else "",
                    extracted_model=extracted_model if isinstance(extracted_model, str) else "",
                    extracted_at=extracted_at if isinstance(extracted_at, str) and extracted_at else None,
                )
            )
        return items

    def _save_entries(self, items: list[ProfileReport]) -> None:
        if not items:
            if self.index_path.exists():
                self.index_path.unlink(missing_ok=True)
            return
        _atomic_write_text(
            self.index_path,
            json.dumps([asdict(item) for item in items], indent=2, ensure_ascii=False) + "\n",
        )

    def list_reports(self) -> list[ProfileReport]:
        items = self._load_entries()
        items.sort(key=lambda item: (item.report_date or item.uploaded_at[:10], item.uploaded_at))
        return items

    def add_report_bytes(self, original_name: str, data: bytes) -> tuple[ProfileReport, str]:
        if not data:
            raise ValueError("Selected report file is empty.")
        clean_name = Path(original_name).name.strip() or "report"
        suffix = Path(clean_name).suffix.lower()
        if not suffix:
            suffix = ".pdf" if data.startswith(b"%PDF") else ".jpg"
            clean_name = f"{clean_name}{suffix}"
        mime_type = self._guess_report_mime(suffix)
        digest = hashlib.sha256(data).hexdigest()

        items = self._load_entries()
        for existing in items:
            if existing.sha256 == digest:
                return existing, "duplicate"

        status = "added"
        remaining: list[ProfileReport] = []
        for existing in items:
            if existing.original_name.lower() == clean_name.lower():
                status = "replaced"
                try:
                    self.report_path(existing.stored_name).unlink(missing_ok=True)
                except ValueError:
                    pass
            else:
                remaining.append(existing)

        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        token = uuid.uuid4().hex[:6]
        stored_name = f"{stamp}_{token}{PageStore._normalize_ext(suffix)}"
        _atomic_write_bytes(self.report_path(stored_name), data)

        created = ProfileReport(
            id=uuid.uuid4().hex[:10],
            original_name=clean_name,
            stored_name=stored_name,
            mime_type=mime_type,
            sha256=digest,
            uploaded_at=_now_iso(),
        )
        remaining.append(created)
        self._save_entries(remaining)
        return created, status

    def add_report_file(
        self,
        source_path: str | Path,
        original_name: str | None = None,
    ) -> tuple[ProfileReport, str]:
        src = Path(source_path)
        if not src.is_file():
            raise FileNotFoundError(f"Source report does not exist: {src}")
        return self.add_report_bytes(original_name or src.name, src.read_bytes())

    def save_extraction(
        self,
        report_id: str,
        extracted_summary: str,
        model: str,
        report_date: str | None = None,
    ) -> ProfileReport | None:
        valid_date: str | None = None
        if report_date:
            try:
                valid_date = PageStore.validate_date(report_date)
            except ValueError:
                valid_date = None

        items = self._load_entries()
        updated_item: ProfileReport | None = None
        for idx, item in enumerate(items):
            if item.id == report_id:
                updated_item = ProfileReport(
                    id=item.id,
                    original_name=item.original_name,
                    stored_name=item.stored_name,
                    mime_type=item.mime_type,
                    sha256=item.sha256,
                    uploaded_at=item.uploaded_at,
                    report_date=valid_date,
                    extracted_summary=extracted_summary.strip(),
                    extracted_model=model,
                    extracted_at=_now_iso(),
                )
                items[idx] = updated_item
                break
        if updated_item is None:
            return None
        self._save_entries(items)
        return updated_item

    def remove_report(self, report_id: str) -> bool:
        items = self._load_entries()
        kept: list[ProfileReport] = []
        removed = False
        for item in items:
            if item.id == report_id:
                removed = True
                try:
                    self.report_path(item.stored_name).unlink(missing_ok=True)
                except ValueError:
                    pass
            else:
                kept.append(item)
        if not removed:
            return False
        self._save_entries(kept)
        if not kept and self.reports_dir.is_dir():
            try:
                self.reports_dir.rmdir()
            except OSError:
                pass
        return True

    def build_reports_context(self) -> str:
        extracted = [item for item in self.list_reports() if item.extracted_summary.strip()]
        if not extracted:
            return ""
        lines: list[str] = []
        last_idx = len(extracted) - 1
        for idx, item in enumerate(extracted):
            date_label = item.report_date or item.uploaded_at[:10]
            latest_tag = " (Latest)" if idx == last_idx else ""
            compact = " | ".join(
                part.strip() for part in item.extracted_summary.splitlines() if part.strip()
            )
            lines.append(f"- [{date_label}{latest_tag} · {item.original_name}] {compact}")
        return "\n".join(lines)
