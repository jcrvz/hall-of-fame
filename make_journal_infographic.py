"""Top-10 Authors Infographic — end-to-end pipeline.

Pick a journal, fetch its papers from OpenAlex, aggregate the top-10 authors
per year, and render a publication-quality infographic (PDF + PNG).

USAGE
-----
    # Interactive (prompts for a journal from venues_v2.json)
    python3 make_journal_infographic.py

    # Non-interactive (by journal key-substring, case-insensitive)
    python3 make_journal_infographic.py --journal "evolutionary computation"
    python3 make_journal_infographic.py --journal TPAMI
    python3 make_journal_infographic.py --source-id S93787993

    # Custom journal not in venues_v2.json
    python3 make_journal_infographic.py --source-id S12345678 --name "My Journal"

    # Different year window
    python3 make_journal_infographic.py --journal TEVC --start 2018 --end 2025

    # Force refresh cache
    python3 make_journal_infographic.py --journal TEVC --refresh

Requires: matplotlib, requests. Fonts in ./fonts/, venues_v2.json in cwd.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

import requests
from matplotlib import font_manager as fm
import matplotlib.colors as mcolors
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle

# ----------------------------------------------------------------------------
# CONFIG
# ----------------------------------------------------------------------------
# Script directory holds shared read-only assets (fonts, venues, bad_works).
# Current working directory is where we write outputs (cache, CSVs, PDFs, PNGs).
# This lets a meta-runner invoke the pipeline from a per-journal subdirectory.
SCRIPT_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = Path.cwd()

def _find_asset(name: str) -> Path:
    """Look for an asset in cwd first, then next to the script."""
    for base in (OUTPUT_DIR, SCRIPT_DIR):
        p = base / name
        if p.exists():
            return p
    return SCRIPT_DIR / name  # last-resort default path

VENUES_JSON = _find_asset("venues_v2.json")
BAD_WORKS_FILE = _find_asset("bad_works.txt")
FONT_DIR = _find_asset("fonts")
CACHE_DIR = OUTPUT_DIR / "works_cache_v2"
OPENALEX_MAILTO = "mrcrois@gmail.com"
TOP_N = 10
LEGACY_TOP_N = 20
MAX_TIE_ROWS = 20
ROW_FIELDS = ["year", "rank", "author_name", "openalex_author_id", "paper_count"]

CACHE_DIR.mkdir(exist_ok=True)

# ----------------------------------------------------------------------------
# STEP 1 — JOURNAL SELECTION
# ----------------------------------------------------------------------------
def load_venues() -> dict[str, dict]:
    if not VENUES_JSON.exists():
        print(f"[!] {VENUES_JSON} not found — use --source-id and --name to specify a journal manually.")
        return {}
    return json.loads(VENUES_JSON.read_text())


def pick_journal(venues: dict, query: str | None, source_id: str | None, name: str | None) -> tuple[str, str]:
    """Return (source_id, display_name). Prompts interactively if query/source_id missing."""
    # Case 1: direct source ID
    if source_id:
        sid = source_id.replace("https://openalex.org/", "").strip()
        if not name:
            for k, v in venues.items():
                if v["id"].endswith(sid):
                    return sid, k
            name = f"OpenAlex {sid}"
        return sid, name

    # Case 2: --journal substring
    if query:
        q = query.lower()
        matches = [(k, v) for k, v in venues.items() if q in k.lower()]
        # Also try abbreviations (TEVC, TPAMI, etc.)
        if not matches:
            abbrev_matches = []
            for k, v in venues.items():
                acronym = "".join(w[0] for w in k.replace("IEEE Transactions on", "T").split() if w)
                if q in acronym.lower() or q.upper() in k:
                    abbrev_matches.append((k, v))
            matches = abbrev_matches
        if not matches:
            print(f"[!] No journal matched '{query}'.")
            sys.exit(1)
        if len(matches) > 1:
            print(f"[?] Multiple matches for '{query}':")
            for i, (k, _) in enumerate(matches, 1):
                print(f"    {i}. {k}")
            sel = input("Pick a number: ").strip()
            k, v = matches[int(sel) - 1]
        else:
            k, v = matches[0]
        return v["id"].replace("https://openalex.org/", ""), k

    # Case 3: interactive
    if not venues:
        print("[!] No venues.json and no --source-id provided. Exiting.")
        sys.exit(1)
    keys = sorted(venues.keys())
    print("\nAvailable journals:")
    for i, k in enumerate(keys, 1):
        print(f"  {i:2d}. {k}")
    sel = input("\nPick a number (or type part of the name): ").strip()
    if sel.isdigit():
        k = keys[int(sel) - 1]
    else:
        matches = [x for x in keys if sel.lower() in x.lower()]
        if not matches:
            print("[!] No match.")
            sys.exit(1)
        k = matches[0]
    return venues[k]["id"].replace("https://openalex.org/", ""), k


# ----------------------------------------------------------------------------
# STEP 2 — FETCH FROM OPENALEX
# ----------------------------------------------------------------------------
def fetch_works(source_id: str, start_year: int, end_year: int, refresh: bool = False) -> Path:
    """Download all 'article' works for this source in [start, end] and cache as JSONL."""
    shard = CACHE_DIR / f"{source_id}.jsonl"
    if shard.exists() and not refresh:
        print(f"[cache] Using cached {shard} ({shard.stat().st_size//1024} KB)")
        return shard

    print(f"[fetch] Downloading works for source {source_id} ({start_year}-{end_year})…")
    base = "https://api.openalex.org/works"
    per_page = 200
    flt = (
        f"primary_location.source.id:S{source_id.lstrip('S')},"
        f"type:article,"
        f"publication_year:{start_year}-{end_year}"
    )
    params = {
        "filter": flt,
        "per-page": per_page,
        "cursor": "*",
        "mailto": OPENALEX_MAILTO,
        "select": "id,publication_year,type,authorships",
    }

    got = 0
    with shard.open("w", encoding="utf-8") as out:
        while True:
            r = requests.get(base, params=params, timeout=60)
            if r.status_code != 200:
                print(f"[!] HTTP {r.status_code}: {r.text[:200]}")
                time.sleep(2)
                continue
            data = r.json()
            results = data.get("results") or []
            for w in results:
                out.write(json.dumps(w, ensure_ascii=False) + "\n")
            got += len(results)
            next_cursor = (data.get("meta") or {}).get("next_cursor")
            total = (data.get("meta") or {}).get("count", "?")
            print(f"  … {got}/{total} works", end="\r")
            if not next_cursor or not results:
                break
            params["cursor"] = str(next_cursor)
            time.sleep(0.1)
    print(f"\n[fetch] Wrote {got} works to {shard}")
    return shard


# ----------------------------------------------------------------------------
# STEP 3 — AGGREGATE TOP-10 PER YEAR
# ----------------------------------------------------------------------------
def aggregate(shard: Path, years: list[int]) -> tuple[list[dict], int, int]:
    bad = set()
    if BAD_WORKS_FILE.exists():
        bad = {line.strip() for line in BAD_WORKS_FILE.read_text().splitlines() if line.strip()}

    year_auth_count = defaultdict(Counter)
    author_name = {}
    seen = set()
    total = skipped = 0

    with shard.open() as fh:
        for line in fh:
            w = json.loads(line)
            wid = w.get("id")
            yr = w.get("publication_year")
            if yr not in years:
                continue
            if wid in seen:
                continue
            seen.add(wid)
            if wid in bad:
                skipped += 1
                continue
            auths = w.get("authorships") or []
            if len(auths) > 30:
                skipped += 1
                continue
            if not auths:
                continue
            total += 1
            for a in auths:
                au = a.get("author") or {}
                aid = au.get("id")
                if not aid:
                    continue
                year_auth_count[yr][aid] += 1
                author_name[aid] = au.get("display_name") or "Unknown"

    rows = []
    for y in years:
        ranking = year_auth_count[y].most_common()
        if len(ranking) <= TOP_N:
            top = ranking
        else:
            cutoff = ranking[TOP_N - 1][1]
            top = [r for r in ranking if r[1] >= cutoff]
            if len(top) > MAX_TIE_ROWS:
                top = ranking[:TOP_N]
        prev = None
        rank = 0
        for i, (aid, c) in enumerate(top, 1):
            if c != prev:
                rank = i
                prev = c
            rows.append({
                "year": y, "rank": rank, "author_name": author_name[aid],
                "openalex_author_id": aid, "paper_count": c,
            })
    return rows, total, skipped


# ----------------------------------------------------------------------------
# STEP 4 — INFOGRAPHIC
# ----------------------------------------------------------------------------
DISPLAY   = "DM Sans"
BODY_REG  = "Inter"
BODY_MED  = "Inter Medium"
BODY_SEMI = "Inter SemiBold"
SERIF     = "Source Serif 4"

BG         = "#F7F6F2"
SURFACE    = "#F9F8F5"
BORDER     = "#D4D1CA"
TEXT       = "#28251D"
TEXT_MUTE  = "#7A7974"
TEXT_FAINT = "#BAB9B4"
TEAL       = "#01696F"
TEAL_SOFT  = "#D0E8EB"
WARNING    = "#964219"   # mid-scale: above human plausible
RED_HOT    = "#A13544"   # high-end: at/above Ioannidis threshold

# Heat-scale thresholds for author productivity
# - 10 papers/year: reasonable ceiling for human-plausible active authorship
# - 72 papers/year: Ioannidis et al. "hyperprolific" marker (Nature, 2018)
HUMAN_THRESHOLD = 10
HYPERPROLIFIC_THRESHOLD = 72


def slugify(name: str) -> str:
    """Match run_all_journals.py's default slug behaviour."""
    s = name.lower().replace("ieee transactions on ", "").replace("ieee ", "")
    s = re.sub(r"[^a-z0-9]+", "_", s).strip("_")
    return s


