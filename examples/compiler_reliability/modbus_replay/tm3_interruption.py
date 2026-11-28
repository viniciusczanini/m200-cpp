"""Build independent expectations for abort/STOP around a pending Modbus reply."""

import argparse
from itertools import product
import json
from pathlib import Path


REQUEST = "0200110010"
TARGET = {"link": "SL1", "id": 1}
START = {"0": True}
ABORT = {"0": True, "1": True}
DONE, ABORTED, BUSY = 1, 4, 1 << 15
INITIAL_IMAGE, FRESH_IMAGE = 0x80010000, 0x40020000


def permutations():
    return product((99, 100, 101), (-1, 0, 1), (0, 1), (False, True))


def build(cases):
    frames, expectations, script = [], [], []
    receive_word, expansion = 0, 0

    for age, offset, dwell, abort_first in cases:
        method = "Abort then STOP" if abort_first else "STOP"
        title = f"{method} at {age} ms, reply {offset:+d}, dwell {dwell}"

        def sample(label, dt, *, inputs=None, event=None, mask=0, timer=0, error=0,
                   starts=False, callbacks=()):
            row = {"dt_ms": dt, "inputs": inputs or {}}
            if event is not None:
                row["timer_event"] = event
            frames.append(row)
            expectations.append({
                "label": f"{title} / {label}",
                "mask": mask,
                "words": {"100": receive_word, "101": error, "102": timer},
                "modbus_starts": [TARGET] if starts else [],
                "modbus_events": list(callbacks),
            })

        def transaction(replies):
            script.append({"request": REQUEST, "replies": [
                {"after_ms": time, "pdu": pdu} for time, pdu in replies
            ]})
            return len(script)

        sample("idle", 0, mask=expansion)
        sample("qualify first", 20, inputs=START, mask=expansion)
        first = transaction(((7, "02020180"),))
        sample("first request", 7, inputs=START, mask=expansion | BUSY, timer=2, starts=True)
        receive_word, expansion = -32767, INITIAL_IMAGE
        sample("first response", 0, inputs=START, mask=expansion | DONE, timer=2,
               callbacks=({"transaction": first, "action": "reply delivered", "reply": 1},))
        sample("release first", 0, mask=expansion)
        sample("qualify second", 20, inputs=START, mask=expansion)
        second = transaction(((age + offset, "02023412"), (age + 7, "02023412")))
        sample("second request", age, inputs=START, mask=expansion | BUSY, timer=2, starts=True)
        cancel = {"transaction": second, "action": "cancel"}
        if abort_first:
            sample("operator abort clears expansion", 0, inputs=ABORT, mask=ABORTED, timer=2, error=2,
                   callbacks=(cancel,))
            sample("STOP preserves aborted image", dwell, inputs=ABORT, event="stop",
                   mask=ABORTED, timer=2, error=2)
        else:
            sample("STOP preserves committed image", dwell, inputs=START, event="stop",
                   mask=expansion | BUSY, timer=2, callbacks=(cancel,))
        start_held = ABORT if abort_first else START
        sample("first RUN must keep expansion clear", 0, inputs=start_held, event="run", timer=2)
        sample("repeat without advancing clock", 0, inputs=start_held, timer=2)
        sample("release for deliberate rearm", 0)
        sample("new START qualifies", 7, inputs=START)
        sample("retired duplicate while qualifying", 13, inputs=START)
        retry = transaction(((7, "02020240"),))
        sample("fresh retry starts", 7, inputs=START, mask=BUSY, timer=2, starts=True)
        receive_word, expansion = 16386, FRESH_IMAGE
        sample("fresh response alone restores expansion", 0, inputs=START,
               mask=expansion | DONE, timer=2,
               callbacks=({"transaction": retry, "action": "reply delivered", "reply": 1},))
    return frames, expectations, script


def write_case(destination, cases):
    destination.mkdir(parents=True, exist_ok=True)
    for name, data in zip(("trace", "expected", "modbus"), build(cases)):
        (destination / f"{name}.json").write_text(json.dumps(data, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    write_case(args.directory, permutations())
