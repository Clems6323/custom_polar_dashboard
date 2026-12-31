"""Headless Polar data sync — runs the full ingest + analytics pipeline.

Useful for cron jobs or container-based scheduled syncs without opening the UI:

    uv run python scripts/run_sync.py [--since YYYY-MM-DD]
    # or:
    make sync [SINCE=YYYY-MM-DD]

Without --since, days missed since the last sync are caught up automatically.

Requires a valid Polar OAuth token at the path configured in STORAGE_TOKEN_PATH
(default: data/tokens/polar.json).  Run the Streamlit dashboard first (or
scripts/polar_auth.py) to complete the OAuth2 flow and persist the token.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

_root = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_root))
sys.path.insert(0, str(_root / "src"))


def _past_date(value: str) -> date:
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {value!r}") from None
    if parsed > date.today():
        raise argparse.ArgumentTypeError(f"date is in the future: {value}")
    return parsed


# Parsed before anything else so --help and bad arguments never start a sync
_parser = argparse.ArgumentParser(description="Sync Polar data and run analytics.")
_parser.add_argument(
    "--since", type=_past_date, metavar="YYYY-MM-DD", help="fetch data from this date on"
)
_args = _parser.parse_args()

from utils.logging import configure_logging  # noqa: E402

configure_logging()

from ui.streamlit.sync import is_token_available, run_full_sync  # noqa: E402

if not is_token_available():
    print(
        "No Polar token found. Complete the OAuth2 flow first:\n"
        "  1. Run `make dashboard` and connect via the sidebar, or\n"
        "  2. Run `make auth` to use the standalone callback server."
    )
    sys.exit(1)


def _progress(msg: str) -> None:
    print(f"  {msg}")


print("Starting Polar sync...")
result = run_full_sync(progress_callback=_progress, since=_args.since)

synced_at = result.get("synced_at", "unknown")
sync_errors = result.get("sync_errors", [])
analytics_errors = result.get("errors", 0)

print(f"\nSync complete at {synced_at}")
for key, val in result.items():
    if key not in ("synced_at", "errors", "sync_errors"):
        print(f"  {key}: {val}")

if sync_errors:
    print("\nSync errors:")
    for err in sync_errors:
        print(f"  - {err}")
if analytics_errors:
    print(f"\n{analytics_errors} analytics error(s), see the log")
if sync_errors or analytics_errors:
    sys.exit(1)
