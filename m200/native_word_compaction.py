"""Remove a private phase word by deferring the one public phase publication."""

from dataclasses import replace
import re

from .boolean_banks import config as boolean_config
from .boolean_graph import parallel_word, serial_bool_word
from .edges import sampled_memory
from .flow import ENDS, JUMPS, split_label
from .il import MAX_TASK_INSTRUCTIONS
from .indexed import has_indexed
from .numeric import is_serial_word_increment, memory_words_used
from .series_proof import MAX_INSTRUCTION_LIMIT, accept_rewrite, prove_series
from .timer_xml import simple as simple_timer


NATIVE_WORD_COMPACTION_PROOFS = "native_word_compaction_translation_validation"
COPY = re.compile(r"\[ *(%MW[0-9]+) *:= *(%MW[0-9]+) *\]")
LITERAL = re.compile(r"\[ *(%MW[0-9]+) *:= *(-?[0-9]+) *\]")
MEMORY = re.compile(r"%M([0-9]+)\b")
OUTPUT_COMPARE = re.compile(r"LD \[ *(%MW[0-9]+) *= *-?[0-9]+ *\]")
INPUT = re.compile(r"%I0\.(?:[0-9]|1[0-9]|2[0-3])")
TIMER = re.compile(r"BLK %TM([0-9]+)")
DIAGNOSTIC = re.compile(r"\[ *(%MW[0-9]+) *:= *%TM([0-9]+)\.V *\]")
WORDS = re.compile(r"%M([WDF])([0-9]+)\b")
PACKED_MEMORY = re.compile(r"%M[0-9]+:[0-9]+")


def _memory_addresses(rungs):
    return {int(match[1]) for rung in rungs for line in rung for match in MEMORY.finditer(line)}


def _word_copy(rung):
    return COPY.fullmatch(rung[1]) if len(rung) == 2 and rung[0] == "LD 1" else None


def _phase_regions(program, owned_bits, phase, public):
    rungs = program.rungs
    reference = re.compile(rf"{phase}\b")
    uses = [i for i, rung in enumerate(rungs) if any(reference.search(line) for line in rung)]
    if len(uses) < 9:
        return None
    capture, left, right, clear, start_a, start_b, publish, *output = uses
    if not (right == left + 1 and clear == right + 2 and start_b == start_a + 1):
        return None
    exits = [parallel_word(rungs[i]) for i in (left, right)]
    if any(not case or case[1] != public or case[4] != "ORN" or case[6] != "ORN" or case[8] != phase
           for case in exits) or exits[0][9] != exits[1][9] or exits[0][2] == exits[1][2]:
        return None
    if not (copy := _word_copy(rungs[publish])) or copy.groups() != (public, phase):
        return None
    writes = [LITERAL.fullmatch(rungs[i][-1]) for i in (clear, start_a, start_b)]
    if any(not assignment or assignment[1] != phase for assignment in writes):
        return None
    if len(rungs[clear]) != 2 or len(rungs[start_a]) != 2 or len(rungs[start_b]) != 3:
        return None
    expire = rungs[clear][0].removeprefix("LD ")
    start = rungs[start_a][0].removeprefix("LD ")
    choice = rungs[start_b][1].removeprefix("AND ")
    if (not MEMORY.fullmatch(expire) or not MEMORY.fullmatch(start) or not INPUT.fullmatch(choice)
            or rungs[clear][0] != "LD " + expire or rungs[start_a][0] != "LD " + start
            or rungs[start_b][:2] != ["LD " + start, "AND " + choice]):
        return None
    timer = rungs[clear - 1]
    block = TIMER.fullmatch(timer[0])
    if not block or not simple_timer(timer) or timer[-2] != "ST " + expire:
        return None
    identity = int(block[1])
    config = program.timers.get(identity)
    if config is None or config.kind != "TON" or config.retentive or config.dynamic_preset:
        return None
    if any(len(rungs[i]) != 2 or not rungs[i][1].startswith("ST %M")
           or not (compare := OUTPUT_COMPARE.fullmatch(rungs[i][0])) or compare[1] != phase for i in output):
        return None
    diagnostic_sites = [
        i for i in range(publish + 1, output[0])
        if len(rungs[i]) == 2 and rungs[i][0] == "LD 1" and DIAGNOSTIC.fullmatch(rungs[i][1])
    ]
    if len(diagnostic_sites) != 1:
        return None
    diagnostic, = diagnostic_sites
    value = DIAGNOSTIC.fullmatch(rungs[diagnostic][1])
    if int(value[2]) != identity or value[1] in (phase, public):
        return None
    untouched_tail = rungs[diagnostic + 1:]
    if any(value[1] in line or f"%TM{identity}." in line for row in untouched_tail for line in row):
        return None
    # These scalar output mirrors have no earlier references, so a new scan
    # can overwrite either scratch even if a previous fault left it set.
    prior = _memory_addresses(rungs[:output[0]])
    available = sorted((_memory_addresses([rungs[i] for i in output]) & owned_bits) - prior)
    if len(available) < 2:
        return None
    return (capture, left, right, clear, start_a, start_b, publish, diagnostic, output,
            exits, [assignment[2] for assignment in writes], start, expire, choice, identity, available[:2])


