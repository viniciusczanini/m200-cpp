"""Remove proved private no-ops while virtual ownership is still available."""

from collections import Counter
import re

from .bits import signed_pattern
from .boolean_banks import config as boolean_config
from .boolean_graph import or_mask
from .indexed import has_indexed
from .edges import OPS as EDGE_OPS, sampled_memory
from .model import fail
from .numeric import is_serial_output_timer_move, is_serial_packed_clear, is_serial_timer_value_move
from .series_proof import INSTRUCTION_LIMIT, INPUT_IMAGE_LOAD, accept_rewrite, prove_series, word_comparison

COPY = re.compile(r"\[\s*(%MW[0-9]+)\s*:=\s*(%MW[0-9]+)\s*\]")
SHARED_VIEW = re.compile(r"%M(?:[0-9]+:[0-9]+|W[0-9]+:X[0-9]+)")


def attach_native_or_labels(program, registers, members, groups, reference):
    """Move a dead synthetic label anchor to its native OR rung before allocation."""
    if program.communications or groups:
        return
    rungs = program.rungs
    candidates = {}
    for index, (anchor, following) in enumerate(zip(rungs, rungs[1:])):
        if (len(anchor) != 3 or not re.fullmatch(r"%L(?:0|[1-9][0-9]*):", anchor[0])
                or anchor[1] != "LD 0" or not anchor[2].startswith("ST ")
                or following[0].startswith("%L") or not or_mask(following)):
            continue
        target = anchor[2][3:]
        register = registers.get(target)
        if (register and register.kind == "bool" and register.width == 1
                and not register.persistent and members.get(target) == (target, 0)):
            candidates[index] = target
    if not candidates or has_indexed(program) or sampled_memory(rungs):
        return
    # The virtual scratch has no addressable packed view. Physical packed
    # spans remain reserved and cannot alias a scratch removed here.
    uses = Counter(ref for rung in rungs for line in rung for ref in reference.findall(line))
    stores = Counter(candidates.values())
    removed = Counter()
    drop, checks, label_origins = set(), {}, {}
    origins = program.metadata.get("rung_origins")
    for index, target in candidates.items():
        if uses[target] != stores[target]:
            continue
        original = [rungs[index][1:]]
        scope = {"private_bits": [target], "dead_bits": [target]}
        if accept_rewrite(checks, prove_series(original, [], **scope), original, [], **scope):
            label = rungs[index][0]
            rungs[index + 1] = [label, *rungs[index + 1]]
            drop.add(index)
            removed[target] += 1
            if origins is not None:
                label_origins[label[:-1]] = origins[index]
                body_origin = origins[index + 1]
                if locations := body_origin.get("instruction_origins"):
                    origins[index + 1] = {
                        **body_origin, "instruction_origins": [origins[index], *locations],
                    }
    if not checks:
        return
    program.metadata["native_or_label_translation_validation"] = checks
    if not drop:
        return
    if label_origins:
        checks["label_origins"] = label_origins
    program.rungs = [rung for index, rung in enumerate(rungs) if index not in drop]
    if origins is not None:
        program.metadata["rung_origins"] = [origin for index, origin in enumerate(origins) if index not in drop]
    for target, count in removed.items():
        if count == uses[target]:
            registers.pop(target)
            members.pop(target)
            program.symbols.pop(target, None)


