"""PDF → Markdown.

Per page we choose the best source:
  * text layer present   → PyMuPDF text/table/figure extraction (exact, fast)
  * no/garbled text layer → render, clean (lighting + deskew), Tesseract (words+positions),
                            figure regions cut from the clean colour page.
Both produce the same layout.Page structure; layout.assemble() writes the Markdown.
"""

from __future__ import annotations

import os
import re
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

try:
    import pymupdf as fitz  # PyMuPDF >= 1.24.3
except ImportError:  # pragma: no cover
    import fitz
import numpy as np
from PIL import Image

from . import imaging, indra_backend, layout, tess, vision as visionmod
from .layout import Block, Line, Page, Span

MIN_PAGE_CHARS = 25                      # fewer non-space chars than this → scanned page (Sphere rule)
# Word/PowerPoint write bullets with Symbol/Wingdings glyphs that land in the Unicode private-use area.
PUA_MAP = {0xF0B7: "•", 0xF0A7: "▪", 0xF0D8: "➢", 0xF076: "❖", 0xF0FC: "✓", 0xF0A8: "□",
           0xF02D: "–", 0xF0E0: "→", 0xF0B2: "•", 0xF06C: "●", 0xF06E: "■"}
MONO_FONTS = ("courier", "consolas", "mono", "menlo", "monaco", "lucida console", "firacode", "sourcecode")
FIG_CAPTION_RE = re.compile(r"^\s*(fig(?:ure)?|chart|diagram|plate|picture|illustration|photo)\.?\s*[\dIVX]+",
                            re.IGNORECASE)

Progress = Callable[[dict], None]


