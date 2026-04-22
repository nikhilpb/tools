#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""
Brave Search CLI.

Usage:
    uv run brave_search/search.py "query terms"
    uv run brave_search/search.py "query terms" --limit 20 --json
    BRAVE_API_KEY=... uv run brave_search/search.py "query terms"
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import sys
import textwrap
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from html import unescape
from html.parser import HTMLParser
from typing import Any


ENDPOINT = "https://api.search.brave.com/res/v1/web/search"
ENV_API_KEY = "BRAVE_API_KEY"
MAX_LIMIT = 200
PAGE_SIZE = 20
MAX_OFFSET = 9


class BraveSearchError(Exception):
    """User-facing error with a process exit code."""

    def __init__(self, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


class _HTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def strip_html(value: Any) -> str:
    """Return readable text from a Brave field that may contain HTML tags."""
    if value is None:
        return ""
    text = str(value)
    parser = _HTMLTextExtractor()
    try:
        parser.feed(text)
        parser.close()
        text = "".join(parser.parts)
    except Exception:
        text = re.sub(r"<[^>]*>", "", text)
    return " ".join(unescape(text).split())


def _limit(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if parsed < 1 or parsed > MAX_LIMIT:
        raise argparse.ArgumentTypeError(f"must be between 1 and {MAX_LIMIT}")
    return parsed


def _freshness(value: str) -> str:
    if value in {"pd", "pw", "pm", "py"}:
        return value
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}to\d{4}-\d{2}-\d{2}", value):
        start, end = value.split("to", 1)
        try:
            start_date = date.fromisoformat(start)
            end_date = date.fromisoformat(end)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(
                "custom range must use valid YYYY-MM-DD dates"
            ) from exc
        if start_date > end_date:
            raise argparse.ArgumentTypeError("custom range start must be before end")
        return value
    raise argparse.ArgumentTypeError(
        "must be one of pd, pw, pm, py, or YYYY-MM-DDtoYYYY-MM-DD"
    )


def _site(value: str) -> str:
    parsed = value.strip()
    if not parsed or re.search(r"\s", parsed):
        raise argparse.ArgumentTypeError("must be a single domain without spaces")
    return parsed


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Query Brave Web Search and print ranked web results."
    )
    parser.add_argument("query", help="Search query")
    parser.add_argument(
        "--limit",
        type=_limit,
        default=10,
        help=f"Number of results to return, 1-{MAX_LIMIT} (default: 10)",
    )
    parser.add_argument(
        "--safe",
        choices=("off", "moderate", "strict"),
        default="moderate",
        help="SafeSearch level (default: moderate)",
    )
    parser.add_argument("--country", help="2-character country code, e.g. US")
    parser.add_argument("--search-lang", help="Search result language, e.g. en")
    parser.add_argument("--ui-lang", help="UI language for response metadata, e.g. en-US")
    parser.add_argument(
        "--freshness",
        type=_freshness,
        help="Restrict freshness: pd, pw, pm, py, or YYYY-MM-DDtoYYYY-MM-DD",
    )
    parser.add_argument("--site", type=_site, help="Restrict results with site:DOMAIN")
    parser.add_argument(
        "--extra-snippets",
        action="store_true",
        help="Request additional snippets for each result",
    )
    parser.add_argument("--json", action="store_true", help="Print normalized JSON")
    parser.add_argument("--api-key", help=f"Brave API key override; defaults to {ENV_API_KEY}")
    return parser.parse_args(argv)


def effective_query(query: str, site: str | None) -> str:
    if site:
        return f"site:{site} {query}"
    return query


def _request_params(args: argparse.Namespace, count: int, offset: int) -> dict[str, str]:
    params = {
        "q": effective_query(args.query, args.site),
        "count": str(count),
        "offset": str(offset),
        "safesearch": args.safe,
    }
    optional = {
        "country": args.country,
        "search_lang": args.search_lang,
        "ui_lang": args.ui_lang,
        "freshness": args.freshness,
    }
    for key, value in optional.items():
        if value:
            params[key] = value
    if args.extra_snippets:
        params["extra_snippets"] = "true"
    return params


def _decode_response(body: bytes, headers: Any) -> str:
    encoding = ""
    if headers is not None:
        encoding = headers.get("Content-Encoding", "") or headers.get(
            "content-encoding", ""
        )
    if encoding.lower() == "gzip":
        body = gzip.decompress(body)
    return body.decode("utf-8")


def fetch_page(
    args: argparse.Namespace,
    api_key: str,
    count: int,
    offset: int,
    timeout: float = 15.0,
) -> dict[str, Any]:
    params = _request_params(args, count, offset)
    url = f"{ENDPOINT}?{urllib.parse.urlencode(params)}"
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
            "User-Agent": "brave-search-cli/1.0",
            "X-Subscription-Token": api_key,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            text = _decode_response(response.read(), response.headers)
    except urllib.error.HTTPError as exc:
        raise _http_error(exc) from exc
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        raise BraveSearchError(f"network error: {reason}") from exc
    except TimeoutError as exc:
        raise BraveSearchError("network error: request timed out") from exc

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise BraveSearchError("invalid JSON response from Brave Search") from exc
    if not isinstance(data, dict):
        raise BraveSearchError("unexpected response from Brave Search")
    return data


