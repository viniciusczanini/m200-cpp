"""Measure the Radio 98 workload against the independent exported timeline."""

import argparse
from bisect import bisect_right
import hashlib
import json
from pathlib import Path
import platform
from statistics import median
import subprocess
import sys
import tempfile
from time import monotonic

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from m200.il import Machine  # noqa: E402
from m200.project import load_project  # noqa: E402

TEMPLATE = ROOT / "tests/fixtures/official_tm200ce40t_tm3dq16t.smbp"
RESOURCE_FIELDS = (
    "rungs", "il_instructions", "memory_bits", "memory_words",
    "required_word_allocation", "timers",
)


def measure(sources, output, repeats):
    source = sources / "radio98.cpp"
    timing = sources / "temporizacao.json"
    timeline = json.loads(timing.read_text())
    ticks, masks = zip(*timeline["quadros"])
    period, dt = timeline["ciclo"], timeline["tick_ms"]
    scans = period + 20

    compile_seconds = []
    for _ in range(repeats):
        start = monotonic()
        subprocess.run(
            [sys.executable, "-m", "m200", "compile", str(source), "--template",
             str(TEMPLATE), "-o", str(output)],
            cwd=ROOT,
            check=True,
            stdout=subprocess.DEVNULL,
        )
        compile_seconds.append(round(monotonic() - start, 4))

    project = output / "program.smbp"
    generated = json.loads((output / "report.json").read_text())["generated_project_resources"]
    machine = Machine(load_project(project))
    instruction_counts = []
    for scan in range(scans):
        expected = masks[bisect_right(ticks, scan % period) - 1]
        actual = sum(int(value) << i for i, value in enumerate(machine.step({}, dt)))
        if actual != expected:
            raise ValueError(f"scan {scan}: output mask {actual:08x}, expected {expected:08x}")
        instruction_counts.append(machine.last_scan_instructions)

    ordered = sorted(instruction_counts)
    return {
        "revision": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "working_tree_dirty": bool(
            subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT, text=True).strip()
        ),
        "host": platform.platform(),
        "python": sys.version.split()[0],
        "hashes": {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (source, timing, TEMPLATE, project)
        },
        "compile_seconds": compile_seconds,
        "compile_median_seconds": median(compile_seconds),
        "smbp_bytes": project.stat().st_size,
        "resources": {field: generated[field] for field in RESOURCE_FIELDS},
        "verified_output_scans": scans,
        "expected_states": len(masks),
        "dt_ms": dt,
        "scan_instructions": {
            "min": ordered[0],
            "median": median(ordered),
            "p95": ordered[(95 * scans + 99) // 100 - 1],
            "max": ordered[-1],
            "first_max_scan": instruction_counts.index(ordered[-1]),
        },
        "counter_basis": "Instructions executed by the local VM after importing the generated SMBP.",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sources", type=Path, help="Folder with radio98.cpp and temporizacao.json")
    parser.add_argument("--repeats", type=int, default=3, help="Compile-time samples")
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    work = ROOT / "output"
    work.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="radio98-benchmark-", dir=work) as temporary:
        result = measure(args.sources.resolve(), Path(temporary) / "build", args.repeats)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
