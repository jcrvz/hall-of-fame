# Journal Infographic Pipeline

End-to-end tool: pick an IEEE (or any OpenAlex-indexed) journal, fetch its
papers, aggregate top-20 authors per year, and render a publication-quality
infographic (PDF + PNG).

## Contents

```
journal_infographic_bundle/
├── make_journal_infographic.py   # Single-journal pipeline (select → fetch → aggregate → render)
├── run_all_journals.py           # Meta-runner: all journals + merged PDF volume
├── venues_v2.json                 # 34 core CS IEEE Transactions with OpenAlex IDs
├── bad_works.txt                  # 359 masthead/front-matter work IDs to exclude
├── fonts/                         # 9 TTFs: DM Sans, Inter, Source Serif 4
├── download_fonts.sh              # Fallback: re-download fonts from jsDelivr
└── README.md                      # This file
```

## Quick start

```bash
# 1. Install dependencies
pip install matplotlib requests pypdf

# 2. Single journal
python3 make_journal_infographic.py                       # interactive picker
python3 make_journal_infographic.py --journal TEVC
python3 make_journal_infographic.py --source-id S12345678 --name "Any Journal"

# 3. Every journal in venues_v2.json, merged into one PDF
python3 run_all_journals.py                               # ~5-10 min, 34 journals
python3 run_all_journals.py --only Haptics Evolutionary   # subset by substring
python3 run_all_journals.py --workers 3 --refresh
```

All outputs of the meta-runner go into `infographics/`:

```
infographics/
├── <slug>/
│   ├── <slug>_infographic.pdf      # single-page PDF per journal
│   ├── <slug>_infographic.png
│   ├── <slug>_top20_authors_*.csv
│   ├── works_cache_v2/             # cached OpenAlex data
│   └── run.log
├── all_journals_infographic.pdf    # merged bound volume (one page per journal)
└── INDEX.md                         # table of contents with status
```

## CLI options

| Flag | Meaning |
|------|---------|
| `--journal STR` | Substring or acronym match against `venues_v2.json` |
| `--source-id STR` | OpenAlex source ID (e.g. `S93787993` for TEVC). Works for any venue |
| `--name STR` | Display name — required if `--source-id` isn't in `venues_v2.json` |
| `--start YEAR` | Start year, inclusive (default 2016) |
| `--end YEAR` | End year, inclusive (default 2025) |
| `--refresh` | Force re-download even if cache exists |
| `--out STR` | Output filename stem (default derived from journal name) |

## Outputs (per run)

- `<slug>_top20_authors_<start>_<end>.csv` — flat data table
- `<slug>_infographic.pdf` — vector, embedded fonts
- `<slug>_infographic.png` — 300 DPI raster

## How it works

1. **Select** — picks journal from `venues_v2.json` or uses a direct OpenAlex ID.
2. **Fetch** — downloads all `type:article` works for the selected source in the
   year range via the OpenAlex REST API (cursor pagination, 200/page). Caches
   to `works_cache_v2/<source_id>.jsonl`.
3. **Aggregate** — for each year, counts authorship positions, skips records
   with >30 authors (IEEE front-matter artefacts) and any IDs in
   `bad_works.txt`. Applies dense ranking, takes top-20 with ties extending
   past the cutoff.
4. **Render** — builds the infographic with matplotlib.

## Finding OpenAlex source IDs for other journals

If your journal isn't in `venues_v2.json`:

1. Go to <https://api.openalex.org/sources?search=YOUR+JOURNAL+NAME>
2. Copy the `id` field (looks like `https://openalex.org/S1234567`)
3. Run:
   ```bash
   python3 make_journal_infographic.py --source-id S1234567 --name "Your Journal"
   ```

## Re-downloading fonts

If `fonts/` is missing or corrupted:

```bash
bash download_fonts.sh
```

## Notes

- OpenAlex has no hard rate limit for polite use — the script includes your
  email in the request for the "polite pool". Edit `OPENALEX_MAILTO` in the
  script to your own address.
- Expect ~1 MB–8 MB per journal shard in `works_cache_v2/`.
- Fonts are TTFs embedded directly in the PDF (subset 42), so the PDF renders
  identically on any machine without font installation.
