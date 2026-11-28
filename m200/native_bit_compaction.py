"""Prove reduced private M storage for a native input-edge and output mirror."""

from copy import copy
import re

from .bits import memory_bits_used
from .boolean_banks import config as boolean_config
from .edges import sampled_memory
from .flow import ENDS, JUMPS, destinations, split_label
from .il import MAX_TASK_INSTRUCTIONS
from .indexed import has_indexed
from .model import CompileError, merge_rung_origins
from .native_logic import decode
from .series_proof import MAX_INSTRUCTION_LIMIT, accept_rewrite, prove_series, word_comparison


NATIVE_BIT_COMPACTION_PROOFS = "native_bit_compaction_translation_validation"
NATIVE_EDGE_SCAN_PROOFS = "native_edge_scan_translation_validation"
M_CELL = re.compile(r"%M([0-9]+)\b")
M_GROUP = re.compile(r"%M[0-9]+:[0-9]+")
MIRROR = re.compile(r"\[%Q0\.([0-9]+):([0-9]+):=%M([0-9]+):\2\]")
INPUT_EDGE = re.compile(r"LDR (%I0\.(?:[0-9]|1[0-9]|2[0-3]))")
TIMER_VALUE_STORE = re.compile(r"\[%MW[0-9]+:=%TM[0-9]+\.V\]")
INPUT_CONFLICT = re.compile(r"LD %I0\.(?:[0-9]|1[0-9]|2[0-3])\n"
                            r"AND %I0\.(?:[0-9]|1[0-9]|2[0-3])\nST %M([0-9]+)")
SCALAR_OUTPUT = re.compile(r"ST %Q0\.(?:[0-9]|1[0-5])")


def _cell(index):
    return f"%M{index}"


def _refs(rung):
    return {int(match[1]) for line in rung for match in M_CELL.finditer(line)}


def _output_mirror(rungs, owned):
    if len(rungs) < 5 or len(rungs[-1]) != 2 or rungs[-1][0] != "LD 1":
        return None
    match = MIRROR.fullmatch(rungs[-1][-1])
    if match is None:
        return None
    q, count, base = map(int, match.groups())
    if not (3 < count <= 16 and q + count <= 16 and base + count <= 1024):
        return None
    cells = tuple(range(base, base + count))
    if not set(cells) <= owned:
        return None
    for offset, rung in enumerate(rungs[-4:-1]):
        if len(rung) != 2 or rung[-1] != f"ST {_cell(cells[offset])}" or not rung[0].startswith("LD ["):
            return None
        if not word_comparison(rung[0][3:]):
            return None
    return q, cells


def _edge_pair(rungs, scratch):
    for index, (guard, union) in enumerate(zip(rungs, rungs[1:])):
        if len(guard) != 3 or len(union) != 4 or not guard[0].startswith("LD ["):
            continue
        if not word_comparison(guard[0][3:]) or not guard[1].startswith("AND %M"):
            continue
        fields = (guard[-1], *union)
        if any(len(line.split()) != 2 for line in fields):
            continue
        (store, condition), (load, first), (either, second), (and_op, test), (coil, target) = (
            line.split() for line in fields
        )
        if (store, load, either, and_op, coil) != ("ST", "LD", "OR", "AND", "ST"):
            continue
        if first != target or condition != test or {first, second, condition} != {_cell(cell) for cell in scratch}:
            continue
        captures = {}
        for position, rung in enumerate(rungs[:index]):
            if _refs(rung).isdisjoint(scratch):
                continue
            edge = INPUT_EDGE.fullmatch(rung[0]) if len(rung) == 2 else None
            if edge is None or rung[1] not in (f"ST {first}", f"ST {second}") or rung[1] in captures:
                return None
            captures[rung[1]] = position, edge[1]
        if len(captures) != 2:
            continue
        capture_a, capture_b = captures[f"ST {first}"], captures[f"ST {second}"]
        removed = {int(second[2:]), int(condition[2:])}
        if any(not _refs(rung).isdisjoint(removed) for rung in rungs[index + 2:]):
            return None
        return index, capture_a, capture_b, first, removed
    return None


def _defined_at_output(program, stop, relocated):
    """Intersect direct Boolean writes on every forward normal path to the tail."""
    labels = destinations(program)
    incoming = {0: set()}

    def carry(index, current):
        incoming[index] = incoming[index] & current if index in incoming else current.copy()

    for index, raw in enumerate(program.rungs[:stop]):
        if index not in incoming:
            continue
        current = incoming[index].copy()
        _, body = split_label(raw)
        decoded = decode(body)
        if any(op in ENDS for op, _ in decoded):
            return set()
        for op, address in decoded:
            if op in ("ST", "STN") and (match := M_CELL.fullmatch(address)):
                current.add(int(match[1]))
            elif any(int(match[1]) in relocated - current for match in M_CELL.finditer(address)):
                return set()
        op, target = decoded[-1]
        if op in JUMPS:
            next_index = labels[target]
            if not index < next_index <= stop:
                return set()
            carry(next_index, current)
        if op != "JMP":
            carry(index + 1, current)
    return incoming.get(stop, set())


