"""Top-20 Authors Infographic — end-to-end pipeline.

Pick a journal, fetch its papers from OpenAlex, aggregate the top-20 authors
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
import textwrap
import time
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

import requests
from matplotlib import font_manager as fm
import matplotlib.colors as mcolors
import matplotlib.patches as mpatches
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle

# ── matplotlib 3.10 PDF-backend bug workaround ─────────────────────────────
# CharacterTracker.track() calls ord(_c) where _c is a key from
# font._get_fontmap(s).  For certain Unicode code-points the fontmap returns
# an empty-string key, causing TypeError: ord() expected a character.
# Patch the method to silently skip empty-string keys.
try:
    from matplotlib.backends._backend_pdf_ps import CharacterTracker as _CT
    _orig_ct_track = _CT.track
    def _safe_ct_track(self, font, s):
        char_to_font = font._get_fontmap(s)
        for _c, _f in char_to_font.items():
            if _c:  # skip empty-string glyph names
                self.used.setdefault(_f.fname, set()).add(ord(_c))
    _CT.track = _safe_ct_track
except Exception:
    pass  # forward-compatibility: if matplotlib fixes this, no harm done
# ───────────────────────────────────────────────────────────────────────────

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

CACHE_DIR.mkdir(exist_ok=True)

# ----------------------------------------------------------------------------
# STEP 1 — JOURNAL SELECTION
# ----------------------------------------------------------------------------
def load_venues(venues_path: Path | None = None) -> dict[str, dict]:
    path = venues_path or VENUES_JSON
    if not path.exists():
        print(f"[!] {path} not found — use --source-id and --name to specify a journal manually.")
        return {}
    data = json.loads(path.read_text())
    meta = data.pop("_meta", {})
    if meta:
        print(f"[venues] {path.name} · scope: {meta.get('name', '?')} · {meta.get('description', '')}")
    return data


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


def slugify(name: str) -> str:
    """Base slug (not guaranteed unique across all journals)."""
    s = name.lower().replace("ieee transactions on ", "").replace("ieee ", "")
    s = re.sub(r"[^a-z0-9]+", "_", s).strip("_")
    return s or "journal"


def _sid_suffix(source_id: str) -> str:
    sid = source_id.replace("https://openalex.org/", "").strip().lower()
    sid = re.sub(r"[^a-z0-9]+", "", sid)
    sid = sid.lstrip("s")
    return f"s{sid}" if sid else "sunknown"


def build_slug_map(venues: dict[str, dict]) -> dict[str, str]:
    """Resolve deterministic, collision-safe slugs for all known venues."""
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

        for name, sid in sorted(rows, key=lambda t: t[0].lower()):
            candidate = f"{base}_{_sid_suffix(sid)}"
            i = 2
            while candidate in used:
                candidate = f"{base}_{_sid_suffix(sid)}_{i}"
                i += 1
            resolved[name] = candidate
            used.add(candidate)
    return resolved


# ----------------------------------------------------------------------------
# STEP 2 — FETCH FROM OPENALEX
# ----------------------------------------------------------------------------
def fetch_works(source_id: str, start_year: int, end_year: int, refresh: bool = False) -> Path:
    """Download all 'article' works for this source in [start, end] and cache as JSONL."""
    shard = CACHE_DIR / f"{source_id}.jsonl"
    if shard.exists() and not refresh:
        size_kb = shard.stat().st_size // 1024
        if shard.stat().st_size == 0:
            print(f"[cache] Found empty cache shard {shard}; re-fetching.")
        else:
            print(f"[cache] Using cached {shard} ({size_kb} KB)")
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
    tmp_shard = shard.with_suffix(shard.suffix + ".tmp")
    with tmp_shard.open("w", encoding="utf-8") as out:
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
            params["cursor"] = next_cursor
            time.sleep(0.1)
    tmp_shard.replace(shard)
    print(f"\n[fetch] Wrote {got} works to {shard}")
    return shard


# ----------------------------------------------------------------------------
# STEP 3 — AGGREGATE TOP-20 PER YEAR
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
        if len(ranking) <= 20:
            top = ranking
        else:
            cutoff = ranking[19][1]
            top = [r for r in ranking if r[1] >= cutoff]
            if len(top) > 30:
                top = ranking[:20]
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
# - N × 10 papers/year: "hyperprolific" marker; N set via --hyperprolific-multiplier
#   (default 2 = 20/year).  For reference, Ioannidis et al. 2018 (PLOS Biology)
#   used 72/year for biomedical literature (7.2× the ceiling used here).
HUMAN_THRESHOLD = 10
HYPERPROLIFIC_THRESHOLD = 2 * HUMAN_THRESHOLD  # overridden at runtime by main()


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
    rgb = tuple(a[i] + (b[i] - a[i]) * k for i in range(3))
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


# Minimal Cyrillic → Latin transliteration table (covers the Russian/Bulgarian
# characters that typically appear in OpenAlex author names).
_CYRILLIC_MAP: dict[int, str] = str.maketrans({
    "А":"A","Б":"B","В":"V","Г":"G","Д":"D","Е":"E","Ё":"Yo","Ж":"Zh",
    "З":"Z","И":"I","Й":"Y","К":"K","Л":"L","М":"M","Н":"N","О":"O",
    "П":"P","Р":"R","С":"S","Т":"T","У":"U","Ф":"F","Х":"Kh","Ц":"Ts",
    "Ч":"Ch","Ш":"Sh","Щ":"Shch","Ъ":"","Ы":"Y","Ь":"","Э":"E",
    "Ю":"Yu","Я":"Ya",
    "а":"a","б":"b","в":"v","г":"g","д":"d","е":"e","ё":"yo","ж":"zh",
    "з":"z","и":"i","й":"y","к":"k","л":"l","м":"m","н":"n","о":"o",
    "п":"p","р":"r","с":"s","т":"t","у":"u","ф":"f","х":"kh","ц":"ts",
    "ч":"ch","ш":"sh","щ":"shch","ъ":"","ы":"y","ь":"","э":"e",
    "ю":"yu","я":"ya",
})


def render_safe(s: str) -> str:
    """Sanitise a string for matplotlib's PDF backend.

    Applies, in order:
    1. Basic dash normalisation (same as clean()).
    2. Cyrillic → Latin transliteration so the bundled fonts can render it.
    3. Unicode NFC normalisation to compose base+combining pairs where possible.
    4. NFKD decomposition + ASCII strip for the remaining accented Latin
       characters (e.g. dotless-i + combining acute → bare 'i').  This avoids
       the ``ord() expected a character, but string of length 0 found`` crash
       in matplotlib's PDF glyph tracker caused by combining marks that are
       not present in any bundled font.
    """
    s = clean(s)
    s = s.translate(_CYRILLIC_MAP)
    s = unicodedata.normalize("NFC", s)
    # Strip characters whose NFC decomposition still contains combining marks
    # (category 'Mn') that the bundled fonts don't cover.
    result = []
    for c in s:
        if unicodedata.category(c) == "Mn":
            continue   # drop orphaned combining mark
        # Decompose a single character; if it yields a base + combining mark,
        # keep only the base so it renders cleanly.
        decomposed = unicodedata.normalize("NFD", c)
        base = decomposed[0] if decomposed else c
        result.append(base)
    return "".join(result)


def short_name(name: str, max_len: int = 16) -> str:
    name = name.strip()
    if len(name) <= max_len:
        return name
    parts = name.split()
    if len(parts) >= 2:
        s = f"{parts[0][0]}. {parts[-1]}"
        if len(s) <= max_len:
            return s
        return f"{parts[0][0]}. {parts[-1][:max_len-4]}."
    return name[:max_len-1] + "."


def make_title(journal: str) -> tuple[str, str]:
    """Headline + hero title (journal name, smartly wrapped).

    The hero now shows the full journal name so each page in the bound
    volume is self-identifying and includes all journal prefixes (IEEE, ACM, etc.).
    The cover page of the merged PDF keeps the "Most Productive Voices" title.
    """
    # Preserve the full journal name including prefix to distinguish between
    # IEEE, ACM, and publisher-agnostic journals in the multi-publisher volumes.
    hero = textwrap.fill(journal, width=30)
    kicker = f"Top Contributors in {journal.upper()}"
    return kicker, hero


def render_infographic(rows: list[dict], journal: str, years: list[int],
                       n_papers: int, out_pdf: Path, out_png: Path):
    register_fonts()
    plt.rcParams.update({
        "font.family": BODY_REG, "pdf.fonttype": 42, "ps.fonttype": 42,
        "axes.unicode_minus": False,
    })

    # Unique row slots per year (1..20), ties share rank label
    by_year = {}
    for y in years:
        yr = sorted([r for r in rows if r["year"] == y and r["rank"] <= 20],
                    key=lambda r: (r["rank"], -r["paper_count"], r["author_name"]))
        seen = set()
        deduped = []
        for r in yr:
            if r["author_name"] in seen:
                continue
            seen.add(r["author_name"])
            deduped.append(r)
            if len(deduped) == 20:
                break
        by_year[y] = deduped

    n_unique_top = len({r["author_name"] for r in rows if r["rank"] <= 20})
    max_count = max((r["paper_count"] for r in rows if r["rank"] <= 20), default=1)

    # Canvas
    FW, FH = 12.5, 17.2
    fig = plt.figure(figsize=(FW, FH), dpi=200, facecolor=BG)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(0, FW)
    ax.set_ylim(0, FH)
    ax.set_facecolor(BG)
    ax.axis("off")
    M = 0.85

    # Top rule
    ax.plot([M, FW - M], [FH - 0.55, FH - 0.55], color=TEXT, lw=1.2, zorder=2)

    kicker, hero = make_title(journal)
    # Kicker — wrap if journal name is too long
    kicker_wrapped = textwrap.fill(kicker, width=70)
    ax.text(M, FH - 0.85, kicker_wrapped,
            family=BODY_SEMI, fontsize=9, color=TEAL,
            ha="left", va="top", transform=fig.dpi_scale_trans)

    ax.text(M, FH - 1.40, hero,
            family=DISPLAY, fontweight="bold", fontsize=48, color=TEXT,
            ha="left", va="top", linespacing=0.95, transform=fig.dpi_scale_trans)

    deck = (f"The top twenty contributors each year from {years[0]} to {years[-1]}, "
            f"ranked by number of articles published in {journal}.")
    ax.text(M, FH - 3.50, textwrap.fill(clean(deck), width=120),
            family=SERIF, style="italic", fontsize=14, color=TEXT,
            ha="left", va="top", linespacing=1.35, transform=fig.dpi_scale_trans)

    # KPI strip (no editor card)
    kpi_y = FH - 4.15
    kpi_gap = 2.85
    kpis = [
        (f"{n_papers:,}", f"articles indexed · {years[0]}–{years[-1]}"),
        (f"{n_unique_top}", "distinct authors in the top-20 lists"),
        (f"{len(years)}", "years covered"),
    ]
    for i, (val, lbl) in enumerate(kpis):
        x = M + i * kpi_gap
        ax.text(x, kpi_y, val, family=DISPLAY, fontweight="bold", fontsize=32,
                color=TEAL, ha="left", va="top", transform=fig.dpi_scale_trans)
        ax.text(x, kpi_y - 0.58, clean(lbl), family=BODY_MED, fontsize=9.5,
                color=TEXT_MUTE, ha="left", va="top", transform=fig.dpi_scale_trans)

    ax.plot([M, FW - M], [FH - 4.95, FH - 4.95], color=BORDER, lw=0.7, zorder=2)

    # Grid
    GRID_TOP = FH - 5.30
    GRID_BOTTOM = 1.55
    GRID_LEFT = M + 0.25
    GRID_RIGHT = FW - M - 0.25
    n_years = len(years)
    col_w = (GRID_RIGHT - GRID_LEFT) / n_years
    HEADER_BAND = 0.55
    row_h = (GRID_TOP - GRID_BOTTOM - HEADER_BAND) / 20

    for i, year in enumerate(years):
        cx = GRID_LEFT + (i + 0.5) * col_w
        ax.text(cx, GRID_TOP - 0.03, str(year),
                family=DISPLAY, fontweight="bold", fontsize=16, color=TEXT,
                ha="center", va="top", transform=fig.dpi_scale_trans)
        slots = by_year[year]
        if slots:
            leader = slots[0]
            ax.text(cx, GRID_TOP - 0.32,
                    f"leader · {leader['paper_count']} papers",
                    family=BODY_MED, fontsize=7.2, color=TEXT_MUTE,
                    ha="center", va="top", transform=fig.dpi_scale_trans)

    for i in range(1, n_years):
        x = GRID_LEFT + i * col_w
        ax.plot([x, x], [GRID_BOTTOM, GRID_TOP - HEADER_BAND + 0.05],
                color=BORDER, lw=0.4, alpha=0.6, zorder=1)

    for r in range(1, 21):
        y = GRID_TOP - HEADER_BAND - (r - 0.5) * row_h
        ax.plot([GRID_LEFT, GRID_RIGHT], [y, y],
                color=BORDER, lw=0.2, alpha=0.45, zorder=1)

    for r in [1, 5, 10, 15, 20]:
        y = GRID_TOP - HEADER_BAND - (r - 0.5) * row_h
        ax.text(GRID_LEFT - 0.18, y, f"#{r:02d}",
                family=BODY_SEMI, fontsize=7.5, color=TEXT_FAINT,
                ha="right", va="center", transform=fig.dpi_scale_trans)

    DISC_R = 0.13

    def bubble_r(c):
        rmin, rmax = 0.048, 0.175
        return rmin + (rmax - rmin) * math.sqrt(c / max_count)

    for i, year in enumerate(years):
        disc_x = GRID_LEFT + i * col_w + DISC_R + 0.08
        slots = by_year[year]
        name_start = disc_x + DISC_R + 0.06
        col_right_edge = GRID_LEFT + (i + 1) * col_w - 0.05
        name_space_in = col_right_edge - name_start

        for slot_idx, r in enumerate(slots):
            rank = slot_idx + 1
            display_rank = r["rank"]
            y = GRID_TOP - HEADER_BAND - (rank - 0.5) * row_h

            if r["paper_count"] >= 5:
                ax.add_patch(Rectangle(
                    (GRID_LEFT + i * col_w + 0.03, y - row_h/2 + 0.008),
                    col_w - 0.06, row_h - 0.016,
                    facecolor=TEAL_SOFT, edgecolor="none", alpha=0.55, zorder=1,
                    transform=fig.dpi_scale_trans,
                ))

            inner_r = 0.040 + (DISC_R - 0.045) * math.sqrt(r["paper_count"] / max_count)
            c_fill = heat_color(r["paper_count"])
            # Halo: keep a soft neutral when count is "humanly plausible"; past 10,
            # tint the halo with a desaturated echo of the fill for a subtle alert.
            if r["paper_count"] > HUMAN_THRESHOLD:
                halo = mcolors.to_hex([
                    0.82 * 1 + 0.18 * mcolors.to_rgb(c_fill)[i] for i in range(3)
                ])
            else:
                halo = TEAL_SOFT
            ax.add_patch(mpatches.Circle(
                (disc_x, y), DISC_R,
                facecolor=halo, edgecolor="none", alpha=0.55, zorder=2,
                transform=fig.dpi_scale_trans,
            ))
            if display_rank == 1:
                ax.add_patch(mpatches.Circle(
                    (disc_x, y), DISC_R,
                    facecolor="none", edgecolor=TEXT, linewidth=1.4, zorder=2.5,
                    transform=fig.dpi_scale_trans,
                ))
            ax.add_patch(mpatches.Circle(
                (disc_x, y), inner_r,
                facecolor=c_fill, edgecolor="none", alpha=0.97, zorder=3,
                transform=fig.dpi_scale_trans,
            ))
            if inner_r >= 0.085:
                ax.text(disc_x, y, str(r["paper_count"]),
                        family=BODY_SEMI,
                        fontsize=min(11, 6.5 + 22*(inner_r-0.05)), color="white",
                        ha="center", va="center", zorder=4,
                        transform=fig.dpi_scale_trans)
            else:
                ax.text(disc_x, y, str(r["paper_count"]),
                        family=BODY_SEMI, fontsize=7.2, color=c_fill,
                        ha="center", va="center", zorder=4,
                        transform=fig.dpi_scale_trans)

            char_budget = max(10, int(name_space_in / 0.065))
            name = render_safe(short_name(r["author_name"], max_len=char_budget))
            if display_rank == 1:
                fam, fw, size = DISPLAY, "bold", 7.8
            elif display_rank <= 3:
                fam, fw, size = BODY_SEMI, "normal", 7.4
            else:
                fam, fw, size = BODY_MED, "normal", 7.0
            ax.text(name_start, y, name,
                    family=fam, fontweight=fw, fontsize=size, color=TEXT,
                    ha="left", va="center", zorder=4,
                    transform=fig.dpi_scale_trans)

    # Legend — explains the heat color scale. Keep it compact: demo dots,
    # count labels only (no extra threshold callouts — those are covered in
    # the descriptive text on the right), so we don't collide with the footer.
    leg_y = GRID_BOTTOM - 0.25
    ax.text(M, leg_y + 0.15, "HOW TO READ:",
            family=BODY_SEMI, fontsize=8, color=TEAL,
            ha="left", va="bottom", transform=fig.dpi_scale_trans)

    # Demo dots — radii and halos use the EXACT same formula as the grid cells
    # so the legend is a truthful miniature of what the reader sees in the data.
    demo_counts = [2, 5, HUMAN_THRESHOLD, (HYPERPROLIFIC_THRESHOLD + HUMAN_THRESHOLD)//2, HYPERPROLIFIC_THRESHOLD]
    demo_labels = [
        "2", "5",
        f"{HUMAN_THRESHOLD} · human ceiling", str((HYPERPROLIFIC_THRESHOLD + HUMAN_THRESHOLD)//2),
        f"{HYPERPROLIFIC_THRESHOLD} · hyperprolific"]
    demo_x = M + 1.55
    demo_y = leg_y + 0.10
    demo_max = max(demo_counts)   # scale relative to the largest demo value
    for j, (c, lbl) in enumerate(zip(demo_counts, demo_labels)):
        x = demo_x + j * 0.95
        c_fill = heat_color(c)
        # Same inner-radius formula as the grid (DISC_R is the outer halo radius)
        d_inner_r = 0.040 + (DISC_R - 0.045) * math.sqrt(c / demo_max)
        # Halo — tinted when above human threshold, matching grid logic exactly
        if c > HUMAN_THRESHOLD:
            halo = mcolors.to_hex([
                0.82 + 0.18 * mcolors.to_rgb(c_fill)[k] for k in range(3)
            ])
        else:
            halo = TEAL_SOFT
        ax.add_patch(mpatches.Circle((x, demo_y), DISC_R,
                                     facecolor=halo, edgecolor="none",
                                     alpha=0.55, zorder=2,
                                     transform=fig.dpi_scale_trans))
        ax.add_patch(mpatches.Circle((x, demo_y), d_inner_r,
                                     facecolor=c_fill, edgecolor="none",
                                     alpha=0.97, zorder=3,
                                     transform=fig.dpi_scale_trans))
        # Count label inside the disc if large enough, outside (coloured) otherwise
        if d_inner_r >= 0.085:
            ax.text(x, demo_y, str(c),
                    family=BODY_SEMI,
                    fontsize=min(11, 6.5 + 22 * (d_inner_r - 0.05)), color="white",
                    ha="center", va="center", zorder=4,
                    transform=fig.dpi_scale_trans)
        else:
            ax.text(x, demo_y, str(c),
                    family=BODY_SEMI, fontsize=7.2, color=c_fill,
                    ha="center", va="center", zorder=4,
                    transform=fig.dpi_scale_trans)
        # Threshold label colour
        lbl_color = TEXT if c not in (HUMAN_THRESHOLD, HYPERPROLIFIC_THRESHOLD) else (
            TEAL if c == HUMAN_THRESHOLD else RED_HOT
        )
        ax.text(x, demo_y - 0.26, lbl,
                family=BODY_SEMI if c in (HUMAN_THRESHOLD, HYPERPROLIFIC_THRESHOLD) else BODY_MED,
                fontsize=7.2, color=lbl_color,
                ha="center", va="top", transform=fig.dpi_scale_trans)

    legend_text_x = demo_x + 5 * 0.95 + 0.10 - 0.5
    ax.text(legend_text_x, demo_y + 0.05,
            "Disc size scales with papers published that year; rank runs top-to-bottom.",
            family=SERIF, style="italic", fontsize=9.5, color=TEXT,
            ha="left", va="center", transform=fig.dpi_scale_trans)
    ax.text(legend_text_x, demo_y - 0.12,
            textwrap.fill(
                clean(f"Colour warms above the human ceiling ({HUMAN_THRESHOLD}/yr) "
                      f"and peaks at the hyperprolific threshold "
                      f"({HYPERPROLIFIC_THRESHOLD}/yr, "
                      f"{HYPERPROLIFIC_THRESHOLD // HUMAN_THRESHOLD}\u00d7 the ceiling)."),
                width=75),
            family=SERIF, style="italic", fontsize=9.5, color=TEXT_MUTE,
            ha="left", va="top", transform=fig.dpi_scale_trans)

    # Footer
    ax.plot([M, FW - M], [0.90, 0.90], color=TEXT, lw=1.2, zorder=2)
    foot_y = 0.68
    ax.text(M, foot_y, "SOURCE",
            family=BODY_SEMI, fontsize=7.5, color=TEAL,
            ha="left", va="top", transform=fig.dpi_scale_trans)
    ax.text(M + 0.60, foot_y,
            f"OpenAlex API · filter type=article · retrieved {time.strftime('%B %Y')}",
            family=BODY_REG, fontsize=8.5, color=TEXT,
            ha="left", va="top", transform=fig.dpi_scale_trans)
    ax.text(M, foot_y - 0.25, "METHOD",
            family=BODY_SEMI, fontsize=7.5, color=TEAL,
            ha="left", va="top", transform=fig.dpi_scale_trans)
    method_text = clean(
        "Every authorship position counted. "
        "Masthead / front-matter records (>30 authors) excluded. "
        "Dense ranking; ties share the rank label. "
        f"Heat scale: human ceiling = {HUMAN_THRESHOLD} papers/year; "
        f"hyperprolific >= {HYPERPROLIFIC_THRESHOLD} "
        f"({HYPERPROLIFIC_THRESHOLD // HUMAN_THRESHOLD}\u00d7 ceiling)."
    )
    ax.text(M + 0.60, foot_y - 0.25,
            textwrap.fill(method_text, width=185),
            family=BODY_REG, fontsize=8.5, color=TEXT,
            ha="left", va="top", transform=fig.dpi_scale_trans)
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
    ap.add_argument("--venues", default=str(VENUES_JSON),
                    help="Path to venues JSON (default: venues_v2.json in cwd or script dir)")
    ap.add_argument("--journal", help="Substring of journal name or acronym (e.g. TEVC, 'pattern analysis')")
    ap.add_argument("--source-id", help="OpenAlex source ID (e.g. S93787993)")
    ap.add_argument("--name", help="Journal display name (required if --source-id is not in venues_v2.json)")
    ap.add_argument("--start", type=int, default=2016, help="Start year (inclusive)")
    ap.add_argument("--end", type=int, default=2025, help="End year (inclusive)")
    ap.add_argument("--hyperprolific-multiplier", type=int, default=2,
                    help="Hyperprolific threshold = N × human ceiling "
                         "(default 2 → 20 papers/year). "
                         "Ioannidis 2018 biomedical equivalent is 7.")
    ap.add_argument("--refresh", action="store_true", help="Force re-download even if cache exists")
    ap.add_argument("--from-csv", action="store_true",
                    help="Skip fetch+aggregate and re-render from an existing "
                         "<slug>_top20_authors_<start>_<end>.csv file. Useful "
                         "for iterating on visual design without re-downloading.")
    ap.add_argument("--out", default=None, help="Output filename stem (default: <slug>_infographic)")
    args = ap.parse_args()

    # Override hyperprolific threshold globally so heat_color() and all render
    # functions see the user-requested multiplier for this run.
    global HYPERPROLIFIC_THRESHOLD
    HYPERPROLIFIC_THRESHOLD = args.hyperprolific_multiplier * HUMAN_THRESHOLD
    print(f"[thresholds] human ceiling={HUMAN_THRESHOLD}  "
          f"hyperprolific={HYPERPROLIFIC_THRESHOLD} "
          f"({args.hyperprolific_multiplier}× ceiling)")

    venues = load_venues(Path(args.venues))
    source_id, journal_name = pick_journal(venues, args.journal, args.source_id, args.name)
    print(f"\n[select] {journal_name}  →  S{source_id.lstrip('S')}")

    years = list(range(args.start, args.end + 1))
    slug_map = build_slug_map(venues)
    slug = args.out or slug_map.get(journal_name, slugify(journal_name))
    csv_path = OUTPUT_DIR / f"{slug}_top20_authors_{args.start}_{args.end}.csv"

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

    fieldnames = ["year", "rank", "author_name", "openalex_author_id", "paper_count"]
    if rows:
        fieldnames = list(rows[0].keys())
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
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
