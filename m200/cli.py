import copy
import argparse
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

from . import __version__
from .check import check_recording_failure, check_source
from .frontend import compile_source
from .il import Machine, validate, validate_frames
from .model import CompileError, Program, fail
from .project import SMBP_OPTIMIZATIONS, load_project, read_template, write_project
from .reverse import to_cpp
from .jsonio import loads
from .capabilities import summary as capability_summary, catalogue, lookup
from .numeric import OPS, READS, WRITES, TYPES, memory_words_used
from .bits import memory_bits_used
from .edge_functions import NATIVE_SUBROUTINE_PROOFS, parse as expression_edge
from .communication import KINDS
from .build_output import stage_build
from .timer_lifecycle import first_retained_power_return_scan

ARTIFACTS = {
    "program.m200.json",
    "program.il",
    "program.audit.cpp",
    "program.smbp",
    "report.json",
    "source-map.json",
}


def render_il(program):
    internal_rtc = any(line.startswith("RTC_EXEC ") for rung in program.rungs for line in rung)
    warning = "; INTERNAL IR: RTC_EXEC is not vendor IL; native RTC block binding pending.\n" if internal_rtc else ""
    def rungs_text(rungs):
        return "\n\n".join(
            "; Rung %d\n%s" % (n, "\n".join(r)) for n, r in enumerate(rungs)
        )

    if not program.subroutines:
        return warning + rungs_text(program.rungs) + "\n"
    parts = ["; MASTER\n" + rungs_text(program.rungs)]
    for number, definition in sorted(program.subroutines.items()):
        parts.append(
            "; FREE POU SR%d | Name %s | SectionNumber %d\n%s"
            % (
                number,
                json.dumps(definition.name, ensure_ascii=False),
                definition.section_number,
                rungs_text(definition.rungs),
            )
        )
    return "\n\n".join(parts) + "\n"


def source_map(program):
    def rows(rungs, origins):
        return [
            {"rung": i, "origin": origins[i] if i < len(origins) else {}}
            for i in range(len(rungs))
        ]

    result = {
        "source": program.metadata.get("source"),
        "source_sha256": program.metadata.get("source_sha256"),
        "rungs": rows(program.rungs, program.metadata.get("rung_origins", [])),
        "symbols": program.symbols,
    }
    if program.subroutines:
        result["format"] = "m200-cpp-source-map-v2"
        result["master"] = {"rungs": result.pop("rungs")}
        result["subroutines"] = {
            str(n): {
                "number": n,
                "name": definition.name,
                "section_number": definition.section_number,
                "rungs": rows(definition.rungs, definition.origins),
            }
            for n, definition in sorted(program.subroutines.items())
        }
    return result


