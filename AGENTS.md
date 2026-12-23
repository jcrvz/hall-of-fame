# AGENTS.md

## Purpose

Generate journal-level and all-journals infographic artifacts from OpenAlex data with reproducible layout and file naming. Keep data-fetch, aggregation, and rendering behaviour stable unless explicitly changing methodology.

## Architecture at a glance

- **Single-journal pipeline:** `make_journal_infographic.py` — stages: `pick_journal` → `fetch_works` → `aggregate` (per-year CSV) → `build_decade_table` (whole-window JSON) → `render_infographic`.
- **Meta-runner:** `run_all_journals.py` — executes the single-journal script per venue in parallel, then builds a bound volume with cover + TOC + journal pages (`merge_pdfs`) and writes `infographics/INDEX.md`.
- **Corpus analysis:** `analyze_corpus.py` — reads all per-journal ranking CSVs, assembles a tidy pandas DataFrame, prints summary statistics, and renders a 3-panel publication-quality figure.
- **Asset lookup:** `_find_asset()` in `make_journal_infographic.py` prefers cwd over script directory, so `run_all_journals.py` can run each journal inside its own subfolder while sharing root assets.
- **Data boundary:** input metadata in `venues_v2.json` (CS corpus) or `venues_v3.json` (CI corpus); exclusion list in `bad_works.txt`; fetched shards in `works_cache_v2/<source_id>.jsonl`.

## Critical workflows

- Install deps from `pyproject.toml` (Python `>=3.11`): `matplotlib`, `requests`, `pypdf`, `numpy`, `seaborn`. `analyze_corpus.py` additionally requires `pandas` (not yet in `pyproject.toml` — install manually).
- Single journal (interactive or explicit): `python3 make_journal_infographic.py --journal TEVC`.
- Fast visual iteration: use `--from-csv` to skip network + aggregation and re-render from an existing `*_top20_authors_*.csv`.
- Full CS batch run: `python3 run_all_journals.py [--workers N] [--only ...] [--refresh] [--from-csv] [--fail-fast]`.
- Full CI batch run: `python3 run_all_journals.py --venues venues_v3.json`.
- Corpus analysis: `python3 analyze_corpus.py [--venues venues_v3.json] [--multiplier 3]`.
- Debug failures from per-journal `infographics/<slug>/run.log`; batch status is summarised in `infographics/INDEX.md`.

## Project-specific conventions

- **Slug naming** must stay aligned between `make_journal_infographic.py` and `run_all_journals.py`; mismatches break skip/re-render detection. Both share the same `slugify()` logic and collision-resolution via `build_slug_map()`.
- **Filtering:** `aggregate()` drops works listed in `bad_works.txt` and any record with more than 30 authors (masthead/front-matter heuristic).
- **Page ranking:** `build_decade_table()` takes the top 20 over the whole window, ties by name, strict cut. This is what the page shows; it is not the CSV ranking.
- **CSV ranking:** dense rank per year with top-20 cutoff and tie-extension; if ties explode (>30 rows), falls back to strict first 20.
- **Thresholds:** `HUMAN_THRESHOLD = 10` papers/year (hard-coded; red bars at or above it); `HYPERPROLIFIC_THRESHOLD` defaults to `2 × HUMAN_THRESHOLD` at runtime (via `--hyperprolific-multiplier`, default `2`). Note: the module-level constant in `run_all_journals.py` initialises to `3 × HUMAN_THRESHOLD` as a placeholder; `main()` always overrides it before use.
- **Output contract per journal directory:** `<slug>_top20_authors_<start>_<end>.csv`, `<slug>_decade_<start>_<end>.json`, `<slug>_infographic.pdf`, `<slug>_infographic.png`, `works_cache_v2/`, `run.log`.
- **Batch merge totals** depend on `run.log` markers parsed by `_paper_count_from_log()` (e.g. `[aggregate] N papers kept` and `[csv] Loaded ... total≈N`); preserve these log strings if refactoring pipeline status output.
- **Design:** white page, Source Serif 4 only, grey bars, red reserved for the threshold, headline states the finding. No tiles, tinted backgrounds or accent colours.
- **Design tokens** (fonts/colours/page size/thresholds) are duplicated across `make_journal_infographic.py` and `run_all_journals.py`; update both when changing typography or palette.

## Venue files

| File | Corpus | Description |
|---|---|---|
| `venues_v2.json` | Computer Science | Core IEEE Transactions and leading ACM/publisher CS journals |
| `venues_v3.json` | Computational Intelligence | EC, fuzzy, neural networks, swarm intelligence, soft computing |

Helper scripts (`_fetch_ci_venues.py`, `_search_ci_names.py`, `_search_ci_more.py`) were used to discover and verify OpenAlex IDs for the CI corpus; they are not part of the runtime pipeline.

## Integrations and external dependencies

- **OpenAlex API:** `https://api.openalex.org/works` with cursor pagination and `select=id,publication_year,type,authorships`. Requests include the `OPENALEX_MAILTO` environment variable if set; never hard-code an address.
- **⚠️ OpenAlex API key required (as of late 2026):** cursor pagination past the first page now returns HTTP 401 without a free API key. Register at <https://openalex.org/> and add `api_key` to the params dict in `fetch_works()` in `make_journal_infographic.py`. Existing `works_cache_v2/` caches bypass this entirely.
- **PDF merge/link:** depends on `pypdf` APIs (`PdfWriter`, `Link`, `RectangleObject`); TOC hyperlink failures are intentionally non-fatal.
- **Cover/TOC rendering:** uses matplotlib PDF backends (`PdfPages`) in `run_all_journals.py`.
- **Font files** in `fonts/` are runtime assets; if missing, run `download_fonts.sh` (fallback to matplotlib defaults changes visual fidelity).
- **Corpus analysis:** requires `pandas` in addition to the standard dependencies.

## Safe-change rules for agents

- Preserve CLI flags and semantics in both entry points (`make_journal_infographic.py`, `run_all_journals.py`) and in `analyze_corpus.py`.
- `--from-csv` reuses the decade JSON if present. Delete the JSON (or run without the flag) after changing a cache.
- Do not change filtering/ranking methodology silently; if changed, update `README.md` and the inline method text in the infographic footer.
- Keep per-journal execution model (`cwd=workdir` in `run_one`) intact; this is how caches and outputs remain isolated.
- If adding `pandas` to `pyproject.toml`, bump the version and update this file and `README.md`.
- There is no formal test suite; validate by running one single-journal command and one small batch (`--only`) command, then inspect generated files/logs.
