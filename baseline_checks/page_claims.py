"""Baseline: the paper-page claim desk satisfies its core invariants.

Seals the base issue, builds the page manifest, and drives a two-window
contention plus reprint / late-resend / no-permit / quota / device-switch
scenario, asserting the rules the service window must keep.
"""

from pathlib import Path
from tempfile import TemporaryDirectory

from reading_room.edition import seal_issue
from reading_room.fixtures import ensure_fixtures
from reading_room.loopdesk import NoPermitError, PrintDesk, QuotaExhausted
from reading_room.manifest import build_page_manifest
from reading_room.supply import SupplyStation
from reading_room.wire import load_mailbox

ROOT = Path(__file__).resolve().parent.parent
ensure_fixtures(ROOT)

with TemporaryDirectory() as directory:
    root = Path(directory)
    station = root / "images"
    import shutil

    shutil.copytree(ROOT / "supply_station" / "assets", station)
    with SupplyStation(station, root / "requests.log") as server:
        edition = seal_issue(
            load_mailbox(ROOT / "fixtures" / "issue.json"),
            root / "edition",
            base_url=server.base_url,
        )
        assert not [e for e in server.log.entries() if e["path"].startswith("/sub/")]

    manifest = build_page_manifest([edition])
    pid = next(
        p["page_id"] for p in manifest["pages"]
        if p["letter_id"] == "letter_a" and p["kind"] == "guidance"
        and p["event_number"] == "A-101" and p["mode"] == "standard"
    )

    desk = PrintDesk(manifest, {edition.edition_id: edition},
                     out_dir=root / "claims", quota_total=2)
    desk.register_window("w-room", ["wide", "narrow"], reconciled=True)
    desk.register_window("w-narrow", ["narrow"], reconciled=True)
    desk.register_window("w-late", ["wide", "narrow"], reconciled=False)

    rid = "resv:base:1"
    desk.receive({"reservation_id": rid, "reader_id": "reader-a",
                  "page_id": pid, "letter_id": "letter_a", "signed": True})

    # Two windows: one narrow, one unreconciled -> hold-then-late, one delivery.
    result = desk.resolve_two_windows(rid, ["w-narrow", "w-late"])
    assert result["deliveries"] >= 1
    assert desk.pages_redeemed("reader-a") == 1

    # Reprint once, no extra page.
    q0 = desk.quota_remaining("reader-a")
    desk.reprint(rid, "w-room")
    assert desk.quota_remaining("reader-a") == q0
    assert desk.physical_issuance_total() == 2

    # Late resend + repeated issue add nothing.
    n0 = desk.physical_issuance_total()
    desk.receive({"reservation_id": rid, "reader_id": "reader-a",
                  "page_id": pid, "letter_id": "letter_a", "signed": True})
    desk.issue(rid, "w-late", "original")
    assert desk.physical_issuance_total() == n0

    # No permit -> no file.
    bad = "resv:base:bad"
    desk.receive({"reservation_id": bad, "reader_id": "reader-x",
                  "page_id": pid, "letter_id": "letter_a", "signed": False})
    try:
        desk.issue(bad, "w-room", "original")
        raise AssertionError("no-permit issue should fail")
    except NoPermitError:
        pass
    assert not any("resv_base_bad" in p.name for p in (root / "claims").iterdir())

    # Third distinct page for the same reader is refused.
    p2 = next(p["page_id"] for p in manifest["pages"]
              if p["letter_id"] == "letter_b" and p["kind"] == "guidance"
              and p["event_number"] == "B-202" and p["mode"] == "standard")
    p3 = next(p["page_id"] for p in manifest["pages"]
              if p["letter_id"] == "letter_c" and p["kind"] == "guidance"
              and p["event_number"] == "C-303" and p["mode"] == "standard")
    desk.receive({"reservation_id": "resv:base:2", "reader_id": "reader-a",
                  "page_id": p2, "letter_id": "letter_b", "signed": True})
    desk.issue("resv:base:2", "w-room", "original")
    desk.receive({"reservation_id": "resv:base:3", "reader_id": "reader-a",
                  "page_id": p3, "letter_id": "letter_c", "signed": True})
    try:
        desk.issue("resv:base:3", "w-room", "original")
        raise AssertionError("third page should be refused")
    except QuotaExhausted:
        pass

    # Switching a still-unredeemed signed reservation changes deliverability
    # but not the quota.
    switch_rid = "resv:base:switch"
    desk.receive({"reservation_id": switch_rid, "reader_id": "reader-s",
                  "page_id": pid, "letter_id": "letter_a", "signed": True,
                  "device_id": "w-room"})
    sw = desk.switch_device(switch_rid, "w-narrow")
    assert sw["quota_unchanged"]
    assert sw["before"]["deliverable_here"] == ["original", "reprint"]
    assert sw["after"]["deliverable_here"] == []

    # Failures before and after a claim are queryable.
    kinds = [e["kind"] for e in desk.history(rid)]
    assert "issued" in kinds and "late_duplicate" in kinds

print("The paper-page claim desk keeps quota, reprint, late-resend, no-permit and device-switch invariants.")
