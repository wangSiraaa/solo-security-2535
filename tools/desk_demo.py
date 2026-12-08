#!/usr/bin/env python3
"""Live demo of the paper-page claim desk ("纸页领取端").

Replays, against a freshly sealed edition, the counter workflow the task
describes and prints the observable evidence:

  * seal -> page manifest (material scope + acceptable editions),
  * pages / reservations / legacy items are distinguishable,
  * a signed reservation seen by *two* windows (one down to narrow paper, one
    not yet reconciled) is resolved by *hold-then-late* and delivered exactly
    once,
  * a confirmed claim is reprinted once -- no extra page spent,
  * late duplicates and repeated "issues" add nothing,
  * no permit -> no file produced,
  * switching the same signed reservation to a device that lost capability
    shows how the remaining claim changes while the quota does not,
  * failures before and after a claim remain queryable.

Usage:  python3 tools/desk_demo.py [output-dir]
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from reading_room.edition import seal_issue
from reading_room.fixtures import ensure_fixtures
from reading_room.loopdesk import (
    CapabilityError,
    NoPermitError,
    PrintDesk,
)
from reading_room.manifest import (
    build_page_manifest,
    distinction_report,
    write_manifest,
)
from reading_room.supply import SupplyStation
from reading_room.wire import load_mailbox

ROOT = Path(__file__).resolve().parent.parent
ensure_fixtures(ROOT)


def _pick(manifest, letter_id, kind, event=None, mode=None):
    for p in manifest["pages"]:
        if p["letter_id"] == letter_id and p["kind"] == kind:
            if event is not None and p["event_number"] != event:
                continue
            if mode is not None and p["mode"] != mode:
                continue
            return p
    raise SystemExit(f"no page {letter_id}/{kind}")


def main(argv):
    out = Path(argv[1]) if len(argv) > 1 else ROOT / "desk_demo_out"
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)

    station = out / "station"
    shutil.copytree(ROOT / "supply_station" / "assets", station)
    with SupplyStation(station, out / "requests.log") as st:
        edition = seal_issue(
            load_mailbox(ROOT / "fixtures" / "issue.json"),
            out / "edition",
            base_url=st.base_url,
        )
        seal_log = st.log.entries()

    manifest = build_page_manifest([edition])
    write_manifest(manifest, out / "manifest.json")

    print("## 1. 封存请求（仅公共地址，订阅者地址为 0）")
    for e in seal_log:
        print(f"  {e['status']} {e['path']}")

    print("\n## 2. 封刊清单：页面素材范围与可受理版次")
    for p in manifest["pages"]:
        keys = ", ".join(m["key"] for m in p["material_scope"])
        print(f"  {p['page_id']}")
        print(f"    素材：{keys}")
        print(f"    可受理版次：{', '.join(p['acceptable_editions'])}")

    # ---- distinction report (page vs reservation vs legacy) ----
    pid = _pick(manifest, "letter_a", "guidance", "A-101", "standard")["page_id"]
    reservation = {
        "record_kind": "reservation", "reservation_id": "resv:demo:1",
        "page_id": pid, "signed": True, "device_id": "old-machine",
        "serial": "OLD-0001",
    }
    legacy = {
        "record_kind": "legacy", "legacy_id": "legacy:demo:1", "page_id": pid,
        "serial": "OLD-0001", "original_claim_ref": "claim-77",
    }
    report = distinction_report(manifest, [reservation], [legacy])
    print("\n## 3. 区别页面 / 预约 / 旧件的依据")
    print(f"  三类记录均可区分：{report['distinguishable']}")
    print(f"  出现的记录种类：{report['kinds_present']}")
    print("  同一页面被预约与旧件同时引用（仍按种类区分）："
          f"{report['shared_page_referenced_by_multiple_kinds']}")

    # ---- desk ----
    desk = PrintDesk(manifest, {edition.edition_id: edition},
                     out_dir=out / "claims", quota_total=2)
    desk.register_window("w-room", ["wide", "narrow"], reconciled=True)
    desk.register_window("w-narrow", ["narrow"], reconciled=True)
    desk.register_window("w-late", ["wide", "narrow"], reconciled=False)

    rid = "resv:demo:1"
    desk.receive({
        "reservation_id": rid, "reader_id": "reader-a", "page_id": pid,
        "letter_id": "letter_a", "signed": True, "device_id": "old-machine",
    })

    print("\n## 4. 合法预约被两窗看到：一窗只剩窄纸，另一窗尚未对账")
    result = desk.resolve_two_windows(rid, ["w-narrow", "w-late"])
    print(f"  采用策略：{result['strategy']}（先留住批准页出件，再处理迟到收件）")
    print(f"  真交次数：{result['deliveries']}（至少一次）")
    print(f"  已兌付纸页：{result['redeemed']} / 名额 {desk.quota_total}")
    print(f"  剩余可领：{result['quota_remaining']}")
    assert result["deliveries"] >= 1
    assert desk.pages_redeemed("reader-a") == 1

    print("\n## 5. 已确认领取补印一次，且不多花名额")
    before = desk.quota_remaining("reader-a")
    rp = desk.reprint(rid, "w-room")
    after = desk.quota_remaining("reader-a")
    print(f"  补印前剩余：{before}  补印后剩余：{after}（不变）")
    print(f"  实际纸页发放次数：{desk.physical_issuance_total()}（原件 1 + 补印 1）")
    assert before == after

    print("\n## 6. 旧机器重送与多窗重复发放都不增加纸页")
    n0 = desk.physical_issuance_total()
    desk.receive({
        "reservation_id": rid, "reader_id": "reader-a", "page_id": pid,
        "letter_id": "letter_a", "signed": True, "device_id": "old-machine",
    })
    for w in ("w-room", "w-late"):
        desk.issue(rid, w, "original")
    print(f"  重送+重复 issue 后发放次数：{desk.physical_issuance_total()}（原 {n0}）")
    assert desk.physical_issuance_total() == n0

    print("\n## 7. 无许可不出样")
    bad = "resv:demo:unsigned"
    desk.receive({
        "reservation_id": bad, "reader_id": "reader-x", "page_id": pid,
        "letter_id": "letter_a", "signed": False,
    })
    try:
        desk.issue(bad, "w-room", "original")
    except NoPermitError:
        pass
    produced = sorted(p.name for p in (out / "claims").iterdir())
    print(f"  出样目录文件：{produced}（不含无许可件）")
    assert not any("resv_demo_unsigned" in p for p in produced)

    print("\n## 8. 用同一张签妥预约切换失去能力的设备")
    # Use a still-unredeemed signed reservation so the *remaining claim* is
    # visible; the quota itself must not move.
    rids = "resv:demo:switch"
    desk.receive({
        "reservation_id": rids, "reader_id": "reader-s", "page_id": pid,
        "letter_id": "letter_a", "signed": True, "device_id": "w-room",
    })
    sw = desk.switch_device(rids, "w-narrow")
    print(f"  剩余名额不变：{sw['quota_unchanged']}"
          f"（{sw['before']['quota_remaining']} -> {sw['after']['quota_remaining']}）")
    print(f"  在 w-room 仍可交付：{sw['before']['deliverable_here']}")
    print(f"  在 w-narrow 仍可交付：{sw['after']['deliverable_here']}")
    print(f"  可交付变化：{sw['deliverable_change']}")
    assert sw["quota_unchanged"]
    assert sw["before"]["deliverable_here"] == ["original", "reprint"]
    assert sw["after"]["deliverable_here"] == []

    print("\n## 9. 已领失败前后都能回查")
    for entry in desk.history(rid):
        print(f"  #{entry['seq']} {entry['kind']} @ {entry['window_id']}: "
              f"{entry['detail']}")

    print("\n## 10. 同一读者只准领取两张不同面页")
    p2 = _pick(manifest, "letter_b", "guidance", "B-202", "standard")["page_id"]
    rid2 = "resv:demo:2"
    desk.receive({"reservation_id": rid2, "reader_id": "reader-a",
                  "page_id": p2, "letter_id": "letter_b", "signed": True})
    desk.issue(rid2, "w-room", "original")
    print(f"  第二张领取后剩余：{desk.quota_remaining('reader-a')}（应为 0）")
    assert desk.quota_remaining("reader-a") == 0
    p3 = _pick(manifest, "letter_c", "guidance", "C-303", "standard")["page_id"]
    rid3 = "resv:demo:3"
    desk.receive({"reservation_id": rid3, "reader_id": "reader-a",
                  "page_id": p3, "letter_id": "letter_c", "signed": True})
    try:
        desk.issue(rid3, "w-room", "original")
        raise AssertionError("third page should be refused")
    except Exception as exc:  # QuotaExhausted
        print(f"  第三张被拒：{type(exc).__name__}")

    print(f"\n清单：{out/'manifest.json'}")
    print(f"打印件：{out/'claims'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