def cleanup(program, registers, members, groups, names, constants, reference):
    # Indirect reads can observe a scratch cell or depend on the direct image
    # extent, even when no ordinary reference reads it. Keep their old emission.
    if (
        program.subroutines
        or has_indexed(program)
        or any(SHARED_VIEW.search(line) for rung in program.rungs for line in rung)
    ):
        return
    origins = program.metadata.get("rung_origins")
    if origins is not None and (
        not isinstance(origins, list) or len(origins) != len(program.rungs)
    ):
        fail("invalid source map metadata")

    def private(ref, kind):
        reg = registers.get(ref)
        return (
            reg is not None
            and reg.kind == kind
            and reg.width == 1
            and not reg.persistent
            and ref not in groups
            and members.get(ref) == (ref, 0)
        )

    def drop(indices):
        nonlocal origins
        indices = set(indices)
        program.rungs = [r for i, r in enumerate(program.rungs) if i not in indices]
        if origins is not None:
            origins = [o for i, o in enumerate(origins) if i not in indices]
            program.metadata["rung_origins"] = origins

    copies = []
    bit_copies = 0
    copy_checks = {}
    for i, rung in enumerate(program.rungs):
        if len(rung) != 2:
            continue
        load = rung[0].split(maxsplit=1)
        if len(load) != 2 or load[0] != "LD":
            continue
        source = load[1]
        store = rung[1].split(maxsplit=1)
        if len(store) == 2 and store[0] == "ST":
            dest = store[1]
            if (
                private(source, "bool")
                and private(dest, "bool")
                and names[source] == names[dest]
            ):
                cell = names[source]
                original = [["LD " + cell, "ST " + cell]]
                scope = {"private_bits": [cell], "known_bits": [cell]}
                proof = prove_series(original, [], **scope)
                if accept_rewrite(copy_checks, proof, original, [], **scope):
                    copies.append(i)
                    bit_copies += 1
            continue
        assignment = COPY.fullmatch(rung[1])
        if assignment is None or not (source in ("0", "1") or private(source, "bool")):
            continue
        dest, source = assignment.groups()
        if (
            private(dest, "i16")
            and private(source, "i16")
            and names[dest] == names[source]
        ):
            cell = names[source]
            condition = load[1]
            guard = names.get(condition, condition)
            original = [["LD " + guard, f"[{cell}:={cell}]"]]
            scope = {"private_words": [cell], "known_bits": [guard] if guard != condition else []}
            proof = prove_series(original, [], **scope)
            if accept_rewrite(copy_checks, proof, original, [], **scope):
                copies.append(i)
    # Do this first so an adjacent label anchor can attach to the real body,
    # rather than making an otherwise removable copy into a jump target.
    drop(copies)
    if copy_checks:
        program.metadata["emission_cleanup_translation_validation"] = copy_checks

    references = Counter(
        ref
        for rung in program.rungs
        for line in rung
        for ref in reference.findall(line)
    )
    false_loads = {"LD 0"}
    if "0" in constants:
        false_loads.add("LD " + constants["0"])
    # Native M-edge history belongs to the physical cell, not a virtual root.
    # An unread scratch can still share a cell sampled by such an edge.
    memory_edges = any(
        len(parts) == 2 and parts[0] in EDGE_OPS and re.fullmatch(r"%M[0-9]+", parts[1])
        for rung in program.rungs
        for line in rung
        for parts in [line.split(maxsplit=1)]
    )
    candidates = {}
    for i, rung in enumerate(program.rungs):
        if (
            not memory_edges
            and len(rung) == 3
            and re.fullmatch(r"%L(?:0|[1-9][0-9]*):", rung[0])
            and rung[1] in false_loads
            and rung[2].startswith("ST ")
        ):
            target = rung[2][3:]
            if private(target, "bool"):
                candidates[i] = target
    stores = Counter(candidates.values())
    anchors, label_origins, anchor_checks = [], {}, {}
    for i, target in candidates.items():
        if references[target] != stores[target] or i + 1 == len(program.rungs):
            continue
        following = program.rungs[i + 1]
        if following[0].split(maxsplit=1)[0] not in ("LD", "LDN"):
            continue
        guard = program.rungs[i][1].split()[1]
        guard = names.get(guard, guard)
        cell = names[target]
        original = [["LD " + guard, "ST " + cell]]
        scope = {
            "private_bits": [cell],
            "dead_bits": [cell],
            "known_bits": [guard] if guard.startswith("%M") else [],
        }
        if not accept_rewrite(anchor_checks, prove_series(original, [], **scope), original, [], **scope):
            continue
        # Both fallthrough and every jump to the old anchor now reach the
        # same unconditional load, with its operand order unchanged.
        label = program.rungs[i][0]
        following.insert(0, label)
        anchors.append(i)
        if origins is not None:
            label_origins[label[:-1]] = origins[i]
    dropped_targets = {candidates[i] for i in anchors}
    drop(anchors)
    if anchor_checks:
        program.metadata["label_anchor_translation_validation"] = anchor_checks
    used = {
        ref
        for rung in program.rungs
        for line in rung
        for ref in reference.findall(line)
    }
    for target in dropped_targets - used:
        registers.pop(target)
        for ref, (owner, _) in list(members.items()):
            if owner == target:
                members.pop(ref)
                program.symbols.pop(ref, None)
    if copies or anchors:
        program.metadata["emission_cleanup"] = {
            "private_i16_self_copies": len(copies) - bit_copies,
            "label_anchors": len(anchors),
            "label_origins": label_origins,
            "method": "post-allocation physical identity plus virtual ownership; direct private scalars; no indexed/shared views or SR",
        }
        if bit_copies:
            program.metadata["emission_cleanup"]["private_bool_self_copies"] = bit_copies

    _shorten_dominated_guards(program, origins, lambda ref: private(ref, "bool"))