def _write_artifact_text(path, text):
    if path.write_text(text, encoding="utf-8") != len(text):
        raise OSError(f"short write for staged artifact {path.name}")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def build_artifacts(program, output, template=None, *, strict=False, smbp_optimization=None):
    if smbp_optimization is not None and template is None:
        fail("--optimize-smbp requires an SMBP template")
    if program.subroutines:
        validate(program)
    if template:
        from .ladder_lowering import NATIVE_LOWERING_PROOFS, prepare_native_program

        template = read_template(template)
        program = prepare_native_program(program, template.root.findtext("ManagementLevel"))
    if strict:
        _require_strict_analysis(program, native=bool(template))
    if template:
        from .source_diagnostics import native_compatibility_diagnostics, native_compile_errors

        errors = list(native_compile_errors(program))
        if errors:
            fail("\n".join(["native project rejected", *map(_format_diagnostic, errors)]))
        compatibility = native_compatibility_diagnostics(program)
    rendered_hashes = {}
    retained_output_entries = []
    with stage_build(output, ARTIFACTS, rendered_hashes=rendered_hashes,
                     retained_output_entries=retained_output_entries) as stage:
        rendered_hashes.update({
            "program.m200.json": _write_artifact_text(
                stage / "program.m200.json", json.dumps(program.as_dict(), indent=2) + "\n"
            ),
            "program.il": _write_artifact_text(stage / "program.il", render_il(program)),
            "program.audit.cpp": _write_artifact_text(stage / "program.audit.cpp", to_cpp(program)),
        })
        mapping = source_map(program)
        result = report(program)
        result["project_generated"] = bool(template)
        if template:
            project_path = stage / "program.smbp"
            mapping["smbp"] = {}
            generated = write_project(
                program, template, project_path, source_mapping=mapping["smbp"], optimization=smbp_optimization,
            )
            if smbp_optimization is not None:
                result["smbp_optimization"] = smbp_optimization
            result["generated_project_resources"] = report(generated)["resources"]
            native_proofs = {family: generated.metadata[family]
                             for family in (*NATIVE_LOWERING_PROOFS, NATIVE_SUBROUTINE_PROOFS)
                             if family in generated.metadata}
            if native_proofs:
                result["metadata"] = {**result["metadata"], **native_proofs}
            if compatibility:
                result["native_compatibility_diagnostics"] = compatibility
            rendered_hashes[project_path.name] = generated.metadata["project_sha256"]
        rendered_hashes["source-map.json"] = _write_artifact_text(
            stage / "source-map.json", json.dumps(mapping, indent=2) + "\n"
        )
        result["artifacts"] = dict(sorted(rendered_hashes.items()))
        if retained_output_entries:
            result["retained_output_entries"] = retained_output_entries
        rendered_hashes["report.json"] = _write_artifact_text(
            stage / "report.json", json.dumps(result, indent=2) + "\n"
        )
    return result


def _compile_candidate(source, template_path):
    template = read_template(template_path) if template_path else None
    program = compile_source(source, tm3dq16t=bool(template and template.tm3dq16t))
    validate(program)
    return program, template


def _source_analysis(program, *, strict, native=False):
    from .source_diagnostics import analyze, native_compile_errors

    analysis = analyze(program, native=native)
    errors = list(native_compile_errors(program)) if native else []
    if errors:
        existing = {(error["code"], frozenset(error["locations"][0].items())) for error in errors}
        analysis["diagnostics"] = errors + [
            diagnostic for diagnostic in analysis["diagnostics"]
            if (diagnostic["code"], frozenset(diagnostic["locations"][0].items())) not in existing
        ]
        return "native_errors_rejected", analysis
    if strict and analysis["coverage"]["status"] != "complete":
        return "analysis_incomplete", analysis
    if strict and analysis["diagnostics"]:
        return "warnings_rejected", analysis
    return "validation_passed", analysis


def _source_location(location):
    if "file" in location and "line" in location:
        address = f"{location['file']}:{location['line']}"
        if "column" in location:
            address += f":{location['column']}"
        return address
    context = f"SR{location['subroutine']} " if "subroutine" in location else ""
    return f"{context}rung {location['rung']} instruction {location['instruction']}"


def _format_diagnostic(diagnostic):
    locations = ", ".join(map(_source_location, diagnostic["locations"]))
    return f"{locations}: {diagnostic['message']} ({diagnostic['rule']})"


def _require_strict_analysis(program, *, native=False):
    status, analysis = _source_analysis(program, strict=True, native=native)
    if status == "validation_passed":
        return
    reasons = ["strict PLC validation rejected the build"]
    if status == "analysis_incomplete":
        reasons.append("PLC analysis incomplete: " + ", ".join(analysis["coverage"]["limits"]))
    reasons.extend(map(_format_diagnostic, analysis["diagnostics"]))
    fail("\n".join(reasons))


def _validate_source(source, template_path, strict, smbp_optimization=None):
    program, template = _compile_candidate(source, template_path)
    if template:
        from .ladder_lowering import prepare_native_program

        program = prepare_native_program(program, template.root.findtext("ManagementLevel"))
    to_cpp(program)
    status, analysis = _source_analysis(program, strict=strict, native=bool(template))
    checks = {"cpp_and_profile": "passed", "il": "passed", "reverse_cpp": "passed"}
    if template and status == "validation_passed":
        with tempfile.TemporaryDirectory(prefix="m200-validate-") as directory:
            write_project(program, template, Path(directory) / "program.smbp", optimization=smbp_optimization)
        checks["smbp"] = "passed"
    elif template:
        checks["smbp"] = {
            "analysis_incomplete": "skipped_due_to_incomplete_analysis",
            "warnings_rejected": "skipped_due_to_warnings",
            "native_errors_rejected": "skipped_due_to_native_errors",
        }[status]
    return {
        "status": status,
        "source": program.metadata["source"],
        "checks": checks,
        **analysis,
    }


