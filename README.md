# raindrop-manager

A single-file command-line tool that curates a [Raindrop.io](https://raindrop.io) bookmark
collection with an LLM. It fetches your bookmarks, sends them in batches to an
OpenAI-compatible chat endpoint, and writes the model's suggested **tags** and **collection**
back to each bookmark. It also finds and removes exact URL duplicates.

The whole app is `src/curate.py` — no server, no web UI, no build step, and no third-party
runtime dependencies (HTTP is done with the standard library's `urllib`).

## Install with uv

[uv](https://docs.astral.sh/uv/) is the recommended way to install and run the tool.

### Install as a command (`uv tool`)

Install the `curate` command onto your PATH, isolated in its own environment:

```bash
uv tool install .
# or straight from GitHub:
uv tool install git+https://github.com/cervantesvive/raindrop-manager

curate --help
curate status
```

Upgrade or remove later with:

```bash
uv tool upgrade raindrop-manager
uv tool uninstall raindrop-manager
```

### Run without installing (`uv run`)

The script carries [PEP 723](https://peps.python.org/pep-0723/) inline metadata, so uv can run
it directly — it provisions a matching Python automatically and needs no virtualenv:

```bash
uv run src/curate.py status
uv run src/curate.py full --dry-run
```

### Develop against a local checkout

```bash
uv sync                     # create .venv from pyproject.toml
uv run curate status        # run the installed entry point
```

Plain `python src/curate.py <command>` still works too — there are no dependencies to install.

### Tests

The test suite is stdlib-only (`unittest`) and mocks the network, so it needs no tokens and no
extra dependencies:

```bash
python -m unittest discover -s tests
# or:
uv run python -m unittest discover -s tests
```

It covers the failure modes — HTTP/network errors, malformed LLM responses, per-item write
resilience, and state-file robustness.

## Configuration

Set these environment variables:

| Variable          | Required                | Default                             |
| ----------------- | ----------------------- | ----------------------------------- |
| `RAINDROP_TOKEN`  | yes                     | —                                   |
| `OPENAI_API_KEY`  | for `full`/`incremental`| —                                   |
| `OPENAI_BASE_URL` | no                      | `https://opencode.ai/zen/go/v1`     |
| `CURATE_MODEL`    | no                      | `deepseek-v4-pro`                   |
| `CURATOR_STATE`   | no                      | `.curator_state.json` (see below)   |

```bash
export RAINDROP_TOKEN=...
export OPENAI_API_KEY=...
```

`status` and `dedupe` do not call the LLM, so they only need `RAINDROP_TOKEN`.

## Commands

```bash
curate full                  # curate reprocess-tagged bookmarks (or all with --all)
curate full --all --dry-run  # preview what would change for every bookmark
curate incremental           # curate bookmarks changed since the last run
curate dedupe                # report duplicate URLs (no writes)
curate dedupe --apply        # delete older duplicates, keep newest
curate status                # show last-run timestamps and LLM config
```

Flags:

- `full` / `incremental`: `--all` (curate everything, not just `reprocess`-tagged) and
  `--dry-run` (print planned changes, no API writes).
- `dedupe`: `--apply` (actually delete; without it, dedupe only reports).

## Tags that control behavior

- `reprocess` — signals "curate this bookmark"; dropped implicitly once curated.
- `final` — bookmarks with this tag are never fetched or modified.

## State file

`.curator_state.json` records `last_full` / `last_incremental` timestamps so `incremental`
knows its cutoff. It lives at the repo root when you run from a source checkout, and at
`~/.curator_state.json` when the tool is installed. Set `CURATOR_STATE` to override the path.