def _mapped_origins(origins, index, captures, count, *, compact):
    if origins is None:
        return None
    left, right = (origins[position] for position in captures)
    guard = merge_rung_origins(origins[index], origins[index + 1], ((0, 0), (0, 1), (1, 3)))
    if guard is None:
        return None
    edge = [merge_rung_origins(guard, origin, ((0, 0), (0, 1), (1, 0), (0, 2))) for origin in (left, right)]
    if any(origin is None for origin in edge):
        return None
    if not compact:
        return edge, origins[-4:]
    # The packed-copy source map preserves the original scalar writes in Q order.
    packed = origins[-1].get("coalesced_origins", ())
    scalar = list(packed) if len(packed) == count else [*origins[-4:-1], *([origins[-1]] * (count - 3))]
    for offset in range(3):
        scalar[offset] = merge_rung_origins(origins[-4 + offset], scalar[offset], ((0, 0), (1, 0)))
        if scalar[offset] is None:
            return None
    return edge, scalar


def _reuse_proved_conflict(program, scratch, owned, output_count, checks):
    """Share a stable input conjunction's early snapshot with an edge latch."""
    rungs = program.rungs
    origins = program.metadata.get("rung_origins")
    shared = _cell(scratch)
    highest = max(owned)
    for index, capture in enumerate(rungs[:-output_count]):
        conflict = INPUT_CONFLICT.fullmatch("\n".join(capture))
        if conflict is None:
            continue
        removed = int(conflict[1])
        if removed not in owned or removed == scratch:
            continue
        previous = _cell(removed)
        uses = [(i, j) for i, rung in enumerate(rungs) for j, line in enumerate(rung)
                if removed in _refs([line])]
        if len(uses) != 3 or uses[0] != (index, 2):
            continue
        _, (consumer, contact), (output, read) = uses
        if (not index < consumer < len(rungs) - output_count <= output
                or len(rungs[output]) != 2 or read != 0 or rungs[output][0] != "LD " + previous
                or not SCALAR_OUTPUT.fullmatch(rungs[output][-1])
                or rungs[consumer][contact] != "ANDN " + previous
                or any(scratch in _refs(rung) for rung in rungs[:consumer + 1])):
            continue
        # The old conflict definition dominates both reads. The edge latch
        # and any renamed survivor must likewise be defined before a read,
        # including on a scan starting after a fault.
        private = {scratch, removed, highest}
        if not private <= _defined_at_output(program, len(rungs), private):
            continue

        new_output = [*capture[:2], rungs[output][-1]]
        output_origin = None
        if origins is not None:
            output_origin = merge_rung_origins(origins[output], origins[index], ((1, 0), (1, 1), (0, 1)))
            if output_origin is None:
                continue
        early = [*capture[:2], "ST " + shared]
        guard = list(rungs[consumer])
        guard[contact] = "ANDN " + shared
        # Other rungs do not touch the saved conjunction. Re-evaluating the
        # same contacts against stable I0 images observes the same short
        # circuit as the first visit, which must have already completed.
        before = [capture, rungs[consumer], rungs[output]]
        after = [early, guard, new_output]
        scope = {"private_bits": [shared, previous], "dead_bits": [shared, previous]}
        if not accept_rewrite(checks, prove_series(before, after, **scope), before, after, **scope):
            continue
        candidate = list(rungs)
        candidate[index], candidate[consumer], candidate[output] = after
        symbols = {address: name for address, name in program.symbols.items() if address != previous}
        ownership = program._compiler_owned_bits - {removed}
        if highest != removed:
            # The old conflict cell is now free. Move the highest private
            # survivor into it by changing only exact scalar references.
            old_highest = _cell(highest)
            cell = re.compile(rf"{old_highest}\b")
            candidate = [[cell.sub(previous, line) for line in rung] for rung in candidate]
            if old_highest in symbols:
                symbols[previous] = symbols.pop(old_highest)
            if highest in ownership:
                ownership = (ownership - {highest}) | {removed}
            if shared == old_highest:
                shared = previous
        symbols[shared] = "compiler_reused_" + shared[1:]
        result = copy(program)
        result.rungs = candidate
        result.symbols = symbols
        result._compiler_owned_bits = ownership
        if origins is not None:
            mapped = list(origins)
            mapped[output] = output_origin
            result.metadata = {**program.metadata, "rung_origins": mapped}
        checks["reused_conflict_bits"] = 1
        return result
    return program


def lower_proved_bit_compaction(program, level_token, *, owned_bits=()):
    """Reduce the private M image and emit scalar output writes."""
    return _lower(program, level_token, owned_bits, compact=True)


def lower_proved_edge_scan(program, level_token, *, owned_bits=()):
    """Shorten the edge guard while keeping the original packed output image."""
    return _lower(program, level_token, owned_bits, compact=False)


