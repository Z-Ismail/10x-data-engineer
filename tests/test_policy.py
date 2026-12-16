import json
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import ClassVar

from tenx import policy
from tenx.policy import (
    STOPPED,
    Budget,
    BudgetStop,
    Policy,
    PolicyError,
    amount,
    from_dict,
    load,
    measured,
    render,
)


class AmountTest(unittest.TestCase):
    def test_numbers_and_text_give_the_written_value(self):
        self.assertEqual(amount(0.1), Decimal("0.1"))
        self.assertEqual(amount(2), Decimal(2))
        self.assertEqual(amount("0.75"), Decimal("0.75"))
        self.assertEqual(amount(" 1.2345 "), Decimal("1.2345"))
        self.assertEqual(amount(Decimal("0.40")), Decimal("0.40"))

    def test_a_float_is_not_taken_at_its_binary_value(self):
        # Decimal(0.1) would be 0.1000000000000000055511151231257827...
        self.assertEqual(amount(0.1) + amount(0.2), Decimal("0.3"))
        self.assertNotEqual(Decimal(float("0.1")), Decimal("0.1"))

    def test_malformed_amounts_are_refused(self):
        for value in (True, None, -1, "-0.5", "1e3", 1e-05, "12,50", "", "0.12345", [1], "n/a"):
            with self.subTest(value=value), self.assertRaises(PolicyError):
                amount(value, "run_usd")

    def test_the_refusal_names_the_field(self):
        with self.assertRaisesRegex(PolicyError, r"^run_usd must be plain decimal"):
            amount("1e3", "run_usd")


class PolicyTest(unittest.TestCase):
    def test_defaults(self):
        rules = Policy()
        self.assertEqual(rules.run_usd, Decimal("2.00"))
        self.assertEqual(rules.cap(policy.ENGINEER), Decimal("0.75"))
        self.assertEqual(rules.cap(policy.CROSS_SOURCE), Decimal("0.40"))
        self.assertEqual(rules.cap(policy.SCOUT), Decimal("0.10"))
        self.assertEqual(rules.approve_above_usd, Decimal("5.00"))
        self.assertEqual(
            rules.typical_usd,
            {
                "engineer": Decimal("0.20"),
                "cross-source": Decimal("0.08"),
                "scout": Decimal("0.02"),
            },
        )

    def test_a_call_cap_above_the_ceiling_is_refused(self):
        with self.assertRaisesRegex(PolicyError, r"engineer call may spend US\$0.75, more than"):
            Policy(run_usd=Decimal("0.50"))

    def test_a_call_cap_equal_to_the_ceiling_is_allowed(self):
        Policy(run_usd=Decimal("0.75"))

    def test_unknown_kind(self):
        with self.assertRaisesRegex(PolicyError, r"no cap for 'reviewer'"):
            Policy().cap("reviewer")

    def test_to_dict_reads_back_the_same(self):
        rules = Policy(run_usd=Decimal("3.5"))
        self.assertEqual(from_dict(json.loads(json.dumps(rules.to_dict()))), rules)


class FromDictTest(unittest.TestCase):
    CAPS: ClassVar[dict] = {"engineer": 0.5, "cross-source": "0.25", "scout": 0.05}

    def test_fields_left_out_keep_their_defaults(self):
        rules = from_dict({"run_usd": 1})
        self.assertEqual(rules.run_usd, Decimal(1))
        self.assertEqual(rules.call_usd, Policy().call_usd)
        self.assertEqual(rules.approve_above_usd, Decimal("5.00"))

    def test_every_field(self):
        rules = from_dict(
            {
                "run_usd": "1.5",
                "call_usd": self.CAPS,
                "typical_usd": self.CAPS,
                "approve_above_usd": 3,
            }
        )
        self.assertEqual(rules.cap("cross-source"), Decimal("0.25"))
        self.assertEqual(rules.typical_usd["scout"], Decimal("0.05"))
        self.assertEqual(rules.approve_above_usd, Decimal(3))

    def test_mistakes_are_refused_with_the_reason(self):
        mistakes = {
            "not an object": ([], r"must be a JSON object"),
            "unknown field": ({"run_usd": 1, "max_usd": 2}, r"unknown policy fields: max_usd"),
            "bad amount": ({"run_usd": "two"}, r"^run_usd must be plain decimal"),
            "caps not an object": ({"call_usd": 0.5}, r"call_usd must be an object"),
            "unknown kind": (
                {"call_usd": {**self.CAPS, "qa": 1}},
                r"call_usd names unknown kinds of agent: qa",
            ),
            "missing kind": (
                {"typical_usd": {"engineer": 1, "scout": 1}},
                r"typical_usd is missing: cross-source",
            ),
            "bad cap": (
                {"call_usd": {**self.CAPS, "scout": -1}},
                r"^call_usd.scout must be plain decimal",
            ),
            "cap above ceiling": ({"run_usd": "0.40"}, r"engineer call may spend"),
        }
        for name, (document, message) in mistakes.items():
            with self.subTest(name), self.assertRaisesRegex(PolicyError, message):
                from_dict(document)


