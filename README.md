# Hall of Fame: Journal Author Infographics

Generate publication-ready infographics from OpenAlex data that show who signs the most papers in a journal over a decade, then optionally combine many journals into a single bound PDF volume.

This repository includes both the pipeline code and generated outputs under `infographics/`.

The most recent PDF can be accessed [HERE](infographics/all_journals_infographic.pdf).

## Example outputs (already committed)

- Full multi-journal volume: `infographics/all_journals_infographic.pdf`
- Per-journal status/index: `infographics/INDEX.md`
- Single journal example: `infographics/evolutionary_computation/evolutionary_computation_infographic.pdf`

## What this project does

- Runs a 4-stage single-journal pipeline: pick venue → fetch works → aggregate top authors → render infographic.
- Runs a batch pipeline over all venues in a venues JSON file and merges pages into one PDF with cover, TOC, and summary.
- Caches raw OpenAlex responses as JSONL for repeatable reruns.
- Produces deterministic output naming and slug behaviour across scripts.
- Analyses the aggregated corpus across all journals with `analyze_corpus.py`.

## Repository layout

```text
hall-of-fame/
├── make_journal_infographic.py     # Single-journal pipeline (fetch → aggregate → render)
├── run_all_journals.py             # Batch runner + merged volume builder
├── analyze_corpus.py               # Cross-journal corpus analysis and summary figure
├── venues_v2.json                  # Venue metadata for the CS corpus (OpenAlex source IDs)
├── venues_v3.json                  # Venue metadata for the CI corpus (Computational Intelligence)
├── bad_works.txt                   # Known records to exclude from aggregation
├── pyproject.toml                  # Package metadata and dependency list
├── fonts/                          # Bundled fonts used in rendering
├── download_fonts.sh               # Re-download fonts if missing
├── infographics/                   # Generated outputs (committed in this repo)
│   ├── all_journals_infographic.pdf
│   ├── INDEX.md
│   └── <slug>/                     # Per-journal subdirectory
│       ├── <slug>_top20_authors_<start>_<end>.csv   # top 20 of each year
│       ├── <slug>_decade_<start>_<end>.json         # top 20 of the whole window (drawn on the page)
│       ├── <slug>_infographic.pdf
│       ├── <slug>_infographic.png
│       ├── works_cache_v2/<source_id>.jsonl
│       └── run.log
├── _fetch_ci_venues.py             # One-shot helper: build venues_v3.json from OpenAlex
├── _search_ci_names.py             # One-shot helper: targeted CI journal name searches
├── _search_ci_more.py              # One-shot helper: additional CI journal discovery
└── README.md
```

## Requirements

- Python `>=3.11`
- Core pipeline dependencies: `matplotlib`, `requests`, `pypdf`, `numpy`, `seaborn`
- Corpus analysis (`analyze_corpus.py`) additionally requires: `pandas`

Install everything via the package (recommended):

```bash
python3 -m pip install -e .
```

Or install dependencies directly:

```bash
python3 -m pip install matplotlib requests pypdf numpy seaborn pandas
```

## Quick start

### Single journal

```bash
# Interactive — prompts you to pick from venues_v2.json
python3 make_journal_infographic.py

# Non-interactive — by name substring or acronym
python3 make_journal_infographic.py --journal "Evolutionary Computation"
python3 make_journal_infographic.py --journal TEVC

# Custom year window
python3 make_journal_infographic.py --journal "Evolutionary Computation" --start 2020 --end 2025
```

### Batch run (all venues)

```bash
# CS corpus (venues_v2.json, default)
python3 run_all_journals.py

# CI corpus
python3 run_all_journals.py --venues venues_v3.json

# Filter to specific journals and use 2 parallel workers
python3 run_all_journals.py --only Haptics Evolutionary --workers 2

# Force re-download and rebuild
python3 run_all_journals.py --refresh --only Haptics --workers 1
```

### Fast re-render from existing CSVs

Skip network calls and aggregation when a CSV is already present:

```bash
python3 make_journal_infographic.py --journal "Evolutionary Computation" --from-csv
python3 run_all_journals.py --from-csv
```

### Corpus analysis

Analyse the assembled cross-journal ranking data:

```bash
# CS corpus (default)
python3 analyze_corpus.py

# CI corpus with custom hyperprolific multiplier
python3 analyze_corpus.py --venues venues_v3.json --multiplier 3

# Save the assembled DataFrame and use a custom output stem
python3 analyze_corpus.py --start 2018 --end 2025 --save-csv --out figures/cs_summary
```

### Using a journal not listed in a venues file

1. Query OpenAlex sources:
   - <https://api.openalex.org/sources?search=YOUR+JOURNAL+NAME>
2. Copy the source ID (`S…`).
3. Run:

```bash
python3 make_journal_infographic.py --source-id S1234567 --name "Your Journal"
```

## CLI reference

### `make_journal_infographic.py`

| Flag | Default | Description |
|---|---|---|
| `--venues PATH` | `venues_v2.json` | Path to venues metadata JSON |
| `--journal STR` | — | Journal name substring or acronym (e.g. `TEVC`, `pattern analysis`) |
| `--source-id STR` | — | OpenAlex source ID (e.g. `S93787993`) |
| `--name STR` | — | Display name when `--source-id` is not in the venues file |
| `--start YEAR` | `2016` | Start year, inclusive |
| `--end YEAR` | `2025` | End year, inclusive |
| `--hyperprolific-multiplier INT` | `2` | Accepted for compatibility; only affects the summary page of the bound volume |
| `--refresh` | off | Force re-download even when cache exists |
| `--from-csv` | off | Re-render from `<slug>_top20_authors_<start>_<end>.csv` if present |
| `--out STR` | `<slug>_infographic` | Output filename stem |

