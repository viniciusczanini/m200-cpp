"""Allocate compiler-private storage using CFG liveness, never user addresses.

Globals and instance state retain unique cells. Explicit addresses and complete
communication buffers remain reserved even if the program never reads them.
Conditional writes do not kill the previous value in the liveness equations.
"""

import re
from collections import deque
from dataclasses import dataclass

from .bits import STRING, is_string
from .flow import JUMPS, ENDS, destinations, split_label
from .indexed import has_indexed
from .model import fail
from .numeric import Number, TYPES
from .series_proof import dword_absolute, word_conversion, word_logic
from .communication import NUM_REFERENCE
from .edges import OPS as EDGE_OPS, sampled_memory
from .edge_functions import parse as expression_edge
from .copy_fusion import fuse as fuse_copies
from .dead_stores import eliminate as eliminate_dead_stores
from .emission_cleanup import (
    attach_native_or_labels, cleanup as cleanup_emission, join_literal_word_pairs, join_output_timer_moves,
    join_timer_value_moves, pack_output_mirrors,
)

REFERENCE = re.compile(r"%M(?:W|D|F)?[0-9]+")
FULL_STORES = ("ST", "STN")
STORES = (*FULL_STORES, "S", "R")
ASSIGNMENT = re.compile(
    r"(?:OPER\s+)?\[\s*(" + NUM_REFERENCE + r"|%SW[0-9]+|%RTC[01]\.[A-Za-z]+|%SCH[0-9]+\.[A-Z]+|%DR[0-9]+\.S|%M(?:W|D|F)[0-9]+|%R[0-9]+\.(?:I|O)|%(?:TM|C)[0-9]+\.P|%(?:M[0-9]+|Q[01]\.[0-9]+):[0-9]+)(?:\[%MW[0-9]+\])?\s*:="
)
UNARY = re.compile(r"(?:OPER\s+)?\[\s*(?:INC|DEC)\s+(%M(?:W|D)[0-9]+)\s*\]")
RAW_WORD_OVERWRITE = re.compile(
    r"%(?:M|K)[WDF][0-9]+|(?:2|8|16)#[0-9A-Fa-f]+|"
    r"-?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
)
WORD_STORAGE = re.compile(r"%M([WDF])([0-9]+)")
INTEGER_OPERAND = r"(?:%[MK][WD][0-9]+|-?[0-9]+)"
TOTAL_INTEGER = re.compile(rf"({INTEGER_OPERAND})\s+[+*-]\s+({INTEGER_OPERAND})")
LITERAL_DIVISOR = re.compile(rf"({INTEGER_OPERAND})\s+(?:/|REM)\s+(-?[0-9]+)")
TOTAL_SHIFT = re.compile(rf"(?:SHL|SHR|ROL|ROR)\s*\(\s*({INTEGER_OPERAND})\s*,\s*[0-9]+\s*\)")
UNMODELLED_WORD_WRITES = re.compile(r"(?:\b(?:STN?|S|R)\s+%S[0-9]+\b|%MW[0-9]+:X)")
# The carry and overflow resets only change their own status bits.
ARITHMETIC_FLAG_RESET = re.compile(r"R\s+%S0*1[78]")
RUN_PREFIX_LOAD = re.compile(r"LD (?:0|1|%S13)")
RUN_PREFIX_WRITE = re.compile(
    r"(?:STN?|S|R) %(?:M[0-9]+|Q[01]\.[0-9]+)"
    r"|\[(?:%M[WD][0-9]+|%(?:M[0-9]+|Q[01]\.[0-9]+):[0-9]+):=-?[0-9]+\]"
)
MAX_WORD_FLOW_FACTS = 262144


@dataclass(frozen=True)
class Register:
    kind: str
    width: int
    persistent: bool

    @property
    def bank(self):
        return "bit" if self.kind == "bool" else "word"


