# TODO — Future Enhancements

## 1. Photo Capture Timestamp from EXIF (`v0.3.1+`)
- When importing an older photo from the phone gallery (for example, a meal photo taken at `10:30` and logged later at `12:50`), read the JPEG EXIF `DateTimeOriginal` / `DateTimeDigitized` tag in pure Python (`src/storage.py` or `src/gemini_service.py`) without extra binary dependencies.
- Save the extracted capture time alongside the photo metadata so Gemini knows when the photo was actually taken rather than only using the import timestamp (`YYYYMMDD_HHMMSS` filename).

## 2. Optional 1-Line Time / Note Override in Photo Preview
- Inside the photo preview dialog, allow adding an optional 1-line note or time override (e.g., `"10:30 breakfast"`), useful when sharing screenshots, cropped images, or WhatsApp-forwarded photos whose EXIF metadata was stripped.

## 3. Backup & Signing Improvements
- Custom date-window PDF and ZIP export (with Diet / Workouts / Images toggles) shipped in `v0.7.0`; one-tap `.zip` restore remains.
- Configure a permanent Android upload/release keystore in `pyproject.toml` instead of relying on debug key signing across devices.

## 4. HTML Email Horizontal Dividers (`<hr>`)
- Render Markdown `---` lines cleanly as thin `<hr>` dividers in `render_summary_html` (`src/gemini_service.py`) instead of literal dashes.
