from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from m200.boolean_bdd import BDD
from m200.cli import main
from m200.series_proof import MAX_INSTRUCTION_LIMIT, Domain, Execution, accept_rewrite, parse_fragment, prove_series, witness


class ProofReplayTests(unittest.TestCase):
    def record(self, original, candidate, **scope):
        proof = prove_series(original, candidate, **scope)
        self.assertEqual(proof.status, "disproved")
        report = {}
        self.assertFalse(accept_rewrite(report, proof, original, candidate, **scope))
        return report["counterexamples"][0]

    def replay(self, data, *options):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "evidence.json"
            path.write_text(json.dumps(data))
            stdout, stderr = StringIO(), StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                result = main(["replay-proof", str(path), *options])
        return result, stdout.getvalue(), stderr.getvalue()

    def test_replays_the_first_poisoned_dword_half_using_the_real_executor(self):
        before = [["LD 1", "[%MW100000:=0]"]]
        safe = before + [["LD %I0.0", "AND [%MD100000<0]", "ST %Q0.0"]]
        eager = before + [["LD [%MD100000<0]", "AND %I0.0", "ST %Q0.0"]]
        record = self.record(safe, eager)
        status, output, errors = self.replay(record)
        self.assertEqual(status, 0, errors or output)
        result = json.loads(output)
        self.assertEqual(result["status"], "counterexample_reproduced")
        self.assertIsNone(result["observations"]["original"]["fault"])
        self.assertEqual(result["observations"]["candidate"]["fault"], "%MD100000")
        self.assertEqual(result["observations"]["candidate"]["fault_origin"], "%MW100001")

    def test_replays_flag_and_word_writes_in_their_original_order(self):
        initial = [["LD 1", "[%MD4:=2147483647]"]]
        record = self.record(
            initial + [["LD 1", "[%MD6:=%MD4 + 1]"]],
            initial + [["LD 1", "[%MD6:=-2147483648]"]],
        )
        status, output, errors = self.replay({"metadata": {"word_checks": {"counterexamples": [record]}}},
                                             "--family", "word_checks")
        self.assertEqual(status, 0, errors or output)
        original = json.loads(output)["observations"]["original"]
        self.assertEqual(original["writes"][-3:], [["%S18", True], ["%MW6", 0, 0, None],
                                                    ["%MW7", -32768, 0, None]])

    def test_replays_a_changed_expression_history_even_when_the_coil_matches(self):
        history, sample = "%M100000", "%M100001"
        original = [["LD %M0", "RISING7", "ST %Q0.0"]]
        compact = [
            ["LD %M0", f"ST {sample}"],
            [f"LD {sample}", f"ANDN {history}", "ST %Q0.0"],
            [f"LD {sample}", f"ST {history}"],
        ]
        scope = {
            "expression_state": ("RISING7", history),
            "private_bits": [history, sample],
            "dead_bits": [sample],
            "known_bits": [history],
        }
        self.assertEqual(prove_series(original, compact, **scope).status, "proved")
        changed = [*compact[:-1], ["LD 0", f"ST {history}"]]
        record = self.record(original, changed, **scope)
        status, output, errors = self.replay(record)
        self.assertEqual(status, 0, errors or output)
        replayed = json.loads(output)
        self.assertEqual(replayed["status"], "counterexample_reproduced")
        self.assertTrue(replayed["observations"]["original"]["bits"][history])
        self.assertFalse(replayed["observations"]["candidate"]["bits"][history])
        self.assertEqual(replayed["observations"]["original"]["writes"],
                         replayed["observations"]["candidate"]["writes"])

        moved_read = [
            ["LD 1", f"ST {history}"],
            *compact,
        ]
        record = self.record(original, moved_read, **scope)
        self.assertEqual(record["reason"], "final bit image changes")
        # A failed input read must leave the original private history intact.
        status, output, errors = self.replay(record)
        self.assertEqual(status, 0, errors or output)
        self.assertEqual(json.loads(output)["observations"]["original"]["fault"], "%M0")

    def test_replays_subroutine_proof_families_using_their_metadata_paths(self):
        family = "native_public_or_mask_translation_validation"
        original = [["LD %I0.0", "OR %M1", "AND %M2", "ST %Q0.0"]]
        reordered = [["LD %M1", "OR %I0.0", "AND %M2", "ST %Q0.0"]]
        record = self.record(original, reordered)
        root = "subroutine_storage_translation_validation"
        report = {"metadata": {root: {"0": {family: {"counterexamples": [record]}}}}}

        status, output, errors = self.replay(report)
        self.assertEqual(status, 0, errors)
        self.assertEqual(json.loads(output)["status"], "counterexample_reproduced")

        report["metadata"][root]["master"] = {family: {"counterexamples": [record]}}
        status, _, errors = self.replay(report)
        self.assertEqual(status, 1)
        self.assertIn(f"{root}/0/{family}", errors)
        self.assertIn(f"{root}/master/{family}", errors)
        status, output, errors = self.replay(report, "--family", f"{root}/0/{family}")
        self.assertEqual(status, 0, errors)
        self.assertEqual(json.loads(output)["observations"]["candidate"]["fault"], "%M1")

    def test_retains_and_replays_every_rejected_candidate_in_one_family(self):
        checks = {}
        for pin in range(10):
            target = f"%Q0.{pin}"
            original = [["LD 1", f"ST {target}"]]
            candidate = [["LD 0", f"ST {target}"]]
            proof = prove_series(original, candidate)
            self.assertEqual(proof.status, "disproved")
            self.assertFalse(accept_rewrite(checks, proof, original, candidate))
        self.assertEqual(checks["disproved"], 10)
        self.assertEqual(len(checks["counterexamples"]), 10)
        report = {"metadata": {"coil_checks": checks}}
        status, output, errors = self.replay(report, "--family", "coil_checks", "--index", "10")
        self.assertEqual(status, 0, errors)
        self.assertEqual(json.loads(output)["observations"]["candidate"]["bits"]["%Q0.9"], False)

    def test_context_proof_budget_is_preserved_and_bounded_during_replay(self):
        prefix = [["LD 1", "ST %M0"]] * 24
        original = [*prefix, ["LD 1", "ST %Q0.0"]]
        candidate = [*prefix, ["LD 0", "ST %Q0.0"]]
        self.assertEqual(prove_series(original, candidate).status, "inconclusive")
        record = self.record(original, candidate, instruction_limit=64)
        status, output, errors = self.replay(record)
        self.assertEqual(status, 0, errors or output)
        self.assertEqual(json.loads(output)["status"], "counterexample_reproduced")

        record["scope"].pop("instruction_limit")
        status, _, errors = self.replay(record)
        self.assertEqual(status, 1)
        self.assertIn("instruction budget exceeded", errors)
        for invalid in (MAX_INSTRUCTION_LIMIT + 1, True, "64"):
            with self.subTest(invalid=invalid):
                record["scope"]["instruction_limit"] = invalid
                status, _, errors = self.replay(record)
                self.assertEqual(status, 1)
                self.assertIn("invalid series proof instruction budget", errors)

    def test_replays_a_defined_carrier_before_a_later_output_write(self):
        seed = ["LD 1", "[%MW4:=-32767]"]
        packed = ["LD 1", "[%Q1.0:16:=%MW4]"]
        coil = ["LD 1", "ST %Q0.0"]
        record = self.record([seed, packed, coil], [seed, coil, packed])
        self.assertEqual(record["reason"], "public write order changes")
        status, output, errors = self.replay(record)
        self.assertEqual(status, 0, errors or output)
        original = json.loads(output)["observations"]["original"]
        self.assertEqual(original["writes"][1:17], [
            [f"%Q1.{index}", index in (0, 15)] for index in range(16)
        ])

    def test_replays_ordering_of_a_disabled_ton_without_a_coil(self):
        timer = ["BLK %TM0", "LD 0", "IN", "END_BLK"]
        coil = ["LD 1", "ST %Q0.0"]
        record = self.record([timer, coil], [coil, timer], ton_indices=[0])
        status, output, errors = self.replay(record)
        self.assertEqual(status, 0, errors or output)
        original = json.loads(output)["observations"]["original"]
        self.assertEqual(original["writes"], [["%TM0.IN", False], ["%Q0.0", True]])

    def test_replays_overflow_clear_reordering_with_equal_final_images(self):
        seed = ["LD 1", "[%MW20:=-32768]"]
        clear = ["LD 1", "R %S18"]
        subtract = ["LD 1", "[%MW21:=%MW20 - 1]"]
        record = self.record([seed, clear, subtract, clear], [seed, subtract, clear, clear])
        self.assertEqual(record["reason"], "public write order changes")
        status, output, errors = self.replay(record)
        self.assertEqual(status, 0, errors or output)
        observations = json.loads(output)["observations"]
        original, candidate = observations["original"], observations["candidate"]
        self.assertEqual(original["bits"], candidate["bits"])
        self.assertEqual([row[1] for row in original["writes"] if row[0] == "%S18"],
                         [False, True, False])
        self.assertEqual([row[1] for row in candidate["writes"] if row[0] == "%S18"],
                         [True, False, False])

    def test_replays_parallel_coil_order_with_identical_exit_images(self):
        guard = ["LD %I0.0", "AND %I0.1", "AND %I0.2"]
        separate = [[*guard, "R %M0"], [*guard, "S %M2"]]
        reversed_coils = [[*guard, "MPS", "S %M2", "MPP", "R %M0"]]
        record = self.record(separate, reversed_coils)
        self.assertEqual(record["reason"], "public write order changes")
        status, output, errors = self.replay(record)
        self.assertEqual(status, 0, errors or output)
        observations = json.loads(output)["observations"]
        self.assertEqual(observations["original"]["bits"], observations["candidate"]["bits"])
        self.assertEqual(observations["original"]["writes"], [["%M0", False], ["%M2", True]])
        self.assertEqual(observations["candidate"]["writes"], [["%M2", True], ["%M0", False]])

    def test_detects_an_altered_witness_instead_of_trusting_its_snapshot(self):
        record = self.record([["LD 1", "ST %Q0.0"]], [["LD 0", "ST %Q0.0"]])
        record["witness"]["candidate"]["bits"]["%Q0.0"] = True
        status, output, _ = self.replay(record)
        self.assertEqual(status, 1)
        result = json.loads(output)
        self.assertEqual(result["status"], "counterexample_mismatch")
        self.assertIn("bits", result["mismatches"]["candidate"])

    def test_rejects_an_indeterminate_bit_promised_known_by_proof_scope(self):
        original = [["LD 0", "AND %M20", "ST %Q0.0"]]
        candidate = [["LD %M20", "AND 0", "ST %Q0.0"]]
        self.assertEqual(prove_series(original, candidate, known_bits=["%M20"]).status, "proved")
        record = self.record(original, candidate)
        self.assertEqual(record["witness"]["state"]["indeterminate"], ["%M20"])
        status, output, errors = self.replay(record)
        self.assertEqual(status, 0, errors or output)

        record["scope"]["known_bits"] = ["%M20"]
        status, output, errors = self.replay(record)
        self.assertEqual(status, 1)
        self.assertEqual(output, "")
        self.assertIn("known bit is indeterminate: %M20", errors)

    def test_replays_a_counterexample_with_a_determinate_known_bit(self):
        original = [["LD %M20", "ST %Q0.0"]]
        candidate = [["LD 0", "ST %Q0.0"]]
        record = self.record(original, candidate, known_bits=["%M20"])
        self.assertTrue(record["witness"]["state"]["bits"]["%M20"])
        self.assertNotIn("%M20", record["witness"]["state"]["indeterminate"])
        status, output, errors = self.replay(record)
        self.assertEqual(status, 0, errors or output)
        self.assertEqual(json.loads(output)["status"], "counterexample_reproduced")

    def test_known_word_scope_refuses_a_poisoned_or_missing_initial_cell(self):
        record = self.record([["LD [%MW20=0]", "ST %Q0.0"]],
                             [["LD 0", "ST %Q0.0"]], known_words=["%MW20"])
        state = record["witness"]["state"]
        self.assertEqual(state["word_masks"], {"%MW20": 0})
        self.assertEqual(self.replay(record)[0], 0)
        for masks in ({}, {"%MW20": 1}):
            with self.subTest(masks=masks):
                state["word_masks"] = masks
                status, output, errors = self.replay(record)
                self.assertEqual(status, 1)
                self.assertEqual(output, "")
                self.assertIn("known word is missing or indeterminate: %MW20", errors)

    def test_requires_indeterminate_word_addresses_to_match_initial_word_masks(self):
        original = [["LD 0", "AND [%MW20=0]", "ST %Q0.0"]]
        candidate = [["LD [%MW20=0]", "AND 0", "ST %Q0.0"]]
        poisoned = self.record(original, candidate)
        defined = self.record([["LD [%MW20=0]", "ST %Q0.0"]],
                              [["LD [%MW20=0]", "STN %Q0.0"]])
        poisoned_state = poisoned["witness"]["state"]
        defined_state = defined["witness"]["state"]
        self.assertEqual(poisoned_state["indeterminate"], ["%MW20"])
        self.assertGreater(poisoned_state["word_masks"]["%MW20"], 0)
        self.assertEqual(defined_state["indeterminate"], [])
        self.assertEqual(defined_state["word_masks"], {"%MW20": 0})
        for record in (poisoned, defined):
            status, output, errors = self.replay(record)
            self.assertEqual(status, 0, errors or output)
            self.assertEqual(json.loads(output)["status"], "counterexample_reproduced")

        del defined_state["indeterminate"]
        self.assertEqual(self.replay(defined)[0], 0)
        cases = (
            ("omitted", poisoned, [], "%MW20"),
            ("never seeded", poisoned, ["%MW20", "%MW21"], "%MW21"),
            ("zero mask", defined, ["%MW20"], "%MW20"),
        )
        for mutation, record, addresses, conflict in cases:
            with self.subTest(mutation=mutation):
                record["witness"]["state"]["indeterminate"] = addresses
                status, output, errors = self.replay(record)
                self.assertEqual(status, 1, errors or output)
                self.assertEqual(output, "")
                self.assertIn(f"indeterminate word addresses disagree with masks: {conflict}", errors)

    def test_rejects_modified_sampled_input_edge_history(self):
        record = self.record([["LDR %I0.0", "ST %Q0.0"]], [["LD 0", "ST %Q0.0"]])
        state = record["witness"]["state"]
        self.assertEqual(state["input_edge_previous"], {"%I0.0": False})
        self.assertEqual(self.replay(record)[0], 0)
        for history in (
            {},
            {"%I0.0": 0},
            {"%I0.0": "already high"},
            {"%I0.0": False, "%I0.1": True},
            {"%I0.0": False, "%I0.00": False},
            {"%I0.00": False},
        ):
            with self.subTest(history=history):
                state["input_edge_previous"] = history
                status, output, errors = self.replay(record)
                self.assertEqual(status, 1)
                self.assertEqual(output, "")
                self.assertIn("sampled input edge history", errors)

    def test_replays_asymmetric_sampled_inputs_and_legacy_no_edge_witness(self):
        asymmetric = self.record([["LDR %I0.0", "ST %Q0.0"]], [["LDF %I0.1", "ST %Q0.0"]])
        self.assertEqual(set(asymmetric["witness"]["state"]["input_edge_previous"]), {"%I0.0", "%I0.1"})
        legacy = self.record([["LD 1", "ST %Q0.0"]], [["LD 0", "ST %Q0.0"]])
        del legacy["witness"]["state"]["input_edge_previous"]
        for record in (asymmetric, legacy):
            status, output, errors = self.replay(record)
            self.assertEqual(status, 0, errors or output)
            self.assertEqual(json.loads(output)["status"], "counterexample_reproduced")

    def test_rejects_numbers_substituted_for_recorded_boolean_values(self):
        record = self.record([["LD 1", "ST %Q1.8"]], [["LD 0", "ST %Q1.8"]])
        record["witness"]["original"]["bits"]["%Q1.8"] = 1
        status, output, errors = self.replay(record)
        self.assertEqual(status, 1, errors or output)
        self.assertIn("bits", json.loads(output)["mismatches"]["original"])

    def test_replays_a_pre_scan_reset_of_a_tm3_expansion_output(self):
        fragment = [["LD %Q1.0", "ST %Q1.1"]]
        record = self.record(fragment, fragment, run_resets=(["%Q1.0"], []))
        status, output, errors = self.replay(record)
        self.assertEqual(status, 0, errors or output)
        self.assertEqual(json.loads(output)["status"], "counterexample_reproduced")

    def test_detects_an_expansion_bit_omitted_from_both_snapshots(self):
        record = self.record([["LD 1", "ST %Q1.8"]], [["LD 0", "ST %Q1.8"]])
        for variant in ("original", "candidate"):
            del record["witness"][variant]["bits"]["%Q1.8"]
        status, output, errors = self.replay(record)
        self.assertEqual(status, 1, errors or output)
        result = json.loads(output)
        self.assertEqual(result["mismatches"]["original"]["bits"]["observed"], {"%Q1.8": True})

    def test_detects_a_written_word_omitted_from_both_snapshots(self):
        record = self.record([["LD 1", "[%MW100000:=1]"]], [["LD 1", "[%MW100000:=2]"]])
        for variant in ("original", "candidate"):
            for image in ("words", "raw_words", "word_masks", "word_origins"):
                del record["witness"][variant][image]["%MW100000"]
        status, output, errors = self.replay(record)
        self.assertEqual(status, 1, errors or output)
        result = json.loads(output)
        self.assertEqual(result["mismatches"]["original"]["raw_words"]["observed"], {"%MW100000": 1})

    def test_reports_an_abstract_timer_result_as_outside_vm_replay(self):
        record = self.record([["LD 1", "[%MW4:=%TM0.V]"]], [["LD 1", "[%MW4:=%TM1.V]"]])
        record["witness"]["state"]["timer_values"]["%TM0.V"] = -1
        status, _, errors = self.replay(record)
        self.assertEqual(status, 1)
        self.assertIn("abstract timer", errors)

    def test_replays_an_enabled_ton_with_nonzero_elapsed_ticks_before_completion(self):
        prefix = [["LD 1", "ST %M31"]]
        original = prefix + [
            ["BLK %TM0", "LD %M31", "IN", "OUT_BLK", "LD Q", "ST %M30", "END_BLK"],
            ["LD 0", "ST %Q1.8"],
        ]
        candidate = prefix + [["LD 1", "[%MW4:=%TM0.V]"], ["LD [%MW4>0]", "ST %Q1.8"]]
        scope = {"private_bits": ["%M30"], "dead_bits": ["%M30"], "ton_indices": [0]}
        parsed = [parse_fragment(rungs, scope["ton_indices"]) for rungs in (original, candidate)]
        bdd = BDD()
        domain = Domain(bdd, parsed, ())
        before, after = (Execution(domain, scope["private_bits"], ()).execute(fragment)
                         for fragment in parsed)

        # Select a reachable history with V=1 and Q clear. An enabled TON
        # with a preset of two ticks has this state at its first elapsed tick.
        value = domain.timer_values["%TM0.V"]
        selected = value[0]
        for bit in value[1:]:
            selected = bdd.combine("&", selected, bdd.negate(bit))
        for atom in (domain.unknown("%TM0.P"), bdd.atom(("timer_q_when_enabled", 0))):
            selected = bdd.combine("&", selected, bdd.negate(atom))
        record = {
            "reason": "final bit image changes",
            "original_rungs": original, "candidate_rungs": candidate,
            "scope": scope, "witness": witness(domain, before, after, selected),
        }
        status, output, errors = self.replay(record)
        self.assertEqual(status, 0, errors or output)
        result = json.loads(output)
        self.assertEqual(result["status"], "counterexample_reproduced")
        self.assertFalse(result["observations"]["original"]["bits"]["%M30"])
        self.assertTrue(result["observations"]["candidate"]["bits"]["%Q1.8"])

    def test_replays_reordered_timer_reads_and_a_poisoned_ton_preset(self):
        reads = [["LD 1", "[%MW4:=%TM0.V]"], ["LD 1", "[%MW5:=%TM1.V]"]]
        status, output, errors = self.replay(self.record(reads, reads[::-1]))
        self.assertEqual(status, 0, errors or output)
        self.assertEqual(json.loads(output)["observations"]["original"]["writes"][0], ["%TM0.V", False])

        active = [["BLK %TM0", "LD %I0.0", "IN", "OUT_BLK", "LD Q", "ST %Q0.0", "END_BLK"]]
        inverted = [["BLK %TM0", "LDN %I0.0", "IN", "OUT_BLK", "LD Q", "ST %Q0.0", "END_BLK"]]
        record = self.record(active, inverted, ton_indices=[0])
        status, output, errors = self.replay(record)
        self.assertEqual(status, 0, errors or output)
        self.assertIn("%TM0.P", {row["fault"] for row in json.loads(output)["observations"].values()})
