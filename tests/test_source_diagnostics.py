"""Exercise scope and precision of pre-export PLC guidance."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from m200.boolean_banks import BooleanConfig
from m200.frontend import compile_source
from m200.il import validate
from m200.model import Program, Timer
from m200.source_diagnostics import analyze


ROOT = Path(__file__).resolve().parents[1]


class SourceDiagnosticsTests(unittest.TestCase):
    def test_native_sign_comparison_requires_a_reachable_negative_operand(self):
        read = ["LD [%MW20<0]", "ST %Q0.0"]
        seed_positive = ["LD 1", "[%MW20:=9]"]
        seed_conditional = ["LD %I0.0", "[%MW20:=-1]"]
        for rows, expected in (
            ([["LD 1", "[%MW20:=-1]"], read], [(2, "%MW20", "guaranteed")]),
            ([["LD 1", "[%MD20:=32768]"], read], [(2, "%MW20", "guaranteed")]),
            ([read], [(1, "%MW20", "potential")]),
            ([seed_positive, read], []),
            ([seed_positive, seed_conditional, read], [(3, "%MW20", "potential")]),
            ([seed_positive, seed_conditional, ["LDN %I0.0", "AND [%MW20<0]", "ST %Q0.0"]], []),
            ([seed_positive, seed_conditional,
              ["LD %I0.0", "AND [%MW20 < 0]", "ST %Q0.0"]], [(3, "%MW20", "potential")]),
            ([["LD 0", "AND [%MW20<0]", "ST %Q0.0"]], []),
            ([["LD 1", "[%MD20:=-1]"], ["LD [%MD20<0]", "ST %Q0.0"]], []),
            ([["LD 1", "[%MW20:=-1]"], ["LD [%MW20=-1]", "ST %Q0.0"]], []),
        ):
            with self.subTest(rows=rows):
                program = Program(rows)
                checked = analyze(program, native=True)
                self.assertEqual(checked["coverage"]["status"], "complete", checked)
                self.assertEqual([(entry["locations"][0]["rung"], entry["resource"], entry["certainty"])
                                  for entry in checked["diagnostics"]], expected)
                self.assertEqual(analyze(program)["diagnostics"], [])

    def test_native_s18_warning_respects_guards_scan_exit_and_explicit_clear(self):
        arithmetic = ["LD %I0.0", "[%MD20 := %MD24 + 1]"]
        clear = ["LD 1", "R %S18"]
        read_on_other_path = ["LDN %I0.0", "AND %S18", "ST %Q0.0"]
        for lines, expected in (
            ([clear, arithmetic, read_on_other_path], []),
            ([arithmetic, read_on_other_path], [(1, 2)]),
            ([read_on_other_path, arithmetic], [(2, 1)]),
            ([arithmetic, clear, read_on_other_path], []),
            ([arithmetic, ["LD %I0.0", "R %S18"], read_on_other_path], []),
            ([clear, arithmetic, ["LD %I0.0", "R %S18"], ["LD %S18", "ST %Q0.0"]], []),
            ([clear, ["END"], arithmetic, read_on_other_path], []),
            ([read_on_other_path, arithmetic, ["LD %I0.0", "ENDC"], clear], [(2, 1)]),
            ([clear, ["LD %I0.0", "JMPC %L1"], arithmetic,
              ["%L1:", "LD %S18", "ST %Q0.0"]], []),
            ([clear, ["LD 1", "[%MW20 := %MW24 + 1]"], ["LD %S18", "ST %Q0.0"]], []),
            ([clear, ["LD 1", "[%MD20 := %MD24]"], ["LD %S18", "ST %Q0.0"]], []),
        ):
            with self.subTest(lines=lines):
                analysis = analyze(Program(lines), native=True)
                self.assertEqual(analysis["coverage"]["status"], "complete")
                self.assertEqual([tuple(location["rung"] for location in diagnostic["locations"])
                                  for diagnostic in analysis["diagnostics"]], expected)

    def test_native_less_equal_minus_one_warns_only_on_possible_nonnegative_reads(self):
        read = ["LD [%MW20 <= -1]", "ST %Q0.0"]
        negative = ["LD 1", "[%MW20:=-1]"]
        zero = ["LD 1", "[%MW20:=0]"]
        cases = (
            ([zero, read], "guaranteed"),
            ([read], "potential"),
            ([negative, read], None),
            ([zero, ["LD 0", "AND [%MW20<=-1]", "ST %Q0.0"]], None),
            ([zero, ["LD %I0.0", "[%MW20:=-1]"],
              ["LD %I0.0", "AND [%MW20<=-1]", "ST %Q0.0"]], None),
        )
        for rows, certainty in cases:
            with self.subTest(rows=rows):
                program = Program(rows)
                diagnostics = analyze(program, native=True)["diagnostics"]
                self.assertEqual(analyze(program)["diagnostics"], [])
                if certainty is None:
                    self.assertEqual(diagnostics, [])
                else:
                    finding, = diagnostics
                    self.assertEqual(finding["certainty"], certainty)
                    self.assertIn("returned true", finding["message"])
                    self.assertIn("nonnegative WORD", finding["message"])

    def analyze_source(self, source, *, expansion=False):
        output = ROOT / "output"
        output.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="source-diagnostics-", dir=output) as directory:
            path = Path(directory) / "test.cpp"
            path.write_text("#include <plc.hpp>\n" + source)
            return analyze(compile_source(path, tm3dq16t=expansion, optimize=False))

    def test_s18_locations_account_for_raw_labels_and_timer_block_markers(self):
        rungs = [
            ["%L1:", "LD 1", "[%MD20 := %MD24 - 1]"],
            ["BLK %TM0", "LD %S18", "IN", "END_BLK"],
        ]
        origins = [{"instruction_origins": [{"file": "case.cpp", "line": 10 * rung + index + 1}
                                            for index in range(len(lines))]}
                   for rung, lines in enumerate(rungs)]
        program = Program(rungs, timers={0: Timer("TON", 100)}, metadata={"rung_origins": origins})
        validate(program)
        diagnostic, = analyze(program, native=True)["diagnostics"]
        self.assertEqual([(entry["instruction"], entry["line"]) for entry in diagnostic["locations"]],
                         [(3, 3), (2, 12)])

    def test_reports_possible_repeated_output_with_actual_source_locations(self):
        result = self.analyze_source("""void scan() {
    if (plc::input(0)) { plc::output(0, true); }
    if (plc::input(1)) { plc::output(0, false); }
}
""")
        warning, = result["diagnostics"]
        self.assertEqual((warning["code"], warning["resource"], warning["certainty"]),
                         ("multiple_output_writes", "%Q0.0", "potential"))
        self.assertEqual([location["line"] for location in warning["locations"]], [3, 4])

    def test_tracks_mutually_exclusive_branches_and_ignores_generated_init(self):
        result = self.analyze_source("""plc::Ton delay{0, 10, 2};