### `run_all_journals.py`

| Flag | Default | Description |
|---|---|---|
| `--venues PATH` | `venues_v2.json` | Path to venues metadata JSON |
| `--start YEAR` | `2016` | Start year, inclusive |
| `--end YEAR` | `2025` | End year, inclusive |
| `--workers INT` | `2` | Parallel workers for journal runs |
| `--hyperprolific-multiplier INT` | `2` | Papers per year counted on the summary page = N × 10 (default 20) |
| `--refresh` | off | Rebuild even when journal PDF already exists |
| `--from-csv` | off | Re-render journals from existing CSVs when available |
| `--fail-fast` | off | Stop immediately on the first journal failure |
| `--only [STR ...]` | — | Restrict run to journals matching any provided substring |

### `analyze_corpus.py`

| Flag | Default | Description |
|---|---|---|
| `--venues PATH` | `venues_v2.json` | Venues metadata JSON that defines the corpus |
| `--infographics PATH` | `infographics/` | Root directory containing per-journal subdirectories |
| `--start YEAR` | `2016` | Start year filter |
| `--end YEAR` | `2025` | End year filter |
| `--multiplier INT` | `3` | Hyperprolific multiplier for the summary figure |
| `--out STR` | auto | Output filename stem |
| `--save-csv` | off | Write the assembled DataFrame to a CSV file |

## Output contract

Per journal (`infographics/<slug>/` in batch mode):

- `<slug>_top20_authors_<start>_<end>.csv`: top 20 of each year
- `<slug>_decade_<start>_<end>.json`: top 20 of the whole window, with yearly counts and byline positions
- `<slug>_infographic.pdf`
- `<slug>_infographic.png`
- `works_cache_v2/<source_id>.jsonl`
- `run.log`

Batch output (`infographics/`):

- `all_journals_infographic.pdf` (cover + TOC + summary + journal pages)
- `INDEX.md` (status table and relative PDF paths)

## Methodology

- **Data source:** OpenAlex `works` endpoint with `type:article` and cursor pagination.
- **Input fields fetched:** `id`, `publication_year`, `type`, `authorships`.
- **Exclusion criteria:** a work is dropped if its ID appears in `bad_works.txt`, or if its authorship list exceeds 30 authors (masthead/front-matter heuristic).
- **Page ranking:** the infographic lists the 20 authors with the most papers over the whole window. Ties are ordered by name and the list is cut strictly at 20. An author is counted once per paper.
- **Headline share:** papers with at least one of those 20 authors, divided by all papers kept.
- **Byline bar:** share of each author's papers signed as first, middle and last author, as given by OpenAlex.
- **CSV ranking:** dense rank per year with a top-20 cutoff plus tie extension. If tie extension would exceed 30 rows for a year, fallback is strict first 20.
- **Red bars:** 10 or more papers in the journal in one year. This is a reading aid, not a limit on what a person can do.
- **Summary page:** counts authors across all journals in the volume, from the local caches. It is skipped if any cache is missing.
- **Interpretation:** counts describe signatures, not contribution or misconduct.

## Reproducibility notes

- Cache files in `works_cache_v2/` are the reproducibility boundary for fetched data.
- Venue slug logic is shared across both scripts; keep it aligned when refactoring.
- `run_all_journals.py` parses specific `run.log` markers to compute paper totals in merged outputs; preserve those log strings if changing pipeline logs.
- Typography/palette design tokens are duplicated across scripts; update both files together if you change style.

## Configuration tips

- Optionally set the `OPENALEX_MAILTO` environment variable to your own email; it is then sent with OpenAlex requests.
- **OpenAlex API key (required for fresh fetches):** As of late 2026, OpenAlex requires a free API key for cursor-based pagination past the first page. Without it, `fetch_works` will fail with HTTP 401 after the first 200 results. `--refresh` re-downloads the whole window and replaces the cache. Register at <https://openalex.org/> and pass the key via the `api_key` parameter in the `fetch_works` request params (or set it as an environment variable). Existing `works_cache_v2/` JSONL caches are unaffected — use `--from-csv` or `--refresh` only when you have a valid key.
- If font files are missing, run:

  ```bash
  bash download_fonts.sh
  ```

## Known limitations

- **OpenAlex API key now required** for cursor pagination — fresh data fetches will fail with HTTP 401 without one (see Configuration tips above).
- The `>30` authors filter is heuristic; some legitimate large-team papers may be removed.
- Output depends on OpenAlex index state at fetch time; reruns at later dates may differ unless cache is reused.
- There is no formal automated test suite; validation is done via representative single and batch runs.
- `analyze_corpus.py` requires `pandas`, which is not currently listed in `pyproject.toml` and must be installed separately if using `pip install -e .` without an extra flag.
- `--from-csv` must be run from the per-journal subdirectory (or the CSV must exist in the current working directory); running from the repo root without the CSV present falls through to the full pipeline.
