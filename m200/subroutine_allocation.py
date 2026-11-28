"""Call-aware scratch interference without flattening or unrolling SR bodies.

Return edges conservatively include every call continuation of that SR. This
can overestimate liveness, but never aliases a live caller value with a callee
write. Persistent objects remain uniquely allocated by Storage.
"""

from collections import defaultdict, deque
import re

from .edges import sampled_memory
from .flow import ENDS, JUMPS, destinations, split_label
from .subroutine_contexts import call_target, context_views


DIRECT_BOOLEAN_RUNG_LINE = re.compile(
    r"(?:LDN?|ANDN?|ORN?) (?:[01]|%M[0-9]+|%I0\.[0-9]+|%Q[01]\.[0-9]+|%S13)"
    r"|(?:STN?|S|R) %(?:M[0-9]+|Q[01]\.[0-9]+)"
    r"|JMPC %L[0-9]+|END(?:C|CN)?|SR[0-9]+"
    r"|\[%(?:M[0-9]{1,4}|Q[01]\.[0-9]+):[0-9]+:=-?[0-9]+\]"
)


def compact_full_bit_bank(program, storage, constants, reference, effects):
    """Apply proved Boolean simplifications to independently owned SR scratch."""
    from .copy_fusion import fuse
    from .dead_stores import eliminate
    from .emission_cleanup import attach_native_or_labels

    if storage.groups or program.communications or any(register.persistent or register.kind != "bool"
                                                       for register in storage.registers.values()):
        return
    owners = defaultdict(set)
    views = dict(context_views(program))
    for number, view in views.items():
        for raw in view.rungs:
            _, rung = split_label(raw)
            for line in rung:
                if not DIRECT_BOOLEAN_RUNG_LINE.fullmatch(line):
                    return
                for ref in reference.findall(line):
                    if ref in storage.registers:
                        owners[ref].add(number)
    if any(len(contexts) > 1 for contexts in owners.values()):
        return

    def live_after(view, number):
        _, out, entry = liveness(program, storage.registers, constants, storage.members, effects)
        return [out[number, index] | entry for index in range(len(view.rungs))]

    certificates = {}
    for number, view in views.items():
        refs = {ref for ref, contexts in owners.items() if contexts == {number}}
        old_registers = {ref: storage.registers[ref] for ref in refs}
        registers = dict(old_registers)
        members = {ref: storage.members[ref] for ref in refs}
        callee = program.subroutines.get(number)

        def update_rungs():
            if callee is None:
                program.rungs = view.rungs
                program.metadata["rung_origins"] = view.metadata.get("rung_origins", [])
            else:
                callee.rungs = view.rungs
                callee.origins = view.metadata.get("rung_origins", [])

        live_out = live_after(view, number)
        if eliminate(view, registers, members, {}, reference, live_out):
            update_rungs()
            live_out = live_after(view, number)
        fuse(view, registers, members, {}, reference, live_out,
             native_inverse_coils=False, native_public_or=True)
        attach_native_or_labels(view, registers, members, {}, reference)
        update_rungs()
        for ref in old_registers.keys() - registers.keys():
            storage.registers.pop(ref)
            storage.members.pop(ref)
        proofs = {name: value for name, value in view.metadata.items()
                  if name.endswith("_translation_validation") and name not in program.metadata}
        if proofs:
            certificates["master" if number is None else str(number)] = proofs
    if certificates:
        program.metadata["subroutine_storage_translation_validation"] = certificates


def liveness(program, registers, constants, aliases, effects):
    contexts = dict(context_views(program))
    nodes = [(number, i) for number, view in contexts.items() for i in range(len(view.rungs))]
    successors, steps, uses, definitions = {}, {}, {}, {}
    labels = {number: destinations(view) for number, view in contexts.items()}
    # Empty Master is legal in direct IR. There is no continuation to execute.
    master_entry = {(None, 0)} if program.rungs else set()
    returns = {number: set() for number in program.subroutines}
    sampled = {
        aliases.get(address, (address, 0))[0]
        for view in contexts.values()
        for address in sampled_memory(view.rungs)
    } & registers.keys()
    sample_entry = None
    if sampled and master_entry:
        sample_entry = (None, -1)
        successors[sample_entry] = master_entry
        uses[sample_entry], definitions[sample_entry], steps[sample_entry] = sampled, set(), []
        master_entry = {sample_entry}

    def following(number, index):
        if index + 1 < len(contexts[number].rungs):
            return {(number, index + 1)}
        return master_entry if number is None else returns[number]

    for index, raw in enumerate(program.rungs):
        target = call_target(raw)
        if target is not None:
            returns[target].update(following(None, index))
    for number, index in nodes:
        _, rung = split_label(contexts[number].rungs[index])
        target = call_target(rung)
        # A terminal SR itself has no explicit virtual reads/writes; its actual
        # effects enter through the callee CFG. Predicate effects stay intact.
        body = rung[:-1] if target is not None else rung
        use, defined, _, acc, instructions, early_return = effects(body, registers, constants, aliases)
        node = number, index
        uses[node], definitions[node], steps[node] = use, defined, instructions
        after = set(following(number, index))
        op, *args = rung[-1].split(maxsplit=1)
        if target is not None:
            entry = {(target, 0)}
            successors[node] = entry if acc is True else after if acc is False else after | entry
        elif op in (*JUMPS, *ENDS):
            take = True if op in ("JMP", "END") else (
                not acc if op in ("JMPCN", "ENDCN") and acc is not None else acc
            )
            destination = {(number, labels[number][args[0]])} if op in JUMPS else (
                master_entry if number is None else returns[number]
            )
            successors[node] = set(destination) if take is True else after if take is False else after | set(destination)
        else:
            successors[node] = after
        if early_return:
            successors[node].update(master_entry if number is None else returns[number])
    if sample_entry is not None:
        nodes.append(sample_entry)

    predecessors = {node: set() for node in nodes}
    for node, targets in successors.items():
        for target in targets:
            predecessors[target].add(node)
    live = {node: set() for node in nodes}
    pending = deque(reversed(nodes))
    queued = set(nodes)
    while pending:
        node = pending.popleft()
        queued.remove(node)
        out = set().union(*(live[target] for target in successors[node]))
        incoming = uses[node] | (out - definitions[node])
        if incoming != live[node]:
            live[node] = incoming
            for previous in predecessors[node] - queued:
                pending.append(previous)
                queued.add(previous)
    live_out = {node: set().union(*(live[target] for target in successors[node])) for node in nodes}
    live_at_entry = set().union(*(live[entry] for entry in master_entry))
    return steps, live_out, live_at_entry
