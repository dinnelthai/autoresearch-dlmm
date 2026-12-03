"""Command-line entry point for Google Drive / Local Live -> A100 DLMM feasibility pipeline."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from .diagnostics import classify_feasibility_verdict, run_ablation_diagnostics
from .gpu_sweep import run_gpu_sweep
from .live_bridge import export_live_to_warehouse, preflight_live_environment
from .reporting import RunLogger, write_run_artifacts
from .synthetic import generate_synthetic_study
from .warehouse import discover_studies, load_catalog, load_pool_dataset, split_chronological


def _pick_default_pool(catalog: dict[str, Any]) -> str:
    counts: dict[str, int] = {}
    for rev in catalog.get("revisions", []):
        p = rev["pool"]
        rows = int((rev.get("rowsByTable") or {}).get("pool_snapshots", 0))
        counts[p] = counts.get(p, 0) + max(1, rows)
    if not counts:
        raise ValueError("CATALOG_HAS_NO_POOLS")
    return max(counts.items(), key=lambda kv: kv[1])[0]


def run_pipeline(
    study_root: Path,
    output_dir: Path,
    pool: str | None = None,
    selection_path: Path | None = None,
    entry: str = "holding",
    initial_capital: float = 10.0,
    device: str = "auto",
    max_configs: int = 256,
    top_k: int = 12,
    cache_dir: Path | None = None,
    verify_hashes: bool = True,
    purge_seconds: int = 480,
    seed: int = 42,
) -> dict[str, Any]:
    logger = RunLogger(output_dir)
    study_root = Path(study_root).expanduser()
    logger.log("RUN_START", f"Loading study from {study_root}")

    cat = load_catalog(study_root)
    target_pool = pool or _pick_default_pool(cat)
    logger.log("POOL_SELECTED", f"Target pool: {target_pool}", {"pool": target_pool, "study": cat.get("study")})

    dataset = load_pool_dataset(
        study_root=study_root,
        pool=target_pool,
        selection_path=selection_path,
        verify_hashes=verify_hashes,
        cache_dir=cache_dir,
    )
    logger.log(
        "DATA_LOADED",
        f"Loaded {dataset.audit['snapshotCount']} snapshots across {dataset.audit['segmentCount']} segments ({dataset.quote_symbol} quote)",
        dataset.audit,
    )

    train_segs, val_segs, test_segs = split_chronological(dataset, purge_seconds=purge_seconds)
    logger.log(
        "DATA_SPLIT",
        f"Chronological splits -> train:{sum(len(s.snapshots) for s in train_segs)} val:{sum(len(s.snapshots) for s in val_segs)} test:{sum(len(s.snapshots) for s in test_segs)} snaps",
    )

    sweep_out = run_gpu_sweep(
        train_segs=train_segs,
        val_segs=val_segs,
        test_segs=test_segs,
        initial_quote_y=initial_capital,
        entry=entry,
        device_request=device,
        max_configs=max_configs,
        top_k=top_k,
        seed=seed,
        logger=logger,
    )

    diagnostics = run_ablation_diagnostics(
        dataset=dataset,
        train_segs=train_segs,
        val_segs=val_segs,
        test_segs=test_segs,
        sweep_out=sweep_out,
        initial_quote_y=initial_capital,
        entry=entry,
    )
    logger.log("ABLATIONS_DONE", "Completed Oracle upper bounds and O01-O07 ablation diagnostics")

    verdict = classify_feasibility_verdict(
        dataset=dataset,
        train_segs=train_segs,
        val_segs=val_segs,
        test_segs=test_segs,
        sweep_out=sweep_out,
        diagnostics=diagnostics,
    )
    logger.log("VERDICT", f"{verdict['verdictCode']}: {verdict['verdictTitleZh']}", verdict)

    artifact_paths = write_run_artifacts(
        run_dir=logger.run_dir,
        dataset=dataset,
        train_segs=train_segs,
        val_segs=val_segs,
        test_segs=test_segs,
        sweep_out=sweep_out,
        diagnostics=diagnostics,
        verdict=verdict,
        entry=entry,
        initial_quote_y=initial_capital,
    )
    logger.log(
        "RUN_COMPLETE",
        f"All logs and reports written to {logger.run_dir}",
        {k: str(v) for k, v in artifact_paths.items()},
    )
    return {
        "status": "OK",
        "runDir": str(logger.run_dir),
        "pool": target_pool,
        "verdict": verdict,
        "artifacts": {k: str(v) for k, v in artifact_paths.items()},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="a100_research.cli", description="Google Drive / Local Live -> A100 DLMM Feasibility Runner")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ins = sub.add_parser("inspect", help="Discover study datasets under Google Drive root")
    p_ins.add_argument("--drive-root", required=True)

    p_pre = sub.add_parser("preflight-live", help="Check local ./start.sh & RPC/SDK/config readiness without exposing secrets")
    p_pre.add_argument("--repo-root", default=".")
    p_pre.add_argument("--live-config", default=None)
    p_pre.add_argument("--terminal-config", default=None)

    p_exp = sub.add_parser("export-live", help="Export local data/raw & data/live captures into an A100 Parquet study")
    p_exp.add_argument("--repo-root", default=".")
    p_exp.add_argument("--data-dir", default=None)
    p_exp.add_argument("--output-dir", required=True)
    p_exp.add_argument("--pool", default=None)
    p_exp.add_argument("--study-name", default=None)
    p_exp.add_argument("--idl", default=None)

    p_syn = sub.add_parser("generate-synthetic", help="Create a contract-exact synthetic Drive dataset")
    p_syn.add_argument("--output-dir", required=True)
    p_syn.add_argument("--days", type=int, default=3)
    p_syn.add_argument("--snapshots-per-day", type=int, default=120)
    p_syn.add_argument("--profile", choices=("mixed_profitable", "unprofitable_zero_fee"), default="mixed_profitable")

    p_run = sub.add_parser("run", help="Run GPU parameter sweep, OOS verification, ablations, and report")
    p_run.add_argument("--study-root", required=True)
    p_run.add_argument("--output-dir", required=True)
    p_run.add_argument("--pool", default=None)
    p_run.add_argument("--selection", default=None)
    p_run.add_argument("--entry", choices=("holding", "sol"), default="holding")
    p_run.add_argument("--initial-capital", type=float, default=10.0)
    p_run.add_argument("--device", choices=("auto", "cuda", "cpu"), default="auto")
    p_run.add_argument("--max-configs", type=int, default=256)
    p_run.add_argument("--top-k", type=int, default=12)
    p_run.add_argument("--cache-dir", default=None)
    p_run.add_argument("--purge-seconds", type=int, default=480)
    p_run.add_argument("--seed", type=int, default=42)
    p_run.add_argument("--no-verify-hashes", action="store_true")

    args = parser.parse_args(argv)
    if args.cmd == "inspect":
        studies = discover_studies(Path(args.drive_root))
        print(json.dumps({"driveRoot": args.drive_root, "studies": studies}, indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "preflight-live":
        res = preflight_live_environment(
            repo_root=Path(args.repo_root),
            live_config_path=Path(args.live_config) if args.live_config else None,
            terminal_config_path=Path(args.terminal_config) if args.terminal_config else None,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res["readyForStartSh"] else 1
    if args.cmd == "export-live":
        res = export_live_to_warehouse(
            repo_root=Path(args.repo_root),
            output_dir=Path(args.output_dir),
            data_dir=Path(args.data_dir) if args.data_dir else None,
            pool_filter=args.pool,
            study_name=args.study_name,
            idl_path=Path(args.idl) if args.idl else None,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "generate-synthetic":
        sdir = generate_synthetic_study(
            Path(args.output_dir),
            days=args.days,
            snapshots_per_day=args.snapshots_per_day,
            profile=args.profile,
        )
        print(json.dumps({"status": "OK", "studyRoot": str(sdir)}, indent=2))
        return 0
    if args.cmd == "run":
        res = run_pipeline(
            study_root=Path(args.study_root),
            output_dir=Path(args.output_dir),
            pool=args.pool,
            selection_path=Path(args.selection) if args.selection else None,
            entry=args.entry,
            initial_capital=args.initial_capital,
            device=args.device,
            max_configs=args.max_configs,
            top_k=args.top_k,
            cache_dir=Path(args.cache_dir) if args.cache_dir else None,
            verify_hashes=not args.no_verify_hashes,
            purge_seconds=args.purge_seconds,
            seed=args.seed,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
