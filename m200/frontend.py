"""Clang AST allowlist. No source-text translation or execution of user code."""

import hashlib
import json
import os
import re
import shutil
import subprocess
from bisect import bisect_right
from pathlib import Path

from .lower import Lowerer
from .model import (
    OUTPUT_BANK_SIZE,
    output_address,
    address,
    fail,
    timer_config,
    CompileError,
    Timer,
    SubroutineDefinition,
)
from .timers import preset_value
from .arrays import Array, reference as array_reference
from .numeric import Number, OPS, READS, WRITES, TYPES, boolean, expect, literal
from .modbus import ModbusConfig
from .communication import KINDS, BOOL_FIELDS, NUM_FIELDS
from .communication_properties import property_field, BUFFER_FIELDS
from .indexed import is_indexed, is_bit_indexed
from .bits import EXPANSION_PACKED_OUTPUT, bit_string
from .edges import API as EDGE_API
from .edge_functions import API as EXPRESSION_API
from . import boolean_frontend
from .counters import (
    Counter,
    METHODS as COUNTER_METHODS,
    GETTERS as COUNTER_GETTERS,
    preset_value as counter_preset,
)
from .registers import RegisterConfig, GETTERS as REGISTER_GETTERS
from .scalar_numeric import DIRECT_UNARY, DIRECT_RECOVERY, system_word
from .scalar_constants import READS as CONSTANT_READS, CLASSES as CONSTANT_CLASSES, put as put_constant

from .sequence_frontend import BY_CLASS as SEQUENCE_CLASSES, constructor as sequence_constructor, declare as sequence_declare, expression as sequence_expression

PACK_READS = {
    f"read_{bank}_bits_{kind}": (bank, kind)
    for bank in ("m", "input", "output")
    for kind in ("i16", "i32")
}
PACK_WRITES = {
    f"write_{bank}_bits_{kind}": (bank, kind)
    for bank in ("m", "output")
    for kind in ("i16", "i32")
}

SDK = Path(__file__).resolve().parents[1] / "sdk"
FRONTEND_CLANG_OPTIONS = (
    "-std=c++17", "-fsyntax-only", "-fno-exceptions", "-fno-rtti", "-I", str(SDK),
)
INDEXED_READS = {name + "_indexed": kind for name, kind in READS.items()}
INDEXED_WRITES = {name + "_indexed": kind for name, kind in WRITES.items()}
WRAPPERS = {
    "ImplicitCastExpr",
    "ParenExpr",
    "ExprWithCleanups",
    "MaterializeTemporaryExpr",
    "ConstantExpr",
}


def strip(node):
    while node.get("kind") in WRAPPERS and len(node.get("inner", [])) == 1:
        node = node["inner"][0]
    return node


def walk(node):
    yield node
    for child in node.get("inner", []):
        yield from walk(child)
    # Clang stores partially initialized arrays outside `inner`: the first
    # entry is the implicit zero filler and the rest are explicit initializers.
    for child in node.get("array_filler", []):
        yield from walk(child)


def source_location(node):
    loc = node.get("loc") or node.get("range", {}).get("begin", {})
    # A macro expansion is a declaration at the expansion site, not an absent
    # declaration. Its spelling can live in another file or on the #define line.
    while "expansionLoc" in loc:
        loc = loc["expansionLoc"]
    return loc


def pack_run_memory_resets(program, generated_origin):
    """Compact generated zero initializers only after physical allocation."""
    from .series_proof import accept_rewrite, prove_series

    rungs = program.rungs
    origins = program.metadata["rung_origins"]
    prefix_end = next(
        (i for i, origin in enumerate(origins) if origin != generated_origin), len(origins)
    )
    packed_rungs = []
    validation = {}
    index = 0
    while index < prefix_end:
        rung = rungs[index]
        match = (
            re.fullmatch(r"R %M([0-9]+)", rung[1])
            if len(rung) == 2 and rung[0] == "LD %S13"
            else None
        )
        if match is None or int(match[1]) % 8:
            packed_rungs.append(rung)
            index += 1
            continue

        start = int(match[1])
        end = index + 1
        while end < min(prefix_end, index + 16):
            if rungs[end] != ["LD %S13", f"R %M{start + end - index}"]:
                break
            end += 1
        original = rungs[index:end]
        if len(original) > 1:
            candidate = [["LD %S13", f"[%M{start}:{len(original)}:=0]"]]
            if accept_rewrite(validation, prove_series(original, candidate), original, candidate):
                packed_rungs.extend(candidate)
                index = end
                continue
        packed_rungs.extend(original)
        index = end

    if validation:
        program.metadata["memory_reset_translation_validation"] = validation
    if len(packed_rungs) < prefix_end:
        program.rungs = packed_rungs + rungs[prefix_end:]
        program.metadata["rung_origins"] = [
            dict(generated_origin) for _ in packed_rungs
        ] + origins[prefix_end:]