def csv_name(slug: str, start: int, end: int, top_n: int = TOP_N) -> str:
    return f"{slug}_top{top_n}_authors_{start}_{end}.csv"


def resolve_csv_path(slug: str, start: int, end: int) -> Path:
    candidates = [
        OUTPUT_DIR / csv_name(slug, start, end, TOP_N),
        OUTPUT_DIR / csv_name(slug, start, end, LEGACY_TOP_N),
    ]
    for path in candidates:
        if path.exists():
            return path
    return candidates[0]


def heat_color(count: int) -> str:
    """Return a hex color on a teal → warning → red gradient.

    - count ≤ 10 (humanly plausible):        steady teal
    - 10 < count ≤ 41 (mid-band):             teal → warning orange
    - 41 < count ≤ 72 (hyperprolific region): warning → red
    - count > 72:                              clamped to red
    """
    if count <= HUMAN_THRESHOLD:
        return TEAL
    span = HYPERPROLIFIC_THRESHOLD - HUMAN_THRESHOLD  # 62
    t = min(1.0, (count - HUMAN_THRESHOLD) / span)
    if t < 0.5:
        k = t / 0.5
        a = mcolors.to_rgb(TEAL)
        b = mcolors.to_rgb(WARNING)
    else:
        k = (t - 0.5) / 0.5
        a = mcolors.to_rgb(WARNING)
        b = mcolors.to_rgb(RED_HOT)
    rgb = (
        float(a[0] + (b[0] - a[0]) * k),
        float(a[1] + (b[1] - a[1]) * k),
        float(a[2] + (b[2] - a[2]) * k),
    )
    return mcolors.to_hex(rgb)


