"""CLI entry point for NetInsight data archiver.

Usage examples:
  # Single CSV
  python scripts/run_netinsight_import.py csv path/to/file.csv --event-tag 绿皮车禁烟

  # Single XLS
  python scripts/run_netinsight_import.py xls path/to/file.xls --event-tag 93阅兵

  # Batch import all qualifying sandbox events (dry-run first)
  python scripts/run_netinsight_import.py batch --dry-run
  python scripts/run_netinsight_import.py batch

  # Drop-folder: put files in data/import_inbox/ then run
  python scripts/run_netinsight_import.py inbox
"""

from workflow.netinsight_archive import main

if __name__ == "__main__":
    raise SystemExit(main())
