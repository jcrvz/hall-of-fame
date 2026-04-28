"""Meta-runner: build infographics for every journal in venues_v2.json, then
merge all PDFs into a single bound volume.

All outputs live under ./infographics/:
    infographics/
      <slug>/                               per-journal workspace
        works_cache_v2/<source_id>.jsonl    fetched data
        <slug>_top10_authors_<y1>_<y2>.csv  data table
        <slug>_infographic.pdf              single-page PDF
        <slug>_infographic.png              300 DPI raster
        <slug>_plot.pdf                     reusable chart asset (vector)
        <slug>_plot.png                     reusable chart asset (raster)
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
import json
import re
import subprocess
import sys
import time
from pathlib import Path

# Matplotlib for the cover + TOC pages (same typography as the infographics)
from matplotlib import font_manager as fm
import matplotlib.pyplot as plt
from matplotlib.backends.backend_pdf import PdfPages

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

HERE = Path(__file__).resolve().parent
PIPELINE = HERE / "make_journal_infographic.py"
VENUES = HERE / "venues_v2.json"
FONT_DIR = HERE / "fonts"
OUT_ROOT = HERE / "infographics"
TOP_N = 10
LEGACY_TOP_N = 20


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
    """Match make_journal_infographic.py's default --out slug."""
    s = name.lower().replace("ieee transactions on ", "").replace("ieee ", "")
    s = re.sub(r"[^a-z0-9]+", "_", s).strip("_")
    return s


def csv_candidates(workdir: Path, slug: str, start: int, end: int) -> list[Path]:
    return [
        workdir / f"{slug}_top{TOP_N}_authors_{start}_{end}.csv",
        workdir / f"{slug}_top{LEGACY_TOP_N}_authors_{start}_{end}.csv",
    ]


def find_existing_csv(workdir: Path, slug: str, start: int, end: int) -> Path | None:
    for path in csv_candidates(workdir, slug, start, end):
        if path.exists():
            return path
    return None


def run_one(journal_name: str, source_id: str, start: int, end: int,
            refresh: bool, from_csv: bool = False) -> tuple[str, Path | None, str]:
    """Execute the pipeline for one journal inside its own subdirectory.

    Returns (status, pdf_path_or_None, message).
    status ∈ {"ok", "skip", "fail"}.

    from_csv: when True, ask the pipeline to re-render from the existing
    per-journal CSV instead of re-fetching. If no CSV is found, the pipeline
    runs end-to-end as usual.
    """
    slug = slugify(journal_name)
    workdir = OUT_ROOT / slug
    workdir.mkdir(parents=True, exist_ok=True)
    pdf_path = workdir / f"{slug}_infographic.pdf"
    csv_path = find_existing_csv(workdir, slug, start, end)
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
    ]
    if refresh:
        cmd.append("--refresh")
    if from_csv and csv_path is not None:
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
    return "ok", pdf_path, f"{journal_name}: {tag} in {dt:.1f}s"