void scan() {
    if (plc::input(0)) { plc::output(0, true); delay.execute(true); }
    else { plc::output(0, false); delay.execute(false); }
    if (plc::input(1)) { plc::output(1, true); }
    if (!plc::input(1)) { plc::output(1, false); }
}
""")
        self.assertEqual(result["diagnostics"], [])
        self.assertEqual(result["coverage"]["status"], "complete")

    def test_counts_timer_updates_with_false_input_and_packed_output_overlap(self):
        result = self.analyze_source("""plc::Ton delay{0, 10, 2};
void scan() {
    delay.execute(false);
    delay.execute(false);
    plc::write_output_bits_i16(16, 16, 0);
    plc::output(31, true);
    plc::output(2, true);
}
""", expansion=True)
        findings = {(found["code"], found["resource"], found["certainty"])
                    for found in result["diagnostics"]}
        self.assertEqual(findings, {
            ("multiple_output_writes", "%Q1.15", "guaranteed"),
            ("repeated_timer_execution", "%TM0", "guaranteed"),
        })

    def test_proves_disjoint_writes_across_jump_and_conditional_end(self):
        result = analyze(Program([
            ["LD %I0.0", "JMPC %L0"],
            ["LD 1", "ST %Q0.0"],
            ["LDN %I0.0", "ENDC"],
            ["%L0:", "LD 0", "ST %Q0.0"],
            ["END"],
            ["LD 1", "ST %Q0.0"],
        ]))
        self.assertEqual(result["diagnostics"], [])
        self.assertEqual(result["coverage"]["status"], "complete")

    def test_detects_an_integer_zero_divisor_only_on_reached_instructions(self):
        result = analyze(Program([
            ["LD 0", "[%MW0:=1 / 0]"],
            ["LD %I0.0", "[%MW1:=1 / 0]"],
            ["LD 1", "[%MD2:=1 REM 0]"],
            ["LD 1", "[%MW4:=1 / %MW5]"],
            ["END"],
            ["LD 1", "[%MW6:=1 / 0]"],
        ]))
        self.assertEqual(
            [(row["code"], row["resource"], row["certainty"], row["locations"][0]["rung"])
             for row in result["diagnostics"]],
            [("integer_zero_divisor", "%MW1", "potential", 2),
             ("integer_zero_divisor", "%MD2", "guaranteed", 3),
             ("integer_zero_divisor", "%MW4", "potential", 4)],
        )

    def test_runtime_divisor_checks_the_current_image_before_the_store(self):
        result = analyze(Program([
            ["LD [%MW20<>0]", "[%MW21:=1 / %MW20]"],
            ["LD %I0.0", "[%MW20:=0]"],
            ["LD %I0.0", "[%MW20:=1 REM %MW20]"],
            ["LD 1", "[%MD30:=65536]"],
            ["LD 1", "[%MD32:=1 REM %MD30]"],
        ]))
        warning, = result["diagnostics"]
        self.assertEqual((warning["code"], warning["resource"], warning["certainty"]),
                         ("integer_zero_divisor", "%MW20", "potential"))
        self.assertEqual(warning["locations"][0]["rung"], 3)
        self.assertEqual(result["coverage"]["status"], "complete")

    def test_tracks_output_image_writes_before_dependent_guards(self):
        result = analyze(Program([
            ["LD %I0.0", "ST %Q0.0"],
            ["LDN %Q0.0", "S %Q0.1"],
            ["LD %Q0.0", "R %Q0.1"],
            ["LD 0", "S %Q0.0"],
        ]))
        self.assertEqual(result["diagnostics"], [])

    def test_shares_timer_q_reads_until_update_and_keeps_known_certainty(self):
        result = self.analyze_source("""plc::Ton delay{0, 10, 2};
