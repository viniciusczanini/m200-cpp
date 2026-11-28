"""Lower actual native IL into existing series Ladder rungs with private bits."""

import copy
import hashlib
import json
import re
from collections import deque
from dataclasses import fields as program_fields, replace

from .flow import JUMPS, ENDS, split_label, destinations
from .levels import FUNCTIONAL_LEVELS
from .sequences import INTERNAL_PINS as SEQUENCE_PINS, PINS as SEQUENCE_INPUTS, identity as sequence_identity
from .sequence_graph import is_block as sequence_block, parse_block as sequence_graph_parse
from .register_graph import parse_block as register_graph_parse
from .lower import Lowerer
from .native_logic import decode, STORES, OPEN, timer_index
from .numeric import (
    WORD_SIGN_COMPARISON, is_operation, is_serial_output_timer_move, is_serial_packed_clear,
    is_serial_timer_value_move, is_serial_word_increment, memory_words_used,
)
from .indexed import has_indexed, has_indexed_bits
from .model import CompileError, fail, merge_rung_origins
from .bits import STRING as BIT_STRING, memory_bits_used
from .edges import OPS as EDGE_OPS, BASE as EDGE_BASE, SERIES, LOADS, sampled_memory
from .edge_functions import NATIVE_EDGE_PROOFS, parse as expression_edge
from .boolean_banks import config as boolean_config
from .boolean_graph import expression_series, or_mask, or_reset, parallel_coils, parallel_word, serial_bool_word, xor_series
from .counter_xml import simple as simple_counter
from .timer_xml import XOR_TIMER_LEVEL, simple as simple_timer, xor_timer_shape
from .subroutine_contexts import call_target, decoded_rung, static_operand_view
from .series_proof import accept_rewrite, parse_fragment, prove_series


ONE_BIT_WORD_COPY = re.compile(r"\[\s*(%MW[0-9]+)\s*:=\s*(%M[0-9]+):1\s*\]")
PARTIAL_INPUT_WORD_COPY = re.compile(r"\[\s*(%MW[0-9]+)\s*:=\s*%I0\.(0|8|16):([1-9]|1[0-5])\s*\]")
INPUT_DWORD_COPY = re.compile(r"\[\s*(%MD[0-9]+)\s*:=\s*%I0\.(0|8|16):([1-9]|1[0-9]|2[0-4])\s*\]")
WORD_SIGN_CONTEXT_RUNGS = 8
NATIVE_COMPARISON_PROOFS = "native_comparison_contact_translation_validation"
NATIVE_PHASE_DISPATCH_PROOFS = "native_phase_dispatch_translation_validation"
NATIVE_XOR_TIMER_PROOFS = "native_xor_timer_translation_validation"
NATIVE_LOWERING_PROOFS = (
    NATIVE_EDGE_PROOFS, NATIVE_COMPARISON_PROOFS, NATIVE_PHASE_DISPATCH_PROOFS, NATIVE_XOR_TIMER_PROOFS,
    "native_bit_compaction_translation_validation",
    "native_word_compaction_translation_validation",
    "native_edge_scan_translation_validation",
    "one_bit_word_native_lowering_validation",
    "two_input_word_native_lowering_validation",
    "partial_input_word_native_lowering_validation",
    "native_negated_contact_translation_validation",
)
COMPARISON_CONTACT_ACTIONS = {
    "AND": ("LD", "ST"),
    "ANDN": ("LD", "R"),
    "OR": ("LDN", "S"),
    "ORN": ("LDN", "STN"),
}


def _partial_input_copy(operation):
    return PARTIAL_INPUT_WORD_COPY.fullmatch(operation) or INPUT_DWORD_COPY.fullmatch(operation)


def _whole_word_sign_rung(body, signed_contacts):
    """Keep the full-word read before the sign bit in a single series rung."""
    candidate = []
    for index, line in enumerate(body):
        if index in signed_contacts:
            opcode, word = signed_contacts[index]
            candidate.append(f"{opcode.removesuffix('N')} [{word}={word}]")
            candidate.append(f"{'ANDN' if opcode.endswith('N') else 'AND'} {word}:X15")
        else:
            candidate.append(line)

    terminal = candidate[-1]
    numeric = is_operation(terminal)
    if not (terminal.partition(" ")[0] in STORES or numeric):
        return None
    contacts = [line.split(maxsplit=1) for line in candidate[:-1]]
    if not all(len(parts) == 2 and parts[0] in SERIES for parts in contacts):
        return None
    width = sum(2 if operand.startswith("[") else 1 for _, operand in contacts)
    if width > (9 if numeric else 10):
        return None
    return candidate


def _whole_word_sign_origin(origin, rung, signed_contacts, label):
    locations = origin.get("instruction_origins")
    if not isinstance(locations, (list, tuple)):
        return origin
    primary = {key: value for key, value in origin.items() if key != "instruction_origins"}
    expanded = []
    for index in range(len(rung)):
        location = locations[index] if index < len(locations) else primary
        expanded.append(location)
        if index - int(label is not None) in signed_contacts:
            expanded.append(location)
    return {**primary, "instruction_origins": expanded}