def _http_error(exc: urllib.error.HTTPError) -> BraveSearchError:
    detail = _error_detail(exc)
    if exc.code in {401, 403}:
        return BraveSearchError(
            f"authentication failed (HTTP {exc.code}). Check {ENV_API_KEY} or --api-key."
        )
    if exc.code == 429:
        retry_after = exc.headers.get("Retry-After") if exc.headers else None
        suffix = f" Retry after {retry_after} seconds." if retry_after else ""
        return BraveSearchError(f"rate limited by Brave Search (HTTP 429).{suffix}")
    if detail:
        return BraveSearchError(f"Brave Search API error (HTTP {exc.code}): {detail}")
    return BraveSearchError(f"Brave Search API error (HTTP {exc.code})")


def _error_detail(exc: urllib.error.HTTPError) -> str:
    try:
        body = exc.read()
    except Exception:
        return ""
    if not body:
        return ""
    try:
        data = json.loads(body.decode("utf-8"))
    except Exception:
        return body.decode("utf-8", errors="replace").strip()
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            return str(error.get("message") or error.get("detail") or "").strip()
        if error:
            return str(error).strip()
        message = data.get("message")
        if message:
            return str(message).strip()
    return ""


def _source(result: dict[str, Any]) -> str | None:
    profile = result.get("profile")
    if isinstance(profile, dict):
        name = strip_html(profile.get("name"))
        if name:
            return name
    meta_url = result.get("meta_url")
    if isinstance(meta_url, dict):
        for key in ("hostname", "netloc", "path"):
            value = strip_html(meta_url.get(key))
            if value:
                return value
    return None


def normalize_results(data: dict[str, Any], start_rank: int = 1) -> list[dict[str, Any]]:
    raw_results = data.get("web", {}).get("results", [])
    if not isinstance(raw_results, list):
        raise BraveSearchError("unexpected response from Brave Search: web.results is not a list")

    normalized: list[dict[str, Any]] = []
    for raw in raw_results:
        if not isinstance(raw, dict):
            continue
        url = str(raw.get("url") or "").strip()
        if not url:
            continue
        extra_raw = raw.get("extra_snippets")
        extra_snippets = (
            [strip_html(snippet) for snippet in extra_raw if strip_html(snippet)]
            if isinstance(extra_raw, list)
            else []
        )
        normalized.append(
            {
                "rank": start_rank + len(normalized),
                "title": strip_html(raw.get("title")),
                "url": url,
                "source": _source(raw),
                "snippet": strip_html(raw.get("description")),
                "age": strip_html(raw.get("age")) or None,
                "extra_snippets": extra_snippets,
            }
        )
    return normalized


def search(args: argparse.Namespace, api_key: str) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for offset in range(MAX_OFFSET + 1):
        remaining = args.limit - len(results)
        if remaining <= 0:
            break
        page_count = min(PAGE_SIZE, remaining)
        data = fetch_page(args, api_key, page_count, offset)
        page_results = normalize_results(data, start_rank=len(results) + 1)
        results.extend(page_results)
        query_meta = data.get("query") if isinstance(data.get("query"), dict) else {}
        more_results_available = bool(query_meta.get("more_results_available"))
        if len(results) >= args.limit or not page_results or not more_results_available:
            break
    return results[: args.limit]


def format_text(query: str, results: list[dict[str, Any]]) -> str:
    if not results:
        return "No results found"

    lines = [f"Search results for: {query}", f"Returned: {len(results)}", ""]
    for item in results:
        title = item["title"] or "(untitled)"
        lines.append(f"{item['rank']}. {title}")
        lines.append(f"   {item['url']}")
        meta = " · ".join(
            value for value in (item.get("source"), item.get("age")) if value
        )
        if meta:
            lines.append(f"   {meta}")
        snippet = item.get("snippet") or ""
        if snippet:
            lines.extend(textwrap.wrap(snippet, width=88, initial_indent="   ", subsequent_indent="   "))
        for extra in item.get("extra_snippets") or []:
            lines.extend(
                textwrap.wrap(
                    extra,
                    width=88,
                    initial_indent="   - ",
                    subsequent_indent="     ",
                )
            )
        lines.append("")
    return "\n".join(lines).rstrip()


def format_json(query: str, effective: str, results: list[dict[str, Any]]) -> str:
    payload = {
        "query": query,
        "effective_query": effective,
        "count": len(results),
        "results": results,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    api_key = args.api_key or os.environ.get(ENV_API_KEY)
    if not api_key:
        print(f"error: missing Brave API key. Set {ENV_API_KEY} or pass --api-key.", file=sys.stderr)
        return 2

    try:
        results = search(args, api_key)
    except BraveSearchError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.exit_code

    query = effective_query(args.query, args.site)
    if args.json:
        print(format_json(args.query, query, results))
    else:
        print(format_text(query, results))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
