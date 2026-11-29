"""Head-to-head Indra (ONNX) vs Tesseract benchmark on the synthetic scanned fixtures.

Ground truth = text layer of digital.pdf (the scan is rendered from it).
Usage: python3 scripts/benchmark_ocr.py
"""
import difflib
import os
import re
import subprocess
import sys
