"""Synthetic transport/contract fixtures only; no native invocation or receipts."""
import copy
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

import pytest

from scripts.test_goal_research_workflow import app
from scripts.test_historical_features import configured, compute
from scripts.test_historical_signals import evaluate, rule
from src.config import Config
from src.services.trading.research import native_replay as replay
from src.services.trading.research.data_integration import cost_readiness, historical_requests
from src.services.trading.research.evidence_verification import ApprovedHistoricalSource
from src.services.trading.research.historical_dataset import canonical_bytes, checksum, persist_dataset, utc
from src.services.trading.research.historical_signals import rule_contract
from src.services.trading.research.input_package import _publish
from src.services.trading.research.native_backtest import inspect_native_backtest
from src.services.trading.research.proposal import ResearchContent, ResearchProposal


@pytest.fixture
def research(app, tmp_path, monkeypatch, request):
    variant = getattr(request, "param", None)
    relative = variant in {"relative", "relative_workflow"}
    entry = rule()
    if variant == "relative_workflow":
        from scripts import test_goal_historical_data_integration as offline_history

        original_bars = offline_history.bars

        def bounded_entry_bars(count, start):
            rows = original_bars(count, start)
            for index, row in enumerate(rows):
                row["close"] = 4001.0 if 12 <= index < 20 else 4000.0
            return rows

        monkeypatch.setattr(offline_history, "bars", bounded_entry_bars)
        entry = rule(constants=[4000.5])
    costs = [{"name": name, "value": 0, "unit": unit, "definition": "Explicit fixture assumption only."}
             for name, unit in (("spread", "broker points"), ("commission", "USD/lot round-trip"),
                                ("swap", "USD/trade"), ("slippage", "broker points/execution"))]
    subject, _, _ = configured(app, tmp_path, monkeypatch, signal_rules=[entry], confirmed=True,
                               costs=getattr(request, "param", None) != "capture",
                               specification_updates={"reentry": []}, transaction_costs=costs if relative else None)
    compute(subject, approved=True)
    signals = evaluate(subject, approved=True)
    proposal = subject.inspect_goal_research("A")["proposal"]
    record = subject._goal_research_context("A")[6]
    root = Config.DATA_DIR / "research"
    request = historical_requests(proposal)[0][0].export
    window = proposal.head.content.development.historical_window
    start, split, end = [int(utc(value).timestamp()) for value in (window.start, window.split, window.end)]
    close_stamps = {split * 1000 - 1, end * 1000 - 1}
    stamps = sorted({stamp * 1000 + 1 for stamp in range(int(utc(request.start).timestamp()), end + 1, 60)} | close_stamps)
    ticks = [{"time": stamp // 1000, "time_msc": stamp, "bid": 4010 if stamp in close_stamps else 3999.95,
              "ask": 4010.05 if stamp in close_stamps else 4000, "last": 0, "flags": 6} for stamp in stamps]
    tick_request = replace(request, kind="ticks",
                           end=(utc(window.end) + timedelta(seconds=1)).isoformat(), warmup_records=1)
    folder, manifest = persist_dataset(root / "mt5", tick_request, ticks,
                                       contract={"trade_tick_size": 0.01, "trade_tick_value": 1,
                                                 "volume_min": 0.01, "volume_max": 200,
                                                 "volume_step": 0.01, "currency_profit": "USD",
                                                 "point": 0.01, "digits": 2, "trade_stops_level": 0},
                                       acquired_at=datetime.now(timezone.utc).isoformat())
    policy = {"profile": replay.PROFILE, "signal_sha256": signals["result_sha256"], "side": "BUY", "volume": "0.01",
              "stop_loss": "3990", "take_profit": "4010", "risk_cap": "10", "currency": "USD",
              "server_utc_offset_seconds": 7200, "max_signal_delay_ms": 100, "tick_dataset_sha256": manifest["data_checksum"],
              "cost_assumptions_sha256": checksum(canonical_bytes(cost_readiness(proposal)["assumptions"])),
              "deviation_points": 0, "risk_fraction": "0.01", "initial_deposit": "1000", "leverage": 100}
    if relative:
        policy = {name: value for name, value in policy.items() if name not in {"stop_loss", "take_profit"}}
        policy.update(profile=replay.RELATIVE_PROFILE, stop_distance="10", target_distance="10")
    return root, proposal, record, policy, signals, ApprovedHistoricalSource(folder, manifest["manifest_checksum"], proposal.scope)


def prepare(research, policy=None, approval=None, *, continuous=False):
    root, proposal, record, original, _, source = research
    policy = original if policy is None else policy
    return replay.prepare_replay(root, proposal, record, policy, now=datetime.now(timezone.utc),
                                 reviewed_policy_sha256=approval if approval is not None else checksum(canonical_bytes(policy)),
                                 tick_source=source, continuous=continuous)


def capture(package, part):
    window = package["partitions"][part]
    signals = window["signals"]
    start, end = window["start"] * 1000, window["end"] * 1000
    entry = signals[0]["signal_time"] * 1000 + 1
    rows = [["META", package["strategy_sha256"], part, 5000, "USD", "0.01", 100], ["EQUITY", start, "1000"]]
    rows.extend(["TICK", *quote] for quote in window["ticks"])
    for index, item in enumerate(signals):
        stamp = item["signal_time"]
        rows.append(["SIGNAL", index, stamp, item["action"], int(item["triggered"]), stamp * 1000 + 1])
        if not index:
            if package["strategy"]["policy"]["profile"] == replay.RELATIVE_PROFILE:
                rows.append(["BRACKET", index, "4000", "3990", "4010", "0.01"])
            rows.append(["ACTION", index, "1", "2", "4000", "10"])
        if stamp * 1000 + 1 < end:
            rows.append(["EQUITY", stamp * 1000 + 1, "999"])
    rows.extend([["EQUITY", end - 1, "1008"], ["EQUITY", end, "1008"], ["DEAL", "1", "2", "3", entry, "IN", "BUY", "RULE",
        "4000", "0.01", "3999.95", "4000", "0", "-1", "0", "0"],
        ["DEAL", "4", "5", "3", end - 1, "OUT", "SELL", "TP", "4010", "0.01", "4010", "4010.05", "10", "-1", "0", "0"],
        ["COMPLETE"]])
    return replay._csv(rows).encode("ascii")


def run_evidence(package, captures, evidence_changes=None):
    policy = package["strategy"]["policy"]
    evidence = {"strategy_sha256": package["strategy_sha256"], "tester_binary_sha256": "2" * 64,
        "capture_sha256": {part: checksum(data) for part, data in captures.items()},
        "schedule_sha256": {part: value["schedule_sha256"] for part, value in package["partitions"].items()},
        "tick_dataset_sha256": policy["tick_dataset_sha256"], "cost_assumptions_sha256": policy["cost_assumptions_sha256"],
        "fill_model": "EVERY_TICK_REAL_TICKS", "execution_delay_ms": 0, "optimization": False, **(evidence_changes or {})}
    return evidence


def normalize(package, captures, *, evidence_changes=None):
    evidence = run_evidence(package, captures, evidence_changes)
    return replay.normalize_replay(package, captures, run_evidence=evidence,
                                   trusted_run_evidence_sha256=checksum(canonical_bytes(evidence)))