def _shorten_dominated_guards(program, origins, private_bit):
    """Remove repeated permission/conflict reads after a proved definition."""
    if program.communications or not boolean_config(program).input_image_stable:
        return
    rungs = program.rungs
    checks = {}
    ton_indices = tuple(
        index for index, timer in program.timers.items()
        if timer.kind == "TON" and not (timer.retentive or timer.dynamic_preset)
    )
    scope = {"ton_indices": ton_indices}
    for index, rung in enumerate(rungs):
        if (len(rung) != 5 or not rung[0].startswith("LD ")
                or not (comparison := word_comparison(rung[0][3:])) or comparison[2] != "="
                or not rung[1].startswith("AND ") or not private_bit(rung[1][4:])
                or not rung[2].startswith("AND ") or not INPUT_IMAGE_LOAD.fullmatch("LD " + rung[2][4:])
                or not rung[3].startswith("ANDN ") or not private_bit(rung[3][5:])
                or not rung[4].startswith("ST ") or not private_bit(rung[4][3:])):
            continue
        conflict_definition = "ST " + rung[3][5:]
        remaining = INSTRUCTION_LIMIT - len(rung)
        for start in range(index - 1, -1, -1):
            previous = rungs[start]
            remaining -= len(previous)
            if remaining < 0:
                break
            if previous[-1] != conflict_definition:
                continue
            # Preserve every operation between the definition and consumer.
            # Labels, jumps, and effects beyond the proof's model reject it.
            original = rungs[start:index + 1]
            short = [*rung[:2], rung[-1]]
            candidate = [*original[:-1], short]
            if accept_rewrite(checks, prove_series(original, candidate, **scope), original, candidate, **scope):
                rungs[index] = short
                if origins is not None and (source := origins[index].get("instruction_origins")):
                    origins[index] = {**origins[index], "instruction_origins": [*source[:2], source[-1]]}
            break
    if checks:
        program.metadata["dominated_guard_translation_validation"] = checks


WORD_LITERAL = re.compile(r"\[%MW([0-9]{1,4}):=(-?[0-9]+)\]")
WORD_PAIR_GUARD = re.compile(r"LD (?:1|%M[0-9]+)|LDN? %I0\.(?:[0-9]|1[0-9]|2[0-3])")


def join_literal_word_pairs(program):
    """Join adjacent literal stores from the same scan path into one MD write."""
    if program.subroutines or program.communications or not boolean_config(program).input_image_stable:
        return

    rungs = program.rungs
    origins = program.metadata.get("rung_origins")
    if origins is not None and (
        not isinstance(origins, list) or len(origins) != len(rungs)
    ):
        fail("invalid source map metadata")

    joined, joined_origins = [], []
    checks = {}
    index = 0
    while index < len(rungs):
        first = rungs[index]
        origin = origins[index] if origins is not None else None
        if index + 1 < len(rungs) and len(first) == 2 and WORD_PAIR_GUARD.fullmatch(first[0]):
            second = rungs[index + 1]
            if len(second) == 2 and second[0] == first[0]:
                low = WORD_LITERAL.fullmatch(first[1])
                high = WORD_LITERAL.fullmatch(second[1])
                if low and high:
                    address = int(low[1])
                    # A label on either rung breaks the pair. An aligned write
                    # touches exactly the same two words, with no intervening read.
                    if address % 2 == 0 and address < 7999 and int(high[1]) == address + 1:
                        raw = (int(high[2]) << 16) | (int(low[2]) & 0xFFFF)
                        candidate = [first[0], f"[%MD{address}:={signed_pattern(raw, 'i32')}]"]
                        original = [first, second]
                        proof = prove_series(original, [candidate])
                        if accept_rewrite(checks, proof, original, [candidate]):
                            first = candidate
                            index += 1
        joined.append(first)
        if origins is not None:
            joined_origins.append(origin)
        index += 1

    if checks:
        program.metadata["literal_word_pair_translation_validation"] = checks
    if len(joined) != len(rungs):
        program.rungs = joined
        if origins is not None:
            program.metadata["rung_origins"] = joined_origins
        program.metadata["literal_word_pairs_fused"] = len(rungs) - len(joined)


