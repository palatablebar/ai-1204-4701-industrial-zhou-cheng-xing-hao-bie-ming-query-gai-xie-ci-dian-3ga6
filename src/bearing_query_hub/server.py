"""Pure-stdlib ThreadingHTTPServer API for the bearing alias query rewriting hub."""

from __future__ import annotations

import argparse
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from bearing_query_hub.core.lexicon_db import OptimisticLockError
from bearing_query_hub.edition_gate.contracts import EditionValidationError, WindowOverlapError
from bearing_query_hub.query_ledger.service import QueryLedgerService

ROUTE_TABLE: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "Liveness and SQLite WAL readiness probe"},
    {"method": "GET", "path": "/routes", "summary": "List available API routes"},
    {"method": "POST", "path": "/api/rewrite", "summary": "Rewrite a bearing query under active/canary lexicon"},
    {"method": "GET", "path": "/api/editions", "summary": "List persisted lexicon editions and lock versions"},
    {"method": "POST", "path": "/api/editions/publish", "summary": "Publish or update a lexicon edition"},
    {"method": "POST", "path": "/api/editions/rollback", "summary": "Roll back a lexicon edition and purge cache"},
    {"method": "POST", "path": "/api/editions/evaluate-canary", "summary": "Evaluate canary telemetry guardrails"},
    {"method": "POST", "path": "/api/editions/calibrate", "summary": "Fit and persist independent per-edition calibration parameters"},
    {"method": "GET", "path": "/api/editions/calibration", "summary": "List persisted per-edition calibration parameters"},
    {"method": "GET", "path": "/api/ledger", "summary": "List recent rewrite execution receipts"},
    {"method": "GET", "path": "/api/ledger/verify", "summary": "Verify receipt digests and cache propagation state"},
    {"method": "POST", "path": "/api/cache/inspect", "summary": "Check cache staleness against active fingerprint and config hash"},
)


