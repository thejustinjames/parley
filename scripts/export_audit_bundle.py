#!/usr/bin/env python3
"""Export and verify an audit bundle.

    python scripts/export_audit_bundle.py EXPERIMENT OUT.tar.gz [--include-private]
"""
import sys

from parley.cli import main

if __name__ == "__main__":
    args = sys.argv[1:]
    rc = main(["export", *args])
    sys.exit(rc or main(["verify-bundle", args[1]]))
