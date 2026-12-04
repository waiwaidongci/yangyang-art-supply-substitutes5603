from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase

from service.application import Application
from service.domain import workflow
from service.errors import ServiceError
from tests._art import ArtCase, LINE, request, seed

INKS = [
    {"spec": "lampblack-ink", "category": "ink", "label": "Lampblack ink",
     "properties": {"base": "oil", "color": "black"}},
    {"spec": "water-ink", "category": "ink", "label": "Water-based ink",
     "properties": {"base": "water", "color": "blue"}},
]
INK_OFFERS = [
    {"offer": "lampblack-jar", "supplier": "central", "spec": "lampblack-ink",
     "pack_size": 100, "pack_cents": 150, "available": 3},
    {"offer": "water-jar", "supplier": "central", "spec": "water-ink",
     "pack_size": 100, "pack_cents": 260, "available": 2},
]
INK_LINE = {"line": "printing-ink", "category": "ink", "quantity": 100, "max_extra": 0,
            "must": {"base": ["oil"]}}
COTTON_TRIAL = {"paper": "cotton-paper", "ink": "lampblack-ink"}


class TrialCase(ArtCase):
    def setUp(self):
        super().setUp()
        for material in INKS:
            self.call("register_material", **material)
        for offer in INK_OFFERS:
            self.call("set_inventory", **offer)

    def save_lines(self, lines, **changes):
        return self.call("save_supply_request", **request(lines=lines, **changes))

    def qualify(self, paper="cotton-paper", ink="lampblack-ink", **extra):
        return self.call("record_trial_print", paper=paper, ink=ink, qualified=True, **extra)


class TrialPrintRegistryTests(TrialCase):
    def test_record_and_status_round_trip(self):
        self.assertEqual(self.call("trial_print_status", **COTTON_TRIAL),
                         {**COTTON_TRIAL, "recorded": False})
        self.assertEqual(self.qualify(), {**COTTON_TRIAL, "qualified": True, "revision": 1})
        self.assertEqual(self.call("trial_print_status", **COTTON_TRIAL),
                         {**COTTON_TRIAL, "recorded": True, "qualified": True, "revision": 1})

    def test_record_requires_paper_and_ink_categories(self):
        with self.assertRaisesRegex(ValueError, "Unknown paper"):
            self.qualify(paper="unknown-spec")
        with self.assertRaisesRegex(ValueError, "Unknown ink"):
            self.qualify(ink="unknown-spec")
        with self.assertRaisesRegex(ValueError, "paper specification with an ink"):
            self.qualify(paper="flat-brush")
        with self.assertRaisesRegex(ValueError, "paper specification with an ink"):
            self.qualify(ink="flat-brush")
        with self.assertRaisesRegex(ValueError, "boolean"):
            self.call("record_trial_print", **COTTON_TRIAL, qualified="yes")

    def test_correction_moves_revision_and_retries_stay_idempotent(self):
        self.assertEqual(self.qualify()["revision"], 1)
        self.assertEqual(self.qualify()["revision"], 1)
        self.assertEqual(self.qualify(expected_revision=1)["revision"], 1)
        with self.assertRaisesRegex(ValueError, "revision changed"):
            self.call("record_trial_print", **COTTON_TRIAL, qualified=False, expected_revision=0)
        corrected = self.call("record_trial_print", **COTTON_TRIAL, qualified=False, expected_revision=1)
        self.assertEqual(corrected["revision"], 2)
        again = self.call("record_trial_print", **COTTON_TRIAL, qualified=False, expected_revision=1)
        self.assertEqual(again["revision"], 2)
        self.assertFalse(self.call("trial_print_status", **COTTON_TRIAL)["qualified"])