def decompile_file(source, output):
    source = Path(source)
    output = Path(output)
    sidecar = (
        Path(str(output) + ".configuration.smbp")
        if source.suffix.lower() == ".smbp"
        else None
    )
    paths = [source.resolve(), output.resolve()] + (
        [sidecar.resolve()] if sidecar else []
    )
    if len(set(paths)) != len(paths):
        fail("decompile input, output and configuration sidecar must be distinct paths")
    destinations = [output] + ([sidecar] if sidecar else [])
    if any(p.exists() or p.is_symlink() for p in destinations):
        fail("decompile output already exists; choose a new output path")
    original = source.read_bytes()
    staging_parent = output.parent
    while not staging_parent.is_dir():
        staging_parent = staging_parent.parent
    # Stage both payloads before creating any destination. Exclusive opens also
    # protect files created by another process between the check and the write.
    with tempfile.TemporaryDirectory(
        prefix=".m200-decompile-", dir=str(staging_parent)
    ) as d:
        stage = Path(d)
        # Parse the same bytes that will be written to the SMBP sidecar.
        snapshot = stage / ("original.smbp" if sidecar else "original.json")
        snapshot.write_bytes(original)
        code = to_cpp(read_program(snapshot)).encode("utf-8")
        (stage / "program.cpp").write_bytes(code)
        output.parent.mkdir(parents=True, exist_ok=True)
        created = []
        try:
            for destination, data in [
                (output, (stage / "program.cpp").read_bytes())
            ] + (
                [(sidecar, snapshot.read_bytes())] if sidecar else []
            ):
                with destination.open("xb") as f:
                    created.append(destination)
                    f.write(data)
        except OSError:
            for p in created:
                p.unlink(missing_ok=True)
            raise


def read_program(path):
    path = Path(path)
    if path.suffix.lower() == ".smbp":
        return load_project(path)
    p = Program.from_dict(loads(path.read_text()))
    validate(p)
    return p


