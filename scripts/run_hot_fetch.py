"""CLI entry point: fetch hot-topic lists from all platforms (no LLM analysis)."""

from workflow.hot_fetch import main

if __name__ == "__main__":
    raise SystemExit(main())
