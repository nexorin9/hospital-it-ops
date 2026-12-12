"""Build the OCR fixture set.

This is a one-shot helper: run it once to (re)create the desensitized
sample images used by ``tests/test_tools_ocr_edge.py``. The fixtures
are intentionally small PNGs with deterministic text so the test
suite never depends on binary blobs being committed by hand.

Generated artefacts (under ``tests/fixtures/ocr/``):

  * ``01_chinese_screenshot.png`` — Chinese-only ticket-style text
  * ``02_mixed_cjk_eng.png``      — Mixed CJK + English labels
  * ``03_low_resolution.png``     — 64×48 downscale of (2)
  * ``expected.json``             — expected OCR text per fixture
  * ``README.md``                 — human-readable description
"""

from __future__ import annotations

import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


HERE = Path(__file__).resolve().parent
SIZE = (480, 160)
COLOR_BG = (245, 246, 248)
COLOR_FG = (24, 28, 36)


def _font(size: int = 22) -> ImageFont.ImageFont:
    """Return a TrueType font that supports CJK when available.

    Falls back to PIL's default bitmap font when the system has no
    CJK-capable TTF. The fallback renders *something* (so the PNG is
    valid) but obviously won't decode the Chinese characters in the
    expected OCR text.
    """

    candidates = [
        r"C:\Windows\Fonts\msyh.ttc",  # Microsoft YaHei
        r"C:\Windows\Fonts\simhei.ttf",  # SimHei
        r"C:\Windows\Fonts\simsun.ttc",  # SimSun
        "/System/Library/Fonts/PingFang.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    ]
    for p in candidates:
        if Path(p).exists():
            try:
                return ImageFont.truetype(p, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _write_text(path: Path, lines: list[str], *, size=SIZE) -> None:
    image = Image.new("RGB", size, COLOR_BG)
    draw = ImageDraw.Draw(image)
    font = _font()
    y = 18
    for line in lines:
        draw.text((18, y), line, fill=COLOR_FG, font=font)
        y += 32
    image.save(path, "PNG")


def main() -> None:
    HERE.mkdir(parents=True, exist_ok=True)

    # 01 — pure Chinese ticket screenshot
    _write_text(
        HERE / "01_chinese_screenshot.png",
        [
            "信息科工单：HIS 价表同步失败",
            "提交人：张工 (信息科)",
            "时间：2026-10-14 09:12",
            "请协助核对 编码 与 收费项目",
        ],
    )

    # 02 — mixed CJK + English
    _write_text(
        HERE / "02_mixed_cjk_eng.png",
        [
            "PACS ServiceRequest timeout",
            "request_id: SR-2026-1014-008",
            "请协助对接 RIS 接口",
            "ext-1234  ext-5678",
        ],
    )

    # 03 — low-resolution downscale
    src = Image.open(HERE / "02_mixed_cjk_eng.png")
    small = src.resize((64, 48), Image.LANCZOS)
    small.save(HERE / "03_low_resolution.png", "PNG")

    # 04 — oversized (>10MB) is generated at test time, not committed.

    expected = {
        "01_chinese_screenshot.png": [
            "信息科工单：HIS 价表同步失败",
            "提交人：张工 (信息科)",
            "时间：2026-10-14 09:12",
            "请协助核对 编码 与 收费项目",
        ],
        "02_mixed_cjk_eng.png": [
            "PACS ServiceRequest timeout",
            "request_id: SR-2026-1014-008",
            "请协助对接 RIS 接口",
            "ext-1234  ext-5678",
        ],
        "03_low_resolution.png": "low-resolution downscale of 02 (text may not decode)",
    }
    (HERE / "expected.json").write_text(
        json.dumps(expected, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    readme = """# OCR fixtures

These PNGs are intentionally small and deterministic so the OCR test
suite never depends on a real tesseract binary at install time.

| File                       | Size (px) | Purpose                                  |
|----------------------------|-----------|------------------------------------------|
| 01_chinese_screenshot.png  | 480×160   | Pure-Chinese ticket screenshot           |
| 02_mixed_cjk_eng.png       | 480×160   | Mixed CJK + English labels               |
| 03_low_resolution.png      | 64×48     | 32× downscale of (2) — graceful degrade   |
| 04_oversized.bin           | (test-time) | 11 MB sparse file — rejection path     |

Regenerate with::

    python tests/fixtures/ocr/_build.py

The expected OCR text per file is in ``expected.json``. Tests assert
these strings when ``pytesseract`` is installed; when it is missing,
they assert the degraded/mock path instead.
"""
    (HERE / "README.md").write_text(readme, encoding="utf-8")
    print("OK: OCR fixtures generated under", HERE)


if __name__ == "__main__":
    main()
