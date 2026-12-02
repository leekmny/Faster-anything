"""Queryable SQLite columns and immutable private receipts for each domain entity."""

import re
import sqlite3

from fasteranything.contracts import compute_request_sha256


_EXCHANGE = {
    "operation": "TEXT",
    "phase": "TEXT",
    "status": "TEXT",
    "fixture": "INTEGER",
    "request_sha256": "TEXT",
    "source_sha256": "TEXT",
    "contract_sha256": "TEXT",
    "plan_sha256": "TEXT",
    "target_set_sha256": "TEXT",
}
COLUMNS = {
    "source_snapshot": {"manifest_sha256": "TEXT", "file_count": "INTEGER"},
    "target": {"language": "TEXT"},
    "candidate": {
        "manifest_sha256": "TEXT",
        "wrapper_sha256": "TEXT",
        "binary_sha256": "TEXT",
        "build_sha256": "TEXT",
    },
    "attempt": {"attempt_number": "INTEGER", "repair_number": "INTEGER", "language": "TEXT"},
    "build": {"status": "TEXT", "exit_code": "INTEGER", "artifact_count": "INTEGER"},
    "static_result": dict(_EXCHANGE),
    "dynamic_result": dict(_EXCHANGE),
    "benchmark": dict(_EXCHANGE),
    "decision": {"outcome": "TEXT", "threshold": "REAL", "fixture": "INTEGER"},
    "patch": {"file_count": "INTEGER"},
}


def install(con: sqlite3.Connection) -> None:
    for table, columns in COLUMNS.items():
        con.execute(f"""CREATE TABLE IF NOT EXISTS {table} (
            job_id TEXT REFERENCES job, record_id TEXT, candidate_id TEXT, receipt_sha256 TEXT NOT NULL,
            {", ".join(f"{name} {type_}" for name, type_ in columns.items())},
            PRIMARY KEY(job_id,record_id))""")
        existing = {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
        for col, type_ in columns.items():
            if col not in existing:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {type_}")


def _hash(value):
    return value if isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value) else None


def _enum(value, allowed):
    return value if isinstance(value, str) and value in allowed else None


def columns_for(kind: str, data: dict) -> dict:
    if kind == "source_snapshot":
        return {"manifest_sha256": compute_request_sha256(data), "file_count": len(data["files"])}
    if kind == "candidate":
        return {
            "manifest_sha256": compute_request_sha256(data["candidate_manifest"]),
            **{
                field + "_sha256": _hash(data[field]["sha256"])
                for field in ("wrapper", "binary", "build")
            },
        }
    if kind in {"attempt", "target"}:
        fields = {
            "language": _enum(data.get("language"), {"Rust", "Go", "C++", "rust", "go", "cpp"})
        }
        if kind == "attempt":
            for field, source in (("attempt_number", "number"), ("repair_number", "repair")):
                fields[field] = data.get(source) if type(data.get(source)) is int else None
        return fields
    if kind == "build":
        return {
            "status": _enum(data.get("status"), {"BUILT", "FAILED", "CANCELLED", "BLOCKED"}),
            "exit_code": data["exit_code"] if type(data.get("exit_code")) is int else None,
            "artifact_count": len(data.get("artifacts", [])),
        }
    if kind in {"static_result", "dynamic_result", "benchmark"}:
        req, rsp = data["request"], data["response"]
        p, r = req["payload"], rsp["payload"]
        return {
            "operation": _enum(p.get("operation", "run"), {"prepare", "run"}),
            "phase": _enum(
                p.get("phase", data.get("phase")),
                {"public_repair", "selection", "final_confirmation"},
            ),
            "status": _enum(
                rsp["status"],
                {
                    "PASS",
                    "FAIL",
                    "INDETERMINATE",
                    "ERROR",
                    "UNSUPPORTED",
                    "COMPLETED",
                    "INCONCLUSIVE",
                    "CANCELLED",
                },
            ),
            "fixture": rsp["fixture"] is True,
            "request_sha256": _hash(req["request_sha256"]),
            "source_sha256": _hash(req["source_manifest_sha256"]),
            "contract_sha256": _hash(req["semantic_contract_sha256"]),
            "target_set_sha256": _hash(req["target_set_sha256"]),
            "plan_sha256": _hash(
                req["test_plan_sha256"]
                or req["benchmark_plan_sha256"]
                or r.get("test_plan_sha256")
                or r.get("benchmark_plan_sha256")
            ),
        }
    if kind == "decision":
        from fasteranything.contracts import Outcome

        return {
            "outcome": _enum(data.get("outcome"), set(Outcome)),
            "fixture": data.get("fixture") is True,
            "threshold": data.get("threshold")
            if type(data.get("threshold")) in (int, float)
            else None,
        }
    return {"file_count": len(data["entries"])}