@dataclass
class Options:
    ocr: str = "auto"                    # auto | force | off
    ocr_engine: str = "tesseract"        # tesseract | indra | auto (CLI & app pass "auto" → prefers indra)
    math: bool = True                    # inline/display LaTeX math recognition (Indra backend)
    lang: str = "eng"
    dpi: int = 300                       # OCR render resolution
    figures: bool = True
    figure_dpi: int = 200
    workers: int = max(1, min(6, (os.cpu_count() or 2) // 2))   # ≈ physical cores; 1 worker process per core
    auto_dpi: bool = True                # never render a scan at more than ~2x its real resolution
    vision: Optional["visionmod.VisionConfig"] = None   # optional second layer for difficult pages
    page_markers: bool = True
    deskew: bool = True
    tables: bool = True
    pages: Optional[List[int]] = None    # 1-based subset, None = all


@dataclass
class Result:
    pages: List[Page] = field(default_factory=list)
    figures: int = 0
    tables: int = 0
    removed_running: int = 0
    text_pages: int = 0
    ocr_pages: int = 0
    low_confidence: List[int] = field(default_factory=list)
    vision_pages: List[int] = field(default_factory=list)
    ocr_engine_used: str = ""


def resolve_ocr_engine(requested: str) -> str:
    """Resolves 'auto' | 'indra' | 'tesseract' to the concrete OCR backend."""
    req = (requested or "tesseract").strip().lower()
    if req == "indra":
        if not indra_backend.is_available():
            raise tess.OcrUnavailable("Indra OCR is not installed. Install it with:  pip install indra-ocr")
        return "indra"
    if req == "auto":
        if indra_backend.is_available():
            return "indra"
        return "tesseract"
    return "tesseract"


# ── Page classification ─────────────────────────────────────────────────────
_LATIN_WORD_RE = re.compile(r"\b[A-Za-z]{4,}\b")
_CONSONANT_RUN_RE = re.compile(r"[bcdfghjklmnpqrstvwxz]{5,}", re.IGNORECASE)
_VOWELS = set("aeiouyAEIOUY")


def _garbled_latin_layer(text: str) -> bool:
    """Detects broken PDF ToUnicode font maps that emit printable ASCII gibberish (e.g. Caesar-shifted
    glyph maps or symbol-font ciphers) without false-triggering on Swahili, European languages, or code."""
    words = _LATIN_WORD_RE.findall(text)
    if len(words) < 15:
        return False
    letters = sum(len(w) for w in words)
    vowels = sum(1 for w in words for c in w if c in _VOWELS)
    vowel_ratio = vowels / max(1, letters)
    consonant_heavy = sum(1 for w in words if _CONSONANT_RUN_RE.search(w)) / len(words)
    if vowel_ratio >= 0.20 and consonant_heavy <= 0.35:
        return False
    sys_dict = layout.Vocab.system_words()
    if sys_dict:
        known = sum(1 for w in words if w.lower() in sys_dict) / len(words)
        if known >= 0.12:
            return False
    return True


def needs_ocr(page: "fitz.Page", mode: str) -> bool:
    if mode == "force":
        return True
    if mode == "off":
        return False
    text = page.get_text("text")
    stripped = "".join(text.split())
    if len(stripped) < MIN_PAGE_CHARS:
        return True
    bad = sum(1 for c in stripped if c == "�" or (ord(c) < 32) or 0xE000 <= ord(c) <= 0xF8FF)
    if bad / len(stripped) > 0.3:        # garbled / private-use glyph text layer
        return True
    return _garbled_latin_layer(text)


def native_dpi(page: "fitz.Page") -> Optional[float]:
    """Real resolution of a scanned page (pixels of its main image / inches it covers)."""
    best = None
    for info in page.get_image_info():
        r = fitz.Rect(info["bbox"]) & page.rect
        if r.width * r.height < 0.5 * page.rect.width * page.rect.height or r.width <= 0:
            continue
        dpi = info["width"] / (r.width / 72)
        best = dpi if best is None else max(best, dpi)
    return best


def render_dpi(page: "fitz.Page", opts: "Options", engine_name: str = "tesseract") -> int:
    """Upscaling a low-dpi scan adds pixels without real detail, and OCR time grows with pixel count.
    Tesseract benefits from up to ~2x upscaling on coarse scans; Indra's neural detector resizes to its
    own input scale and preserves sharper figure contrast at the scan's true native DPI (when ≥140 dpi)."""
    target = opts.dpi
    if opts.auto_dpi and engine_name == "indra" and opts.dpi <= 300:
        target = min(opts.dpi, 220)
    if not opts.auto_dpi:
        return target
    nd = native_dpi(page)
    if nd is None:
        return target
    if engine_name == "indra" and nd >= 140:
        return int(max(144, min(target, round(nd))))
    return int(max(150, min(target, nd * 2)))


def _full_page_image(page: "fitz.Page") -> bool:
    area = page.rect.width * page.rect.height
    for info in page.get_image_info():
        r = fitz.Rect(info["bbox"]) & page.rect
        if r.width * r.height >= 0.85 * area:
            return True
    return False


# ── Text-layer pages ────────────────────────────────────────────────────────
def extract_text_page(doc_page: "fitz.Page", number: int, fig_dir: str, opts: Options,
                      counters: Dict[str, int]) -> Page:
    rect = doc_page.rect
    page = Page(number, rect.width, rect.height, "text")
    d = doc_page.get_text("dict", flags=fitz.TEXT_MEDIABOX_CLIP)

    links = []
    try:
        links = [(fitz.Rect(l["from"]), l["uri"]) for l in doc_page.get_links() if l.get("uri")]
    except Exception:
        pass

    def href_for(bbox) -> str:
        cx, cy = (bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2
        for r, uri in links:
            if r.x0 <= cx <= r.x1 and r.y0 <= cy <= r.y1:
                return uri
        return ""

    lines_all: List[Tuple[Line, int]] = []
    for bi, b in enumerate(d["blocks"]):
        if b.get("type") != 0:
            continue
        for ln in b["lines"]:
            dx, dy = ln.get("dir", (1, 0))
            if abs(dy) > 0.5 or dx < 0:          # vertical / upside-down text (margin stamps)
                continue
            spans, sizes = [], []
            for sp in ln["spans"]:
                t = sp["text"].translate(PUA_MAP)
                if not t.strip() and not spans:
                    continue
                font = sp.get("font", "").lower()
                bold = bool(sp["flags"] & 16) or any(k in font for k in ("bold", "black", "heavy", "semibold", "demi"))
                italic = bool(sp["flags"] & 2) or any(k in font for k in ("italic", "oblique"))
                mono = bool(sp["flags"] & 8) or any(k in font for k in MONO_FONTS)
                spans.append(Span(t, bold, italic, mono, href_for(sp["bbox"]) if t.strip() else ""))
                sizes.append((sp["size"], max(1, len(t.strip()))))
            if not spans or not "".join(s.text for s in spans).strip():
                continue
            tot = sum(w for _, w in sizes)
            size = sum(s * w for s, w in sizes) / tot
            lines_all.append((Line(spans, tuple(ln["bbox"]), size), bi))

    # Tables
    table_blocks: List[Block] = []
    if opts.tables:
        try:
            for t in doc_page.find_tables().tables:
                rows = [[(c or "") for c in r] for r in t.extract()]
                filled = sum(1 for r in rows for c in r if c.strip())
                cells = sum(len(r) for r in rows)
                if len(rows) >= 2 and max(len(r) for r in rows) >= 2 and cells and filled / cells >= 0.5:
                    table_blocks.append(Block("table", tuple(t.bbox), rows=rows))
        except Exception:
            pass
    lines_all = [(l, bi) for l, bi in lines_all
                 if not any(_center_in(l.bbox, tb.bbox) for tb in table_blocks)]

    figure_blocks: List[Block] = []
    if opts.figures:
        figure_blocks = _text_page_figures(doc_page, number, fig_dir, opts, lines_all, table_blocks, counters)
        lines_all = [(l, bi) for l, bi in lines_all
                     if not any(_center_in(l.bbox, fb.bbox) for fb in figure_blocks)]

    # Group the remaining lines back into the PDF's own text blocks.
    text_blocks: List[Block] = []
    current: Dict[int, Block] = {}
    for line, bi in lines_all:
        blk = current.get(bi)
        if blk is None:
            blk = Block("text", line.bbox)
            current[bi] = blk
            text_blocks.append(blk)
        blk.lines.append(line)
        x0, y0, x1, y1 = blk.bbox
        blk.bbox = (min(x0, line.bbox[0]), min(y0, line.bbox[1]), max(x1, line.bbox[2]), max(y1, line.bbox[3]))

    _attach_captions(figure_blocks, text_blocks)
    counters["tables"] += len(table_blocks)
    page.blocks = layout.order_blocks(text_blocks + table_blocks + figure_blocks, rect.width)
    return page


def _center_in(b: layout.Box, outer: layout.Box) -> bool:
    cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
    return outer[0] <= cx <= outer[2] and outer[1] <= cy <= outer[3]


def _text_page_figures(doc_page, number, fig_dir, opts, lines_all, table_blocks, counters) -> List[Block]:
    rect = doc_page.rect
    page_area = rect.width * rect.height
    rects: List[fitz.Rect] = []
    scan_like = False

    for info in doc_page.get_image_info(xrefs=True):
        r = fitz.Rect(info["bbox"]) & rect
        if r.is_empty:
            continue
        if r.width * r.height >= 0.85 * page_area:
            scan_like = True
            continue
        if r.width < 36 or r.height < 36 or r.width * r.height < 0.01 * page_area:
            continue
        if max(r.width / r.height, r.height / r.width) > 15:
            continue
        if _text_container(r, lines_all) or (info.get("xref") and _faint_image(doc_page, info["xref"])):
            continue                                  # watermark / background behind text
        rects.append(r)

    try:
        clusters = doc_page.cluster_drawings()
    except Exception:
        clusters = []
    text_boxes = [fitz.Rect(l.bbox) for l, _ in lines_all]
    for c in clusters:
        r = fitz.Rect(c) & rect
        area = r.width * r.height
        if r.width < 50 or r.height < 50 or area < 0.015 * page_area or area > 0.8 * page_area:
            continue
        if any(_center_in(tuple(r), tb.bbox) for tb in table_blocks):
            continue
        covered = sum((tb & r).width * (tb & r).height for tb in text_boxes if tb.intersects(r))
        if covered / area > 0.45 or _text_container(r, lines_all):   # boxed text / callout, not a diagram
            continue
        rects.append(r)

    rects = _merge_rects(rects, gap=6)
    rects = [r for r in rects if r.width >= 40 and r.height >= 40 and not _text_container(r, lines_all)]

    blocks: List[Block] = []
    for r in rects:
        blocks.append(_save_figure_pdf(doc_page, r, number, len(blocks) + 1, fig_dir, opts))

    if scan_like and len(doc_page.get_text("words")) >= 5:   # searchable scan: the text layer is real, pictures are what the words don't cover
        scale = opts.figure_dpi / 72
        pix = doc_page.get_pixmap(dpi=opts.figure_dpi, alpha=False)
        img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        boxes = [(int(w[0] * scale), int(w[1] * scale), int(w[2] * scale), int(w[3] * scale))
                 for w in doc_page.get_text("words")]
        gray = img.convert("L")
        for box in imaging.find_figure_regions(gray, boxes, cell=max(6, opts.figure_dpi // 25)):
            n = len(blocks) + 1
            name = f"p{number:04d}_f{n}.jpg"
            imaging.crop(img, box).save(os.path.join(fig_dir, name), quality=88)
            pdf_box = tuple(v / scale for v in box)
            blocks.append(Block("figure", pdf_box, image=f"figures/{name}", alt=f"Figure on page {number}"))

    counters["figures"] += len(blocks)
    return blocks


def _text_container(r: "fitz.Rect", lines_all) -> bool:
    """True when a candidate 'figure' mostly holds real text: a watermark or background image behind
    paragraphs, or the thin boxes Word draws around lines. Such a rectangle must never swallow its text."""
    inside = [l for l, _ in lines_all if _center_in(l.bbox, tuple(r))]
    long_lines = sum(1 for l in inside if len(l.text.split()) >= 5)
    return long_lines >= 2 or sum(len(l.text) for l in inside) > 200


def _faint_image(doc_page, xref: int) -> bool:
    """Near-blank / very low-contrast raster (typical page watermark)."""
    try:
        import io
        data = doc_page.parent.extract_image(xref)["image"]
        g = Image.open(io.BytesIO(data)).convert("L")
        g.thumbnail((96, 96))
        return float(np.asarray(g, np.float32).std()) < 18
    except Exception:
        return False


def _merge_rects(rects: List["fitz.Rect"], gap: float) -> List["fitz.Rect"]:
    rects = [fitz.Rect(r) for r in rects]
    changed = True
    while changed:
        changed = False
        for i in range(len(rects)):
            for j in range(i + 1, len(rects)):
                a = fitz.Rect(rects[i].x0 - gap, rects[i].y0 - gap, rects[i].x1 + gap, rects[i].y1 + gap)
                if a.intersects(rects[j]):
                    rects[i] = rects[i] | rects[j]
                    del rects[j]
                    changed = True
                    break
            if changed:
                break
    return rects


def _save_figure_pdf(doc_page, r: "fitz.Rect", number: int, n: int, fig_dir: str, opts: Options) -> Block:
    pad = 3
    clip = fitz.Rect(r.x0 - pad, r.y0 - pad, r.x1 + pad, r.y1 + pad) & doc_page.rect
    dpi = opts.figure_dpi
    longest = max(clip.width, clip.height) / 72 * dpi
    if longest > 2600:
        dpi = int(dpi * 2600 / longest)
    pix = doc_page.get_pixmap(clip=clip, dpi=max(72, dpi), alpha=False)
    name = f"p{number:04d}_f{n}.png"
    pix.save(os.path.join(fig_dir, name))
    return Block("figure", tuple(r), image=f"figures/{name}", alt=f"Figure on page {number}")


def _attach_captions(figures: List[Block], texts: List[Block], max_gap: float = 48) -> None:
    for fig in figures:
        fx0, fy0, fx1, fy1 = fig.bbox
        best, best_gap = None, max_gap
        for tb in texts:
            if not tb.lines or not FIG_CAPTION_RE.match(tb.text):
                continue
            x0, y0, x1, y1 = tb.bbox
            overlap = min(fx1, x1) - max(fx0, x0)
            if overlap < 0.4 * min(fx1 - fx0, x1 - x0):
                continue
            gap = y0 - fy1 if y0 >= fy1 - 4 else (fy0 - y1 if y1 <= fy0 + 4 else None)
            if gap is not None and -4 <= gap < best_gap:
                best, best_gap = tb, gap
        if best is not None:
            fig.caption = layout.join_lines([l.text for l in best.lines])
            fig.alt = fig.caption[:120]
            texts.remove(best)


# ── Scanned pages ───────────────────────────────────────────────────────────
def ocr_page_image(rgb: Image.Image, number: int, fig_dir: str, tmp_dir: str, opts: Options,
                   lang: str, counters: Dict[str, int]) -> Page:
    gray, color, _angle = imaging.clean_image(rgb, deskew=opts.deskew)
    png = os.path.join(tmp_dir, f"p{number}.png")
    gray.save(png, dpi=(opts.dpi, opts.dpi))
    words = tess.ocr_words(png, lang, psm=3, dpi=opts.dpi)
    os.unlink(png)

    W, H = gray.size
    page = Page(number, W, H, "ocr")
    solid = [w for w in words if w.conf >= 40]

    figure_blocks: List[Block] = []
    if opts.figures:
        boxes = [(w.left, w.top, w.left + w.width, w.top + w.height) for w in solid]
        regions = imaging.find_figure_regions(gray, boxes, cell=max(6, opts.dpi // 25))
        # A region that holds a lot of confidently read text is a decorated text box, not a picture.
        def words_in(box):
            return sum(1 for w in words if w.conf >= 60 and box[0] <= w.left + w.width / 2 <= box[2]
                       and box[1] <= w.top + w.height / 2 <= box[3])
        regions = [r for r in regions if words_in(r) <= 40]
        for n, box in enumerate(regions, start=1):
            name = f"p{number:04d}_f{n}.jpg"
            imaging.crop(color, box).save(os.path.join(fig_dir, name), quality=88)
            figure_blocks.append(Block("figure", tuple(float(v) for v in box), image=f"figures/{name}",
                                       alt=f"Figure on page {number}"))
        # Words inside a figure are its labels; they stay in the picture, not the prose.
        def inside(w):
            cx, cy = w.left + w.width / 2, w.top + w.height / 2
            return any(b.bbox[0] <= cx <= b.bbox[2] and b.bbox[1] <= cy <= b.bbox[3] for b in figure_blocks)
        words = [w for w in words if not inside(w)]
    words = [w for w in words if w.conf >= 20 and not (len(w.text) == 1 and not w.text.isalnum())]

    groups: Dict[Tuple[int, int], Dict[int, List[tess.Word]]] = {}
    for w in words:
        groups.setdefault((w.block, w.par), {}).setdefault(w.line, []).append(w)
    text_blocks: List[Block] = []
    for key in sorted(groups):
        blk = Block("text", (0, 0, 0, 0))
        boxes = []
        for ln_no in sorted(groups[key]):
            ws = sorted(groups[key][ln_no], key=lambda w: w.left)
            text = " ".join(w.text for w in ws)
            bbox = (min(w.left for w in ws), min(w.top for w in ws),
                    max(w.left + w.width for w in ws), max(w.top + w.height for w in ws))
            heights = sorted(w.height for w in ws)
            size = float(np.median(heights))
            blk.lines.append(Line([Span(text)], bbox, size))
            boxes.append(bbox)
        blk.bbox = (min(b[0] for b in boxes), min(b[1] for b in boxes),
                    max(b[2] for b in boxes), max(b[3] for b in boxes))
        text_blocks.append(blk)

    _attach_captions(figure_blocks, text_blocks, max_gap=H * 0.05)
    if words:
        page.confidence = sum(w.conf for w in words) / len(words)
    counters["figures"] += len(figure_blocks)
    page.blocks = layout.order_blocks(text_blocks + figure_blocks, W)
    if opts.vision and opts.vision.wants(page.confidence):
        _vision_pass(page, gray, figure_blocks, opts.vision)
    return page


def _vision_pass(page: Page, gray: Image.Image, figures: List[Block], cfg: "visionmod.VisionConfig") -> None:
    """Layer 2: replace this page's text with the vision model's Markdown, keeping layer-1 figures."""
    try:
        pieces = visionmod.split_blocks(visionmod.read_page(cfg, gray))
    except visionmod.VisionError as e:
        page.notes.append(f"vision layer failed, kept Tesseract text: {e}")
        return
    captions = {re.sub(r"\W+", "", f.caption.lower()) for f in figures if f.caption}
    pieces = [p for p in pieces if re.sub(r"\W+", "", p.lower().strip("*_ ")) not in captions]     # caption is on the figure
    n = max(1, len(pieces))
    raw = [Block("raw", (0, (i + 0.5) / n * page.height, page.width, (i + 0.5) / n * page.height + 1), raw=piece)
           for i, piece in enumerate(pieces)]
    page.blocks = sorted(raw + figures, key=lambda b: b.bbox[1])    # figures keep their real vertical position
    page.engine = "vision"


# ── Whole document ──────────────────────────────────────────────────────────
# ── parallel worker pools (separate processes: rendering, table finding & ONNX inference run GIL-free) ──
_WORKER_DOC = None
_WORKER_INDRA_PATH: Optional[str] = None


def _pool_init(path: str) -> None:
    global _WORKER_DOC
    import sys
    sys.stdout = sys.stderr          # stdout carries the JSON progress stream; keep library chatter off it
    _WORKER_DOC = fitz.open(path)


def _pool_extract(n: int, fig_dir: str, opts: "Options"):
    counters = {"figures": 0, "tables": 0}
    pg = extract_text_page(_WORKER_DOC[n - 1], n, fig_dir, opts, counters)
    return n, pg, counters


def _ocr_pool_init(path: str, model_path: str, math_on: bool) -> None:
    """Initializes one single-threaded Indra ONNX worker process with its own open PDF handle."""
    global _WORKER_DOC, _WORKER_INDRA_PATH
    import sys
    sys.stdout = sys.stderr
    try:
        import cv2
        cv2.setNumThreads(1)
    except Exception:
        pass
    _WORKER_DOC = fitz.open(path)
    _WORKER_INDRA_PATH = model_path
    indra_backend._get_runner(threads=1, math=math_on, model_path=model_path)


def _ocr_pool_work(n: int, fig_dir: str, opts: "Options"):
    """Renders, cleans, runs Indra ONNX OCR, and crops colour figures for one page inside a worker process."""
    dpi = render_dpi(_WORKER_DOC[n - 1], opts, engine_name="indra")
    pix = _WORKER_DOC[n - 1].get_pixmap(dpi=dpi, alpha=False)
    rgb = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    counters = {"figures": 0, "tables": 0}
    if imaging.is_blank(rgb):
        pg = Page(n, rgb.width, rgb.height, "ocr", notes=["blank"], engine="indra")
    else:
        pg = indra_backend.ocr_page_image(
            rgb, n, fig_dir, replace_dpi(opts, dpi), counters,
            attach_captions_fn=_attach_captions,
            vision_pass_fn=None,
            threads=1,
            model_path=_WORKER_INDRA_PATH,
        )
    return n, pg, counters


def _max_ram_workers(per_worker_bytes: int = 1_500_000_000) -> int:
    try:
        ram = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
        return max(1, int(ram // per_worker_bytes))
    except (AttributeError, ValueError, OSError):
        return 8


def replace_dpi(opts: Options, dpi: int) -> Options:
    import dataclasses
    return dataclasses.replace(opts, dpi=dpi)


def convert_pdf(path: str, out_dir: str, opts: Options, progress: Progress = lambda e: None) -> Result:
    fig_dir = os.path.join(out_dir, "figures")
    os.makedirs(fig_dir, exist_ok=True)
    doc = fitz.open(path)
    if doc.needs_pass:
        raise ValueError("This PDF is password-protected.")
    total = doc.page_count
    wanted = [p for p in (opts.pages or range(1, total + 1)) if 1 <= p <= total]

    kinds = {n: ("ocr" if needs_ocr(doc[n - 1], opts.ocr) else "text") for n in wanted}
    ocr_list = [n for n in wanted if kinds[n] == "ocr"]
    lang = opts.lang
    engine_name = ""
    indra_model_path: Optional[str] = None
    if ocr_list:
        engine_name = resolve_ocr_engine(opts.ocr_engine)
        if engine_name == "indra":
            indra_model_path = indra_backend.ensure_models(math=opts.math)
            lang = "multi+math" if opts.math else "multi"
        else:
            lang = tess.resolve_lang(opts.lang)          # raises OcrUnavailable with install hint

    active_workers = min(opts.workers, max(1, len(ocr_list)), _max_ram_workers()) if engine_name == "indra" \
        else min(opts.workers, max(1, len(ocr_list)))
    progress({"event": "start", "total": len(wanted), "pages": wanted, "ocr_pages": ocr_list,
              "lang": lang if ocr_list else "", "ocr_engine": engine_name,
              "workers": active_workers})
    result = Result(ocr_engine_used=engine_name)
    counters = {"figures": 0, "tables": 0}
    pages: Dict[int, Page] = {}
    lock = threading.Lock()
    done = [0]

    def tick(n: int, kind: str, pg: Optional[Page] = None):
        md, figs = "", []
        if pg is not None:
            md = layout.assemble([pg], page_markers=False)
            figs = [b.image for b in pg.blocks if b.kind == "figure"]
        with lock:
            done[0] += 1
            progress({"event": "page", "page": n, "kind": kind, "done": done[0], "total": len(wanted),
                      "md": md, "figures": figs, "engine": (pg.engine if pg is not None else ""),
                      "conf": round(pg.confidence, 1) if pg is not None and pg.confidence is not None else None})

    text_list = [n for n in wanted if kinds[n] == "text"]

    def extract_sequentially(todo):
        for n in todo:
            pages[n] = extract_text_page(doc[n - 1], n, fig_dir, opts, counters)
            tick(n, "text", pages[n])

    if len(text_list) >= 3 and opts.workers > 1:
        import multiprocessing
        from concurrent.futures import ProcessPoolExecutor, as_completed
        try:
            with ProcessPoolExecutor(max_workers=min(opts.workers, len(text_list)),
                                     mp_context=multiprocessing.get_context("spawn"),
                                     initializer=_pool_init, initargs=(path,)) as ex:
                futures = [ex.submit(_pool_extract, n, fig_dir, opts) for n in text_list]
                for fut in as_completed(futures):
                    n, pg, c = fut.result()
                    pages[n] = pg
                    counters["figures"] += c["figures"]
                    counters["tables"] += c["tables"]
                    tick(n, "text", pg)
        except Exception as e:                       # sandboxed / unusual environment: just do it in-process
            progress({"event": "warning", "message": f"Parallel extraction unavailable ({type(e).__name__}); continuing in one process."})
            extract_sequentially([n for n in text_list if n not in pages])
    else:
        extract_sequentially(text_list)

    if ocr_list:
        if engine_name == "indra":
            use_proc_pool = len(ocr_list) >= 3 and active_workers > 1 and opts.vision is None
            if use_proc_pool:
                import multiprocessing
                from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
                try:
                    todo_iter = iter(ocr_list)
                    in_flight = {}
                    with ProcessPoolExecutor(
                        max_workers=active_workers,
                        mp_context=multiprocessing.get_context("spawn"),
                        initializer=_ocr_pool_init,
                        initargs=(path, indra_model_path, opts.math),
                    ) as ex:
                        for _ in range(active_workers):
                            nxt = next(todo_iter, None)
                            if nxt is None:
                                break
                            progress({"event": "page_start", "page": nxt})
                            in_flight[ex.submit(_ocr_pool_work, nxt, fig_dir, opts)] = nxt
                        while in_flight:
                            finished_set, _ = wait(in_flight.keys(), return_when=FIRST_COMPLETED)
                            for fut in finished_set:
                                in_flight.pop(fut, None)
                                n, pg, c = fut.result()
                                pages[n] = pg
                                counters["figures"] += c["figures"]
                                counters["tables"] += c["tables"]
                                tick(n, "ocr", pg)
                                nxt = next(todo_iter, None)
                                if nxt is not None:
                                    progress({"event": "page_start", "page": nxt})
                                    in_flight[ex.submit(_ocr_pool_work, nxt, fig_dir, opts)] = nxt
                except Exception as e:
                    progress({"event": "warning", "message": f"Parallel Indra pool unavailable ({type(e).__name__}); continuing in one process."})

            remaining_indra = [n for n in ocr_list if n not in pages]
            if remaining_indra:
                # Few pages (1-2) or vision pass enabled: run in-process with multi-threaded ONNX.
                inproc_threads = max(1, min(8, os.cpu_count() or 4))
                for n in remaining_indra:
                    progress({"event": "page_start", "page": n})
                    dpi = render_dpi(doc[n - 1], opts, engine_name="indra")
                    pix = doc[n - 1].get_pixmap(dpi=dpi, alpha=False)
                    rgb = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
                    local = {"figures": 0, "tables": 0}
                    if imaging.is_blank(rgb):
                        pg = Page(n, rgb.width, rgb.height, "ocr", notes=["blank"], engine="indra")
                    else:
                        pg = indra_backend.ocr_page_image(
                            rgb, n, fig_dir, replace_dpi(opts, dpi), local,
                            attach_captions_fn=_attach_captions,
                            vision_pass_fn=_vision_pass,
                            threads=inproc_threads,
                            model_path=indra_model_path,
                        )
                    counters["figures"] += local["figures"]
                    counters["tables"] += local["tables"]
                    pages[n] = pg
                    tick(n, "ocr", pg)
        else:
            render_lock = threading.Lock()               # PyMuPDF documents are not thread-safe
            with tempfile.TemporaryDirectory(prefix="ocrmd-") as tmp:
                def work(n: int) -> Page:
                    with lock:
                        progress({"event": "page_start", "page": n})
                    with render_lock:
                        dpi = render_dpi(doc[n - 1], opts, engine_name="tesseract")
                        pix = doc[n - 1].get_pixmap(dpi=dpi, alpha=False)
                        rgb = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
                    local = {"figures": 0, "tables": 0}
                    if imaging.is_blank(rgb):                  # nothing to read: skip the slow part
                        pg = Page(n, rgb.width, rgb.height, "ocr", notes=["blank"])
                    else:
                        pg = ocr_page_image(rgb, n, fig_dir, tmp, replace_dpi(opts, dpi), lang, local)
                    with lock:
                        counters["figures"] += local["figures"]
                    tick(n, "ocr", pg)
                    return pg
                with ThreadPoolExecutor(max_workers=max(1, opts.workers)) as pool:
                    for n, pg in zip(ocr_list, pool.map(work, ocr_list)):
                        pages[n] = pg

    ordered = [pages[n] for n in wanted]
    result.pages = ordered
    result.removed_running = layout.strip_running(ordered)
    result.figures, result.tables = counters["figures"], counters["tables"]
    result.text_pages = sum(1 for p in ordered if p.kind == "text")
    result.ocr_pages = sum(1 for p in ordered if p.kind == "ocr")
    result.low_confidence = [p.number for p in ordered if p.confidence is not None and p.confidence < 60]
    result.vision_pages = [p.number for p in ordered if p.engine == "vision"]
    doc.close()
    return result


def convert_image(path: str, out_dir: str, opts: Options, progress: Progress = lambda e: None) -> Result:
    """A single scanned image (png/jpg/tiff/…) is treated as one scanned page (or N frames for TIFF)."""
    fig_dir = os.path.join(out_dir, "figures")
    os.makedirs(fig_dir, exist_ok=True)
    engine_name = resolve_ocr_engine(opts.ocr_engine)
    indra_model_path: Optional[str] = None
    if engine_name == "indra":
        indra_model_path = indra_backend.ensure_models(math=opts.math)
        lang = "multi+math" if opts.math else "multi"
    else:
        lang = tess.resolve_lang(opts.lang)
    img = Image.open(path)
    frames = []
    try:
        n = getattr(img, "n_frames", 1)
        for i in range(n):
            img.seek(i)
            frames.append(img.convert("RGB").copy())
    except EOFError:
        pass
    progress({"event": "start", "total": len(frames), "pages": list(range(1, len(frames) + 1)),
              "ocr_pages": list(range(1, len(frames) + 1)), "lang": lang, "ocr_engine": engine_name, "workers": 1})
    counters = {"figures": 0, "tables": 0}
    pages = []
    if engine_name == "indra":
        inproc_threads = max(1, min(8, os.cpu_count() or 4))
        for i, frame in enumerate(frames, start=1):
            progress({"event": "page_start", "page": i})
            pg = indra_backend.ocr_page_image(
                frame, i, fig_dir, opts, counters,
                attach_captions_fn=_attach_captions,
                vision_pass_fn=_vision_pass,
                threads=inproc_threads,
                model_path=indra_model_path,
            )
            pages.append(pg)
            progress({"event": "page", "page": i, "kind": "ocr", "done": i, "total": len(frames),
                      "md": layout.assemble([pg], page_markers=False),
                      "figures": [b.image for b in pg.blocks if b.kind == "figure"],
                      "engine": pg.engine,
                      "conf": round(pg.confidence, 1) if pg.confidence is not None else None})
    else:
        with tempfile.TemporaryDirectory(prefix="ocrmd-") as tmp:
            for i, frame in enumerate(frames, start=1):
                progress({"event": "page_start", "page": i})
                pages.append(ocr_page_image(frame, i, fig_dir, tmp, opts, lang, counters))
                progress({"event": "page", "page": i, "kind": "ocr", "done": i, "total": len(frames),
                          "md": layout.assemble([pages[-1]], page_markers=False),
                          "figures": [b.image for b in pages[-1].blocks if b.kind == "figure"],
                          "conf": round(pages[-1].confidence, 1) if pages[-1].confidence is not None else None})
    res = Result(pages=pages, figures=counters["figures"], tables=counters["tables"],
                 ocr_pages=len(pages), ocr_engine_used=engine_name)
    res.removed_running = layout.strip_running(pages)
    res.low_confidence = [p.number for p in pages if p.confidence is not None and p.confidence < 60]
    res.vision_pages = [p.number for p in pages if p.engine == "vision"]
    return res
