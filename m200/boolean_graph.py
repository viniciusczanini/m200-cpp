"""Closed native Boolean Ladder layouts.

RisingEdgeBlock/Descriptor=index is observed in the pinned public T source.
Both block tokens occur in installed Entities.dll metadata. Falling block
layout follows that same series shape; official save/reopen remains pending.
The Xor element at column 1 follows the saved Machine Expert Basic layout.
"""
import re

from .edge_functions import parse as expression_edge
from .edges import contact_type
from .flow import split_label
from .levels import functional_level
from .model import fail
from .boolean_banks import config


DIRECT_XOR = re.compile(
    r"LD (%(?:I0\.[0-9]+|M[0-9]+))\n"
    r"XOR (%(?:I0\.[0-9]+|M[0-9]+))\n"
    r"ST (%(?:Q0\.[0-9]+|M[0-9]+))"
)


def xor_series(raw):
    """Recognize the native series XOR with one input contact and one coil."""
    _, lines = split_label(raw)
    return DIRECT_XOR.fullmatch("\n".join(lines))


NATIVE_PARALLEL_WORD = re.compile(
    r"LD \[ *(%MW[0-9]+) *= *(-?[0-9]+) *\]\n"
    r"AND\( (%I0\.[0-9]+)\n"
    r"(OR|ORN) (%I0\.[0-9]+)\n"
    r"(OR|ORN) (%I0\.[0-9]+)\n"
    r"\)\n"
    r"\[ *(%MW[0-9]+) *:= *(-?[0-9]+) *\]"
)


def parallel_word(raw):
    """Match one WORD comparison, three I0 alternatives and one WORD store."""
    label, lines = split_label(raw)
    if label is None and len(lines) == 6:
        return NATIVE_PARALLEL_WORD.fullmatch("\n".join(lines))
    return None


def parallel_word_graphics(raw):
    layout = parallel_word(raw)
    if layout is None:
        return None
    compare, expected, first, middle_op, middle, last_op, last, target, value = layout.groups()
    return [
        ("Comparison", f"{compare} = {expected}", 0, 0, "Down, Left, Right"),
        ("VerticalLine", "", 1, 1, "Up, Down, Right"),
        ("VerticalLine", "", 2, 1, "Up, Right"),
        ("NormalContact", first, 0, 2, "Down, Left, Right"),
        ("NegatedContact" if middle_op == "ORN" else "NormalContact", middle, 1, 2, "Up, Down, Left"),
        ("NegatedContact" if last_op == "ORN" else "NormalContact", last, 2, 2, "Up, Left"),
        *[("Line", "", 0, column, "Left, Right") for column in range(3, 9)],
        ("Operation", f"{target} := {value}", 0, 9, "Left, Right"),
    ]


PARALLEL_COIL_CONTACT = re.compile(r"%(?:M(?:0|[1-9][0-9]*)|I0\.(?:[0-9]|1[0-9]|2[0-3]))")
PARALLEL_COIL_TARGET = re.compile(r"%(?:M(?:0|[1-9][0-9]*)|Q0\.(?:[0-9]|1[0-5]))")
PARALLEL_COIL_TYPES = {"ST": "Coil", "R": "ResetCoil", "S": "SetCoil"}


def parallel_coils(raw):
    """Recognize a common series predicate and two ordered native coils."""
    label, lines = split_label(raw)
    if label is not None or not 5 <= len(lines) <= 14:
        return None
    stacked = lines[-4] == "MPS" and lines[-2] == "MPP"
    if stacked:
        contacts = [line.split(maxsplit=1) for line in lines[:-4]]
        coils = [lines[index].split(maxsplit=1) for index in (-3, -1)]
    elif len(lines) == 5:
        contacts = [line.split(maxsplit=1) for line in lines[:-2]]
        coils = [line.split(maxsplit=1) for line in lines[-2:]]
    else:
        return None
    if not all(len(parts) == 2 for parts in (*contacts, *coils)):
        return None
    for index, (opcode, operand) in enumerate(contacts):
        allowed = ("LD", "LDN") if index == 0 else ("AND", "ANDN")
        if opcode not in allowed or not PARALLEL_COIL_CONTACT.fullmatch(operand):
            return None
    coil_pair = tuple(opcode for opcode, _ in coils)
    if coil_pair != ("R", "S") and (not stacked or coil_pair != ("ST", "ST")):
        return None
    if not all(PARALLEL_COIL_TARGET.fullmatch(operand) for _, operand in coils):
        return None
    return contacts, coils


def parallel_coil_graphics(raw):
    shape = parallel_coils(raw)
    if shape is None:
        return None
    contacts, coils = shape
    branch = len(contacts) - 1
    predicate = [
        (contact_type(opcode), operand, 0, column,
         "Down, Left, Right" if column == branch else "Left, Right")
        for column, (opcode, operand) in enumerate(contacts)
    ]
    return [
        *predicate,
        ("VerticalLine", "", 1, branch, "Up, Right"),
        *(("Line", "", row, column, "Left, Right") for column in range(branch + 1, 10) for row in (0, 1)),
        *((PARALLEL_COIL_TYPES[opcode], operand, row, 10, "Left")
          for row, (opcode, operand) in enumerate(coils)),
    ]


