"""Regression coverage for scale-invariant historical coverage calibration.

Covers the reported tenfold-sample flip (English transit vs Somali transit),
the counts+opportunities basis persisted with every plan, exclusion of
languages without a publishable draft, the mandatory largest-gap top result,
service-adjudicated carry-over promises, frozen retries/issuance records and
the 100-record performance budget.
"""
import time
import tracemalloc
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import calibration, language_balance
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure


# Exact shape of the probe-scale reproduction left under state/probe-scale-*.
PROBE_ROWS = [
    {"id": "fast-transit", "topic": "transit", "priority": 9,
     "deadline": 1796687200, "urgent": False,
     "editions": [{"language": "en", "words": 20, "cleared": True, "reference": "en-draft"}]},
    {"id": "local-service", "topic": "services", "priority": 3,
     "deadline": 1796687200, "urgent": False,
     "editions": [{"language": "es", "words": 20, "cleared": True, "reference": "es-draft"}]},
    {"id": "local-transit", "topic": "transit", "priority": 8,
     "deadline": 1796687200, "urgent": False,
     "editions": [{"language": "so", "words": 20, "cleared": True, "reference": "so-draft"}]},
]

TIMELINE = {"known_at": 1796680000, "start_at": 1796680600, "end_at": 1796682400}


def normalized_probe_rows():
    return [language_balance.normalize(row) for row in PROBE_ROWS]


def probe_request(counts, **overrides):
    data = {"languages": ["en", "es", "so"], "space": 40,
            "required_topics": ["transit", "services"],
            "previous_coverage": counts, "issue": "probe-issue", "limit": 3}
    data.update(overrides)
    return language_balance.query(data)


def propose_probe(counts, promises=(), rows=None):
    query = probe_request(counts)
    context = {"promises": list(promises)}
    choices, omitted = language_balance.propose(
        rows or normalized_probe_rows(), query, {}, TIMELINE["start_at"], TIMELINE["end_at"], [], context)
    return choices, omitted, context["calibration"]


class ScaleInvarianceTests(unittest.TestCase):
    def test_tenfold_same_proportions_keep_the_full_order(self):
        short, _, basis_short = propose_probe({"en": 2, "es": 1, "so": 1})
        long, _, basis_long = propose_probe({"en": 20, "es": 10, "so": 10})
        self.assertEqual([option["id"] for option in short], [option["id"] for option in long])
        # The previously flipping pair now resolves to the scarce Somali
        # transit layout consistently at both sample sizes.
        self.assertEqual(short[0]["id"], "local-service:es+local-transit:so")
        self.assertEqual(long[0]["id"], "local-service:es+local-transit:so")
        self.assertEqual(basis_short["gap_weights"], basis_long["gap_weights"])
        self.assertEqual(basis_short["gap_ratios"], basis_long["gap_ratios"])
        self.assertAlmostEqual(basis_short["gaps"]["so"], basis_long["gaps"]["so"])

    def test_demo_proportions_scaled_tenfold_are_invariant(self):
        one, _, b1 = propose_probe({"en": 12, "es": 2, "so": 0})
        ten, _, b10 = propose_probe({"en": 120, "es": 20, "so": 0})
        self.assertEqual([o["id"] for o in one], [o["id"] for o in ten])
        self.assertEqual(b1["current_gap_language"], "so")
        self.assertEqual(b10["current_gap_language"], "so")
        self.assertEqual(b1["gap_weights"], b10["gap_weights"])

    def test_basis_math_is_scale_free_with_fixed_opportunities(self):
        opportunities = {"en": 1, "es": 2, "so": 1}
        base = calibration.compute_basis(["en", "es", "so"],
                                          {"en": 3, "es": 1, "so": 1}, opportunities)
        scaled = calibration.compute_basis(["en", "es", "so"],
                                           {"en": 30, "es": 10, "so": 10}, opportunities)
        self.assertEqual(base["gap_weights"], scaled["gap_weights"])
        self.assertEqual(base["gap_ratios"], scaled["gap_ratios"])
        for language in ("en", "es", "so"):
            self.assertAlmostEqual(base["gaps"][language], scaled["gaps"][language], places=12)


class OpportunityGapTests(unittest.TestCase):
    def test_language_without_publishable_draft_is_not_a_gap(self):
        basis = calibration.compute_basis(
            ["en", "es", "so", "fr"],
            {"en": 10, "es": 2, "so": 1, "fr": 99},
            {"en": 2, "es": 1, "so": 0, "fr": 0})
        self.assertEqual(basis["active_languages"], ["en", "es"])
        self.assertEqual([item["language"] for item in basis["excluded_languages"]], ["so", "fr"])
        self.assertNotIn("so", basis["gaps"])
        self.assertNotIn("fr", basis["gaps"])
        self.assertNotIn("so", basis["gap_weights"])
        self.assertNotIn("fr", basis["gap_order"])
        # fr's huge historical count never makes it the priority.
        self.assertEqual(basis["current_gap_language"], "es")

    def test_carry_promise_for_draftless_language_waits(self):
        basis = calibration.compute_basis(
            ["en", "so"], {"en": 5, "so": 0}, {"en": 1, "so": 0},
            promises=[{"language": "so", "plan_id": "old", "adjudication_seq": 1,
                      "source": "current_gap_commitment", "state": "open"}])
        self.assertEqual(basis["promise_languages"], [])
        self.assertEqual(basis["promise_queue"][0]["status"], "waiting_no_publishable_draft")
        self.assertEqual(basis["adjudication"]["waiting_without_draft"], ["so"])
        # The current publishable gap still drives the top result.
        self.assertEqual(basis["current_gap_language"], "en")


