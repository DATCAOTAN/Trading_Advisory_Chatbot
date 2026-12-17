"""Prepare and normalize one bounded Tester replay. Never start or attest a run."""
import csv
from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP, localcontext
import io
import os
from pathlib import Path
import re

from ..market.timeframes import timeframe_duration_seconds
from .data_integration import cost_readiness, historical_requests
from .evidence_verification import ApprovedHistoricalSource, MT5_SOURCE
from .historical_dataset import canonical_bytes, checksum, load_dataset, utc
from .historical_signals import inspect_signal_request, load_signal_result
from .input_package import _local, _publish
from .native_backtest import _number, _object, _performance, _pin, readiness


MODE = "VERIFIED_SIGNAL_REPLAY_BACKTEST"
PROFILE = "FIXED_VOLUME_ABSOLUTE_BRACKET_FLAT_ONLY_V1"
RELATIVE_PROFILE = "FIXED_VOLUME_ENTRY_RELATIVE_BRACKET_FLAT_ONLY_V1"
EXPERT = Path(__file__).resolve().parents[4] / "tools/mt5_bridge/research/SignalReplay.mq5"


def prepare_capture(root, proposal, record, *, tester_assumptions, now):
    """Prepare non-financial tick/signal capture; never waive a FULL_BACKTEST gate."""
    from .data_integration import approved_sources, dataset_folder
    descriptor, _ = inspect_signal_request(root, proposal, record, now=now)
    run = record.get("signal_run", {})
    if run.get("status") != "PASS" or run.get("request_sha256") != descriptor["request_sha256"]:
        raise ValueError("BACKTEST_APPROVED_SIGNALS_REQUIRED")
    result = load_signal_result(root, descriptor, run["result_sha256"])
    if result["status"] != "EVALUATED" or result["unresolved_rules"]:
        raise ValueError("BACKTEST_CAPTURE_SIGNALS_UNRESOLVED")
    requests, missing = historical_requests(proposal)
    receipt = record.get("pilot_tick_review", {})
    if (missing or len(requests) != 1 or receipt.get("revision_id") != proposal.head.revision_id
            or receipt.get("scope") != proposal.scope.model_dump(mode="json")
            or receipt.get("purpose") != "BOUNDED_REPLAY_REQUIRES_NATIVE_TICK_COMPARISON"):
        raise ValueError("BACKTEST_REPLAY_APPROVED_TICK_SOURCE_REQUIRED")
    request = requests[0]
    if request.export.timeframe != "M1":
        raise ValueError("BACKTEST_CAPTURE_VERIFIED_M1_IMPORT_REQUIRED")
    start, split, end = (int(utc(value).timestamp()) for value in (request.start, request.split, request.end))
    tick = receipt["tick"]
    tick_source = ApprovedHistoricalSource(dataset_folder(root, tick["dataset_id"]), tick["manifest_sha256"], proposal.scope)
    manifest, quotes = _approved_ticks(tick_source, proposal.scope, request.export,
        {"tick_dataset_sha256": tick["data_sha256"]}, start, end, now)
    _, raw_ticks = load_dataset(tick_source.folder, require_verified=False, expected_manifest_checksum=tick["manifest_sha256"])
    sources = approved_sources(root, record, proposal.scope)
    source = next((s for s in sources if s.folder.name == descriptor["inputs"][0]["dataset_id"]), None)
    if source is None or len(descriptor["inputs"]) != 1:
        raise ValueError("RESEARCH_SOURCE_NOT_APPROVED")
    bars_manifest, bars = load_dataset(source.folder, expected_manifest_checksum=source.manifest_checksum)
    if (bars_manifest["data_checksum"] != descriptor["inputs"][0]["data_sha256"]
            or bars_manifest["request"]["timeframe"] != "M1"):
        raise ValueError("BACKTEST_CAPTURE_VERIFIED_M1_IMPORT_REQUIRED")
    if len(raw_ticks) > 100000 or len(bars) > 100000:
        raise ValueError("BACKTEST_CAPTURE_IMPORT_LIMIT_EXCEEDED")
    if (set(tester_assumptions) != {"initial_deposit", "currency", "leverage"}
            or _number(tester_assumptions["initial_deposit"]) <= 0
            or not re.fullmatch("[A-Z]{3}", tester_assumptions["currency"])
            or type(tester_assumptions["leverage"]) is not int or tester_assumptions["leverage"] <= 0):
        raise ValueError("BACKTEST_CAPTURE_TESTER_ASSUMPTIONS_REQUIRED")
    def stamp(time_msc):
        value = datetime.fromtimestamp(time_msc // 1000, timezone.utc)
        return value.strftime("%Y.%m.%d"), value.strftime("%H:%M:%S") + f".{time_msc % 1000:03d}"
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, delimiter="\t", lineterminator="\n")
    writer.writerow(["<DATE>", "<TIME>", "<BID>", "<ASK>", "<LAST>", "<VOLUME>"])
    for row in raw_ticks:
        writer.writerow([*stamp(row["time_msc"]), row["bid"], row["ask"], row["last"], 0])
    ticks_tsv = stream.getvalue()
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, delimiter="\t", lineterminator="\n")
    writer.writerow(["<DATE>", "<TIME>", "<OPEN>", "<HIGH>", "<LOW>", "<CLOSE>", "<TICKVOL>", "<VOL>", "<SPREAD>"])
    for row in bars:
        date, time = stamp(row["time"] * 1000)
        writer.writerow([date, time[:8], *[row[name] for name in
            ("open", "high", "low", "close", "tick_volume", "real_volume", "spread")]])
    bars_tsv = stream.getvalue()
    rows = replay_signals(result, "CONTINUOUS")
    if not rows or len(rows) > 100000:
        raise ValueError("BACKTEST_CAPTURE_IMPORT_LIMIT_EXCEEDED")
    custom_symbol = "G4CAP_" + tick["data_sha256"][:12]
    times = [row[0] for row in quotes]
    left, right = bisect_left(times, start * 1000), bisect_left(times, end * 1000)
    capture_scope = {"start": start, "end": end, "split": split, "signals": rows, "ticks": quotes[left:right + 1]}
    strategy = {"schema_version": "r1-native-capture/v1", "purpose": "CAPTURE_ONLY", "execution_allowed": False,
        "simulate_orders": False, "financial_certification": False, "signal_request": descriptor,
        "signal_sha256": run["result_sha256"], "tick_source": tick, "archive_status": "PARTIAL",
        "bars_manifest_sha256": source.manifest_checksum, "custom_symbol": custom_symbol,
        "clock_mapping": "ARCHIVE_EPOCH_IDENTITY_NOT_BROKER_UTC_OFFSET", "broker_utc_offset": None,
        "tick_volume": "UNAVAILABLE_PROTOCOL_ZERO_PLACEHOLDER_NOT_OBSERVED_VOLUME",
        "flags": "ORIGINAL_ARCHIVE_PRESERVED_TERMINAL_RECALCULATES_IMPORT_FLAGS",
        "tick_count": len(raw_ticks), "bar_count": len(bars), "tester_assumptions": tester_assumptions,
        "source_sha256": checksum(EXPERT.read_bytes()),
        "decimal_source_sha256": checksum(EXPERT.with_name("ParityDecimal.mqh").read_bytes()),
        "ticks_tsv_sha256": checksum(ticks_tsv.encode()),
        "bars_tsv_sha256": checksum(bars_tsv.encode()), "capture_sha256": checksum(canonical_bytes(capture_scope)),
        "OOS": "DIAGNOSTIC_NOT_INDEPENDENT"}
    pin = checksum(canonical_bytes(strategy))
    schedule = _csv([["SIGNAL_CAPTURE_V1", pin, "CONTINUOUS", custom_symbol, 60, start, end, split, len(rows)],
        *[(row["signal_time"], index, row["action"], int(row["triggered"])) for index, row in enumerate(rows)], ["END"]])
    files = {"ticks.tsv": ticks_tsv, "bars.tsv": bars_tsv, "replay_schedule.csv": schedule,
        "source_ticks.jsonl": (tick_source.folder / "data.jsonl").read_bytes().decode("utf-8"),
        "SignalReplay.mq5": EXPERT.read_bytes().decode("utf-8"),
        "ParityDecimal.mqh": EXPERT.with_name("ParityDecimal.mqh").read_bytes().decode("utf-8"),
        "SignalReplay.set": "ApprovedResearchReplay=false\nCaptureOnly=true\n",
        "capture.ini": _tester_ini(custom_symbol, "M1", "CAPTURE", start, end,
            {**tester_assumptions, "server_utc_offset_seconds": 0})}
    return {"strategy": strategy, "strategy_sha256": pin, "capture": capture_scope, "files": files,
        "file_sha256": {name: checksum(value.encode()) for name, value in files.items()},
        "status": "PREPARED_NOT_GUEST_VERIFIED", "blockers": ["CUSTOM_SYMBOL_IMPORT_ROUNDTRIP_NOT_VERIFIED",
            "UPDATED_NATIVE_BINARY_NOT_COMPILED", "SEPARATE_NATIVE_RUN_APPROVAL_REQUIRED"]}


