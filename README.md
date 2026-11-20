# Daily Log (v1)

A calm, distraction-free daily activity and photo log built with Python and [Flet](https://flet.dev).
Each calendar date has a single page with auto-saved notes and locally stored photos.

## Run on Desktop (Linux)

```bash
.venv/bin/flet run src/main.py
```

Or run in a browser:

```bash
.venv/bin/flet run --web src/main.py
```

## Test on Android Phone via Flet Mobile App

Install the **Flet** app from Google Play on your phone (on the same Wi-Fi), then run:

```bash
.venv/bin/flet run --android src/main.py
```

## Build a Standalone Android APK (later)

Once Flutter and the Android SDK are installed on your machine:

```bash
.venv/bin/flet build apk
```

## Where Pages Are Stored

- **Android / packaged Flet app:** stored inside the app's durable data directory (`FLET_APP_STORAGE_DATA`) under `pages/<YYYY-MM-DD>/`.
- **Local development:** stored in `./local_data/pages/<YYYY-MM-DD>/`, with:
  - `page.json` (notes, photo list, last updated timestamp)
  - `notes.txt` (plain-text mirror of the day's notes)
  - `photos/` (copied images so deleting originals from your gallery won't break saved pages)

## Run Tests

```bash
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
```
