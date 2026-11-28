from .model import Program, fail
from .allocation import Storage
from .indexed import is_indexed, is_bit_indexed
from .numeric import Number, TYPES, boolean, expect, OPS
from .scalar_constants import parse as constant_reference
from .conversions import needs_word_snapshot
from .rtc_native_words import assignment_source, needs_signed_carrier


class Lowerer:
    def __init__(self, reserved=(), reserved_words=(), materialize_constants=False):
        self.program = Program()
        self.used = set(reserved)
        self.storage = Storage(reserved, reserved_words)
        self.constants = {}
        self.constant_rungs = []
        # SHORT/OPEN are bound for ordinary series rungs. Keep established M
        # contacts in block pins and the separately qualified native SR profile.
        self.materialize_constants = materialize_constants
        self.next_label = 0
        self.label_scratch = None
        self.origin = {"generated": "lowering"}
        self.origins = []
        self.used_words = set(reserved_words)
        self.guard = None
        self.instruction_count = 0

    def append(self, lines):
        self.program.rungs.append(list(lines))
        self.origins.append(dict(self.origin))
        self.instruction_count += len(lines)

    def bit(self, symbol="temporary", persistent=False):
        result = self.storage.bit(symbol, persistent)
        self.program.symbols[result] = symbol
        return result

    def array(self, kind, count, symbol, persistent=False):
        values = self.storage.array(kind, count, symbol, persistent)
        for i, value in enumerate(values):
            self.program.symbols[value.code if isinstance(value, Number) else value] = (
                f"{symbol}_{i}"
            )
        return values

    def rung(self, *lines):
        normalized = []
        materialize = self.materialize_constants or any(
            op in ("BLK", "ENDC", "ENDCN") or op.startswith("SR")
            for line in lines for op in [line.split(maxsplit=1)[0]]
        )
        for line in lines:
            parts = line.split()
            if (
                not materialize
                and len(parts) == 2
                and parts[0] in ("LDN", "ANDN")
                and parts[1] in ("0", "1")
            ):
                # The installed editor rejects negated digit operands. Use the
                # positive opcode and inverse literal, without dropping reads.
                parts = [parts[0][:-1], "1" if parts[1] == "0" else "0"]
                line = " ".join(parts)
            if len(parts) == 2 and parts[1] in ("0", "1") and materialize:
                key = parts[1]
                if key not in self.constants:
                    if "0" not in self.constants:
                        zero = self.bit("constant_false")
                        self.constants["0"] = zero
                        self.constant_rungs.append(
                            ["LD " + zero, "ANDN " + zero, "ST " + zero]
                        )
                    if key == "1":
                        one = self.bit("constant_true")
                        self.constants["1"] = one
                        self.constant_rungs.append(
                            ["LDN " + self.constants["0"], "ST " + one]
                        )
                line = parts[0] + " " + self.constants[key]
            normalized.append(line)
        self.append(normalized)
        if self.instruction_count > 100000:
            fail(
                "compiler construction instruction budget exceeded; emitted size is not established"
            )

    def new_label(self):
        if self.next_label >= 64:
            fail("native label capacity exceeded (%L0..%L63)")
        label = "%L" + str(self.next_label)
        self.next_label += 1
        return label

    def label(self, label):
        # Native labels must precede a load or a block. An explicit anchor also
        # works for an empty C++ statement or a loop exit at the end of scan().
        if self.label_scratch is None:
            self.label_scratch = self.bit("label_anchor")
        self.rung("LD 0", "ST " + self.label_scratch)
        self.program.rungs[-1].insert(0, label + ":")

    def jump(self, label, condition="1", negate=False):
        # Jump/JMPC is observed in an original Ladder project. Negate the
        # contact instead of guessing a graphical enum for JMPCN or JMP.
        self.rung(("LDN " if negate else "LD ") + condition, "JMPC " + label)

    def copy(self, value, name="temporary"):
        if isinstance(value, Number):
            out = self.word(value.kind, name)
            constant = constant_reference(value.code)
            indexed = is_indexed(value.code) or (constant is not None and constant[2] is not None)
            if indexed and self.guard is not None:
                # Resolving either kind of indexed read can set %S20 or
                # fault on a poisoned index. Evaluate it inside the branch.
                self.numeric_assign(out, Number("literal", "0"))
                end = self.new_label()
                self.jump(end, self.guard, negate=True)
                self.numeric_assign(out, value)
                self.label(end)
            else:
                self.numeric_assign(out, value)
            return out
        out = self.bit(name)
        if is_bit_indexed(value) and self.guard is not None:
            self.rung("LD 0", "ST " + out)
            end = self.new_label()
            self.jump(end, self.guard, negate=True)
            self.rung("LD " + value, "ST " + out)
            self.label(end)
        else:
            self.rung("LD " + value, "ST " + out)
        return out

    def neg(self, value):
        boolean(value)
        out = self.bit()
        self.rung("LDN " + value, "ST " + out)
        return out

    def expression_edge(self, op, signal, guard=None):
        boolean(signal)
        out = self.bit("expression_edge_result")
        end = None
        if guard is not None:
            self.assign(out, "0")
            end = self.new_label()
            self.jump(end, guard, negate=True)
        snapshot = self.copy(signal, "expression_edge_input")
        self.rung("LD " + snapshot, op, "ST " + out)
        if end is not None:
            self.label(end)
        return out

    def counter_action(self, index, pin, signal, guard=None):
        end = None
        if guard is not None:
            end = self.new_label()
            self.jump(end, guard, negate=True)
        snapshot = self.copy(boolean(signal), "counter_input")
        self.rung("LD " + snapshot, pin + " %C" + str(index))
        if end is not None:
            self.label(end)

    def binary(self, operator, a, b):
        boolean(a)
        boolean(b)
        if operator == "&&":
            out = self.bit()
            self.rung("LD " + a, "AND " + b, "ST " + out)
            return out
        if operator == "||":
            out = self.bit()
            self.rung("LDN " + a, "ANDN " + b, "ST " + out)
            return self.neg(out)
        if operator in ("^", "!="):
            return self.binary(
                "||",
                self.binary("&&", a, self.neg(b)),
                self.binary("&&", self.neg(a), b),
            )
        if operator == "==":
            return self.neg(self.binary("!=", a, b))
        fail("unsupported boolean operator " + operator)

    def assign(self, target, value, guard=None):
        if isinstance(target, Number):
            self.numeric_assign(target, expect(value, target.kind), guard)
            return
        boolean(value)
        if guard is not None:
            boolean(guard)
        # The native editor accepts ST for step-counter bit assignments.
        if guard is not None and (is_bit_indexed(target) or target.startswith("%SC")):
            end = self.new_label()
            self.jump(end, guard, negate=True)
            self.assign(target, value)
            self.label(end)
            return
        if guard is None:
            # LD captures the RHS before ST resolves/writes the destination.
            self.rung("LD " + value, "ST " + target)
        elif value in ("0", "1"):
            self.rung("LD " + guard, ("S " if value == "1" else "R ") + target)
        else:
            # Capture before a SET can alter a value used by the RESET branch.
            value = self.copy(value)
            self.rung("LD " + guard, "AND " + value, "S " + target)
            self.rung("LD " + guard, "ANDN " + value, "R " + target)

    def timer(self, index, config, enable, capture=True):
        self.program.timers[index] = config
        if not capture:
            self.rung(f"BLK %TM{index}", "LD " + enable, "IN", "END_BLK")
            return None
        out = self.bit("timer_%d_done" % index)
        self.rung(
            f"BLK %TM{index}",
            "LD " + enable,
            "IN",
            "OUT_BLK",
            "LD Q",
            "ST " + out,
            "END_BLK",
        )
        return out

    def word(self, kind, symbol="numeric_temporary", persistent=False):
        if kind not in TYPES:
            fail("numeric literal requires a type context")
        out = self.storage.word(kind, symbol, persistent)
        self.program.symbols[out.code] = symbol
        return out

    def numeric_assign(self, target, value, guard=None):
        value = expect(value, target.kind)
        if guard is not None:
            boolean(guard)
        if guard is not None and (is_indexed(target.code) or is_indexed(value.code)):
            end = self.new_label()
            self.jump(end, guard, negate=True)
            self.numeric_assign(target, value)
            self.label(end)
            return
        self.rung(
            "LD " + (guard if guard is not None else "1"),
            "[" + target.code + ":=" + assignment_source(target, value) + "]",
        )

    def numeric(self, name, values, target=None):
        kind, args, token, shape = OPS[name]
        if shape == "inplace":
            out = target if target is not None else self.word(kind)
            self.numeric_assign(out, values[0], self.guard)
            self.rung("LD " + (self.guard if self.guard is not None else "1"),
                      "[" + token + " " + out.code + "]")
            return out
        prepared = []
        for value, argkind in zip(values, args):
            if argkind == "shift":
                prepared.append(str(value))
            else:
                value = expect(value, argkind)
                if needs_signed_carrier(value):
                    # SW114 is unsigned in the native editor, while its public
                    # i16 value/ALU flags use a signed MW carrier. Keep the copy
                    # at this operation, without changing the shared SW image.
                    value = self.copy(value, "signed_system_word_operand")
                if is_indexed(value.code) or (value.code.startswith("%K") and "[" in value.code):
                    value = self.copy(value, "indexed_operand_snapshot")
                if needs_word_snapshot(token, value.code):
                    value = self.copy(value, "conversion_operand_snapshot")
                # Object operands are required by several native functions.
                if shape != "binary" and not value.code.startswith("%"):
                    value = self.copy(value)
                prepared.append(value.code)
        out = target if target is not None else self.word(kind)
        expression = (
            (prepared[0] + " " + token + " " + prepared[1])
            if shape == "binary"
            else token + "(" + ",".join(prepared) + ")"
        )
        self.rung(
            "LD " + (self.guard if self.guard is not None else "1"),
            "[" + out.code + ":=" + expression + "]",
        )
        return out

    def comparison(self, op, a, b):
        if not isinstance(a, Number) or not isinstance(b, Number):
            fail("cannot compare bool and numeric values")
        kind = (
            a.kind if a.kind != "literal" else b.kind if b.kind != "literal" else "i32"
        )
        a, b = expect(a, kind), expect(b, kind)
        # Hexadecimal alone fixes equality literal bounds but would leave
        # SW114's native unsigned relational order. Snapshot either operand
        # into a signed MW for all six public comparisons, including SW114
        # versus another word and a literal on the left.
        if needs_signed_carrier(a):
            a = self.copy(a, "signed_system_word_comparison")
        if needs_signed_carrier(b):
            b = self.copy(b, "signed_system_word_comparison")
        if is_indexed(a.code) or (a.code.startswith("%K") and "[" in a.code):
            a = self.copy(a, "indexed_comparison_snapshot")
        if is_indexed(b.code) or (b.code.startswith("%K") and "[" in b.code):
            b = self.copy(b, "indexed_comparison_snapshot")
        if not a.code.startswith("%"):
            a = self.copy(a)
        out = self.bit("numeric_comparison")
        expression = (
            "["
            + a.code
            + {"==": "=", "!=": "<>", "<": "<", ">": ">", "<=": "<=", ">=": ">="}[op]
            + b.code
            + "]"
        )
        self.rung(
            *(
                ["LD " + self.guard, "AND " + expression]
                if self.guard is not None
                else ["LD " + expression]
            ),
            "ST " + out,
        )
        return out
