# Daily Log (v0.2.0)

A calm, distraction-free daily activity and photo log built with Python and [Flet](https://flet.dev).
Each calendar date has a single page with auto-saved notes, locally stored photos, on-demand Gemini summaries, and optional on-demand email export.

## Features

- **Single page per date:** Navigate between days with `<` / `>` or tap the date pill to jump anywhere.
- **Auto-saved notes & local photos:** Notes save automatically (`page.json` + `notes.txt`), and camera/gallery photos are copied locally into `photos/`.
- **On-demand Gemini summary:** Tap **Summary** whenever you want Gemini to turn your day's notes and photos (meals, workouts, Strava/Fitbit screenshots) into a clean, readable summary and HTML report — nothing runs on a timer.
- **Optional on-demand email:** Tap **Email** inside the Summary popup when you want to send that day's summary via SMTP (e.g. Gmail App Password).

## Setup (Optional Gemini & Email)

1. Tap the **Settings** gear icon in the top-right corner.
2. Paste your Gemini API key from [Google AI Studio](https://aistudio.google.com/apikey) and pick your preferred model (default: `gemini-3.5-flash-lite`, with automatic fallback).
3. *(Optional)* Fill in your SMTP email, App Password, and recipient email if you want to use **Email** from the Summary popup.

## Run on Desktop (Linux)

```bash
.venv/bin/flet run src/main.py
```

Or run in a browser:

```bash
.venv/bin/flet run --web src/main.py
```

## Build Android APK

```bash
.venv/bin/flet build apk --build-number 2 --yes
```

## Where Data Is Stored

- **Android / packaged Flet app:** stored inside the app's durable private storage (`FLET_APP_STORAGE_DATA`) in `settings.json` and `pages/<YYYY-MM-DD>/`.
- **Local development:** stored in `./local_data/` (`settings.json` and `pages/<YYYY-MM-DD>/` containing `page.json`, `notes.txt`, `photos/`, and generated `summary.json`, `summary.md`, `summary.html`).

## Run Tests

```bash
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
```