def register_fonts():
    if not FONT_DIR.exists():
        print(f"[!] Fonts dir {FONT_DIR} not found. Falling back to matplotlib defaults.")
        return
    for p in [
        "dm-sans-400.ttf", "dm-sans-500.ttf", "dm-sans-700.ttf",
        "inter-400.ttf", "inter-500.ttf", "inter-600.ttf",
        "source-serif-4-400.ttf", "source-serif-4-400-italic.ttf", "source-serif-4-600.ttf",
    ]:
        fp = FONT_DIR / p
        if fp.exists():
            fm.fontManager.addfont(str(fp))


def clean(s: str) -> str:
    return (s.replace("\u2010", "-").replace("\u2013", "-")
             .replace("\u2014", "-").replace("\u2212", "-"))


def _measure_text_inches(fig, text: str, *, family: str, size: float,
                         weight: str = "normal", style: str = "normal") -> tuple[float, float]:
    if not text:
        return 0.0, 0.0
    fig.canvas.draw()
    renderer = fig.canvas.get_renderer()
    artist = fig.text(
        0,
        0,
        text,
        family=family,
        fontsize=size,
        fontweight=weight,
        style=style,
        alpha=0,
    )
    bbox = artist.get_window_extent(renderer=renderer)
    artist.remove()
    return bbox.width / fig.dpi, bbox.height / fig.dpi


def fit_text_to_width(fig, text: str, max_width_in: float, *, family: str, size: float,
                      weight: str = "normal", style: str = "normal") -> str:
    text = clean(" ".join(text.split()))
    if not text:
        return ""
    if _measure_text_inches(fig, text, family=family, size=size, weight=weight, style=style)[0] <= max_width_in:
        return text
    ellipsis = "…"
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        candidate = text[:mid].rstrip(" ,.;:-") + ellipsis
        if _measure_text_inches(fig, candidate, family=family, size=size, weight=weight, style=style)[0] <= max_width_in:
            lo = mid
        else:
            hi = mid - 1
    candidate = text[:lo].rstrip(" ,.;:-")
    return (candidate + ellipsis) if candidate else ellipsis


def wrap_text_to_width(fig, text: str, max_width_in: float, *, family: str, size: float,
                       weight: str = "normal", style: str = "normal",
                       max_lines: int | None = None) -> str:
    words = clean(" ".join(text.split())).split()
    if not words:
        return ""
    lines: list[str] = []
    current: list[str] = []
    while words:
        word = words.pop(0)
        candidate_words = current + [word]
        candidate = " ".join(candidate_words)
        width, _ = _measure_text_inches(fig, candidate, family=family, size=size, weight=weight, style=style)
        if current and width > max_width_in:
            lines.append(" ".join(current))
            current = [word]
            if max_lines and len(lines) == max_lines - 1:
                lines.append(fit_text_to_width(
                    fig,
                    " ".join(current + words),
                    max_width_in,
                    family=family,
                    size=size,
                    weight=weight,
                    style=style,
                ))
                return "\n".join(lines)
        elif not current and width > max_width_in:
            lines.append(fit_text_to_width(
                fig,
                word,
                max_width_in,
                family=family,
                size=size,
                weight=weight,
                style=style,
            ))
            if max_lines and len(lines) >= max_lines:
                return "\n".join(lines[:max_lines])
            current = []
        else:
            current = candidate_words
    if current:
        lines.append(" ".join(current))
    if max_lines and len(lines) > max_lines:
        head = lines[:max_lines - 1]
        tail = fit_text_to_width(
            fig,
            " ".join(lines[max_lines - 1:]),
            max_width_in,
            family=family,
            size=size,
            weight=weight,
            style=style,
        )
        return "\n".join(head + [tail])
    return "\n".join(lines)