def join_timer_value_moves(program):
    """Share one unconditional load across three ordered timer-value stores."""
    if program.subroutines or program.communications or not boolean_config(program).input_image_stable:
        return

    rungs = program.rungs
    origins = program.metadata.get("rung_origins")
    if origins is not None and (not isinstance(origins, list) or len(origins) != len(rungs)):
        fail("invalid source map metadata")
    joined, joined_origins = [], []
    checks = {}
    index = 0
    while index < len(rungs):
        original = rungs[index:index + 3]
        if len(original) == 3 and all(len(rung) == 2 and rung[0] == "LD 1" for rung in original):
            candidate = ["LD 1", "OPER " + original[0][1], "OPER " + original[1][1], original[2][1]]
            if is_serial_timer_value_move(candidate) and accept_rewrite(
                checks, prove_series(original, [candidate]), original, [candidate],
            ):
                joined.append(candidate)
                if origins is not None:
                    first, second, third = origins[index:index + 3]
                    joined_origins.append({
                        **first,
                        "instruction_origins": [first, first, second, third],
                    })
                index += 3
                continue
        joined.append(rungs[index])
        if origins is not None:
            joined_origins.append(origins[index])
        index += 1
    if checks:
        program.metadata["timer_value_series_translation_validation"] = checks
    if len(joined) != len(rungs):
        program.rungs = joined
        if origins is not None:
            program.metadata["rung_origins"] = joined_origins


OUTPUT_MIRROR_LOAD = re.compile(r"LD (%M[0-9]+)")
OUTPUT_MIRROR_STORE = re.compile(r"ST %Q0\.([0-9]|1[0-5])")
OUTPUT_WORD_EQUALITY = re.compile(r"LD \[\s*(%MW[0-9]+)\s*=\s*-?[0-9]+\s*\]")


def mirror_placement(colors, movable):
    """Align an ordered span by permuting whole existing scratch colors."""
    base = colors[0] - colors[0] % 8
    if len(set(colors)) != len(colors) or base + len(colors) > 1024:
        return None
    placement, occupied = {}, {}
    for offset, color in enumerate(colors):
        current = placement.get(color, color)
        desired = base + offset
        if current == desired:
            continue
        if current not in movable or desired not in movable:
            return None
        occupant = occupied.get(desired, desired)
        placement[color], placement[occupant] = desired, current
        occupied[desired], occupied[current] = color, occupant
    return base, placement


def _verified_mirror_placement(colors, movable, validation):
    plan = mirror_placement(colors, movable)
    if plan is None:
        return None
    base, moves = plan
    packed_colors = list(range(base, base + len(colors)))
    actual_colors = [moves.get(color, color) for color in colors]
    # The local rung proof uses the proposed packed coordinates as its inputs.
    # Check independently that recoloring realizes those coordinates without
    # collapsing or moving any other live or reserved bit class.
    if set(moves) != set(moves.values()) or not moves.keys() <= movable:
        reason = "color moves are not a permutation of movable cells"
    elif base < 0 or base % 8 or packed_colors[-1] >= 1024 or actual_colors != packed_colors:
        reason = "packed sources do not match the relocated cells"
    else:
        return plan
    validation.setdefault("placement_counterexamples", []).append({
        "reason": reason, "original_colors": colors, "candidate_colors": actual_colors,
        "packed_colors": packed_colors, "moves": moves,
    })
    return None


