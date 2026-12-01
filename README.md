# NaaLog (`v0.7.1`)

**NaaLog** (*నా లాగ్* — "my log") is a calm, distraction-free daily fitness, diet, and photo log built with Python and [Flet](https://flet.dev).
Designed like quick keep-style daily notes: jot meals, workouts, sets/weights, or snap photos anytime, and let Gemini compile daily or weekly reports whenever you want.

## Features

- **Calm note-first editor:** Navigate dates with `<` / `>`, jump via the date pill, or view **Saved Pages**. Notes auto-save locally (`page.json` + `notes.txt`), auto-lock into blocks to prevent accidental edits (double-tap any block to unlock/edit), and support quiet draft undo.
- **Local camera & gallery photos:** Capture or import photos straight into date-scoped storage (`photos/`) with zero cloud lock-in.
- **On-demand Gemini summaries & check-ins:** Tap **Summary** for a mid-day **Check-in** (before `23:30`) or **Day Wrap-up** (after `23:30` or for past dates), combining your typed notes, workout/smartwatch screenshots, meal photos, body targets, and uploaded lab/BCA reports.
- **Body checkup & lab reports vault:** Upload multiple PDF/image checkup reports (such as Cult BCA scans or bloodwork) in **Settings** with SHA-256 deduplication and persistent Gemini extraction.
- **Monday → Today weekly report:** Open **Weekly** (from **Summary** or **Pages**) for normalized weights progression, daily averages, 1-tap **WhatsApp Copy**, and formatted **HTML Email**.
- **Optional automatic morning email:** Sends yesterday's wrap-up HTML email (with inline CID photos) once via SMTP (e.g., Gmail App Password) when enabled in **Settings**.
- **Custom date-window PDF & ZIP export:** Open **Pages → Export** (or **Settings → Export PDF / ZIP**) to export any custom date range (`This Week`, `Last 7d`, `Last 30d`, `All`, or custom `From` / `To`) as a formatted **PDF** or **ZIP** archive with **Diet**, **Workouts**, and **Images** Yes/No toggles and Android **Download** / **Share**.

## Android APK

Download the latest APK from [GitHub Releases](https://github.com/HimaSagar12/naalog/releases).
*(Upgrades in place over prior builds sharing `com.sagar.fitness_log`, preserving all existing on-device notes, photos, and reports.)*

## Setup (Optional Gemini & Email)

1. Tap the **Settings** gear icon in the top-right corner.
2. Paste your Gemini API key from [Google AI Studio](https://aistudio.google.com/apikey), pick a model (default `gemini-3.8-flash`), and optionally add your body profile, goals, or BCA/lab PDFs.
3. *(Optional)* Fill in your SMTP sender email, App Password, and recipient email to send daily or weekly HTML reports.

## Run Locally

```bash
.venv/bin/flet run src/main.py
```

Or run in a web browser:

```bash
.venv/bin/flet run --web src/main.py
```

## Build Android APK

```bash
.venv/bin/flet build apk --build-number 12 --yes
```

## Where Data Is Stored

- **Android / packaged app:** private durable app storage (`FLET_APP_STORAGE_DATA`) containing `settings.json`, `pages/<YYYY-MM-DD>/`, `weekly_reports/`, and `profile_docs/`.
- **Local development:** `./local_data/` (ignored by git).

## Run Tests

```bash
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
```