def author_label_candidates(name: str) -> list[str]:
    parts = [p for p in clean(name).split() if p]
    if not parts:
        return ["Unknown"]
    candidates = [" ".join(parts)]
    if len(parts) >= 2:
        candidates.append(f"{parts[0]} {parts[-1]}")
        initials = " ".join(f"{p[0]}." for p in parts[1:-1])
        if initials:
            candidates.append(f"{parts[0]} {initials} {parts[-1]}")
        candidates.append(f"{parts[0][0]}. {parts[-1]}")
        if initials:
            candidates.append(f"{parts[0][0]}. {initials} {parts[-1]}")
    uniq = []
    seen = set()
    for candidate in candidates:
        normalized = candidate.strip()
        if normalized and normalized not in seen:
            uniq.append(normalized)
            seen.add(normalized)
    return uniq


def fit_author_label(fig, name: str, max_width_in: float, *, family: str, size: float,
                     weight: str = "normal") -> str:
    for candidate in author_label_candidates(name):
        if _measure_text_inches(fig, candidate, family=family, size=size, weight=weight)[0] <= max_width_in:
            return candidate
    return fit_text_to_width(fig, name, max_width_in, family=family, size=size, weight=weight)


def make_title(journal: str) -> tuple[str, str]:
    """Headline + hero title (journal name, renderer-wrapped).

    The hero now shows the journal name itself so each page in the bound
    volume is self-identifying. The cover page of the merged PDF keeps the
    "Most Productive Voices" title.
    """
    # Drop the "IEEE Transactions on" prefix when present — keeps the hero short.
    short = journal
    for prefix in ("IEEE Transactions on ", "IEEE Transactions ", "IEEE "):
        if short.startswith(prefix):
            short = short[len(prefix):]
            break
    kicker = f"SCIENTOMETRICS :: {journal.upper()}"
    return kicker, short


def prepare_year_slots(rows: list[dict], years: list[int]) -> dict[int, list[dict]]:
    by_year = {}
    for y in years:
        yr = sorted(
            [r for r in rows if r["year"] == y and r["rank"] <= TOP_N],
            key=lambda r: (r["rank"], -r["paper_count"], r["author_name"]),
        )
        seen = set()
        deduped = []
        for r in yr:
            if r["author_name"] in seen:
                continue
            seen.add(r["author_name"])
            deduped.append(r)
            if len(deduped) == TOP_N:
                break
        by_year[y] = deduped
    return by_year


def bubble_area(count: int, max_count: int) -> float:
    """Matplotlib scatter area in pt²; area scales linearly with papers/year."""
    min_area = 115.0
    max_area = 1500.0
    if max_count <= 0:
        return min_area
    return min_area + (max_area - min_area) * (count / max_count)


def bubble_radius_points(area: float) -> float:
    return math.sqrt(area / math.pi)


def text_color_for_fill(fill: str) -> str:
    r, g, b = mcolors.to_rgb(fill)
    luminance = 0.2126 * r + 0.7152 * g + 0.0722 * b
    return TEXT if luminance > 0.58 else "white"


def plot_output_paths(out_pdf: Path, out_png: Path) -> tuple[Path, Path]:
    pdf_stem = out_pdf.stem.removesuffix("_infographic")
    png_stem = out_png.stem.removesuffix("_infographic")
    return (
        out_pdf.with_name(f"{pdf_stem}_plot.pdf"),
        out_png.with_name(f"{png_stem}_plot.png"),
    )


