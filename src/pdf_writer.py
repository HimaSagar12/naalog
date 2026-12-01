from __future__ import annotations

import io
import re
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path

PAGE_WIDTH = 595.28
PAGE_HEIGHT = 841.89
MARGIN_LEFT = 42.0
MARGIN_RIGHT = 42.0
MARGIN_TOP = 48.0
MARGIN_BOTTOM = 48.0
CONTENT_WIDTH = PAGE_WIDTH - MARGIN_LEFT - MARGIN_RIGHT

_DARK_TEAL = (0x23 / 255.0, 0x46 / 255.0, 0x3B / 255.0)
_ACCENT_TEAL = (0x2D / 255.0, 0x5A / 255.0, 0x4C / 255.0)
_SOFT_TEAL_BG = (0xF0 / 255.0, 0xF5 / 255.0, 0xF3 / 255.0)
_BORDER_GRAY = (0xDF / 255.0, 0xE5 / 255.0, 0xEA / 255.0)
_ROW_ALT_BG = (0xFA / 255.0, 0xFB / 255.0, 0xFD / 255.0)
_INK_DARK = (0.12, 0.14, 0.18)
_H1_COLOR = (0x16 / 255.0, 0x1B / 255.0, 0x22 / 255.0)
_H3_COLOR = (0x36 / 255.0, 0x41 / 255.0, 0x52 / 255.0)
_MUTED_COLOR = (0x64 / 255.0, 0x70 / 255.0, 0x82 / 255.0)
_LIGHT_ON_DARK = (0.86, 0.92, 0.89)
_WHITE = (1.0, 1.0, 1.0)
_CODE_BG = (0xF1 / 255.0, 0xF4 / 255.0, 0xF8 / 255.0)

_UNICODE_REPLACEMENTS = {
    "\u2192": "->",
    "\u2190": "<-",
    "\u2194": "<->",
    "\u20b9": "Rs.",
    "\u2264": "<=",
    "\u2265": ">=",
    "\u2248": "~",
    "\u2713": "[x]",
    "\u2714": "[x]",
    "\u2717": "[ ]",
    "\u2715": "[ ]",
    "\u2026": "...",
    "\u00a0": " ",
    "\u202f": " ",
}

_NARROW_CHARS = set("iljt.,:;'|!I")
_MEDIUM_CHARS = set("frt()[]{} ")
_WIDE_CHARS = set("mwMW@#%&\u2014")
_INLINE_TOKEN_RE = re.compile(
    r"(`[^`]+`|\*\*[^*]+\*\*|(?<!\*)\*[^*\n]+\*(?!\*))"
)
_BR_SPLIT_RE = re.compile(r"<br\s*/?>", flags=re.IGNORECASE)
_TABLE_SEP_CELL_RE = re.compile(r":?-{3,}:?")
_ORDERED_LIST_RE = re.compile(r"^(\d+\.)\s+(.+)$")


def _normalize_winansi(text: str) -> str:
    cleaned = text.replace("\t", " ")
    for src, dst in _UNICODE_REPLACEMENTS.items():
        if src in cleaned:
            cleaned = cleaned.replace(src, dst)
    cleaned = "".join(ch if ch >= " " else " " for ch in cleaned)
    return cleaned.encode("cp1252", errors="replace").decode("cp1252")


def _pdf_literal_from_norm(norm_text: str) -> str:
    raw = norm_text.encode("cp1252", errors="replace")
    raw = raw.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")
    return raw.decode("latin1")


def _to_pdf_winansi(text: str) -> bytes:
    """Return escaped cp1252 bytes suitable inside PDF (...) literals."""
    return _pdf_literal_from_norm(_normalize_winansi(text)).encode("latin1")


def _text_width(text: str, font_size: float, font_key: str = "F1") -> float:
    norm = _normalize_winansi(text)
    if not norm:
        return 0.0
    if font_key == "F4":
        return len(norm) * 0.60 * font_size

    total = 0.0
    for ch in norm:
        if ch in _NARROW_CHARS:
            total += 0.28
        elif ch in _MEDIUM_CHARS:
            total += 0.34
        elif ch in _WIDE_CHARS:
            total += 0.78
        elif "A" <= ch <= "Z":
            total += 0.67
        elif ch in ("×", "·"):
            total += 0.45 if ch == "×" else 0.30
        else:
            total += 0.54
    if font_key == "F2":
        total *= 1.07
    return total * font_size


def _parse_inline_spans(text: str) -> list[list[tuple[str, str]]]:
    """Split text by <br> into hard lines of (font_key, text) spans."""
    parts = _BR_SPLIT_RE.split(text)
    lines: list[list[tuple[str, str]]] = []
    for segment in parts:
        spans: list[tuple[str, str]] = []
        pos = 0
        for match in _INLINE_TOKEN_RE.finditer(segment):
            if match.start() > pos:
                plain = segment[pos : match.start()]
                if plain:
                    spans.append(("F1", _normalize_winansi(plain)))
            token = match.group(0)
            if token.startswith("`") and token.endswith("`"):
                spans.append(("F4", _normalize_winansi(token[1:-1])))
            elif token.startswith("**") and token.endswith("**"):
                spans.append(("F2", _normalize_winansi(token[2:-2])))
            elif token.startswith("*") and token.endswith("*"):
                spans.append(("F3", _normalize_winansi(token[1:-1])))
            pos = match.end()
        if pos < len(segment):
            tail = segment[pos:]
            if tail:
                spans.append(("F1", _normalize_winansi(tail)))
        lines.append(spans)
    return lines or [[]]