def lower_proved_word_sign_contacts(program, level_token):
    """Use the qualified native WORD sign contact when it preserves read faults."""
    if (level_token != "FunctLevelMan21_0" or not boolean_config(program).input_image_stable
            or program.subroutines or program.communications or program.drums
            or program.schedules or program.rtcs):
        return program

    rungs = []
    checks = {}
    whole_word_checks = {}
    recorded_origins = program.metadata.get("rung_origins")
    origins = list(recorded_origins or ())
    preceding = deque(maxlen=WORD_SIGN_CONTEXT_RUNGS)
    for index, raw in enumerate(program.rungs):
        label, body = split_label(raw)
        if label is not None:
            preceding.clear()
        candidate = []
        matches = 0
        signed_contacts = {}
        for position, line in enumerate(body):
            if "<" in line:
                parts = line.split(maxsplit=1)
                if len(parts) == 2 and (match := WORD_SIGN_COMPARISON.fullmatch(parts[1])):
                    matches += 1
                    if parts[0] in ("LD", "LDN", "AND", "ANDN"):
                        signed_contacts[position] = (parts[0], match[1])
                        line = f"{parts[0]} {match[1]}:X15"
            candidate.append(line)
        if matches and len(signed_contacts) == matches:
            # An opaque rung can change the entry image or fail before this
            # suffix. It stays in place. Prove the suffix from an arbitrary
            # image after it, without assuming any of its effects.
            context = []
            for prior in reversed(preceding):
                try:
                    parse_fragment([prior], ())
                except CompileError:
                    break
                context.append(prior)
            context.reverse()
            original = [*context, body]
            alternative = [*context, candidate]
            if accept_rewrite(checks, prove_series(original, alternative), original, alternative):
                raw = [raw[0], *candidate] if label is not None else candidate
                matches = 0
            elif guarded := _whole_word_sign_rung(body, signed_contacts):
                proof = prove_series([body], [guarded])
                if accept_rewrite(whole_word_checks, proof, [body], [guarded]):
                    if index < len(origins):
                        origins[index] = _whole_word_sign_origin(origins[index], raw, signed_contacts, label)
                    raw = [raw[0], *guarded] if label is not None else guarded
                    matches = 0
        rungs.append(raw)
        if matches:
            # A remaining native sign comparison can disagree with the proof
            # model. Do not use its postconditions in a later candidate.
            preceding.clear()
            continue
        # A label can be entered from elsewhere in the scan. Prefix execution
        # from that point is sufficient, with an otherwise arbitrary image.
        preceding.append(raw[1:] if label is not None else raw)

    if not checks:
        return program
    metadata = {**program.metadata, "native_word_sign_translation_validation": checks}
    if whole_word_checks:
        metadata["native_word_sign_full_read_translation_validation"] = whole_word_checks
    if recorded_origins is not None:
        metadata["rung_origins"] = origins
    return replace(program, rungs=rungs, metadata=metadata)


def _parallel_coil_origins(first, second, guard_count, *, stacked):
    sources = [(0, index) for index in range(guard_count)]
    if stacked:
        sources.extend(((0, guard_count - 1), (0, guard_count), (1, guard_count - 1), (1, guard_count)))
    else:
        sources.extend(((0, guard_count), (1, guard_count)))
    return merge_rung_origins(first, second, sources)


def lower_proved_parallel_coils(program, level_token):
    if (level_token != "FunctLevelMan21_0" or not boolean_config(program).input_image_stable
            or program.subroutines or program.communications or program.drums
            or program.schedules or program.rtcs):
        return program
    recorded = program.metadata.get("rung_origins") or ()
    emitted, combined_origins, checks = [], [], {}
    index = 0
    while index < len(program.rungs):
        row = program.rungs[index]
        location = recorded[index] if index < len(recorded) else {}
        if len(row) == 4 and index + 1 < len(program.rungs):
            next_row = program.rungs[index + 1]
            if row[:-1] == next_row[:-1]:
                candidate = [*row, next_row[-1]]
                stacked = not parallel_coils(candidate)
                if stacked:
                    candidate = [*row[:-1], "MPS", row[-1], "MPP", next_row[-1]]
                if parallel_coils(candidate):
                    next_location = recorded[index + 1] if index + 1 < len(recorded) else {}
                    merged_origin = _parallel_coil_origins(location, next_location, len(row) - 1, stacked=stacked)
                    if merged_origin is not None:
                        original = [row, next_row]
                        proof = prove_series(original, [candidate])
                        if accept_rewrite(checks, proof, original, [candidate]):
                            row, location = candidate, merged_origin
                            index += 1
        emitted.append(row)
        combined_origins.append(location)
        index += 1
    if not checks:
        return program
    metadata = {**program.metadata, "native_parallel_coil_translation_validation": checks}
    if recorded and len(emitted) != len(program.rungs):
        metadata["rung_origins"] = combined_origins
    return replace(program, rungs=emitted, metadata=metadata)


def _jump_origin(origin, position, count):
    locations = origin.get("instruction_origins")
    location = locations[position] if locations else origin
    source = {key: location[key] for key in ("file", "line", "column", "generated") if key in location}
    return {**source, "instruction_origins": [source] * count}


def _phase_dispatch_candidate(program, original, labels):
    first, second, join = original
    a, b = parallel_word(first), parallel_word(second)
    if (not a or not b or a[1] != b[1] or int(a[2]) == int(b[2])
            or a.groups()[-2:] != b.groups()[-2:]):
        return None
    destination = a.groups()[-2]
    # The cases cannot overwrite their own dispatch word. Existing entries
    # into the continuation must also retain their original label.
    if destination == a[1] or split_label(join)[0] is not None or not simple_timer(join):
        return None
    timer = timer_index(join[0].split()[1])
    configuration = program.timers[timer]
    if configuration.kind != "TON" or configuration.retentive or configuration.dynamic_preset:
        return None
    first_case, finish = labels
    return timer, [
        [first[0], f"JMPC {first_case}"],
        second,
        ["LD 1", f"JMPC {finish}"],
        [f"{first_case}:", f"LD [{a[1]}<>{a[2]}]", f"JMPC {finish}"],
        first,
        [f"{finish}:", *join],
    ]


