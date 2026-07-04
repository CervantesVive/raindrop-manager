# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Running the curator

```bash
# Required env vars
export RAINDROP_TOKEN=...
export OPENAI_API_KEY=...         # optional: defaults to opencode.ai key
export OPENAI_BASE_URL=...        # optional: defaults to https://opencode.ai/zen/go/v1
export CURATE_MODEL=...           # optional: defaults to deepseek-v4-pro

# Commands
python src/curate.py full                  # curate reprocess-tagged bookmarks (or all with --all)
python src/curate.py full --all --dry-run  # preview what would change
python src/curate.py incremental           # curate changed bookmarks since last run
python src/curate.py dedupe                # report duplicate URLs
python src/curate.py dedupe --apply        # actually delete older duplicates
python src/curate.py status                # show last run timestamps and config
```

No dependencies beyond the Python standard library.

## Architecture

Everything lives in `src/curate.py`. The flow:

1. **Fetch** — paginate Raindrop.io's `/raindrops/0` endpoint (collection 0 = all bookmarks), skip items tagged `final`
2. **Batch** — group bookmarks into chunks of 20 (`BATCH_SIZE`) and send to an OpenAI-compatible chat completions endpoint
3. **LLM response** — model returns a JSON array with `{id, tags[], collection}` per bookmark; markdown fences are stripped before parsing
4. **Write back** — `PUT /raindrops/{id}` with new tags and collection; removes `reprocess` tag in the process
5. **State** — `.curator_state.json` in repo root tracks `last_full` and `last_incremental` ISO timestamps for incremental runs

### Tag behavior
- `reprocess` — signals "curate this bookmark"; removed after processing
- `final` — bookmark is never fetched or modified

### Key constants (top of file)
- `BATCH_SIZE = 20` — bookmarks per LLM call
- `PER_PAGE = 50` — Raindrop API page size (their max)
- Rate limiting: 0.3s sleep between Raindrop pages, 1s between LLM batches
