# Hall of Fame: Journal Author Infographics

Generate publication-ready infographics from OpenAlex data that show the top authors per year for a journal, then optionally combine many journals into a single bound PDF volume.

This repository includes both the pipeline code and generated outputs under `infographics/`.

The recent PDF can be accessed from [HERE](infographics/all_journals_infographic.pdf).

## Example outputs (already committed)

- Full multi-journal volume: `infographics/all_journals_infographic.pdf`
- Per-journal status/index: `infographics/INDEX.md`
- Single journal example: `infographics/evolutionary_computation/evolutionary_computation_infographic.pdf`

## What this project does

- Runs a 4-stage single-journal pipeline: pick venue -> fetch works -> aggregate top authors -> render infographic.
- Runs a batch pipeline over all venues in `venues_v2.json` and merges pages into one PDF with cover, TOC, and summary.
- Caches raw OpenAlex responses as JSONL for repeatable reruns.
- Produces deterministic output naming and slug behaviour across scripts.

## Repository layout

```text
hall-of-fame/
├── make_journal_infographic.py     # Single-journal pipeline
├── run_all_journals.py             # Batch runner + merged volume builder
├── venues_v2.json                  # Venue metadata (OpenAlex source IDs)
├── bad_works.txt                   # Known records to exclude
├── fonts/                          # Bundled fonts used in rendering
├── download_fonts.sh               # Re-download fonts if needed
├── infographics/                   # Generated outputs (committed in this repo)
└── README.md
```

## Requirements

- Python `>=3.11`
- Dependencies: `matplotlib`, `requests`, `pypdf`, `numpy`, `seaborn`

Install with pip:

```bash
python3 -m pip install -e .
```

Or without editable mode:

```bash
python3 -m pip install matplotlib requests pypdf numpy seaborn
```

## Quick start

Single journal:

```bash
python3 make_journal_infographic.py
python3 make_journal_infographic.py --journal "Evolutionary Computation"
python3 make_journal_infographic.py --journal "Evolutionary Computation" --start 2020 --end 2024
```

Batch run (all venues in `venues_v2.json`):

```bash
python3 run_all_journals.py
python3 run_all_journals.py --only Haptics Evolutionary --workers 2
python3 run_all_journals.py --refresh --only Haptics --workers 1
```

Fast re-render from existing CSVs (skip network+aggregation when CSV is present):

```bash
python3 make_journal_infographic.py --journal "Evolutionary Computation" --from-csv
python3 run_all_journals.py --from-csv
```

## CLI reference

### `make_journal_infographic.py`

| Flag | Description |
|---|---|
| `--venues PATH` | Path to venues metadata JSON (default resolves to `venues_v2.json`) |
| `--journal STR` | Journal name substring (for example `Evolutionary Computation`) |
| `--source-id STR` | OpenAlex source ID (for example `S93787993`) |
| `--name STR` | Optional display name when using `--source-id` |
| `--start YEAR` | Start year, inclusive (default: `2016`) |
| `--end YEAR` | End year, inclusive (default: `2025`) |
| `--hyperprolific-multiplier INT` | Multiplier over 10 papers/year for hot-zone coloring (default: `2`) |
| `--refresh` | Force re-download even when cache exists |
| `--from-csv` | Re-render from `<slug>_top20_authors_<start>_<end>.csv` if present |
| `--out STR` | Output stem (default derived from slug) |

### `run_all_journals.py`

| Flag | Description |
|---|---|
| `--venues PATH` | Path to venues metadata JSON |
| `--start YEAR` | Start year, inclusive (default: `2016`) |
| `--end YEAR` | End year, inclusive (default: `2025`) |
| `--workers INT` | Parallel workers for journal runs (default: `2`) |
| `--hyperprolific-multiplier INT` | Same threshold logic used in individual rendering (default: `2`) |
| `--refresh` | Rebuild even when journal PDF already exists |
| `--from-csv` | Re-render journals from existing CSVs when available |
| `--fail-fast` | Stop immediately on the first journal failure |
| `--only [STR ...]` | Restrict run to journals matching any provided substring |

## Output contract

Per journal (`infographics/<slug>/` in batch mode):

- `<slug>_top20_authors_<start>_<end>.csv`
- `<slug>_infographic.pdf`
- `<slug>_infographic.png`
- `works_cache_v2/<source_id>.jsonl`
- `run.log`

Batch output (`infographics/`):

- `all_journals_infographic.pdf` (cover + TOC + summary + journal pages)
- `INDEX.md` (status table and relative PDF paths)

## Methodology (important)

- Data source: OpenAlex `works` endpoint with `type:article` and cursor pagination.
- Input fields fetched: `id`, `publication_year`, `type`, `authorships`.
- Works are excluded if either:
  - Work ID appears in `bad_works.txt`, or
  - Authorship list has more than 30 authors (masthead/front-matter heuristic).
- Ranking is dense per year with top-20 cutoff plus tie extension.
- If tie extension would exceed 30 rows for a year, fallback is strict first 20.

## Reproducibility notes

- Cache files in `works_cache_v2/` are the reproducibility boundary for fetched data.
- Venue slug logic is shared across both scripts; keep it aligned when refactoring.
- `run_all_journals.py` parses specific `run.log` markers to compute paper totals in merged outputs; preserve those log strings if changing pipeline logs.
- Typography/palette design tokens are duplicated across scripts; update both files together if you change style.

## Using journals not listed in `venues_v2.json`

1. Query OpenAlex sources, for example:
   - <https://api.openalex.org/sources?search=YOUR+JOURNAL+NAME>
2. Copy the source ID (`S...`).
3. Run:

```bash
python3 make_journal_infographic.py --source-id S1234567 --name "Your Journal"
```

## Configuration tips

- Update `OPENALEX_MAILTO` in `make_journal_infographic.py` to your own email for OpenAlex polite-pool requests.
- If font files are missing, run:

```bash
bash download_fonts.sh
```

## Known limitations

- The `>30` authors filter is heuristic; some legitimate large-team papers may be removed.
- Output depends on OpenAlex index state at fetch time; reruns at later dates may differ unless cache is reused.
- There is no formal automated test suite in this repository; validation is currently done via representative single and batch runs.
