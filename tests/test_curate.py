"""Failure-mode safeguards for src/curate.py.

Stdlib-only (unittest + unittest.mock) to preserve the dependency-free design goal.
Run:  python -m unittest discover -s tests
      uv run python -m unittest discover -s tests
"""

import io
import json
import os
import sys
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import curate  # noqa: E402


def _http_error(code, body=b"{}"):
    return urllib.error.HTTPError("http://x", code, "err", {}, io.BytesIO(body))


def _resp(payload):
    """A MagicMock that behaves like urlopen()'s context manager returning `payload` bytes."""
    m = mock.MagicMock()
    m.__enter__.return_value.read.return_value = payload
    return m


# ── gap 1 & 2: network + HTTP errors become actionable, non-fatal-traceback ─────

class TestHttpHint(unittest.TestCase):
    def test_401_mentions_token_var(self):
        msg = curate._http_hint("Raindrop", 401, "", "RAINDROP_TOKEN")
        self.assertIn("401", msg)
        self.assertIn("RAINDROP_TOKEN", msg)

    def test_429_is_rate_limit(self):
        msg = curate._http_hint("LLM", 429, "", "OPENAI_API_KEY")
        self.assertIn("429", msg)
        self.assertRegex(msg.lower(), r"rate")

    def test_unknown_code_still_reports_code_and_detail(self):
        msg = curate._http_hint("Raindrop", 500, "boom", "RAINDROP_TOKEN")
        self.assertIn("500", msg)
        self.assertIn("boom", msg)


class TestRaindropErrors(unittest.TestCase):
    @mock.patch("urllib.request.urlopen")
    def test_http_error_raises_curateerror_with_status(self, urlopen):
        urlopen.side_effect = _http_error(401, b'{"error":"bad token"}')
        with self.assertRaises(curate.CurateError) as cm:
            curate.raindrop("/raindrops/0")
        self.assertEqual(cm.exception.status, 401)
        self.assertIn("RAINDROP_TOKEN", str(cm.exception))

    @mock.patch("urllib.request.urlopen")
    def test_network_error_raises_actionable_curateerror(self, urlopen):
        urlopen.side_effect = urllib.error.URLError("Name or service not known")
        with self.assertRaises(curate.CurateError) as cm:
            curate.raindrop("/raindrops/0")
        self.assertIsNone(cm.exception.status)
        self.assertRegex(str(cm.exception).lower(), r"reach|network|connect")


class TestLlmErrors(unittest.TestCase):
    @mock.patch("urllib.request.urlopen")
    def test_network_error_raises_curateerror(self, urlopen):
        urlopen.side_effect = urllib.error.URLError("Connection refused")
        with self.assertRaises(curate.CurateError):
            curate.llm_tag([{"role": "user", "content": "x"}])

    @mock.patch("urllib.request.urlopen")
    def test_http_error_raises_curateerror_with_status(self, urlopen):
        urlopen.side_effect = _http_error(429, b"slow down")
        with self.assertRaises(curate.CurateError) as cm:
            curate.llm_tag([{"role": "user", "content": "x"}])
        self.assertEqual(cm.exception.status, 429)


# ── gap 3: untrusted LLM output shape is validated, not trusted ──────────────────

