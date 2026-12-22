#!/usr/bin/env python3
"""Import a source record (and handover files) as immutable, hashed source objects.

    python scripts/import_source.py PATH --kind transcript [--normalise-line-endings]

Writes source_manifest.json. Equivalent to `parley import-source`.
"""
import sys

from parley.cli import main

if __name__ == "__main__":
    sys.exit(main(["import-source", *sys.argv[1:]]))
