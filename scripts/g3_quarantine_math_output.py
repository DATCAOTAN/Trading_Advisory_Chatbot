"""Filter G3 math evidence offline; never mount disks or authorize native work."""

import argparse
import csv
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import re
import stat
import sys


PACKAGE_SHA = "a514ef43165603a00061f8419ef90dc6a5ef93f0d44fbd94bd2a85839cb9973e"
SCHEMA = "g3-math-output-handoff/v1"
CSV_NAMES = ("s11b_parity_result.csv", "s11b_numeric_result.csv")
LOG_NAMES = {"compiler.log", "terminal.log", "tester.log"}
RECEIPT = "sha256.txt"
FILE_LIMIT = 4 * 1024 * 1024
TOTAL_LIMIT = 8 * 1024 * 1024
CSV_LIMIT = 128 * 1024
HASH = re.compile(r"[0-9a-f]{64}")
NUMBER = re.compile(r"-?[0-9]{1,64}(?:\.[0-9]{1,64})?(?:[eE][+-]?[0-9]{1,3})?")


def digest(data):
    return sha256(data).hexdigest()


def checked_path(path):
    path = path.absolute()
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("LINK_OR_REPARSE_POINT")
    return path


def read_file(path, limit):
    path = checked_path(path)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("NOT_SINGLE_REGULAR_FILE")
    if not 0 < info.st_size <= limit:
        raise ValueError("FILE_SIZE_INVALID")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) != info.st_size:
        raise ValueError("FILE_SIZE_CHANGED")
    return data


def read_package(path):
    data = read_file(path, FILE_LIMIT)
    if digest(data) != PACKAGE_SHA:
        raise ValueError("PACKAGE_HASH_MISMATCH")
    return json.loads(data)["files"]


def reject_alternate_streams(path):
    if os.name != "nt":
        return
    import ctypes
    from ctypes import wintypes

    class StreamData(ctypes.Structure):
        _fields_ = [("size", ctypes.c_longlong), ("name", wintypes.WCHAR * 296)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.FindFirstStreamW.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(StreamData), wintypes.DWORD,
    )
    kernel.FindFirstStreamW.restype = wintypes.HANDLE
    kernel.FindNextStreamW.argtypes = (wintypes.HANDLE, ctypes.POINTER(StreamData))
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    stream = StreamData()
    handle = kernel.FindFirstStreamW(str(path), 0, ctypes.byref(stream), 0)
    if handle == wintypes.HANDLE(-1).value:
        if ctypes.get_last_error() == 38:  # ERROR_HANDLE_EOF: directory has no streams
            return
        raise ValueError("STREAM_ENUMERATION_FAILED")
    try:
        while True:
            if stream.name != "::$DATA":
                raise ValueError("ALTERNATE_STREAM_REFUSED")
            if not kernel.FindNextStreamW(handle, ctypes.byref(stream)):
                if ctypes.get_last_error() != 38:
                    raise ValueError("STREAM_ENUMERATION_FAILED")
                return
    finally:
        kernel.CloseHandle(handle)


def validate_csvs(files, fixtures):
    if set(files) != set(CSV_NAMES):
        raise ValueError("CSV_ALLOWLIST_MISMATCH")
    for index, (name, source, count, columns) in enumerate(zip(
        CSV_NAMES, ("s11b_parity.csv", "s11b_numeric.csv"), (116, 30), (11, 2)
    )):
        text = files[name]
        if not isinstance(text, str) or not text.isascii() or len(text) > CSV_LIMIT:
            raise ValueError("CSV_ENCODING_OR_SIZE_INVALID")
        expected = {row[0] for row in csv.reader(io.StringIO(fixtures[source]))}
        rows = list(csv.reader(io.StringIO(text, newline=""), strict=True))
        if len(rows) != count or any(len(row) != columns for row in rows):
            raise ValueError("CSV_ROW_COUNT_OR_SHAPE_INVALID")
        if {row[0] for row in rows} != expected or len(expected) != count:
            raise ValueError("CSV_IDENTITY_MISMATCH")
        for row in rows:
            if index == 0:
                valid = (re.fullmatch(r"[0-9]{1,19}", row[1]) and
                         all(NUMBER.fullmatch(value) for value in row[2:8]) and
                         all(value in {"0", "1"} for value in row[8:]))
            else:
                valid = row[1] == "INVALID" or NUMBER.fullmatch(row[1])
            if not valid:
                raise ValueError("CSV_VALUE_INVALID")