class TestLlmResponseParsing(unittest.TestCase):
    def _payload(self, content):
        return json.dumps({"choices": [{"message": {"content": content}}]}).encode()

    @mock.patch("urllib.request.urlopen")
    def test_valid_array_returned(self, urlopen):
        urlopen.return_value = _resp(self._payload('[{"id": 1, "tags": ["a"], "collection": "X"}]'))
        out = curate.llm_tag([{"role": "user", "content": "x"}])
        self.assertEqual(out, [{"id": 1, "tags": ["a"], "collection": "X"}])

    @mock.patch("urllib.request.urlopen")
    def test_markdown_fenced_json_tolerated(self, urlopen):
        urlopen.return_value = _resp(self._payload('```json\n[{"id": 2, "tags": []}]\n```'))
        out = curate.llm_tag([{"role": "user", "content": "x"}])
        self.assertEqual(out, [{"id": 2, "tags": []}])

    @mock.patch("urllib.request.urlopen")
    def test_missing_choices_raises_llmresponseerror(self, urlopen):
        urlopen.return_value = _resp(json.dumps({"error": "nope"}).encode())
        with self.assertRaises(curate.LLMResponseError):
            curate.llm_tag([{"role": "user", "content": "x"}])

    @mock.patch("urllib.request.urlopen")
    def test_non_json_content_raises_llmresponseerror(self, urlopen):
        urlopen.return_value = _resp(self._payload("I'm sorry, I can't do that."))
        with self.assertRaises(curate.LLMResponseError):
            curate.llm_tag([{"role": "user", "content": "x"}])

    @mock.patch("urllib.request.urlopen")
    def test_json_object_instead_of_array_raises(self, urlopen):
        urlopen.return_value = _resp(self._payload('{"id": 1, "tags": []}'))
        with self.assertRaises(curate.LLMResponseError):
            curate.llm_tag([{"role": "user", "content": "x"}])


class TestValidEntry(unittest.TestCase):
    def test_good_entry(self):
        self.assertTrue(curate._valid_entry({"id": 1, "tags": ["a"]}))

    def test_missing_id(self):
        self.assertFalse(curate._valid_entry({"tags": ["a"]}))

    def test_tags_not_a_list(self):
        self.assertFalse(curate._valid_entry({"id": 1, "tags": "a"}))

    def test_not_a_dict(self):
        self.assertFalse(curate._valid_entry("id"))


class TestBatchCurate(unittest.TestCase):
    @mock.patch("curate.time.sleep", lambda *_: None)
    @mock.patch("curate.llm_tag")
    def test_bad_batch_is_skipped_and_run_continues(self, llm_tag):
        # first batch: model returns garbage; second batch: good
        llm_tag.side_effect = [
            curate.LLMResponseError("bad json"),
            [{"id": 2, "tags": ["ok"]}],
        ]
        items = [{"_id": n} for n in range(2 * curate.BATCH_SIZE)]
        out = list(curate.batch_curate(items, {1: "X"}))
        self.assertEqual(out, [{"id": 2, "tags": ["ok"]}])

    @mock.patch("curate.time.sleep", lambda *_: None)
    @mock.patch("curate.llm_tag")
    def test_malformed_entries_are_filtered(self, llm_tag):
        llm_tag.return_value = [
            {"id": 1, "tags": ["a"]},        # good
            {"tags": ["b"]},                  # no id -> dropped
            "garbage",                        # not a dict -> dropped
            {"id": 3, "tags": "notlist"},     # bad tags -> dropped
        ]
        out = list(curate.batch_curate([{"_id": 1}], {1: "X"}))
        self.assertEqual(out, [{"id": 1, "tags": ["a"]}])

    @mock.patch("curate.time.sleep", lambda *_: None)
    @mock.patch("curate.llm_tag")
    def test_api_error_propagates(self, llm_tag):
        # A fatal CurateError (auth/network) must NOT be swallowed as a bad batch.
        llm_tag.side_effect = curate.CurateError("401", status=401)
        with self.assertRaises(curate.CurateError):
            list(curate.batch_curate([{"_id": 1}], {1: "X"}))


# ── gap 4: one bad bookmark id doesn't abort the whole run ───────────────────────