def lower_proved_phase_dispatch(program, level_token):
    """Build an opt-in scan-speed candidate with the original TON at its join."""
    from .il import MAX_TASK_INSTRUCTIONS

    if (level_token != "FunctLevelMan21_0" or not boolean_config(program).input_image_stable
            or program.subroutines or program.communications or program.drums
            or program.schedules or program.rtcs or has_indexed(program)):
        return program

    origins = program.metadata.get("rung_origins")
    if origins is None:
        origins = [{} for _ in program.rungs]
    existing = destinations(program)
    available = [f"%L{index}" for index in range(64) if f"%L{index}" not in existing]
    remaining = MAX_TASK_INSTRUCTIONS - sum(map(len, program.rungs))
    rungs, locations, checks = [], [], {}
    index = 0
    while index < len(program.rungs):
        original = program.rungs[index:index + 3]
        trial = (_phase_dispatch_candidate(program, original, available[:2])
                 if len(original) == 3 and len(available) >= 2 else None)
        if trial is not None:
            timer, candidate = trial
            increase = sum(map(len, candidate)) - sum(map(len, original))
            scope = {"forward_jumps": True, "ton_indices": [timer]}
            if increase <= remaining and accept_rewrite(checks, prove_series(original, candidate, **scope),
                                                        original, candidate, **scope):
                first_origin, second_origin, join_origin = origins[index:index + 3]
                if lead := join_origin.get("instruction_origins"):
                    join_origin = {**join_origin, "instruction_origins": [lead[0], *lead]}
                locations.extend([
                    _jump_origin(first_origin, 0, 2), second_origin,
                    _jump_origin(second_origin, -1, 2),
                    _jump_origin(first_origin, 0, 3), first_origin, join_origin,
                ])
                rungs.extend(candidate)
                remaining -= increase
                del available[:2]
                index += 3
                continue
        rungs.append(original[0])
        locations.append(origins[index])
        index += 1

    if not checks:
        return program
    metadata = {**program.metadata, NATIVE_PHASE_DISPATCH_PROOFS: checks}
    if checks.get("proved"):
        metadata["rung_origins"] = locations
    return replace(program, rungs=rungs, metadata=metadata)


def prepare_native_program(program, level_token):
    program = lower_proved_word_sign_contacts(program, level_token)
    return lower_proved_parallel_coils(program, level_token)


def supports_inline_operations(level_token):
    # An inline Operation is serialized as a Comparison element. The editor
    # checks the comparison-block level even for an assignment.
    return FUNCTIONAL_LEVELS.get(level_token, (0, 0)) >= (6, 0)


def lower_legacy_inline_operations(program, level_token):
    if supports_inline_operations(level_token):
        return program

    rungs, origins = [], []
    locations = program.metadata.get("rung_origins")
    stable_inputs = boolean_config(program).input_image_stable
    changed = False
    for index, raw in enumerate(program.rungs):
        label, body = split_label(raw)
        primary = locations[index] if locations is not None else {}
        timer_value_moves = is_serial_timer_value_move(body)
        output_timer_moves = is_serial_output_timer_move(body)
        if timer_value_moves or output_timer_moves:
            unfolded = [["LD 1", line.removeprefix("OPER ")] for line in body[1:]]
        elif is_serial_word_increment(body) or is_serial_packed_clear(body):
            unfolded = [[*body[:-2], line.removeprefix("OPER ")] for line in body[-2:]]
        elif selector := serial_bool_word(body):
            unfolded = [[body[0], body[1][5:]], ["LDN " + selector[1], body[-1]]]
        else:
            rungs.append(raw)
            origins.append(primary)
            continue

        if (not timer_value_moves and not stable_inputs
                or prove_series([body], unfolded).status != "proved"):
            fail("cannot lower inline operations for the selected functional level without changing scan behavior")
        if label is not None:
            unfolded[0].insert(0, label + ":")
        rungs.extend(unfolded)
        if output_timer_moves and "instruction_origins" in primary:
            output_origin = primary["instruction_origins"][1]
            output_locations = primary.get("coalesced_origins", [])[:-3]
            if len(output_locations) > 1:
                output_origin = {**output_origin, "coalesced_origins": output_locations}
            origins.extend([output_origin, *primary["instruction_origins"][-3:]])
        elif timer_value_moves and "instruction_origins" in primary:
            origins.extend(primary["instruction_origins"][-3:])
        else:
            primary = {key: value for key, value in primary.items() if key != "instruction_origins"}
            origins.extend([primary] * len(unfolded))
        changed = True

    if not changed:
        return program
    metadata = dict(program.metadata)
    if locations is not None:
        metadata["rung_origins"] = origins
    return replace(program, rungs=rungs, metadata=metadata)


def _direct_local_return(instructions):
    """Match the existing native End/EndCn series graph, within one SR.

    Literal predicates still need a materialized contact for conditional END.
    Master END has a different exit-lowering contract and never uses this path.
    """
    if instructions == [("END", "")]:
        return True
    if not instructions or instructions[-1][0] not in ("ENDC", "ENDCN"):
        return False
    contacts = instructions[:-1]
    if not contacts:
        return False
    width = 0
    for index, (op, arg) in enumerate(contacts):
        allowed = ("LD", "LDN", "LDR", "LDF") if index == 0 else (
            "AND", "ANDN", "ANDR", "ANDF"
        )
        if op not in allowed or arg in ("0", "1"):
            return False
        if arg.startswith("[") and op not in ("LD", "AND"):
            return False
        width += 2 if arg.startswith("[") else 1
    return width <= 10


