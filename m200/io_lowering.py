"""Use the isolated MAST task's native I/Q process images directly."""

import re
from dataclasses import dataclass, field

from .bits import STRING
from .edges import BASE as EDGE_BASE
from .flow import ENDS, JUMPS, split_label
from .model import CompileError, OUTPUT_BANK_SIZE, output_address
from .series_proof import INSTRUCTION_LIMIT, Proof, accept_rewrite, parse_fragment, prove_series

Q = re.compile(r"%Q([01])\.(\d+)(?::(\d+))?")
ASSIGN = re.compile(r"(?:OPER\s+)?\[\s*(%[^\s]+?)\s*:=\s*(.*?)\s*\]")
COMPARE = re.compile(r"\[\s*(%M[WD]\d+)\s*(?:>=|<=|<>|=|>|<)\s*([^=<>]+?)\s*\]")
WORD = re.compile(r"%M([WD])(\d+)")
INTEGER = re.compile(r"-?\d+")
MEMORY_BIT = re.compile(r"%M\d+")
INPUT_BIT = re.compile(r"%I0\.\d+")
LOAD_MEMORY_BIT = re.compile(r"LD %M\d+")
STORE_MEMORY_BIT = re.compile(r"ST %M\d+")
CONTACTS = {"LD", "LDN", "AND", "ANDN", "OR", "ORN", "XOR", "XORN"} | EDGE_BASE.keys()
DEFINED_SYSTEM_BITS = {"%S4", "%S5", "%S6", "%S7", "%S13", "%S17", "%S18", "%S20"}


def refs(text):
    result = set()
    for bank, channel, count in Q.findall(text):
        start = int(bank) * OUTPUT_BANK_SIZE + int(channel)
        result.update(range(start, start + int(count or 1)))
    return result


def q_free_ton(rung, ton_blocks):
    if len(rung) not in (4, 7) or rung[0] not in ton_blocks:
        return False
    if not LOAD_MEMORY_BIT.fullmatch(rung[1]) or rung[2] != "IN" or rung[-1] != "END_BLK":
        return False
    return len(rung) == 4 or (
        rung[3:5] == ["OUT_BLK", "LD Q"] and STORE_MEMORY_BIT.fullmatch(rung[5]) is not None
    )


def word_cells(operand):
    match = WORD.fullmatch(operand)
    if match is None:
        return ()
    start = int(match[2])
    return range(start, start + (1 if match[1] == "W" else 2))


@dataclass
class _RunPath:
    unwritten: set
    touched_outputs: set = field(default_factory=set)
    defined_bits: dict = field(default_factory=dict)
    defined_words: set = field(default_factory=set)

    def fork(self):
        return _RunPath(self.unwritten.copy(), self.touched_outputs.copy(),
                        self.defined_bits.copy(), self.defined_words.copy())

    def merge(self, other):
        self.unwritten.update(other.unwritten)
        self.touched_outputs.update(other.touched_outputs)
        self.defined_words.intersection_update(other.defined_words)
        self.defined_bits = {
            bit: value if value == other.defined_bits[bit] else None
            for bit, value in self.defined_bits.items() if bit in other.defined_bits
        }