def test_repeatable_export_and_result_normalization_without_receipt(research):
    root, proposal, _, _, signals, _ = research
    package = prepare(research)
    assert package == prepare(research)
    assert package["strategy"]["broker_symbol"] == "XAUUSDm"
    assert package["strategy"]["signal_request"]["revision_id"] == proposal.head.revision_id
    path = replay.publish_replay_package(root, package)
    assert replay.publish_replay_package(root, package) == path
    assert len(list((root / "results").glob("replay_tester_*.ini"))) == 2
    assert "Model=4\nExecutionMode=0" in package["partitions"]["IS"]["tester_ini"]
    assert "UseLocal=1\nUseRemote=0\nUseCloud=0" in package["partitions"]["OOS"]["tester_ini"]
    captures = {part: capture(package, part) for part in ("IS", "OOS")}
    result, raw = normalize(package, captures)
    assert normalize(package, captures) == (result, raw)
    assert result["partitions"]["IS"]["trades"][0]["net_profit"] == "8"
    assert Decimal(result["partitions"]["IS"]["trades"][0]["entry"]["spread_points"]) == 5
    assert result["evaluation_mode"] == replay.MODE
    path = replay.publish_replay_result(root, result, raw)
    assert replay.publish_replay_result(root, result, raw) == path
    assert not list((root / "results").glob("native_tester_receipt*"))
    assert inspect_native_backtest(root, proposal, signals)["performance"] is None


@pytest.mark.parametrize(("policy", "reason"), [
    ({"stop_loss": "3999.99"}, "SIGNAL_BRACKET_MISMATCH"),
    ({"risk_cap": "9.99"}, "SIGNAL_SNAPSHOT_RISK_EXCEEDED"),
    ({"volume": "0.015"}, "VOLUME_OR_BRACKET_GRID_MISMATCH"),
])
def test_actual_signal_policy_checks_fail_before_package(research, policy, reason):
    with pytest.raises(ValueError, match=reason):
        prepare(research, {**research[3], **policy})


def test_preview_checks_all_possible_closes_without_signals():
    contract = {"trade_tick_size": .01, "trade_tick_value": 1, "volume_min": .01,
                "volume_max": 1, "volume_step": .01, "currency_profit": "USD"}
    report = replay.preview_buy_policy(contract, [[60120, "100", "100.05"], [120150, "102", "102.05"]],
                                       [(0, 180)], 60)
    assert report["status"] == "PROPOSED_UNAPPROVED" and report["candidate_closes"] == 2
    assert report["fields"]["stop_loss"] == "99.99"
    assert report["max_snapshot_loss"] == "2.06" and report["max_observed_delay_ms"] == 150


def test_delegated_is_bracket_includes_costs_without_using_oos():
    contract = {"trade_tick_size": .01, "point": .01, "trade_tick_value": 1,
                "volume_min": .01, "volume_max": 1, "volume_step": .01, "currency_profit": "USD"}
    scenario = {"fields": {"volume": "0.01", "risk_cap": "5", "initial_deposit": "10000",
                           "risk_fraction": "0.01", "max_signal_delay_ms": 1000},
                "commission_per_lot_round_trip": "10", "slippage_points": "20"}
    rows = [[60120, "100", "100.05"], [120150, "102", "102.05"]]
    result = replay.preview_buy_policy(contract, rows + [[180001, "999", "999.05"]],
                                      [(0, 180)], 60, scenario=scenario)
    assert result == replay.preview_buy_policy(contract, rows, [(0, 180)], 60, scenario=scenario)
    assert result["fields"]["take_profit"] == "102.26"
    assert Decimal(result["max_modeled_loss"]) == Decimal("2.56") and result["calibration"] == "IS_ONLY"
    scenario["fields"]["risk_cap"] = "2.55"
    with pytest.raises(ValueError, match="IS_BRACKET_OR_BUDGET_INCOMPATIBLE"):
        replay.preview_buy_policy(contract, rows, [(0, 180)], 60, scenario=scenario)


@pytest.mark.parametrize("ask,stop,target", [("100.005", "99.01", "102.01"),
                                           ("4065.187", "4064.19", "4067.19")])
def test_relative_bracket_rounding_and_quote_side(ask, stop, target):
    policy = {"profile": replay.RELATIVE_PROFILE, "side": "BUY", "stop_distance": "1", "target_distance": "2"}
    assert replay.entry_bracket(policy, {"trade_tick_size": "0.01"}, "99", ask) == (Decimal(stop), Decimal(target))
    with pytest.raises(ValueError, match="BRACKET_INVALID"):
        replay.entry_bracket({**policy, "stop_distance": "0"}, {"trade_tick_size": "0.01"}, "99", ask)


def test_relative_calibration_uses_only_is_entries_and_preserves_inputs():
    contract = {"trade_tick_size": .01, "point": .01, "trade_tick_value": 1,
                "volume_min": .01, "volume_max": 1, "volume_step": .01, "currency_profit": "USD"}
    policy = {"profile": replay.PROFILE, "side": "BUY", "stop_loss": "90", "take_profit": "110",
              "volume": "0.01", "currency": "USD", "max_signal_delay_ms": 1000}
    signals = {"partitions": {"IS": [{"action": "ENTRY", "triggered": True, "signal_time": 60}], "OOS": []}}
    quotes = [[60001, "99.95", "100"]]
    frozen = copy.deepcopy((signals, quotes, policy))
    actual = replay.calibrate_relative_bracket(signals, quotes, policy, contract, is_end=120)
    assert actual["stop_distance"] == actual["target_distance"] == "10"
    assert (signals, quotes, policy) == frozen
    signals["partitions"]["OOS"] = [{"action": "ENTRY", "triggered": True, "signal_time": 120}]
    assert replay.calibrate_relative_bracket(signals, quotes + [[120001, "999", "999.05"]], policy, contract, is_end=120) == actual
    with pytest.raises(ValueError, match="CALIBRATION_IS_BOUNDARY_UNSUPPORTED"):
        replay.calibrate_relative_bracket(signals, quotes, policy, contract, is_end=60)


def test_relative_policy_revision_requires_explicit_delegation(app):
    subject, _, _ = app
    with pytest.raises(ValueError, match="EXPLICIT_APPROVAL_REQUIRED"):
        subject.revise_goal_replay_bracket("A", "not-approved", "stale")