def pack_comparison_output_tail(program, eligible, movable, mapping, live_on_entry):
    """Reuse scan-dead BOOL cells to prepare a packed terminal output write."""
    tail = []
    channel = None
    for rung in reversed(program.rungs):
        if len(rung) != 2 or not (store := OUTPUT_MIRROR_STORE.fullmatch(rung[1])):
            break
        output = int(store[1])
        if channel is not None and output != channel - 1:
            break
        load = OUTPUT_MIRROR_LOAD.fullmatch(rung[0])
        equality = OUTPUT_WORD_EQUALITY.fullmatch(rung[0])
        if not (equality or load and load[1] in eligible):
            break
        tail.append((rung, equality[1] if equality else None, load[1] if load else None))
        channel = output
    if not tail or channel % 8:
        return False
    tail.reverse()
    comparisons = [rung for rung, word, _ in tail if word is not None]
    prepared = len(comparisons)
    mirrors = [ref for _, _, ref in tail[prepared:]]
    if (not comparisons or len(mirrors) < 2 or not all(mirrors)
            or len({word for _, word, _ in tail[:prepared]}) != 1):
        return False
    mirror_colors = [mapping[ref] for ref in mirrors]
    if not set(mirror_colors) <= movable:
        return False
    entry_colors = {mapping[ref] for ref in live_on_entry if ref in eligible}
    available = sorted(movable - entry_colors - set(mirror_colors))
    if len(available) < prepared:
        return False
    checks = {}
    placement = _verified_mirror_placement([*available[:prepared], *mirror_colors], movable, checks)
    if placement is None:
        if checks:
            program.metadata["comparison_output_tail_translation_validation"] = checks
        return False
    base, moves = placement
    scratch = [f"%M{base + i}" for i in range(prepared)]
    loaded = [f"%M{base + i}" for i in range(prepared, len(tail))]
    original = [
        *comparisons,
        *[[f"LD {bit}", rung[1]] for bit, (rung, _, _) in zip(loaded, tail[prepared:])],
    ]
    candidate = [
        *[[rung[0], f"ST {bit}"] for rung, bit in zip(comparisons, scratch)],
        ["LD 1", f"[%Q0.{channel}:{len(tail)}:=%M{base}:{len(tail)}]"],
    ]
    scope = {"known_bits": loaded, "private_bits": scratch, "dead_bits": scratch}
    proved = accept_rewrite(checks, prove_series(original, candidate, **scope), original, candidate, **scope)
    program.metadata["comparison_output_tail_translation_validation"] = checks
    if not proved:
        return False
    for ref in eligible:
        mapping[ref] = moves.get(mapping[ref], mapping[ref])
    movable.difference_update(range(base, base + len(tail)))
    program.rungs[-len(tail):] = candidate
    origins = program.metadata.get("rung_origins")
    if origins is not None:
        locations = origins[-len(tail):]
        origins[-len(tail):] = [*locations[:prepared], {**locations[0], "coalesced_origins": locations}]
    checks["scratch_cells"] = scratch
    checks["rungs_removed"] = len(original) - len(candidate)
    return bool(moves)


