"""Exact bounded translation validation for direct contacts and scalar stores."""

import re
from dataclasses import dataclass
from typing import Optional, Tuple, Union

from .bits import bit_string
from .boolean_bdd import BDD
from .boolean_graph import serial_bool_word
from .edge_functions import parse as expression_edge
from .flow import ENDS, JUMPS, label_name, split_label
from .indexed import BIT_INDEXED
from .model import CompileError, fail


DECIMAL = r"(?:0|[1-9][0-9]*)"
BOOL = re.compile(rf"%(?:M{DECIMAL}|I0\.(?:[0-9]|1[0-9]|2[0-3])|Q[01]\.(?:[0-9]|1[0-5])|S(?:13|17|18|20))")
MEMORY = re.compile(rf"%M{DECIMAL}")
WORD = rf"%MW{DECIMAL}"
SIGNED_STORAGE = rf"%M[WD]{DECIMAL}"
WORD_ADDRESS = re.compile(rf"%(MW|MD|MF)({DECIMAL})")
WORD_BIT = re.compile(rf"({WORD}):X([0-9]|1[0-5])")
COMPARISON = re.compile(rf"\[\s*({SIGNED_STORAGE})\s*(<=|>=|<>|=|<|>)\s*({SIGNED_STORAGE}|-?{DECIMAL})\s*\]")
LOADS = {"LD", "LDN", "LDR", "LDF"}
CONTACTS = {"AND", "ANDN", "ANDR", "ANDF"}
CONTACTS |= {"OR", "ORN", "XOR", "XORN"}
STORES = {"ST", "STN", "S", "R"}
WORD_STORE = re.compile(rf"\[\s*(%M[WDF]{DECIMAL})\s*:=\s*(.*?)\s*\]")
PACKED_BITS = re.compile(rf"\[\s*(%(?:M|Q[01]\.){DECIMAL}:{DECIMAL})\s*:=\s*(-?{DECIMAL})\s*\]")
PACKED_OUTPUT_COPY = re.compile(
    rf"\[\s*(%Q0\.{DECIMAL}:{DECIMAL})\s*:=\s*(%M{DECIMAL}:{DECIMAL})\s*\]"
)
PACKED_OUTPUT_WORD = re.compile(rf"\[\s*(%Q[01]\.{DECIMAL}:{DECIMAL})\s*:=\s*({WORD})\s*\]")
TIMER_VALUE = re.compile(rf"%TM({DECIMAL})\.V")
WORD_OFFSET = re.compile(rf"({SIGNED_STORAGE})\s+([+-])\s+(-?{DECIMAL})")
LITERAL_MINUS_WORD = re.compile(rf"(-?{DECIMAL})\s+-\s+({SIGNED_STORAGE})")
WORD_SUM = re.compile(rf"({SIGNED_STORAGE})\s+([+-])\s+({SIGNED_STORAGE})")
DIVISION_OPERAND = rf"(?:{SIGNED_STORAGE}|-?{DECIMAL})"
WORD_DIVISION = re.compile(rf"({DIVISION_OPERAND})\s+(/|REM)\s+({DIVISION_OPERAND})")
WORD_PRODUCT = re.compile(rf"({DIVISION_OPERAND})\s+\*\s+({DIVISION_OPERAND})")
WORD_SHIFT = re.compile(rf"(SHL|SHR|ROL|ROR)\s*\(\s*({SIGNED_STORAGE})\s*,\s*({DECIMAL})\s*\)")
LOGIC_OPERAND = rf"(?:{WORD}|-?{DECIMAL})"
WORD_LOGIC = re.compile(rf"({LOGIC_OPERAND})\s+(AND|OR|XOR)\s+({LOGIC_OPERAND})")
WORD_NOT = re.compile(rf"NOT\s*\(\s*({WORD})\s*\)")
WORD_PROJECTION = re.compile(rf"(LW|HW)\s*\(\s*(%MD{DECIMAL})\s*\)")
WORD_CONCAT = re.compile(rf"CONCATW\s*\(\s*({LOGIC_OPERAND})\s*,\s*({LOGIC_OPERAND})\s*\)")
DWORD_ABSOLUTE = re.compile(rf"ABS\s*\(\s*(%MD{DECIMAL})\s*\)")
BDD_WORD_LOGIC = {"AND": "&", "OR": "|", "XOR": "^"}
TIMER_CONTACT = re.compile(rf"LDN? (?:%M{DECIMAL}|%I0\.(?:[0-9]|1[0-9]|2[0-3]))")
TIMER_XOR_CONTACT = re.compile(rf"XOR (%M{DECIMAL})")
TIMER_BLOCK = re.compile(rf"BLK %TM({DECIMAL})")
INPUT_IMAGE_LOAD = re.compile(r"LD (%I0\.(?:[0-9]|1[0-9]|2[0-3]))")
INPUT_IMAGE_READS = LOADS.intersection(("LD", "LDN")) | CONTACTS.difference(("ANDR", "ANDF"))
PARALLEL_INPUT = r"%I0\.(?:[0-9]|1[0-9]|2[0-3])"
PARALLEL_OPEN = re.compile(rf"AND\( ({PARALLEL_INPUT})")
PARALLEL_CONTACT = re.compile(rf"ORN? {PARALLEL_INPUT}")
INSTRUCTION_LIMIT = 48
MAX_INSTRUCTION_LIMIT = 80


def word_comparison(operand):
    match = COMPARISON.fullmatch(operand)
    return match if match and match[1].startswith("%MW") and not match[3].startswith("%MD") else None


def timer_input_contact(line):
    return TIMER_CONTACT.fullmatch(line) or (line.startswith("LD ") and word_comparison(line[3:]))


@dataclass(frozen=True)
class Proof:
    status: str
    reason: str = ""
    counterexample: dict = None


@dataclass(frozen=True)
class WordStore:
    cells: tuple


@dataclass(frozen=True)
class PackedBits:
    bits: tuple


@dataclass(frozen=True)
class PackedOutputWord:
    targets: tuple
    source: str


@dataclass(frozen=True)
class WordBit:
    address: str
    index: int


@dataclass(frozen=True)
class TimerValue:
    address: str


@dataclass(frozen=True)
class TimerUpdate:
    index: int
    load: str
    contact: Union[str, Tuple[str, str, Union[str, int]]]
    coil: Optional[str]
    output: Optional[str]
    xor_contact: Optional[str] = None


@dataclass(frozen=True)
class WordAddition:
    address: str
    offset: int
    complement_source: bool = False


@dataclass(frozen=True)
class WordSum:
    left: str
    right: str
    subtract: bool


@dataclass(frozen=True)
class WordDivision:
    dividend: Union[str, int]
    divisor: Union[str, int]
    remainder: bool


@dataclass(frozen=True)
class WordProduct:
    operands: Tuple[Union[str, int], Union[str, int]]


@dataclass(frozen=True)
class WordShift:
    address: str
    distance: int
    left: bool
    rotate: bool


@dataclass(frozen=True)
class WordLogic:
    operator: str
    operands: Tuple[Union[str, int], ...]


@dataclass(frozen=True)
class WordConversion:
    operator: str
    operands: Tuple[Union[str, int], ...]


@dataclass(frozen=True)
class DwordAbsolute:
    address: str


@dataclass(frozen=True)
class ArithmeticStore:
    cells: tuple
    expression: Union[
        WordAddition, WordSum, WordDivision, WordProduct, WordShift, WordLogic, WordConversion, DwordAbsolute
    ]


@dataclass(frozen=True)
class BitToWord:
    addresses: tuple


@dataclass
class WordState:
    raw: tuple
    mask: tuple
    origins: dict


def word_span(address):
    kind, index_text = WORD_ADDRESS.fullmatch(address).groups()
    start = int(index_text)
    width = 1 if kind == "MW" else 2
    # Addresses above the physical bank are compiler-owned virtual cells.
    if start < 100000 and start + width > 8000:
        fail("word store is outside its address range")
    return tuple(f"%MW{start + offset}" for offset in range(width))