def normalize_capture(package, capture):
    """Compare bytes only; no native attestation, fills or financial certification."""
    strategy = package["strategy"]
    if (strategy.get("purpose") != "CAPTURE_ONLY" or strategy.get("simulate_orders") is not False
            or strategy.get("financial_certification") is not False or strategy.get("execution_allowed") is not False
            or checksum(canonical_bytes(strategy)) != package["strategy_sha256"]
            or checksum(canonical_bytes(package["capture"])) != strategy.get("capture_sha256")
            or not isinstance(capture, bytes) or len(capture) > 12 * 1024 * 1024
            or any(checksum(package["files"][name].encode()) != pin for name, pin in (
                ("ticks.tsv", strategy["ticks_tsv_sha256"]), ("bars.tsv", strategy["bars_tsv_sha256"]),
                ("SignalReplay.mq5", strategy["source_sha256"]), ("ParityDecimal.mqh", strategy["decimal_source_sha256"]),
                ("source_ticks.jsonl", strategy["tick_source"]["data_sha256"])))
            or any(checksum(value.encode()) != package["file_sha256"].get(name) for name, value in package["files"].items())):
        raise ValueError("BACKTEST_CAPTURE_BINDING_INVALID")
    rows = list(csv.reader(io.StringIO(capture.decode("ascii")), strict=True))
    if (len(rows) < 2 or rows[-1] != ["CAPTURE_COMPLETE"] or len(rows[0]) != 7
            or rows[0][:3] != ["CAPTURE_META", package["strategy_sha256"], "CONTINUOUS"]
            or rows[0][4] != strategy["custom_symbol"] or not rows[0][3].isdigit() or int(rows[0][3]) <= 0):
        raise ValueError("BACKTEST_CAPTURE_INCOMPLETE")
    expected = package["capture"]
    ticks, signals, boundaries = expected["ticks"], expected["signals"], set()
    times = [tick[0] for tick in ticks]
    tick_index = signal_index = 0
    for row in rows[1:-1]:
        if row and row[0] == "TICK" and len(row) == 4:
            if tick_index >= len(ticks) or [int(row[1]), *map(_number, row[2:])] != [ticks[tick_index][0], *map(_number, ticks[tick_index][1:])]:
                raise ValueError("BACKTEST_CAPTURE_NATIVE_TICK_MISMATCH")
            tick_index += 1
        elif row and row[0] == "SIGNAL" and len(row) == 6:
            if signal_index >= len(signals):
                raise ValueError("BACKTEST_CAPTURE_SIGNAL_MISMATCH")
            signal = signals[signal_index]
            index = bisect_right(times, signal["signal_time"] * 1000)
            if (index == len(ticks) or [int(row[1]), int(row[2]), row[3], int(row[4]), int(row[5])] !=
                    [signal_index, signal["signal_time"], signal["action"], int(signal["triggered"]), times[index]]):
                raise ValueError("BACKTEST_CAPTURE_SIGNAL_MISMATCH")
            signal_index += 1
        elif row and row[0] == "CAPTURE_BOUNDARY" and len(row) == 5:
            label = row[1]
            if label not in {"IS_BOUNDARY", "WINDOW_END"} or label in boundaries:
                raise ValueError("BACKTEST_CAPTURE_BOUNDARY_MISMATCH")
            boundary = expected["split"] if label == "IS_BOUNDARY" else expected["end"]
            index = bisect_left(times, boundary * 1000)
            if index == len(ticks) or [int(row[2]), *map(_number, row[3:])] != [times[index], *map(_number, ticks[index][1:])]:
                raise ValueError("BACKTEST_CAPTURE_BOUNDARY_MISMATCH")
            boundaries.add(label)
        else:
            raise ValueError("BACKTEST_CAPTURE_FINANCIAL_OR_UNEXPECTED_ROW")
    if tick_index != len(ticks) or signal_index != len(signals) or boundaries != {"IS_BOUNDARY", "WINDOW_END"}:
        raise ValueError("BACKTEST_CAPTURE_COVERAGE_INCOMPLETE")
    return {"schema_version": "r1-native-capture-comparison/v1", "purpose": "CAPTURE_ONLY",
        "strategy_sha256": package["strategy_sha256"], "capture_sha256": checksum(capture),
        "tick_matches": tick_index, "signal_matches": signal_index, "byte_comparison": "MATCH",
        "native_execution_attested": False, "financial_certification": False, "execution_allowed": False,
        "position_lifecycle": "NOT_EVALUATED_NO_SIMULATED_ORDERS"}


def publish_capture_package(root, package):
    allowed = {"ticks.tsv", "bars.tsv", "source_ticks.jsonl", "replay_schedule.csv", "SignalReplay.set",
               "capture.ini", "SignalReplay.mq5", "ParityDecimal.mqh"}
    if (set(package["files"]) != allowed or checksum(canonical_bytes(package["strategy"])) != package["strategy_sha256"]
            or package["strategy"].get("purpose") != "CAPTURE_ONLY"
            or checksum(canonical_bytes(package["capture"])) != package["strategy"].get("capture_sha256")
            or any(checksum(value.encode()) != package["file_sha256"].get(name) for name, value in package["files"].items())):
        raise ValueError("BACKTEST_CAPTURE_BINDING_INVALID")
    for name, value in package["files"].items():
        _publish(root / "results", value.encode(), prefix="capture_" + Path(name).stem, suffix=Path(name).suffix[1:])
    return _publish(root / "results", canonical_bytes(package), prefix="native_capture_package")


def _csv(rows):
    stream = io.StringIO(newline="")
    csv.writer(stream, lineterminator="\n").writerows(rows)
    return stream.getvalue()


def _tester_ini(symbol, timeframe, part, first, last, policy):
    offset = policy["server_utc_offset_seconds"]
    begin = datetime.fromtimestamp(first + offset, timezone.utc).date()
    end = datetime.fromtimestamp(last + offset, timezone.utc).date() + timedelta(days=1)
    return ("[Common]\nLogin=0\nNewsEnable=0\n[Experts]\nEnabled=0\nAllowLiveTrading=0\nAllowDllImport=0\n"
            "[Tester]\nExpert=SignalReplay.ex5\nExpertParameters=SignalReplay.set\n"
            f"Symbol={symbol}\nPeriod={timeframe}\nFromDate={begin:%Y.%m.%d}\nToDate={end:%Y.%m.%d}\n"
            "Model=4\nExecutionMode=0\nOptimization=0\nForwardMode=0\nVisual=0\nUseLocal=1\nUseRemote=0\nUseCloud=0\n"
            f"Deposit={format(_number(policy['initial_deposit']), 'f')}\nCurrency={policy['currency']}\nLeverage=1:{policy['leverage']}\n"
            f"Report=replay_{part}\nReplaceReport=0\nShutdownTerminal=1\n")


