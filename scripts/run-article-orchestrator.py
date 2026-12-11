#!/usr/bin/env python3
"""Entry point: python3 scripts/run-article-orchestrator.py --article-id ID [--dry-run] [--shadow-root DIR]."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from article_orchestrator.runner import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
