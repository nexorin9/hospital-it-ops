# OCR fixtures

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
