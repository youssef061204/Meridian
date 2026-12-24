import json
from datetime import datetime, timedelta, timezone

import pytest

from meridian import live

EVENT = {"meta": {"id": "a", "dt": "2026-12-24T10:00:00Z", "domain": "en.wikipedia.org"}, "type": "edit",
         "server_name": "en.wikipedia.org", "title": "Tide", "user": "203.0.113.9", "comment": "x", "length": {"old": 1, "new": 2}}


def test_frames_pair_each_event_with_its_position():
    lines = [b":ok\n", b"\n", b"event: message\n", b'id: [{"offset":1}]\n', b'data: {"a":\n', b"data: 1}\n", b"\n", b"id: 2\n", b"data: broken\n", b"\n"]
    assert list(live.frames(lines)) == [('[{"offset":1}]', {"a": 1}), ("2", None)]


def test_select_keeps_only_enwiki_edits_and_no_personal_data():
    kept = live.select(EVENT)
    assert kept["id"] == "a" and "203.0.113.9" not in json.dumps(kept) and "comment" not in kept
    for change in ({"server_name": "de.wikipedia.org"}, {"type": "log"}, {"meta": {**EVENT["meta"], "domain": "canary"}}):
        assert live.select({**EVENT, **change}) is None
    assert live.select(None) is None


def test_wikimedia_is_not_contacted_without_a_contact(monkeypatch):
    monkeypatch.delenv("MERIDIAN_LIVE_CONTACT", raising=False)
    with pytest.raises(SystemExit):
        live.user_agent()


def batch(number, at, **values):
    counts = {str(b): 0 for b in live.BUCKETS} | {"60": 10}
    return {"batch_id": number, "committed_at": at.isoformat(), "deliveries": 11, "invalid": 0, "new": 10, "duplicates": 1, "late": 0,
            "latency": counts, **values}


def test_measure_reports_outages_and_ignores_the_first_try_of_a_rerun_batch():
    start = datetime(2026, 12, 24, tzinfo=timezone.utc)
    log = [batch(0, start), batch(1, start + timedelta(minutes=1)), batch(1, start + timedelta(minutes=2)), batch(2, start + timedelta(minutes=12))]
    result = live.measure(log, [{"start": "2026-12-24T00:02:00+00:00", "cause": "Restart", "fix": "None needed"}], start + timedelta(minutes=20))
    assert (result["events"], result["duplicates"], result["batches"]) == (30, 3, 3)
    assert [i["minutes"] for i in result["incidents"]] == [10.0, 8.0]
    assert result["incidents"][0]["cause"] == "Restart" and result["incidents"][1]["end"] is None
    assert result["uptime"] == round(1 - 18 / 20, 5) and not result["complete"]
    assert result["latency_seconds_at_most"]["p95"] == 60


def test_recent_reads_whole_lines(tmp_path):
    path = tmp_path / "log"
    path.write_text("".join(json.dumps({"n": n}) + "\n" for n in range(500)))
    rows = live.recent(path, 100)
    assert rows[-1] == {"n": 499} and 2 < len(rows) < 20 and live.recent(tmp_path / "none") == []