def render_bubble_plot(rows: list[dict], journal: str, years: list[int], out_pdf: Path, out_png: Path):
    register_fonts()
    plt.rcParams.update({
        "font.family": BODY_REG,
        "pdf.fonttype": 42,
        "ps.fonttype": 42,
        "axes.unicode_minus": False,
    })

    by_year = prepare_year_slots(rows, years)
    max_count = max((r["paper_count"] for r in rows if r["rank"] <= TOP_N), default=1)

    # Layout constants — all in normalised figure coords; keep them in one place.
    FIG_W, FIG_H = 12.5, 10.0
    INNER_LEFT   = 0.075
    INNER_RIGHT  = 0.925
    INNER_W      = INNER_RIGHT - INNER_LEFT        # 0.85 normalised = 10.625 in
    INNER_W_IN   = INNER_W * FIG_W                 # physical inches of the inner zone

    # Horizontal bands (bottom → top):
    #   0.000–0.025  padding
    #   0.025–0.155  legend  (1.30 in)
    #   0.155–0.790  ax      (6.35 in — 10 rows fit comfortably)
    #   0.790–0.790  gap occupied by x-tick labels + pad
    #   0.850–1.000  header  (title + deck)
    AX_BOTTOM, AX_TOP = 0.155, 0.790
    AX_RECT  = (INNER_LEFT, AX_BOTTOM, INNER_W, AX_TOP - AX_BOTTOM)
    LEG_RECT = (INNER_LEFT, 0.025, INNER_W, 0.115)

    fig = plt.figure(figsize=(FIG_W, FIG_H), dpi=240, facecolor=SURFACE)

    # ── Header (above axis) ──────────────────────────────────────────────────
    # Do one provisional render so measurement helpers work before we place ax.
    fig.canvas.draw()

    fig.text(INNER_LEFT, 0.972, f"Top {TOP_N} authors by year",
             family=BODY_SEMI, fontsize=12.5, color=TEAL, ha="left", va="top")
    fig.text(INNER_RIGHT, 0.972, journal,
             family=BODY_MED, fontsize=10.5, color=TEXT_MUTE, ha="right", va="top")

    plot_deck = (
        "Bubble area scales with articles published in that year; "
        "colour warms once annual output moves past a plausible individual ceiling."
    )
    deck_wrapped = wrap_text_to_width(fig, plot_deck, INNER_W_IN * 0.62,
                                      family=SERIF, size=10.5, style="italic", max_lines=2)
    fig.text(INNER_LEFT, 0.928, deck_wrapped,
             family=SERIF, style="italic", fontsize=10.5, color=TEXT,
             ha="left", va="top", linespacing=1.35)

    # ── Main scatter axes ────────────────────────────────────────────────────
    ax = fig.add_axes(AX_RECT)
    ax.set_facecolor(SURFACE)
    ax.set_xlim(-0.5, len(years) - 0.5)
    ax.set_ylim(TOP_N + 0.8, 0.2)
    ax.set_xticks(range(len(years)), [str(y) for y in years])
    ax.xaxis.tick_top()
    ax.tick_params(axis="x", labelsize=11, colors=TEXT, pad=6, length=0)
    ax.tick_params(axis="y", labelsize=8.5, colors=TEXT_FAINT, length=0)
    for label in ax.get_xticklabels():
        label.set_fontfamily(DISPLAY)
        label.set_fontweight("bold")
    ax.set_yticks(range(1, TOP_N + 1), [f"#{rank:02d}" for rank in range(1, TOP_N + 1)])
    for label in ax.get_yticklabels():
        label.set_fontfamily(BODY_SEMI)

    for spine in ax.spines.values():
        spine.set_visible(False)
    for xi in range(len(years) + 1):
        ax.axvline(xi - 0.5, color=BORDER, lw=0.8, alpha=0.9, zorder=0)
    for yi in range(1, TOP_N + 1):
        ax.axhline(yi, color=BORDER, lw=0.55, alpha=0.6, zorder=0)

    # ── Bubbles ──────────────────────────────────────────────────────────────
    fig.canvas.draw()  # ensure data→display transforms are ready
    for xi, year in enumerate(years):
        slots = by_year[year]
        if slots:
            ax.text(xi - 0.44, 0.48, f"leader · {slots[0]['paper_count']}",
                    family=BODY_MED, fontsize=7.8, color=TEXT_MUTE,
                    ha="left", va="center")
        for slot_idx, row in enumerate(slots, start=1):
            x_bubble = xi - 0.32
            y_pos    = slot_idx
            fill     = heat_color(row["paper_count"])
            area     = bubble_area(row["paper_count"], max_count)
            edge     = TEXT if row["rank"] == 1 else BORDER
            lw       = 1.35 if row["rank"] == 1 else 0.8
            ax.scatter([x_bubble], [y_pos], s=area, c=[fill],
                       edgecolors=edge, linewidths=lw, zorder=3)

            radius_pts = bubble_radius_points(area)
            count_size = 7.4 if area < 260 else (8.4 if area < 650 else 9.6)
            ax.text(x_bubble, y_pos, str(row["paper_count"]),
                    family=BODY_SEMI, fontsize=count_size,
                    color=text_color_for_fill(fill),
                    ha="center", va="center", zorder=4)

            x_right_px  = ax.transData.transform((xi + 0.47, y_pos))[0]
            x_bubble_px = ax.transData.transform((x_bubble,  y_pos))[0]
            avail_in = max(0.35, (x_right_px - x_bubble_px) / fig.dpi - (radius_pts + 8) / 72)
            if row["rank"] == 1:
                fam_l, wt_l, sz_l = DISPLAY, "bold", 8.2
            elif row["rank"] <= 3:
                fam_l, wt_l, sz_l = BODY_SEMI, "normal", 7.8
            else:
                fam_l, wt_l, sz_l = BODY_MED, "normal", 7.4
            lbl = fit_author_label(fig, row["author_name"], avail_in,
                                   family=fam_l, size=sz_l, weight=wt_l)
            ax.annotate(lbl, (x_bubble, y_pos), xytext=(radius_pts + 8, 0),
                        textcoords="offset points", ha="left", va="center",
                        family=fam_l, fontweight=wt_l, fontsize=sz_l, color=TEXT,
                        annotation_clip=False, zorder=4)

    # ── Legend ───────────────────────────────────────────────────────────────
    leg = fig.add_axes(LEG_RECT)
    leg.set_xlim(0, 1)
    leg.set_ylim(0, 1)
    leg.axis("off")

    # Two visual rows inside the legend band
    DOTS_Y   = 0.75   # centre y for the demo dots
    LABEL_Y  = 0.22   # centre y for the count / word labels below the dots
    TITLE_Y  = 0.75   # "HOW TO READ" aligns with dots

    leg.text(0.0, TITLE_Y, "HOW TO READ",
             family=BODY_SEMI, fontsize=8.5, color=TEAL, ha="left", va="center")

    # — size demo —
    size_counts = sorted({1, max(2, round(max_count * 0.35)), max_count})
    SIZE_X0 = 0.13
    SIZE_STEP = 0.070
    leg.text(SIZE_X0 - 0.01, LABEL_Y, "size >",
             family=BODY_MED, fontsize=7.8, color=TEXT_MUTE, ha="right", va="center")
    for i, cnt in enumerate(size_counts):
        x = SIZE_X0 + i * SIZE_STEP
        leg.scatter([x], [DOTS_Y], s=bubble_area(cnt, max_count) * 0.28,
                    c=[TEAL], edgecolors="none", alpha=0.92)
        leg.text(x, LABEL_Y, str(cnt),
                 family=BODY_MED, fontsize=7.5, color=TEXT, ha="center", va="center")

    # — colour demo —
    COL_X0 = 0.43
    COL_STEP = 0.110
    leg.text(COL_X0 - 0.01, LABEL_Y, "colour >",
             family=BODY_MED, fontsize=7.8, color=TEXT_MUTE, ha="right", va="center")
    for j, (cnt, lbl_txt) in enumerate([
        (2, "typical"),
        (HUMAN_THRESHOLD, "human ceiling"),
        (HYPERPROLIFIC_THRESHOLD, "hyperprolific"),
    ]):
        x    = COL_X0 + j * COL_STEP
        fill = heat_color(cnt)
        leg.scatter([x], [DOTS_Y], s=260, c=[fill], edgecolors="none")
        accent = (TEAL if cnt == HUMAN_THRESHOLD else
                  RED_HOT if cnt == HYPERPROLIFIC_THRESHOLD else TEXT)
        leg.text(x, LABEL_Y, lbl_txt,
                 family=BODY_MED, fontsize=7.5, color=accent, ha="center", va="center")

    # — note text (right portion, properly wrapped) —
    NOTE_X0 = 0.78          # start in legend normalised coords
    note_avail_in = (1.0 - NOTE_X0) * INNER_W * FIG_W   # physical inches
    note_raw = (
        "Top rank gets a darker outline. "
        "Ties share the dense-rank label; each author occupies a unique row."
    )
    note_wrapped = wrap_text_to_width(fig, note_raw, note_avail_in,
                                      family=SERIF, size=8.5, style="italic", max_lines=4)
    leg.text(NOTE_X0, 0.92, note_wrapped,
             family=SERIF, style="italic", fontsize=8.5, color=TEXT_MUTE,
             ha="left", va="top", linespacing=1.35)

    fig.savefig(out_pdf, facecolor=SURFACE, bbox_inches="tight", pad_inches=0.04)
    fig.savefig(out_png, facecolor=SURFACE, dpi=360, bbox_inches="tight", pad_inches=0.04)
    plt.close(fig)
    print(f"[plot] Saved {out_pdf} and {out_png}")


