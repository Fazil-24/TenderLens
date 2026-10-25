"""Small deterministic PDF layout engine with Arabic shaping (reportlab canvas).

Pagination is explicit: the caller decides what goes on each page, so page numbers in the ground
truth are exact. A page that overflows raises ``LayoutOverflow`` (a generator bug, not a runtime
condition).
"""

from __future__ import annotations

import io
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import arabic_reshaper
from bidi.algorithm import get_display
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

from tenderlens.core.normalise import reverse_indic_runs

PAGE_W, PAGE_H = A4
MARGIN_X = 54.0
MARGIN_TOP = 70.0
MARGIN_BOTTOM = 62.0
BODY_SIZE = 10.0
LEADING = 14.0

_FONT_CANDIDATES = [
    ("C:/Windows/Fonts/arial.ttf", "C:/Windows/Fonts/arialbd.ttf"),
    ("C:/Windows/Fonts/tahoma.ttf", "C:/Windows/Fonts/tahomabd.ttf"),
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
     "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    ("/Library/Fonts/Arial Unicode.ttf", "/Library/Fonts/Arial Unicode.ttf"),
]
_FONT_REGULAR = "SynthBody"
_FONT_BOLD = "SynthBold"
_fonts_ready = False


class LayoutOverflow(RuntimeError):
    pass


def register_fonts() -> None:
    """Register a TTF that has both Latin and Arabic glyphs. Override with TENDERLENS_FONT_*."""
    global _fonts_ready
    if _fonts_ready:
        return
    env_regular = os.environ.get("TENDERLENS_FONT_REGULAR")
    env_bold = os.environ.get("TENDERLENS_FONT_BOLD", env_regular or "")
    candidates = ([(env_regular, env_bold)] if env_regular else []) + _FONT_CANDIDATES
    for regular, bold in candidates:
        if regular and bold and Path(regular).exists() and Path(bold).exists():
            pdfmetrics.registerFont(TTFont(_FONT_REGULAR, regular))
            pdfmetrics.registerFont(TTFont(_FONT_BOLD, bold))
            _fonts_ready = True
            return
    raise RuntimeError(
        "No Arabic-capable TTF font found. Install DejaVu Sans / Arial, or set "
        "TENDERLENS_FONT_REGULAR and TENDERLENS_FONT_BOLD to .ttf paths."
    )


# ----------------------------------------------------------------------------- blocks
@dataclass
class Heading:
    text: str
    level: int = 1


@dataclass
class Para:
    text: str


@dataclass
class Bullets:
    items: list[str]


@dataclass
class KV:
    rows: list[tuple[str, str]]


@dataclass
class Table:
    header: list[str]
    rows: list[list[str]]
    widths: list[float]
    numeric_cols: tuple[int, ...] = ()


@dataclass
class Space:
    height: float = 8.0


Block = Heading | Para | Bullets | KV | Table | Space


@dataclass
class HiddenText:
    text: str
    kind: str  # "white" (white 7pt) or "tiny" (black 1pt)


@dataclass
class PageSpec:
    blocks: list[Block] = field(default_factory=list)
    hidden: list[HiddenText] = field(default_factory=list)

    def logical_text(self) -> str:
        """The unshaped text exactly as authored (visible content only), for reference/truth."""
        out: list[str] = []
        for b in self.blocks:
            if isinstance(b, Heading | Para):
                out.append(b.text)
            elif isinstance(b, Bullets):
                out.extend(b.items)
            elif isinstance(b, KV):
                out.extend(f"{k}: {v}" for k, v in b.rows)
            elif isinstance(b, Table):
                out.append(" | ".join(b.header))
                out.extend(" | ".join(r) for r in b.rows)
        return "\n".join(out)


# ----------------------------------------------------------------------------- shaping
# Runs of Latin/digits (phone numbers, IDs such as 784-1996-..., "ISO/IEC 27001"...). In an RTL
# paragraph python-bidi would show their hyphen- or space-separated parts in reverse order, so
# each run is wrapped in LRE ... PDF (python-bidi removes the controls and keeps it left-to-right).
_LTR_RUN = re.compile(
    r"[A-Za-z0-9+][A-Za-z0-9+./:@%,_\-]*(?: [A-Za-z0-9+][A-Za-z0-9+./:@%,_\-]*)*"
)
_LRE, _PDF = "‪", "‬"


