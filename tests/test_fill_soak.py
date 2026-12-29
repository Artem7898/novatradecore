"""Duration and midnight behavior of the isolated full-stack test."""

import pytest

from scripts import fill_soak
from scripts.capacity_lab import LabError


@pytest.mark.parametrize("seconds", [0, 1, 3, 259201, 259202])
def test_invalid_schedule_never_launches_a_database(seconds):
    with pytest.raises(LabError, match="even duration"):
        fill_soak.run(seconds)


@pytest.mark.parametrize("seconds", [2, 86400, 172800, 259200])
def test_soak_boundaries_and_utc_rollover(seconds, monkeypatch):
    def stop_at_provision(*args):
        raise RuntimeError("accepted duration")

    monkeypatch.setattr(fill_soak, "provision", stop_at_provision)
    with pytest.raises(RuntimeError, match="accepted duration"):
        fill_soak.run(seconds)
    last = fill_soak.payload(seconds * 5 - 1, 0)
    assert last["side"] == "SELL"
    assert last["fill"]["after"] == "0"
    assert last["fill"]["timestamp_s"] == seconds - 1
    assert last["fill"]["fx_timestamp_s"] == seconds - 1