def render_cover(path: Path, journal_count: int, start: int, end: int,
                 total_papers: int | None = None):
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
    ax.text(M, FH - 0.85, "SCIENTOMETRICS - IEEE TRANSACTIONS IN COMPUTER SCIENCE",
            family=BODY_SEMI, fontsize=10, color=TEAL,
            ha="left", va="top", transform=fig.dpi_scale_trans)

    # Hero (centred block)
    ax.text(M, FH - 4.2, "The Most\nProductive\nVoices",
            family=DISPLAY, fontweight="bold", fontsize=110, color=TEXT,
            ha="left", va="top", linespacing=0.92, transform=fig.dpi_scale_trans)

    # Editorial deck
    ax.text(M, FH - 9.0,
            "A decade of authorship across\nthe IEEE Transactions of computer science.",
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
        for csv_path in sorted(log_path.parent.glob("*_top*_authors_*.csv")):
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


def merge_pdfs(pdfs: list[Path], journal_names: list[str], paper_counts: list[int],
               start: int, end: int, out: Path, tmp_dir: Path):
    """Concatenate cover + TOC + all journal PDFs into one bound volume."""
    try:
        from pypdf import PdfWriter, PdfReader
    except ImportError:
        print("[!] pypdf not installed. Run: pip install pypdf")
        sys.exit(1)

    tmp_dir.mkdir(exist_ok=True, parents=True)
    cover_pdf = tmp_dir / "_cover.pdf"
    toc_pdf = tmp_dir / "_toc.pdf"

    total_papers = sum(paper_counts)
    render_cover(cover_pdf, journal_count=len(pdfs), start=start, end=end,
                 total_papers=total_papers)

    # Figure out TOC page count, then compute the true starting page for each journal.
    # Use a probe render to count TOC pages without assuming.
    probe = tmp_dir / "_toc_probe.pdf"
    render_toc(probe, [(0, n, c) for n, c in zip(journal_names, paper_counts)])
    toc_pages = len(PdfReader(str(probe)).pages)
    probe.unlink(missing_ok=True)

    first_journal_page = 1 + 1 + toc_pages  # cover(1) + toc(N) + first journal
    entries = []
    cursor = first_journal_page
    for name, count in zip(journal_names, paper_counts):
        entries.append((cursor, name, count))
        cursor += 1  # each journal PDF is one page
    toc_links = render_toc(toc_pdf, entries)

    writer = PdfWriter()
    writer.append(str(cover_pdf))
    writer.append(str(toc_pdf))
    for pdf in pdfs:
        writer.append(str(pdf))
    # PDF bookmarks / outline for navigation
    writer.add_outline_item("Cover", 0)
    writer.add_outline_item("Table of Contents", 1)
    journal_outline = writer.add_outline_item("Journals", 1 + toc_pages)
    for i, name in enumerate(journal_names):
        writer.add_outline_item(name, 1 + toc_pages + i, parent=journal_outline)

    # Add clickable internal links on the TOC rows. TOC pages in the merged PDF
    # start at index 1 (cover is 0). Target journal pages are 1-indexed, so
    # writer's 0-indexed destination is target_page - 1.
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
        # Fail soft so merging still succeeds even if the pypdf API shifts.
        print(f"[!] could not attach TOC hyperlinks: {type(e).__name__}: {e}")

    with out.open("wb") as f:
        writer.write(f)
    writer.close()
    # Clean probe/cover/toc scratch files
    for p in (cover_pdf, toc_pdf):
        p.unlink(missing_ok=True)
    try:
        tmp_dir.rmdir()
    except OSError:
        pass
    print(f"[merge] Wrote {out} ({out.stat().st_size//1024} KB, "
          f"{1 + toc_pages + len(pdfs)} pages: cover + {toc_pages} TOC + {len(pdfs)} journals)")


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
    ap.add_argument("--venues", default=str(VENUES), help="Path to venues JSON")
    ap.add_argument("--start", type=int, default=2016)
    ap.add_argument("--end", type=int, default=2025)
    ap.add_argument("--workers", type=int, default=2,
                    help="Parallel journals (keep ≤3 to be polite to OpenAlex)")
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
            ex.submit(run_one, name, meta["id"], args.start, args.end,
                      args.refresh, args.from_csv): name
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

    # Sort results into the original venues order for a predictable bound volume
    order = {k: i for i, (k, _) in enumerate(items)}
    results.sort(key=lambda r: order.get(r["name"], 1e9))

    ok_pdfs = [r["pdf"] for r in results if r["status"] in ("ok", "skip") and r["pdf"]]
    print(f"\n[summary] ok={sum(1 for r in results if r['status']=='ok')} "
          f"skipped={sum(1 for r in results if r['status']=='skip')} "
          f"failed={failures}")

    if ok_pdfs:
        ok_names = [r["name"] for r in results if r["status"] in ("ok", "skip") and r["pdf"]]
        ok_counts = [
            _paper_count_from_log(r["pdf"].parent / "run.log")
            for r in results if r["status"] in ("ok", "skip") and r["pdf"]
        ]
        merge_pdfs(
            ok_pdfs, ok_names, ok_counts,
            start=args.start, end=args.end,
            out=OUT_ROOT / "all_journals_infographic.pdf",
            tmp_dir=OUT_ROOT / "_tmp",
        )
    write_index(results, OUT_ROOT / "INDEX.md")

    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
