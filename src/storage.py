from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import uuid
from dataclasses import dataclass, field
from pathlib import Path

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def resolve_data_dir() -> Path:
    """Return the persistent directory for daily pages.

    Uses Flet's FLET_APP_STORAGE_DATA when running as a packaged app
    (such as on Android), and falls back to ./local_data during local dev.
    """
    env_dir = os.environ.get("FLET_APP_STORAGE_DATA", "").strip()
    if env_dir:
        return Path(env_dir)
    return Path(__file__).resolve().parent.parent / "local_data"


@dataclass(slots=True)
class DayPage:
    date: str
    text: str = ""
    photos: list[str] = field(default_factory=list)
    updated_at: str | None = None


@dataclass(slots=True)
class PageSummary:
    date: str
    snippet: str
    photo_count: int
    updated_at: str | None = None


class PageStore:
    """Stores one folder per date containing notes and copied photo files."""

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

    @staticmethod
    def _now_iso() -> str:
        return datetime.datetime.now().astimezone().isoformat(timespec="seconds")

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

    @staticmethod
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

    @staticmethod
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
        if text.strip() == "" and not photos:
            if pdir.exists():
                shutil.rmtree(pdir)
            return DayPage(date=valid_date, text="", photos=[], updated_at=None)

        updated_at = self._now_iso()
        payload = {
            "date": valid_date,
            "text": text,
            "photos": list(photos),
            "updated_at": updated_at,
        }
        self._atomic_write_text(
            pdir / "page.json",
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        )
        self._atomic_write_text(pdir / "notes.txt", text)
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
        self._atomic_write_bytes(dst, data)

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
            if page.text.strip() == "" and not page.photos:
                continue
            summaries.append(
                PageSummary(
                    date=valid_date,
                    snippet=self._make_snippet(page.text),
                    photo_count=len(page.photos),
                    updated_at=page.updated_at,
                )
            )
        summaries.sort(key=lambda s: s.date, reverse=True)
        return summaries