void scan() {
    delay.execute(plc::input(0));
    if (delay.done()) { plc::output(0, true); }
    if (!delay.done()) { plc::output(0, false); }
    plc::output(1, true);
    plc::output(1, false);
}
""")
        warning, = result["diagnostics"]
        self.assertEqual((warning["resource"], warning["certainty"]), ("%Q0.1", "guaranteed"))

    def test_disabled_ton_cannot_collide_with_a_write_on_the_disabled_path(self):
        rungs = [
            ["LDN %I0.0", "S %Q0.0"],
            ["BLK %TM0", "LD %I0.0", "IN", "OUT_BLK", "LD Q", "S %Q0.0", "END_BLK"],
        ]
        ton = analyze(Program(rungs, timers={0: Timer("TON", 20)}))
        self.assertEqual(ton["diagnostics"], [])
        self.assertEqual(ton["coverage"]["status"], "complete")
        tof = analyze(Program(rungs, timers={0: Timer("TOF", 20)}))
        self.assertEqual(tof["coverage"]["status"], "partial")
        self.assertEqual(tof["diagnostics"][0]["code"], "multiple_output_writes")

    def test_ton_done_path_includes_a_completion_from_an_earlier_scan(self):
        result = analyze(Program([
            ["LD %I0.0", "S %Q0.0"],
            ["BLK %TM0", "LD %I0.0", "IN", "OUT_BLK", "LD Q", "S %Q0.0", "END_BLK"],
        ], timers={0: Timer("TON", 20)}))
        self.assertEqual(result["coverage"]["status"], "complete")
        self.assertEqual(result["diagnostics"][0]["certainty"], "potential")

    def test_two_direct_timer_samples_stay_outside_complete_analysis(self):
        result = analyze(Program([
            ["LD %TM0.Q", "S %Q0.0"],
            ["LDN %TM0.Q", "R %Q0.0"],
        ], timers={0: Timer("TON", 20)}))
        self.assertEqual(result["coverage"]["status"], "partial")
        self.assertTrue(any("multiple" in limit for limit in result["coverage"]["limits"]))

    def test_signed_word_snapshot_keeps_correlated_guards(self):
        result = analyze(Program([
            ["LD 1", "[%MW1:=%MW0]"],
            ["LD [%MW1 < 0]", "S %Q0.0"],
            ["LD [%MW0 >= 0]", "R %Q0.0"],
        ]))
        self.assertEqual(result["diagnostics"], [])
        self.assertEqual(result["coverage"]["status"], "complete")

    def test_expansion_pack_keeps_input_and_enable_guards_on_readback(self):
        program = Program([
            ["LD %S13", "[%Q1.0:16:=0]"],
            ["LD 1", "[%MW20:=0]"],
            ["LD 1", "[%MW21:=%I0.0:16]"],
            ["LD %I0.16", "[%MW20:=%MW21]"],
            ["LD 1", "[%Q1.0:16:=%MW20]"],
            ["LD %Q1.8", "S %Q0.0"],
            ["LDN %I0.8", "ORN %I0.16", "R %Q0.0"],
            ["LD %Q1.15", "S %Q0.1"],
            ["LD %I0.15", "AND %I0.16", "R %Q0.1"],
        ], tm3dq16t=True, metadata={"rung_origins": [{"generated": "run initialization"}] + [{} for _ in range(8)]})
        validate(program)
        result = analyze(program, native=True)
        self.assertEqual(result["coverage"]["status"], "complete", result)
        self.assertEqual([(row["resource"], row["certainty"]) for row in result["diagnostics"]],
                         [("%Q0.1", "potential")])

    def test_partial_pack_zero_extends_to_dword_and_preserves_bit_order(self):
        program = Program([
            ["LD 1", "[%MD20:=-1]"],
            ["LD 1", "[%MD20:=%I0.8:2]"],
            ["LD 1", "[%M32:32:=%MD20]"],
            ["LD %M32", "S %Q0.0"],
            ["LDN %I0.8", "R %Q0.0"],
            ["LD %M33", "S %Q0.1"],
            ["LD %I0.9", "R %Q0.1"],
            ["LD %M34", "OR %M63", "S %Q0.2"],
            ["LD 1", "R %Q0.2"],
        ])
        validate(program)
        result = analyze(program)
        self.assertEqual(result["coverage"]["status"], "complete", result)
        self.assertEqual([(row["resource"], row["certainty"]) for row in result["diagnostics"]],
                         [("%Q0.1", "potential")])

    def test_indexed_word_carrier_remains_incomplete_for_packed_outputs(self):
        program = Program([["LD 1", "[%Q0.0:16:=%MW20[%MW4]]"]])
        validate(program)
        result = analyze(program)
        self.assertEqual(result["coverage"]["status"], "partial", result)

    def test_signed_word_guard_observes_overlapping_dword_write(self):
        result = analyze(Program([
            ["LD [%MW1 < 0]", "S %Q0.0"],
            ["LD 1", "[%MD0:=65536]"],
            ["LD [%MW1 >= 0]", "R %Q0.0"],
        ]))
        self.assertEqual(result["coverage"]["status"], "complete")
        self.assertEqual(result["diagnostics"][0]["certainty"], "potential")

    def test_signed_dword_guards_prove_the_runtime_divisor_nonzero(self):
        result = analyze(Program([
            ["LD 1", "[%MD22:=%MD20]"],
            ["LD [%MD22<0]", "[%MD30:=1 / %MD20]"],
            ["LD [%MD22>0]", "[%MD32:=1 REM %MD20]"],
        ]))
        self.assertEqual(result["coverage"]["status"], "complete")
        self.assertEqual(result["diagnostics"], [])

    def test_dword_guard_cannot_hide_intervening_high_word_write(self):
        result = analyze(Program([
            ["LD [%MD20<>0]", "ST %M10"],
            ["LD %I0.0", "[%MW21:=0]"],
            ["LD %M10", "[%MD30:=1 / %MD20]"],
        ]))
        self.assertEqual(result["coverage"]["status"], "complete")
        warning, = result["diagnostics"]
        self.assertEqual((warning["resource"], warning["certainty"]), ("%MD30", "potential"))
        self.assertEqual(warning["locations"][0]["rung"], 3)

    def test_signed_dword_relations_keep_exclusive_paths_with_aliases(self):
        for right in (21, 22):
            with self.subTest(right=right):
                result = analyze(Program([
                    [f"LD [%MD20<%MD{right}]", "S %Q0.0"],
                    [f"LD [%MD20>=%MD{right}]", "R %Q0.0"],
                ]))
                self.assertEqual(result["coverage"]["status"], "complete")
                self.assertEqual(result["diagnostics"], [])

    def test_indexed_word_write_cannot_leave_old_comparison_facts(self):
        result = analyze(Program([
            ["LD 1", "[%MW2:=0]"],
            ["LD 1", "[%MW0[%MW1]:=7]"],
            ["LD [%MW2=7]", "S %Q0.0"],
            ["LD [%MW2=7]", "R %Q0.0"],
        ]))
        self.assertEqual(result["coverage"]["status"], "partial")
        self.assertTrue(any("indexed word" in limit for limit in result["coverage"]["limits"]))
        self.assertEqual(result["diagnostics"][0]["certainty"], "potential")

    def test_expression_edges_use_the_updated_history_at_the_next_visit(self):
        # Raw abstract execution isolates the repeated history transition. The
        # normal compiler separately rejects duplicated static edge identities.
        result = analyze(Program([
            ["LD %I0.0", "RISING0", "S %Q0.0"],
            ["LD %I0.0", "RISING0", "R %Q0.0"],
        ]))
        self.assertEqual(result["diagnostics"], [])

    def test_live_input_and_unsupported_instruction_scopes_are_partial(self):
        live = analyze(Program(
            [["LD %I0.0", "S %Q0.0"], ["LDN %I0.0", "R %Q0.0"]],
            boolean=BooleanConfig(input_image_stable=False),
        ))
        self.assertEqual(live["coverage"]["status"], "partial")
        self.assertTrue(any("input image" in limit for limit in live["coverage"]["limits"]))
        unknown = analyze(Program([["LD 1", "RTC_EXEC unknown"]]))
        self.assertEqual(unknown["coverage"]["status"], "partial")

    def test_loop_bound_is_explicit_in_the_report(self):
        result = analyze(Program([
            ["%L0:", "LD 1", "ST %Q0.0"],
            ["LD %I0.1", "JMPC %L0"],
            ["LD 0", "ST %Q0.0"],
        ]))
        self.assertEqual(result["coverage"]["status"], "partial")
        self.assertTrue(any("backward" in limit for limit in result["coverage"]["limits"]))
        warning, = result["diagnostics"]
        self.assertEqual(warning["certainty"], "potential")