class TestPerItemWriteResilience(unittest.TestCase):
    def _run_cmd_full(self, update_side_effect):
        args = mock.Mock(all=True, dry_run=False)
        entries = [{"id": 10, "tags": ["a"], "collection": "X"},
                   {"id": 11, "tags": ["b"], "collection": "X"},
                   {"id": 12, "tags": ["c"], "collection": "X"}]
        with mock.patch("curate.RAINDROP_TOKEN", "t"), \
             mock.patch("curate.OPENAI_KEY", "k"), \
             mock.patch("curate.fetch_collections", return_value={1: "X"}), \
             mock.patch("curate.fetch_all", return_value=[{"_id": 10}, {"_id": 11}, {"_id": 12}]), \
             mock.patch("curate.batch_curate", return_value=iter(entries)), \
             mock.patch("curate.load_state", return_value={}), \
             mock.patch("curate.save_state"), \
             mock.patch("curate.update_bookmark", side_effect=update_side_effect) as upd:
            curate.cmd_full(args)
        return upd

    def test_not_found_id_is_skipped_and_others_still_applied(self):
        def side_effect(item_id, **kw):
            if item_id == 11:
                raise curate.CurateError("not found", status=404)
        upd = self._run_cmd_full(side_effect)
        # all three attempted; the 404 didn't abort the run
        self.assertEqual(upd.call_count, 3)

    def test_auth_error_aborts_cleanly(self):
        def side_effect(item_id, **kw):
            raise curate.CurateError("unauthorized", status=401)
        with self.assertRaises(curate.CurateError):
            self._run_cmd_full(side_effect)


# ── incremental cutoff advances across repeated runs ─────────────────────────────

class TestIncrementalCutoff(unittest.TestCase):
    def test_none_when_never_run(self):
        self.assertIsNone(curate._incremental_cutoff({}))
        self.assertIsNone(curate._incremental_cutoff({"last_full": None, "last_incremental": None}))

    def test_uses_full_when_only_full(self):
        self.assertEqual(curate._incremental_cutoff({"last_full": "2024-01-01T00:00:00"}),
                         "2024-01-01T00:00:00")

    def test_uses_incremental_when_only_incremental(self):
        self.assertEqual(curate._incremental_cutoff({"last_incremental": "2024-02-01T00:00:00"}),
                         "2024-02-01T00:00:00")

    def test_picks_most_recent_not_first_truthy(self):
        # the bug: a later incremental must win over an earlier full run
        state = {"last_full": "2024-01-01T00:00:00", "last_incremental": "2024-03-01T00:00:00"}
        self.assertEqual(curate._incremental_cutoff(state), "2024-03-01T00:00:00")

    def test_full_wins_when_it_is_the_more_recent(self):
        state = {"last_full": "2024-05-01T00:00:00", "last_incremental": "2024-03-01T00:00:00"}
        self.assertEqual(curate._incremental_cutoff(state), "2024-05-01T00:00:00")


class TestIncrementalRunAdvancesWindow(unittest.TestCase):
    def test_second_run_uses_last_incremental_as_cutoff(self):
        # after a full (T0) + one incremental (T1>T0), the next run must scan from T1
        state = {"last_full": "2024-01-01T00:00:00", "last_incremental": "2024-03-01T00:00:00"}
        args = mock.Mock(all=False, dry_run=True)
        with mock.patch("curate.RAINDROP_TOKEN", "t"), \
             mock.patch("curate.OPENAI_KEY", "k"), \
             mock.patch("curate.load_state", return_value=state), \
             mock.patch("curate.fetch_collections", return_value={}), \
             mock.patch("curate.fetch_changed", return_value=[]) as fc:
            curate.cmd_incremental(args)
        fc.assert_called_once_with("2024-03-01T00:00:00")


# ── gap 5: state file + interrupt robustness ─────────────────────────────────────

class TestStateRobustness(unittest.TestCase):
    def test_load_state_ignores_non_dict_json(self):
        with mock.patch("builtins.open", mock.mock_open(read_data="[1, 2, 3]")):
            state = curate.load_state()
        self.assertEqual(state, {"last_full": None, "last_incremental": None})

    def test_load_state_ignores_corrupt_json(self):
        with mock.patch("builtins.open", mock.mock_open(read_data="{not json")):
            state = curate.load_state()
        self.assertEqual(state, {"last_full": None, "last_incremental": None})

    def test_save_state_unwritable_raises_curateerror(self):
        with mock.patch("builtins.open", side_effect=OSError("disk full")):
            with self.assertRaises(curate.CurateError):
                curate.save_state({"last_full": None})


if __name__ == "__main__":
    unittest.main()
