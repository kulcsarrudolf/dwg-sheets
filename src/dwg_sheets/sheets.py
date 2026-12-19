"""Find the sheets drawn in model space and work out how to plot each one.

A sheet is found from its title block: a text such as "PL. NR. A07" names the
sheet, the largest closed rectangle around that text (that holds no other
title block) is the sheet frame, and the "1:N" scale text inside the frame
closest to the title block gives the plot scale. A frame with no scale inside
takes the scale written just beside it (some offices label each sheet below
its frame, e.g. "A3 1:50"). Once the drawing units are known, a scale that
gives a real paper size wins over a nearer one that does not, so a detail's
"1:10" inside the frame does not become the sheet's scale.

When the title text is the same on every sheet it is a label ("Drawing title"),
not a name: each sheet is then named by the text right below or right of it.

A frame is either single (one border line) or double (an outer trimming line
with the drawn border just inside it). A double frame is the page: its outer
line marks where the paper is cut and is not printed. A single frame is the
drawn border; the page is that border plus the margins (by default 20 mm on
the left for binding and 10 mm elsewhere, the same as the double frames).
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

Point = tuple[float, float]

DEFAULT_TITLE_PATTERN = r"PL\.?\s*NR\.?\s*:?\s*(\S+)"
# Its first group is the N of a 1:N scale.
DEFAULT_SCALE_PATTERN = r"1\s*:\s*(\d+(?:[.,]\d+)?)"

# Paper millimetres per drawing unit at 1:1.
UNIT_MM = {"m": 1000.0, "cm": 10.0, "mm": 1.0}

# Page margins (left, bottom, right, top) in paper mm around a single frame.
DEFAULT_MARGINS_MM = (20.0, 10.0, 10.0, 10.0)

# An inner border counts as the second line of a double frame when every gap to
# the outer line is at most this share of the frame's shorter side.
_MAX_BORDER_GAP = 0.1

# A scale text outside every frame belongs to the nearest frame, when it is at
# most this share of that frame's shorter side away from it.
_MAX_LABEL_GAP = 0.25

# A sheet's name is looked for from its label's insertion point, in multiples of the label's text
# height: at most this far to the left, this far above, and this far below (about three lines).
_NAME_LEFT, _NAME_ABOVE, _NAME_BELOW = 2.0, 0.5, 3.5

# A plotted page counts as a real paper size when its shorter side is in this range (mm): from A5
# (148) to a little over A0 (841) and the widest plotter rolls (1067, 1189). The units differ by 10×,
# so for a given frame usually only one of them lands in the range.
_PAPER_SHORT_MM = (140.0, 1300.0)
_PAPER_LONG_MAX_MM = 10_000.0

_EPS = 1e-6


@dataclass(frozen=True)
class Rect:
    x0: float
    y0: float
    x1: float
    y1: float
    handle: str = field(default="", compare=False)

    @property
    def width(self) -> float:
        return self.x1 - self.x0

    @property
    def height(self) -> float:
        return self.y1 - self.y0

    @property
    def area(self) -> float:
        return self.width * self.height

    def contains(self, p: Point) -> bool:
        return self.x0 <= p[0] <= self.x1 and self.y0 <= p[1] <= self.y1

    def gap(self, p: Point) -> float:
        """Distance from `p` to the rectangle; 0 inside it."""
        dx = max(self.x0 - p[0], 0.0, p[0] - self.x1)
        dy = max(self.y0 - p[1], 0.0, p[1] - self.y1)
        return (dx * dx + dy * dy) ** 0.5

    def same_box(self, other: Rect) -> bool:
        return all(abs(a - b) < _EPS for a, b in zip(self.box, other.box, strict=True))

    def encloses(self, other: Rect) -> bool:
        return (
            self.x0 - _EPS <= other.x0
            and self.y0 - _EPS <= other.y0
            and other.x1 <= self.x1 + _EPS
            and other.y1 <= self.y1 + _EPS
        )

    def grow(self, left: float, bottom: float, right: float, top: float) -> Rect:
        return Rect(self.x0 - left, self.y0 - bottom, self.x1 + right, self.y1 + top)

    @property
    def box(self) -> tuple[float, float, float, float]:
        return self.x0, self.y0, self.x1, self.y1


@dataclass(frozen=True)
class Plot:
    """What to plot for one sheet: the model-space window, the page, and lines to leave out."""

    window: Rect
    page_mm: tuple[float, float]
    hide: tuple[str, ...]


@dataclass(frozen=True)
class Sheet:
    name: str
    frame: Rect
    scale: float  # the N in 1:N
    # A double frame: `frame` is the outer trimming line, with the drawn border just inside it.
    double: bool = False
    # Handles of every polyline drawing that outer line, left out of the plot.
    outer_handles: tuple[str, ...] = ()

    def plot(self, unit_mm: float, margins_mm: tuple[float, float, float, float] = DEFAULT_MARGINS_MM) -> Plot:
        """The page at true scale. A double frame is the page; a single frame gets margins around it."""
        mm_per_unit = unit_mm / self.scale
        if self.double:
            window = self.frame
        else:
            window = self.frame.grow(*(m / mm_per_unit for m in margins_mm))
        page = (round(window.width * mm_per_unit, 2), round(window.height * mm_per_unit, 2))
        return Plot(window, page, self.outer_handles)


@dataclass(frozen=True)
class Skipped:
    name: str
    reason: str
    code: str = ""  # stable id for the reason (no_frame, no_scale, bad_scale), for translated messages


def rectangles(entities: list[dict]) -> list[Rect]:
    """Closed, axis-aligned, straight-sided polylines with four corners."""
    rects = []
    for e in entities:
        g = e.get("geometry") or {}
        verts = g.get("vertices") or []
        if len(verts) not in (4, 5):
            continue
        if any(abs(v.get("bulge", 0.0)) > _EPS for v in verts):
            continue
        pts = [(v["p"]["x"], v["p"]["y"]) for v in verts]
        is_closed = g.get("closed") or _same(pts[0], pts[-1])
        if not is_closed:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        r = Rect(min(xs), min(ys), max(xs), max(ys), e.get("handle", ""))
        if r.width <= _EPS or r.height <= _EPS:
            continue
        on_corners = all(
            (abs(x - r.x0) < _EPS or abs(x - r.x1) < _EPS) and (abs(y - r.y0) < _EPS or abs(y - r.y1) < _EPS)
            for x, y in pts
        )
        if on_corners:
            rects.append(r)
    return rects


def find_sheets(
    rects: list[Rect],
    texts: list[dict],
    title_pattern: str = DEFAULT_TITLE_PATTERN,
    scale_pattern: str = DEFAULT_SCALE_PATTERN,
    unit_mm: float | None = None,
    margins_mm: tuple[float, float, float, float] = DEFAULT_MARGINS_MM,
) -> tuple[list[Sheet], list[Skipped]]:
    """Match title blocks to frames and scales.

    With `unit_mm` (paper mm per drawing unit), a frame with several scales takes the first one
    that plots it on a real paper size; without it, or when none does, the nearest one.

    `texts` are items with a `text` string and an `at` [x, y] insertion point. Both patterns are
    searched in each text, ignoring case; the first group of each is the sheet name and the N of 1:N.
    """
    title_re = compile_pattern(title_pattern)
    titles = []
    for t in texts:
        m = title_re.search(t["text"])
        if m:
            titles.append((_first_group(m).strip(), _pt(t["at"]), t))
    if len(titles) > 1 and len({name.casefold() for name, _, _ in titles}) == 1:
        # The same text on every sheet is a label, not a name: the name is the text beside it.
        titles = [(_name_beside(t, texts) or name, at, t) for name, at, t in titles]
    titles = [(name, at) for name, at, _ in titles if name]
    scale_re = compile_pattern(scale_pattern)
    scales = []
    for t in texts:
        m = scale_re.search(t["text"])
        if m:
            try:
                scales.append((float(_first_group(m).replace(",", ".")), _pt(t["at"])))
            except ValueError:
                continue  # the pattern matched something that is not a number

    frames: list[Rect | None] = []
    for i, (_, at) in enumerate(titles):
        others = [p for j, (_, p) in enumerate(titles) if j != i]
        around = [r for r in rects if r.contains(at) and not any(r.contains(o) for o in others)]
        frames.append(max(around, key=lambda r: r.area) if around else None)
    found = [f for f in frames if f]
    # Scales written outside every frame: sheet labels placed beside the frames.
    loose = [(n, p) for n, p in scales if not any(f.contains(p) for f in found)]

    sheets: list[Sheet] = []
    skipped: list[Skipped] = []
    for (name, at), frame in zip(titles, frames, strict=True):
        if frame is None:
            skipped.append(Skipped(name, "no frame around its title block", "no_frame"))
            continue
        inside = [(n, p) for n, p in scales if frame.contains(p)]
        limit = _MAX_LABEL_GAP * min(frame.width, frame.height)
        beside = [(n, p) for n, p in loose if frame.gap(p) <= limit and frame.gap(p) <= min(f.gap(p) for f in found)]
        # Nearest the title block first, then the labels beside the frame, nearest the frame first.
        ordered = sorted(inside, key=lambda s: _dist2(s[1], at)) + sorted(beside, key=lambda s: frame.gap(s[1]))
        if not ordered:
            skipped.append(Skipped(name, "no 1:N scale inside its frame", "no_scale"))
            continue
        double = _inner_border(frame, rects) is not None
        outer_handles = tuple(r.handle for r in rects if double and r.same_box(frame) and r.handle)
        candidates = [Sheet(name, frame, n, double, outer_handles) for n, _ in ordered]
        sheet = candidates[0]
        if unit_mm:
            on_paper = (c for c in candidates if c.scale > 0 and is_paper(c.plot(unit_mm, margins_mm).page_mm))
            sheet = next(on_paper, sheet)
        if sheet.scale <= 0:
            skipped.append(Skipped(name, f"invalid scale 1:{sheet.scale:g}", "bad_scale"))
            continue
        sheets.append(sheet)

    # By sheet number, and sheets that share a number in reading order: left to right, then top to bottom.
    sheets.sort(key=lambda s: (_natural_key(s.name), round(s.frame.x0, 3), -round(s.frame.y1, 3)))
    return sheets, skipped


def is_paper(page_mm: tuple[float, float]) -> bool:
    short, long = sorted(page_mm)
    return _PAPER_SHORT_MM[0] <= short <= _PAPER_SHORT_MM[1] and long <= _PAPER_LONG_MAX_MM


def _name_beside(label: dict, texts: list[dict]) -> str | None:
    """The nearest text right below a label or right of it on the same line, on one line."""
    h = label.get("height") or 0.0
    if h <= 0:
        return None
    at = _pt(label["at"])
    near = []
    for t in texts:
        p = _pt(t["at"])
        dx, dy = p[0] - at[0], p[1] - at[1]
        if t is not label and t["text"].strip() and dx >= -_NAME_LEFT * h and -_NAME_BELOW * h <= dy <= _NAME_ABOVE * h:
            near.append((_dist2(p, at), " ".join(t["text"].split())))
    return min(near)[1] if near else None


def compile_pattern(pattern: str) -> re.Pattern:
    """A title or scale pattern as `find_sheets` uses it. Raises re.error if it is not a valid regex."""
    return re.compile(pattern, re.IGNORECASE | re.DOTALL)


def first_match(texts: list[dict], pattern: str) -> str | None:
    """The first text the pattern matches, to show the reader what a pattern picks up."""
    pattern_re = compile_pattern(pattern)
    return next((t["text"] for t in texts if pattern_re.search(t["text"])), None)


def labels(sheets: list[Sheet]) -> list[str]:
    """A unique label per sheet: its number, with -1, -2, ... where several sheets share one.

    Drawings often reuse a title block without renumbering it, so two different sheets can both say
    "A15". Their PDFs need different names, and the reader needs to tell them apart.
    """
    counts = Counter(s.name for s in sheets)
    seen: Counter[str] = Counter()
    out = []
    for s in sheets:
        if counts[s.name] > 1:
            seen[s.name] += 1
            out.append(f"{s.name}-{seen[s.name]}")
        else:
            out.append(s.name)
    return out


def duplicates(sheets: list[Sheet]) -> dict[str, int]:
    """Sheet numbers used by more than one sheet, with how many use each."""
    return {name: n for name, n in Counter(s.name for s in sheets).items() if n > 1}


def _inner_border(frame: Rect, rects: list[Rect]) -> Rect | None:
    """The drawn border just inside `frame`, if `frame` is the outer line of a double frame."""
    limit = _MAX_BORDER_GAP * min(frame.width, frame.height)
    best = None
    for r in rects:
        if r.same_box(frame) or not frame.encloses(r):
            continue
        gaps = (r.x0 - frame.x0, r.y0 - frame.y0, frame.x1 - r.x1, frame.y1 - r.y1)
        if all(_EPS < g <= limit for g in gaps) and (best is None or r.area > best.area):
            best = r
    return best


def safe_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\s]+', "_", name).strip("._")
    return cleaned or "sheet"


def _first_group(m: re.Match) -> str:
    return (m.group(1) if m.groups() else m.group(0)) or ""


def _pt(at) -> Point:
    return float(at[0]), float(at[1])


def _same(a: Point, b: Point) -> bool:
    return abs(a[0] - b[0]) < _EPS and abs(a[1] - b[1]) < _EPS


def _dist2(a: Point, b: Point) -> float:
    return (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2


def _natural_key(s: str):
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", s)]
