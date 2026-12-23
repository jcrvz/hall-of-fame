"""Top-20 Authors Infographic — end-to-end pipeline.

Pick a journal, fetch its papers from OpenAlex, write the top-20 authors per
year to CSV, and render one page (PDF + PNG) with the top 20 of the whole window.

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
import os
import re
import sys
import textwrap
import time
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

import requests
from matplotlib import font_manager as fm
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle
from matplotlib.textpath import TextPath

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
# Optional contact address sent with OpenAlex requests: export OPENALEX_MAILTO=you@example.org
OPENALEX_MAILTO = os.environ.get("OPENALEX_MAILTO", "")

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
        "select": "id,publication_year,type,authorships",
    }

    if OPENALEX_MAILTO:
        params["mailto"] = OPENALEX_MAILTO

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
# STEP 3b — DECADE TABLE (what the infographic shows)
# ----------------------------------------------------------------------------
TOP_N = 20


def build_decade_table(shard: Path, years: list[int]) -> dict:
    """Top authors over the whole window, with yearly counts and byline positions.

    Uses the same exclusions as aggregate(). Authors are ordered by total papers,
    ties by name, and cut strictly at TOP_N. An author is counted once per paper.
    """
    bad = set()
    if BAD_WORKS_FILE.exists():
        bad = {line.strip() for line in BAD_WORKS_FILE.read_text().splitlines() if line.strip()}

    by_year = defaultdict(Counter)
    position = defaultdict(Counter)
    affiliation = defaultdict(Counter)
    name = {}
    papers = []          # one set of author ids per kept paper
    papers_per_year = Counter()
    seen = set()
    with shard.open(encoding="utf-8") as fh:
        for line in fh:
            w = json.loads(line)
            wid, yr = w.get("id"), w.get("publication_year")
            auths = w.get("authorships") or []
            if yr not in years or wid in seen:
                continue
            seen.add(wid)
            if wid in bad or not auths or len(auths) > 30:
                continue
            ids = set()
            for a in auths:
                au = a.get("author") or {}
                aid = au.get("id")
                if not aid or aid in ids:
                    continue
                ids.add(aid)
                name[aid] = au.get("display_name") or "Unknown"
                by_year[aid][yr] += 1
                position[aid][a.get("author_position") or "middle"] += 1
                inst = a.get("institutions") or []
                if inst and inst[0].get("display_name"):
                    affiliation[aid][inst[0]["display_name"]] += 1
            papers.append(ids)
            papers_per_year[yr] += 1

    totals = {aid: sum(c.values()) for aid, c in by_year.items()}
    top = sorted(totals, key=lambda a: (-totals[a], name[a]))[:TOP_N]
    top_set = set(top)
    return {
        "years": list(years),
        "papers": len(papers),
        "authors_total": len(totals),
        "papers_with_top_authors": sum(1 for ids in papers if ids & top_set),
        "papers_per_year": {str(y): papers_per_year[y] for y in years},
        "authors": [{
            "name": name[a],
            "openalex_author_id": a,
            "affiliation": affiliation[a].most_common(1)[0][0] if affiliation[a] else "",
            "by_year": {str(y): by_year[a][y] for y in years},
            "total": totals[a],
            "first": position[a]["first"],
            "middle": position[a]["middle"],
            "last": position[a]["last"],
        } for a in top],
    }


# ----------------------------------------------------------------------------
# STEP 4 — INFOGRAPHIC
# ----------------------------------------------------------------------------
# Design tokens (mirrored in run_all_journals.py — change both together).
SERIF      = "Source Serif 4"
SERIF_SEMI = "Source Serif 4 SemiBold"
BG         = "#FFFFFF"
TEXT       = "#1A1A1A"
TEXT_MUTE  = "#6B6B6B"
RULE       = "#D9D9D9"
BAR        = "#9A9A9A"
BAR_LIGHT  = "#E4E4E4"
RED        = "#B3261E"
PAGE_W, PAGE_H, MARGIN = 10.0, 11.4, 0.5

# A year with this many papers or more in one journal is drawn in red. It is a
# reading aid, not a claim about what a person can or cannot do.
HUMAN_THRESHOLD = 10
# Used by run_all_journals.py for the summary page (--hyperprolific-multiplier).
# For reference, Ioannidis et al. 2018 (Nature) used more than 72 papers/year.
HYPERPROLIFIC_THRESHOLD = 2 * HUMAN_THRESHOLD  # overridden at runtime by main()


def register_fonts():
    if not FONT_DIR.exists():
        print(f"[!] Fonts dir {FONT_DIR} not found. Falling back to matplotlib defaults.")
        return
    for p in ["source-serif-4-400.ttf", "source-serif-4-400-italic.ttf", "source-serif-4-600.ttf"]:
        fp = FONT_DIR / p
        if fp.exists():
            fm.fontManager.addfont(str(fp))


def text_width(s: str, size: float, family: str = SERIF) -> float:
    """Rendered width in inches."""
    if not s:
        return 0.0
    prop = fm.FontProperties(family=family, weight=600 if family == SERIF_SEMI else 400)
    return TextPath((0, 0), s, size=size, prop=prop).get_extents().width / 72


def fit_size(s: str, size: float, width: float, family: str = SERIF, smallest: float = 7) -> float:
    """Largest font size up to `size` at which `s` fits in `width` inches."""
    w = text_width(s, size, family)
    return size if w <= width else max(smallest, size * width / w)


def fit_text(s: str, size: float, width: float, family: str = SERIF) -> str:
    """Shorten `s` with an ellipsis until it fits in `width` inches."""
    if text_width(s, size, family) <= width:
        return s
    while s and text_width(s + "…", size, family) > width:
        s = s[:-1]
    return s.rstrip(" ,-") + "…"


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


_GLYPHS: set[int] | None = None


def printable(s: str) -> str:
    """Keep accents the bundled font can draw; transliterate only what it cannot."""
    global _GLYPHS
    if _GLYPHS is None:
        fp = FONT_DIR / "source-serif-4-400.ttf"
        _GLYPHS = set(fm.get_font(str(fp)).get_charmap()) if fp.exists() else set()
    s = unicodedata.normalize("NFC", clean(s))
    out = "".join(c if ord(c) in _GLYPHS else render_safe(c) for c in s)
    return "".join(c for c in out if not _GLYPHS or ord(c) in _GLYPHS).strip()


def render_infographic(table: dict, journal: str, out_pdf: Path, out_png: Path):
    """One row per author: yearly counts, total, and byline position."""
    register_fonts()
    plt.rcParams.update({"font.family": SERIF, "pdf.fonttype": 42, "ps.fonttype": 42,
                         "axes.unicode_minus": False})
    years, authors = table["years"], table["authors"]
    M = MARGIN
    fig = plt.figure(figsize=(PAGE_W, PAGE_H), facecolor=BG)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(0, PAGE_W)
    ax.set_ylim(0, PAGE_H)
    ax.axis("off")

    def put(x, y, s, size=10, color=TEXT, ha="left", semi=False):
        ax.text(x, y, s, fontsize=size, color=color, ha=ha, va="baseline",
                family=SERIF_SEMI if semi else SERIF, fontweight=600 if semi else 400)

    def block(x, y, w, h, color):
        ax.add_patch(Rectangle((x, y), w, h, facecolor=color, edgecolor="none"))

    # Headline: the finding. Subtitle: which journal, and out of how many.
    share = table["papers_with_top_authors"] / max(table["papers"], 1)
    count = "Twenty" if len(authors) == 20 else str(len(authors))
    put(M, PAGE_H - 0.75, f"{count} authors appear on {share:.0%} of the papers", 23, semi=True)
    where = f"{journal}, {years[0]}–{years[-1]}."
    size_of = f"{table['papers']:,} papers, {table['authors_total']:,} authors."
    if text_width(f"{where} {size_of}", 12) <= PAGE_W - 2 * M:
        put(M, PAGE_H - 1.10, f"{where} {size_of}", 12, TEXT_MUTE)
    else:
        put(M, PAGE_H - 1.06, where, fit_size(where, 12, PAGE_W - 2 * M), TEXT_MUTE)
        put(M, PAGE_H - 1.27, size_of, 12, TEXT_MUTE)

    # Columns
    grid_x = 3.4
    col_w = 4.2 / len(years)
    total_x = grid_x + 4.2 + 0.30
    pos_x = total_x + 0.35
    pos_w = PAGE_W - M - pos_x
    head_y = PAGE_H - 1.75
    for k, y in enumerate(years):
        edge = k in (0, len(years) - 1)
        put(grid_x + col_w * (k + 0.5), head_y, str(y) if edge else f"’{y % 100:02d}",
            9.5, TEXT_MUTE, "center")
    put(total_x, head_y, "Total", 9.5, TEXT_MUTE, "center")
    put(pos_x, head_y, "First", 9.5, TEXT)
    put(PAGE_W - M, head_y, "Last", 9.5, TEXT_MUTE, "right")
    ax.plot([M, PAGE_W - M], [head_y - 0.12] * 2, color=TEXT, lw=0.8)

    # Rows. Bars share one scale per journal, never tighter than the red threshold,
    # so a quiet journal does not look like a busy one.
    row_h = 0.415
    top_count = max([HUMAN_THRESHOLD] + [c for a in authors for c in a["by_year"].values()])
    name_w = grid_x - M - 0.12
    y0 = head_y - 0.20
    for a in authors:
        y0 -= row_h
        name = printable(a["name"])
        put(M, y0 + 0.17, name, fit_size(name, 11.5, name_w, SERIF_SEMI), semi=True)
        put(M, y0 + 0.035, fit_text(printable(a["affiliation"]), 8, name_w), 8, TEXT_MUTE)
        for k, y in enumerate(years):
            c = a["by_year"][str(y)]
            if not c:
                continue
            x, h, hot = grid_x + col_w * k, 0.22 * c / top_count, c >= HUMAN_THRESHOLD
            block(x + 0.09, y0 + 0.03, col_w - 0.18, h, RED if hot else BAR)
            put(x + col_w / 2, y0 + 0.05 + h, str(c), 8.5, RED if hot else TEXT, "center", semi=hot)
        put(total_x, y0 + 0.08, str(a["total"]), 11.5, TEXT, "center", semi=True)
        x = pos_x
        for key, color in (("first", TEXT), ("middle", BAR_LIGHT), ("last", BAR)):
            w = pos_w * a[key] / a["total"]
            if w:
                block(x, y0 + 0.09, max(w - 0.015, 0.01), 0.10, color)
            x += w
        ax.plot([M, PAGE_W - M], [y0, y0], color=RULE, lw=0.5)

    # Key and notes sit at a fixed height so pages line up in the bound volume.
    key_y = PAGE_H - 1.95 - TOP_N * row_h - 0.30
    block(M, key_y - 0.01, 0.12, 0.12, RED)
    put(M + 0.18, key_y, f"{HUMAN_THRESHOLD} or more papers in one year", 9)
    put(PAGE_W - M, key_y, "Right-hand bar: share of signatures as first, middle and last author",
        9, TEXT_MUTE, "right")
    empty = [str(y) for y in years if not table["papers_per_year"][str(y)]]
    notes = ("Counts describe signatures, not contribution or misconduct. OpenAlex can merge people who "
             "share a name. Works with more than 30 authors are excluded. "
             + (f"OpenAlex lists no papers for {', '.join(empty)}. " if empty else "")
             + f"Data: OpenAlex. Page made in {time.strftime('%B %Y')}. Code: github.com/jcrvz/hall-of-fame")
    for i, line in enumerate(textwrap.wrap(notes, width=150)):
        put(M, key_y - 0.34 - 0.16 * i, line, 8.5, TEXT_MUTE)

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

    # Kept for CLI compatibility; the threshold itself is drawn on the summary page
    # of the bound volume (run_all_journals.py), not on the journal page.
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

    table_path = OUTPUT_DIR / f"{slug}_decade_{args.start}_{args.end}.json"
    pdf = OUTPUT_DIR / f"{slug}_infographic.pdf"
    png = OUTPUT_DIR / f"{slug}_infographic.png"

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
            # The page needs yearly counts and byline positions, which the ranking
            # CSV does not hold: use the saved table, or rebuild it from the cache.
            shard = CACHE_DIR / f"{source_id}.jsonl"
            table = None
            if table_path.exists():
                table = json.loads(table_path.read_text(encoding="utf-8"))
            elif shard.exists() and shard.stat().st_size:
                table = build_decade_table(shard, years)
                save_table(table, table_path)
            if table:
                print(f"[csv] Loaded {len(rows)} ranking rows; total≈{table['papers']}")
                render_infographic(table, journal_name, pdf, png)
                return
            print(f"[!] {table_path.name} and the works cache are both missing; running full pipeline.")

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

    table = build_decade_table(shard, years)
    save_table(table, table_path)
    render_infographic(table, journal_name, pdf, png)


def save_table(table: dict, path: Path):
    path.write_text(json.dumps(table, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[table] Wrote {path}")


if __name__ == "__main__":
    main()
