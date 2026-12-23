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
from collections import Counter
from pathlib import Path

# Matplotlib for the cover + TOC pages (same typography as the infographics)
from matplotlib import font_manager as fm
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
SERIF      = "Source Serif 4"
SERIF_SEMI = "Source Serif 4 SemiBold"
BG         = "#FFFFFF"
TEXT       = "#1A1A1A"
TEXT_MUTE  = "#6B6B6B"
RULE       = "#D9D9D9"
BAR        = "#9A9A9A"
RED        = "#B3261E"
PAGE_W, PAGE_H, MARGIN = 10.0, 11.4, 0.5

HUMAN_THRESHOLD       = 10
HYPERPROLIFIC_THRESHOLD = 3 * HUMAN_THRESHOLD  # overridden at runtime by main()

HERE = Path(__file__).resolve().parent
PIPELINE = HERE / "make_journal_infographic.py"
VENUES = HERE / "venues_v2.json"
FONT_DIR = HERE / "fonts"
OUT_ROOT = HERE / "infographics"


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


def _page(fontsize: float = 10):
    """Blank page plus a text helper, in the same style as the journal pages."""
    register_fonts()
    plt.rcParams.update({"font.family": SERIF, "font.size": fontsize, "pdf.fonttype": 42,
                         "ps.fonttype": 42, "axes.unicode_minus": False})
    fig = plt.figure(figsize=(PAGE_W, PAGE_H), facecolor=BG)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(0, PAGE_W)
    ax.set_ylim(0, PAGE_H)
    ax.axis("off")

    def put(x, y, s, size=10, color=TEXT, ha="left", semi=False, **kw):
        ax.text(x, y, s, fontsize=size, color=color, ha=ha, va=kw.pop("va", "baseline"),
                family=SERIF_SEMI if semi else SERIF, fontweight=600 if semi else 400, **kw)
    return fig, ax, put


def render_cover(path: Path, journal_count: int, start: int, end: int,
                 total_papers: int | None = None, topic: str = "Computer Science"):
    """Title page: title, scope in one sentence, credit, source."""
    fig, ax, put = _page()
    M = MARGIN
    put(M, PAGE_H - 2.2, "The Most\n(Hyper-)Productive\nVoices", 46, semi=True,
        va="top", linespacing=1.12)
    scope = (f"Who signs the papers in {journal_count} {topic.lower()} "
             f"journal{'s' if journal_count != 1 else ''}, {start}–{end}."
             + (f" {total_papers:,} papers." if total_papers else ""))
    put(M, PAGE_H - 5.55, textwrap.fill(scope, 52), 17, TEXT_MUTE, va="top", linespacing=1.35)
    ax.plot([M, PAGE_W - M], [1.25, 1.25], color=TEXT, lw=0.8)
    put(M, 0.95, "Compiled and curated by Jorge Mario CRUZ-DUARTE, with AI-assisted tooling.", 10)
    put(M, 0.72, f"Data: OpenAlex. Compiled in {time.strftime('%B %Y')}.", 10, TEXT_MUTE)
    fig.savefig(path, facecolor=BG)
    plt.close(fig)


def render_toc(path: Path, entries: list[tuple[int, str, int]],
               shares: dict[str, float] | None = None):
    """Table of contents. Each entry = (page_number, journal_name, paper_count).

    `shares` optionally maps a journal name to the share of its papers signed by
    its twenty most frequent authors.

    Auto-paginates across multiple pages if the list is long.

    Returns a list of link records for later annotation:
        [ {"toc_page": int (0-indexed within this TOC PDF),
           "target_page": int (1-indexed global page number stored in the row),
           "rect_pts":   (x0, y0, x1, y1)  # PDF points, origin bottom-left
          }, ... ]
    """
    shares = shares or {}
    ROWS_PER_PAGE = 26
    M = MARGIN
    right = PAGE_W - M
    share_x, papers_x = right - 0.75, right - 2.35
    pages = [entries[i:i + ROWS_PER_PAGE] for i in range(0, len(entries), ROWS_PER_PAGE)]
    link_records: list[dict] = []

    with PdfPages(path) as pp:
        for page_idx, chunk in enumerate(pages):
            fig, ax, put = _page()
            put(M, PAGE_H - 0.75, "Contents" + (" (continued)" if page_idx else ""), 23, semi=True)
            put(M, PAGE_H - 1.10, "Ordered by the average yearly count of each journal’s most frequent author.",
                12, TEXT_MUTE)
            head_y = PAGE_H - 1.75
            put(M, head_y, "Journal", 9.5, TEXT_MUTE)
            put(papers_x, head_y, "Papers", 9.5, TEXT_MUTE, "right")
            put(share_x, head_y, "Signed by top 20", 9.5, TEXT_MUTE, "right")
            put(right, head_y, "Page", 9.5, TEXT_MUTE, "right")
            ax.plot([M, right], [head_y - 0.12] * 2, color=TEXT, lw=0.8)

            row_h = 0.32
            for i, (pg, name, papers) in enumerate(chunk):
                y0 = head_y - 0.12 - row_h * (i + 1)
                if pg:
                    # One data unit is one inch, and PDF points are inches * 72.
                    link_records.append({
                        "toc_page": page_idx,
                        "target_page": pg,          # 1-indexed global
                        "rect_pts": (M * 72, y0 * 72, right * 72, (y0 + row_h) * 72),
                    })
                put(M, y0 + 0.10, name, 11)
                put(papers_x, y0 + 0.10, f"{papers:,}" if papers else "–", 11, TEXT, "right")
                put(share_x, y0 + 0.10, f"{shares[name]:.0%}" if name in shares else "–",
                    11, TEXT, "right")
                put(right, y0 + 0.10, str(pg) if pg else "–", 11, TEXT, "right", semi=True)
                ax.plot([M, right], [y0, y0], color=RULE, lw=0.5)
            if page_idx == len(pages) - 1:
                y0 = head_y - 0.12 - row_h * len(chunk)
                put(M, y0 - 0.28, "Journals with few papers concentrate more easily, so compare shares "
                    "only between journals of similar size.", 9, TEXT_MUTE)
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


