"""Indra OCR backend (datalab-to/indra on ONNX Runtime, CPU-first, 80+ languages, tables & LaTeX math).

Combines OCR Studio's strengths with Indra's neural pipeline:
  * Sphere uneven-lighting flatten (imaging.clean_image) fixes Indra's weakness on shadowed/phone scans.
  * Indra's orient.onnx (0/90/180/270° + vertical CJK) + coarse-to-fine ±45° deskew straightens pages.
  * In-memory grayscale NumPy array goes straight into OrtOCR (zero PNG disk writes, zero subprocess spawn).
  * OrderNet layout classes + tsr_rel/tsr_split/tsr_refine reconstruct scanned tables into Markdown pipe tables,
    preserve inline/display LaTeX math ($...$ / $$...$$), and drop running page footers/headers.
  * Neural Picture boxes + Sphere contrast-grid figure detector crop upright colour figures with captions.
"""

from __future__ import annotations

import html
import os
import re
import threading
from html.parser import HTMLParser
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
from PIL import Image

from . import imaging, layout
from .layout import Block, Line, Page, Span
from .tess import OcrUnavailable

PROJECT_ROOT = Path(__file__).resolve().parents[2]
APP_SUPPORT = Path.home() / "Library" / "Application Support" / "OCR Studio" / "models" / "indra-ocr"

_TABLE_RE = re.compile(r"<table\b[^>]*>.*?</table>", re.IGNORECASE | re.DOTALL)
_FIG_CAPTION_RE = re.compile(r"^\s*(fig(?:ure)?|chart|diagram|plate|picture|illustration|photo)\.?\s*[\dIVX]+",
                             re.IGNORECASE)
_WHOLE_MATH_RE = re.compile(r"^\$[^$\n]+\$$")

# OrtOCR mutates per-call scratch fields (_pic, _prob, _det_in, _page_rtl, math.accepted) on self,
# so each cached instance carries its own lock for thread safety when used inside one process.
# Multi-process workers each hold a private single-threaded instance and never contend on this lock.
_CACHE_LOCK = threading.Lock()
_RUNNERS: Dict[Tuple[int, bool, str], Tuple[object, threading.Lock]] = {}


def is_available() -> bool:
    """True when the indra_ocr Python package can be imported (unless disabled via OCRMD_INDRA=0)."""
    if os.environ.get("OCRMD_INDRA", "1").strip().lower() in ("0", "false", "off", "no"):
        return False
    try:
        import indra_ocr  # noqa: F401
        return True
    except ImportError:
        return False


def local_model_dir() -> Optional[Path]:
    """Optional explicit/bundled model directory before falling back to Hugging Face Hub cache."""
    env = os.environ.get("INDRA_OCR_MODEL_DIR", "").strip()
    candidates = ([Path(env).expanduser()] if env else []) + [
        PROJECT_ROOT / "models" / "indra-ocr",
        APP_SUPPORT,
    ]
    for p in candidates:
        if (p / "det.onnx").exists() and (p / "meta.json").exists() and (
            (p / "rec.onnx").exists() or (p / "rec.int8.onnx").exists()
        ):
            return p
    return None


def availability() -> dict:
    """Fast, offline-safe health report for `python -m ocrmd --doctor` and the SwiftUI Engine tab."""
    if not is_available():
        return {"available": False, "version": "", "models_cached": False, "math_cached": False, "model_dir": ""}
    import indra_ocr
    from indra_ocr import models as imodels

    loc = local_model_dir()
    if loc is not None:
        has_math = all((loc / f).exists() for f in ("mathcls.onnx", "math_enc.onnx", "math_meta.json"))
        return {
            "available": True,
            "version": getattr(indra_ocr, "__version__", ""),
            "models_cached": True,
            "math_cached": has_math,
            "model_dir": str(loc),
        }

    model_path = ""
    base_ok = False
    math_ok = False
    try:
        from huggingface_hub import snapshot_download
        allow, ignore = imodels.download_patterns(math=False)
        p = Path(snapshot_download(imodels.HF_REPO, revision=imodels.HF_REVISION,
                                   allow_patterns=allow, ignore_patterns=ignore, local_files_only=True))
        if all((p / f).exists() for f in ("det.onnx", "meta.json")):
            base_ok = True
            model_path = str(p)
        allow_m, ignore_m = imodels.download_patterns(math=True)
        pm = Path(snapshot_download(imodels.HF_REPO, revision=imodels.HF_REVISION,
                                    allow_patterns=allow_m, ignore_patterns=ignore_m, local_files_only=True))
        if base_ok and all((pm / f).exists() for f in imodels.MATH_FILES):
            math_ok = True
            model_path = str(pm)
    except Exception:
        pass
    return {
        "available": True,
        "version": getattr(indra_ocr, "__version__", ""),
        "models_cached": base_ok,
        "math_cached": math_ok,
        "model_dir": model_path,
    }


