"""Generate independent expectations for the local, scan-clock Modbus fixture."""

import argparse
import json
from pathlib import Path


REQUEST = "0200110010"
PAYLOAD = {"primary": ("02023412", 4660), "retry": ("0202cdab", -21555)}
STATUS = {
    "idle": (0x00, 0),
    "busy": (0x12, 0),
    "done": (0x11, 0),
    "timeout": (0x18, 1),
    "aborted": (0x04, 2),
}

DEADLINE_CASES = (
    ("poll-before-deadline", (99, 163), ((98, "busy"), (99, "done"), (104, "done"))),
    ("jitter-skips-before-deadline", (99, 163), ((97, "busy"), (104, "timeout"))),
    ("reply-at-deadline", (100, 163), ((99, "busy"), (100, "timeout"))),
    ("reply-after-deadline", (101, 163), ((99, "busy"), (100, "timeout"), (104, "timeout"))),
    ("missing-reply", (), ((97, "busy"), (104, "timeout"))),
)


class Campaign:
    def __init__(self):
        self.frames = []
        self.expected = []
        self.exchanges = []
        self.now = 0
        self.data = 0

    def add(self, time, label, *, start=False, interrupt=False, event=None,
            status="idle", ticks=0, accept=None):
        if self.frames:
            self.frames[-1]["dt_ms"] = time - self.now
        self.now = time
        inputs = {}
        if start:
            inputs["0"] = True
        if interrupt:
            inputs["1"] = True
        frame = {"inputs": inputs, "dt_ms": 0}
        if event:
            frame["timer_event"] = event
        self.frames.append(frame)
        if accept:
            self.data = PAYLOAD[accept][1]
        mask, comm_error = STATUS[status]
        self.expected.append({
            "label": label, "mask": mask,
            "words": {"100": self.data, "101": comm_error, "102": ticks},
        })

    def request(self, arrivals, payload, *, request=REQUEST):
        self.exchanges.append({"request": request, "replies": [
            {"after_ms": delay, "pdu": PAYLOAD[payload][0]} for delay in arrivals
        ]})

    def qualify(self, rise, label):
        self.add(rise, f"{label}-fresh-edge", start=True)
        self.add(rise + 9, f"{label}-under-first-tick", start=True)
        self.add(rise + 11, f"{label}-one-tick", start=True, ticks=1)
        self.add(rise + 19, f"{label}-under-qualification", start=True, ticks=1)
        sample = rise + 21
        self.add(sample, f"{label}-start", start=True, status="busy", ticks=2)
        return sample

    def write(self, destination):
        destination.mkdir(parents=True, exist_ok=True)
        for name, rows in (("trace", self.frames), ("expected", self.expected),
                           ("modbus", self.exchanges)):
            (destination / f"{name}.json").write_text(json.dumps(rows, indent=2) + "\n")


def deadline_campaign():
    campaign = Campaign()
    for index, (label, deliveries, probes) in enumerate(DEADLINE_CASES):
        start_at = index * 300
        campaign.add(start_at, f"{label}-idle")
        issued = campaign.qualify(start_at + 7, label)
        campaign.request(deliveries, "primary")
        for offset, status in probes + ((127, probes[-1][1]),):
            campaign.add(issued + offset, f"{label}-at-{offset}", start=True, status=status,
                         ticks=2, accept="primary" if status == "done" else None)
        campaign.add(issued + 131, f"{label}-release")
        retry = campaign.qualify(issued + 138, f"{label}-retry")
        campaign.request((17,), "retry")
        campaign.add(retry + 7, f"{label}-stale-token-window", start=True, status="busy", ticks=2)
        campaign.add(retry + 16, f"{label}-fresh-reply-not-due", start=True, status="busy", ticks=2)
        campaign.add(retry + 17, f"{label}-fresh-reply", start=True, status="done", ticks=2, accept="retry")
        campaign.add(retry + 31, f"{label}-release-after-retry")
    return campaign


def lifecycle_campaign():
    campaign = Campaign()
    campaign.add(0, "initial-idle")
    issued = campaign.qualify(7, "interrupt")
    campaign.request((100, 163), "primary")
    campaign.add(issued + 99, "interrupt-before-deadline", start=True, status="busy", ticks=2)
    campaign.add(issued + 100, "abort-wins-against-reply-and-timeout", start=True, interrupt=True,
                 status="aborted")
    campaign.add(issued + 103, "abort-released-start-held", start=True)
    campaign.add(issued + 128, "abort-held-start-after-qualification-window", start=True)
    campaign.add(issued + 131, "release-before-fresh-start")
    retry = campaign.qualify(issued + 138, "stopped")
    campaign.request((30, 127), "primary")
    campaign.add(retry + 27, "stop-with-active-token", start=True, event="stop", status="busy", ticks=2)
    campaign.add(retry + 51, "stopped-with-reply-due", start=True, status="busy", ticks=2)
    campaign.add(retry + 52, "resume-holds-start-without-completion", start=True, event="run")
    campaign.add(retry + 76, "resume-held-start-after-qualification-window", start=True)
    campaign.add(retry + 87, "release-after-stop")
    recovery = campaign.qualify(retry + 94, "stop-recovery")
    campaign.request((17,), "retry")
    campaign.add(recovery + 12, "stopped-token-duplicate-during-recovery", start=True,
                 status="busy", ticks=2)
    campaign.add(recovery + 17, "stop-recovery-fresh-reply", start=True, status="done", ticks=2, accept="retry")
    campaign.add(recovery + 31, "stop-recovery-release")
    return campaign