def corpus_counts(pdfs: list[Path], names: list[str], years: list[int]) -> dict | None:
    """Per-author yearly counts across the whole corpus, from the local caches.

    Same exclusions as aggregate() in make_journal_infographic.py; a paper and an
    author on it are counted once. Returns None if any cache is missing, because a
    partial corpus would understate the totals.
    """
    bad_file = HERE / "bad_works.txt"
    bad = set(bad_file.read_text().split()) if bad_file.exists() else set()
    wanted, seen = set(years), set()
    papers: Counter = Counter()
    overall: Counter = Counter()          # (author, year) -> papers in the corpus
    prolific: dict[str, Counter] = {}     # journal -> year -> authors at 10+
    for pdf, name in zip(pdfs, names):
        shards = list((pdf.parent / "works_cache_v2").glob("*.jsonl"))
        if not shards:
            return None
        here: Counter = Counter()
        for shard in shards:
            with shard.open(encoding="utf-8") as fh:
                for line in fh:
                    w = json.loads(line)
                    auths = w.get("authorships") or []
                    yr, wid = w.get("publication_year"), w.get("id")
                    if yr not in wanted or wid in seen or wid in bad or not auths or len(auths) > 30:
                        continue
                    seen.add(wid)
                    papers[yr] += 1
                    for aid in {(a.get("author") or {}).get("id") for a in auths} - {None}:
                        here[aid, yr] += 1
        overall.update(here)
        prolific[name] = Counter(y for (_, y), c in here.items() if c >= HUMAN_THRESHOLD)
    return {
        "papers": papers,
        "hyper": Counter(y for (_, y), c in overall.items() if c >= HYPERPROLIFIC_THRESHOLD),
        "prolific": prolific,
    }


