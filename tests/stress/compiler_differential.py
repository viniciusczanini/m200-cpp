"""Generate valid PLC programs and compare each scan to an independent model."""

import argparse
from dataclasses import dataclass
from itertools import zip_longest
import json
from pathlib import Path
import random
import struct
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from m200.frontend import compile_source  # noqa: E402
from m200.il import Machine  # noqa: E402
from m200.model import CompileError  # noqa: E402
from m200.native import observe_native  # noqa: E402
from m200.numeric import Number  # noqa: E402
from m200.project import load_project, write_project  # noqa: E402
from m200.scalar_numeric import Indeterminate  # noqa: E402

SEED = 20261128
TEMPLATE = ROOT / "tests/fixtures/official_tm200ce40t_memory.smbp"


@dataclass(frozen=True)
class Case:
    base: int
    pins: tuple
    pair: tuple
    dword: int
    sampled_lane: int
    overlay_lane: int
    single: int
    overlay: int
    pair_after_jump: bool
    overlay_first: bool
    falling: bool
    preset: int

    @classmethod
    def generate(cls, rng, number):
        # Vary phase order as well as values. Include the last addressable MD
        # and mixes of i16 extrema and random payloads.
        candidates = (-32768, -1, 0, 1, 32767, rng.randint(-32768, 32767))
        return cls(
            base=(20, 144, 7998, 1022)[number % 4],
            pins=tuple(rng.sample(range(24), 7)),
            pair=(rng.choice(candidates), rng.choice(candidates)),
            dword=rng.randint(-(1 << 31), (1 << 31) - 1),
            sampled_lane=rng.randrange(2),
            overlay_lane=rng.randrange(2),
            single=rng.choice(candidates),
            overlay=rng.choice(candidates),
            pair_after_jump=bool(number & 1),
            overlay_first=bool(number & 2),
            falling=bool(number & 4),
            preset=rng.choice((2, 3)),
        )

    @property
    def watch_words(self):
        return (self.base - 2, self.base - 1, self.base, self.base + 1)


def render_cpp(case):
    edge, pair, skip, patch, enable, inhibit, timer = case.pins
    low, high = case.pair
    base = case.base
    pair_writes = f"""    if (plc::input({pair})) {{
        plc::write_word({base}, {low});
        plc::write_word({base + 1}, {high});
    }}"""
    overlay = f"""    if (plc::input({patch})) {{
        plc::write_word({base + case.overlay_lane}, {case.overlay});
    }}"""
    pair_before, pair_after = ("", pair_writes) if case.pair_after_jump else (pair_writes, "")
    overlay_before, overlay_after = (overlay, "") if case.overlay_first else ("", overlay)
    edge_function = "falling" if case.falling else "rising"
    return f"""#include <plc.hpp>

plc::Ton stable{{0, 10, {case.preset}}};

void scan() {{
    bool pulse = plc::{edge_function}(0, plc::input({edge}));
    plc::i16 previous = plc::read_word({base + case.sampled_lane});
{pair_before}
    if (plc::input({skip})) {{ goto publish; }}
{pair_after}
{overlay_before}
    if (pulse) {{
        plc::write_dword({base}, {case.dword});
    }} else {{
        plc::write_word({base + case.sampled_lane}, {case.single});
    }}
{overlay_after}
publish:
    plc::write_word({base - 1}, previous);
    plc::output(0, pulse);
    plc::output(1, plc::read_word({base + 1}) < 0);
    plc::output(2, plc::read_word({base}) == {low});
    plc::output(3, plc::read_dword({base}) == {case.dword});
    plc::output(4, plc::input({enable}));
    plc::output(5, plc::output_state(4) && pulse);
    if (plc::input({inhibit})) {{ plc::output(4, false); }}
    bool timed = stable.update(plc::input({timer}) && !plc::input({skip}));
    plc::output(6, timed);
    plc::write_word({base - 2}, stable.value());
}}
"""


def generate_frames(case, rng, count):
    # Held edges, a timer crossing and a reset at the timeout boundary in the
    # prefix. The remaining masks explore combinations in seeded orders.
    prefix = ((1, 0), (1, 9), (0, 1), (64, 10), (65, 10), (65, 10), (64, 10),
              (68, 10), (64, 11), (0, 9), (63, 10), (0, 10))
    patterns = list(prefix)
    while len(patterns) < count:
        masks = list(range(1 << len(case.pins)))
        rng.shuffle(masks)
        patterns.extend((mask, rng.choice((0, 1, 9, 10, 11, 20, 30))) for mask in masks)
    return [
        {"inputs": {str(pin): bool(mask & (1 << bit)) for bit, pin in enumerate(case.pins)},
         "dt_ms": duration}
        for mask, duration in patterns[:count]
    ]