def identical_reply_rearm_campaign(interruption):
    campaign = Campaign()
    campaign.add(0, "initial-idle")
    issued = campaign.qualify(7, "first")
    campaign.add(issued + 99, "first-one-ms-before-deadline", start=True, status="busy", ticks=2)
    if interruption == "stop":
        campaign.add(issued + 100, "stop-at-first-deadline", start=True, event="stop", status="busy", ticks=2)
    else:
        campaign.add(issued + 100, "abort-at-first-deadline", start=True, interrupt=True, status="aborted")
    campaign.expected[-1]["modbus_events"] = [{"transaction": 1, "action": "cancel"}]
    campaign.add(issued + 101, "held-start-after-interruption", start=True,
                 event="run" if interruption == "stop" else None)
    campaign.add(issued + 131, "release-for-deliberate-rearm")
    retry = campaign.qualify(issued + 138, "retry")
    collision = retry + 99
    campaign.request((100, collision - issued), "primary")
    campaign.request((99, 100), "primary")
    campaign.add(collision - 1, "retry-one-ms-before-collision", start=True, status="busy", ticks=2)
    campaign.expected[-1]["modbus_events"] = []
    campaign.add(collision, "stale-and-fresh-identical-replies", start=True,
                 status="done", ticks=2, accept="primary")
    campaign.expected[-1]["modbus_events"] = [{"transaction": 2, "action": "reply delivered", "reply": 1}]
    campaign.add(retry + 100, "retry-deadline-after-valid-reply", start=True,
                 status="done", ticks=2, accept="primary")
    campaign.expected[-1]["modbus_events"] = []
    return campaign


def power_campaign(restart):
    if restart not in ("warm_restart", "cold_restart"):
        raise ValueError("power campaign requires warm_restart or cold_restart")
    campaign = Campaign()
    # The first exchange establishes a distinguishable receive-buffer value.
    # Every pre-restore scan uses the modified parameters. A cold return
    # restores declared defaults, while warm retains the modified parameters.
    modified_request = "0200120010"
    retained_pdu = "02027856"
    retained_value = 0x5678
    first_obj, timeout, preset = 18, 2, 3

    def sample(time, label, *, start=False, event=None, status="idle",
               configure=False, timer_enabled=False, timer_value=0):
        campaign.add(time, label, start=start, event=event, status=status, ticks=preset)
        if configure:
            campaign.frames[-1]["inputs"]["2"] = True
        if timer_enabled:
            campaign.frames[-1]["inputs"]["3"] = True
        row = campaign.expected[-1]
        row["mask"] &= 0x0F
        row["words"].update({"103": first_obj, "104": timeout, "105": timer_value})

    sample(0, "configure-runtime-properties", configure=True)
    sample(7, "start-buffer-establishment", start=True, status="busy")
    campaign.exchanges.append({
        "request": modified_request,
        "replies": [{"after_ms": 11, "pdu": retained_pdu}],
    })
    campaign.data = retained_value
    sample(18, "store-buffer-before-outage", start=True, status="done")
    sample(25, "release-before-interrupted-command", timer_enabled=True)
    sample(36, "active-request-and-one-timer-tick", start=True, status="busy",
           timer_enabled=True, timer_value=1)
    campaign.request((20, 100), "primary", request=modified_request)
    sample(50, "power-off-with-active-token", start=True, event="power_off",
           status="busy", timer_enabled=True, timer_value=1)
    sample(80, "reply-due-without-a-scan", status="busy", timer_value=1)

    if restart == "cold_restart":
        first_obj, timeout, preset = 17, 1, 2
    resume_ticks = 0 if restart == "cold_restart" else 2
    sample(81, f"{restart}-held-command-cannot-complete", start=True, event=restart,
           timer_enabled=True, timer_value=resume_ticks)
    sample(93, "held-command-does-not-rearm", start=True, timer_enabled=True,
           timer_value=1 if restart == "cold_restart" else 3)
    sample(104, "release-for-deliberate-rearm")
    sample(112, "fresh-request-after-power-return", start=True, status="busy")
    campaign.request((30,), "retry", request=modified_request if restart == "warm_restart" else REQUEST)
    sample(136, "old-duplicate-during-fresh-request", start=True, status="busy")
    campaign.data = PAYLOAD["retry"][1]
    sample(142, "fresh-response-commits-buffer", start=True, status="done")
    sample(149, "release-after-fresh-response")
    return campaign


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    deadline_campaign().write(args.directory / "deadline")
    lifecycle_campaign().write(args.directory / "lifecycle")
    for interruption in ("abort", "stop"):
        identical_reply_rearm_campaign(interruption).write(args.directory / f"{interruption}_rearm")
    for event in ("warm_restart", "cold_restart"):
        power_campaign(event).write(args.directory / event)
