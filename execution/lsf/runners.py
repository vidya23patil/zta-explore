"""In-job runners invoked under LSF (bsub script body).

These are Execution-plane entrypoints — no LLM. Designed to run on compute
nodes after bsub; write metrics JSON + leave spectre logs in work_dir.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def spectre_job_main(argv: list[str] | None = None) -> int:
    """CLI: python -m zta.execution.lsf spectre --netlist N --out metrics.json"""
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] != "spectre" and raw[0].startswith("-"):
        raw = ["spectre", *raw]

    parser = argparse.ArgumentParser(prog="zta-lsf")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("spectre", help="Run Spectre via ZTA bridge backend")
    sp.add_argument("--netlist", required=True)
    sp.add_argument("--out", required=True, help="metrics JSON path")
    sp.add_argument("--mode", default="ax")
    sp.add_argument("--params-json", default="")
    sp.add_argument("--corner", default="TT_nominal")

    args = parser.parse_args(raw)
    if args.cmd == "spectre":
        return _run_spectre(args)
    return 2


def _run_spectre(args: argparse.Namespace) -> int:
    from zta.execution.bridge import get_backend
    from zta.execution.bridge.metric_extract import extract_scalars

    params = {}
    if args.params_json:
        params = json.loads(Path(args.params_json).read_text(encoding="utf-8"))

    backend = get_backend()
    sim = backend.spectre()
    result = sim.run(args.netlist, mode=args.mode, params=params, timeout_s=3600.0)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if not result.ok:
        payload = {
            "ok": False,
            "errors": result.errors,
            "warnings": result.warnings,
            "metadata": result.metadata,
        }
        out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        # also dump errors to stderr for LSF .err / Exception plane
        print("\n".join(result.errors), file=sys.stderr)
        return 1

    metrics = extract_scalars(result.data, corner=args.corner)
    payload = {
        "ok": True,
        "metrics": metrics.model_dump(),
        "metadata": result.metadata,
    }
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return 0


def main() -> None:
    # Allow: python -m zta.execution.lsf.runners spectre ...
    argv = sys.argv[1:]
    if argv and argv[0] == "spectre":
        raise SystemExit(spectre_job_main(argv))
    raise SystemExit(spectre_job_main(argv))


if __name__ == "__main__":
    main()