class TrialPackageTests(TrialCase):
    def setUp(self):
        super().setUp()
        self.save_lines([LINE, INK_LINE])

    def test_package_requires_qualified_trial_for_each_paper_ink_pair(self):
        unqualified = self.call("quote_substitutes", request="studio-orders", limit=3)
        self.assertEqual(unqualified["status"], "no-package")
        self.assertGreater(unqualified["pruned"]["trial-print"], 0)
        self.qualify()
        quoted = self.call("quote_substitutes", request="studio-orders", limit=3)
        self.assertEqual(quoted["status"], "quoted")
        package = quoted["packages"][0]
        self.assertEqual(package["trials"], [{**COTTON_TRIAL, "revision": 1}])
        packs = {pack["offer"]: pack["packs"] for line in package["lines"] for pack in line["packs"]}
        self.assertEqual(packs, {"cotton-five": 2, "lampblack-jar": 1})

    def test_unqualified_batch_leaves_stock_and_request_untouched(self):
        self.assertEqual(self.call("quote_substitutes", request="studio-orders", limit=3)["status"],
                         "no-package")
        self.assertEqual(self.stock("cotton-five")["available"], 2)
        self.assertEqual(self.stock("lampblack-jar")["available"], 3)
        status = self.call("request_status", request="studio-orders")
        self.assertEqual(status["reservations"], {"reserved": 0, "confirmed": 0, "cancelled": 0})

    def test_correction_stales_open_quote_but_readback_keeps_original_basis(self):
        self.qualify()
        package = self.call("quote_substitutes", request="studio-orders", limit=1)["packages"][0]
        self.assertEqual(self.call("recheck_quote", quote=package["quote"])["state"], "valid")
        self.call("record_trial_print", **COTTON_TRIAL, qualified=False, expected_revision=1)
        rechecked = self.call("recheck_quote", quote=package["quote"])
        self.assertEqual(rechecked["state"], "stale")
        self.assertIn("Trial print", rechecked["reason"])
        with self.assertRaisesRegex(ValueError, "Trial print"):
            self.call("reserve_package", quote=package["quote"], reservation="weekend-batch")
        details = self.call("quote_details", quote=package["quote"])
        self.assertEqual(details["trials"], [{**COTTON_TRIAL, "revision": 1}])
        self.assertEqual(self.call("quote_substitutes", request="studio-orders", limit=1)["status"],
                         "no-package")
        self.qualify(expected_revision=2)
        renewed = self.call("quote_substitutes", request="studio-orders", limit=1)["packages"][0]
        self.assertEqual(renewed["trials"], [{**COTTON_TRIAL, "revision": 3}])

    def test_confirmed_receipt_keeps_stock_when_conclusion_changes(self):
        self.qualify()
        package = self.call("quote_substitutes", request="studio-orders", limit=1)["packages"][0]
        self.call("reserve_package", quote=package["quote"], reservation="weekend-batch")
        self.call("confirm_reservation", reservation="weekend-batch")
        self.call("record_trial_print", **COTTON_TRIAL, qualified=False, expected_revision=1)
        receipt = self.call("inspect_reservation", reservation="weekend-batch")
        self.assertEqual(receipt["state"], "confirmed")
        self.assertEqual(receipt["package"]["trials"], [{**COTTON_TRIAL, "revision": 1}])
        self.assertEqual(self.stock("cotton-five")["available"], 0)
        self.assertEqual(self.stock("lampblack-jar")["available"], 2)
        self.assertEqual(self.call("quote_substitutes", request="studio-orders", limit=1)["status"],
                         "no-package")

    def test_new_batch_must_qualify_against_previously_received_specs(self):
        self.save_lines([LINE], version=2)
        first = self.call("quote_substitutes", request="studio-orders", limit=1)["packages"][0]
        self.assertEqual(first["trials"], [])
        self.call("reserve_package", quote=first["quote"], reservation="batch-one")
        self.call("confirm_reservation", reservation="batch-one")
        self.save_lines([INK_LINE], version=3)
        self.assertEqual(self.call("quote_substitutes", request="studio-orders", limit=1)["status"],
                         "no-package")
        self.qualify()
        follow = self.call("quote_substitutes", request="studio-orders", limit=1)["packages"][0]
        self.assertEqual(follow["trials"], [{**COTTON_TRIAL, "revision": 1}])

    def test_reserved_but_unconfirmed_stock_does_not_count_as_received(self):
        self.save_lines([LINE], version=2)
        first = self.call("quote_substitutes", request="studio-orders", limit=1)["packages"][0]
        self.call("reserve_package", quote=first["quote"], reservation="held-batch")
        self.save_lines([INK_LINE], version=3)
        follow = self.call("quote_substitutes", request="studio-orders", limit=1)["packages"][0]
        self.assertEqual(follow["trials"], [])

    def test_every_paper_ink_pair_in_one_package_must_qualify(self):
        self.call("set_inventory", offer="lampblack-jar", supplier="central", spec="lampblack-ink",
                  pack_size=100, pack_cents=150, available=1, expected_revision=1)
        ink_line = {"line": "printing-ink", "category": "ink", "quantity": 150, "max_extra": 50}
        self.save_lines([LINE, ink_line], version=2, budget_cents=1500)
        self.qualify()
        self.assertEqual(self.call("quote_substitutes", request="studio-orders", limit=1)["status"],
                         "no-package")
        self.qualify(ink="water-ink")
        quoted = self.call("quote_substitutes", request="studio-orders", limit=1)["packages"][0]
        self.assertEqual(quoted["trials"], [
            {"paper": "cotton-paper", "ink": "lampblack-ink", "revision": 1},
            {"paper": "cotton-paper", "ink": "water-ink", "revision": 1},
        ])


class TrialReceiptTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "trials.sqlite3"
        self.reopen()
        seed(self.call)
        for material in INKS:
            self.call("register_material", **material)
        for offer in INK_OFFERS:
            self.call("set_inventory", **offer)
        self.call("save_supply_request", **request(lines=[LINE, INK_LINE]))
        self.call("record_trial_print", paper="cotton-paper", ink="lampblack-ink", qualified=True)

    def reopen(self):
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)

    def call(self, name, **data):
        return self.app.dispatch(name, data)[0]

    def quote(self):
        return self.call("quote_substitutes", request="studio-orders", limit=1)["packages"][0]["quote"]

    def available(self, offer):
        rows = self.call("browse_inventory", active_only=False)["offers"]
        return next(row["available"] for row in rows if row["offer"] == offer)

    def test_concurrent_receipts_first_completed_wins_and_retry_does_not_reissue(self):
        selected = self.quote()
        gate = Barrier(2)

        def reserve(name):
            gate.wait(timeout=10)
            try:
                return self.call("reserve_package", reservation=name, quote=selected)["state"]
            except ServiceError:
                return "blocked"

        with ThreadPoolExecutor(max_workers=2) as pool:
            states = list(pool.map(reserve, ("morning-batch", "evening-batch")))
        self.assertEqual(sorted(states), ["blocked", "reserved"])
        winner = "morning-batch" if states[0] == "reserved" else "evening-batch"
        self.assertEqual(self.call("reserve_package", reservation=winner, quote=selected)["state"],
                         "reserved")
        self.assertEqual(self.available("cotton-five"), 0)
        self.assertEqual(self.available("lampblack-jar"), 2)

    def test_confirmed_receipt_keeps_trial_basis_through_restart_and_correction(self):
        selected = self.quote()
        self.call("reserve_package", reservation="weekend-batch", quote=selected)
        self.call("confirm_reservation", reservation="weekend-batch")
        self.reopen()
        receipt = self.call("inspect_reservation", reservation="weekend-batch")
        self.assertEqual(receipt["state"], "confirmed")
        self.assertEqual(receipt["package"]["trials"],
                         [{"paper": "cotton-paper", "ink": "lampblack-ink", "revision": 1}])
        self.call("record_trial_print", paper="cotton-paper", ink="lampblack-ink",
                  qualified=False, expected_revision=1)
        self.reopen()
        receipt = self.call("inspect_reservation", reservation="weekend-batch")
        self.assertEqual(receipt["package"]["trials"][0]["revision"], 1)
        self.assertEqual(self.available("cotton-five"), 0)
        self.assertEqual(self.call("recheck_quote", quote=selected)["state"], "stale")
        self.assertEqual(self.call("quote_substitutes", request="studio-orders", limit=1)["status"],
                         "no-package")
