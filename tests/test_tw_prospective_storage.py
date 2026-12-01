"""Storage regression checks with no market fetches or historical evaluation."""
from copy import deepcopy
import json
from pathlib import Path

import pytest
import tw_prospective_storage as storage


def test_plain_and_compressed_round_trip_is_deterministic(tmp_path, monkeypatch):
    path = tmp_path / 'ledger.json'
    payload = {'records': [{'text': '台股', 'evaluations': list(range(100))}],
               'registry_digest': 'unchanged', 'future_field': True}
    path.write_text(json.dumps(payload))
    assert storage.read_registry(path) == payload
    storage.write_registry(path, payload)
    assert json.loads(path.read_text()) == payload
    monkeypatch.setattr(storage, 'COMPRESSION_THRESHOLD', 1)
    storage.write_registry(path, payload)
    first = path.read_bytes()
    assert json.loads(first)['storage_format'] == storage.STORAGE_FORMAT
    assert storage.read_registry(path) == payload
    storage.write_registry(path, payload)
    assert path.read_bytes() == first


@pytest.mark.parametrize('damage', ['payload', 'sha256', 'uncompressed_bytes', 'storage_format'])
def test_corrupt_storage_fails_closed(tmp_path, monkeypatch, damage):
    monkeypatch.setattr(storage, 'COMPRESSION_THRESHOLD', 1)
    path = tmp_path / 'ledger.json'
    storage.write_registry(path, {'records': []})
    envelope = json.loads(path.read_text())
    envelope[damage] = 1 if damage == 'uncompressed_bytes' else 'corrupt'
    path.write_text(json.dumps(envelope))
    before = path.read_bytes()
    with pytest.raises(ValueError):
        storage.read_registry(path)
    assert path.read_bytes() == before


def test_failed_replace_preserves_original_and_cleans_temporary(tmp_path, monkeypatch):
    path = tmp_path / 'ledger.json'
    path.write_text('{"records":[]}')
    before = path.read_bytes()
    def fail(*args):
        raise OSError('disk failure')
    monkeypatch.setattr(Path, 'replace', fail)
    with pytest.raises(OSError):
        storage.write_registry(path, {'records': ['new']})
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]


def test_runtime_and_read_only_report_use_compressed_registry(tmp_path, monkeypatch):
    from test_tw_prospective_runtime import prepared, context
    from test_tw_prospective_registry import official, REGISTERED, NEXT_CLOSE, risk
    from tw_prospective_runtime import update_tw_prospective_report, REGISTRY_FILE
    import trade_plan_shadow
    monkeypatch.setattr(storage, 'COMPRESSION_THRESHOLD', 1)
    reports, report = prepared(tmp_path)
    initial = update_tw_prospective_report(reports, report, now=REGISTERED,
                                          evaluation_context=context(official()))
    report['plans'] = []
    later = update_tw_prospective_report(reports, report, now=NEXT_CLOSE,
        evaluation_context=context(official('2026-10-12', 103, NEXT_CLOSE), risk()))
    assert later['summary']['triggered_close_only'] == 1
    assert later['records'][0]['frozen'] == initial['records'][0]['frozen']
    path = reports / REGISTRY_FILE
    before = path.read_bytes()
    report.update(status='ready', summary={'total': 0}, evidence_ablation={})
    monkeypatch.setattr(trade_plan_shadow, 'build_trade_plan_report', lambda *a, **kw: deepcopy(report))
    target = trade_plan_shadow.write_trade_plan_report(reports, update_registry=False)
    assert json.loads(target.read_text())['tw_prospective_registry']['status'] == 'ready'
    assert path.read_bytes() == before