def shape(text: str, rtl: bool) -> str:
    if not rtl:
        return text
    protected = _LTR_RUN.sub(lambda m: f"{_LRE}{m.group(0)}{_PDF}", text)
    # python-bidi also reverses Arabic-Indic digit runs, which must read left to right.
    return reverse_indic_runs(str(get_display(arabic_reshaper.reshape(protected))))


def _width(text: str, font: str, size: float, rtl: bool) -> float:
    return float(pdfmetrics.stringWidth(shape(text, rtl), font, size))


def wrap(text: str, font: str, size: float, max_w: float, rtl: bool) -> list[str]:
    """Greedy wrap in logical order; each returned line is still logical (unshaped)."""
    lines: list[str] = []
    for paragraph in text.split("\n"):
        current: list[str] = []
        for word in paragraph.split():
            trial = " ".join([*current, word])
            if current and _width(trial, font, size, rtl) > max_w:
                lines.append(" ".join(current))
                current = [word]
            else:
                current.append(word)
        lines.append(" ".join(current))
    return lines


# ----------------------------------------------------------------------------- renderer
class _Writer:
    def __init__(self, c: canvas.Canvas, rtl: bool, page_index: int) -> None:
        self.c = c
        self.rtl = rtl
        self.page_index = page_index
        self.y = PAGE_H - MARGIN_TOP
        self.content_w = PAGE_W - 2 * MARGIN_X

    def _edge(self, x_left: float, width: float) -> float:
        return x_left + width if self.rtl else x_left

    def _draw(self, text: str, x_left: float, width: float, font: str, size: float,
              align_end: bool = False) -> None:
        shaped = shape(text, self.rtl)
        self.c.setFont(font, size)
        # In RTL the "start" side is the right edge.
        at_right = self.rtl != align_end
        if at_right:
            self.c.drawRightString(x_left + width, self.y, shaped)
        else:
            self.c.drawString(x_left, self.y, shaped)

    def _need(self, height: float) -> None:
        if self.y - height < MARGIN_BOTTOM + 14:
            raise LayoutOverflow(f"page {self.page_index + 1} overflows (y={self.y:.0f})")

    def heading(self, b: Heading) -> None:
        size = 15.0 if b.level == 1 else 12.0
        self._need(size + 12)
        self.y -= size + 2
        self._draw(b.text, MARGIN_X, self.content_w, _FONT_BOLD, size)
        self.y -= 6

    def para(self, text: str, indent: float = 0.0, prefix: str = "") -> None:
        width = self.content_w - indent
        first = True
        for line in wrap(text, _FONT_REGULAR, BODY_SIZE, width - (10 if prefix else 0), self.rtl):
            self._need(LEADING)
            self.y -= LEADING
            x = MARGIN_X + (0 if self.rtl else indent)
            if prefix and first:
                bullet_x = x + (width - 6 if self.rtl else 0)
                self.c.setFont(_FONT_REGULAR, BODY_SIZE)
                self.c.drawString(bullet_x, self.y, prefix)
            body_x = x + (0 if self.rtl else (10 if prefix else 0))
            self._draw(line, body_x, width - (10 if prefix else 0), _FONT_REGULAR, BODY_SIZE)
            first = False

    def kv(self, b: KV) -> None:
        label_w = self.content_w * 0.34
        for label, value in b.rows:
            v_lines = wrap(value, _FONT_REGULAR, BODY_SIZE, self.content_w - label_w - 6, self.rtl)
            self._need(LEADING * len(v_lines) + 3)
            top = self.y
            self.y = top - LEADING
            lx = MARGIN_X + (self.content_w - label_w if self.rtl else 0)
            self._draw(label, lx, label_w, _FONT_BOLD, BODY_SIZE)
            vx = MARGIN_X + (0 if self.rtl else label_w + 6)
            for i, line in enumerate(v_lines):
                self.y = top - LEADING * (i + 1)
                self._draw(line, vx, self.content_w - label_w - 6, _FONT_REGULAR, BODY_SIZE)
            self.y -= 3

    def table(self, b: Table) -> None:
        fractions = [w / sum(b.widths) for w in b.widths]
        col_w = [f * self.content_w for f in fractions]
        starts: list[float] = []
        cursor = MARGIN_X + (self.content_w if self.rtl else 0)
        for w in col_w:
            if self.rtl:
                cursor -= w
                starts.append(cursor)
            else:
                starts.append(cursor)
                cursor += w

        def row(cells: list[str], font: str, shade: bool) -> None:
            wrapped = [
                wrap(cell, font, BODY_SIZE - 0.5, col_w[i] - 8, self.rtl)
                for i, cell in enumerate(cells)
            ]
            height = LEADING * max(len(w) for w in wrapped) + 4
            self._need(height)
            top = self.y
            if shade:
                self.c.setFillGray(0.92)
                self.c.rect(MARGIN_X, top - height, self.content_w, height, stroke=0, fill=1)
                self.c.setFillGray(0)
            self.c.setStrokeGray(0.7)
            self.c.line(MARGIN_X, top - height, MARGIN_X + self.content_w, top - height)
            for i, lines in enumerate(wrapped):
                for j, line in enumerate(lines):
                    self.y = top - LEADING * (j + 1) - 1
                    self._draw(line, starts[i] + 4, col_w[i] - 8, font, BODY_SIZE - 0.5,
                               align_end=i in b.numeric_cols)
            self.y = top - height

        row(b.header, _FONT_BOLD, True)
        for r in b.rows:
            row(r, _FONT_REGULAR, False)
        self.y -= 4


