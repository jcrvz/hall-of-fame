"""Corpus analysis — unified DataFrame + journal-ready summary figure.

Reads all per-journal ranking CSVs produced by the pipeline, assembles a
tidy pandas DataFrame, prints summary statistics, and renders a 3-panel
publication-quality figure suitable for journal submission.

USAGE
-----
    # Analyse everything in venues_v2.json (CS corpus)
    python3 analyze_corpus.py

    # CI corpus with custom multiplier
    python3 analyze_corpus.py --venues venues_v3.json --multiplier 3

    # Override year range and save the assembled DataFrame to disk
    python3 analyze_corpus.py --start 2018 --end 2025 --save-csv

    # Custom output stem
    python3 analyze_corpus.py --out figures/cs_summary

Figure panels
-------------
(a) Year-by-year paper-count distribution — violin + heat-scaled scatter,
    threshold reference lines, per-year median ticks.
(b) Threshold exceedance over time — grouped bars for author-years above the
    human ceiling and above the hyperprolific threshold.
(c) Journals ranked by hyperprolific exposure — horizontal bars for each
    journal coloured by the same heat scale.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import matplotlib.colors as mcolors
import matplotlib.pyplot as plt
import matplotlib.ticker as mticker
import numpy as np
import pandas as pd
from matplotlib import font_manager as fm
from matplotlib.gridspec import GridSpec

# ── Paths ─────────────────────────────────────────────────────────────────────
SCRIPT_DIR      = Path(__file__).resolve().parent
FONT_DIR        = SCRIPT_DIR / "fonts"
DEFAULT_VENUES  = SCRIPT_DIR / "venues_v2.json"
INFOGRAPHICS    = SCRIPT_DIR / "infographics"

# ── Thresholds ────────────────────────────────────────────────────────────────
HUMAN_THRESHOLD       = 10  # papers/year: reasonable human-plausible ceiling
# HYPERPROLIFIC_THRESHOLD is set at runtime from --multiplier (default 3×)

# ── Colour tokens (shared with the main pipeline) ────────────────────────────
TEAL     = "#01696F"
WARNING  = "#964219"
RED_HOT  = "#A13544"
NEUTRAL  = "#7A7974"
BG_LIGHT = "#F7F6F2"


# ─────────────────────────────────────────────────────────────────────────────
# Utilities
# ─────────────────────────────────────────────────────────────────────────────

def slugify(name: str) -> str:
    """Mirror of run_all_journals.slugify — keeps slug/dir names aligned."""
    s = name.lower().replace("ieee transactions on ", "").replace("ieee ", "")
    return re.sub(r"[^a-z0-9]+", "_", s).strip("_")


def heat_color(count: int, hyper: int) -> str:
    """Teal → orange → red gradient anchored at HUMAN_THRESHOLD and hyper."""
    if count <= HUMAN_THRESHOLD:
        return TEAL
    t = min(1.0, (count - HUMAN_THRESHOLD) / max(hyper - HUMAN_THRESHOLD, 1))
    if t < 0.5:
        k = t / 0.5
        a, b = mcolors.to_rgb(TEAL), mcolors.to_rgb(WARNING)
    else:
        k = (t - 0.5) / 0.5
        a, b = mcolors.to_rgb(WARNING), mcolors.to_rgb(RED_HOT)
    return mcolors.to_hex(tuple(a[i] + (b[i] - a[i]) * k for i in range(3)))


def numpy_kde(data: np.ndarray, ys: np.ndarray, bw: float = 0.55) -> np.ndarray:
    """Minimal Gaussian KDE — no scipy required."""
    h = bw * float(np.std(data)) * max(len(data), 1) ** (-0.2)
    if h < 1e-9:
        return np.zeros_like(ys, dtype=float)
    diff = (ys[:, None] - data[None, :]) / h
    return np.mean(np.exp(-0.5 * diff ** 2), axis=1) / (h * np.sqrt(2 * np.pi))


def register_fonts() -> None:
    """Load project TTFs so the figure uses the same typefaces as infographics."""
    if not FONT_DIR.exists():
        return
    for p in FONT_DIR.glob("*.ttf"):
        fm.fontManager.addfont(str(p))


def _journal_rcparams(base_size: float = 8.5) -> dict:
    """Return rcParams dict for a clean, journal-ready figure."""
    return {
        # Typography
        "font.family":          "sans-serif",
        "font.sans-serif":      ["Inter", "Arial", "Helvetica Neue", "DejaVu Sans"],
        "font.size":            base_size,
        "axes.labelsize":       base_size + 0.5,
        "axes.titlesize":       base_size + 1,
        "xtick.labelsize":      base_size - 0.5,
        "ytick.labelsize":      base_size - 0.5,
        "legend.fontsize":      base_size - 1,
        "legend.title_fontsize": base_size,
        # Spines / ticks
        "axes.spines.top":      False,
        "axes.spines.right":    False,
        "axes.linewidth":       0.7,
        "xtick.major.width":    0.7,
        "ytick.major.width":    0.7,
        "xtick.major.size":     3.0,
        "ytick.major.size":     3.0,
        "xtick.direction":      "out",
        "ytick.direction":      "out",
        # Grid
        "axes.grid":            True,
        "axes.grid.axis":       "y",
        "grid.linewidth":       0.4,
        "grid.alpha":           0.35,
        "grid.color":           "#bbbbbb",
        # Output
        "pdf.fonttype":         42,
        "ps.fonttype":          42,
        "figure.facecolor":     "white",
        "axes.facecolor":       "white",
        "savefig.dpi":          300,
        "savefig.bbox":         "tight",
        "savefig.pad_inches":   0.05,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Data loading
# ─────────────────────────────────────────────────────────────────────────────

def load_dataframe(
    venues_path: Path,
    infographics_dir: Path,
    start: int,
    end: int,
    multiplier: int = 3,
) -> tuple[pd.DataFrame, list[str]]:
    """Assemble all per-journal ranking CSVs into one tidy DataFrame.

    Returns (df, missing_journals).

    DataFrame columns
    -----------------
    year, rank, author_name, openalex_author_id, paper_count,
    journal, journal_slug,
    above_human, above_hyperprolific
    """
    hyper = multiplier * HUMAN_THRESHOLD

    raw = json.loads(venues_path.read_text())
    raw.pop("_meta", {})

    records: list[pd.DataFrame] = []
    missing: list[str] = []

    for full_name, _meta in raw.items():
        slug = slugify(full_name)
        csv_path = infographics_dir / slug / f"{slug}_top20_authors_{start}_{end}.csv"
        if not csv_path.exists():
            missing.append(full_name)
            continue
        chunk = pd.read_csv(csv_path)
        chunk["journal"]      = full_name
        chunk["journal_slug"] = slug
        records.append(chunk)

    if not records:
        return pd.DataFrame(), missing

    df = pd.concat(records, ignore_index=True)
    df["year"]        = df["year"].astype(int)
    df["rank"]        = df["rank"].astype(int)
    df["paper_count"] = df["paper_count"].astype(int)

    # Derived flags
    df["above_human"]        = df["paper_count"] > HUMAN_THRESHOLD
    df["above_hyperprolific"] = df["paper_count"] >= hyper

    return df, missing


def print_summary(df: pd.DataFrame, multiplier: int) -> None:
    """Print key statistics to stdout."""
    hyper = multiplier * HUMAN_THRESHOLD
    n_journals = df["journal"].nunique()
    n_authors  = df["author_name"].nunique()
    n_records  = len(df)
    above_h    = df["above_human"].sum()
    above_hyp  = df["above_hyperprolific"].sum()

    print("\n── DataFrame summary ─────────────────────────────────────────")
    print(f"   Shape      : {df.shape[0]:,} rows × {df.shape[1]} columns")
    print(f"   Journals   : {n_journals}")
    print(f"   Years      : {df['year'].min()}–{df['year'].max()}")
    print(f"   Unique top-ranked authors : {n_authors:,}")
    print(f"   Total author-year records : {n_records:,}")
    print(f"   Author-years > {HUMAN_THRESHOLD} papers  : {above_h:,}  "
          f"({100*above_h/n_records:.1f}%)")
    print(f"   Author-years >= {hyper} papers : {above_hyp:,}  "
          f"({100*above_hyp/n_records:.1f}%)")
    print()
    print("── Paper-count statistics by year ───────────────────────────")
    stats = (df.groupby("year")["paper_count"]
               .agg(["count", "median", "mean", "max"])
               .rename(columns={"count": "records", "median": "med",
                                 "mean": "avg", "max": "max"}))
    stats["avg"] = stats["avg"].round(2)
    print(stats.to_string())
    print()


# ─────────────────────────────────────────────────────────────────────────────
# Figure
# ─────────────────────────────────────────────────────────────────────────────

def _panel_label(ax: "plt.Axes", label: str, x: float = -0.08, y: float = 1.04) -> None:
    """Place a bold panel label '(a)' in the upper-left of an axes."""
    ax.text(x, y, label, transform=ax.transAxes,
            fontsize=10, fontweight="bold", va="bottom", ha="left")


def make_figure(
    df: pd.DataFrame,
    out_stem: Path,
    multiplier: int = 3,
    topic: str = "Computer Science",
) -> None:
    """Render a 3-panel journal-ready figure and save as PDF + PNG.

    Panel layout (double-column width, ~7.2"):
        (a)  [top, full width]   Year-by-year paper-count distribution
        (b)  [bottom-left]       Threshold exceedance per year
        (c)  [bottom-right]      Journals ranked by hyperprolific exposure
    """
    register_fonts()
    plt.rcParams.update(_journal_rcparams())

    hyper  = multiplier * HUMAN_THRESHOLD
    years  = sorted(df["year"].unique())
    n_yrs  = len(years)
    year_idx = {y: i for i, y in enumerate(years)}

    # ── Figure skeleton ────────────────────────────────────────────────────
    fig = plt.figure(figsize=(7.2, 8.2))
    gs  = GridSpec(
        nrows=2, ncols=2,
        height_ratios=[1.7, 1.0],
        hspace=0.46,
        wspace=0.38,
        left=0.09, right=0.97,
        top=0.97,  bottom=0.07,
    )
    ax_a = fig.add_subplot(gs[0, :])       # (a) full width
    ax_b = fig.add_subplot(gs[1, 0])       # (b) bottom-left
    ax_c = fig.add_subplot(gs[1, 1])       # (c) bottom-right

    rng = np.random.default_rng(42)

    # ── Panel (a): distribution ────────────────────────────────────────────
    all_counts = df["paper_count"].values
    y_max = max(all_counts.max() * 1.10, hyper * 1.30)

    ax_a.set_xlim(-0.70, n_yrs - 0.30)
    ax_a.set_ylim(0, y_max)
    ax_a.set_xticks(range(n_yrs))
    ax_a.set_xticklabels([str(y) for y in years], rotation=0)
    ax_a.set_ylabel("Papers published in the year", labelpad=6)
    ax_a.yaxis.set_major_locator(mticker.MaxNLocator(integer=True, nbins=6))

    for i, year in enumerate(years):
        yr = df[df["year"] == year]["paper_count"].values.astype(float)
        if len(yr) == 0:
            continue

        # Violin
        if len(yr) >= 5:
            y_pts   = np.linspace(max(0, yr.min() - 0.5), min(y_max, yr.max() + 1.5), 300)
            density = numpy_kde(yr, y_pts)
            mx = density.max()
            if mx > 0:
                hw = 0.38 * density / mx
                ax_a.fill_betweenx(y_pts, i - hw, i + hw,
                                   color=mcolors.to_rgba(TEAL, 0.10), linewidth=0)
                ax_a.plot(i - hw, y_pts, color=TEAL, lw=0.5, alpha=0.28)
                ax_a.plot(i + hw, y_pts, color=TEAL, lw=0.5, alpha=0.28)

        # Median tick
        med = float(np.median(yr))
        ax_a.plot([i - 0.14, i + 0.14], [med, med],
                  color=TEAL, lw=2.0, solid_capstyle="round", zorder=4)

        # Dots
        jitter = rng.uniform(-0.22, 0.22, len(yr))
        colors = [heat_color(int(c), hyper) for c in yr]
        ax_a.scatter(i + jitter, yr, c=colors, s=9, alpha=0.65, zorder=3,
                     linewidths=0)

        # Per-year count above human threshold
        n_above = int((yr > HUMAN_THRESHOLD).sum())
        if n_above:
            ax_a.text(i, y_max * 0.982, str(n_above),
                      ha="center", va="top", fontsize=7,
                      color=WARNING, fontweight="semibold")

    # Threshold lines for panel (a)
    ax_a.axhline(HUMAN_THRESHOLD, lw=0.9, ls=(0, (5, 4)),
                 color=TEAL, alpha=0.85, zorder=2)
    ax_a.axhline(hyper, lw=0.9, ls=(0, (5, 4)),
                 color=RED_HOT, alpha=0.85, zorder=2)
    ax_a.text(n_yrs - 0.65, HUMAN_THRESHOLD + y_max * 0.013,
              f"human ceiling  ({HUMAN_THRESHOLD})",
              fontsize=7.5, color=TEAL, va="bottom", ha="right")
    ax_a.text(n_yrs - 0.65, hyper + y_max * 0.013,
              f"hyperprolific  ({multiplier}\u00d7 ceiling = {hyper})",
              fontsize=7.5, color=RED_HOT, va="bottom", ha="right")

    _panel_label(ax_a, "(a)", x=-0.04)

    # ── Panel (b): threshold exceedance per year ───────────────────────────
    yr_above_h   = df.groupby("year")["above_human"].sum().reindex(years, fill_value=0)
    yr_above_hyp = df.groupby("year")["above_hyperprolific"].sum().reindex(years, fill_value=0)
    yr_total     = df.groupby("year")["paper_count"].count().reindex(years, fill_value=1)

    x_pts = np.arange(n_yrs)
    bar_w = 0.36

    bars_h = ax_b.bar(x_pts - bar_w / 2, yr_above_h.values, bar_w,
                      color=WARNING, alpha=0.75, label=f">{HUMAN_THRESHOLD}/yr")
    bars_p = ax_b.bar(x_pts + bar_w / 2, yr_above_hyp.values, bar_w,
                      color=RED_HOT,  alpha=0.75, label=f">={hyper}/yr ({multiplier}\u00d7)")

    # Secondary y-axis: percentage
    ax_b2 = ax_b.twinx()
    ax_b2.plot(x_pts, 100 * yr_above_h.values / yr_total.values,
               color=WARNING, lw=1.2, ls="--", marker="o", ms=3.5, zorder=4,
               label="% >{:d}".format(HUMAN_THRESHOLD))
    ax_b2.set_ylabel("Percentage (%)", fontsize=8, labelpad=4)
    ax_b2.tick_params(labelsize=7.5)
    ax_b2.spines["right"].set_visible(True)
    ax_b2.spines["right"].set_linewidth(0.7)

    ax_b.set_xticks(x_pts)
    ax_b.set_xticklabels([str(y) for y in years], rotation=45, ha="right")
    ax_b.set_ylabel("Author-year pairs")
    ax_b.yaxis.set_major_locator(mticker.MaxNLocator(integer=True, nbins=5))

    # Merge legends from both axes
    h1, l1 = ax_b.get_legend_handles_labels()
    h2, l2 = ax_b2.get_legend_handles_labels()
    ax_b.legend(h1 + h2, l1 + l2, fontsize=7, loc="upper left",
                frameon=False, ncol=1)
    _panel_label(ax_b, "(b)")

    # ── Panel (c): journals ranked by hyperprolific exposure ───────────────
    j_stats = (df.groupby("journal")
                 .agg(
                     n_hyper=("above_hyperprolific", "sum"),
                     n_total=("paper_count", "count"),
                 )
                 .assign(pct=lambda d: 100 * d["n_hyper"] / d["n_total"])
                 .sort_values("pct", ascending=True))

    # Shorten label: strip long prefixes for readability
    def shorten(name: str, max_w: int = 30) -> str:
        for prefix in ("IEEE Transactions on ", "IEEE Transactions ",
                       "ACM Transactions on ", "ACM "):
            if name.startswith(prefix):
                name = name[len(prefix):]
                break
        return (name[:max_w - 1] + "\u2026") if len(name) > max_w else name

    labels = [shorten(n) for n in j_stats.index]
    pcts   = j_stats["pct"].values
    y_pos  = np.arange(len(labels))

    bar_colors = [heat_color(int(p / 100 * hyper * 1.5), hyper) for p in pcts]
    ax_c.barh(y_pos, pcts, color=bar_colors, alpha=0.82, height=0.65)

    ax_c.set_yticks(y_pos)
    ax_c.set_yticklabels(labels, fontsize=max(5.5, 8 - len(labels) * 0.08))
    ax_c.set_xlabel("Author-years above hyperprolific threshold (%)")
    ax_c.xaxis.set_major_formatter(mticker.FormatStrFormatter("%.0f%%"))
    ax_c.xaxis.set_major_locator(mticker.MaxNLocator(nbins=5))
    ax_c.axvline(0, color="#aaaaaa", lw=0.5)  # origin line
    ax_c.grid(axis="x", alpha=0.3)
    ax_c.grid(axis="y", alpha=0)

    _panel_label(ax_c, "(c)")

    # ── Save ──────────────────────────────────────────────────────────────
    out_stem.parent.mkdir(parents=True, exist_ok=True)
    out_pdf = out_stem.with_suffix(".pdf")
    out_png = out_stem.with_suffix(".png")
    fig.savefig(out_pdf)
    fig.savefig(out_png)
    plt.close(fig)
    print(f"[figure] Saved {out_pdf}")
    print(f"[figure] Saved {out_png}")


# ─────────────────────────────────────────────────────────────────────────────
# CLI
# ─────────────────────────────────────────────────────────────────────────────

def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--venues", default=str(DEFAULT_VENUES),
                    help="Path to venues JSON (default: venues_v2.json)")
    ap.add_argument("--infographics", default=str(INFOGRAPHICS),
                    help="Root directory containing per-journal subdirectories "
                         "(default: infographics/)")
    ap.add_argument("--start", type=int, default=2016,
                    help="First year to include (default: 2016)")
    ap.add_argument("--end", type=int, default=2025,
                    help="Last year to include (default: 2025)")
    ap.add_argument("--multiplier", type=int, default=3,
                    help="Hyperprolific threshold = N × human ceiling "
                         "(default 3 → 30 papers/year)")
    ap.add_argument("--out", default=None,
                    help="Output file stem without extension "
                         "(default: <infographics>/corpus_summary)")
    ap.add_argument("--save-csv", action="store_true",
                    help="Save the assembled DataFrame to <out>.csv")
    args = ap.parse_args()

    venues_path      = Path(args.venues)
    infographics_dir = Path(args.infographics)
    out_stem         = Path(args.out) if args.out else (infographics_dir / "corpus_summary")

    # Load meta for topic label
    raw = json.loads(venues_path.read_text())
    meta_block = raw.get("_meta", {})
    topic = meta_block.get("name", "Computer Science")

    print(f"[corpus] venues  : {venues_path.name}  (scope: {topic})")
    print(f"[corpus] years   : {args.start}–{args.end}")
    print(f"[corpus] thresholds: human ceiling = {HUMAN_THRESHOLD}  "
          f"hyperprolific = {args.multiplier * HUMAN_THRESHOLD} "
          f"({args.multiplier}× ceiling)")

    df, missing = load_dataframe(
        venues_path, infographics_dir, args.start, args.end, args.multiplier
    )

    if df.empty:
        print("[!] No CSV files found. Run the pipeline first:\n"
              "    python3 run_all_journals.py --venues "
              f"{venues_path.name}")
        sys.exit(1)

    n_found = df["journal"].nunique()
    if missing:
        print(f"[!] {len(missing)} journals have no CSV yet (run pipeline to fetch):")
        for j in missing:
            print(f"      · {j}")

    print(f"[corpus] Loaded {n_found} journals, {len(df):,} rows.")

    print_summary(df, args.multiplier)

    if args.save_csv:
        csv_out = out_stem.with_suffix(".csv")
        csv_out.parent.mkdir(parents=True, exist_ok=True)
        df.to_csv(csv_out, index=False)
        print(f"[corpus] DataFrame saved → {csv_out}")

    make_figure(df, out_stem, multiplier=args.multiplier, topic=topic)


if __name__ == "__main__":
    main()

