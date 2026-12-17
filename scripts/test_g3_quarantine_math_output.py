import csv
from dataclasses import replace
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import g3_quarantine_math_output as quarantine
from scripts.test_mt5_tester_parity import parity_cases
from src.services.trading.research.tester_parity import (
    fixture_csv, numeric_cases, numeric_reference, reference,
)


DISK = "a" * 64


def csv_text(rows):
    output = io.StringIO(newline="")
    csv.writer(output).writerows(rows)
    return output.getvalue()


@pytest.fixture
def handoff(tmp_path, monkeypatch):
    seed = parity_cases()[0]
    cases = [replace(seed, name=f"test_{index}_{side}", side=side)
             for side in ("BUY", "SELL") for index in range(58)]
    probes = numeric_cases()
    fixtures = {"s11b_parity.csv": fixture_csv(cases),
                "s11b_numeric.csv": csv_text((c.name, c.operation, c.left, c.right) for c in probes)}
    files = dict(zip(quarantine.CSV_NAMES, (
        csv_text(map(reference, cases)),
        csv_text((c.name, numeric_reference(c)) for c in probes),
    )))
    source = tmp_path / "input"
    source.mkdir()
    for name, text in files.items():
        (source / name).write_bytes(text.encode("ascii"))
    (source / "tester.log").write_bytes("fixture only".encode("utf-16"))
    (source / quarantine.RECEIPT).write_text(
        "".join(f"{quarantine.digest(text.encode('ascii'))}  {name}\n" for name, text in files.items()),
        encoding="ascii",
    )
    package = tmp_path / "package.json"
    package.write_text(json.dumps({"files": fixtures}), encoding="ascii")
    monkeypatch.setattr(quarantine, "PACKAGE_SHA", quarantine.digest(package.read_bytes()))
    target = tmp_path / "local_volume"
    target.mkdir()
    real_stat = Path.stat

    def fixture_stat(self, *args, **kwargs):
        result = real_stat(self, *args, **kwargs)
        if self == target and kwargs.get("follow_symlinks", True):
            return SimpleNamespace(st_dev=result.st_dev + 1)
        return result

    monkeypatch.setattr(Path, "stat", fixture_stat)
    return source, target / "bundle.json", quarantine.read_package(package), files, package


def test_handoff_only_exports_two_csvs_and_reuses_comparator(handoff):
    source, target, fixtures, files, _ = handoff
    result = quarantine.seal(source, target, fixtures, DISK)
    assert result["status"] == "HANDOFF_ONLY"
    before = target.read_bytes()
    assert json.loads(before)["files"] == files
    comparison = quarantine.compare(target, result["bundle_sha256"], DISK, fixtures)
    assert comparison["status"] == "COMPARISON_ONLY"
    assert comparison["parity"]["status"] == comparison["numeric"]["status"] == "PASS"
    assert (comparison["parity"]["cases"], comparison["numeric"]["cases"]) == (116, 30)
    with pytest.raises(FileExistsError):
        quarantine.seal(source, target, fixtures, DISK)
    assert target.read_bytes() == before


@pytest.mark.parametrize("problem", ["exe", "script", "directory", "hardlink", "large",
                                    "total", "binary_log", "receipt", "missing", "duplicate",
                                    "same_volume"])
def test_reject_before_export(handoff, problem):
    source, target, fixtures, _, _ = handoff
    if problem in {"exe", "script"}:
        (source / {"exe": "bad.exe", "script": "bad.ps1"}[problem]).write_bytes(b"unexpected")
    elif problem == "directory":
        (source / "compiler.log").mkdir()
    elif problem == "hardlink":
        os.link(source / "tester.log", source / "compiler.log")
    elif problem == "large":
        (source / "tester.log").write_bytes(b"x" * (quarantine.FILE_LIMIT + 1))
    elif problem == "total":
        for name in ("compiler.log", "terminal.log"):
            (source / name).write_bytes(b"x" * quarantine.FILE_LIMIT)
    elif problem == "binary_log":
        (source / "tester.log").write_bytes(b"MZ\x00")
    elif problem == "receipt":
        (source / quarantine.RECEIPT).write_bytes(b"forged")
    elif problem == "missing":
        (source / quarantine.CSV_NAMES[0]).unlink()
    elif problem == "duplicate":
        path = source / quarantine.CSV_NAMES[0]
        rows = path.read_bytes().splitlines(keepends=True)
        path.write_bytes(b"".join([rows[1], *rows[1:]]))
        (source / quarantine.RECEIPT).unlink()
    else:
        target = source.parent / "same_volume.json"
    with pytest.raises(ValueError):
        quarantine.seal(source, target, fixtures, DISK)
    assert not target.exists()


@pytest.mark.parametrize("value", ["NaN", "=1+1", "x", "1,2", '"unterminated'])
def test_malformed_numeric_rejected(handoff, value):
    _, _, fixtures, files, _ = handoff
    name = quarantine.CSV_NAMES[1]
    rows = files[name].splitlines()
    rows[0] = rows[0].split(",")[0] + "," + value
    files[name] = "\n".join(rows)
    with pytest.raises((ValueError, csv.Error)):
        quarantine.validate_csvs(files, fixtures)


def test_pins_and_honest_comparison_failure(handoff):
    source, target, fixtures, files, package = handoff
    name = quarantine.CSV_NAMES[1]
    rows = files[name].splitlines()
    rows[0] = rows[0].split(",")[0] + ",999"
    (source / name).write_text("\n".join(rows), encoding="ascii")
    (source / quarantine.RECEIPT).unlink()
    sealed = quarantine.seal(source, target, fixtures, DISK)
    bundle_sha = sealed["bundle_sha256"]
    assert quarantine.compare(target, bundle_sha, DISK, fixtures)["numeric"]["status"] == "FAIL"
    with pytest.raises(ValueError, match="BUNDLE_BINDING"):
        quarantine.compare(target, bundle_sha, "b" * 64, fixtures)
    with target.open("ab") as stream:
        stream.write(b" ")
    with pytest.raises(ValueError, match="BUNDLE_HASH"):
        quarantine.compare(target, bundle_sha, DISK, fixtures)
    with package.open("ab") as stream:
        stream.write(b" ")
    with pytest.raises(ValueError, match="PACKAGE_HASH"):
        quarantine.read_package(package)


def test_reparse_flag_rejected_without_privileged_symlink(handoff, monkeypatch):
    source, target, fixtures, _, _ = handoff
    original = Path.lstat

    def flagged(self):
        if self == source / "tester.log":
            return SimpleNamespace(st_mode=0, st_file_attributes=0x400)
        return original(self)

    monkeypatch.setattr(Path, "lstat", flagged)
    with pytest.raises(ValueError, match="LINK_OR_REPARSE_POINT"):
        quarantine.seal(source, target, fixtures, DISK)


@pytest.mark.skipif(os.name != "nt", reason="Windows NTFS stream check")
@pytest.mark.parametrize("directory", [False, True])
def test_alternate_stream_refused(handoff, directory):
    source, target, fixtures, _, _ = handoff
    carrier = source if directory else source / "tester.log"
    Path(f"{carrier}:hidden").write_bytes(b"unexpected stream")
    with pytest.raises(ValueError, match="ALTERNATE_STREAM_REFUSED"):
        quarantine.seal(source, target, fixtures, DISK)
