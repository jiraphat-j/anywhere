"""Pure-stdlib inspection and multimodal encoding for images, audio, PDFs, Office docs, and archives."""

from __future__ import annotations

import base64
import bz2
import gzip
import lzma
import re
import struct
import tarfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Callable

MAX_INLINE_MEDIA_BYTES = 10 * 1024 * 1024

IMAGE_MIME_BY_EXT: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}

AUDIO_MIME_BY_EXT: dict[str, str] = {
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
}

OFFICE_EXTS: frozenset[str] = frozenset({".docx", ".xlsx", ".pptx"})
ARCHIVE_EXTS: frozenset[str] = frozenset({".zip", ".tar", ".tgz", ".gz", ".bz2", ".xz"})
KNOWN_NON_TEXT_EXTS: frozenset[str] = (
    frozenset(IMAGE_MIME_BY_EXT) | frozenset(AUDIO_MIME_BY_EXT) | {".pdf"} | OFFICE_EXTS | ARCHIVE_EXTS
)


def _sniff_magic_image_mime(raw: bytes) -> str | None:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def sniff_image_dimensions(raw: bytes, mime: str = "") -> tuple[int, int] | None:
    """Extract `(width, height)` from PNG, GIF, BMP, or JPEG headers without external libs."""
    if raw.startswith(b"\x89PNG\r\n\x1a\n") and len(raw) >= 24:
        w, h = struct.unpack(">II", raw[16:24])
        if w > 0 and h > 0:
            return int(w), int(h)
        return None

    if raw.startswith((b"GIF87a", b"GIF89a")) and len(raw) >= 10:
        w, h = struct.unpack("<HH", raw[6:10])
        if w > 0 and h > 0:
            return int(w), int(h)
        return None

    if raw.startswith(b"BM") and len(raw) >= 26:
        w, h = struct.unpack("<ii", raw[18:26])
        if w > 0 and h != 0:
            return int(w), abs(int(h))
        return None

    if raw.startswith(b"\xff\xd8") or mime == "image/jpeg":
        pos = 2
        n = len(raw)
        while pos + 4 <= n:
            if raw[pos] != 0xFF:
                pos += 1
                continue
            while pos < n and raw[pos] == 0xFF:
                pos += 1
            if pos >= n:
                break
            marker = raw[pos]
            pos += 1
            if marker in (0x00, 0x01, 0xD8, 0xD9) or (0xD0 <= marker <= 0xD7):
                continue
            if pos + 2 > n:
                break
            seg_len = struct.unpack(">H", raw[pos : pos + 2])[0]
            if seg_len < 2 or pos + seg_len > n:
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3) and pos + 7 <= n:
                h, w = struct.unpack(">HH", raw[pos + 3 : pos + 7])
                if w > 0 and h > 0:
                    return int(w), int(h)
                return None
            pos += seg_len

    return None


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _extract_docx(path: Path) -> str:
    with zipfile.ZipFile(path, "r") as zf:
        if "word/document.xml" not in zf.namelist():
            return "<empty docx: missing word/document.xml>"
        xml_bytes = zf.read("word/document.xml")
    root = ET.fromstring(xml_bytes)
    paragraphs: list[str] = []
    for elem in root.iter():
        if _local_tag(elem.tag) == "p":
            parts = [
                child.text
                for child in elem.iter()
                if _local_tag(child.tag) in {"t", "delText"} and child.text
            ]
            line = "".join(parts).strip()
            if line:
                paragraphs.append(line)
    return "\n".join(paragraphs) if paragraphs else "<empty docx>"