def _lower(program, level_token, owned_bits, *, compact):
    cfg = boolean_config(program)
    if (level_token != "FunctLevelMan21_0" or not owned_bits or not cfg.input_image_stable
            or cfg.native_expression_edges or cfg.word_objects or program.tm3dq16t
            or any((program.subroutines, program.communications, program.registers, program.counters,
                    program.drums, program.shift_bit_registers, program.step_counters, program.rtcs, program.schedules))
            or has_indexed(program) or sampled_memory(program.rungs)):
        return program
    rungs = program.rungs
    if any(M_GROUP.search(line) for rung in rungs[:-1] for line in rung):
        return program
    mirror = _output_mirror(rungs, set(owned_bits))
    if mirror is None:
        return program
    q, cells = mirror
    scratch = set(cells[:3])
    edge_pair = _edge_pair(rungs[:-4], scratch)
    if edge_pair is None:
        return program
    index, (first, edge_a), (second, edge_b), target, removed = edge_pair
    if edge_a == edge_b:
        return program
    origins = program.metadata.get("rung_origins")
    mapped = _mapped_origins(origins, index, (first, second), len(cells), compact=compact)
    if origins is not None and mapped is None:
        return program

    edges = [[*rungs[index][:2], f"ANDR {source}", f"{coil} {target}"]
             for source, coil in ((edge_a, "ST"), (edge_b, "S"))]
    outputs = rungs[-4:]
    if compact:
        outputs = [[rungs[-4 + offset][0] if offset < 3 else f"LD {_cell(cell)}", f"ST %Q0.{q + offset}"]
                   for offset, cell in enumerate(cells)]
    # Leave the same unconditional timer diagnostic at the boundary. It
    # follows the same proved timer visit and has no effect on a private bit.
    stop = len(rungs) - 4
    if len(rungs[stop - 1]) == 2 and rungs[stop - 1][0] == "LD 1" and TIMER_VALUE_STORE.fullmatch(rungs[stop - 1][1]):
        stop -= 1
    if index + 2 > stop:
        return program
    prefix = [rung for position, rung in enumerate(rungs[:index]) if position not in (first, second)]
    changed_prefix = [*prefix, *edges, *rungs[index + 2:stop]]
    changed = [*changed_prefix, *rungs[stop:-4], *outputs]
    if sum(map(len, changed)) > MAX_TASK_INSTRUCTIONS:
        return program
    if compact:
        survivors = [cell for cell in cells if cell not in removed]
        relocation = dict(zip(survivors, cells))
        relocated = {old for old, new in relocation.items() if old != new}
        logical_candidate = copy(program)
        logical_candidate.rungs = changed
        try:
            defined_before = _defined_at_output(program, len(rungs) - 4, relocated)
            defined_after = _defined_at_output(logical_candidate, len(changed) - len(outputs), relocated)
        except CompileError:
            return program
        if not set(cells[3:]) <= defined_before & defined_after:
            return program
    # The tail redefines these private cells with unlabelled, unconditional
    # STs before reading the packed image. A comparison fault exits before
    # those cells can be read. In memory mode the tail proof also validates
    # removing these redefinitions and reading no scratch cell at all.
    private = [_cell(cell) for cell in cells[:3]]
    ton = sorted(timer for timer, config in program.timers.items()
                 if config.kind == "TON" and not config.retentive and not config.dynamic_preset)
    prefix_scope = {"private_bits": private, "dead_bits": private, "ton_indices": ton, "forward_jumps": True,
                    "instruction_limit": MAX_INSTRUCTION_LIMIT}
    checks = {}
    result = copy(program)
    family = NATIVE_BIT_COMPACTION_PROOFS if compact else NATIVE_EDGE_SCAN_PROOFS
    result.metadata = {**program.metadata, family: checks}
    fragments = [(rungs[:stop], changed_prefix, prefix_scope)]
    if compact:
        tail_scope = {"private_bits": private, "dead_bits": private, "known_bits": [_cell(cell) for cell in cells[3:]]}
        fragments.append((rungs[-4:], outputs, tail_scope))
    for before, after, scope in fragments:
        proof = prove_series(before, after, **scope, node_limit=30_000, operation_limit=160_000)
        if not accept_rewrite(checks, proof, before, after, **scope):
            return result

    result.rungs = changed
    if compact:
        result.rungs = [[M_CELL.sub(lambda match: _cell(relocation.get(int(match[1]), int(match[1]))), line)
                         for line in rung] for rung in changed]
        result.symbols = {M_CELL.sub(lambda match: _cell(relocation.get(int(match[1]), int(match[1]))), address): name
                          for address, name in program.symbols.items()
                          if not ((match := M_CELL.fullmatch(address)) and int(match[1]) in removed)}
        result._compiler_owned_bits = frozenset(relocation.get(cell, cell) for cell in program._compiler_owned_bits
                                                if cell not in removed)
    else:
        checks["instructions_removed"] = sum(map(len, rungs)) - sum(map(len, changed))
    if mapped is not None:
        edge_origins, output_origins = mapped
        result.metadata["rung_origins"] = [
            *(origin for position, origin in enumerate(origins[:index]) if position not in (first, second)),
            *edge_origins, *origins[index + 2:-4], *output_origins,
        ]
    if compact:
        result = _reuse_proved_conflict(result, relocation[int(target[2:])], set(relocation.values()),
                                        len(cells), checks)
        checks["removed_bits"] = len(memory_bits_used(program)) - len(memory_bits_used(result))
    return result
