from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"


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
        return AppSettings(
            gemini_api_key=_str("gemini_api_key", ""),
            gemini_model=_str("gemini_model", DEFAULT_GEMINI_MODEL) or DEFAULT_GEMINI_MODEL,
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
class DayPage:
    date: str
    text: str = ""
    photos: list[str] = field(default_factory=list)
    updated_at: str | None = None


@dataclass(slots=True)
class DaySummary:
    date: str
    title: str
    markdown: str
    html: str
    model: str
    generated_at: str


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
            return DayPage(date=valid_date, text="", photos=[], updated_at=None)

        data = json.loads(json_path.read_text(encoding="utf-8"))
        text = data.get("text", "")
        if not isinstance(text, str):
            text = ""
        photos = self._existing_photos(valid_date, data.get("photos", []))
        updated_at = data.get("updated_at")
        if not isinstance(updated_at, str):
            updated_at = None
        return DayPage(date=valid_date, text=text, photos=photos, updated_at=updated_at)

    def _save_page_state(self, valid_date: str, text: str, photos: list[str]) -> DayPage:
        pdir = self.page_dir(valid_date)
        has_summary = self.summary_json_path(valid_date).is_file()
        if text.strip() == "" and not photos and not has_summary:
            if pdir.exists():
                shutil.rmtree(pdir)
            return DayPage(date=valid_date, text="", photos=[], updated_at=None)

        updated_at = _now_iso()
        payload = {
            "date": valid_date,
            "text": text,
            "photos": list(photos),
            "updated_at": updated_at,
        }
        _atomic_write_text(
            pdir / "page.json",
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        )
        _atomic_write_text(pdir / "notes.txt", text)
        return DayPage(
            date=valid_date,
            text=text,
            photos=list(photos),
            updated_at=updated_at,
        )

    def save_text(self, date_str: str, text: str) -> DayPage:
        page = self.load_page(date_str)
        return self._save_page_state(page.date, text, page.photos)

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
        self._save_page_state(valid_date, page.text, photos)
        return filename

    def add_photo_bytes(self, date_str: str, data: bytes, ext: str = ".jpg") -> str:
        valid_date = self.validate_date(date_str)
        filename = self._unique_photo_filename(ext)
        dst = self.photo_path(valid_date, filename)
        _atomic_write_bytes(dst, data)

        page = self.load_page(valid_date)
        photos = [*page.photos, filename]
        self._save_page_state(valid_date, page.text, photos)
        return filename

    def remove_photo(self, date_str: str, filename: str) -> DayPage:
        valid_date = self.validate_date(date_str)
        target = self.photo_path(valid_date, filename)
        if target.is_file():
            target.unlink()

        page = self.load_page(valid_date)
        remaining = [item for item in page.photos if item != filename]
        return self._save_page_state(valid_date, page.text, remaining)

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
        return DaySummary(
            date=valid_date,
            title=title if isinstance(title, str) and title else "Daily Summary",
            markdown=markdown,
            html=html if isinstance(html, str) else "",
            model=model if isinstance(model, str) else "",
            generated_at=generated_at if isinstance(generated_at, str) else "",
        )

    def save_summary(
        self,
        date_str: str,
        title: str,
        markdown: str,
        html: str,
        model: str,
    ) -> DaySummary:
        valid_date = self.validate_date(date_str)
        generated_at = _now_iso()
        summary = DaySummary(
            date=valid_date,
            title=title,
            markdown=markdown,
            html=html,
            model=model,
            generated_at=generated_at,
        )
        _atomic_write_text(
            self.summary_json_path(valid_date),
            json.dumps(asdict(summary), indent=2, ensure_ascii=False) + "\n",
        )
        _atomic_write_text(self.summary_md_path(valid_date), markdown)
        _atomic_write_text(self.summary_html_path(valid_date), html)
        return summary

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