def _render_trial(rungs, regions, phase, public):
    capture, left, right, clear, start_a, start_b, publish, diagnostic, output, exits, values, start, expired, \
        choice, _, cells = regions
    exit_flag, partial = (f"%M{cell}" for cell in cells)
    idle, first, second = values
    # The last three contacts are pure reads of the stable embedded input
    # image. Their complement replaces the parallel exit condition.
    decisions = {}
    for ordinal, (index, case, cell) in enumerate(zip((left, right), exits, (exit_flag, partial))):
        action, sources = ("ST" if ordinal == 0 else "S"), ((index, 2), (index, 3), (index, 1), (index, 5))
        decisions[index] = [
            ([f"LD {case[5]}", f"AND {case[7]}", f"ANDN {case[3]}", f"STN {cell}"], index, sources),
            ([rungs[index][0], f"AND {cell}", f"{action} {exit_flag}"], index,
             ((index, 0), (index, 1), (index, 5))),
        ]

    def write(contacts, literal, positions):
        return [*contacts, f"[{public}:={literal}]"], publish, (*positions, (publish, -1),)

    decisions[publish] = [
        write([f"LD {exit_flag}"], exits[0][9], ((left, -1),)),
        write([f"LD {expired}"], idle, ((clear, 0),)),
        write([f"LD {start}", f"ANDN {choice}"], first, ((start_a, 0), (start_b, 1))),
        write([f"LD {start}", f"AND {choice}"], second, ((start_b, 0), (start_b, 1))),
        write([f"LDN {exit_flag}", f"ANDN {expired}", f"ANDN {start}"], public,
              ((right, -1), (clear, 0), (start_a, 0))),
    ]
    # The start path can skip the exit, expiry and unchanged alternatives.
    # Split the following selector to give the merge a native labelled rung
    # without adding a separate anchor or another public write.
    successor = publish + 1
    dispatch = bool(serial_bool_word(rungs[successor]))
    if dispatch:
        exit_row, expire_row, _, _, _ = decisions[publish]
        exit_lines, _, exit_sites = exit_row
        decisions[publish] = [
            ([f"LDN {start}", "JMPC %L0"], publish, ((start_a, 0), (publish, 0))),
            write([f"LDN {choice}"], first, ((start_b, 1),)),
            write([f"LD {choice}"], second, ((start_b, 1),)),
            (["LD 1", "JMPC %L1"], publish, ((publish, 0), (publish, 0))),
            (["%L0:", *exit_lines], publish, ((publish, 0), *exit_sites)),
            expire_row,
            write([f"LDN {exit_flag}", f"ANDN {expired}"], public, ((right, -1), (clear, 0))),
        ]
        selector = rungs[successor]
        decisions[successor] = [
            (["%L1:", selector[0], selector[1].removeprefix("OPER ")], successor,
             ((publish, 0), (successor, 0), (successor, 1))),
            (["LDN " + selector[0][3:], selector[-1]], successor,
             ((successor, 2), (successor, 3))),
        ]
    removed = {capture, clear, start_a, start_b}
    trial = []
    for index, rung in enumerate(rungs):
        if index in removed:
            continue
        if index in decisions:
            trial.extend(decisions[index])
        elif index in output:
            trial.append(([rung[0].replace(phase, public), rung[1]], index, None))
        else:
            trial.append((rung, index, None))
    return trial, diagnostic, dispatch


def _trial_origins(origins, trial):
    if origins is None:
        return None
    mapped = []
    for _, primary_index, references in trial:
        primary = origins[primary_index]
        if references is None:
            mapped.append(primary)
            continue
        location_keys = ("file", "line", "column", "generated")
        locations = []
        for index in dict.fromkeys([primary_index, *(source for source, _ in references)]):
            origin = origins[index]
            for at in (origin, *origin.get("coalesced_origins", ()), *origin.get("instruction_origins", ())):
                location = {key: at[key] for key in location_keys if key in at}
                if location and location not in locations:
                    locations.append(location)
        if len(locations) > 16:
            return None
        instructions = []
        for index, position in references:
            origin = origins[index]
            sites = origin.get("instruction_origins")
            at = sites[position] if sites else origin
            instructions.append({key: at[key] for key in location_keys if key in at})
        projected = {key: primary[key] for key in location_keys if key in primary}
        projected["instruction_origins"] = instructions
        if len(locations) > 1:
            projected["coalesced_origins"] = locations
        mapped.append(projected)
    return mapped


