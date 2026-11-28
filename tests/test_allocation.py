"""Storage pressure tests assert observable programs, never allocator internals."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree

from m200.frontend import compile_source
from m200.il import Machine, validate
from m200.model import CompileError
from m200.native import run_native
from m200.project import load_project, write_project
from m200.reverse import to_cpp
from m200.cli import main, report
from m200.allocation import Storage, word_definition_facts
from m200.model import Program, SubroutineDefinition
from m200.check import check_source
from m200.proof_replay import replay_proof
from m200.series_proof import accept_rewrite, prove_series


class AllocationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name)

    def compile(self, body):
        self.source = self.work / "allocation.cpp"
        self.source.write_text("#include <plc.hpp>\n" + body)
        return compile_source(self.source)

    def equivalent(self, body, frames, expected, reverse=True):
        p = self.compile(body)
        validate(p)
        m = Machine(p)
        got = [m.step(f.get("inputs", {})) for f in frames]
        self.assertEqual([v[: len(expected[0])] for v in got], expected)
        self.assertEqual(run_native(self.source, frames), got)
        destination = self.work / "allocation.smbp"
        write_project(p, Path(__file__).parent / "fixtures/synthetic.smbp", destination)
        restored = Machine(load_project(destination))
        self.assertEqual([restored.step(f.get("inputs", {})) for f in frames], got)
        if reverse:
            source = self.work / "reverse.cpp"
            source.write_text(to_cpp(p))
            self.assertEqual(run_native(source, frames), got)
            rebuilt = Machine(compile_source(source))
            self.assertEqual([rebuilt.step(f.get("inputs", {})) for f in frames], got)
        return p

    def test_globals_can_use_more_than_half_the_bit_bank(self):
        p = self.equivalent(
            """bool a[600]={true};void scan(){a[599]=!a[599];
plc::output(0,a[0] && a[599]);plc::output(1,a[598]);}""",
            [{}] * 3,
            [[True, False], [False, False], [True, False]],
        )
        resources = report(p)["resources"]
        self.assertGreaterEqual(
            resources["compiler_allocatable_bits"], resources["memory_bits"]
        )

    def test_globals_can_use_more_than_half_the_shared_word_bank(self):
        p = self.equivalent(
            """plc::i32 a[2100]={1};void scan(){a[2099]=plc::add_i32(a[2099],1);
plc::output(0,a[0]==1 && a[2098]==0);plc::output(1,a[2099]==2);}""",
            [{}] * 3,
            [[True, False], [True, True], [True, False]],
            reverse=False,
        )
        resources = report(p)["resources"]
        self.assertGreaterEqual(
            resources["compiler_allocatable_words"], resources["memory_words"]
        )

    def test_dead_local_values_do_not_consume_one_bit_forever(self):
        body = "void scan(){" + "".join(
            f"bool b{i}=plc::input(0);" for i in range(1100)
        )
        self.equivalent(
            body + "plc::output(0,b1099);}",
            [{}, {"inputs": {0: True}}],
            [[False], [True]],
            reverse=False,
        )

    def test_many_sequential_temporaries_fit_and_reverse(self):
        body = "void scan(){" + "plc::write_m(0,!plc::read_m(0));" * 300
        self.equivalent(
            body + "plc::output(0,plc::read_m(0));}", [{}] * 2, [[False], [False]]
        )

    def test_loop_back_edges_and_conditional_state_survive_reuse(self):
        self.equivalent(
            """plc::i16 held=7;bool state=true;