@pytest.mark.parametrize("research", ["capture"], indirect=True)
def test_capture_only_prepares_without_financial_costs_and_never_certifies_them(research):
    import csv
    import io
    root, proposal, original, policy, signals, source = research
    record = copy.deepcopy(original)
    record["pilot_tick_review"] = {"revision_id": proposal.head.revision_id,
        "scope": proposal.scope.model_dump(mode="json"), "purpose": "BOUNDED_REPLAY_REQUIRES_NATIVE_TICK_COMPARISON",
        "tick": {"dataset_id": source.folder.name, "manifest_sha256": source.manifest_checksum,
                 "data_sha256": policy["tick_dataset_sha256"]}}
    assumptions = {"initial_deposit": "1000", "currency": "USD", "leverage": 100}
    now = datetime.now(timezone.utc)
    with pytest.raises(ValueError, match="WINDOW_OR_COSTS_NOT_READY"):
        prepare(research)
    package = replay.prepare_capture(root, proposal, record, tester_assumptions=assumptions, now=now)
    assert package == replay.prepare_capture(root, proposal, record, tester_assumptions=assumptions, now=now)
    assert not package["strategy"]["simulate_orders"] and package["strategy"]["broker_utc_offset"] is None
    assert package["strategy"]["tick_count"] == len(list(csv.reader(io.StringIO(package["files"]["ticks.tsv"]), delimiter="\t"))) - 1
    assert "ApprovedResearchReplay=false" in package["files"]["SignalReplay.set"]
    path = replay.publish_capture_package(root, package)
    assert path == replay.publish_capture_package(root, package)
    assert proposal.to_json() == original["proposal"]
    expected = package["capture"]
    ticks = expected["ticks"]
    rows = [["CAPTURE_META", package["strategy_sha256"], "CONTINUOUS", 5000, package["strategy"]["custom_symbol"], "0.01", 2]]
    rows += [["TICK", *tick] for tick in ticks]
    for index, signal in enumerate(expected["signals"]):
        observed = next(q[0] for q in ticks if q[0] > signal["signal_time"] * 1000)
        rows.append(["SIGNAL", index, signal["signal_time"], signal["action"], int(signal["triggered"]), observed])
    for label, boundary in (("IS_BOUNDARY", expected["split"]), ("WINDOW_END", expected["end"])):
        rows.append(["CAPTURE_BOUNDARY", label, *next(tick for tick in ticks if tick[0] >= boundary * 1000)])
    rows.append(["CAPTURE_COMPLETE"])
    report = replay.normalize_capture(package, replay._csv(rows).encode())
    assert report["byte_comparison"] == "MATCH" and not report["native_execution_attested"]
    assert not report["financial_certification"] and "trades" not in report
    for kind in ("ACTION", "DEAL", "EQUITY"):
        with pytest.raises(ValueError, match="FINANCIAL_OR_UNEXPECTED"):
            replay.normalize_capture(package, replay._csv([*rows[:-1], [kind, "forbidden"], rows[-1]]).encode())
    damaged = copy.deepcopy(rows)
    damaged[1][2] = "1"
    with pytest.raises(ValueError, match="NATIVE_TICK_MISMATCH"):
        replay.normalize_capture(package, replay._csv(damaged).encode())
    changed = copy.deepcopy(package)
    changed["capture"]["ticks"][0][1] = "1"
    with pytest.raises(ValueError, match="BINDING_INVALID"):
        replay.normalize_capture(changed, replay._csv(rows).encode())
    record["pilot_tick_review"]["revision_id"] = "stale"
    with pytest.raises(ValueError, match="APPROVED_TICK_SOURCE_REQUIRED"):
        replay.prepare_capture(root, proposal, record, tester_assumptions=assumptions, now=now)


@pytest.mark.parametrize("change,reason", [({"trade_stops_level": 100}, "STOPS_LEVEL"),
                                          ({"trade_stops_level": None}, "NUMBER_UNAVAILABLE"),
                                          ({"point": 0}, "CONTRACT_SNAPSHOT")])
def test_relative_bracket_does_not_default_unknown_symbol_constraints(change, reason):
    policy = {"profile": replay.RELATIVE_PROFILE, "side": "BUY", "stop_distance": "1",
              "target_distance": "2", "volume": "0.01", "currency": "USD"}
    contract = {"trade_tick_size": .01, "point": .01, "trade_tick_value": 1, "trade_stops_level": 0,
                "volume_min": .01, "volume_max": 1, "volume_step": .01, "currency_profit": "USD"}
    with pytest.raises(ValueError, match=reason):
        replay._entry_loss(policy, {**contract, **change}, "99.95", "100")


@pytest.mark.parametrize("research", ["relative"], indirect=True)
@pytest.mark.parametrize("tamper", [False, True])
def test_relative_native_transport_and_normalization(research, tamper):
    package = prepare(research)
    assert package == prepare(research)
    assert package["partitions"]["IS"]["schedule_csv"].startswith("SIGNAL_REPLAY_V2,")
    assert package["strategy"]["bracket_contract"]["rounding"] == "TICK_HALF_UP"
    captures = {part: capture(package, part) for part in ("IS", "OOS")}
    if tamper:
        captures["IS"] = captures["IS"].replace(b"BRACKET,0,4000,3990", b"BRACKET,0,4000,3991")
        with pytest.raises(ValueError, match="NATIVE_BRACKET_MISMATCH"):
            normalize(package, captures)
    else:
        result, _ = normalize(package, captures)
        assert Decimal(result["partitions"]["IS"]["trades"][0]["stop_loss"]) == Decimal("3990")


def continuous_rows(package, open_end):
    import csv
    import io
    schedule = package["partitions"]["CONTINUOUS"]
    rows = list(csv.reader(io.StringIO(capture(package, "CONTINUOUS").decode())))
    entry = schedule["signals"][0]["signal_time"] * 1000 + 1
    for label, boundary in (("IS_BOUNDARY", package["strategy"]["lifecycle"]["split"]), ("WINDOW_END", schedule["end"])):
        quote = next(q for q in schedule["ticks"] if q[0] >= boundary * 1000)
        positioned = label == "IS_BOUNDARY" or open_end
        rows.insert(-1, ["STATE", label, quote[0], quote[1], quote[2], "999" if positioned else "1008",
            "3" if positioned else "0", "BUY" if positioned else "NONE", entry if positioned else 0,
            "4000" if positioned else "0", "0.01" if positioned else "0", "3990" if positioned else "0",
            "4010" if positioned else "0", "0", "0"])
    if open_end:
        rows = [row for row in rows if not (row[0] == "DEAL" and row[5] == "OUT")]
        # Explicit fixture account state; not a Python fill or realized-return calculation.
        for row in rows:
            if row[0] == "EQUITY" and int(row[1]) >= schedule["end"] * 1000 - 1:
                row[2] = "999"
        rows.insert(-1, ["POST_WINDOW_DEAL", "4", "3", schedule["end"] * 1000 + 1,
                         "1", "0", "end of test", "8"])
    return rows


@pytest.mark.parametrize("research", ["relative"], indirect=True)
@pytest.mark.parametrize("open_end", [False, True])
def test_continuous_replay_carries_position_and_never_invents_a_close(research, open_end):
    package = prepare(research, continuous=True)
    assert set(package["partitions"]) == {"CONTINUOUS"}
    assert package == prepare(research, continuous=True)
    with pytest.raises(ValueError, match="LIFECYCLE_UNSUPPORTED"):
        prepare(research, continuous="false")
    schedule = package["partitions"]["CONTINUOUS"]
    assert len(schedule["signals"]) == sum(len(rows) for rows in research[4]["result"]["partitions"].values())
    assert schedule["schedule_csv"].startswith("SIGNAL_REPLAY_V3,")
    rows = continuous_rows(package, open_end)
    captures = {"CONTINUOUS": replay._csv(rows).encode()}
    result, _ = normalize(package, captures)
    native = result["partitions"]["CONTINUOUS"]
    assert result["schema_version"] == "r1-native-continuous-replay-result/v1"
    assert result["research_verdict"] == "INCONCLUSIVE" and not result["realized_performance_pass"]
    assert native["boundary_states"]["IS_BOUNDARY"]["position"] == "3"
    assert native["signal_partition_counts"] == {part: len(rows) for part, rows in research[4]["result"]["partitions"].items()}
    assert native["flat_at_end"] is (not open_end)
    assert len(native["trades"]) == (0 if open_end else 1)
    if open_end:
        assert native["status"] == "OPEN_AT_WINDOW_END"
        assert "exit" not in native["open_positions"][0] and "net_profit" not in native["open_positions"][0]
        assert native["post_window_deals"][0]["classification"] == "TEST_END_LIQUIDATION"
    for corruption in ("position", "quote", "missing", "equity"):
        damaged = copy.deepcopy(rows)
        state = next(row for row in damaged if row[:2] == ["STATE", "WINDOW_END"])
        if corruption == "position": state[6] = "999"
        elif corruption == "quote": state[3] = "1"
        elif corruption == "equity": state[5] = "1"
        else: damaged.remove(state)
        with pytest.raises(ValueError, match="BOUNDARY"):
            normalize(package, {"CONTINUOUS": replay._csv(damaged).encode()})