def _extract_xlsx(path: Path) -> str:
    with zipfile.ZipFile(path, "r") as zf:
        names = set(zf.namelist())
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in ss_root:
                if _local_tag(si.tag) == "si":
                    parts = [
                        node.text
                        for node in si.iter()
                        if _local_tag(node.tag) == "t" and node.text
                    ]
                    shared.append("".join(parts))

        sheet_titles: list[str] = []
        if "xl/workbook.xml" in names:
            wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
            for elem in wb_root.iter():
                if _local_tag(elem.tag) == "sheet":
                    sheet_titles.append(elem.attrib.get("name") or f"Sheet {len(sheet_titles) + 1}")

        sheet_files = sorted(
            [n for n in names if re.match(r"^xl/worksheets/sheet\d+\.xml$", n)],
            key=lambda s: int(re.search(r"(\d+)", s).group(1)),  # type: ignore[union-attr]
        )
        if not sheet_files:
            return "<empty xlsx: no worksheets found>"

        sections: list[str] = []
        for idx, sfile in enumerate(sheet_files):
            title = sheet_titles[idx] if idx < len(sheet_titles) else Path(sfile).stem
            s_root = ET.fromstring(zf.read(sfile))
            rows_out: list[str] = []
            for row in s_root.iter():
                if _local_tag(row.tag) != "row":
                    continue
                vals: list[str] = []
                for cell in row:
                    if _local_tag(cell.tag) != "c":
                        continue
                    ctype = cell.attrib.get("t", "")
                    val = ""
                    if ctype == "s":
                        v_el = next((c for c in cell if _local_tag(c.tag) == "v"), None)
                        if v_el is not None and v_el.text and v_el.text.isdigit():
                            s_idx = int(v_el.text)
                            val = shared[s_idx] if 0 <= s_idx < len(shared) else v_el.text
                    elif ctype == "inlineStr":
                        val = "".join(
                            n.text
                            for n in cell.iter()
                            if _local_tag(n.tag) == "t" and n.text
                        )
                    else:
                        v_el = next((c for c in cell if _local_tag(c.tag) == "v"), None)
                        if v_el is not None and v_el.text is not None:
                            val = v_el.text
                    vals.append(val)
                if any(v != "" for v in vals):
                    rows_out.append("\t".join(vals))
            sections.append(f"--- Sheet: {title} ---")
            sections.extend(rows_out or ["<empty sheet>"])
        return "\n".join(sections)


def _extract_pptx(path: Path) -> str:
    with zipfile.ZipFile(path, "r") as zf:
        slide_files = sorted(
            [n for n in zf.namelist() if re.match(r"^ppt/slides/slide\d+\.xml$", n)],
            key=lambda s: int(re.search(r"(\d+)", s).group(1)),  # type: ignore[union-attr]
        )
        if not slide_files:
            return "<empty pptx: no slides found>"
        sections: list[str] = []
        for idx, sfile in enumerate(slide_files, start=1):
            root = ET.fromstring(zf.read(sfile))
            lines: list[str] = []
            for elem in root.iter():
                if _local_tag(elem.tag) == "p":
                    txt = "".join(
                        c.text for c in elem.iter() if _local_tag(c.tag) == "t" and c.text
                    ).strip()
                    if txt:
                        lines.append(txt)
            sections.append(f"--- Slide {idx} ---")
            sections.extend(lines or ["<no text>"])
        return "\n".join(sections)


def _inspect_archive(path: Path, *, max_entries: int = 200) -> str:
    ext = path.suffix.lower()
    if ext == ".zip":
        with zipfile.ZipFile(path, "r") as zf:
            infos = zf.infolist()
            lines = [f"[zip archive: {len(infos)} entry(ies)]"]
            for info in infos[:max_entries]:
                kind = "DIR " if info.is_dir() else "FILE"
                lines.append(f"- [{kind}] {info.filename} ({info.file_size}B -> {info.compress_size}B)")
            if len(infos) > max_entries:
                lines.append(f"[... {len(infos) - max_entries} more entries omitted ...]")
            return "\n".join(lines)

    try:
        with tarfile.open(path, "r:*") as tf:
            members = tf.getmembers()
            lines = [f"[tar archive: {len(members)} entry(ies)]"]
            for m in members[:max_entries]:
                kind = "DIR " if m.isdir() else "FILE"
                lines.append(f"- [{kind}] {m.name} ({m.size}B)")
            if len(members) > max_entries:
                lines.append(f"[... {len(members) - max_entries} more entries omitted ...]")
            return "\n".join(lines)
    except tarfile.TarError:
        pass

    # Fallback for standalone .gz / .bz2 / .xz compressed text files.
    opener: Callable[[Path, str], Any] | None = None
    if ext == ".gz":
        opener = gzip.open
    elif ext == ".bz2":
        opener = bz2.open
    elif ext == ".xz":
        opener = lzma.open
    if opener is not None:
        with opener(path, "rb") as fh:
            sample = fh.read(65536)
        if b"\x00" in sample[:4096]:
            return f"<compressed binary stream ({ext}): {len(sample)}+ uncompressed bytes>"
        return sample.decode("utf-8", errors="replace")

    return f"<archive {path.name}>"