void scan(){plc::i16 n=0;plc::i16 sum=0;
while(n<5){bool old=state;state=!state;
if(old){sum=plc::add_i16(sum,n);}n=plc::add_i16(n,1);}
if(plc::input(0)){held=sum;}
plc::output(0,sum==6);plc::output(1,held==6);plc::output(2,state);}""",
            [{"inputs": {0: True}}, {}, {}, {"inputs": {0: True}}],
            [
                [True, True, False],
                [False, True, True],
                [True, True, False],
                [False, False, True],
            ],
        )

    def test_explicit_aliases_and_reserved_initializers_survive_pressure(self):
        body = """void scan(){plc::write_dword(3999,65538);
plc::i16 a[2]={plc::read_word(4000)};
"""
        # Separate names keep this a real large scope without shadowing errors.
        body += "".join(f"bool d{i}=plc::input(0);" for i in range(550))
        body += "plc::output(0,a[0]==1 && a[1]==0 && plc::read_word(3999)==2); }"
        p = self.equivalent(body, [{}] * 2, [[True], [True]], reverse=False)
        for code in p.symbols:
            if code.startswith(("%MW", "%MD", "%MF")):
                width = 1 if code.startswith("%MW") else 2
                cells = set(range(int(code[3:]), int(code[3:]) + width))
                self.assertFalse(cells & {3999, 4000})

    def test_too_many_persistent_globals_are_still_rejected(self):
        source = "".join(f"bool g{i}=false;" for i in range(1100)) + "void scan(){}"
        with self.assertRaisesRegex(CompileError, "memory|allocation"):
            self.compile(source)

    def test_entire_communication_buffer_is_reserved_without_direct_reads(self):
        p = self.equivalent(
            """plc::ReadVar r{plc::Link::Ethernet,1,10,plc::Object::HoldingWords,0,125,4000};
void scan(){plc::i32 a=12;plc::i32 b=plc::add_i32(a,3);
plc::output(0,b==15);}""",
            [{}] * 2,
            [[True], [True]],
        )
        for code in p.symbols:
            if code.startswith(("%MW", "%MD", "%MF")):
                width = 1 if code.startswith("%MW") else 2
                self.assertFalse(
                    set(range(int(code[3:]), int(code[3:]) + width))
                    & set(range(4000, 4125))
                )

    def test_mixed_width_temporaries_preserve_values_while_aliases_change(self):
        self.equivalent(
            """void scan(){plc::write_real(0,1.5f);plc::write_dword(8,65538);
plc::f32 before=plc::read_real(0);plc::i32 wide=plc::read_dword(8);
plc::i16 low=plc::low_word(wide);plc::f32 twice=plc::add_f32(before,before);
plc::write_word(1,16384);
plc::output(0,before==1.5f && twice==3.0f);
plc::output(1,plc::read_real(0)==2.0f && low==2 && wide==65538);}""",
            [{}] * 3,
            [[True, True]] * 3,
        )

    def test_private_write_cannot_overwrite_a_later_read_in_the_same_rung(self):
        storage = Storage()
        a, b = storage.bit("a"), storage.bit("b")
        p = Program([["LD 0", "ST " + b], ["LD 1", "ST " + a, "AND " + b, "ST %Q0.0"]])
        allocated = storage.finalize(p, {})
        self.assertFalse(Machine(allocated).step()[0])

    def test_conflicting_shared_layout_keeps_a_witness_and_retries_disjoint(self):
        storage = Storage()
        first, second = storage.bit("first"), storage.bit("second")
        program = Program([
            ["LD %I0.0", "ST " + first],
            ["LD %I0.1", "ST " + second],
            ["LD " + first, "ST %Q0.0"],
            ["LD " + second, "ST %Q0.1"],
        ])
        with patch("m200.allocation.interference", return_value={first: set(), second: set()}):
            allocated = storage.finalize(program, {}, optimize=False)
        self.assertEqual(Machine(allocated).step({0: False, 1: True})[:2], [False, True])
        validation = allocated.metadata["temporary_placement_validation"]
        self.assertEqual(validation["status"], "disproved")
        self.assertEqual(validation["fallback"], "disjoint")
        self.assertEqual(validation["counterexample"], {
            "subroutine": None, "rung": 2, "instruction": 2,
            "write": second, "live": first, "physical_cell": "%M0",
        })

    def test_placement_proof_sees_a_live_caller_word_during_an_sr_write(self):
        storage = Storage(reserved_words=(20, 24, 25))
        caller = storage.word("i16", "caller").code
        callee = storage.word("i32", "callee").code
        program = Program([
            ["LD 1", f"[{caller}:=1111]"],
            ["LD 1", "SR0"],
            ["LD 1", f"[%MW20:={caller}]"],
        ], subroutines={
            0: SubroutineDefinition(0, "scratch", 2, [
                ["LD 1", f"[{callee}:=65538]"],
                ["LD 1", f"[%MD24:={callee}]"],
            ]),
        })
        with patch("m200.allocation.interference", return_value={caller: set(), callee: set()}):
            allocated = storage.finalize(program, {}, optimize=False)
        machine = Machine(allocated)
        machine.step()
        self.assertEqual((machine.words[20], machine.words[24:26]), (1111, [2, 1]))
        validation = allocated.metadata["temporary_placement_validation"]
        self.assertEqual(validation["status"], "disproved")
        self.assertEqual(validation["counterexample"], {
            "subroutine": 0, "rung": 1, "instruction": 2,
            "write": callee, "live": caller, "physical_cell": "%MW0",
        })

    def test_sr_word_must_survive_a_fault_before_a_master_overwrite(self):
        for share in (False, True):
            with self.subTest(share=share):
                storage = Storage(reserved_words=(10, 20, 21))
                saved = storage.word("i16", "saved").code
                wide = storage.word("i32", "wide").code
                program = Program([
                    ["LD %I0.0", "JMPC %L0"],
                    ["LD 1", "[%MW10:=0]"],
                    ["LD %I0.2", "SR0"],
                    ["LD %I0.1", "[%MW10:=1 / 0]"],
                    ["LD [%MW10=0]", "ST %Q0.1"],
                    ["LD 1", f"[{saved}:=42]"],
                    ["%L0:", f"LD [{saved}=42]", "ST %Q0.0"],
                ], subroutines={
                    0: SubroutineDefinition(0, "scratch", 2, [
                        ["LD 1", f"[{wide}:=65538]"],
                        ["LD 1", f"[%MD20:={wide}]"],
                    ]),
                })
                machine = Machine(storage.finalize(program, {}, optimize=False, share_temporaries=share))
                self.assertTrue(machine.step({2: True})[0])
                with self.assertRaisesRegex(CompileError, "integer division by zero"):
                    machine.step({1: True, 2: True})
                self.assertTrue(machine.step({0: True})[0])

    def test_a_fault_cannot_manufacture_a_falling_edge_in_the_next_scan(self):
        for share in (False, True):
            with self.subTest(share=share):
                storage = Storage(reserved_bits=(20,), reserved_words=(10,))
                sampled, hidden = storage.bit("sampled"), storage.bit("hidden")
                program = Program([
                    ["LDF " + sampled, "ST %Q0.0"],
                    ["LD 0", "ST " + hidden],
                    ["LD " + hidden, "ST %M20"],
                    ["LD 1", "[%MW10:=0]"],
                    ["LD %I0.1", "[%MW10:=1 / 0]"],
                    ["LD [%MW10=0]", "ST %Q0.1"],
                    ["LD 1", "ST " + sampled],
                ])
                machine = Machine(storage.finalize(program, {}, optimize=False, share_temporaries=share))
                self.assertFalse(machine.step()[0])
                with self.assertRaisesRegex(CompileError, "integer division by zero"):
                    machine.step({1: True})
                self.assertFalse(machine.step()[0])

    def test_dead_store_elimination_keeps_the_value_before_a_fault(self):
        for optimize in (False, True):
            with self.subTest(optimize=optimize):
                storage = Storage(reserved_words=(10,))
                saved = storage.bit("saved")
                program = Program([
                    ["LD %I0.0", "JMPC %L0"],
                    ["LD %I0.1", "ST " + saved],
                    ["LD 1", "[%MW10:=0]"],
                    ["LD %I0.2", "[%MW10:=1 / 0]"],
                    ["LD [%MW10=0]", "ST %Q0.1"],
                    ["LD 0", "ST " + saved],
                    ["%L0:", "LD " + saved, "ST %Q0.0"],
                ])
                machine = Machine(storage.finalize(program, {}, optimize=optimize))
                with self.assertRaisesRegex(CompileError, "integer division by zero"):
                    machine.step({1: True, 2: True})
                self.assertTrue(machine.step({0: True})[0])

    def test_symbols_disclose_reuse_across_overlapping_word_types(self):
        p = self.compile("""void scan(){plc::i16 short_lived=3;
plc::output(0,short_lived==3);plc::i32 wide_lived=65538;
plc::output(1,wide_lived==65538);plc::f32 real_lived=1.5f;
plc::output(2,real_lived==1.5f);}""")
        entries = []
        for code, name in p.symbols.items():
            if code.startswith(("%MW", "%MD", "%MF")):
                width = 1 if code.startswith("%MW") else 2
                entries.append((set(range(int(code[3:]), int(code[3:]) + width)), name))
        overlaps = 0
        for i, (cells, name) in enumerate(entries):
            if any(cells & other for j, (other, _) in enumerate(entries) if i != j):
                overlaps += 1
                self.assertTrue(name.startswith("compiler_reused_"), name)
        self.assertGreater(overlaps, 0)

    def test_distinct_allocation_bypasses_interference_and_reserves_full_width(self):
        source = self.work / "distinct.cpp"
        source.write_text("""#include <plc.hpp>
plc::i16 saved = 1;
void scan() {
    plc::i16 short_lived=3;
    plc::output(0,short_lived==3);
    plc::i32 wide_lived=65538;
    plc::output(1,wide_lived==65538);
    plc::f32 real_lived=1.5f;
    plc::output(2,real_lived==1.5f);
    plc::write_word(0,saved);
}
""")
        shared = compile_source(source)
        with patch("m200.allocation.interference", side_effect=AssertionError("sharing graph used")):
            distinct = compile_source(source, share_temporaries=False)
        compact = shared.metadata["allocation"]
        separate = distinct.metadata["allocation"]
        self.assertLess(compact["allocated_words"], separate["allocated_words"])
        self.assertEqual(separate["allocated_words"], separate["virtual_words"])
        self.assertEqual(separate["allocated_bits"], separate["virtual_bits"])
        records = []
        for program in (shared, distinct):
            machine = Machine(program)
            records.append([
                (machine.step({}, 10, event)[:3], machine.words[0])
                for event in (None, "stop", "run")
            ])
        self.assertEqual(records[0], records[1])
        self.assertEqual(records[1], [([True, True, True], 1)] * 3)

    def test_owned_word_facts_respect_indexed_aliases_and_failing_entry_edges(self):
        update = ["LD 1", "[%MW20:=%MW20 + 1]"]
        indexed = Program([["LD 1", "[%MW20[%MW25]:=1]"], update])
        self.assertIsNone(word_definition_facts(indexed, {}, {20}))
        init = ["LD %S13", "[%MW20:=0]"]
        self.assertIn(20, word_definition_facts(Program([init, update]), {}, {20})[1])
        edge = ["LDR %M3", "ST %Q0.0"]
        exposed = Program([init, edge, update])
        self.assertNotIn(20, word_definition_facts(exposed, {}, {20})[2])

    def test_sequential_total_arithmetic_shares_one_word_across_flag_clears(self):
        source = self.work / "flag-temporaries.cpp"
        source.write_text("""#include <plc.hpp>
void scan() {
    plc::write_word(20, 9);
    if (plc::input(0)) plc::write_word(20, 32767);
    plc::clear_arithmetic_error();
    const plc::i16 first = plc::add_i16(plc::read_word(20), 1);
    plc::output(0, first < 0);
    plc::write_word(21, first);
    plc::output(1, plc::system(18));
    plc::clear_shift_carry();
    const plc::i16 second = plc::shr_i16(plc::read_word(20), 1);
    plc::output(2, second == 4);
    plc::write_word(22, second);
    plc::output(3, plc::system(17));
    plc::clear_arithmetic_error();
    plc::output(4, plc::system(18));
}
""")
        shared = compile_source(source)
        distinct = compile_source(source, share_temporaries=False)
        self.assertEqual(shared.metadata["allocation"]["allocated_words"], 1)
        self.assertEqual(distinct.metadata["allocation"]["allocated_words"], 2)
        self.assertEqual(shared.metadata["temporary_placement_validation"]["status"], "proved")
        frames = [{}, {"inputs": {"0": True}}, {}]
        expected = self.work / "expected.json"
        expected.write_text("""[
            {"mask": 12, "words": {"21": 10, "22": 4}},
            {"mask": 11, "words": {"21": -32768, "22": 16383}},
            {"mask": 12, "words": {"21": 10, "22": 4}}
        ]""")
        template = Path(__file__).parent / "fixtures/official_tm200ce40t_memory.smbp"
        self.assertEqual(check_source(source, frames, template=template, expect=expected,
                                      compare_unoptimized=True, compare_unshared=True)["frames"], 3)

    def test_flags_and_shifts_share_a_word_under_capacity_pressure(self):
        storage = Storage(reserved_words=range(1, 8000))
        first = storage.word("i16", "first").code
        second = storage.word("i16", "second").code
        program = Program([
            ["LD 1", "[%MW20:=9]"],
            ["LD 1", "R %S18"],
            ["LD 1", f"[{first}:=%MW20 + 1]"],
            ["LD 1", f"[%MW21:={first}]"],
            ["LD 1", "R %S17"],
            ["LD 1", f"[{second}:=SHR(%MW20, 1)]"],
            ["LD 1", f"[%MW22:={second}]"],
        ])
        result = storage.finalize(program, {}, optimize=False)
        self.assertEqual(result.metadata["allocation"]["allocated_words"], 1)
        machine = Machine(result)
        machine.step()
        self.assertEqual(machine.words[21:23], [10, 4])
        self.assertTrue(machine.arithmetic.carry)

    def test_cli_shares_a_word_between_total_division_and_remainder(self):
        source = self.work / "defined_quotients.cpp"
        source.write_text("""#include <plc.hpp>
void scan() {
    plc::write_word(18,-32768);
    plc::i16 quotient=plc::div_i16(plc::read_word(18),3);
    plc::write_word(21,quotient);
    plc::i16 remainder=plc::rem_i16(plc::read_word(18),3);
    plc::write_word(22,remainder);
    plc::output(0,plc::system(18));
}
""")
        trace = self.work / "trace.json"
        trace.write_text(json.dumps([{}, {"timer_event": "stop"}, {"timer_event": "run"}]))
        expected = self.work / "expected.json"
        expected.write_text(json.dumps([{"mask": 0, "words": {"21": -10922, "22": -2}}] * 3))
        template = Path(__file__).parent / "fixtures/official_tm200ce40t_memory.smbp"
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = main(["check", str(source), "--trace", str(trace), "--expect", str(expected),
                           "--template", str(template), "--compare-unoptimized", "--compare-unshared"])
        self.assertEqual(status, 0, stderr.getvalue())
        comparison = json.loads(stdout.getvalue())["temporary_allocation_comparison"]
        self.assertEqual(comparison["shared"]["words"], 1)
        self.assertEqual(comparison["unshared"]["words"], 2)
        self.assertTrue(comparison["smbp_checked"])

    def test_quotient_sharing_rejects_zero_and_masked_dividends(self):
        for expression, reason in (("9 / 0", "integer division by zero"),
                                   ("%MW18 REM 2", "seeded unavailable input")):
            with self.subTest(expression=expression):
                storage = Storage(reserved_words=(18, 21, 22))
                first, second = [storage.word("i16", name).code for name in ("first", "second")]
                source = Program([
                    ["LD 1", f"[{first}:=7]"], ["LD 1", f"[%MW21:={first}]"],
                    ["LD 1", f"[{second}:={expression}]"], ["LD 1", f"[%MW22:={second}]"],
                    ["LD [%MW22=0]", "ST %Q0.0"],
                ])
                with patch("m200.allocation.interference", return_value={first: set(), second: set()}):
                    fallback = storage.finalize(source, {}, optimize=False)
                self.assertEqual(fallback.metadata["allocation"]["allocated_words"], 2)
                validation = fallback.metadata["temporary_placement_validation"]
                self.assertEqual((validation["status"], validation["fallback"]), ("disproved", "disjoint"))
                self.assertEqual(validation["counterexample"]["live"], second)

                machine = Machine(fallback)
                machine.indeterminate.words[18] = (1, "seeded unavailable input")
                with self.assertRaisesRegex(CompileError, reason):
                    machine.step()
                self.assertEqual(machine.words[21:23], [7, 0])
                self.assertEqual(machine.indeterminate.words[22], (65535, reason))

                original = fallback.rungs
                shared = [*original[:2], ["LD 1", f"[%MW0:={expression}]"],
                          ["LD 1", "[%MW22:=%MW0]"], original[-1]]
                scope = {"private_words": ["%MW0", "%MW1"], "dead_words": ["%MW0", "%MW1"]}
                proof = prove_series(original, shared, **scope, node_limit=30_000, operation_limit=220_000)
                self.assertEqual(proof.status, "disproved", proof.reason)
                checks = {}
                accept_rewrite(checks, proof, original, shared, **scope)
                replay = replay_proof(checks["counterexamples"][0])
                self.assertEqual(replay["status"], "counterexample_reproduced")
                before, after = (replay["observations"][name] for name in ("original", "candidate"))
                self.assertEqual((before["fault"], after["fault"]), ("%MW22", "%MW22"))
                self.assertNotEqual(before["raw_words"]["%MW22"], after["raw_words"]["%MW22"])


    def test_total_word_logic_shrinks_the_allocated_smbp_image(self):
        source = self.work / "word-logic.cpp"
        source.write_text("""#include <plc.hpp>
void scan() {
    plc::write_word(0, 53);
    if (plc::input(0)) plc::write_word(0, -1);
    plc::clear_arithmetic_error();
    const plc::i16 first = plc::and_i16(plc::read_word(0), 240);
    plc::output(0, first != 0);
    plc::output(1, first == 240);
    plc::clear_shift_carry();
    const plc::i16 second = plc::not_i16(plc::read_word(0));
    plc::output(2, second < 0);
    plc::output(3, second == 0);
}
""")
        template = Path(__file__).parent / "fixtures/official_tm200ce40t_memory.smbp"
        for share, private_words in ((False, 2), (True, 1)):
            with self.subTest(share=share):
                program = compile_source(source, share_temporaries=share)
                self.assertEqual(program.metadata["allocation"]["allocated_words"], private_words)
                destination = self.work / f"word-logic-{share}.smbp"
                write_project(program, template, destination)
                self.assertEqual(ElementTree.parse(destination).findtext(
                    "SoftwareConfiguration/MemoryWordsMemoryAllocation/ForcedCount"
                ), str(private_words + 1))
        expected = self.work / "expected.json"
        expected.write_text('[{"mask":5},{"mask":11},{"mask":5}]')
        stats = check_source(
            source, [{}, {"inputs": {"0": True}}, {}], template=template, expect=expected,
            compare_unoptimized=True, compare_unshared=True,
        )
        self.assertEqual(stats["frames"], 3)

    def test_word_logic_sharing_respects_raw_backing_and_operand_quality(self):
        operations = ("%MW20 AND %MW23", "%MW20 OR %MW23", "%MW20 XOR %MW23", "NOT(%MW23)")
        for expression in operations:
            for known_source in (False, True):
                with self.subTest(expression=expression, known_source=known_source):
                    storage = Storage(reserved_words=range(20, 24))
                    first = storage.word("i16", "first").code
                    second = storage.word("i16", "second").code
                    init = [["LD 1", "[%MW23:=7]"]] if known_source else []
                    result = storage.finalize(Program([
                        ["LD 1", "[%MW20:=5]"],
                        *init,
                        ["LD 1", f"[{first}:=12]"],
                        ["LD 1", f"[%MW21:={first}]"],
                        ["LD 1", f"[{second}:={expression}]"],
                        ["LD 1", f"[%MW22:={second}]"],
                    ]), {}, optimize=False)
                    self.assertEqual(
                        result.metadata["allocation"]["allocated_words"], 1 if known_source else 2,
                    )
                    machine = Machine(result)
                    machine.words[:2] = [51, 51]
                    machine.indeterminate.words[23] = (1, "%MW23 unavailable")
                    machine.step()
                    self.assertEqual(machine.words[21], 12)
                    if known_source:
                        self.assertNotIn(22, machine.indeterminate.words)
                    else:
                        self.assertEqual(machine.words[22], 51)
                        self.assertEqual(machine.indeterminate.words[22], (65535, "%MW23 unavailable"))

    def test_flag_resets_do_not_merge_indeterminate_shift_backing(self):
        for share in (False, True):
            with self.subTest(share=share):
                storage = Storage(reserved_words=range(20, 24))
                first = storage.word("i16", "first").code
                second = storage.word("i16", "second").code
                program = Program([
                    ["LD 1", f"[{first}:=12]"],
                    ["LD 1", f"[%MW21:={first}]"],
                    ["LD 1", "R %S17"],
                    ["LD 1", f"[{second}:=SHR(%MW20, 1)]"],
                    ["LD 1", f"[%MW22:={second}]"],
                ])
                result = storage.finalize(program, {}, optimize=False, share_temporaries=share)
                self.assertEqual(result.metadata["allocation"]["allocated_words"], 2)
                machine = Machine(result)
                backing = int(result.rungs[3][-1].split(":=", 1)[0][4:])
                machine.words[backing] = 51
                machine.indeterminate.words[20] = (1, "%MW20 source unavailable")
                machine.step()
                self.assertEqual(machine.words[21:23], [12, 51])
                self.assertEqual(machine.indeterminate.words[22], (65535, "%MW20 source unavailable"))

    def test_virtual_packed_writes_keep_live_groups_distinct(self):
        for shared in (False, True):
            with self.subTest(shared=shared):
                storage = Storage()
                first = storage.array("bool", 8, "first group")
                second = storage.array("bool", 8, "second group")
                program = Program([
                    ["LD 1", f"[{first[0]}:8:=1]"],
                    ["LD 1", f"[{second[0]}:8:=0]"],
                    ["LD " + first[0], "ST %Q0.0"],
                    ["LD " + second[0], "ST %Q0.1"],
                ])
                candidate = storage.finalize(program, {}, optimize=False, share_temporaries=shared)
                self.assertEqual(Machine(candidate).step()[:2], [True, False])

    def test_virtual_packed_lane_is_aligned_at_a_nonzero_owner_offset(self):
        for shared in (False, True):
            with self.subTest(shared=shared):
                storage = Storage(reserved_bits={0, 1}, reserved_words={10})
                storage.bit("previous virtual bit")
                fields = storage.array("bool", 16, "packed fields")
                lane = fields[7] + ":8"
                program = Program([
                    ["LD 1", "ST " + fields[0]],
                    ["LD 1", f"[{lane}:=69]"],
                    ["LD 1", f"[%MW10:={lane}]"],
                    ["LD [%MW10=69]", "ST %Q0.0"],
                    ["LD " + fields[0], "ST %Q0.1"],
                ])
                candidate = storage.finalize(program, {}, optimize=False, share_temporaries=shared)
                machine = Machine(candidate)
                machine.memory[:2] = [True, False]
                self.assertEqual(machine.step()[:2], [True, True])
                self.assertEqual(machine.words[10], 69)
                self.assertEqual(machine.memory[:2], [True, False])

    def test_partial_word_write_does_not_kill_live_double_word_backing(self):
        for shared in (False, True):
            with self.subTest(shared=shared):
                storage = Storage(reserved_words={10})
                wide = storage.word("i32", "wide")
                scratch = storage.word("i16", "scratch").code
                high = storage.word_bit(wide, 16).split(":X")[0]
                program = Program([
                    ["LD 1", f"[{wide.code}:=65538]"],
                    ["LD 1", f"[{scratch}:=99]"],
                    ["LD 1", f"[%MW10:={scratch}]"],
                    ["LD 1", f"[{high}:=2]"],
                    [f"LD [{wide.code}=131074]", "ST %Q0.0"],
                ])
                candidate = storage.finalize(program, {}, optimize=False, share_temporaries=shared)
                machine = Machine(candidate)
                self.assertTrue(machine.step()[0])
                self.assertEqual(machine.words[10], 99)

    def test_allocator_refuses_instruction_effects_it_does_not_model(self):
        storage = Storage()
        value = storage.bit("value")
        # Native contacts and expression edges are modeled now; an unknown
        # opcode must retain the fail-closed behavior this test exercises.
        p = Program([["LD 1", "UNKNOWN_STATE_OP", "ST " + value]])
        with self.assertRaisesRegex(CompileError, "unmodelled|unsupported"):
            storage.finalize(p, {})


if __name__ == "__main__":
    unittest.main()
