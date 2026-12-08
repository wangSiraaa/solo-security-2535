"""Tests for the seal-side page manifest and the paper-page claim desk.

These exercise the rules that must hold at the service window:

* two distinct page pages per reader, reprints must not spend extra pages,
* physical issuance count never multiplies with heads or resends,
* no permit -> no sample is produced at all,
* a page's material scope and acceptable editions come from the seal,
* pages / reservations / legacy items are distinguishable,
* duplicate late copies and unreconciled windows behave as specified,
* a reservation seen by two windows delivers exactly once,
* switching to a device that lost capability changes the remaining claim,
* failed claims are queryable before and after.

Run with:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from reading_room.edition import seal_issue
from reading_room.fixtures import ensure_fixtures
from reading_room.loopdesk import (
    CapabilityError,
    DuplicateConflict,
    NoPermitError,
    PrintDesk,
    QuotaExhausted,
    ReprintNotAllowed,
)
from reading_room.manifest import (
    LEGACY,
    PAGE,
    RESERVATION,
    build_page_manifest,
    classify_record,
    distinction_report,
)
from reading_room.supply import SupplyStation
from reading_room.wire import load_mailbox

ROOT = Path(__file__).resolve().parent.parent
ensure_fixtures(ROOT)
FIXTURES = ROOT / "fixtures"
STATION_SRC = ROOT / "supply_station" / "assets"


class DeskCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="desk-test-"))
        station_root = self.tmp / "station"
        shutil.copytree(STATION_SRC, station_root)
        self.log_path = self.tmp / "requests.log"
        with SupplyStation(station_root, self.log_path) as st:
            self.edition = seal_issue(
                load_mailbox(FIXTURES / "issue.json"),
                self.tmp / "edition",
                base_url=st.base_url,
            )
        self.manifest = build_page_manifest([self.edition])
        self.editions = {self.edition.edition_id: self.edition}
        self.out = self.tmp / "out"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # helpers -----------------------------------------------------------
    def page_id(self, letter_id, kind="guidance", event=None, mode=None):
        for p in self.manifest["pages"]:
            if p["letter_id"] != letter_id or p["kind"] != kind:
                continue
            if event is not None and p["event_number"] != event:
                continue
            if mode is not None and p["mode"] != mode:
                continue
            return p["page_id"]
        raise AssertionError((letter_id, kind, event, mode))

    def desk(self, quota_total=2):
        desk = PrintDesk(self.manifest, self.editions, out_dir=self.out,
                         quota_total=quota_total)
        desk.register_window("w-ok", ["wide", "narrow"], reconciled=True)
        desk.register_window("w-narrow", ["narrow"], reconciled=True)
        desk.register_window("w-late", ["wide", "narrow"], reconciled=False)
        return desk

    def reserve(self, desk, rid, reader, page_id, signed=True):
        return desk.receive({
            "reservation_id": rid,
            "reader_id": reader,
            "page_id": page_id,
            "letter_id": page_id.split(":")[2],
            "signed": signed,
        })


# ---------------------------------------------------------------------------
# Seal-side manifest
# ---------------------------------------------------------------------------

class ManifestTests(DeskCase):
    def test_letter_page_material_scope_is_owned_and_digested(self):
        pid = self.page_id("letter_a", kind="letter")
        page = next(p for p in self.manifest["pages"] if p["page_id"] == pid)
        keys = {m["key"] for m in page["material_scope"]}
        # Own illustrations + accompanying map, never another letter's.
        self.assertIn("letter_a::promo_a", keys)
        self.assertIn("letter_a::map_a", keys)
        self.assertNotIn("letter_b::promo_b", keys)
        for m in page["material_scope"]:
            self.assertTrue(m["sha256"])
            self.assertEqual(m["owner"], "letter_a")

    def test_acceptable_editions_recorded(self):
        for p in self.manifest["pages"]:
            self.assertTrue(p["acceptable_editions"])
            self.assertIn(p["edition_id"], p["acceptable_editions"])

    def test_revised_map_yields_distinct_page_and_editions(self):
        # Seal a second edition whose only difference is letter A's map.
        station_root = self.tmp / "station_rev"
        shutil.copytree(STATION_SRC, station_root)
        log = self.tmp / "rev.log"
        with SupplyStation(station_root, log) as st:
            rev = seal_issue(
                load_mailbox(FIXTURES / "issue_revised_map.json"),
                self.tmp / "edition_rev",
                base_url=st.base_url,
            )
        manifest = build_page_manifest([self.edition, rev])
        a_pages = [
            p for p in manifest["pages"]
            if p["letter_id"] == "letter_a" and p["kind"] == "letter"
        ]
        # Different material (map bytes/desc) -> different page ids.
        self.assertEqual(len(a_pages), 2)
        digests = {p["digest"] for p in a_pages}
        self.assertEqual(len(digests), 2)
        # Letter B is identical across editions -> one coalesced page listing both.
        b_pages = [
            p for p in manifest["pages"]
            if p["letter_id"] == "letter_b" and p["kind"] == "letter"
        ]
        self.assertEqual(len(b_pages), 1)
        self.assertEqual(
            sorted(b_pages[0]["acceptable_editions"]),
            sorted([self.edition.edition_id, rev.edition_id]),
        )

    def test_manifest_deterministic(self):
        again = build_page_manifest([self.edition])
        self.assertEqual(again["manifest_digest"], self.manifest["manifest_digest"])

    def test_classify_record_rejects_masquerade(self):
        with self.assertRaises(ValueError):
            classify_record({"record_kind": PAGE, "id": "resv:x"})
        # A plain page id classifies by namespace.
        pid = self.page_id("letter_a", kind="letter")
        self.assertEqual(classify_record({"page_id": pid}), PAGE)

    def test_distinction_report_separates_kinds(self):
        pid = self.page_id("letter_a", "guidance", "A-101", "standard")
        reservation = {
            "record_kind": RESERVATION,
            "reservation_id": "resv:a:1",
            "page_id": pid,
            "signed": True,
            "device_id": "old-machine",
            "serial": "OLD-1",
        }
        legacy = {
            "record_kind": LEGACY,
            "legacy_id": "legacy:a:1",
            "page_id": pid,
            "serial": "OLD-1",  # deliberately reuses the serial
            "original_claim_ref": "claim-77",
        }
        report = distinction_report(self.manifest, [reservation], [legacy])
        self.assertTrue(report["distinguishable"])
        self.assertEqual(
            set(report["kinds_present"]), {PAGE, RESERVATION, LEGACY}
        )
        # The same page referenced by both a reservation and a legacy item
        # stays distinguishable by kind.
        shared = report["shared_page_referenced_by_multiple_kinds"]
        self.assertIn(
            {"page_id": pid, "referencing_kinds": [LEGACY, RESERVATION]}, shared
        )


# ---------------------------------------------------------------------------
# Quota and reprints
# ---------------------------------------------------------------------------

class QuotaTests(DeskCase):
    def test_reprint_does_not_spend_another_page(self):
        desk = self.desk(quota_total=2)
        p1 = self.page_id("letter_a", "guidance", "A-101", "standard")
        rid = "resv:a:1"
        self.reserve(desk, rid, "reader-a", p1)
        desk.issue(rid, "w-ok", "original")
        self.assertEqual(desk.quota_remaining("reader-a"), 1)
        desk.reprint(rid, "w-ok")
        # A reprint spends nothing: still one page left.
        self.assertEqual(desk.quota_remaining("reader-a"), 1)
        self.assertEqual(desk.pages_redeemed("reader-a"), 1)
        # But physical issuances did happen twice.
        self.assertEqual(desk.physical_issuance_total(), 2)

    def test_only_two_distinct_pages(self):
        desk = self.desk(quota_total=2)
        pages = [
            self.page_id("letter_a", "guidance", "A-101", "standard"),
            self.page_id("letter_b", "guidance", "B-202", "standard"),
            self.page_id("letter_c", "guidance", "C-303", "standard"),
        ]
        for i, pid in enumerate(pages):
            self.reserve(desk, f"resv:{i}", "reader-a", pid)
            if i < 2:
                desk.issue(f"resv:{i}", "w-ok", "original")
            else:
                with self.assertRaises(QuotaExhausted):
                    desk.issue(f"resv:{i}", "w-ok", "original")
        self.assertEqual(desk.pages_redeemed("reader-a"), 2)
        self.assertEqual(desk.quota_remaining("reader-a"), 0)

    def test_reclaiming_same_page_is_refused(self):
        desk = self.desk(quota_total=2)
        pid = self.page_id("letter_a", "guidance", "A-101", "standard")
        self.reserve(desk, "resv:a1", "reader-a", pid)
        desk.issue("resv:a1", "w-ok", "original")
        # A second reservation for the same page must not spend a page.
        self.reserve(desk, "resv:a2", "reader-a", pid)
        with self.assertRaises(QuotaExhausted):
            desk.issue("resv:a2", "w-ok", "original")

    def test_reprint_requires_confirmed_original(self):
        desk = self.desk()
        pid = self.page_id("letter_a", "guidance", "A-101", "standard")
        self.reserve(desk, "resv:a1", "reader-a", pid)
        with self.assertRaises(ReprintNotAllowed):
            desk.reprint("resv:a1", "w-ok")
        desk.issue("resv:a1", "w-ok", "original")
        desk.reprint("resv:a1", "w-ok")
        # A second reprint request is a resend, never a second printout.
        first_count = desk.physical_issuance_total()
        desk.reprint("resv:a1", "w-narrow")
        self.assertEqual(desk.physical_issuance_total(), first_count)
        self.assertEqual(
            len(list(self.out.glob("*reprint*.html"))), 1
        )

    def test_return_unclaimed_restores_page(self):
        desk = self.desk()
        pid = self.page_id("letter_a", "guidance", "A-101", "standard")
        self.reserve(desk, "resv:a1", "reader-a", pid)
        desk.accept("resv:a1", "w-ok")
        self.assertEqual(desk.quota_remaining("reader-a"), 1)  # earmarked
        out = desk.return_unclaimed("resv:a1", reason="reader left")
        self.assertEqual(out["quota_remaining"], 2)
        self.assertEqual(out["redeemed"], 0)

    def test_no_permit_produces_no_file(self):
        desk = self.desk()
        pid = self.page_id("letter_a", "guidance", "A-101", "standard")
        self.reserve(desk, "resv:bad", "reader-a", pid, signed=False)
        with self.assertRaises(NoPermitError):
            desk.issue("resv:bad", "w-ok", "original")
        self.assertEqual(list(self.out.iterdir()), [])
        self.assertIn("failure", [e["kind"] for e in desk.history("resv:bad")])

    def test_physical_count_not_multiplied_by_heads_or_resends(self):
        desk = self.desk(quota_total=2)
        pid = self.page_id("letter_a", "guidance", "A-101", "standard")
        rid = "resv:a1"
        self.reserve(desk, rid, "reader-a", pid)
        # Late re-sends / re-receipts from the old machine.
        for _ in range(3):
            self.reserve(desk, rid, "reader-a", pid)
        # Multiple heads / windows "issuing" the same reservation.
        first = desk.issue(rid, "w-ok", "original")
        for w in ("w-ok", "w-late", "w-narrow"):
            again = desk.issue(rid, w, "original")
            self.assertEqual(again["issuance_id"], first["issuance_id"])
        self.assertEqual(desk.physical_issuance_total(), 1)
        self.assertEqual(desk.pages_redeemed("reader-a"), 1)
        self.assertEqual(len(list(self.out.glob("*original*.html"))), 1)


# ---------------------------------------------------------------------------
# Duplicate handling / unreconciled windows
# ---------------------------------------------------------------------------

class ReceptionTests(DeskCase):
    def test_late_duplicate_adds_nothing(self):
        desk = self.desk()
        pid = self.page_id("letter_a", "guidance", "A-101", "standard")
        r1 = self.reserve(desk, "resv:a1", "reader-a", pid)
        before = r1["quota_remaining"]
        r2 = self.reserve(desk, "resv:a1", "reader-a", pid)
        self.assertTrue(r2["duplicate"])
        self.assertEqual(r2["quota_remaining"], before)
        self.assertEqual(len(desk.earmarks), 0)  # not accepted -> no earmark
        kinds = [e["kind"] for e in desk.history("resv:a1")]
        self.assertIn("late_duplicate", kinds)

    def test_duplicate_with_different_content_conflicts(self):
        desk = self.desk()
        p1 = self.page_id("letter_a", "guidance", "A-101", "standard")
        p2 = self.page_id("letter_b", "guidance", "B-202", "standard")
        self.reserve(desk, "resv:x", "reader-a", p1)
        with self.assertRaises(DuplicateConflict):
            self.reserve(desk, "resv:x", "reader-a", p2)

    def test_unreconciled_window_cannot_deliver(self):
        desk = self.desk()
        pid = self.page_id("letter_a", "guidance", "A-101", "standard")
        self.reserve(desk, "resv:a1", "reader-a", pid)
        with self.assertRaises(CapabilityError):
            desk.issue("resv:a1", "w-late", "original")
        # After reconciliation it may deliver.
        desk.reconcile("w-late")
        desk.issue("resv:a1", "w-late", "original")


# ---------------------------------------------------------------------------
# Two-window contention: hold-then-late
# ---------------------------------------------------------------------------

class TwoWindowTests(DeskCase):
    def test_hold_then_late_delivers_exactly_once(self):
        desk = self.desk(quota_total=2)
        pid = self.page_id("letter_a", "guidance", "A-101", "standard")
        rid = "resv:a1"
        self.reserve(desk, rid, "reader-a", pid)
        # w-narrow has only narrow paper (cannot produce the wide page);
        # w-late has not reconciled yet.
        result = desk.resolve_two_windows(rid, ["w-narrow", "w-late"])
        self.assertEqual(result["strategy"], "hold_then_late")
        self.assertGreaterEqual(result["deliveries"], 1)
        self.assertEqual(desk.issuance_count(rid), 1)
        self.assertEqual(desk.pages_redeemed("reader-a"), 1)
        self.assertEqual(desk.quota_remaining("reader-a"), 1)
        # One physical artifact for the delivery (+ the held one it came from).
        self.assertTrue(result["issuance"]["from_hold"])

    def test_late_receipts_after_resolution_add_nothing(self):
        desk = self.desk()
        pid = self.page_id("letter_a", "guidance", "A-101", "standard")
        rid = "resv:a1"
        self.reserve(desk, rid, "reader-a", pid)
        desk.resolve_two_windows(rid, ["w-ok", "w-late"])
        before = desk.physical_issuance_total()
        # Late duplicate from the old machine.
        self.reserve(desk, rid, "reader-a", pid)
        self.assertEqual(desk.physical_issuance_total(), before)
        self.assertEqual(desk.quota_remaining("reader-a"), 1)

    def test_no_capable_window_refuses(self):
        desk = self.desk()
        pid = self.page_id("letter_a", "guidance", "A-101", "standard")
        self.reserve(desk, "resv:a1", "reader-a", pid)
        with self.assertRaises(CapabilityError):
            desk.resolve_two_windows("resv:a1", ["w-narrow"])


# ---------------------------------------------------------------------------
# Device switching
# ---------------------------------------------------------------------------

class DeviceSwitchTests(DeskCase):
    def test_switch_to_lost_capability_keeps_quota_changes_deliverable(self):
        desk = self.desk()
        pid = self.page_id("letter_a", "guidance", "A-101", "standard")
        rid = "resv:a1"
        self.reserve(desk, rid, "reader-a", pid)
        desk.reservations[rid].device_id = "w-ok"
        switch = desk.switch_device(rid, "w-narrow")
        self.assertTrue(switch["quota_unchanged"])
        # w-ok could deliver both copies; w-narrow (narrow paper) delivers none.
        self.assertEqual(switch["before"]["deliverable_here"],
                         ["original", "reprint"])
        self.assertEqual(switch["after"]["deliverable_here"], [])
        self.assertLess(switch["deliverable_change"], 0)


# ---------------------------------------------------------------------------
# Queryability and persistence
# ---------------------------------------------------------------------------

class QueryTests(DeskCase):
    def test_history_includes_failures_before_and_after(self):
        desk = self.desk()
        pid = self.page_id("letter_a", "guidance", "A-101", "standard")
        self.reserve(desk, "resv:a1", "reader-a", pid)
        # Failure before success.
        with self.assertRaises(CapabilityError):
            desk.issue("resv:a1", "w-late", "original")
        self.assertIn("failure", [e["kind"] for e in desk.history("resv:a1")])
        desk.issue("resv:a1", "w-ok", "original")
        self.assertIn("issued", [e["kind"] for e in desk.history("resv:a1")])
        # Failure after success is also recorded: a narrow window cannot
        # produce the wide page, so even its reprint attempt fails audibly.
        with self.assertRaises(CapabilityError):
            desk.reprint("resv:a1", "w-narrow")
        self.assertIn("failure", [e["kind"] for e in desk.history("resv:a1")])

    def test_issue_refused_without_out_dir(self):
        desk = PrintDesk(self.manifest, self.editions, out_dir=None)
        desk.register_window("w-ok", ["wide", "narrow"])
        pid = self.page_id("letter_a", "guidance", "A-101", "standard")
        self.reserve(desk, "resv:a1", "reader-a", pid)
        with self.assertRaises(Exception):
            desk.issue("resv:a1", "w-ok", "original")

    def test_round_trip(self):
        desk = self.desk()
        pid = self.page_id("letter_a", "guidance", "A-101", "standard")
        self.reserve(desk, "resv:a1", "reader-a", pid)
        desk.issue("resv:a1", "w-ok", "original")
        desk.reprint("resv:a1", "w-ok")
        path = desk.save(self.tmp / "desk.json")
        raw = json.loads(path.read_text(encoding="utf-8"))
        reloaded = PrintDesk.from_dict(raw, self.manifest, self.editions,
                                       out_dir=self.out)
        self.assertEqual(reloaded.quota_remaining("reader-a"), 1)
        self.assertEqual(reloaded.physical_issuance_total(), 2)
        self.assertEqual(
            len(reloaded.history("resv:a1")), len(desk.history("resv:a1"))
        )


if __name__ == "__main__":
    unittest.main()