def known_bit(arg, constants):
    if arg in ("0", "1"):
        return arg == "1"
    return constants.get(arg)


def word_cells(address):
    storage = WORD_STORAGE.fullmatch(address)
    if storage is None:
        return ()
    start = int(storage[2])
    return range(start, start + (1 if storage[1] == "W" else 2))


def defined_value(expression, words):
    cells = word_cells(expression)
    if cells:
        return words.issuperset(cells)
    return bool(RAW_WORD_OVERWRITE.fullmatch(expression) or is_string(expression))


def effects(rung, registers, constants, aliases=None, *, defined_words=None,
            prefix_words=None):
    """Return aggregate and per-instruction effects, accumulator and early exit."""
    reads, definitions, writes = set(), set(), set()
    steps = []
    aliases = aliases or {}

    def owner(ref):
        return aliases.get(ref, (ref, 0))[0]

    acc = None
    early_exit = False
    for index, line in enumerate(rung):
        parts = line.split(maxsplit=1)
        op, arg = parts[0], parts[1] if len(parts) == 2 else ""
        refs = [r for r in REFERENCE.findall(line) if owner(r) in registers]
        target = None
        packed = None
        must = False
        overwrites_backing = True
        unary = UNARY.fullmatch(line)
        assignment = ASSIGNMENT.match(line)
        if not (assignment or unary or expression_edge(op) is not None) and op not in (
            "LD",
            "LDN",
            "AND",
            "ANDN",
            "AND(",
            ")",
            "OR",
            "ORN",
            "XOR",
            "XORN",
            "N",
            *EDGE_OPS,
            *STORES,
            *JUMPS,
            *ENDS,
            "BLK",
            "IN",
            "CU",
            "CD",
            "OUT_BLK",
            "END_BLK",
            "EXECUTE",
            "ABORT",
            "RTC_EXEC",
            "I",
            "O",
            "U",
        ):
            fail("unmodelled instruction effects in memory allocation: " + line)
        if op in STORES:
            target = arg.split("[", 1)[0].split(":X", 1)[0]
            must = op in FULL_STORES or acc is True
            if target in refs:
                refs.remove(target)
        elif assignment or unary:
            target = (assignment or unary)[1]
            packed = STRING.fullmatch(target)
            if packed and packed[1] == "M":
                target = "%M" + packed[2]
            must = acc is True
            if assignment and target in refs:
                refs.remove(target)
            if acc is not False and (cells := word_cells(target)):
                expression = line[assignment.end():].rstrip().removesuffix("]").strip() if assignment else target
                overwrites_backing = bool(
                    RAW_WORD_OVERWRITE.fullmatch(expression) or is_string(expression)
                )
                if defined_words is not None:
                    value_known = defined_value(expression, defined_words)
                    if target.startswith(("%MW", "%MD")) and (operation := TOTAL_INTEGER.fullmatch(expression)):
                        # Total on defined integer operands. The VM and SDK
                        # preserve the architected width and separate flag.
                        value_known = all(defined_value(arg, defined_words) for arg in operation.groups())
                    elif target.startswith(("%MW", "%MD")) and (division := LITERAL_DIVISOR.fullmatch(expression)):
                        # Zero preserves old backing. Keep the signed-minimum
                        # overflow boundary conservative for a divisor of -1.
                        value_known = int(division[2]) not in (0, -1) and defined_value(division[1], defined_words)
                    elif target.startswith(("%MW", "%MD")) and (shift := TOTAL_SHIFT.fullmatch(expression)):
                        value_known = defined_value(shift[1], defined_words)
                    elif target.startswith("%MW") and (logic := word_logic(expression)):
                        # WORD logic overwrites the backing only if every operand is defined.
                        value_known = all(
                            isinstance(operand, int) or defined_value(operand, defined_words)
                            for operand in logic.operands
                        )
                    elif target.startswith(("%MW", "%MD")) and (conversion := word_conversion(expression)):
                        value_known = all(
                            isinstance(operand, int) or defined_value(operand, defined_words)
                            for operand in conversion.operands
                        )
                    elif target.startswith("%MD") and (absolute := dword_absolute(expression)):
                        value_known = defined_value(absolute.address, defined_words)
                    if value_known:
                        overwrites_backing = True
                        if must:
                            defined_words.update(cells)
                    else:
                        defined_words.difference_update(cells)
                    if prefix_words:
                        prefix_words.intersection_update(defined_words)
        indexed_target = (
            "[" in arg
            if op in STORES
            else bool(assignment and "[" in assignment[0].partition("[")[2])
        )
        target_span = len(word_cells(target)) if target is not None else 0
        if packed and packed[1] == "M":
            target_span = int(packed[3])
            # An unknown packed value can overwrite quality without writing
            # its backing bits. Keep the old group live for that path.
            source = line[assignment.end():].rstrip().removesuffix("]").strip()
            must = must and bool(re.fullmatch(r"-?[0-9]+", source))
        target, offset = aliases.get(target, (target, 0))
        refs = [owner(ref) for ref in refs]
        if target in registers:
            # A later raw copy can expose backing bits preserved by an
            # indeterminate result. Treat the old destination as an input.
            if assignment and registers[target].bank == "word" and not overwrites_backing:
                refs.append(target)
            must = (
                must
                and ":X" not in arg
                and not indexed_target
                and offset == 0
                and registers[target].width == (target_span or 1)
            )
        reads.update(ref for ref in refs if ref not in definitions)
        line_reads, line_definitions, line_writes = set(refs), set(), set()
        if target in registers and (op in FULL_STORES or acc is not False):
            writes.add(target)
            line_writes.add(target)
            if must:
                definitions.add(target)
                line_definitions.add(target)
        steps.append((line_reads, line_definitions, line_writes))
        if op in EDGE_OPS or expression_edge(op) is not None:
            acc = None
        elif op in ("LD", "LDN"):
            acc = known_bit(arg, constants)
            if op == "LDN" and acc is not None:
                acc = not acc
        elif op in ("AND", "ANDN", "OR", "ORN", "XOR", "XORN"):
            value = known_bit(arg, constants)
            if op.endswith("N") and value is not None:
                value = not value
            if op.startswith("AND"):
                acc = (
                    False
                    if acc is False or value is False
                    else (True if acc is True and value is True else None)
                )
            elif op.startswith("OR"):
                acc = (
                    True
                    if acc is True or value is True
                    else (False if acc is False and value is False else None)
                )
            else:
                acc = acc != value if acc is not None and value is not None else None
        elif op == "N":
            acc = None if acc is None else not acc
        elif op in ("BLK", "AND(", ")"):
            # No constant accumulator fact survives a block or group boundary.
            acc = None
        if index + 1 < len(rung) and (
            op == "END" or (op == "ENDC" and acc is not False)
            or (op == "ENDCN" and acc is not True)
        ):
            early_exit = True
    if early_exit:
        # Writes after the terminating branch cannot kill next-scan or
        # caller values. Keep all reads live through the ambiguous rung.
        reads = set().union(*(read for read, _, _ in steps))
        definitions = set()
        steps = [(read, set(), written) for read, _, written in steps]
    return reads, definitions, writes, acc, steps, early_exit


