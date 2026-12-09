"""Wall-clock checkpoints: save at least every ``every_s`` seconds, stop at ``max_s``.

``TimedCheckpoint`` is the pure logic. ``make_timed_callback`` wraps it in a
``transformers.TrainerCallback``; transformers is imported only when it is called.
"""

from __future__ import annotations

import time
from collections.abc import Callable


class TimedCheckpoint:
    """Decide, from elapsed seconds, whether to save and whether to stop.

    ``tick(now)`` takes the seconds elapsed since the start of training. It
    returns ``(save, stop)``: save when ``every_s`` has passed since the last
    save; save and stop when ``now`` reaches ``max_s``.
    """

    def __init__(self, every_s: float, max_s: float) -> None:
        if every_s <= 0 or max_s <= 0:
            raise ValueError("every_s and max_s must be greater than 0")
        self.every_s = float(every_s)
        self.max_s = float(max_s)
        self._last_save = 0.0
        self.stopped = False

    def tick(self, now: float) -> tuple[bool, bool]:
        if now >= self.max_s:
            self._last_save = now
            self.stopped = True
            return True, True
        if now - self._last_save >= self.every_s:
            self._last_save = now
            return True, False
        return False, False


def make_timed_callback(every_s: float, max_s: float, clock: Callable[[], float] = time.monotonic):
    """Return a ``TimedCheckpointCallback`` (a ``transformers.TrainerCallback``).

    The clock starts at ``on_train_begin``. The callback sets ``control.should_save``
    and ``control.should_training_stop``; its ``stopped`` attribute tells whether
    the time limit ended the run.
    """
    from transformers import TrainerCallback

    class TimedCheckpointCallback(TrainerCallback):
        def __init__(self) -> None:
            self.timer = TimedCheckpoint(every_s=every_s, max_s=max_s)
            self._t0: float | None = None

        @property
        def stopped(self) -> bool:
            return self.timer.stopped

        def on_train_begin(self, args, state, control, **kwargs):
            self._t0 = clock()
            return control

        def on_step_end(self, args, state, control, **kwargs):
            if self._t0 is None:
                self._t0 = clock()
            save, stop = self.timer.tick(clock() - self._t0)
            if save:
                control.should_save = True
            if stop:
                control.should_training_stop = True
            return control

        def on_epoch_end(self, args, state, control, **kwargs):
            # After the time limit, skip the epoch-end evaluation: it is not bounded.
            if self.timer.stopped:
                control.should_evaluate = False
            return control

    return TimedCheckpointCallback()
