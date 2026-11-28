"""Measure the interlock and feedback projects against their handwritten IL."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import sys
from xml.etree import ElementTree as ET


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))

from m200.bits import memory_bits_used  # noqa: E402
from m200.check import check_source  # noqa: E402
from m200.cli import report  # noqa: E402
from m200.frontend import compile_source  # noqa: E402
from m200.flow import JUMPS  # noqa: E402
from m200.il import Machine, validate_frames  # noqa: E402
from m200.jsonio import loads  # noqa: E402
from m200.model import CompileError, Program, fail  # noqa: E402
from m200.numeric import Number, memory_words_used  # noqa: E402
from m200.project import load_project, read_template, write_project  # noqa: E402
from m200.subroutine_contexts import static_operand_view  # noqa: E402


TEMPLATE = ROOT / "tests/fixtures/official_tm200ce40t_timer_10ms.smbp"
FIXTURES = {
    "interlock": ("trace.json", "expected.json", "reference.json"),
    "feedback": ("feedback_trace.json", "feedback_expected.json", "feedback_reference.json"),
}
SOURCE_REFERENCE = re.compile(
    r"(?:^|;\s+)([^;|\n]+?\.(?:cpp|cxx|cc|hpp|hxx|hh|h|inl)):([1-9][0-9]*):([0-9]*)(?=\s*(?:;|\||$))",
    re.IGNORECASE,
)


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def editor_structure(path):
    """Count the graph and source coordinates actually serialized in the project."""
    rungs = list(ET.parse(path).iter("RungEntity"))
    elements_per_rung = [
        sum(node.findtext("ElementType") not in ("Line", "VerticalLine")
            for node in rung.findall("LadderElements/LadderEntity"))
        for rung in rungs
    ]
    source_references = [
        set(SOURCE_REFERENCE.findall(rung.findtext("MainComment", ""))) for rung in rungs
    ]
    jumps = sum(
        (instruction.text or "").strip().partition(" ")[0] in JUMPS
        for rung in rungs for instruction in rung.findall("InstructionLines/InstructionLineEntity/InstructionLine")
    )
    return {
        "physical_rungs": len(rungs),
        "logic_elements": sum(elements_per_rung),
        "peak_logic_elements_per_rung": max(elements_per_rung, default=0),
        "jump_instructions": jumps,
        "rungs_with_source_references": sum(bool(locations) for locations in source_references),
        "largest_rung_source_reference_count": max(map(len, source_references), default=0),
    }


def memory_allocation(path, program):
    """Read declared allocation and the highest zero-based address in each bank."""
    software = ET.parse(path).find("SoftwareConfiguration")
    view = static_operand_view(program)
    banks = (
        ("bits", "MemoryBitsMemoryAllocation", memory_bits_used(view)),
        ("words", "MemoryWordsMemoryAllocation", memory_words_used(view)),
    )
    allocation = {}
    for bank, tag, used in banks:
        count = software.findtext(f"{tag}/ForcedCount")
        allocation[bank] = {
            "allocation_mode": software.findtext(f"{tag}/Allocation"),
            "configured_count": int(count) if count is not None else None,
            "highest_referenced_address": max(used, default=None),
        }
    return allocation


def completed_mast_il_bound(machine):
    """Bound decoded instructions in a completed, admitted MAST scan."""
    if machine.program.subroutines or machine.program.communications:
        return None
    rungs = machine.context_decoded[None]
    labels = machine.context_labels[None]
    suffix = [0] * (len(rungs) + 1)
    for index in reversed(range(len(rungs))):
        rung = rungs[index]
        remaining = suffix[index + 1]
        for position in reversed(range(len(rung))):
            op, arg = rung[position]
            if op == "END":
                remaining = 0
            elif op in JUMPS:
                if position != len(rung) - 1:
                    return None
                taken = True if op == "JMP" else None
                if op in ("JMPC", "JMPCN") and len(rung) == 2:
                    load, literal = rung[0]
                    if load in ("LD", "LDN") and literal in ("0", "1"):
                        accumulator = (literal == "1") != (load == "LDN")
                        taken = accumulator == (op == "JMPC")
                if taken is not False:
                    target = labels[arg]
                    if target <= index:
                        return None
                    remaining = suffix[target] if taken else max(remaining, suffix[target])
            # ENDC/ENDCN may stop here. The remaining fallthrough bound is
            # at least zero, so the longer alternative already includes it.
            remaining += 1
        suffix[index] = remaining
    return suffix[0]


def measure(path, frames, expected):
    program = load_project(path)
    if program.tm3dq16t:
        fail(f"{path.name}: expected the onboard TM200CE40T I/O profile")
    if len(frames) != len(expected):
        fail(f"{path.name}: expected one oracle row per scan")
    machine = Machine(program)
    peak = 0
    peak_scan = None
    total = 0
    completed = 0
    for scan, (frame, oracle) in enumerate(zip(frames, expected), 1):
        outputs = machine.step(
            frame.get("inputs", {}), frame.get("dt_ms", 10), frame.get("timer_event")
        )
        completed += int(machine.timer_control.running)
        where = f"{path.name} scan {scan} ({oracle['label']})"
        mask = sum(bit << index for index, bit in enumerate(outputs))
        if mask != oracle["mask"]:
            fail(f"{where}: Q mask expected {oracle['mask']}, got {mask}")
        for address, value in oracle["words"].items():
            word = Number("i16", f"%MW{address}")
            got = machine.read_number(word)
            if value != got:
                fail(f"{where}: {word.code} expected {value}, got {got}")
        count = machine.last_scan_instructions
        total += count
        if peak_scan is None or count > peak:
            peak = count
            peak_scan = {"scan": scan, "label": oracle["label"]}

    resources = report(program)["resources"]
    bound = completed_mast_il_bound(machine)
    return {
        "file": path.name,
        "sha256": digest(path),
        **{key: resources[key] for key in ("rungs", "il_instructions", "memory_bits", "memory_words")},
        "memory_allocation": memory_allocation(path, program),
        "peak_executed_il": peak,
        "first_peak": peak_scan,
        "total_executed_il": total,
        "completed_mast_scan_il": {
            "structural_upper_bound": bound,
            "completed_scans_in_trace": completed,
            "sampled_peak_attains_bound": None if bound is None else completed > 0 and peak == bound,
        },
        "editor_structure": editor_structure(path),
    }


def compare(directory, original_dir, frozen_handwritten_dir=None, *,
            scan_dispatch=False, compact_bits=False, scan_edges=False):
    from m200.ladder_lowering import NATIVE_PHASE_DISPATCH_PROOFS, NATIVE_XOR_TIMER_PROOFS

    directory.mkdir(parents=True, exist_ok=True)
    template = read_template(TEMPLATE)
    cases = {}

    variant_proofs = {}
    for case, (trace_name, expected_name, reference_name) in FIXTURES.items():
        fixture = HERE / case
        source = fixture / f"{case}.cpp"
        trace = fixture / trace_name
        expected_path = fixture / expected_name
        reference = fixture / reference_name
        frames = validate_frames(loads(trace.read_text()))
        expected = loads(expected_path.read_text())
        artifacts = {
            "handwritten": directory / f"{case}-handwritten.smbp",
            "unoptimized": directory / f"{case}-unoptimized.smbp",
            "latest": directory / f"{case}-latest.smbp",
        }
        write_project(Program.from_dict(loads(reference.read_text())), template, artifacts["handwritten"])
        check_source(
            source, frames, template=TEMPLATE, reference=artifacts["handwritten"],
            expect=expected_path, compare_unoptimized=True,
        )
        write_project(compile_source(source, optimize=False), template, artifacts["unoptimized"])
        latest = compile_source(source)
        write_project(latest, template, artifacts["latest"])
        variants = (
            ("scan_dispatch", None, scan_dispatch, NATIVE_PHASE_DISPATCH_PROOFS),
            ("scan_edges", "scan", scan_edges, "native_edge_scan_translation_validation"),
            ("compact_bits", "memory", compact_bits, "native_bit_compaction_translation_validation"),
        )
        native_results = {}
        for mode, preference, enabled, family in variants:
            if not enabled:
                continue
            name = f"{case}-{mode.replace('_', '-')}"
            artifacts[mode] = directory / f"{name}.smbp"
            mapping = {}
            candidate = write_project(latest, template, artifacts[mode],
                                      optimization=preference, source_mapping=mapping,
                                      optimize_scan_dispatch=mode == "scan_dispatch")
            map_path = directory / f"{name}-source-map.json"
            map_path.write_text(json.dumps(mapping, indent=2) + "\n")
            real_proofs = candidate.metadata.get(family, {})
            variant_proofs[f"{case}/{family}"] = real_proofs
            native_results[mode] = {
                "proof_results": real_proofs,
                "source_map": map_path.name,
                "source_map_sha256": digest(map_path),
                "official_validation": "pending",
            }
            if preference == "scan" and NATIVE_XOR_TIMER_PROOFS in candidate.metadata:
                timer_proofs = candidate.metadata[NATIVE_XOR_TIMER_PROOFS]
                variant_proofs[f"{case}/{NATIVE_XOR_TIMER_PROOFS}"] = timer_proofs
                native_results[mode]["timer_proof_results"] = timer_proofs
        if original_dir is not None:
            artifacts["original"] = original_dir / f"{case}.smbp"
        if frozen_handwritten_dir is not None:
            artifacts["frozen_handwritten"] = frozen_handwritten_dir / f"{case}-handwritten.smbp"
        cases[case] = {
            "fixtures_sha256": {path.name: digest(path) for path in (source, reference, trace, expected_path)},
            "literal_scans_verified": len(frames),
            "artifacts": {variant: measure(path, frames, expected) for variant, path in artifacts.items()},
        }
        for mode, qualification in native_results.items():
            cases[case]["artifacts"][mode].update(qualification)

    result = {
        "template_sha256": digest(TEMPLATE),
        "target": "TM200CE40T",
        "executed_il_measured_by": "local IL virtual machine replay of the pinned trace",
        "cases": cases,
    }
    if variant_proofs:
        result["metadata"] = variant_proofs
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="destination for the generated projects and comparison.json")
    parser.add_argument("--original-dir", type=Path, help="directory containing saved feedback.smbp and interlock.smbp")
    parser.add_argument("--frozen-handwritten-dir", type=Path,
                        help="directory containing previously published *-handwritten.smbp files")
    parser.add_argument("--scan-dispatch", action="store_true",
                        help="measure the proof-checked phase dispatch variant")
    parser.add_argument("--compact-bits", action="store_true",
                        help="measure the proof-checked memory variant")
    parser.add_argument("--scan-edges", action="store_true",
                        help="measure the current scan preference with direct input edges")
    args = parser.parse_args()
    try:
        result = compare(args.directory, args.original_dir, args.frozen_handwritten_dir,
                         scan_dispatch=args.scan_dispatch, compact_bits=args.compact_bits, scan_edges=args.scan_edges)
        output = json.dumps(result, indent=2) + "\n"
        (args.directory / "comparison.json").write_text(output)
        print(output, end="")
    except (CompileError, OSError) as error:
        parser.exit(1, f"{error}\n")