def initialization(rungs, channels, *, ton_indices=()):
    """Keep the RUN reset until a defined overwrite is proved for each output.

    Walk the first scan's forward paths, including the generated prelude.
    An exit, back edge, opaque effect, or potentially indeterminate read
    keeps the remaining resets on that path.
    """
    owned = set(channels)
    if not owned or not rungs:
        return owned
    required = set()
    labeled_rungs = [split_label(rung) for rung in rungs]
    labels = {label: index for index, (label, _) in enumerate(labeled_rungs) if label is not None}
    arrivals = {0: _RunPath(owned.copy())}
    ton_blocks = {f"BLK %TM{index}" for index in ton_indices}

    def forward(index, path):
        if index == len(labeled_rungs):
            required.update(path.unwritten)
        elif index in arrivals:
            arrivals[index].merge(path)
        else:
            arrivals[index] = path

    def scan_rung(index, rung, path):
        def readable_bit(operand):
            if operand in {"0", "1"} or operand in DEFINED_SYSTEM_BITS or INPUT_BIT.fullmatch(operand):
                return True
            if Q.fullmatch(operand) and ":" not in operand:
                observed = refs(operand)
                # Keep the reset wherever it is the only source of a defined
                # image on a path that reaches this read.
                required.update(path.unwritten & observed)
                return observed <= owned
            return operand in path.defined_bits

        def defined_number(operand):
            if INTEGER.fullmatch(operand):
                return True
            cells = word_cells(operand)
            if cells:
                return path.defined_words.issuperset(cells)
            packed = STRING.fullmatch(operand)
            if packed:
                start = int(packed[2])
                return all(readable_bit(f"%{packed[1]}{i}")
                           for i in range(start, start + int(packed[3])))
            return False

        def write_output(operand, *, unconditional):
            written = refs(operand)
            path.touched_outputs.update(written)
            if unconditional:
                path.unwritten.difference_update(written)

        if q_free_ton(rung, ton_blocks):
            # An enabled timer can observe an indeterminate preset from the
            # retained image, even if the first scan never writes its preset.
            if path.defined_bits.get(rung[1].split()[1]) is not False:
                return False
            if len(rung) == 7:
                path.defined_bits[rung[5].split()[1]] = False
            forward(index + 1, path)
            return True
        acc = False
        for position, line in enumerate(rung):
            parts = line.split(maxsplit=1)
            op, arg = parts[0], parts[1] if len(parts) == 2 else ""
            if op in (*JUMPS, *ENDS):
                taken = True if op in ("JMP", "END") else acc
                if op in ("JMPCN", "ENDCN") and taken is not None:
                    taken = not taken
                if taken is False:
                    continue
                if op in ENDS:
                    required.update(path.unwritten)
                else:
                    target = labels.get(arg)
                    # A jump can change the next rung while the current one
                    # continues. Only a terminal jump has a simple successor.
                    if position != len(rung) - 1:
                        return False
                    if target is None or target <= index:
                        required.update(path.unwritten)
                    else:
                        forward(target, path.fork() if taken is None else path)
                if taken is True:
                    return True
                continue
            assignment = ASSIGN.fullmatch(line)
            if assignment:
                if acc is False:
                    continue
                target, source = assignment.groups()
                cells = word_cells(target)
                value_defined = defined_number(source)
                if cells:
                    if not value_defined:
                        # A raw word copy can propagate indeterminacy without
                        # trapping. Other unmodeled sources can fault here.
                        if not word_cells(source):
                            return False
                        path.defined_words.difference_update(cells)
                    elif acc is True:
                        path.defined_words.update(cells)
                    continue
                if not Q.fullmatch(target) or ":" not in target or not value_defined:
                    return False
                write_output(target, unconditional=acc is True)
            elif op in {"ST", "STN", "S", "R"}:
                if op in {"S", "R"} and acc is False:
                    continue
                if MEMORY_BIT.fullmatch(arg):
                    if op == "ST":
                        path.defined_bits[arg] = acc
                    elif op == "STN":
                        path.defined_bits[arg] = None if acc is None else not acc
                    elif acc is True or arg in path.defined_bits:
                        path.defined_bits[arg] = None if acc is None else op == "S"
                elif Q.fullmatch(arg) and ":" not in arg:
                    write_output(arg, unconditional=op in {"ST", "STN"} or acc is True)
                else:
                    return False
            elif op in CONTACTS:
                stem = EDGE_BASE.get(op, op.rstrip("N"))
                if (stem == "AND" and acc is False) or (stem == "OR" and acc is True):
                    continue
                value = None
                if op in EDGE_BASE:
                    if not INPUT_BIT.fullmatch(arg) and not MEMORY_BIT.fullmatch(arg):
                        return False
                    # These events were sampled at master-cycle entry.
                elif arg.startswith("["):
                    match = COMPARE.fullmatch(arg)
                    if not match or not all(defined_number(part) for part in match.groups()):
                        return False
                else:
                    if not readable_bit(arg):
                        return False
                    value = {"0": False, "1": True, "%S13": True}.get(arg, path.defined_bits.get(arg))
                    if Q.fullmatch(arg) and refs(arg).isdisjoint(path.touched_outputs):
                        # A read before any write pins the reset on this output.
                        value = False
                    if value is not None and op.endswith("N"):
                        value = not value
                if stem == "LD":
                    acc = value
                elif stem == "AND":
                    acc = False if value is False else acc if value is True else None
                elif stem == "OR":
                    acc = True if value is True else acc if value is False else None
                else:
                    acc = None if acc is None or value is None else acc != value
            elif op == "N":
                acc = None if acc is None else not acc
            else:
                return False
        forward(index + 1, path)
        return True

    for index, (_, rung) in enumerate(labeled_rungs):
        path = arrivals.pop(index, None)
        if path is not None and path.unwritten - required and not scan_rung(index, rung, path):
            required.update(path.unwritten)
    return required


