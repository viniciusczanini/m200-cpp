"""Replay a concrete translation-validation witness in the independent IL VM."""

import re
from itertools import groupby
from json import dumps

from .arithmetic import ArithmeticState
from .edge_functions import NATIVE_SUBROUTINE_PROOFS
from .edges import OPS as EDGE_OPS
from .il import Machine
from .model import CompileError, Program, Timer, fail
from .numeric import TYPES, word_address
from .scalar_numeric import Indeterminate
from .series_proof import BOOL, INSTRUCTION_LIMIT, MEMORY, STORES, WORD, expression_binding, parse_fragment


MEMORY_REFERENCE = re.compile(r"%M([WDF]?)([0-9]+)(?::([0-9]+))?")
WORD_REFERENCE = re.compile(r"%M[WDF][0-9]+")
TIMER_REFERENCE = re.compile(r"%TM(0|[1-9][0-9]*)")
SUBROUTINE_PROOFS = "subroutine_storage_translation_validation"


def _witness_families(reports, prefix=""):
    return {
        prefix + name: rows["counterexamples"]
        for name, rows in reports.items()
        if isinstance(rows, dict) and isinstance(rows.get("counterexamples"), list)
        and rows["counterexamples"]
    }


def _select_record(report, family, index):
    if not isinstance(report, dict) or index < 1:
        fail("proof replay expects a JSON object and a positive witness index")
    if "witness" in report:
        if family is not None or index != 1:
            fail("family and index selection require a compiler report")
        return report
    metadata = report.get("metadata")
    if not isinstance(metadata, dict):
        fail("expected a compiler report or one translation counterexample")
    families = _witness_families(metadata)
    for root in (SUBROUTINE_PROOFS, NATIVE_SUBROUTINE_PROOFS):
        contexts = metadata.get(root)
        if isinstance(contexts, dict):
            for name, reports in contexts.items():
                if isinstance(reports, dict):
                    families.update(_witness_families(reports, f"{root}/{name}/"))
    if family is None and len(families) == 1:
        family = next(iter(families))
    if not families:
        fail("compiler report contains no proof counterexamples")
    if family not in families:
        fail("select a proof family with counterexamples: " + ", ".join(sorted(families)))
    if index > len(families[family]):
        fail(f"proof family {family} has only {len(families[family])} counterexamples")
    return families[family][index - 1]


def _address_map(fragments):
    """Map virtual cells without changing overlap or separation between ranges."""
    used = {False: set(), True: set()}
    allocated = {False: {}, True: {}}
    for rungs in fragments:
        for rung in rungs:
            for line in rung:
                for match in MEMORY_REFERENCE.finditer(line):
                    suffix, start, count = match[1], int(match[2]), match[3]
                    width = 2 if suffix in ("D", "F") else int(count or 1)
                    used[bool(suffix)].update(range(start, start + width))
    for bank, limit in ((False, 1024), (True, 8000)):
        occupied = {cell for cell in used[bank] if cell < 100000}
        virtual = sorted(used[bank] - occupied)
        for _, group in groupby(enumerate(virtual), key=lambda item: item[1] - item[0]):
            block = [cell for _, cell in group]
            base = next((start for start in range(limit - len(block) + 1)
                         if not occupied.intersection(range(start, start + len(block)))), None)
            if base is None:
                fail("proof witness does not fit the VM memory image")
            positions = range(base, base + len(block))
            allocated[bank].update(zip(block, positions))
            occupied.update(positions)

    inverse = {bank: {v: k for k, v in entries.items()} for bank, entries in allocated.items()}

    def replace(text, mapping):
        def substitute(match):
            suffix, index, count = match[1], int(match[2]), match[3]
            mapped = mapping[bool(suffix)].get(index, index)
            return f"%M{suffix}{mapped}" + (f":{count}" if count is not None else "")

        return MEMORY_REFERENCE.sub(substitute, text)

    return lambda text: replace(text, allocated), lambda text: replace(text, inverse)