def encode_bundle(files, disk_sha):
    return (json.dumps({
        "schema": SCHEMA, "package_sha256": PACKAGE_SHA, "source_vhdx_sha256": disk_sha,
        "files": files, "file_sha256": {name: digest(value.encode("ascii"))
                                       for name, value in files.items()},
    }, sort_keys=True, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")


def seal(source, destination, fixtures, disk_sha):
    source = checked_path(source)
    reject_alternate_streams(source)
    entries = set()
    hashes = {}
    files = {}
    total = 0
    for path in source.iterdir():
        name = path.name
        if name not in {*CSV_NAMES, *LOG_NAMES, RECEIPT}:
            raise ValueError("OUTPUT_ALLOWLIST_MISMATCH")
        entries.add(name)
        reject_alternate_streams(checked_path(path))
        limit = CSV_LIMIT if name in CSV_NAMES else (1024 if name == RECEIPT else FILE_LIMIT)
        data = read_file(path, min(limit, TOTAL_LIMIT - total))
        total += len(data)
        if name in CSV_NAMES:
            files[name] = data.decode("ascii")
        elif name in LOG_NAMES:
            codec = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
            log = data.decode(codec)
            if not log or any(not char.isprintable() and char not in "\t\r\n" for char in log):
                raise ValueError("LOG_NOT_PLAIN_TEXT")
        if name != RECEIPT:
            hashes[name] = digest(data)
        else:
            claimed_receipt = data
    validate_csvs(files, fixtures)
    if RECEIPT in entries:
        expected = {f"{hashes[name]}  {name}" for name in CSV_NAMES}
        lines = claimed_receipt.decode("ascii").splitlines()
        if len(lines) != len(expected) or set(lines) != expected:
            raise ValueError("GUEST_HASH_RECEIPT_MISMATCH")
    parent = checked_path(destination.parent)
    if parent == source or source in parent.parents or parent.stat().st_dev == source.stat().st_dev:
        raise ValueError("DESTINATION_MUST_BE_ON_SEPARATE_VOLUME")
    data = encode_bundle(files, disk_sha)
    with (parent / destination.name).open("xb") as stream:
        stream.write(data)
    return {"status": "HANDOFF_ONLY", "bundle_sha256": digest(data),
            "file_sha256": {name: hashes[name] for name in CSV_NAMES}}


def compare(bundle, bundle_sha, disk_sha, fixtures):
    data = read_file(bundle, 4 * CSV_LIMIT)
    if digest(data) != bundle_sha:
        raise ValueError("BUNDLE_HASH_MISMATCH")
    payload = json.loads(data)
    if not isinstance(payload, dict) or not isinstance(payload.get("files"), dict):
        raise ValueError("BUNDLE_SCHEMA_INVALID")
    files = payload["files"]
    validate_csvs(files, fixtures)
    if data != encode_bundle(files, disk_sha):
        raise ValueError("BUNDLE_BINDING_OR_CHECKSUM_MISMATCH")
    from src.services.trading.research.tester_parity import (
        compare_numeric_results, compare_results, load_fixture_csv, numeric_cases,
    )

    parity = compare_results(load_fixture_csv(fixtures["s11b_parity.csv"]), files[CSV_NAMES[0]])
    numeric = compare_numeric_results(numeric_cases(), files[CSV_NAMES[1]])
    return {"status": "COMPARISON_ONLY", "parity": parity, "numeric": numeric}


def sha_arg(value):
    value = value.lower()
    if not HASH.fullmatch(value):
        raise argparse.ArgumentTypeError("expected SHA-256 hex")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--vhdx-sha256", type=sha_arg, required=True)
    sub = parser.add_subparsers(dest="mode", required=True)
    capture = sub.add_parser("seal")
    capture.add_argument("source", type=Path)
    capture.add_argument("destination", type=Path)
    verify = sub.add_parser("compare")
    verify.add_argument("bundle", type=Path)
    verify.add_argument("--bundle-sha256", type=sha_arg, required=True)
    args = parser.parse_args()
    try:
        fixtures = read_package(args.package)
        if args.mode == "seal":
            result = seal(args.source, args.destination, fixtures, args.vhdx_sha256)
        else:
            result = compare(args.bundle, args.bundle_sha256, args.vhdx_sha256, fixtures)
    except (OSError, ValueError, csv.Error) as error:
        # Do not echo guest filenames, content, or OS errors containing paths.
        reason = str(error) if type(error) is ValueError else ""
        print(reason if re.fullmatch(r"[A-Z_]+", reason) else type(error).__name__, file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return int(args.mode == "compare" and any(result[k]["status"] != "PASS" for k in ("parity", "numeric")))


if __name__ == "__main__":
    sys.exit(main())
