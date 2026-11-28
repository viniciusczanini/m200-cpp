"""Generate deterministic TM3 TON traces from an independent deadline oracle."""

import argparse
from itertools import product
import json
from pathlib import Path


START, FAULT, ACK = 1, 2, 4
PULSE_OUTPUTS = 0x80010000
DELAY = 30


def frame(label, buttons, dt_ms, event=None):
    row = {"inputs": {str(pin): True for pin in range(3) if buttons & (1 << pin)}, "dt_ms": dt_ms}
    if event is not None:
        row["timer_event"] = event
    return label, row


def case(age, previous, boundary, interrupted):
    name = f"{age}ms {previous:03b}->{boundary:03b} {'resume' if interrupted else 'running'}"
    yield frame(f"{name} isolate trial", FAULT, 40)
    yield frame(f"{name} release fault and ACK", 0, 0)
    yield frame(f"{name} neutral ACK", ACK, 0)
    yield frame(f"{name} start", START, age - 1)
    yield frame(f"{name} prior controls", previous, 0 if interrupted else 1)
    if interrupted:
        yield frame(f"{name} stop", previous, 1, "stop")
    yield frame(f"{name} boundary", boundary, 0, "run" if interrupted else None)
    yield frame(f"{name} repeat at same clock", boundary, 1)
    yield frame(f"{name} neutral after boundary", 0, 1)


def matrix():
    previous_levels = (0, START, ACK, START | ACK)
    for age, previous, boundary, interrupted in product((29, 30, 31), previous_levels, range(8), (False, True)):
        yield from case(age, previous, boundary, interrupted)


def oracle(samples):
    """Use a pending deadline, rearm on a reset scan, and arbitrate fault first."""
    now = 0
    due = None
    previous = 0
    locked = stopped = ready = False
    mask, values = 0, {"70": 0, "80": 0, "81": 0}
    for label, row in samples:
        event = row.get("timer_event")
        if event is not None:
            stopped = event == "stop"
        if not stopped:
            levels = sum(1 << pin for pin in range(3) if row["inputs"].get(str(pin)))
            edges = 0 if event == "run" else levels & ~previous
            previous = levels
            fault = bool(levels & FAULT)
            fresh_start = bool(edges & START)
            if due is None and fresh_start and not (locked or fault or ready):
                due = now + DELAY

            ticks = min(3, (now + DELAY - due) // 10) if due is not None else 0
            ready = ticks == 3
            can_clear = bool(edges & ACK) and not levels & START
            locked = fault or (locked and not can_clear)
            pulse = ready and not locked
            if fault or ready:
                due = None

            mask = int(locked) | (int(ready) << 15) | (PULSE_OUTPUTS if pulse else 0)
            values = {"70": ticks, "80": int(due is not None), "81": int(locked)}
        yield {"label": label, "mask": mask, "words": values}
        now += row["dt_ms"]


def write_case(destination, samples):
    samples = list(samples)
    destination.mkdir(parents=True, exist_ok=True)
    for name, data in (("trace", [row for _, row in samples]), ("expected", list(oracle(samples)))):
        (destination / f"{name}.json").write_text(json.dumps(data, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    write_case(args.directory, matrix())