def inspect_replay_tick_archive(folder, export, *, manifest_sha256, data_sha256, start, end, now):
    """Check observed tick coverage and identity, without granting source approval."""
    if not _pin(manifest_sha256) or not _pin(data_sha256):
        raise ValueError("BACKTEST_REPLAY_TICK_PINS_REQUIRED")
    try:
        folder = _local(folder)
        _local(folder / "manifest.json")
        _local(folder / "data.jsonl")
        manifest, rows = load_dataset(folder, require_verified=False, expected_manifest_checksum=manifest_sha256)
    except OSError as error:
        raise ValueError("BACKTEST_REPLAY_TICK_SOURCE_UNAVAILABLE") from error
    if (manifest["source"] != MT5_SOURCE or manifest["account_environment"] != "DEMO"
            or manifest["execution_authority"] is not False or manifest["artifact_type"] != "RESEARCH_DATASET"
            or manifest["data_checksum"] != data_sha256):
        raise ValueError("BACKTEST_REPLAY_TICK_PROVENANCE_MISMATCH")
    request = manifest["request"]
    if (request["kind"] != "ticks" or any(request[key] != getattr(export, key)
            for key in ("canonical_symbol", "broker_symbol", "timeframe", "session_policy"))):
        raise ValueError("BACKTEST_REPLAY_TICK_MARKET_MISMATCH")
    if (manifest["quality"]["status"] != "PARTIAL" or manifest["quality"]["issues"]
            or not utc(request["end"]) <= utc(manifest["acquired_at"]) <= utc(now)):
        raise ValueError("BACKTEST_REPLAY_TICK_QUALITY_INVALID")
    if (utc(request["start"]).timestamp() > start or utc(request["end"]).timestamp() <= end
            or not rows or rows[-1]["time_msc"] < end * 1000):
        raise ValueError("BACKTEST_REPLAY_TICK_WINDOW_OR_BOUNDARY_MISSING")
    minutes = {row["time_msc"] // 60000 for row in rows}
    if any(minute not in minutes for minute in range(start // 60, (end - 1) // 60 + 1)):
        raise ValueError("BACKTEST_REPLAY_TICK_MINUTE_GAP")
    return manifest, [[row["time_msc"], str(row["bid"]), str(row["ask"])] for row in rows]


def _approved_ticks(source, scope, export, policy, start, end, now):
    if not isinstance(source, ApprovedHistoricalSource) or source.scope != scope or not _pin(source.manifest_checksum):
        raise ValueError("BACKTEST_REPLAY_APPROVED_TICK_SOURCE_REQUIRED")
    return inspect_replay_tick_archive(source.folder, export, manifest_sha256=source.manifest_checksum,
                                      data_sha256=policy["tick_dataset_sha256"], start=start, end=end, now=now)


def _contract_number(contract, name):
    value = _number(str(contract.get(name)))
    if value <= 0:
        raise ValueError("BACKTEST_REPLAY_CONTRACT_SNAPSHOT_INVALID")
    return value


def entry_bracket(policy, contract, bid, ask):
    """Request-side quote reference, not a fabricated fill; positive-price half-up ticks."""
    if policy["profile"] == PROFILE:
        return _number(policy["stop_loss"]), _number(policy["take_profit"])
    if policy["profile"] != RELATIVE_PROFILE or policy["side"] != "BUY":
        raise ValueError("BACKTEST_REPLAY_POLICY_UNSUPPORTED")
    tick = _contract_number(contract, "trade_tick_size")
    reference = _number(ask)
    stop, target = (_number(policy[name]) for name in ("stop_distance", "target_distance"))
    if stop <= 0 or target <= 0:
        raise ValueError("BACKTEST_REPLAY_BRACKET_INVALID")
    return tuple((price / tick).to_integral_value(rounding=ROUND_HALF_UP) * tick
                 for price in (reference - stop, reference + target))


def calibrate_relative_bracket(signals, quotes, absolute_policy, contract, *, is_end):
    """Lock maximum distance to the old IS bracket over actual IS entries only."""
    times = [row[0] for row in quotes]
    observations = []
    for row in signals["partitions"]["IS"]:
        if row["action"] != "ENTRY" or row["triggered"] is not True:
            continue
        index = bisect_right(times, row["signal_time"] * 1000)
        if index == len(quotes):
            raise ValueError("BACKTEST_REPLAY_SIGNAL_TICK_MISSING")
        stamp, bid, ask = quotes[index]
        if stamp >= is_end * 1000:
            raise ValueError("BACKTEST_REPLAY_CALIBRATION_IS_BOUNDARY_UNSUPPORTED")
        if stamp - row["signal_time"] * 1000 > absolute_policy["max_signal_delay_ms"]:
            raise ValueError("BACKTEST_REPLAY_SIGNAL_LATENCY_EXCEEDED")
        _entry_loss(absolute_policy, contract, bid, ask)
        observations.append({"signal_time": row["signal_time"], "time_msc": stamp, "bid": bid, "ask": ask})
    if not observations:
        raise ValueError("BACKTEST_REPLAY_IS_ENTRIES_REQUIRED")
    tick = _contract_number(contract, "trade_tick_size")
    stop = max(_number(row["ask"]) - _number(absolute_policy["stop_loss"]) for row in observations)
    target = max(_number(absolute_policy["take_profit"]) - _number(row["ask"]) for row in observations)
    return {"profile": RELATIVE_PROFILE, "side": "BUY",
        "stop_distance": str((stop / tick).to_integral_value(rounding=ROUND_CEILING) * tick),
        "target_distance": str((target / tick).to_integral_value(rounding=ROUND_CEILING) * tick),
        "calibration": "MAX_IS_DISTANCE_TO_PREVIOUS_IS_BRACKET_V1", "IS_observations": observations,
        "OOS_disposition": "PREVIOUSLY_INSPECTED_DIAGNOSTIC_NOT_INDEPENDENT_HOLDOUT"}


def _entry_loss(policy, contract, bid, ask):
    """Nominal snapshot check only; native OrderCalcProfit and equity remain authoritative."""
    if policy.get("profile") == RELATIVE_PROFILE:
        if "trade_stops_level" not in contract:
            raise ValueError("BACKTEST_REPLAY_CONTRACT_SNAPSHOT_INVALID")
        _contract_number(contract, "point")
    stop, target = entry_bracket({"profile": PROFILE, **policy}, contract, bid, ask)
    volume = _number(policy["volume"])
    tick, value, minimum, maximum, step = (_contract_number(contract, key) for key in
        ("trade_tick_size", "trade_tick_value", "volume_min", "volume_max", "volume_step"))
    if stop <= 0 or target <= 0:
        raise ValueError("BACKTEST_REPLAY_BRACKET_INVALID")
    if policy["currency"] != contract.get("currency_profit"):
        raise ValueError("BACKTEST_REPLAY_RISK_CURRENCY_UNVERIFIED")
    if not minimum <= volume <= maximum or volume % step or stop % tick or target % tick:
        raise ValueError("BACKTEST_REPLAY_VOLUME_OR_BRACKET_GRID_MISMATCH")
    bid, ask = _number(bid), _number(ask)
    if policy["side"] == "BUY" and stop < bid <= ask < target:
        distance = ask - stop
    elif policy["side"] == "SELL" and target < bid <= ask < stop:
        distance = stop - bid
    else:
        raise ValueError("BACKTEST_REPLAY_SIGNAL_BRACKET_MISMATCH")
    stops = _number(str(contract.get("trade_stops_level", 0))) * _number(str(contract.get("point", tick)))
    if stops < 0 or (policy["side"] == "BUY" and (bid - stop < stops or target - bid < stops)):
        raise ValueError("BACKTEST_REPLAY_STOPS_LEVEL_MISMATCH")
    return distance / tick * value * volume


def _scenario_cost(contract, volume, commission, slippage):
    point = _contract_number(contract, "point")
    tick = _contract_number(contract, "trade_tick_size")
    buffer = point * _number(slippage)
    cost = _number(volume) * (_number(commission)
        + 2 * buffer / tick * _contract_number(contract, "trade_tick_value"))
    if buffer < 0 or _number(commission) < 0:
        raise ValueError("BACKTEST_REPLAY_COST_SCENARIO_INVALID")
    return buffer, cost


def preview_buy_policy(contract, quotes, windows, step, *, scenario=None):
    """Illustrate a conservative bracket over possible close times, without evaluating rules."""
    times = [row[0] for row in quotes]
    candidates = []
    for first, last in windows:
        for close in range(first + step, last, step):
            index = bisect_right(times, close * 1000)
            if index == len(quotes):
                raise ValueError("BACKTEST_REPLAY_CANDIDATE_TICK_MISSING")
            stamp, bid, ask = quotes[index]
            if stamp >= last * 1000:
                raise ValueError("BACKTEST_REPLAY_CANDIDATE_TICK_TOO_LATE")
            candidates.append((stamp - close * 1000, bid, ask))
    if not candidates:
        raise ValueError("BACKTEST_REPLAY_CANDIDATE_QUOTES_REQUIRED")
    tick = _contract_number(contract, "trade_tick_size")
    entry_buffer = Decimal(0)
    modeled_cost = Decimal(0)
    if scenario is not None:
        entry_buffer, modeled_cost = _scenario_cost(contract, scenario["fields"]["volume"],
            scenario["commission_per_lot_round_trip"], scenario["slippage_points"])
    fields = {"side": "BUY", "volume": str(_contract_number(contract, "volume_min")),
              "stop_loss": str(min(_number(q[1]) for q in candidates) - tick),
              "take_profit": str(((max(_number(q[2]) for q in candidates) + entry_buffer) / tick)
                                  .to_integral_value(rounding=ROUND_CEILING) * tick + tick),
              "currency": contract["currency_profit"]}
    if scenario is not None:
        fields.update(scenario["fields"])
    loss = max(_entry_loss(fields, contract, bid, ask) for _, bid, ask in candidates)
    cap = loss.quantize(Decimal(".01"), rounding=ROUND_CEILING)
    delay = max(q[0] for q in candidates)
    result = {"status": "PROPOSED_UNAPPROVED", "candidate_closes": len(candidates),
            "max_snapshot_loss": str(loss), "max_observed_delay_ms": delay,
            "fields": {**fields, "risk_cap": str(cap), "risk_fraction": "0.01",
                       "initial_deposit": format(cap * 100, ".2f"),
                       "max_signal_delay_ms": (delay + 999) // 1000 * 1000}}
    if scenario is not None:
        budget = min(_number(fields["risk_cap"]), _number(fields["initial_deposit"]) * _number(fields["risk_fraction"]))
        if loss + modeled_cost > budget or delay > int(fields["max_signal_delay_ms"]):
            raise ValueError("BACKTEST_REPLAY_IS_BRACKET_OR_BUDGET_INCOMPATIBLE")
        result.update(fields=fields, calibration="IS_ONLY", modeled_cost=str(modeled_cost),
                      max_modeled_loss=str(loss + modeled_cost))
    return result


def replay_signals(result, part):
    names = ("IS", "OOS") if part == "CONTINUOUS" else (part,)
    rows = [{**{k: row[k] for k in ("signal_time", "rule", "action", "triggered")},
             **({"diagnostic_partition": name} if part == "CONTINUOUS" else {})}
            for name in names for row in result["partitions"][name]]
    return sorted(rows, key=lambda row: (row["signal_time"], row["rule"]))


def financial_binding_pin():
    return os.environ.get("RESEARCH_NATIVE_FINANCIAL_BINDING_SHA256", "")


def prepare_financial_binding(manifest, comparison, capture_strategy):
    """Inert sidecar; only a separately selected HOST digest makes it an input."""
    binding = {"schema_version": "r1-native-financial-binding/v1", "manifest": manifest,
               "manifest_sha256": checksum(canonical_bytes(manifest)), "tester_symbol": manifest["symbol"],
               "comparison": comparison, "capture_strategy": capture_strategy}
    _validate_binding(binding, manifest["broker_origin"], capture_strategy["signal_sha256"], capture_strategy["tick_source"])
    return binding


def financial_binding(root, pin, *, broker, signal_sha256, signal_request, tick):
    """Resolve a host-selected, inert profile against its original capture chain."""
    if not _pin(pin):
        raise ValueError("BACKTEST_FINANCIAL_BINDING_REQUIRED")
    try:
        binding = _object(root, "native_financial_binding", pin)
        _validate_binding(binding, broker, signal_sha256, tick)
        if canonical_bytes(binding["capture_strategy"]["signal_request"]) != canonical_bytes(signal_request):
            raise ValueError("BACKTEST_FINANCIAL_BINDING_MISMATCH")
        profile = binding["manifest"]
        return {"binding_sha256": pin, "manifest_sha256": binding["manifest_sha256"],
                "capture_scope_sha256": binding["capture_strategy"]["capture_sha256"],
                "source_ticks": profile["source_ticks"], "tick_matches": binding["comparison"]["tick_matches"],
                "signal_matches": binding["comparison"]["signal_matches"], "broker_origin": broker,
                "snapshot_sha256": profile["snapshot_sha256"], "capture_symbol": profile["preserved_symbol"],
                "tester_symbol": profile["symbol"], "qualification": profile["status"], "execution_allowed": False}
    except (OSError, KeyError, TypeError, AttributeError) as exc:
        raise ValueError("BACKTEST_FINANCIAL_BINDING_UNAVAILABLE") from exc


def _validate_binding(binding, broker, signal_sha256, tick):
    try:
        profile, comparison, capture = (binding[name] for name in ("manifest", "comparison", "capture_strategy"))
        target, alias = profile["symbol"], profile["preserved_symbol"]
        if (binding["schema_version"] != "r1-native-financial-binding/v1"
                or binding["manifest_sha256"] != checksum(canonical_bytes(profile))
                or profile["schema_version"] != "g4-financial-profile-candidate/v1"
                or profile["status"] != "PREPARED_NOT_NATIVE_VERIFIED"
                or profile["historical_validity"] != "UNKNOWN_CURRENT_SNAPSHOT_ONLY"
                or any(profile[name] is not False for name in
                       ("execution_allowed", "profile_creation_authorized", "tester_run_authorized"))
                or not _pin(profile["snapshot_sha256"])
                or any(not _pin(profile["files"][name]) for name in ("G4FinancialProfile.mq5", "G4FinancialProfilePins.mqh"))
                or profile["broker_origin"] != broker or binding["tester_symbol"] != target
                or any(not re.fullmatch(r"[A-Za-z0-9_.#-]{1,31}", name) for name in (target, alias))
                or len({name.casefold() for name in (target, alias, broker)}) != 3
                or profile["comparison_sha256"] != checksum(canonical_bytes(comparison))
                or not _pin(profile["source_capture_sha256"])
                or profile["source_capture_sha256"] != comparison["capture_sha256"]
                or comparison["schema_version"] != "r1-native-capture-comparison/v1"
                or comparison["byte_comparison"] != "MATCH"
                or comparison["strategy_sha256"] != checksum(canonical_bytes(capture))
                or capture["schema_version"] != "r1-native-capture/v1"
                or not _pin(capture["capture_sha256"]) or capture["archive_status"] != "PARTIAL"
                or any(obj["purpose"] != "CAPTURE_ONLY" or obj["execution_allowed"] is not False
                       or obj["financial_certification"] is not False for obj in (comparison, capture))
                or capture["simulate_orders"] is not False or capture["custom_symbol"] != alias
                or capture["signal_sha256"] != signal_sha256 or not _pin(signal_sha256)
                or comparison["native_execution_attested"] is not False
                or any(type(value) is not int or value <= 0 for value in
                       (profile["source_ticks"], profile["source_bars"], comparison["tick_matches"], comparison["signal_matches"]))
                or capture["tick_count"] != profile["source_ticks"] or comparison["tick_matches"] > capture["tick_count"]
                or not _pin(tick["manifest_sha256"]) or not _pin(tick["data_sha256"])
                or any(capture["tick_source"][key] != tick[key] for key in ("dataset_id", "manifest_sha256", "data_sha256"))):
            raise ValueError("BACKTEST_FINANCIAL_BINDING_MISMATCH")
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("BACKTEST_FINANCIAL_BINDING_MISMATCH") from exc


def prepare_replay(root, proposal, record, policy, *, reviewed_policy_sha256, now, tick_source=None, continuous=False,
                   trusted_binding_sha256=""):
    """Project only the current approved signal artifact and an explicitly reviewed policy."""
    if type(continuous) is not bool:
        raise ValueError("BACKTEST_REPLAY_LIFECYCLE_UNSUPPORTED")
    descriptor, _ = inspect_signal_request(root, proposal, record, now=now)
    run = record.get("signal_run", {})
    if run.get("status") != "PASS" or run.get("request_sha256") != descriptor["request_sha256"]:
        raise ValueError("BACKTEST_APPROVED_SIGNALS_REQUIRED")
    pin = run["result_sha256"]
    result = load_signal_result(root, descriptor, pin)
    if readiness(proposal, {"status": "PASS", "result": result})["blockers"]:
        raise ValueError("BACKTEST_SIGNALS_WINDOW_OR_COSTS_NOT_READY")
    specification = proposal.head.content.development.specification
    if specification.management or specification.reentry or specification.conflicts or proposal.head.content.strategy:
        raise ValueError("BACKTEST_REPLAY_MANAGEMENT_OR_REENTRY_UNSUPPORTED")
    if not _pin(reviewed_policy_sha256) or checksum(canonical_bytes(policy)) != reviewed_policy_sha256:
        raise ValueError("BACKTEST_REPLAY_POLICY_NOT_REVIEWED")
    relative = policy.get("profile") == RELATIVE_PROFILE
    if continuous and not relative:
        raise ValueError("BACKTEST_REPLAY_CONTINUOUS_RELATIVE_POLICY_REQUIRED")
    brackets = ("stop_distance", "target_distance") if relative else ("stop_loss", "take_profit")
    fields = {"profile", "signal_sha256", "side", "volume", *brackets, "risk_cap",
              "currency", "server_utc_offset_seconds", "max_signal_delay_ms", "tick_dataset_sha256",
              "cost_assumptions_sha256", "deviation_points", "risk_fraction", "initial_deposit", "leverage"}
    if trusted_binding_sha256 or "financial_binding_sha256" in policy:
        if not _pin(trusted_binding_sha256) or policy.get("financial_binding_sha256") != trusted_binding_sha256:
            raise ValueError("BACKTEST_FINANCIAL_BINDING_NOT_REVIEWED")
        fields.add("financial_binding_sha256")
    if (set(policy) != fields or policy["profile"] not in {PROFILE, RELATIVE_PROFILE} or policy["signal_sha256"] != pin
            or (relative and policy["side"] != "BUY")
            or policy["side"] not in {"BUY", "SELL"} or not _pin(policy["tick_dataset_sha256"])
            or not isinstance(policy["currency"], str) or not re.fullmatch("[A-Z]{3}", policy["currency"])
            or type(policy["server_utc_offset_seconds"]) is not int or abs(policy["server_utc_offset_seconds"]) >= 86400
            or type(policy["max_signal_delay_ms"]) is not int or not 0 < policy["max_signal_delay_ms"] <= 86400000
            or type(policy["deviation_points"]) is not int or policy["deviation_points"] != 0
            or type(policy["leverage"]) is not int or policy["leverage"] <= 0
            or any(_number(policy[k]) <= 0 for k in ("volume", *brackets, "risk_cap", "initial_deposit"))
            or not 0 < _number(policy["risk_fraction"]) <= 1
            or policy["cost_assumptions_sha256"] != checksum(canonical_bytes(cost_readiness(proposal)["assumptions"]))):
        raise ValueError("BACKTEST_REPLAY_POLICY_UNSUPPORTED")
    goal_risk = proposal.brief.goal.max_risk_per_trade_pct
    if goal_risk is not None and _number(policy["risk_fraction"]) * 100 > Decimal(str(goal_risk)):
        raise ValueError("BACKTEST_REPLAY_POLICY_RISK_EXCEEDS_GOAL")
    if not relative and (policy["side"] == "BUY") != (_number(policy["stop_loss"]) < _number(policy["take_profit"])):
        raise ValueError("BACKTEST_REPLAY_BRACKET_INVALID")
    requests, blockers = historical_requests(proposal)
    if blockers or len(requests) != 1:
        raise ValueError("BACKTEST_REPLAY_SINGLE_MARKET_TIMEFRAME_REQUIRED")
    export = requests[0].export
    if not re.fullmatch(r"[A-Za-z0-9_.#-]+", export.broker_symbol):
        raise ValueError("BACKTEST_REPLAY_SYMBOL_UNSUPPORTED")
    window = descriptor["evaluation_window"]
    start, split, end = (int(utc(window[key]).timestamp()) for key in ("start", "split", "end"))
    tick_manifest, quotes = _approved_ticks(tick_source, proposal.scope, export, policy, start, end, now)
    binding = financial_binding(root, trusted_binding_sha256, broker=export.broker_symbol, signal_sha256=pin,
        signal_request=descriptor,
        tick={"dataset_id": tick_manifest["dataset_id"], "manifest_sha256": tick_manifest["manifest_checksum"],
              "data_sha256": tick_manifest["data_checksum"]}) if trusted_binding_sha256 else None
    tester_symbol = binding["tester_symbol"] if binding else export.broker_symbol
    contract = tick_manifest["contract"]
    if relative and (any(key not in contract for key in ("trade_stops_level", "point", "digits"))
                     or _number(str(contract["trade_stops_level"])) < 0):
        raise ValueError("BACKTEST_REPLAY_CONTRACT_SNAPSHOT_INVALID")
    assumptions = cost_readiness(proposal)["assumptions"]
    commission, slippage = (assumptions.get(name, {}) for name in ("commission", "slippage"))
    if relative and (policy["currency"] != "USD" or commission.get("unit") != "USD/lot round-trip"
                     or slippage.get("unit") != "broker points/execution"):
        raise ValueError("BACKTEST_REPLAY_COST_SCENARIO_INVALID")
    entry_buffer = modeled_cost = Decimal(0)
    if (policy["currency"] == "USD" and commission.get("unit") == "USD/lot round-trip"
            and slippage.get("unit") == "broker points/execution"):
        entry_buffer, modeled_cost = _scenario_cost(tick_manifest["contract"], policy["volume"],
            str(commission["value"]), str(slippage["value"]))
    tick_times = [row[0] for row in quotes]
    if binding:
        left, right = (bisect_left(tick_times, stamp * 1000) for stamp in (start, end))
        scope = {"start": start, "end": end, "split": split, "signals": replay_signals(result, "CONTINUOUS"),
                 "ticks": quotes[left:right + 1]}
        if (binding["capture_scope_sha256"] != checksum(canonical_bytes(scope))
                or binding["source_ticks"] != tick_manifest["record_count"]
                or binding["tick_matches"] != len(scope["ticks"]) or binding["signal_matches"] != len(scope["signals"])):
            raise ValueError("BACKTEST_FINANCIAL_BINDING_SCOPE_MISMATCH")
    partitions = {}
    windows = (("CONTINUOUS", start, end),) if continuous else (("IS", start, split), ("OOS", split, end))
    for part, first, last in windows:
        rows = replay_signals(result, part)
        triggers = [row["signal_time"] for row in rows if row["triggered"] is True]
        if not rows or len(triggers) != len(set(triggers)):
            raise ValueError("BACKTEST_REPLAY_AMBIGUOUS_OR_EMPTY_SCHEDULE")
        left, boundary = (bisect_left(tick_times, value * 1000) for value in (first, last))
        if not left < boundary < len(quotes) or boundary - left > 100000:
            raise ValueError("BACKTEST_REPLAY_TICK_PARTITION_UNSUPPORTED")
        if any(row["signal_time"] == last for row in rows) and tick_times[boundary] == last * 1000:
            raise ValueError("BACKTEST_REPLAY_SIGNAL_AT_EXACT_BOUNDARY_UNSUPPORTED")
        budget = min(_number(policy["risk_cap"]), _number(policy["initial_deposit"]) * _number(policy["risk_fraction"]))
        observed_actions = set()
        for row in rows:
            if not row["triggered"] or row["signal_time"] == last:
                continue
            signal_ms = row["signal_time"] * 1000
            index = bisect_right(tick_times, signal_ms)
            if not first * 1000 < signal_ms < last * 1000 or index == len(quotes):
                raise ValueError(f"BACKTEST_REPLAY_SIGNAL_TICK_MISSING:{part}:{row['signal_time']}")
            stamp, bid, ask = quotes[index]
            if stamp >= last * 1000 or stamp - signal_ms > policy["max_signal_delay_ms"]:
                raise ValueError(f"BACKTEST_REPLAY_SIGNAL_LATENCY_EXCEEDED:{part}:{row['signal_time']}")
            if stamp in observed_actions:
                raise ValueError(f"BACKTEST_REPLAY_SIGNAL_TICK_COLLISION:{part}:{row['signal_time']}")
            observed_actions.add(stamp)
            if row["action"] == "ENTRY":
                try:
                    loss = _entry_loss(policy, tick_manifest["contract"], bid, ask)
                except ValueError as exc:
                    raise ValueError(f"{exc}:{part}:{row['signal_time']}") from exc
                if entry_buffer and (
                    policy["side"] == "BUY" and _number(ask) + entry_buffer >= entry_bracket(policy, contract, bid, ask)[1]
                    or policy["side"] == "SELL" and _number(bid) - entry_buffer <= entry_bracket(policy, contract, bid, ask)[1]
                ):
                    raise ValueError(f"BACKTEST_REPLAY_SIGNAL_STRESSED_BRACKET_MISMATCH:{part}:{row['signal_time']}")
                if loss + modeled_cost > budget:
                    raise ValueError(f"BACKTEST_REPLAY_SIGNAL_SNAPSHOT_RISK_EXCEEDED:{part}:{row['signal_time']}")
        ini = _tester_ini(tester_symbol, export.timeframe, part, first, last, policy)
        partitions[part] = {"start": first, "end": last, "signals": rows, "ticks": quotes[left:boundary + 1],
                            "tester_ini": ini}
    strategy = {"schema_version": "r1-native-replay-strategy/v2", "mode": MODE, "policy": policy,
                "policy_sha256": reviewed_policy_sha256, "signal_request": descriptor, "signal_sha256": pin,
                "expert_sha256": checksum(EXPERT.read_bytes()), "broker_symbol": export.broker_symbol,
                "timeframe": export.timeframe, "execution_allowed": False,
                "tick_source": {key: tick_manifest[key] for key in ("dataset_id", "manifest_checksum", "data_checksum")},
                "partition_sha256": {part: checksum(canonical_bytes(value)) for part, value in partitions.items()}}
    if binding:
        strategy.update(schema_version="r1-native-replay-strategy/v3", financial_binding=binding,
                        canonical_symbol=export.canonical_symbol, tester_symbol=tester_symbol)
    if relative:
        strategy["bracket_contract"] = {"version": RELATIVE_PROFILE, "reference": "REQUEST_ASK",
            "rounding": "TICK_HALF_UP", "contract": contract,
            "decimal_source_sha256": checksum(EXPERT.with_name("ParityDecimal.mqh").read_bytes()),
            "OOS_disposition": "PREVIOUSLY_INSPECTED_DIAGNOSTIC_NOT_INDEPENDENT_HOLDOUT"}
    if continuous:
        strategy["lifecycle"] = {"version": "CONTINUOUS_OPEN_END_V1", "split": split,
            "boundary": "FIRST_OBSERVED_TICK_AFTER_DUE_SIGNALS", "forced_closure": False,
            "open_end": "OPEN_AT_WINDOW_END_INCONCLUSIVE", "OOS": "CARRY_OVER_DIAGNOSTIC_NOT_INDEPENDENT"}
    strategy_pin = checksum(canonical_bytes(strategy))
    for part, partition in partitions.items():
        schedule = _replay_schedule(strategy, strategy_pin, part, partition, assumptions)
        partition.update(schedule_csv=schedule, schedule_sha256=checksum(schedule.encode("ascii")))
    return {"strategy": strategy, "strategy_sha256": strategy_pin, "partitions": partitions}


_RELATIVE_SCHEDULE_CONTRACT = ("trade_tick_size", "point", "trade_stops_level",
                               "volume_min", "volume_max", "volume_step", "trade_tick_value")


def _schedule_header(strategy, strategy_pin, part, partition):
    policy = strategy["policy"]
    tester_symbol = strategy.get("tester_symbol", strategy["broker_symbol"])
    relative = policy["profile"] == RELATIVE_PROFILE
    continuous = part == "CONTINUOUS"
    brackets = ("stop_distance", "target_distance") if relative else ("stop_loss", "take_profit")
    rows = partition["signals"]
    return ["SIGNAL_REPLAY_V3" if continuous else "SIGNAL_REPLAY_V2" if relative else "SIGNAL_REPLAY_V1", strategy_pin, part, tester_symbol,
              timeframe_duration_seconds(strategy["timeframe"]), partition["start"], partition["end"], policy["server_utc_offset_seconds"],
              policy["side"], *[policy[k] for k in ("volume", *brackets, "risk_cap",
              "max_signal_delay_ms", "currency", "deviation_points", "risk_fraction")], len(rows)]


def _replay_schedule(strategy, strategy_pin, part, partition, assumptions):
    header = _schedule_header(strategy, strategy_pin, part, partition)
    if strategy["policy"]["profile"] == RELATIVE_PROFILE:
        contract = strategy["bracket_contract"]["contract"]
        header.extend(contract[name] for name in _RELATIVE_SCHEDULE_CONTRACT)
        header.extend([str(assumptions[name]["value"]) for name in ("commission", "slippage")])
    if part == "CONTINUOUS":
        header.append(strategy["lifecycle"]["split"])
    return _csv([header, *[(row["signal_time"], index, row["action"], int(row["triggered"]))
                               for index, row in enumerate(partition["signals"])], ["END"]])


def _validate_schedule_header(header, strategy, pin, part, partition):
    expected = [str(value) for value in _schedule_header(strategy, pin, part, partition)]
    if header[:len(expected)] != expected:
        raise ValueError("BACKTEST_REPLAY_SCHEDULE_MISMATCH")
    tail = header[len(expected):]
    if strategy["policy"]["profile"] == RELATIVE_PROFILE:
        count = len(_RELATIVE_SCHEDULE_CONTRACT)
        contract = strategy.get("bracket_contract", {}).get("contract")
        if contract is None or len(tail) < count + 2 or any(
            _number(value) != _number(str(contract.get(name)))
            for name, value in zip(_RELATIVE_SCHEDULE_CONTRACT, tail)
        ):
            raise ValueError("BACKTEST_REPLAY_SCHEDULE_CONTRACT_MISMATCH")
        if any(_number(value) < 0 for value in tail[count:count + 2]):
            raise ValueError("BACKTEST_REPLAY_SCHEDULE_MISMATCH")
        tail = tail[count + 2:]
    expected_tail = [str(strategy["lifecycle"]["split"])] if part == "CONTINUOUS" else []
    if tail != expected_tail:
        raise ValueError("BACKTEST_REPLAY_SCHEDULE_MISMATCH")


def publish_replay_package(root, package):
    """Publish the package and its two immutable Tester inputs without invoking the terminal."""
    directory = _local(root / "results")
    directory.mkdir(exist_ok=True)
    for partition in package["partitions"].values():
        _publish(directory, partition["schedule_csv"].encode("ascii"), prefix="replay_schedule", suffix="csv")
        _publish(directory, partition["tester_ini"].encode("ascii"), prefix="replay_tester", suffix="ini")
    return _publish(directory, canonical_bytes(package), prefix="native_replay_package")


def _partition(text, part, strategy_pin, expected, policy, contract=None, lifecycle=None):
    rows = list(csv.reader(io.StringIO(text), strict=True))
    if (len(rows) < 2 or rows[-1] != ["COMPLETE"] or len(rows[0]) != 7
            or rows[0][:3] != ["META", strategy_pin, part]
            or rows[0][4] != policy["currency"] or rows[0][6] != str(policy["leverage"])
            or not re.fullmatch("[1-9][0-9]{0,8}", rows[0][3])):
        raise ValueError("BACKTEST_REPLAY_CAPTURE_INCOMPLETE")
    build, point = int(rows[0][3]), _number(rows[0][5])
    if point <= 0:
        raise ValueError("BACKTEST_REPLAY_POINT_INVALID")
    # SignalReplay writes the native point at price digits. Decimal equality
    # accepts trailing zeros, but never a different point or a float tolerance.
    if contract is not None and "point" in contract and point != _contract_number(contract, "point"):
        raise ValueError("BACKTEST_REPLAY_POINT_CONTRACT_MISMATCH")
    seen, actions, taken, positions, equity, brackets = [], {}, set(), {}, [], {}
    ticks = expected["ticks"]
    tick_times = [item[0] for item in ticks]
    tick_index = 0
    quotes = {}
    states, post_window = {}, []
    for row in rows[1:-1]:
        if not row:
            raise ValueError("BACKTEST_REPLAY_CAPTURE_SCHEMA_INVALID")
        kind = row[0]
        if kind == "TICK" and len(row) == 4:
            quote = (int(row[1]), _number(row[2]), _number(row[3]))
            if tick_index >= len(ticks) or quote != (ticks[tick_index][0], *map(_number, ticks[tick_index][1:])):
                raise ValueError("BACKTEST_REPLAY_NATIVE_TICK_MISMATCH")
            quotes.setdefault(quote[0], set()).add(quote[1:])
            tick_index += 1
        elif kind == "SIGNAL" and len(row) == 6:
            idx, stamp, triggered, observed = map(int, (row[1], row[2], row[4], row[5]))
            if (idx != len(seen) or idx >= len(expected["signals"])
                    or [stamp, row[3], triggered] != [expected["signals"][idx][key] for key in ("signal_time", "action", "triggered")]
                    or bisect_right(tick_times, stamp * 1000) >= len(tick_times)
                    or observed != tick_times[bisect_right(tick_times, stamp * 1000)]
                    or (seen and observed < seen[-1])):
                raise ValueError("BACKTEST_REPLAY_SIGNAL_SEQUENCE_INVALID")
            seen.append(observed)
        elif kind == "ACTION" and len(row) == 6:
            idx, deal, order, requested, risk = row[1:]
            idx = int(idx)
            if (deal in actions or idx in taken or idx != len(seen) - 1 or idx < 0
                    or not expected["signals"][idx]["triggered"] or _number(requested) <= 0):
                raise ValueError("BACKTEST_REPLAY_ACTION_INVALID")
            actions[deal] = (idx, order, _number(requested), _number(risk))
            taken.add(idx)
        elif kind == "BRACKET" and len(row) == 6 and policy["profile"] == RELATIVE_PROFILE and contract:
            idx, reference, stop, target, tick = row[1:]
            idx = int(idx)
            if idx in brackets or idx < 0 or idx >= len(expected["signals"]):
                raise ValueError("BACKTEST_REPLAY_NATIVE_BRACKET_MISMATCH")
            computed = entry_bracket(policy, contract, reference, reference)
            if tuple(map(_number, (stop, target))) != computed or _number(tick) != _contract_number(contract, "trade_tick_size"):
                raise ValueError("BACKTEST_REPLAY_NATIVE_BRACKET_MISMATCH")
            brackets[idx] = (_number(reference), *computed)
        elif kind == "EQUITY" and len(row) == 3:
            equity.append({"time_ms": int(row[1]), "equity": row[2]})
        elif kind == "DEAL" and len(row) == 16:
            positions.setdefault(row[3], []).append(row[1:])
        elif kind == "STATE" and len(row) == 15 and lifecycle:
            label, stamp, bid, ask, value, position, side, entry_time, price, volume, stop, target, floating, swap = row[1:]
            if label not in {"IS_BOUNDARY", "WINDOW_END"} or label in states:
                raise ValueError("BACKTEST_REPLAY_BOUNDARY_STATE_INVALID")
            boundary = lifecycle["split"] if label == "IS_BOUNDARY" else expected["end"]
            index = bisect_left(tick_times, boundary * 1000)
            if index == len(ticks) or int(stamp) != tick_times[index] or (_number(bid), _number(ask)) != tuple(map(_number, ticks[index][1:])):
                raise ValueError("BACKTEST_REPLAY_BOUNDARY_QUOTE_INVALID")
            states[label] = {"observed_at_ms": int(stamp), "boundary_ms": boundary * 1000,
                "bid": bid, "ask": ask, "equity": value, "position": position, "side": side,
                "entry_time_ms": int(entry_time), "entry_price": price, "volume": volume,
                "stop_loss": stop, "take_profit": target, "floating_profit": floating, "accrued_swap": swap}
            for number in (value, price, volume, stop, target, floating, swap):
                _number(number)
        elif kind == "POST_WINDOW_DEAL" and len(row) == 8 and lifecycle:
            if int(row[3]) < expected["end"] * 1000 or not row[4].isdigit() or not row[5].isdigit():
                raise ValueError("BACKTEST_REPLAY_POST_WINDOW_DEAL_INVALID")
            post_window.append({"deal": row[1], "position": row[2], "time_ms": int(row[3]),
                "entry_enum": int(row[4]), "reason_enum": int(row[5]), "comment": row[6], "reported_profit": str(_number(row[7])),
                "classification": "TEST_END_LIQUIDATION" if row[6].strip().lower() == "end of test" else "POST_WINDOW_NOT_STRATEGY_EXIT"})
        else:
            raise ValueError("BACKTEST_REPLAY_CAPTURE_SCHEMA_INVALID")
    if len(seen) != len(expected["signals"]):
        raise ValueError("BACKTEST_REPLAY_SIGNAL_COVERAGE_INCOMPLETE")
    if tick_index != len(ticks):
        raise ValueError("BACKTEST_REPLAY_NATIVE_TICK_COVERAGE_INCOMPLETE")
    if not equity or _number(equity[0]["equity"]) != _number(policy["initial_deposit"]):
        raise ValueError("BACKTEST_REPLAY_INITIAL_EQUITY_MISMATCH")
    trades, open_positions = [], []
    for position, deals in positions.items():
        open_end = bool(lifecycle and len(deals) == 1 and deals[0][4] == "IN")
        if ((not open_end and (len(deals) != 2 or [deal[4] for deal in deals] != ["IN", "OUT"]))
                or deals[0][5] != policy["side"] or (not open_end and deals[1][5] == policy["side"])):
            raise ValueError("BACKTEST_REPLAY_POSITION_UNSUPPORTED")
        legs, totals = [], [Decimal(0)] * 4
        entry_signal = exit_signal = None
        stop, target = (None, None) if policy.get("profile") == RELATIVE_PROFILE else (
            _number(policy["stop_loss"]), _number(policy["take_profit"]))
        for deal, order, _, time, direction, side, reason, price, volume, bid, ask, profit, fee1, swap, fee2 in deals:
            if any(not re.fullmatch("[1-9][0-9]*", identifier) for identifier in (deal, order, position)):
                raise ValueError("BACKTEST_REPLAY_DEAL_ID_INVALID")
            action = actions.pop(deal, None)
            if reason == "RULE" and action is not None:
                index, expected_order, reference, risk = action
                signal = expected["signals"][index]
                if (expected_order != order or int(time) != seen[index]
                        or int(time) - signal["signal_time"] * 1000 > policy["max_signal_delay_ms"]):
                    raise ValueError("BACKTEST_REPLAY_DEAL_ACTION_MISMATCH")
                if direction == "IN" and signal["action"] == "ENTRY":
                    entry_signal, initial_risk = signal, risk
                    if policy.get("profile") == RELATIVE_PROFILE:
                        bracket = brackets.pop(index, None)
                        if bracket is None or bracket[0] != reference or reference != _number(ask):
                            raise ValueError("BACKTEST_REPLAY_NATIVE_BRACKET_MISMATCH")
                        _, stop, target = bracket
                        if not stop < _number(price) < target:
                            raise ValueError("BACKTEST_REPLAY_NATIVE_BRACKET_MISMATCH")
                elif direction == "OUT" and signal["action"] == "EXIT":
                    exit_signal = signal
                else:
                    raise ValueError("BACKTEST_REPLAY_DEAL_ACTION_MISMATCH")
            elif direction == "OUT" and action is None and reason in {"SL", "TP"}:
                reference = stop if reason == "SL" else target
            else:
                raise ValueError("BACKTEST_REPLAY_DEAL_ACTION_MISMATCH")
            if side not in {"BUY", "SELL"} or quotes.get(int(time)) != {(_number(bid), _number(ask))}:
                raise ValueError("BACKTEST_REPLAY_DEAL_QUOTE_INVALID")
            spread = (_number(ask) - _number(bid)) / point
            slippage = (_number(price) - reference) / point * (1 if side == "BUY" else -1)
            legs.append({"deal": deal, "order": order, "time_ms": int(time), "price": price, "volume": volume,
                         "spread_points": format(spread.normalize(), "f"), "slippage_points": format(slippage.normalize(), "f")})
            totals = [a + _number(b) for a, b in zip(totals, (profit, fee1, swap, fee2))]
        if (entry_signal is None or not 0 < initial_risk <= _number(policy["risk_cap"])
                or _number(legs[0]["volume"]) != _number(policy["volume"])):
            raise ValueError("BACKTEST_REPLAY_RISK_OR_VOLUME_MISMATCH")
        if open_end:
            open_positions.append({"position": position, "side": policy["side"], "entry": legs[0],
                "entry_rule": entry_signal["rule"], "entry_signal_time": entry_signal["signal_time"],
                "stop_loss": str(stop), "take_profit": str(target), "initial_risk": str(initial_risk),
                "status": "OPEN_AT_WINDOW_END", "entry_reported_profit": str(totals[0]),
                "entry_commission": str(totals[1]), "entry_swap": str(totals[2]), "entry_fee": str(totals[3])})
            continue
        trades.append({"position": position, "side": policy["side"], "entry": legs[0], "exit": legs[1],
            "entry_rule": entry_signal["rule"], "entry_signal_time": entry_signal["signal_time"],
            "exit_rule": exit_signal["rule"] if exit_signal else None, "exit_signal_time": exit_signal["signal_time"] if exit_signal else None,
            "exit_reason": deals[1][6], "stop_loss": str(stop), "take_profit": str(target),
            "initial_risk": str(initial_risk), "gross_profit": str(totals[0]), "commission": str(totals[1]),
            "swap": str(totals[2]), "fee": str(totals[3]), "net_profit": str(sum(totals))})
    if actions or brackets:
        raise ValueError("BACKTEST_REPLAY_ACTION_DEAL_MISSING")
    trades.sort(key=lambda trade: trade["entry"]["time_ms"])
    lifecycles = sorted([*trades, *open_positions], key=lambda trade: trade["entry"]["time_ms"])
    entries = [trade["entry"]["time_ms"] for trade in lifecycles]
    curve_times = {point["time_ms"] for point in equity}
    end = expected["end"] * 1000
    if (any(observed not in curve_times for observed in seen if observed < end)
            or any(trade[leg]["time_ms"] not in curve_times for trade in trades for leg in ("entry", "exit"))
            or any(trade["entry"]["time_ms"] not in curve_times for trade in open_positions)):
        raise ValueError("BACKTEST_REPLAY_EQUITY_COVERAGE_INCOMPLETE")
    last_trigger = None
    for idx, (signal, observed) in enumerate(zip(expected["signals"], seen, strict=True)):
        stamp = signal["signal_time"] * 1000
        if not signal["triggered"] or stamp == end:
            if idx in taken:
                raise ValueError("BACKTEST_REPLAY_BOUNDARY_ACTION_INVALID")
            continue
        if observed >= end or observed - stamp > policy["max_signal_delay_ms"] or observed == last_trigger:
            raise ValueError("BACKTEST_REPLAY_TRIGGER_TIMING_UNSUPPORTED")
        last_trigger = observed
        prior = bisect_left(entries, observed) - 1
        open_at_signal = prior >= 0 and ("exit" not in lifecycles[prior] or lifecycles[prior]["exit"]["time_ms"] > observed or
            lifecycles[prior]["exit"]["time_ms"] == observed and lifecycles[prior]["exit_reason"] == "RULE")
        if (idx in taken) != (open_at_signal == (signal["action"] == "EXIT")):
            raise ValueError("BACKTEST_REPLAY_ACTION_COVERAGE_MISMATCH")
    native = {"signals": expected["signals"], "trades": trades, "equity": equity, "flat_at_start": True, "flat_at_end": not open_positions}
    if lifecycle:
        if set(states) != {"IS_BOUNDARY", "WINDOW_END"} or len(open_positions) > 1:
            raise ValueError("BACKTEST_REPLAY_BOUNDARY_STATE_INCOMPLETE")
        times = [point["time_ms"] for point in equity]
        if (times != sorted(times) or times[0] != expected["start"] * 1000 or times[-1] != end
                or any(_number(point["equity"]) < 0 for point in equity)
                or len(post_window) > len(open_positions) or any(deal["entry_enum"] != 1 for deal in post_window)):
            raise ValueError("BACKTEST_REPLAY_LIFECYCLE_INVALID")
        previous = expected["start"] * 1000
        ids = {"deal": set(), "order": set()}
        for trade in lifecycles:
            entry = trade["entry"]
            if entry["time_ms"] < previous or entry["time_ms"] >= end:
                raise ValueError("BACKTEST_REPLAY_POSITION_OVERLAP")
            previous = end if "exit" not in trade else trade["exit"]["time_ms"]
            if "exit" in trade and not entry["time_ms"] <= previous < end:
                raise ValueError("BACKTEST_REPLAY_EXIT_TIMING_INVALID")
            for leg in (entry, trade.get("exit")):
                if leg is None:
                    continue
                if (_number(leg["volume"]) != _number(policy["volume"]) or _number(leg["price"]) <= 0
                        or any(leg[key] in used for key, used in ids.items())):
                    raise ValueError("BACKTEST_REPLAY_LIFECYCLE_INVALID")
                for key, used in ids.items():
                    used.add(leg[key])
        for label, state in states.items():
            curve_time = expected["end"] * 1000 if label == "WINDOW_END" else state["observed_at_ms"]
            if { _number(point["equity"]) for point in equity if point["time_ms"] == curve_time } != {_number(state["equity"])}:
                raise ValueError("BACKTEST_REPLAY_BOUNDARY_EQUITY_MISMATCH")
            active = [trade for trade in lifecycles if trade["entry"]["time_ms"] <= state["observed_at_ms"]
                      and ("exit" not in trade or state["observed_at_ms"] < trade["exit"]["time_ms"])]
            if len(active) > 1 or (not active and (state["position"] != "0" or state["side"] != "NONE" or state["entry_time_ms"] != 0
                    or any(_number(state[name]) != 0 for name in ("entry_price", "volume", "stop_loss", "take_profit", "floating_profit", "accrued_swap")))):
                raise ValueError("BACKTEST_REPLAY_BOUNDARY_POSITION_MISMATCH")
            if active:
                trade = active[0]
                if (state["position"] != trade["position"] or state["side"] != trade["side"]
                        or state["entry_time_ms"] != trade["entry"]["time_ms"]
                        or any(_number(state[name]) != _number(value) for name, value in (
                            ("entry_price", trade["entry"]["price"]), ("volume", trade["entry"]["volume"]),
                            ("stop_loss", trade["stop_loss"]), ("take_profit", trade["take_profit"])))):
                    raise ValueError("BACKTEST_REPLAY_BOUNDARY_POSITION_MISMATCH")
        for deal in post_window:
            if (not re.fullmatch("[1-9][0-9]*", deal["deal"]) or deal["deal"] in {leg[0] for rows in positions.values() for leg in rows}
                    or deal["position"] not in {trade["position"] for trade in open_positions}
                    or deal["time_ms"] < states["WINDOW_END"]["observed_at_ms"]):
                raise ValueError("BACKTEST_REPLAY_POST_WINDOW_DEAL_INVALID")
        native.update(open_positions=open_positions, boundary_states=states, post_window_deals=post_window,
            status="OPEN_AT_WINDOW_END" if open_positions else "CLOSED_LIFECYCLE_RECONCILED",
            research_verdict="INCONCLUSIVE", realized_performance_pass=False,
            OOS_disposition="CARRY_OVER_DIAGNOSTIC_NOT_INDEPENDENT")
        for trade in lifecycles:
            trade["entry_partition"] = "IS" if trade["entry"]["time_ms"] < lifecycle["split"] * 1000 else "OOS"
            if "exit" in trade:
                trade["exit_partition"] = "IS" if trade["exit"]["time_ms"] < lifecycle["split"] * 1000 else "OOS"
        native["signal_partition_counts"] = {name: sum(row.get("diagnostic_partition") == name
            for row in expected["signals"]) for name in ("IS", "OOS")}
    if not open_positions:
        _performance(native, expected["signals"], expected["start"], expected["end"])
    return build, native


def normalize_replay(package, captures, *, run_evidence, trusted_run_evidence_sha256):
    """Normalize externally pinned raw Tester captures; no receipt or approval is issued."""
    strategy = package["strategy"]
    pin = package["strategy_sha256"]
    lifecycle = strategy.get("lifecycle")
    parts = {"CONTINUOUS"} if lifecycle else {"IS", "OOS"}
    if lifecycle and (lifecycle.get("version") != "CONTINUOUS_OPEN_END_V1"
                      or lifecycle.get("forced_closure") is not False
                      or lifecycle.get("split") != int(utc(strategy["signal_request"]["evaluation_window"]["split"]).timestamp())):
        raise ValueError("BACKTEST_REPLAY_LIFECYCLE_UNSUPPORTED")
    capture_sha256 = run_evidence.get("capture_sha256", {})
    tester_binary_sha256 = run_evidence.get("tester_binary_sha256")
    dedicated = strategy.get("schema_version") == "r1-native-replay-strategy/v3"
    if (not dedicated and (strategy.get("schema_version") != "r1-native-replay-strategy/v2"
            or any(key in strategy for key in ("financial_binding", "tester_symbol"))
            or "financial_binding_sha256" in strategy["policy"])
            or set(package["partitions"]) != parts or set(strategy["partition_sha256"]) != parts
            or strategy["policy_sha256"] != checksum(canonical_bytes(strategy["policy"]))
            or strategy["signal_sha256"] != strategy["policy"]["signal_sha256"]
            or strategy["tick_source"]["data_checksum"] != strategy["policy"]["tick_dataset_sha256"]
            or strategy["mode"] != MODE or strategy["execution_allowed"] is not False
            or checksum(canonical_bytes(strategy)) != pin or not _pin(tester_binary_sha256)
            or set(captures) != parts or set(capture_sha256) != set(captures)
            or checksum(canonical_bytes(run_evidence)) != trusted_run_evidence_sha256
            or run_evidence.get("strategy_sha256") != pin
            or run_evidence.get("tick_dataset_sha256") != strategy["policy"]["tick_dataset_sha256"]
            or run_evidence.get("cost_assumptions_sha256") != strategy["policy"]["cost_assumptions_sha256"]
            or run_evidence.get("fill_model") != "EVERY_TICK_REAL_TICKS"
            or type(run_evidence.get("execution_delay_ms")) is not int or run_evidence["execution_delay_ms"] != 0
            or run_evidence.get("optimization") is not False):
        raise ValueError("BACKTEST_REPLAY_BINDING_INVALID")
    symbol = strategy["broker_symbol"]
    if dedicated:
        binding = strategy["financial_binding"]
        symbol = binding["tester_symbol"]
        if (not _pin(binding["binding_sha256"]) or binding["binding_sha256"] != strategy["policy"]["financial_binding_sha256"]
                or run_evidence.get("financial_binding_sha256") != binding["binding_sha256"]
                or run_evidence.get("tester_symbol") != symbol or symbol != strategy["tester_symbol"]
                or symbol in (strategy["broker_symbol"], binding["capture_symbol"])):
            raise ValueError("BACKTEST_FINANCIAL_BINDING_MISMATCH")
    elif "financial_binding_sha256" in run_evidence or run_evidence.get("tester_symbol", symbol) != symbol:
        raise ValueError("BACKTEST_FINANCIAL_BINDING_MISMATCH")
    raw = {}
    for part in sorted(parts):
        partition = package["partitions"][part]
        schedule = list(csv.reader(io.StringIO(partition["schedule_csv"]), strict=True))
        if (not schedule or schedule[0][1:4] != [pin, part, symbol]
                or schedule[1:] != [[str(s["signal_time"]), str(idx), s["action"], str(int(s["triggered"]))]
                                   for idx, s in enumerate(partition["signals"])] + [["END"]]
                or partition["tester_ini"] != _tester_ini(symbol, strategy["timeframe"], part,
                    partition["start"], partition["end"], strategy["policy"])):
            raise ValueError("BACKTEST_REPLAY_SCHEDULE_MISMATCH")
        if (checksum(canonical_bytes({key: partition[key] for key in ("start", "end", "signals", "ticks", "tester_ini")})) != strategy["partition_sha256"][part]
                or checksum(partition["schedule_csv"].encode("ascii")) != partition["schedule_sha256"]
                or run_evidence.get("schedule_sha256", {}).get(part) != partition["schedule_sha256"]):
            raise ValueError("BACKTEST_REPLAY_SCHEDULE_MISMATCH")
        _validate_schedule_header(schedule[0], strategy, pin, part, partition)
        data = captures[part]
        if not isinstance(data, bytes) or len(data) > 12 * 1024 * 1024 or checksum(data) != capture_sha256[part]:
            raise ValueError("BACKTEST_REPLAY_CAPTURE_CHECKSUM_MISMATCH")
        raw[part] = data.decode("ascii")
    # No qualified native readback contract exists yet. A host selection or a
    # claim in run evidence cannot promote a prepared v3 profile.
    if dedicated:
        raise ValueError("BACKTEST_FINANCIAL_NATIVE_QUALIFICATION_REQUIRED")
    with localcontext() as context:
        context.prec = 64
        reports = {part: _partition(raw[part], part, pin, package["partitions"][part], strategy["policy"],
            strategy.get("bracket_contract", {}).get("contract"), lifecycle) for part in raw}
    if len({report[0] for report in reports.values()}) != 1:
        raise ValueError("BACKTEST_REPLAY_BUILD_MISMATCH")
    payload = canonical_bytes(raw)
    result = {"schema_version": "r1-native-tester-result/v1", "kind": "MT5_TESTER_SIMULATION",
        "evaluation_mode": MODE, "execution_allowed": False, "signal_sha256": strategy["signal_sha256"],
        "run_evidence_sha256": trusted_run_evidence_sha256,
        "strategy_sha256": pin, "tester_binary_sha256": tester_binary_sha256, "native_report_sha256": checksum(payload),
        "tester_build": next(iter(reports.values()))[0], "currency": strategy["policy"]["currency"], "fill_model": "EVERY_TICK_REAL_TICKS",
        "equity_sampling": "NATIVE_TICK", "optimization": False,
        "partitions": {part: report for part, (_, report) in reports.items()}}
    if lifecycle:
        result.update(schema_version="r1-native-continuous-replay-result/v1", research_verdict="INCONCLUSIVE",
            lifecycle=lifecycle, realized_performance_pass=False)
    return result, payload


def publish_replay_result(root, result, raw, *, run_evidence=None):
    """Stage unadmitted bytes only. The separately reviewed host receipt is mandatory for UI display."""
    directory = _local(root / "results")
    if checksum(raw) != result["native_report_sha256"] or result.get("evaluation_mode") != MODE:
        raise ValueError("BACKTEST_REPLAY_CAPTURE_CHECKSUM_MISMATCH")
    directory.mkdir(exist_ok=True)
    if run_evidence is not None:
        evidence = canonical_bytes(run_evidence)
        if checksum(evidence) != result["run_evidence_sha256"]:
            raise ValueError("BACKTEST_REPLAY_BINDING_INVALID")
        _publish(directory, evidence, prefix="native_run_evidence")
    _publish(directory, raw, prefix="native_tester_raw", suffix="bin")
    return _publish(directory, canonical_bytes(result), prefix="native_tester_result")
