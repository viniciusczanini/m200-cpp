"""Advisory checks for PLCopen patterns and reachable integer arithmetic faults."""

from collections import defaultdict
import re

from .bits import WORD_BIT, is_string, references
from .boolean_banks import config as boolean_config, system_bit_identity
from .counters import ACTIONS as COUNTER_ACTIONS
from .edge_functions import parse as expression_edge
from .edges import BASE as EDGE_BASE
from .flow import ENDS, JUMPS, destinations, split_label
from .indexed import has_indexed, is_bit_indexed, is_indexed
from .model import CompileError
from .native_logic import LOGIC, STORES
from .numeric import WORD_SIGN_COMPARISON, comparison, instruction_operation, is_operation
from .register_il import PIN_OPS as REGISTER_PINS
from .sequences import INTERNAL_PINS as SEQUENCE_PINS
from .subroutine_contexts import context_views, decoded_rung, static_operand_view


DIRECT_INPUT = re.compile(r"%I0\.[0-9]+")
DIRECT_IMAGE = re.compile(r"%(?:M[0-9]+|Q[01]\.[0-9]+)")
TIMER_OUTPUT = re.compile(r"%TM([0-9]+)\.Q")
TIMER_PRESET = re.compile(r"(%TM[0-9]+)\.P")
WORD_STORAGE = re.compile(r"%M(W|D|F)([0-9]+)")
INDEX_CARRIER = re.compile(r"\[%MW([0-9]+)\]$")
INTEGER_LITERAL = re.compile(r"-?[0-9]+")
REFERENCE = "https://plcopen.org/system/files/downloads/plcopen_coding_guidelines_version_1.0.pdf"
ARITHMETIC_REFERENCE = "https://www.se.com/th/en/download/document/EIO0000003289/"
INTEGER_DIVISION = frozenset(("div_i16", "div_i32", "rem_i16", "rem_i32"))
INTEGER_SQUARE_ROOT = frozenset(("sqrt_i16", "sqrt_i32"))
PRIVATE_BLOCK_EFFECTS = frozenset((*COUNTER_ACTIONS, *REGISTER_PINS, *SEQUENCE_PINS))
SIMULATOR_WIDE_ARITHMETIC = frozenset(("add_i32", "sub_i32"))
SIMULATOR_S18_DIAGNOSTIC = "native_simulator_s18_after_dword_arithmetic"
SIMULATOR_WORD_SIGN_DIAGNOSTIC = "native_word_sign_comparison"
CONTACT_OPS = frozenset((*LOGIC, "AND(", "OR("))
MASTER = -1
SCAN_ANALYSIS_INSTRUCTION_LIMIT = 100_000
CLEAR_WORD = (0,) * 16
UNKNOWN_WORD = (None,) * 16


def _contexts(program):
    yield None, program.rungs, program.metadata.get("rung_origins", [])
    for number, sub in sorted(program.subroutines.items()):
        yield number, sub.rungs, sub.origins


def _s18_contact(line):
    parts = line.split(maxsplit=1)
    return (len(parts) == 2 and parts[0] in CONTACT_OPS
            and system_bit_identity(parts[1]) == "%S18")


def _has_s18_contact(program):
    return any(_s18_contact(line) for _, rungs, _ in _contexts(program) for rung in rungs for line in rung)


def _instruction_location(origins, rung, instruction):
    origin = origins[rung] if rung < len(origins) else {}
    locations = origin.get("instruction_origins", ())
    if isinstance(locations, (list, tuple)) and instruction < len(locations):
        origin = locations[instruction]
    return {"rung": rung + 1, "instruction": instruction + 1,
            **{key: origin[key] for key in ("file", "line", "column") if key in origin}}


def _context_location(context, origins, rung, instruction):
    location = _instruction_location(origins, rung, instruction)
    if context is not None:
        location["subroutine"] = context
    return location


def _decoded_positions(lines, offset):
    """Map executable block lines to their positions in the source-map rung."""
    if not lines or lines[0].split(maxsplit=1)[0] != "BLK":
        return range(offset, offset + len(lines))
    block = lines[0].split(maxsplit=1)[1]
    sequence = block.startswith(("%SBR", "%SC", "%DR"))
    positions = []
    for index, line in enumerate(lines[1:-1], offset + 1):
        if sequence or line.strip() != "OUT_BLK":
            positions.append(index)
    if sequence and not any(line.strip() == "OUT_BLK" for line in lines):
        # The decoder appends the commit at the end of an input-only block.
        positions.append(offset + len(lines) - 1)
    return positions


def _s18_diagnostic(locations, dependency):
    return {
        "severity": "warning", "code": SIMULATOR_S18_DIAGNOSTIC,
        "resource": "%S18", "certainty": "potential", "locations": locations,
        "rule": "TM200CE40T simulator arithmetic status",
        "message": (f"{dependency} Machine Expert - Basic 1.4 build 484 simulator asserted "
                    "%S18 for tested in-range operands. Check operand bounds explicitly "
                    "when testing for overflow"),
        "reference": ARITHMETIC_REFERENCE,
    }


