"""Meta-runner: build infographics for every journal in venues_v2.json, then
merge all PDFs into a single bound volume.

All outputs live under ./infographics/:
    infographics/
      <slug>/                               per-journal workspace
        works_cache_v2/<source_id>.jsonl    fetched data
        <slug>_top20_authors_<y1>_<y2>.csv  data table
        <slug>_infographic.pdf              single-page PDF
        <slug>_infographic.png              300 DPI raster
        run.log                             stdout/stderr from the run
      all_journals_infographic.pdf          merged book of every PDF
      INDEX.md                              table of contents with status

USAGE
-----
    # Run everything (default venues_v2.json, 2016–2025)
    python3 run_all_journals.py

    # Custom window + extra parallelism
    python3 run_all_journals.py --start 2018 --end 2025 --workers 4

    # Only fail-fast: stop if any journal errors
    python3 run_all_journals.py --fail-fast

    # Skip journals already rendered (default behaviour; use --refresh to redo)
    python3 run_all_journals.py --refresh

    # Re-render every PDF from its existing CSV (no OpenAlex fetch). Journals
    # without a CSV fall back to the full pipeline. Great for iterating on the
    # visual design without re-downloading 20k+ works.
    python3 run_all_journals.py --from-csv

Requires: pypdf (pip install pypdf). Uses make_journal_infographic.py from
the same directory.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import csv as _csv
import json
import re
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import numpy as np

# Matplotlib for the cover + TOC pages (same typography as the infographics)
from matplotlib import font_manager as fm
import matplotlib.colors as mcolors
import matplotlib.pyplot as plt
from matplotlib.backends.backend_pdf import PdfPages

# ── matplotlib 3.10 PDF-backend bug workaround ─────────────────────────────
try:
    from matplotlib.backends._backend_pdf_ps import CharacterTracker as _CT
    _orig_ct_track = _CT.track
    def _safe_ct_track(self, font, s):
        char_to_font = font._get_fontmap(s)
        for _c, _f in char_to_font.items():
            if _c:
                self.used.setdefault(_f.fname, set()).add(ord(_c))
    _CT.track = _safe_ct_track
except Exception:
    pass
# ───────────────────────────────────────────────────────────────────────────

# --- Design tokens (mirror make_journal_infographic.py) ---
DISPLAY   = "DM Sans"
BODY_REG  = "Inter"
BODY_MED  = "Inter Medium"
BODY_SEMI = "Inter SemiBold"
SERIF     = "Source Serif 4"
BG         = "#F7F6F2"
BORDER     = "#D4D1CA"
TEXT       = "#28251D"
TEXT_MUTE  = "#7A7974"
TEXT_FAINT = "#BAB9B4"
TEAL       = "#01696F"
TEAL_SOFT  = "#D0E8EB"
WARNING    = "#964219"
RED_HOT    = "#A13544"

HUMAN_THRESHOLD       = 10
HYPERPROLIFIC_THRESHOLD = 3 * HUMAN_THRESHOLD  # overridden at runtime by main()

HERE = Path(__file__).resolve().parent
PIPELINE = HERE / "make_journal_infographic.py"
VENUES = HERE / "venues_v2.json"
FONT_DIR = HERE / "fonts"
OUT_ROOT = HERE / "infographics"


def clean(s: str) -> str:
    return (s.replace("\u2010", "-").replace("\u2013", "-")
             .replace("\u2014", "-").replace("\u2212", "-"))


def heat_color(count: int) -> str:
    """Teal → warning-orange → red gradient (mirrors make_journal_infographic.py)."""
    if count <= HUMAN_THRESHOLD:
        return TEAL
    span = HYPERPROLIFIC_THRESHOLD - HUMAN_THRESHOLD
    t = min(1.0, (count - HUMAN_THRESHOLD) / span)
    if t < 0.5:
        k = t / 0.5
        a, b = mcolors.to_rgb(TEAL), mcolors.to_rgb(WARNING)
    else:
        k = (t - 0.5) / 0.5
        a, b = mcolors.to_rgb(WARNING), mcolors.to_rgb(RED_HOT)
    return mcolors.to_hex(tuple(a[i] + (b[i] - a[i]) * k for i in range(3)))


def _numpy_kde(data: np.ndarray, ys: np.ndarray, bw_factor: float = 0.55) -> np.ndarray:
    """Gaussian KDE via pure numpy — no scipy required."""
    h = bw_factor * float(np.std(data)) * max(len(data), 1) ** (-0.2)
    if h < 1e-9:
        return np.zeros_like(ys, dtype=float)
    diff = (ys[:, None] - data[None, :]) / h
    density = np.mean(np.exp(-0.5 * diff ** 2), axis=1)
    return density / (h * np.sqrt(2 * np.pi))


def register_fonts():
    """Load the TTFs bundled with the pipeline so cover/TOC match the charts."""
    if not FONT_DIR.exists():
        return
    for p in [
        "dm-sans-400.ttf", "dm-sans-500.ttf", "dm-sans-700.ttf",
        "inter-400.ttf", "inter-500.ttf", "inter-600.ttf",
        "source-serif-4-400.ttf", "source-serif-4-400-italic.ttf",
        "source-serif-4-600.ttf",
    ]:
        fp = FONT_DIR / p
        if fp.exists():
            fm.fontManager.addfont(str(fp))


def slugify(name: str) -> str:
    """Base slug (not guaranteed unique across all journals)."""
    s = name.lower().replace("ieee transactions on ", "").replace("ieee ", "")
    s = re.sub(r"[^a-z0-9]+", "_", s).strip("_")
    return s or "journal"


def _sid_suffix(source_id: str) -> str:
    """Stable source-id suffix used only when disambiguation is needed."""
    sid = source_id.replace("https://openalex.org/", "").strip().lower()
    sid = re.sub(r"[^a-z0-9]+", "", sid)
    sid = sid.lstrip("s")
    return f"s{sid}" if sid else "sunknown"


def build_slug_map(venues: dict[str, dict]) -> dict[str, str]:
    """Resolve deterministic, collision-safe slugs for all venue names."""
    grouped: dict[str, list[tuple[str, str]]] = {}
    for name, meta in venues.items():
        base = slugify(name)
        sid = str(meta.get("id", "")).replace("https://openalex.org/", "").strip()
        grouped.setdefault(base, []).append((name, sid))

    resolved: dict[str, str] = {}
    used: set[str] = set()
    for base, rows in grouped.items():
        if len(rows) == 1:
            name, _sid = rows[0]
            resolved[name] = base
            used.add(base)
            continue

        # Disambiguate all collisions in this bucket with source-id suffixes.
        for name, sid in sorted(rows, key=lambda t: t[0].lower()):
            candidate = f"{base}_{_sid_suffix(sid)}"
            i = 2
            while candidate in used:
                candidate = f"{base}_{_sid_suffix(sid)}_{i}"
                i += 1
            resolved[name] = candidate
            used.add(candidate)
    return resolved


def run_one(journal_name: str, source_id: str, slug: str, start: int, end: int,
            refresh: bool, from_csv: bool = False,
            hyperprolific_multiplier: int = 3) -> tuple[str, Path | None, str]:
    """Execute the pipeline for one journal inside its own subdirectory.

    Returns (status, pdf_path_or_None, message).
    status ∈ {"ok", "skip", "fail"}.

    from_csv: when True, ask the pipeline to re-render from the existing
    per-journal CSV instead of re-fetching. If no CSV is found, the pipeline
    runs end-to-end as usual.
    """
    workdir = OUT_ROOT / slug
    workdir.mkdir(parents=True, exist_ok=True)
    pdf_path = workdir / f"{slug}_infographic.pdf"
    csv_path = workdir / f"{slug}_top20_authors_{start}_{end}.csv"
    log_path = workdir / "run.log"

    # Skip if already built (unless --refresh or --from-csv; both force a re-render).
    if pdf_path.exists() and not refresh and not from_csv:
        return "skip", pdf_path, f"{journal_name}: cached ({pdf_path.stat().st_size//1024} KB)"

    # The pipeline resolves fonts/venues/bad_works from HERE (script dir) and
    # writes outputs into cwd — so we just launch it with cwd=workdir.
    sid = source_id.replace("https://openalex.org/", "")
    cmd = [
        sys.executable, str(PIPELINE),
        "--source-id", sid,
        "--name", journal_name,
        "--start", str(start),
        "--end", str(end),
        "--out", slug,
        "--hyperprolific-multiplier", str(hyperprolific_multiplier),
    ]
    if refresh:
        cmd.append("--refresh")
    if from_csv and csv_path.exists():
        # Fast re-render path — no network, no aggregation.
        cmd.append("--from-csv")

    t0 = time.time()
    try:
        r = subprocess.run(cmd, cwd=workdir, capture_output=True, text=True, timeout=1800)
        log_path.write_text(f"$ {' '.join(cmd)}\n\n=== STDOUT ===\n{r.stdout}\n\n=== STDERR ===\n{r.stderr}\n")
        if r.returncode != 0:
            return "fail", None, f"{journal_name}: exit {r.returncode} (see {log_path})"
    except subprocess.TimeoutExpired:
        return "fail", None, f"{journal_name}: timed out after 30min"
    except Exception as e:
        return "fail", None, f"{journal_name}: {type(e).__name__}: {e}"

    if not pdf_path.exists():
        return "fail", None, f"{journal_name}: pipeline ran but no PDF produced"

    dt = time.time() - t0
    # The pipeline prints '[csv] Loading cached rows' when it actually used the
    # CSV fast path. Check stdout so we tag accurately (from_csv with a missing
    # CSV silently falls through to the full pipeline).
    used_csv = from_csv and "[csv] Loading cached rows" in (r.stdout or "")
    tag = "re-rendered from CSV" if used_csv else "built"
    return "ok", pdf_path, f"{journal_name}: {tag} in {dt:.1f} s"


def render_cover(path: Path, journal_count: int, start: int, end: int,
                 total_papers: int | None = None, topic: str = "Computer Science"):
    """Editorial cover page matching the infographic design system."""
    register_fonts()
    plt.rcParams.update({"font.family": BODY_REG, "pdf.fonttype": 42,
                         "ps.fonttype": 42, "axes.unicode_minus": False})
    FW, FH = 12.5, 17.2
    fig = plt.figure(figsize=(FW, FH), dpi=200, facecolor=BG)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(0, FW)
    ax.set_ylim(0, FH)
    ax.set_facecolor(BG)
    ax.axis("off")
    M = 0.85

    # Top rule
    ax.plot([M, FW - M], [FH - 0.55, FH - 0.55], color=TEXT, lw=1.2)
    ax.text(M, FH - 0.85, f"SCIENTOMETRICS · JOURNALS IN {topic.upper()}",
            family=BODY_SEMI, fontsize=10, color=TEAL,
            ha="left", va="top", transform=fig.dpi_scale_trans)

    # Hero (centred block)
    ax.text(M, FH - 4.2, "The Most\nProductive\nVoices",
            family=DISPLAY, fontweight="bold", fontsize=110, color=TEXT,
            ha="left", va="top", linespacing=0.92, transform=fig.dpi_scale_trans)

    # Editorial deck
    import textwrap as _tw
    deck = _tw.fill(f"A decade of authorship across the journals in {topic.lower()}.", width=45)
    ax.text(M, FH - 9.0, deck,
            family=SERIF, style="italic", fontsize=22, color=TEXT,
            ha="left", va="top", linespacing=1.30, transform=fig.dpi_scale_trans)

    # Authorship credit — the person who curated the volume
    ax.text(M, FH - 10.85,
            "Compiled and curated by Jorge Mario CRUZ-DUARTE,",
            family=SERIF, style="italic", fontsize=13, color=TEXT_MUTE,
            ha="left", va="top", transform=fig.dpi_scale_trans)
    ax.text(M, FH - 11.15,
            "with AI-assisted tooling.",
            family=SERIF, style="italic", fontsize=13, color=TEXT_FAINT,
            ha="left", va="top", transform=fig.dpi_scale_trans)

    # Meta block — journal/year KPIs, laid out evenly across the page width
    meta_y = FH - 12.6
    ax.plot([M, FW - M], [meta_y + 0.35, meta_y + 0.35], color=BORDER, lw=0.7)
    inner_w = FW - 2 * M
    col_xs = [M, M + inner_w / 3, M + 2 * inner_w / 3]  # three evenly-spaced columns

    kpi_items = [(f"{journal_count}", "journals profiled"),
                 (f"{start}\u2013{end}", f"{end - start + 1}-year publication window")]
    if total_papers:
        kpi_items.append((f"{total_papers:,}", "articles indexed"))

    # The year-range glyph is much wider than plain numbers, so use a smaller size for it.
    for (val, lbl), x in zip(kpi_items, col_xs):
        size = 34 if "\u2013" in val else 40
        ax.text(x, meta_y, val,
                family=DISPLAY, fontweight="bold", fontsize=size, color=TEAL,
                ha="left", va="top", transform=fig.dpi_scale_trans)
        ax.text(x, meta_y - 0.82, lbl,
                family=BODY_MED, fontsize=11.5, color=TEXT_MUTE,
                ha="left", va="top", transform=fig.dpi_scale_trans)

    # Footer
    ax.plot([M, FW - M], [0.90, 0.90], color=TEXT, lw=1.2)
    ax.text(M, 0.68,
            f"Source: OpenAlex API  ·  compiled {time.strftime('%B %Y')}",
            family=BODY_REG, fontsize=10.5, color=TEXT_MUTE,
            ha="left", va="top", transform=fig.dpi_scale_trans)
    ax.text(FW - M, 0.68, "A bound volume",
            family=SERIF, style="italic", fontsize=10.5, color=TEXT_MUTE,
            ha="right", va="top", transform=fig.dpi_scale_trans)

    fig.savefig(path, facecolor=BG)
    plt.close(fig)


def render_toc(path: Path, entries: list[tuple[int, str, int]]):
    """Table of contents. Each entry = (page_number, journal_name, paper_count).

    Auto-paginates across multiple pages if the list is long.

    Returns a list of link records for later annotation:
        [ {"toc_page": int (0-indexed within this TOC PDF),
           "target_page": int (1-indexed global page number stored in the row),
           "rect_pts":   (x0, y0, x1, y1)  # PDF points, origin bottom-left
          }, ... ]
    """
    register_fonts()
    plt.rcParams.update({"font.family": BODY_REG, "pdf.fonttype": 42,
                         "ps.fonttype": 42, "axes.unicode_minus": False})
    FW, FH = 12.5, 17.2
    ROWS_PER_PAGE = 26
    pages = [entries[i:i + ROWS_PER_PAGE] for i in range(0, len(entries), ROWS_PER_PAGE)]
    total = len(pages)
    link_records: list[dict] = []

    with PdfPages(path) as pp:
        for page_idx, chunk in enumerate(pages):
            fig = plt.figure(figsize=(FW, FH), dpi=200, facecolor=BG)
            ax = fig.add_axes([0, 0, 1, 1])
            ax.set_xlim(0, FW)
            ax.set_ylim(0, FH)
            ax.set_facecolor(BG)
            ax.axis("off")
            M = 0.85

            # Header
            ax.plot([M, FW - M], [FH - 0.55, FH - 0.55], color=TEXT, lw=1.2)
            ax.text(M, FH - 0.85,
                    "CONTENTS" + (f"  ·  PAGE {page_idx+1} OF {total}" if total > 1 else ""),
                    family=BODY_SEMI, fontsize=10, color=TEAL,
                    ha="left", va="top", transform=fig.dpi_scale_trans)

            # Title
            ax.text(M, FH - 1.40, "Table of\nContents",
                    family=DISPLAY, fontweight="bold", fontsize=48, color=TEXT,
                    ha="left", va="top", linespacing=0.95,
                    transform=fig.dpi_scale_trans)

            # Column headers
            top = FH - 4.35
            ax.text(M, top, "#", family=BODY_SEMI, fontsize=9, color=TEXT_FAINT,
                    ha="left", va="top", transform=fig.dpi_scale_trans)
            ax.text(M + 0.45, top, "JOURNAL", family=BODY_SEMI, fontsize=9,
                    color=TEXT_FAINT, ha="left", va="top",
                    transform=fig.dpi_scale_trans)
            ax.text(FW - M - 1.1, top, "ARTICLES", family=BODY_SEMI, fontsize=9,
                    color=TEXT_FAINT, ha="right", va="top",
                    transform=fig.dpi_scale_trans)
            ax.text(FW - M, top, "PAGE", family=BODY_SEMI, fontsize=9,
                    color=TEXT_FAINT, ha="right", va="top",
                    transform=fig.dpi_scale_trans)
            ax.plot([M, FW - M], [FH - 4.55, FH - 4.55], color=BORDER, lw=0.7)

            # Rows
            row_h = 0.44
            row_top = FH - 4.85
            for i, (pg, name, papers) in enumerate(chunk):
                y = row_top - i * row_h
                # Record a clickable rect spanning this row (full page width between margins).
                # Matplotlib data units are inches on this figure; PDF points = inches * 72.
                # PDF origin is bottom-left, so flip y.
                y_top_in = y + row_h / 2
                y_bot_in = y - row_h / 2
                x0_pts = M * 72
                x1_pts = (FW - M) * 72
                y0_pts = y_bot_in * 72
                y1_pts = y_top_in * 72
                if pg:
                    link_records.append({
                        "toc_page": page_idx,
                        "target_page": pg,          # 1-indexed global
                        "rect_pts": (x0_pts, y0_pts, x1_pts, y1_pts),
                    })
                global_idx = page_idx * ROWS_PER_PAGE + i + 1
                # zebra tint for legibility
                if i % 2 == 0:
                    ax.plot([M, FW - M], [y + row_h/2 - 0.04, y + row_h/2 - 0.04],
                            color=BORDER, lw=0.25, alpha=0.5)
                ax.text(M, y, f"{global_idx:02d}",
                        family=BODY_MED, fontsize=11, color=TEXT_FAINT,
                        ha="left", va="top", transform=fig.dpi_scale_trans)
                ax.text(M + 0.45, y, name,
                        family=BODY_MED, fontsize=12, color=TEXT,
                        ha="left", va="top", transform=fig.dpi_scale_trans)
                ax.text(FW - M - 1.1, y,
                        f"{papers:,}" if papers else "\u2014",
                        family=BODY_MED, fontsize=11, color=TEXT_MUTE,
                        ha="right", va="top", transform=fig.dpi_scale_trans)
                ax.text(FW - M, y, str(pg) if pg else "\u2014",
                        family=BODY_SEMI, fontsize=12, color=TEAL,
                        ha="right", va="top", transform=fig.dpi_scale_trans)

            # Footer
            ax.plot([M, FW - M], [0.90, 0.90], color=TEXT, lw=1.2)
            ax.text(FW - M, 0.68, f"{time.strftime('%B %Y')}",
                    family=BODY_MED, fontsize=10, color=TEXT_MUTE,
                    ha="right", va="top", transform=fig.dpi_scale_trans)

            pp.savefig(fig, facecolor=BG)
            plt.close(fig)

    return link_records


def _leader_avg(pdf_path: Path, start: int, end: int) -> float:
    """Mean paper_count of rank-1 (yearly leader) entries across all years.

    Used to sort journals in decreasing prolificness order for the TOC and the
    bound volume.  Falls back to 0.0 if the CSV is missing or unreadable.
    """
    slug = pdf_path.parent.name
    csv_path = pdf_path.parent / f"{slug}_top20_authors_{start}_{end}.csv"
    if not csv_path.exists():
        return 0.0
    try:
        counts = []
        with csv_path.open(newline="", encoding="utf-8") as f:
            for row in _csv.DictReader(f):
                if int(row["rank"]) == 1:
                    counts.append(int(row["paper_count"]))
        return sum(counts) / max(len(counts), 1)
    except Exception:
        return 0.0


def _paper_count_from_log(log_path: Path) -> int:
    """Parse '[aggregate] N papers kept' from the run log, with fallbacks.

    When the pipeline re-rendered from a CSV (--from-csv), there is no
    '[aggregate]' line in the log. In that case we try to recover the count
    from the pipeline's own '[csv] Loaded ... total≈N' line, or finally from
    the sibling CSV itself (sum of rank-1 papers, a lower bound).
    """
    if not log_path.exists():
        return 0
    try:
        text = log_path.read_text()
        m = re.search(r"\[aggregate\]\s+(\d+)\s+papers kept", text)
        if m:
            return int(m.group(1))
        m = re.search(r"\[csv\]\s+Loaded\s+\d+\s+ranking rows;\s+total≈(\d+)", text)
        if m:
            return int(m.group(1))
        # Last resort: sum rank-1 rows from any CSV in the same directory.
        for csv_path in log_path.parent.glob("*_top20_authors_*.csv"):
            import csv as _csv
            total = 0
            with csv_path.open(newline="", encoding="utf-8") as f:
                for row in _csv.DictReader(f):
                    if int(row["rank"]) == 1:
                        total += int(row["paper_count"])
            return total
    except Exception:
        pass
    return 0


def render_summary_plot(path: Path, all_rows: list[dict], years: list[int],
                        topic: str = "Computer Science",
                        journal_order: list[str] | None = None):
    """Two-panel summary page: over-human rate (top) + distribution (bottom).

    Top panel: % of top-ranked authors per year in each journal with >10 papers
               (over-human threshold). Lines coloured by top-10 journals.
    Bottom panel: Full distribution of paper counts across all authors (violin + dots).
    """
    register_fonts()
    plt.rcParams.update({"font.family": BODY_REG, "pdf.fonttype": 42,
                         "ps.fonttype": 42, "axes.unicode_minus": False})
    FW, FH = 12.5, 17.2
    fig = plt.figure(figsize=(FW, FH), dpi=200, facecolor=BG)

    # ── Journal colour mapping ───────────────────────────────────────────────
    GRAY_J = "#C0BFBA"
    top10 = (journal_order or [])[:10]
    _cmap = plt.get_cmap("tab10")
    jcolor: dict[str, str] = {jname: mcolors.to_hex(_cmap(i)) for i, jname in enumerate(top10)}

    # Full-figure overlay for header/footer (inch units via dpi_scale_trans)
    axf = fig.add_axes([0, 0, 1, 1])
    axf.set_xlim(0, FW); axf.set_ylim(0, FH)
    axf.set_facecolor(BG); axf.axis("off")
    M = 0.85

    # ── Header ──────────────────────────────────────────────────────────────
    axf.plot([M, FW - M], [FH - 0.55, FH - 0.55], color=TEXT, lw=1.2, zorder=2,
             transform=fig.dpi_scale_trans)
    axf.text(M, FH - 0.85,
             f"SCIENTOMETRICS · {topic.upper()} · PRODUCTIVITY OVERVIEW",
             family=BODY_SEMI, fontsize=9, color=TEAL,
             ha="left", va="top", transform=fig.dpi_scale_trans)
    axf.text(M, FH - 1.40, "Hyperprolific\nAuthors at a Glance",
             family=DISPLAY, fontweight="bold", fontsize=48, color=TEXT,
             ha="left", va="top", linespacing=0.95, transform=fig.dpi_scale_trans)
    deck = (f"Over-human author rate trends (top) and full distribution of paper counts "
            f"(bottom) for top-ranked authors across {topic.lower()} journals.")
    axf.text(M, FH - 3.00, textwrap.fill(clean(deck), width=110),
             family=SERIF, style="italic", fontsize=13, color=TEXT,
             ha="left", va="top", linespacing=1.35, transform=fig.dpi_scale_trans)

    # ── KPI strip ───────────────────────────────────────────────────────────
    n_unique  = len({r["author_name"] for r in all_rows})
    above_h   = sum(1 for r in all_rows if r["paper_count"] > HUMAN_THRESHOLD)
    above_hyp = sum(1 for r in all_rows if r["paper_count"] >= HYPERPROLIFIC_THRESHOLD)
    kpi_y = FH - 4.35
    kpis = [
        (f"{n_unique:,}",  "unique top-ranked authors"),
        (f"{above_h:,}",   f"author-years > {HUMAN_THRESHOLD} papers"),
        (f"{above_hyp:,}", f"author-years >= {HYPERPROLIFIC_THRESHOLD} (hyperprolific)"),
    ]
    for i, (val, lbl) in enumerate(kpis):
        x = M + i * 3.70
        axf.text(x, kpi_y, val, family=DISPLAY, fontweight="bold", fontsize=28,
                 color=TEAL, ha="left", va="top", transform=fig.dpi_scale_trans)
        axf.text(x, kpi_y - 0.52, clean(lbl), family=BODY_MED, fontsize=9,
                 color=TEXT_MUTE, ha="left", va="top", transform=fig.dpi_scale_trans)
    axf.plot([M, FW - M], [FH - 5.20, FH - 5.20], color=BORDER, lw=0.7, zorder=2,
             transform=fig.dpi_scale_trans)

    # ── Two-panel chart region ───────────────────────────────────────────────
    HEADER_H = 5.40    # inches from top used by header
    FOOTER_H = 1.55    # inches from bottom for footer
    PANEL_SPACING = 0.2  # inches between top and bottom panels

    BOTTOM_H = 6.5     # height of bottom panel (distribution)
    TOP_H = 3.5        # height of top panel (over-human rate)

    # ─ Bottom panel (distribution) ────────────────────────────────────────
    ax_bottom = fig.add_axes([
        M / FW,
        FOOTER_H / FH,
        (FW - 2 * M) / FW,
        BOTTOM_H / FH,
    ])
    ax_bottom.set_facecolor(BG)
    for spine in ax_bottom.spines.values():
        spine.set_color(BORDER); spine.set_linewidth(0.6)
    ax_bottom.tick_params(colors=TEXT_MUTE, labelsize=10, length=3)
    ax_bottom.grid(axis="y", color=BORDER, alpha=0.55, lw=0.35, zorder=0)

    all_counts = [r["paper_count"] for r in all_rows] or [1]
    y_max_dist = max(max(all_counts) * 1.12, HYPERPROLIFIC_THRESHOLD * 1.25)
    ax_bottom.set_xlim(-0.65, len(years) - 0.35)
    ax_bottom.set_ylim(0, y_max_dist)

    rng = np.random.default_rng(42)
    for i, year in enumerate(years):
        yr_rows = [r for r in all_rows if r["year"] == year]
        if not yr_rows:
            continue
        counts = np.array([r["paper_count"] for r in yr_rows], dtype=float)

        # Violin shape (numpy KDE, no scipy needed)
        if len(counts) >= 5:
            y_pts = np.linspace(max(0, counts.min() - 1), min(y_max_dist, counts.max() + 3), 300)
            density = _numpy_kde(counts, y_pts)
            max_d = density.max()
            if max_d > 0:
                half_w = 0.40 * (density / max_d)
                ax_bottom.fill_betweenx(y_pts, i - half_w, i + half_w,
                                        color=mcolors.to_rgba(TEAL, 0.12), linewidth=0, zorder=1)
                ax_bottom.plot(i - half_w, y_pts, color=TEAL, lw=0.5, alpha=0.30, zorder=1)
                ax_bottom.plot(i + half_w, y_pts, color=TEAL, lw=0.5, alpha=0.30, zorder=1)

        # Median tick
        med = float(np.median(counts))
        ax_bottom.plot([i - 0.13, i + 0.13], [med, med],
                       color=TEAL, lw=1.8, solid_capstyle="round", zorder=4)

        # Individual dots coloured by journal (top-10 → tab10 hue, rest → gray)
        jitter = rng.uniform(-0.22, 0.22, len(yr_rows))
        for j, row in enumerate(yr_rows):
            c = row["paper_count"]
            dot_color = jcolor.get(row.get("journal", ""), GRAY_J)
            ax_bottom.scatter(i + jitter[j], c, color=dot_color, marker="*",
                              s=18, alpha=0.78, zorder=3, linewidths=0)

        # Annotation: author-years above human ceiling this year
        n_above = int(np.sum(counts > HUMAN_THRESHOLD))
        if n_above:
            ax_bottom.text(i, y_max_dist * 0.985, str(n_above),
                           ha="center", va="top", fontsize=8, color=WARNING,
                           fontfamily=BODY_SEMI, zorder=5)

    # Threshold reference lines
    ax_bottom.axhline(HUMAN_THRESHOLD, color=TEAL, lw=0.9,
                      ls=(0, (5, 4)), alpha=0.80, zorder=2)
    ax_bottom.axhline(HYPERPROLIFIC_THRESHOLD, color=RED_HOT, lw=0.9,
                      ls=(0, (5, 4)), alpha=0.80, zorder=2)
    ax_bottom.text(len(years) - 0.60, HUMAN_THRESHOLD + y_max_dist * 0.012,
                   f"{HUMAN_THRESHOLD}  ceiling",
                   color=TEAL, fontsize=7.5, va="bottom", ha="right", fontfamily=BODY_SEMI)
    ax_bottom.text(len(years) - 0.60, HYPERPROLIFIC_THRESHOLD + y_max_dist * 0.012,
                   f"{HYPERPROLIFIC_THRESHOLD}  hyper",
                   color=RED_HOT, fontsize=7.5, va="bottom", ha="right", fontfamily=BODY_SEMI)

    ax_bottom.set_xticks(range(len(years)))
    ax_bottom.set_xticklabels([str(y) for y in years], fontfamily=DISPLAY, fontsize=11, color=TEXT)
    ax_bottom.set_ylabel("Papers/author/year", fontsize=9, color=TEXT_MUTE,
                         labelpad=5, fontfamily=BODY_MED)

    # ─ Top panel (over-human rate by journal) ─────────────────────────────
    ax_top = fig.add_axes([
        M / FW,
        (FOOTER_H + BOTTOM_H + PANEL_SPACING) / FH,
        (FW - 2 * M) / FW,
        TOP_H / FH,
    ])
    ax_top.set_facecolor(BG)
    for spine in ax_top.spines.values():
        spine.set_color(BORDER); spine.set_linewidth(0.6)
    ax_top.tick_params(colors=TEXT_MUTE, labelsize=10, length=3, labelbottom=False)
    ax_top.grid(axis="y", color=BORDER, alpha=0.55, lw=0.35, zorder=0)

    ax_top.set_xlim(-0.65, len(years) - 0.35)
    ax_top.set_ylim(0, 100)  # percentage 0-100%

    # Calculate over-human rate per journal per year
    # over_human_count = #authors where paper_count > 10
    journal_year_data: dict[tuple[str, int], tuple[int, int]] = {}  # (journal, year) -> (over_human_count, total_count)
    for row in all_rows:
        key = (row.get("journal", ""), row["year"])
        is_over = 1 if row["paper_count"] > HUMAN_THRESHOLD else 0
        if key not in journal_year_data:
            journal_year_data[key] = (0, 0)
        over, total = journal_year_data[key]
        journal_year_data[key] = (over + is_over, total + 1)

    # Plot lines for top-10 journals only
    for jname in top10:
        rates = []
        for year in years:
            key = (jname, year)
            if key in journal_year_data:
                over, total = journal_year_data[key]
                rate = 100.0 * over / max(total, 1)
            else:
                rate = np.nan  # gap in data for this journal-year
            rates.append(rate)

        # Plot line with markers, skip NaNs
        ax_top.plot(range(len(years)), rates, marker="*", markersize=5,
                    color=jcolor[jname], lw=1.5, alpha=0.85, label=jname,
                    markerfacecolor=jcolor[jname], markeredgewidth=0, zorder=3)

    ax_top.set_xticks(range(len(years)))
    ax_top.set_xticklabels([])  # no x-labels on top panel
    ax_top.set_ylabel("% with >10 papers/yr", fontsize=9, color=TEXT_MUTE,
                      labelpad=5, fontfamily=BODY_MED)

    # ── Shared legend (top-10 journals) ───────────────────────────────────────
    if top10:
        from matplotlib.lines import Line2D
        MAX_LBL = 50  # truncate long journal names
        legend_handles = [
            Line2D([0], [0], marker="*", color="w", markerfacecolor=jcolor[j],
                   markersize=5, lw=1.5, markeredgewidth=0,
                   label=j if len(j) <= MAX_LBL else j[:MAX_LBL - 1] + "…")
            for j in top10
        ]
        leg = ax_top.legend(
            handles=legend_handles,
            title="Top-10 journals",
            title_fontsize=7.5,
            fontsize=7,
            loc="upper left",
            bbox_to_anchor=(0.0, 0.98),
            framealpha=0.90,
            edgecolor=BORDER,
            facecolor=BG,
            borderpad=0.6,
            labelspacing=0.35,
        )
        leg.get_title().set_color(TEXT_MUTE)
        for txt in leg.get_texts():
            txt.set_color(TEXT)
            txt.set_fontfamily(BODY_MED)

    # ── Footer ──────────────────────────────────────────────────────────────
    axf.plot([M, FW - M], [0.90, 0.90], color=TEXT, lw=1.2, zorder=2,
             transform=fig.dpi_scale_trans)
    axf.text(M, 0.68,
             clean(f"Top: over-human rate = % of ranked authors per journal-year exceeding {HUMAN_THRESHOLD} papers/yr. "
                   f"Bottom: full distribution median (tick) and counts above ceiling (annotated)."),
             family=BODY_REG, fontsize=8, color=TEXT_MUTE,
             ha="left", va="top", transform=fig.dpi_scale_trans)
    axf.text(FW - M, 0.68, f"{time.strftime('%B %Y')}",
             family=BODY_MED, fontsize=8.5, color=TEXT_MUTE,
             ha="right", va="top", transform=fig.dpi_scale_trans)

    fig.savefig(path, facecolor=BG)
    plt.close(fig)
    print(f"[summary] Saved {path}")


def merge_pdfs(pdfs: list[Path], journal_names: list[str], paper_counts: list[int],
               start: int, end: int, out: Path, tmp_dir: Path,
               topic: str = "Computer Science"):
    """Concatenate cover + TOC + summary + all journal PDFs into one bound volume."""
    try:
        from pypdf import PdfWriter, PdfReader
    except ImportError:
        print("[!] pypdf not installed. Run: pip install pypdf")
        sys.exit(1)

    tmp_dir.mkdir(exist_ok=True, parents=True)
    cover_pdf   = tmp_dir / "_cover.pdf"
    toc_pdf     = tmp_dir / "_toc.pdf"
    summary_pdf = tmp_dir / "_summary.pdf"

    total_papers = sum(paper_counts)
    render_cover(cover_pdf, journal_count=len(pdfs), start=start, end=end,
                 total_papers=total_papers, topic=topic)

    # ── Collect all ranking rows from per-journal CSVs for the summary page ─
    all_rows: list[dict] = []
    for jname, pdf_path in zip(journal_names, pdfs):
        for csv_f in sorted(pdf_path.parent.glob(f"*_top20_authors_{start}_{end}.csv")):
            try:
                with csv_f.open(newline="", encoding="utf-8") as f:
                    for row in _csv.DictReader(f):
                        all_rows.append({
                            "year":        int(row["year"]),
                            "rank":        int(row["rank"]),
                            "paper_count": int(row["paper_count"]),
                            "author_name": row["author_name"],
                            "journal":     jname,
                        })
            except Exception as e:
                print(f"[summary] Could not read {csv_f}: {e}")

    years = list(range(start, end + 1))
    render_summary_plot(summary_pdf, all_rows, years, topic=topic,
                        journal_order=journal_names)

    # Figure out TOC page count, then compute the true starting page for each journal.
    # Use a probe render to count TOC pages without assuming.
    probe = tmp_dir / "_toc_probe.pdf"
    render_toc(probe, [(0, n, c) for n, c in zip(journal_names, paper_counts)])
    toc_pages = len(PdfReader(str(probe)).pages)
    probe.unlink(missing_ok=True)

    # cover(1) + toc(toc_pages) + summary(1) + first journal
    first_journal_page = 1 + toc_pages + 1 + 1
    entries = []
    cursor = first_journal_page
    for name, count in zip(journal_names, paper_counts):
        entries.append((cursor, name, count))
        cursor += 1
    toc_links = render_toc(toc_pdf, entries)

    writer = PdfWriter()
    writer.append(str(cover_pdf))
    writer.append(str(toc_pdf))
    writer.append(str(summary_pdf))      # ← summary page between TOC and journals
    for pdf in pdfs:
        writer.append(str(pdf))

    # PDF bookmarks / outline for navigation
    summary_page_idx = 1 + toc_pages    # 0-indexed: cover=0, toc=1..toc_pages
    writer.add_outline_item("Cover", 0)
    writer.add_outline_item("Table of Contents", 1)
    writer.add_outline_item("Productivity Overview", summary_page_idx)
    journal_outline = writer.add_outline_item("Journals", summary_page_idx + 1)
    for i, name in enumerate(journal_names):
        writer.add_outline_item(name, summary_page_idx + 1 + i, parent=journal_outline)

    # Add clickable internal links on the TOC rows.
    try:
        from pypdf.annotations import Link
        from pypdf.generic import RectangleObject
        added = 0
        for link in toc_links:
            merged_toc_page = 1 + link["toc_page"]
            dest_page_0 = link["target_page"] - 1
            annot = Link(
                rect=RectangleObject(list(link["rect_pts"])),
                target_page_index=dest_page_0,
            )
            writer.add_annotation(page_number=merged_toc_page, annotation=annot)
            added += 1
        print(f"[links] Added {added} TOC hyperlinks")
    except Exception as e:
        print(f"[!] could not attach TOC hyperlinks: {type(e).__name__}: {e}")

    with out.open("wb") as f:
        writer.write(f)
    writer.close()
    for p in (cover_pdf, toc_pdf, summary_pdf):
        p.unlink(missing_ok=True)
    try:
        tmp_dir.rmdir()
    except OSError:
        pass
    total_pages = 1 + toc_pages + 1 + len(pdfs)
    print(f"[merge] Wrote {out} ({out.stat().st_size//1024} KB, "
          f"{total_pages} pages: cover + {toc_pages} TOC + 1 summary + {len(pdfs)} journals)")


def write_index(results: list[dict], index_path: Path):
    lines = [
        "# Journal Infographics — Index\n",
        f"Generated {time.strftime('%Y-%m-%d %H:%M')}.\n",
        f"Total journals: {len(results)}\n",
        "",
        "| # | Journal | Status | PDF |",
        "|---|---------|--------|-----|",
    ]
    for i, r in enumerate(results, 1):
        pdf = r["pdf"].relative_to(OUT_ROOT).as_posix() if r["pdf"] else "—"
        lines.append(f"| {i} | {r['name']} | {r['status']} | `{pdf}` |")
    index_path.write_text("\n".join(lines) + "\n")
    print(f"[index] Wrote {index_path}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--venues", default=str(VENUES),
                    help="Path to venues JSON (default: venues_v2.json in script dir)")
    ap.add_argument("--start", type=int, default=2016)
    ap.add_argument("--end", type=int, default=2025)
    ap.add_argument("--workers", type=int, default=2,
                    help="Parallel journals (keep <=3 to be polite to OpenAlex)")
    ap.add_argument("--hyperprolific-multiplier", type=int, default=2,
                    help="Hyperprolific threshold = N × human ceiling "
                         "(default 3 → 30 papers/year). "
                         "Ioannidis 2018 biomedical equivalent is 7.")
    ap.add_argument("--refresh", action="store_true", help="Rebuild even if PDF exists")
    ap.add_argument("--from-csv", action="store_true",
                    help="Re-render every journal PDF from its existing CSV "
                         "(skips OpenAlex fetch + aggregation). Journals "
                         "without a CSV still run the full pipeline. Ideal "
                         "for iterating on the visual design.")
    ap.add_argument("--fail-fast", action="store_true", help="Stop on first failure")
    ap.add_argument("--only", nargs="*", help="Only run journals whose name matches any of these substrings")
    args = ap.parse_args()

    venues = json.loads(Path(args.venues).read_text())

    # Override hyperprolific threshold so all render functions (cover, summary,
    # per-journal infographics via subprocess) use the same multiplier.
    global HYPERPROLIFIC_THRESHOLD
    HYPERPROLIFIC_THRESHOLD = args.hyperprolific_multiplier * HUMAN_THRESHOLD

    # Extract _meta header if present; filter it out of the runnable venues list.
    meta_block = venues.pop("_meta", {})
    topic = meta_block.get("name", "Computer Science")
    print(f"[venues] {Path(args.venues).name} → scope: {topic}")

    slug_by_name = build_slug_map(venues)
    items = list(venues.items())
    if args.only:
        patterns = [p.lower() for p in args.only]
        items = [(k, v) for k, v in items if any(p in k.lower() for p in patterns)]
        if not items:
            print("[!] No journals matched --only filters.")
            sys.exit(1)

    OUT_ROOT.mkdir(exist_ok=True)
    print(f"[start] {len(items)} journals → {OUT_ROOT}/  (workers={args.workers})\n")

    results: list[dict] = []
    failures = 0

    with cf.ThreadPoolExecutor(max_workers=args.workers) as ex:
        futures = {
            ex.submit(run_one, name, meta["id"], slug_by_name[name], args.start, args.end,
                      args.refresh, args.from_csv,
                      args.hyperprolific_multiplier): name
            for name, meta in items
        }
        for fut in cf.as_completed(futures):
            name = futures[fut]
            status, pdf, msg = fut.result()
            marker = {"ok": "✓", "skip": "·", "fail": "✗"}[status]
            print(f"  {marker} {msg}")
            results.append({"name": name, "status": status, "pdf": pdf})
            if status == "fail":
                failures += 1
                if args.fail_fast:
                    print("[fail-fast] Aborting.")
                    for f in futures:
                        f.cancel()
                    break

    # Sort results by mean leader paper count (decreasing) so the TOC and bound
    # volume are ordered from the most to the least prolific journals.
    # Journals without a CSV (e.g. failed runs) sink to the end.
    ok_results = [r for r in results if r["status"] in ("ok", "skip") and r["pdf"]]
    ok_results.sort(
        key=lambda r: _leader_avg(r["pdf"], args.start, args.end),
        reverse=True,
    )

    # Reflect the new order back into `results` so INDEX.md matches the volume.
    result_idx = {r["name"]: r for r in results}
    failed_results = [r for r in results if r not in ok_results]
    results = ok_results + failed_results

    ok_pdfs = [r["pdf"] for r in ok_results]
    print(f"\n[summary] ok={sum(1 for r in results if r['status']=='ok')} "
          f"skipped={sum(1 for r in results if r['status']=='skip')} "
          f"failed={failures}")

    if ok_pdfs:
        print("\n[order] TOC / volume order by mean leader paper count:")
        ok_names   = [r["name"] for r in ok_results]
        ok_counts  = [
            _paper_count_from_log(r["pdf"].parent / "run.log")
            for r in ok_results
        ]
        for rank_i, (name, pdf) in enumerate(zip(ok_names, ok_pdfs), 1):
            avg = _leader_avg(pdf, args.start, args.end)
            print(f"  {rank_i:2d}. {name}  (leader avg {avg:.1f} papers/yr)")
        print()
        merge_pdfs(
            ok_pdfs, ok_names, ok_counts,
            start=args.start, end=args.end,
            out=OUT_ROOT / "all_journals_infographic.pdf",
            tmp_dir=OUT_ROOT / "_tmp",
            topic=topic,
        )
    write_index(results, OUT_ROOT / "INDEX.md")

    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