def dispatch_request(
    service: QueryLedgerService,
    method: str,
    raw_path: str,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Pure HTTP request dispatcher supporting unit testing without binding sockets."""
    parsed_url = urlparse(raw_path)
    path = parsed_url.path.rstrip("/") or "/"
    query = parse_qs(parsed_url.query)
    payload = body if isinstance(body, dict) else {}
    verb = method.upper()

    try:
        if verb == "GET" and path == "/healthz":
            editions = service.edition_gate.list_editions()
            return 200, {
                "status": "ok",
                "config_hash": service.config_hash,
                "edition_count": len(editions),
                "cache_entries": service.db.count_cache_entries(),
            }

        if verb == "GET" and path == "/routes":
            return 200, {"routes": list(ROUTE_TABLE)}

        if verb == "GET" and path == "/api/editions":
            editions = [ed.to_dict() for ed in service.edition_gate.list_editions()]
            return 200, {"editions": editions, "count": len(editions)}

        if verb == "GET" and path == "/api/editions/calibration":
            calibrations = [item.to_dict() for item in service.list_edition_calibrations()]
            return 200, {"calibrations": calibrations, "count": len(calibrations)}

        if verb == "POST" and path == "/api/editions/calibrate":
            ed_id = str(payload["edition_id"])
            samples = list(payload.get("samples", []))
            if not isinstance(samples, list) or not samples:
                raise ValueError("field 'samples' must be a non-empty list of calibration eval records")
            report = service.calibrate_edition(edition_id=ed_id, eval_samples=samples)
            return 200, {"calibration_report": report.to_dict()}

        if verb == "GET" and path == "/api/ledger":
            limit = int(query.get("limit", ["50"])[0])
            receipts = service.list_receipts(limit=limit)
            events = [e.to_dict() for e in service.list_propagation_events(limit=limit)]
            return 200, {"receipts": receipts, "propagation_events": events}

        if verb == "GET" and path == "/api/ledger/verify":
            verification = service.verify_ledger()
            return (200 if verification.ok else 409), verification.to_dict()

        if verb == "POST" and path == "/api/rewrite":
            receipt = service.execute_rewrite(
                raw_query=payload.get("raw_query"),
                tenant_id=str(payload.get("tenant_id", "api-tenant")),
                query_id=str(payload.get("query_id", "api-q1")),
                timestamp=payload.get("timestamp"),
                force_edition_id=payload.get("force_edition_id"),
            )
            return 200, {"receipt": receipt.to_dict()}

        if verb == "POST" and path == "/api/editions/publish":
            edition = service.publish_edition(
                edition_id=str(payload["edition_id"]),
                status=str(payload.get("status", "canary")),
                effective_start=str(payload["effective_start"]),
                effective_end=str(payload["effective_end"]),
                canary_ratio=float(payload.get("canary_ratio", 0.25)),
                aliases=list(payload.get("aliases", [])),
                notes=str(payload.get("notes", "")),
                expected_lock_version=payload.get("expected_lock_version"),
            )
            return 201, {"edition": edition.to_dict()}

        if verb == "POST" and path == "/api/editions/rollback":
            decision = service.rollback_edition(
                edition_id=str(payload["edition_id"]),
                expected_lock_version=int(payload["expected_lock_version"]),
                reason=str(payload.get("reason", "api_manual_rollback")),
            )
            return 200, {"rollback": decision.to_dict()}

        if verb == "POST" and path == "/api/editions/evaluate-canary":
            decision = service.evaluate_canary(str(payload["edition_id"]))
            return 200, {"rollback": decision.to_dict()}

        if verb == "POST" and path == "/api/cache/inspect":
            ed_id = str(payload["edition_id"])
            edition = service.edition_gate.get_edition(ed_id)
            if edition is None:
                return 404, {"error": "NotFound", "message": f"Edition {ed_id} not found"}
            parsed = service.parser.parse(payload.get("raw_query", ""))
            calibration = service.get_edition_calibration(edition.edition_id)
            lookup = service.rollback_guard.lookup_cache(
                normalized_query=parsed.normalized_text or "__EMPTY__",
                edition_id=edition.edition_id,
                edition_fingerprint=edition.fingerprint,
                config_hash=service.config_hash,
                calibration_fingerprint=(
                    calibration.calibration_fingerprint if calibration is not None else None
                ),
            )
            return 200, {"cache_lookup": lookup.to_dict()}

        return 404, {"error": "NotFound", "message": f"No route for {verb} {path}"}
    except OptimisticLockError as exc:
        return 409, {"error": "OptimisticLockError", "message": str(exc)}
    except WindowOverlapError as exc:
        return 409, {"error": "WindowOverlapError", "message": str(exc)}
    except EditionValidationError as exc:
        return 400, {"error": "EditionValidationError", "message": str(exc)}
    except KeyError as exc:
        return 400, {"error": "MissingOrUnknownField", "message": str(exc)}
    except ValueError as exc:
        return 400, {"error": "ValueError", "message": str(exc)}


def create_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    db_path: str | Path = "./data/bearing_lexicon.sqlite3",
    policy_path: str | Path | None = None,
    seed_path: str | Path | None = None,
) -> ThreadingHTTPServer:
    """Instantiate a ThreadingHTTPServer backed by QueryLedgerService."""
    service = QueryLedgerService(db_path=db_path, policy_path=policy_path)
    if seed_path and Path(seed_path).is_file():
        service.seed_editions(seed_path)

    class BearingHubHandler(BaseHTTPRequestHandler):
        def _send_json(self, status_code: int, data: dict[str, Any]) -> None:
            encoded = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:
            code, resp = dispatch_request(service, "GET", self.path)
            self._send_json(code, resp)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                body = json.loads(raw_body.decode("utf-8")) if raw_body.strip() else {}
            except json.JSONDecodeError as exc:
                self._send_json(400, {"error": "InvalidJSON", "message": str(exc)})
                return
            code, resp = dispatch_request(service, "POST", self.path, body=body)
            self._send_json(code, resp)

        def log_message(self, fmt: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer((host, int(port)), BearingHubHandler)
    return server


def main() -> int:
    root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description="Run Bearing Query Hub HTTP API server")
    parser.add_argument("--host", default=os.environ.get("BEARING_HUB_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("BEARING_HUB_PORT", "8000")))
    parser.add_argument("--db", default=os.environ.get("BEARING_HUB_DB", str(root / "data" / "bearing_lexicon.sqlite3")))
    parser.add_argument(
        "--policy",
        default=os.environ.get("BEARING_HUB_POLICY", str(root / "configs" / "lexicon_policy.json")),
    )
    parser.add_argument(
        "--seed",
        default=os.environ.get("BEARING_HUB_SEED_DATA", str(root / "sample_data" / "bearing_editions.json")),
    )
    args = parser.parse_args()
    httpd = create_server(
        host=args.host,
        port=args.port,
        db_path=args.db,
        policy_path=args.policy,
        seed_path=args.seed,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