def _unresolved_s18_diagnostic(program):
    arithmetic = contact = None
    for context, rungs, origins in _contexts(program):
        for rung, raw in enumerate(rungs):
            _, lines = split_label(raw)
            for instruction, line in enumerate(lines, len(raw) - len(lines)):
                if contact is None and _s18_contact(line):
                    contact = _context_location(context, origins, rung, instruction)
                if arithmetic is None and is_operation(line):
                    _, operation, _ = instruction_operation(line)
                    if operation in SIMULATOR_WIDE_ARITHMETIC:
                        arithmetic = _context_location(context, origins, rung, instruction)
                if arithmetic is not None and contact is not None:
                    return _s18_diagnostic(
                        [arithmetic, contact],
                        "Incomplete path analysis cannot rule out a 32-bit ADD or SUB affecting a %S18 read.",
                    )


def _word_sign_contacts(program):
    for context, rungs, origins in _contexts(program):
        for rung, raw in enumerate(rungs):
            _, lines = split_label(raw)
            for instruction, line in enumerate(lines, len(raw) - len(lines)):
                parts = line.split(maxsplit=1)
                if len(parts) == 2 and parts[0] in CONTACT_OPS:
                    match = WORD_SIGN_COMPARISON.fullmatch(parts[1])
                    if match:
                        yield match, _context_location(context, origins, rung, instruction)


def _word_sign_diagnostic(match, location, risk, *, unresolved=False):
    resource = match[1]
    comparison, qualifier, observed = (
        ("<= -1", "nonnegative", "true") if match["less_equal"]
        else ("< 0", "negative", "false")
    )
    condition = (f"Incomplete path analysis cannot rule out a {qualifier} operand at this contact."
                 if unresolved else f"This contact can evaluate a {qualifier} value in {resource}.")
    return {
        "severity": "warning", "code": SIMULATOR_WORD_SIGN_DIAGNOSTIC,
        "resource": resource, "certainty": "guaranteed" if risk == 1 else "potential",
        "locations": [location], "rule": "TM200CE40T simulator signed word comparison",
        "message": (f"{condition} Machine Expert - Basic 1.4 build 484 simulator returned {observed} "
                    f"for tested {qualifier} WORD values compared with '{comparison}'"),
        "reference": ARITHMETIC_REFERENCE,
    }


def native_literal_zero_divisors(program):
    """Find emitted divisions rejected by the editor before any scan runs."""
    for number, rungs, origins in _contexts(program):
        for rung, raw in enumerate(rungs):
            _, lines = split_label(raw)
            for index, line in enumerate(lines, len(raw) - len(lines)):
                if not is_operation(line):
                    continue
                target, operation, operands = instruction_operation(line)
                if operation not in INTEGER_DIVISION or operands[1].code != "0":
                    continue
                yield {
                    "severity": "error", "code": "integer_zero_divisor",
                    "resource": target, "certainty": "guaranteed",
                    "locations": [_context_location(number, origins, rung, index)],
                    "rule": "Machine Expert - Basic literal divisor",
                    "message": f"{target} uses a literal zero divisor rejected by the native editor",
                    "reference": ARITHMETIC_REFERENCE,
                }


def native_indexed_packed_dwords(program):
    """Find copies whose native scratch cannot be isolated from indexed access."""
    from .ladder_lowering import INPUT_DWORD_COPY

    if not has_indexed(static_operand_view(program)):
        return
    for number, rungs, origins in _contexts(program):
        for rung, raw in enumerate(rungs):
            for index, line in enumerate(raw):
                match = INPUT_DWORD_COPY.fullmatch(" ".join(line.split()).removeprefix("OPER "))
                if match and int(match[3]) > 2:
                    yield {
                        "severity": "error", "code": "native_packed_dword_indexed_memory",
                        "resource": match[1], "certainty": "guaranteed",
                        "locations": [_context_location(number, origins, rung, index)],
                        "rule": "Machine Expert - Basic packed DWORD scratch isolation",
                        "message": ("native packed DWORD inputs need private words; "
                                    "indexed operands can address them"),
                        "reference": ARITHMETIC_REFERENCE,
                    }


def native_compile_errors(program):
    yield from native_literal_zero_divisors(program)
    yield from native_indexed_packed_dwords(program)


class _PredicateBudget(Exception):
    pass


