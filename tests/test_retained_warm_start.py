"""Check the explicit host model boundary for the read-only warm-start flag."""

import unittest

from m200.il import Machine
from m200.model import CompileError, Program


WARM_FLAG = Program([["LD %S1", "ST %Q0.0"], ["LD 1", "ST %Q0.1"]])


class RetainedWarmStartTests(unittest.TestCase):
    def test_requires_opt_in_and_an_offline_host_image(self):
        machine = Machine(WARM_FLAG)
        machine.timer_event("power_off")
        with self.assertRaisesRegex(CompileError, "warm-start model is disabled"):
            machine.retained_power_return()

        modeled = Machine(WARM_FLAG, warm_start_model=True)
        with self.assertRaisesRegex(CompileError, "requires power_off"):
            modeled.retained_power_return()

    def test_aborted_master_scan_does_not_consume_warm_flag(self):
        machine = Machine(WARM_FLAG, warm_start_model=True, instruction_limit=2)
        machine.timer_event("power_off")
        machine.retained_power_return()
        with self.assertRaisesRegex(CompileError, "local execution limit exceeded"):
            machine.step()
        self.assertTrue(machine.read("%S1", {}))

        machine.instruction_limit = 4
        self.assertTrue(machine.step()[0])
        self.assertFalse(machine.step()[0])

    def test_timer_only_cold_event_cancels_an_unconsumed_warm_flag(self):
        machine = Machine(WARM_FLAG, warm_start_model=True)
        machine.timer_event("power_off")
        machine.retained_power_return()
        self.assertTrue(machine.read("%S1", {}))
        machine.timer_event("cold_restart")
        self.assertFalse(machine.step()[0])

    def test_task_invocations_keep_warm_flag_until_explicit_master_completion(self):
        machine = Machine(WARM_FLAG, warm_start_model=True)
        machine.timer_event("power_off")
        machine.retained_power_return()
        machine.begin_master_cycle()

        self.assertTrue(machine.step(dt_ms=0, master_cycle=False)[0])
        self.assertTrue(machine.step(dt_ms=0, master_cycle=False)[0])
        machine.complete_master_cycle()

        machine.begin_master_cycle()
        self.assertFalse(machine.step(dt_ms=0, master_cycle=False)[0])