def needed(program, *, _local_return=False):
    for raw in program.rungs:
        label, rung = split_label(raw)
        if any(_partial_input_copy(line.removeprefix("OPER ")) for line in rung):
            return True
        if xor_series(raw) or or_mask(raw) or (
            not _local_return and (parallel_word(raw) or parallel_coils(raw) or serial_bool_word(raw)
                                   or or_reset(raw))
        ):
            continue
        if boolean_config(program).native_expression_edges and expression_series(raw) is not None:
            continue
        if call_target(rung) is not None:
            if (
                label is None
                and len(rung) == 2
                and (
                    rung[0] == "LD %I0.0"
                    or re.fullmatch(r"LD %M(?:0|[1-9][0-9]*)", rung[0])
                )
            ):
                continue
            return True
        if sequence_block(rung):
            try:
                sequence_graph_parse(rung)
                continue
            except ValueError:
                return True
        if rung[0].startswith("BLK "):
            if re.fullmatch(r"BLK %R[0-9]+", rung[0]):
                try:
                    register_graph_parse(rung)
                    continue
                except ValueError:
                    return True
            if rung[0].startswith("BLK %TM"):
                if simple_timer(rung):
                    continue
                return True
            if rung[0].startswith("BLK %C"):
                if simple_counter(rung):
                    continue
                return True
            if rung[0].split(maxsplit=1)[1] in program.communications:
                continue
            input_parts = rung[1].split(maxsplit=1) if len(rung) > 1 else []
            negated_comparison = (
                len(input_parts) == 2
                and input_parts[0] == "LDN"
                and input_parts[1].startswith("[")
            )
            if (
                len(rung) == 7
                and rung[5].startswith("ST ")
                and not negated_comparison
                and not any(
                    line.split(maxsplit=1)[0] in EDGE_OPS
                    or expression_edge(line.split(maxsplit=1)[0]) is not None
                    for line in rung
                )
            ):
                continue
            return True
        instructions = decode(rung)
        if _local_return and _direct_local_return(instructions):
            continue
        if not _local_return and (
            is_serial_word_increment(rung) or is_serial_timer_value_move(rung) or is_serial_packed_clear(rung)
            or is_serial_output_timer_move(rung)
        ):
            continue
        if any(op == "NUM" and ONE_BIT_WORD_COPY.fullmatch(arg) for op, arg in instructions):
            return True
        if any(
            op in ("R", "S", "CU", "CD") and arg.startswith("%C") and "." not in arg
            for op, arg in instructions
        ):
            return True
        if any(
            op in ("LDN", "ANDN") and arg.startswith("[") for op, arg in instructions
        ):
            return True
        if any(
            op not in (*SERIES, "ST", "STN", "S", "R", "NUM", "JMPC")
            or (op == "STN" and (_local_return or not re.fullmatch(r"%(?:M[0-9]+|Q[01]\.[0-9]+)", arg)))
            or (i and op in LOADS)
            or (i < len(instructions) - 1 and op in (*STORES, "NUM"))
            for i, (op, arg) in enumerate(instructions)
        ):
            return True
        # A native IL predicate may be wider than one eleven-column Ladder
        # row. Materialize its accumulator rather than rejecting the algorithm
        # or drawing overlapping contacts/actions.
        width = sum(2 if arg.startswith("[") else 1
                    for op, arg in instructions[:-1] if op in SERIES)
        if width > (9 if instructions[-1][0] == "NUM" else 10):
            return True
    return False


def _defines_xor_scratch_on_entry(rungs, scratch):
    # Inspect packed as well as scalar references. A packed destination is
    # not enough to establish a direct definition on each successful path.
    cell = int(scratch[2:])
    direct = re.compile(rf"{scratch}\b")
    for rung in rungs:
        for index, line in enumerate(rung):
            packed = any(match[1] == "M" and int(match[2]) <= cell < int(match[2]) + int(match[3])
                         for match in BIT_STRING.finditer(line))
            if direct.search(line) or packed:
                return not rung[0].startswith("BLK ") and index == len(rung) - 1 and line == "ST " + scratch
    return False


def lower_proved_xor_timer(program, level_token, *, owned_bits=()):
    """Fold a compiler-owned XOR latch into a qualified static TON pin."""
    cfg = boolean_config(program)
    if (level_token != XOR_TIMER_LEVEL or not owned_bits or not cfg.input_image_stable
            or cfg.word_objects or cfg.native_expression_edges or program.tm3dq16t
            or any((program.subroutines, program.communications, program.counters, program.registers,
                    program.shift_bit_registers, program.step_counters, program.drums, program.rtcs,
                    program.schedules)) or has_indexed(program)):
        return program
    rungs = program.rungs
    # Every new MAST scan starts at rung 0 and reaches each ordinary rung
    # in order unless a read fault aborts the scan. Exclude other entries.
    if any(line.split(maxsplit=1)[0] in (*JUMPS, *ENDS) for rung in rungs for line in rung):
        return program
    sampled = sampled_memory(rungs)
    origins = program.metadata.get("rung_origins")
    checks = {}
    for index, (guard, timer) in enumerate(zip(rungs, rungs[1:])):
        if len(guard) != 3 or len(timer) != 7 or not guard[-1].startswith("ST %M"):
            continue
        scratch = guard[-1][3:]
        candidate = [timer[0], *guard[:2], *timer[2:]]
        shape = xor_timer_shape(candidate, program.timers, level_token)
        if shape is None:
            continue
        identity, left, right, output = shape
        if (output != scratch or timer[1] != "LD " + scratch or scratch in (left, right)
                or int(scratch[2:]) not in owned_bits or scratch in sampled
                or not _defines_xor_scratch_on_entry(rungs[:index], scratch)):
            continue
        merged = None
        if origins is not None:
            guard_origin, timer_origin = origins[index:index + 2]
            merged = merge_rung_origins(
                timer_origin, guard_origin, ((0, 0), (1, 0), (1, 1), *((0, i) for i in range(2, 7))),
            )
            if merged is None:
                continue
        # Observe the scratch used by the unchanged continuation after a
        # successful TON. On abort it is private, and the next MAST always
        # defines it before a read. The observer belongs only to the proof.
        observer = ["LD " + scratch, "ST %Q0.0"]
        before, after = [guard, timer, observer], [candidate, observer]
        scope = {"ton_indices": [identity], "private_bits": [scratch], "dead_bits": [scratch]}
        if not accept_rewrite(checks, prove_series(before, after, **scope), before, after, **scope):
            continue
        checks["rungs_removed"] = 1
        checks["instructions_removed"] = len(guard) + len(timer) - len(candidate)
        metadata = {**program.metadata, NATIVE_XOR_TIMER_PROOFS: checks}
        if origins is not None:
            metadata["rung_origins"] = [*origins[:index], merged, *origins[index + 2:]]
        return replace(program, rungs=[*rungs[:index], candidate, *rungs[index + 2:]], metadata=metadata)
    return replace(program, metadata={**program.metadata, NATIVE_XOR_TIMER_PROOFS: checks}) if checks else program