class _Predicates:
    """Canonical reduced Boolean decisions keep correlated paths compact."""

    def __init__(self):
        self.nodes = [None, None]  # 0 and 1 are constant false and true
        self.atoms = {}
        self.interned = {}
        self.choices = {}

    def _node(self, variable, low, high):
        if low == high:
            return low
        key = variable, low, high
        if key not in self.interned:
            if len(self.nodes) >= 32768:
                raise _PredicateBudget
            self.interned[key] = len(self.nodes)
            self.nodes.append(key)
        return self.interned[key]

    def atom(self, name):
        if name not in self.atoms:
            # Interleave corresponding bits of distinct word cells so their
            # comparisons do not need a complete image of one operand in the BDD.
            if name[0] == "initial word":
                _, address, bit = name
                order = (1, bit, address)
            else:
                order = (0, len(self.atoms), 0)
            self.atoms[name] = self._node(order, 0, 1)
        return self.atoms[name]

    def choose(self, condition, yes, no):
        if condition in (0, 1):
            return yes if condition else no
        if yes == no:
            return yes
        if yes == 1 and no == 0:
            return condition
        key = condition, yes, no
        if key in self.choices:
            return self.choices[key]
        if len(self.choices) >= 65536:
            raise _PredicateBudget
        variable = min(self.nodes[node][0] for node in key if node > 1)
        low, high = [], []
        for node in key:
            if node > 1 and self.nodes[node][0] == variable:
                _, left, right = self.nodes[node]
            else:
                left = right = node
            low.append(left)
            high.append(right)
        result = self._node(variable, self.choose(*low), self.choose(*high))
        self.choices[key] = result
        return result

    def negate(self, value):
        return self.choose(value, 0, 1)

    def both(self, left, right):
        return self.choose(left, right, 0)

    def either(self, left, right):
        return self.choose(left, 1, right)