def reference(case, frames):
    """Compute declared public effects without using PLC implementation code."""
    words = [0, 0]
    dword = struct.unpack("<hh", struct.pack("<i", case.dword))
    last = False
    now = 0
    first_enabled = None
    rows = []
    for frame in frames:
        inputs = frame.get("inputs", {})
        level, pair, skip, patch, enable, inhibit, timing = (
            bool(inputs.get(str(pin), False)) for pin in case.pins
        )
        pulse = last and not level if case.falling else level and not last
        last = level
        previous = words[case.sampled_lane]
        if pair and (not skip or not case.pair_after_jump):
            words[:] = case.pair
        if not skip:
            if patch and case.overlay_first:
                words[case.overlay_lane] = case.overlay
            if pulse:
                words[:] = dword
            else:
                words[case.sampled_lane] = case.single
            if patch and not case.overlay_first:
                words[case.overlay_lane] = case.overlay
        if not timing or skip:
            first_enabled = None
        elif first_enabled is None:
            first_enabled = now
        ticks = 0 if first_enabled is None else min(case.preset, (now - first_enabled) // 10)
        outputs = [
            pulse, words[1] < 0, words[0] == case.pair[0], tuple(words) == dword,
            enable and not inhibit, enable and pulse, ticks == case.preset,
        ] + [False] * 9
        rows.append((outputs, [ticks, previous, *words]))
        now += frame.get("dt_ms", 10)
    return rows


def observe_vm(program, frames, watch_words):
    machine = Machine(program)
    operands = [Number("i16", f"%MW{word}") for word in watch_words]
    for frame in frames:
        levels = machine.step(frame.get("inputs", {}), frame.get("dt_ms", 10))
        memory = [machine.read_number(operand) for operand in operands]
        yield levels, [None if isinstance(value, Indeterminate) else value for value in memory]


def observed_addresses(watch_words):
    return [f"%Q0.{index}" for index in range(16)] + [f"%MW{word}" for word in watch_words]


def first_difference(stage, expected, observed, watch_words):
    addresses = observed_addresses(watch_words)
    for scan, (wanted_row, actual_row) in enumerate(zip_longest(expected, observed), 1):
        if actual_row is None:
            return {"stage": stage, "scan": scan, "error": "missing observation"}
        if wanted_row is None:
            return {"stage": stage, "scan": scan, "error": "unexpected observation"}
        wanted_outputs, wanted_words = wanted_row
        actual_outputs, actual_words = actual_row
        if len(wanted_outputs) != len(actual_outputs) or len(wanted_words) != len(actual_words):
            return {"stage": stage, "scan": scan, "error": "wrong observation shape"}
        for address, wanted, actual in zip(
            addresses, wanted_outputs + wanted_words, actual_outputs + actual_words
        ):
            if wanted != actual:
                return {"stage": stage, "scan": scan, "address": address,
                        "expected": wanted, "actual": actual}
    return None


def check_case(case, source, frames, output, *, seed):
    expected = reference(case, frames)
    watch_words = case.watch_words
    failed = []
    routes = []

    def compare(stage, observed):
        routes.append(stage)
        difference = first_difference(stage, expected, observed, watch_words)
        if difference is not None:
            failed.append(difference)

    # Place disposable builds in the repository's ignored output area.
    scratch = ROOT / "output"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="compiler-differential-", dir=scratch) as directory:
        folder = Path(directory)
        cpp = folder / "case.cpp"
        cpp.write_text(source)
        stage = "cpp_sdk"
        try:
            compare(stage, observe_native(cpp, frames, watch_words=watch_words))
            for optimized in (True, False):
                name = "optimized" if optimized else "unoptimized"
                stage = name + "_ir"
                program = compile_source(cpp, optimize=optimized)
                compare(stage, observe_vm(program, frames, watch_words))
                stage = name + "_smbp"
                destination = folder / (name + ".smbp")
                write_project(program, TEMPLATE, destination)
                compare(stage, observe_vm(load_project(destination), frames, watch_words))
        except (CompileError, OSError, ValueError, subprocess.SubprocessError) as error:
            failed.append({"stage": stage, "error": str(error)})

    if not failed:
        return {"status": "passed", "scans": len(frames), "routes": routes}
    first = min(failed, key=lambda row: row.get("scan", 0))
    prefix = first.get("scan", len(frames))
    output.mkdir(parents=True, exist_ok=True)
    artifacts = Path(tempfile.mkdtemp(prefix=f"seed-{seed}-", dir=output))
    (artifacts / "case.cpp").write_text(source)
    (artifacts / "trace.json").write_text(json.dumps(frames[:prefix], indent=2) + "\n")
    addresses = observed_addresses(watch_words)
    wanted = [dict(zip(addresses, levels + words)) for levels, words in expected[:prefix]]
    (artifacts / "expected.json").write_text(json.dumps(wanted, indent=2) + "\n")
    result = {"status": "failed", "seed": seed, "routes": routes,
              "watch_words": list(watch_words), "first_difference": first,
              "artifacts": str(artifacts.resolve())}
    (artifacts / "failure.json").write_text(json.dumps(result, indent=2) + "\n")
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--cases", type=int, default=12)
    parser.add_argument("--scans", type=int, default=140, help="Scans per generated program")
    parser.add_argument("--output", type=Path, default=ROOT / "output/compiler-differential",
                        help="Folder for retained sources and traces on failure")
    args = parser.parse_args(argv)
    if args.cases < 1 or args.scans < 1:
        parser.error("--cases and --scans must be positive")
    rng = random.Random(args.seed)
    for number in range(args.cases):
        case = Case.generate(rng, number)
        frames = generate_frames(case, random.Random(rng.getrandbits(64)), args.scans)
        result = check_case(case, render_cpp(case), frames, args.output, seed=args.seed)
        if result["status"] == "failed":
            result["case"] = number + 1
            print(json.dumps(result, indent=2))
            return 1
    print(json.dumps({"status": "passed", "seed": args.seed, "cases": args.cases,
                      "scans": args.cases * args.scans, "routes": result["routes"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
