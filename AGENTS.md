# AGENTS.md

## Purpose
- Generate journal-level and all-journals infographic artifacts from OpenAlex data with reproducible layout and file naming.
- Keep data-fetch, aggregation, and rendering behavior stable unless explicitly changing methodology.

## Architecture at a glance
- Single-journal pipeline is `make_journal_infographic.py` with 4 stages: `pick_journal` -> `fetch_works` -> `aggregate` -> `render_infographic`.
- Meta-runner is `run_all_journals.py`; it executes the single-journal script per venue, then builds a bound volume with cover + TOC + journal pages (`merge_pdfs`) and writes `infographics/INDEX.md`.
- Asset lookup is intentional: `_find_asset()` prefers current working directory, then script directory, so `run_all_journals.py` can run each journal inside its own subfolder while still sharing root assets.
- Data boundary: input metadata in `venues_v2.json`, exclusion list in `bad_works.txt`, fetched shards in `works_cache_v2/<source_id>.jsonl`.

## Critical workflows
- Install deps from `pyproject.toml` (Python `>=3.11`): `matplotlib`, `requests`, `pypdf`, `numpy`, `seaborn`.
- Single journal (interactive or explicit): run `python3 make_journal_infographic.py --journal TEVC`.
- Fast visual iteration: use `--from-csv` to skip network + aggregation and re-render from existing `*_top20_authors_*.csv`.
- Full batch run: `python3 run_all_journals.py [--workers N] [--only ...] [--refresh] [--from-csv] [--fail-fast] [--venues PATH]`.
- Debug failures from per-journal `infographics/<slug>/run.log`; batch status is summarized in `infographics/INDEX.md`.

## Project-specific conventions
- Slug naming must stay aligned between scripts (`slugify()` in `run_all_journals.py` and default `slug` logic in `make_journal_infographic.py`); mismatches break skip/re-render detection.
- `aggregate()` excludes works listed in `bad_works.txt` and any record with more than 30 authors (masthead/front-matter filtering).
- Ranking is dense rank with top-20 cutoff and tie-extension; if ties explode (`>30`), logic falls back to strict first 20.
- Output contract per journal directory: `<slug>_top20_authors_<start>_<end>.csv`, `<slug>_infographic.pdf`, `<slug>_infographic.png`, `works_cache_v2/`, `run.log`.
- Batch merge totals depend on `run.log` markers parsed by `_paper_count_from_log()` in `run_all_journals.py` (e.g., `[aggregate] N papers kept` and `[csv] Loaded ... total≈N`); keep these log strings stable if refactoring pipeline status output.
- Design tokens (fonts/colors/thresholds) are duplicated across both scripts; update both when changing typography or palette.

## Integrations and external dependencies
- OpenAlex API endpoint is `https://api.openalex.org/works` with cursor pagination and `select=id,publication_year,type,authorships`.
- Requests include `OPENALEX_MAILTO` for polite-pool access; keep this field valid when adapting ownership.
- PDF merge/link behavior depends on `pypdf` APIs (`PdfWriter`, `Link`, `RectangleObject`); TOC hyperlink failures are intentionally non-fatal.
- Cover/TOC page rendering in the merged volume depends on matplotlib PDF backends (`PdfPages`) in `run_all_journals.py`.
- Font files in `fonts/` are runtime assets; if missing, run `download_fonts.sh` (fallback to matplotlib defaults is allowed but changes visual fidelity).

## Safe-change rules for agents
- Preserve CLI flags and semantics in both entry points (`make_journal_infographic.py`, `run_all_journals.py`).
- Do not change filtering/ranking methodology silently; if changed, update `README.md` and inline method text in infographic footer.
- Keep per-journal execution model (`cwd=workdir` in `run_one`) intact; this is how caches and outputs remain isolated.
- There is no formal test suite in repo; validate by running one single-journal command and one small batch (`--only`) command, then inspect generated files/logs.