def defined_at_entry(rungs, labels, constants, retained_words):
    """Find words defined on every path, starting with no assumptions at RUN."""
    retained_words = set(retained_words)
    # Only a straight-line prefix of literal stores can establish facts before
    # the first possible fault. Packed literal clears are also fully defined.
    # After this prefix the VM can resume from any scan prefix.
    run_prefix = 0
    if retained_words:
        for rung in rungs:
            if (len(rung) != 2 or not RUN_PREFIX_LOAD.fullmatch(rung[0])
                    or not RUN_PREFIX_WRITE.fullmatch(rung[1])):
                break
            run_prefix += 1
    start = (0, True)
    incoming = {start: set()}
    pending = deque([start])
    queued = {start}
    remaining = len(rungs) * 16
    facts = 0
    while pending:
        remaining -= 1
        if remaining < 0:
            return None
        key = pending.popleft()
        queued.remove(key)
        index, first_scan = key
        rung = rungs[index]
        state = incoming[key].copy()
        prefix_words = state & retained_words if index >= run_prefix and retained_words else None
        _, _, _, acc, _, _ = effects(
            rung, {}, {**constants, "%S13": first_scan}, defined_words=state,
            prefix_words=prefix_words,
        )
        next_rung = index + 1
        destinations = {next_rung}
        op, *args = rung[-1].split(maxsplit=1)
        if op in (*JUMPS, *ENDS):
            destination = len(rungs) if op in ENDS else labels[args[0]]
            if op in ("JMP", "END"):
                destinations = {destination}
            else:
                take = (not acc if op in ("JMPCN", "ENDCN") and acc is not None else acc)
                destinations = (
                    {destination} if take is True
                    else {next_rung} if take is False
                    else {next_rung, destination}
                )
        edges = []
        for destination in destinations:
            # Public addresses may change between scans. Only private global
            # words proved initialized can contribute to the steady invariant.
            if destination == len(rungs):
                target, delivered = (0, False), state & retained_words
            else:
                target, delivered = (destination, first_scan), state
            edges.append((target, delivered))
        if prefix_words is not None:
            edges.append(((0, False), prefix_words))
        for target, delivered in edges:
            old = incoming.get(target)
            merged = delivered if old is None else old & delivered
            if merged != old:
                facts += len(merged) - (len(old) if old is not None else 0)
                if facts > MAX_WORD_FLOW_FACTS:
                    return None
                incoming[target] = merged
                if target not in queued:
                    pending.append(target)
                    queued.add(target)
    merged = {}
    for (index, _), words in incoming.items():
        merged[index] = merged[index] & words if index in merged else words
    return merged