SERIAL_BOOL_WORD = re.compile(
    r"LD (%(?:M[0-9]+|I0\.[0-9]+))\n"
    r"OPER \[ *(%MW[0-9]+) *:= *1 *\]\n"
    r"N\n"
    r"\[ *\2 *:= *0 *\]"
)


def serial_bool_word(raw):
    """Match the observed whole-word selector with an in-series NOT."""
    label, lines = split_label(raw)
    if label is None and len(lines) == 4:
        return SERIAL_BOOL_WORD.fullmatch("\n".join(lines))
    return None


def serial_bool_word_graphics(raw):
    selector = serial_bool_word(raw)
    if selector is None:
        return None
    contact, word = selector.groups()
    return [
        ("NormalContact", contact, 0, 0, "Left, Right"),
        ("Comparison", f"{word} := 1", 0, 1, "Left, Right"),
        ("Not", "", 0, 3, "Left, Right"),
        *[("Line", "", 0, column, "Left, Right") for column in range(4, 9)],
        ("Operation", f"{word} := 0", 0, 9, "Left, Right"),
    ]


NATIVE_OR_MASK = re.compile(
    r"LD (%M[0-9]+)\nOR (%M[0-9]+)\nAND (%M[0-9]+)\nST (%(?:M[0-9]+|Q0\.[0-9]+))"
)


def or_mask(raw):
    """Match two direct memory alternatives and one common series contact."""
    _, lines = split_label(raw)
    if len(lines) == 4:
        return NATIVE_OR_MASK.fullmatch("\n".join(lines))
    return None


def or_mask_graphics(raw):
    shape = or_mask(raw)
    if shape is None:
        return None
    first, alternative, mask, target = shape.groups()
    return [
        ("NormalContact", first, 0, 0, "Down, Left, Right"),
        ("NormalContact", alternative, 1, 0, "Up, Left"),
        ("NormalContact", mask, 0, 1, "Left, Right"),
        *[("Line", "", 0, column, "Left, Right") for column in range(2, 10)],
        ("Coil", target, 0, 10, "Left"),
    ]


NATIVE_OR_RESET = re.compile(r"LDN (%I0\.[0-9]+)\nOR (%M[0-9]+)\nR (%M[0-9]+)")


def or_reset(raw):
    """Match the observed parallel permission/conflict reset layout."""
    label, lines = split_label(raw)
    if label is None and len(lines) == 3:
        return NATIVE_OR_RESET.fullmatch("\n".join(lines))
    return None


def or_reset_graphics(raw):
    shape = or_reset(raw)
    if shape is None:
        return None
    permission, conflict, target = shape.groups()
    return [
        ("NegatedContact", permission, 0, 0, "Down, Left, Right"),
        ("NormalContact", conflict, 1, 0, "Up, Left"),
        *[("Line", "", 0, column, "Left, Right") for column in range(1, 10)],
        ("ResetCoil", target, 0, 10, "Left"),
    ]


def expression_series(raw):
    _,lines = split_label(raw)
    if len(lines) != 3:
        return None
    first,last = lines[0].split(maxsplit=1),lines[2].split(maxsplit=1)
    edge = expression_edge(lines[1])
    if edge is None or len(first)!=2 or first[0] not in ("LD","LDN","LDR","LDF") or len(last)!=2 or last[0] not in ("ST","S","R"):
        return None
    if first[1].startswith("[") or first[1] in ("0","1"):
        return None
    return first,edge,last


def graphics(raw):
    direct_xor = xor_series(raw)
    if direct_xor:
        left, right, coil = direct_xor.groups()
        return [("NormalContact", left, 0), ("Xor", right, 1)] + [
            ("Line", "", i) for i in range(2, 10)
        ] + [("Coil", coil, 10)]
    value = expression_series(raw)
    if value is None:
        return None
    first,(kind,index),last = value
    return [(contact_type(first[0]),first[1],0),
            ("RisingEdgeBlock" if kind=="RISING" else "FallingEdgeBlock",str(index),1)] + [
                ("Line","",i) for i in range(2,10)
            ] + [({"ST":"Coil","S":"SetCoil","R":"ResetCoil"}[last[0]],last[1],10)]


def validate_profile(program,token):
    # The expanded implementation has its own M/instruction overhead and does
    # not claim to allocate native expression function objects.
    if not config(program).native_expression_edges:
        return
    level = functional_level(token)
    maximum = 255 if level >= (10,1) else 32
    seen = {"RISING":set(),"FALLING":set()}
    contexts = [program.rungs] + [v.rungs for v in program.subroutines.values()]
    for rungs in contexts:
        for raw in rungs:
            for line in raw:
                op = line.split(maxsplit=1)[0]
                edge = expression_edge(op)
                if edge:
                    if level < (6,0):
                        fail("native expression edges require functional level >=6.0")
                    kind,index = edge
                    if index >= maximum or index in seen[kind]:
                        fail(f"native {kind} identity exceeds per-kind limit{maximum} or is duplicated")
                    seen[kind].add(index)
