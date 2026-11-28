"""Validate the supported peephole semantics against deliberate mutations."""

import unittest
from unittest.mock import patch

from m200.emission_cleanup import join_literal_word_pairs
from m200.il import Machine
from m200.model import CompileError, Program, Timer
from m200.numeric import Number
from m200.scalar_numeric import Indeterminate
from m200.proof_replay import replay_proof
from m200.series_proof import accept_rewrite, prove_scan_capture, prove_series, prove_transfer


class SeriesProofTests(unittest.TestCase):
    def test_forward_jump_phase_dispatch_keeps_first_fault_and_ordered_writes(self):
        first = ["LD [%MW50=1]", "AND( %I0.1", "ORN %I0.2", "ORN %I0.0", ")", "[%MW0:=3]"]
        second = ["LD [%MW50=2]", "AND( %I0.0", "ORN %I0.2", "ORN %I0.1", ")", "[%MW0:=3]"]
        tail = ["LD %I0.3", "ST %Q0.1"]
        original = [first, second, tail]
        candidate = [
            ["LD [%MW50=1]", "JMPC %L0"], second, ["LD 1", "JMPC %L1"],
            ["%L0:", "LD [%MW50<>1]", "JMPC %L1"], first, ["%L1:", *tail],
        ]
        scope = {"forward_jumps": True}
        self.assertEqual(prove_series(original, candidate).status, "inconclusive")
        self.assertEqual(prove_series(original, candidate, **scope).status, "proved")

        # Jumping ahead of the first word read can hide its diagnostic even
        # if the skipped branch would never have changed the output.
        mutant = [["LD 1", "JMPC %L1"], *candidate[1:]]
        proof = prove_series(original, mutant, **scope)
        self.assertEqual((proof.status, proof.reason), ("disproved", "first read fault changes"))
        self.assertEqual(proof.counterexample["original"]["fault"], "%MW50")
        self.assertIsNone(proof.counterexample["candidate"]["fault"])
        report = {}
        accept_rewrite(report, proof, original, mutant, **scope)
        self.assertEqual(replay_proof(report["counterexamples"][0])["status"], "counterexample_reproduced")

    def test_forward_jump_merge_keeps_conditional_word_and_bit_images(self):
        original = [
            ["LD %I0.0", "[%MW2:=3]"], ["LDN %I0.0", "[%MW2:=4]"],
            ["LD [%MW2=3]", "ST %Q0.0"], ["LD %I0.1", "ST %Q0.1"],
        ]
        candidate = [
            ["LD %I0.0", "JMPCN %L0"], ["LD 1", "[%MW2:=3]"],
            ["LD 1", "JMPC %L1"], ["%L0:", "LD 1", "[%MW2:=4]"],
            ["%L1:", "LD [%MW2=3]", "ST %Q0.0"], ["LD %I0.1", "ST %Q0.1"],
        ]
        self.assertEqual(prove_series(original, candidate, forward_jumps=True).status, "proved")
        changed = [*candidate[:3], ["%L0:", "LD 1", "[%MW2:=3]"], *candidate[4:]]
        proof = prove_series(original, changed, forward_jumps=True)
        self.assertEqual(proof.status, "disproved")
        self.assertFalse(proof.counterexample["state"]["bits"]["%I0.0"])

    def test_forward_jump_proof_refuses_unknown_and_backward_destinations(self):
        for rungs in (
            [["LD 1", "JMPC %L1"], ["LD 0", "ST %Q0.0"]],
            [["%L0:", "LD 1", "ST %Q0.0"], ["LD 0", "JMPC %L0"]],
            [["LD 1", "JMPC %L0"], ["%L0:", "LD 0", "ST %Q0.0"], ["%L0:", "LD 1", "ST %Q0.0"]],
            [["LD 1", "JMPC %L64"], ["LD 0", "ST %Q0.0"]],
            [["LD 1", "JMPC %L0", "ST %Q0.0"], ["%L0:", "LD 1", "ST %Q0.0"]],
        ):
            with self.subTest(rungs=rungs):
                self.assertEqual(prove_series(rungs, rungs, forward_jumps=True).status, "inconclusive")

    def test_parallel_inputs_keep_first_word_comparison_fault_and_full_write(self):
        original = [
            ["LD %I0.2", "AND %I0.0", "ANDN %I0.1", "STN %M0"],
            ["LD [%MW20=1]", "AND %M0", "[%MW21:=3]"],
        ]
        candidate = [[
            "LD [%MW20=1]", "AND( %I0.1", "ORN %I0.2", "ORN %I0.0", ")", "[%MW21:=3]",
        ]]
        scope = {"private_bits": ["%M0"], "dead_bits": ["%M0"]}
        self.assertEqual(prove_series(original, candidate, **scope).status, "proved")
        short_circuited = [original[0], ["LD %M0", "AND [%MW20=1]", "[%MW21:=3]"]]
        counterexample = prove_series(original, short_circuited, **scope).counterexample
        self.assertEqual(counterexample["original"]["fault"], "%MW20")
        self.assertIsNone(counterexample["candidate"]["fault"])
        wrong_contact = [[*candidate[0][:3], "OR %I0.0", *candidate[0][4:]]]
        self.assertEqual(prove_series(original, wrong_contact, **scope).status, "disproved")

    def test_one_bit_to_word_preserves_value_flags_and_fault_before_the_store(self):
        original = [["LD %M0", "[%MW20:=1]"], ["LDN %M0", "[%MW20:=0]"]]
        candidate = [["LD 1", "[%MW20:=%M0:1]"]]
        self.assertEqual(prove_series(original, candidate).status, "proved")
        mutant = [["LD 1", "[%MW20:=%M8:1]"]]
        self.assertEqual(prove_series(original, mutant).status, "disproved")
        for rungs in (original, candidate):
            machine = Machine(Program(rungs))
            machine.words[20] = 65535
            machine.memory[1] = True
            machine.arithmetic.overflow = True
            machine.indeterminate_bits["%M0"] = Indeterminate("unavailable Boolean")
            with self.assertRaisesRegex(CompileError, "unavailable Boolean"):
                machine.step()
            self.assertEqual(machine.words[20], 65535)
            self.assertTrue(machine.arithmetic.overflow)
            machine.indeterminate_bits.clear()
            machine.step()
            self.assertEqual(machine.words[20], 0)
            self.assertTrue(machine.arithmetic.overflow)

    def test_sampled_request_literal_rejects_wrong_and_held_second_inputs(self):
        edges = [["LDR %I0.0", "ST %M0"], ["LDR %I0.1", "ST %M1"]]
        exclusive = ["LD %I0.0", "AND %I0.1", "STN %M2"]
        directions = [["LD %M2", "AND %M0", "[%MW20:=1]"],
                      ["LD %M2", "AND %M1", "[%MW20:=2]"]]
        either_edge = ["LD %M0", "OR %M1", "AND %M2", "ST %M3"]
        default = ["LD %M3", "[%MW20:=1]"]
        override = ["LD %M3", "AND %I0.1", "[%MW20:=2]"]
        scope = {"private_bits": ["%M3"], "private_words": ["%MW20"]}
        original = [*edges, exclusive, *directions, either_edge]
        candidate = [*edges, exclusive, either_edge, default, override]
        self.assertEqual(prove_series(original, candidate, **scope).status, "proved")
        self.assertEqual(prove_series(original, candidate, private_bits=["%M3"]).reason,
                         "public write order changes")

        wrong_input = [*candidate[:-1], ["LD %M3", "AND %I0.2", "[%MW20:=2]"]]
        unguarded = ["LD 1", "ST %M2"]
        mutations = [
            (original, wrong_input, {}, {0: True, 2: True}, (1, 2)),
            ([*edges, unguarded, *directions, either_edge],
             [*edges, unguarded, either_edge, default, override], {1: True}, {0: True, 1: True}, (1, 2)),
        ]
        for before, after, previous, inputs, expected in mutations:
            with self.subTest(inputs=inputs):
                proof = prove_series(before, after, **scope)
                self.assertEqual(proof.reason, "final word image changes", proof)
                actual = []
                for rungs in (before, after):
                    machine = Machine(Program(rungs))
                    machine.begin_master_cycle(previous)
                    machine.step(inputs)
                    actual.append(machine.words[20])
                self.assertEqual(tuple(actual), expected)

    def test_raw_two_input_bits_to_word_preserve_order_and_clear_the_upper_bits(self):
        original = [["LD 1", "[%MW20:=%I0.0:2]"]]
        scalar = [
            ["LDN %I0.0", "ANDN %I0.1", "[%MW20:=0]"],
            ["LD %I0.0", "ANDN %I0.1", "[%MW20:=1]"],
            ["LDN %I0.0", "AND %I0.1", "[%MW20:=2]"],
            ["LD %I0.0", "AND %I0.1", "[%MW20:=3]"],
        ]
        self.assertEqual(prove_series(original, scalar).status, "proved")
        reversed_bits = [*scalar[:1], [*scalar[1][:-1], "[%MW20:=2]"],
                         [*scalar[2][:-1], "[%MW20:=1]"], scalar[-1]]
        self.assertEqual(prove_series(original, reversed_bits).status, "disproved")
        longer = prove_series([["LD 1", "[%MW20:=%I0.0:3]"]], scalar)
        self.assertEqual(longer.status, "disproved")
        self.assertTrue(longer.counterexample["state"]["bits"]["%I0.2"])

    def test_series_word_operations_must_preserve_the_reloaded_guard(self):
        addition = "[%MW20:=%MW21 + 1]"
        copy = "[%MW21:=%MW20]"
        for guard, status in (("LD %I0.0", "proved"), ("LD [%MW20=1]", "disproved")):
            with self.subTest(guard=guard):
                reference = [[guard, addition], [guard, copy]]
                candidate = [[guard, "OPER " + addition, copy]]
                proof = prove_series(reference, candidate, node_limit=8192, operation_limit=65536)
                self.assertEqual(proof.status, status)

    def test_ton_output_transfer_models_a_fault_between_two_coils(self):
        first = ["BLK %TM0", "LD %I0.0", "IN", "OUT_BLK", "LD Q", "ST %M0", "END_BLK"]
        second = ["BLK %TM1", "LDN %I0.0", "IN", "OUT_BLK", "LD Q", "ST %M1", "END_BLK"]
        writes = [["LD %M0", "S %M2"], ["LD %M1", "R %M2"]]
        scope = {"ton_indices": [0, 1], "private_bits": ["%M0", "%M1", "%M2"], "dead_bits": ["%M0", "%M1"]}
        packed = [[*first[:5], "S %M2", first[-1]], [*second[:5], "R %M2", second[-1]]]
        self.assertEqual(prove_series([first, second, *writes], packed, **scope).status, "proved")
        public = {**scope, "private_bits": ["%M0", "%M1"]}
        self.assertEqual(prove_series([first, second, *writes], packed, **public).reason,
                         "public write order changes")

        # The second timer can avoid the original coil write by faulting.
        second[1] = packed[1][1] = "LD %I0.0"
        original = [first, second, *writes]
        proof = prove_series(original, packed, **scope)
        self.assertEqual(proof.status, "disproved")
        witness = proof.counterexample
        self.assertEqual(witness["original"]["fault"], "%TM1.P")
        self.assertEqual(witness["candidate"]["fault"], "%TM1.P")
        self.assertEqual(witness["state"]["indeterminate"], ["%TM1.P"])
        for rungs, expected in ((original, False), (packed, True)):
            clock = Machine(Program(rungs, timers={i: Timer("TON", 0, 10) for i in (0, 1)}))
            clock.indeterminate_properties["%TM1.P"] = Indeterminate("invalid timer preset")
            with self.assertRaisesRegex(CompileError, "invalid timer preset"):
                clock.step({0: True})
            self.assertEqual(clock.memory[2], expected)

    def test_xor_guard_inside_ton_preserves_input_faults_and_public_writes(self):
        capture = ["LD %M0", "XOR %M1", "ST %M2"]
        timer = ["BLK %TM0", "LD %M2", "IN", "OUT_BLK", "LD Q", "ST %M2", "END_BLK"]
        output = ["LD %M2", "ST %Q0.0"]
        original = [capture, timer, output]
        combined = [[timer[0], *capture[:2], *timer[2:]], output]
        scope = {"ton_indices": [0], "private_bits": ["%M2"], "dead_bits": ["%M2"]}
        self.assertEqual(prove_series(original, combined, **scope).status, "proved")

        # With a reachable future read of this scratch, removing the first
        # write can change its value if the enabled preset traps.
        live = prove_series(original, combined, **{**scope, "dead_bits": []})
        self.assertEqual(live.status, "disproved")
        self.assertIn("%TM0.P", live.counterexample["state"]["indeterminate"])

        faulty = [[timer[0], capture[0], *timer[2:]], output]
        proof = prove_series(original, faulty, **scope)
        self.assertEqual((proof.status, proof.reason), ("disproved", "first read fault changes"))
        results = {}
        accept_rewrite(results, proof, original, faulty, **scope)
        replay = replay_proof(results["counterexamples"][0])
        self.assertEqual(replay["status"], "counterexample_reproduced")

    def test_packed_output_reset_proves_exact_bank_bits_and_order(self):
        scalar = [["LD %S13", f"R %Q1.{index}"] for index in range(16)]
        packed = [["LD %S13", "[%Q1.0:16:=0]"]]
        self.assertEqual(prove_series(scalar, packed).status, "proved")
        for candidate in (
            [["LD %S13", "[%Q1.0:16:=-32768]"]],
            [["LD %S13", "[%Q0.0:16:=0]"]],
            [["LD 1", "[%Q1.0:16:=0]"]],
            list(reversed(scalar)),
        ):
            with self.subTest(candidate=candidate):
                proof = prove_series(scalar, candidate)
                self.assertEqual(proof.status, "disproved")
                self.assertNotEqual(proof.counterexample["original"]["writes"],
                                    proof.counterexample["candidate"]["writes"])
        partial = [["LD %S13", "[%Q1.0:8:=0]"]]
        self.assertEqual(prove_series(scalar, partial).status, "inconclusive")

    def test_packed_output_word_requires_a_defined_carrier_and_preserves_output_bits(self):
        seed = ["LD 1", "[%MW4:=-32767]"]
        transfer = ["LD 1", "[%Q1.0:16:=%MW4]"]
        literal = ["LD 1", "[%Q1.0:16:=-32767]"]
        self.assertEqual(prove_series([seed, transfer], [seed, literal]).status, "proved")
        self.assertEqual(prove_series([["LD 0", transfer[1]]], []).status, "proved")
        proof = prove_series([transfer], [transfer])
        self.assertEqual((proof.status, proof.reason),
                         ("inconclusive", "packed output carrier may be indeterminate"))

        vm = Machine(Program([transfer], tm3dq16t=True))
        previous = [index % 2 == 0 for index in range(16)]
        vm.outputs[16:] = previous
        vm.indeterminate.words[4] = (1, "invalid carrier")
        self.assertEqual(vm.step()[16:], previous)
        with self.assertRaisesRegex(CompileError, "invalid carrier"):
            vm.read("%Q1.15", {})

    def test_input_only_ton_can_prove_reset_elision_and_still_observes_preset(self):
        disabled = ["BLK %TM0", "LD 0", "IN", "END_BLK"]
        conditional = ["BLK %TM0", "LD %I0.0", "IN", "END_BLK"]
        output = ["LD %I0.1", "ST %Q0.0"]
        original = [disabled, output]
        proof = prove_series(original, original, ton_indices=[0], run_resets=(["%Q0.0"], []))
        self.assertEqual(proof.status, "proved")
        mutant = prove_series(original, [conditional, output], ton_indices=[0])
        self.assertEqual((mutant.status, mutant.reason), ("disproved", "first read fault changes"))
        self.assertEqual(mutant.counterexample["candidate"]["fault"], "%TM0.P")

    def test_input_image_transfer_proves_short_circuit_and_detects_wrong_input(self):
        capture = ["LD %I0.0", "ST %M100000"]
        proof = prove_scan_capture(capture, [("ANDN %M100000", "ANDN %I0.0")], temporary="%M100000")
        self.assertEqual(proof.status, "proved")
        mutant = prove_scan_capture(capture, [("ANDN %M100000", "ANDN %I0.1")], temporary="%M100000")
        self.assertEqual(mutant.status, "disproved")
        state = mutant.counterexample["state"]["bits"]
        self.assertNotEqual(state["%I0.0"], state["%I0.1"])

    def test_timer_transfer_detects_changed_input_polarity_and_rejects_changed_block(self):
        first = ["LDN %I0.0", "ST %M100000"]
        second = ["BLK %TM0", "LD %M100000", "IN", "OUT_BLK", "LD Q", "ST %Q0.1", "END_BLK"]
        scope = {"temporary": "%M100000", "direction": "timer_input", "known_bits": ()}
        candidate = [second[0], first[0], *second[2:]]
        self.assertEqual(prove_transfer(first, second, candidate, **scope).status, "proved")
        reversed_input = [second[0], "LD %I0.0", *second[2:]]
        proof = prove_transfer(first, second, reversed_input, **scope)
        self.assertEqual(proof.status, "disproved")
        self.assertNotEqual(proof.counterexample["original"]["writes"], proof.counterexample["candidate"]["writes"])
        changed_block = ["BLK %TM1", *candidate[1:]]
        self.assertEqual(prove_transfer(first, second, changed_block, **scope).status, "inconclusive")

    def test_guard_chain_with_signed_word_comparison_is_proved(self):
        original = [
            ["LD %I0.0", "ANDN %I0.1", "ST %M100000"],
            ["LD %M100000", "AND [%MW40<0]", "ST %Q0.0"],
        ]
        candidate = [["LD %I0.0", "ANDN %I0.1", "AND [%MW40<0]", "ST %Q0.0"]]
        proof = prove_series(original, candidate, private_bits={"%M100000"}, dead_bits={"%M100000"})
        self.assertEqual(proof.status, "proved")
        self.assertIsNone(proof.counterexample)

    def test_eager_comparison_mutant_gives_a_replayable_fault(self):
        original = [["LD %I0.0", "AND [%MW0>0]", "ST %Q0.0"]]
        candidate = [["LD [%MW0>0]", "AND %I0.0", "ST %Q0.0"]]
        proof = prove_series(original, candidate)
        self.assertEqual(proof.status, "disproved")
        state = proof.counterexample["state"]
        self.assertFalse(state["bits"]["%I0.0"])
        self.assertIn("%MW0", state["indeterminate"])
        self.assertIsNone(proof.counterexample["original"]["fault"])
        self.assertEqual(proof.counterexample["candidate"]["fault"], "%MW0")
        before, after = [Machine(Program(rungs)) for rungs in (original, candidate)]
        for machine in (before, after):
            machine.words[0] = state["words"]["%MW0"] & 65535
            machine.indeterminate.write(0, 1, Indeterminate("counterexample"))
        self.assertFalse(before.step({0: False})[0])
        with self.assertRaisesRegex(CompileError, "counterexample"):
            after.step({0: False})

    def test_signed_comparator_mutant_gives_concrete_word_value(self):
        original = [["LD [%MW0<0]", "ST %Q0.0"]]
        candidate = [["LD [%MW0<=0]", "ST %Q0.0"]]
        proof = prove_series(original, candidate)
        self.assertEqual(proof.status, "disproved")
        state = proof.counterexample["state"]
        self.assertEqual(state["words"]["%MW0"], 0)
        self.assertNotIn("%MW0", state["indeterminate"])
        self.assertEqual(proof.counterexample["original"]["writes"], [["%Q0.0", False]])
        self.assertEqual(proof.counterexample["candidate"]["writes"], [["%Q0.0", True]])

    def test_signed_word_bounds_are_exact_and_both_operands_may_fault(self):
        for comparison, equivalent in (("< -32767", "= -32768"), ("> 32766", "= 32767")):
            original = [[f"LD [%MW0 {comparison}]", "ST %Q0.0"]]
            candidate = [[f"LD [%MW0 {equivalent}]", "ST %Q0.0"]]
            self.assertEqual(prove_series(original, candidate).status, "proved")

        original = [["LD [%MW0<%MW1]", "ST %Q0.0"]]
        candidate = [["LD [%MW1>%MW0]", "ST %Q0.0"]]
        proof = prove_series(original, candidate)
        self.assertEqual(proof.status, "disproved")
        self.assertEqual(proof.counterexample["state"]["indeterminate"], ["%MW0", "%MW1"])
        self.assertEqual(proof.counterexample["original"]["fault"], "%MW0")
        self.assertEqual(proof.counterexample["candidate"]["fault"], "%MW1")

    def test_signed_dword_uses_both_halves_and_the_i32_sign_bit(self):
        for comparison, equivalent in (("< -2147483647", "= -2147483648"),
                                       ("> 2147483646", "= 2147483647")):
            with self.subTest(comparison=comparison):
                original = [[f"LD [%MD4 {comparison}]", "ST %Q0.0"]]
                candidate = [[f"LD [%MD4 {equivalent}]", "ST %Q0.0"]]
                self.assertEqual(prove_series(original, candidate).status, "proved")
        for invalid in ("[%MD4=%MW5]", "[%MD4=2147483648]", "[%MD7999=0]"):
            rung = [[f"LD {invalid}", "ST %Q0.0"]]
            self.assertEqual(prove_series(rung, rung).status, "inconclusive")

    def test_short_circuit_dword_does_not_observe_a_poisoned_high_half(self):
        prefix = [["LD 1", "[%MW4:=0]"]]
        original = prefix + [["LD %I0.0", "AND [%MD4<0]", "ST %Q0.0"]]
        candidate = prefix + [["LD [%MD4<0]", "AND %I0.0", "ST %Q0.0"]]
        proof = prove_series(original, candidate)
        self.assertEqual(proof.status, "disproved")
        replay = proof.counterexample
        self.assertFalse(replay["state"]["bits"]["%I0.0"])
        self.assertTrue(replay["state"]["word_masks"]["%MW5"])
        self.assertIsNone(replay["original"]["fault"])
        self.assertEqual(replay["candidate"]["fault"], "%MD4")
        self.assertEqual(replay["candidate"]["fault_origin"], "%MW5")
        for rungs in (original, candidate):
            machine = Machine(Program(rungs))
            machine.indeterminate.words[5] = (replay["state"]["word_masks"]["%MW5"], "poison in high half")
            if rungs is original:
                self.assertFalse(machine.step()[0])
            else:
                with self.assertRaisesRegex(CompileError, "poison in high half"):
                    machine.step()

    def test_dword_numeric_proof_preserves_wrap_and_sticky_overflow(self):
        for expression, value in (("%MD4 + 1", -2147483648),
                                  ("-2147483648 / -1", -2147483648),
                                  ("-2147483648 REM -1", 0)):
            with self.subTest(expression=expression):
                prefix = [["LD 1", "[%MD4:=2147483647]"]]
                operation = ["LD %I0.0", f"[%MD4:={expression}]"]
                original = prefix + [operation]
                self.assertEqual(prove_series(original, original).status, "proved")
                candidate = prefix + [["LD %I0.0", f"[%MD4:={value}]"]]
                proof = prove_series(original, candidate)
                self.assertEqual((proof.status, proof.reason), ("disproved", "final bit image changes"))
                self.assertTrue(proof.counterexample["original"]["bits"]["%S18"])
                self.assertFalse(proof.counterexample["candidate"]["bits"]["%S18"])
                machine = Machine(Program(original))
                machine.step({0: True})
                self.assertEqual(machine.read_number(Number("i32", "%MD4")), value)
                self.assertTrue(machine.arithmetic.overflow)

    def test_subtracting_the_signed_minimum_wraps_and_checks_overflow(self):
        for kind, bank, minimum in (("i16", "MW", -32768), ("i32", "MD", -2147483648)):
            target = f"%{bank}4"
            for input_value, result, overflow in ((-1, -minimum - 1, False), (0, minimum, True)):
                with self.subTest(kind=kind, input_value=input_value):
                    prefix = [["LD 1", f"[{target}:={input_value}]"]]
                    original = [*prefix, ["LD 1", f"[{target}:={target} - {minimum}]"]]
                    candidate = [*prefix, ["LD 1", f"[{target}:={result}]"]]
                    proof = prove_series(original, candidate)
                    self.assertEqual(proof.status, "disproved" if overflow else "proved")
                    if overflow:
                        self.assertTrue(proof.counterexample["original"]["bits"]["%S18"])
                    machine = Machine(Program(original))
                    machine.step()
                    self.assertEqual(machine.read_number(Number(kind, target)), result)
                    self.assertEqual(machine.arithmetic.overflow, overflow)

    def test_guarded_overflow_clear_cannot_move_after_subtraction(self):
        seed = ["LD 1", "[%MW20:=-32768]"]
        clear = ["LD %I0.1", "R %S18"]
        subtract = ["LD %I0.0", "[%MW21:=%MW20 - 1]"]
        read = ["LD %S18", "ST %Q0.0"]
        original = [seed, clear, subtract, read]
        candidate = [seed, subtract, clear, read]

        proof = prove_series(original, candidate)
        self.assertEqual((proof.status, proof.reason), ("disproved", "final bit image changes"))
        self.assertTrue(proof.counterexample["state"]["bits"]["%I0.0"])
        self.assertTrue(proof.counterexample["state"]["bits"]["%I0.1"])
        self.assertTrue(proof.counterexample["original"]["bits"]["%Q0.0"])
        self.assertFalse(proof.counterexample["candidate"]["bits"]["%Q0.0"])
        self.assertEqual(prove_series(original, original).status, "proved")

    def test_literal_minus_storage_preserves_signed_wrap_and_overflow(self):
        for kind, bank, minimum in (("i16", "MW", -32768), ("i32", "MD", -2147483648)):
            maximum = -minimum - 1
            cell = f"%{bank}4"
            for left, right, result, overflow in (
                (1, 1, 0, False), (-1, minimum, maximum, False),
                (0, minimum, minimum, True), (minimum, 1, maximum, True),
                (maximum, -1, minimum, True), (minimum, minimum, 0, False),
            ):
                with self.subTest(kind=kind, left=left, right=right):
                    seed = ["LD 1", f"[{cell}:={right}]"]
                    fragment = [seed, ["LD 1", f"[{cell}:={left} - {cell}]"]]
                    literal = [seed, ["LD 1", f"[{cell}:={result}]"]]
                    proof = prove_series(fragment, literal)
                    self.assertEqual(proof.status, "disproved" if overflow else "proved")
                    if overflow:
                        self.assertEqual(proof.reason, "final bit image changes")
                        self.assertTrue(proof.counterexample["original"]["bits"]["%S18"])
                        self.assertEqual(proof.counterexample["original"]["raw_words"],
                                         proof.counterexample["candidate"]["raw_words"])
                    machine = Machine(Program(fragment))
                    machine.step()
                    self.assertEqual(machine.read_number(Number(kind, cell)), result)
                    self.assertEqual(machine.arithmetic.overflow, overflow)

    def test_other_system_flag_writes_stay_outside_series_proof(self):
        for store in ("ST %S18", "STN %S18", "S %S18", "ST %S17", "S %S17", "R %S20"):
            with self.subTest(store=store):
                fragment = [["LD 1", store]]
                self.assertEqual(prove_series(fragment, fragment).status, "inconclusive")

    def test_word_to_word_arithmetic_preserves_signed_wrap_and_overflow(self):
        for kind, bank, minimum in (("i16", "MW", -32768), ("i32", "MD", -2147483648)):
            maximum = -minimum - 1
            left, right, target = (f"%{bank}{start}" for start in (4, 6, 8))
            for op, a, b, expected, overflow in (
                ("+", -7, 3, -4, False), ("+", maximum, 1, minimum, True),
                ("-", -7, -3, -4, False), ("-", minimum, 1, maximum, True),
                ("-", 0, minimum, minimum, True), ("-", minimum, minimum, 0, False),
            ):
                with self.subTest(kind=kind, op=op, left=a, right=b):
                    seed = [["LD 1", f"[{left}:={a}]"], ["LD 1", f"[{right}:={b}]"]]
                    original = [*seed, ["LD 1", f"[{target}:={left} {op} {right}]"]]
                    candidate = [*seed, ["LD 1", f"[{target}:={expected}]"]]
                    proof = prove_series(original, candidate)
                    self.assertEqual(proof.status, "disproved" if overflow else "proved")
                    if overflow:
                        self.assertEqual(proof.reason, "final bit image changes")
                        self.assertTrue(proof.counterexample["original"]["bits"]["%S18"])
                        self.assertEqual(proof.counterexample["original"]["raw_words"],
                                         proof.counterexample["candidate"]["raw_words"])
                    vm = Machine(Program(original))
                    vm.step()
                    self.assertEqual(vm.read_number(Number(kind, target)), expected)
                    self.assertEqual(vm.arithmetic.overflow, overflow)

    def test_word_logic_matches_defined_signed_bits_without_changing_flags(self):
        prefix = [["LD 1", "[%MW4:=-166]"], ["LD 1", "[%MW5:=240]"]]
        for operator, expression, expected in (
            ("AND", "%MW4 AND %MW5", 80),
            ("OR", "%MW4 OR %MW5", -6),
            ("XOR", "%MW4 XOR %MW5", -86),
            ("NOT", "NOT(%MW4)", 165),
        ):
            with self.subTest(operator=operator):
                actual = [*prefix, ["LD %I0.0", f"[%MW8:={expression}]"],
                          ["LD %S17", "ST %Q0.0"], ["LD %S18", "ST %Q0.1"]]
                equivalent = [*prefix, ["LD %I0.0", f"[%MW8:={expected}]"], *actual[-2:]]
                self.assertEqual(prove_series(actual, equivalent).status, "proved")
                machine = Machine(Program(actual))
                machine.arithmetic.carry = machine.arithmetic.overflow = True
                self.assertEqual(machine.step({0: True})[:2], [True, True])
                self.assertEqual(machine.read_number(Number("i16", "%MW8")), expected)

    def test_commuting_word_logic_can_change_the_first_indeterminate_origin(self):
        suffix = [["LD [%MW8=0]", "ST %Q0.0"]]
        original = [["LD 1", "[%MW8:=%MW4 AND %MW5]"], *suffix]
        mutant = [["LD 1", "[%MW8:=%MW5 AND %MW4]"], *suffix]
        proof = prove_series(original, mutant)
        self.assertEqual((proof.status, proof.reason), ("disproved", "first read fault changes"))
        self.assertEqual(proof.counterexample["original"]["fault_origin"], "%MW4")
        self.assertEqual(proof.counterexample["candidate"]["fault_origin"], "%MW5")
        checks = {}
        accept_rewrite(checks, proof, original, mutant)
        self.assertEqual(replay_proof(checks["counterexamples"][0])["status"], "counterexample_reproduced")

    def test_zero_mask_does_not_repair_indeterminate_word(self):
        tail = ["LD [%MW8=0]", "ST %Q0.0"]
        original = [["LD 1", "[%MW8:=%MW4 AND 0]"], tail]
        mutant = [["LD 1", "[%MW8:=0]"], tail]
        proof = prove_series(original, mutant)
        self.assertEqual((proof.status, proof.reason), ("disproved", "first read fault changes"))
        self.assertEqual(proof.counterexample["original"]["fault_origin"], "%MW4")
        self.assertEqual(proof.counterexample["original"]["word_masks"]["%MW8"], 65535)
        self.assertIsNone(proof.counterexample["candidate"]["fault"])

    def test_shift_carry_is_a_public_effect_even_when_the_result_matches(self):
        prefix = [["LD 1", "[%MW4:=-32768]"], ["LD 1", "R %S17"]]
        original = [*prefix, ["LD 1", "[%MW8:=SHL(%MW4,1)]"]]
        mutant = [*prefix, ["LD 1", "[%MW8:=0]"]]
        proof = prove_series(original, mutant)
        self.assertEqual((proof.status, proof.reason), ("disproved", "final bit image changes"))
        witness = proof.counterexample
        self.assertEqual(witness["original"]["raw_words"], witness["candidate"]["raw_words"])
        self.assertEqual(witness["original"]["writes"][-2], ["%S17", True])
        self.assertFalse(witness["candidate"]["bits"]["%S17"])
        report = {}
        accept_rewrite(report, proof, original, mutant)
        replay = replay_proof(report["counterexamples"][0])
        self.assertEqual(replay["status"], "counterexample_reproduced")

    def test_shifts_and_rotations_preserve_replaced_and_retained_carry(self):
        from m200.numeric import evaluate

        for kind, bank, width in (("i16", "MW", 16), ("i32", "MD", 32)):
            for stem in ("shl", "shr", "rol", "ror"):
                for distance in (1, width - 1, width):
                    with self.subTest(kind=kind, op=stem, distance=distance):
                        for operand in (0, -1, -(1 << (width - 1))):
                            target, source = f"%{bank}8", f"%{bank}4"
                            original = [["LD 1", f"[{source}:={operand}]"],
                                        ["LD %I0.0", f"[{target}:={stem.upper()}({source},{distance})]"],
                                        ["LD %S17", "ST %Q0.0"]]
                            expected = evaluate(f"{stem}_{kind}", [operand, distance], kind)
                            new_bit = width - distance if stem in ("shl", "rol") else distance - 1
                            carry = bool(operand & (1 << new_bit))
                            comparison = [original[0], ["LD %I0.0", "R %S17"],
                                          ["LD %I0.0", f"[{target}:={expected}]"], original[-1]]
                            proof = prove_series(original, comparison)
                            self.assertEqual(proof.status, "disproved" if carry else "proved")
                            if carry:
                                self.assertEqual(proof.reason, "final bit image changes")
                                self.assertEqual(proof.counterexample["original"]["raw_words"],
                                                 proof.counterexample["candidate"]["raw_words"])
                            vm = Machine(Program(original))
                            vm.arithmetic.carry = True
                            self.assertTrue(vm.step({0: False})[0])
                            self.assertEqual(vm.read_number(Number(kind, target)), 0)
                            self.assertEqual(vm.step({0: True})[0], carry)
                            self.assertEqual(vm.read_number(Number(kind, target)), expected)

    def test_commuting_addition_changes_the_first_indeterminate_origin(self):
        seed = ["LD 1", "[%MW6:=123]"]
        read = ["LD [%MW6=0]", "ST %Q0.0"]
        original = [seed, ["LD 1", "[%MW6:=%MW4 + %MW5]"], read]
        candidate = [seed, ["LD 1", "[%MW6:=%MW5 + %MW4]"], read]
        proof = prove_series(original, candidate)
        self.assertEqual((proof.status, proof.reason), ("disproved", "first read fault changes"))
        witness = proof.counterexample
        for rungs, lane, origin in ((original, "original", "%MW4"), (candidate, "candidate", "%MW5")):
            self.assertEqual(witness[lane]["fault_origin"], origin)
            self.assertEqual(witness[lane]["raw_words"]["%MW6"], 123)
            self.assertEqual(witness[lane]["word_masks"]["%MW6"], 65535)
            vm = Machine(Program(rungs))
            for address, mask in witness["state"]["word_masks"].items():
                if mask:
                    vm.indeterminate.words[int(address[3:])] = (mask, address)
            with self.assertRaisesRegex(CompileError, origin):
                vm.step()
            self.assertEqual(vm.words[6], 123)

    def test_dword_arithmetic_proof_preserves_first_invalid_half_and_raw_backing(self):
        prefix = [["LD 1", "[%MW4:=0]"], ["LD 1", "[%MD6:=305419896]"]]
        copy = [["LD 1", "[%MD8:=%MD6]"], ["LD [%MD8=0]", "ST %Q0.0"]]
        original = prefix + [["LD 1", "[%MD6:=%MD4 / 0]"]] + copy
        mutant = prefix + [["LD 1", "[%MD6:=1 / 0]"]] + copy
        proof = prove_series(original, mutant)
        self.assertEqual((proof.status, proof.reason), ("disproved", "first read fault changes"))
        state = proof.counterexample["state"]
        self.assertTrue(state["word_masks"]["%MW5"])
        for rungs, variant, reason in ((original, "original", "%MW5"), (mutant, "candidate", "integer division by zero")):
            observed = proof.counterexample[variant]
            self.assertEqual((observed["fault"], observed["fault_origin"]), ("%MD8", reason))
            self.assertEqual([observed["raw_words"][word] for word in ("%MW8", "%MW9")], [0x5678, 0x1234])
            self.assertEqual([observed["word_masks"][word] for word in ("%MW8", "%MW9")], [65535, 65535])
            machine = Machine(Program(rungs))
            machine.indeterminate.words[5] = (state["word_masks"]["%MW5"], "%MW5")
            with self.assertRaisesRegex(CompileError, reason):
                machine.step()
            self.assertEqual(machine.words[8:10], [0x5678, 0x1234])
            self.assertEqual(machine.arithmetic.overflow, variant == "candidate")

    def test_sampled_input_edge_mutant_gives_a_replayable_counterexample(self):
        original = [["LDR %I0.0", "ST %Q0.0"]]
        candidate = [["LDF %I0.0", "ST %Q0.0"]]
        proof = prove_series(original, candidate)
        self.assertEqual(proof.status, "disproved")
        replay = proof.counterexample
        for rungs, name in ((original, "original"), (candidate, "candidate")):
            machine = Machine(Program(rungs))
            machine.edge_previous.update(replay["state"]["input_edge_previous"])
            actual = machine.step({0: replay["state"]["bits"]["%I0.0"]})[0]
            self.assertEqual(actual, replay[name]["writes"][0][1])

    def test_swapped_public_writes_are_observable_even_with_same_final_image(self):
        original = [["LD 1", "ST %M0"], ["LD 1", "ST %M1"]]
        proof = prove_series(original, original[::-1])
        self.assertEqual(proof.status, "disproved")
        self.assertEqual(proof.counterexample["original"]["bits"], proof.counterexample["candidate"]["bits"])
        self.assertEqual(proof.counterexample["original"]["writes"], [["%M0", True], ["%M1", True]])
        self.assertEqual(proof.counterexample["candidate"]["writes"], [["%M1", True], ["%M0", True]])

    def test_two_coils_can_share_a_saved_series_predicate(self):
        prefix = ["LD %I0.0", "AND [%MW20=1]", "AND %M3"]
        original = [[*prefix, "R %M0"], [*prefix, "S %M2"]]
        candidate = [[*prefix, "MPS", "R %M0", "MPP", "S %M2"]]
        self.assertEqual(prove_series(original, candidate).status, "proved")
        self.assertEqual(prove_series(original, [[*prefix, "R %M0", "S %M2"]]).status, "proved")
        other_shapes = (
            [[*prefix, "MPS", "R %M0", "MRD", "S %M2"]],
            [[*prefix, "MPS", "R %M0", "MPP", "AND %I0.1", "S %M2"]],
            [[*prefix, "R %M0", "AND %I0.1", "S %M2"]],
        )
        for shape in other_shapes:
            with self.subTest(shape=shape):
                self.assertEqual(prove_series(original, shape).status, "inconclusive")

    def test_shared_accumulator_cannot_ignore_a_guard_write_before_the_second_coil(self):
        original = [["LD %M3", "R %M3"], ["LD %M3", "S %M2"]]
        stacked = [["LD %M3", "MPS", "R %M3", "MPP", "S %M2"]]
        proof = prove_series(original, stacked)
        self.assertEqual(proof.status, "disproved")
        state = proof.counterexample["state"]
        self.assertTrue(state["bits"]["%M3"])
        for variant, rungs in (("original", original), ("candidate", stacked)):
            vm = Machine(Program(rungs))
            for address, value in state["bits"].items():
                vm.memory[int(address[2:])] = value
            vm.step()
            self.assertEqual(vm.memory[2], proof.counterexample[variant]["bits"]["%M2"])

    def test_literal_dword_write_produces_the_same_ordered_word_updates(self):
        original = [["LD %M0", "[%MW4:=21845]"], ["LD %M0", "[%MW5:=-21846]"]]
        packed = [["LD %M0", "[%MD4:=-1431677611]"]]
        observe = [["LD [%MW5=-21846]", "ST %Q0.0"]]
        self.assertEqual(prove_series(original + observe, packed + observe).status, "proved")
        self.assertEqual(prove_series(original[::-1], packed).status, "disproved")

    def test_wrong_half_of_dword_is_disproved_and_replayed_in_vm(self):
        original = [["LD %M0", "[%MW4:=1]"], ["LD %M0", "[%MW5:=-32768]"]]
        candidate = [["LD %M0", "[%MD4:=-2147418112]"]]
        proof = prove_series(original, candidate)
        self.assertEqual(proof.status, "disproved")
        replay = proof.counterexample
        self.assertTrue(replay["state"]["bits"]["%M0"])
        for rungs, name in ((original, "original"), (candidate, "candidate")):
            machine = Machine(Program(rungs))
            machine.memory[0] = True
            for address, value in replay["state"]["words"].items():
                machine.words[int(address[3:])] = value & 65535
            machine.arithmetic.carry = machine.arithmetic.overflow = True
            machine.step()
            self.assertEqual(
                [machine.read_number(Number("i16", f"%MW{i}")) for i in (4, 5)],
                [replay[name]["words"][f"%MW{i}"] for i in (4, 5)],
            )
            self.assertTrue(machine.arithmetic.carry and machine.arithmetic.overflow)

    def test_literal_store_removes_indeterminate_word_before_read(self):
        original = [["LD 1", "[%MW4:=0]"], ["LD [%MW4=0]", "ST %Q0.0"]]
        proof = prove_series(original, original[1:])
        self.assertEqual(proof.status, "disproved")
        self.assertIn("%MW4", proof.counterexample["state"]["indeterminate"])
        self.assertIsNone(proof.counterexample["original"]["fault"])
        self.assertEqual(proof.counterexample["candidate"]["fault"], "%MW4")

    def test_literal_outside_target_type_is_inconclusive(self):
        for rung in (["LD 1", "[%MW4:=32768]"], ["LD 1", "[%MD4:=2147483648]"]):
            self.assertEqual(prove_series([rung], [rung]).status, "inconclusive")

    def test_copy_proof_matches_partial_masks_and_their_origin(self):
        original = [
            ["LD %I0.0", "[%MW100000:=%MW4]"],
            ["LD %I0.0", "[%MW8:=%MW100000]"],
            ["LD %MW8:X3", "ST %Q0.0"],
        ]
        candidate = [["LD %I0.0", "[%MW8:=%MW4]"], original[-1]]
        scope = {"private_words": ["%MW100000"], "dead_words": ["%MW100000"]}
        self.assertEqual(prove_series(original, candidate, **scope).status, "proved")
        self.assertEqual(prove_series(original, candidate).status, "disproved")
        mutant = [["LD %I0.0", "[%MW8:=%MW5]"], original[-1]]
        fault = prove_series(original, mutant, **scope)
        self.assertEqual(fault.status, "disproved")
        self.assertIn("%MW8", fault.counterexample["original"]["word_masks"])
        self.assertNotEqual(fault.counterexample["original"], fault.counterexample["candidate"])

    def test_overlapping_dword_copy_snapshots_both_raw_cells_and_masks(self):
        original = [["LD 1", "[%MD1:=%MD0]"]]
        broken = [["LD 1", "[%MW1:=%MW0]"], ["LD 1", "[%MW2:=%MW1]"]]
        self.assertEqual(prove_series(original, original).status, "proved")
        proof = prove_series(original, broken)
        self.assertEqual(proof.status, "disproved")
        replay = proof.counterexample
        for rungs, name in ((original, "original"), (broken, "candidate")):
            machine = Machine(Program(rungs))
            for address, value in replay["state"]["words"].items():
                machine.words[int(address[3:])] = value & 65535
            for address, mask in replay["state"]["word_masks"].items():
                if mask:
                    machine.indeterminate.words[int(address[3:])] = (mask, address)
            machine.step()
            for address, raw in replay[name]["raw_words"].items():
                offset = int(address[3:])
                self.assertEqual(machine.words[offset], raw & 65535)
                self.assertEqual(machine.indeterminate.words.get(offset, (0,))[0],
                                 replay[name]["word_masks"][address])

    def test_real_storage_copies_are_raw_and_mixed_types_stay_outside_proof(self):
        original = [["LD 1", "[%MF10:=%MF2]"]]
        equivalent = [["LD 1", "[%MD10:=%MD2]"]]
        self.assertEqual(prove_series(original, equivalent).status, "proved")
        self.assertEqual(prove_series(original, [["LD 1", "[%MF10:=%MD2]"]]).status, "inconclusive")

    def test_timer_value_forwarding_keeps_the_one_refresh_in_order(self):
        original = [["LD %I0.0", "[%MW4:=%TM0.V]"], ["LD %I0.0", "[%MW7:=%MW4]"]]
        scope = {"private_words": ["%MW4"], "dead_words": ["%MW4"]}
        candidate = [["LD %I0.0", "[%MW7:=%TM0.V]"]]
        self.assertEqual(prove_series(original, candidate, **scope).status, "proved")
        for bad in ([["LD 1", "[%MW7:=%TM0.V]"]], [["LD %I0.0", "[%MW7:=%TM1.V]"]]):
            self.assertEqual(prove_series(original, bad, **scope).status, "disproved")

    def test_word_addition_proof_preserves_sticky_overflow_and_wrap(self):
        initial = [["LD 1", "[%MW3:=32767]"]]
        original = [["LD %I0.0", "[%MW4:=%MW3 + 1]"], ["LD %I0.0", "[%MW7:=%MW4]"]]
        candidate = [["LD %I0.0", "[%MW7:=%MW3 + 1]"]]
        tail = [["LD %S18", "ST %Q0.0"]]
        scope = {"private_words": ["%MW4"], "dead_words": ["%MW4"]}
        self.assertEqual(prove_series(initial + original + tail, initial + candidate + tail, **scope).status,
                         "proved")
        wrong = [["LD %I0.0", "[%MW7:=-32768]"]]
        result = prove_series(initial + original + tail, initial + wrong + tail, **scope)
        self.assertEqual(result.status, "disproved")
        self.assertNotEqual(result.counterexample["original"]["bits"], result.counterexample["candidate"]["bits"])
        raw_difference = prove_series(original, candidate, **scope)
        self.assertEqual(raw_difference.status, "disproved")
        self.assertIn("%MW3", raw_difference.counterexample["state"]["indeterminate"])

    def test_zero_divisor_in_a_guard_proves_safe_fusion_and_replays_eager_fault(self):
        before = [
            ["LD %I0.0", "AND [%MW8=0]", "ST %M2"],
            ["LD %M2", "[%MW9:=%MW7 / %MW8]"],
        ]
        fused = [["LD %I0.0", "AND [%MW8=0]", "[%MW9:=%MW7 / %MW8]"]]
        observation = [["LD %I0.1", "AND [%MW9=0]", "ST %Q0.0"]]
        scope = {"private_bits": ["%M2"], "dead_bits": ["%M2"]}
        self.assertEqual(prove_series(before + observation, fused + observation, **scope).status, "proved")
        eager = [["LD 1", "[%MW9:=1 / 0]"], *observation]
        correct = [["LD %I0.0", "[%MW9:=1 / 0]"], *observation]
        proof = prove_series(correct, eager)
        self.assertEqual((proof.status, proof.reason), ("disproved", "first read fault changes"))
        state = proof.counterexample["state"]
        self.assertFalse(state["bits"]["%I0.0"])
        self.assertTrue(state["bits"]["%I0.1"])
        for name, rungs in (("original", correct), ("candidate", eager)):
            vm = Machine(Program(rungs))
            for address, value in state["words"].items():
                vm.words[int(address[3:])] = value & 65535
            vm.arithmetic.overflow = state["bits"]["%S18"]
            inputs = {index: state["bits"][f"%I0.{index}"] for index in range(2)}
            if name == "candidate":
                with self.assertRaisesRegex(CompileError, "integer division by zero"):
                    vm.step(inputs)
                self.assertEqual(proof.counterexample[name]["fault_origin"], "integer division by zero")
                self.assertTrue(vm.arithmetic.overflow)
            else:
                vm.step(inputs)
                self.assertEqual(vm.arithmetic.overflow, state["bits"]["%S18"])

    def test_signed_division_and_remainder_match_fixed_values_and_overflow(self):
        for value, divisor, quotient, remainder in (
            (-32768, 3, -10922, -2), (-9, -4, 2, -1),
            (32767, -7, -4681, 0), (32767, -32768, 0, 32767), (0, -1, 0, 0),
        ):
            for operator, expected in (("/", quotient), ("REM", remainder)):
                with self.subTest(value=value, divisor=divisor, operator=operator):
                    prefix = [["LD 1", f"[%MW5:={value}]"], ["LD 1", f"[%MW6:={divisor}]"]]
                    actual = [*prefix, ["LD 1", f"[%MW9:=%MW5 {operator} %MW6]"]]
                    fixed = [*prefix, ["LD 1", f"[%MW9:={expected}]"]]
                    self.assertEqual(prove_series(actual, fixed).status, "proved")
        for operator, expected in (("/", -32768), ("REM", 0)):
            with self.subTest(operator=operator):
                actual = [["LD 1", f"[%MW9:=-32768 {operator} -1]"]]
                fixed = [["LD 1", f"[%MW9:={expected}]"]]
                proof = prove_series(actual, fixed)
                self.assertEqual((proof.status, proof.reason), ("disproved", "final bit image changes"))
                self.assertTrue(proof.counterexample["original"]["bits"]["%S18"])
                self.assertFalse(proof.counterexample["candidate"]["bits"]["%S18"])

    def test_run_witness_includes_an_initial_image_bit_only_one_route_resets(self):
        original = [["LD [%MW0=0]", "ST %Q0.0"]]
        candidate = [["LD 1", "ST %Q0.0"]]
        proof = prove_series(original, candidate, run_resets=(["%Q1.0"], []))
        self.assertEqual((proof.status, proof.reason), ("disproved", "first read fault changes"))
        self.assertIn("%Q1.0", proof.counterexample["state"]["bits"])

    def test_unproved_word_pair_keeps_the_original_program(self):
        original = [["LD %M0", "[%MW4:=1]"], ["LD %M0", "[%MW5:=-32768]"]]
        program = Program(original)
        with patch("m200.emission_cleanup.signed_pattern", return_value=0):
            join_literal_word_pairs(program)
        self.assertEqual(program.rungs, original)
        checks = program.metadata["literal_word_pair_translation_validation"]
        self.assertEqual(checks["disproved"], 1)
        self.assertEqual(checks["counterexamples"][0]["original_rungs"], original)
        self.assertEqual(checks["counterexamples"][0]["candidate_rungs"], [["LD %M0", "[%MD4:=0]"]])

    def test_discarded_private_store_observes_or_and_xor_read_faults(self):
        scope = dict(private_bits=["%M0"], dead_bits=["%M0"], known_bits=["%M0"])
        for op, expected in (("OR", "proved"), ("ORN", "proved"), ("XOR", "disproved")):
            fragment = [["LD 1", f"{op} %Q0.0", "ST %M0"]]
            self.assertEqual(prove_series(fragment, [], **scope).status, expected)

    def test_private_store_may_be_ignored_only_if_declared_dead(self):
        original = [["LD %I0.0", "ST %M100000"], ["LD %M100000", "ST %Q0.0"]]
        candidate = [["LD %I0.0", "ST %Q0.0"]]
        self.assertEqual(prove_series(original, candidate, private_bits={"%M100000"}).status, "disproved")
        self.assertEqual(prove_series(original, candidate, dead_bits={"%M100000"}).status, "inconclusive")

    def test_control_flow_indexing_and_budget_are_inconclusive(self):
        for rung in (
            ["%L0:", "LD 1", "ST %Q0.0"],
            ["LD %M0[%MW0]", "ST %Q0.0"],
            ["LD [%MF0=1.0]", "ST %Q0.0"],
        ):
            with self.subTest(rung=rung):
                self.assertEqual(prove_series([rung], [rung]).status, "inconclusive")
        rung = ["LD %I0.0", "AND [%MW0>0]", "ST %Q0.0"]
        self.assertEqual(prove_series([rung], [rung], node_limit=1).status, "inconclusive")
