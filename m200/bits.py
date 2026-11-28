"""Closed word-bit/packed-bit syntax and complete explicit M extents."""

import re
from .model import fail

EXPANSION_PACKED_OUTPUT = "%Q1.0:16"
DEC = r"(?:0|[1-9][0-9]*)"
WORD_BIT = re.compile(r"%MW(" + DEC + r"):X(" + DEC + r")")
STRING_PATTERN = r"%(?:M" + DEC + r"|I0\." + DEC + r"|Q[01]\." + DEC + r"):" + DEC
STRING = re.compile(r"%(M|I0\.|Q[01]\.)(" + DEC + r"):(" + DEC + r")")


def word_bit(text):
    m = WORD_BIT.fullmatch(text)
    if not m or int(m[1]) >= 8000 or int(m[2]) >= 16:
        fail("unsupported word bit address: " + text)
    return int(m[1]), int(m[2])


def is_string(text):
    return STRING.fullmatch(text) is not None


def bit_string(text, writable=False, width=32):
    m = STRING.fullmatch(text)
    if not m:
        fail("unsupported bit string: " + text)
    bank, start, count = m[1], int(m[2]), int(m[3])
    if bank == "Q1." and text != EXPANSION_PACKED_OUTPUT:
        fail("packed TM3DQ16T output must cover all 16 channels")
    limit = {"M": 1024, "I0.": 24, "Q0.": 16, "Q1.": 16}[bank]
    if start % 8 or not 1 <= count <= min(width, 32) or start + count > limit:
        fail("bit string alignment/range exceeds target/carrier: " + text)
    if writable and bank == "I0.":
        fail("input bit string is read-only")
    return bank, start, count


def references(text):
    bank, start, count = bit_string(text)
    return [f"%{bank}{start + i}" for i in range(count)]


def memory_bits_used(program):
    text = (
        " ".join(" ".join(r) for r in program.rungs) + " " + " ".join(program.symbols)
    )
    used = {int(n) for n in re.findall(r"%M([0-9]+)", text)}
    used.update(int(c.output[2:]) for c in program.schedules.values() if re.fullmatch(r"%M[0-9]+", c.output))
    for m in STRING.finditer(text):
        bank, start, count = bit_string(m[0])
        if bank == "M":
            used.update(range(start, start + count))
    used.update(int(cam.output[2:]) for cfg in program.drums.values() for cam in cfg.cams if cam.output.startswith("%M"))
    return used


def signed_pattern(raw, kind):
    width = 16 if kind == "i16" else 32
    raw &= (1 << width) - 1
    return raw - (1 << width) if raw & (1 << (width - 1)) else raw
