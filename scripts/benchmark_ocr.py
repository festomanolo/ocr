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
