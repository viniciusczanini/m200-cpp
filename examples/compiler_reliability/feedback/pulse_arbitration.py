"""Generate local traces for competing feedback, STOP/RUN, and TP deadlines."""

import argparse
from itertools import product
import json
from pathlib import Path


REQUEST, PERMIT, FEEDBACK_FAULT, ACK = (1 << bit for bit in range(4))
WINDOW_MS = 30


def sample(label, mask, dt_ms, event=None):
    frame = {"inputs": {str(bit): True for bit in range(4) if mask & (1 << bit)}, "dt_ms": dt_ms}
    if event is not None:
        frame["timer_event"] = event
    return label, frame


def minimal_samples():
    return [
        sample("neutral", PERMIT, 0),
        sample("fresh-request-opens-window", PERMIT | REQUEST, 29),
        sample("release-at-29ms", PERMIT, 1),
        sample("unsafe-feedback-and-ack-at-expiry", PERMIT | FEEDBACK_FAULT | ACK, 0),
        sample("healthy-without-new-ack", PERMIT | REQUEST | ACK, 0),
        sample("release-to-rearm", PERMIT, 0),
        sample("fresh-neutral-ack", PERMIT | ACK, 0),
        sample("second-request", PERMIT | REQUEST, 29),
        sample("stop-before-expiry", PERMIT | REQUEST, 1, "stop"),
        sample("run-at-expiry-with-held-request", PERMIT | REQUEST, 0, "run"),
        sample("release-at-same-clock", PERMIT, 0),
        sample("new-edge-at-same-clock", PERMIT | REQUEST, 0),
    ]


def boundary_samples():
    controls = (0, REQUEST, ACK, REQUEST | ACK)
    for age, previous, boundary, interrupted in product((29, 30, 31), controls, range(16), (False, True)):
        prefix = f"{age}ms mask{previous:02d} to {boundary:02d} {'STOP/RUN' if interrupted else 'RUN'}"
        yield sample(f"{prefix}: settle", PERMIT, 31)
        yield sample(f"{prefix}: neutral ACK", PERMIT | ACK, 0)
        yield sample(f"{prefix}: release ACK", PERMIT, 0)
        yield sample(f"{prefix}: start", PERMIT | REQUEST, age - 1)
        yield sample(f"{prefix}: previous controls", PERMIT | previous, 0 if interrupted else 1)
        if interrupted:
            yield sample(f"{prefix}: STOP", PERMIT | previous, 1, "stop")
        yield sample(f"{prefix}: boundary", boundary, 0, "run" if interrupted else None)
        yield sample(f"{prefix}: release at same clock", PERMIT, 0)
        yield sample(f"{prefix}: fresh request at same clock", PERMIT | REQUEST, 0)


def oracle(samples):
    """Model the pulse as a half-open time interval and sample the local image."""
    now = 0
    expires_at = None
    last_buttons = frozenset()
    locked = stopped = False
    mask, words = 0, {"70": 0, "80": 0}
    for label, frame in samples:
        event = frame.get("timer_event")
        if event == "stop":
            stopped = True
        elif event == "run":
            stopped = False
        if not stopped:
            levels = frame["inputs"]
            buttons = frozenset(pin for pin in ("0", "3") if levels.get(pin))
            edges = frozenset() if event == "run" else buttons - last_buttons
            last_buttons = buttons
            safe = levels.get("1", False) and not levels.get("2", False)
            before = expires_at is not None and now < expires_at
            # A permission loss latches the fault. The operator can clear it
            # only at rest and while the feedback is healthy.
            if not safe:
                locked = True
            elif locked and "3" in edges and "0" not in buttons and not before:
                locked = False
            if not before and "0" in edges and not locked:
                expires_at = now + WINDOW_MS
            active = expires_at is not None and now < expires_at
            pulse_ticks = (now + WINDOW_MS - expires_at) // 10 if active else 0
            bits = (active and not locked, locked, before, active)
            mask = sum(bit << pin for pin, bit in enumerate(bits))
            words = {"70": pulse_ticks, "80": int(locked)}
        yield {"label": label, "mask": mask, "words": words}
        now += frame["dt_ms"]


def write_case(directory, samples):
    rows = list(samples)
    directory.mkdir(parents=True, exist_ok=True)
    for name, values in (("trace", [frame for _, frame in rows]), ("expected", list(oracle(rows)))):
        (directory / f"{name}.json").write_text(json.dumps(values, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--matrix", action="store_true")
    args = parser.parse_args()
    write_case(args.directory, boundary_samples() if args.matrix else minimal_samples())