def _year_bars(ax, years: list[int], values: list[int], color: str, size: float, top: float):
    """Bars with their value on top, and only the first and last year on the axis."""
    ax.set_facecolor(BG)
    for side in ("top", "left", "right"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(TEXT)
    ax.spines["bottom"].set_linewidth(0.6)
    ax.bar(range(len(years)), values, width=0.62, color=color, linewidth=0)
    for i, v in enumerate(values):
        if v:
            ax.text(i, v + top * 0.02, str(v), ha="center", va="bottom", fontsize=size, color=TEXT)
    ax.set_ylim(0, top * 1.12)
    ax.set_xlim(-0.6, len(years) - 0.4)
    ax.set_yticks([])


def render_summary_plot(path: Path, years: list[int], stats: dict,
                        topic: str = "Computer Science",
                        journal_order: list[str] | None = None):
    """Overview page: very prolific authors in the corpus, then ten journals."""
    fig, ax, put = _page()
    M = MARGIN
    names = journal_order or list(stats["prolific"])
    hyper = [stats["hyper"][y] for y in years]
    papers = [stats["papers"][y] for y in years]
    n = len(stats["prolific"])
    scope = f"these {n} journals" if n != 1 else "this journal"

    def people(k):
        return f"{k:,} author{'s' if k != 1 else ''}"

    put(M, PAGE_H - 0.75, f"{people(hyper[0])} in {years[0]}, {hyper[-1]:,} in {years[-1]}", 23, semi=True)
    put(M, PAGE_H - 1.10, f"signed {HYPERPROLIFIC_THRESHOLD} or more papers in a single year in {scope}.",
        12, TEXT_MUTE)

    def axes(x, y, w, h):
        return fig.add_axes([x / PAGE_W, y / PAGE_H, w / PAGE_W, h / PAGE_H])

    a = axes(M, PAGE_H - 4.75, PAGE_W - 2 * M, 3.2)
    _year_bars(a, years, hyper, RED, 11, max(hyper + [1]))
    a.set_xticks(range(len(years)), [str(y) for y in years], fontsize=10, color=TEXT_MUTE)
    a.tick_params(length=0, pad=5)
    if papers[0]:
        put(M, PAGE_H - 5.35, f"The journals also grew: {papers[0]:,} papers in {years[0]}, "
            f"{papers[-1]:,} in {years[-1]}, {papers[-1] / papers[0]:.1f} times as many.", 10.5)

    shown = names[:10]
    put(M, PAGE_H - 6.05, f"Authors with {HUMAN_THRESHOLD} or more papers a year in one journal", 15, semi=True)
    put(M, PAGE_H - 6.30, ("The ten journals whose most frequent author publishes the most. "
                          if len(names) > 10 else "") + "Same scale in every panel.", 10, TEXT_MUTE)
    cols, gap = 5, 0.25
    w = (PAGE_W - 2 * M - gap * (cols - 1)) / cols
    top = max([1] + [stats["prolific"][j][y] for j in shown for y in years])
    for k, j in enumerate(shown):
        x = M + (k % cols) * (w + gap)
        y = PAGE_H - 8.42 - (k // cols) * 2.15
        a = axes(x, y, w, 1.05)
        _year_bars(a, years, [stats["prolific"][j][yr] for yr in years], BAR, 7.5, top)
        a.set_xticks([0, len(years) - 1], [str(years[0]), str(years[-1])], fontsize=8, color=TEXT_MUTE)
        a.tick_params(length=0, pad=3)
        label = textwrap.wrap(j.replace("IEEE Transactions on ", "").replace("Computer-Aided Design of "
                              "Integrated Circuits and Systems", "Computer-Aided Design"), 23)
        put(x, y + 1.55, "\n".join(label[:2]), 9, semi=True, va="top", linespacing=1.1)
    put(M, 0.42, "IEEE Transactions titles are shortened. Counts describe signatures, not contribution or "
        "misconduct. OpenAlex can merge people who share a name.", 8.5, TEXT_MUTE)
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

    years = list(range(start, end + 1))
    stats = corpus_counts(pdfs, journal_names, years)
    if stats:
        render_summary_plot(summary_pdf, years, stats, topic=topic, journal_order=journal_names)
    else:
        print("[summary] Skipped: a works cache is missing, so corpus totals would be wrong.")
    summary_pages = 1 if stats else 0

    # Share of each journal's papers signed by its top authors, for the contents page.
    shares: dict[str, float] = {}
    for jname, pdf_path in zip(journal_names, pdfs):
        table_path = pdf_path.parent / f"{pdf_path.parent.name}_decade_{start}_{end}.json"
        if table_path.exists():
            t = json.loads(table_path.read_text(encoding="utf-8"))
            if t["papers"]:
                shares[jname] = t["papers_with_top_authors"] / t["papers"]

    # Figure out TOC page count, then compute the true starting page for each journal.
    # Use a probe render to count TOC pages without assuming.
    probe = tmp_dir / "_toc_probe.pdf"
    render_toc(probe, [(0, n, c) for n, c in zip(journal_names, paper_counts)], shares)
    toc_pages = len(PdfReader(str(probe)).pages)
    probe.unlink(missing_ok=True)

    # cover(1) + toc(toc_pages) + summary(0 or 1) + first journal
    first_journal_page = 1 + toc_pages + summary_pages + 1
    entries = []
    cursor = first_journal_page
    for name, count in zip(journal_names, paper_counts):
        entries.append((cursor, name, count))
        cursor += 1
    toc_links = render_toc(toc_pdf, entries, shares)

    writer = PdfWriter()
    writer.append(str(cover_pdf))
    writer.append(str(toc_pdf))
    if stats:
        writer.append(str(summary_pdf))      # ← summary page between TOC and journals
    for pdf in pdfs:
        writer.append(str(pdf))

    # PDF bookmarks / outline for navigation
    summary_page_idx = 1 + toc_pages    # 0-indexed: cover=0, toc=1..toc_pages
    writer.add_outline_item("Cover", 0)
    writer.add_outline_item("Table of Contents", 1)
    if stats:
        writer.add_outline_item("Productivity Overview", summary_page_idx)
    journal_outline = writer.add_outline_item("Journals", summary_page_idx + summary_pages)
    for i, name in enumerate(journal_names):
        writer.add_outline_item(name, summary_page_idx + summary_pages + i, parent=journal_outline)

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
    total_pages = 1 + toc_pages + summary_pages + len(pdfs)
    print(f"[merge] Wrote {out} ({out.stat().st_size//1024} KB, "
          f"{total_pages} pages: cover + {toc_pages} TOC + {summary_pages} summary + {len(pdfs)} journals)")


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
                         "(default 2 → 20 papers/year). "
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