def word_offset(source):
    offset = WORD_OFFSET.fullmatch(source)
    if offset:
        address, operator, text = offset.groups()
    elif subtraction := LITERAL_MINUS_WORD.fullmatch(source):
        text, address = subtraction.groups()
    else:
        return None

    literal = int(text)
    bound = 1 << (15 if address.startswith("%MW") else 31)
    if not -bound <= literal < bound:
        return None
    # For signed x, c - x equals ~x + (c + 1). Keep the mathematical
    # offset even when it is one past the signed maximum.
    if offset is None:
        return WordAddition(address, literal + 1, complement_source=True)
    return WordAddition(address, literal if operator == "+" else -literal)


def word_addition(source):
    if pair := WORD_SUM.fullmatch(source):
        left, operator, right = pair.groups()
        return WordSum(left, right, subtract=operator == "-")
    return word_offset(source)


def addition_sources(addition):
    return (addition.address,) if isinstance(addition, WordAddition) else (addition.left, addition.right)


def word_shift(source):
    if match := WORD_SHIFT.fullmatch(source):
        opcode, operand, distance = match.groups()
        return WordShift(operand, int(distance), opcode in ("SHL", "ROL"), opcode.startswith("RO"))
    return None


def word_logic(source):
    if match := WORD_LOGIC.fullmatch(source):
        left, operator, right = match.groups()
        return WordLogic(operator, tuple(x if x.startswith("%") else int(x) for x in (left, right)))
    if match := WORD_NOT.fullmatch(source):
        return WordLogic("NOT", (match[1],))
    return None


def word_conversion(source):
    if match := WORD_PROJECTION.fullmatch(source):
        return WordConversion(match[1], (match[2],))
    if match := WORD_CONCAT.fullmatch(source):
        inputs = tuple(value if value.startswith("%") else int(value) for value in match.groups())
        return WordConversion("CONCATW", inputs)
    return None


def dword_absolute(source):
    if match := DWORD_ABSOLUTE.fullmatch(source):
        return DwordAbsolute(match[1])
    return None


def word_product(source):
    if match := WORD_PRODUCT.fullmatch(source):
        left, right = match.groups()
        return WordProduct((left if left.startswith("%") else int(left), right if right.startswith("%") else int(right)))
    return None


def parse_word_store(assignment):
    target, source = assignment.groups()
    sinks = word_span(target)
    timer = TIMER_VALUE.fullmatch(source)
    addition = word_addition(source)
    division = WORD_DIVISION.fullmatch(source)
    bound = 1 << (16 * len(sinks) - 1)
    if WORD_ADDRESS.fullmatch(source):
        if target[:3] != source[:3]:
            fail("word copy changes the operand type")
        values = word_span(source)
    elif timer and target.startswith("%MW") and int(timer[1]) < 255:
        values = (TimerValue(source),)
    elif addition:
        for address in addition_sources(addition):
            if target[:3] != address[:3]:
                fail("series proof addition operands have different widths")
            word_span(address)
        return ArithmeticStore(sinks, addition)
    elif division and target.startswith(("%MW", "%MD")):
        left, operator, right = division.groups()
        operands = tuple(value if value.startswith("%") else int(value) for value in (left, right))
        for value in operands:
            if isinstance(value, str):
                if target[:3] != value[:3]:
                    fail("series proof division operands have different widths")
                word_span(value)
            elif not -bound <= value < bound:
                fail(f"division operand outside signed i{16 * len(sinks)}")
        return ArithmeticStore(sinks, WordDivision(*operands, remainder=operator == "REM"))
    elif product := word_product(source):
        if not target.startswith(("%MW", "%MD")):
            fail("series proof multiplication requires an integer destination")
        for value in product.operands:
            if isinstance(value, str):
                if target[:3] != value[:3]:
                    fail("series proof multiplication operands have different widths")
                word_span(value)
            elif not -bound <= value < bound:
                fail(f"multiplication operand outside signed i{16 * len(sinks)}")
        return ArithmeticStore(sinks, product)
    elif shift := word_shift(source):
        if target[:3] != shift.address[:3]:
            fail("series proof shift operands have different widths")
        word_span(shift.address)
        if not 1 <= shift.distance <= 16 * len(sinks):
            fail("series proof shift count outside operand width")
        return ArithmeticStore(sinks, shift)
    elif logic := word_logic(source):
        if not target.startswith("%MW"):
            fail("series proof word logic requires a WORD destination")
        for operand in logic.operands:
            if isinstance(operand, str):
                word_span(operand)
            elif not -32768 <= operand < 32768:
                fail("series proof logic operand outside signed i16")
        return ArithmeticStore(sinks, logic)
    elif conversion := word_conversion(source):
        kind = "%MD" if conversion.operator == "CONCATW" else "%MW"
        if not target.startswith(kind):
            fail("series proof word conversion uses an incompatible destination")
        for operand in conversion.operands:
            if isinstance(operand, str):
                word_span(operand)
            elif not -32768 <= operand < 32768:
                fail("series proof CONCATW operand outside signed i16")
        return ArithmeticStore(sinks, conversion)
    elif absolute := dword_absolute(source):
        if not target.startswith("%MD"):
            fail("series proof ABS requires a DWORD destination")
        word_span(absolute.address)
        return ArithmeticStore(sinks, absolute)
    elif target.startswith(("%MW", "%MD")) and re.fullmatch(
        rf"%(?:M{DECIMAL}:(?:1|16|32)|I0\.{DECIMAL}:{DECIMAL})", source,
    ):
        bank, start, width = bit_string(source, width=16 * len(sinks))
        addresses = tuple(f"%{bank}{start + offset}" for offset in range(width))
        values = tuple(BitToWord(addresses[offset:offset + 16])
                       for offset in range(0, 16 * len(sinks), 16))
    elif re.fullmatch(rf"-?{DECIMAL}", source):
        value, width = int(source), len(sinks)
        if target.startswith("%MF") or not -bound <= value < bound:
            fail("literal word store is outside its type range")
        values = tuple((value >> (offset * 16)) & 65535 for offset in range(width))
    else:
        fail("unsupported numeric source in series proof: " + source)
    return WordStore(tuple(zip(sinks, values)))


def parse_comparison(operand):
    match = COMPARISON.fullmatch(operand)
    if match is None:
        fail("unsupported contact in series proof: " + operand)
    left, relation, right = match.groups()
    cells = word_span(left)
    if right.startswith("%"):
        if left[:3] != right[:3]:
            fail("series proof comparison operands have different widths")
        word_span(right)
    else:
        right = int(right)
        bound = 1 << (16 * len(cells) - 1)
        if not -bound <= right < bound:
            fail(f"series proof comparison literal outside signed i{16 * len(cells)}")
    return left, relation, right


def _coil_line(line):
    parts = line.split(maxsplit=1)
    return len(parts) == 2 and parts[0] in STORES


def expression_binding(binding, original, private_bits, dead_bits, known_bits):
    """Relate one source edge's history to a defined, live compiler cell."""
    if binding is None:
        return None
    if (not isinstance(binding, (list, tuple)) or len(binding) != 2
            or any(not isinstance(value, str) for value in binding)):
        fail("invalid expression history proof binding")
    op, cell = binding
    if (not expression_edge(op) or not MEMORY.fullmatch(cell)
            or cell not in private_bits or cell not in known_bits or cell in dead_bits
            or not isinstance(original, (list, tuple)) or len(original) != 1
            or not isinstance(original[0], (list, tuple)) or len(original[0]) != 3
            or original[0][1] != op
            or any(not isinstance(line, str) or re.search(rf"{re.escape(cell)}(?![0-9])", line)
                   for line in (original[0][0], original[0][2]))):
        fail("invalid expression history proof binding")
    return op, cell


