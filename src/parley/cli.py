"""Command line: `parley <command>`.

  migrate                         create or upgrade the schema
  import-source PATH --kind K     hash and store a transcript or handover file
  freeze-tasks DIR --by NAME      freeze a task bank (hashes every file)
  plan CONFIG                     create the experiment and enqueue its runs
  work CONFIG [--max-runs N]      execute queued runs
  report EXPERIMENT               per-arm summary and estimands (JSON)
  export EXPERIMENT OUT           write an audit bundle
  verify-bundle FILE              check an audit bundle against its manifest
  preflight [--population P]      check every endpoint serves the pinned models now
  metrics [EXPERIMENT]            per-model latency, tokens/s, errors and cost
  harnesses [--capture P --model M]  how each route is configured and what it adds
  validate FILE [--kind K]        check an experiment config or model registry
  runs EXPERIMENT [--status S]    list runs and their state
  serve [--host H --port P]       run the API and operator console
  demo                            set up an offline demo with mock agents
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from .analysis import report
from .config import load_experiment, load_registry
from .exports import build_bundle, verify_bundle
from .orchestrator import Orchestrator
from .sources import import_source, write_manifest_file
from .storage import db_from_env, object_store_from_env
from .tasks import TaskBank, freeze_task_bank


def _registry(args):
    return load_registry(args.models or os.environ.get("PARLEY_MODELS", "config/models.yaml"))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="parley", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--models", help="model registry YAML (default $PARLEY_MODELS or config/models.yaml)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("migrate")
    s = sub.add_parser("import-source")
    s.add_argument("path")
    s.add_argument("--kind", required=True, choices=["transcript", "handover", "attachment", "shareable_redacted"])
    s.add_argument("--source-uri")
    s.add_argument("--normalise-line-endings", action="store_true")
    s.add_argument("--derived-from", help="sha256 of the original this file was derived from (e.g. a redacted copy)")
    s.add_argument("--manifest-out", default="source_manifest.json")
    s = sub.add_parser("freeze-tasks")
    s.add_argument("dir")
    s.add_argument("--by", required=True)
    s = sub.add_parser("plan")
    s.add_argument("config")
    s.add_argument("--tasks", nargs="*")
    s = sub.add_parser("work")
    s.add_argument("config")
    s.add_argument("--max-runs", type=int)
    s.add_argument("--worker-id", default=f"cli-{os.getpid()}")
    s.add_argument("--skip-preflight", action="store_true", help="do not check endpoints first (not for real runs)")
    s = sub.add_parser("report")
    s.add_argument("experiment")
    s.add_argument("--metric", default="accuracy")
    s.add_argument("--include-facilitated", action="store_true")
    s = sub.add_parser("export")
    s.add_argument("experiment")
    s.add_argument("out")
    s.add_argument("--include-private", action="store_true")
    s = sub.add_parser("verify-bundle")
    s.add_argument("file")
    s = sub.add_parser("preflight")
    s.add_argument("--population", action="append")
    s.add_argument("--no-probe", action="store_true", help="skip the one-token test call per model")
    s = sub.add_parser("metrics")
    s.add_argument("experiment", nargs="?")
    s.add_argument("--json", action="store_true")
    s = sub.add_parser("harnesses")
    s.add_argument("--capture", choices=["claude-cli", "codex-cli"], help="make one call to record the harness context")
    s.add_argument("--model")
    s.add_argument("--show", metavar="SHA", help="print a recorded harness context in full")
    s = sub.add_parser("validate")
    s.add_argument("file")
    s.add_argument("--kind", choices=["experiment", "registry"])
    s = sub.add_parser("runs")
    s.add_argument("experiment")
    s.add_argument("--status")
    s = sub.add_parser("serve")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8600)
    sub.add_parser("demo")
    sub.add_parser("swarm-mcp", help="an MCP server (stdio) that lets an agent swarm consult a running Parley "
                                     "(PARLEY_URL, PARLEY_SWARM_TOKEN)")
    args = p.parse_args(argv)
    if args.cmd == "swarm-mcp":
        # Before loading the console's stored keys: this process only needs the swarm token.
        from .swarm_mcp import main as swarm_main

        swarm_main()
        return 0
    from .secrets import load_into_env

    load_into_env()

    if args.cmd == "serve":
        import uvicorn

        uvicorn.run("parley.api:app", host=args.host, port=args.port)
        return 0
    if args.cmd == "preflight":
        from .preflight import preflight

        rep = asyncio.run(preflight(_registry(args), args.population, probe=not args.no_probe))
        for e in rep["endpoints"]:
            print(f"endpoint {e['name']:<12} {e['base_url']:<36} "
                  f"{'ok' if e['models'] else 'FAIL'}  key may use: {', '.join(e['models']) or '-'}"
                  + (f"  host has loaded: {', '.join(e['loaded']) or '-'}" if e.get("loaded") is not None else "")
                  + (f"  ({e['error']})" if e["error"] else ""))
        for a in rep["agents"]:
            print(f"agent    {a['population']}/{a['agent_id']:<16} {a['model_id']:<24} {'ok' if a['ok'] else 'FAIL'}"
                  + (f"  {a['problem']}" if a["problem"] else ""))
        for w in rep["warnings"]:
            print(f"warning  {w}")
        return 0 if rep["ok"] else 1
    if args.cmd == "validate":
        import yaml

        from .settings import validate

        text = Path(args.file).read_text(encoding="utf-8")
        kind = args.kind or ("experiment" if "experiment_id" in (yaml.safe_load(text) or {}) else "registry")
        reg = None
        if kind == "experiment":
            try:
                reg = _registry(args)
            except OSError:
                reg = None
        v = validate(kind, text, reg)
        print(f"{args.file}: {kind} {'valid' if v['ok'] else 'INVALID'}")
        for e in v["errors"]:
            print(f"  error    {e}")
        for w in v["warnings"]:
            print(f"  warning  {w}")
        return 0 if v["ok"] else 1
    if args.cmd == "demo":
        from .demo import setup_demo

        print(json.dumps(setup_demo(), indent=2))
        return 0

    db = db_from_env()
    db.migrate()
    objects = object_store_from_env()

    if args.cmd == "migrate":
        print("schema up to date")
    elif args.cmd == "import-source":
        row = import_source(db, objects, args.path, kind=args.kind, source_uri=args.source_uri,
                            normalise_line_endings=args.normalise_line_endings, derived_from=args.derived_from)
        write_manifest_file(db, args.manifest_out)
        print(json.dumps(row["manifest"], indent=2))
    elif args.cmd == "freeze-tasks":
        print(json.dumps(freeze_task_bank(args.dir, frozen_by=args.by), indent=2))
    elif args.cmd == "plan":
        cfg = load_experiment(args.config)
        orch = Orchestrator(db, objects, _registry(args))
        result = orch.plan(cfg, TaskBank(cfg.task_bank), task_ids=args.tasks)
        print(json.dumps({"experiment_id": result["experiment"]["experiment_id"], "runs_created": result["runs_created"]}))
    elif args.cmd == "work":
        cfg = load_experiment(args.config)
        exp = db.get_experiment(cfg.experiment_id)
        if exp is None:
            print("experiment not planned; run `parley plan` first", file=sys.stderr)
            return 2
        registry = _registry(args)
        if not args.skip_preflight:
            from .preflight import preflight

            agent_ids = {a["agent_id"] for r in db.list_runs(exp["experiment_id"], "queued") for a in r["config"]["agents"]}
            if agent_ids:
                rep = asyncio.run(preflight(registry, cfg.populations, agent_ids))
                if not rep["ok"]:
                    for a in rep["agents"]:
                        if not a["ok"]:
                            print(f"preflight: {a['agent_id']}: {a['problem']}", file=sys.stderr)
                    return 3
        orch = Orchestrator(db, objects, registry, worker_id=args.worker_id)
        n = asyncio.run(orch.work(TaskBank(cfg.task_bank), experiment_id=exp["experiment_id"], max_runs=args.max_runs))
        print(json.dumps({"runs_executed": n, "halted": orch.halted}))
        if orch.halted:
            print(orch.halted, file=sys.stderr)
            return 4
    elif args.cmd == "metrics":
        from .metrics import collect

        eid = db.get_experiment(args.experiment)["experiment_id"] if args.experiment else None
        m = collect(db, objects, eid)
        if args.json:
            print(json.dumps(m, indent=2, default=str))
        else:
            t = m["totals"]
            print(f"runs {t['runs']} {t['status']}  calls {t['calls']}  tokens in/out {t['input_tokens']}/{t['output_tokens']}"
                  f"  cost ${t['cost_usd']:.4f}  issues {t['issues']}")
            print(f"{'agent':<18}{'model':<24}{'calls':>6}{'p50 ms':>9}{'p95 ms':>9}{'tok/s':>8}{'errors':>8}{'parse':>7}{'cost $':>10}")
            for a in m["agents"]:
                print(f"{a['agent_id']:<18}{(a.get('model_id') or '?')[:23]:<24}{a['calls']:>6}{a['latency_ms_p50'] or '-':>9}"
                      f"{a['latency_ms_p95'] or '-':>9}{a['tokens_per_s_p50'] or '-':>8}{a['issues'].get('transport_error', 0):>8}"
                      f"{a['issues'].get('parse_failure', 0):>7}{a['cost_usd']:>10.4f}")
    elif args.cmd == "harnesses":
        from . import harnesses as hz

        if args.show:
            print(json.dumps(hz.read_context(objects, args.show), indent=2, ensure_ascii=False))
        elif args.capture:
            if not args.model:
                print("--capture needs --model", file=sys.stderr)
                return 2
            res = asyncio.run(hz.capture(args.capture, args.model, objects))
            db.log_action("capture_harness", args.capture, os.environ.get("USER", "cli"),
                          {"harness": "claude-code" if args.capture == "claude-cli" else "codex",
                           "sha256": res["sha256"], "model": res["actual_model_id"]})
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            try:
                reg = _registry(args)
            except OSError:
                reg = None
            print(json.dumps(asyncio.run(hz.inspect(reg, db, objects)), indent=2, ensure_ascii=False, default=str))
    elif args.cmd == "runs":
        exp = db.get_experiment(args.experiment)
        for r in db.list_runs(exp["experiment_id"], args.status):
            print(f"{r['run_id']}  {r['status']:<9} {r['population']:<9} {r['arm']:<16} {r['task_id']:<9} "
                  f"rep {r['replicate_no']}  {r['stop_reason'] or ''}")
    elif args.cmd == "report":
        exp = db.get_experiment(args.experiment)
        print(json.dumps(report(db, exp["experiment_id"], metric=args.metric,
                                exclude_facilitated=not args.include_facilitated), indent=2, default=str))
    elif args.cmd == "export":
        data = build_bundle(db, objects, args.experiment, include_private=args.include_private)
        Path(args.out).write_bytes(data)
        print(json.dumps({"written": args.out, "bytes": len(data)}))
    elif args.cmd == "verify-bundle":
        problems = verify_bundle(Path(args.file).read_bytes())
        print(json.dumps({"intact": not problems, "problems": problems}, indent=2))
        return 0 if not problems else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