@pytest.mark.parametrize("continuous", [False, True])
@pytest.mark.parametrize("research", ["relative"], indirect=True)
def test_point_matches_pinned_contract_in_both_replay_modes(research, continuous):
    package = prepare(research, continuous=continuous)
    part = "CONTINUOUS" if continuous else "IS"
    captures = {part: replay._csv(continuous_rows(package, False)).encode()} if continuous else {
        name: capture(package, name) for name in package["partitions"]}
    original = captures[part]
    normalize(package, captures)
    meta, rest = original.split(b"\n", 1)
    fields = meta.rstrip(b"\r").split(b",")
    for point, reason in [
        (b"0.010000000000", None),
        (b"0.010000000001", "POINT_CONTRACT_MISMATCH"),
        (b"0.1", "POINT_CONTRACT_MISMATCH"),
        (b"0", "POINT_INVALID"), (b"-0.01", "POINT_INVALID"),
        (b"", "NUMBER_UNAVAILABLE_OR_INVALID"), (b"NaN", "NUMBER_UNAVAILABLE_OR_INVALID"),
        (b"Infinity", "NUMBER_UNAVAILABLE_OR_INVALID"),
    ]:
        captures[part] = b",".join([*fields[:5], point, *fields[6:]]) + b"\n" + rest
        if reason:
            with pytest.raises(ValueError, match=reason):
                normalize(package, captures)
        else:
            normalize(package, captures)
    captures[part] = b",".join([*fields[:5], *fields[6:]]) + b"\n" + rest
    with pytest.raises(ValueError, match="CAPTURE_INCOMPLETE"):
        normalize(package, captures)
    captures[part] = original
    partition = package["partitions"][part]
    header, remainder = partition["schedule_csv"].split("\n", 1)
    columns = header.split(",")
    for index, value, reason in [
        (19, "0.0100", None), (19, "0.1", "SCHEDULE_CONTRACT_MISMATCH"),
        (18, "0.02", "SCHEDULE_CONTRACT_MISMATCH"), (20, "1", "SCHEDULE_CONTRACT_MISMATCH"),
        (4, "300", "SCHEDULE_MISMATCH"),
    ] + ([(-1, "1", "SCHEDULE_MISMATCH")] if continuous else []):
        changed = columns.copy()
        changed[index] = value
        partition["schedule_csv"] = ",".join(changed) + "\n" + remainder
        partition["schedule_sha256"] = checksum(partition["schedule_csv"].encode())
        if reason:
            with pytest.raises(ValueError, match=reason):
                normalize(package, captures)
        else:
            normalize(package, captures)


@pytest.mark.parametrize("mutation", ["extra", "wrong_signal", "risk", "clock", "bracket", "approval", "costs"])
def test_rejects_unreviewed_or_unsupported_policy(research, mutation):
    policy = dict(research[3])
    changes = {"extra": {"management": "TRAIL"}, "wrong_signal": {"signal_sha256": "9" * 64}, "risk": {"risk_cap": "0"},
               "clock": {"server_utc_offset_seconds": False}, "bracket": {"stop_loss": "4100"},
               "costs": {"cost_assumptions_sha256": "0" * 64}}
    policy.update(changes.get(mutation, {}))
    with pytest.raises(ValueError, match="POLICY|BRACKET"):
        prepare(research, policy, approval="0" * 64 if mutation == "approval" else None)