def ensure_models(math: bool = True) -> str:
    """Resolves (and on first run downloads) the Indra ONNX model directory once in the parent process
    so parallel worker processes load from disk without racing to download."""
    if not is_available():
        raise OcrUnavailable("Indra OCR is not installed. Run:  pip install indra-ocr")
    from indra_ocr import ModelError, model_dir
    loc = local_model_dir()
    try:
        return str(model_dir(loc, math=math))
    except ModelError as e:
        raise OcrUnavailable(str(e)) from e


def _get_runner(threads: int = 1, math: bool = True, model_path: Optional[str] = None):
    """Returns (OrtOCR, lock) cached for this process."""
    if not is_available():
        raise OcrUnavailable("Indra OCR is not installed. Run:  pip install indra-ocr")
    resolved = model_path or ensure_models(math=math)
    key = (max(1, int(threads)), bool(math), resolved)
    with _CACHE_LOCK:
        hit = _RUNNERS.get(key)
        if hit is not None:
            return hit
        from indra_ocr.pipeline import OrtOCR
        # furniture=True keeps Page-Header / Page-Footer in blocks with explicit labels so we can
        # preserve page-1 titles while dropping running headers/footers even on 1-2 page scans.
        ocr = OrtOCR(
            resolved,
            threads=max(1, int(threads)),
            furniture=True,
            math=bool(math),
        )
        pair = (ocr, threading.Lock())
        _RUNNERS[key] = pair
        return pair


def run_indra(gray_np: np.ndarray, turn: bool = True, threads: int = 1, math: bool = True,
              model_path: Optional[str] = None):
    """Runs Indra OCR on an in-memory uint8 grayscale image array and returns indra_ocr.Page."""
    ocr, lock = _get_runner(threads=threads, math=math, model_path=model_path)
    arr = np.ascontiguousarray(gray_np, dtype=np.uint8)
    with lock:
        return ocr(arr, turn=turn)


# ── HTML <table> → Markdown rows ────────────────────────────────────────────
class _TableHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: List[List[Tuple[int, int, str]]] = []   # [(colspan, rowspan, text), ...]
        self._in_cell = False
        self._buf: List[str] = []
        self._colspan = 1
        self._rowspan = 1

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t == "tr":
            self.rows.append([])
        elif t in ("td", "th"):
            if not self.rows:
                self.rows.append([])
            self._in_cell = True
            self._buf = []
            amap = {k.lower(): (v or "") for k, v in attrs}
            try:
                self._colspan = max(1, min(32, int(amap.get("colspan", "1") or "1")))
            except ValueError:
                self._colspan = 1
            try:
                self._rowspan = max(1, min(64, int(amap.get("rowspan", "1") or "1")))
            except ValueError:
                self._rowspan = 1
        elif t == "br" and self._in_cell:
            self._buf.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("td", "th") and self._in_cell:
            text = re.sub(r"[ \t]+", " ", "".join(self._buf))
            text = "\n".join(part.strip() for part in text.splitlines()).strip()
            self.rows[-1].append((self._colspan, self._rowspan, text))
            self._in_cell = False
            self._buf = []

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._buf.append(data)


def html_table_to_rows(table_html: str) -> List[List[str]]:
    """Converts an Indra <table>...</table> HTML snippet into rectangular string rows for layout.render_table."""
    parser = _TableHTMLParser()
    parser.feed(table_html)
    parser.close()
    if not parser.rows:
        return []

    grid: Dict[Tuple[int, int], str] = {}
    max_r = len(parser.rows)
    max_c = 0
    for r_idx, raw_row in enumerate(parser.rows):
        c_idx = 0
        for colspan, rowspan, text in raw_row:
            while (r_idx, c_idx) in grid:
                c_idx += 1
            for dr in range(rowspan):
                for dc in range(colspan):
                    rr, cc = r_idx + dr, c_idx + dc
                    max_r = max(max_r, rr + 1)
                    max_c = max(max_c, cc + 1)
                    grid[(rr, cc)] = text if (dr == 0 and dc == 0) else ""
            c_idx += colspan

    if max_c == 0:
        return []
    out: List[List[str]] = []
    for r in range(max_r):
        row = [html.unescape(grid.get((r, c), "")).strip() for c in range(max_c)]
        if any(row):
            out.append(row)
    return out


