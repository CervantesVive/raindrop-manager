# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project overview

`raindrop-manager` is a single-file command-line tool that curates a [Raindrop.io](https://raindrop.io)
bookmark collection with an LLM. It fetches your bookmarks, sends them in batches to an
OpenAI-compatible chat endpoint, and writes the model's suggested **tags** and **collection**
back to each bookmark. It also finds and removes exact URL duplicates. The whole app is
`src/curate.py` — there is no server, no web UI, and no build step.

## Repository layout

```
CLAUDE.md              this file
README.md              user-facing install/usage docs (uv-focused)
pyproject.toml         packaging: hatchling build + `curate` entry point (installable via uv)
.gitignore             ignores .curator_state.json and build artifacts
src/curate.py          the entire application (CLI + API clients + LLM batching)
.curator_state.json    generated on first run; holds last-run timestamps
```

- `src/curate.py` is the only source file. If you add features, they almost certainly belong here.
- `.curator_state.json` is created/updated at runtime. It is not source — it's git-ignored local state.
- Stdlib-only `unittest` suite under `tests/`; no `requirements.txt`, no CI.

## Runtime & dependencies

- **Python 3** (developed against 3.11; `requires-python = ">=3.9"`; uses no version-specific features).
- **Standard library only** — HTTP is done with `urllib.request`, not `requests`. Do not add
  third-party dependencies without a strong reason; keeping it dependency-free is a design goal.
  If you ever do add one, list it in both `pyproject.toml` `[project].dependencies` and the
  PEP 723 `# /// script` block at the top of `src/curate.py`.
- No install step is strictly required: `python src/curate.py <command>` still works.

## Packaging & install (uv)

The tool is packaged so it installs via [uv](https://docs.astral.sh/uv/):

- `pyproject.toml` uses the **hatchling** backend. `src/curate.py` is a single top-level module;
  `[tool.hatch.build.targets.wheel]` sets `only-include = ["src/curate.py"]` + `sources = ["src"]`
  so it installs as the importable module `curate`.
- `[project.scripts]` maps `curate = "curate:main"`, so installing exposes a `curate` command.
- `src/curate.py` also carries a PEP 723 `# /// script` header, so `uv run src/curate.py ...`
  works without any install.

```bash
uv tool install .          # install the `curate` command onto PATH
uv run src/curate.py full  # run from a checkout, no install
uv build                   # build wheel + sdist into dist/
```

When editing packaging: keep the module top-level (don't move `curate.py` into a package dir
without updating `sources`/entry point), and keep the `curate:main` entry point valid — `main()`
must stay the module-level CLI entry.

## Running the curator

```bash
# Environment variables
export RAINDROP_TOKEN=...           # required: Raindrop.io API token
export OPENAI_API_KEY=...           # required for curation (full/incremental); unused by dedupe/status
export OPENAI_BASE_URL=...          # optional: defaults to https://opencode.ai/zen/go/v1
export CURATE_MODEL=...             # optional: defaults to deepseek-v4-pro
export CURATOR_STATE=...            # optional: override the state file path

# Commands (installed: `curate ...`; from a checkout: `uv run src/curate.py ...`)
curate full                  # curate reprocess-tagged bookmarks (or all with --all)
curate full --all --dry-run  # preview what would change for every bookmark
curate incremental           # curate bookmarks changed since last run
curate dedupe                # report duplicate URLs (no writes)
curate dedupe --apply        # delete older duplicates, keep newest
curate status                # show last run timestamps and LLM config
```

Flags:
- `full` / `incremental`: `--all` (curate everything, not just `reprocess`-tagged) and
  `--dry-run` (print planned changes, no API writes).
- `dedupe`: `--apply` (actually delete; without it, dedupe only reports).

`status` and `dedupe` do not call the LLM, so they only need `RAINDROP_TOKEN`.

## Architecture / data flow

The `full` and `incremental` flows are:

1. **Fetch** — paginate Raindrop's `/raindrops/0` endpoint (collection `0` = all bookmarks),
   skipping any item tagged `final`. Also fetch `/collections` to map collection id → title.
2. **Select targets** — `full` curates only `reprocess`-tagged items by default (use `--all`
   for everything); `incremental` curates items whose `lastUpdate` is newer than the last run.
3. **Batch** — group bookmarks into chunks of 20 (`BATCH_SIZE`) and send each batch to the
   OpenAI-compatible `/chat/completions` endpoint with `TAG_PROMPT`.
4. **LLM response** — the model returns a JSON array of `{id, tags[], collection}`; markdown
   code fences are stripped before `json.loads`.
5. **Write back** — `PUT /raindrops/{id}` with the new `tags` and, if the collection name
   resolves to a known id, the new `collection`.
6. **State** — `.curator_state.json` records `last_full` / `last_incremental` ISO timestamps
   (UTC) so `incremental` knows its cutoff.

### Internal structure of `src/curate.py`

The file is organized into banner-delimited sections (`# ── name ──`):

- **config** — env vars and constants (`BATCH_SIZE`, `PER_PAGE`, `SKIP_TAGS`, `CURATE_TAG`, ...).
- **state** — `load_state` / `save_state` for `.curator_state.json`.
- **http helpers** — `raindrop(path, method, body)` and `llm_tag(messages)`; both wrap
  `urllib.request`, set auth headers, and print HTTP errors to stderr before re-raising.
- **raindrop data** — `fetch_all`, `fetch_changed`, `fetch_collections`, `update_bookmark`.
- **LLM batch** — `TAG_PROMPT` and `batch_curate`, a generator yielding one suggestion dict
  per bookmark.
- **commands** — `_check_env` guard plus `cmd_full`, `cmd_incremental`, `cmd_dedupe`, `cmd_status`.
- **main** — argparse wiring; each subparser sets `func` to its `cmd_*` handler.

### Tag behavior

- `reprocess` — signals "curate this bookmark". It is dropped implicitly: the curated tag list
  written back is the LLM's suggestion, which excludes `reprocess`/`final`. There is no explicit
  "remove reprocess" API call.
- `final` — bookmarks with this tag are never fetched or modified (`SKIP_TAGS`).

### Key constants (top of file)

- `BATCH_SIZE = 20` — bookmarks per LLM call.
- `PER_PAGE = 50` — Raindrop API page size (their max).
- Rate limiting: `0.3s` sleep between Raindrop pages, `1s` between LLM batches.

## Conventions

When editing `src/curate.py`, match the existing style:

- Keep the `# ── section ──` banner comments and add to the right section.
- Every function has a one-line docstring; the module has a usage docstring at the top —
  update it (and this file) when commands, flags, or env vars change.
- Guard required env vars with `_check_env(...)` at the start of each command handler.
- Print progress to stdout, errors to stderr; exit non-zero via `sys.exit(1)` on missing config.
- Preserve the courtesy `time.sleep(...)` rate limits when adding API calls.
- LLM output is untrusted text: keep tolerating markdown-fenced JSON as `llm_tag` does, validate
  its shape (a JSON array), and filter each suggestion through `_valid_entry` before writing.
- **Error handling.** API/network failures raise `CurateError` (with a `.status` HTTP code when
  applicable) carrying an actionable, user-facing message; `main()` catches it, prints `Error: …`,
  and exits 1 — never let a bare traceback escape. Malformed LLM replies raise `LLMResponseError`,
  which `batch_curate` catches per-batch so one bad batch doesn't kill the run. Item-level write
  failures (400/404) are skipped in `_apply_entry`; systemic ones (auth/rate/network) re-raise.
  Add new HTTP status hints in `_http_hint`.

## Tests

```bash
python -m unittest discover -s tests      # or: uv run python -m unittest discover -s tests
```

`tests/test_curate.py` is stdlib-only (`unittest` + `unittest.mock`) — it inserts `src/` on
`sys.path`, mocks `urllib.request.urlopen`, and never hits the network. It covers the failure
modes: HTTP/network errors, malformed LLM output, per-item write resilience, and state-file
robustness. Run it before committing changes to `src/curate.py`.

## Gotchas for editors

- **Collection matching is by exact name.** `cmd_full`/`cmd_incremental` map the LLM's
  collection *name* to an id via `fetch_collections`. If the name is unknown (e.g. the prompt's
  fallback `"Unsorted"`, which is not a real user collection), `collection_id` is `None` and the
  collection is silently left unchanged — only tags update.
- **`incremental` requires a prior run.** `_incremental_cutoff` takes `max(last_full,
  last_incremental)` and exits with an error if neither exists — run `full` first. Using `max`
  (not first-truthy `or`) means the cutoff advances across repeated incremental runs instead of
  being pinned to the last full run.
- **Timestamp comparison is string-based.** `fetch_changed` compares `lastUpdate` as ISO strings;
  this only works because ISO-8601 is lexicographically sortable. Keep that format if you touch it.
- **Tests mock the network.** The `unittest` suite never makes real API calls; still verify
  behavioral changes against a real `RAINDROP_TOKEN` with `--dry-run` (for `full`/`incremental`)
  or without `--apply` (for `dedupe`) before doing real writes.