def render_infographic(rows: list[dict], journal: str, years: list[int],
                       n_papers: int, out_pdf: Path, out_png: Path):
    register_fonts()
    plt.rcParams.update({
        "font.family": BODY_REG, "pdf.fonttype": 42, "ps.fonttype": 42,
        "axes.unicode_minus": False,
    })

    plot_pdf, plot_png = plot_output_paths(out_pdf, out_png)
    render_bubble_plot(rows, journal, years, plot_pdf, plot_png)
    n_unique_top = len({r["author_name"] for r in rows if r["rank"] <= TOP_N})

    # Canvas
    FW, FH = 12.5, 17.2
    fig = plt.figure(figsize=(FW, FH), dpi=200, facecolor=BG)
    ax = fig.add_axes((0, 0, 1, 1))
    ax.set_xlim(0, FW)
    ax.set_ylim(0, FH)
    ax.set_facecolor(BG)
    ax.axis("off")
    M = 0.85

    # Top rule
    ax.plot([M, FW - M], [FH - 0.55, FH - 0.55], color=TEXT, lw=1.2, zorder=2)

    kicker, hero = make_title(journal)
    fig.canvas.draw()
    kicker_wrapped = wrap_text_to_width(fig, kicker, FW - 2 * M, family=BODY_SEMI, size=9, max_lines=2)
    ax.text(M, FH - 0.85, kicker_wrapped,
            family=BODY_SEMI, fontsize=9, color=TEAL,
            ha="left", va="top", transform=fig.dpi_scale_trans)

    hero_wrapped = wrap_text_to_width(fig, hero, 7.0, family=DISPLAY, size=48, weight="bold", max_lines=3)
    ax.text(M, FH - 1.40, hero_wrapped,
            family=DISPLAY, fontweight="bold", fontsize=48, color=TEXT,
            ha="left", va="top", linespacing=0.95, transform=fig.dpi_scale_trans)

    deck = (f"The top ten contributors each year from {years[0]} to {years[-1]}, "
            f"ranked by number of articles published in {journal}.")
    deck_wrapped = wrap_text_to_width(fig, deck, FW - 2 * M - 0.2, family=SERIF, size=14, style="italic", max_lines=3)
    ax.text(M, FH - 3.15, deck_wrapped,
            family=SERIF, style="italic", fontsize=14, color=TEXT,
            ha="left", va="top", linespacing=1.35, transform=fig.dpi_scale_trans)

    # KPI strip (no editor card)
    kpi_y = FH - 4.35
    kpi_gap = 3.05
    kpis = [
        (f"{n_papers:,}", f"articles indexed · {years[0]}–{years[-1]}"),
        (f"{n_unique_top}", f"distinct authors in the top-{TOP_N} lists"),
        (f"{len(years)}", "years covered"),
    ]
    for i, (val, lbl) in enumerate(kpis):
        x = M + i * kpi_gap
        ax.text(x, kpi_y, val, family=DISPLAY, fontweight="bold", fontsize=32,
                color=TEAL, ha="left", va="top", transform=fig.dpi_scale_trans)
        ax.text(x, kpi_y - 0.58, fit_text_to_width(fig, lbl, 2.75, family=BODY_MED, size=9.5), family=BODY_MED, fontsize=9.5,
                color=TEXT_MUTE, ha="left", va="top", transform=fig.dpi_scale_trans)

    ax.plot([M, FW - M], [FH - 5.15, FH - 5.15], color=BORDER, lw=0.7, zorder=2)

    panel_top = FH - 5.55
    panel_bottom = 2.10
    panel_left = M
    panel_right = FW - M
    ax.add_patch(Rectangle(
        (panel_left, panel_bottom),
        panel_right - panel_left,
        panel_top - panel_bottom,
        facecolor=SURFACE,
        edgecolor=BORDER,
        linewidth=0.8,
        zorder=1,
        transform=fig.dpi_scale_trans,
    ))
    ax.text(panel_left + 0.25, panel_top - 0.22, "AUTHORSHIP MAP",
            family=BODY_SEMI, fontsize=8.5, color=TEAL,
            ha="left", va="top", transform=fig.dpi_scale_trans)
    panel_note = (
        f"A reusable plot asset now drives the page layout: `{plot_png.name}` for raster workflows and "
        f"`{plot_pdf.name}` for vector export."
    )
    panel_note = wrap_text_to_width(fig, panel_note, panel_right - panel_left - 0.5,
                                    family=SERIF, size=10.5, style="italic", max_lines=2)
    ax.text(panel_left + 0.25, panel_top - 0.50, panel_note,
            family=SERIF, style="italic", fontsize=10.5, color=TEXT_MUTE,
            ha="left", va="top", linespacing=1.25, transform=fig.dpi_scale_trans)

    img = plt.imread(plot_png)
    img_left = panel_left + 0.18
    img_right = panel_right - 0.18
    img_bottom = panel_bottom + 0.22
    img_top = panel_top - 0.92
    ax.imshow(img, extent=(img_left, img_right, img_bottom, img_top),
              aspect="auto", zorder=2)

    # Footer
    ax.plot([M, FW - M], [0.90, 0.90], color=TEXT, lw=1.2, zorder=2)
    foot_y = 0.68
    ax.text(M, foot_y, "SOURCE",
            family=BODY_SEMI, fontsize=7.5, color=TEAL,
            ha="left", va="top", transform=fig.dpi_scale_trans)
    ax.text(M + 0.60, foot_y,
            fit_text_to_width(fig,
                              f"OpenAlex API · filter type=article · retrieved {time.strftime('%B %Y')}",
                              5.8, family=BODY_REG, size=8.5),
            family=BODY_REG, fontsize=8.5, color=TEXT,
            ha="left", va="top", transform=fig.dpi_scale_trans)
    ax.text(M, foot_y - 0.25, "METHOD",
            family=BODY_SEMI, fontsize=7.5, color=TEAL,
            ha="left", va="top", transform=fig.dpi_scale_trans)
    ax.text(M + 0.60, foot_y - 0.25,
            wrap_text_to_width(
                fig,
                ("Every authorship position counted. Masthead / front-matter records (more than 30 authors) excluded. "
                 f"Dense ranking uses a top-{TOP_N} cutoff; ties extend until the cutoff unless they would exceed {MAX_TIE_ROWS} rows, "
                 f"then the list falls back to the strict first {TOP_N}."),
                8.6,
                family=BODY_REG,
                size=8.5,
                max_lines=3,
            ),
            family=BODY_REG, fontsize=8.5, color=TEXT,
            ha="left", va="top", linespacing=1.2, transform=fig.dpi_scale_trans)
    ax.text(FW - M, foot_y,
            f"{time.strftime('%B %Y')}",
            family=BODY_MED, fontsize=8.5, color=TEXT_MUTE,
            ha="right", va="top", transform=fig.dpi_scale_trans)

    fig.savefig(out_pdf, facecolor=BG)
    fig.savefig(out_png, facecolor=BG, dpi=300)
    plt.close(fig)
    print(f"[render] Saved {out_pdf} and {out_png}")


