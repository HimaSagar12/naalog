from __future__ import annotations

import base64
import io
import json
import re
import struct
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path
from unittest import mock

from exporter import (
    ExportOptions,
    build_export,
    collect_export_days,
    compute_export_stats,
    filter_summary_markdown,
    get_all_data_bounds,
    validate_export_options,
)
from pdf_writer import PdfDocument, load_pdf_image
from storage import PageStore

_SAMPLE_JPEG_40X20 = base64.b64decode(
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAUDBAQEAwUEBAQFBQUGBwwIBwcHBw8LCwkMEQ8SEhEP"
    "ERETFhwXExQaFRERGCEYGh0dHx8fExciJCIeJBweHx7/2wBDAQUFBQcGBw4ICA4eFBEUHh4eHh4e"
    "Hh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh7/wAARCAAUACgDASIA"
    "AhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQA"
    "AAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3"
    "ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWm"
    "p6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEA"
    "AwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSEx"
    "BhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElK"
    "U1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3"
    "uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwDHoooq"
    "D4IKKKKACiiigAooooAKKKKACiiigD//2Q=="
)


def _with_exif_orientation(jpeg_bytes: bytes, orientation: int) -> bytes:
    tiff = (
        b"II*\x00"
        + struct.pack("<I", 8)
        + struct.pack("<H", 1)
        + struct.pack("<HHII", 0x0112, 3, 1, orientation)
        + struct.pack("<I", 0)
    )
    payload = b"Exif\x00\x00" + tiff
    app1 = b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload
    return jpeg_bytes[:2] + app1 + jpeg_bytes[2:]


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)


def _make_png_rgb_or_rgba(width: int, height: int, *, alpha: bool) -> bytes:
    color_type = 6 if alpha else 2
    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        for x in range(width):
            raw.extend((40, 120 + (y * 10) % 100, 95))
            if alpha:
                raw.append(128 if x % 2 == 0 else 255)
    idat = zlib.compress(bytes(raw))
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def _make_png_palette(width: int, height: int) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 3, 0, 0, 0)
    plte = bytes((255, 0, 0, 40, 150, 100))
    trns = bytes((128, 255))
    raw = bytearray()
    for _ in range(height):
        raw.append(0)
        for x in range(width):
            raw.append(x % 2)
    idat = zlib.compress(bytes(raw))
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"PLTE", plte)
        + _png_chunk(b"tRNS", trns)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def _extract_pdf_streams_text(pdf_bytes: bytes) -> str:
    texts: list[str] = []
    for match in re.finditer(
        rb"<< /Filter /FlateDecode /Length \d+ >>\nstream\n(.*?)\nendstream",
        pdf_bytes,
        flags=re.DOTALL,
    ):
        decompressed = zlib.decompress(match.group(1))
        texts.append(decompressed.decode("latin1"))
    return "\n".join(texts)


_SAMPLE_WRAPUP_MD = """# Push Day & High-Protein Recomp

## Quick Snapshot
- **Training:** Push Session (Chest, Shoulders, Triceps)
- **Cardio / Activity:** 15 min Treadmill · 7,200 steps
- **Est. Nutrition:** ~1,950 kcal · ~136g protein
- **Calorie Balance:** Moderate deficit (~214 kcal below target)
- **Energy / Recovery:** Felt rested after 7.5h sleep

## Workout Breakdown
| Exercise | Sets × Reps | Weight / Notes |
| --- | --- | --- |
| Chest Press | 2 × 12<br>1 × 12 | 30 lbs<br>40 lbs |
| Overhead Press | 3 × 12 | 15 kg |

## Diet & Meals
| Meal / Time | Food & Portion | Est. Calories & Protein |
| --- | --- | --- |
| 08:14 · Breakfast | 3 boiled eggs | ~210 kcal · ~18g P |
| 13:16 · Lunch | 162g rice + 138g chicken | ~615 kcal · ~56g P |

- **Est. Daily Totals:** ~1,950 kcal · ~136g protein · ~225g carbs · ~54g fat

## Coaching Takeaways
1. **Target Intake & Protein Distribution:** Supports your 70.1 kg body weight cleanly. Keep dinner portions balanced.
2. **Progressive Overload:** Move Chest Press working sets to 40 lbs next session after hitting 12 reps comfortably.
3. **Caffeine Timing Check:** Keep tea before 17:00 for better sleep recovery.
"""