class _RecordingArithmetic(ArithmeticState):
    def __init__(self, writes):
        self.writes = writes
        super().__init__()

    def shifted(self, value, width, distance, left):
        super().shifted(value, width, distance, left)
        self.writes.append(["%S17", self.carry])

    @property
    def overflow(self):
        return self._overflow

    @overflow.setter
    def overflow(self, value):
        self._overflow = value
        if value:
            self.writes.append(["%S18", True])


class _RecordingMachine(Machine):
    def __init__(self, program, logical, private_bits, private_words):
        self.writes = []
        self.written_words = set()
        self.logical = logical
        self.private_bits = private_bits
        self.private_words = private_words
        self.fault = None
        self.compared_unknown = None
        super().__init__(program)
        self.arithmetic = _RecordingArithmetic(self.writes)

    def read_number(self, value):
        result = super().read_number(value)
        if isinstance(result, Indeterminate):
            self.compared_unknown = (value.code, result.reason)
        elif value.code.startswith("%TM") and value.code.endswith(".V"):
            self.writes.append([value.code, False])
        return result

    def read(self, operand, inputs):
        if operand.startswith("["):
            self.compared_unknown = None
        try:
            return super().read(operand, inputs)
        except CompileError as error:
            address, origin = operand, None
            if operand.startswith("[") and self.compared_unknown is not None:
                address, origin = self.compared_unknown
            elif operand in self.indeterminate_bits:
                pass
            elif ":X" in operand and operand.startswith("%MW"):
                word = int(operand[3:].split(":")[0])
                origin = self.indeterminate.words[word][1]
            else:
                raise error
            self.fault = (self.logical(address), origin)
            raise

    def timer(self, index, enabled):
        preset = f"%TM{index}.P"
        try:
            result = super().timer(index, enabled)
        except CompileError:
            if preset in self.indeterminate_properties:
                self.fault = (preset, None)
            raise
        self.writes.append([f"%TM{index}.IN", bool(enabled)])
        return result

    def write(self, operand, value):
        super().write(operand, value)
        logical = self.logical(operand)
        if logical not in self.private_bits:
            self.writes.append([logical, bool(value)])

    def word_image(self, cell):
        raw = self.words[cell]
        mask, origin = self.indeterminate.words.get(cell, (0, None))
        return raw - 65536 if raw >= 32768 else raw, mask, origin

    def record_words(self, target):
        if WORD_REFERENCE.fullmatch(target):
            kind, cell = word_address(target)
            for address in range(cell, cell + TYPES[kind][1]):
                logical = self.logical(f"%MW{address}")
                self.written_words.add(logical)
                if logical not in self.private_words:
                    self.writes.append([logical, *self.word_image(address)])

    def copy_number(self, target, source):
        copied = super().copy_number(target, source)
        if copied:
            self.record_words(target)
        return copied

    def write_number(self, target, value):
        super().write_number(target, value)
        self.record_words(target)


def _mapping(value, label):
    if not isinstance(value, dict):
        fail(f"invalid proof witness {label}")
    return value


def _addresses(value, label):
    if not isinstance(value, (list, tuple)) or any(not isinstance(item, str) for item in value):
        fail(f"invalid proof witness {label}")
    return set(value)


def _output_positions(fragments, reset_images):
    bits = set().union(*(image or () for image in reset_images))
    if reset_images != (None, None):
        bits.add("%S13")
    for fragment in fragments:
        for rung in fragment:
            for op, target in rung:
                if op in STORES:
                    bits.add(target)
                elif op == "PACKED_BITS":
                    bits.update(bit for bit, _ in target.bits)
                elif op == "PACKED_OUTPUT_WORD":
                    bits.update(target.targets)
                elif op == "TON" and target.output is not None:
                    bits.add(target.output)
    return bits