# ----------------------------------------------------------------------------
# MAIN
# ----------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--journal", help="Substring of journal name or acronym (e.g. TEVC, 'pattern analysis')")
    ap.add_argument("--source-id", help="OpenAlex source ID (e.g. S93787993)")
    ap.add_argument("--name", help="Journal display name (required if --source-id is not in venues_v2.json)")
    ap.add_argument("--start", type=int, default=2016, help="Start year (inclusive)")
    ap.add_argument("--end", type=int, default=2025, help="End year (inclusive)")
    ap.add_argument("--refresh", action="store_true", help="Force re-download even if cache exists")
    ap.add_argument("--from-csv", action="store_true",
                    help="Skip fetch+aggregate and re-render from an existing "
                         "ranking CSV (prefers top-10, falls back to legacy top-20). Useful "
                         "for iterating on visual design without re-downloading.")
    ap.add_argument("--out", default=None, help="Output filename stem (default: <slug>_infographic)")
    args = ap.parse_args()

    venues = load_venues()
    source_id, journal_name = pick_journal(venues, args.journal, args.source_id, args.name)
    print(f"\n[select] {journal_name}  →  S{source_id.lstrip('S')}")

    years = list(range(args.start, args.end + 1))
    slug = args.out or slugify(journal_name)
    csv_path = resolve_csv_path(slug, args.start, args.end)

    if args.from_csv and csv_path.exists():
        # Re-render path: load rows from CSV, skip OpenAlex entirely.
        print(f"[csv] Loading cached rows from {csv_path}")
        rows = []
        with csv_path.open(newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                row["year"] = int(row["year"])
                row["rank"] = int(row["rank"])
                row["paper_count"] = int(row["paper_count"])
                rows.append(row)
        if not rows:
            print("[!] CSV is empty; falling back to full pipeline.")
        else:
            # We don't have the exact total-papers count without the raw shard,
            # but the KPI strip just needs a reasonable number. Sum of unique
            # (year, rank-1 leader) paper counts is a loose proxy; a cleaner
            # approach is to reuse whatever was cached on disk if available,
            # else derive an approximate total from the shard when present.
            total = _estimate_total_from_shard(source_id, years) or sum(
                r["paper_count"] for r in rows if r["rank"] == 1
            )
            print(f"[csv] Loaded {len(rows)} ranking rows; total≈{total}")
            pdf = OUTPUT_DIR / f"{slug}_infographic.pdf"
            png = OUTPUT_DIR / f"{slug}_infographic.png"
            render_infographic(rows, journal_name, years, total, pdf, png)
            return

    if args.from_csv and not csv_path.exists():
        print(f"[!] --from-csv requested but {csv_path.name} not found; running full pipeline.")

    shard = fetch_works(source_id, args.start, args.end, refresh=args.refresh)
    rows, total, skipped = aggregate(shard, years)
    print(f"[aggregate] {total} papers kept, {skipped} skipped (masthead/>30 authors)")
    print(f"[aggregate] {len(rows)} ranking rows across {len(years)} years")

    csv_path = OUTPUT_DIR / csv_name(slug, args.start, args.end, TOP_N)
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=ROW_FIELDS)
        w.writeheader()
        w.writerows(rows)
    print(f"[csv] Wrote {csv_path}")

    pdf = OUTPUT_DIR / f"{slug}_infographic.pdf"
    png = OUTPUT_DIR / f"{slug}_infographic.png"
    render_infographic(rows, journal_name, years, total, pdf, png)


def _estimate_total_from_shard(source_id: str, years: list[int]) -> int | None:
    """When re-rendering from CSV, try to recover the exact total-papers count
    from the cached JSONL shard if it's still on disk. Returns None if not.
    """
    shard = CACHE_DIR / f"{source_id}.jsonl"
    if not shard.exists():
        return None
    try:
        bad = set()
        if BAD_WORKS_FILE.exists():
            bad = {line.strip() for line in BAD_WORKS_FILE.read_text().splitlines() if line.strip()}
        seen = set()
        total = 0
        with shard.open() as fh:
            for line in fh:
                w = json.loads(line)
                wid = w.get("id")
                yr = w.get("publication_year")
                if yr not in years:
                    continue
                if wid in seen:
                    continue
                seen.add(wid)
                if wid in bad:
                    continue
                auths = w.get("authorships") or []
                if len(auths) > 30 or not auths:
                    continue
                total += 1
        return total
    except Exception:
        return None


if __name__ == "__main__":
    main()
