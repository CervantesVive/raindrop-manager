#!/usr/bin/env python3
# /// script
# requires-python = ">=3.9"
# dependencies = []
# ///
"""Raindrop.io AI curator — tag and categorize bookmarks via LLM.

Usage (installed via uv — `uv tool install .` gives a `curate` command):
  curate full          — all bookmarks
  curate incremental   — changed since last full run
  curate dedupe        — find exact URL dupes
  curate status        — show state

Usage (from a source checkout, no install):
  uv run src/curate.py full
  python src/curate.py full

Env:
  RAINDROP_TOKEN               required
  OPENAI_API_KEY               default LLM key
  OPENAI_BASE_URL              default https://opencode.ai/zen/go/v1
  CURATE_MODEL                 default deepseek-v4-pro
  CURATOR_STATE                override the state file path

Tags that control behavior:
  reprocess   — curate me (removed after processing)
  final       — skip forever, never modify

State file:  .curator_state.json  (repo root in a checkout, else ~/.curator_state.json;
             override with CURATOR_STATE)
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

# ── config ────────────────────────────────────────────────────────────────────

def _default_state_path():
    """Resolve the state file: env override, repo root in a checkout, else home dir."""
    override = os.environ.get("CURATOR_STATE")
    if override:
        return os.path.expanduser(override)
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if os.path.isdir(os.path.join(repo_root, ".git")):
        return os.path.join(repo_root, ".curator_state.json")
    return os.path.join(os.path.expanduser("~"), ".curator_state.json")


STATE_PATH = _default_state_path()

RAINDROP_BASE = "https://api.raindrop.io/rest/v1"
RAINDROP_TOKEN = os.environ.get("RAINDROP_TOKEN", "")

OPENAI_KEY = os.environ.get("OPENAI_API_KEY", "")
OPENAI_BASE = os.environ.get("OPENAI_BASE_URL", "https://opencode.ai/zen/go/v1")
OPENAI_MODEL = os.environ.get("CURATE_MODEL", "deepseek-v4-pro")

SKIP_TAGS = {"final"}
CURATE_TAG = "reprocess"
PER_PAGE = 50  # Raindrop max
BATCH_SIZE = 20  # bookmarks per LLM call


# ── errors ────────────────────────────────────────────────────────────────────

class CurateError(Exception):
    """Fatal, user-facing error with an actionable message; caught in main().

    `status` carries the HTTP status code when the error came from an API, so
    callers can distinguish item-level failures (e.g. 404) from systemic ones.
    """

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class LLMResponseError(Exception):
    """The LLM replied but its content wasn't the JSON array we expected.

    Non-fatal: a single bad batch is skipped so the rest of the run proceeds.
    """


def _http_hint(service, code, detail, token_var):
    """Translate an HTTP status into an actionable one-liner for the user."""
    hints = {
        400: f"{service} rejected the request (400 Bad Request).",
        401: f"{service} rejected the request (401 Unauthorized). Check that {token_var} is set and valid.",
        403: f"{service} denied the request (403 Forbidden). Check {token_var}'s permissions.",
        404: f"{service} resource not found (404).",
        429: f"{service} rate limit hit (429). Wait a bit and try again.",
    }
    base = hints.get(code, f"{service} API error {code}.")
    detail = (detail or "").strip()
    return f"{base}\n  Response: {detail[:500]}" if detail else base


# ── state ─────────────────────────────────────────────────────────────────────

def load_state():
    try:
        with open(STATE_PATH) as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"last_full": None, "last_incremental": None}
    if not isinstance(data, dict):
        print(f"State file {STATE_PATH} is malformed (not an object); ignoring it.", file=sys.stderr)
        return {"last_full": None, "last_incremental": None}
    return data


def save_state(state):
    try:
        with open(STATE_PATH, "w") as f:
            json.dump(state, f, indent=2)
    except OSError as e:
        raise CurateError(f"Could not write state file {STATE_PATH}: {e}. "
                          "Set CURATOR_STATE to a writable path.")


# ── http helpers ──────────────────────────────────────────────────────────────

def raindrop(path, method="GET", body=None):
    """Call Raindrop API, return parsed JSON."""
    url = f"{RAINDROP_BASE}{path}"
    data = json.dumps(body).encode() if body else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {RAINDROP_TOKEN}")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")
        raise CurateError(_http_hint("Raindrop", e.code, detail, "RAINDROP_TOKEN"), status=e.code)
    except urllib.error.URLError as e:
        raise CurateError(f"Could not reach the Raindrop API at {RAINDROP_BASE}: {e.reason}. "
                          "Check your network connection.")


def llm_tag(messages):
    """Call OpenAI-compatible chat completions, return parsed JSON response."""
    url = f"{OPENAI_BASE}/chat/completions"
    body = {"model": OPENAI_MODEL, "messages": messages, "temperature": 0.3}
    data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Authorization", f"Bearer {OPENAI_KEY}")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req) as resp:
            result = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")
        raise CurateError(_http_hint("LLM", e.code, detail, "OPENAI_API_KEY"), status=e.code)
    except urllib.error.URLError as e:
        raise CurateError(f"Could not reach the LLM API at {OPENAI_BASE}: {e.reason}. "
                          "Check your network connection or OPENAI_BASE_URL.")

    # response body is untrusted — validate its shape before use
    try:
        raw = result["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise LLMResponseError(f"unexpected response shape: {json.dumps(result)[:200]}")
    # tolerate markdown fences
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[1] if "\n" in raw else raw[3:]
        if raw.endswith("```"):
            raw = raw[:-3].strip()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as e:
        raise LLMResponseError(f"content was not valid JSON: {e}")
    if not isinstance(parsed, list):
        raise LLMResponseError(f"expected a JSON array, got {type(parsed).__name__}")
    return parsed


# ── raindrop data ─────────────────────────────────────────────────────────────

def fetch_all():
    """Yield every bookmark in the account, skipping 'final' tagged items."""
    page = 0
    while True:
        resp = raindrop(f"/raindrops/0?perpage={PER_PAGE}&page={page}")
        items = resp.get("items", [])
        if not items:
            break
        for item in items:
            tags = set(item.get("tags", []))
            if SKIP_TAGS & tags:
                continue
            yield item
        if len(items) < PER_PAGE:
            break
        page += 1
        time.sleep(0.3)  # rate limit courtesy


def fetch_changed(since_ts):
    """Yield bookmarks created/updated since the given ISO timestamp."""
    cutoff = since_ts[:19] if since_ts else "1970-01-01T00:00:00"
    for item in fetch_all():
        if item.get("lastUpdate", "") >= cutoff:
            yield item


def fetch_collections():
    """Return {id: title} map for all collections."""
    resp = raindrop("/collections")
    return {c["_id"]: c["title"] for c in resp.get("items", [])}


def update_bookmark(item_id, tags=None, collection_id=None):
    """Write tags and/or collection back to a bookmark."""
    body = {}
    if tags is not None:
        body["tags"] = tags
    if collection_id is not None:
        body["collection"] = {"$id": collection_id}
    if body:
        raindrop(f"/raindrops/{item_id}", method="PUT", body=body)


# ── LLM batch ─────────────────────────────────────────────────────────────────

TAG_PROMPT = """You are a bookmark curator. For each bookmark below, suggest tags and a collection.

