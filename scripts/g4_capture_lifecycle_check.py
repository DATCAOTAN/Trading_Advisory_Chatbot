"""Read-only boundary/lifecycle gate for an authentic G4 CAPTURE_ONLY schedule.

No trade simulation, no closure synthesis, no policy or native execution authority.
"""
import argparse
import csv
import hashlib
import json
import io
import re
from datetime import datetime, timezone
from pathlib import Path


def read_rows(path):
    with path.open("rb") as stream:
        raw = stream.read(12 * 1024 * 1024 + 1)
    if len(raw) > 12 * 1024 * 1024:
        raise ValueError("LIFECYCLE_INPUT_TOO_LARGE")
    return list(csv.reader(io.StringIO(raw.decode("utf-8-sig")), strict=True)), hashlib.sha256(raw).hexdigest()


def analyze(schedule_path, capture_path):
    rows, schedule_pin = read_rows(schedule_path)
    if len(rows) < 3 or len(rows[0]) != 9 or rows[0][0] != "SIGNAL_CAPTURE_V1" or rows[-1] != ["END"]:
        raise ValueError("SCHEDULE_CONTRACT_INVALID")
    header = rows[0]
    if (header[2] != "CONTINUOUS" or not re.fullmatch(r"[a-f0-9]{64}", header[1])
            or not header[3] or not all(item.isdigit() for item in header[4:])
            or int(header[4]) <= 0 or not 0 < int(header[8]) <= 100000
            or len(rows) - 2 != int(header[8])):
        raise ValueError("SCHEDULE_COVERAGE_MISMATCH")
    start, end = int(header[5]), int(header[6])
    if not 0 < start < int(header[7]) < end:
        raise ValueError("SCHEDULE_WINDOW_INVALID")
    events = []
    previous = start
    for expected_idx, row in enumerate(rows[1:-1]):
        if (len(row) != 4 or not row[0].isdigit() or not row[1].isdigit()
                or int(row[1]) != expected_idx or row[2] not in ("ENTRY", "EXIT") or row[3] not in ("0", "1")):
            raise ValueError("SCHEDULE_ROW_INVALID")
        timestamp = int(row[0])
        if not start < timestamp <= end or timestamp < previous:
            raise ValueError("SCHEDULE_TIME_INVALID")
        previous = timestamp
        if row[3] == "1":
            events.append({"time_utc": datetime.fromtimestamp(int(row[0]), timezone.utc).isoformat(),
                           "action": row[2], "index": expected_idx, "timestamp": int(row[0])})
    records, capture_pin = read_rows(capture_path)
    if (not records or len(records[0]) != 7 or records[0][0] != "CAPTURE_META" or records[-1] != ["CAPTURE_COMPLETE"]
            or records[0][1] != header[1] or records[0][2] != header[2] or records[0][4] != header[3]):
        raise ValueError("CAPTURE_BINDING_OR_COMPLETION_INVALID")
    if any(not row or (row[0] == "SIGNAL" and (len(row) != 6 or not all(row[i].isdigit() for i in (1, 2, 4, 5))
               or int(row[5]) <= int(row[2]) * 1000)) for row in records):
        raise ValueError("CAPTURE_SIGNAL_SCHEMA_INVALID")
    actual = [(int(row[2]), int(row[1]), row[3], row[4]) for row in records if row[0] == "SIGNAL"]
    expected = [(int(row[0]), int(row[1]), row[2], row[3]) for row in rows[1:-1]]
    if actual != expected:
        raise ValueError("CAPTURE_SIGNAL_ROWS_NOT_MATCHED")
    # Triggered ENTRY/EXIT observations alone do not prove broker fills.
    # Keep a conservative pending-entry ledger to prevent unsupported flat-end claims.
    pending = []
    unmatched_exit_signals = []
    for item in events:
        if item["action"] == "ENTRY":
            pending.append(item)
        elif pending:
            pending.pop(0)
        else:
            unmatched_exit_signals.append(item)
    return {
        "schema_version": "g4-capture-lifecycle-boundary-readonly/v1",
        "scope": "CAPTURE_ONLY_SIGNAL_OBSERVATIONS_NOT_FILLED_TRADES",
        "schedule_sha256": schedule_pin,
        "capture_sha256": capture_pin,
        "window_start_utc": datetime.fromtimestamp(start, timezone.utc).isoformat(),
        "window_end_utc": datetime.fromtimestamp(end, timezone.utc).isoformat(),
        "observations": len(expected),
        "triggered_entry_count": sum(e["action"] == "ENTRY" for e in events),
        "triggered_exit_count": sum(e["action"] == "EXIT" for e in events),
        "unmatched_exit_observations": unmatched_exit_signals,
        "unmatched_entry_observations": pending,
        "flat_at_end_proven": False,
        "actual_position_state": "UNKNOWN_CAPTURE_ONLY",
        "full_backtest_boundary_readiness": "BLOCKED_UNMATCHED_ENTRY_OBSERVATION" if pending else "NOT_PROVEN_BY_CAPTURE",
        "boundary_scope": "CLOSED_TRADE_PASS_ONLY; CONTINUOUS_OPEN_END_REMAINS_INCONCLUSIVE",
        "tick_parity_revalidated": False,
        "financial_fidelity": "NOT_CERTIFIED",
        "policy": "NEVER_FORCE_CLOSE_OR_ASSUME_SWAP_ZERO",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schedule", type=Path, required=True)
    parser.add_argument("--capture", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = analyze(args.schedule, args.capture)
    with args.out.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(result, indent=2, ensure_ascii=False) + "\n")
    print(result["full_backtest_boundary_readiness"],
          "pending_entries=", len(result["unmatched_entry_observations"]),
          "output=", args.out)


if __name__ == "__main__":
    main()