class Frontend:
    def __init__(self, tree, path, *, tm3dq16t=False, source_bytes=None):
        self.path = path
        self.tm3dq16t = tm3dq16t
        if source_bytes is None:
            source_bytes = path.read_bytes()
        self.line_starts = [0] + [match.end() for match in re.finditer(rb"\r\n|\r|\n", source_bytes)]
        self.nodes = {n["id"]: n for n in walk(tree) if "id" in n}
        self.qualified = {}

        def names(n, prefix=""):
            if n.get("kind") == "NamespaceDecl":
                prefix += n.get("name", "") + "::"
            if n.get("kind") == "FunctionDecl":
                self.qualified[n["id"]] = prefix + n.get("name", "")
            for c in n.get("inner", []):
                names(c, prefix)

        names(tree)
        self.top = []
        for node in tree.get("inner", []):
            loc = source_location(node)
            if loc.get("includedFrom") and loc.get("offset") is not None:
                if not (
                    node.get("kind") == "NamespaceDecl"
                    and node.get("name") == "plc"
                    and loc.get("file") in (str(SDK / "plc.hpp"), str(SDK / "plc_boolean.hpp"))
                ):
                    fail(
                        "only declarations from the bundled plc.hpp header are supported"
                    )
                # The file path alone does not establish header integrity: user
                # macros can inject arbitrary declarations inside this namespace.
                for descendant in walk(node):
                    locations = [descendant.get("loc", {})]
                    locations += list(descendant.get("range", {}).values())
                    if any(
                        "expansionLoc" in p or "spellingLoc" in p for p in locations
                    ):
                        fail("macros may not alter declarations inside the bundled SDK")
                continue
            if loc.get("offset") is not None:
                if loc.get("file", str(path)) != str(path):
                    fail("declaration originates outside the source and bundled SDK")
                self.top.append(node)
        self.functions = {n["id"]: n for n in self.top if n["kind"] == "FunctionDecl"}
        self.variables = {}
        self.arrays = {}
        self.dynamic_arrays = set()
        self.instances = {}
        self.calls = set()
        self.expression_uses = set()
        self.active = []
        self.inputs = {}
        self.outputs = {}
        self.init = []
        self.native_output_image = False
        self.source_run_objects = {}
        self.next_timer = 0
        self.timer_indices = set()
        self.communication_specs = {}
        self.explicit_communications = {}
        self.communication_modes = {k: set() for k in KINDS}
        self.communication_ids = {k: set() for k in KINDS}
        self.next_communication = {k: 0 for k in KINDS}
        self.comm_observed = set()
        reserved = set()
        reserved_words = set()
        self.word_count = None
        self.bit_count = None
        self.constant_count = None
        for n in walk(tree):
            if (
                n.get("kind") == "ArraySubscriptExpr"
                and self.array_constant(n["inner"][1]) is None
            ):
                base = strip(n["inner"][0])
                self.dynamic_arrays.add(base.get("referencedDecl", {}).get("id"))
        for n in walk(tree):
            if n.get("kind") == "VarDecl" and n.get("type", {}).get("qualType") == "plc::ConstantMemory":
                ctor = next((x for x in n.get("inner", []) if x.get("kind") == "CXXConstructExpr"), None)
                if self.constant_count is not None or ctor is None or len(ctor.get("inner", [])) != 1:
                    self.error(n, "one ConstantMemory image with a literal count is required")
                self.constant_count = self.const(ctor["inner"][0])
                if not 1 <= self.constant_count <= 512:
                    self.error(n, "ConstantMemory count outside shared 1..512-word bank")
        for n in walk(tree):
            if n.get("kind") == "VarDecl" and n.get("type", {}).get("qualType") in (
                "plc::WordMemory",
                "plc::BitMemory",
            ):
                is_word = n["type"]["qualType"] == "plc::WordMemory"
                attribute = "word_count" if is_word else "bit_count"
                image = "WordMemory" if is_word else "BitMemory"
                if getattr(self, attribute) is not None:
                    self.error(n, "only one " + image + " image may be declared")
                ctor = next(
                    (
                        x
                        for x in n.get("inner", [])
                        if x.get("kind") == "CXXConstructExpr"
                    ),
                    None,
                )
                if ctor is None or len(ctor.get("inner", [])) != 1:
                    self.error(n, image + " requires one literal count")
                count = self.const(ctor["inner"][0])
                capacity = 8000 if is_word else 1024
                if not 1 <= count <= capacity:
                    self.error(n, image + " count outside 1.." + str(capacity))
                setattr(self, attribute, count)
                (reserved_words if is_word else reserved).update(range(count))
        for n in walk(tree):
            if n.get("kind") == "VarDecl" and n.get("type", {}).get("qualType") == "plc::Drum":
                _, _, cfg = sequence_constructor(self, n, "Drum")
                reserved.update(int(cam.output[2:]) for cam in cfg.cams if cam.output.startswith("%M"))
            if n.get("kind") == "VarDecl" and n.get("type", {}).get(
                "desugaredQualType", n.get("type", {}).get("qualType", "")
            ) in ["plc::" + k for k in KINDS]:
                cfg = self.communication_config(n)
                self.communication_specs[n["id"]] = cfg
                reserved_words.update(
                    range(cfg.index_data, cfg.index_data + cfg.data_words)
                )
                if cfg.kind == "WRITE_READ_VAR":
                    reserved_words.update(
                        range(cfg.index_data_in, cfg.index_data_in + cfg.read_quantity)
                    )
            if n.get("kind") == "CallExpr":
                name, args = self.call(n)
                if name in ("plc::read_m", "plc::write_m"):
                    reserved.add(self.index(args[0], self.bit_count or 1024, n))
                if name in ("plc::read_m_indexed", "plc::write_m_indexed"):
                    if self.bit_count is None or self.word_count is None:
                        self.error(
                            n,
                            "raw indexed bits require global BitMemory and WordMemory images",
                        )
                    self.index(args[0], self.bit_count, n)
                    self.index(args[1], self.word_count, n)
                key = name.removeprefix("plc::")
                if key in EDGE_API and name == "plc::" + key:
                    bank, _ = EDGE_API[key]
                    index = self.index(
                        args[0], 24 if bank == "input" else self.bit_count or 1024, n
                    )
                    if bank == "m":
                        reserved.add(index)
                if key in ("read_word_bit", "write_word_bit"):
                    reserved_words.add(self.index(args[0], self.word_count or 8000, n))
                    self.index(args[1], 16, n)
                if key in PACK_READS or key in PACK_WRITES:
                    bank, typ = (PACK_READS | PACK_WRITES)[key]
                    _, start, count = self.packed_reference(
                        bank, args, n, typ, write=key in PACK_WRITES
                    )
                    if bank == "m":
                        reserved.update(range(start, start + count))
                if key == "copy_m_bits":
                    for source in (args[:1] + args[2:3], args[1:3]):
                        _, start, count = self.packed_reference("m", source, n, "i32")
                        reserved.update(range(start, start + count))
                if key in DIRECT_UNARY or key in DIRECT_RECOVERY:
                    _, typ = (DIRECT_UNARY | DIRECT_RECOVERY)[key]
                    index = self.index(args[0], (self.word_count or 8000) - TYPES[typ][1] + 1, n)
                    reserved_words.update(range(index, index + TYPES[typ][1]))
                if key in ("copy_word", "copy_dword", "copy_real"):
                    width = 1 if key == "copy_word" else 2
                    for arg in args:
                        index = self.index(arg, (self.word_count or 8000) - width + 1, n)
                        reserved_words.update(range(index, index + width))
                if key in {name + "_indexed" for name in CONSTANT_READS}:
                    if self.word_count is None or self.constant_count is None:
                        self.error(n, "indexed constants require WordMemory and ConstantMemory images")
                    typ = CONSTANT_READS[key.removesuffix("_indexed")]
                    self.index(args[0], self.constant_count - TYPES[typ][1] + 1, n)
                    self.index(args[1], self.word_count, n)
                if key == "rtc_snapshot":
                    base = self.index(args[0], (self.word_count or 8000) - 4, n)
                    reserved_words.update(range(base, base + 5))
                if key in READS or key in WRITES:
                    typ = (READS | WRITES)[key]
                    count = self.word_count or 8000
                    index = self.index(args[0], count - TYPES[typ][1] + 1, n)
                    reserved_words.update(range(index, index + TYPES[typ][1]))
                if key in INDEXED_READS or key in INDEXED_WRITES:
                    if self.word_count is None:
                        self.error(
                            n, "indexed memory requires a global plc::WordMemory image"
                        )
                    typ = (INDEXED_READS | INDEXED_WRITES)[key]
                    self.index(args[0], self.word_count - TYPES[typ][1] + 1, n)
                    self.index(args[1], self.word_count, n)
        for n in walk(tree):
            if n.get("kind") == "VarDecl" and n.get("type", {}).get("qualType") == "plc::Schedule":
                ctor = next((c for c in n.get("inner", []) if c.get("kind") == "CXXConstructExpr"), None)
                args = ctor.get("inner", []) if ctor else []
                if len(args) == 12 and self.const(args[1]) == 0:
                    reserved.add(self.index(args[2], 1024, n))
        boolean_frontend.prepare(self, tree, walk, reserved, reserved_words)
        self.lower = Lowerer(reserved, reserved_words)
        self.lower.program.tm3dq16t = tm3dq16t
        if self.constant_count is not None:
            self.lower.program.metadata["constant_words"] = self.constant_count
        boolean_frontend.attach(self)
        self.loops = []
        self.source_labels = {}
        self.scan_exit = None
        self.subroutine_specs = {}
        self.subroutine_functions = set()
        self.in_subroutine = None
        if any(len(modes) > 1 for modes in self.communication_modes.values()):
            fail(
                "do not mix automatic and explicit communication indices of the same kind"
            )

    def error(self, node, message):
        loc = self.location(node)
        fail("%s:%s:%s: %s" % (loc["file"], loc["line"], loc["column"], message))

    def location(self, node):
        loc = source_location(node)
        offset = loc.get("offset", 0)
        # Clang offsets count bytes. Keep the original encoding and line endings.
        line = bisect_right(self.line_starts, offset)
        column = offset - self.line_starts[line - 1] + 1
        return {"file": self.path.name, "line": line, "column": column}

    def const(self, node):
        node = strip(node)
        if node.get("kind") == "DeclRefExpr":
            ref = self.nodes.get(node.get("referencedDecl", {}).get("id"), {})
            if ref.get("kind") == "EnumConstantDecl" and len(ref.get("inner", [])) == 1:
                return self.const(ref["inner"][0])
        if node.get("kind") == "IntegerLiteral":
            return int(node["value"])
        if node.get("kind") == "UnaryOperator" and node.get("opcode") == "-":
            return -self.const(node["inner"][0])
        self.error(node, "a literal integer is required here")

    def subroutine_constructor(self, node, ordinal):
        ctor = next(
            (n for n in node.get("inner", []) if n.get("kind") == "CXXConstructExpr"),
            None,
        )
        args = ctor.get("inner", []) if ctor is not None else []
        if len(args) not in (2, 4):
            self.error(
                node, "Subroutine requires literal identity and a registered void leaf"
            )
        number = self.const(args[0])
        if not 0 <= number < 64 or any(
            s[0] == number for s in self.subroutine_specs.values()
        ):
            self.error(node, "invalid or duplicate native subroutine number")
        target = strip(args[1])
        if target.get("kind") == "UnaryOperator" and target.get("opcode") == "&":
            target = strip(target.get("inner", [{}])[0])
        ref = target.get("referencedDecl", {})
        if target.get("kind") != "DeclRefExpr" or ref.get("kind") != "FunctionDecl":
            self.error(node, "Subroutine body must be a named void function")
        definitions = [
            f
            for f in self.functions.values()
            if f.get("name") == ref.get("name")
            and f.get("type", {}).get("qualType") == "void ()"
            and any(n.get("kind") == "CompoundStmt" for n in f.get("inner", []))
        ]
        if len(definitions) != 1:
            self.error(node, "Subroutine body requires one void() definition")
        function = definitions[0]
        if function.get("name") == "scan":
            self.error(node, "scan cannot be its own subroutine")
        name, section = function["name"], 2 + ordinal
        if len(args) == 4:
            text = strip(args[2])
            if text.get("kind") != "StringLiteral" or not re.fullmatch(
                r"const char\[[0-9]+\]", text.get("type", {}).get("qualType", "")
            ):
                self.error(
                    node, "Subroutine metadata name must be an ordinary literal string"
                )
            # Clang has already decoded C++ escapes and renders narrow bytes as
            # canonical quoted text, with octal escapes for UTF-8 bytes.
            raw = text.get("value", "")
            if not (raw.startswith('"') and raw.endswith('"')):
                self.error(node, "invalid literal subroutine name")
            value = bytearray()
            i = 1
            escapes = {
                "n": 10,
                "r": 13,
                "t": 9,
                "b": 8,
                "f": 12,
                "v": 11,
                "a": 7,
                "\\": 92,
                '"': 34,
                "'": 39,
                "?": 63,
            }
            while i < len(raw) - 1:
                char = raw[i]
                if char != "\\":
                    value.extend(char.encode("utf-8"))
                    i += 1
                    continue
                i += 1
                if i >= len(raw) - 1:
                    self.error(node, "invalid literal subroutine escape")
                match = re.match(r"[0-7]{1,3}", raw[i:])
                if match:
                    value.append(int(match[0], 8))
                    i += len(match[0])
                elif raw[i] in escapes:
                    value.append(escapes[raw[i]])
                    i += 1
                else:
                    self.error(node, "unverified literal subroutine escape")
            try:
                name = value.decode("utf-8")
            except UnicodeDecodeError:
                self.error(node, "Subroutine name must be valid UTF-8")
            if not name.strip() or any(
                not (
                    ord(c) in (9, 10, 13)
                    or 32 <= ord(c) <= 0xD7FF
                    or 0xE000 <= ord(c) <= 0xFFFD
                    or 0x10000 <= ord(c) <= 0x10FFFF
                )
                for c in name
            ):
                self.error(node, "Subroutine name must be nonblank XML text")
            section = self.const(args[3])
            if not 0 <= section <= 2147483647:
                self.error(node, "Subroutine section must be a nonnegative Int32")
        if any(s[1] == name or s[2] == section for s in self.subroutine_specs.values()):
            self.error(node, "ambiguous duplicate subroutine name or section")
        self.subroutine_specs[node["id"]] = (number, name, section, function)
        self.subroutine_functions.update(
            f["id"]
            for f in self.functions.values()
            if f.get("name") == function["name"]
            and f.get("type", {}).get("qualType") == "void ()"
        )

    def communication_config(self, node):
        kind = node["type"].get("desugaredQualType", node["type"]["qualType"])[5:]
        ctor = next(
            (x for x in node.get("inner", []) if x["kind"] == "CXXConstructExpr"), None
        )
        if ctor is None:
            self.error(
                node, "native communication configuration requires a constructor"
            )
        args = [self.const(x) for x in ctor.get("inner", [])]
        if any(not -2147483648 <= x <= 2147483647 for x in args):
            self.error(
                node,
                "communication constructor value exceeds its signed 32-bit representation",
            )
        count = 9 if kind == "WriteReadVar" else 7
        explicit = len(args) == count + 1
        self.communication_modes[kind].add(explicit)
        if explicit:
            index = args.pop(0)
            if not 0 <= index < 32 or index in self.communication_ids[kind]:
                self.error(node, "invalid or duplicate explicit communication index")
            self.communication_ids[kind].add(index)
            self.explicit_communications[node["id"]] = index
        if len(args) != count:
            self.error(node, "invalid communication constructor arguments")
        link = {1: "SL1", 2: "ETH1"}.get(args[0])
        if link is None:
            self.error(node, "unsupported embedded communication link")
        cfg = dict(kind=KINDS[kind], link=link, id=args[1], timeout_100ms=args[2])
        if kind == "WriteReadVar":
            cfg.update(
                first_obj=args[3],
                quantity=args[4],
                index_data=args[5],
                first_read_obj=args[6],
                read_quantity=args[7],
                index_data_in=args[8],
            )
        else:
            cfg.update(
                obj_type=args[3],
                first_obj=args[4],
                quantity=args[5],
                index_data=args[6],
            )
        return ModbusConfig(**cfg)

    def index(self, node, count, owner):
        value = self.const(node)
        if not 0 <= value < count:
            self.error(owner, "channel/address outside 0..%d" % (count - 1))
        return value

    def call(self, node):
        children = node.get("inner", [])
        if not children:
            return "", []
        ref = strip(children[0]).get("referencedDecl", {})
        return self.qualified.get(ref.get("id"), ref.get("name", "")), children[1:]

    def input(self, index):
        if index not in self.inputs:
            self.inputs[index] = f"%I0.{index}"
        value = self.inputs[index]
        if not self.boolean_config.input_image_stable:
            return self.lower.copy(value, "live_input_snapshot")
        return value

    def output(self, index):
        if index not in self.outputs:
            self.outputs[index] = output_address(index)
        return self.outputs[index]

    def array_constant(self, node):
        if strip(node).get("kind") == "CXXBoolLiteralExpr":
            return int(strip(node)["value"])
        try:
            return self.const(node)
        except CompileError:
            return None

    def array_element(self, node, env=None):
        base, subscript = node["inner"]
        base = strip(base)
        ref = base.get("referencedDecl", {}).get("id")
        if base.get("kind") != "DeclRefExpr" or ref not in self.arrays:
            self.error(node, "array access requires a declared fixed-capacity array")
        array = self.arrays[ref]
        index = self.array_constant(subscript)
        if index is not None:
            if not 0 <= index < len(array.elements):
                self.error(
                    node, "array index outside 0..%d" % (len(array.elements) - 1)
                )
            return array.elements[index]
        return array_reference(self, array, subscript, env)

    def packed_reference(self, bank, args, owner, kind, *, write=False):
        first = self.const(args[0])
        count = self.const(args[1])
        if bank == "output" and first >= 0 and count > 0:
            last = first + count - 1
            span = f"packed output span on channels {first}..{last}"
            scalar_api = "plc::output" if write else "plc::output_state"
            if last >= 2 * OUTPUT_BANK_SIZE:
                self.error(owner, f"{span} is outside channels 0..{2 * OUTPUT_BANK_SIZE - 1}")
            if last >= OUTPUT_BANK_SIZE and not self.tm3dq16t:
                self.error(
                    owner,
                    f"{span} requires TM3DQ16T; the selected profile has channels 0..{OUTPUT_BANK_SIZE - 1}",
                )
            if first < OUTPUT_BANK_SIZE <= last:
                self.error(
                    owner,
                    f"{span} crosses %Q0 and %Q1; the compiler supports one bank per packed operation. "
                    f"Use {scalar_api} for individual channels.",
                )
            if first >= OUTPUT_BANK_SIZE:
                address = f"{output_address(first)}:{count}"
                if write and kind == "i16" and address == EXPANSION_PACKED_OUTPUT:
                    return EXPANSION_PACKED_OUTPUT, first, count
                alternative = (
                    f"use {EXPANSION_PACKED_OUTPUT} through plc::write_output_bits_i16 or {scalar_api}"
                    if write else f"use {scalar_api}"
                )
                operation = "write" if write else "read"
                self.error(
                    owner, f"packed {operation} of {address} is unsupported by the compiler; {alternative}"
                )
        prefix = {"m": "M", "input": "I0.", "output": "Q0."}[bank]
        text = f"%{prefix}{first}:{count}"
        try:
            bit_string(text, width=16 if kind == "i16" else 32)
        except CompileError as error:
            self.error(owner, str(error).removeprefix("M200-E: "))
        if bank == "m" and first + count > (self.bit_count or 1024):
            self.error(owner, "bit string outside BitMemory image")
        return text, first, count

    def indexed_reference(self, args, kind, owner):
        if self.word_count is None:
            self.error(owner, "indexed memory requires a global plc::WordMemory image")
        base = self.index(args[0], self.word_count - TYPES[kind][1] + 1, owner)
        index = self.index(args[1], self.word_count, owner)
        offset = Number("i16", "%MW" + str(index))
        if self.word_count < 8000:
            offset = self.lower.copy(offset, "indexed_offset_snapshot")
            low = self.lower.comparison(">=", offset, Number("literal", str(-base)))
            high = self.lower.comparison(
                "<=",
                offset,
                Number("literal", str(self.word_count - TYPES[kind][1] - base)),
            )
            invalid = self.lower.neg(self.lower.binary("&&", low, high))
            self.lower.assign(offset, Number("literal", "-32768"), invalid)
        return Number(kind, "%" + TYPES[kind][0] + str(base) + "[" + offset.code + "]")

    def indexed_bit_reference(self, args, owner):
        if self.bit_count is None or self.word_count is None:
            self.error(
                owner, "raw indexed bits require global BitMemory and WordMemory images"
            )
        base = self.index(args[0], self.bit_count, owner)
        index = self.index(args[1], self.word_count, owner)
        offset = Number("i16", "%MW" + str(index))
        if self.bit_count < 1024:
            offset = self.lower.copy(offset, "indexed_bit_offset_snapshot")
            low = self.lower.comparison(">=", offset, Number("literal", str(-base)))
            high = self.lower.comparison(
                "<", offset, Number("literal", str(self.bit_count - base))
            )
            invalid = self.lower.neg(self.lower.binary("&&", low, high))
            self.lower.assign(offset, Number("literal", "-32768"), invalid)
        return "%M" + str(base) + "[" + offset.code + "]"

    def direct_timer_call(self, node):
        """Only a whole statement/RHS may introduce a stateful timer call.

        This keeps nested Boolean expressions from eagerly executing a timer
        that C++ short-circuit evaluation would have skipped.
        """
        node = strip(node)
        if node.get("kind") != "CXXMemberCallExpr":
            return False
        member = node.get("inner", [{}])[0]
        if member.get("name") not in ("update", "execute"):
            return False
        obj = strip(member.get("inner", [{}])[0])
        ref = obj.get("referencedDecl", {}).get("id")
        return ref in self.instances and self.instances[ref][0] in ("Ton", "Tof", "Pulse")

    def expr(self, node, env=None, side_effect=False):
        env = env or {}
        node = strip(node)
        kind = node.get("kind")
        children = node.get("inner", [])
        if kind == "CXXBoolLiteralExpr":
            return "1" if node["value"] else "0"
        if kind == "IntegerLiteral":
            if "unsigned" in node.get("type", {}).get("qualType", ""):
                self.error(node, "unsigned numeric literals/promotions are unsupported")
            return Number("literal", node["value"])
        if kind == "FloatingLiteral":
            if node["type"]["qualType"] != "float":
                self.error(node, "REAL literals require the f suffix")
            return literal(float(node["value"]), "f32")
        if kind == "DeclRefExpr":
            ref = node["referencedDecl"]["id"]
            if ref in env:
                return env[ref]
            if ref in self.variables:
                return self.variables[ref]
            self.error(node, "unknown or unsupported variable")
        if kind == "ArraySubscriptExpr":
            value = self.array_element(node, env)
            if isinstance(value, Number) and is_indexed(value.code):
                return self.lower.copy(value, "array_indexed_read")
            if isinstance(value, str) and is_bit_indexed(value):
                return self.lower.copy(value, "array_indexed_bit_read")
            return value
        if kind == "UnaryOperator" and node.get("opcode") == "!":
            return self.lower.neg(self.expr(children[0], env))
        if kind == "UnaryOperator" and node.get("opcode") == "-":
            value = self.expr(children[0], env)
            if not isinstance(value, Number) or value.code.startswith("%"):
                self.error(
                    node,
                    "numeric negation requires a literal; use plc::sub_* for variables",
                )
            return (
                Number(value.kind, str(-int(value.code)))
                if value.kind == "literal"
                else literal(-float(value.code), value.kind)
            )
        if kind == "BinaryOperator" and node.get("opcode") in (
            "&&",
            "||",
            "^",
            "==",
            "!=",
            "<",
            ">",
            "<=",
            ">=",
        ):
            a = self.expr(children[0], env)
            if not isinstance(a, Number):
                a = self.lower.copy(boolean(a), "binary_left_snapshot")
            old_guard = self.lower.guard
            conditional_rhs = node["opcode"] in ("&&", "||")
            if conditional_rhs:
                boolean(a)
                rhs_guard = a if node["opcode"] == "&&" else self.lower.neg(a)
                self.lower.guard = (
                    rhs_guard
                    if old_guard is None
                    else self.lower.binary("&&", old_guard, rhs_guard)
                )
            if conditional_rhs:
                self.boolean_stack_conditional_depth += 1
            try:
                b = self.expr(children[1], env)
            finally:
                if conditional_rhs:
                    self.boolean_stack_conditional_depth -= 1
                self.lower.guard = old_guard
            if isinstance(a, Number) or isinstance(b, Number):
                if node["opcode"] not in ("==", "!=", "<", ">", "<=", ">="):
                    self.error(
                        node, "numeric operators require explicit plc::* intrinsics"
                    )
                return self.lower.comparison(node["opcode"], a, b)
            return self.lower.binary(node["opcode"], a, b)
        if kind == "CallExpr":
            name, args = self.call(node)
            key = name.removeprefix("plc::")
            if name == "plc::read_bit":
                return boolean_frontend.read(self, args, node)
            if name in EXPRESSION_API:
                if self.active:
                    self.error(
                        node,
                        "stateful expression edge calls are not allowed inside pure helpers",
                    )
                op = EXPRESSION_API[name] + str(self.index(args[0], 255, node))
                if op in self.expression_uses:
                    self.error(
                        node,
                        "duplicate static expression edge instruction identity: " + op,
                    )
                self.expression_uses.add(op)
                signal = boolean(self.expr(args[1], env))
                return self.lower.expression_edge(op, signal, self.lower.guard)
            if key in EDGE_API and name == "plc::" + key:
                bank, edge = EDGE_API[key]
                index = self.index(
                    args[0], 24 if bank == "input" else self.bit_count or 1024, node
                )
                out = self.lower.bit("native_edge_snapshot")
                self.lower.rung(
                    ("LDR " if edge == "rising" else "LDF ")
                    + ("%I0." if bank == "input" else "%M")
                    + str(index),
                    "ST " + out,
                )
                return out
            if key == "read_word_bit":
                index = self.index(args[0], self.word_count or 8000, node)
                bit = self.index(args[1], 16, node)
                word_bit = f"%MW{index}:X{bit}"
                if self.lower.guard is None:
                    return word_bit
                # Negation, helper arguments and other consumers may load
                # this value eagerly. Observe the word bit only on its path.
                snapshot = self.lower.bit("guarded_word_bit")
                self.lower.rung("LD " + self.lower.guard, "AND " + word_bit, "ST " + snapshot)
                return snapshot
            if key in PACK_READS:
                bank, typ = PACK_READS[key]
                text, start, count = self.packed_reference(bank, args, node, typ)
                if bank == "output":
                    for i in range(count):
                        self.output(start + i)
                    return self.lower.copy(Number(typ, text), "output_bits_snapshot")
                return self.lower.copy(Number(typ, text), "packed_bits_read")
            if key in INDEXED_READS:
                return self.indexed_reference(args, INDEXED_READS[key], node)
            if name == "plc::read_m_indexed":
                return self.lower.copy(
                    self.indexed_bit_reference(args, node), "indexed_bit_read"
                )
            if key in CONSTANT_READS or key in {fn + "_indexed" for fn in CONSTANT_READS}:
                indexed = key.endswith("_indexed")
                typ = CONSTANT_READS[key.removesuffix("_indexed")]
                i = self.index(args[0], (self.constant_count or 512) - TYPES[typ][1] + 1, node)
                code = "%K" + {"i16":"W", "i32":"D", "f32":"F"}[typ] + str(i)
                if indexed:
                    j = self.index(args[1], self.word_count or 8000, node)
                    return self.lower.copy(Number(typ, code + "[%MW" + str(j) + "]"), "constant_indexed_snapshot")
                return Number(typ, code)
            if name in ("plc::read_system_word", "plc::floating_status"):
                i = self.const(args[0]) if args else 17
                from .rtc import numeric_reference as rtc_word
                if not system_word("%SW" + str(i)) and rtc_word("%SW" + str(i)) is None:
                    self.error(node, "unsupported system-word provider: " + str(i))
                return Number("i16", "%SW" + str(i))
            if key == "absolute_counter_100ms":
                # Native counter uses radix32768, not ordinary binary packing.
                # high/low/high retry preserves coherence across counter carry.
                if self.active:
                    self.error(node, "absolute counter snapshot is not a pure helper")
                high = self.lower.word("i16", "absolute_high")
                low = self.lower.word("i16", "absolute_low")
                verify = self.lower.word("i16", "absolute_verify")
                start = self.lower.new_label()
                self.lower.label(start)
                self.lower.assign(high, Number("i16", "%SW19"))
                self.lower.assign(low, Number("i16", "%SW18"))
                self.lower.assign(verify, Number("i16", "%SW19"))
                equal = self.lower.comparison("==", high, verify)
                self.lower.jump(start, equal, negate=True)
                hi32 = self.lower.numeric("int_to_dint", [high])
                negative = self.lower.comparison("<", high, literal(0, "i16"))
                unsigned_hi = self.lower.numeric("add_i32", [hi32, literal(65536, "i32")])
                self.lower.assign(hi32, unsigned_hi, negative)
                shifted = self.lower.numeric("mul_i32", [hi32, literal(32768, "i32")])
                lo32 = self.lower.numeric("int_to_dint", [low])
                return self.lower.numeric("add_i32", [shifted, lo32])
            if key in READS:
                typ = READS[key]
                index = self.index(args[0], 8000 - TYPES[typ][1] + 1, node)
                return Number(typ, "%" + TYPES[typ][0] + str(index))
            if key in OPS and name == "plc::" + key:
                typ, argtypes, _, _ = OPS[key]
                values = []
                for arg, argkind in zip(args, argtypes):
                    if argkind == "shift":
                        n = self.const(arg)
                        if not 1 <= n <= (16 if typ == "i16" else 32):
                            self.error(node, "shift count outside operand width")
                        values.append(n)
                    else:
                        values.append(expect(self.expr(arg, env), argkind))
                return self.lower.numeric(key, values)
            if name == "plc::input":
                return self.input(self.index(args[0], 24, node))
            if name == "plc::output_state":
                return self.output(self.index(args[0], self.lower.program.output_count, node))
            if name == "plc::read_m":
                return "%M" + str(self.index(args[0], 1024, node))
            if name == "plc::system":
                a = "%S" + str(self.const(args[0]))
                address(a)
                return a
            if name == "plc::clock_ms":
                periods = {10: 4, 100: 5, 1000: 6, 60000: 7}
                value = self.const(args[0])
                if value not in periods:
                    self.error(node, "clock period must be 10, 100, 1000 or 60000 ms")
                return "%S" + str(periods[value])
            ref = strip(children[0]).get("referencedDecl", {}).get("id")
            if ref in self.functions:
                f = self.functions[ref]
                if ref in self.active:
                    self.error(node, "recursive calls are unsupported")
                params = [c for c in f.get("inner", []) if c["kind"] == "ParmVarDecl"]
                body = next(
                    (c for c in f.get("inner", []) if c["kind"] == "CompoundStmt"), None
                )
                if (
                    f["type"]["qualType"].split("(")[0].strip() != "bool"
                    or body is None
                    or len(body.get("inner", [])) != 1
                    or body["inner"][0]["kind"] != "ReturnStmt"
                ):
                    self.error(f, "helpers must return one pure boolean expression")
                if any(p["type"]["qualType"] != "bool" for p in params):
                    self.error(f, "helper parameters must be bool")
                values = [self.lower.copy(self.expr(a, env)) for a in args]
                self.active.append(ref)
                result = self.expr(
                    body["inner"][0]["inner"][0],
                    dict(zip([p["id"] for p in params], values)),
                )
                self.active.pop()
                return result
            self.error(node, "unsupported call: " + name)
        if kind == "CXXMemberCallExpr":
            handled, value = boolean_frontend.member(self, node, env)
            if handled:
                return value
            member = children[0]
            obj = strip(member.get("inner", [{}])[0])
            ref = obj.get("referencedDecl", {}).get("id")
            if ref in self.instances and self.instances[ref][0] == "Subroutine":
                if member.get("name") != "call" or len(children) != 2:
                    self.error(node, "unsupported Subroutine method")
                if self.in_subroutine is not None or self.active:
                    self.error(
                        node, "native SR nesting is prohibited by the controller profile"
                    )
                signal = boolean(self.expr(children[1], env))
                if self.lower.guard is not None:
                    signal = self.lower.binary("&&", self.lower.guard, signal)
                self.lower.rung("LD " + signal, "SR" + str(self.instances[ref][1]))
                return None
            if ref in self.instances and self.instances[ref][0] in ("Rtc", "Schedule"):
                from .rtc_frontend import member as calendar_member
                kind, index = self.instances[ref]
                return calendar_member(self, node, kind, index, member.get("name"), children[1:], env)
            if ref in self.instances and self.instances[ref][0] in SEQUENCE_CLASSES:
                return sequence_expression(self, node, ref, member, children[1:], env)
            if ref in self.instances and self.instances[ref][0] in ("Fifo", "Lifo"):
                index = self.instances[ref][1]
                method = member.get("name")
                args = children[1:]
                if method in ("set_input", "set_output", "update"):
                    if self.active:
                        self.error(
                            node,
                            "stateful Register calls are not allowed inside pure helpers",
                        )
                    if method != "update":
                        field = "I" if method == "set_input" else "O"
                        value = expect(self.expr(args[0], env), "i16")
                        self.lower.assign(
                            Number("i16", f"%R{index}.{field}"), value, self.lower.guard
                        )
                    else:
                        signals = []
                        for argument in args:
                            signal = boolean(self.expr(argument, env))
                            # The isolated MAST input image cannot change while
                            # evaluating this call. Native Register pins accept
                            # it directly; all mutable expressions stay captured.
                            signals.append(
                                signal
                                if re.fullmatch(r"%I0\.[0-9]+", signal)
                                else self.lower.copy(signal, "register_argument")
                            )
                        end = None
                        if self.lower.guard is not None:
                            end = self.lower.new_label()
                            self.lower.jump(end, self.lower.guard, negate=True)
                        self.lower.rung(
                            f"BLK %R{index}",
                            "LD " + signals[0],
                            "R",
                            "LD " + signals[1],
                            "I",
                            "LD " + signals[2],
                            "O",
                            "END_BLK",
                        )
                        if end is not None:
                            self.lower.label(end)
                    return None
                fields = {name: field for field, name in REGISTER_GETTERS.items()}
                if method in fields:
                    field = fields[method]
                    value = f"%R{index}.{field}"
                    return self.lower.copy(
                        Number("i16", value) if field in ("I", "O") else value,
                        "register_property",
                    )
                self.error(node, "unsupported Register method: " + str(method))
            if ref in self.instances and self.instances[ref][0] == "Counter":
                index = self.instances[ref][1]
                method = member.get("name")
                args = children[1:]
                if method in (*COUNTER_METHODS, "update", "set_preset"):
                    if self.active:
                        self.error(
                            node,
                            "stateful counter calls are not allowed inside pure helpers",
                        )
                    if method == "set_preset":
                        value = expect(self.expr(args[0], env), "i16")
                        if not value.code.startswith("%"):
                            counter_preset(int(value.code))
                        self.lower.assign(
                            Number("i16", f"%C{index}.P"), value, self.lower.guard
                        )
                        return None
                    signals = [
                        self.lower.copy(boolean(self.expr(a, env)), "counter_argument")
                        for a in args
                    ]
                    pins = (
                        ("R", "S", "CU", "CD")
                        if method == "update"
                        else (COUNTER_METHODS[method],)
                    )
                    for pin, signal in zip(pins, signals):
                        self.lower.counter_action(index, pin, signal, self.lower.guard)
                    if method != "update":
                        return None
                    return self.lower.copy(f"%C{index}.D", "counter_result")
                fields = {v: k for k, v in COUNTER_GETTERS.items()}
                if method in fields:
                    field = fields[method]
                    value = f"%C{index}.{field}"
                    return self.lower.copy(
                        Number("i16", value) if field in ("P", "V") else value,
                        "counter_property",
                    )
                self.error(node, "unsupported counter method: " + str(method))
            if ref in self.instances and self.instances[ref][0] in (
                "Ton",
                "Tof",
                "Pulse",
            ):
                _, (index, config) = self.instances[ref]
                method = member.get("name")
                if method in ("update", "execute"):
                    if self.active:
                        self.error(node, "timer calls are not allowed inside pure helpers")
                    if not side_effect:
                        self.error(node, "timer update requires a standalone statement, initializer or assignment")
                    self.calls.add(ref)
                    guard = self.lower.guard
                    end = self.lower.new_label() if guard is not None else None
                    if end is not None:
                        # A skipped call must not update IN or evaluate its input.
                        self.lower.jump(end, guard, negate=True)
                    signal = self.lower.copy(boolean(self.expr(children[1], env)))
                    value = self.lower.timer(index, config, signal, capture=method == "update")
                    if end is not None:
                        self.lower.label(end)
                    return value
                if method in ("preset", "value", "done", "set_preset"):
                    self.lower.program.timers[index] = config
                    if method == "set_preset":
                        value = expect(self.expr(children[1], env), "i16")
                        if not value.code.startswith("%"):
                            preset_value(int(value.code))
                        self.lower.assign(
                            Number("i16", f"%TM{index}.P"), value, self.lower.guard
                        )
                        return None
                    value = (
                        f"%TM{index}."
                        + {"preset": "P", "value": "V", "done": "Q"}[method]
                    )
                    return self.lower.copy(
                        value if method == "done" else Number("i16", value),
                        "timer_property",
                    )
            if ref in self.instances and self.instances[ref][0] in KINDS:
                typ, (key, cfg) = self.instances[ref]
                name = member.get("name")
                if name in ("property", "set_property"):
                    suffix = property_field(cfg.kind, self.const(children[1]))
                    self.comm_observed.add(ref)
                    target = Number("i16", key + "." + suffix)
                    if name == "property":
                        return target
                    if (suffix in BUFFER_FIELDS or suffix in {"QUANTITY", "WRITEQUANTITY", "READQUANTITY", "OBJTYPE"}) and self.word_count != 8000:
                        self.error(node, "dynamic communication buffer/quantity requires explicit plc::WordMemory{8000}; bounded range inference remains pending")
                    self.lower.assign(target, expect(self.expr(children[2], env), "i16"), self.lower.guard)
                    return "0"
                if name != "update":
                    self.comm_observed.add(ref)
                    suffix = {v: k for k, v in BOOL_FIELDS.items()}.get(name)
                    if suffix:
                        return key + "." + suffix
                    suffix = {v[1]: k for k, v in NUM_FIELDS.items()}.get(name)
                    if suffix:
                        return Number(NUM_FIELDS[suffix][0], key + "." + suffix)
                    self.error(node, "unsupported communication status getter")
                if not side_effect:
                    self.error(
                        node, "communication update must be unconditional once per scan"
                    )
                if ref in self.calls:
                    self.error(node, "instance updated more than once per scan")
                self.calls.add(ref)
                execute = self.lower.copy(boolean(self.expr(children[1], env)))
                abort = boolean(self.expr(children[2], env))
                self.lower.program.communications[key] = cfg
                if abort == "0":
                    self.lower.rung("BLK " + key, "LD " + execute, "EXECUTE", "END_BLK")
                else:
                    abort = self.lower.copy(abort)
                    self.lower.rung(
                        "BLK " + key,
                        "LD " + execute,
                        "EXECUTE",
                        "LD " + abort,
                        "ABORT",
                        "END_BLK",
                    )
                return key + ".DONE"
            if not side_effect:
                self.error(
                    node,
                    "stateful update must be an unconditional standalone initializer or assignment",
                )
            member = children[0]
            obj = strip(member["inner"][0])
            ref = obj.get("referencedDecl", {}).get("id")
            if member.get("name") != "update" or ref not in self.instances:
                self.error(node, "unsupported member call")
            if ref in self.calls:
                self.error(node, "instance updated more than once per scan")
            self.calls.add(ref)
            typ, data = self.instances[ref]
            signal = self.lower.copy(boolean(self.expr(children[1], env)))
            if typ in ("Ton", "Tof", "Pulse"):
                index, config = data
                return self.lower.timer(index, config, signal)
            if typ == "Clock":
                on_index, on_config, off_index, off_config, phase = data
                on = self.lower.timer(
                    on_index,
                    on_config,
                    self.lower.binary("&&", signal, self.lower.neg(phase)),
                )
                off = self.lower.timer(
                    off_index, off_config, self.lower.binary("&&", signal, phase)
                )
                self.lower.assign(phase, "1", self.lower.binary("&&", signal, on))
                self.lower.assign(
                    phase,
                    "0",
                    self.lower.binary(
                        "&&", signal, self.lower.binary("&&", off, self.lower.neg(on))
                    ),
                )
                self.lower.assign(phase, "0", self.lower.neg(signal))
                return phase
            old = data
            out = (
                self.lower.binary("&&", signal, self.lower.neg(old))
                if typ == "RisingEdge"
                else self.lower.binary("&&", self.lower.neg(signal), old)
            )
            self.lower.assign(old, signal)
            return out
        self.error(node, "unsupported expression: " + str(kind))

    def run_initializer(self, node, target, value, *, kind="variable"):
        self.init.append((target, value))
        if not node["type"]["qualType"].startswith("const "):
            self.source_run_objects[node["name"]] = kind

    def declaration(self, node, guard=None, global_scope=False):
        if node.get("kind") != "VarDecl":
            self.error(node, "unsupported declaration")
        if node["type"]["qualType"] == "plc::NativeOutputImage":
            if not global_scope or node.get("storageClass") == "extern":
                self.error(node, "NativeOutputImage must be defined at global scope")
            if self.native_output_image:
                self.error(node, "only one NativeOutputImage may be defined")
            initializer = node.get("inner", [])
            if len(initializer) > 1 or any(
                child["kind"] not in ("InitListExpr", "CXXConstructExpr") or child.get("inner")
                for child in initializer
            ):
                self.error(node, "NativeOutputImage only supports an empty initializer")
            self.native_output_image = True
            return
        if boolean_frontend.declaration(self, node, guard, global_scope):
            return
        if node["type"]["qualType"] in ("plc::WordMemory", "plc::BitMemory", "plc::ConstantMemory"):
            if not global_scope:
                self.error(node, "memory image must be a global declaration")
            return
        array = re.fullmatch(
            r"(?:const )?(bool|plc::i16|plc::i32|plc::f32)\s*\[([0-9]+)\]",
            node["type"]["qualType"],
        )
        if array:
            self.array_declaration(
                node, array.group(1), int(array.group(2)), guard, global_scope
            )
            return
        typ = (
            node["type"]
            .get("desugaredQualType", node["type"]["qualType"])
            .replace("struct ", "")
        )
        numeric_kind = {"plc::i16": "i16", "plc::i32": "i32", "plc::f32": "f32"}.get(
            node["type"]["qualType"].removeprefix("const ")
        )
        if numeric_kind:
            if node.get("storageClass") == "static" and not global_scope:
                self.error(node, "local static variables are unsupported")
            initial = node.get("inner", [])
            if len(initial) != 1:
                self.error(node, "numeric variables require one initializer")
            value = expect(self.expr(initial[0]), numeric_kind)
            target = self.lower.word(
                numeric_kind, node["name"], persistent=global_scope
            )
            self.variables[node["id"]] = target
            if global_scope:
                if value.code.startswith("%"):
                    self.error(node, "global numeric initializer must be a literal")
                self.run_initializer(node, target, value)
            else:
                self.lower.assign(target, value, guard)
            return
        if typ.startswith("plc::"):
            if not global_scope:
                self.error(node, "stateful instances must be global")
            kind = typ[5:]
            if kind in CONSTANT_CLASSES:
                ctor = next((x for x in node.get("inner", []) if x.get("kind") == "CXXConstructExpr"), None)
                args = ctor.get("inner", []) if ctor is not None else []
                if len(args) != 2:
                    self.error(node, "scalar constant requires index and literal value")
                typ = CONSTANT_CLASSES[kind]
                index = self.index(args[0], (self.constant_count or 512) - TYPES[typ][1] + 1, node)
                value = expect(self.expr(args[1]), typ)
                if value.code.startswith("%"):
                    self.error(node, "scalar constant initializer must be a typed literal")
                put_constant(self.lower.program.constants, index, typ, float(value.code) if typ == "f32" else int(value.code))
                self.lower.program.symbols["%K" + {"i16":"W", "i32":"D", "f32":"F"}[typ] + str(index)] = node["name"]
                return
            if kind == "Subroutine":
                if node["id"] not in self.subroutine_specs:
                    self.error(node, "Subroutine descriptors must be global")
                self.instances[node["id"]] = (
                    kind,
                    self.subroutine_specs[node["id"]][0],
                )
                return
            if kind in KINDS:
                cfg = self.communication_specs[node["id"]]
                index = self.explicit_communications.get(
                    node["id"], self.next_communication[kind]
                )
                if index >= 32:
                    self.error(node, "native communication instance capacity exceeded")
                self.next_communication[kind] += 1
                self.instances[node["id"]] = (kind, ("%" + cfg.kind + str(index), cfg))
                return
            if kind in SEQUENCE_CLASSES:
                sequence_declare(self, node, kind)
                return
            if kind not in (
                "Ton",
                "Tof",
                "Pulse",
                "Clock",
                "RisingEdge",
                "FallingEdge",
                "Counter",
                "Fifo",
                "Lifo",
                "Rtc",
                "Schedule",
            ):
                self.error(node, "unsupported library instance")
            ctor = next(
                (x for x in node.get("inner", []) if x["kind"] == "CXXConstructExpr"),
                None,
            )
            if ctor is None:
                self.error(node, "missing constructor")
            if kind in ("Rtc", "Schedule"):
                from .rtc_frontend import declare as declare_calendar
                declare_calendar(self, node, ctor, kind)
                return
            if kind in ("Fifo", "Lifo"):
                args = ctor.get("inner", [])
                if len(args) != 1:
                    self.error(node, "Register requires one explicit native index")
                index = self.const(args[0])
                if (
                    type(index) is not int
                    or not 0 <= index < 4
                    or index in self.lower.program.registers
                ):
                    self.error(node, "invalid or duplicate native Register index")
                self.lower.program.registers[index] = RegisterConfig(kind)
                self.instances[node["id"]] = (kind, index)
                return
            if kind == "Counter":
                args = ctor.get("inner", [])
                if len(args) != 2:
                    self.error(node, "Counter requires explicit index and preset")
                index, preset = (self.const(a) for a in args)
                if (
                    type(index) is not int
                    or not 0 <= index < 255
                    or index in self.lower.program.counters
                ):
                    self.error(node, "invalid or duplicate native counter index")
                self.lower.program.counters[index] = Counter(counter_preset(preset))
                self.instances[node["id"]] = (kind, index)
                return
            if kind in ("Ton", "Tof", "Pulse", "Clock"):
                args = ctor.get("inner", [])
                timer_kind = {
                    "Ton": "TON",
                    "Tof": "TOF",
                    "Pulse": "TP",
                    "Clock": "TON",
                }[kind]
                index = self.next_timer if len(args) == 1 else self.const(args[0])
                if index not in range(255):
                    self.error(node, "invalid timer index")
                indices = set(range(index, index + (2 if kind == "Clock" else 1)))
                if indices & self.timer_indices:
                    self.error(node, "duplicate native timer index")
                self.timer_indices.update(indices)
                self.next_timer = max(self.next_timer, max(indices) + 1)
                if len(args) in (3, 5) and kind != "Clock":
                    base = self.const(args[1])
                    ticks = preset_value(self.const(args[2]))
                    if base not in (1, 10, 100, 1000, 60000) or (
                        base == 1 and index >= 6
                    ):
                        self.error(node, "invalid timer time base")
                    duration = base * ticks
                    flags = []
                    for argument in args[3:]:
                        argument = strip(argument)
                        if argument.get("kind") != "CXXBoolLiteralExpr":
                            self.error(
                                argument, "timer modes require literal bool flags"
                            )
                        flags.append(argument["value"])
                    retentive, dynamic = flags or (False, False)
                    if kind == "Pulse" and retentive:
                        self.error(
                            node,
                            "retentive TP is unsupported in the Basic timer profile",
                        )
                    config = Timer(timer_kind, duration, base, retentive, dynamic)
                elif len(args) == 1:
                    duration = self.const(args[0])
                    config = timer_config(timer_kind, duration, index)
                else:
                    self.error(node, "unsupported timer constructor")
                if kind == "Clock":
                    if duration == 0:
                        self.error(node, "Clock half-period must be positive")
                    second = timer_config("TON", duration, index + 1)
                    phase = self.lower.bit(node["name"] + "_phase", persistent=True)
                    self.run_initializer(node, phase, "0", kind="clock_phase")
                    self.instances[node["id"]] = (
                        kind,
                        (index, config, index + 1, second, phase),
                    )
                else:
                    self.instances[node["id"]] = (kind, (index, config))
            else:
                old = self.lower.bit(node["name"] + "_previous", persistent=True)
                self.instances[node["id"]] = (kind, old)
                self.run_initializer(node, old, "0", kind="edge_history")
            return
        if typ not in ("bool", "const bool"):
            self.error(node, "only bool variables are supported in this prototype")
        if node.get("storageClass") == "static" and not global_scope:
            self.error(node, "local static variables are unsupported")
        initial = [x for x in node.get("inner", []) if x.get("kind") != "AnnotateAttr"]
        if len(initial) != 1:
            self.error(node, "bool variables must have an initializer")
        target = self.lower.bit(node["name"], persistent=global_scope)
        self.variables[node["id"]] = target
        if global_scope:
            value = strip(initial[0])
            if value.get("kind") != "CXXBoolLiteralExpr":
                self.error(node, "global bool initializers must be true or false")
            self.run_initializer(node, target, "1" if value["value"] else "0")
        else:
            self.lower.assign(
                target, self.expr(initial[0], side_effect=guard is None or self.direct_timer_call(initial[0])), guard
            )

    def array_declaration(self, node, typ, count, guard, global_scope):
        if node.get("storageClass") == "extern":
            self.error(node, "extern array declarations are not implemented")
        if node.get("storageClass") == "static" and not global_scope:
            self.error(node, "local static arrays are not implemented")
        kind = typ.removeprefix("plc::")
        capacity = 1024 if kind == "bool" else 8000 // TYPES[kind][1]
        if not 1 <= count <= capacity:
            self.error(node, "array capacity exceeds target memory")
        initial = node.get("inner", [])
        if len(initial) > 1 or (initial and initial[0].get("kind") != "InitListExpr"):
            self.error(node, "array requires a brace initializer")
        if not initial and not global_scope:
            self.error(node, "local arrays require initialization before use")
        values = []
        if initial:
            init = initial[0]
            values = init.get("inner", [])
            if "array_filler" in init:
                filler, *values = init["array_filler"]
                if filler.get("kind") != "ImplicitValueInitExpr":
                    self.error(init, "unknown array initialization filler")
        if len(values) > count:
            self.error(node, "too many array initializers")
        elements = (
            self.lower.array(kind, count, node["name"], persistent=global_scope)
            if node["id"] in self.dynamic_arrays
            else [
                self.lower.bit(f"{node['name']}_{i}", persistent=global_scope)
                if kind == "bool"
                else self.lower.word(
                    kind, f"{node['name']}_{i}", persistent=global_scope
                )
                for i in range(count)
            ]
        )
        self.arrays[node["id"]] = Array(
            kind, elements, node["id"] in self.dynamic_arrays
        )
        for i, target in enumerate(elements):
            value = (
                self.expr(values[i])
                if i < len(values)
                else ("0" if kind == "bool" else literal(0, kind))
            )
            value = boolean(value) if kind == "bool" else expect(value, kind)
            if global_scope:
                code = value.code if isinstance(value, Number) else value
                if code.startswith("%"):
                    self.error(node, "global array initializers must be literals")
                self.run_initializer(node, target, value)
            else:
                self.lower.assign(target, value, guard)

    def statement(self, node, guard=None):
        stacks_before = boolean_frontend.open_stacks(self)
        if node["kind"] in ("BreakStmt", "ContinueStmt", "ReturnStmt", "GotoStmt", "LabelStmt") and stacks_before:
            self.error(node, "BooleanStack must be balanced before a control transfer/label")
        old = self.lower.origin
        old_guard = self.lower.guard
        self.lower.origin = self.location(node)
        self.lower.guard = guard
        try:
            self._statement(node, guard)
            if node["kind"] in ("WhileStmt", "ForStmt", "DoStmt") and boolean_frontend.open_stacks(self) != stacks_before:
                self.error(node, "BooleanStack must be balanced within each branch/loop context")
        finally:
            self.lower.origin = old
            self.lower.guard = old_guard

    def _statement(self, node, guard=None):
        kind = node["kind"]
        children = node.get("inner", [])
        if kind == "CompoundStmt":
            for c in children:
                self.statement(c, guard)
        elif kind == "DeclStmt":
            for c in children:
                self.declaration(c, guard)
        elif kind == "IfStmt":
            if node.get("hasInit") or node.get("hasVar") or len(children) not in (2, 3):
                self.error(node, "unsupported if initializer")
            if any(n.get("kind") == "LabelStmt" for n in walk(node)):
                self.branch_with_labels(node, guard)
                return
            cond = self.lower.copy(boolean(self.expr(children[0])), "branch_condition")
            # A condition may consume an unconditional stack value. Each arm
            # must balance against the state after evaluating that condition.
            branch_stacks = boolean_frontend.open_stacks(self)
            yes = cond if guard is None else self.lower.binary("&&", guard, cond)
            self.statement(children[1], yes)
            boolean_frontend.require_stacks(self, branch_stacks, children[1])
            if len(children) == 3:
                no = self.lower.neg(cond)
                no = no if guard is None else self.lower.binary("&&", guard, no)
                self.statement(children[2], no)
                boolean_frontend.require_stacks(self, branch_stacks, children[2])
        elif kind in ("WhileStmt", "ForStmt", "DoStmt"):
            self.loop(node, guard)
        elif kind in ("BreakStmt", "ContinueStmt"):
            if not self.loops:
                self.error(node, "break/continue requires an enclosing loop")
            self.lower.jump(self.loops[-1][kind], guard if guard is not None else "1")
        elif kind == "ReturnStmt":
            if children:
                self.error(
                    node,
                    "scan() supports only a bare return; split void expressions into a statement",
                )
            if self.in_subroutine is not None:
                self.lower.rung("END") if guard is None else self.lower.rung(
                    "LD " + guard, "ENDC"
                )
                return
            if self.scan_exit is None:
                if self.lower.next_label >= 64:
                    self.error(
                        node,
                        "scan exit needs a spare native label; compiler overhead limitation",
                    )
                self.scan_exit = self.lower.new_label()
            self.lower.jump(self.scan_exit, guard if guard is not None else "1")
        elif kind == "LabelStmt":
            self.lower.label(self.source_labels[node["declId"]])
            self.statement(children[0], guard)
        elif kind == "GotoStmt":
            label = self.source_labels.get(node.get("targetLabelDeclId"))
            if label is None:
                self.error(node, "goto target is outside scan()")
            self.lower.jump(label, guard if guard is not None else "1")
        elif kind == "BinaryOperator" and node.get("opcode") == "=":
            lhs = strip(children[0])
            ref = lhs.get("referencedDecl", {}).get("id")
            value = self.expr(children[1], side_effect=guard is None or self.direct_timer_call(children[1]))
            if lhs["kind"] == "ArraySubscriptExpr":
                if (isinstance(value, Number) and value.code.startswith("%")) or (
                    isinstance(value, str) and value not in ("0", "1")
                ):
                    value = self.lower.copy(value, "array_assignment_rhs")
                target = self.array_element(lhs)
            elif lhs["kind"] == "DeclRefExpr" and ref in self.variables:
                target = self.variables[ref]
            else:
                self.error(node, "unsupported assignment target")
            self.lower.assign(
                target,
                value,
                guard,
            )
        elif kind == "CallExpr":
            name, args = self.call(node)
            key = name.removeprefix("plc::")
            if name in ("plc::write_bit", "plc::set_bit", "plc::reset_bit"):
                boolean_frontend.write(self, name, args, node, guard)
                return
            if name in EXPRESSION_API:
                self.expr(node)
                return
            if name in ("plc::write_system_word", "plc::clear_floating_status"):
                i = self.const(args[0]) if args else 17
                target = "%SW" + str(i)
                from .rtc import numeric_reference as rtc_word
                if not system_word(target, True) and rtc_word(target, True) is None:
                    self.error(node, "unsupported or read-only system-word provider: " + str(i))
                value = expect(self.expr(args[1]), "i16") if args else literal(0, "i16")
                self.lower.assign(Number("i16", target), value, guard)
                return
            if key in ("copy_word", "copy_dword", "copy_real"):
                typ = {"copy_word": "i16", "copy_dword": "i32", "copy_real": "f32"}[key]
                bound = 8000 - TYPES[typ][1] + 1
                dest, source = (self.index(arg, bound, node) for arg in args)
                self.lower.assign(Number(typ, "%" + TYPES[typ][0] + str(dest)),
                                  Number(typ, "%" + TYPES[typ][0] + str(source)), guard)
                return
            if key in DIRECT_UNARY:
                intrinsic, typ = DIRECT_UNARY[key]
                i = self.index(args[0], 8000 - TYPES[typ][1] + 1, node)
                self.lower.rung("LD " + (guard if guard is not None else "1"),
                                "[" + OPS[intrinsic][2] + " %" + TYPES[typ][0] + str(i) + "]")
                return
            if key in DIRECT_RECOVERY:
                intrinsic, typ = DIRECT_RECOVERY[key]
                i = self.index(args[0], 8000 - TYPES[typ][1] + 1, node)
                values = [expect(self.expr(arg), typ) for arg in args[1:]]
                # Numeric lowering and final assignment retain the same guard.
                self.lower.numeric(intrinsic, values, target=Number(typ, "%" + TYPES[typ][0] + str(i)))
                return
            if key == "rtc_snapshot":
                base = self.index(args[0], (self.word_count or 8000) - 4, node)
                # Five scalar native reads; no unsupported multiword atomicity claim.
                for offset in range(5):
                    self.lower.assign(Number("i16", f"%MW{base + offset}"), Number("i16", f"%SW{49 + offset}"), guard)
                return
            if key == "write_system":
                from .rtc import WRITE_BITS
                index = self.const(args[0])
                if type(index) is not int or index not in WRITE_BITS:
                    self.error(node, "RTC/system bit is unsupported or read-only")
                value = boolean(self.expr(args[1]))
                if value in ("0", "1"):
                    self.lower.rung("LD " + (guard if guard is not None else "1"), ("S" if value == "1" else "R") + f" %S{index}")
                else:
                    self.lower.assign(f"%S{index}", value, guard)
                return
            if key == "write_word_bit":
                index = self.index(args[0], self.word_count or 8000, node)
                bit = self.index(args[1], 16, node)
                self.lower.assign(
                    f"%MW{index}:X{bit}", boolean(self.expr(args[2])), guard
                )
                return
            if key in PACK_WRITES:
                bank, typ = PACK_WRITES[key]
                text, start, count = self.packed_reference(bank, args, node, typ, write=True)
                value = expect(self.expr(args[2]), typ)
                carrier = typ
                # Literals are immutable and need no snapshot cell. Keep the
                # capture for memory/resource operands and overlapping views.
                if value.code.startswith("%"):
                    value = self.lower.copy(value, "packed_assignment_snapshot")
                else:
                    # Native text infers literal carriers from the bit span.
                    # Keep the low bits while avoiding an i32 literal being
                    # rejected as an out-of-range i16 in a narrow destination.
                    carrier = "i16" if count <= 16 else "i32"
                    width = 16 if carrier == "i16" else 32
                    raw = int(value.code) & ((1 << width) - 1)
                    signed = raw - (1 << width) if raw >= (1 << (width - 1)) else raw
                    value = literal(signed, carrier)
                if bank == "output":
                    for i in range(count):
                        self.output(start + i)
                self.lower.assign(Number(carrier, text), value, guard)
                return
            if key == "copy_m_bits":
                text, _, count = self.packed_reference(
                    "m", args[:1] + args[2:3], node, "i32"
                )
                source, _, _ = self.packed_reference("m", args[1:3], node, "i32")
                typ = "i16" if count <= 16 else "i32"
                value = self.lower.copy(Number(typ, source), "bit_copy_snapshot")
                self.lower.assign(Number(typ, text), value, guard)
                return
            if name in (
                "plc::clear_index_error",
                "plc::clear_arithmetic_error",
                "plc::clear_shift_carry",
            ):
                target = {
                    "plc::clear_index_error": 20,
                    "plc::clear_arithmetic_error": 18,
                    "plc::clear_shift_carry": 17,
                }[name]
                self.lower.rung(
                    "LD " + (guard if guard is not None else "1"), "R %S" + str(target)
                )
                return
            if name == "plc::write_m_indexed":
                value = boolean(self.expr(args[2]))
                if value not in ("0", "1"):
                    value = self.lower.copy(value, "indexed_bit_assignment_rhs")
                target = self.indexed_bit_reference(args, node)
                self.lower.assign(target, value, guard)
                return
            if key in INDEXED_WRITES:
                value = self.expr(args[2])
                if isinstance(value, Number) and is_indexed(value.code):
                    value = self.lower.copy(value, "indexed_assignment_rhs")
                target = self.indexed_reference(args, INDEXED_WRITES[key], node)
                self.lower.assign(target, value, guard)
                return
            if name == "plc::output":
                target = self.output(self.index(args[0], self.lower.program.output_count, node))
            elif name == "plc::write_m":
                target = "%M" + str(self.index(args[0], 1024, node))
            elif name.removeprefix("plc::") in WRITES:
                typ = WRITES[name.removeprefix("plc::")]
                index = self.index(args[0], 8000 - TYPES[typ][1] + 1, node)
                target = Number(typ, "%" + TYPES[typ][0] + str(index))
            else:
                self.error(node, "only output/write_m calls may be used as statements")
            self.lower.assign(target, self.expr(args[1]), guard)
        elif kind == "CXXMemberCallExpr":
            self.expr(node, side_effect=guard is None or self.direct_timer_call(node))
        elif kind == "NullStmt":
            pass
        else:
            self.error(node, "unsupported statement: " + kind)

    def branch_with_labels(self, node, guard):
        # A goto may enter the branch without executing its condition. A guard
        # bit computed before the label would then be stale or uninitialized.
        children = node["inner"]
        end = self.lower.new_label()
        otherwise = self.lower.new_label() if len(children) == 3 else end
        if guard is not None:
            self.lower.jump(end, guard, negate=True)
        old_guard = self.lower.guard
        self.lower.guard = None
        try:
            condition_stacks = boolean_frontend.open_stacks(self)
            condition = boolean(self.expr(children[0]))
            # A goto into an arm may skip this condition. Preserve the
            # label/transfer gate instead of changing a statically open stack.
            boolean_frontend.require_stacks(self, condition_stacks, children[0])
            branch_stacks = boolean_frontend.open_stacks(self)
            self.lower.jump(otherwise, condition, negate=True)
            self.statement(children[1])
            boolean_frontend.require_stacks(self, branch_stacks, children[1])
            if len(children) == 3:
                self.lower.jump(end)
                self.lower.label(otherwise)
                self.statement(children[2])
                boolean_frontend.require_stacks(self, branch_stacks, children[2])
            self.lower.label(end)
        finally:
            self.lower.guard = old_guard

    def loop(self, node, guard):
        children = node.get("inner", [])
        kind = node["kind"]
        head, end = self.lower.new_label(), self.lower.new_label()
        update = self.lower.new_label() if kind in ("ForStmt", "DoStmt") else head
        if guard is not None:
            self.lower.jump(end, guard, negate=True)
        # Once entered, control transfers implement activation. Predicating the
        # body with its outer condition would incorrectly re-read that condition
        # after an assignment changes it within the loop.
        old_guard = self.lower.guard
        self.lower.guard = None
        try:
            if kind == "ForStmt":
                if len(children) != 5 or children[1].get("kind"):
                    self.error(node, "for condition declarations are not implemented")
                initial, _, condition, increment, body = children
                if initial.get("kind"):
                    self.statement(initial)
            elif kind == "WhileStmt":
                if len(children) != 2:
                    self.error(node, "while condition declarations are not implemented")
                condition, body = children
                increment = None
            else:
                body, condition = children
                increment = None
            self.lower.label(head)
            if kind != "DoStmt" and condition.get("kind"):
                self.lower.jump(end, boolean(self.expr(condition)), negate=True)
            self.loops.append({"BreakStmt": end, "ContinueStmt": update})
            try:
                self.statement(body)
            finally:
                self.loops.pop()
            if update != head:
                self.lower.label(update)
            if increment is not None and increment.get("kind"):
                self.statement(increment)
            if kind == "DoStmt":
                self.lower.jump(head, boolean(self.expr(condition)))
            else:
                self.lower.jump(head)
            self.lower.label(end)
        finally:
            self.lower.guard = old_guard

    def compile(self, *, optimize=True, share_temporaries=True):
        scans = []
        declarations = [
            n
            for n in self.top
            if n.get("kind") == "VarDecl"
            and n.get("type", {}).get(
                "desugaredQualType", n.get("type", {}).get("qualType")
            )
            == "plc::Subroutine"
        ]
        for ordinal, node in enumerate(declarations):
            self.subroutine_constructor(node, ordinal)
        for n in self.top:
            if n["kind"] == "VarDecl":
                self.declaration(n, global_scope=True)
            elif n["kind"] == "FunctionDecl":
                if n.get("variadic"):
                    self.error(n, "variadic helpers are unsupported")
                if any(
                    x["kind"] not in ("ParmVarDecl", "CompoundStmt")
                    for x in n.get("inner", [])
                ):
                    self.error(
                        n,
                        "function attributes and unsupported declaration properties are forbidden",
                    )
                if n.get("name") == "scan":
                    scans.append(n)
                elif n["id"] in self.subroutine_functions:
                    if n["type"]["qualType"] != "void ()" or any(
                        c["kind"] == "ParmVarDecl" for c in n.get("inner", [])
                    ):
                        self.error(n, "Subroutine functions must have signature void()")
                else:
                    body = next(
                        (x for x in n.get("inner", []) if x["kind"] == "CompoundStmt"),
                        None,
                    )
                    if body is None:
                        self.error(n, "external functions are unsupported")
                    if (
                        n["type"]["qualType"].split("(")[0].strip() != "bool"
                        or len(body.get("inner", [])) != 1
                        or body["inner"][0]["kind"] != "ReturnStmt"
                    ):
                        self.error(n, "helpers must return one pure boolean expression")
                    if any(
                        x["type"]["qualType"] != "bool" or x.get("inner")
                        for x in n.get("inner", [])
                        if x["kind"] == "ParmVarDecl"
                    ):
                        self.error(n, "helper parameters must be bool without defaults")
            else:
                self.error(n, "unsupported top-level declaration: " + n["kind"])
        if len(scans) != 1 or scans[0]["type"]["qualType"] != "void ()":
            fail("exactly one void scan() definition is required")
        body = next(
            (x for x in scans[0].get("inner", []) if x["kind"] == "CompoundStmt"), None
        )
        if body is None:
            fail("scan() must have a body")
        # Validate even unused helpers with the same expression allowlist, without
        # retaining their emitted gates or changing the real I/O allocation.
        for f in self.functions.values():
            if f.get("name") == "scan" or f["id"] in self.subroutine_functions:
                continue
            saved = (self.lower, self.inputs, self.outputs, self.active)
            self.lower = Lowerer(self.lower.used)
            self.lower.program.tm3dq16t = saved[0].program.tm3dq16t
            self.inputs = {}
            self.outputs = {}
            self.active = [f["id"]]
            params = {
                x["id"]: "0" for x in f.get("inner", []) if x["kind"] == "ParmVarDecl"
            }
            helper_body = next(x for x in f["inner"] if x["kind"] == "CompoundStmt")
            try:
                boolean(self.expr(helper_body["inner"][0]["inner"][0], params))
            finally:
                self.lower, self.inputs, self.outputs, self.active = saved
        # All bodies share one allocator and the MAST task's native I/Q images.
        # No leaf prefix/tail/finalize may create a second controller scan.
        self.lower.materialize_constants = bool(self.subroutine_specs) and (
            not optimize or self.boolean_config.native_expression_edges
            or len(self.lower.storage.reserved["bit"]) < 1024
        )
        for number, name, section, function in self.subroutine_specs.values():
            leaf_body = next(
                n for n in function["inner"] if n["kind"] == "CompoundStmt"
            )
            self.source_labels = {
                n["declId"]: self.lower.new_label()
                for n in walk(leaf_body)
                if n.get("kind") == "LabelStmt"
            }
            start, origin_start = len(self.lower.program.rungs), len(self.lower.origins)
            self.in_subroutine = number
            try:
                self.statement(leaf_body)
                if len(self.lower.program.rungs) == start:
                    self.lower.rung("END")
            finally:
                self.in_subroutine = None
            rungs = self.lower.program.rungs[start:]
            origins = self.lower.origins[origin_start:]
            del self.lower.program.rungs[start:]
            del self.lower.origins[origin_start:]
            self.lower.program.subroutines[number] = SubroutineDefinition(
                number, name, section, rungs, origins
            )
        self.source_labels = {
            n["declId"]: self.lower.new_label()
            for n in walk(body)
            if n.get("kind") == "LabelStmt"
        }
        self.statement(body)
        if boolean_frontend.open_stacks(self):
            self.error(body, "BooleanStack has unmatched pushes at scan exit")
        if self.scan_exit is not None:
            # Keep the shared return destination. Native Q writes already update
            # the process image; the PLC transfers it physically at scan end.
            self.lower.label(self.scan_exit)
        if self.comm_observed - self.calls:
            fail("communication status read without an unconditional update per scan")
        from .io_lowering import elide_proved_run_resets, prove_initial_run_reset_omissions, reset_rungs

        isolated_master = self.boolean_config.input_image_stable
        ton_indices = (
            [index for index, timer in self.lower.program.timers.items() if timer.kind == "TON"]
            if optimize and isolated_master
            else ()
        )
        prelude = list(self.lower.constant_rungs)
        # These contacts declare an address extent for indexed operands. Keep
        # the reference in IL without observing user data on entry to a scan.
        if self.word_count is not None:
            anchor = self.lower.bit("explicit_word_image_extent")
            extent = max(self.lower.used_words, default=self.word_count - 1)
            prelude.append(["LD 0", f"AND [%MW{extent}=0]", "ST " + anchor])
        if self.bit_count is not None:
            anchor = self.lower.bit("explicit_bit_image_extent")
            extent = max(self.lower.used, default=self.bit_count - 1)
            prelude.append(["LD 0", f"AND %M{extent}", "ST " + anchor])
        for target, value in self.init:
            if isinstance(target, Number):
                prelude.append(["LD %S13", "[" + target.code + ":=" + value.code + "]"])
                continue
            prelude.append(
                ["LD %S13", "S " + target]
                if value == "1"
                else ["LD %S13", "R " + target]
            )
        # Drum cams own their outputs through RUN and retain their step values.
        owned = set(self.outputs) - {
            int(cam.output[4:]) for cfg in self.lower.program.drums.values()
            for cam in cfg.cams if cam.output.startswith("%Q0.")
        }
        if self.native_output_image:
            owned.clear()
        # The original C++ oracle needs source-level ownership, before the IL
        # first-write proof can remove individual reset operations.
        self.lower.program.metadata["source_run_initialization"] = {
            "outputs": sorted(owned), "objects": self.source_run_objects,
        }
        scan_rungs = prelude + self.lower.program.rungs
        required = owned
        reset_validation = {}
        prefix = reset_rungs(required, isolated_master=isolated_master, validation=reset_validation)

        def adopt_run_resets(reduced, validation):
            nonlocal required, prefix, reset_validation
            if reduced == required:
                return
            reduced_validation = {}
            reduced_prefix = reset_rungs(reduced, isolated_master=isolated_master, validation=reduced_validation)
            # Every reset rung has two instructions. Losing full-bank
            # packing can make a smaller reset set cost more to execute.
            if len(reduced_prefix) > len(prefix):
                validation["cost_rejection"] = {
                    "retained_rungs": len(prefix), "candidate_rungs": len(reduced_prefix),
                }
                return
            required, prefix, reset_validation = reduced, reduced_prefix, reduced_validation

        initial_elision_validation = {}
        if isolated_master and not self.subroutine_specs:
            reduced = prove_initial_run_reset_omissions(
                scan_rungs, owned, initial_elision_validation, ton_indices=ton_indices,
            )
            adopt_run_resets(reduced, initial_elision_validation)
        if initial_elision_validation:
            self.lower.program.metadata["initial_output_reset_elision_translation_validation"] = (
                initial_elision_validation
            )
        elision_validation = {}
        if optimize and isolated_master and not self.subroutine_specs:
            reduced = elide_proved_run_resets(scan_rungs, required, elision_validation)
            adopt_run_resets(reduced, elision_validation)
        if elision_validation:
            self.lower.program.metadata["output_reset_elision_translation_validation"] = elision_validation
        if reset_validation:
            self.lower.program.metadata["output_reset_translation_validation"] = reset_validation
        prefix += prelude
        tail = []
        self.lower.program.metadata["io_lowering"] = {
            "mode": "native I/Q process images; isolated MAST" if isolated_master else "explicit live-I evaluation snapshots; owning task adapter required",
            "run_initialization_outputs": sorted(required),
        }
        self.lower.program.rungs = prefix + self.lower.program.rungs + tail
        generated_origin = {"generated": "input/output snapshot or RUN initialization"}
        self.lower.program.metadata["rung_origins"] = (
            [dict(generated_origin) for _ in prefix]
            + self.lower.origins
            + [{"generated": "output commit"} for _ in tail]
        )
        program = self.lower.storage.finalize(
            self.lower.program, self.lower.constants, optimize=optimize, share_temporaries=share_temporaries,
            record_owned_bits=True,
        )
        if optimize and isolated_master and not program.subroutines:
            from .emission_cleanup import join_run_packed_clears

            pack_run_memory_resets(program, generated_origin)
            join_run_packed_clears(program, generated_origin)
        return program