def _truncate_text(text: str, max_bytes: int) -> str:
    cap = max(512, int(max_bytes))
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= cap:
        return text
    clipped = encoded[:cap].decode("utf-8", errors="ignore")
    return f"{clipped}\n[... truncated at {cap} bytes ...]"


def inspect_non_text_file(
    target: Path,
    raw: bytes,
    meta: dict[str, Any],
    header_fn: Callable[[dict[str, Any], int, int, int], str],
    *,
    max_bytes: int = 65536,
    max_inline_bytes: int = MAX_INLINE_MEDIA_BYTES,
) -> dict[str, Any] | None:
    """Return multimodal MCP payload or extracted text for supported non-text formats."""
    ext = target.suffix.lower()
    header = header_fn(meta, 0, 0, 0)

    # 1. Images
    image_mime = IMAGE_MIME_BY_EXT.get(ext) or _sniff_magic_image_mime(raw)
    if image_mime is not None:
        dims = sniff_image_dimensions(raw, image_mime)
        dim_str = f", {dims[0]}x{dims[1]}" if dims else ""
        if len(raw) > max_inline_bytes:
            return {
                "text": (
                    f"{header}\n<image: {image_mime}{dim_str}, {meta['size']} bytes — "
                    f"exceeds inline limit ({max_inline_bytes} bytes); inspect via script if needed>"
                ),
                "extra_content": [],
                "meta": meta,
                "is_binary": True,
                "media_kind": "image",
            }
        b64 = base64.b64encode(raw).decode("ascii")
        return {
            "text": f"{header}\n[image attached: {image_mime}{dim_str}, {meta['size']} bytes]",
            "extra_content": [{"type": "image", "data": b64, "mimeType": image_mime}],
            "meta": meta,
            "is_binary": True,
            "media_kind": "image",
        }

    # 2. Audio
    audio_mime = AUDIO_MIME_BY_EXT.get(ext)
    if audio_mime is not None:
        if len(raw) > max_inline_bytes:
            return {
                "text": (
                    f"{header}\n<audio: {audio_mime}, {meta['size']} bytes — "
                    f"exceeds inline limit ({max_inline_bytes} bytes)>"
                ),
                "extra_content": [],
                "meta": meta,
                "is_binary": True,
                "media_kind": "audio",
            }
        b64 = base64.b64encode(raw).decode("ascii")
        return {
            "text": f"{header}\n[audio attached: {audio_mime}, {meta['size']} bytes]",
            "extra_content": [{"type": "audio", "data": b64, "mimeType": audio_mime}],
            "meta": meta,
            "is_binary": True,
            "media_kind": "audio",
        }

    # 3. PDF
    if ext == ".pdf" or raw.startswith(b"%PDF-"):
        if len(raw) > max_inline_bytes:
            return {
                "text": (
                    f"{header}\n<pdf: {meta['size']} bytes — exceeds inline limit ({max_inline_bytes} bytes)>"
                ),
                "extra_content": [],
                "meta": meta,
                "is_binary": True,
                "media_kind": "pdf",
            }
        b64 = base64.b64encode(raw).decode("ascii")
        return {
            "text": f"{header}\n[pdf attached: application/pdf, {meta['size']} bytes]",
            "extra_content": [
                {
                    "type": "resource",
                    "resource": {
                        "uri": target.as_uri(),
                        "mimeType": "application/pdf",
                        "blob": b64,
                    },
                }
            ],
            "meta": meta,
            "is_binary": True,
            "media_kind": "pdf",
        }

    # 4. Office documents
    if ext in OFFICE_EXTS:
        try:
            if ext == ".docx":
                extracted = _extract_docx(target)
            elif ext == ".xlsx":
                extracted = _extract_xlsx(target)
            else:
                extracted = _extract_pptx(target)
        except Exception as exc:
            extracted = f"<could not parse {ext} document: {exc}>"
        body = _truncate_text(extracted, max_bytes)
        return {
            "text": f"{header}\n[extracted {ext} text]\n{body}",
            "extra_content": [],
            "meta": meta,
            "is_binary": False,
            "media_kind": "office",
        }

    # 5. Archives
    if ext in ARCHIVE_EXTS:
        try:
            listing = _inspect_archive(target)
        except Exception as exc:
            listing = f"<could not inspect archive {target.name}: {exc}>"
        body = _truncate_text(listing, max_bytes)
        return {
            "text": f"{header}\n{body}",
            "extra_content": [],
            "meta": meta,
            "is_binary": False,
            "media_kind": "archive",
        }

    return None
