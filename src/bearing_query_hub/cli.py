"""Command-line interface for the industrial bearing alias query rewriting hub."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Sequence

from bearing_query_hub.query_ledger.service import QueryLedgerService


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _default_policy_path() -> Path:
    return _project_root() / "configs" / "lexicon_policy.json"


def _default_sample_dir() -> Path:
    return _project_root() / "sample_data"


def _create_service(db_path: str | None, policy_path: str | None) -> tuple[QueryLedgerService, Path]:
    if db_path:
        target_db = Path(db_path)
    else:
        tmp_dir = Path(tempfile.mkdtemp(prefix="bearing_hub_cli_"))
        target_db = tmp_dir / "lexicon.sqlite3"
    policy = Path(policy_path) if policy_path else _default_policy_path()
    svc = QueryLedgerService(db_path=target_db, policy_path=policy)
    return svc, target_db


def _cmd_demo(args: argparse.Namespace) -> dict[str, Any]:
    svc, db_file = _create_service(args.db, args.policy)
    sample_dir = _default_sample_dir()
    base_data_path = sample_dir / "bearing_editions.json"
    canary_path = sample_dir / "canary_rollback_scenario.json"

    seeded = svc.seed_editions(base_data_path)
    base_data = json.loads(base_data_path.read_text(encoding="utf-8"))
    canary_data = json.loads(canary_path.read_text(encoding="utf-8"))

    baseline_receipts = []
    for item in base_data.get("demo_queries", []):
        rcpt = svc.execute_rewrite(
            raw_query=item["raw_query"],
            tenant_id=item["tenant_id"],
            query_id=item["query_id"],
            timestamp=item["timestamp"],
        )
        baseline_receipts.append(rcpt.to_dict())

    # Publish canary edition and run probe queries
    c_ed = canary_data["canary_edition"]
    published_canary = svc.publish_edition(
        edition_id=c_ed["edition_id"],
        status=c_ed["status"],
        effective_start=c_ed["effective_start"],
        effective_end=c_ed["effective_end"],
        canary_ratio=float(c_ed["canary_ratio"]),
        aliases=list(c_ed["aliases"]),
        notes=str(c_ed.get("notes", "")),
        expected_lock_version=0,
    )
    canary_receipts = [
        svc.execute_rewrite(
            raw_query=q["raw_query"],
            tenant_id=q["tenant_id"],
            query_id=q["query_id"],
            timestamp=q["timestamp"],
            force_edition_id=published_canary.edition_id,
        ).to_dict()
        for q in canary_data.get("probe_queries", [])
    ]

    # Inject anomaly telemetry and verify automated rollback guard
    for evt in canary_data.get("anomaly_telemetry", []):
        svc.db.record_telemetry(
            edition_id=evt["edition_id"],
            query_id=evt["query_id"],
            is_ood=bool(evt["is_ood"]),
            has_error=bool(evt["has_error"]),
            calibrated_confidence=float(evt["calibrated_confidence"]),
        )
    rollback_verdict = svc.evaluate_canary(published_canary.edition_id)

    post_rollback = svc.execute_rewrite(
        raw_query="180205 电机轴承",
        tenant_id="t-alpha",
        query_id="post-rb-01",
        timestamp="2026-03-15T10:30:00Z",
    )
    verification = svc.verify_ledger()

    return {
        "mode": "demo",
        "db_path": str(db_file),
        "seeded_editions": seeded,
        "baseline_rewrites": baseline_receipts,
        "canary_edition": published_canary.to_dict(),
        "canary_probes": canary_receipts,
        "rollback_decision": rollback_verdict.to_dict(),
        "post_rollback_receipt": post_rollback.to_dict(),
        "ledger_verification": verification.to_dict(),
    }


def _cmd_degraded(args: argparse.Namespace) -> dict[str, Any]:
    svc, db_file = _create_service(args.db, args.policy)
    sample_dir = _default_sample_dir()
    svc.seed_editions(sample_dir / "bearing_editions.json")
    dirty_data = json.loads((sample_dir / "dirty_degraded_queries.json").read_text(encoding="utf-8"))

    outcomes = []
    for rec in dirty_data.get("records", []):
        rcpt = svc.execute_rewrite(
            raw_query=rec["raw_query"],
            tenant_id=rec["tenant_id"],
            query_id=rec["query_id"],
            timestamp=rec["timestamp"],
        )
        outcomes.append(
            {
                "query_id": rec["query_id"],
                "expected_behavior": rec["expected_behavior"],
                "decision": rcpt.decision,
                "top_canonical": rcpt.top_canonical,
                "calibrated_confidence": round(rcpt.calibrated_confidence, 4),
                "ood_reason": rcpt.ood_reason,
                "raw_highlights": list(rcpt.raw_highlights),
            }
        )
    verification = svc.verify_ledger()
    return {
        "mode": "degraded",
        "db_path": str(db_file),
        "processed_count": len(outcomes),
        "ood_rejected_count": sum(1 for o in outcomes if o["decision"] == "OOD_REJECT"),
        "accepted_count": sum(1 for o in outcomes if o["decision"] == "ACCEPT"),
        "outcomes": outcomes,
        "ledger_verification": verification.to_dict(),
    }


def _cmd_publish(args: argparse.Namespace) -> dict[str, Any]:
    svc, _ = _create_service(args.db, args.policy)
    aliases: list[dict[str, Any]] = []
    if args.aliases_file:
        payload = json.loads(Path(args.aliases_file).read_text(encoding="utf-8"))
        aliases = payload if isinstance(payload, list) else list(payload.get("aliases", []))
    edition = svc.publish_edition(
        edition_id=args.edition_id,
        status=args.status,
        effective_start=args.start,
        effective_end=args.end,
        canary_ratio=float(args.canary_ratio),
        aliases=aliases,
        notes=args.notes,
        expected_lock_version=args.lock_version,
    )
    return {"action": "publish", "edition": edition.to_dict()}


def _cmd_rollback(args: argparse.Namespace) -> dict[str, Any]:
    svc, _ = _create_service(args.db, args.policy)
    decision = svc.rollback_edition(
        edition_id=args.edition_id,
        expected_lock_version=args.lock_version,
        reason=args.reason,
    )
    return {"action": "rollback", "rollback": decision.to_dict()}


def _cmd_rewrite(args: argparse.Namespace) -> dict[str, Any]:
    svc, _ = _create_service(args.db, args.policy)
    if args.seed:
        svc.seed_editions(args.seed)
    elif not svc.edition_gate.list_editions():
        svc.seed_editions(_default_sample_dir() / "bearing_editions.json")
    receipt = svc.execute_rewrite(
        raw_query=args.query,
        tenant_id=args.tenant,
        query_id=args.query_id,
        timestamp=args.timestamp,
        force_edition_id=args.edition_id,
    )
    return {"action": "rewrite", "receipt": receipt.to_dict()}


def _cmd_calibrate(args: argparse.Namespace) -> dict[str, Any]:
    svc, _ = _create_service(args.db, args.policy)
    eval_path = Path(args.eval_file)
    payload = json.loads(eval_path.read_text(encoding="utf-8"))
    samples = payload.get("samples", payload) if isinstance(payload, dict) else payload
    if not isinstance(samples, list) or not samples:
        raise ValueError(f"calibration eval file {eval_path} contains no samples")
    report = svc.calibrate_edition(edition_id=args.edition_id, eval_samples=list(samples))
    return {"action": "calibrate", "calibration_report": report.to_dict()}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bearing-query-hub",
        description="Industrial bearing alias query rewriting and canary lexicon rollout CLI",
    )
    parser.add_argument("--db", help="Path to SQLite WAL database file")
    parser.add_argument("--policy", help="Path to lexicon_policy.json")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run end-to-end baseline rewrite, canary publish, and rollback demo")
    sub.add_parser("degraded", help="Run dirty/fullwidth/emoji/OOD degraded query suite")

    p_pub = sub.add_parser("publish", help="Publish or update a lexicon edition with optimistic locking")
    p_pub.add_argument("--edition-id", required=True)
    p_pub.add_argument("--status", default="canary", choices=["draft", "canary", "active"])
    p_pub.add_argument("--start", required=True, help="Effective window start (UTC ISO-8601)")
    p_pub.add_argument("--end", required=True, help="Effective window end (UTC ISO-8601)")
    p_pub.add_argument("--canary-ratio", type=float, default=0.25)
    p_pub.add_argument("--lock-version", type=int, default=0)
    p_pub.add_argument("--aliases-file", help="Optional JSON file containing alias rules")
    p_pub.add_argument("--notes", default="")

    p_rb = sub.add_parser("rollback", help="Roll back a lexicon edition and purge stale cache")
    p_rb.add_argument("--edition-id", required=True)
    p_rb.add_argument("--lock-version", type=int, required=True)
    p_rb.add_argument("--reason", default="cli_manual_rollback")

    p_rw = sub.add_parser("rewrite", help="Rewrite a single bearing procurement query")
    p_rw.add_argument("--query", required=True)
    p_rw.add_argument("--tenant", default="plant-default")
    p_rw.add_argument("--query-id", default="cli-q1")
    p_rw.add_argument("--timestamp", default="2026-03-15T09:00:00Z")
    p_rw.add_argument("--edition-id", default=None)
    p_rw.add_argument("--seed", default=None, help="Optional JSON seed file path")

    p_cal = sub.add_parser(
        "calibrate",
        help="Fit and persist independent per-edition temperature and OOD boundary calibration",
    )
    p_cal.add_argument("--edition-id", required=True)
    p_cal.add_argument(
        "--eval-file",
        required=True,
        help="JSON file with labeled samples ({\"samples\": [...]} or a bare list)",
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "demo": _cmd_demo,
        "degraded": _cmd_degraded,
        "publish": _cmd_publish,
        "rollback": _cmd_rollback,
        "rewrite": _cmd_rewrite,
        "calibrate": _cmd_calibrate,
    }
    try:
        output = handlers[args.command](args)
    except Exception as exc:
        print(json.dumps({"error": type(exc).__name__, "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