class _MasterScan:
    def __init__(self, program, *, simulator_s18=False, simulator_word_sign=False):
        self.program = program
        self.decisions = _Predicates()
        self.image = {}
        self.words = {}
        self.word_poison = {}
        self.bit_poison = {}
        self.word_image_indexed = False
        self.timer_reads = {}
        self.expression_history = {}
        self.limits = set()
        self.opaque_reads = 0
        self.events = defaultdict(list)
        self.seen = {}
        self.repeated = {}
        self.witness = {}
        self.arithmetic_diagnostics = {}
        self.contexts = {MASTER if context is None else context: view for context, view in context_views(program)}
        self.next_visit = 0
        self.remaining_instructions = SCAN_ANALYSIS_INSTRUCTION_LIMIT
        self.simulator_s18 = simulator_s18
        self.simulator_word_sign = simulator_word_sign
        self.s18_sources = {}
        self.s18_entry_guard = 1
        self.s18_exit_origin = None
        self.s18_observations = {}
        self.s18_entry_reads = []

    def s18_source(self, guard):
        return next((source for source, path in self.s18_sources.items()
                     if self.decisions.both(path, guard)), None)

    def record_s18_exit(self, guard):
        if self.simulator_s18 and guard and self.s18_exit_origin is None:
            self.s18_exit_origin = self.s18_source(guard)

    def clear_s18(self, guard):
        remaining = self.decisions.negate(guard)
        self.s18_entry_guard = self.decisions.both(self.s18_entry_guard, remaining)
        self.s18_sources = {
            source: reached for source, path in self.s18_sources.items()
            if (reached := self.decisions.both(path, remaining))
        }
        self.update("%S18", 0, guard)

    def read_s18(self, guard, site):
        source = self.s18_source(guard)
        if source is not None:
            self.s18_observations[site] = (source, False)
        elif self.decisions.both(self.s18_entry_guard, guard):
            self.s18_entry_reads.append(site)
        return self.image_value("%S18")

    def s18_diagnostics(self):
        if self.s18_exit_origin is not None:
            for site in self.s18_entry_reads:
                self.s18_observations.setdefault(site, (self.s18_exit_origin, True))
        for read, (source, carried) in sorted(self.s18_observations.items()):
            when = " in an earlier scan" if carried else " in the same scan"
            yield _s18_diagnostic(
                [self.location(*source), self.location(*read)],
                f"%S18 can reflect a 32-bit ADD or SUB{when} before it is cleared.",
            )

    def unknown(self, reason):
        self.limits.add(reason)
        self.opaque_reads += 1
        return self.decisions.atom(("opaque", self.opaque_reads))

    def image_value(self, operand):
        if operand not in self.image:
            self.image[operand] = self.decisions.atom(("initial", operand))
        return self.image[operand]

    def word(self, index):
        if index not in self.words:
            self.words[index] = UNKNOWN_WORD if self.word_image_indexed else tuple(
                self.decisions.atom(("initial word", index, bit)) for bit in range(16)
            )
        return self.words[index]

    def update_word(self, index, value, guard):
        if not guard:
            return
        if guard == 1:
            self.words[index] = value
            return
        self.words[index] = tuple(
            None if new is None or old is None else self.decisions.choose(guard, new, old)
            for new, old in zip(value, self.word(index))
        )

    def update_word_poison(self, index, value, guard):
        if guard != 1:
            value = tuple(
                self.decisions.choose(guard, new, old)
                for new, old in zip(value, self.word_poison.get(index, CLEAR_WORD))
            )
        if any(value):
            self.word_poison[index] = value
        else:
            self.word_poison.pop(index, None)

    def word_poison_guard(self, index, width, guard):
        if not self.word_poison or not guard:
            return 0
        poison = 0
        for cell in range(index, index + width):
            for bit in set(self.word_poison.get(cell, ())):
                poison = self.decisions.either(poison, self.decisions.both(guard, bit))
        return poison

    def scalar_poison(self, operand, guard):
        storage = WORD_STORAGE.fullmatch(operand)
        if storage:
            return self.word_poison_guard(int(storage[2]), 1 if storage[1] == "W" else 2, guard)
        if is_indexed(operand) and self.word_poison:
            self.limits.add("indexed numeric reads can observe indeterminate words")
        return 0

    def index_fault(self, operand, guard):
        carrier = INDEX_CARRIER.search(operand)
        return self.word_poison_guard(int(carrier[1]), 1, guard) if carrier else 0

    def contact_fault(self, operand, guard):
        if not guard or not (self.word_poison or self.bit_poison):
            return 0
        if operand.startswith("["):
            first, _, second = comparison(operand)
            fault = self.scalar_poison(first.code, guard)
            remaining = self.decisions.both(guard, self.decisions.negate(fault))
            if not remaining:
                return fault
            index_fault = self.index_fault(second.code, remaining)
            defined_index = self.decisions.both(remaining, self.decisions.negate(index_fault))
            right = self.scalar_poison(second.code, defined_index) if defined_index else 0
            return self.decisions.either(fault, self.decisions.either(index_fault, right))
        word_bit = WORD_BIT.fullmatch(operand)
        if word_bit:
            cells = self.word_poison.get(int(word_bit[1]), CLEAR_WORD)
            return self.decisions.both(guard, cells[int(word_bit[2])])
        if is_bit_indexed(operand) and self.bit_poison:
            self.limits.add("indexed bit reads can observe indeterminate bits")
        return self.decisions.either(
            self.index_fault(operand, guard), self.decisions.both(guard, self.bit_poison.get(operand, 0))
        )

    def after_fault(self, guard, fault):
        self.record_s18_exit(fault)
        return self.decisions.both(guard, self.decisions.negate(fault))

    def assign_word(self, target, operation, operands, guard, poison):
        if is_indexed(target):
            self.limits.add("indexed word writes can change the analyzed word image")
            self.word_image_indexed = True
            self.words.clear()
            self.word_poison.clear()
            return
        storage = WORD_STORAGE.fullmatch(target)
        if storage is None:
            return
        kind, index = storage.groups()
        index = int(index)
        width = 1 if kind == "W" else 2
        values = (UNKNOWN_WORD,) * width
        defined = self.decisions.both(guard, self.decisions.negate(poison))
        if operation == "copy":
            source = operands[0].code
            copied = WORD_STORAGE.fullmatch(source)
            if copied:
                start = int(copied[2])
                # Snapshot both images before writing an overlapping word range.
                cells = tuple((self.word(start + offset), self.word_poison.get(start + offset, CLEAR_WORD))
                              for offset in range(width))
                for offset, (value, poisoned_bits) in enumerate(cells):
                    self.update_word(index + offset, value, guard)
                    self.update_word_poison(index + offset, poisoned_bits, guard)
                return
            elif is_string(source):
                bits = tuple(self.read(bit, defined) for bit in references(source))
                bits += (0,) * (16 * width - len(bits))
                values = tuple(bits[offset:offset + 16] for offset in range(0, 16 * width, 16))
            elif kind != "F" and INTEGER_LITERAL.fullmatch(source):
                value = int(source)
                values = tuple(
                    tuple((value >> (offset * 16 + bit)) & 1 for bit in range(16))
                    for offset in range(width)
                )
        for offset, value in enumerate(values):
            self.update_word(index + offset, value, defined)
            self.update_word_poison(index + offset, (poison,) * 16, guard)

    def integer_bits(self, address):
        start = int(address[2])
        width = 1 if address[1] == "W" else 2
        cells = tuple(self.word(start + offset) for offset in range(width))
        bits = tuple(bit for cell in cells for bit in cell)
        return None if None in bits else bits

    def record_arithmetic(self, diagnostic, risk, site):
        key = diagnostic["code"], site
        previous, _ = self.arithmetic_diagnostics.get(key, (0, None))
        paths = self.decisions.either(previous, risk)
        diagnostic["certainty"] = "guaranteed" if paths == 1 else "potential"
        self.arithmetic_diagnostics[key] = paths, diagnostic

    def report_arithmetic(self, code, target, rule, message, risk, site):
        self.record_arithmetic({
            "severity": "warning", "code": code, "resource": target,
            "locations": [self.location(*site)], "rule": rule,
            "message": message, "reference": ARITHMETIC_REFERENCE,
        }, risk, site)

    def check_zero_divisor(self, target, operand, guard, site):
        decisions = self.decisions
        literal = INTEGER_LITERAL.fullmatch(operand) is not None
        if literal:
            zero = int(operand) == 0
        else:
            storage = WORD_STORAGE.fullmatch(operand)
            if storage is None or storage[1] == "F":
                self.limits.add("integer divisor is outside direct integer word analysis")
                return
            bits = self.integer_bits(storage)
            if bits is None:
                self.limits.add("integer divisor after an unmodeled numeric value is treated as unknown")
                return
            zero = 1
            for bit in bits:
                zero = decisions.both(zero, decisions.negate(bit))
        risk = decisions.both(guard, zero)
        if not risk:
            return 0
        message = (
            f"{target} uses a literal zero divisor when this instruction runs"
            if literal else f"{target} can use a zero divisor ({operand}) on an executable path"
        )
        self.report_arithmetic("integer_zero_divisor", target, "EIO0000003289 division and remainder",
                               message, risk, site)
        return risk

    def check_negative_radicand(self, target, operand, guard, site):
        if INTEGER_LITERAL.fullmatch(operand):
            sign = int(operand) < 0
        else:
            storage = WORD_STORAGE.fullmatch(operand)
            sign = None
            if storage and storage[1] in ("W", "D"):
                sign = self.word(int(storage[2]) + (storage[1] == "D"))[15]
            if sign is None:
                return self.decisions.both(guard, self.unknown("integer square-root operand sign is unknown"))
        risk = self.decisions.both(guard, sign)
        if risk:
            self.report_arithmetic(
                "integer_negative_square_root", target, "EIO0000003289 square root",
                f"{target} can take the square root of a negative operand ({operand}) on an executable path",
                risk, site,
            )
        return risk

    def signed_comparison(self, operand):
        first, relation, second = comparison(operand)
        address = WORD_STORAGE.fullmatch(first.code)
        other = WORD_STORAGE.fullmatch(second.code)
        literal = INTEGER_LITERAL.fullmatch(second.code)
        if (not address or address[1] == "F"
                or not (literal or other and other[1] == address[1])):
            return self.unknown("numeric predicates outside direct signed integer comparisons are treated as unknown")
        left = self.integer_bits(address)
        if literal:
            value = int(second.code)
            right = tuple((value >> bit) & 1 for bit in range(16 if address[1] == "W" else 32))
        else:
            right = self.integer_bits(other)
        if left is None or right is None:
            return self.unknown("integer comparison after an unmodeled numeric value is treated as unknown")
        decisions = self.decisions
        equal, less = 1, 0
        for bit, (a, b) in enumerate(zip(left, right)):
            matches = decisions.choose(a, b, decisions.negate(b))
            equal = decisions.both(equal, matches)
            if relation not in ("=", "<>"):
                # A more significant difference overrides lower positions.
                # A set sign bit orders before an unset sign bit.
                below = a if bit == len(left) - 1 else b
                less = decisions.choose(matches, less, below)
        if relation in ("=", "<>"):
            return equal if relation == "=" else decisions.negate(equal)
        if relation in ("<", ">="):
            return less if relation == "<" else decisions.negate(less)
        at_most = decisions.either(less, equal)
        return at_most if relation == "<=" else decisions.negate(at_most)

    def fixed_ton(self, index):
        timer = self.program.timers.get(index)
        return timer and timer.kind == "TON" and not timer.retentive and not timer.dynamic_preset

    def read(self, operand, guard, site=None):
        if not guard:
            return 0
        if operand in ("0", "1"):
            return int(operand)
        if self.simulator_s18 and system_bit_identity(operand) == "%S18":
            return self.read_s18(guard, site)
        if DIRECT_INPUT.fullmatch(operand) or operand == "%S13":
            return self.decisions.atom(("initial", operand))
        timer_result = TIMER_OUTPUT.fullmatch(operand)
        if timer_result:
            if not self.fixed_ton(int(timer_result[1])):
                self.limits.add("timer Q outside fixed non-retentive TON is abstracted")
            previously_read = self.timer_reads.get(operand, 0)
            if self.decisions.both(previously_read, guard):
                self.limits.add("multiple samples of the same timer Q can span a timer tick")
            self.timer_reads[operand] = self.decisions.either(previously_read, guard)
        if DIRECT_IMAGE.fullmatch(operand) or timer_result:
            return self.image_value(operand)
        if operand.startswith("["):
            value = self.signed_comparison(operand)
            if self.simulator_word_sign and (match := WORD_SIGN_COMPARISON.fullmatch(operand)):
                disagreement = self.decisions.negate(value) if match["less_equal"] else value
                risk = self.decisions.both(guard, disagreement)
                if risk:
                    self.record_arithmetic(_word_sign_diagnostic(match, self.location(*site), risk), risk, site)
            return value
        word_bit = WORD_BIT.fullmatch(operand)
        if word_bit:
            bit = self.word(int(word_bit[1]))[int(word_bit[2])]
            if bit is not None:
                return bit
        return self.unknown("numeric and external predicates are treated as unknown")

    def update(self, operand, value, guard):
        if guard == 1:
            self.image[operand] = value
        elif guard:
            self.image[operand] = self.decisions.choose(guard, value, self.image_value(operand))

    def location(self, context, rung, instruction):
        origins = self.contexts[context].metadata.get("rung_origins", [])
        return _context_location(None if context == MASTER else context, origins, rung, instruction)

    def visit(self, resource, guard, site):
        if not guard:
            return
        collision = self.decisions.both(self.seen.get(resource, 0), guard)
        if collision:
            if resource not in self.witness:
                origin = next(location for other, location in self.events[resource]
                              if self.decisions.both(other, guard))
                self.witness[resource] = [origin, self.location(*site)]
                del self.events[resource]
            self.repeated[resource] = self.decisions.either(self.repeated.get(resource, 0), collision)
        self.seen[resource] = self.decisions.either(self.seen.get(resource, 0), guard)
        if resource not in self.witness:
            self.events[resource].append((guard, self.location(*site)))

    def output(self, operand, value, guard, site, generated):
        if operand.startswith("%Q") and not generated:
            self.visit(operand, guard, site)
        self.update(operand, value, guard)
        if operand in self.bit_poison:
            self.update_bit_poison(operand, 0, guard)

    def update_bit_poison(self, operand, value, guard):
        poison = self.decisions.choose(guard, value, self.bit_poison.get(operand, 0))
        if poison:
            self.bit_poison[operand] = poison
        else:
            self.bit_poison.pop(operand, None)

    def numeric_instruction(self, arg, guard, site, visit, generated):
        target, operation, operands = instruction_operation(arg)
        decisions = self.decisions
        fault, poison = 0, 0
        # Direct scalar reads propagate indeterminacy through arithmetic.
        # Index carriers and packed reads instead require defined bits.
        for operand in operands:
            if isinstance(operand, int):
                continue
            code = operand.code
            failed = self.index_fault(code, guard)
            if is_string(code):
                for bit in references(code):
                    failed = decisions.either(failed, self.contact_fault(bit, guard))
            fault = decisions.either(fault, failed)
            guard = decisions.both(guard, decisions.negate(failed))
            if not guard:
                return fault
            poison = decisions.either(poison, self.scalar_poison(code, guard))
        fault = decisions.either(fault, self.index_fault(target, guard))
        guard = decisions.both(guard, decisions.negate(fault))
        if not guard:
            return fault
        clean = decisions.both(guard, decisions.negate(poison))
        if operation in INTEGER_DIVISION and clean:
            zero = self.check_zero_divisor(target, operands[1].code, clean, site)
            if zero is None:
                zero = decisions.both(clean, self.unknown("unmodeled divisor can produce indeterminate words"))
            poison = decisions.either(poison, zero)
        elif operation in INTEGER_SQUARE_ROOT and clean:
            poison = decisions.either(poison, self.check_negative_radicand(target, operands[0].code, clean, site))
        if self.simulator_s18 and operation != "copy" and clean:
            # Both a real arithmetic error and the observed simulator
            # effect can set the sticky flag. Retain either outcome.
            if operation in SIMULATOR_WIDE_ARITHMETIC:
                self.s18_sources[site] = decisions.either(self.s18_sources.get(site, 0), clean)
            set_flag = decisions.atom(("arithmetic status", visit, site))
            self.update("%S18", decisions.either(self.image_value("%S18"), set_flag), clean)
        self.assign_word(target, operation, operands, guard, poison)
        defined = decisions.both(guard, decisions.negate(poison))
        timer_preset = TIMER_PRESET.fullmatch(target)
        if timer_preset:
            if decisions.both(guard, poison):
                self.limits.add("indeterminate timer presets are outside scan analysis")
            if defined:
                result = decisions.atom(("timer preset", visit, site))
                self.update(timer_preset[1] + ".Q", result, defined)
        if is_string(target):
            addresses = references(target)
            source = operands[0].code
            if defined:
                if is_string(source):
                    values = [self.read(bit, defined) for bit in references(source)]
                elif not source.startswith("%"):
                    values = [(int(source) >> bit) & 1 for bit in range(len(addresses))]
                else:
                    storage = WORD_STORAGE.fullmatch(source)
                    values = self.integer_bits(storage) if storage and storage[1] in ("W", "D") else None
                    if values is None:
                        values = [self.unknown("packed word carriers are treated as unknown values")
                                  for _ in addresses]
                for address, value in zip(addresses, values):
                    self.output(address, value, defined, site, generated)
            if poison:
                for address in addresses:
                    self.update_bit_poison(address, poison, guard)
        return fault

    def merge(self, arrivals, source, target, guard):
        if not guard:
            return
        if target <= source:
            self.limits.add("backward jumps and their additional iterations are not explored")
            return
        arrivals[target] = self.decisions.either(arrivals[target], guard)

    def run(self):
        self.labels = {context: destinations(view) for context, view in self.contexts.items()}
        self.record_s18_exit(self.run_context(MASTER, 1))

    def run_context(self, context, entry):
        # Calls share the process image. Writes are guarded by the paths that
        # reach this invocation, and only actual returns reach its caller.
        if not entry:
            return 0
        view, decisions = self.contexts[context], self.decisions
        origins = view.metadata.get("rung_origins", [])
        self.next_visit += 1
        visit = self.next_visit
        arrivals = [entry] + [0] * len(view.rungs)
        exits = 0
        for rung, raw in enumerate(view.rungs):
            active = arrivals[rung]
            if not active:
                continue
            origin = origins[rung] if rung < len(origins) else {}
            generated = bool(origin.get("generated"))
            accumulator = 0
            saved, groups = [], []
            _, lines = split_label(raw)
            decoded = decoded_rung(raw)
            self.remaining_instructions -= len(decoded)
            if self.remaining_instructions < 0:
                raise _PredicateBudget
            positions = _decoded_positions(lines, len(raw) - len(lines))
            if len(positions) != len(decoded):
                self.limits.add("native block expansion does not match the instruction source map")
                return exits
            for instruction, (op, arg) in zip(positions, decoded):
                if not active:
                    break
                site = context, rung, instruction
                if op in LOGIC:
                    if op in EDGE_BASE:
                        current = decisions.atom(("initial", arg))
                        previous = decisions.atom(("previous", arg))
                        if op.endswith("R"):
                            value = decisions.both(current, decisions.negate(previous))
                        else:
                            value = decisions.both(previous, decisions.negate(current))
                        op = EDGE_BASE[op]
                    else:
                        read_guard = active
                        if op in ("AND", "ANDN"):
                            read_guard = decisions.both(active, accumulator)
                        elif op in ("OR", "ORN"):
                            read_guard = decisions.both(active, decisions.negate(accumulator))
                        fault = self.contact_fault(arg, read_guard)
                        active = self.after_fault(active, fault)
                        value = self.read(arg, decisions.both(read_guard, decisions.negate(fault)), site)
                    if op.endswith("N"):
                        value = decisions.negate(value)
                        op = op[:-1]
                    if op == "LD":
                        accumulator = value
                    elif op == "AND":
                        accumulator = decisions.both(accumulator, value)
                    elif op == "OR":
                        accumulator = decisions.either(accumulator, value)
                    else:
                        accumulator = decisions.choose(accumulator, decisions.negate(value), value)
                elif op in STORES:
                    conditional = op in ("S", "R")
                    guard = decisions.both(active, accumulator) if conditional else active
                    if not guard:
                        continue
                    fault = self.index_fault(arg, guard)
                    active = self.after_fault(active, fault)
                    guard = decisions.both(guard, active)
                    if not guard:
                        continue
                    value = int(op == "S") if conditional else accumulator
                    if op == "STN":
                        value = decisions.negate(value)
                    if self.simulator_s18 and op == "R" and system_bit_identity(arg) == "%S18":
                        self.clear_s18(guard)
                    elif DIRECT_IMAGE.fullmatch(arg):
                        self.output(arg, value, guard, site, generated)
                    elif word_bit := WORD_BIT.fullmatch(arg):
                        word, bit = int(word_bit[1]), int(word_bit[2])
                        cells = self.word(word)
                        updated = (*cells[:bit], value, *cells[bit + 1:])
                        self.update_word(word, updated, guard)
                        if word in self.word_poison:
                            invalid = self.word_poison[word]
                            self.update_word_poison(word, (*invalid[:bit], 0, *invalid[bit + 1:]), guard)
                    elif is_bit_indexed(arg):
                        self.limits.add("indexed bit writes abstract the M image")
                        for target in self.image:
                            if target.startswith("%M"):
                                self.update(target, self.unknown("indexed bit writes abstract the M image"), guard)
                        for target in tuple(self.bit_poison):
                            if target.startswith("%M"):
                                self.update_bit_poison(target, 0, guard)
                elif op == "IN":
                    # A reached timer executes even with false at its IN pin.
                    self.visit(arg, active, site)
                    result = decisions.atom(("timer execution", visit, site))
                    if self.fixed_ton(int(arg[3:])):
                        # Ready covers every elapsed state, including a
                        # completion during this scan. Disabled TON clears Q.
                        result = decisions.both(accumulator, result)
                    self.update(arg + ".Q", result, active)
                elif op == "NUM":
                    guard = decisions.both(active, accumulator)
                    if guard:
                        fault = self.numeric_instruction(arg, guard, site, visit, generated)
                        active = self.after_fault(active, fault)
                elif op == "CALL_SR":
                    if context != MASTER or int(arg) not in self.contexts:
                        self.limits.add("unmodeled subroutine call ended path analysis")
                        return exits
                    called = decisions.both(active, accumulator)
                    bypassed = decisions.both(active, decisions.negate(accumulator))
                    active = decisions.either(bypassed, self.run_context(int(arg), called))
                elif op in (*JUMPS, *ENDS):
                    flow = 1 if op in ("JMP", "END") else accumulator
                    if op in ("JMPCN", "ENDCN"):
                        flow = decisions.negate(flow)
                    taken = decisions.both(active, flow)
                    if op in JUMPS:
                        self.merge(arrivals, rung, self.labels[context][arg], taken)
                    else:
                        exits = decisions.either(exits, taken)
                        if context == MASTER:
                            self.record_s18_exit(taken)
                    active = decisions.both(active, decisions.negate(flow))
                elif op == "N":
                    accumulator = decisions.negate(accumulator)
                elif op == "MPS":
                    saved.append(accumulator)
                elif op == "MRD":
                    accumulator = saved[-1]
                elif op == "MPP":
                    accumulator = saved.pop()
                elif op in ("AND(", "OR("):
                    groups.append((op, accumulator))
                    fault = self.contact_fault(arg, active)
                    active = self.after_fault(active, fault)
                    accumulator = self.read(arg, active, site)
                elif op == ")":
                    operator, previous = groups.pop()
                    merge = decisions.both if operator == "AND(" else decisions.either
                    accumulator = merge(previous, accumulator)
                else:
                    edge = expression_edge(op)
                    if edge:
                        if op not in self.expression_history:
                            self.expression_history[op] = decisions.atom(("expression history", op))
                        previous = self.expression_history[op]
                        self.expression_history[op] = decisions.choose(active, accumulator, previous)
                        if edge[0] == "RISING":
                            accumulator = decisions.both(accumulator, decisions.negate(previous))
                        else:
                            accumulator = decisions.both(previous, decisions.negate(accumulator))
                    elif op not in PRIVATE_BLOCK_EFFECTS:
                        self.limits.add(f"unmodeled instruction effect {op} ended path analysis")
                        return exits
            self.merge(arrivals, rung, rung + 1, active)
        return decisions.either(exits, arrivals[-1])

    def report(self):
        diagnostics = [diagnostic for _, diagnostic in self.arithmetic_diagnostics.values()]
        diagnostics.extend(self.s18_diagnostics())
        for resource, locations in self.witness.items():
            # Unknown predicates widen possibilities. Paths cut by a bound never
            # create a visit, so full coverage still proves a duplicate.
            guaranteed = self.repeated.get(resource) == 1
            certainty = "guaranteed" if guaranteed else "potential"
            if resource.startswith("%Q"):
                code, rule = "multiple_output_writes", "CP12"
                action = "written"
            else:
                code, rule = "repeated_timer_execution", "CP20"
                action = "executed"
            qualifier = "is" if guaranteed else "may be"
            diagnostics.append({"severity": "warning", "code": code, "resource": resource,
                                "certainty": certainty, "locations": locations, "rule": rule,
                                "message": f"{resource} {qualifier} {action} more than once in a master scan",
                                "reference": REFERENCE})
        scope = "master_with_subroutines" if self.program.subroutines else "isolated_master"
        return {"diagnostics": diagnostics, "coverage": {"scope": scope,
                "status": "partial" if self.limits else "complete", "limits": sorted(self.limits)}}