def _timer_config(rungs, state):
    elapsed = _mapping(state.get("timer_values", {}), "timer values")
    enabled_results = _mapping(state.get("timer_q_when_enabled", {}), "timer outputs")
    timers, history = {}, {}
    for rung in rungs:
        for line in rung:
            for match in TIMER_REFERENCE.finditer(line):
                index = int(match[1])
                value = elapsed.get(f"%TM{index}.V", 0)
                done = enabled_results.get(str(index), False)
                if type(value) is not int or not 0 <= value <= 9999 or type(done) is not bool:
                    fail("proof witness uses an abstract timer value without a reachable VM history")
                # At the first enabled update the preset must be beyond the
                # captured elapsed value to reproduce a false Q.
                preset = value if done else max(value, 1)
                if str(index) in enabled_results and not done:
                    preset = value + 1
                if preset > 9999:
                    fail("proof witness uses abstract TON state without a reachable VM history")
                history[index] = value
                timers[index] = Timer("TON", preset * 10)
    return timers, history


def _seed(machine, state, physical, resets, history, indeterminate, edge_history, expression_state):
    inputs = {}
    for address, value in _mapping(state.get("bits"), "initial bits").items():
        if not BOOL.fullmatch(address) or type(value) is not bool:
            fail("invalid initial bit in proof witness")
        if address.startswith("%I0."):
            inputs[int(address[4:])] = value
        elif address == "%S13":
            machine.first = value
        elif address == "%S17":
            machine.arithmetic.carry = value
        elif address == "%S18":
            machine.arithmetic.overflow = value
        elif address == "%S20":
            machine.index_error = value
        else:
            Machine.write(machine, physical(address), value)
    masks = _mapping(state.get("word_masks"), "initial word masks")
    words = _mapping(state.get("words"), "initial words")
    if masks.keys() != words.keys():
        fail("proof witness word masks must match the word image")
    for address, raw in words.items():
        mask = masks[address]
        if (not re.fullmatch(WORD, address) or type(raw) is not int or not -32768 <= raw <= 32767
                or type(mask) is not int or not 0 <= mask <= 65535):
            fail("invalid initial word in proof witness")
        cell = int(physical(address)[3:])
        if cell >= 8000:
            fail("proof witness contains an unmapped word")
        machine.words[cell] = raw & 65535
        if mask:
            machine.indeterminate.words[cell] = (mask, address)
    elapsed_ms = max(history.values(), default=0) * 10
    for index, value in history.items():
        if value:
            machine.timers[index].update(True, elapsed_ms - value * 10)
    machine.advance_time(elapsed_ms)
    for address in indeterminate:
        if address.endswith(".P") and (timer := TIMER_REFERENCE.fullmatch(address[:-2])):
            if int(timer[1]) in machine.timers:
                machine.indeterminate_properties[address] = Indeterminate(address)
            continue
        if not re.fullmatch(WORD, address):
            if not BOOL.fullmatch(address) or not address.startswith(("%M", "%Q")):
                fail("invalid indeterminate bit in proof witness")
            machine.indeterminate_bits[physical(address)] = Indeterminate(address)
    for address, value in edge_history.items():
        if address in machine.edge_previous:
            machine.edge_previous[address] = value
    if resets is not None:
        machine.first = True
        for address in resets:
            Machine.write(machine, address, False)
    machine.writes.clear()
    machine.begin_master_cycle(inputs)
    if expression_state is not None:
        edge, cell = expression_state
        machine.expression_history[edge] = state["bits"][cell]
    try:
        machine.step(inputs, dt_ms=0, master_cycle=False)
    except CompileError:
        if machine.fault is None:
            raise
    return inputs


def _snapshot(machine, positions, physical, inputs, expression_state):
    bits = {}
    for address in sorted(positions["bits"]):
        if not BOOL.fullmatch(address):
            fail("invalid final bit in proof witness")
        if expression_state is not None and address == expression_state[1]:
            bits[address] = machine.expression_history[expression_state[0]]
            continue
        actual = physical(address)
        bits[address] = None if actual in machine.indeterminate_bits else Machine.read(machine, actual, inputs)
    words = {}
    for address in sorted(positions["raw_words"]):
        if not re.fullmatch(WORD, address):
            fail("invalid final word in proof witness")
        cell = int(physical(address)[3:])
        if cell >= 8000:
            fail("proof witness contains an unmapped final word")
        words[address] = machine.word_image(cell)
    fault, origin = machine.fault or (None, None)
    return {
        "fault": fault, "fault_origin": origin, "bits": bits, "writes": machine.writes,
        "words": {k: None if mask else raw for k, (raw, mask, _) in words.items()},
        "raw_words": {k: raw for k, (raw, _, _) in words.items()},
        "word_masks": {k: mask for k, (_, mask, _) in words.items()},
        "word_origins": {k: reason for k, (_, _, reason) in words.items()},
    }