def _wrap_spans(
    spans: list[tuple[str, str]],
    max_width: float,
    font_size: float,
) -> list[list[tuple[str, str]]]:
    """Word-wrap styled spans within max_width points with character-split fallback."""
    if max_width <= font_size:
        max_width = max(font_size * 2.0, 20.0)

    tokens: list[tuple[str, str, bool]] = []
    for font_key, chunk in spans:
        for piece in re.findall(r"\s+|\S+", chunk):
            tokens.append((font_key, piece, piece.isspace()))

    if not tokens:
        return [[]]

    wrapped: list[list[tuple[str, str]]] = []
    cur_line: list[tuple[str, str]] = []
    cur_width = 0.0

    def _append_span(font_key: str, val: str) -> None:
        if cur_line and cur_line[-1][0] == font_key:
            cur_line[-1] = (font_key, cur_line[-1][1] + val)
        else:
            cur_line.append((font_key, val))

    def _flush_line() -> None:
        nonlocal cur_line, cur_width
        while cur_line and not cur_line[-1][1].strip():
            cur_line.pop()
        if cur_line:
            wrapped.append(cur_line)
        cur_line = []
        cur_width = 0.0

    for font_key, piece, is_ws in tokens:
        if is_ws:
            if not cur_line:
                continue
            ws_w = _text_width(" ", font_size, font_key)
            if cur_width + ws_w <= max_width:
                _append_span(font_key, " ")
                cur_width += ws_w
            else:
                _flush_line()
            continue

        word_w = _text_width(piece, font_size, font_key)
        if cur_width + word_w <= max_width:
            _append_span(font_key, piece)
            cur_width += word_w
            continue

        if cur_line:
            _flush_line()

        if _text_width(piece, font_size, font_key) <= max_width:
            _append_span(font_key, piece)
            cur_width = _text_width(piece, font_size, font_key)
            continue

        # Long unbroken token fallback: split character by character
        buf = ""
        buf_w = 0.0
        for ch in piece:
            ch_w = _text_width(ch, font_size, font_key)
            if buf and buf_w + ch_w > max_width:
                _append_span(font_key, buf)
                _flush_line()
                buf = ch
                buf_w = ch_w
            else:
                buf += ch
                buf_w += ch_w
        if buf:
            _append_span(font_key, buf)
            cur_width = buf_w

    _flush_line()
    return wrapped or [[]]


def _wrap_rich_text(text: str, max_width: float, font_size: float) -> list[list[tuple[str, str]]]:
    out: list[list[tuple[str, str]]] = []
    for hard_line in _parse_inline_spans(text):
        wrapped = _wrap_spans(hard_line, max_width, font_size)
        out.extend(wrapped)
    return out or [[]]


@dataclass(slots=True)
class PdfImage:
    width: int
    height: int
    color_space: str
    bits_per_component: int
    filter_name: str
    data: bytes
    orientation: int = 1

    @property
    def display_size(self) -> tuple[int, int]:
        if self.orientation in (5, 6, 7, 8):
            return self.height, self.width
        return self.width, self.height


def _parse_exif_orientation(exif_payload: bytes) -> int:
    if len(exif_payload) < 14 or not exif_payload.startswith(b"Exif\x00\x00"):
        return 1
    tiff = exif_payload[6:]
    if len(tiff) < 8:
        return 1
    endian_mark = tiff[:2]
    if endian_mark == b"II":
        endian = "<"
    elif endian_mark == b"MM":
        endian = ">"
    else:
        return 1
    try:
        magic, ifd0_offset = struct.unpack(f"{endian}HI", tiff[2:8])
    except struct.error:
        return 1
    if magic != 42 or ifd0_offset + 2 > len(tiff):
        return 1
    try:
        entry_count = struct.unpack(f"{endian}H", tiff[ifd0_offset : ifd0_offset + 2])[0]
    except struct.error:
        return 1
    pos = ifd0_offset + 2
    for _ in range(entry_count):
        if pos + 12 > len(tiff):
            break
        tag, field_type, count = struct.unpack(f"{endian}HHI", tiff[pos : pos + 8])
        if tag == 0x0112 and count >= 1:
            if field_type == 3:  # SHORT
                val = struct.unpack(f"{endian}H", tiff[pos + 8 : pos + 10])[0]
            elif field_type == 4:  # LONG
                val = struct.unpack(f"{endian}I", tiff[pos + 8 : pos + 12])[0]
            else:
                val = 1
            return val if 1 <= val <= 8 else 1
        pos += 12
    return 1