def _expanded_rung_origin(origin):
    instructions = origin.get("instruction_origins")
    if instructions is None:
        return origin
    # The allocator can combine or remove the scalar rungs emitted from a
    # source instruction. Keep their original source locations at rung scope.
    primary = {key: value for key, value in origin.items()
               if key not in ("instruction_origins", "coalesced_origins")}
    locations = []
    for source in (*origin.get("coalesced_origins", ()), primary, *instructions):
        if source and source not in locations:
            locations.append(source)
        if len(locations) == 16:
            break
    if len(locations) >= 2:
        return {**primary, "coalesced_origins": locations}
    return primary


def normalize(
    program, *, _local_return=False, _reserved=None, _reserved_labels=(),
    _contexts_done=False,
):
    from .il import validate, _validate_flat

    def validate_current(value):
        if _local_return:
            _validate_flat(value, require_resource_use=False)
        else:
            validate(value)

    validate_current(program)
    if not _contexts_done:
        from .source_diagnostics import native_indexed_packed_dwords

        if error := next(native_indexed_packed_dwords(program), None):
            fail(error["message"])
    if program.subroutines and not _contexts_done:
        from .subroutine_lowering import normalize_contexts

        return normalize_contexts(program, normalize)
    original_rungs = program.rungs
    # LDN/ANDN digit operands are valid in the local IR, but the installed
    # editor accepts native SHORT/OPEN only with positive LD/AND opcodes.
    canonical = []
    for rung in program.rungs:
        lines = []
        for line in rung:
            parts = line.split()
            if (
                len(parts) == 2
                and parts[0] in ("LDN", "ANDN")
                and parts[1] in ("0", "1")
            ):
                parts = [parts[0][:-1], "1" if parts[1] == "0" else "0"]
            lines.append(" ".join(parts))
        canonical.append(lines)
    if canonical != program.rungs:
        program = copy.deepcopy(program)
        program.rungs = canonical
    if not needed(program, _local_return=_local_return):
        return program
    if has_indexed_bits(program):
        fail("indexed-bit normalization bounds/profile are unverified")
    resources = static_operand_view(program)
    bits = memory_bits_used(resources)
    words = memory_words_used(resources)
    if _reserved is not None:
        bits = bits | set(_reserved[0])
        words = words | set(_reserved[1])
    context_materialize_constants = (
        bool(program.subroutines) or boolean_config(program).native_expression_edges
    )
    lower = Lowerer(
        bits,
        words,
        # Ordinary SR rungs support the same SHORT/OPEN contacts as Master.
        # Lowerer.rung still materializes literals for BLK/ENDC/ENDCN; SR call
        # predicates retain the existing Master materialization policy.
        materialize_constants=context_materialize_constants,
    )
    used_labels = set(destinations(program))
    used_labels.update(_reserved_labels)
    if program.subroutines:
        from .subroutine_contexts import context_views

        for _, view in context_views(program):
            used_labels.update(destinations(view))
    free_labels = iter(f"%L{i}" for i in range(64) if f"%L{i}" not in used_labels)

    def new_guard_label(purpose="safe comparison evaluation"):
        result = next(free_labels, None)
        if result is None:
            fail(
                f"normalization needs a spare label for {purpose}; compiler overhead limitation"
            )
        return result

    # Rebuilding rungs must preserve every typed resource/configuration image,
    # including constants and families added by other compiler providers.
    for field in program_fields(program):
        if field.name not in {"rungs", "symbols", "metadata", "subroutines"}:
            setattr(lower.program, field.name, copy.deepcopy(getattr(program, field.name)))
    lower.program.metadata = copy.deepcopy(program.metadata)
    lower.program.subroutines = copy.deepcopy(program.subroutines)
    acc = lower.bit("native_accumulator")
    expression_states = {}
    resets = []
    exit_label = None
    exit_count = 0
    one_bit_word_checks = {}
    two_input_word_checks = {}
    partial_input_word_checks = {}
    input_image = None
    input_dword = None
    input_image_width = 32 if any(
        (match := INPUT_DWORD_COPY.fullmatch(" ".join(line.split()).removeprefix("OPER ")))
        and int(match[3]) > 16
        for rung in program.rungs for line in rung
    ) else 16
    negated_contact_checks = {}
    expression_edge_checks = {}
    comparison_contact_checks = {}

    def expression_state(op):
        if op not in expression_states:
            kind, index = expression_edge(op)
            # Machine Expert Basic rejected the longer expression-history
            # symbol during compilation, even though the project opened.
            expression_states[op] = lower.bit(
                f"edge_prev_{kind[0].lower()}{index}", persistent=True
            )
            resets.append(["LD %S13", "R " + expression_states[op]])
        return expression_states[op]

    def compact_expression_rungs(rung):
        if (
            boolean_config(program).native_expression_edges
            or len(rung) != 3
            or rung[0].split(maxsplit=1)[0] not in LOADS
            or rung[0].startswith("LDN [")
            or expression_edge(rung[1]) is None
            # The compact form moves the coil before the history update.
            # A provider's coil can fail even after its predicate is known.
            or not re.fullmatch(r"(?:ST|S|R) %(?:M[0-9]+|Q[01]\.[0-9]+)", rung[2])
        ):
            return None
        state = expression_state(rung[1])
        rising = rung[1].startswith("RISING")
        candidate = [
            [rung[0], "ST " + acc],
            ["LD " + (acc if rising else state), "ANDN " + (state if rising else acc), rung[2]],
            ["LD " + acc, "ST " + state],
        ]
        scope = {
            "expression_state": (rung[1], state),
            "private_bits": [acc, state], "dead_bits": [acc], "known_bits": [state],
        }
        # The state is initialized by the shared RUN reset and can otherwise
        # be either defined value at this execution, including inside an SR.
        original = [rung]
        proof = prove_series(original, candidate, **scope)
        if accept_rewrite(expression_edge_checks, proof, original, candidate, **scope):
            return candidate
        return None

    for index, raw in enumerate(program.rungs):
        label, rung = split_label(raw)
        rung = [" ".join(line.split()) for line in rung]
        # Decomposing LD 0/1; ENDC(N) into an accumulator copy is insufficient:
        # copy fusion can forward that digit back into the native return. Use
        # real constant contacts throughout a return-bearing source rung, while
        # keeping ordinary SR SHORT/OPEN rungs on their existing compact path.
        lower.materialize_constants = context_materialize_constants or (
            _local_return
            and any(line.split(maxsplit=1)[0] in ENDS for line in rung)
        )
        first = len(lower.program.rungs)
        origins = program.metadata.get("rung_origins")
        lower.origin = (
            copy.copy(origins[index])
            if origins is not None
            else {"generated": f"native logic source rung {index}"}
        )
        probe = copy.copy(program)
        probe.rungs = [raw]
        communication = (
            rung[0].startswith("BLK ")
            and rung[0].split(maxsplit=1)[1] in program.communications
        )
        preserve = communication or not needed(probe, _local_return=_local_return)
        if not preserve:
            lower.origin = _expanded_rung_origin(lower.origin)
        if communication:
            # Native communication pin profiles remain authoritative. A copied
            # raw digit must not become an accepted M contact just because an
            # unrelated expression requires whole-program normalization.
            lower.append(rung)
        elif preserve:
            # Each rung begins with a load/block, so its accumulator is not
            # live into the next one. Preserve already-canonical rungs.
            lower.rung(*rung)
        elif compact := compact_expression_rungs(rung):
            for row in compact:
                lower.rung(*row)
        else:
            saved = []
            groups = []
            register_pins = []
            sequence_pins = {}
            for op, arg in decoded_rung(rung):
                if op in SEQUENCE_PINS:
                    if op == "SEQ_COMMIT":
                        family, _ = sequence_identity(arg)
                        lines = ["BLK " + arg]
                        for pin in SEQUENCE_INPUTS[family]:
                            if pin in sequence_pins:
                                lines += ["LD " + sequence_pins[pin], pin]
                        lower.rung(*lines, "END_BLK")
                        sequence_pins = {}
                    else:
                        sequence_pins[op[4:]] = lower.copy(acc, "sequence_pin")
                    continue
                if op in ("REG_R", "REG_I", "REG_O"):
                    register_pins.append(lower.copy(acc, "register_pin"))
                    if op == "REG_O":
                        lower.rung(
                            "BLK " + arg,
                            "LD " + register_pins[0],
                            "R",
                            "LD " + register_pins[1],
                            "I",
                            "LD " + register_pins[2],
                            "O",
                            "END_BLK",
                        )
                    continue
                if op == "CALL_SR":
                    # The call ends its source rung. Its predicate is captured
                    # before the leaf can mutate shared words/bits or outputs.
                    lower.rung("LD " + acc, "SR" + arg)
                    continue
                if op in ENDS:
                    if _local_return:
                        if op == "END":
                            lower.rung("END")
                        else:
                            lower.rung("LD " + acc, op)
                        continue
                    if exit_label is None:
                        exit_label = new_guard_label("scan exit lowering")
                    lower.jump(
                        exit_label, "1" if op == "END" else acc, negate=op == "ENDCN"
                    )
                    exit_count += 1
                    continue
                if expression_edge(op) is not None:
                    if boolean_config(program).native_expression_edges:
                        lower.rung("LD " + acc, op, "ST " + acc)
                        continue
                    state = expression_state(op)
                    result = lower.bit("expression_edge_result")
                    rising = op.startswith("RISING")
                    lower.rung(
                        "LD " + (acc if rising else state),
                        "ANDN " + (state if rising else acc),
                        "ST " + result,
                    )
                    lower.assign(state, acc)
                    lower.assign(acc, result)
                    continue
                if op in EDGE_OPS:
                    sample = lower.bit("native_edge_snapshot")
                    lower.rung(
                        ("LDR " if op[-1] == "R" else "LDF ") + arg, "ST " + sample
                    )
                    op, arg = EDGE_BASE[op], sample
                if op == "RTC_EXEC":
                    lower.rung("LD " + acc, "RTC_EXEC " + arg)
                elif op == "NUM":
                    operation = arg.removeprefix("OPER ")
                    single_bit = ONE_BIT_WORD_COPY.fullmatch(operation)
                    packed_input = _partial_input_copy(operation)
                    width = int(packed_input[3]) if packed_input else 0
                    if width == 2:
                        target, start, _ = packed_input.groups()
                        low = lower.bit("packed_input_lo")
                        high = lower.bit("packed_input_hi")
                        guard = "LD " + acc
                        # Sample both inputs once in native order before writing
                        # the complete word on exactly one enabled path.
                        candidate = [
                            [guard, f"AND %I0.{start}", "ST " + low],
                            [guard, f"AND %I0.{int(start) + 1}", "ST " + high],
                            [guard, "ANDN " + low, "ANDN " + high, f"[{target}:=0]"],
                            [guard, "AND " + low, "ANDN " + high, f"[{target}:=1]"],
                            [guard, "ANDN " + low, "AND " + high, f"[{target}:=2]"],
                            [guard, "AND " + low, "AND " + high, f"[{target}:=3]"],
                        ]
                        original = [[guard, operation]]
                        scope = {"private_bits": [low, high], "dead_bits": [low, high]}
                        if not accept_rewrite(
                            two_input_word_checks, prove_series(original, candidate, **scope),
                            original, candidate, **scope,
                        ):
                            fail(f"cannot prove native two-bit input to word lowering for {operation}")
                        for row in candidate:
                            lower.rung(*row)
                    elif width > 2:
                        target, start, _ = packed_input.groups()
                        wide = target.startswith("%MD")
                        carrier_width = 32 if width > 16 else 16
                        if input_image is None:
                            reserved = lower.storage.reserved["bit"]
                            base = next(
                                (start for start in range(0, 1025 - input_image_width, 8)
                                 if reserved.isdisjoint(range(start, start + input_image_width))),
                                None,
                            )
                            if base is None:
                                fail(f"native partial input lowering needs {input_image_width} aligned private memory bits")
                            reserved.update(range(base, base + input_image_width))
                            input_image = [f"%M{base + bit}" for bit in range(input_image_width)]
                        if wide and input_dword is None:
                            reserved = lower.storage.reserved["word"]
                            base = next((i for i in range(7999)
                                         if i not in reserved and i + 1 not in reserved), None)
                            if base is None:
                                fail("native packed DWORD inputs need two consecutive private memory words")
                            reserved.update((base, base + 1))
                            input_dword = base
                            lower.program.symbols[f"%MD{base}"] = "packed_dword_input"
                        image_bits = input_image[:carrier_width]
                        guard = "LD " + acc
                        original = [[guard, operation]]
                        candidate = []
                        if width % 16:
                            # Only the partially sampled slice needs padding.
                            candidate.append(["LD 1", f"[{image_bits[-16]}:16:=0]"])
                        candidate.extend(
                            [guard, f"AND %I0.{int(start) + bit}", "ST " + input_image[bit]]
                            for bit in range(width)
                        )
                        scratch_words = ()
                        if wide:
                            # Basic accepts M:16 into MW and raw MD-to-MD copies.
                            # Assemble both halves privately before publishing.
                            low, high = f"%MW{input_dword}", f"%MW{input_dword + 1}"
                            upper = f"{image_bits[16]}:16" if width > 16 else "0"
                            candidate.extend([["LD 1", f"[{low}:={image_bits[0]}:16]"],
                                              ["LD 1", f"[{high}:={upper}]"],
                                              [guard, f"[{target}:=%MD{input_dword}]"]])
                            scratch_words = (low, high)
                        else:
                            candidate.append([guard, f"[{target}:={image_bits[0]}:16]"])
                        scope = {
                            "private_bits": image_bits, "dead_bits": image_bits,
                            "private_words": scratch_words, "dead_words": scratch_words,
                            "instruction_limit": sum(map(len, candidate)),
                        }
                        if not accept_rewrite(
                            partial_input_word_checks, prove_series(original, candidate, **scope),
                            original, candidate, **scope,
                        ):
                            fail(f"cannot prove native partial input to word lowering for {operation}")
                        for row in candidate:
                            lower.rung(*row)
                    elif single_bit or width == 1:
                        if single_bit:
                            target, source = single_bit.groups()
                        else:
                            target, start, _ = packed_input.groups()
                            source = f"%I0.{start}"
                        selected = lower.bit("one_bit_word_sample")
                        original = [["LD " + acc, operation]]
                        candidate = [
                            ["LD " + acc, "AND " + source, "ST " + selected],
                            ["LD " + selected, f"[{target}:=1]"],
                            ["LD " + acc, "ANDN " + selected, f"[{target}:=0]"],
                        ]
                        scope = {"private_bits": [selected], "dead_bits": [selected]}
                        # The simulator preserves high bits in its packed
                        # transfer. Assign the complete word after one sample.
                        if not accept_rewrite(
                            one_bit_word_checks, prove_series(original, candidate, **scope),
                            original, candidate, **scope,
                        ):
                            fail(f"cannot prove native one-bit to word lowering for {operation}")
                        for row in candidate:
                            lower.rung(*row)
                    else:
                        lower.rung("LD " + acc, arg)
                elif op in ("LD", "LDN"):
                    if op == "LDN" and arg.startswith("["):
                        arg = lower.copy(arg, "native_comparison")
                    lower.rung(op + " " + arg, "ST " + acc)
                elif op == "ANDN" and not arg.startswith("["):
                    lower.rung(f"LD {acc}", f"ANDN {arg}", f"ST {acc}")
                elif op == "ORN" and not arg.startswith("["):
                    # A separate LDN of arg would observe it even when acc
                    # already makes the original OR true.
                    inverted = lower.bit("native_inverted_or")
                    original = [[f"LD {acc}", f"ORN {arg}", f"ST {acc}"]]
                    candidate = [
                        [f"LDN {acc}", f"AND {arg}", f"ST {inverted}"],
                        [f"LDN {inverted}", f"ST {acc}"],
                    ]
                    scope = {"private_bits": [inverted], "dead_bits": [inverted]}
                    proof = prove_series(original, candidate, **scope)
                    if proof.status == "inconclusive":
                        # Both forms read the same scalar contact once under
                        # the same guard. Represent providers outside the
                        # proof model by one possibly faulting input value.
                        modeled = [candidate[0].copy(), candidate[1]]
                        modeled[0][1] = "AND %M0"
                        modeled_original = [[f"LD {acc}", "ORN %M0", f"ST {acc}"]]
                        accepted = accept_rewrite(
                            negated_contact_checks,
                            prove_series(modeled_original, modeled, **scope),
                            modeled_original, modeled, **scope,
                        )
                    else:
                        accepted = accept_rewrite(negated_contact_checks, proof, original, candidate, **scope)
                    if not accepted:
                        fail("cannot preserve short-circuit Ladder lowering for ORN " + arg)
                    for row in candidate:
                        lower.rung(*row)
                elif op in ("AND", "ANDN", "OR", "ORN", "XOR", "XORN"):
                    if (arg.startswith("[") and op in COMPARISON_CONTACT_ACTIONS
                            and not (_local_return and op == "ORN")):
                        # Read the comparison only on the controlling path.
                        # The other path already holds the correct accumulator
                        # for conditional S/R, or selects the inverted coil.
                        load, coil = COMPARISON_CONTACT_ACTIONS[op]
                        original = [[f"LD {acc}", f"{op} {arg}", f"ST {acc}"]]
                        candidate = [[f"{load} {acc}", f"AND {arg}", f"{coil} {acc}"]]
                        scope = {"private_bits": [acc]}
                        if accept_rewrite(
                            comparison_contact_checks, prove_series(original, candidate, **scope),
                            original, candidate, **scope,
                        ):
                            lower.rung(*candidate[0])
                            continue
                    skip = None
                    if arg.startswith("[") and not op.startswith("XOR"):
                        skip = new_guard_label()
                        lower.jump(skip, acc, negate=op.startswith("AND"))
                    if arg.startswith("["):
                        arg = lower.copy(arg, "native_comparison")
                    elif op == "XOR":
                        # Both Boolean branches must consume the same read.
                        arg = lower.copy(arg, "native_xor_input")
                    value = lower.neg(arg) if op.endswith("N") else arg
                    operator = (
                        "&&"
                        if op.startswith("AND")
                        else "||"
                        if op.startswith("OR")
                        else "^"
                    )
                    lower.assign(acc, lower.binary(operator, acc, value))
                    if skip is not None:
                        lower.label(skip)
                elif op == "N":
                    lower.assign(acc, lower.neg(acc))
                elif op == "MPS":
                    saved.append(lower.copy(acc, "native_stack"))
                elif op in ("MRD", "MPP"):
                    lower.assign(acc, saved[-1])
                    if op == "MPP":
                        saved.pop()
                elif op in OPEN:
                    groups.append((op, lower.copy(acc, "native_group")))
                    lower.assign(acc, arg)
                elif op == ")":
                    operator, outer = groups.pop()
                    lower.assign(
                        acc,
                        lower.binary("&&" if operator == "AND(" else "||", outer, acc),
                    )
                elif op == "IN":
                    i = timer_index(arg)
                    lower.timer(i, program.timers[i], acc, capture=False)
                elif (
                    op in ("R", "S", "CU", "CD")
                    and arg.startswith("%C")
                    and "." not in arg
                ):
                    lower.rung("BLK " + arg, "LD " + acc, op, "END_BLK")
                elif op in STORES:
                    value = lower.neg(acc) if op == "STN" else acc
                    lower.rung("LD " + value, ("ST" if op == "STN" else op) + " " + arg)
                elif op in JUMPS:
                    lower.rung(
                        (
                            "LD 1"
                            if op == "JMP"
                            else ("LDN " if op == "JMPCN" else "LD ") + acc
                        ),
                        "JMPC " + arg,
                    )
        if label:
            lower.program.rungs[first].insert(0, label + ":")
    if exit_label is not None:
        lower.origin = {"generated": "scan exit anchor after all source rungs"}
        lower.label(exit_label)
    prefix = lower.constant_rungs + ([] if _local_return else resets)
    lower.program.rungs = prefix + lower.program.rungs
    lower.program.metadata["rung_origins"] = [
        {"generated": "native logic constants/state initialization"} for _ in prefix
    ] + lower.origins
    lower.program.symbols.update(program.symbols)
    normalized = lower.storage.finalize(
        lower.program, lower.constants, extra_rungs=resets if _local_return else (),
        native_inverse_coils=not _local_return,
    )
    normalized.metadata["native_logic_normalization"] = {
        "original_rungs": len(original_rungs),
        "expanded_rungs": len(normalized.rungs),
        "original_il_sha256": hashlib.sha256(
            json.dumps(original_rungs, separators=(",", ":")).encode()
        ).hexdigest(),
        "method": "explicit accumulator/stack snapshots; existing series contacts, coils and Timer blocks",
    }
    if one_bit_word_checks:
        normalized.metadata["one_bit_word_native_lowering_validation"] = one_bit_word_checks
    if two_input_word_checks:
        normalized.metadata["two_input_word_native_lowering_validation"] = two_input_word_checks
    if partial_input_word_checks:
        normalized.metadata["partial_input_word_native_lowering_validation"] = partial_input_word_checks
    if negated_contact_checks:
        normalized.metadata["native_negated_contact_translation_validation"] = negated_contact_checks
    if expression_edge_checks:
        normalized.metadata[NATIVE_EDGE_PROOFS] = expression_edge_checks
    if comparison_contact_checks:
        normalized.metadata[NATIVE_COMPARISON_PROOFS] = comparison_contact_checks
    if exit_count:
        normalized.metadata["scan_exit_lowering"] = {
            "end_instructions": exit_count,
            "method": "conditional Jump to one final scan-exit anchor",
            "native_end_graph_binding": "unverified",
            "scope": "current master task; no controller STOP or task scheduling model",
        }
    if expression_states:
        normalized.metadata["expression_edge_expansion"] = {
            "rising": sum(op.startswith("RISING") for op in expression_states),
            "falling": sum(op.startswith("FALLING") for op in expression_states),
            "persistent_memory_bits": len(expression_states),
            "initial_history": False,
            "policy": "snapshot input before output/state writes; history advances per execution",
        }
    if _local_return and resets:
        # A skipped first-scan call must not suppress RUN initialization. The
        # owner places these in Master, independent of the call predicate.
        normalized.metadata["subroutine_run_initializers"] = resets
    validate_current(normalized)
    return normalized
