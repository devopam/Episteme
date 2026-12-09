"""Timed checkpoints: pure logic, without transformers."""

from __future__ import annotations

import sys
import types
from dataclasses import dataclass

import pytest

from episteme.train.callbacks import TimedCheckpoint, make_timed_callback


def test_timed_checkpoint_saves_every_interval():
    t = TimedCheckpoint(every_s=1800, max_s=36000)
    assert (
        t.tick(100) == (False, False)
        and t.tick(1801) == (True, False)
        and t.tick(1900) == (False, False)
    )


def test_timed_checkpoint_interval_counts_from_last_save():
    t = TimedCheckpoint(every_s=1800, max_s=36000)
    assert t.tick(1801) == (True, False)
    assert t.tick(3500) == (False, False)
    assert t.tick(3601) == (True, False)


def test_timed_checkpoint_stops_at_limit():
    assert TimedCheckpoint(every_s=1800, max_s=3600).tick(3600) == (True, True)
    t = TimedCheckpoint(every_s=1800, max_s=3600)
    assert t.tick(3599) == (True, False) and t.stopped is False
    assert t.tick(3601) == (True, True) and t.stopped is True


@pytest.mark.parametrize("every_s, max_s", [(0, 10), (10, 0), (-1, 10)])
def test_timed_checkpoint_rejects_bad_bounds(every_s, max_s):
    with pytest.raises(ValueError):
        TimedCheckpoint(every_s=every_s, max_s=max_s)


@dataclass
class _Control:
    should_save: bool = False
    should_training_stop: bool = False
    should_evaluate: bool = False


def test_make_timed_callback_sets_control(monkeypatch):
    """A stub ``transformers`` stands in; the real one is never imported here."""
    fake = types.ModuleType("transformers")
    fake.TrainerCallback = type("TrainerCallback", (), {})
    monkeypatch.setitem(sys.modules, "transformers", fake)
    now = [1000.0]
    cb = make_timed_callback(every_s=60, max_s=150, clock=lambda: now[0])
    assert isinstance(cb, fake.TrainerCallback)
    cb.on_train_begin(None, None, _Control())
    for t, expected in [(1030, (False, False)), (1061, (True, False)), (1150, (True, True))]:
        now[0] = t
        control = _Control()
        out = cb.on_step_end(None, None, control)
        assert out is control
        assert (control.should_save, control.should_training_stop) == expected
    assert cb.stopped is True


def test_timed_callback_skips_epoch_eval_after_time_limit(monkeypatch):
    fake = types.ModuleType("transformers")
    fake.TrainerCallback = type("TrainerCallback", (), {})
    monkeypatch.setitem(sys.modules, "transformers", fake)
    now = [0.0]
    cb = make_timed_callback(every_s=60, max_s=100, clock=lambda: now[0])
    cb.on_train_begin(None, None, _Control())
    control = _Control(should_evaluate=True)
    assert cb.on_epoch_end(None, None, control).should_evaluate is True  # not stopped
    now[0] = 100
    cb.on_step_end(None, None, _Control())
    control = _Control(should_evaluate=True)
    assert cb.on_epoch_end(None, None, control).should_evaluate is False