class PriorityGuaranteeTests(unittest.TestCase):
    def test_unique_largest_gap_language_enters_the_top_result(self):
        rows = [
            language_balance.normalize({
                "id": "en-hero", "topic": "transit", "priority": 20,
                "deadline": 1796687200, "urgent": True,
                "editions": [{"language": "en", "words": 10, "cleared": True, "reference": "en"}]}, ),
            language_balance.normalize({
                "id": "so-rare", "topic": "transit", "priority": 0,
                "deadline": 1796687200, "urgent": False,
                "editions": [{"language": "so", "words": 10, "cleared": True, "reference": "so"}]}, ),
        ]
        query = language_balance.query({"languages": ["en", "so"], "space": 10,
                                        "required_topics": ["transit"],
                                        "previous_coverage": {"en": 100, "so": 0},
                                        "issue": "gap-only", "limit": 3})
        context = {}
        choices, omitted = language_balance.propose(
            rows, query, {}, TIMELINE["start_at"], TIMELINE["end_at"], [], context)
        self.assertFalse(omitted)
        self.assertEqual(context["calibration"]["current_gap_language"], "so")
        top_languages = [entry["language"] for entry in choices[0]["evidence"]["editions"]]
        self.assertIn("so", top_languages)
        self.assertEqual(choices[0]["id"], "so-rare:so")


class CalibrationWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "calibration.sqlite3"
        self.app = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS)
        self.app.dispatch("stage-community-news", {"feed": "probe-feed", "rows": PROBE_ROWS})
        self.app.dispatch("publish-newsletter-input",
                          {"feed": "probe-feed", "expected_version": 0, "reason": "calibration probe"})

    def balance(self, plan_id, issue, counts, **changes):
        data = {**TIMELINE, "plan_id": plan_id, "issue": issue,
                "languages": ["en", "es", "so"], "space": 40,
                "required_topics": ["transit", "services"],
                "previous_coverage": counts}
        data.update(changes)
        return self.app.dispatch("balance-newsletter-editions", data)[0]

    def test_basis_is_saved_with_plan_and_queryable_through_inspect(self):
        plan = self.balance("plan-a", "issue-a", {"en": 2, "es": 1, "so": 1})
        self.assertEqual(plan["status"], "recommendations")
        basis = plan["calibration"]
        self.assertEqual(basis["sample"]["counts"], {"en": 2, "es": 1, "so": 1})
        self.assertEqual(basis["opportunities"], {"en": 1, "es": 1, "so": 1})
        self.assertEqual(basis["current_gap_language"], "es")
        shown = self.app.dispatch("inspect-proposal", {"plan_id": "plan-a"})[0]
        self.assertEqual(shown["calibration"], basis)
        record = self.app.dispatch("inspect-coverage-calibration", {"plan_id": "plan-a"})[0]
        self.assertEqual(record["record"]["basis"], basis)
        history = self.app.dispatch("calibration-history", {"limit": 100})[0]
        self.assertEqual(history["summary"]["records"], 1)
        self.assertEqual(history["records"][0]["plan_id"], "plan-a")

    def test_same_plan_retry_returns_the_frozen_calibration_sample(self):
        first = self.balance("plan-retry", "issue-retry", {"en": 12, "es": 2, "so": 0})
        # A later operational change must not alter the already-saved sample.
        self.app.dispatch("record-translation-clearance", {
            "fact_id": "late-fact", "subject": "local-transit",
            "recorded_at": 1796680100, "effective_at": 1796680100,
            "state": {"verified_languages": ["so"], "withdrawn": False}, "expected_event": 0})
        retried = self.balance("plan-retry", "issue-retry", {"en": 12, "es": 2, "so": 0})
        self.assertEqual(retried, first)
        with self.app.storage.connection() as db:
            stored_basis = calibration.history(db, {"plan_id": "plan-retry"})["record"]["basis"]
        self.assertEqual(stored_basis, first["calibration"])

    def test_carry_promises_adjudicated_oldest_first_across_periods(self):
        # Period A: Somali is the unique largest current gap -> promise A/so.
        plan_a = self.balance("plan-a", "issue-a", {"en": 10, "es": 1, "so": 0})
        self.assertEqual(plan_a["calibration"]["current_gap_language"], "so")
        self.assertEqual(plan_a["options"][0]["id"], "local-service:es+local-transit:so")

        # Period B: English is now the current gap, but A's older so promise
        # stays in the service queue; B records its own en commitment.
        plan_b = self.balance("plan-b", "issue-b", {"en": 0, "es": 10, "so": 1})
        basis_b = plan_b["calibration"]
        self.assertEqual(basis_b["current_gap_language"], "en")
        self.assertEqual([item["language"] for item in basis_b["promise_queue"]], ["so"])
        self.assertEqual(basis_b["promise_queue"][0]["record_seq"], 1)
        # The mandatory current gap still wins the top slot this period.
        self.assertEqual(plan_b["options"][0]["id"], "fast-transit:en+local-service:es")

        # Period C sees both open commitments and adjudicates wait order by age.
        plan_c = self.balance("plan-c", "issue-c", {"en": 10, "es": 1, "so": 0})
        basis_c = plan_c["calibration"]
        self.assertEqual(basis_c["adjudication"]["carry_order"], ["so", "en"])
        self.assertEqual([item["record_seq"] for item in basis_c["promise_queue"]], [1, 2])
        self.assertEqual(plan_c["options"][0]["id"], "local-service:es+local-transit:so")

        history = self.app.dispatch("inspect-coverage-calibration", {"limit": 100})[0]
        open_promises = [(p["plan_id"], p["language"], p["adjudication_seq"])
                         for p in history["promises"] if p["state"] == "open"]
        self.assertEqual(open_promises, [("plan-a", "so", 1), ("plan-b", "en", 2),
                                         ("plan-c", "so", 3)])

    def test_issuance_keeps_records_and_fulfills_promises_cancel_reopens(self):
        plan = self.balance("plan-issue", "issue-issue", {"en": 2, "es": 1, "so": 1})
        top_id = plan["options"][0]["id"]
        self.app.dispatch("open-newsletter-layout",
                          {"handoff": "h-issue", "plan_id": "plan-issue", "option_id": top_id,
                           "actor": "op-lin", "at": 1796680008})
        approved = self.app.dispatch("review-newsletter-layout", {
            "handoff": "h-issue", "expected_sequence": 1, "action": "approve",
            "actor": "op-mira", "at": 1796680025, "note": "签发并兑现覆盖"})[0]
        self.assertEqual(approved["state"], "approved")
        history = self.app.dispatch("inspect-coverage-calibration", {"limit": 100})[0]
        promise = next(p for p in history["promises"] if p["plan_id"] == "plan-issue")
        self.assertEqual(promise["state"], "fulfilled")
        self.assertEqual(promise["fulfilled_by"], "h-issue")

        # The original calibration basis and plan options survive issuance.
        proposal = self.app.dispatch("inspect-proposal", {"plan_id": "plan-issue"})[0]
        self.assertEqual(proposal["calibration"], plan["calibration"])
        self.assertEqual(proposal["options"][0]["id"], top_id)

        cancelled = self.app.dispatch("review-newsletter-layout", {
            "handoff": "h-issue", "expected_sequence": 2, "action": "cancel",
            "actor": "op-mira", "at": 1796680030, "note": "撤回签发"})[0]
        self.assertEqual(cancelled["state"], "cancelled")
        history = self.app.dispatch("inspect-coverage-calibration", {"limit": 100})[0]
        promise = next(p for p in history["promises"] if p["plan_id"] == "plan-issue")
        self.assertEqual(promise["state"], "open")
        self.assertIsNone(promise["fulfilled_by"])

    def test_basis_and_records_survive_process_restart(self):
        plan = self.balance("plan-restart", "issue-restart", {"en": 5, "es": 2, "so": 0})
        restarted = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS)
        proposal = restarted.dispatch("inspect-proposal", {"plan_id": "plan-restart"})[0]
        self.assertEqual(proposal["calibration"], plan["calibration"])
        record = restarted.dispatch("inspect-coverage-calibration",
                                   {"plan_id": "plan-restart"})[0]["record"]
        self.assertEqual(record["basis"], plan["calibration"])
        history = restarted.dispatch("calibration-history", {"limit": 100})[0]
        self.assertEqual(history["summary"]["records"], 1)

    def test_hundred_calibration_records_meet_p95_and_memory_budget(self):
        for index in range(100):
            self.balance(f"bulk-plan-{index:03d}", f"bulk-issue-{index:03d}",
                         {"en": index % 7, "es": (index * 3) % 5, "so": index % 3})
        history = self.app.dispatch("calibration-history", {"limit": 100})[0]
        self.assertEqual(history["summary"]["records"], 100)

        timings = []
        for _ in range(21):
            started = time.perf_counter()
            self.app.dispatch("calibration-history", {"limit": 100})
            timings.append(time.perf_counter() - started)
        timings.sort()
        p95 = timings[min(len(timings) - 1, int(round(0.95 * len(timings))) - 1)]
        self.assertLess(p95, 2.0, f"P95 calibration processing too slow: {p95:.3f}s")

        tracemalloc.start()
        try:
            with self.app.storage.connection() as db:
                calibration.history(db, {"limit": 100})
            _current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 128 * 1024 * 1024, f"Peak calibration memory {peak} bytes")


if __name__ == "__main__":
    unittest.main()
