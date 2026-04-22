# tools

Small command-line tools.

## Brave Search

Query Brave Web Search and print ranked web results.

```bash
export BRAVE_API_KEY="..."
uv run brave_search/search.py "query terms"
uv run brave_search/search.py "query terms" --limit 20 --json
```

Run tests:

```bash
uv run python -m unittest discover -s brave_search
```