def parse_fragment(rungs, ton_indices, *, instruction_limit=INSTRUCTION_LIMIT,
                   expression_state=None, forward_jumps=False):
    if not isinstance(rungs, (list, tuple)):
        fail("series proof expects a list of rungs")
    if type(instruction_limit) is not int or not 1 <= instruction_limit <= MAX_INSTRUCTION_LIMIT:
        fail("invalid series proof instruction budget")
    if type(forward_jumps) is not bool:
        fail("invalid forward jump scope in series proof")
    decoded = []
    labels = {}
    jumps = []
    count = 0
    updated = set()
    reads_timer_value = False
    for rung_number, rung in enumerate(rungs):
        if not isinstance(rung, (list, tuple)) or len(rung) < 2:
            fail("series proof expects a load and a scalar terminal store")
        count += len(rung)
        if count > instruction_limit:
            fail("series proof instruction budget exceeded")
        if not all(isinstance(line, str) and len(line) <= 256 for line in rung):
            fail("unsupported instruction in series proof")
        if forward_jumps:
            label, rung = split_label(rung)
            if label is not None:
                if label in labels:
                    fail("duplicate label in series proof: " + label)
                labels[label] = rung_number
            if len(rung) < 2:
                fail("series proof expects a load and a terminal action")
        if block := TIMER_BLOCK.fullmatch(rung[0]):
            timer = int(block[1])
            xor_contact = TIMER_XOR_CONTACT.fullmatch(rung[2]) if len(rung) > 2 else None
            pin = 3 if xor_contact else 2
            input_only = len(rung) == pin + 2
            if (
                timer not in ton_indices or timer in updated or len(rung) not in (pin + 2, pin + 5)
                or not (timer_input_contact(rung[1]) or input_only and rung[1] == "LD 0")
                or xor_contact and not MEMORY.fullmatch(rung[1].split(maxsplit=1)[1])
                or rung[pin] != "IN" or rung[-1] != "END_BLK"
                or not input_only and tuple(rung[pin + 1:pin + 3]) != ("OUT_BLK", "LD Q")
            ):
                fail("series proof requires a single direct update of each admitted TON")
            coil = output = None
            if not input_only:
                coil, _, output = rung[pin + 3].partition(" ")
                if (coil not in ("ST", "S", "R") or not BOOL.fullmatch(output)
                        or not output.startswith(("%M", "%Q"))):
                    fail("unsupported TON output coil in series proof")
            load, contact = rung[1].split(maxsplit=1)
            if contact.startswith("["):
                contact = parse_comparison(contact)
            decoded.append([("TON", TimerUpdate(
                timer, load, contact, coil, output, xor_contact[1] if xor_contact else None,
            ))])
            updated.add(timer)
            continue
        if (len(rung) >= 5 and rung[-4] == "MPS" and rung[-2] == "MPP"
                and _coil_line(rung[-3]) and _coil_line(rung[-1])):
            # Each branch only writes a coil. It cannot change the saved
            # accumulator, so both writes consume the same predicate.
            rung = [*rung[:-4], rung[-3], rung[-1]]
        coil_start = len(rung)
        for line in reversed(rung[1:]):
            if not _coil_line(line):
                break
            coil_start -= 1
        row = []
        parallel = (
            PARALLEL_OPEN.fullmatch(rung[1])
            if len(rung) == 6 and rung[0].startswith("LD ") and word_comparison(rung[0][3:])
            and all(PARALLEL_CONTACT.fullmatch(line) for line in rung[2:4])
            and rung[4] == ")" and WORD_STORE.fullmatch(rung[-1])
            else None
        )
        selector = serial_bool_word(rung)
        for index, line in enumerate(rung):
            if expression_state and line == expression_state[0]:
                row.append(expression_state)
                continue
            if selector and index == 2:
                row.append(("N", None))
                continue
            if parallel and index == 1:
                row.append(("AND(", parallel[1]))
                continue
            if parallel and index == 4:
                row.append((")", None))
                continue
            last = index == len(rung) - 1
            inline = line.startswith("OPER ")
            assignment = (
                WORD_STORE.fullmatch(line[5:] if inline else line)
                if last or (index > 0 and inline) else None
            )
            if assignment:
                store = parse_word_store(assignment)
                if isinstance(store, WordStore):
                    reads_timer_value |= any(isinstance(source, TimerValue) for _, source in store.cells)
                row.append(("WORD", store))
                continue
            packed = (PACKED_BITS.fullmatch(line[5:] if inline else line)
                      if last or (index > 0 and inline) else None)
            if packed:
                bank, start, width = bit_string(packed[1], writable=True, width=16)
                pattern = int(packed[2])
                if not -32768 <= pattern <= 32767:
                    fail("packed bit literal outside signed i16")
                row.append(("PACKED_BITS", PackedBits(tuple(
                    (f"%{bank}{start + i}", (pattern >> i) & 1) for i in range(width)
                ))))
                continue
            packed_copy = (PACKED_OUTPUT_COPY.fullmatch(line[5:] if inline else line)
                           if last or (index > 0 and inline) else None)
            if packed_copy:
                bank, start, width = bit_string(packed_copy[1], writable=True, width=16)
                source_bank, source_start, source_width = bit_string(packed_copy[2], width=16)
                if width != source_width:
                    fail("packed output copy must have equal widths")
                row.append(("PACKED_BITS", PackedBits(tuple(
                    (f"%{bank}{start + i}", f"%{source_bank}{source_start + i}")
                    for i in range(width)
                ))))
                continue
            packed_word = (PACKED_OUTPUT_WORD.fullmatch(line[5:] if inline else line)
                           if last or (index > 0 and inline) else None)
            if packed_word:
                bank, start, width = bit_string(packed_word[1], writable=True, width=16)
                word_span(packed_word[2])
                targets = tuple(f"%{bank}{start + bit}" for bit in range(width))
                row.append(("PACKED_OUTPUT_WORD", PackedOutputWord(targets, packed_word[2])))
                continue
            parts = line.split(maxsplit=1)
            if len(parts) != 2:
                fail("unsupported instruction in series proof")
            op, operand = parts
            if forward_jumps and last and op in JUMPS:
                jumps.append((rung_number, label_name(operand)))
                row.append((op, operand))
                continue
            if index >= coil_start:
                if not BOOL.fullmatch(operand) or not (
                    operand.startswith(("%M", "%Q")) or op == "R" and operand in ("%S17", "%S18")
                ):
                    fail("unsupported store address in series proof: " + operand)
                row.append((op, operand))
                continue
            if last or op not in (LOADS if index == 0 else CONTACTS):
                fail("unsupported opcode in series proof: " + op)
            if op in ("LDR", "LDF", "ANDR", "ANDF"):
                if not BOOL.fullmatch(operand) or not operand.startswith("%I0."):
                    fail("series proof supports only sampled embedded input edges")
            elif operand not in ("0", "1") and not BOOL.fullmatch(operand):
                bit = WORD_BIT.fullmatch(operand)
                if bit:
                    row.append((op, WordBit(bit[1], int(bit[2]))))
                    continue
                operand = parse_comparison(operand)
            row.append((op, operand))
        decoded.append(row)
    if updated and reads_timer_value:
        fail("series proof does not mix TON updates with timer value loads")
    for source, label in jumps:
        destination = labels.get(label)
        if destination is None or destination <= source:
            fail("series proof requires a forward jump to a label inside the fragment")
        op, _ = decoded[source][-1]
        decoded[source][-1] = (op, destination)
    return decoded


