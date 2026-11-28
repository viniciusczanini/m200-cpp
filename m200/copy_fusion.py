"""Fuse unique private copies without moving observable reads across effects."""

import re
from bisect import bisect_right
from collections import Counter
from dataclasses import replace
from operator import and_, or_, xor
from .model import CompileError, fail, merge_rung_origins
from .edges import SERIES, sampled_memory
from .boolean_graph import or_mask, or_reset, parallel_word, serial_bool_word, xor_series
from .flow import ENDS, JUMPS
from .numeric import is_operation, is_serial_word_increment
from .indexed import has_indexed
from .series_proof import (
    COMPARISON, INPUT_IMAGE_LOAD, INPUT_IMAGE_READS, INSTRUCTION_LIMIT,
    TIMER_BLOCK, TIMER_CONTACT, WORD,
    Proof, accept_rewrite, addition_sources, dword_absolute,
    prove_register_comparison, prove_scan_capture, prove_series,
    prove_transfer, timer_input_contact, word_addition, word_conversion, word_logic,
    word_product, word_shift, word_span,
)

WORD_ASSIGN = re.compile(r"\[\s*(%(?:MW|MD|MF)[0-9]+|%TM[0-9]+\.P)\s*:=\s*(.*?)\s*\]")
PURE_BIT = re.compile(r"%(?:M[0-9]+|I0\.[0-9]+|Q0\.[0-9]+|S(?:13|20)|MW[0-9]+:X[0-9]+)")
PACKED_MEMORY = re.compile(r"%M([0-9]+):[0-9]+")
PHYSICAL_MEMORY_BIT = re.compile(r"%M(0|[1-9][0-9]{0,3})")
SAMPLED_REQUEST_CONTEXT_LIMIT = 64
WIDE_CONTEXT_PROOF_NODES = 8192
MASK_OPERATIONS = {"AND": and_, "OR": or_, "XOR": xor}


def merge_word_masks(inner, outer, temporary):
    if inner is None or outer is None or inner.operator != outer.operator:
        return None
    combine = MASK_OPERATIONS.get(inner.operator)
    if combine is None:
        return None
    source, first = inner.operands
    intermediate, second = outer.operands
    if (isinstance(source, str) and intermediate == temporary
            and isinstance(first, int) and isinstance(second, int)
            and -32768 <= first < 32768 and -32768 <= second < 32768):
        return f"{source} {inner.operator} {combine(first, second)}"
    return None


