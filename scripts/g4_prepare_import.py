"""Prepare inert, pinned G4 custom-symbol import media. Never invoke MT5."""
import argparse
import csv
import configparser
import copy
from datetime import datetime, timezone
from decimal import Decimal
import io
import json
import re
from pathlib import Path

from src.services.trading.research.historical_dataset import HistoricalDataRequest, canonical_bytes, checksum, load_dataset
from src.services.trading.research.input_package import _publish


ALLOWLIST = {"bars.tsv", "ticks.tsv", "source_ticks.jsonl", "G4Import.mq5", "G4ImportPins.mqh", "README.txt", "g4_import_media.ps1"}
RESEARCH_SOURCE = Path(__file__).resolve().parents[1] / "tools/mt5_bridge/research/G4Import.mq5"
V8_IMPORTER_SHA256 = "39ca5be17a0ab0c3f3827f98d0e38af91c18afcbb5883243f444137f725d86a3"


def prepare(package_bytes, expected_sha256, *, prestart_folder=None, prestart_manifest_sha256=None, recovery_mode=None):
    if recovery_mode not in (None, "CONFIGURATION_ONLY", "IMPORT"):
        raise ValueError("RECOVERY_MODE_INVALID")
    if checksum(package_bytes) != expected_sha256:
        raise ValueError("CAPTURE_PACKAGE_PIN_MISMATCH")
    package = json.loads(package_bytes)
    strategy, files = package["strategy"], package["files"]
    if (strategy["purpose"] != "CAPTURE_ONLY" or strategy["execution_allowed"] is not False
            or strategy["simulate_orders"] is not False or strategy["financial_certification"] is not False
            or checksum(canonical_bytes(strategy)) != package["strategy_sha256"]
            or checksum(canonical_bytes(package["capture"])) != strategy["capture_sha256"]
            or any(checksum(value.encode()) != package["file_sha256"].get(name) for name, value in files.items())
            or checksum(files["source_ticks.jsonl"].encode()) != strategy["tick_source"]["data_sha256"]
            or checksum(files["ticks.tsv"].encode()) != strategy["ticks_tsv_sha256"]
            or checksum(files["bars.tsv"].encode()) != strategy["bars_tsv_sha256"]):
        raise ValueError("CAPTURE_BINDING_INVALID")
    symbol = "G4CAP_" + strategy["tick_source"]["data_sha256"][:12]
    if strategy["custom_symbol"] != symbol:
        raise ValueError("CUSTOM_SYMBOL_IDENTITY_INVALID")
    bars = list(csv.reader(io.StringIO(files["bars.tsv"]), delimiter="\t"))
    ticks = list(csv.reader(io.StringIO(files["ticks.tsv"]), delimiter="\t"))
    if bars.pop(0) != ["<DATE>", "<TIME>", "<OPEN>", "<HIGH>", "<LOW>", "<CLOSE>", "<TICKVOL>", "<VOL>", "<SPREAD>"]:
        raise ValueError("BAR_SCHEMA_INVALID")
    if ticks.pop(0) != ["<DATE>", "<TIME>", "<BID>", "<ASK>", "<LAST>", "<VOLUME>"]:
        raise ValueError("TICK_SCHEMA_INVALID")
    if len(bars) != strategy["bar_count"] or len(ticks) != strategy["tick_count"] or not 0 < len(ticks) <= 100000:
        raise ValueError("IMPORT_COUNT_INVALID")
    def stamp(row, milliseconds=False):
        text = row[0] + " " + row[1]
        fmt = "%Y.%m.%d %H:%M:%S.%f" if milliseconds else "%Y.%m.%d %H:%M:%S"
        value = datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
        return int(value.timestamp()) * 1000 + value.microsecond // 1000
    bar_times, tick_times = [], []
    for row in bars:
        if len(row) != 9 or any(not Decimal(v).is_finite() for v in row[2:]):
            raise ValueError("BAR_VALUE_INVALID")
        if any(Decimal(v) <= 0 for v in row[2:6]) or Decimal(row[3]) < max(map(Decimal, row[2:6])) or Decimal(row[4]) > min(map(Decimal, row[2:6])):
            raise ValueError("BAR_VALUE_INVALID")
        if any(not v.isdigit() for v in row[6:]):
            raise ValueError("BAR_VOLUME_INVALID")
        bar_times.append(stamp(row))
    for row in ticks:
        if len(row) != 6 or any(not Decimal(v).is_finite() for v in row[2:]) or Decimal(row[2]) <= 0 or Decimal(row[3]) < Decimal(row[2]) or row[5] != "0":
            raise ValueError("TICK_VALUE_INVALID")
        tick_times.append(stamp(row, True))
    if (any(t % 60000 for t in bar_times) or any(b-a != 60000 for a, b in zip(bar_times, bar_times[1:]))
            or any(b < a for a, b in zip(tick_times, tick_times[1:]))):
        raise ValueError("IMPORT_ORDER_OR_COVERAGE_INVALID")
    source_ticks = [json.loads(line) for line in files["source_ticks.jsonl"].splitlines()]
    if len(source_ticks) != len(ticks) or any(
            t != source["time_msc"] or source["time"] != t // 1000
            or any(Decimal(row[i]) != Decimal(str(source[key])) for i, key in ((2, "bid"), (3, "ask"), (4, "last")))
            for t, row, source in zip(tick_times, ticks, source_ticks)):
        raise ValueError("SOURCE_TICK_PROJECTION_MISMATCH")
    start = package["capture"]["start"]
    prestart_source = None
    original_bar_count = len(bars)
    if (prestart_folder is None) != (prestart_manifest_sha256 is None):
        raise ValueError("PRESTART_SOURCE_PIN_REQUIRED")
    if prestart_folder is not None:
        manifest, earlier = load_dataset(Path(prestart_folder), expected_manifest_checksum=prestart_manifest_sha256)
        request = manifest["request"]
        required_start = start - 100 * 60
        required_end = bar_times[0] // 1000
        if (manifest["source"] != "MT5_AUTHENTICATED_LOCAL_TERMINAL" or manifest["account_environment"] != "DEMO"
                or manifest["execution_authority"] is not False or manifest["artifact_type"] != "RESEARCH_DATASET"
                or request["canonical_symbol"] != strategy["signal_request"]["inputs"][0]["symbol"]
                or request["broker_symbol"] != "XAUUSDm" or request["kind"] != "bars" or request["timeframe"] != "M1"
                or datetime.fromisoformat(request["start"]).timestamp() != required_start
                or datetime.fromisoformat(request["end"]).timestamp() != required_end
                or [r["time"] for r in earlier] != list(range(required_start, required_end, 60))):
            raise ValueError("PRESTART_SCOPE_OR_COVERAGE_MISMATCH")
        stream = io.StringIO(newline="")
        writer = csv.writer(stream, delimiter="\t", lineterminator="\n")
        for row in earlier:
            stamp_value = datetime.fromtimestamp(row["time"], timezone.utc)
            writer.writerow([stamp_value.strftime("%Y.%m.%d"), stamp_value.strftime("%H:%M:%S"),
                *[row[name] for name in ("open", "high", "low", "close", "tick_volume", "real_volume", "spread")]])
        earlier_text = stream.getvalue()
        header, original_rows = files["bars.tsv"].split("\n", 1)
        files = {**files, "bars.tsv": header + "\n" + earlier_text + original_rows}
        bars = list(csv.reader(io.StringIO(earlier_text), delimiter="\t")) + bars
        bar_times = [r["time"] * 1000 for r in earlier] + bar_times
        prestart_source = {"dataset_id": manifest["dataset_id"], "manifest_sha256": manifest["manifest_checksum"],
            "data_sha256": manifest["data_checksum"], "count": len(earlier), "status": manifest["quality"]["status"],
            "usage": "TESTER_PRESTART_ONLY_NOT_STRATEGY_OPTIMIZATION", "research_scope_expanded": False,
            "approval_basis": "EXPLICIT_OPERATOR_G4_PRESTART_REQUEST"}
    before = sum(t < start * 1000 for t in bar_times)
    missing = max(0, 100 - before)
    request = None
    if missing:
        iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat()
        request = {"canonical_symbol": strategy["signal_request"]["inputs"][0]["symbol"],
            "broker_symbol": "XAUUSDm", "timeframe": "M1", "kind": "bars", "start": iso(start - 100 * 60),
            "end": iso(bar_times[0] // 1000), "warmup_records": 1,
            "session_policy": "UTC_WEEKDAYS_CONSERVATIVE_V1"}
        HistoricalDataRequest(**request)
    # The custom symbol is for quote capture only. Current metadata is not historical contract evidence.
    metadata = {"digits": 3, "point": "0.001", "tick_size": "0.001", "tick_value": "0.1",
        "contract_size": "100", "volume_min": "0.01", "volume_max": "200", "volume_step": "0.01",
        "currency_base": "XAU", "currency_profit": "USD", "currency_margin": "XAU", "calculation_mode": 0,
        "evidence": "CURRENT_DEMO_SNAPSHOT_2026-11-12_NOT_HISTORICAL", "historical_swap": "UNKNOWN"}
    # shortcut: this media qualifies the existing G4 XAUUSDm snapshot only, new symbols need an evidenced snapshot.
    if strategy["signal_request"]["inputs"][0]["symbol"] != "XAUUSD" or original_bar_count != 180 or len(ticks) != 63156:
        raise ValueError("G4_PINNED_SCOPE_REQUIRED")
    payload = {name: files[name].encode() for name in ("bars.tsv", "ticks.tsv", "source_ticks.jsonl")}
    payload["G4Import.mq5"] = RESEARCH_SOURCE.read_bytes()
    source_pin = checksum(payload["G4Import.mq5"])
    # MQL day numbering is Sunday=0; include pre-start bars and the boundary tick minute.
    quote_days = sorted({(datetime.fromtimestamp(t // 1000, timezone.utc).weekday() + 1) % 7
                         for t in bar_times + tick_times})
    quote_days_mask = sum(1 << day for day in quote_days)
    preserved_symbol, guest_subdirectory = symbol, "G4Import"
    recovery = None
    if recovery_mode is not None:
        suffix = checksum(canonical_bytes({"source": source_pin, "package": expected_sha256,
            "bars": checksum(payload["bars.tsv"]), "ticks": checksum(payload["ticks.tsv"]), "mode": recovery_mode}))[:8]
        tag = ("C" if recovery_mode == "CONFIGURATION_ONLY" else "R") + suffix
        # Forex currencies derive from XXXYYY, not the arbitrary research label. Do not change calc mode.
        symbol = metadata["currency_base"] + metadata["currency_profit"] + "_G4" + tag
        guest_subdirectory = "G4Import_" + tag
        recovery = {"mode": recovery_mode, "preserved_symbol": preserved_symbol, "target_symbol": symbol,
            "guest_subdirectory": guest_subdirectory, "previous_importer_sha256": V8_IMPORTER_SHA256,
            "importer_source_sha256": source_pin, "write_authorization": "REQUIRES_EXPLICIT_TARGET_APPROVAL",
            "currency_identity": "OBSERVED_AGAINST_REQUESTED_SNAPSHOT_NO_IMPLICIT_FINANCIAL_FIDELITY",
            "configuration_readback": "DATA_REPRESENTATION_SAFETY_PROVENANCE_AND_SOURCE_QUOTE_DAYS",
            "financial_fidelity": "NOT_CERTIFIED_CURRENT_SNAPSHOT_ONLY"}
    input_folder = json.dumps(guest_subdirectory + "\\")
    payload["G4ImportPins.mqh"] = (f'#define G4_SYMBOL "{symbol}"\n#define G4_BARS {len(bars)}\n#define G4_TICKS {len(ticks)}\n'
        f'#define G4_BAR_PIN "{checksum(payload["bars.tsv"])}"\n#define G4_TICK_PIN "{checksum(payload["ticks.tsv"])}"\n'
        f'#define G4_INPUT_FOLDER {input_folder}\n#define G4_IMPORT_SOURCE_SHA256 "{source_pin}"\n'
        f'#define G4_QUOTE_DAYS_MASK {quote_days_mask}\n'
        f'#define G4_CONFIGURATION_ONLY {str(recovery_mode == "CONFIGURATION_ONLY").lower()}\n').encode()
    payload["g4_import_media.ps1"] = RESEARCH_SOURCE.parents[3].joinpath("scripts/g4_import_media.ps1").read_bytes()
    payload["README.txt"] = ("G4 import only; no Tester authorization. Follow repository native_math_isolation.md.\nRun g4_import_media.ps1 -StageGuest with the manifest pin; it only stages files, never launches binaries.\n"
        f"After separate native approval, compile MQL5/Services/{guest_subdirectory}/G4Import.mq5 with zero errors/warnings.\n"
        f"Use only Navigator > Services > {guest_subdirectory} > G4Import in the existing offline /portable terminal.\n"
        "ApproveImport defaults false. Enable it only for the exact separately approved target write.\n"
        "This is a one-shot chart-independent native helper; it returns immediately, no polling/background listener.\n"
        f"Existing custom symbol is verification-only, never overwritten. Check MQL5/Files/{guest_subdirectory}/roundtrip.csv and Experts log.\n"
        "Flags are import BID/ASK/LAST flags, not original equality. Tick volume=0 is unavailable protocol padding.\n"
        f"{len(bars)} bars and 63156 ticks must match; native PASS remains unverified until guest run. No orders, no Tester.\n"
        "Additional earlier bars are pre-start history only, not added research/optimization data.\n").encode()
    manifest = {"schema_version": "g4-custom-import-media/v1", "capture_package_sha256": expected_sha256,
        "strategy_sha256": package["strategy_sha256"], "custom_symbol": symbol, "shift_seconds": 0,
        "files": {n: checksum(v) for n, v in payload.items()}, "bar_count": len(bars), "tick_count": len(ticks),
        "metadata": metadata, "native_execution_authorized": False, "native_status": "NOT_RUN",
        "configuration_contract": {"version": "g4-data-configuration/v2",
            "required_quote_days": quote_days, "quote_days_mask": quote_days_mask,
            "quote_sessions": "SOURCE_DAYS_00_24_RESEARCH_AVAILABILITY_NOT_BROKER_SESSIONS",
            "data_gate": ["DIGITS", "CHART_MODE", "TRADE_MODE_DISABLED", "POINT", "TICK_SIZE", "DESCRIPTION", "SOURCE_QUOTE_DAYS"],
            "financial_snapshot": "OBSERVE_MISMATCHES_WITHOUT_CHANGING_REQUESTED_METADATA",
            "financial_certification": False, "tester_execution_authorized": False},
        "prestart": {"required_m1_bars": 100, "available_before_capture": before, "missing": missing,
            "earliest_100_bar_time": bar_times[0] // 1000 + 6000,
            "request": request, "acquisition_authorized": False},
        "tester_dates": {"from": "2026.11.04", "to": "2026.11.05", "exact_interval_owner": "PINNED_REPLAY_SCHEDULE"}}
    if prestart_source is not None:
        manifest["prestart"]["source"] = prestart_source
        manifest["prestart"]["acquisition_authorized"] = True
        manifest["original_bars_tsv_sha256"] = strategy["bars_tsv_sha256"]
        manifest["original_research_bar_count"] = original_bar_count
    if recovery is not None:
        manifest["recovery"] = recovery
        payload["README.txt"] += (f"Recovery mode: {recovery_mode}; target {symbol}; preserved {preserved_symbol}.\n"
            f"Stage into new MQL5/Services/{guest_subdirectory}; never replace previous helper or input folder.\n"
            "Configuration-only mode writes no bars/ticks. Neither mode grants native write authorization.\n").encode()
        payload["README.txt"] += ("Data configuration and full API roundtrip are separate from financial certification.\n"
            "Currency/snapshot mismatches remain BLOCKED for financial acceptance; no silent expected-value changes.\n"
            "Quote sessions are required only for weekdays present in pinned bars/ticks, including pre-start/boundary records.\n").encode()
        manifest["files"]["README.txt"] = checksum(payload["README.txt"])
    payload["manifest.json"] = canonical_bytes(manifest)
    return payload, manifest


def prepare_verification(directory, expected_manifest_sha256):
    """Pin a read-only helper to already-staged input files; never copy market data."""
    directory = Path(directory)
    raw = (directory / "manifest.json").read_bytes()
    if checksum(raw) != expected_manifest_sha256:
        raise ValueError("MANIFEST_PIN_MISMATCH")
    manifest = json.loads(raw)
    if (manifest["schema_version"] != "g4-custom-import-media/v1"
            or manifest["native_execution_authorized"] is not False
            or manifest["recovery"]["mode"] != "IMPORT"
            or manifest["recovery"]["target_symbol"] != manifest["custom_symbol"]
            or set(manifest["files"]) != ALLOWLIST):
        raise ValueError("EXISTING_IMPORT_MEDIA_REQUIRED")
    contents = {name: (directory / name).read_bytes() for name in ALLOWLIST}
    if any(checksum(content) != manifest["files"][name] for name, content in contents.items()):
        raise ValueError("MEDIA_PIN_MISMATCH")
    bars = list(csv.reader(io.StringIO(contents["bars.tsv"].decode()), delimiter="\t"))[1:]
    ticks = list(csv.reader(io.StringIO(contents["ticks.tsv"].decode()), delimiter="\t"))[1:]
    def stamp(row):
        return int(datetime.strptime(row[0] + " " + row[1][:8], "%Y.%m.%d %H:%M:%S")
                   .replace(tzinfo=timezone.utc).timestamp())
    bar_times = [stamp(row) for row in bars]
    tick_minutes = [stamp(row) // 60 * 60 for row in ticks]
    if not bar_times or not tick_minutes:
        raise ValueError("SINGLE_SOURCE_TICK_BOUNDARY_REQUIRED")
    boundary = bar_times[-1] + 60
    if (len(bars) != manifest["bar_count"] or len(ticks) != manifest["tick_count"]
            or any(b - a != 60 for a, b in zip(bar_times, bar_times[1:]))
            or set(tick_minutes) - set(bar_times) != {boundary}):
        raise ValueError("SINGLE_SOURCE_TICK_BOUNDARY_REQUIRED")
    source = RESEARCH_SOURCE.read_bytes()
    old_define = f'#define G4_IMPORT_SOURCE_SHA256 "{manifest["files"]["G4Import.mq5"]}"'
    header = contents["G4ImportPins.mqh"].decode()
    required_defines = [old_define, f'#define G4_SYMBOL "{manifest["custom_symbol"]}"',
        f'#define G4_BARS {len(bars)}', f'#define G4_TICKS {len(ticks)}',
        f'#define G4_BAR_PIN "{manifest["files"]["bars.tsv"]}"',
        f'#define G4_TICK_PIN "{manifest["files"]["ticks.tsv"]}"',
        '#define G4_CONFIGURATION_ONLY false']
    if any(header.splitlines().count(line) != 1 for line in required_defines) or "G4_VERIFICATION_ONLY" in header:
        raise ValueError("EXISTING_HEADER_BINDING_INVALID")
    header = header.replace(old_define, f'#define G4_IMPORT_SOURCE_SHA256 "{checksum(source)}"')
    header += f'\n#define G4_VERIFICATION_ONLY\n#define G4_BOUNDARY_BAR_TIME {boundary}\n'
    payload = {"G4Verify.mq5": source, "G4ImportPins.mqh": header.encode()}
    receipt = {"schema_version": "g4-existing-symbol-verification/v1",
        "source_manifest_sha256": expected_manifest_sha256, "symbol": manifest["custom_symbol"],
        "source_bar_count": len(bars), "source_tick_count": len(ticks),
        "allowed_tick_formed_bar_utc": datetime.fromtimestamp(boundary, timezone.utc).isoformat(),
        "allowed_tick_formed_bar_epoch": boundary, "boundary_source_ticks": tick_minutes.count(boundary),
        "source_data_pins": {name: manifest["files"][name] for name in ("bars.tsv", "ticks.tsv", "source_ticks.jsonl")},
        "data_mutation_allowed": False, "financial_certification": False,
        "native_status": "NOT_RUN", "files": {name: checksum(content) for name, content in payload.items()}}
    payload["verification_manifest.json"] = canonical_bytes(receipt)
    return payload, receipt


def prepare_prestart_update(directory, manifest_sha256, dataset_folder, dataset_manifest_sha256,
                           *, preserved_prestart_directory=None, preserved_prestart_manifest_sha256=None):
    """Prepare only missing pre-date M1 history for the existing G4 custom symbol."""
    payload, verified = prepare_verification(directory, manifest_sha256)
    manifest, rows = load_dataset(Path(dataset_folder), expected_manifest_checksum=dataset_manifest_sha256)
    request = manifest["request"]
    original = json.loads((Path(directory) / "manifest.json").read_bytes())
    existing_rows = list(csv.reader(io.StringIO((Path(directory) / "bars.tsv").read_text()), delimiter="\t"))
    first, bar = existing_rows[:2]
    if first != ["<DATE>", "<TIME>", "<OPEN>", "<HIGH>", "<LOW>", "<CLOSE>", "<TICKVOL>", "<VOL>", "<SPREAD>"]:
        raise ValueError("PRESTART_BAR_SCHEMA_INVALID")
    tester_start = int(datetime.strptime(bar[0], "%Y.%m.%d").replace(tzinfo=timezone.utc).timestamp())
    start = int(datetime.fromisoformat(request["start"]).timestamp())
    end = int(datetime.fromisoformat(request["end"]).timestamp())
    prior = None
    if (preserved_prestart_directory is None) != (preserved_prestart_manifest_sha256 is None):
        raise ValueError("PRESERVED_PRESTART_PIN_REQUIRED")
    if preserved_prestart_directory is not None:
        prior_folder = Path(preserved_prestart_directory)
        prior_bytes = (prior_folder / "prestart_manifest.json").read_bytes()
        if checksum(prior_bytes) != preserved_prestart_manifest_sha256:
            raise ValueError("PRESERVED_PRESTART_PIN_MISMATCH")
        prior = json.loads(prior_bytes)
        if (prior["schema_version"] != "g4-prestart-update/v1" or prior["count"] != 100
                or prior["symbol"] != verified["symbol"] or prior["source_manifest_sha256"] != manifest_sha256
                or prior["preserve_data_pins"] != verified["source_data_pins"]
                or prior["tester_start_epoch"] != tester_start
                or set(prior["files"]) != {"G4Verify.mq5", "G4ImportPins.mqh", "prestart.tsv", "G4Warmup.mq5", "G4WarmupPins.mqh"}
                or any(checksum((prior_folder / name).read_bytes()) != pin for name, pin in prior["files"].items())
                or end != int(datetime.fromisoformat(prior["start"]).timestamp())):
            raise ValueError("PRESERVED_PRESTART_BINDING_INVALID")
        prior_rows = list(csv.reader(io.StringIO((prior_folder / "prestart.tsv").read_text()), delimiter="\t"))
        prior_start = int(datetime.fromisoformat(prior["start"]).timestamp())
        prior_end = int(datetime.fromisoformat(prior["end"]).timestamp())
        if (prior_rows[0] != first or len(prior_rows) != 101 or prior_end-prior_start != 6000 or prior_end > tester_start
                or [int(datetime.strptime(row[0]+" "+row[1], "%Y.%m.%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp())
                    for row in prior_rows[1:]] != list(range(prior_start, prior_end, 60))):
            raise ValueError("PRESERVED_PRESTART_COVERAGE_INVALID")
        payload["preserved_prestart.tsv"] = (prior_folder / "prestart.tsv").read_bytes()
    count = 200 if prior else 100
    if (manifest["source"] != "MT5_AUTHENTICATED_LOCAL_TERMINAL" or manifest["account_environment"] != "DEMO"
            or manifest["execution_authority"] is not False or manifest["quality"]["status"] != "VERIFIED"
            or request["canonical_symbol"] != "XAUUSD" or request["broker_symbol"] != "XAUUSDm"
            or request["kind"] != "bars" or request["timeframe"] != "M1"
            or end > tester_start or end - start != count * 60
            or [row["time"] for row in rows] != list(range(start, end, 60)) or len(rows) != count
            or verified["source_bar_count"] != 245 or verified["source_tick_count"] != 63156):
        raise ValueError("PRESTART_DATE_SCOPE_OR_SOURCE_INVALID")
    # This bounded supplement does not change source sessions or historical financial certification.
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, delimiter="\t", lineterminator="\n")
    writer.writerow(first)
    for row in rows:
        stamp = datetime.fromtimestamp(row["time"], timezone.utc)
        writer.writerow([stamp.strftime("%Y.%m.%d"), stamp.strftime("%H:%M:%S"),
                         *[row[key] for key in ("open", "high", "low", "close", "tick_volume", "real_volume", "spread")]])
    payload.pop("verification_manifest.json")
    payload["prestart.tsv"] = stream.getvalue().encode("ascii")
    payload["G4Warmup.mq5"] = (RESEARCH_SOURCE.parent / "G4Warmup.mq5").read_bytes()
    folder = "G4Prestart_" + checksum(payload["prestart.tsv"])[:12]
    payload["G4WarmupPins.mqh"] = (
        f'#define G4_WARMUP_FOLDER "{folder}\\\\"\n'
        f'#define G4_WARMUP_SHA256 "{checksum(payload["prestart.tsv"])}"\n'
        f'#define G4_WARMUP_START {start}\n#define G4_TESTER_START {tester_start}\n'
        f'#define G4_WARMUP_BARS {count}\n#define G4_PRIOR_BARS {100 if prior else 0}\n'
        f'#define G4_PRIOR_START {prior_start if prior else 0}\n'
        f'#define G4_PRIOR_PIN "{checksum(payload["preserved_prestart.tsv"]) if prior else ""}"\n').encode("ascii")
    receipt = {"schema_version": "g4-prestart-update/v1", "symbol": verified["symbol"],
        "source_manifest_sha256": manifest_sha256, "dataset_id": manifest["dataset_id"],
        "dataset_manifest_sha256": dataset_manifest_sha256, "data_sha256": manifest["data_checksum"],
        "source": manifest["source"], "environment": "DEMO", "count": count, "start": request["start"],
        "end": request["end"], "tester_start_epoch": tester_start, "shift_seconds": 0,
        "guest_folder": folder, "preserve_data_pins": verified["source_data_pins"],
        "preserved_prestart_count": 100 if prior else 0,
        "preserved_prestart_manifest_sha256": preserved_prestart_manifest_sha256,
        "preserve_import_source_sha256": original["files"]["G4Import.mq5"],
        "usage": "TESTER_PRESTART_ONLY_NOT_STRATEGY_OPTIMIZATION", "native_status": "NOT_RUN",
        "financial_certification": False, "files": {name: checksum(raw) for name, raw in payload.items()}}
    payload["prestart_manifest.json"] = canonical_bytes(receipt)
    return payload, receipt


def bind_capture_import(package_bytes, expected_sha256, directory, manifest_sha256):
    """Bind the existing capture contract to a pinned imported alias, not to financial authority."""
    if checksum(package_bytes) != expected_sha256:
        raise ValueError("CAPTURE_PACKAGE_PIN_MISMATCH")
    _, readback = prepare_verification(directory, manifest_sha256)
    manifest = json.loads((Path(directory) / "manifest.json").read_bytes())
    package = json.loads(package_bytes)
    strategy, files = package["strategy"], package["files"]
    if (manifest["capture_package_sha256"] != expected_sha256
            or not re.fullmatch(r"[A-Za-z0-9_.-]{1,31}", manifest["custom_symbol"])
            or strategy.get("schema_version") != "r1-native-capture/v1"
            or strategy.get("purpose") != "CAPTURE_ONLY" or strategy.get("simulate_orders") is not False
            or strategy.get("financial_certification") is not False or strategy.get("execution_allowed") is not False
            or checksum(canonical_bytes(strategy)) != package["strategy_sha256"]
            or checksum(canonical_bytes(package["capture"])) != strategy["capture_sha256"]
            or any(checksum(text.encode()) != package["file_sha256"].get(name) for name, text in files.items())
            or manifest["original_bars_tsv_sha256"] != strategy["bars_tsv_sha256"]
            or manifest["files"]["ticks.tsv"] != strategy["ticks_tsv_sha256"]
            or manifest["files"]["source_ticks.jsonl"] != strategy["tick_source"]["data_sha256"]
            or checksum(files["bars.tsv"].encode()) != strategy["bars_tsv_sha256"]
            or checksum(files["ticks.tsv"].encode()) != strategy["ticks_tsv_sha256"]
            or files["SignalReplay.set"] != "ApprovedResearchReplay=false\nCaptureOnly=true\n"
            or checksum(files["SignalReplay.mq5"].encode()) != strategy["source_sha256"]
            or checksum(files["ParityDecimal.mqh"].encode()) != strategy["decimal_source_sha256"]):
        raise ValueError("CAPTURE_IMPORT_BINDING_INVALID")
    schedule = list(csv.reader(io.StringIO(files["replay_schedule.csv"])))
    capture = package["capture"]
    expected_header = ["SIGNAL_CAPTURE_V1", package["strategy_sha256"], "CONTINUOUS", strategy["custom_symbol"],
                       "60", str(capture["start"]), str(capture["end"]), str(capture["split"]), str(len(capture["signals"]))]
    expected_rows = [[str(row["signal_time"]), str(i), row["action"], str(int(row["triggered"]))]
                     for i, row in enumerate(capture["signals"])]
    if schedule != [expected_header, *expected_rows, ["END"]]:
        raise ValueError("CAPTURE_SCHEDULE_BINDING_INVALID")
    bound = copy.deepcopy(package)
    bound["strategy"].update(custom_symbol=manifest["custom_symbol"],
        import_binding={"manifest_sha256": manifest_sha256, "source_bar_count": readback["source_bar_count"],
                        "source_data_pins": readback["source_data_pins"], "native_execution_attested": False})
    bound["strategy_sha256"] = checksum(canonical_bytes(bound["strategy"]))
    schedule[0][1], schedule[0][3] = bound["strategy_sha256"], manifest["custom_symbol"]
    stream = io.StringIO(newline="")
    csv.writer(stream, lineterminator="\n").writerows(schedule)
    bound["files"]["replay_schedule.csv"] = stream.getvalue()
    ini = configparser.ConfigParser(interpolation=None)
    ini.optionxform = str
    ini.read_string(files["capture.ini"])
    if any(ini["Tester"].get(key) != value for key, value in
           {"Model": "4", "UseLocal": "1", "UseRemote": "0", "UseCloud": "0", "Optimization": "0",
            "ForwardMode": "0", "ReplaceReport": "0", "Symbol": strategy["custom_symbol"]}.items()):
        raise ValueError("CAPTURE_TESTER_CONFIG_INVALID")
    ini["Tester"]["Symbol"] = manifest["custom_symbol"]
    ini["Tester"]["Expert"] = "G4Capture_" + bound["strategy_sha256"][:12] + "\\SignalReplay.ex5"
    stream = io.StringIO(newline="")
    ini.write(stream, space_around_delimiters=False)
    bound["files"]["capture.ini"] = stream.getvalue()
    bound["file_sha256"] = {name: checksum(text.encode()) for name, text in bound["files"].items()}
    bound["status"] = "PREPARED_NOT_NATIVE_ATTESTED"
    bound["blockers"] = ["SEPARATE_NATIVE_RUN_APPROVAL_REQUIRED", "UPDATED_NATIVE_BINARY_NOT_COMPILED",
                         "HOST_NATIVE_LOGS_AND_BINARY_HASHES_PENDING"]
    return bound


def prepare_financial_profile(snapshot_bytes, snapshot_sha256, comparison_bytes, comparison_sha256):
    """Pin an inert native clone candidate; never create a symbol or approve a run."""
    if checksum(snapshot_bytes) != snapshot_sha256 or checksum(comparison_bytes) != comparison_sha256:
        raise ValueError("FINANCIAL_PROFILE_INPUT_PIN_MISMATCH")
    snapshot, comparison = json.loads(snapshot_bytes), json.loads(comparison_bytes)
    if (snapshot.get("schema_version") != "g4-current-symbol-observation/v1" or snapshot.get("symbol") != "XAUUSDm"
            or snapshot.get("account_environment") != "DEMO" or snapshot.get("source") != "MT5_AUTHENTICATED_LOCAL_TERMINAL"
            or snapshot.get("historical_validity") != "UNKNOWN_CURRENT_SNAPSHOT_ONLY" or snapshot.get("execution_allowed") is not False
            or comparison.get("schema_version") != "r1-native-capture-comparison/v1"
            or comparison.get("purpose") != "CAPTURE_ONLY" or comparison.get("byte_comparison") != "MATCH"
            or comparison.get("tick_matches") != 52073 or comparison.get("signal_matches") != 290
            or comparison.get("native_execution_attested") is not False
            or any(not re.fullmatch(r"[a-f0-9]{64}", str(comparison.get(key, ""))) for key in ("capture_sha256", "strategy_sha256"))
            or comparison.get("execution_allowed") is not False or comparison.get("financial_certification") is not False):
        raise ValueError("FINANCIAL_PROFILE_EVIDENCE_SCOPE_INVALID")
    groups = {
        "Int": ("digits", "trade_calc_mode", "trade_exemode", "filling_mode", "order_mode", "trade_mode",
                "trade_stops_level", "margin_hedged_use_leg", "swap_mode", "swap_rollover3days"),
        "Num": ("point", "trade_tick_size", "trade_tick_value", "trade_tick_value_profit", "trade_tick_value_loss",
                "trade_contract_size", "volume_min", "volume_max", "volume_step", "margin_initial",
                "margin_maintenance", "margin_hedged", "swap_long", "swap_short"),
        "Text": ("currency_base", "currency_profit", "currency_margin"),
    }
    reference, clone = [], []
    contract = snapshot["contract"]
    for kind, fields in groups.items():
        for field in fields:
            value = contract.get(field)
            if kind == "Text":
                if not isinstance(value, str) or not re.fullmatch(r"[A-Z]{3}", value):
                    raise ValueError("FINANCIAL_PROFILE_SNAPSHOT_FIELD_INVALID:" + field)
                literal = json.dumps(value)
            elif kind == "Int":
                if type(value) not in (int, bool) or (type(value) is bool and field != "margin_hedged_use_leg"):
                    raise ValueError("FINANCIAL_PROFILE_SNAPSHOT_FIELD_INVALID:" + field)
                literal = str(int(value))
            else:
                if type(value) not in (int, float) or not Decimal(str(value)).is_finite():
                    raise ValueError("FINANCIAL_PROFILE_SNAPSHOT_FIELD_INVALID:" + field)
                literal = str(value)
            prop = "SYMBOL_" + field.upper()
            reference.append(f"   if(!Ref{kind}({prop},{literal})) ok=false;")
            clone.append(f"   if(!Same{kind}({prop})) ok=false;")
    if (contract["trade_calc_mode"] != 0 or contract["trade_mode"] != 4 or not contract["filling_mode"] & 1
            or contract["digits"] != 3 or contract["point"] != 0.001 or contract["trade_tick_size"] != 0.001
            or contract["currency_base"] != "XAU" or contract["currency_profit"] != "USD" or contract["currency_margin"] != "XAU"
            or any(contract[key] <= 0 for key in ("trade_tick_value", "trade_contract_size", "volume_min", "volume_max", "volume_step"))
            or contract["volume_min"] > contract["volume_max"]):
        raise ValueError("FINANCIAL_PROFILE_REFERENCE_UNSUPPORTED")
    # Required quote representation is inherited from the approved BID-bar source, not a new market assumption.
    reference.append("   if(!RefInt(SYMBOL_CHART_MODE,SYMBOL_CHART_MODE_BID)) ok=false;")
    clone.extend(["   if(!SameInt(SYMBOL_CHART_MODE)) ok=false;",
                  "   if(!SameMarginRate(ORDER_TYPE_BUY) || !SameMarginRate(ORDER_TYPE_SELL)) ok=false;",
                  "   if(!SameSessions(false) || !SameSessions(true)) ok=false;"])
    header = (f'#define G4_FINANCIAL_SNAPSHOT_SHA256 "{snapshot_sha256}"\n'
              f'#define G4_FINANCIAL_COMPARISON_SHA256 "{comparison_sha256}"\n'
              "bool ReferenceMatchesSnapshot()\n{\n   bool ok=true;\n" + "\n".join(reference) + "\n   return ok;\n}\n"
              "bool FinancialReadback()\n{\n   bool ok=true;\n" + "\n".join(clone) + "\n   return ok;\n}\n").encode("ascii")
    source = (RESEARCH_SOURCE.parent / "G4FinancialProfile.mq5").read_bytes()
    target = "XAUUSD_G4FIN_" + comparison_sha256[:8]
    if (f'#define G4_FINANCIAL_TARGET "{target}"'.encode() not in source
            or b'input bool ApproveNewResearchProfile=false;' not in source):
        raise ValueError("FINANCIAL_PROFILE_SOURCE_BINDING_INVALID")
    payload = {"G4FinancialProfile.mq5": source, "G4FinancialProfilePins.mqh": header}
    manifest = {"schema_version": "g4-financial-profile-candidate/v1", "symbol": target,
        "preserved_symbol": "XAUUSD_G4Rf0386d9a", "broker_origin": "XAUUSDm",
        "snapshot_sha256": snapshot_sha256, "comparison_sha256": comparison_sha256,
        "source_capture_sha256": comparison["capture_sha256"], "historical_validity": snapshot["historical_validity"],
        "source_bars": 546, "source_ticks": 63156, "status": "PREPARED_NOT_NATIVE_VERIFIED",
        "profile_creation_authorized": False, "tester_run_authorized": False, "execution_allowed": False,
        "files": {name: checksum(raw) for name, raw in payload.items()}}
    payload["financial_profile_manifest.json"] = canonical_bytes(manifest)
    return payload, manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--package", type=Path)
    inputs.add_argument("--verify-existing-media", type=Path)
    inputs.add_argument("--financial-snapshot", type=Path)
    parser.add_argument("--capture-comparison", type=Path)
    parser.add_argument("--binding-capture-package", type=Path,
                        help="Also prepare an inert HOST binding from the comparison-pinned capture strategy")
    parser.add_argument("--comparison-sha256")
    parser.add_argument("--manifest-sha256")
    parser.add_argument("--sha256")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--prestart-folder", type=Path)
    parser.add_argument("--prestart-manifest-sha256")
    parser.add_argument("--recovery-mode", choices=("CONFIGURATION_ONLY", "IMPORT"))
    args = parser.parse_args()
    if args.financial_snapshot is None and any((args.capture_comparison, args.comparison_sha256, args.binding_capture_package)):
        parser.error("comparison inputs belong only to financial-snapshot preparation")
    if args.financial_snapshot is not None:
        if (not args.sha256 or not args.capture_comparison or not args.comparison_sha256
                or any((args.manifest_sha256, args.prestart_folder, args.prestart_manifest_sha256, args.recovery_mode))):
            parser.error("financial candidate requires snapshot/comparison and their pins only")
        comparison = args.capture_comparison.read_bytes()
        payload, manifest = prepare_financial_profile(args.financial_snapshot.read_bytes(), args.sha256,
            comparison, args.comparison_sha256)
        if args.binding_capture_package:
            from src.services.trading.research.native_replay import prepare_financial_binding
            strategy = json.loads(args.binding_capture_package.read_bytes())["strategy"]
            binding = canonical_bytes(prepare_financial_binding(manifest, json.loads(comparison), strategy))
            payload[f"native_financial_binding_{checksum(binding)}.json"] = binding
    elif args.verify_existing_media is not None:
        if not args.manifest_sha256 or any((args.sha256, args.prestart_folder, args.prestart_manifest_sha256, args.recovery_mode)):
            parser.error("verification requires only existing media, manifest pin and output")
        payload, manifest = prepare_verification(args.verify_existing_media, args.manifest_sha256)
    else:
        if not args.sha256 or args.manifest_sha256:
            parser.error("package requires its SHA256 pin")
        payload, manifest = prepare(args.package.read_bytes(), args.sha256, prestart_folder=args.prestart_folder,
            prestart_manifest_sha256=args.prestart_manifest_sha256, recovery_mode=args.recovery_mode)
    args.output.mkdir(exist_ok=False)
    for name, content in payload.items():
        with (args.output / name).open("xb") as stream:
            stream.write(content)
    if args.financial_snapshot is not None:
        print(json.dumps({"status": manifest["status"], "manifest_sha256": checksum(payload["financial_profile_manifest.json"]),
                          "target": manifest["symbol"], "files": sorted(payload)}))
        return
    if args.verify_existing_media is not None:
        print(json.dumps({"status": "VERIFICATION_ONLY_PREPARED_NOT_NATIVE_VERIFIED", **manifest}))
        return
    request = manifest["prestart"]["request"]
    request_path = None if request is None else _publish(RESEARCH_SOURCE.parents[3] / "data/research/readiness",
        canonical_bytes(request), prefix="g4_prestart_export_request")
    print(json.dumps({"status": "PREPARED_NOT_NATIVE_VERIFIED", "manifest_sha256": checksum(payload["manifest.json"]),
        "files": sorted(payload), "prestart": manifest["prestart"], "request_path": str(request_path),
        "recovery": manifest.get("recovery")}))


if __name__ == "__main__":
    main()
