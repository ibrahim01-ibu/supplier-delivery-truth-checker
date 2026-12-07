"""Live Smoke Test against the REAL Groq API (NLU + Vision OCR).

Loads .env, runs 3 real Tamil/Tanglish/English NLU utterances and 1 Vision OCR
call on a freshly generated PNG invoice image, and prints round-trip latency
and parsed JSON for every call.
"""
import asyncio
import base64
import os
import struct
import sys
import time
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.llm_extractor import extract_invoice_from_image, parse_natural_utterance


def _load_dotenv(env_path: Path) -> None:
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


# Minimal 5x7 uppercase/digit bitmap font for zero-dependency crisp PNG invoice generation
_FONT_5X7 = {
    "A": [0x0E, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11],
    "B": [0x1E, 0x11, 0x11, 0x1E, 0x11, 0x11, 0x1E],
    "C": [0x0E, 0x11, 0x10, 0x10, 0x10, 0x11, 0x0E],
    "D": [0x1C, 0x12, 0x11, 0x11, 0x11, 0x12, 0x1C],
    "E": [0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x1F],
    "F": [0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x10],
    "G": [0x0E, 0x11, 0x10, 0x17, 0x11, 0x11, 0x0F],
    "H": [0x11, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11],
    "I": [0x0E, 0x04, 0x04, 0x04, 0x04, 0x04, 0x0E],
    "K": [0x11, 0x12, 0x14, 0x18, 0x14, 0x12, 0x11],
    "L": [0x10, 0x10, 0x10, 0x10, 0x10, 0x10, 0x1F],
    "M": [0x11, 0x1B, 0x15, 0x15, 0x11, 0x11, 0x11],
    "N": [0x11, 0x19, 0x15, 0x13, 0x11, 0x11, 0x11],
    "O": [0x0E, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E],
    "P": [0x1E, 0x11, 0x11, 0x1E, 0x10, 0x10, 0x10],
    "Q": [0x0E, 0x11, 0x11, 0x11, 0x15, 0x12, 0x0D],
    "R": [0x1E, 0x11, 0x11, 0x1E, 0x14, 0x12, 0x11],
    "S": [0x0F, 0x10, 0x10, 0x0E, 0x01, 0x01, 0x1E],
    "T": [0x1F, 0x04, 0x04, 0x04, 0x04, 0x04, 0x04],
    "U": [0x11, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E],
    "V": [0x11, 0x11, 0x11, 0x11, 0x11, 0x0A, 0x04],
    "W": [0x11, 0x11, 0x11, 0x15, 0x15, 0x1B, 0x11],
    "X": [0x11, 0x11, 0x0A, 0x04, 0x0A, 0x11, 0x11],
    "Y": [0x11, 0x11, 0x0A, 0x04, 0x04, 0x04, 0x04],
    "0": [0x0E, 0x11, 0x13, 0x15, 0x19, 0x11, 0x0E],
    "1": [0x04, 0x0C, 0x04, 0x04, 0x04, 0x04, 0x0E],
    "2": [0x0E, 0x11, 0x01, 0x02, 0x04, 0x08, 0x1F],
    "3": [0x1E, 0x01, 0x01, 0x0E, 0x01, 0x01, 0x1E],
    "4": [0x02, 0x06, 0x0A, 0x12, 0x1F, 0x02, 0x02],
    "5": [0x1F, 0x10, 0x1E, 0x01, 0x01, 0x11, 0x0E],
    "6": [0x06, 0x08, 0x10, 0x1E, 0x11, 0x11, 0x0E],
    "7": [0x1F, 0x01, 0x02, 0x04, 0x08, 0x08, 0x08],
    "8": [0x0E, 0x11, 0x11, 0x0E, 0x11, 0x11, 0x0E],
    "9": [0x0E, 0x11, 0x11, 0x0F, 0x01, 0x02, 0x0C],
    ":": [0x00, 0x04, 0x04, 0x00, 0x04, 0x04, 0x00],
    "-": [0x00, 0x00, 0x00, 0x1F, 0x00, 0x00, 0x00],
    ".": [0x00, 0x00, 0x00, 0x00, 0x00, 0x0C, 0x0C],
    " ": [0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00],
}


def _generate_sample_invoice_png() -> bytes:
    lines = [
        "SUPPLIER: KUMAR ELECTRICALS",
        "INVOICE NO: KE-2026-884",
        "DATE: 12-12-2026",
        "--------------------------------",
        "ITEM: COPPER WIRE 1.5MM",
        "QTY: 100  UNIT: PIECE  RATE: 120",
        "AMOUNT: 12000.00",
    ]
    scale = 3
    w, h = 760, 320
    buf = bytearray([255] * (w * h))

    for li, text in enumerate(lines):
        y0 = 24 + li * 38
        for ci, ch in enumerate(text.upper()):
            glyph = _FONT_5X7.get(ch, _FONT_5X7[" "])
            x0 = 24 + ci * (6 * scale)
            for row in range(7):
                bits = glyph[row]
                for col in range(5):
                    if bits & (1 << (4 - col)):
                        for sy in range(scale):
                            for sx in range(scale):
                                px = x0 + col * scale + sx
                                py = y0 + row * scale + sy
                                if 0 <= px < w and 0 <= py < h:
                                    buf[py * w + px] = 15

    raw_rows = b"".join(b"\x00" + bytes(buf[y * w:(y + 1) * w]) for y in range(h))
    compressed = zlib.compress(raw_rows, level=6)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack("!IIBBBBB", w, h, 8, 0, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", compressed) + chunk(b"IEND", b"")


async def run_smoke_test() -> int:
    _load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    if not os.getenv("GROQ_API_KEY"):
        print("ERROR: GROQ_API_KEY not found in .env or environment")
        return 1

    nlu_cases = [
        "Pudhu supplier add pannu, Lakshmi Hardware, phone 9840122334, Coimbatore",
        "Machan 8 petti vandhirukku, oru petti 12 piece, 2 damaged",
        "Actually make that 9 boxes of 12 pieces, 1 loose, 3 damaged",
    ]

    all_ok = True
    print("=== LIVE GROQ NLU SMOKE TEST ===")
    for utt in nlu_cases:
        t0 = time.perf_counter()
        res = await parse_natural_utterance(utt, context={"current_page": "receive"})
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        print(f"\nUtterance: {utt}")
        print(f"Latency: {ms} ms")
        print(f"Result: {res}")
        if not res:
            all_ok = False

    print("\n=== LIVE GROQ VISION OCR SMOKE TEST ===")
    png_bytes = _generate_sample_invoice_png()
    b64 = base64.b64encode(png_bytes).decode("ascii")
    t0 = time.perf_counter()
    ocr_res = await extract_invoice_from_image(b64, mime_type="image/png")
    ms = round((time.perf_counter() - t0) * 1000.0, 2)
    print(f"Latency: {ms} ms")
    print(f"OCR Result: {ocr_res}")
    if not ocr_res or not ocr_res.get("items"):
        all_ok = False

    return 0 if all_ok else 2


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run_smoke_test()))
