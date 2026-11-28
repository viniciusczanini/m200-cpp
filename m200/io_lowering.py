"""Use the isolated MAST task's native I/Q process images directly."""

import re

from .model import OUTPUT_BANK_SIZE, output_address

Q = re.compile(r"%Q([01])\.(\d+)(?::(\d+))?")
ASSIGN = re.compile(r"\[\s*(%Q[01]\.\d+(?::\d+)?)\s*:=\s*(.*?)\s*\]")


def refs(text):
    result = set()
    for bank, channel, count in Q.findall(text):
        start = int(bank) * OUTPUT_BANK_SIZE + int(channel)
        result.update(range(start, start + int(count or 1)))
    return result


def initialization(rungs, channels, constants):
    """Conservatively retain RUN initialization unless a write dominates use.

    Branches, labels, END and native blocks retain initialization. A simple
    straight-line body can prove its first full write before any output read.
    """
    required = set(channels)
    if any(
        line.startswith("%L")
        or line.split(maxsplit=1)[0]
        in ("JMP", "JMPC", "JMPCN", "END", "ENDC", "ENDCN", "BLK")
        for rung in rungs
        for line in rung
    ):
        return required
    pending = set(required)
    for rung in rungs:
        acc = None
        for line in rung:
            parts = line.split(maxsplit=1)
            op, arg = parts[0], parts[1] if len(parts) == 2 else ""
            assignment = ASSIGN.fullmatch(line)
            written = set()
            if op in ("ST", "STN", "S", "R"):
                read = set()
                if op in ("ST", "STN"):
                    written = refs(arg)
            elif assignment:
                read = refs(assignment[2])
                if acc is True:
                    written = refs(assignment[1])
            else:
                read = refs(line)
            pending -= read
            proven = written & pending
            required -= proven
            pending -= proven
            if op in ("LD", "LDN"):
                acc = arg == "1" if arg in ("0", "1") else constants.get(arg)
                if op == "LDN" and acc is not None:
                    acc = not acc
            elif op not in ("ST", "STN", "S", "R"):
                acc = None
    return required


def reset_rungs(channels):
    remaining = set(channels)
    result = []
    while remaining:
        start = min(remaining)
        count = 1
        # Only the native bank supports arbitrary byte-aligned reset spans.
        if start < OUTPUT_BANK_SIZE and start % 8 == 0:
            while start + count < OUTPUT_BANK_SIZE and start + count in remaining:
                count += 1
        if count > 1:
            result.append(["LD %S13", f"[%Q0.{start}:{count}:=0]"])
        else:
            result.append(["LD %S13", "R " + output_address(start)])
        remaining -= set(range(start, start + count))
    return result