def _geometric_table_rows(lines: Sequence[Line]) -> List[List[str]]:
    """Fallback row/column grouping if a Table block had no corresponding <table> HTML."""
    if len(lines) < 2:
        return []
    med_h = float(np.median([max(1.0, l.bbox[3] - l.bbox[1]) for l in lines]))
    by_y = sorted(lines, key=lambda l: ((l.bbox[1] + l.bbox[3]) / 2, l.bbox[0]))
    row_groups: List[List[Line]] = []
    for ln in by_y:
        cy = (ln.bbox[1] + ln.bbox[3]) / 2
        if row_groups and abs(cy - np.mean([(x.bbox[1] + x.bbox[3]) / 2 for x in row_groups[-1]])) < 0.55 * med_h:
            row_groups[-1].append(ln)
        else:
            row_groups.append([ln])
    for rg in row_groups:
        rg.sort(key=lambda l: l.bbox[0])
    cols = max(len(rg) for rg in row_groups)
    if cols < 2 or len(row_groups) < 2:
        return []
    return [[l.text for l in rg] + [""] * (cols - len(rg)) for rg in row_groups]


# ── Page conversion (PIL RGB → layout.Page) ─────────────────────────────────
def ocr_page_image(
    rgb: Image.Image,
    number: int,
    fig_dir: str,
    opts,
    counters: Dict[str, int],
    attach_captions_fn,
    vision_pass_fn=None,
    threads: int = 1,
    model_path: Optional[str] = None,
) -> Page:
    """Flattens lighting, runs Indra OCR in memory, crops upright colour figures, and builds layout.Page."""
    # 1. Flatten uneven lighting/shadows (Sphere pipeline), leaving rotation + fine deskew to Indra.
    gray_pil, color_pil, _ = imaging.clean_image(rgb, deskew=False)
    gray_np = np.asarray(gray_pil, dtype=np.uint8)

    ipage = run_indra(
        gray_np,
        turn=bool(opts.deskew),
        threads=threads,
        math=bool(getattr(opts, "math", True)),
        model_path=model_path,
    )

    # 2. If Indra rotated a sideways/upside-down scan (90/180/270°), rotate gray & colour images to match
    #    so page dimensions, line boxes, and cropped figures are all upright.
    rot = int(getattr(ipage, "rotation", 0) or 0)
    k = (rot // 90) % 4 if rot % 90 == 0 else 0
    if k:
        gray_pil = Image.fromarray(np.ascontiguousarray(np.rot90(gray_np, -k)))
        color_pil = Image.fromarray(np.ascontiguousarray(np.rot90(np.asarray(color_pil), -k)))

    W, H = gray_pil.size
    page = Page(number, W, H, "ocr", engine="indra")
    if rot:
        page.notes.append(f"rotated {rot}°")

    raw_lines = list(getattr(ipage, "lines", []) or [])
    if raw_lines:
        confs = [float(ln.conf) * 100.0 for ln in raw_lines if getattr(ln, "text", "").strip()]
        if confs:
            page.confidence = sum(confs) / len(confs)

    # 3. Figures: combine Sphere's non-text contrast detector with Indra's neural Picture boxes.
    figure_blocks: List[Block] = []
    excluded_lines: set = set()
    if opts.figures:
        solid_boxes = [
            (int(ln.box[0]), int(ln.box[1]), int(ln.box[2]), int(ln.box[3]))
            for ln in raw_lines
            if getattr(ln, "conf", 0.0) >= 0.40 and getattr(ln, "text", "").strip()
        ]
        cand_regions = list(imaging.find_figure_regions(gray_pil, solid_boxes, cell=max(6, opts.dpi // 25)))

        page_area = float(max(1, W * H))
        for b in getattr(ipage, "blocks", []) or []:
            if b.get("label") == "Picture":
                bx = b.get("bbox") or []
                if len(bx) >= 4:
                    ix0, iy0 = max(0, int(bx[0])), max(0, int(bx[1]))
                    ix1, iy1 = min(W, int(bx[2])), min(H, int(bx[3]))
                    area = (ix1 - ix0) * (iy1 - iy0)
                    if (ix1 - ix0) >= W * 0.08 and (iy1 - iy0) >= H * 0.05 and 0.008 * page_area <= area <= 0.65 * page_area:
                        cand_regions.append((ix0, iy0, ix1, iy1))

        regions = imaging._merge_overlapping(cand_regions) if cand_regions else []

        def words_in(box: Tuple[int, int, int, int]) -> int:
            total_w = 0
            for ln in raw_lines:
                if getattr(ln, "conf", 0.0) < 0.55 or not ln.text.strip():
                    continue
                cx = (ln.box[0] + ln.box[2]) / 2
                cy = (ln.box[1] + ln.box[3]) / 2
                if box[0] <= cx <= box[2] and box[1] <= cy <= box[3]:
                    total_w += len(ln.text.split())
            return total_w

        regions = [r for r in regions if words_in(r) <= 40]
        for n_fig, box in enumerate(regions, start=1):
            name = f"p{number:04d}_f{n_fig}.jpg"
            imaging.crop(color_pil, box).save(os.path.join(fig_dir, name), quality=88)
            figure_blocks.append(
                Block("figure", tuple(float(v) for v in box), image=f"figures/{name}", alt=f"Figure on page {number}")
            )

        # Short labels inside a figure belong to the diagram, never the prose; keep real captions outside.
        for idx, ln in enumerate(raw_lines):
            if _FIG_CAPTION_RE.match(ln.text or ""):
                continue
            cx = (ln.box[0] + ln.box[2]) / 2
            cy = (ln.box[1] + ln.box[3]) / 2
            if any(fb.bbox[0] <= cx <= fb.bbox[2] and fb.bbox[1] <= cy <= fb.bbox[3] for fb in figure_blocks):
                excluded_lines.add(idx)

    # 4. Pair OrderNet blocks with Indra's lines and <table> HTML outputs.
    html_tables = _TABLE_RE.findall(getattr(ipage, "markdown", "") or "")
    table_cursor = 0

    kept_indices = [
        idx for idx, ln in enumerate(raw_lines)
        if idx not in excluded_lines
        and (ln.text or "").strip()
        and getattr(ln, "conf", 0.0) >= 0.20
    ]

    heights = [max(1.0, float(raw_lines[i].box[3] - raw_lines[i].box[1])) for i in kept_indices]
    body_h = float(np.median(heights)) if heights else 12.0

    iblocks = [b for b in (getattr(ipage, "blocks", []) or []) if b.get("label") != "Picture"]
    text_blocks: List[Block] = []
    table_blocks: List[Block] = []
    block_seq: Dict[int, int] = {}

    if iblocks and kept_indices:
        # Assign each kept line (already in OrderNet reading order) to the matching OrderNet block.
        assigned: Dict[int, List[int]] = {bi: [] for bi in range(len(iblocks))}
        for li in kept_indices:
            ln = raw_lines[li]
            cx = (ln.box[0] + ln.box[2]) / 2
            cy = (ln.box[1] + ln.box[3]) / 2
            best_bi = None
            best_dist = float("inf")
            for bi, b in enumerate(iblocks):
                bx = b.get("bbox") or [0, 0, 0, 0]
                if bx[0] - 4 <= cx <= bx[2] + 4 and bx[1] - 4 <= cy <= bx[3] + 4:
                    area = max(1.0, (bx[2] - bx[0]) * (bx[3] - bx[1]))
                    if area < best_dist:
                        best_dist = area
                        best_bi = bi
            if best_bi is None:
                # Nearest block center fallback
                for bi, b in enumerate(iblocks):
                    bx = b.get("bbox") or [0, 0, 0, 0]
                    d = abs(cy - (bx[1] + bx[3]) / 2) + 0.25 * abs(cx - (bx[0] + bx[2]) / 2)
                    if d < best_dist:
                        best_dist = d
                        best_bi = bi
            if best_bi is not None:
                assigned[best_bi].append(li)

        for bi, b in enumerate(iblocks):
            label = b.get("label", "Text")
            line_ids = assigned.get(bi, [])
            is_table_label = label == "Table"
            raw_table_html = ""
            if is_table_label and table_cursor < len(html_tables):
                raw_table_html = html_tables[table_cursor]
                table_cursor += 1

            if not line_ids and not raw_table_html:
                continue

            lines_obj = [
                Line(
                    [Span(raw_lines[i].text.strip())],
                    tuple(float(v) for v in raw_lines[i].box[:4]),
                    max(1.0, float(raw_lines[i].box[3] - raw_lines[i].box[1])),
                )
                for i in line_ids
            ]
            if lines_obj:
                bbox = (
                    min(l.bbox[0] for l in lines_obj),
                    min(l.bbox[1] for l in lines_obj),
                    max(l.bbox[2] for l in lines_obj),
                    max(l.bbox[3] for l in lines_obj),
                )
            else:
                bx = b.get("bbox") or [0, 0, W, 1]
                bbox = (float(bx[0]), float(bx[1]), float(bx[2]), float(bx[3]))

            joined_text = " ".join(l.text for l in lines_obj).strip()

            # Running furniture: OrderNet explicitly marks Page-Footer and Page-Header even on 1-page scans.
            if label == "Page-Footer" and not _FIG_CAPTION_RE.match(joined_text):
                continue
            if label == "Page-Header" and bbox[3] < H * 0.16:
                max_h = max((l.size for l in lines_obj), default=body_h)
                if max_h < 1.35 * body_h and not _FIG_CAPTION_RE.match(joined_text):
                    continue

            if is_table_label and opts.tables:
                rows = html_table_to_rows(raw_table_html) if raw_table_html else _geometric_table_rows(lines_obj)
                if len(rows) >= 2 and max(len(r) for r in rows) >= 2:
                    blk_obj = Block("table", bbox, rows=rows)
                    block_seq[id(blk_obj)] = bi
                    table_blocks.append(blk_obj)
                    counters["tables"] += 1
                    continue

            # Display math block: if every line in the block is a standalone $...$ formula, emit $$...$$.
            if lines_obj and all(_WHOLE_MATH_RE.match(l.text.strip()) for l in lines_obj):
                eq = "\n".join("$$" + l.text.strip()[1:-1] + "$$" for l in lines_obj)
                blk_obj = Block("raw", bbox, raw=eq)
                block_seq[id(blk_obj)] = bi
                text_blocks.append(blk_obj)
                continue

            if lines_obj:
                blk_obj = Block("text", bbox, lines=lines_obj, heading=(label == "Section-Header"))
                block_seq[id(blk_obj)] = bi
                text_blocks.append(blk_obj)
    elif kept_indices:
        # Fallback if order.onnx was absent: group consecutive lines by vertical spacing.
        cur_lines: List[Line] = []
        for i in kept_indices:
            ln = raw_lines[i]
            h = max(1.0, float(ln.box[3] - ln.box[1]))
            l_obj = Line([Span(ln.text.strip())], tuple(float(v) for v in ln.box[:4]), h)
            if cur_lines and (l_obj.bbox[1] - cur_lines[-1].bbox[3]) > 0.85 * body_h:
                bbox = (min(x.bbox[0] for x in cur_lines), min(x.bbox[1] for x in cur_lines),
                        max(x.bbox[2] for x in cur_lines), max(x.bbox[3] for x in cur_lines))
                text_blocks.append(Block("text", bbox, lines=cur_lines))
                cur_lines = [l_obj]
            else:
                cur_lines.append(l_obj)
        if cur_lines:
            bbox = (min(x.bbox[0] for x in cur_lines), min(x.bbox[1] for x in cur_lines),
                    max(x.bbox[2] for x in cur_lines), max(x.bbox[3] for x in cur_lines))
            text_blocks.append(Block("text", bbox, lines=cur_lines))

    attach_captions_fn(figure_blocks, text_blocks, max_gap=H * 0.06)
    counters["figures"] += len(figure_blocks)

    if iblocks:
        # Preserve OrderNet's neural reading order (handles multi-column, sidebars, and RTL columns),
        # then slot cropped colour figures right above the first horizontally overlapping block below them.
        ordered = sorted(text_blocks + table_blocks, key=lambda blk: block_seq.get(id(blk), 10**9))
        for fb in sorted(figure_blocks, key=lambda b: (b.bbox[1], b.bbox[0])):
            cy = (fb.bbox[1] + fb.bbox[3]) / 2
            at = next(
                (
                    j for j, ob in enumerate(ordered)
                    if (ob.bbox[1] + ob.bbox[3]) / 2 > cy and min(fb.bbox[2], ob.bbox[2]) > max(fb.bbox[0], ob.bbox[0])
                ),
                len(ordered),
            )
            ordered.insert(at, fb)
        page.blocks = ordered
    else:
        page.blocks = layout.order_blocks(text_blocks + table_blocks + figure_blocks, W)

    if opts.vision and vision_pass_fn is not None and opts.vision.wants(page.confidence):
        vision_pass_fn(page, gray_pil, figure_blocks, opts.vision)
    return page