_SAMPLE_CHECKIN_MD = """# Morning Lift & Protein Check-in

## So Far Today
- **Training So Far:** Barbell Shrugs 3×10 @ 20 kg
- **Est. Nutrition So Far:** ~650 kcal · ~45g protein
- **Remaining Gap:** ~1,300 kcal and ~90g protein remaining

## Workout So Far
| Exercise | Sets × Reps | Weight / Notes |
| --- | --- | --- |
| Barbell Shrugs | 3 × 10 | 20 kg |

## Meals So Far
| Meal / Time | Food & Portion | Est. Calories & Protein |
| --- | --- | --- |
| 09:00 · Breakfast | 3 eggs + oats | ~450 kcal · ~30g P |

## For the Rest of Today
- Add 150g chicken or paneer at lunch to close the protein gap.
- Add 15 min brisk incline walk after work if energy feels good.
"""


class ExporterTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = PageStore(Path(self._tmp.name))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_validate_export_options_rejects_invalid_inputs(self) -> None:
        with self.assertRaises(ValueError):
            validate_export_options(ExportOptions("2026-11-28", "2026-11-25"))
        with self.assertRaises(ValueError):
            validate_export_options(ExportOptions("2026-11-20", "2026-11-25", fmt="docx"))
        with self.assertRaises(ValueError):
            validate_export_options(
                ExportOptions(
                    "2026-11-20",
                    "2026-11-25",
                    include_images=False,
                    include_diet=False,
                    include_workouts=False,
                )
            )
        with self.assertRaises(ValueError):
            build_export(self.store, ExportOptions("2026-11-20", "2026-11-25"))

    def test_collect_export_days_bounds_and_stats(self) -> None:
        self.store.commit_draft("2026-11-20", "Outside early")
        self.store.commit_draft("2026-11-24", "Breakfast eggs + squats")
        self.store.save_summary(
            "2026-11-24",
            title="Squats & Eggs",
            markdown=_SAMPLE_WRAPUP_MD,
            html="<html></html>",
            model="gemini-3.8-flash",
        )
        self.store.add_photo_bytes("2026-11-24", _SAMPLE_JPEG_40X20, ext=".jpg")
        self.store.commit_draft("2026-11-26", "Dal rice + treadmill")
        self.store.add_photo_bytes("2026-11-26", _make_png_rgb_or_rgba(12, 8, alpha=True), ext=".png")
        self.store.commit_draft("2026-11-30", "Outside late")
        # Empty folder should be ignored
        self.store.save_draft("2026-11-25", "")

        self.assertEqual(get_all_data_bounds(self.store), ("2026-11-20", "2026-11-30"))
        days = collect_export_days(self.store, "2026-11-24", "2026-11-26")
        self.assertEqual([d.date for d in days], ["2026-11-24", "2026-11-26"])

        stats = compute_export_stats(self.store, "2026-11-24", "2026-11-26")
        self.assertEqual(stats.days_logged, 2)
        self.assertEqual(stats.summaries_count, 1)
        self.assertEqual(stats.unsummarized_count, 1)
        self.assertEqual(stats.photo_count, 2)
        self.assertGreater(stats.photo_bytes, 100)

        with self.assertRaises(ValueError):
            build_export(
                self.store,
                ExportOptions(
                    "2026-11-20",
                    "2026-11-20",
                    include_images=True,
                    include_diet=False,
                    include_workouts=False,
                ),
            )

    def test_filter_summary_markdown_wrapup_and_checkin(self) -> None:
        both = filter_summary_markdown(_SAMPLE_WRAPUP_MD, include_diet=True, include_workouts=True)
        self.assertIn("## Workout Breakdown", both)
        self.assertIn("## Diet & Meals", both)

        neither = filter_summary_markdown(_SAMPLE_WRAPUP_MD, include_diet=False, include_workouts=False)
        self.assertEqual(neither, "")

        diet_only = filter_summary_markdown(_SAMPLE_WRAPUP_MD, include_diet=True, include_workouts=False)
        self.assertIn("## Diet & Meals", diet_only)
        self.assertIn("**Est. Nutrition:**", diet_only)
        self.assertIn("**Calorie Balance:**", diet_only)
        self.assertNotIn("## Workout Breakdown", diet_only)
        self.assertNotIn("**Training:**", diet_only)
        self.assertNotIn("**Cardio / Activity:**", diet_only)
        self.assertIn("Target Intake & Protein Distribution", diet_only)
        self.assertIn("Caffeine Timing Check", diet_only)
        self.assertNotIn("Progressive Overload", diet_only)

        workout_only = filter_summary_markdown(_SAMPLE_WRAPUP_MD, include_diet=False, include_workouts=True)
        self.assertIn("## Workout Breakdown", workout_only)
        self.assertIn("**Training:**", workout_only)
        self.assertIn("**Cardio / Activity:**", workout_only)
        self.assertIn("**Energy / Recovery:**", workout_only)
        self.assertNotIn("## Diet & Meals", workout_only)
        self.assertNotIn("**Est. Nutrition:**", workout_only)
        self.assertNotIn("**Calorie Balance:**", workout_only)
        self.assertIn("Progressive Overload", workout_only)
        self.assertNotIn("Target Intake & Protein Distribution", workout_only)
        self.assertNotIn("Caffeine Timing Check", workout_only)

        checkin_workouts = filter_summary_markdown(
            _SAMPLE_CHECKIN_MD, include_diet=False, include_workouts=True
        )
        self.assertIn("## Workout So Far", checkin_workouts)
        self.assertNotIn("## Meals So Far", checkin_workouts)
        self.assertNotIn("Remaining Gap", checkin_workouts)
        self.assertIn("brisk incline walk", checkin_workouts)
        self.assertNotIn("150g chicken", checkin_workouts)

    def test_pure_python_image_loaders_and_placeholder_fallback(self) -> None:
        jpeg_path = Path(self.store.base_dir) / "oriented.jpg"
        jpeg_path.write_bytes(_with_exif_orientation(_SAMPLE_JPEG_40X20, 6))
        loaded_jpeg = load_pdf_image(jpeg_path)
        self.assertIsNotNone(loaded_jpeg)
        assert loaded_jpeg is not None
        self.assertEqual((loaded_jpeg.width, loaded_jpeg.height), (40, 20))
        self.assertEqual(loaded_jpeg.orientation, 6)
        self.assertEqual(loaded_jpeg.display_size, (20, 40))

        png_rgba_path = Path(self.store.base_dir) / "rgba.png"
        png_rgba_path.write_bytes(_make_png_rgb_or_rgba(10, 6, alpha=True))
        loaded_rgba = load_pdf_image(png_rgba_path)
        self.assertIsNotNone(loaded_rgba)
        assert loaded_rgba is not None
        self.assertEqual(loaded_rgba.filter_name, "/FlateDecode")
        self.assertEqual((loaded_rgba.width, loaded_rgba.height), (10, 6))

        png_pal_path = Path(self.store.base_dir) / "pal.png"
        png_pal_path.write_bytes(_make_png_palette(8, 5))
        loaded_pal = load_pdf_image(png_pal_path)
        self.assertIsNotNone(loaded_pal)
        assert loaded_pal is not None
        self.assertEqual((loaded_pal.width, loaded_pal.height), (8, 5))

        doc = PdfDocument()
        doc.draw_photo_grid([(jpeg_path, "Portrait JPG"), (png_rgba_path, "Alpha PNG")])
        bad_img = Path(self.store.base_dir) / "broken.webp"
        bad_img.write_bytes(b"RIFF\x00\x00\x00\x00WEBP")
        with mock.patch.dict("sys.modules", {"PIL": None}):
            doc.draw_photo_grid([(bad_img, "Fallback WebP")])
        raw_pdf = doc.build(footer_left="Test Export")
        stream_text = _extract_pdf_streams_text(raw_pdf)
        self.assertIn("Image preview unavailable", stream_text)
        self.assertIn("/Im1 Do", stream_text)
        self.assertIn("/Im2 Do", stream_text)
        # Orientation 6 rotated matrix uses 0.00 diagonal coefficients
        self.assertRegex(stream_text, r"0\.00 -\d+\.\d+ \d+\.\d+ 0\.00 .* /Im1 Do")

    def test_pdf_export_structure_xref_filters_and_unicode(self) -> None:
        self.store.commit_draft("2026-11-25", "Push + chicken + lunch ₹250 → strong")
        md_with_unicode = (
            _SAMPLE_WRAPUP_MD
            + "\n- Paid ₹250 → healthy meal 😄 · *steady* effort `2×12 @ 30 lbs`\n\n---\n"
        )
        self.store.save_summary(
            "2026-11-25",
            title="Push Day & Meals",
            markdown=md_with_unicode,
            html="<h1>Push</h1>",
            model="gemini-3.8-flash",
        )
        self.store.add_photo_bytes("2026-11-25", _with_exif_orientation(_SAMPLE_JPEG_40X20, 6), ext=".jpg")
        self.store.add_photo_bytes("2026-11-25", _make_png_rgb_or_rgba(16, 12, alpha=True), ext=".png")

        full_pdf = build_export(
            self.store,
            ExportOptions(
                start_date="2026-11-25",
                end_date="2026-11-25",
                fmt="pdf",
                include_images=True,
                include_diet=True,
                include_workouts=True,
            ),
            body_profile="28M, 178cm, 70.1kg",
            fitness_goal="Lean recomp",
        )
        self.assertEqual(full_pdf.filename, "naalog_2026-11-25.pdf")
        self.assertEqual(full_pdf.mime_type, "application/pdf")
        self.assertTrue(full_pdf.data.startswith(b"%PDF-1.4\n"))
        self.assertTrue(full_pdf.data.endswith(b"%%EOF\n"))

        # Verify every xref entry offset actually points to `<obj_id> 0 obj`
        xref_pos = int(re.search(rb"startxref\n(\d+)\n%%EOF", full_pdf.data).group(1))
        xref_block = full_pdf.data[xref_pos:].decode("ascii")
        entries = re.findall(r"^(\d{10}) (\d{5}) ([nf]) $", xref_block, flags=re.MULTILINE)
        self.assertGreater(len(entries), 7)
        for obj_id, (off_str, _gen, kind) in enumerate(entries):
            if kind == "n":
                off = int(off_str)
                expected_hdr = f"{obj_id} 0 obj".encode("ascii")
                self.assertEqual(full_pdf.data[off : off + len(expected_hdr)], expected_hdr)

        self.assertIn(b"/Subtype /Image", full_pdf.data)
        streams = _extract_pdf_streams_text(full_pdf.data)
        self.assertIn("Push Day & High-Protein Recomp", streams)
        self.assertIn("Rs.250 -> healthy meal ?", streams)
        self.assertIn("/F3 ", streams)
        self.assertIn("/F4 ", streams)
        self.assertIn("Page 1 of ", streams)
        self.assertIn("(30 lbs)", streams)
        self.assertIn("(40 lbs)", streams)

        no_images_no_diet = build_export(
            self.store,
            ExportOptions(
                start_date="2026-11-25",
                end_date="2026-11-25",
                fmt="pdf",
                include_images=False,
                include_diet=False,
                include_workouts=True,
            ),
        )
        self.assertEqual(no_images_no_diet.filename, "naalog_2026-11-25_workouts.pdf")
        self.assertEqual(no_images_no_diet.photos_exported, 0)
        self.assertNotIn(b"/Subtype /Image", no_images_no_diet.data)
        wo_streams = _extract_pdf_streams_text(no_images_no_diet.data)
        self.assertIn("Workout Breakdown", wo_streams)
        self.assertNotIn("Diet & Meals", wo_streams)

    def test_zip_export_bundles_and_respects_filters(self) -> None:
        self.store.commit_draft("2026-11-24", "Breakfast eggs\nChest press 40 lbs")
        self.store.save_summary(
            "2026-11-24",
            title="Chest & Eggs",
            markdown=_SAMPLE_WRAPUP_MD,
            html="<h1>Chest & Eggs</h1>",
            model="gemini-3.8-flash",
        )
        photo_rel = self.store.add_photo_bytes("2026-11-24", _SAMPLE_JPEG_40X20, ext=".jpg")
        self.store.commit_draft("2026-11-25", "Raw walk 5000 steps\nLunch dal rice")

        full_zip = build_export(
            self.store,
            ExportOptions("2026-11-24", "2026-11-25", fmt="zip", include_images=True, include_diet=True, include_workouts=True),
            fitness_goal="140g protein",
        )
        self.assertEqual(full_zip.filename, "naalog_2026-11-24_to_2026-11-25.zip")
        self.assertEqual(full_zip.mime_type, "application/zip")
        with zipfile.ZipFile(io.BytesIO(full_zip.data), "r") as zf:
            names = set(zf.namelist())
            self.assertIn("manifest.json", names)
            self.assertIn("report.md", names)
            self.assertIn("report.html", names)
            self.assertIn("days/2026-11-24/summary.md", names)
            self.assertIn("days/2026-11-24/notes.txt", names)
            self.assertIn("days/2026-11-24/page.json", names)
            self.assertIn("days/2026-11-25/notes.txt", names)
            self.assertIn(f"days/2026-11-24/photos/{photo_rel}", names)
            photo_info = zf.getinfo(f"days/2026-11-24/photos/{photo_rel}")
            self.assertEqual(photo_info.compress_type, zipfile.ZIP_STORED)
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            self.assertEqual(manifest["photos_count"], 1)
            html_report = zf.read("report.html").decode("utf-8")
            self.assertIn(f'src="days/2026-11-24/photos/{photo_rel}"', html_report)

        diet_only_zip = build_export(
            self.store,
            ExportOptions("2026-11-24", "2026-11-25", fmt="zip", include_images=False, include_diet=True, include_workouts=False),
        )
        self.assertEqual(diet_only_zip.filename, "naalog_2026-11-24_to_2026-11-25_diet.zip")
        with zipfile.ZipFile(io.BytesIO(diet_only_zip.data), "r") as zf:
            names = set(zf.namelist())
            self.assertFalse(any("/photos/" in n for n in names))
            # Summarized day keeps filtered summary.md and omits unfiltered notes.txt / page.json
            self.assertIn("days/2026-11-24/summary.md", names)
            self.assertNotIn("days/2026-11-24/notes.txt", names)
            self.assertNotIn("days/2026-11-24/page.json", names)
            # Unsummarized day still exports notes.txt with gentle notice
            self.assertIn("days/2026-11-25/notes.txt", names)
            unsummarized_notes = zf.read("days/2026-11-25/notes.txt").decode("utf-8")
            self.assertIn("raw uncategorized log", unsummarized_notes)
            filtered_summary = zf.read("days/2026-11-24/summary.md").decode("utf-8")
            self.assertIn("## Diet & Meals", filtered_summary)
            self.assertNotIn("## Workout Breakdown", filtered_summary)
            self.assertNotIn("<img", zf.read("report.html").decode("utf-8"))

        photos_only_zip = build_export(
            self.store,
            ExportOptions("2026-11-24", "2026-11-25", fmt="zip", include_images=True, include_diet=False, include_workouts=False),
        )
        self.assertEqual(photos_only_zip.filename, "naalog_2026-11-24_to_2026-11-25_photos.zip")
        with zipfile.ZipFile(io.BytesIO(photos_only_zip.data), "r") as zf:
            names = set(zf.namelist())
            self.assertIn(f"days/2026-11-24/photos/{photo_rel}", names)
            self.assertFalse(any(n.endswith("summary.md") or n.endswith("notes.txt") for n in names))
            md_text = zf.read("report.md").decode("utf-8")
            self.assertIn("2026-11-24", md_text)
            self.assertNotIn("2026-11-25)", md_text)


if __name__ == "__main__":
    unittest.main()