def _repack_words(program, rungs, removed, owned, reserved):
    symbols = {key: value for key, value in program.symbols.items() if key != f"%MW{removed}"}
    compact = replace(program, rungs=rungs, symbols=symbols)
    before = max(memory_words_used(program), default=-1) + 1
    after = max(memory_words_used(compact), default=-1) + 1
    if removed in memory_words_used(compact):
        return None
    top = after - 1
    if top in owned and top > removed:
        rename = re.compile(rf"%MW{top}\b")
        uses = [row for row in rungs if any(rename.search(line) for line in row)]
        # Preserve the logical backing of the isolated temporary. Its raw
        # copy carries the quality and origin without a faulting read.
        if (len(uses) != 1 or not is_serial_word_increment(uses[0])
                or not (transfer := COPY.fullmatch(uses[0][-1])) or transfer[2] != f"%MW{top}"):
            return None
        if any(match[1] != "W" and int(match[2]) <= top <= int(match[2]) + 1
               for row in rungs for line in row for match in WORDS.finditer(line)):
            return None
        compact.rungs = [[rename.sub(f"%MW{removed}", line) for line in row] for row in rungs]
        if f"%MW{top}" in symbols:
            symbols[f"%MW{removed}"] = symbols.pop(f"%MW{top}")
        after = max(memory_words_used(compact), default=-1) + 1
        compact._compiler_owned_words = (program._compiler_owned_words - {top}) | {removed}
    else:
        compact._compiler_owned_words = program._compiler_owned_words - {removed}
    if not max(reserved, default=-1) < after < before:
        return None
    return compact, before, after


def lower_proved_word_compaction(program, level_token, *, owned_bits=(), owned_words=(), reserved_words=()):
    """Choose a reserve-reducing result only after checking actual IL effects."""
    cfg = boolean_config(program)
    rungs = program.rungs
    if (level_token != "FunctLevelMan21_0" or not owned_bits or not owned_words or not cfg.input_image_stable
            or cfg.word_objects or cfg.native_expression_edges or program.tm3dq16t
            or any((program.subroutines, program.communications, program.registers, program.counters,
                    program.shift_bit_registers, program.step_counters, program.drums, program.rtcs, program.schedules))
            or has_indexed(program) or sampled_memory(rungs)
            or any(split_label(row)[0] or any(line.split(maxsplit=1)[0] in (*ENDS, *JUMPS) for line in row)
                   for row in rungs)
            or any(PACKED_MEMORY.search(line) for row in rungs[:-1] for line in row)):
        return program
    checks = {}
    memory = memory_words_used(program)
    if not memory or max(memory) not in owned_words or max(memory) <= max(reserved_words, default=-1):
        return program
    origins = program.metadata.get("rung_origins")
    for row in rungs:
        copy = _word_copy(row)
        if not copy:
            continue
        phase, public = copy.groups()
        cell = int(phase[3:])
        if cell not in owned_words or cell in reserved_words or int(public[3:]) in owned_words:
            continue
        regions = _phase_regions(program, owned_bits, phase, public)
        if regions is None:
            continue
        trial, diagnostic, dispatch = _render_trial(rungs, regions, phase, public)
        changed = [row for row, _, _ in trial]
        if sum(map(len, changed)) > MAX_TASK_INSTRUCTIONS:
            continue
        # Check the addresses before proof so an irrelevant reference-count
        # decrease cannot displace the bit-oriented memory variant.
        layout = _repack_words(program, changed, cell, owned_words, reserved_words)
        if layout is None:
            continue
        mapped = _trial_origins(origins, trial)
        if origins is not None and mapped is None:
            continue
        cutoff = next(i for i, (_, source, _) in enumerate(trial) if source == diagnostic)
        scope = {
            "private_bits": [f"%M{i}" for i in sorted(owned_bits)],
            "dead_bits": [f"%M{i}" for i in regions[-1]],
            "private_words": [f"%MW{i}" for i in sorted(owned_words)],
            "dead_words": [phase],
            "ton_indices": [regions[-2]],
            "instruction_limit": MAX_INSTRUCTION_LIMIT,
            "forward_jumps": dispatch,
        }
        # The unchanged V read writes its own diagnostic word at this exact
        # boundary. The continuation reads neither that word nor the timer
        # property, so we can prove it around the read without dropping an
        # observable write or assuming a timer stays fixed during a scan.
        fragments = ((rungs[:diagnostic], changed[:cutoff]),
                     (rungs[:diagnostic] + rungs[diagnostic + 1:], changed[:cutoff] + changed[cutoff + 1:]))
        if not all(accept_rewrite(checks, prove_series(before, after, **scope, node_limit=50_000,
                                                     operation_limit=250_000), before, after, **scope)
                   for before, after in fragments):
            continue
        result, before, after = layout
        checks.update(reservation_before=before, reservation_after=after, forward_commit_dispatch=dispatch)
        if mapped is not None:
            result.metadata = {**result.metadata, "rung_origins": mapped}
        return replace(result, metadata={**result.metadata, NATIVE_WORD_COMPACTION_PROOFS: checks})
    return replace(program, metadata={**program.metadata, NATIVE_WORD_COMPACTION_PROOFS: checks}) if checks else program