def word_definition_facts(program, constants, retained_words):
    """Apply the access and flow rules required by the word dataflow model."""
    if not program.rungs or program.subroutines or program.communications or has_indexed(program):
        return None
    body = [split_label(raw)[1] for raw in program.rungs]
    if any(
        (UNMODELLED_WORD_WRITES.search(line) and not ARITHMETIC_FLAG_RESET.fullmatch(line))
        or (position < len(rung) - 1 and line.split(maxsplit=1)[0] in (*JUMPS, *ENDS))
        for rung in body for position, line in enumerate(rung)
    ):
        return None
    # A poisoned native memory edge can abort before the RUN prelude.
    retained = () if sampled_memory(program.rungs) else retained_words
    return defined_at_entry(body, destinations(program), constants, retained)


def live_ranges(program, registers, constants, aliases=None, *, track_defined_words=False,
                retained_words=()):
    count = len(program.rungs)
    if not count:
        return [], []
    labels = destinations(program)
    uses, defs, steps, successors, scan_exits = [], [], [], [], []
    body = [split_label(raw)[1] for raw in program.rungs]
    aliases = aliases or {}
    edge_samples = sampled_memory(program.rungs)
    sampled = {
        aliases.get(address, (address, 0))[0]
        for address in edge_samples
    } & registers.keys()
    for index, rung in enumerate(body):
        use, defined, _, acc, instructions, early_exit = effects(
            rung, registers, constants, aliases
        )
        uses.append(use)
        defs.append(defined)
        steps.append(instructions)
        op, *args = rung[-1].split(maxsplit=1)
        following = (index + 1) % count  # state can remain live between scans
        last = index + 1 == count
        exit_scan = last
        if op in JUMPS or op in ENDS:
            ends_scan = op in ENDS
            target = 0 if ends_scan else labels[args[0]]
            take = (
                True
                if op in ("JMP", "END")
                else acc
                if op in ("JMPC", "ENDC")
                else (not acc if acc is not None else None)
            )
            successors.append(
                {target}
                if take is True
                else {following}
                if take is False
                else {target, following}
            )
            exit_scan = (ends_scan and take is not False) or (last and take is not True)
        else:
            successors.append({following})
        if early_exit:
            successors[-1].add(0)
        scan_exits.append(exit_scan or early_exit)
    if track_defined_words and any(reg.bank == "word" for reg in registers.values()):
        word_entry = word_definition_facts(program, constants, retained_words)
        if word_entry is not None:
            for index, known in word_entry.items():
                use, defined, _, _, instructions, _ = effects(
                    body[index], registers, constants, aliases, defined_words=known.copy(),
                )
                uses[index], defs[index], steps[index] = use, defined, instructions
    predecessors = [set() for _ in range(count)]
    for i, targets in enumerate(successors):
        for target in targets:
            predecessors[target].add(i)
    live = [set() for _ in range(count)]
    pending = deque(reversed(range(count)))
    queued = set(pending)

    def after(index):
        result = set().union(*(live[s] for s in successors[index]))
        if scan_exits[index]:
            # Native edges sample retained M before any rung can overwrite it.
            result.update(sampled)
        return result

    while pending:
        index = pending.popleft()
        queued.remove(index)
        out = after(index)
        incoming = uses[index] | (out - defs[index])
        if incoming != live[index]:
            live[index] = incoming
            for previous in predecessors[index] - queued:
                pending.append(previous)
                queued.add(previous)
    return steps, [after(i) for i in range(count)]


