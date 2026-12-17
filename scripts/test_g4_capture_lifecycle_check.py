import csv
from pathlib import Path
import pytest

from scripts.g4_capture_lifecycle_check import analyze


def fixtures(tmp_path, *, last_entry=True, corrupt_capture=False):
    schedule = tmp_path / 'replay_schedule.csv'
    capture = tmp_path / 'replay_result.csv'
    data = [
        ['SIGNAL_CAPTURE_V1', 'a' * 64, 'CONTINUOUS', 'XAUUSD_G4Rf0386d9a', '60', '1000', '1300', '1120', '4'],
        ['1060', '0', 'EXIT', '1'],
        ['1120', '1', 'ENTRY', '1'],
        ['1180', '2', 'EXIT', '1'],
        ['1240', '3', 'ENTRY', '1' if last_entry else '0'],
        ['END'],
    ]
    output = [
        ['CAPTURE_META', 'a' * 64, 'CONTINUOUS', '6230', 'XAUUSD_G4Rf0386d9a', '0.001', '3'],
        *[['SIGNAL', r[1], r[0], r[2], '1' if (corrupt_capture and int(r[1]) == 3) else r[3], str(int(r[0])*1000+53)] for r in data[1:-1]],
        ['CAPTURE_COMPLETE'],
    ]
    with schedule.open('w', newline='') as f:
        csv.writer(f).writerows(data)
    with capture.open('w', newline='') as f:
        csv.writer(f).writerows(output)
    return schedule, capture


def test_last_entry_requires_resolution(tmp_path):
    s, c = fixtures(tmp_path)
    result = analyze(s, c)
    assert result['full_backtest_boundary_readiness'] == 'BLOCKED_UNMATCHED_ENTRY_OBSERVATION'
    assert result['actual_position_state'] == 'UNKNOWN_CAPTURE_ONLY'
    assert result['flat_at_end_proven'] is False
    assert len(result['unmatched_entry_observations']) == 1
    assert len(result['unmatched_exit_observations']) == 1


def test_no_last_entry_still_does_not_attest_positions(tmp_path):
    s, c = fixtures(tmp_path, last_entry=False)
    result = analyze(s, c)
    assert result['full_backtest_boundary_readiness'] == 'NOT_PROVEN_BY_CAPTURE'
    assert not result['unmatched_entry_observations']
    assert result['flat_at_end_proven'] is False


def test_rejects_mismatched_native_signal(tmp_path):
    s, c = fixtures(tmp_path, last_entry=False, corrupt_capture=True)
    with pytest.raises(ValueError, match='CAPTURE_SIGNAL_ROWS_NOT_MATCHED'):
        analyze(s, c)


def test_refuses_schedule_mutation(tmp_path):
    s, c = fixtures(tmp_path)
    text = s.read_text().replace('1240,3,ENTRY,1', '1240,4,ENTRY,1')
    s.write_text(text)
    with pytest.raises(ValueError, match='SCHEDULE_ROW_INVALID'):
        analyze(s, c)


@pytest.mark.parametrize("case", ["empty_header", "empty_record", "bad_split", "outside_window", "out_of_order", "short_signal", "early_signal"])
def test_malformed_and_stale_inputs_fail_closed(tmp_path, case):
    schedule, capture = fixtures(tmp_path)
    if case in {"empty_header", "bad_split", "outside_window", "out_of_order"}:
        text = schedule.read_text()
        if case == "empty_header": text = "\n" + text.split("\n", 1)[1]
        if case == "bad_split": text = text.replace("1300,1120,4", "1300,1400,4")
        if case == "outside_window": text = text.replace("1240,3,ENTRY", "1400,3,ENTRY")
        if case == "out_of_order": text = text.replace("1180,2,EXIT", "1100,2,EXIT")
        schedule.write_text(text)
    else:
        text = capture.read_text()
        if case == "empty_record": text = text.replace("CAPTURE_COMPLETE", "\nCAPTURE_COMPLETE")
        if case == "short_signal": text = text.replace("SIGNAL,0,1060,EXIT,1,1060053", "SIGNAL,0")
        if case == "early_signal": text = text.replace("1060053", "1060000")
        capture.write_text(text)
    with pytest.raises(ValueError):
        analyze(schedule, capture)


def test_cli_never_overwrites_existing_result(tmp_path, monkeypatch):
    from scripts.g4_capture_lifecycle_check import main
    schedule, capture = fixtures(tmp_path)
    out = tmp_path / "existing.json"
    out.write_bytes(b"preserve")
    monkeypatch.setattr("sys.argv", ["g4_capture_lifecycle_check", "--schedule", str(schedule), "--capture", str(capture), "--out", str(out)])
    with pytest.raises(FileExistsError):
        main()
    assert out.read_bytes() == b"preserve"