Available collections: {collections}

Rules:
- Suggest 2-5 lowercase tags (hyphenated multi-word ok, e.g. "machine-learning")
- Suggest ONE collection name from the available list (use "Unsorted" if unsure)
- If a "reprocess" tag exists, prioritize processing this bookmark
- If a "final" tag exists, the bookmark will NOT be sent to you — if you see one, skip it
- Never suggest the tags "reprocess" or "final"

Return ONLY a JSON array:
[{{"id": <bookmark _id>, "tags": ["tag1","tag2"], "collection": "Collection Name"}}, ...]

Bookmarks:
{bookmarks}"""


def _valid_entry(entry):
    """True if an LLM suggestion has the fields the writers require."""
    return isinstance(entry, dict) and "id" in entry and isinstance(entry.get("tags"), list)


def batch_curate(items, collections):
    """Send batches to LLM, yield validated {id, tags[], collection} for each bookmark.

    A batch whose reply can't be parsed (LLMResponseError) is skipped so the run
    continues; systemic failures (CurateError: auth, network, rate limit) propagate.
    """
    coll_list = ", ".join(collections.values())
    for i in range(0, len(items), BATCH_SIZE):
        batch = items[i : i + BATCH_SIZE]
        bookmarks_json = json.dumps([
            {"_id": b["_id"], "title": b.get("title", ""), "url": b.get("link", ""),
             "excerpt": (b.get("excerpt", "") or "")[:300], "tags": b.get("tags", [])}
            for b in batch
        ])
        prompt = TAG_PROMPT.format(collections=coll_list, bookmarks=bookmarks_json)
        messages = [{"role": "user", "content": prompt}]
        try:
            suggestions = llm_tag(messages)
        except LLMResponseError as e:
            print(f"  batch {i // BATCH_SIZE + 1} skipped (bad LLM reply): {e}", file=sys.stderr)
            time.sleep(1)
            continue
        for entry in suggestions:
            if not _valid_entry(entry):
                print(f"  skipping malformed suggestion: {entry!r}", file=sys.stderr)
                continue
            yield entry
        time.sleep(1)  # rate limit


# ── commands ──────────────────────────────────────────────────────────────────

def _check_env(*vars):
    """Exit if required env vars are missing."""
    missing = []
    if "RAINDROP_TOKEN" in vars and not RAINDROP_TOKEN:
        missing.append("RAINDROP_TOKEN")
    if "OPENAI_KEY" in vars and not OPENAI_KEY:
        missing.append("OPENAI_API_KEY")
    if missing:
        print(f"Missing env: {', '.join(missing)}", file=sys.stderr)
        sys.exit(1)


def _apply_entry(entry, collections, dry_run):
    """Apply one LLM suggestion to its bookmark; return True if written.

    Item-level API failures (bad or deleted id -> 400/404) are logged and skipped
    so one hallucinated id can't abort the run; systemic failures re-raise.
    """
    bid = entry["id"]
    tags = [t for t in entry["tags"] if t not in ("reprocess", "final")]
    collection_name = entry.get("collection", "")
    collection_id = next((cid for cid, cname in collections.items() if cname == collection_name), None)

    if dry_run:
        print(f"  [{bid}] tags={tags} collection={collection_name}")
        return False
    try:
        update_bookmark(bid, tags=tags, collection_id=collection_id)
    except CurateError as e:
        if e.status in (400, 404):
            print(f"  [{bid}] ✗ skipped ({e.status}): {e}", file=sys.stderr)
            return False
        raise
    print(f"  [{bid}] ✓ {', '.join(tags)}")
    return True


def cmd_full(args):
    _check_env("RAINDROP_TOKEN", "OPENAI_KEY")
    collections = fetch_collections()
    items = list(fetch_all())
    curate_targets = [i for i in items if CURATE_TAG in set(i.get("tags", []))]
    if curate_targets and not args.all:
        print(f"Found {len(curate_targets)} with '{CURATE_TAG}' tag, {len(items) - len(curate_targets)} others.")
        print("Curating only reprocess-tagged items. Use --all for everything.")
        targets = curate_targets
    else:
        targets = items

    print(f"Curating {len(targets)} bookmarks ({BATCH_SIZE} per batch)...")

    applied = 0
    for entry in batch_curate(targets, collections):
        # writing the LLM's tag list back implicitly drops the reprocess tag
        if _apply_entry(entry, collections, args.dry_run):
            applied += 1

    if not args.dry_run:
        state = load_state()
        state["last_full"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
        save_state(state)
    print(f"\nApplied: {applied}" + (" (dry-run)" if args.dry_run else ""))


def _incremental_cutoff(state):
    """Most recent run timestamp to use as the incremental cutoff (None if never run).

    Uses max(), not first-truthy: once a full run exists, later incremental runs
    must still advance the window from where the previous run left off. Safe as a
    string compare — timestamps are fixed-width UTC ISO, lexicographically ordered.
    """
    stamps = [t for t in (state.get("last_full"), state.get("last_incremental")) if t]
    return max(stamps) if stamps else None


def cmd_incremental(args):
    _check_env("RAINDROP_TOKEN", "OPENAI_KEY")
    state = load_state()
    last = _incremental_cutoff(state)
    if not last:
        print("No previous run found. Run 'full' first.", file=sys.stderr)
        sys.exit(1)

    collections = fetch_collections()
    items = list(fetch_changed(last))
    items = [i for i in items if CURATE_TAG in set(i.get("tags", [])) or args.all]
    if not items:
        print("Nothing new to curate.")
        return

    print(f"Curating {len(items)} changed bookmarks...")
    applied = 0
    for entry in batch_curate(items, collections):
        if _apply_entry(entry, collections, args.dry_run):
            applied += 1

    if not args.dry_run:
        state["last_incremental"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
        save_state(state)
    print(f"\nApplied: {applied}" + (" (dry-run)" if args.dry_run else ""))


def cmd_dedupe(args):
    """Find exact URL duplicates, report. --apply keeps newest, deletes older."""
    _check_env("RAINDROP_TOKEN")
    print("Scanning bookmarks...")
    seen = {}  # url -> [item]
    for item in fetch_all():
        url = item.get("link", "")
        if not url:
            continue
        seen.setdefault(url, []).append(item)

    dupes = {url: items for url, items in seen.items() if len(items) > 1}
    print(f"Found {len(dupes)} duplicate URLs ({sum(len(v)-1 for v in dupes.values())} extra copies).")

    for url, items in dupes.items():
        # keep newest, mark older for deletion
        items.sort(key=lambda i: i.get("lastUpdate", ""), reverse=True)
        keeper = items[0]
        print(f"\n  {url}")
        print(f"    keep: [{keeper['_id']}] {keeper.get('title','')[:60]}")
        for dup in items[1:]:
            print(f"    del:  [{dup['_id']}] {dup.get('title','')[:60]}")
            if args.apply:
                try:
                    raindrop(f"/raindrops/{dup['_id']}", method="DELETE")
                    print(f"      ✓ deleted")
                except Exception as e:
                    print(f"      ✗ failed: {e}", file=sys.stderr)
        if not args.apply:
            print("    (--apply not set, skipping delete)")

    if args.apply:
        print(f"\nDeleted {sum(len(v)-1 for v in dupes.values())} duplicates.")


def cmd_status(args):
    state = load_state()
    print(f"Last full run:         {state.get('last_full') or 'never'}")
    print(f"Last incremental run:  {state.get('last_incremental') or 'never'}")
    print(f"State file:            {STATE_PATH}")
    print(f"LLM:                   {OPENAI_MODEL} @ {OPENAI_BASE}")


# ── main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Raindrop.io AI curator")
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("full", help="curate all bookmarks (or reprocess-tagged ones)")
    p.add_argument("--all", action="store_true", help="curate everything, not just reprocess-tagged")
    p.add_argument("--dry-run", action="store_true", help="preview only, no writes")
    p.set_defaults(func=cmd_full)

    p = sub.add_parser("incremental", help="curate bookmarks changed since last run")
    p.add_argument("--all", action="store_true", help="curate all changed, not just reprocess-tagged")
    p.add_argument("--dry-run", action="store_true", help="preview only, no writes")
    p.set_defaults(func=cmd_incremental)

    p = sub.add_parser("dedupe", help="find exact URL duplicates")
    p.add_argument("--apply", action="store_true", help="delete older duplicates (keeps newest)")
    p.set_defaults(func=cmd_dedupe)

    p = sub.add_parser("status", help="show run history and config")
    p.set_defaults(func=cmd_status)

    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        sys.exit(1)

    try:
        args.func(args)
    except CurateError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        sys.exit(130)


if __name__ == "__main__":
    main()