def report(program):
    view = program
    if program.subroutines:
        validate(program)
        view = copy.copy(program)
        view.rungs = program.rungs + [
            rung
            for definition in program.subroutines.values()
            for rung in definition.rungs
        ]
        view.subroutines = {}
    addresses = memory_bits_used(view)
    words = memory_words_used(view)
    functions = []
    for rung in view.rungs:
        for line in rung:
            parts = line.split(maxsplit=1)
            function = expression_edge(parts[0]) if parts else None
            if function is not None:
                functions.append(function)
    result = {
        "tool": "m200-cpp",
        "version": __version__,
        "target": "TM200CE40T",
        "status": "pending_validation",
        "resources": {
            "memory_bits": len(addresses),
            "memory_capacity": 1024,
            "compiler_allocatable_bits": 1024,
            "memory_words": len(words),
            "shared_word_capacity": 8000,
            "compiler_allocatable_words": 8000,
            "required_word_allocation": max(words, default=-1) + 1,
            "timers": len(program.timers),
            "timer_capacity": 255,
            "required_timer_allocation": max(program.timers, default=-1) + 1,
            "timer_native_validation": "expanded mode/base/graph/lifecycle combinations unverified",
            "counters": len(program.counters),
            "required_counter_allocation": max(program.counters, default=-1) + 1,
            "counter_capacity_model": 255,
            "counter_semantics": "local policy; E conflict, input interactions and lifecycle require external confirmation",
            "registers": len(program.registers),
            "register_capacity": 4,
            "required_register_allocation": max(program.registers, default=-1) + 1,
            "register_queue_words": 16 * len(program.registers),
            "register_semantics": "native FIFO/LIFO storage separate from MW; per-call local policy; broader native lifecycle/repeated-call equivalence pending",
            "rtcs": len(program.rtcs),
            "rtc_capacity": 2,
            "schedules": len(program.schedules),
            "schedule_capacity": 16,
            "rtc_native_update_binding": "pending; RTC_EXEC is internal IR only",
            "rtc_calendar_semantics": "unvalidated local policy; native snapshot/set uses documented S/SW objects",
            "communication_blocks": len(program.communications),
            "communication_capacity_per_kind": 32,
            "rising_functions": sum(kind == "RISING" for kind, _ in functions),
            "falling_functions": sum(kind == "FALLING" for kind, _ in functions),
            "expression_function_index_model": "0..254 per kind; native functional-level mapping pending; SMBP expands to private M",
            "rungs": len(view.rungs),
            "il_instructions": sum(map(len, view.rungs)),
        },
        "validation": {
            "official_editor": "pending",
            "physical_plc": "pending",
            "timing_on_hardware": "pending",
        },
        "metadata": program.metadata,
        "communications": {k: v.to_dict() for k, v in program.communications.items()},
        "limitations": [
            "Only the documented boolean, typed-numeric, fixed-array, control-flow, native-counter/Register and statically configured communication C++ subsets are implemented.",
            "Conservative allocation and compiler overhead can still reject a program that has a smaller native implementation.",
            "This invocation does not automatically validate its exact artifacts in the official editor; recorded editor/simulator acceptance is artifact-scoped in docs/validation.",
            "Native timers require official simulation/hardware timing checks.",
            "Integer S17/S18 and modular overflow are modeled locally; unspecified arithmetic results and float SW17 recovery remain gaps, with physical semantics unverified.",
            "Communication endpoints must be configured explicitly; successful local Modbus exchanges do not establish physical PLC compatibility.",
        ],
    }
    if program.tm3dq16t:
        result["hardware"] = {"expansion_slot_1": "TM3DQ16T", "digital_outputs": program.output_count}
    if program.subroutines:
        result["resources"].update(
            master_rungs=len(program.rungs),
            subroutine_definitions=len(program.subroutines),
            subroutine_identity_capacity=64,
        )
        result["execution_contexts"] = {
            "master": {
                "rungs": len(program.rungs),
                "il_instructions": sum(map(len, program.rungs)),
            },
            "subroutines": {
                str(n): {
                    "name": d.name,
                    "section_number": d.section_number,
                    "rungs": len(d.rungs),
                    "il_instructions": sum(map(len, d.rungs)),
                }
                for n, d in sorted(program.subroutines.items())
            },
        }
        result["limitations"].append(
            "Independent native SR contexts share resource state and images; nested SR calls are prohibited. Wider/stateful/control-flow layouts await the batch editor/simulator gate; code-size totals are not scan cost or watchdog proof."
        )
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="C++ / IL / SMBP toolchain for TM200CE40T"
    )
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    c = sub.add_parser("compile")
    c.add_argument("source")
    c.add_argument("-o", "--output", required=True)
    c.add_argument("--template")
    strict_help = "Require complete PLC source analysis with no diagnostics"
    c.add_argument("--strict", action="store_true", help=strict_help)
    v = sub.add_parser("validate", help="Validate source and profile without saving build artifacts")
    v.add_argument("source")
    v.add_argument("--template", help="Also validate an SMBP against this controller profile")
    v.add_argument("--strict", action="store_true", help=strict_help)
    d = sub.add_parser("decompile")
    d.add_argument("project")
    d.add_argument("-o", "--output", required=True)
    s = sub.add_parser("simulate")
    s.add_argument("program")
    s.add_argument("--trace", required=True)
    i = sub.add_parser("inspect")
    i.add_argument("program")
    proof = sub.add_parser("replay-proof", help="Reproduce a compiler proof counterexample in the local VM")
    proof.add_argument("report")
    proof.add_argument("--family", help="Proof family key or slash-separated path from the report metadata")
    proof.add_argument("--index", type=int, default=1, help="One-based counterexample index")
    k = sub.add_parser("check")
    k.add_argument("source")
    k.add_argument("--trace", required=True)
    k.add_argument("--template", help="Export and check a temporary SMBP")
    k.add_argument("--reference", help="Independent SMBP used as the local reference")
    k.add_argument("--expect", help="JSON file with expected outputs and public words at each scan")
    k.add_argument("--modbus-script", help="Replay scripted Modbus replies in the local execution paths")
    k.add_argument("--save-counterexample", metavar="DIR",
                   help="Save a self-contained replay on the first scan failure")
    k.add_argument("--replay-source-root", metavar="DIR",
                   help="Root of project headers archived by --save-counterexample (defaults to the source directory)")
    k.add_argument("--watch-word", action="append", type=int, default=[],
                   metavar="ADDRESS", help="Compare a signed public %%MW word (repeatable)")
    k.add_argument("--compare-unoptimized", action="store_true",
                   help="Also check without optional frontend storage optimizations")
    k.add_argument("--compare-unshared", action="store_true",
                   help="Also check with separate storage for each frontend temporary")
    for command in (c, v, k):
        command.add_argument(
            "--optimize-smbp", choices=SMBP_OPTIMIZATIONS,
            help="Select a proof-checked native optimization preference (requires an SMBP template)",
        )
    caps = sub.add_parser(
        "capabilities",
        help="Source-backed inventory; implementation is a separate subset",
    )
    caps.add_argument("id", nargs="?")
    caps.add_argument("--all", action="store_true")
    sub.add_parser(
        "certify", help="Always refuses: official validation is not available yet"
    )
    args = parser.parse_args(argv)
    try:
        smbp_optimization = getattr(args, "optimize_smbp", None)
        if smbp_optimization is not None and not (args.template or getattr(args, "reference", None)):
            fail("--optimize-smbp requires an SMBP template")
        if args.command == "capabilities":
            data = (
                lookup(args.id)
                if args.id
                else catalogue()
                if args.all
                else capability_summary()
            )
            data["library"] = {
                "status": "limited_subset",
                "complete": False,
                "numeric_types": list(TYPES),
                "numeric_intrinsics": sorted(OPS),
                "numeric_memory_api": sorted(READS | WRITES),
                "indexed_memory_api": [
                    "read_word_indexed",
                    "read_dword_indexed",
                    "read_real_indexed",
                    "write_word_indexed",
                    "write_dword_indexed",
                    "write_real_indexed",
                    "read_m_indexed",
                    "write_m_indexed",
                ],
                "memory_profile_types": ["WordMemory", "BitMemory"],
                "word_bit_api": ["read_word_bit", "write_word_bit"],
                "packed_bit_api": [
                    "read_m_bits_i16",
                    "read_m_bits_i32",
                    "read_input_bits_i16",
                    "read_input_bits_i32",
                    "read_output_bits_i16",
                    "read_output_bits_i32",
                    "write_m_bits_i16",
                    "write_m_bits_i32",
                    "write_output_bits_i16",
                    "write_output_bits_i32",
                    "copy_m_bits",
                ],
                "packed_bit_scope": "MW:X0..15 and M/I0/Q0 byte-aligned regions, length 1..32 within carrier/bank. Typed snapshots preserve aliases, neighbors and same-scan output image. The first-slot TM3DQ16T profile also supports a full 16-bit write to %Q1.0:16. Unequal/overlapping native string assignments remain gated.",
                "array_indices": ["literal", "bool", "i16", "i32"],
                "native_edge_contacts": {
                    "api": ["input_rising", "input_falling", "m_rising", "m_falling"],
                    "il": ["LDR", "LDF", "ANDR", "ANDF", "ORR", "ORF", "XORR", "XORF"],
                    "scope": "Direct embedded I0/M; events sampled per address at scan start, unaffected by repeated/skipped contacts; M writes appear next scan. Explicit STOP/RUN rebases I0 contacts on the first resumed scan, as observed on the official simulator. Cold/warm and physical phases remain pending. Expression functions are modeled separately; raw edge-block XML and R/F parenthesis modifiers remain gaps.",
                },
                "expression_edge_functions": {
                    "api": ["rising(index,bool)", "falling(index,bool)"],
                    "il": ["RISINGn", "FALLINGn"],
                    "scope": "Unique static IDs0..254 per kind; local per-execution histories, conditional/short-circuit/loop calls. SMBP expands to persistent private M and gates, not raw edge-block enums. Phase/startup/repetition and official profile remain unverified; expansion overhead is a compiler limitation.",
                },
                "native_logic_ir": [
                    "STN",
                    "N",
                    "MPS",
                    "MRD",
                    "MPP",
                    "AND(",
                    "OR(",
                    ")",
                    "IN timer (terminal/before load)",
                    "Timer composed input and ST/STN/S/R output",
                ],
                "native_logic_ladder": "Complex native rungs normalize to existing series contacts/coils/Timer blocks with reserved private snapshots. Native MPS11/32 conflict and official validation pending.",
                "indexed_scope": "Contiguous computed arrays and explicit word/bit images; signed MW offsets, sticky S20/reset. Indexed-bit SMBP functional-level mapping, Manual/default ambiguity and official validation remain gated/pending",
                "boolean_api": [
                    "input",
                    "output",
                    "output_state",
                    "read_m",
                    "write_m",
                    "system",
                    "clock_ms",
                    "clear_index_error",
                    "clear_shift_carry",
                    "clear_arithmetic_error",
                ],
                "integer_flags": {
                    "read": "system(17/18)",
                    "reset": ["clear_shift_carry", "clear_arithmetic_error"],
                    "scope": "S17 assigned the last ejected bit on shifts/rotates; S18 sticky signed integer overflow with explicit reset, snapshots and guarded execution. Modular overflow bits beyond G55 ADDword are a local policy. DIV0/SQRTnegative stop local model after S18; float SW17 and unknown-result recovery remain gaps. Official editor/PLC pending.",
                },
                "word_conversions": {
                    "api": [
                        "bcd_to_int",
                        "bcd_to_dint",
                        "int_to_bcd",
                        "dint_to_bcd",
                        "concat_words",
                        "int_to_dint",
                    ],
                    "il": ["BTI", "ITB", "CONCATW", "DWORD"],
                    "scope": "Four/eight unsigned BCD digits in signed carriers; valid conversions preserve S17/S18. Invalid BCD sets S18 and stops local model without inventing a result; recovery remains a gap. CONCATW low-first has official corroboration. DWORD negative sign extension is a local policy still requiring editor/PLC proof. Other operand banks and nested native expressions remain gaps.",
                },
                "stateful_types": [
                    "Ton",
                    "Tof",
                    "Pulse",
                    "Clock",
                    "RisingEdge",
                    "FallingEdge",
                ],
                "timer_properties": {
                    "types": ["Ton", "Tof", "Pulse"],
                    "methods": ["update", "execute", "preset", "value", "done", "set_preset"],
                    "explicit_constructor": "native_index, base_ms, preset_ticks",
                    "mode_constructor": "native_index, base_ms, preset_ticks, retentive, dynamic_preset (literal bool flags)",
                    "scope": "TON/TOF/TP, all five bases, P/V/Q, conditional/repeated update and input-only execute. Retentive TON/TOF plus dynamic TON/TOF/TP serialize by actual project level (retention conservatively >=4.0; dynamic >=12.0). TP retention rejected. Expanded combinations/native graphs/lifecycle are implemented but unvalidated; historical observations remain scoped.",
                    "host_lifecycle": ["stop", "run", "power_off", "warm_restart", "cold_restart"],
                    "lifecycle_scope": "Trace lifecycle events apply to timers and the native input edge baseline on ordinary STOP/RUN. CPU-wide restart state and physical fallback are outside these hooks.",
                },
                "native_counters": {
                    "type": "Counter(native_index,preset)",
                    "methods": [
                        "reset",
                        "set",
                        "count_up",
                        "count_down",
                        "update",
                        "preset",
                        "value",
                        "done",
                        "empty",
                        "full",
                        "set_preset",
                    ],
                    "scope": "Native %C configuration/IL/SDK/reverse; IDs0..254, preset0..9999; explicit allocation extent. Pure raw Counter branch/output graphs reconcile by ports and exact ordered Boolean proof, including configured communication BOOL status contacts; comparisons/index effects remain gated. Export normalizes to separate rungs. Local per-instruction state model, E conflict, lifecycle and official profile/editor/hardware remain unverified.",
                },
                "communication_types": list(KINDS),
                "modbus_client_function_codes": [1, 2, 3, 4, 5, 6, 15, 16, 23],
                "modbus_xml_scope": "READ_VAR/WRITE_VAR word profiles and proved port enums only; unknown XML variants fail explicitly",
                "note": "Inventory stages are deliberately unpromoted documentary records. This library list names the locally implemented subset; editor and physical validation are pending.",
            }
            print(json.dumps(data, indent=2))
            return 0
        if args.command == "certify":
            fail(
                "official editor/PLC validation is pending; certification is unavailable"
            )
        if args.command == "compile":
            program, template = _compile_candidate(args.source, args.template)
            result = build_artifacts(program, args.output, template, strict=args.strict,
                                     smbp_optimization=smbp_optimization)
            try:
                print(json.dumps(result, indent=2), flush=True)
            except BrokenPipeError:
                # Discard buffered JSON during interpreter shutdown. The build
                # is already active, even if its streaming report was lost.
                sink = os.open(os.devnull, os.O_WRONLY)
                try:
                    os.dup2(sink, sys.stdout.fileno())
                finally:
                    os.close(sink)
                fail(f"Build is active at {args.output}. The output pipe closed before the report could be written")
            if sys.stderr is not None and result.get("retained_output_entries"):
                try:
                    error_fd = sys.stderr.fileno()
                except (AttributeError, OSError, ValueError):
                    error_fd = None
                for entry in result["retained_output_entries"]:
                    message = f"M200-W: Entry retained after an interrupted publication at {entry}\n"
                    try:
                        if error_fd is None:
                            sys.stderr.write(message)
                            sys.stderr.flush()
                        else:
                            # Avoid leaving buffered text to flush after a broken pipe.
                            os.write(error_fd, message.encode(sys.stderr.encoding or "utf-8", "backslashreplace"))
                    except (OSError, ValueError):
                        # The same recovery path is available in the report.
                        break
            return 0
        if args.command == "validate":
            result = _validate_source(args.source, args.template, args.strict, smbp_optimization)
            print(json.dumps(result, indent=2))
            return int(result["status"] != "validation_passed")
        if args.command == "decompile":
            decompile_file(args.project, args.output)
            print(
                "C++ reconstructed from actual IL; official validation pending."
            )
            return 0
        if args.command == "replay-proof":
            from .proof_replay import replay_proof

            report_data = loads(Path(args.report).read_text())
            result = replay_proof(report_data, family=args.family, index=args.index)
            print(json.dumps(result, indent=2))
            return int(result["status"] != "counterexample_reproduced")
        if args.command == "inspect":
            print(json.dumps(report(read_program(args.program)), indent=2))
            return 0
        frames = validate_frames(loads(Path(args.trace).read_text()))
        if args.command == "simulate":
            machine = Machine(read_program(args.program), warm_start_model=bool(first_retained_power_return_scan(frames)))
            print(
                json.dumps(
                    [
                        machine.step(f.get("inputs", {}), f.get("dt_ms", 10), f.get("timer_event"))
                        for f in frames
                    ]
                )
            )
            return 0
        options = {
            "template": args.template, "reference": args.reference, "expect": args.expect,
            "watch_words": args.watch_word, "compare_unoptimized": args.compare_unoptimized,
            "compare_unshared": args.compare_unshared,
            "modbus_script": args.modbus_script,
            "smbp_optimization": smbp_optimization,
        }
        if args.save_counterexample is None:
            if args.replay_source_root is not None:
                fail("--replay-source-root requires --save-counterexample")
            result = check_source(args.source, frames, **options)
        else:
            result = check_recording_failure(args.source, frames, args.save_counterexample,
                                             source_root=args.replay_source_root, **options)
        print(json.dumps(result, indent=2))
        return 0
    except (CompileError, OSError, ValueError, KeyError) as exc:
        print(
            str(exc) if isinstance(exc, CompileError) else "M200-E: " + str(exc),
            file=sys.stderr,
        )
        return 1
