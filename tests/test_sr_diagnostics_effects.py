"""Exercise call-local returns, diagnostic identity and bounded SR expansion."""

import unittest
from unittest.mock import patch

from m200.il import Machine, validate
from m200.model import Program, SubroutineDefinition
from m200.source_diagnostics import (
    SIMULATOR_S18_DIAGNOSTIC,
    SIMULATOR_WORD_SIGN_DIAGNOSTIC,
    analyze,
)


def with_leaf(master, leaf):
    program = Program(master, subroutines={
        63: SubroutineDefinition(63, "DIAGNOSTIC_LEAF", 2, leaf),
    })
    validate(program)
    return program


class SubroutineDiagnosticEffectsTests(unittest.TestCase):
    def test_caller_can_clear_overflow_after_a_local_end(self):
        leaf = [
            ["LD 1", "[%MD24:=2147483647]"],
            ["LD 1", "[%MD20:=%MD24 + 1]"],
            ["END"],
            ["LD 1", "S %Q0.2"],
        ]
        for cleared in (False, True):
            with self.subTest(cleared=cleared):
                master = [["LD %S18", "ST %Q0.0"], ["LD 1", "SR63"]]
                if cleared:
                    master.append(["LD 1", "R %S18"])
                master.append(["LD 1", "ST %Q0.1"])
                program = with_leaf(master, leaf)
                machine = Machine(program)
                self.assertEqual(machine.step({})[:3], [False, True, False])
                self.assertEqual(machine.step({})[:3], [not cleared, True, False])
                result = analyze(program, native=True)
                self.assertEqual(result["coverage"]["status"], "complete")
                if cleared:
                    self.assertEqual(result["diagnostics"], [])
                else:
                    finding, = result["diagnostics"]
                    self.assertEqual(finding["code"], SIMULATOR_S18_DIAGNOSTIC)
                    self.assertIn("earlier scan", finding["message"])
                    self.assertEqual(finding["locations"], [
                        {"subroutine": 63, "rung": 2, "instruction": 2},
                        {"rung": 1, "instruction": 1},
                    ])

    def test_complementary_calls_join_risks_at_the_same_static_word_contact(self):
        program = with_leaf([
            ["LD 1", "[%MW20:=-1]"],
            ["LD %I0.0", "SR63"],
            ["LDN %I0.0", "SR63"],
        ], [["LD [%MW20<0]", "S %Q0.0"]])
        for value in (False, True):
            with self.subTest(value=value):
                self.assertTrue(Machine(program).step({0: value})[0])
        result = analyze(program, native=True)
        self.assertEqual(result["coverage"]["status"], "complete")
        finding, = result["diagnostics"]
        self.assertEqual((finding["code"], finding["certainty"]),
                         (SIMULATOR_WORD_SIGN_DIAGNOSTIC, "guaranteed"))
        self.assertEqual(finding["locations"], [
            {"subroutine": 63, "rung": 1, "instruction": 1},
        ])

    def test_expanded_calls_cannot_bypass_the_analysis_budget(self):
        program = with_leaf([
            ["LD 1", "SR63"], ["LD 1", "SR63"],
        ], [["LD 1", "S %Q0.0"], ["LD 1", "ST %M20"]])
        complete = analyze(program)
        self.assertEqual(complete["coverage"]["status"], "complete")
        finding, = complete["diagnostics"]
        self.assertEqual((finding["code"], finding["certainty"]),
                         ("multiple_output_writes", "guaranteed"))
        with patch("m200.source_diagnostics.SCAN_ANALYSIS_INSTRUCTION_LIMIT", 8):
            bounded = analyze(program)
        self.assertEqual(bounded["coverage"]["status"], "partial")
        self.assertTrue(any("budget" in limit for limit in bounded["coverage"]["limits"]))
        self.assertEqual(bounded["diagnostics"], [])