def analyze(program, *, native=False):
    """Report advisory risks in direct IL; structural feasibility is not runtime proof."""
    scan = _MasterScan(program, simulator_s18=native and _has_s18_contact(program),
                       simulator_word_sign=native)
    if not boolean_config(program).input_image_stable:
        scan.limits.add("programs without a stable input image are outside this analysis")
    if program.communications or program.drums or program.schedules or program.rtcs:
        scan.limits.add("communication, Drum, schedule and RTC effects are outside this analysis")
    if not scan.limits:
        try:
            scan.run()
        except (_PredicateBudget, RecursionError):
            scan.limits.add("Boolean path analysis budget exhausted")
        except CompileError:
            scan.limits.add("an unsupported IL structure ended path analysis")
    result = scan.report()
    if scan.simulator_s18 and scan.limits and not scan.s18_observations:
        unresolved = _unresolved_s18_diagnostic(program)
        if unresolved is not None:
            result["diagnostics"].append(unresolved)
    if native and scan.limits:
        observed = {
            (location.get("subroutine"), location["rung"], location["instruction"])
            for entry in result["diagnostics"]
            if entry["code"] == SIMULATOR_WORD_SIGN_DIAGNOSTIC
            for location in entry["locations"]
        }
        for match, location in _word_sign_contacts(program):
            site = location.get("subroutine"), location["rung"], location["instruction"]
            if site not in observed:
                result["diagnostics"].append(_word_sign_diagnostic(match, location, 0, unresolved=True))
    return result


def native_compatibility_diagnostics(program):
    if not (_has_s18_contact(program) or next(_word_sign_contacts(program), None)):
        return []
    codes = (SIMULATOR_S18_DIAGNOSTIC, SIMULATOR_WORD_SIGN_DIAGNOSTIC)
    return [entry for entry in analyze(program, native=True)["diagnostics"]
            if entry["code"] in codes]