def master_entry_values(program, registers, aliases, steps, live_out):
    entry = live_out[0] if steps else set()
    for read, defined, _ in reversed(steps[0] if steps else ()):
        entry = (entry - defined) | read
    owners = aliases or {}
    sampled = {owners.get(ref, (ref, 0))[0] for ref in sampled_memory(program.rungs)}
    return entry | (sampled & registers.keys())


def allocation_liveness(program, registers, constants, aliases, *, track_defined_words, retained_words):
    if program.subroutines:
        from .subroutine_allocation import liveness

        steps, live_out, live_in = liveness(program, registers, constants, aliases, effects)
    else:
        main_steps, main_out = live_ranges(
            program, registers, constants, aliases, track_defined_words=track_defined_words,
            retained_words=retained_words,
        )
        steps = {(None, i): instructions for i, instructions in enumerate(main_steps)}
        live_out = {(None, i): live for i, live in enumerate(main_out)}
        live_in = master_entry_values(program, registers, aliases, main_steps, main_out)
    # A fault can end any context before the normal return or scan exit.
    # The next MAST can observe scan-entry values before the missed overwrite.
    return steps, live_out, live_in


def allocation_writes(liveness):
    steps, live_out, live_at_entry = liveness
    for (context, rung), instructions in steps.items():
        out = live_out[context, rung]
        for index in range(len(instructions) - 1, -1, -1):
            read, defined, written = instructions[index]
            if written:
                active = out | live_at_entry
                for target in written:
                    yield context, rung, index, target, active
            out = (out - defined) | read


def interference(registers, liveness):
    graph = {ref: set() for ref in registers}
    for _, _, _, target, active in allocation_writes(liveness):
        for other in active:
            if other != target and registers[other].bank == registers[target].bank:
                graph[target].add(other)
                graph[other].add(target)
    return graph