def _load_jpeg(data: bytes) -> PdfImage | None:
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return None
    idx = 2
    orientation = 1
    width = 0
    height = 0
    components = 0
    bits = 8
    size = len(data)

    while idx < size:
        if data[idx] != 0xFF:
            idx += 1
            continue
        while idx < size and data[idx] == 0xFF:
            idx += 1
        if idx >= size:
            break
        marker = data[idx]
        idx += 1
        if marker == 0x00 or marker == 0x01 or (0xD0 <= marker <= 0xD9):
            if marker == 0xD9:
                break
            continue
        if marker == 0xDA:  # SOS
            break
        if idx + 2 > size:
            break
        seg_len = struct.unpack(">H", data[idx : idx + 2])[0]
        if seg_len < 2:
            break
        seg_end = idx + seg_len
        payload = data[idx + 2 : min(seg_end, size)]
        if marker == 0xE1 and orientation == 1 and payload.startswith(b"Exif\x00\x00"):
            orientation = _parse_exif_orientation(payload)
        elif marker in (0xC0, 0xC1, 0xC2, 0xC3) and len(payload) >= 6:
            bits = payload[0]
            height, width, components = struct.unpack(">HHB", payload[1:6])
        idx = seg_end

    if width <= 0 or height <= 0 or bits != 8:
        return None
    cs_map = {1: "/DeviceGray", 3: "/DeviceRGB", 4: "/DeviceCMYK"}
    color_space = cs_map.get(components)
    if color_space is None:
        return None
    return PdfImage(
        width=width,
        height=height,
        color_space=color_space,
        bits_per_component=8,
        filter_name="/DCTDecode",
        data=data,
        orientation=orientation,
    )


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _unfilter_png_scanlines(raw: bytes, width: int, height: int, channels: int, bits: int) -> list[bytes]:
    stride_px = max(1, (channels * bits + 7) // 8)
    row_bytes = (width * channels * bits + 7) // 8
    expected = height * (row_bytes + 1)
    if len(raw) < expected:
        raise ValueError("Truncated PNG image data")

    rows: list[bytes] = []
    prev = bytearray(row_bytes)
    pos = 0
    for _ in range(height):
        ftype = raw[pos]
        pos += 1
        scan = bytearray(raw[pos : pos + row_bytes])
        pos += row_bytes
        recon = bytearray(row_bytes)
        if ftype == 0:
            recon[:] = scan
        elif ftype == 1:
            for i in range(row_bytes):
                left = recon[i - stride_px] if i >= stride_px else 0
                recon[i] = (scan[i] + left) & 0xFF
        elif ftype == 2:
            for i in range(row_bytes):
                recon[i] = (scan[i] + prev[i]) & 0xFF
        elif ftype == 3:
            for i in range(row_bytes):
                left = recon[i - stride_px] if i >= stride_px else 0
                up = prev[i]
                recon[i] = (scan[i] + ((left + up) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(row_bytes):
                left = recon[i - stride_px] if i >= stride_px else 0
                up = prev[i]
                up_left = prev[i - stride_px] if i >= stride_px else 0
                recon[i] = (scan[i] + _paeth(left, up, up_left)) & 0xFF
        else:
            raise ValueError(f"Unsupported PNG filter {ftype}")
        prev = recon
        rows.append(bytes(recon))
    return rows


def _unpack_samples(row: bytes, width: int, channels: int, bits: int) -> list[int]:
    if bits == 8:
        return list(row[: width * channels])
    if bits == 16:
        return [row[i * 2] for i in range(width * channels)]
    # 1, 2, or 4 bits per sample (only color_type 0 or 3)
    samples: list[int] = []
    mask = (1 << bits) - 1
    for byte in row:
        shift = 8 - bits
        while shift >= 0 and len(samples) < width * channels:
            samples.append((byte >> shift) & mask)
            shift -= bits
    return samples


def _load_png(data: bytes) -> PdfImage | None:
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    pos = 8
    width = 0
    height = 0
    bits = 0
    color_type = -1
    compression = 0
    filter_method = 0
    interlace = 0
    palette = b""
    trns = b""
    idat_parts: list[bytes] = []

    while pos + 8 <= len(data):
        chunk_len = struct.unpack(">I", data[pos : pos + 4])[0]
        chunk_type = data[pos + 4 : pos + 8]
        chunk_start = pos + 8
        chunk_end = chunk_start + chunk_len
        if chunk_end + 4 > len(data):
            break
        payload = data[chunk_start:chunk_end]
        pos = chunk_end + 4
        if chunk_type == b"IHDR" and len(payload) == 13:
            width, height, bits, color_type, compression, filter_method, interlace = struct.unpack(
                ">IIBBBBB", payload
            )
        elif chunk_type == b"PLTE":
            palette = payload
        elif chunk_type == b"tRNS":
            trns = payload
        elif chunk_type == b"IDAT":
            idat_parts.append(payload)
        elif chunk_type == b"IEND":
            break

    if (
        width <= 0
        or height <= 0
        or compression != 0
        or filter_method != 0
        or interlace != 0
        or not idat_parts
    ):
        return None

    channels_map = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
    channels = channels_map.get(color_type)
    if channels is None or bits not in (1, 2, 4, 8, 16):
        return None
    if color_type == 3 and not palette:
        return None

    try:
        raw = zlib.decompress(b"".join(idat_parts))
        rows = _unfilter_png_scanlines(raw, width, height, channels, bits)
    except Exception:
        return None

    scale = 255 // ((1 << bits) - 1) if bits < 8 else 1
    out_rgb = bytearray(width * height * 3)
    out_idx = 0

    for row in rows:
        samples = _unpack_samples(row, width, channels, bits)
        if color_type == 0:
            for s in samples:
                v = s * scale if bits < 8 else s
                out_rgb[out_idx : out_idx + 3] = bytes((v, v, v))
                out_idx += 3
        elif color_type == 2:
            for i in range(0, len(samples), 3):
                out_rgb[out_idx : out_idx + 3] = bytes(samples[i : i + 3])
                out_idx += 3
        elif color_type == 3:
            num_entries = len(palette) // 3
            for idx_val in samples:
                if idx_val >= num_entries:
                    r = g = b = 255
                    alpha = 255
                else:
                    p_off = idx_val * 3
                    r, g, b = palette[p_off], palette[p_off + 1], palette[p_off + 2]
                    alpha = trns[idx_val] if idx_val < len(trns) else 255
                if alpha < 255:
                    r = (r * alpha + 255 * (255 - alpha) + 127) // 255
                    g = (g * alpha + 255 * (255 - alpha) + 127) // 255
                    b = (b * alpha + 255 * (255 - alpha) + 127) // 255
                out_rgb[out_idx : out_idx + 3] = bytes((r, g, b))
                out_idx += 3
        elif color_type == 4:
            for i in range(0, len(samples), 2):
                v = samples[i]
                alpha = samples[i + 1]
                c = (v * alpha + 255 * (255 - alpha) + 127) // 255
                out_rgb[out_idx : out_idx + 3] = bytes((c, c, c))
                out_idx += 3
        elif color_type == 6:
            for i in range(0, len(samples), 4):
                r, g, b, alpha = samples[i : i + 4]
                if alpha < 255:
                    r = (r * alpha + 255 * (255 - alpha) + 127) // 255
                    g = (g * alpha + 255 * (255 - alpha) + 127) // 255
                    b = (b * alpha + 255 * (255 - alpha) + 127) // 255
                out_rgb[out_idx : out_idx + 3] = bytes((r, g, b))
                out_idx += 3

    compressed = zlib.compress(bytes(out_rgb), level=6)
    return PdfImage(
        width=width,
        height=height,
        color_space="/DeviceRGB",
        bits_per_component=8,
        filter_name="/FlateDecode",
        data=compressed,
        orientation=1,
    )


def _load_via_pillow(data: bytes) -> PdfImage | None:
    try:
        from PIL import Image, ImageOps  # type: ignore[import-not-found]
    except Exception:
        return None
    try:
        with Image.open(io.BytesIO(data)) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                rgba = img.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[3])
                rgb = bg
            elif img.mode != "RGB":
                rgb = img.convert("RGB")
            else:
                rgb = img
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=85)
            w, h = rgb.size
            return PdfImage(
                width=w,
                height=h,
                color_space="/DeviceRGB",
                bits_per_component=8,
                filter_name="/DCTDecode",
                data=buf.getvalue(),
                orientation=1,
            )
    except Exception:
        return None


def load_pdf_image(path: Path) -> PdfImage | None:
    """Load JPEG/PNG directly in pure Python (or optional PIL fallback)."""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if not data:
        return None
    if data[:2] == b"\xff\xd8":
        loaded = _load_jpeg(data)
        if loaded is not None:
            return loaded
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        loaded = _load_png(data)
        if loaded is not None:
            return loaded
    return _load_via_pillow(data)


class _PdfPage:
    def __init__(self) -> None:
        self.commands: list[str] = []
        self.image_indices: set[int] = set()


class PdfDocument:
    """Pure-Python A4 PDF 1.4 layout and document serializer."""

    def __init__(self) -> None:
        self.pages: list[_PdfPage] = [_PdfPage()]
        self.images: list[PdfImage] = []
        self._image_cache: dict[str, int] = {}
        self.cursor_y: float = PAGE_HEIGHT - MARGIN_TOP

    @property
    def _page(self) -> _PdfPage:
        return self.pages[-1]

    def new_page(self) -> None:
        self.pages.append(_PdfPage())
        self.cursor_y = PAGE_HEIGHT - MARGIN_TOP

    def ensure_space(self, needed_height: float) -> bool:
        """Start a new page if remaining height is smaller than needed_height.

        Returns True when a page break occurred.
        """
        if self.cursor_y - needed_height < MARGIN_BOTTOM and self.cursor_y < PAGE_HEIGHT - MARGIN_TOP - 1:
            self.new_page()
            return True
        return False

    def add_spacer(self, height: float) -> None:
        self.cursor_y = max(MARGIN_BOTTOM, self.cursor_y - height)

    def _draw_rect(
        self,
        x: float,
        y_bottom: float,
        w: float,
        h: float,
        *,
        fill: tuple[float, float, float] | None = None,
        stroke: tuple[float, float, float] | None = None,
        line_width: float = 0.6,
    ) -> None:
        cmds: list[str] = ["q"]
        if fill is not None:
            cmds.append(f"{fill[0]:.3f} {fill[1]:.3f} {fill[2]:.3f} rg")
        if stroke is not None:
            cmds.append(f"{stroke[0]:.3f} {stroke[1]:.3f} {stroke[2]:.3f} RG {line_width:.2f} w")
        op = "B" if (fill is not None and stroke is not None) else ("f" if fill is not None else "S")
        cmds.append(f"{x:.2f} {y_bottom:.2f} {w:.2f} {h:.2f} re {op} Q")
        self._page.commands.append(" ".join(cmds))

    def _draw_line(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        *,
        color: tuple[float, float, float] = _BORDER_GRAY,
        line_width: float = 0.6,
    ) -> None:
        self._page.commands.append(
            f"q {color[0]:.3f} {color[1]:.3f} {color[2]:.3f} RG {line_width:.2f} w "
            f"{x1:.2f} {y1:.2f} m {x2:.2f} {y2:.2f} l S Q"
        )

    def _draw_spans_line(
        self,
        x: float,
        y_baseline: float,
        spans: list[tuple[str, str]],
        font_size: float,
        color: tuple[float, float, float] = _INK_DARK,
    ) -> None:
        if not spans:
            return
        cur_x = x
        cmds = ["q"]
        for font_key, chunk in spans:
            if not chunk:
                continue
            escaped = _pdf_literal_from_norm(chunk)
            if font_key == "F4":
                w = _text_width(chunk, font_size, "F4")
                self._draw_rect(
                    cur_x - 1.0,
                    y_baseline - font_size * 0.22,
                    w + 2.0,
                    font_size * 1.10,
                    fill=_CODE_BG,
                )
            cmds.append(
                f"BT /{font_key} {font_size:.2f} Tf "
                f"{color[0]:.3f} {color[1]:.3f} {color[2]:.3f} rg "
                f"1 0 0 1 {cur_x:.2f} {y_baseline:.2f} Tm ({escaped}) Tj ET"
            )
            cur_x += _text_width(chunk, font_size, font_key)
        cmds.append("Q")
        self._page.commands.append("\n".join(cmds))

    def draw_banner(self, title: str, subtitle: str, meta_line: str = "") -> None:
        box_h = 64.0 if meta_line.strip() else 48.0
        self.ensure_space(box_h + 10.0)
        y_bottom = self.cursor_y - box_h
        self._draw_rect(MARGIN_LEFT, y_bottom, CONTENT_WIDTH, box_h, fill=_DARK_TEAL)

        title_lines = _wrap_spans([("F2", _normalize_winansi(title))], CONTENT_WIDTH - 28.0, 15.0)
        self._draw_spans_line(
            MARGIN_LEFT + 14.0,
            self.cursor_y - 22.0,
            title_lines[0],
            15.0,
            color=_WHITE,
        )
        sub_lines = _wrap_spans([("F1", _normalize_winansi(subtitle))], CONTENT_WIDTH - 28.0, 10.0)
        self._draw_spans_line(
            MARGIN_LEFT + 14.0,
            self.cursor_y - 38.0,
            sub_lines[0],
            10.0,
            color=_LIGHT_ON_DARK,
        )
        if meta_line.strip():
            meta_lines = _wrap_spans([("F1", _normalize_winansi(meta_line))], CONTENT_WIDTH - 28.0, 8.5)
            self._draw_spans_line(
                MARGIN_LEFT + 14.0,
                self.cursor_y - 53.0,
                meta_lines[0],
                8.5,
                color=_LIGHT_ON_DARK,
            )
        self.cursor_y = y_bottom - 12.0

    def draw_info_box(self, title: str, lines: list[str]) -> None:
        clean_lines = [line.strip() for line in lines if line.strip()]
        if not clean_lines:
            return
        wrapped_rows: list[list[tuple[str, str]]] = []
        for item in clean_lines:
            wrapped_rows.extend(_wrap_rich_text(item, CONTENT_WIDTH - 24.0, 8.8))
        line_h = 12.5
        box_h = 24.0 + len(wrapped_rows) * line_h
        self.ensure_space(box_h + 8.0)
        y_bottom = self.cursor_y - box_h
        self._draw_rect(
            MARGIN_LEFT,
            y_bottom,
            CONTENT_WIDTH,
            box_h,
            fill=_SOFT_TEAL_BG,
            stroke=_BORDER_GRAY,
            line_width=0.6,
        )
        self._draw_spans_line(
            MARGIN_LEFT + 10.0,
            self.cursor_y - 14.0,
            [("F2", _normalize_winansi(title))],
            9.0,
            color=_DARK_TEAL,
        )
        text_y = self.cursor_y - 27.0
        for row_spans in wrapped_rows:
            self._draw_spans_line(MARGIN_LEFT + 10.0, text_y, row_spans, 8.8, color=_INK_DARK)
            text_y -= line_h
        self.cursor_y = y_bottom - 10.0

    def draw_day_header(self, date_label: str, badge: str = "") -> None:
        bar_h = 26.0
        self.ensure_space(bar_h + 24.0)
        y_bottom = self.cursor_y - bar_h
        self._draw_rect(
            MARGIN_LEFT,
            y_bottom,
            CONTENT_WIDTH,
            bar_h,
            fill=_SOFT_TEAL_BG,
            stroke=_BORDER_GRAY,
            line_width=0.5,
        )
        self._draw_rect(MARGIN_LEFT, y_bottom, 3.0, bar_h, fill=_ACCENT_TEAL)
        self._draw_spans_line(
            MARGIN_LEFT + 10.0,
            y_bottom + 8.5,
            [("F2", _normalize_winansi(date_label))],
            11.0,
            color=_DARK_TEAL,
        )
        if badge.strip():
            norm_badge = _normalize_winansi(badge.strip())
            badge_w = _text_width(norm_badge, 8.5, "F1")
            self._draw_spans_line(
                MARGIN_LEFT + CONTENT_WIDTH - badge_w - 10.0,
                y_bottom + 9.0,
                [("F1", norm_badge)],
                8.5,
                color=_MUTED_COLOR,
            )
        self.cursor_y = y_bottom - 8.0

    def draw_heading(self, level: int, text: str) -> None:
        if level == 1:
            size, lead, color = 13.0, 17.0, _H1_COLOR
        elif level == 2:
            size, lead, color = 10.5, 14.5, _ACCENT_TEAL
        else:
            size, lead, color = 9.5, 13.5, _H3_COLOR

        wrapped = _wrap_spans([("F2", _normalize_winansi(text))], CONTENT_WIDTH, size)
        total_h = len(wrapped) * lead + (8.0 if level <= 2 else 4.0)
        self.ensure_space(total_h + 14.0)
        if level <= 2:
            self.add_spacer(3.0)
        for line_spans in wrapped:
            self._draw_spans_line(MARGIN_LEFT, self.cursor_y - size, line_spans, size, color=color)
            self.cursor_y -= lead
        if level == 2:
            self._draw_line(
                MARGIN_LEFT,
                self.cursor_y + 1.0,
                MARGIN_LEFT + CONTENT_WIDTH,
                self.cursor_y + 1.0,
                color=_BORDER_GRAY,
                line_width=0.5,
            )
            self.add_spacer(4.0)
        else:
            self.add_spacer(3.0)

    def draw_paragraph(
        self,
        text: str,
        *,
        indent: float = 0.0,
        font_size: float = 9.5,
        color: tuple[float, float, float] | None = None,
        muted: bool = False,
    ) -> None:
        ink = color if color is not None else (_MUTED_COLOR if muted else _INK_DARK)
        lead = font_size * 1.42
        lines = _wrap_rich_text(text, CONTENT_WIDTH - indent, font_size)
        for line_spans in lines:
            self.ensure_space(lead + 2.0)
            self._draw_spans_line(
                MARGIN_LEFT + indent,
                self.cursor_y - font_size,
                line_spans,
                font_size,
                color=ink,
            )
            self.cursor_y -= lead
        self.add_spacer(3.5)

    def draw_list_item(self, prefix: str, text: str, *, font_size: float = 9.5) -> None:
        indent = 14.0
        lead = font_size * 1.42
        lines = _wrap_rich_text(text, CONTENT_WIDTH - indent, font_size)
        for idx, line_spans in enumerate(lines):
            self.ensure_space(lead + 2.0)
            y_base = self.cursor_y - font_size
            if idx == 0:
                self._draw_spans_line(
                    MARGIN_LEFT + 3.0,
                    y_base,
                    [("F2", _normalize_winansi(prefix))],
                    font_size,
                    color=_ACCENT_TEAL,
                )
            self._draw_spans_line(MARGIN_LEFT + indent, y_base, line_spans, font_size, color=_INK_DARK)
            self.cursor_y -= lead
        self.add_spacer(2.0)

    def draw_rule(self) -> None:
        self.ensure_space(10.0)
        self.add_spacer(3.0)
        self._draw_line(
            MARGIN_LEFT,
            self.cursor_y,
            MARGIN_LEFT + CONTENT_WIDTH,
            self.cursor_y,
            color=_BORDER_GRAY,
            line_width=0.6,
        )
        self.add_spacer(6.0)

    def _compute_column_widths(self, headers: list[str], rows: list[list[str]]) -> list[float]:
        col_count = len(headers)
        if col_count == 0:
            return []
        if col_count == 1:
            return [CONTENT_WIDTH]
        max_lens: list[float] = []
        for col_idx in range(col_count):
            longest = len(headers[col_idx]) * 1.15
            for row in rows:
                if col_idx < len(row):
                    for part in _BR_SPLIT_RE.split(row[col_idx]):
                        longest = max(longest, len(part))
            max_lens.append(min(max(longest, 6.0), 46.0))
        total_weight = sum(max_lens) or float(col_count)
        raw_widths = [CONTENT_WIDTH * (w / total_weight) for w in max_lens]
        min_w = min(64.0, CONTENT_WIDTH / (col_count * 1.5))
        clamped = [max(w, min_w) for w in raw_widths]
        scale = CONTENT_WIDTH / sum(clamped)
        return [w * scale for w in clamped]

    def draw_table(self, headers: list[str], rows: list[list[str]]) -> None:
        if not headers:
            return
        col_widths = self._compute_column_widths(headers, rows)
        pad_x = 6.0
        pad_y = 4.5
        font_size = 8.5
        lead = 11.2

        def _measure_row(cells: list[str], bold_header: bool = False) -> tuple[list[list[list[tuple[str, str]]]], float]:
            wrapped_cells: list[list[list[tuple[str, str]]]] = []
            max_lines = 1
            for col_idx, cell_width in enumerate(col_widths):
                raw_text = cells[col_idx] if col_idx < len(cells) else ""
                if bold_header:
                    cell_lines = _wrap_spans(
                        [("F2", _normalize_winansi(raw_text))],
                        max(cell_width - 2 * pad_x, 20.0),
                        font_size,
                    )
                else:
                    cell_lines = _wrap_rich_text(raw_text, max(cell_width - 2 * pad_x, 20.0), font_size)
                wrapped_cells.append(cell_lines)
                max_lines = max(max_lines, len(cell_lines))
            row_h = pad_y * 2 + max_lines * lead
            return wrapped_cells, row_h

        def _render_row(
            wrapped_cells: list[list[list[tuple[str, str]]]],
            row_h: float,
            *,
            fill: tuple[float, float, float],
            text_color: tuple[float, float, float],
        ) -> None:
            y_bottom = self.cursor_y - row_h
            self._draw_rect(
                MARGIN_LEFT,
                y_bottom,
                CONTENT_WIDTH,
                row_h,
                fill=fill,
                stroke=_BORDER_GRAY,
                line_width=0.5,
            )
            cur_x = MARGIN_LEFT
            for col_idx, cell_width in enumerate(col_widths):
                if col_idx > 0:
                    self._draw_line(
                        cur_x,
                        y_bottom,
                        cur_x,
                        self.cursor_y,
                        color=_BORDER_GRAY,
                        line_width=0.4,
                    )
                text_y = self.cursor_y - pad_y - font_size + 1.0
                for line_spans in wrapped_cells[col_idx]:
                    self._draw_spans_line(cur_x + pad_x, text_y, line_spans, font_size, color=text_color)
                    text_y -= lead
                cur_x += cell_width
            self.cursor_y = y_bottom

        header_cells, header_h = _measure_row(headers, bold_header=True)
        first_row_h = _measure_row(rows[0])[1] if rows else 0.0
        self.ensure_space(header_h + min(first_row_h, 48.0) + 4.0)
        _render_row(header_cells, header_h, fill=_SOFT_TEAL_BG, text_color=_DARK_TEAL)

        for row_idx, row in enumerate(rows):
            row_cells, row_h = _measure_row(row, bold_header=False)
            if self.ensure_space(row_h + 2.0):
                _render_row(header_cells, header_h, fill=_SOFT_TEAL_BG, text_color=_DARK_TEAL)
            fill_color = _ROW_ALT_BG if row_idx % 2 == 1 else _WHITE
            _render_row(row_cells, row_h, fill=fill_color, text_color=_INK_DARK)

        self.add_spacer(6.0)

    def draw_markdown(self, markdown_text: str) -> None:
        lines = markdown_text.splitlines()
        idx = 0
        paragraph_buf: list[str] = []

        def _flush_paragraph() -> None:
            if paragraph_buf:
                self.draw_paragraph(" ".join(paragraph_buf))
                paragraph_buf.clear()

        def _split_row(line: str) -> list[str]:
            stripped = line.strip()
            if stripped.startswith("|"):
                stripped = stripped[1:]
            if stripped.endswith("|"):
                stripped = stripped[:-1]
            return [cell.strip() for cell in stripped.split("|")]

        def _is_sep(line: str) -> bool:
            if "|" not in line:
                return False
            cells = _split_row(line)
            return bool(cells) and all(bool(_TABLE_SEP_CELL_RE.fullmatch(cell)) for cell in cells)

        while idx < len(lines):
            raw = lines[idx].strip()
            if not raw:
                _flush_paragraph()
                idx += 1
                continue

            if raw == "---" or raw == "***" or raw == "___":
                _flush_paragraph()
                self.draw_rule()
                idx += 1
                continue

            if "|" in raw and idx + 1 < len(lines) and _is_sep(lines[idx + 1]):
                _flush_paragraph()
                headers = _split_row(raw)
                idx += 2
                rows: list[list[str]] = []
                while idx < len(lines):
                    row_line = lines[idx].strip()
                    if (
                        not row_line
                        or "|" not in row_line
                        or row_line.startswith("#")
                        or row_line.startswith("- ")
                        or row_line.startswith("* ")
                        or _ORDERED_LIST_RE.match(row_line) is not None
                    ):
                        break
                    cells = _split_row(row_line)
                    if len(cells) < len(headers):
                        cells.extend([""] * (len(headers) - len(cells)))
                    rows.append(cells[: len(headers)])
                    idx += 1
                self.draw_table(headers, rows)
                continue

            ol_match = _ORDERED_LIST_RE.match(raw)
            if raw.startswith("### "):
                _flush_paragraph()
                self.draw_heading(3, raw[4:].strip())
            elif raw.startswith("## "):
                _flush_paragraph()
                self.draw_heading(2, raw[3:].strip())
            elif raw.startswith("# "):
                _flush_paragraph()
                self.draw_heading(1, raw[2:].strip())
            elif raw.startswith("- ") or raw.startswith("* "):
                _flush_paragraph()
                self.draw_list_item("•", raw[2:].strip())
            elif ol_match is not None:
                _flush_paragraph()
                self.draw_list_item(ol_match.group(1), ol_match.group(2).strip())
            else:
                paragraph_buf.append(raw)
            idx += 1

        _flush_paragraph()

    def _register_image(self, path: Path) -> tuple[int, PdfImage] | None:
        key = str(path)
        if key in self._image_cache:
            img_idx = self._image_cache[key]
            return img_idx, self.images[img_idx]
        loaded = load_pdf_image(path)
        if loaded is None:
            return None
        img_idx = len(self.images)
        self.images.append(loaded)
        self._image_cache[key] = img_idx
        return img_idx, loaded

    def _draw_image_box(
        self,
        img_idx: int,
        image: PdfImage,
        x: float,
        y_bottom: float,
        w: float,
        h: float,
    ) -> None:
        self._page.image_indices.add(img_idx)
        name = f"/Im{img_idx + 1}"
        orient = image.orientation
        if orient == 3:
            a, b, c, d, e, f = -w, 0.0, 0.0, -h, x + w, y_bottom + h
        elif orient == 6:
            a, b, c, d, e, f = 0.0, -h, w, 0.0, x, y_bottom + h
        elif orient == 8:
            a, b, c, d, e, f = 0.0, h, -w, 0.0, x + w, y_bottom
        else:
            a, b, c, d, e, f = w, 0.0, 0.0, h, x, y_bottom
        self._page.commands.append(
            f"q {a:.2f} {b:.2f} {c:.2f} {d:.2f} {e:.2f} {f:.2f} cm {name} Do Q"
        )

    def draw_photo_grid(self, photos: list[tuple[Path, str]]) -> None:
        if not photos:
            return
        gap = 12.0
        col_w = (CONTENT_WIDTH - gap) / 2.0
        max_img_h = 200.0
        caption_h = 18.0

        for idx in range(0, len(photos), 2):
            pair = photos[idx : idx + 2]
            slots: list[tuple[tuple[int, PdfImage] | None, str, float, float]] = []
            max_slot_h = 0.0
            for photo_path, caption in pair:
                reg = self._register_image(photo_path)
                if reg is None:
                    draw_w, draw_h = col_w, 72.0
                else:
                    disp_w, disp_h = reg[1].display_size
                    scale = min(col_w / max(disp_w, 1), max_img_h / max(disp_h, 1))
                    draw_w = max(24.0, disp_w * scale)
                    draw_h = max(24.0, disp_h * scale)
                slots.append((reg, caption, draw_w, draw_h))
                max_slot_h = max(max_slot_h, draw_h)

            total_row_h = max_slot_h + caption_h + 6.0
            self.ensure_space(total_row_h)

            for slot_idx, (reg, caption, draw_w, draw_h) in enumerate(slots):
                slot_x = MARGIN_LEFT + slot_idx * (col_w + gap)
                img_x = slot_x + (col_w - draw_w) / 2.0
                img_y_bottom = self.cursor_y - max_slot_h + (max_slot_h - draw_h) / 2.0
                if reg is not None:
                    self._draw_image_box(reg[0], reg[1], img_x, img_y_bottom, draw_w, draw_h)
                    self._draw_rect(img_x, img_y_bottom, draw_w, draw_h, stroke=_BORDER_GRAY, line_width=0.5)
                else:
                    self._draw_rect(
                        slot_x,
                        self.cursor_y - draw_h,
                        col_w,
                        draw_h,
                        fill=_ROW_ALT_BG,
                        stroke=_BORDER_GRAY,
                        line_width=0.6,
                    )
                    self._draw_spans_line(
                        slot_x + 10.0,
                        self.cursor_y - draw_h / 2.0,
                        [("F3", _normalize_winansi("Image preview unavailable (see ZIP)"))],
                        8.2,
                        color=_MUTED_COLOR,
                    )

                cap_lines = _wrap_spans([("F1", _normalize_winansi(caption))], col_w - 4.0, 8.0)
                self._draw_spans_line(
                    slot_x + 2.0,
                    self.cursor_y - max_slot_h - 11.0,
                    cap_lines[0],
                    8.0,
                    color=_MUTED_COLOR,
                )

            self.cursor_y -= total_row_h

    def build(self, footer_left: str = "", title: str = "NaaLog Export") -> bytes:
        total_pages = len(self.pages)
        norm_footer = _normalize_winansi(footer_left)

        for page_num, p in enumerate(self.pages, start=1):
            y_rule = MARGIN_BOTTOM - 16.0
            y_text = MARGIN_BOTTOM - 28.0
            p.commands.append(
                f"q {_BORDER_GRAY[0]:.3f} {_BORDER_GRAY[1]:.3f} {_BORDER_GRAY[2]:.3f} RG 0.50 w "
                f"{MARGIN_LEFT:.2f} {y_rule:.2f} m {MARGIN_LEFT + CONTENT_WIDTH:.2f} {y_rule:.2f} l S Q"
            )
            if norm_footer:
                esc_left = _pdf_literal_from_norm(norm_footer)
                p.commands.append(
                    f"q BT /F1 8.00 Tf {_MUTED_COLOR[0]:.3f} {_MUTED_COLOR[1]:.3f} {_MUTED_COLOR[2]:.3f} rg "
                    f"1 0 0 1 {MARGIN_LEFT:.2f} {y_text:.2f} Tm ({esc_left}) Tj ET Q"
                )
            right_label = f"Page {page_num} of {total_pages}"
            right_w = _text_width(right_label, 8.0, "F1")
            p.commands.append(
                f"q BT /F1 8.00 Tf {_MUTED_COLOR[0]:.3f} {_MUTED_COLOR[1]:.3f} {_MUTED_COLOR[2]:.3f} rg "
                f"1 0 0 1 {MARGIN_LEFT + CONTENT_WIDTH - right_w:.2f} {y_text:.2f} Tm ({right_label}) Tj ET Q"
            )

        # Allocate PDF indirect object IDs:
        # 1 = Catalog, 2 = Pages, 3..6 = Fonts (F1..F4), 7 = Info
        # Next: Image XObjects (one per image), then pairs of (Page, Contents)
        next_id = 8
        image_obj_ids: list[int] = []
        for _ in self.images:
            image_obj_ids.append(next_id)
            next_id += 1

        page_obj_ids: list[int] = []
        content_obj_ids: list[int] = []
        for _ in self.pages:
            page_obj_ids.append(next_id)
            content_obj_ids.append(next_id + 1)
            next_id += 2

        objects: dict[int, bytes] = {}
        objects[1] = b"<< /Type /Catalog /Pages 2 0 R >>"
        kids_str = " ".join(f"{pid} 0 R" for pid in page_obj_ids)
        objects[2] = f"<< /Type /Pages /Kids [ {kids_str} ] /Count {len(page_obj_ids)} >>".encode("ascii")

        font_specs = {
            3: ("F1", "Helvetica"),
            4: ("F2", "Helvetica-Bold"),
            5: ("F3", "Helvetica-Oblique"),
            6: ("F4", "Courier"),
        }
        for fid, (_, base_font) in font_specs.items():
            objects[fid] = (
                f"<< /Type /Font /Subtype /Type1 /BaseFont /{base_font} "
                f"/Encoding /WinAnsiEncoding >>"
            ).encode("ascii")

        safe_title = _to_pdf_winansi(title).decode("latin1")
        objects[7] = (
            f"<< /Title ({safe_title}) /Producer (NaaLog PDF Writer) >>"
        ).encode("latin1")

        for img_idx, image in enumerate(self.images):
            obj_id = image_obj_ids[img_idx]
            header = (
                f"<< /Type /XObject /Subtype /Image /Width {image.width} /Height {image.height} "
                f"/ColorSpace {image.color_space} /BitsPerComponent {image.bits_per_component} "
                f"/Filter {image.filter_name} /Length {len(image.data)} >>\nstream\n"
            ).encode("ascii")
            objects[obj_id] = header + image.data + b"\nendstream"

        font_res = "/Font << /F1 3 0 R /F2 4 0 R /F3 5 0 R /F4 6 0 R >>"
        for p_idx, p in enumerate(self.pages):
            stream_raw = "\n".join(p.commands).encode("latin1")
            compressed = zlib.compress(stream_raw, level=6)
            cid = content_obj_ids[p_idx]
            objects[cid] = (
                f"<< /Filter /FlateDecode /Length {len(compressed)} >>\nstream\n".encode("ascii")
                + compressed
                + b"\nendstream"
            )

            xobj_res = ""
            if p.image_indices:
                entries = " ".join(
                    f"/Im{i + 1} {image_obj_ids[i]} 0 R" for i in sorted(p.image_indices)
                )
                xobj_res = f" /XObject << {entries} >>"

            pid = page_obj_ids[p_idx]
            objects[pid] = (
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {PAGE_WIDTH:.2f} {PAGE_HEIGHT:.2f}] "
                f"/Resources << {font_res}{xobj_res} >> /Contents {cid} 0 R >>"
            ).encode("ascii")

        out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        total_objs = next_id - 1
        offsets: list[int] = [0] * (total_objs + 1)
        for obj_id in range(1, total_objs + 1):
            offsets[obj_id] = len(out)
            out.extend(f"{obj_id} 0 obj\n".encode("ascii"))
            out.extend(objects[obj_id])
            out.extend(b"\nendobj\n")

        xref_offset = len(out)
        out.extend(f"xref\n0 {total_objs + 1}\n".encode("ascii"))
        out.extend(b"0000000000 65535 f \n")
        for obj_id in range(1, total_objs + 1):
            out.extend(f"{offsets[obj_id]:010d} 00000 n \n".encode("ascii"))

        out.extend(
            (
                f"trailer\n<< /Size {total_objs + 1} /Root 1 0 R /Info 7 0 R >>\n"
                f"startxref\n{xref_offset}\n%%EOF\n"
            ).encode("ascii")
        )
        return bytes(out)
