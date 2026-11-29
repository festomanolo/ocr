"""Tests for the Indra ONNX hybrid backend: HTML→Markdown tables, LaTeX math escaping,
garbled text-layer detection, real scanned table + figure + 90° rotation OCR, and multi-process pool."""

import io
import json
import os
import re
import subprocess
import sys

import pymupdf as fitz
import pytest
from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "engine"))

from ocrmd import indra_backend, layout, pdf  # noqa: E402


@pytest.fixture(scope="module")
def fixtures(tmp_path_factory):
    d = tmp_path_factory.mktemp("indra_fx")
    subprocess.run([sys.executable, os.path.join(ROOT, "tests", "make_fixtures.py"), str(d)], check=True)
    return d


def test_html_table_to_rows_handles_colspan_rowspan_and_entities():
    html_str = (
        "<table>"
        "<tr><th>Organelle</th><th colspan=\"2\">Properties &amp; Size</th></tr>"
        "<tr><td rowspan=\"2\">Mitochondrion</td><td>Respiration</td><td>2 &mu;m</td></tr>"
        "<tr><td>Double<br>membrane</td><td>ATP</td></tr>"
        "</table>"
    )
    rows = indra_backend.html_table_to_rows(html_str)
    assert rows == [
        ["Organelle", "Properties & Size", ""],
        ["Mitochondrion", "Respiration", "2 μm"],
        ["", "Double\nmembrane", "ATP"],
    ]
    md = layout.render_table(rows)
    assert "| Organelle | Properties & Size |  |" in md
    assert "Double<br>membrane" in md


def test_latex_math_spans_stay_unescaped_while_prose_and_currency_escape():
    s = r"Formula $x_1 + \frac{a_2}{b_3} = c^*$ in [1], while $50 and $100 cost_more."
    out = layout.esc(s)
    assert r"$x_1 + \frac{a_2}{b_3} = c^*$" in out
    assert r"\[1\]" in out
    assert r"cost\_more" in out
    eq = r"$$\int_0^\infty e^{-x^2}\,dx = \frac{\sqrt{\pi}}{2}$$"
    assert layout.esc(eq) == eq


def test_garbled_text_layer_detected_without_flagging_swahili_or_english(tmp_path):
    # Broken ToUnicode map (consonant-shifted cipher text)
    doc = fitz.open()
    pg = doc.new_page()
    cipher = " ".join(["bcdfghjklm", "pqrstvwxz", "zkxwvtsrq", "mnbvcxzlkj"] * 8)
    pg.insert_textbox(fitz.Rect(50, 50, 540, 400), cipher, fontsize=11)
    assert pdf.needs_ocr(pg, "auto") is True

    # Swahili prose must NEVER be flagged as garbled
    pg_swa = doc.new_page()
    swahili = (
        "Sura ya kwanza inaeleza jinsi seli za mimea na wanyama zinavyofanya kazi muhimu "
        "katika mwili wa viumbe hai wote duniani kwa kutumia nishati ya chakula."
    )
    pg_swa.insert_textbox(fitz.Rect(50, 50, 540, 400), swahili, fontsize=11)
    assert pdf.needs_ocr(pg_swa, "auto") is False
    doc.close()


def test_doctor_reports_indra_availability():
    out = subprocess.run(
        [sys.executable, "-m", "ocrmd", "--doctor"],
        cwd=os.path.join(ROOT, "engine"),
        capture_output=True, text=True, check=True,
    )
    info = json.loads(out.stdout)
    assert "indra" in info
    assert info["indra"]["available"] is indra_backend.is_available()


@pytest.mark.skipif(not indra_backend.is_available(), reason="indra-ocr not installed")
def test_real_indra_reconstructs_scanned_table_headings_and_figures(fixtures, tmp_path):
    """End-to-end run on shaded, 1.5°-tilted scanned.pdf using real Indra ONNX models."""
    opts = pdf.Options(ocr="auto", ocr_engine="indra", math=True, workers=1)
    res = pdf.convert_pdf(str(fixtures / "scanned.pdf"), str(tmp_path), opts)
    md = layout.assemble(res.pages, page_markers=False)

    assert res.ocr_engine_used == "indra"
    assert res.ocr_pages == 2
    assert "Cell Biology" in md
    assert "Chapter 1" in md and "Energy in the Cell" in md
    # Scanned table reconstructed into Markdown pipe table!
    assert res.tables >= 1
    assert "| Organelle |" in md and "Nucleus" in md and "Stores DNA" in md
    # Colour figure cropped and caption preserved
    assert res.figures >= 1
    assert re.search(r"!\[.*\]\(figures/p0001_f1\.jpg\)", md)
    assert (tmp_path / "figures" / "p0001_f1.jpg").stat().st_size > 1000
    # Running header/page numbers stripped
    assert "Biology Handbook" not in md
    assert all(p.confidence is not None and p.confidence > 75 for p in res.pages)


@pytest.mark.skipif(not indra_backend.is_available(), reason="indra-ocr not installed")
def test_real_indra_reads_sideways_90_degree_scan(fixtures, tmp_path):
    """A scanned page turned 90° sideways is automatically oriented upright and read."""
    src = fitz.open(fixtures / "scanned_flat.pdf")
    pix = src[0].get_pixmap(dpi=150, alpha=False)
    img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    sideways = img.rotate(90, expand=True)
    png = tmp_path / "sideways.png"
    sideways.save(png)
    src.close()

    res = pdf.convert_image(str(png), str(tmp_path / "out"), pdf.Options(ocr_engine="indra", math=False))
    md = layout.assemble(res.pages, page_markers=False)
    assert "Cell Biology" in md and "Mitochondrion" in md
    assert any("rotated" in n for n in res.pages[0].notes)


@pytest.mark.skipif(not indra_backend.is_available(), reason="indra-ocr not installed")
def test_indra_multiprocess_pool_preserves_page_order_and_events(fixtures, tmp_path):
    """4 scanned pages run through ProcessPoolExecutor (workers=2) and return in exact page order."""
    src = fitz.open(fixtures / "scanned_flat.pdf")
    four = fitz.open()
    for i in range(4):
        p_src = src[i % len(src)]
        pix = p_src.get_pixmap(dpi=150, alpha=False)
        buf = io.BytesIO()
        Image.frombytes("RGB", (pix.width, pix.height), pix.samples).save(buf, "JPEG", quality=85)
        p_dst = four.new_page(width=p_src.rect.width, height=p_src.rect.height)
        p_dst.insert_image(p_dst.rect, stream=buf.getvalue())
    pdf_path = tmp_path / "four_scans.pdf"
    four.save(str(pdf_path))
    four.close()
    src.close()

    events = []
    opts = pdf.Options(ocr="auto", ocr_engine="indra", math=False, workers=2)
    res = pdf.convert_pdf(str(pdf_path), str(tmp_path / "out4"), opts, progress=events.append)
    assert [p.number for p in res.pages] == [1, 2, 3, 4]
    assert res.ocr_pages == 4 and res.tables >= 2
    starts = [e["page"] for e in events if e.get("event") == "page_start"]
    dones = [e["page"] for e in events if e.get("event") == "page"]
    assert sorted(starts) == [1, 2, 3, 4] and sorted(dones) == [1, 2, 3, 4]