@pytest.mark.parametrize("mutation,reason", [
    ("unapproved", "APPROVED_TICK_SOURCE_REQUIRED"),
    ("manifest", "RESEARCH_SOURCE_PIN_MISMATCH"),
    ("data", "TICK_PROVENANCE_MISMATCH"),
    ("window", "TICK_WINDOW_OR_BOUNDARY_MISSING"),
    ("gap", "TICK_MINUTE_GAP"),
])
def test_tick_approval_and_actual_coverage(research, mutation, reason):
    from src.services.trading.research.historical_dataset import load_dataset

    root, proposal, record, original, _, source = research
    policy = dict(original)
    manifest, ticks = load_dataset(source.folder, require_verified=False)
    if mutation == "unapproved":
        source = None
    elif mutation == "manifest":
        source = replace(source, manifest_checksum="0" * 64)
    elif mutation == "data":
        policy["tick_dataset_sha256"] = "0" * 64
    else:
        req = historical_requests(proposal)[0][0].export
        window = proposal.head.content.development.historical_window
        missing = int(utc(window.start).timestamp()) // 60
        remaining = ticks[:-1] if mutation == "window" else [r for r in ticks if r["time_msc"] // 60000 != missing]
        req = replace(req, kind="ticks",
                      end=manifest["request"]["end"], warmup_records=1)
        folder, manifest = persist_dataset(root / "mt5", req, remaining, contract={},
                                           acquired_at=datetime.now(timezone.utc).isoformat())
        source = ApprovedHistoricalSource(folder, manifest["manifest_checksum"], proposal.scope)
        policy["tick_dataset_sha256"] = manifest["data_checksum"]
    with pytest.raises(ValueError, match=reason):
        replay.prepare_replay(root, proposal, record, policy, now=datetime.now(timezone.utc), tick_source=source,
                              reviewed_policy_sha256=checksum(canonical_bytes(policy)))


def test_tick_inspection_preserves_partial_and_does_not_approve(research):
    root, proposal, record, policy, _, source = research
    request = historical_requests(proposal)[0][0]
    manifest, quotes = replay.inspect_replay_tick_archive(
        source.folder, request.export, manifest_sha256=source.manifest_checksum,
        data_sha256=policy["tick_dataset_sha256"], start=int(utc(request.start).timestamp()),
        end=int(utc(request.end).timestamp()), now=datetime.now(timezone.utc),
    )
    assert manifest["quality"]["status"] == "PARTIAL" and quotes
    with pytest.raises(ValueError, match="APPROVED_TICK_SOURCE_REQUIRED"):
        replay.prepare_replay(root, proposal, record, policy, now=datetime.now(timezone.utc),
                              reviewed_policy_sha256=checksum(canonical_bytes(policy)))


def stage_pilot_in_separate_chat(subject, research):
    root, source_proposal, record, policy, _, tick_source = research
    _, _, _, plan, scope, key, _ = subject._goal_research_context("B")
    content = ResearchContent.model_validate({
        **source_proposal.head.content.model_dump(), "evidence": (),
    })
    plan.constraints["trading_scope"] = source_proposal.scope.trading_scope
    draft = ResearchProposal.from_plan(plan, scope=source_proposal.scope, origin="AI_RESEARCHED", content=content,
                                      created_at=datetime.now(timezone.utc))
    folder = root / "readiness"
    raw = draft.to_json().encode()
    _publish(folder, raw, prefix="proposal")
    bar = next(iter(record["historical"].values()))
    packet = {"proposal": {"proposal_id": draft.proposal_id, "revision_id": draft.head.revision_id,
              "export_sha256": checksum(raw), "rules_sha256": rule_contract(draft)["rules_sha256"]},
              "bar_source": {name: bar[name] for name in ("dataset_id", "manifest_sha256", "data_sha256")},
              "tick_source": {"dataset_id": tick_source.folder.name, "manifest_sha256": tick_source.manifest_checksum,
                              "data_sha256": policy["tick_dataset_sha256"], "status": "PARTIAL"},
              "symbol_metadata": {}, "fixed_profile": {}, "missing_review": {"policy": [
                  "volume", "stop_loss", "take_profit", "risk_cap", "risk_fraction", "initial_deposit", "currency",
                  "leverage", "server_utc_offset_seconds", "max_signal_delay_ms"]}}
    payload = canonical_bytes(packet)
    _publish(folder, payload, prefix="g4_pilot_review")
    result = subject.stage_goal_replay_draft("B", key, checksum(payload))
    assert result == subject.stage_goal_replay_draft("B", key, checksum(payload))
    return draft, scope, key, packet, result


def test_stage_pilot_once_preserves_rules_and_grants_no_approvals(app, research):
    subject, db, _ = app
    other = copy.deepcopy(db.docs["A"])
    draft, scope, key, _, result = stage_pilot_in_separate_chat(subject, research)
    proposal = result["proposal"]
    assert proposal.head.content == draft.head.content and proposal.scope == scope
    assert proposal.head.revision_id != draft.head.revision_id and not proposal.reviews
    assert subject.inspect_goal_historical_data("B")["requests"][0]["approval"] == "NOT_APPROVED"
    staged = subject._goal_research_context("B")[6]
    assert not {"feature_run", "signal_run", "signal_rules_review", "pilot_policy_review"} & staged.keys()
    with pytest.raises(ValueError, match="EXPLICIT_APPROVAL"):
        subject.review_goal_replay_policy("B", key, proposal.head.revision_id, {}, tick_approved=True, policy_approved=False)
    with pytest.raises(ValueError, match="POLICY_NOT_REVIEWED"):
        subject.prepare_goal_native_replay("B", key, proposal.head.revision_id)
    assert db.docs["A"] == other


@pytest.mark.parametrize("research", ["relative_workflow"], indirect=True)
def test_public_relative_bracket_workflow_preserves_rollover_blocker(app, research, monkeypatch):
    from scripts.test_historical_signals import signal_page

    subject, db, _ = app
    _, _, key, packet, view = stage_pilot_in_separate_chat(subject, research)
    session = "B"
    proposal = view["proposal"]
    current = lambda: subject.inspect_goal_research(session)["proposal"].head.revision_id
    with pytest.raises(ValueError, match="SCENARIO_DRAFT_REQUIRED"):
        subject.revise_goal_replay_bracket(session, key, current(), delegated_by_operator=True)
    development = proposal.head.content.development.model_dump(mode="json")
    for cost in development["transaction_costs"]:
        cost["definition"] = "Operator-confirmed synthetic fixture assumption only."
    subject.develop_goal_research(session, key, current(), development_json=json.dumps(development),
                                  confirmed_signal_rules=True)
    source = subject.inspect_goal_historical_data(session)["requests"][0]
    subject.approve_goal_history(session, key, current(), source["request_id"], source["manifest_sha256"])
    subject.review_goal_research(session, key, current())
    request_id = subject.inspect_goal_historical_data(session)["requests"][0]["request_id"]
    subject.prepare_goal_evaluation_input(session, key, current(), request_id)
    feature = subject.inspect_goal_research_features(session)["request"]
    subject.compute_goal_research_features(session, key, current(), feature["request_sha256"], approved=True)
    signal = subject.inspect_goal_research_signals(session)["request"]
    subject.evaluate_goal_research_signals(session, key, current(), signal["request_sha256"], approved=True)
    signals = subject.inspect_goal_research_signals(session)
    assert signals["status"] == "PASS"
    proposal = subject.inspect_goal_research(session)["proposal"]
    root, _, _, pilot_policy, _, source = research
    policy = dict(pilot_policy, signal_sha256=signals["result_sha256"],
                  cost_assumptions_sha256=checksum(canonical_bytes(cost_readiness(proposal)["assumptions"])))
    binding = binding_fixture((root, proposal, subject._goal_research_context(session)[6], policy, signals,
                               ApprovedHistoricalSource(source.folder, source.manifest_checksum, proposal.scope)))
    pin = pin_fixture(root, "native_financial_binding", binding)
    monkeypatch.setenv("RESEARCH_NATIVE_FINANCIAL_BINDING_SHA256", pin)
    assert subject.inspect_goal_financial_binding(session, key, current())["tester_symbol"] == "Review_A"
    names = packet["missing_review"]["policy"]
    scenario_fields = {name: research[3][name] for name in names if name not in ("stop_loss", "take_profit")}
    scenario_fields.update(stop_loss="3990", take_profit="4010")
    scenario = {"fields": scenario_fields, "commission_per_lot_round_trip": "0", "slippage_points": "0",
                "cost_drafts": cost_readiness(proposal)["assumptions"]}
    revision = current()
    draft = subject.stage_goal_replay_scenario(session, key, revision, scenario)
    with pytest.raises(ValueError, match="REVISION_CONFLICT"):
        subject.revise_goal_replay_bracket(session, key, "stale", delegated_by_operator=True)
    with pytest.raises(ValueError, match="SCENARIO_ALREADY_FROZEN"):
        subject.stage_goal_replay_scenario(session, key, revision, {**scenario, "slippage_points": "1"})
    subject.review_goal_replay_policy(session, key, revision, {}, tick_approved=True, policy_approved=False, source_only=True)
    view = subject.revise_goal_replay_bracket(session, key, revision, delegated_by_operator=True)
    bracket = view["pilot_bracket_revisions"][-1]
    assert bracket["decision"] == "APPROVED_RESEARCH_BRACKET_ONLY"
    fields = {name: str(value) for name, value in bracket["policy"].items() if name != "side"}
    subject.review_goal_replay_policy(session, key, revision, fields, tick_approved=True, policy_approved=True,
                                     expected_binding_sha256=pin)
    assert subject.inspect_goal_research(session)["pilot_policy_review"]["financial_binding_sha256"] == pin
    with pytest.raises(ValueError, match="ROLLOVER_OR_SWAP_MODEL_UNVERIFIED"):
        subject.prepare_goal_native_replay(session, key, revision, continuous=True)
    assert subject.inspect_goal_research(session)["pilot_scenario_draft"] == draft
    page = signal_page(subject, db, session)
    assert not page.exception
    assert any("ROLLOVER_OR_SWAP_MODEL_UNVERIFIED" in item.value for item in page.warning)
    assert not any(button.label == "Prepare approved native replay package" for button in page.button)


@pytest.mark.parametrize("source_only", [False, True])
def test_reviewed_pilot_policy_prepares_without_running_tester(app, research, source_only):
    subject, db, _ = app
    root, proposal, _, policy, _, source = research
    _, _, _, _, _, key, _ = subject._goal_research_context("A")
    names = ("volume", "stop_loss", "take_profit", "risk_cap", "risk_fraction", "initial_deposit",
             "currency", "leverage", "server_utc_offset_seconds", "max_signal_delay_ms")
    fields = {name: str(policy[name]) for name in names}
    record = db.docs["A"]["research_proposals"][key]
    record["pilot_review"] = {"missing_review": {"policy": list(names)},
        "specification_sha256": checksum(canonical_bytes(
            proposal.head.content.development.model_dump(mode="json", exclude={"transaction_costs"}))),
        "tick_source": {"dataset_id": source.folder.name, "manifest_sha256": source.manifest_checksum,
                        "data_sha256": policy["tick_dataset_sha256"]}}
    revision = proposal.head.revision_id
    if source_only:
        subject.review_goal_replay_policy("A", key, revision, {}, tick_approved=True, policy_approved=False,
                                          source_only=True, delegated_by_operator=True)
        saved = subject._goal_research_context("A")[6]
        assert saved["pilot_tick_review"]["archive_status"] == "PARTIAL"
        assert saved["pilot_tick_review"]["approval_provenance"] == "OPERATOR_DELEGATED_CODEX"
        assert "pilot_policy_review" not in saved
        with pytest.raises(ValueError, match="POLICY_NOT_REVIEWED"):
            subject.prepare_goal_native_replay("A", key, revision)
        return
    subject.review_goal_replay_policy("A", key, revision, fields, tick_approved=True, policy_approved=True)
    result = subject.prepare_goal_native_replay("A", key, revision)
    assert (root / "results" / result).is_file()
    assert subject.prepare_goal_native_replay("A", key, revision) == result
    assert not list((root / "results").glob("native_tester_receipt*"))


@pytest.mark.parametrize("mutation", ["incomplete", "signal", "deal", "scope", "schedule", "model", "checksum",
                                      "tick_source", "missing_equity", "different_tick", "missing_tick", "different_deal_quote"])
def test_rejects_unbound_or_incomplete_native_capture(research, mutation):
    package = copy.deepcopy(prepare(research))
    captures = {part: capture(package, part) for part in ("IS", "OOS")}
    changes = {}
    if mutation == "incomplete":
        captures["IS"] = captures["IS"].replace(b"COMPLETE", b"FAILED")
    elif mutation == "signal":
        captures["IS"] = captures["IS"].replace(b",ENTRY,1,", b",ENTRY,0,", 1)
    elif mutation == "deal":
        captures["IS"] = captures["IS"].replace(b",OUT,SELL,TP,", b",OUT,BUY,TP,")
    elif mutation == "scope":
        captures["IS"] = captures["OOS"]
    elif mutation == "schedule":
        package["partitions"]["IS"]["signals"][0]["action"] = "EXIT"
    elif mutation == "model":
        changes["fill_model"] = "OPEN_ONLY"
    elif mutation == "checksum":
        changes["capture_sha256"] = {part: "0" * 64 for part in captures}
    elif mutation == "missing_equity":
        lines = captures["IS"].splitlines(keepends=True)
        index = next(i for i, row in enumerate(lines) if row.endswith(b",999\n"))
        captures["IS"] = b"".join(lines[:index] + lines[index + 1:])
    elif mutation in {"missing_tick", "different_tick"}:
        lines = captures["IS"].splitlines(keepends=True)
        index = next(i for i, row in enumerate(lines) if row.startswith(b"TICK,"))
        lines[index] = b"" if mutation == "missing_tick" else lines[index].replace(b"3999.95", b"3999.94")
        captures["IS"] = b"".join(lines)
    elif mutation == "different_deal_quote":
        captures["IS"] = captures["IS"].replace(b",3999.95,4000,0,-1,", b",3999.94,4000,0,-1,")
    else:
        changes["tick_dataset_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="BACKTEST_REPLAY_"):
        normalize(package, captures, evidence_changes=changes)


def binding_fixture(research):
    root, proposal, record, policy, signals, source = research
    package = prepare(research)
    strategy = package["strategy"]
    first, second = (package["partitions"][part] for part in ("IS", "OOS"))
    scope = {"start": first["start"], "split": second["start"], "end": second["end"],
             "ticks": first["ticks"][:-1] + second["ticks"],
             "signals": replay.replay_signals(signals["result"], "CONTINUOUS")}
    tick = {"dataset_id": source.folder.name, "manifest_sha256": source.manifest_checksum,
            "data_sha256": policy["tick_dataset_sha256"]}
    count = json.loads((source.folder / "manifest.json").read_bytes())["record_count"]
    common = dict(execution_allowed=False, purpose="CAPTURE_ONLY", financial_certification=False)
    origin = dict(**common, schema_version="r1-native-capture/v1", custom_symbol="Quotes_A",
                  capture_sha256=checksum(canonical_bytes(scope)), archive_status="PARTIAL",
                  signal_request=strategy["signal_request"], tick_source=tick, simulate_orders=False,
                  signal_sha256=signals["result_sha256"], tick_count=count)
    comparison = dict(**common, schema_version="r1-native-capture-comparison/v1", byte_comparison="MATCH",
                      strategy_sha256=checksum(canonical_bytes(origin)), capture_sha256="1"*64,
                      native_execution_attested=False, tick_matches=len(scope["ticks"]), signal_matches=len(scope["signals"]))
    profile = dict(schema_version="g4-financial-profile-candidate/v1", symbol="Review_A",
                   broker_origin=strategy["broker_symbol"], preserved_symbol=origin["custom_symbol"],
                   source_ticks=count, source_bars=12, source_capture_sha256=comparison["capture_sha256"],
                   files={"G4FinancialProfile.mq5": "2"*64, "G4FinancialProfilePins.mqh": "3"*64},
                   status="PREPARED_NOT_NATIVE_VERIFIED", historical_validity="UNKNOWN_CURRENT_SNAPSHOT_ONLY",
                   execution_allowed=False, profile_creation_authorized=False, tester_run_authorized=False,
                   snapshot_sha256="4"*64, comparison_sha256=checksum(canonical_bytes(comparison)))
    return replay.prepare_financial_binding(profile, comparison, origin)


def pin_fixture(root, name, value):
    payload = canonical_bytes(value)
    _publish(root / "results", payload, prefix=name)
    return checksum(payload)


@pytest.mark.parametrize("case", ["missing", "alias", "broker", "target", "ticks", "strategy", "tamper",
                                  "untrusted", "scope", "qualified", "manifest", "revision", "window"])
def test_financial_identity_rejects_conflicts(research, case):
    root, proposal, record, policy, signals, source = research
    binding = binding_fixture(research)
    profile = binding["manifest"]
    if case == "missing": profile.pop("symbol")
    if case == "alias": profile["symbol"] = binding["tester_symbol"] = profile["preserved_symbol"]
    if case == "broker": profile["broker_origin"] = "Another"
    if case == "target": binding["tester_symbol"] = "Another"
    if case == "ticks": binding["capture_strategy"]["tick_source"]["dataset_id"] = "other"
    if case == "scope": binding["capture_strategy"]["signal_sha256"] = "a"*64
    if case == "revision": binding["capture_strategy"]["signal_request"]["revision_id"] = "stale"
    if case == "window": binding["capture_strategy"]["capture_sha256"] = "c" * 64
    if case == "strategy": binding["capture_strategy"]["custom_symbol"] = "Another"
    if case == "qualified": profile["status"] = "VERIFIED"
    if case in ("ticks", "scope", "revision", "window"):
        binding["comparison"]["strategy_sha256"] = checksum(canonical_bytes(binding["capture_strategy"]))
        profile["comparison_sha256"] = checksum(canonical_bytes(binding["comparison"]))
    binding["manifest_sha256"] = checksum(canonical_bytes(profile))
    if case == "manifest": profile["snapshot_sha256"] = "5"*64
    pin = pin_fixture(root, "native_financial_binding", binding)
    if case == "tamper": (root / "results" / f"native_financial_binding_{pin}.json").write_bytes(b"{}")
    selected = dict(policy, financial_binding_sha256=pin)
    with pytest.raises(ValueError, match="FINANCIAL_BINDING|INTEGRITY"):
        replay.prepare_replay(root, proposal, record, selected, now=datetime.now(timezone.utc), tick_source=source,
            reviewed_policy_sha256=checksum(canonical_bytes(selected)), trusted_binding_sha256="" if case=="untrusted" else pin)


def test_host_binding_review_preparation_and_stale_selection(app, research, monkeypatch):
    from scripts.test_historical_signals import signal_page

    subject, db, _ = app
    root, proposal, _, policy, _, source = research
    key = subject.inspect_goal_research("A")["key"]
    revision = proposal.head.revision_id
    binding = binding_fixture(research)
    pin = pin_fixture(root, "native_financial_binding", binding)
    fields = {k:str(v) for k,v in policy.items() if k not in {"profile","side","signal_sha256","cost_assumptions_sha256",
                                                              "tick_dataset_sha256","deviation_points"}}
    db.docs["A"]["research_proposals"][key]["pilot_review"] = {
        "draft": {"revision_id": revision}, "imported_revision_id": revision, "symbol_metadata": {},
        "fixed_profile": {}, "bar_source": {"manifest_sha256": "a" * 64},
        "missing_review":{"policy":list(fields)}, "tick_source":binding["capture_strategy"]["tick_source"],
        "specification_sha256":checksum(canonical_bytes(proposal.head.content.development.model_dump(
            mode="json", exclude={"transaction_costs"})))}
    env = "RESEARCH_NATIVE_FINANCIAL_BINDING_SHA256"
    monkeypatch.setenv(env, pin)
    assert subject.inspect_goal_financial_binding("A", key, revision)["tester_symbol"] == "Review_A"
    page = signal_page(subject, db)
    assert not page.exception
    assert any("Review_A" in str(item.value) for item in page.json)
    assert any("preparation only" in item.value for item in page.warning)
    with pytest.raises(ValueError, match="NOT_REVIEWED"):
        subject.review_goal_replay_policy("A",key,revision,fields,tick_approved=True,policy_approved=True)
    subject.review_goal_replay_policy("A",key,revision,fields,tick_approved=True,policy_approved=True,expected_binding_sha256=pin)
    filename = subject.prepare_goal_native_replay("A", key, revision)
    package = json.loads((root/"results"/filename).read_bytes())
    strategy = package["strategy"]
    assert strategy["broker_symbol"] == binding["manifest"]["broker_origin"] != strategy["tester_symbol"]
    assert strategy["schema_version"].endswith("/v3") and strategy["execution_allowed"] is False
    assert strategy["financial_binding"]["qualification"] == "PREPARED_NOT_NATIVE_VERIFIED"
    for part in package["partitions"].values():
        assert "Symbol=Review_A\n" in part["tester_ini"] and part["schedule_csv"].split(",")[3] == "Review_A"
    captures = {part:capture(package,part) for part in package["partitions"]}
    with pytest.raises(ValueError, match="BINDING_MISMATCH"):
        normalize(package,captures)
    with pytest.raises(ValueError, match="QUALIFICATION_REQUIRED"):
        normalize(package,captures,evidence_changes={"financial_binding_sha256":pin,"tester_symbol":"Review_A"})
    for new_pin in ("","f"*64):
        monkeypatch.setenv(env,new_pin)
        with pytest.raises(ValueError, match="NOT_REVIEWED"):
            subject.prepare_goal_native_replay("A",key,revision)
    monkeypatch.delenv(env)
    with pytest.raises(ValueError, match="NOT_REVIEWED"):
        subject.review_goal_replay_policy("A", key, revision, fields, tick_approved=True, policy_approved=True)


@pytest.mark.parametrize("research", ["relative"], indirect=True)
def test_v3_continuous_relative_prepares_but_does_not_qualify(research, monkeypatch):
    root, proposal, record, policy, signals, source = research
    binding = binding_fixture(research)
    pin = pin_fixture(root, "native_financial_binding", binding)
    selected = dict(policy, financial_binding_sha256=pin)
    options = dict(now=datetime.now(timezone.utc), tick_source=source, continuous=True,
                   reviewed_policy_sha256=checksum(canonical_bytes(selected)), trusted_binding_sha256=pin)
    package = replay.prepare_replay(root, proposal, record, selected, **options)
    strategy = package["strategy"]
    assert strategy["schema_version"] == "r1-native-replay-strategy/v3"
    assert strategy["policy"]["profile"] == replay.RELATIVE_PROFILE
    assert strategy["broker_symbol"] == "XAUUSDm"
    assert strategy["financial_binding"]["capture_symbol"] == "Quotes_A"
    assert strategy["tester_symbol"] == "Review_A"
    assert strategy["execution_allowed"] is False
    assert list(package["partitions"]) == ["CONTINUOUS"]
    part = package["partitions"]["CONTINUOUS"]
    assert part["schedule_csv"].split(",")[:4] == ["SIGNAL_REPLAY_V3", package["strategy_sha256"],
                                                     "CONTINUOUS", "Review_A"]
    assert "Symbol=Review_A\n" in part["tester_ini"]
    captures = {"CONTINUOUS": replay._csv(continuous_rows(package, False)).encode()}
    for tester, reason in (("XAUUSDm", "BINDING_MISMATCH"), ("Quotes_A", "BINDING_MISMATCH"),
                           ("Review_A", "QUALIFICATION_REQUIRED")):
        with pytest.raises(ValueError, match=reason):
            normalize(package, captures, evidence_changes={"financial_binding_sha256": pin, "tester_symbol": tester})
    monkeypatch.setenv("RESEARCH_NATIVE_FINANCIAL_BINDING_SHA256", pin)
    report = inspect_native_backtest(root, proposal, signals, reviewed_binding_sha256=pin)
    assert report["status"] == "BLOCKED" and report["performance"] is None
    assert "BACKTEST_FINANCIAL_NATIVE_QUALIFICATION_REQUIRED" in report["blockers"]
    for replacement in ("", "f" * 64):
        with pytest.raises(ValueError, match="FINANCIAL_BINDING_NOT_REVIEWED"):
            replay.prepare_replay(root, proposal, record, selected, **{**options, "trusted_binding_sha256": replacement})


def diagnostic_fixture(research, open_end=True):
    # Synthetic files live only under pytest's isolated data root.
    root = research[0]
    package = prepare(research, continuous=True)
    captures = {"CONTINUOUS": replay._csv(continuous_rows(package, open_end)).encode()}
    result, raw = normalize(package, captures)
    replay.publish_replay_package(root, package)
    replay.publish_replay_result(root, result, raw, run_evidence=run_evidence(package, captures))
    receipt = {key: result[key] for key in ("strategy_sha256", "signal_sha256", "tester_binary_sha256",
               "native_report_sha256", "run_evidence_sha256", "evaluation_mode")}
    receipt.update(schema_version="r1-native-tester-receipt/v1", result_sha256=checksum(canonical_bytes(result)),
                   package_sha256=checksum(canonical_bytes(package)), execution_allowed=False,
                   isolation="VERIFIED", numeric_parity="VERIFIED", strategy_mapping="VERIFIED", run_approval="EXPLICIT",
                   isolation_evidence_sha256="d"*64, numeric_parity_evidence_sha256="e"*64, run_approval_sha256="f"*64)
    return receipt, result


@pytest.mark.parametrize("research", ["relative"], indirect=True)
@pytest.mark.parametrize("open_end", [False, True])
def test_continuous_diagnostic_report_and_ui(app, research, monkeypatch, open_end):
    from scripts.test_historical_signals import signal_page
    subject, db, _ = app
    root, proposal, _, _, signals, _ = research
    receipt, result = diagnostic_fixture(research, open_end)
    pin = pin_fixture(root, "native_tester_receipt", receipt)
    report = inspect_native_backtest(root, proposal, signals, trusted_receipt_sha256=pin)
    assert report["status"] == "VERIFIED_CONTINUOUS_DIAGNOSTIC", report
    assert report["research_verdict"] == "INCONCLUSIVE" and report["performance"] is None
    assert not any(report[k] for k in ("financial_certification", "realized_performance_pass", "execution_allowed"))
    facts = report["diagnostic"]
    assert facts["boundaries"]["IS_BOUNDARY"]["side"] == "BUY"
    assert facts["exit_reasons"]["TP"] == int(not open_end)
    assert facts["open_at_end"] == int(open_end)
    assert facts["post_window"] == (["TEST_END_LIQUIDATION"] if open_end else [])
    monkeypatch.setenv("RESEARCH_NATIVE_TESTER_RECEIPT_SHA256", pin)
    page = signal_page(subject, db)
    assert not page.exception
    assert any("VERIFIED_CONTINUOUS_DIAGNOSTIC" in item.value for item in page.text)
    assert any("not independent" in item.value for item in page.warning)
    assert not any("net_pnl" in str(item.value) for item in page.json)
    monkeypatch.setenv("RESEARCH_NATIVE_FINANCIAL_BINDING_SHA256", "e" * 64)
    page.run()
    assert any("BACKTEST_FINANCIAL_BINDING_NOT_REVIEWED" in item.value for item in page.warning)
    assert not any("VERIFIED_CONTINUOUS_DIAGNOSTIC" in item.value for item in page.text)
    monkeypatch.delenv("RESEARCH_NATIVE_FINANCIAL_BINDING_SHA256")
    monkeypatch.delenv("RESEARCH_NATIVE_TESTER_RECEIPT_SHA256")
    page.run()
    assert not any("VERIFIED_CONTINUOUS_DIAGNOSTIC" in item.value for item in page.text)


@pytest.mark.parametrize("research", ["relative"], indirect=True)
@pytest.mark.parametrize("case", ["receipt","schema","partition","verdict","realized","permission","binding",
                                  "raw","result","package","run","approval","binary","isolation","state","post","trade"])
def test_continuous_diagnostic_rejects_invalid_evidence(research, case):
    root, proposal, _, _, signals, _ = research
    receipt, result = diagnostic_fixture(research)
    native = result["partitions"]["CONTINUOUS"]
    if case == "schema": result["schema_version"] = "r1-native-tester-result/v1"
    if case == "partition": result["partitions"] = {"IS":native}
    if case == "verdict": result["research_verdict"] = "ACCEPT"
    if case == "realized": result["realized_performance_pass"] = True
    if case == "permission": result["execution_allowed"] = True
    if case == "binding": receipt["financial_binding_sha256"] = "c"*64
    if case == "state": native["boundary_states"]["WINDOW_END"]["position"] = "0"
    if case == "post": native["post_window_deals"][0]["classification"] = "RULE"
    if case == "trade": native["open_positions"][0]["net_profit"] = "10"
    if case == "package": receipt.pop("package_sha256")
    if case == "run": receipt["run_evidence_sha256"] = result["run_evidence_sha256"] = "b"*64
    if case == "binary": receipt["tester_binary_sha256"] = "c"*64
    if case == "approval": receipt["run_approval"] = "IMPLICIT"
    if case == "isolation": receipt["isolation"] = "UNKNOWN"
    receipt["result_sha256"] = pin_fixture(root, "native_tester_result", result)
    if case == "raw": next((root/"results").glob("native_tester_raw_*")).write_bytes(b"changed")
    if case == "result": next((root/"results").glob("native_tester_result_*")).write_bytes(b"{}")
    pin = "" if case=="receipt" else pin_fixture(root, "native_tester_receipt", receipt)
    report = inspect_native_backtest(root, proposal, signals, trusted_receipt_sha256=pin)
    assert report["status"] == "BLOCKED" and report["blockers"]
    assert report["performance"] is None and not report.get("diagnostic")


def test_archived_real_16_half_tick_regression_math_not_native_execution():
    atr = 3.1750000000000194
    entry = Decimal("4032.546")
    raw = entry - Decimal(str(atr)) * Decimal("1.5")
    assert raw == Decimal("4027.78349999999997090")
    assert raw.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP) == Decimal("4027.783")
    assert Decimal(str(float(entry) - atr * 1.5)).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP) == Decimal("4027.784")


