#!/usr/bin/env python3
"""Plan and run a pilot from an experiment config.

    python scripts/run_pilot.py config/experiment.yaml [--max-runs N]

Plans the experiment (idempotent), then executes queued runs, earliest timepoint first.
"""
import sys

from parley.cli import main

if __name__ == "__main__":
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        sys.exit(2)
    rc = main(["plan", args[0]])
    sys.exit(rc or main(["work", *args]))