def fuse(program, registers, members, groups, reference, live_out, *, native_inverse_coils=True,
         owned_word_constants=None, native_public_or=False):
    def owner(ref):
        return members.get(ref, (ref, 0))[0]

    def refs(rung):
        return Counter(owner(ref) for line in rung for ref in reference.findall(line))

    counts = refs([line for rung in program.rungs for line in rung])
    direct_word_storage = not (program.subroutines or has_indexed(program))
    direct_register_snapshots = direct_word_storage and not any(
        re.search(r"%MW[0-9]+:X[0-9]+", line)
        for rung in program.rungs
        for line in rung
    )
    sampled = sampled_memory(program.rungs)
    direct_bit_snapshots = direct_register_snapshots and not sampled and not any(
        PACKED_MEMORY.search(line) for rung in program.rungs for line in rung
    )

    def compiler_scalar(ref, bank):
        reg = registers.get(ref)
        return (
            reg is not None
            and owner(ref) == ref
            and ref not in groups
            and reg.bank == bank
            and reg.width == (1 if reg.kind in ("bool", "i16") else 2)
        )

    def temporary(ref, bank):
        return compiler_scalar(ref, bank) and not registers[ref].persistent

    def pure(value):
        return value in ("0", "1") or PURE_BIT.fullmatch(value) is not None

    def bits(line):
        parts = line.split(maxsplit=1)
        return parts if len(parts) == 2 else ("", "")

    def inverse_load(line):
        op, arg = bits(line)
        if op not in ("LD", "LDN") or arg.startswith("["):
            return None
        if arg in ("0", "1"):
            return "LD 1" if (arg == "1") == (op == "LDN") else "LD 0"
        return ("LDN " if op == "LD" else "LD ") + arg

    def bounded(rung):
        if not all(bits(line)[0] in SERIES for line in rung[:-1]):
            return True
        width = sum(2 if bits(line)[1].startswith("[") else 1 for line in rung[:-1])
        return width <= (9 if is_operation(rung[-1]) else 10)

    validation = {"proved": 0, "inconclusive": 0, "disproved": 0, "counterexamples": []}
    numeric_validation = {}
    mask_validation = {}
    contextual_numeric_validation = {}
    owned_counter_validation = {}
    serial_numeric_validation = {}
    word_selector_validation = {}
    word_capture_validation = {}
    transfer_validation = {}
    register_validation = {}
    branch_validation = {}
    arming_guard_validation = {}
    arming_load_validation = {}
    sampled_request_validation = {}
    timer_validation = {}
    public_or_validation = {}
    reduced_word_origins = {}

    def preserves_native_contacts(rung, replacement):
        # These native layouts qualify specific contact banks and coil types.
        # Keep their separate captures or copies when a substitution leaves
        # the qualified layout.
        return all(not layout(rung) or layout(replacement) for layout in (xor_series, or_mask))

    def certify_transfer(a, b, replacement, temp, direction):
        if not all(preserves_native_contacts(rung, replacement) for rung in (a, b)):
            return None
        known = (
            sorted(ref for ref in refs(a + b + replacement) if compiler_scalar(ref, "bit"))
            if direct_bit_snapshots else []
        )
        scope = {"temporary": temp, "direction": direction, "known_bits": known}
        proof = (
            Proof("inconclusive", "memory edge observes the latch at scan entry")
            if temp in sampled else prove_transfer(a, b, replacement, **scope)
        )
        if accept_rewrite(transfer_validation, proof, [a, b], [replacement], **scope):
            return replacement
        return None

    def validate_series(original, candidate, dead, *, checks=validation, **context):
        references = refs([line for rung in original + candidate for line in rung])
        known = sorted(ref for ref in references if compiler_scalar(ref, "bit"))
        private = [ref for ref in known if context.get("ton_indices") or not registers[ref].persistent]
        # Persistent private BOOLs still have their final and faulting
        # state compared. Only timer proofs can move their internal write
        # across an independent timer update.
        scope = {"private_bits": private, "dead_bits": list(dead), "known_bits": known, **context}
        proof = (
            prove_series(original, candidate, **scope) if direct_bit_snapshots
            else Proof("inconclusive", "shared or indexed memory or a sampled memory edge")
        )
        return accept_rewrite(checks, proof, original, candidate, **scope)

    def certify(a, b, replacement, *dead):
        if (all(preserves_native_contacts(rung, replacement) for rung in (a, b))
                and validate_series([a, b], [replacement], dead)):
            return replacement
        return None

    def unused_after(window, dead, end):
        used = refs([line for rung in window for line in rung])
        return all(
            temporary(ref, "bit") and (counts[ref] == used[ref] or ref not in live_out[end])
            for ref in dead
        )

    def reduce_timer_outputs(window, end):
        count = len(window) // 2
        candidate, dead, timers = [], [], []
        for block, action in zip(window[:count], window[count:]):
            if len(block) != 7 or len(action) != 2 or block[2:5] != ["IN", "OUT_BLK", "LD Q"]:
                return None
            identity = TIMER_BLOCK.fullmatch(block[0])
            store, scratch = bits(block[5])
            coil, destination = bits(action[1])
            if (
                not identity or not TIMER_CONTACT.fullmatch(block[1])
                or store != "ST" or action[0] != "LD " + scratch or coil not in ("ST", "S", "R")
                or (count == 2 and (coil == "ST" or not compiler_scalar(destination, "bit")))
            ):
                return None
            index = int(identity[1])
            config = program.timers.get(index)
            if config is None or config.kind != "TON" or config.retentive or config.dynamic_preset:
                return None
            candidate.append([*block[:5], action[1], block[-1]])
            timers.append(index)
            dead.append(scratch)
        if len(set(timers)) != count or not unused_after(window, dead, end):
            return None
        if not validate_series(window, candidate, dead, checks=timer_validation, ton_indices=timers):
            return None
        timer_validation["rungs_removed"] = timer_validation.get("rungs_removed", 0) + count
        return candidate

    def reduce_complementary_branches(tail, origins, end):
        # A AND NOT B and NOT A AND B can write one private result in order.
        # The first coil initializes it on every scan, the second only sets it.
        left, right, joined = tail[-3:]
        if any(len(rung) != 3 for rung in (left, right, joined)) or origins[-3:] != [origins[-1]] * 3:
            return None
        op, a = bits(left[0])
        contact, b = bits(left[1])
        store, lhs = bits(left[2])
        right_store, rhs = bits(right[2])
        action, result = bits(joined[2])
        if (
            (op, contact, store, right_store, action) != ("LD", "ANDN", "ST", "ST", "STN")
            or right[:2] != ["LDN " + a, "AND " + b]
            or joined[:2] != ["LDN " + lhs, "ANDN " + rhs]
            or len({lhs, rhs, result}) != 3 or not temporary(result, "bit")
        ):
            return None
        original = tail[-3:]
        dead = [lhs, rhs]
        if len(tail) == 4 and origins[0] == origins[-1] and len(tail[0]) == 2:
            capture = tail[0]
            load, source = bits(capture[0])
            if (load == "LD" and capture[1] == "ST " + a and counts[a] == 3
                    and temporary(a, "bit") and a not in {lhs, rhs, result}):
                original, dead, a = tail, [a, *dead], source
        if not unused_after(original, dead, end):
            return None
        # The proof must permit the eager XOR contact and the single final
        # store. Other operand shapes keep the existing short-circuit path.
        candidate = [["LD " + a, "XOR " + b, "ST " + result]]
        if xor_series(candidate[0]) and validate_series(
            original, candidate, dead, checks=branch_validation,
        ):
            return len(original), candidate
        candidate = [["LD " + a, "ANDN " + b, "ST " + result],
                     ["LDN " + a, "AND " + b, "S " + result]]
        if validate_series(original, candidate, dead, checks=branch_validation):
            return len(original), candidate
        return None

    def reduce_else_action(tail, end):
        # Leave the branch predicate's reads in their original order. Move the
        # inverted guard after that predicate only when the proof allows it.
        inverse, predicate, joined, action = tail
        if len(inverse) != 2 or len(predicate) < 3 or len(joined) != 3 or len(action) != 2:
            return None
        load, source = bits(inverse[0])
        store, inverted = bits(inverse[1])
        guard_store, guard = bits(predicate[-1])
        join_store, condition = bits(joined[-1])
        coil, _ = bits(action[1])
        if (
            (load, store, guard_store, join_store) != ("LDN", "ST", "ST", "ST")
            or joined[:2] != ["LD " + inverted, "AND " + guard]
            or action[0] != "LD " + condition or coil not in ("S", "R")
            or len({inverted, guard, condition}) != 3
        ):
            return None
        dead = [inverted, guard, condition]
        candidate = [*predicate[:-1], "ANDN " + source, action[1]]
        if (bounded(candidate) and unused_after(tail, dead, end)
                and validate_series(tail, [candidate], dead, checks=branch_validation)):
            return 4, [candidate]
        return None

    def parallel_word_guard(inputs, comparison, action):
        if len(inputs) != 4:
            return None
        conditionals = [bits(line) for line in inputs[:3]]
        if [op for op, _ in conditionals] != ["LD", "AND", "ANDN"]:
            return None
        first, second, third = (address for _, address in conditionals)
        # Preserve the numeric read first. De Morgan's rule only rearranges
        # stable embedded inputs, which cannot introduce an earlier fault.
        candidate = [comparison, "AND( " + third, "ORN " + first, "ORN " + second, ")", action]
        return candidate if parallel_word(candidate) else None

    def join_native_word_rungs(rungs, origins):
        joined, locations = [], []
        index = 0
        while index < len(rungs):
            first = rungs[index]
            if index + 1 < len(rungs):
                action = rungs[index + 1]
                candidate, dead, checks = None, (), validation
                if len(first) == len(action) == 2 and first[0].startswith("LD "):
                    first_origin, action_origin = origins[index:index + 2]
                    same_line = first_origin == action_origin or (
                        first_origin and action_origin
                        and "file" in first_origin and "line" in first_origin
                        and first_origin["file"] == action_origin.get("file")
                        and first_origin["line"] == action_origin.get("line")
                    )
                    guard = first[0][3:]
                    if (
                        same_line and action[0] == "LDN " + guard
                        and (compiler_scalar(guard, "bit") or INPUT_IMAGE_LOAD.fullmatch(first[0]))
                    ):
                        selector = [first[0], "OPER " + first[1], "N", action[1]]
                        if serial_bool_word(selector):
                            candidate, checks = selector, word_selector_validation
                elif len(first) == 4 and len(action) == 3:
                    coil, scratch = bits(first[-1])
                    if (
                        coil == "STN" and action[1] == "AND " + scratch
                        and temporary(scratch, "bit") and counts[scratch] == 2
                    ):
                        candidate = parallel_word_guard(first, action[0], action[-1])
                        dead = (scratch,)
                if candidate and validate_series([first, action], [candidate], dead, checks=checks):
                    counts.subtract(refs(first))
                    counts.subtract(refs(action))
                    counts.update(refs(candidate))
                    joined.append(candidate)
                    location = origins[index + 1]
                    if dead:
                        guarded_origin = reduced_word_origins.get(action[1], location)
                        if guarded_origin or origins[index]:
                            location = merge_rung_origins(
                                guarded_origin, origins[index],
                                ((0, 0), (1, 2), (1, 0), (1, 1), (1, 3), (0, 2)),
                            ) or location
                    locations.append(location)
                    index += 2
                    continue
            joined.append(first)
            locations.append(origins[index])
            index += 1
        return joined, locations

    def arming_replacement(blocked_test, reset, rearm):
        if (len(blocked_test), len(reset), len(rearm)) != (3, 2, 4):
            return None
        load, permission = bits(blocked_test[0])
        unless, conflict = bits(blocked_test[1])
        inverse_coil, blocked = bits(blocked_test[2])
        first_not, first = bits(rearm[0])
        second_not, second = bits(rearm[1])
        set_coil, armed = bits(rearm[-1])
        if (
            (load, unless, inverse_coil, first_not, second_not, set_coil)
            != ("LD", "ANDN", "STN", "LDN", "ANDN", "S")
            or reset != ["LD " + blocked, "R " + armed]
            or rearm[2] != "ANDN " + blocked
            or len({conflict, blocked, armed}) != 3
            or counts[blocked] != 3 or not temporary(blocked, "bit")
            or not all(compiler_scalar(ref, "bit") for ref in (conflict, armed))
            or not all(INPUT_IMAGE_LOAD.fullmatch("LD " + ref) for ref in (permission, first, second))
        ):
            return None
        reset_guard = ["LDN " + permission, "OR " + conflict, reset[-1]]
        if not or_reset(reset_guard):
            return None
        definitions = (["LD " + first, "AND " + second, "ST " + conflict],
                       ["LD " + second, "AND " + first, "ST " + conflict])
        return definitions, blocked, [reset_guard, [*rearm[:2], "AND " + permission, rearm[-1]]]

    def join_arming_rungs(rungs, origins):
        removed = 0
        index = 0
        while index + 2 < len(rungs):
            old = rungs[index:index + 3]
            if replacement := arming_replacement(*old):
                definitions, blocked, candidate = replacement
                start = next(
                    (i for i in reversed(range(max(0, index - INSTRUCTION_LIMIT), index))
                     if rungs[i] in definitions),
                    None,
                )
                # Include the dominating conflict definition and all effects
                # in between. A label, overwrite or fault can defeat the proof.
                if start is not None and validate_series(
                    rungs[start:index + 3], [*rungs[start:index], *candidate], [blocked],
                    checks=arming_guard_validation,
                ):
                    counts.subtract(refs([line for rung in old for line in rung]))
                    counts.update(refs([line for rung in candidate for line in rung]))
                    rungs[index:index + 3] = candidate
                    origins[index:index + 3] = origins[index + 1:index + 3]
                    removed += 1
                    index += 2
                    continue
            index += 1
        return removed

    def join_arming_loads(rungs, origins):
        removed = 0
        for index in reversed(range(len(rungs) - 1)):
            first, second = rungs[index:index + 2]
            reset = or_reset(second)
            if not reset or len(first) != 2 or not first[0].startswith("LD ["):
                continue
            permission, conflict, armed = reset.groups()
            if first[1] != "ST " + armed or not temporary(armed, "bit") or not compiler_scalar(conflict, "bit"):
                continue
            origin = merge_rung_origins(*origins[index:index + 2], ((0, 0), (1, 0), (1, 1), (0, 1)))
            if origin is None:
                continue
            scope = {"private_bits": [armed]}
            candidate = [first[0], "AND " + permission, "ANDN " + conflict, first[1]]
            original = [first, second]
            proof = prove_series(original, [candidate], **scope)
            if not accept_rewrite(arming_load_validation, proof, original, [candidate], **scope):
                # Retain the real definition and intervening effects in both
                # fragments so faults keep the same order and exit image.
                preceding = range(max(0, index - INSTRUCTION_LIMIT), index)
                start = next((i for i in reversed(preceding) if rungs[i][-1] == "ST " + conflict), None)
                if start is None:
                    continue
                context = rungs[start:index]
                original, replacement = [*context, first, second], [*context, candidate]
                proof = prove_series(original, replacement, **scope)
                if not accept_rewrite(arming_load_validation, proof, original, replacement, **scope):
                    continue
            counts.subtract(refs(first + second))
            counts.update(refs(candidate))
            rungs[index:index + 2] = [candidate]
            origins[index:index + 2] = [origin]
            removed += 1
        return removed

    def shorten_sampled_requests(rungs, origins):
        if program.communications:
            return 0
        ton_indices = sorted(
            index for index, timer in program.timers.items()
            if timer.kind == "TON" and not (timer.retentive or timer.dynamic_preset)
        )
        removed = 0
        for index in reversed(range(len(rungs) - 2)):
            first, second, either = rungs[index:index + 3]
            if (len(first), len(second), len(either)) != (3, 3, 4):
                continue
            load, gate = bits(first[0])
            first_and, left = bits(first[1])
            second_and, right = bits(second[1])
            store, enabled = bits(either[-1])
            assignment = WORD_ASSIGN.fullmatch(first[-1])
            if (not assignment or assignment[2] != "1"
                    or (load, first_and, second_and, store) != ("LD", "AND", "AND", "ST")
                    or second[0] != first[0] or either[:-1] != ["LD " + left, "OR " + right, "AND " + gate]
                    or len({gate, left, right, enabled}) != 4
                    or not all(temporary(bit, "bit") for bit in (gate, left, right, enabled))):
                continue
            target = assignment[1]
            if (not temporary(target, "word") or registers[target].kind != "i16"
                    or second[-1] != f"[{target}:=2]"):
                continue
            edges = {}
            remaining = SAMPLED_REQUEST_CONTEXT_LIMIT - len(first) - len(second) - len(either)
            for start in range(index - 1, -1, -1):
                capture = rungs[start]
                remaining -= len(capture)
                if remaining < 0:
                    break
                if len(capture) != 2:
                    continue
                read, operand = bits(capture[0])
                write, destination = bits(capture[1])
                if (read == "LDR" and write == "ST" and destination in (left, right)
                        and INPUT_IMAGE_LOAD.fullmatch("LD " + operand)):
                    edges.setdefault(destination, operand)
                    if len(edges) == 2:
                        break
            if len(edges) != 2 or edges[left] == edges[right]:
                continue
            origin = merge_rung_origins(origins[index], origins[index], ((0, 0), (0, 2)))
            if origin is None:
                continue
            # The earlier request union enables the default. Substituting the
            # right input level for its sampled edge needs a proof over the
            # complete interval, including previous levels and the common gate.
            default = ["LD " + enabled, first[-1]]
            override = ["LD " + enabled, "AND " + edges[right], second[-1]]
            original = rungs[start:index + 3]
            candidate = [*rungs[start:index], either, default, override]
            if validate_series(
                original, candidate, (), checks=sampled_request_validation, ton_indices=ton_indices,
                private_words=[target], instruction_limit=SAMPLED_REQUEST_CONTEXT_LIMIT,
                node_limit=16384, operation_limit=131072,
            ):
                counts.subtract(refs(first + second))
                counts.update(refs(default + override))
                rungs[index:index + 3] = [either, default, override]
                origins[index:index + 3] = [origins[index + 2], origin, origins[index + 1]]
                removed += 1
        return removed

    def owned_counter_candidates(rungs, origins):
        counters = {}
        for index in range(len(rungs) - 1):
            first, second = rungs[index:index + 2]
            if len(first) != 2 or len(second) != 2 or first[0] != second[0]:
                continue
            load, guard = bits(first[0])
            if load not in ("LD", "LDN") or not (
                guard in ("0", "1") or INPUT_IMAGE_LOAD.fullmatch("LD " + guard) or compiler_scalar(guard, "bit")
            ):
                continue
            update, copy = (WORD_ASSIGN.fullmatch(row[-1]) for row in (first, second))
            if not update or not copy:
                continue
            temp, expression = update.groups()
            target, value = copy.groups()
            arithmetic = word_addition(expression)
            if (value != temp or not temporary(temp, "word") or counts[temp] != 2
                    or registers[temp].kind != "i16" or not compiler_scalar(target, "word")
                    or registers[target].kind != "i16" or not registers[target].persistent
                    or not arithmetic or addition_sources(arithmetic) != (target,)):
                continue
            origin = merge_rung_origins(*origins[index:index + 2], ((0, 0), (1, 1)))
            if origin is not None:
                replacement = [first[0], f"[{target}:={expression}]"]
                counters.setdefault(target, {})[index] = replacement, origin, temp
        return counters

    def join_owned_counter_updates(rungs, origins):
        if (owned_word_constants is None or not direct_word_storage or program.communications
                or program.drums or program.schedules or program.rtcs):
            return 0
        from .allocation import word_definition_facts

        accepted = {}
        for target, sites in owned_counter_candidates(rungs, origins).items():
            trial_rungs, positions = [], {}
            copy_indices = {index + 1 for index in sites}
            for index, rung in enumerate(rungs):
                if index in sites:
                    positions[index] = len(trial_rungs)
                    trial_rungs.append(sites[index][0])
                elif index not in copy_indices:
                    trial_rungs.append(rung)

            # Establish definedness across every update of this owned word in
            # the candidate, including RUN initialization and fault exits.
            # Local equivalence then transfers the invariant to the original
            # at each corresponding site. None of the discarded cells is
            # shared with any other pair or visible elsewhere in the scan.
            trial = replace(program, rungs=trial_rungs)
            cell = int(target[3:])
            try:
                facts = word_definition_facts(trial, owned_word_constants, {cell})
            except CompileError:
                facts = None
            unproved = next((index for index, position in positions.items()
                             if facts is None or cell not in facts.get(position, ())), None)
            if unproved is not None:
                proof = Proof("inconclusive", "owned counter is not proved defined at update entry")
                accept_rewrite(owned_counter_validation, proof, rungs[unproved:unproved + 2], [sites[unproved][0]])
                continue

            certified = []
            for index, (replacement, _, temp) in sites.items():
                scope = {"known_words": [target], "private_words": [temp], "dead_words": [temp]}
                original = rungs[index:index + 2]
                proof = prove_series(original, [replacement], **scope)
                if proof.status != "proved":
                    accept_rewrite(owned_counter_validation, proof, original, [replacement], **scope)
                    break
                certified.append((proof, original, [replacement], scope))
            else:
                for proof, original, replacement, scope in certified:
                    accept_rewrite(owned_counter_validation, proof, original, replacement, **scope)
                accepted.update(sites)

        for index in sorted(accepted, reverse=True):
            replacement, origin, _ = accepted[index]
            counts.subtract(refs(rungs[index] + rungs[index + 1]))
            counts.update(refs(replacement))
            rungs[index:index + 2] = [replacement]
            origins[index:index + 2] = [origin]
        return len(accepted)

    def reduce_word_guard(tail):
        compare, inputs, action = tail
        if len(compare) != 2 or len(inputs) < 2 or len(action) != 3:
            return None
        comp_store, comparison = bits(compare[1])
        input_store, contact = bits(inputs[-1])
        if (
            not compare[0].startswith("LD [") or not timer_input_contact(compare[0])
            or comp_store != "ST" or input_store not in ("ST", "STN")
            or comparison == contact or counts[comparison] != 2 or counts[contact] != 2
            or not temporary(comparison, "bit") or not temporary(contact, "bit")
            or action[:2] != ["LD " + comparison, "AND " + contact]
            or not WORD_ASSIGN.fullmatch(action[-1])
        ):
            return None
        for index, line in enumerate(inputs[:-1]):
            op, address = bits(line)
            if (
                op not in (("LD", "LDN") if index == 0 else ("AND", "ANDN"))
                or not (INPUT_IMAGE_LOAD.fullmatch("LD " + address) or compiler_scalar(address, "bit"))
            ):
                return None
        # Move only the defined Boolean predicate. A comparison fault still
        # occurs before the guarded operation, even for a false input side.
        candidate = [inputs, [compare[0], *action[1:]]]
        if bounded(candidate[-1]) and validate_series(
            tail, candidate, [comparison, contact], checks=branch_validation,
        ):
            return 3, candidate
        return None

    def forward_scan_captures(stack, origins):
        if not direct_bit_snapshots:
            return set()
        from .timer_xml import simple as simple_timer

        captures, readers, possible_writes = {}, {}, {}
        for index, rung in enumerate(stack):
            if any(line.startswith("%L") or line.split(maxsplit=1)[0] in (*JUMPS, *ENDS, "CALL_SR")
                   for line in rung):
                # An alternate entry or an early exit can leave a stale latch
                # visible; this proof does not project such contexts.
                return set()
            if len(rung) == 2:
                load, source = bits(rung[0])
                store, target = bits(rung[1])
                input_contact = INPUT_IMAGE_LOAD.fullmatch("LD " + source)
                sampled_input = load in ("LDR", "LDF") and input_contact and not program.communications
                if (
                    (sampled_input or load == "LD" and (input_contact or compiler_scalar(source, "bit")))
                    and store == "ST" and temporary(target, "bit") and counts[target] >= 2
                ):
                    captures[target] = None if target in captures else index
            for line_index, line in enumerate(rung):
                op, arg = bits(line)
                if op in INPUT_IMAGE_READS and compiler_scalar(arg, "bit"):
                    if not rung[0].startswith("BLK ") or (
                        line_index == 1 and rung[0].startswith("BLK %TM") and simple_timer(rung)
                    ):
                        readers.setdefault(arg, []).append((index, line_index, op))
                else:
                    for ref in refs([line]):
                        if compiler_scalar(ref, "bit"):
                            possible_writes.setdefault(ref, []).append(index)

        removed = set()
        for target, index in captures.items():
            if index is None:
                continue
            load, address = bits(stack[index][0])
            uses = readers.get(target, ())
            if not uses or len(uses) + 1 != counts[target] or any(place <= index for place, _, _ in uses):
                continue
            if load in ("LDR", "LDF"):
                # Native I0 addresses have one sampled event per master scan.
                # Keep the consumer's evaluation order and qualified series
                # layout. Expression edges and M-bank samples are separate.
                place, position, op = uses[0]
                if len(uses) != 1 or position != 0 or op != "LD":
                    continue
                consumer = stack[place]
                if bits(consumer[-1])[0] not in ("ST", "STN", "S", "R") or not all(
                    bits(line)[0] in SERIES for line in consumer[:-1]
                ):
                    continue
                origin = merge_rung_origins(
                    origins[place], origins[index],
                    [(1, 0), *((0, line) for line in range(1, len(consumer)))],
                )
                candidate = [stack[index][0], *consumer[1:]]
                if (origin is not None and bounded(candidate)
                        and validate_series([stack[index], consumer], [candidate], [target],
                                            checks=transfer_validation)):
                    counts[target] = 0
                    removed.add(index)
                    stack[place] = candidate
                    origins[place] = origin
                continue
            if uses == [(index + 1, 0, "LD")]:
                # The adjacent transfer already has a verifier. Preserve its
                # fallback here instead of retrying the same transformation.
                continue
            private_source = compiler_scalar(address, "bit")
            if private_source:
                # Compiler-owned scalars stay defined. Their value must also
                # remain unchanged through the last consumer. Any reference
                # outside the direct contact grammar can be a write.
                writes = possible_writes.get(address, ())
                next_write = bisect_right(writes, index)
                source_uses = readers.get(address, [])
                if (
                    (next_write < len(writes) and writes[next_write] <= uses[-1][0])
                    or (index, 0, "LD") not in source_uses
                ):
                    continue
            replacements = [(stack[place][line], op + " " + address) for place, line, op in uses]
            edited_rungs = {}
            for (place, line, _), (_, replacement) in zip(uses, replacements):
                if place not in edited_rungs:
                    edited_rungs[place] = list(stack[place])
                edited_rungs[place][line] = replacement
            if any(not preserves_native_contacts(stack[place], edited)
                   for place, edited in edited_rungs.items()):
                continue
            proof = prove_scan_capture(
                stack[index], sorted(set(replacements)), temporary=target, source_is_private=private_source,
            )
            original = [stack[index], *[[before] for before, _ in replacements]]
            candidate = [[after] for _, after in replacements]
            if accept_rewrite(transfer_validation, proof, original, candidate,
                              temporary=target, direction="stable_private" if private_source else "input_image"):
                counts[target] = 0
                removed.add(index)
                if private_source:
                    source_uses.remove((index, 0, "LD"))
                    source_uses.extend(uses)
                    source_uses.sort()
                    counts[address] += len(uses) - 1
                for place, edited in edited_rungs.items():
                    stack[place] = edited
        return removed

    def forward_word_captures(stack):
        if not direct_bit_snapshots or program.communications:
            return set()
        uses = {}
        for index, rung in enumerate(stack):
            if any(line.startswith("%L") or line.split(maxsplit=1)[0] in (*JUMPS, *ENDS, "CALL_SR")
                   for line in rung):
                return set()
            for ref in refs(rung):
                if temporary(ref, "word") and registers[ref].kind == "i16":
                    uses.setdefault(ref, []).append(index)

        removed = set()
        for target, places in uses.items():
            first, last = places[0], places[-1]
            capture = stack[first]
            if first == last or len(capture) != 2 or capture[0] != "LD 1":
                continue
            assignment = WORD_ASSIGN.fullmatch(capture[1])
            if not assignment or assignment[1] != target or not re.fullmatch(WORD, assignment[2]):
                continue
            source = assignment[2]
            if source == target:
                continue
            original = [rung for index, rung in enumerate(stack[first:last + 1], first) if index not in removed]
            old_references = refs([line for rung in original for line in rung])
            if counts[target] != old_references[target] or sum(map(len, original)) > 48:
                continue
            timers = []
            for rung in original[1:]:
                block = TIMER_BLOCK.fullmatch(rung[0])
                if block:
                    timer = int(block[1])
                    config = program.timers.get(timer)
                    if config and config.kind == "TON" and not config.retentive and not config.dynamic_preset:
                        timers.append(timer)
            # The verifier checks the whole interval, including aliases that
            # might replace the source and effects before the last read.
            address = re.compile(re.escape(target) + r"(?![0-9])")
            candidate = [[address.sub(source, line) for line in rung] for rung in original[1:]]
            if validate_series(
                original, candidate, (), checks=word_capture_validation,
                private_words=[target], dead_words=[target], ton_indices=timers,
                word_capture=(target, source),
            ):
                retained = (index for index in range(first + 1, last + 1) if index not in removed)
                for index, rung in zip(retained, candidate):
                    stack[index] = rung
                counts.subtract(old_references)
                counts.update(refs([line for rung in candidate for line in rung]))
                removed.add(first)
        return removed

    def shorten_overridden_resets(rungs, origins):
        if program.communications:
            return 0
        checks = {}
        ton_indices = tuple(
            index for index, timer in program.timers.items()
            if timer.kind == "TON" and not (timer.retentive or timer.dynamic_preset)
        )
        removed = 0
        for index in range(len(rungs) - 1):
            set_rung, reset = rungs[index:index + 2]
            if (len(set_rung) != 2 or len(reset) < 3
                    or not all(bits(line)[0] in SERIES for line in reset[:-1])):
                continue
            load, guard = bits(set_rung[0])
            coil, latch = bits(set_rung[1])
            if (load != "LD" or coil != "S" or not temporary(guard, "bit")
                    or not compiler_scalar(latch, "bit") or latch == guard
                    or reset[-2:] != ["ANDN " + guard, "R " + latch]):
                continue

            reset_origin = origins[index + 1]
            if reset_origin and reset_origin.get("instruction_origins"):
                positions = (*range(len(reset) - 2), len(reset) - 1)
                reset_origin = merge_rung_origins(reset_origin, reset_origin, [(0, pos) for pos in positions])
                if reset_origin is None:
                    continue

            # The later set can override the reset. The local pair may fault
            # in a different state, so include preceding straight-line code
            # until the proof establishes the same first fault and latch image.
            short = [*reset[:-2], reset[-1]]
            scope = {"private_bits": [latch], "ton_indices": ton_indices}
            size = len(set_rung) + len(reset)
            for start in range(index, -1, -1):
                if start < index:
                    previous = rungs[start]
                    size += len(previous)
                    if size > INSTRUCTION_LIMIT or any(
                        line.startswith("%L") or bits(line)[0] in (*JUMPS, *ENDS, "CALL_SR")
                        for line in previous
                    ):
                        break
                original = rungs[start:index + 2]
                candidate = [*original[:-2], short, set_rung]
                proof = prove_series(original, candidate, **scope)
                if proof.status == "proved":
                    break
            if accept_rewrite(checks, proof, original, candidate, **scope):
                rungs[index:index + 2] = [short, set_rung]
                origins[index:index + 2] = [reset_origin, origins[index]]
                counts[guard] -= 1
                removed += 1
        if checks:
            checks["instructions_removed"] = removed
            program.metadata["overridden_reset_translation_validation"] = checks
        return removed

    def join_public_or_masks(rungs, origins):
        # A physical packed view cannot access a compiler-owned virtual
        # scalar. A virtual packed operand could hide reads of its members.
        if any(int(match[1]) >= 1024 for rung in rungs for line in rung
               for match in PACKED_MEMORY.finditer(line)):
            return 0

        def physical(ref):
            match = PHYSICAL_MEMORY_BIT.fullmatch(ref)
            return match is not None and int(match[1]) < 1024

        removed = 0
        for index in reversed(range(len(rungs) - 2)):
            original = rungs[index:index + 3]
            capture, either, output = original
            if tuple(map(len, original)) != (2, 3, 3):
                continue
            load, left = bits(capture[0])
            store, first = bits(capture[1])
            negated, right = bits(either[1])
            intermediate, second = bits(either[2])
            common, enable = bits(output[1])
            if (
                (load, store, negated, common) != ("LD", "ST", "ANDN", "AND")
                or either[0] != "LDN " + first
                or (intermediate, output[0]) not in (("ST", "LDN " + second), ("STN", "LD " + second))
                or not output[-1].startswith("ST %Q0.")
                or first == second or counts[first] != 2 or counts[second] != 2
                or not (temporary(first, "bit") and temporary(second, "bit"))
                or not all(physical(ref) for ref in (left, right, enable))
            ):
                continue
            candidate = ["LD " + left, "OR " + right, "AND " + enable, output[-1]]
            if not or_mask(candidate):
                continue
            captured = merge_rung_origins(*origins[index:index + 2], ((0, 0), (1, 1)))
            if captured is None:
                continue
            origin = merge_rung_origins(captured, origins[index + 2], ((0, 0), (0, 1), (1, 1), (1, 2)))
            if origin is None:
                continue
            # The source snapshots are unused elsewhere. Establish the same
            # first read failure, packed image and final public coil without
            # assuming any of the three public source bits is defined.
            scope = {"private_bits": [first, second], "dead_bits": [first, second]}
            if not accept_rewrite(public_or_validation, prove_series(original, [candidate], **scope),
                                  original, [candidate], **scope):
                continue
            counts.subtract(refs(capture + either + output))
            counts.update(refs(candidate))
            rungs[index:index + 3] = [candidate]
            origins[index:index + 3] = [origin]
            removed += 2
        return removed

    def combine(a, b, end, same_origin, prefix):
        if not a or not b or a[0].startswith("%L") or b[0].startswith("%L"):
            return None
        if direct_bit_snapshots and (timer_coil := reduce_timer_outputs([a, b], end)):
            return timer_coil[0]
        if direct_bit_snapshots and native_inverse_coils and same_origin and len(a) == len(b) == 3:
            invert_left, left = bits(a[0])
            invert_right, right = bits(a[1])
            inverse_coil, scratch = bits(a[2])
            gate_load, gate = bits(b[0])
            action, result = bits(b[2])
            if (
                (invert_left, invert_right, inverse_coil, gate_load, action)
                == ("LDN", "ANDN", "STN", "LD", "ST")
                and b[1] == "AND " + scratch and counts[scratch] == 2
                and temporary(scratch, "bit")
                and all(compiler_scalar(ref, "bit") for ref in (left, right, gate, result))
            ):
                # The direct proof checks the moved gate read and the final
                # latch. Only the two-use intermediate can be projected out.
                candidate = ["LD " + left, "OR " + right, "AND " + gate, b[2]]
                if or_mask(candidate):
                    return certify(a, b, candidate, scratch)
        if direct_register_snapshots and len(a) == len(b) == 2 and a[0] == "LD 1":
            definition = WORD_ASSIGN.fullmatch(a[1])
            if definition:
                temp, source = definition.groups()
                if (
                    temporary(temp, "word")
                    and registers[temp].kind == "i16"
                    and counts[temp] == 2
                    and re.fullmatch(r"%R[0-3]\.(?:I|O)", source)
                    and re.fullmatch(
                        r"LD \[\s*"
                        + re.escape(temp)
                        + r"\s*(?:>=|<=|<>|=|>|<)\s*-?[0-9]+\s*\]",
                        b[0],
                    )
                    and b[1].startswith("ST ")
                ):
                    replacement = [b[0].replace(temp, source), b[1]]
                    scope = {"temporary": temp, "source": source}
                    proof = prove_register_comparison(a, b, replacement, **scope)
                    if accept_rewrite(register_validation, proof, [a, b], [replacement], **scope):
                        return replacement
                    return None
        # Forward the one read into the next rung's initial load. It is still
        # evaluated exactly once, before that rung's other effects.
        if len(a) == 2:
            load, source = bits(a[0])
            store, temp = bits(a[1])
            if (
                direct_bit_snapshots and same_origin and store == "ST" and temporary(temp, "bit")
                and timer_input_contact(a[0]) and len(b) in (4, 7)
                and b[0].startswith("BLK %TM") and b[1] == "LD " + temp
                and (counts[temp] == 2 or (temp not in live_out[end] and refs(b)[temp] == 1))
            ):
                replacement = [b[0], a[0], *b[2:]]
                return certify_transfer(a, b, replacement, temp, "timer_input")
            next_load, value = bits(b[0])
            if (
                load in ("LD", "LDN", "LDR", "LDF")
                and store == "ST"
                and next_load == "LD"
                and value == temp
                and temporary(temp, "bit")
                and (
                    counts[temp] == 2
                    or (temp not in live_out[end] and refs(b)[temp] == 1)
                )
            ):
                replacement = [a[0]] + b[1:]
                if bounded(replacement):
                    return certify_transfer(a, b, replacement, temp, "load")
        # A terminal ST fully defines a private scalar; a following direct
        # copy can retarget that ST when there are no other alias uses.
        if len(b) == 2:
            first, target = bits(a[-1])
            load, value = bits(b[0])
            store, dest = bits(b[1])
            if (
                direct_bit_snapshots
                and same_origin
                and first in ("ST", "STN")
                and load == "LDN"
                and value == target
                and store in ("ST", "STN")
                and temporary(target, "bit")
            ):
                # Only the new value may reach the next instruction. A second
                # reader of the pre-inversion value must keep the old store.
                dead = dest != target and (
                    counts[target] == 2 or (target not in live_out[end] and refs(b)[target] == 1)
                )
                if dest == target or dead:
                    prefix = a[:-1]
                    inverse = inverse_load(a[0]) if len(a) == 2 else None
                    if first != store:
                        replacement = prefix + ["ST " + dest]
                    elif inverse is not None:
                        replacement = [inverse, "ST " + dest]
                    elif native_inverse_coils and all(bits(line)[0] in SERIES for line in prefix):
                        replacement = prefix + ["STN " + dest]
                    else:
                        replacement = None
                    if replacement:
                        return certify(a, b, replacement, *((target,) if dead else ()))
            if (
                (first == "ST" or first == "STN" and native_inverse_coils and same_origin)
                and load == "LD"
                and store == "ST"
                and value == target
                and "[" not in dest
                and temporary(target, "bit")
                and (
                    counts[target] == 2
                    or (target not in live_out[end] and refs(b)[target] == 1)
                )
            ):
                replacement = a[:-1] + [first + " " + dest]
                if first == "STN":
                    return certify(a, b, replacement, target)
                return certify_transfer(a, b, replacement, target, "store")
        # A plain private BOOL read has no scan effects and cannot become
        # indeterminate through a packed/indexed alias in this direct profile.
        # Forward it into the short-circuit contact without merging different
        # source origins or discarding a snapshot still live after this rung.
        if direct_bit_snapshots and same_origin and len(a) == 2 and len(b) == 3:
            load, source = bits(a[0])
            store, snapshot = bits(a[1])
            operator, value = bits(b[1])
            if (
                load == "LD"
                and store == "ST"
                and temporary(source, "bit")
                and temporary(snapshot, "bit")
                and bits(b[0])[0] == "LD"
                and operator in ("AND", "ANDN")
                and value == snapshot
                and bits(b[2])[0] == "ST"
                and refs(b)[snapshot] == 1
                and (counts[snapshot] == 2 or snapshot not in live_out[end])
            ):
                return certify(a, b, [b[0], operator + " " + source, b[2]], snapshot)
        # A captured private guard is stable across this comparison and ST.
        # G AND (G AND P) needs one evaluation of P, in the original position.
        # Flag/system/word-bit guards and shared/partial stores are excluded.
        if len(a) == 3 and len(b) == 3:
            load, guard = bits(a[0])
            predicate_op, predicate = bits(a[1])
            store, temp = bits(a[2])
            next_load, next_guard = bits(b[0])
            operator, value = bits(b[1])
            last, dest = bits(b[2])
            if (
                load == next_load == "LD"
                and guard == next_guard
                and temporary(guard, "bit")
                and guard != temp
                and predicate_op == operator == "AND"
                and predicate.startswith("[")
                and predicate.endswith("]")
                and store == last == "ST"
                and value == temp
                and temporary(temp, "bit")
                and (
                    counts[temp] == 2
                    or (temp not in live_out[end] and refs(b)[temp] == 1)
                )
            ):
                # Operands still have virtual addresses at this stage. Keep
                # the comparison verbatim; final validation checks its type,
                # physical bounds and existing indexed-contact restrictions.
                replacement = a[:-1] + ["ST " + dest]
                if bounded(replacement):
                    return certify(a, b, replacement, temp)
        # Feed a terminal word operation from the existing contact chain.
        # The proof keeps each short-circuit read in place and checks the
        # numeric write and flags after the same condition.
        serial_action = is_serial_word_increment(b)
        scalar_action = len(b) == 2 and WORD_ASSIGN.fullmatch(b[1])
        if direct_bit_snapshots and len(a) > 2 and (scalar_action or serial_action):
            action, temp = bits(a[-1])
            load, guard = bits(b[0])
            if (
                action == "ST" and load == "LD" and temp == guard and temporary(temp, "bit")
                and (counts[temp] == 2 or (temp not in live_out[end] and refs(b)[temp] == 1))
            ):
                replacement = a[:-1] + b[1:]
                if serial_action:
                    if is_serial_word_increment(replacement) and validate_series(
                        [a, b], [replacement], [temp], checks=serial_numeric_validation,
                    ):
                        return replacement
                elif bounded(replacement):
                    return certify(a, b, replacement, temp)
        if len(a) == 2 and len(b) == 2 and a[0] == b[0]:
            load, guard = bits(a[0])
            definition = WORD_ASSIGN.fullmatch(a[1])
            copy = WORD_ASSIGN.fullmatch(b[1])
            if load == "LD" and pure(guard) and definition and copy:
                temp, expression = definition.groups()
                target, value = copy.groups()
                reg = registers.get(temp)
                logic = word_logic(expression)
                merged_mask = merge_word_masks(logic, word_logic(value), temp) if same_origin else None
                target_kind = (
                    "i16"
                    if target.startswith(("%MW", "%TM"))
                    else "i32"
                    if target.startswith("%MD")
                    else "f32"
                )
                if (
                    (value == temp or merged_mask is not None)
                    and temporary(temp, "word")
                    and reg.kind == target_kind
                    and (
                        counts[temp] == 2
                        or (temp not in live_out[end] and refs(b)[temp] == 1)
                    )
                ):
                    replacement = [a[0], f"[{target}:={merged_mask or expression}]"]
                    cells = list(word_span(temp))
                    scope = {"private_words": cells, "dead_words": cells}
                    shift = word_shift(expression)
                    conversion = word_conversion(expression)
                    absolute = dword_absolute(expression)
                    product = word_product(expression)
                    if ((shift or logic or conversion or absolute or product)
                            and direct_bit_snapshots and compiler_scalar(guard, "bit")):
                        # The direct profile cannot poison an owned BOOL.
                        # Excluding that impossible fault bounds the proof.
                        scope["known_bits"] = [guard]
                    proof = (
                        prove_series([a, b], [replacement], **scope)
                        if direct_word_storage else Proof("inconclusive", "indexed or shared memory")
                    )
                    checks = mask_validation if merged_mask is not None else numeric_validation
                    if accept_rewrite(checks, proof, [a, b], [replacement], **scope):
                        return replacement
                    if merged_mask is not None:
                        return None
                    addition = word_addition(expression)
                    sources = addition_sources(addition) if addition else ()
                    if unary := shift or absolute:
                        sources = (unary.address,)
                    source_inputs = logic or conversion or product
                    if source_inputs:
                        sources = tuple(operand for operand in source_inputs.operands if isinstance(operand, str))
                    if direct_word_storage and sources:
                        definitions = set(sources)
                        wide = absolute or product or (conversion and conversion.operator == "CONCATW")
                        limits = {"node_limit": WIDE_CONTEXT_PROOF_NODES} if wide else {}
                        remaining = INSTRUCTION_LIMIT - len(a) - len(b)
                        for index in reversed(range(len(prefix))):
                            row = prefix[index]
                            remaining -= len(row)
                            if remaining < 0:
                                break
                            prior = WORD_ASSIGN.fullmatch(row[-1])
                            if prior and prior[1] in definitions:
                                if conversion and (producer := word_conversion(prior[2])):
                                    definitions.update(x for x in producer.operands if isinstance(x, str))
                            elif not any(
                                (test := COMPARISON.fullmatch(bits(line)[1]))
                                and (test[1] in definitions or test[3] in definitions)
                                for line in row[:-1]
                            ):
                                continue
                            # A write or a successful comparison can establish
                            # a fully defined operand. The proof examines the
                            # actual guards, including paths that skip the read.
                            context = prefix[index:]
                            original, candidate = [*context, a, b], [*context, replacement]
                            proof = prove_series(original, candidate, **scope, **limits)
                            if accept_rewrite(contextual_numeric_validation, proof, original, candidate, **scope):
                                return replacement
                    serial = [a[0], "OPER " + a[1], b[1]]
                    if (direct_bit_snapshots and same_origin and target not in members
                            and is_serial_word_increment(serial)):
                        # Keep both physical destinations and their backing.
                        # Prove the shared guard even when the source has
                        # an indeterminate value or the increment sets S18.
                        proof = prove_series([a, b], [serial])
                        if accept_rewrite(serial_numeric_validation, proof, [a, b], [serial]):
                            return serial
        # Suppressing/reordering an indexed or numeric read could change S20
        # or arithmetic errors. Fold NOT only when BOTH reads are pure bits.
        if len(a) == 2 and len(b) == 3:
            load, source = bits(a[0])
            store, temp = bits(a[1])
            second, left = bits(b[0])
            operator, right = bits(b[1])
            if (
                load == "LDN"
                and store == "ST"
                and second in ("LD", "LDN")
                and operator in ("AND", "ANDN")
                and right == temp
                and temporary(temp, "bit")
                and counts[temp] == 2
                and pure(source)
                and pure(left)
            ):
                replacement = [b[0], ("ANDN " if operator == "AND" else "AND ") + source, b[2]]
                return certify(a, b, replacement, temp)
        # Keep the accumulator across a direct contact chain, preserving the
        # initial load and the order of all short-circuit contacts.
        if len(a) >= 2 and len(b) >= 2:
            store, target = bits(a[-1])
            load, value = bits(b[0])
            last, dest = bits(b[-1])
            if (
                store in ("ST", "STN")
                and load in ("LD", "LDN")
                and last in ("ST", "STN", "S", "R")
                and value == target
                and temporary(target, "bit")
                and all(bits(line)[0] in SERIES for line in a[:-1])
            ):
                prefix = a[:-1]
                if (store == "STN") != (load == "LDN"):
                    inverse = inverse_load(a[0]) if len(a) == 2 else None
                    if inverse is None:
                        return None
                    prefix = [inverse]
                merged = prefix + b[1:]
                tail = [bits(line) for line in b[1:-1]]
                use_count = refs(b)[target]
                if bounded(merged):
                    if store == last == "ST" and load == "LD" and dest == target and use_count == 2 and all(
                        op in ("AND", "ANDN") and pure(arg) for op, arg in tail
                    ):
                        return certify(a, b, merged)
                    # The removed store has no observers. A direct comparison
                    # in the tail still runs only when the accumulator permits
                    # it, including when its operand has an arithmetic fault.
                    if (
                        direct_bit_snapshots and same_origin
                        and all(
                            op in ("AND", "ANDN") and pure(arg)
                            or op == "AND" and arg.startswith("[") and arg.endswith("]")
                            for op, arg in tail
                        )
                    ):
                        if dest == target and use_count == 2 and last in ("ST", "STN"):
                            return certify(a, b, merged)
                        if use_count == 1 and (counts[target] == 2 or target not in live_out[end]):
                            return certify(a, b, merged, target)
        return None

    origins = program.metadata.get("rung_origins")
    if origins is not None and (
        not isinstance(origins, list) or len(origins) != len(program.rungs)
    ):
        fail("invalid source map metadata")
    stack = []
    mapped = []
    ends = []
    eliminated = 0
    before = sum(map(len, program.rungs))
    for i, rung in enumerate(program.rungs):
        if direct_bit_snapshots and len(rung) >= 2 and not rung[0].startswith("%L"):
            action, target = bits(rung[-1])
            # The first dead-store pass may have removed the only consumer
            # of this scratch. A single direct store and no other reference
            # prove the destination dead, but the load may still fault.
            if (
                action in ("ST", "STN") and temporary(target, "bit") and counts[target] == 1
                and validate_series([rung], [], (target,))
            ):
                counts.subtract(refs(rung))
                eliminated += 1
                continue
        stack.append(rung)
        mapped.append(origins[i] if origins is not None else None)
        ends.append(i)
        while len(stack) >= 2:
            a, b = stack[-2:]
            replacement = combine(a, b, ends[-1], mapped[-2] == mapped[-1], stack[-6:-2])
            if replacement is None:
                break
            counts.subtract(refs(a))
            counts.subtract(refs(b))
            counts.update(refs(replacement))
            stack[-2:] = [replacement]
            # A word action attached to its guard keeps the assignment's
            # source location for the editor and failing-trace reports.
            action_origin = len(a) > 2 and (
                len(b) == 2 and WORD_ASSIGN.fullmatch(b[-1]) or is_serial_word_increment(b)
            )
            mapped[-2:] = [mapped[-1] if action_origin else mapped[-2]]
            ends[-2:] = [ends[-1]]
            eliminated += 1
        if direct_bit_snapshots and len(stack) >= 3:
            tail = stack[-4:]
            timer_coils = reduce_timer_outputs(tail, i) if len(tail) == 4 else None
            reduction = (4, timer_coils) if timer_coils else (
                reduce_else_action(tail, i) if len(tail) == 4 else None
            )
            locations = mapped[-4:-2] if timer_coils else None
            if reduction is None and (reduction := reduce_word_guard(tail[-3:])):
                locations = mapped[-2:]
                comparison_origin, _, action_origin = mapped[-3:]
                inputs = tail[-2]
                if comparison_origin and len(inputs) == 4 and inputs[-1].startswith("STN "):
                    # The remaining AND names a unique compiler temporary.
                    # Keep the comparison origin until the native join without
                    # changing the origin of a scalar fallback rung.
                    origin = merge_rung_origins(action_origin, comparison_origin, ((1, 0), (0, 1), (0, 2)))
                    if origin is not None:
                        reduced_word_origins[reduction[1][-1][1]] = origin
            if reduction is None:
                reduction = reduce_complementary_branches(tail, mapped[-4:], i)
            if reduction is not None:
                size, candidate = reduction
                counts.subtract(refs([line for rung in stack[-size:] for line in rung]))
                counts.update(refs([line for rung in candidate for line in rung]))
                stack[-size:] = candidate
                mapped[-size:] = locations if locations is not None else [mapped[-1]] * len(candidate)
                ends[-size:] = [i] * len(candidate)
                eliminated += size - len(candidate)
                if not timer_coils:
                    branch_validation["rungs_removed"] = branch_validation.get("rungs_removed", 0) + size - len(candidate)
    removed_captures = forward_scan_captures(stack, mapped)
    if removed_captures:
        stack = [rung for index, rung in enumerate(stack) if index not in removed_captures]
        mapped = [origin for index, origin in enumerate(mapped) if index not in removed_captures]
        eliminated += len(removed_captures)
    removed_words = forward_word_captures(stack)
    if removed_words:
        stack = [rung for index, rung in enumerate(stack) if index not in removed_words]
        mapped = [origin for index, origin in enumerate(mapped) if index not in removed_words]
        eliminated += len(removed_words)
    if (native_inverse_coils or native_public_or) and direct_register_snapshots and not sampled and not program.communications:
        removed_public_or_rungs = join_public_or_masks(stack, mapped)
        if public_or_validation:
            public_or_validation["rungs_removed"] = removed_public_or_rungs
            program.metadata["native_public_or_mask_translation_validation"] = public_or_validation
        eliminated += removed_public_or_rungs
    shortened_requests = 0
    if direct_bit_snapshots and native_inverse_coils:
        before_native_words = len(stack)
        stack, mapped = join_native_word_rungs(stack, mapped)
        eliminated += before_native_words - len(stack)
        eliminated += join_arming_rungs(stack, mapped)
        eliminated += join_arming_loads(stack, mapped)
        shortened_requests = shorten_sampled_requests(stack, mapped)
    eliminated += join_owned_counter_updates(stack, mapped)
    shortened_resets = shorten_overridden_resets(stack, mapped) if direct_bit_snapshots else 0
    if any(validation[status] for status in ("proved", "inconclusive", "disproved")):
        program.metadata["copy_fusion_translation_validation"] = validation
    if numeric_validation:
        program.metadata["numeric_copy_translation_validation"] = numeric_validation
    if mask_validation:
        program.metadata["word_mask_translation_validation"] = mask_validation
    if contextual_numeric_validation:
        program.metadata["contextual_numeric_copy_translation_validation"] = contextual_numeric_validation
    if owned_counter_validation:
        program.metadata["owned_counter_translation_validation"] = owned_counter_validation
    if serial_numeric_validation:
        program.metadata["serial_word_increment_translation_validation"] = serial_numeric_validation
    if word_selector_validation:
        program.metadata["word_selector_translation_validation"] = word_selector_validation
    if word_capture_validation:
        program.metadata["word_capture_translation_validation"] = word_capture_validation
    if transfer_validation:
        program.metadata["boolean_copy_transfer_validation"] = transfer_validation
    if register_validation:
        program.metadata["register_comparison_translation_validation"] = register_validation
    if branch_validation:
        program.metadata["branch_fusion_translation_validation"] = branch_validation
    if arming_guard_validation:
        program.metadata["arming_guard_translation_validation"] = arming_guard_validation
    if arming_load_validation:
        program.metadata["arming_load_translation_validation"] = arming_load_validation
    if sampled_request_validation:
        sampled_request_validation["instructions_removed"] = shortened_requests
        program.metadata["sampled_request_literal_translation_validation"] = sampled_request_validation
    if timer_validation:
        program.metadata["timer_output_translation_validation"] = timer_validation
    if not eliminated and not shortened_requests and not shortened_resets:
        return
    dead = {
        root
        for root, reg in registers.items()
        if not reg.persistent and root not in groups and counts[root] == 0
    }
    for root in dead:
        del registers[root]
    for ref, (root, _) in list(members.items()):
        if root in dead:
            members.pop(ref)
            program.symbols.pop(ref, None)
    program.rungs = stack
    if origins is not None:
        program.metadata["rung_origins"] = mapped
    program.metadata["copy_fusion"] = {
        "eliminated_rungs": eliminated,
        "instructions_before": before,
        "instructions_after": sum(map(len, stack)),
        "method": "private scalars with unique uses or CFG dead-after proof; alias owners; equal numeric guards; pure-bit NOT folding; bounded columns; no label crossing",
    }
