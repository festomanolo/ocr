"""Head-to-head Indra (ONNX) vs Tesseract benchmark on the synthetic scanned fixtures.

Ground truth = text layer of digital.pdf (the scan is rendered from it).
Usage: python3 scripts/benchmark_ocr.py
"""
import difflib
import os
import re
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "engine"))

import pymupdf as fitz  # noqa: E402
from ocrmd import layout, pdf  # noqa: E402


def words(s: str):
    return re.findall(r"[A-Za-z0-9]+", s.lower())


def main():
    tmp = tempfile.mkdtemp(prefix="bench_")
    subprocess.run([sys.executable, os.path.join(ROOT, "tests", "make_fixtures.py"), tmp], check=True)
    truth = words(" ".join(p.get_text() for p in fitz.open(os.path.join(tmp, "digital.pdf"))))
    print(f"ground truth: {len(truth)} words\n")
    print(f"{'file':<18}{'engine':<11}{'workers':>7}{'sec':>8}{'word-sim':>10}")
    for name in ("scanned.pdf", "scanned_flat.pdf"):
        for engine in ("tesseract", "indra"):
            for workers in (1, 4):
                out = os.path.join(tmp, f"out_{name}_{engine}_{workers}")
                opts = pdf.Options(ocr="force", ocr_engine=engine, workers=workers, page_markers=False)
                t = time.perf_counter()
                res = pdf.convert_pdf(os.path.join(tmp, name), out, opts)
                dt = time.perf_counter() - t
                md = layout.assemble(res.pages, page_markers=False)
                sim = difflib.SequenceMatcher(None, truth, words(md), autojunk=False).ratio()
                print(f"{name:<18}{res.ocr_engine_used or engine:<11}{workers:>7}{dt:>8.1f}{sim:>10.3f}")


if __name__ == "__main__":
    main()