def pack_output_mirrors(program, registers, groups, mapping, *, swap_colors, live_on_entry=None):
    """Pack adjacent embedded output writes from compiler-owned scalar BOOLs."""
    rungs = program.rungs
    if (program.subroutines or program.communications or program.schedules or program.drums
            or has_indexed(program) or sampled_memory(rungs)
            or any(SHARED_VIEW.search(line) for rung in rungs for line in rung)):
        return False
    eligible = {ref for ref, reg in registers.items()
                if reg.kind == "bool" and reg.width == 1 and ref not in groups}
    movable = {mapping[ref] for ref in eligible if not registers[ref].persistent} if swap_colors else set()
    # A contiguous group can share one of these colors on disjoint paths.
    # Preserve the group's full span and keep all its coordinates fixed.
    for ref, reg in registers.items():
        if reg.bank == "bit" and ref not in eligible:
            movable.difference_update(range(mapping[ref], mapping[ref] + reg.width))
    recolored = (
        pack_comparison_output_tail(program, eligible, movable, mapping, live_on_entry)
        if swap_colors and live_on_entry is not None else False
    )

    def mirror(rung):
        if len(rung) == 2:
            load, store = OUTPUT_MIRROR_LOAD.fullmatch(rung[0]), OUTPUT_MIRROR_STORE.fullmatch(rung[1])
            if load and store and load[1] in eligible:
                return load[1], int(store[1])
        return None, None

    origins = program.metadata.get("rung_origins")
    joined, joined_origins, checks = [], [], {}
    index = 0
    while index < len(rungs):
        first, channel = mirror(rungs[index])
        sources = [first] if first and channel % 8 == 0 else []
        if sources:
            for following in rungs[index + 1:index + 16 - channel]:
                source, output = mirror(following)
                if output != channel + len(sources):
                    break
                sources.append(source)
        if len(sources) > 1 and (
            plan := _verified_mirror_placement([mapping[ref] for ref in sources], movable, checks)
        ):
            base, placement = plan
            width = len(sources)
            known = [f"%M{base + offset}" for offset in range(width)]
            original = [[f"LD {bit}", f"ST %Q0.{channel + offset}"] for offset, bit in enumerate(known)]
            candidate = ["LD 1", f"[%Q0.{channel}:{width}:=%M{base}:{width}]"]
            if accept_rewrite(checks, prove_series(original, [candidate], known_bits=known),
                              original, [candidate], known_bits=known):
                if placement:
                    for ref in eligible:
                        mapping[ref] = placement.get(mapping[ref], mapping[ref])
                    recolored = True
                movable.difference_update(range(base, base + width))
                joined.append(candidate)
                if origins is not None:
                    locations = origins[index:index + width]
                    joined_origins.append({**locations[0], "coalesced_origins": locations})
                index += width
                continue
        joined.append(rungs[index])
        if origins is not None:
            joined_origins.append(origins[index])
        index += 1
    if checks:
        checks["rungs_removed"] = len(rungs) - len(joined)
        program.metadata["packed_output_translation_validation"] = checks
    if len(joined) != len(rungs):
        program.rungs = joined
        if origins is not None:
            program.metadata["rung_origins"] = joined_origins
    return recolored


def join_output_timer_moves(program):
    """Preserve the packed Q write before the ordered timer-value reads."""
    if program.subroutines or program.communications or not boolean_config(program).input_image_stable:
        return
    rungs = program.rungs
    origins = program.metadata.get("rung_origins")
    checks = {}
    for index in reversed(range(len(rungs) - 1)):
        output, timers = rungs[index:index + 2]
        if len(output) != 2 or output[0] != "LD 1" or not is_serial_timer_value_move(timers):
            continue
        candidate = [output[0], "OPER " + output[1], *timers[1:]]
        if not is_serial_output_timer_move(candidate):
            continue
        original = [output, timers]
        if not accept_rewrite(checks, prove_series(original, [candidate]), original, [candidate]):
            continue
        rungs[index:index + 2] = [candidate]
        if origins is not None:
            output_origin, timer_origin = origins[index:index + 2]
            output_locations = output_origin.get("coalesced_origins", [output_origin])
            timer_locations = timer_origin.get("instruction_origins", [timer_origin] * 4)[-3:]
            origins[index:index + 2] = [{
                **output_locations[0],
                "coalesced_origins": output_locations + timer_locations,
                "instruction_origins": [output_locations[0]] * 2 + timer_locations,
            }]
        checks["rungs_removed"] = checks.get("rungs_removed", 0) + 1
    if checks:
        program.metadata["output_timer_series_translation_validation"] = checks


def join_run_packed_clears(program, generated_origin):
    """Share the RUN contact across two generated clears of disjoint banks."""
    origins = program.metadata["rung_origins"]
    rungs = program.rungs
    checks = {}
    for index, (first, second) in enumerate(zip(rungs, rungs[1:])):
        if origins[index:index + 2] != [generated_origin, generated_origin]:
            break
        if len(first) != 2 or len(second) != 2 or first[0] != second[0] or first[0] != "LD %S13":
            continue
        candidate = [first[0], "OPER " + first[1], second[1]]
        if not is_serial_packed_clear(candidate):
            continue
        original = [first, second]
        if accept_rewrite(checks, prove_series(original, [candidate]), original, [candidate]):
            rungs[index:index + 2] = [candidate]
            origins[index:index + 2] = [generated_origin]
            checks["rungs_removed"] = 1
            break
    if checks:
        program.metadata["run_packed_pair_translation_validation"] = checks