def find_placement_conflict(registers, mapping, liveness):
    """Check actual shared cells against the write/liveness obligations."""
    owners = {}
    for ref, reg in registers.items():
        for cell in range(mapping[ref], mapping[ref] + reg.width):
            owners.setdefault((reg.bank, cell), set()).add(ref)
    shared = {key: refs for key, refs in owners.items() if len(refs) > 1}
    if not shared:
        return None
    for context, rung, instruction, target, active in allocation_writes(liveness):
        reg = registers[target]
        for cell in range(mapping[target], mapping[target] + reg.width):
            conflict = (shared.get((reg.bank, cell), set()) & active) - {target}
            if conflict:
                return {
                    "subroutine": context, "rung": rung + 1, "instruction": instruction + 1,
                    "write": target, "live": min(conflict),
                    "physical_cell": f"%{'M' if reg.bank == 'bit' else 'MW'}{cell}",
                }
    return None


class Storage:
    def __init__(self, reserved_bits=(), reserved_words=()):
        self.reserved = {"bit": set(reserved_bits), "word": set(reserved_words)}
        self.registers = {}
        self.members = {}
        self.groups = set()
        self.next_bit = 100000
        self.next_word = 100000

    def bit(self, symbol, persistent=False):
        code = "%M" + str(self.next_bit)
        self.next_bit += 1
        self.registers[code] = Register("bool", 1, persistent)
        self.members[code] = (code, 0)
        return code

    def word(self, kind, symbol, persistent=False):
        prefix, width = TYPES[kind]
        code = "%" + prefix + str(self.next_word)
        self.next_word += width
        self.registers[code] = Register(kind, width, persistent)
        self.members[code] = (code, 0)
        return Number(kind, code)

    def array(self, kind, count, symbol, persistent=False):
        prefix, stride = ("M", 1) if kind == "bool" else TYPES[kind]
        cursor = self.next_bit if kind == "bool" else self.next_word
        root = "%" + prefix + str(cursor)
        self.groups.add(root)
        self.registers[root] = Register(kind, count * stride, persistent)
        values = []
        for i in range(count):
            code = "%" + prefix + str(cursor + i * stride)
            self.members[code] = (root, i * stride)
            values.append(code if kind == "bool" else Number(kind, code))
        if kind == "bool":
            self.next_bit += count
        else:
            self.next_word += count * stride
        return values

    def word_bit(self, value, bit):
        root, offset = self.members[value.code]
        alias = "%MW" + str(int(value.code[3:]) + bit // 16)
        self.members[alias] = (root, offset + bit // 16)
        return alias + ":X" + str(bit % 16)

    def packed_alignment(self, program, extra_rungs):
        """Constrain the physical alignment of packed virtual M spans."""
        required = {}
        contexts = (program.rungs, extra_rungs, *(sr.rungs for sr in program.subroutines.values()))
        for rungs in contexts:
            for rung in rungs:
                for line in rung:
                    for match in STRING.finditer(line):
                        bank, start, count = match[1], int(match[2]), int(match[3])
                        if bank != "M" or start < 100000:
                            continue
                        root, offset = self.members.get(f"%M{start}", (None, 0))
                        if (root not in self.groups or not 1 <= count <= 32
                                or any(self.members.get(f"%M{start + i}") != (root, offset + i)
                                       for i in range(count))):
                            fail("packed virtual memory range must belong to one contiguous group: " + match[0])
                        residue = -offset % 8
                        if required.setdefault(root, residue) != residue:
                            fail("packed virtual memory ranges require incompatible alignments in " + root)
        return required

    def finalize(self, program, constants, *, extra_rungs=(), optimize=True, native_inverse_coils=True,
                 share_temporaries=True, record_owned_bits=False):
        from .boolean_banks import config as boolean_config

        stable_inputs = boolean_config(program).input_image_stable
        apply_rewrites = stable_inputs and optimize
        known_constants = {ref: value == "1" for value, ref in constants.items()}
        if apply_rewrites and not program.subroutines:
            def rewrite_live_out(registers):
                steps, live_out = live_ranges(program, registers, known_constants, self.members)
                entry = master_entry_values(program, registers, self.members, steps, live_out)
                # Keep values that a later scan can read if a fault skips
                # the overwrite in an otherwise ordinary scan.
                return [out | entry for out in live_out] if entry else live_out

            fusible = {
                ref: reg
                for ref, reg in self.registers.items()
                if not reg.persistent and ref not in self.groups
            }
            out = rewrite_live_out(fusible)
            removed = eliminate_dead_stores(
                program, self.registers, self.members, self.groups, REFERENCE, out
            )
            if removed:
                fusible = {
                    ref: reg for ref, reg in fusible.items() if ref in self.registers
                }
                out = rewrite_live_out(fusible)
            fuse_copies(
                program, self.registers, self.members, self.groups, REFERENCE, out,
                native_inverse_coils=native_inverse_coils,
                owned_word_constants=known_constants if native_inverse_coils and not extra_rungs else None,
            )
            if native_inverse_coils and not extra_rungs:
                attach_native_or_labels(program, self.registers, self.members, self.groups, REFERENCE)
        elif apply_rewrites and len(self.reserved["bit"]) == 1024 and not extra_rungs:
            from .subroutine_allocation import compact_full_bit_bank

            compact_full_bit_bank(program, self, known_constants, REFERENCE, effects)
        fixed = {bank: set(cells) for bank, cells in self.reserved.items()}
        mapping = {}
        packed_alignment = self.packed_alignment(program, extra_rungs)

        def choose(ref, forbidden):
            reg = self.registers[ref]
            capacity = 1024 if reg.bank == "bit" else 8000
            stride = 8 if ref in packed_alignment else 1
            for base in range(packed_alignment.get(ref, 0), capacity - reg.width + 1, stride):
                if all(i not in forbidden for i in range(base, base + reg.width)):
                    return base
            fail(
                f"{reg.bank} memory allocation does not fit the target and compiler storage; "
                "conservative allocation/overhead is not proof that no native implementation fits"
            )

        for ref, reg in self.registers.items():
            if reg.persistent:
                base = choose(ref, fixed[reg.bank])
                mapping[ref] = base
                fixed[reg.bank].update(range(base, base + reg.width))
        temporary = {
            ref: reg for ref, reg in self.registers.items() if not reg.persistent
        }
        ordinal = {ref: i for i, ref in enumerate(temporary)}

        def place_temporaries(graph, *, share):
            for ref in sorted(
                temporary, key=lambda r: (-len(graph[r]), -temporary[r].width, ordinal[r])
            ):
                reg = temporary[ref]
                forbidden = set(fixed[reg.bank])
                for other in graph[ref]:
                    if other in mapping:
                        base = mapping[other]
                        forbidden.update(range(base, base + temporary[other].width))
                mapping[ref] = choose(ref, forbidden)
                if not share:
                    fixed[reg.bank].update(range(mapping[ref], mapping[ref] + reg.width))

        if share_temporaries:
            retained_words = {
                cell for ref, reg in self.registers.items() if reg.persistent and reg.bank == "word"
                for cell in range(word_cells(ref).start, word_cells(ref).start + reg.width)
            }
            lifetime = allocation_liveness(
                program,
                temporary,
                known_constants,
                self.members,
                track_defined_words=stable_inputs,
                retained_words=retained_words,
            )
            place_temporaries(interference(temporary, lifetime), share=True)
            conflict = find_placement_conflict(temporary, mapping, lifetime)
            validation = {"status": "proved"}
            if conflict is not None:
                validation = {
                    "status": "disproved", "fallback": "disjoint", "counterexample": conflict,
                }
                share_temporaries = False
            program.metadata["temporary_placement_validation"] = validation
        if not share_temporaries:
            place_temporaries(dict.fromkeys(temporary, ()), share=False)
        names = {
            ref: ref.rstrip("0123456789") + str(mapping[root] + offset)
            for ref, (root, offset) in self.members.items()
        }

        if apply_rewrites:
            cleanup_emission(
                program,
                self.registers,
                self.members,
                self.groups,
                names,
                constants,
                REFERENCE,
            )
            join_literal_word_pairs(program)
            if program.timers:
                join_timer_value_moves(program)
            # The terminal scratch write needs ownership of the next MAST
            # entry. Local-return normalization only owns one task section.
            entry = None
            if share_temporaries and native_inverse_coils and not extra_rungs:
                entry = lifetime[2]
            if pack_output_mirrors(program, self.registers, self.groups, mapping,
                                   swap_colors=share_temporaries, live_on_entry=entry):
                names = {
                    ref: ref.rstrip("0123456789") + str(mapping[root] + offset)
                    for ref, (root, offset) in self.members.items()
                }
            if program.timers:
                join_output_timer_moves(program)

        def rewrite(text):
            return REFERENCE.sub(lambda m: names.get(m[0], m[0]), text)

        program.rungs = [[rewrite(line) for line in rung] for rung in program.rungs]
        for definition in program.subroutines.values():
            definition.rungs = [
                [rewrite(line) for line in rung] for rung in definition.rungs
            ]
        # The caller will place these rungs in the owning execution context.
        for rung in extra_rungs:
            rung[:] = [rewrite(line) for line in rung]
        owners = {bank: {} for bank in fixed}
        for ref, reg in self.registers.items():
            for cell in range(mapping[ref], mapping[ref] + reg.width):
                owners[reg.bank].setdefault(cell, set()).add(ref)
        if record_owned_bits:
            program._compiler_owned_bits = frozenset(
                cell for cell, refs in owners["bit"].items()
                if cell not in self.reserved["bit"]
                and all(ref not in self.groups and not self.registers[ref].persistent for ref in refs)
            )
            program._compiler_owned_words = frozenset(
                cell for cell, refs in owners["word"].items()
                if cell not in self.reserved["word"] and len(refs) == 1
                and all(ref not in self.groups and self.registers[ref] == Register("i16", 1, False) for ref in refs)
            )
            program._compiler_reserved_words = frozenset(self.reserved["word"])
        reused = set().union(
            *(
                refs
                for cells in owners.values()
                for refs in cells.values()
                if len(refs) > 1
            )
        )
        scratch = set(program.metadata.get("comparison_output_tail_translation_validation", {}).get("scratch_cells", ()))
        symbols = {}
        for ref, name in program.symbols.items():
            physical = names.get(ref, ref)
            symbols[physical] = (
                "compiler_reused_" + physical[1:]
                if physical in scratch or self.members.get(ref, (ref, 0))[0] in reused
                else name
            )
        program.symbols = symbols
        program.metadata["allocation"] = {
            "virtual_bits": sum(
                r.width for r in self.registers.values() if r.bank == "bit"
            ),
            "virtual_words": sum(
                r.width for r in self.registers.values() if r.bank == "word"
            ),
            "allocated_bits": len(
                {
                    i
                    for k, r in self.registers.items()
                    if r.bank == "bit"
                    for i in range(mapping[k], mapping[k] + r.width)
                }
            ),
            "allocated_words": len(
                {
                    i
                    for k, r in self.registers.items()
                    if r.bank == "word"
                    for i in range(mapping[k], mapping[k] + r.width)
                }
            ),
            "reserved_bits": len(self.reserved["bit"]),
            "reserved_words": len(self.reserved["word"]),
            "contiguous_groups": len(self.groups),
            "method": "separate temporary storage; globals/explicit addresses reserved"
            if not share_temporaries
            else "call/return CFG liveness across SR contexts; globals/explicit addresses reserved"
            if program.subroutines
            else "conservative CFG liveness; globals unique; explicit addresses and communication buffers reserved",
        }
        if (
            sum(map(len, program.rungs))
            + sum(
                sum(map(len, definition.rungs))
                for definition in program.subroutines.values()
            )
            > 10000
        ):
            fail("instruction budget exceeded after optimization")
        return program