def _observable(snapshot, scope):
    visible = dict(snapshot)
    for key in ("bits", "words", "raw_words", "word_masks", "word_origins"):
        dead = scope.get("dead_bits" if key == "bits" else "dead_words", ())
        visible[key] = {key: value for key, value in snapshot[key].items() if key not in dead}
    capture = scope.get("word_capture")
    if capture and visible["fault_origin"] and visible["fault"] == capture[0]:
        visible["fault"] = capture[1]
    return visible


def _observed_differences(original, candidate):
    dimensions = (
        ("first read fault changes", ("fault", "fault_origin")),
        ("final bit image changes", ("bits",)),
        ("final word image changes", ("words", "raw_words", "word_masks", "word_origins")),
        ("public write order changes", ("writes",)),
    )
    return [
        reason for reason, fields in dimensions
        if any(original[field] != candidate[field] for field in fields)
    ]


def replay_proof(report, *, family=None, index=1):
    record = _mapping(_select_record(report, family, index), "record")
    witness = _mapping(record.get("witness"), "snapshots")
    state = _mapping(witness.get("state"), "state")
    scope = dict(_mapping(record.get("scope", {}), "scope"))
    for key in ("private_bits", "dead_bits", "private_words", "dead_words", "known_bits", "known_words"):
        scope[key] = _addresses(scope.get(key, ()), key)
    if (scope["dead_bits"] - scope["private_bits"] or scope["dead_words"] - scope["private_words"]
            or any(not MEMORY.fullmatch(bit) for bit in scope["private_bits"])
            or any(not re.fullmatch(WORD, word) for word in scope["private_words"])):
        fail("invalid private or dead address ownership in proof witness")
    if any(not MEMORY.fullmatch(bit) for bit in scope["known_bits"]):
        fail("invalid known bit in proof witness")
    if any(not re.fullmatch(WORD, address) for address in scope["known_words"]):
        fail("invalid known word in proof witness")
    indeterminate = _addresses(state.get("indeterminate", ()), "indeterminate addresses")
    if conflicts := scope["known_bits"] & indeterminate:
        fail("proof witness known bit is indeterminate: " + ", ".join(sorted(conflicts)))
    masks = _mapping(state.get("word_masks"), "initial word masks")
    for address in sorted(scope["known_words"]):
        if address in indeterminate or masks.get(address) != 0:
            fail(f"proof witness known word is missing or indeterminate: {address}")
    masked_words = {address for address, mask in masks.items() if mask}
    listed_words = {address for address in indeterminate if re.fullmatch(WORD, address)}
    if conflicts := masked_words ^ listed_words:
        fail("proof witness indeterminate word addresses disagree with masks: " + ", ".join(sorted(conflicts)))
    if (capture := scope.get("word_capture")) is not None:
        if (not isinstance(capture, (tuple, list)) or len(capture) != 2
                or any(not isinstance(word, str) or not re.fullmatch(WORD, word) for word in capture)
                or capture[0] not in scope["dead_words"]):
            fail("invalid word capture in proof witness")
    ton_indices = scope.get("ton_indices", ())
    if (not isinstance(ton_indices, (list, tuple))
            or any(type(timer) is not int or not 0 <= timer < 255 for timer in ton_indices)):
        fail("invalid timer identities in proof witness")
    variants = ("original", "candidate")
    fragments = [record.get(name + "_rungs") for name in variants]
    expression_state = expression_binding(
        scope.get("expression_state"), fragments[0],
        scope["private_bits"], scope["dead_bits"], scope["known_bits"],
    )
    if expression_state and type(_mapping(state.get("bits"), "initial bits").get(expression_state[1])) is not bool:
        fail("proof witness is missing the initial expression history")
    instruction_limit = scope.get("instruction_limit", INSTRUCTION_LIMIT)
    bindings = (expression_state, None)
    parsed = [parse_fragment(fragment, ton_indices, instruction_limit=instruction_limit,
                             expression_state=binding, forward_jumps=scope.get("forward_jumps", False))
              for fragment, binding in zip(fragments, bindings)]
    edge_history = _mapping(state.get("input_edge_previous", {}), "sampled input edge history")
    edge_contacts = {address for fragment in parsed for rung in fragment
                     for op, address in rung if op in EDGE_OPS}
    if edge_history.keys() != edge_contacts or any(type(value) is not bool for value in edge_history.values()):
        fail("proof witness sampled input edge history must match its edge contacts with boolean values")
    physical, logical = _address_map(
        [*fragments, [[expression_state[1]]]] if expression_state else fragments,
    )
    reset_images = (None, None)
    if (resets := scope.get("run_resets")) is not None:
        if not isinstance(resets, (tuple, list)) or len(resets) != 2:
            fail("invalid pre-scan reset images in proof witness")
        reset_images = tuple(_addresses(image, "pre-scan reset addresses") for image in resets)
        if reset_images[1] - reset_images[0] or any(
            not BOOL.fullmatch(bit) or not bit.startswith("%Q") for bit in reset_images[0]
        ):
            fail("invalid pre-scan reset addresses in proof witness")
    expected = {name: _mapping(witness.get(name), name + " snapshot") for name in variants}
    positions = {
        key: set().union(*(_mapping(expected[name].get(key), key) for name in variants))
        for key in ("bits", "raw_words")
    }
    positions["bits"].update(_output_positions(parsed, reset_images))
    if expression_state:
        positions["bits"].add(expression_state[1])
    expansion = (
        any("%Q1." in line for fragment in fragments for rung in fragment for line in rung)
        or any(address.startswith("%Q1.") for address in positions["bits"])
    )
    executions = {}
    for name, rungs, resets, binding in zip(variants, fragments, reset_images, bindings):
        timers, history = _timer_config(rungs, state)
        program = Program([[physical(line) for line in rung] for rung in rungs], tm3dq16t=expansion, timers=timers)
        machine = _RecordingMachine(program, logical, scope["private_bits"], scope["private_words"])
        inputs = _seed(machine, state, physical, resets, history, indeterminate, edge_history, binding)
        executions[name] = (machine, inputs, binding)
        positions["raw_words"].update(machine.written_words)
        if any(write[0] == "%S17" for write in machine.writes):
            positions["bits"].add("%S17")
        if ["%S18", True] in machine.writes:
            positions["bits"].add("%S18")
    observations, mismatches = {}, {}
    for name, (machine, inputs, binding) in executions.items():
        observed = _snapshot(machine, positions, physical, inputs, binding)
        observations[name] = observed
        recorded = expected[name]
        differences = {
            key: {"recorded": recorded.get(key), "observed": value}
            for key, value in observed.items()
            if key not in recorded or dumps(value, sort_keys=True) != dumps(recorded[key], sort_keys=True)
        }
        if differences:
            mismatches[name] = differences
    observed_differences = _observed_differences(
        _observable(observations["original"], scope), _observable(observations["candidate"], scope),
    )
    reason = record.get("reason")
    # One concrete witness can exhibit multiple effects. Validate the recorded
    # reason against the observed effects without inferring proof precedence.
    if "reason" in record and reason not in observed_differences:
        mismatches["reason"] = {"recorded": reason, "observed": observed_differences}
    differs = bool(observed_differences)
    return {
        "status": "counterexample_reproduced" if differs and not mismatches else "counterexample_mismatch",
        "reason": reason, "observed_differences": observed_differences,
        "observably_different": differs, "observations": observations,
        "mismatches": mismatches,
    }