def _output_writes(rung):
    written = set()
    for line in rung:
        if assignment := ASSIGN.fullmatch(line):
            operand = assignment[1]
        else:
            op, _, operand = line.partition(" ")
            if op not in ("ST", "STN", "S", "R"):
                continue
        if Q.fullmatch(operand):
            written.update(refs(operand))
    return written


def prove_initial_run_reset_omissions(rungs, channels, validation, *, ton_indices=()):
    retained = set(channels)
    pending = retained - initialization(rungs, retained, ton_indices=ton_indices)
    if not pending:
        return retained

    prefix = []
    instructions = 0
    for rung in rungs:
        instructions += len(rung)
        if instructions > INSTRUCTION_LIMIT:
            proof = Proof("inconclusive", "RUN reset proof prefix exceeds the instruction budget")
            accept_rewrite(validation, proof, prefix, prefix)
            break
        try:
            parse_fragment([rung], ton_indices)
        except CompileError as error:
            proof = Proof("inconclusive", str(error).removeprefix("M200-E: "))
            accept_rewrite(validation, proof, prefix, prefix)
            break
        prefix.append(rung)
        for channel in sorted(pending & _output_writes(rung)):
            # Matching effects and images at this cut make the shared suffix
            # equivalent. Carry earlier omissions into both initial images.
            current = [output_address(bit) for bit in sorted(retained)]
            trial = [output_address(bit) for bit in sorted(retained - {channel})]
            scope = {"run_resets": (current, trial), "ton_indices": ton_indices}
            proof = prove_series(prefix, prefix, **scope)
            if accept_rewrite(validation, proof, prefix, prefix, **scope):
                retained.remove(channel)
                pending.remove(channel)
        if not pending:
            break
    if pending:
        validation["retained_outputs"] = sorted(pending)
    return retained


def elide_proved_run_resets(rungs, required, validation):
    """Try correlated first-scan stores within a modeled straight-line prefix."""
    if not required:
        return required
    prefix = []
    stores = {}
    instructions = 0
    for rung in rungs:
        instructions += len(rung)
        if instructions > INSTRUCTION_LIMIT:
            break
        try:
            parse_fragment([rung], ())
        except CompileError:
            break
        prefix.append(rung)
        op, _, target = rung[-1].partition(" ")
        if op in ("ST", "STN", "S", "R") and Q.fullmatch(target):
            stores.setdefault(target, []).append(len(prefix))

    retained = set(required)
    for channel in sorted(required):
        target = output_address(channel)
        visits = stores.get(target, ())
        if len(visits) < 2:
            continue
        # Compare every observable instruction up to the last candidate
        # overwrite. Equal images at that cut leave the entire suffix equal.
        body = prefix[:visits[-1]]
        current = [output_address(bit) for bit in sorted(retained)]
        trial = [bit for bit in current if bit != target]
        scope = {"run_resets": (current, trial)}
        if accept_rewrite(validation, prove_series(body, body, **scope), body, body, **scope):
            retained.remove(channel)
    return retained


def reset_rungs(channels, *, isolated_master, validation):
    remaining = set(channels)
    result = []
    while remaining:
        start = min(remaining)
        count = 1
        # Startup can use the full expansion-bank carrier only when it owns
        # all 16 outputs. An incomplete bank has no supported packed shape.
        if start == 0:
            while start + count < OUTPUT_BANK_SIZE and start + count in remaining:
                count += 1
        elif start == OUTPUT_BANK_SIZE and remaining.issuperset(
            range(OUTPUT_BANK_SIZE, 2 * OUTPUT_BANK_SIZE)
        ):
            count = OUTPUT_BANK_SIZE
        covered = range(start, start + count)
        scalar = [["LD %S13", "R " + output_address(channel)] for channel in covered]
        if isolated_master and count > 1:
            packed = [["LD %S13", f"[{output_address(start)}:{count}:=0]"]]
            if accept_rewrite(validation, prove_series(scalar, packed), scalar, packed):
                scalar = packed
        result.extend(scalar)
        remaining.difference_update(covered)
    return result