class Domain:
    def __init__(self, bdd, fragments, known_bits, known_words=()):
        self.bdd = bdd
        self.known_bits = known_bits
        words = set()
        timers = set()
        for fragment in fragments:
            for rung in fragment:
                for _, operand in rung:
                    if isinstance(operand, ArithmeticStore):
                        words.update(operand.cells)
                        expression = operand.expression
                        if isinstance(expression, (WordShift, DwordAbsolute)):
                            sources = (expression.address,)
                        elif isinstance(expression, WordDivision):
                            sources = (expression.dividend, expression.divisor)
                        elif isinstance(expression, (WordLogic, WordConversion, WordProduct)):
                            sources = expression.operands
                        else:
                            sources = addition_sources(expression)
                        for source in sources:
                            if isinstance(source, str):
                                words.update(word_span(source))
                    elif isinstance(operand, WordStore):
                        for target, source in operand.cells:
                            words.add(target)
                            if isinstance(source, str):
                                words.add(source)
                            elif isinstance(source, TimerValue):
                                timers.add(source.address)
                    elif isinstance(operand, WordBit):
                        words.add(operand.address)
                    elif isinstance(operand, PackedOutputWord):
                        words.add(operand.source)
                    if isinstance(operand, TimerUpdate):
                        operand = operand.contact
                    if isinstance(operand, tuple):
                        words.update(word_span(operand[0]))
                        if isinstance(operand[2], str):
                            words.update(word_span(operand[2]))
        raw = {address: [] for address in sorted(words)}
        masks = {address: [] for address in raw}
        timer_raw = {address: [] for address in sorted(timers)}
        # Interleave neighboring significance levels for word-to-word order
        # predicates. One raw word supplies every use of that address.
        for bit in range(16):
            for address, cells in raw.items():
                cells.append(bdd.atom(("word", address, bit)))
                masks[address].append(0 if address in known_words else bdd.atom(("word_mask", address, bit)))
            for address, cells in timer_raw.items():
                cells.append(bdd.atom(("timer_value", address, bit)))
        self.words = {
            address: WordState(
                tuple(cells), tuple(masks[address]), {address: any_node(bdd, masks[address])}
            )
            for address, cells in raw.items()
        }
        self.timer_values = {address: tuple(cells) for address, cells in timer_raw.items()}
        self.relations = {}

    def bit(self, address):
        known = address in self.known_bits or address.startswith(("%I", "%S"))
        return self.bdd.atom(("bit", address)), 0 if known else self.unknown(address)

    def unknown(self, address):
        return self.bdd.atom(("indeterminate", address))

    def relation(self, left, op, right):
        key = (left, op, right)
        if key in self.relations:
            return self.relations[key]
        bdd = self.bdd
        equal, less = 1, 0
        for bit, (a, b) in enumerate(zip(left, right)):
            if bit == len(left) - 1:
                a, b = bdd.negate(a), bdd.negate(b)  # signed order via sign-bit bias
            same = bdd.negate(bdd.combine("^", a, b))
            equal = bdd.combine("&", equal, same)
            less = bdd.combine("|", bdd.combine("&", bdd.negate(a), b), bdd.combine("&", same, less))
        less_equal = bdd.combine("|", less, equal)
        result = {
            "=": equal,
            "<>": bdd.negate(equal),
            "<": less,
            "<=": less_equal,
            ">": bdd.negate(less_equal),
            ">=": bdd.negate(less),
        }[op]
        self.relations[key] = result
        return result