class LoadTest(unittest.TestCase):
    def test_reads_a_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "policy.json"
            path.write_text('{"run_usd": 1.25}')
            self.assertEqual(load(path).run_usd, Decimal("1.25"))

    def test_missing_and_unreadable_files(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "policy.json"
            with self.assertRaisesRegex(PolicyError, r"cannot read the policy"):
                load(path)
            path.write_text("{run_usd: 1}")
            with self.assertRaisesRegex(PolicyError, r"is not JSON"):
                load(path)


def caps(run, engineer="0.75", cross_source="0.40", scout="0.10") -> Policy:
    return Policy(
        run_usd=Decimal(run),
        call_usd={
            "engineer": Decimal(engineer),
            "cross-source": Decimal(cross_source),
            "scout": Decimal(scout),
        },
    )


class MeasuredTest(unittest.TestCase):
    def test_report_figures(self):
        self.assertEqual(measured(0.0455485), Decimal("0.0455485"))
        self.assertEqual(measured(0), Decimal(0))
        for value in (None, True, -0.1, "0.2", [0.1]):
            with self.subTest(value=value):
                self.assertIsNone(measured(value))


class SlowDecimal(Decimal):
    """A ceiling that pauses whenever a total is compared with it."""

    def __lt__(self, other):
        time.sleep(0.0005)
        return Decimal.__lt__(self, other)


class BudgetTest(unittest.TestCase):
    def test_a_call_that_does_not_fit_is_stopped_before_it_starts(self):
        budget = Budget(caps("1.00"))
        engineer = budget.reserve("engineer", "engineer")
        with self.assertRaises(BudgetStop) as stop:
            budget.reserve("cross-source", "cross-source")
        self.assertEqual(stop.exception.status, STOPPED)
        self.assertEqual(
            str(stop.exception),
            "stopped: budget: cross-source was not started; its cap of US$0.40 with "
            "US$0 spent and US$0.75 reserved would pass the run's ceiling of US$1.00",
        )
        # Nothing was reserved for the refused call.
        self.assertEqual(budget.reserved_usd, Decimal("0.75"))
        budget.settle(engineer, 0.5, True)
        self.assertEqual(budget.spent_usd, Decimal("0.5"))
        self.assertEqual(budget.reserved_usd, Decimal(0))
        # Settled at its measured cost, the room it left is free again.
        budget.reserve("cross-source", "cross-source")

    def test_a_call_that_fits_exactly_starts(self):
        # As floats, 0.1 + 0.2 > 0.3, which would refuse the second call.
        self.assertGreater(0.1 + 0.2, 0.3)
        budget = Budget(caps("0.3", cross_source="0.2", scout="0.1", engineer="0.1"))
        budget.reserve("scout a", "scout")
        budget.reserve("cross-source", "cross-source")
        self.assertEqual(budget.reserved_usd, Decimal("0.3"))
        with self.assertRaises(BudgetStop):
            budget.reserve("scout b", "scout")

    def test_ten_small_calls_fill_a_ceiling_exactly(self):
        budget = Budget(caps("1.00", engineer="0.1", cross_source="0.1"))
        for number in range(10):
            reservation = budget.reserve(f"scout {number}", "scout")
            budget.settle(reservation, 0.1, True)
        self.assertEqual(budget.spent_usd, Decimal("1.0"))
        # Added one by one as floats, ten 0.1s fall short of 1.0 (Python 3.12's
        # sum() compensates, so the loop is written out).
        total = 0.0
        for _ in range(10):
            total += 0.1
        self.assertNotEqual(total, 1.0)
        with self.assertRaises(BudgetStop):
            budget.reserve("scout 10", "scout")

    def test_a_call_without_a_known_cost_is_charged_its_whole_reservation(self):
        budget = Budget(caps("10"))
        cases = [(None, True), (0.12, False), ("0.12", True), (True, True)]
        for cost, known in cases:
            with self.subTest(cost=cost, known=known):
                settled = budget.settle(budget.reserve("engineer", "engineer"), cost, known)
                self.assertIsNone(settled.measured_usd)
                self.assertEqual(settled.charged_usd, Decimal("0.75"))
                self.assertEqual(settled.overshoot_usd, Decimal(0))
        self.assertEqual(budget.spent_usd, Decimal("3.00"))

    def test_a_call_over_its_cap_is_charged_what_it_cost(self):
        budget = Budget(caps("2.00", scout="0.01"))
        # The probe of 2026-10-28: a cap of US$0.01 stopped after one response at 0.0455485.
        settled = budget.settle(budget.reserve("scout a", "scout"), 0.0455485, True)
        self.assertEqual(settled.charged_usd, Decimal("0.0455485"))
        self.assertEqual(settled.overshoot_usd, Decimal("0.0355485"))
        self.assertEqual(budget.spent_usd, Decimal("0.0455485"))

    def test_a_reservation_is_settled_once(self):
        budget = Budget()
        reservation = budget.reserve("engineer", "engineer")
        budget.settle(reservation, 0.1, True)
        with self.assertRaisesRegex(ValueError, r"reservation 1 is not open"):
            budget.settle(reservation, 0.1, True)

    def test_a_restored_budget_counts_what_was_charged_before(self):
        # A run that settled two calls, then stopped.
        before = Budget(caps("1.50"))
        before.settle(before.reserve("cross-source", "cross-source"), 0.0734, True)
        before.settle(before.reserve("engineer", "engineer"), None, False)
        # The same run resumed: its charges are put back from their records.
        after = Budget(caps("1.50"))
        restored = [
            after.restore("cross-source", "cross-source", "0.40", Decimal("0.0734")),
            after.restore("engineer", "engineer", "0.75", None),
        ]
        self.assertEqual([s.to_dict() for s in restored], [s.to_dict() for s in before.settlements])
        # 0.0734 + 0.75 = 0.8234 charged; 0.8234 + 0.75 = 1.5734 > 1.50.
        self.assertEqual(after.spent_usd, Decimal("0.8234"))
        for budget in (before, after):
            with self.assertRaises(BudgetStop) as stop:
                budget.reserve("engineer", "engineer")
            self.assertIn("US$0.8234 spent", str(stop.exception))
        # 0.8234 + 0.40 = 1.2234 fits.
        after.reserve("cross-source", "cross-source")

    def test_restoring_keeps_an_overshoot_and_skips_the_ceiling(self):
        budget = Budget(caps("0.50", engineer="0.40", scout="0.01"))
        settled = budget.restore("scout a", "scout", "0.01", Decimal("0.0455485"))
        self.assertEqual(settled.overshoot_usd, Decimal("0.0355485"))
        # Restored past the ceiling: the call ran; only new reservations are refused.
        budget.restore("engineer", "engineer", "0.40", Decimal("0.4623"))
        self.assertEqual(budget.spent_usd, Decimal("0.5078485"))
        with self.assertRaises(BudgetStop):
            budget.reserve("scout b", "scout")
        with self.assertRaises(ValueError):
            budget.restore("scout c", "scout", "0.01", Decimal("-0.01"))

    def test_a_call_that_did_not_start_is_charged_nothing(self):
        # A ceiling that holds exactly one engineer call.
        budget = Budget(caps("0.75"))
        reservation = budget.reserve("engineer", "engineer")
        # Whatever it reported, a call whose agent did not start spent nothing.
        for cost, known in [(None, False), (0.12, True)]:
            with self.subTest(cost=cost, known=known):
                settled = budget.settle(reservation, cost, known, did_not_start=True)
                self.assertIsNone(settled.measured_usd)
                self.assertEqual(settled.charged_usd, Decimal(0))
                self.assertEqual(settled.overshoot_usd, Decimal(0))
                self.assertEqual(settled.basis, "did not start")
                self.assertEqual(budget.spent_usd, Decimal(0))
                # The room it held is free again: the next engineer call fits exactly.
                reservation = budget.reserve("engineer repair 1", "engineer")
        with self.assertRaises(BudgetStop):
            budget.reserve("cross-source", "cross-source")

    def test_a_restored_call_that_did_not_start_is_still_charged_nothing(self):
        before = Budget(caps("2.00"))
        before.settle(before.reserve("cross-source", "cross-source"), 0.0734, True)
        before.settle(before.reserve("engineer", "engineer"), None, False, did_not_start=True)
        after = Budget(caps("2.00"))
        restored = [
            after.restore("cross-source", "cross-source", "0.40", Decimal("0.0734")),
            after.restore("engineer", "engineer", "0.75", None, did_not_start=True),
        ]
        self.assertEqual([s.to_dict() for s in restored], [s.to_dict() for s in before.settlements])
        self.assertEqual(after.spent_usd, Decimal("0.0734"))
        # A measured cost given with the flag is not charged either.
        flagged = after.restore("scout a", "scout", "0.10", Decimal("0.05"), did_not_start=True)
        self.assertEqual((flagged.measured_usd, flagged.charged_usd), (None, Decimal(0)))

    def test_unknown_kind_is_refused_before_reserving(self):
        budget = Budget()
        with self.assertRaises(PolicyError):
            budget.reserve("reviewer", "reviewer")
        self.assertEqual(budget.reserved_usd, Decimal(0))

    def test_threads_never_reserve_past_the_ceiling(self):
        # Room for exactly 7 calls of US$0.10; 32 threads race for it, 50 times.
        # The ceiling pauses each time it is compared, so that without a lock
        # other threads would check the same room before it is taken.
        policy = caps("0.70", engineer="0.1", cross_source="0.1")
        policy = replace(policy, run_usd=SlowDecimal(policy.run_usd))
        for _ in range(50):
            budget = Budget(policy)
            start = threading.Barrier(32)
            granted, stopped = [], []

            def call(number, budget=budget, start=start, granted=granted, stopped=stopped):
                start.wait()
                try:
                    granted.append(budget.reserve(f"scout {number}", "scout"))
                except BudgetStop:
                    stopped.append(number)

            threads = [threading.Thread(target=call, args=(n,)) for n in range(32)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual((len(granted), len(stopped)), (7, 25))
            self.assertEqual(len({r.number for r in granted}), 7)
            self.assertEqual(budget.reserved_usd, Decimal("0.70"))


class ReportTest(unittest.TestCase):
    def budget(self) -> Budget:
        budget = Budget()
        budget.settle(budget.reserve("scout a", "scout"), 0.012, True)
        budget.settle(budget.reserve("cross-source", "cross-source"), None, True)
        budget.settle(budget.reserve("engineer", "engineer"), 0.81, True)
        budget.settle(budget.reserve("scout c", "scout"), None, False, did_not_start=True)
        budget.reserve("scout b", "scout")
        return budget

    def test_figures_add_up(self):
        record = self.budget().to_dict()
        # 0.012 measured + 0.40 whole reservation + 0.81 measured.
        self.assertEqual(record["spent_usd"], "1.222")
        self.assertEqual(record["reserved_usd"], "0.10")
        self.assertEqual(record["ceiling_usd"], "2.00")
        self.assertEqual(record["overshoot_usd"], "0.06")
        self.assertEqual(record["open"], [{"role": "scout b", "cap_usd": "0.10"}])
        self.assertEqual(
            record["calls"][1],
            {
                "role": "cross-source",
                "cap_usd": "0.40",
                "measured_usd": None,
                "charged_usd": "0.40",
                "basis": "whole reservation",
                "overshoot_usd": "0",
            },
        )
        self.assertEqual(
            record["calls"][3],
            {
                "role": "scout c",
                "cap_usd": "0.10",
                "measured_usd": None,
                "charged_usd": "0",
                "basis": "did not start",
                "overshoot_usd": "0",
            },
        )
        self.assertEqual(
            [call["charged_usd"] for call in record["calls"]], ["0.012", "0.40", "0.81", "0"]
        )
        json.dumps(record)

    def test_text(self):
        self.assertEqual(
            render(self.budget()),
            "budget (US$, Claude Code's own estimates): ceiling 2.00, spent 1.222, "
            "still reserved 0.10\n"
            "\n"
            "call           cap  measured  charged  charged as\n"
            "scout a       0.10     0.012    0.012  measured\n"
            "cross-source  0.40         -     0.40  whole reservation\n"
            "engineer      0.75      0.81     0.81  measured\n"
            "scout c       0.10         -        0  did not start\n"
            "engineer passed its cap by US$0.06: Claude Code checks the cap only "
            "after each model response\n",
        )


if __name__ == "__main__":
    unittest.main()
