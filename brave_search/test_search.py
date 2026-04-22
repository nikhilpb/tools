from __future__ import annotations

import contextlib
import io
import json
import os
import urllib.error
import urllib.parse
import unittest
from unittest import mock

import search


class FakeResponse:
    def __init__(self, payload, headers=None):
        if isinstance(payload, bytes):
            self.body = payload
        else:
            self.body = json.dumps(payload).encode("utf-8")
        self.headers = headers or {}

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def result(index: int, description: str | None = None):
    return {
        "title": f"Result <strong>{index}</strong>",
        "url": f"https://example.com/{index}",
        "description": description or f"Snippet <em>{index}</em>",
        "profile": {"name": "Example"},
        "age": "2 days ago",
    }


class BraveSearchCliTests(unittest.TestCase):
    def run_main(self, argv, env=None, side_effect=None):
        stdout = io.StringIO()
        stderr = io.StringIO()
        calls = []

        def fake_urlopen(request, timeout=15.0):
            calls.append(request)
            if callable(side_effect):
                return side_effect(request, timeout)
            return FakeResponse(side_effect)

        patch_env = mock.patch.dict(os.environ, env or {}, clear=True)
        with patch_env, mock.patch.object(search.urllib.request, "urlopen", fake_urlopen):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = search.main(argv)
        return code, stdout.getvalue(), stderr.getvalue(), calls

    def test_uses_brave_api_key_from_environment(self):
        code, _, _, calls = self.run_main(
            ["hello"],
            env={"BRAVE_API_KEY": "env-key"},
            side_effect={"web": {"results": [result(1)]}, "query": {"more_results_available": False}},
        )

        self.assertEqual(code, 0)
        headers = {key.lower(): value for key, value in calls[0].header_items()}
        self.assertEqual(headers["x-subscription-token"], "env-key")

    def test_api_key_argument_overrides_environment(self):
        code, _, _, calls = self.run_main(
            ["hello", "--api-key", "cli-key"],
            env={"BRAVE_API_KEY": "env-key"},
            side_effect={"web": {"results": [result(1)]}, "query": {"more_results_available": False}},
        )

        self.assertEqual(code, 0)
        headers = {key.lower(): value for key, value in calls[0].header_items()}
        self.assertEqual(headers["x-subscription-token"], "cli-key")

    def test_text_output_contains_ranked_clean_results(self):
        code, stdout, stderr, _ = self.run_main(
            ["hello"],
            env={"BRAVE_API_KEY": "key"},
            side_effect={
                "web": {"results": [result(1, "A <strong>clean</strong> snippet &amp; text.")]},
                "query": {"more_results_available": False},
            },
        )

        self.assertEqual(code, 0, stderr)
        self.assertIn("Search results for: hello", stdout)
        self.assertIn("1. Result 1", stdout)
        self.assertIn("https://example.com/1", stdout)
        self.assertIn("A clean snippet & text.", stdout)
        self.assertNotIn("<strong>", stdout)

    def test_json_output_is_normalized(self):
        code, stdout, stderr, _ = self.run_main(
            ["hello", "--json", "--extra-snippets"],
            env={"BRAVE_API_KEY": "key"},
            side_effect={
                "web": {
                    "results": [
                        {
                            **result(1, "Main <b>snippet</b>"),
                            "extra_snippets": ["Extra <i>one</i>", "Extra &amp; two"],
                        }
                    ]
                },
                "query": {"more_results_available": False},
            },
        )

        self.assertEqual(code, 0, stderr)
        payload = json.loads(stdout)
        self.assertEqual(payload["query"], "hello")
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["results"][0]["rank"], 1)
        self.assertEqual(payload["results"][0]["snippet"], "Main snippet")
        self.assertEqual(payload["results"][0]["extra_snippets"], ["Extra one", "Extra & two"])

    def test_paginates_until_limit(self):
        pages = [
            {"web": {"results": [result(i) for i in range(1, 21)]}, "query": {"more_results_available": True}},
            {"web": {"results": [result(i) for i in range(21, 26)]}, "query": {"more_results_available": False}},
        ]

        def side_effect(_request, _timeout):
            return FakeResponse(pages.pop(0))

        code, stdout, stderr, calls = self.run_main(
            ["hello", "--limit", "25", "--json"],
            env={"BRAVE_API_KEY": "key"},
            side_effect=side_effect,
        )

        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(calls), 2)
        first_query = urllib.parse.parse_qs(urllib.parse.urlparse(calls[0].full_url).query)
        second_query = urllib.parse.parse_qs(urllib.parse.urlparse(calls[1].full_url).query)
        self.assertEqual(first_query["count"], ["20"])
        self.assertEqual(first_query["offset"], ["0"])
        self.assertEqual(second_query["count"], ["5"])
        self.assertEqual(second_query["offset"], ["1"])
        payload = json.loads(stdout)
        self.assertEqual(payload["count"], 25)
        self.assertEqual(payload["results"][-1]["rank"], 25)

    def test_site_option_prefixes_query(self):
        code, _, stderr, calls = self.run_main(
            ["hello", "--site", "example.org"],
            env={"BRAVE_API_KEY": "key"},
            side_effect={"web": {"results": []}, "query": {"more_results_available": False}},
        )

        self.assertEqual(code, 0, stderr)
        query = urllib.parse.parse_qs(urllib.parse.urlparse(calls[0].full_url).query)
        self.assertEqual(query["q"], ["site:example.org hello"])

    def test_strip_html_cleans_entities(self):
        self.assertEqual(search.strip_html("hello <strong>world</strong> &amp; all"), "hello world & all")

    def test_no_results_prints_text_message(self):
        code, stdout, stderr, _ = self.run_main(
            ["nothing"],
            env={"BRAVE_API_KEY": "key"},
            side_effect={"web": {"results": []}, "query": {"more_results_available": False}},
        )

        self.assertEqual(code, 0, stderr)
        self.assertEqual(stdout.strip(), "No results found")

    def test_missing_key_exits_two(self):
        code, stdout, stderr, calls = self.run_main(["hello"], env={}, side_effect=None)

        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("BRAVE_API_KEY", stderr)
        self.assertEqual(calls, [])

    def test_auth_error_is_reported_without_key(self):
        def side_effect(_request, _timeout):
            raise urllib.error.HTTPError(
                search.ENDPOINT,
                401,
                "Unauthorized",
                {},
                io.BytesIO(b'{"error":{"message":"bad key"}}'),
            )

        code, stdout, stderr, _ = self.run_main(
            ["hello"],
            env={"BRAVE_API_KEY": "secret-key"},
            side_effect=side_effect,
        )

        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("authentication failed", stderr)
        self.assertNotIn("secret-key", stderr)

    def test_rate_limit_reports_retry_after(self):
        def side_effect(_request, _timeout):
            raise urllib.error.HTTPError(
                search.ENDPOINT,
                429,
                "Too Many Requests",
                {"Retry-After": "7"},
                io.BytesIO(b""),
            )

        code, _, stderr, _ = self.run_main(
            ["hello"],
            env={"BRAVE_API_KEY": "key"},
            side_effect=side_effect,
        )

        self.assertEqual(code, 1)
        self.assertIn("rate limited", stderr)
        self.assertIn("7", stderr)

    def test_malformed_json_is_reported(self):
        code, stdout, stderr, _ = self.run_main(
            ["hello"],
            env={"BRAVE_API_KEY": "key"},
            side_effect=b"not json",
        )

        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("invalid JSON", stderr)


if __name__ == "__main__":
    unittest.main()