class Execution:
    def __init__(self, domain, private_bits, private_words):
        self.domain = domain
        self.bdd = domain.bdd
        self.private_bits = private_bits
        self.private_words = private_words
        self.image = {}
        self.words = {}
        self.faults = {}
        self.writes = []
        self.running = 1

    def observe(self, address, unknown, enabled, origin=None):
        bdd = self.bdd
        fault = bdd.combine("&", self.running, bdd.combine("&", enabled, unknown))
        if fault:
            key = (address, origin or "")
            self.faults[key] = bdd.combine("|", self.faults.get(key, 0), fault)
            self.running = bdd.combine("&", self.running, bdd.negate(fault))

    def read_word(self, address, enabled, bit=None):
        name = address if bit is None else f"{address}:X{bit}"
        cells = []
        for cell in word_span(address):
            word = self.word(cell)
            for origin, present in word.origins.items():
                unknown = present if bit is None else self.bdd.combine("&", present, word.mask[bit])
                self.observe(name, unknown, enabled, origin)
            cells.extend(word.raw)
        return tuple(cells) if bit is None else cells[bit]

    def read(self, op, operand, enabled):
        bdd = self.bdd
        if isinstance(operand, tuple):
            left, relation, right = operand
            # The VM observes first the left operand, then the right operand.
            left_cells = self.read_word(left, enabled)
            right_cells = (
                self.read_word(right, enabled) if isinstance(right, str) else literal_bits(right, len(left_cells))
            )
            return self.domain.relation(left_cells, relation, right_cells)
        if isinstance(operand, WordBit):
            return self.read_word(operand.address, enabled, operand.index)
        if operand in ("0", "1"):
            return int(operand)
        value, unknown = self.image.get(operand) or self.domain.bit(operand)
        self.observe(operand, unknown, enabled)
        if op in ("LDR", "LDF", "ANDR", "ANDF"):
            previous = bdd.atom(("input_edge_previous", operand))
            return bdd.combine("&", value, bdd.negate(previous)) if op.endswith("R") else (
                bdd.combine("&", previous, bdd.negate(value))
            )
        return value

    def word(self, address):
        return self.words.get(address) or self.domain.words[address]

    def numeric_value(self, source, guard):
        if isinstance(source, str):
            return self.word(source)
        if isinstance(source, TimerValue):
            # Reading V refreshes the instance; preserve that visit in order.
            # There is no timer mutation or clock advance inside a fragment.
            self.writes.append((source.address, guard, 0))
            return WordState(self.domain.timer_values[source.address], (0,) * 16, {})
        if isinstance(source, BitToWord):
            levels = tuple(self.read("LD", address, guard) for address in source.addresses)
            return WordState(levels + (0,) * (16 - len(levels)), (0,) * 16, {})
        return WordState(literal_bits(source), (0,) * 16, {})

    def arithmetic_operand(self, operand, width):
        if isinstance(operand, int):
            return WordState(literal_bits(operand, width), (0,) * width, {})
        cells = [self.word(address) for address in word_span(operand)]
        if len(cells) == 1:
            return cells[0]
        bdd = self.bdd
        origins, earlier_defined = {}, 1
        for cell in cells:
            # A double-word read reports the first poisoned word cell.
            for reason, condition in cell.origins.items():
                active = bdd.combine("&", earlier_defined, condition)
                origins[reason] = bdd.combine("|", origins.get(reason, 0), active)
            earlier_defined = bdd.combine("&", earlier_defined, bdd.negate(any_node(bdd, cell.mask)))
        return WordState(
            tuple(bit for cell in cells for bit in cell.raw),
            tuple(bit for cell in cells for bit in cell.mask),
            origins,
        )

    def add_word(self, backing, source, guard):
        bdd = self.bdd
        width = len(backing)
        word = self.arithmetic_operand(source.address, width)
        unknown = any_node(bdd, word.mask)
        known = bdd.negate(unknown)
        source_bits = tuple(bdd.negate(bit) for bit in word.raw) if source.complement_source else word.raw
        result, carry = [], 0
        for cell, literal in zip(source_bits, literal_bits(source.offset, width)):
            result.append(bdd.combine("^", bdd.combine("^", cell, literal), carry))
            carry = bdd.combine("|" if literal else "&", cell, carry)
        same_sign = source_bits[-1] if source.offset < 0 else bdd.negate(source_bits[-1])
        sign_changed = bdd.combine("^", source_bits[-1], result[-1])
        overflow = bdd.combine("&", guard, bdd.combine("&", known, bdd.combine("&", same_sign, sign_changed)))
        self.record_overflow(overflow)
        # Arithmetic on an indeterminate input poisons the complete
        # destination while leaving its old raw bits untouched.
        raw = tuple(select(bdd, known, bit, previous)
                    for bit, previous in zip(result, backing))
        return WordState(raw, (unknown,) * width, word.origins)

    def binary_operands(self, addresses, width):
        bdd = self.bdd
        left, right = (self.arithmetic_operand(value, width) for value in addresses)
        left_known = bdd.negate(any_node(bdd, left.mask))
        both_known = bdd.combine("&", left_known, bdd.negate(any_node(bdd, right.mask)))
        # The VM propagates the first indeterminate operand in source order.
        origins = dict(left.origins)
        for reason, condition in right.origins.items():
            active = bdd.combine("&", left_known, condition)
            origins[reason] = bdd.combine("|", origins.get(reason, 0), active)
        return left.raw, right.raw, both_known, origins

    def sum_words(self, backing, source, guard):
        bdd = self.bdd
        width = len(backing)
        left, right, defined, origins = self.binary_operands((source.left, source.right), width)
        enabled = bdd.combine("&", guard, defined)
        raw = backing
        if enabled:
            if source.subtract:
                right = tuple(bdd.negate(bit) for bit in right)
            result, _ = add_cells(bdd, left, right, int(source.subtract))
            same_sign = bdd.negate(bdd.combine("^", left[-1], right[-1]))
            sign_changed = bdd.combine("^", left[-1], result[-1])
            overflow = bdd.combine("&", enabled, bdd.combine("&", same_sign, sign_changed))
            self.record_overflow(overflow)
            raw = select_cells(bdd, defined, result, backing)
        return WordState(raw, (bdd.negate(defined),) * width, origins)

    def divide_word(self, backing, source, guard):
        bdd = self.bdd
        width = len(backing)
        left, right, both_known, origins = self.binary_operands((source.dividend, source.divisor), width)
        zero = bdd.negate(any_node(bdd, right))
        zero_error = bdd.combine("&", both_known, zero)
        minimum = literal_bits(-(1 << (width - 1)), width)
        min_divided_by_negative_one = bdd.combine("&", equal_cells(bdd, left, minimum),
                                                  equal_cells(bdd, right, literal_bits(-1, width)))
        overflow = bdd.combine("&", both_known, bdd.combine("|", zero, min_divided_by_negative_one))
        self.record_overflow(bdd.combine("&", guard, overflow))

        if zero_error:
            reason = "integer division by zero"
            origins[reason] = bdd.combine("|", origins.get(reason, 0), zero_error)
        defined = bdd.combine("&", both_known, bdd.negate(zero))
        raw = backing
        if bdd.combine("&", guard, defined):
            result = signed_division(bdd, left, right, source.remainder)
            raw = select_cells(bdd, defined, result, raw)
        return WordState(raw, (bdd.negate(defined),) * width, origins)

    def multiply_word(self, backing, product, guard):
        bdd = self.bdd
        width = len(backing)
        left, right, defined, origins = self.binary_operands(product.operands, width)
        enabled = bdd.combine("&", guard, defined)
        raw = backing
        if enabled:
            factor, operand = signed_constant(right), left
            if factor is None:
                factor, operand = signed_constant(left), right
            if factor is None:
                fail("series proof of integer multiplication requires a constant operand")

            # Compute the exact signed input interval that fits at this width.
            bound = 1 << (width - 1)
            if factor:
                lower, upper = (-bound, bound - 1) if factor > 0 else (bound - 1, -bound)
                low, high = -(-lower // factor), upper // factor
                under = self.domain.relation(operand, "<", literal_bits(low, width)) if low > -bound else 0
                over = self.domain.relation(operand, ">", literal_bits(high, width)) if high < bound - 1 else 0
                self.record_overflow(bdd.combine("&", enabled, bdd.combine("|", under, over)))

            # The stored result is modular even when the mathematical result
            # overflows. Every set bit of the magnitude adds one shifted term.
            magnitude = abs(factor)
            result = (0,) * width
            for shift in range(magnitude.bit_length()):
                if magnitude & (1 << shift):
                    term = (0,) * shift + operand[:width - shift]
                    result, _ = add_cells(bdd, result, term, 0)
            if factor < 0:
                result = negate_cells(bdd, result)
            raw = select_cells(bdd, defined, result, backing)
        return WordState(raw, (bdd.negate(defined),) * width, origins)

    def shift_word(self, backing, shift, guard):
        bdd = self.bdd
        width, distance = len(backing), shift.distance
        source = self.arithmetic_operand(shift.address, width)
        unknown = any_node(bdd, source.mask)
        defined = bdd.negate(unknown)
        zeros = (0,) * distance
        if shift.left:
            result = (source.raw[-distance:] if shift.rotate else zeros) + source.raw[:-distance]
            carry = source.raw[width - distance]
        else:
            result = source.raw[distance:] + (source.raw[:distance] if shift.rotate else zeros)
            carry = source.raw[distance - 1]
        self.write_bit("%S17", carry, bdd.combine("&", guard, defined))
        return WordState(select_cells(bdd, defined, result, backing), (unknown,) * width, source.origins)

    def logic_word(self, backing, logic, _guard):
        bdd = self.bdd
        width = len(backing)
        if logic.operator == "NOT":
            source = self.arithmetic_operand(logic.operands[0], width)
            defined = bdd.negate(any_node(bdd, source.mask))
            origins = source.origins
            result = tuple(bdd.negate(bit) for bit in source.raw)
        else:
            left, right, defined, origins = self.binary_operands(logic.operands, width)
            operator = BDD_WORD_LOGIC[logic.operator]
            result = tuple(bdd.combine(operator, a, b) for a, b in zip(left, right))
        # Undefined operands propagate their first reason and leave the raw
        # destination in place. Logical instructions do not change ALU flags.
        raw = select_cells(bdd, defined, result, backing)
        return WordState(raw, (bdd.negate(defined),) * width, origins)

    def convert_word(self, backing, conversion, _guard):
        bdd = self.bdd
        if conversion.operator == "CONCATW":
            low, high, defined, origins = self.binary_operands(conversion.operands, 16)
            result = low + high
        else:
            source = self.arithmetic_operand(conversion.operands[0], 32)
            defined = bdd.negate(any_node(bdd, source.mask))
            origins = source.origins
            result = source.raw[:16] if conversion.operator == "LW" else source.raw[16:]
        # These are numeric operations. A poisoned operand leaves the raw
        # destination in place and invalidates the entire result.
        raw = select_cells(bdd, defined, result, backing)
        return WordState(raw, (bdd.negate(defined),) * len(backing), origins)

    def absolute_dword(self, backing, absolute, guard):
        bdd = self.bdd
        source = self.arithmetic_operand(absolute.address, 32)
        unknown = any_node(bdd, source.mask)
        defined = bdd.negate(unknown)
        negative = source.raw[-1]
        minimum = bdd.combine("&", negative, bdd.negate(any_node(bdd, source.raw[:-1])))
        self.record_overflow(bdd.combine("&", bdd.combine("&", guard, defined), minimum))
        result = select_cells(bdd, negative, negate_cells(bdd, source.raw), source.raw)
        return WordState(select_cells(bdd, defined, result, backing), (unknown,) * 32, source.origins)

    def record_overflow(self, overflow):
        if overflow:
            previous, _ = self.image.get("%S18") or self.domain.bit("%S18")
            self.image["%S18"] = (self.bdd.combine("|", previous, overflow), 0)
            self.writes.append(("%S18", overflow, 1))

    def write_words(self, store, guard):
        if not guard:
            return
        # Capture all source cells before the first write, including overlap.
        if isinstance(store, ArithmeticStore):
            backing = tuple(bit for cell in store.cells for bit in self.word(cell).raw)
            expression = store.expression
            if isinstance(expression, WordAddition):
                calculate = self.add_word
            elif isinstance(expression, WordSum):
                calculate = self.sum_words
            elif isinstance(expression, WordShift):
                calculate = self.shift_word
            elif isinstance(expression, WordLogic):
                calculate = self.logic_word
            elif isinstance(expression, WordConversion):
                calculate = self.convert_word
            elif isinstance(expression, DwordAbsolute):
                calculate = self.absolute_dword
            elif isinstance(expression, WordProduct):
                calculate = self.multiply_word
            else:
                calculate = self.divide_word
            result = calculate(backing, expression, guard)
            updates = []
            for index, cell in enumerate(store.cells):
                part = slice(16 * index, 16 * (index + 1))
                updates.append((cell, WordState(result.raw[part], result.mask[part], result.origins)))
        else:
            updates = [(target, self.numeric_value(source, guard)) for target, source in store.cells]
        bdd = self.bdd
        guard = bdd.combine("&", guard, self.running)
        if not guard:
            return
        for address, value in updates:
            old = self.word(address)
            if guard == 1 or value == old:
                self.words[address] = value
            else:
                origins = {}
                for origin in sorted(value.origins.keys() | old.origins.keys()):
                    present = select(bdd, guard, value.origins.get(origin, 0), old.origins.get(origin, 0))
                    if present:
                        origins[origin] = present
                self.words[address] = WordState(
                    tuple(select(bdd, guard, a, b) for a, b in zip(value.raw, old.raw)),
                    tuple(select(bdd, guard, a, b) for a, b in zip(value.mask, old.mask)),
                    origins,
                )
            if address not in self.private_words:
                self.writes.append((address, guard, value))

    def write_bit(self, target, value, guard):
        bdd = self.bdd
        old_value, old_unknown = self.image.get(target) or self.domain.bit(target)
        self.image[target] = (
            select(bdd, guard, value, old_value),
            bdd.combine("&", bdd.negate(guard), old_unknown),
        )
        if guard and target not in self.private_bits:
            self.writes.append((target, guard, value))

    def write_packed_bits(self, target, guard):
        # A packed copy reads its complete source before writing the first bit.
        values = [(address, self.read("LD", bit, guard) if isinstance(bit, str) else bit)
                  for address, bit in target.bits]
        guard = self.bdd.combine("&", guard, self.running)
        for address, bit in values:
            self.write_bit(address, bit, guard)

    def write_packed_output_word(self, transfer, guard):
        word = self.word(transfer.source)
        if self.bdd.combine("&", guard, any_node(self.bdd, word.mask)):
            # An indeterminate carrier can poison each output without
            # changing the raw process image. That path needs a richer model.
            fail("packed output carrier may be indeterminate")
        for address, bit in zip(transfer.targets, word.raw):
            self.write_bit(address, bit, guard)

    def update_ton(self, timer):
        bdd = self.bdd
        enabled = self.read(timer.load, timer.contact, 1)
        if timer.load == "LDN":
            enabled = bdd.negate(enabled)
        if timer.xor_contact is not None:
            right = self.read("XOR", timer.xor_contact, self.running)
            enabled = bdd.combine("^", enabled, right)
        preset = f"%TM{timer.index}.P"
        self.observe(preset, self.domain.unknown(preset), enabled)
        if self.running:
            self.writes.append((f"%TM{timer.index}.IN", self.running, enabled))
        if timer.coil is None:
            return
        # The update and Q refresh use the same scan time in the isolated
        # task. A disabled TON always clears Q. For an enabled TON the
        # result is arbitrary but shared for the same instance and input.
        done = bdd.combine("&", enabled, bdd.atom(("timer_q_when_enabled", timer.index)))
        if timer.coil == "ST":
            self.write_bit(timer.output, done, self.running)
        else:
            self.write_bit(timer.output, int(timer.coil == "S"), bdd.combine("&", self.running, done))

    def execute(self, fragment):
        bdd = self.bdd
        # Each concrete path visits these rungs at most once, in order. A
        # write updates the shared image only on the paths reaching it.
        arrivals = [self.running] + [0] * len(fragment)
        for index, rung in enumerate(fragment):
            self.running = arrivals[index]
            if rung[0][0] == "TON":
                self.update_ton(rung[0][1])
                arrivals[index + 1] = bdd.combine("|", arrivals[index + 1], self.running)
                continue
            accumulator = 0
            outer = None
            for op, operand in rung:
                if op in JUMPS:
                    taken = 1 if op == "JMP" else accumulator
                    if op == "JMPCN":
                        taken = bdd.negate(taken)
                    jumping = bdd.combine("&", self.running, taken)
                    arrivals[operand] = bdd.combine("|", arrivals[operand], jumping)
                    self.running = bdd.combine("&", self.running, bdd.negate(taken))
                    continue
                if op.startswith(("RISING", "FALLING")):
                    current = accumulator
                    previous = self.read("LD", operand, self.running)
                    positive, negative = (
                        (current, previous) if op.startswith("RISING") else (previous, current)
                    )
                    accumulator = bdd.combine("&", positive, bdd.negate(negative))
                    self.write_bit(operand, current, self.running)
                    continue
                if op == "WORD":
                    self.write_words(operand, bdd.combine("&", self.running, accumulator))
                    continue
                if op == "PACKED_BITS":
                    self.write_packed_bits(operand, bdd.combine("&", self.running, accumulator))
                    continue
                if op == "PACKED_OUTPUT_WORD":
                    self.write_packed_output_word(operand, bdd.combine("&", self.running, accumulator))
                    continue
                if op in STORES:
                    guard = self.running if op.startswith("ST") else bdd.combine("&", self.running, accumulator)
                    value = {"ST": accumulator, "STN": bdd.negate(accumulator), "S": 1, "R": 0}[op]
                    self.write_bit(operand, value, guard)
                    continue
                if op == "N":
                    accumulator = bdd.negate(accumulator)
                    continue
                if op == "AND(":
                    # The VM samples the first contact on block entry even
                    # when the saved outer accumulator is false.
                    outer = accumulator
                    accumulator = self.read("LD", operand, 1)
                    continue
                if op == ")":
                    accumulator = bdd.combine("&", outer, accumulator)
                    continue
                enabled = (
                    accumulator if op.startswith("AND")
                    else bdd.negate(accumulator) if op.startswith("OR") else 1
                )
                value = self.read(op, operand, enabled)
                if op.endswith("N"):
                    value = bdd.negate(value)
                if op.startswith("AND"):
                    accumulator = bdd.combine("&", accumulator, value)
                elif op.startswith("OR"):
                    accumulator = bdd.combine("|", accumulator, value)
                elif op.startswith("XOR"):
                    accumulator = bdd.combine("^", accumulator, value)
                else:
                    accumulator = value
            arrivals[index + 1] = bdd.combine("|", arrivals[index + 1], self.running)
        self.running = arrivals[-1]
        return self


def signed_constant(cells):
    if any(bit not in (0, 1) for bit in cells):
        return None
    raw = sum(bit << index for index, bit in enumerate(cells))
    return raw - ((1 << len(cells)) if cells[-1] else 0)


def literal_bits(value, width=16):
    return tuple((value >> bit) & 1 for bit in range(width))


def select(bdd, guard, active, inactive):
    return bdd.combine("|", bdd.combine("&", guard, active),
                       bdd.combine("&", bdd.negate(guard), inactive))


def any_node(bdd, nodes):
    result = 0
    for node in nodes:
        result = bdd.combine("|", result, node)
    return result


def equal_cells(bdd, left, right):
    return bdd.negate(any_node(bdd, (bdd.combine("^", a, b) for a, b in zip(left, right))))


def select_cells(bdd, predicate, when_true, when_false):
    return tuple(select(bdd, predicate, a, b) for a, b in zip(when_true, when_false))


def add_cells(bdd, left, right, carry):
    result = []
    for a, b in zip(left, right):
        either = bdd.combine("^", a, b)
        result.append(bdd.combine("^", either, carry))
        carry = bdd.combine("|", bdd.combine("&", a, b), bdd.combine("&", either, carry))
    return tuple(result), carry


def negate_cells(bdd, cells):
    return add_cells(bdd, tuple(bdd.negate(bit) for bit in cells), (0,) * len(cells), 1)[0]


def signed_division(bdd, left, right, remainder):
    """Exact signed division through unsigned magnitudes on nonzero divisors."""
    width = len(left)
    if left == right:
        return literal_bits(0 if remainder else 1, width)
    if all(bit in (0, 1) for bit in right):
        raw_divisor = sum(bit << index for index, bit in enumerate(right))
        magnitude = (1 << width) - raw_divisor if right[-1] else raw_divisor
        if magnitude and (magnitude & (magnitude - 1)) == 0:
            shift = magnitude.bit_length() - 1
            if remainder:
                low_bits = left[:shift]
                sign = bdd.combine("&", left[-1], any_node(bdd, low_bits))
                return low_bits + (sign,) * (width - shift)
            # Bias negative dividends before the arithmetic shift so that
            # the quotient truncates toward zero instead of rounding down.
            bias = (left[-1],) * shift + (0,) * (width - shift)
            adjusted, _ = add_cells(bdd, left, bias, 0)
            quotient = adjusted[shift:] + (adjusted[-1],) * shift
            return negate_cells(bdd, quotient) if right[-1] else quotient
    dividend = select_cells(bdd, left[-1], negate_cells(bdd, left), left)
    divisor = select_cells(bdd, right[-1], negate_cells(bdd, right), right)
    inverse_divisor = tuple(bdd.negate(bit) for bit in divisor)
    # The magnitude of a signed divisor is at most half the unsigned range,
    # so a shifted residue below it still fits in the original width.
    residue = (0,) * width
    quotient = [0] * width
    for index in reversed(range(width)):
        residue = (dividend[index], *residue[:-1])
        reduced, fits = add_cells(bdd, residue, inverse_divisor, 1)
        residue = select_cells(bdd, fits, reduced, residue)
        quotient[index] = fits
    magnitude = residue if remainder else tuple(quotient)
    sign = left[-1] if remainder else bdd.combine("^", left[-1], right[-1])
    return select_cells(bdd, sign, negate_cells(bdd, magnitude), magnitude)


def word_state_pairs(left, right):
    yield from zip(left.raw, right.raw)
    yield from zip(left.mask, right.mask)
    for origin in sorted(left.origins.keys() | right.origins.keys()):
        yield left.origins.get(origin, 0), right.origins.get(origin, 0)


def differs(bdd, left, right, active=1):
    if not active or left == right:
        return 0
    if isinstance(left, WordState):
        pairs = word_state_pairs(left, right)
    elif isinstance(left, tuple):
        pairs = zip(left, right)
    else:
        # Restrict each side before combining them. Inactive word values
        # can contain unrelated retained bits from widely separated cells.
        return bdd.combine("^", bdd.combine("&", active, left), bdd.combine("&", active, right))
    return any_node(bdd, (differs(bdd, a, b, active) for a, b in pairs))


def differs_with_unknown(bdd, left, right):
    a, a_unknown = left
    b, b_unknown = right
    known = bdd.negate(bdd.combine("|", a_unknown, b_unknown))
    return bdd.combine("|", bdd.combine("^", a_unknown, b_unknown),
                       bdd.combine("&", known, differs(bdd, a, b)))


def writes_equal(bdd, left, right):
    """Compare public write sequences after skipping each untaken store."""
    equal = {(len(left), len(right)): 1}
    for a in reversed(range(len(left) + 1)):
        for b in reversed(range(len(right) + 1)):
            if (a, b) in equal:
                continue
            node = 0
            if a < len(left):
                address, active, value = left[a]
                node = bdd.combine("&", bdd.negate(active), equal[a + 1, b])
            if b < len(right):
                address_b, active_b, value_b = right[b]
                skipped = bdd.combine("&", bdd.negate(active_b), equal[a, b + 1])
                node = bdd.combine("|", node, skipped)
            if a < len(left) and b < len(right) and address == address_b:
                match = bdd.combine("&", active, active_b)
                # Ignore each inactive value before unioning its bit differences.
                match = bdd.combine("&", match, bdd.negate(differs(bdd, value, value_b, match)))
                node = bdd.combine("|", node, bdd.combine("&", match, equal[a + 1, b + 1]))
            equal[a, b] = node
    return equal[0, 0]


def witness(domain, before, after, node):
    bdd = domain.bdd
    initial_bits = {
        address: domain.bit(address) for address in sorted(before.image.keys() ^ after.image.keys())
    }
    env = {atom: False for atom in bdd.atoms}
    while node > 1:
        variable, low, high = bdd.nodes[node]
        env[bdd.names[variable]] = not low
        node = low or high

    def value(root):
        if not isinstance(root, (tuple, list)):
            return bdd.value(root, env)
        raw = raw_value(root)
        return raw - 65536 if raw >= 32768 else raw

    def raw_value(cells):
        return sum(bdd.value(bit, env) << index for index, bit in enumerate(cells))

    def origin_of(word):
        return next((origin for origin, present in word.origins.items() if value(present)), None)

    def snapshot(run):
        bits = {}
        for address in sorted(before.image.keys() | after.image.keys()):
            root, unknown = run.image.get(address) or initial_bits[address]
            bits[address] = None if value(unknown) else value(root)
        states = {address: run.word(address) for address in sorted(before.words.keys() | after.words.keys())}
        masks = {address: raw_value(word.mask) for address, word in states.items()}
        raw_words = {address: value(word.raw) for address, word in states.items()}
        fault_address, fault_origin = next(
            (key for key, node in run.faults.items() if value(node)), (None, "")
        )
        writes = []
        for address, enabled, stored in run.writes:
            if value(enabled):
                if isinstance(stored, WordState):
                    writes.append([address, value(stored.raw), raw_value(stored.mask), origin_of(stored)])
                else:
                    writes.append([address, value(stored)])
        return {
            "fault": fault_address,
            "fault_origin": fault_origin or None,
            "bits": bits,
            "words": {address: None if masks[address] else raw for address, raw in raw_words.items()},
            "raw_words": raw_words,
            "word_masks": masks,
            "word_origins": {address: origin_of(word) for address, word in states.items()},
            "writes": writes,
        }

    words = {address: value(word.raw) for address, word in domain.words.items()}
    masks = {address: raw_value(word.mask) for address, word in domain.words.items()}
    indeterminate = {key[1] for key, active in env.items() if key[0] == "indeterminate" and active}
    indeterminate.update(address for address, mask in masks.items() if mask)
    state = {
        "bits": {key[1]: active for key, active in env.items() if key[0] == "bit"},
        "words": words,
        "word_masks": masks,
        "timer_values": {address: value(cells) for address, cells in domain.timer_values.items()},
        "indeterminate": sorted(indeterminate),
        "input_edge_previous": {key[1]: active for key, active in env.items() if key[0] == "input_edge_previous"},
    }
    enabled_timer_results = {str(key[1]): active for key, active in env.items() if key[0] == "timer_q_when_enabled"}
    if enabled_timer_results:
        state["timer_q_when_enabled"] = enabled_timer_results
    return {
        "state": state,
        "original": snapshot(before),
        "candidate": snapshot(after),
    }


def prove_series(original_rungs, candidate_rungs, *, private_bits=(), dead_bits=(), known_bits=(),
                 private_words=(), dead_words=(), known_words=(), ton_indices=(), word_capture=None,
                 run_resets=None, expression_state=None, node_limit=4096, operation_limit=32768,
                 instruction_limit=INSTRUCTION_LIMIT, forward_jumps=False):
    """Prove local equivalence. The caller must establish private/dead ownership.

    Initial images, sampled edges and read faults are symbolic. A known bit
    has a valid BOOL value without restricting true/false. Private writes have
    no external effect; only proven dead private cells may differ at exit.
    Known word cells have arbitrary backing bits and an empty indeterminate
    mask. The caller must establish this entry condition on every path.
    Direct numeric copies preserve the shared word cells, their exact masks
    and the origin of an indeterminate value. Unsupported effects or limits
    leave the original emission intact. Admitted TONs run at the same scan
    timestamp in valid lifecycle states. Their ordered updates, input levels
    and enabled-preset faults must agree before their abstract Q can be shared.
    For RUN reset elision, the reset sets are the pre-scan process images,
    before any source-authored instruction. They do not enter its write log.
    An expression history binding compares the source's implicit next state
    with its explicit, defined private cell. The initial Boolean is arbitrary.
    With forward_jumps, each isolated fragment has one entry and jumps can
    only target later rungs within it. Arrivals at joins share the image.
    """
    private_bits, dead_bits, known_bits = map(frozenset, (private_bits, dead_bits, known_bits))
    if (
        dead_bits - private_bits
        or any(not isinstance(bit, str) or not MEMORY.fullmatch(bit) for bit in private_bits | known_bits)
    ):
        return Proof("inconclusive", "invalid private, known or dead bit ownership")
    private_words, dead_words, known_words = map(frozenset, (private_words, dead_words, known_words))
    if dead_words - private_words or any(
        not isinstance(cell, str) or re.fullmatch(WORD, cell) is None for cell in private_words | known_words
    ):
        return Proof("inconclusive", "invalid private, known or dead word scope")
    try:
        expression_state = expression_binding(
            expression_state, original_rungs, private_bits, dead_bits, known_bits,
        )
        reset_images = ((), ())
        if run_resets is not None:
            reset_images = tuple(frozenset(image) for image in run_resets)
            if (len(reset_images) != 2 or not reset_images[1] <= reset_images[0]
                    or any(not isinstance(bit, str) or not bit.startswith("%Q") or not BOOL.fullmatch(bit)
                           for bit in reset_images[0])):
                fail("invalid RUN reset images in series proof")
        if word_capture is not None:
            temporary, source = word_capture
            capture = (
                WORD_STORE.fullmatch(original_rungs[0][1])
                if original_rungs and len(original_rungs[0]) == 2 and original_rungs[0][0] == "LD 1"
                else None
            )
            if (not capture or capture.groups() != (temporary, source)
                    or temporary not in dead_words or not re.fullmatch(WORD, source)):
                fail("invalid word capture in series proof")
        ton_indices = frozenset(ton_indices)
        if any(type(index) is not int or not 0 <= index < 255 for index in ton_indices):
            fail("invalid TON identity in series proof")
        original = parse_fragment(
            original_rungs, ton_indices, instruction_limit=instruction_limit,
            expression_state=expression_state, forward_jumps=forward_jumps,
        )
        candidate = parse_fragment(
            candidate_rungs, ton_indices, instruction_limit=instruction_limit,
            forward_jumps=forward_jumps,
        )
        bdd = BDD(node_limit=node_limit, operation_limit=operation_limit)
        domain = Domain(bdd, (original, candidate), known_bits, known_words)
        if not known_words <= domain.words.keys():
            fail("known word scope includes an unused cell")
        def execute(fragment, resets):
            run = Execution(domain, private_bits, private_words)
            if run_resets is not None:
                run.image["%S13"] = (1, 0)
                run.image.update({bit: (0, 0) for bit in resets})
            return run.execute(fragment)

        before = execute(original, reset_images[0])
        after = execute(candidate, reset_images[1])
        fault_maps = []
        for run in (before, after):
            faults = {}
            for (address, origin), occurred in run.faults.items():
                if word_capture is not None and origin and address == temporary:
                    # Reading a raw copy raises the preserved reason from its
                    # backing source. The dead temporary has no public address.
                    address = source
                key = (address, origin)
                faults[key] = bdd.combine("|", faults.get(key, 0), occurred)
            fault_maps.append(faults)
        original_faults, candidate_faults = fault_maps
        for address in sorted(original_faults.keys() | candidate_faults.keys()):
            diff = bdd.combine("^", original_faults.get(address, 0), candidate_faults.get(address, 0))
            if diff:
                return Proof("disproved", "first read fault changes", witness(domain, before, after, diff))
        for address in sorted((before.image.keys() | after.image.keys()) - dead_bits):
            left = before.image.get(address) or domain.bit(address)
            right = after.image.get(address) or domain.bit(address)
            diff = differs_with_unknown(bdd, left, right)
            if diff:
                return Proof("disproved", "final bit image changes", witness(domain, before, after, diff))
        for address in sorted((before.words.keys() | after.words.keys()) - dead_words):
            left, right = before.word(address), after.word(address)
            # A single differing bit is enough to construct an exact
            # witness. Combining every lane can exhaust the Boolean budget.
            for a, b in word_state_pairs(left, right):
                if diff := differs(bdd, a, b):
                    return Proof("disproved", "final word image changes", witness(domain, before, after, diff))
        diff = bdd.negate(writes_equal(bdd, before.writes, after.writes))
        if diff:
            return Proof("disproved", "public write order changes", witness(domain, before, after, diff))
    except CompileError as error:
        return Proof("inconclusive", str(error).removeprefix("M200-E: "))
    return Proof("proved")


def accept_rewrite(results, proof, original, candidate, **scope):
    results[proof.status] = results.get(proof.status, 0) + 1
    if proof.status == "inconclusive":
        results.setdefault("first_inconclusive", proof.reason)
    elif proof.status == "disproved":
        results.setdefault("counterexamples", []).append({
            "reason": proof.reason,
            "original_rungs": [list(rung) for rung in original],
            "candidate_rungs": [list(rung) for rung in candidate],
            "scope": scope,
            "witness": proof.counterexample,
        })
    return proof.status == "proved"


def prove_transfer(first, second, candidate, *, temporary, direction, known_bits):
    """Validate a direct BOOL latch transfer, preserving its common context."""
    if not first or not second:
        return Proof("inconclusive", "empty latch or reload rung")
    scope = {"private_bits": [temporary], "dead_bits": [temporary], "known_bits": known_bits}
    if direction == "timer_input":
        from .timer_xml import simple as simple_timer

        if (
            len(first) != 2 or first[1] != "ST " + temporary
            or len(second) not in (4, 7) or len(candidate) != len(second)
            or not second[0].startswith("BLK %TM") or candidate[0] != second[0]
            or second[1] != "LD " + temporary or second[2] != "IN"
            or candidate[2:] != second[2:]
            or not timer_input_contact(first[0]) or not timer_input_contact(candidate[1])
            or not simple_timer(second) or not simple_timer(candidate)
        ):
            return Proof("inconclusive", "timer identity, native graph or input transfer changed")
        # BLK only marks the block. The sampled IN value and every update and
        # output operation after it must match; prove the value/fault at that cut.
        pin = "ST %Q0.0"
        return prove_series([first, [second[1], pin]], [[candidate[1], pin]], **scope)
    proof = prove_series([first, second], [candidate], **scope)
    if proof.status != "inconclusive":
        return proof

    latch = "ST " + temporary
    reload = "LD " + temporary
    if first[-1] != latch or second[0] != reload:
        return Proof("inconclusive", "copy lacks a direct unconditional latch and reload")
    if direction == "load":
        # The shared load is executed once and before the identical suffix,
        # even when it observes an unmodelled provider or sets an index flag.
        if len(first) != 2 or first[0].split(maxsplit=1)[0] not in LOADS:
            return proof
        suffix = second[1:]
        if candidate != [first[0], *suffix] or any(
            BIT_INDEXED.search(line) or re.search(r"%M[0-9]+:[0-9]+", line)
            for line in suffix
        ):
            return proof
    elif direction == "store":
        prefix = first[:-1]
        if (
            len(second) != 2
            or not second[1].startswith("ST ")
            or candidate != [*prefix, second[1]]
            or any(line.split(maxsplit=1)[0] in (*JUMPS, *ENDS) for line in prefix)
        ):
            return proof
    else:
        return proof

    # The common instructions have the same inputs, storage and execution
    # order. At the cut, verify the transferred accumulator for either value.
    return prove_series(
        [["LD %I0.0", latch], [reload, "ST %Q0.0"]],
        [["LD %I0.0", "ST %Q0.0"]], **scope,
    )


def prove_scan_capture(capture, replacements, *, temporary, source_is_private=False):
    """Prove consumers of a dominating capture of a stable scan value.

    The caller establishes the straight-line execution order, sole definition
    and absence of aliases. The Boolean proof compares each use at an arbitrary
    accumulator state, including negated contacts and short-circuit reads.
    """
    if len(capture) != 2 or capture[1] != "ST " + temporary or not replacements:
        return Proof("inconclusive", "unsupported scan capture")
    source = capture[0].removeprefix("LD ")
    if not (
        INPUT_IMAGE_LOAD.fullmatch(capture[0])
        or source_is_private and capture[0].startswith("LD ") and MEMORY.fullmatch(source)
    ):
        return Proof("inconclusive", "unsupported scan capture source")
    scope = {"private_bits": [temporary], "dead_bits": [temporary]}
    if source_is_private:
        scope["known_bits"] = [source]
    for original, candidate in replacements:
        before = original.split(maxsplit=1)
        after = candidate.split(maxsplit=1)
        if (len(before) != 2 or len(after) != 2 or before[1] != temporary
                or before[0] not in INPUT_IMAGE_READS or after[0] not in INPUT_IMAGE_READS
                or not (INPUT_IMAGE_LOAD.fullmatch("LD " + after[1])
                        or source_is_private and MEMORY.fullmatch(after[1]))):
            return Proof("inconclusive", "unsupported scan capture consumer")
        prefix = [] if before[0] in ("LD", "LDN") else ["LD %S13"]
        suffix = ["ST %Q0.0"]
        proof = prove_series([capture, [*prefix, original, *suffix]], [[*prefix, candidate, *suffix]], **scope)
        if proof.status != "proved":
            return proof
    return Proof("proved")


def prove_register_comparison(first, second, candidate, *, temporary, source):
    """Prove an unconditional snapshot and its comparison use one value."""
    if (
        len(first) != 2 or len(second) != 2 or len(candidate) != 2
        or first[0] != "LD 1"
        or not re.fullmatch(r"%R[0-3]\.[IO]", source)
    ):
        return Proof("inconclusive", "unsupported Register snapshot transfer")
    assignment = WORD_STORE.fullmatch(first[1])
    comparison = word_comparison(second[0].removeprefix("LD "))
    direct = re.fullmatch(
        rf"LD \[\s*{re.escape(source)}\s*(<=|>=|<>|=|<|>)\s*(-?{DECIMAL})\s*\]",
        candidate[0],
    )
    if (
        assignment is None or assignment.groups() != (temporary, source)
        or comparison is None or comparison[1] != temporary
        or not second[0].startswith("LD ") or comparison[3].startswith("%")
        or direct is None
    ):
        return Proof("inconclusive", "Register transfer changes the sampled source or comparison form")
    # Register I/O reads have no mutation. Both paths compare its one value
    # before an observable store and report the same cause if it is unknown.
    # The scratch cell now represents that value, rather than a memory read.
    projected = [f"LD [{temporary}{direct[1]}{direct[2]}]", candidate[1]]
    return prove_series([second], [projected])