def compile_source(path, *, tm3dq16t=False, optimize=True, share_temporaries=True):
    """Compile C++ with optional private-storage and emission rewrites.

    Disabling these rewrites retains allocation and resource checks.
    `share_temporaries=False` gives each frontend temporary its own storage.
    Native project export still performs its own Ladder normalization.
    """
    path = Path(path).resolve()
    compiler = os.environ.get("M200_CLANG") or shutil.which("clang++")
    if not compiler:
        fail("clang++ was not found; set M200_CLANG")
    source_bytes = path.read_bytes()
    cmd = [
        compiler,
        *FRONTEND_CLANG_OPTIONS,
        "-Xclang",
        "-ast-dump=json",
        str(path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if result.returncode:
        fail("Clang rejected C++:\n" + result.stderr)
    if path.read_bytes() != source_bytes:
        fail(f"{path.name}: source changed while Clang parsed it; retry with the saved file")
    program = Frontend(
        json.loads(result.stdout), path, tm3dq16t=tm3dq16t, source_bytes=source_bytes
    ).compile(optimize=optimize, share_temporaries=share_temporaries)
    if program.subroutines:
        # Compile every registered leaf, including unused ones, through the same
        # closed context validator before returning a supposedly compiled IR.
        from .il import validate

        validate(program)
    program.metadata.update(
        {
            "source": path.name,
            "source_sha256": hashlib.sha256(source_bytes).hexdigest(),
            "official_editor": "pending",
            "physical_plc": "pending",
        }
    )
    program.metadata["clang_version"] = subprocess.run(
        [compiler, "--version"], capture_output=True, text=True, timeout=10
    ).stdout.splitlines()[0]
    return program