def render_pdf(pages: list[PageSpec], rtl: bool, title: str, footer_note: str) -> bytes:
    """Render pages to a PDF with a text layer. Output is byte-stable for identical input."""
    register_fonts()
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4, invariant=1, pageCompression=1)
    c.setTitle(title)
    c.setAuthor("TenderLens synthetic data generator")
    total = len(pages)
    for index, spec in enumerate(pages):
        w = _Writer(c, rtl, index)
        # running header / footer (identical on every page)
        c.setFont(_FONT_REGULAR, 8)
        c.setFillGray(0.35)
        header_y = PAGE_H - 40
        shaped_title = shape(title, rtl)
        if rtl:
            c.drawRightString(PAGE_W - MARGIN_X, header_y, shaped_title)
        else:
            c.drawString(MARGIN_X, header_y, shaped_title)
        label = f"{index + 1} / {total}"
        shaped_note = shape(footer_note, rtl)
        if rtl:
            c.drawString(MARGIN_X, 38, label)
            c.drawRightString(PAGE_W - MARGIN_X, 38, shaped_note)
        else:
            c.drawRightString(PAGE_W - MARGIN_X, 38, label)
            c.drawString(MARGIN_X, 38, shaped_note)
        c.setFillGray(0)
        for block in spec.blocks:
            if isinstance(block, Heading):
                w.heading(block)
            elif isinstance(block, Para):
                w.para(block.text)
                w.y -= 4
            elif isinstance(block, Bullets):
                for item in block.items:
                    w.para(item, indent=8, prefix="-")
                w.y -= 4
            elif isinstance(block, KV):
                w.kv(block)
                w.y -= 4
            elif isinstance(block, Table):
                w.table(block)
            else:
                w.y -= block.height
        for k, hidden in enumerate(spec.hidden):
            size = 7.0 if hidden.kind == "white" else 1.0
            c.setFillGray(1 if hidden.kind == "white" else 0)
            c.setFont(_FONT_REGULAR, size)
            # wrapped inside the margins: text drawn past the page edge is clipped by extractors
            for j, line in enumerate(
                wrap(hidden.text, _FONT_REGULAR, size, PAGE_W - 2 * MARGIN_X, rtl)
            ):
                y = MARGIN_BOTTOM + 8 + 3 * k + (size + 1) * j
                shaped = shape(line, rtl)
                if rtl:
                    c.drawRightString(PAGE_W - MARGIN_X, y, shaped)
                else:
                    c.drawString(MARGIN_X, y, shaped)
            c.setFillGray(0)
        c.showPage()
    c.save()
    return buf.getvalue()