def test_short_rule_exit_uses_native_references_and_both_deal_costs():
    signals = [{"signal_time": 11, "rule": "short", "action": "ENTRY", "triggered": True},
               {"signal_time": 12, "rule": "close", "action": "EXIT", "triggered": True}]
    rows = [["META", "a" * 64, "IS", 5000, "USD", "0.01", 100], ["EQUITY", 10000, "1000"],
            ["SIGNAL", 0, 11, "ENTRY", 1, 11001], ["ACTION", 0, 1, 2, "4000", "10"], ["EQUITY", 11001, "999"],
            ["SIGNAL", 1, 12, "EXIT", 1, 12001], ["ACTION", 1, 4, 5, "3995", "0"], ["EQUITY", 12001, "1003"],
            ["EQUITY", 13000, "1003"], ["DEAL", 1, 2, 3, 11001, "IN", "SELL", "RULE",
            "4000", "0.01", "4000", "4000.05", "0", "-1", "0", "0"],
            ["DEAL", 4, 5, 3, 12001, "OUT", "BUY", "RULE",
            "3995", "0.01", "3994.95", "3995", "5", "-1", "0", "0"], ["COMPLETE"]]
    ticks = [[11001, "4000", "4000.05"], [12001, "3994.95", "3995"], [13001, "4000", "4000.05"]]
    rows[1:1] = [["TICK", *quote] for quote in ticks]
    _, result = replay._partition(replay._csv(rows), "IS", "a" * 64, {"start": 10, "end": 13, "signals": signals, "ticks": ticks},
        {"currency": "USD", "side": "SELL", "volume": "0.01", "stop_loss": "4010", "take_profit": "3990",
         "risk_cap": "10", "max_signal_delay_ms": 100, "initial_deposit": "1000", "leverage": 100})
    trade = result["trades"][0]
    assert trade["exit_rule"] == "close" and trade["exit_signal_time"] == 12
    assert trade["gross_profit"] == "5" and trade["net_profit"] == "3" and trade["commission"] == "-2"


def test_static_expert_refuses_live_optimization_and_unapproved_runs():
    expert = replay.EXPERT.read_text()
    assert "input bool ApprovedResearchReplay=false;" in expert
    assert "!MQLInfoInteger(MQL_OPTIMIZATION)" in expert and "!MQLInfoInteger(MQL_FORWARD)" in expert
    assert "!TesterOnly() || !ApprovedResearchReplay" in expert and "!TesterOnly() || !OrderSend" in expert
    assert "DEAL_FEE" in expert and "DEAL_TIME_MSC" in expert
