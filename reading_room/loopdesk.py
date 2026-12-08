"""Paper-page claim desk: the "纸页领取端" behind the service window.

This is the counter where readers actually *take* printed pages.  It sits in
front of the seal-side :mod:`reading_room.manifest` and enforces, in one
place, the rules the desk keeps repeating:

* **两张面页 / 名额.**  A reader may redeem at most ``quota_total`` (default 2)
  distinct pages for an issue.  A *confirmed* claim may be **reprinted once**
  without spending another page: originals redeem one unit, reprints redeem
  none.  All paper accounting is per *reader*, never per window, per head
  count or per resend.
* **补印不多花名额.**  ``issue(..., copy_kind="reprint")`` never touches the
  reader's allowance and is at most one per confirmed original.
* **发放次数不乘人数/重送.**  A physical issuance is keyed by
  ``(reservation_id, copy_kind)``.  However many windows accept the same
  reservation, or however many times the old machine resends it, there is at
  most one original and at most one reprint.
* **无许可页不出样.**  Without a signed reservation, :meth:`PrintDesk.issue`
  refuses before rendering anything; no file is produced.
* **保存联号 / 物理领取状态 / 纸额.**  Each window keeps its own ledger entry
  (serial, physical state, paper allowance).  An unreconciled window's
  allowance is deliberately *not* trusted until :meth:`reconcile`.
* **已领失败前后都能回查.**  Failures (no permit, capability lost, quota
  exhausted, bad reprint) are audited exactly like issuances, so the desk can
  be queried before and after a failed claim.
* **同一夹迟到两次不增加纸页.**  A duplicate/late copy of the same
  reservation is recognised by id and produces no new earmark, no new
  issuance, no change in remaining pages.
* **切换失去能力的设备.**  :meth:`switch_device` re-reports the remaining
  deliverable copies at the new device while leaving the legal allowance
  intact.

Two-window contention
---------------------
One legitimate reservation can be seen by two windows: one is down to narrow
paper (cannot produce a wide multi-item page), the other has not reconciled
its ledger yet.  The desk chooses the **hold-then-late** path:

1. hold the approved page's *physical output* at a window that really can
   produce it (capability, not reconciliation, is what matters for a hold),
2. then absorb the late / duplicate receipts (they add nothing),
3. reconcile the late window, and
4. deliver the held original **exactly once**.

That guarantees at least one genuine delivery to the entitled reader while
keeping the remainder consistent.  (The alternative -- reindexing the print
page count to the final claim -- is not used; holding the physical output is
the cheaper invariant to prove.)
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from . import routing
from .edition import Edition
from .manifest import PageSpec

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class DeskError(RuntimeError):
    """Base class for refusals at the paper desk."""


class NoPermitError(DeskError):
    """No signed reservation -> no page may be produced."""


class QuotaExhausted(DeskError):
    """The reader's page allowance is used up, or no paper is left."""


class CapabilityError(DeskError):
    """The window cannot produce this page (paper size or reconciliation)."""


class ReprintNotAllowed(DeskError):
    """A reprint was requested without a confirmed original, or twice."""


class DuplicateConflict(DeskError):
    """The same reservation id was reused for different content."""


# ---------------------------------------------------------------------------
# Small records
# ---------------------------------------------------------------------------


@dataclass
class Window:
    window_id: str
    paper_sizes: frozenset[str]
    reconciled: bool = True

    def can_produce(self, paper_size: str) -> bool:
        return paper_size in self.paper_sizes

    def can_deliver(self, paper_size: str) -> bool:
        return self.reconciled and self.can_produce(paper_size)

    def to_dict(self) -> dict:
        return {
            "window_id": self.window_id,
            "paper_sizes": sorted(self.paper_sizes),
            "reconciled": self.reconciled,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "Window":
        return cls(
            window_id=raw["window_id"],
            paper_sizes=frozenset(raw.get("paper_sizes", [])),
            reconciled=bool(raw.get("reconciled", True)),
        )


@dataclass
class Reservation:
    reservation_id: str
    reader_id: str
    page_id: str
    letter_id: str
    signed: bool
    device_id: str = ""
    origin: str = "old_machine"
    received_at: float | None = None
    serial: str = ""
    state: str = "received"  # received | held | claimed | failed | returned
    event_number: str | None = None
    mode: str | None = None

    def fingerprint(self) -> tuple:
        return (
            self.reader_id, self.page_id, self.letter_id, self.event_number,
            self.mode, bool(self.signed),
        )

    def to_dict(self) -> dict:
        return {
            "reservation_id": self.reservation_id,
            "reader_id": self.reader_id,
            "page_id": self.page_id,
            "letter_id": self.letter_id,
            "signed": self.signed,
            "device_id": self.device_id,
            "origin": self.origin,
            "received_at": self.received_at,
            "serial": self.serial,
            "state": self.state,
            "event_number": self.event_number,
            "mode": self.mode,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "Reservation":
        return cls(
            reservation_id=raw["reservation_id"],
            reader_id=raw["reader_id"],
            page_id=raw["page_id"],
            letter_id=raw["letter_id"],
            signed=bool(raw["signed"]),
            device_id=raw.get("device_id", ""),
            origin=raw.get("origin", "old_machine"),
            received_at=raw.get("received_at"),
            serial=raw.get("serial", ""),
            state=raw.get("state", "received"),
            event_number=raw.get("event_number"),
            mode=raw.get("mode"),
        )


def _safe_name(text: str) -> str:
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in text)


# ---------------------------------------------------------------------------
# The desk
# ---------------------------------------------------------------------------


class PrintDesk:
    """Stateful paper-page claim desk over one manifest and its editions."""

    def __init__(self, manifest: dict, editions: dict[str, Edition],
                 out_dir=None, quota_total: int = 2):
        self.manifest = manifest
        self.pages = {p["page_id"]: PageSpec.from_dict(p) for p in manifest["pages"]}
        self.editions = editions
        self.out_dir = Path(out_dir) if out_dir is not None else None
        if self.out_dir is not None:
            self.out_dir.mkdir(parents=True, exist_ok=True)

        self.quota_total = int(quota_total)

        self.windows: dict[str, Window] = {}
        self.reservations: dict[str, Reservation] = {}
        #: reader -> number of originals redeemed (delivered)
        self.redeemed: dict[str, int] = {}
        #: reader -> set of page ids already redeemed by that reader
        self.redeemed_pages: dict[str, set[str]] = {}
        #: reservation ids whose allowance is earmarked but not yet redeemed
        self.earmarks: set[str] = set()
        #: (reservation_id, copy_kind) -> issuance record
        self.issuances: dict[tuple[str, str], dict] = {}
        #: reservation_id -> hold record (the physically held output)
        self.holds: dict[str, dict] = {}
        #: (window_id, reservation_id) -> ledger entry
        self.ledgers: dict[tuple[str, str], dict] = {}
        #: per-window serial counters
        self._serial_counter: dict[str, int] = {}
        #: ordered audit trail
        self.audit: list[dict] = []
        self._seq = 0

    # -- time / audit ---------------------------------------------------

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _audit(self, kind: str, rid: str | None, window_id: str | None,
               detail: dict | None = None, at: float | None = None) -> dict:
        entry = {
            "seq": self._next_seq(),
            "kind": kind,
            "reservation_id": rid,
            "window_id": window_id,
            "at": at,
            "detail": detail or {},
        }
        self.audit.append(entry)
        return entry

    # -- windows --------------------------------------------------------

    def register_window(self, window_id: str, paper_sizes,
                        reconciled: bool = True) -> Window:
        window = Window(window_id, frozenset(paper_sizes), reconciled)
        self.windows[window_id] = window
        self._audit("window_registered", None, window_id,
                    {"paper_sizes": sorted(window.paper_sizes),
                     "reconciled": reconciled})
        return window

    def reconcile(self, window_id: str, at: float | None = None) -> None:
        """Reconcile a window's ledger against the desk's authoritative quota.

        Before reconciliation a window's saved paper allowance may be stale; we
        deliberately ignore it and recompute from the desk.
        """
        window = self.windows[window_id]
        window.reconciled = True
        for (wid, rid), ledger in self.ledgers.items():
            if wid != window_id:
                continue
            res = self.reservations[rid]
            ledger["paper_allowance"] = self.quota_remaining(res.reader_id)
        self._audit("reconciled", None, window_id, {})

    # -- quota ----------------------------------------------------------

    def _reader_earmarks(self, reader_id: str) -> int:
        return sum(
            1 for rid in self.earmarks
            if self.reservations[rid].reader_id == reader_id
        )

    def quota_remaining(self, reader_id: str) -> int:
        """Pages this reader may still redeem (earmarks reserved, not yet used)."""
        return (
            self.quota_total
            - self.redeemed.get(reader_id, 0)
            - self._reader_earmarks(reader_id)
        )

    def pages_redeemed(self, reader_id: str) -> int:
        return self.redeemed.get(reader_id, 0)

    def _earmark(self, rid: str) -> None:
        """Reserve one page for this reservation, once -- never per window."""
        if rid in self.earmarks:
            return
        res = self.reservations[rid]
        page = self.pages[res.page_id]
        # 两张面页 must be *distinct* pages: re-claiming an already redeemed
        # page would spend a page for nothing.
        if page.page_id in self.redeemed_pages.get(res.reader_id, set()):
            raise QuotaExhausted(
                f"读者 {res.reader_id!r} 已领取过该面页，不能重复占名额"
            )
        if self.quota_remaining(res.reader_id) < 1:
            raise QuotaExhausted(
                f"读者 {res.reader_id!r} 的两张面页名额已用尽"
            )
        self.earmarks.add(rid)

    def _release_earmark(self, rid: str) -> None:
        self.earmarks.discard(rid)

    # -- receiving reservations ----------------------------------------

    def receive(self, payload: dict, at: float | None = None) -> dict:
        """Receive a reservation from the old machine (idempotent by id).

        A late duplicate of the *same* reservation is recognised and changes
        nothing: no new earmark, no new issuance, no change in claimable pages.
        """
        rid = payload.get("reservation_id")
        if not rid:
            raise DeskError("缺 reservation_id")
        if not rid.startswith("resv:"):
            raise DeskError(f"预约编号 {rid!r} 不在 resv: 命名空间")
        page_id = payload.get("page_id")
        if page_id not in self.pages:
            raise DeskError(f"预约引用的页面 {page_id!r} 不在封刊清单中")

        incoming = Reservation(
            reservation_id=rid,
            reader_id=payload.get("reader_id", ""),
            page_id=page_id,
            letter_id=payload.get("letter_id", self.pages[page_id].letter_id),
            signed=bool(payload.get("signed", False)),
            device_id=payload.get("device_id", ""),
            origin=payload.get("origin", "old_machine"),
            received_at=payload.get("received_at", at),
            serial=payload.get("serial", ""),
            event_number=payload.get("event_number", self.pages[page_id].event_number),
            mode=payload.get("mode", self.pages[page_id].mode),
        )
        if not incoming.reader_id:
            raise DeskError("预约缺 reader_id")

        existing = self.reservations.get(rid)
        if existing is not None:
            if existing.fingerprint() != incoming.fingerprint():
                self._audit("duplicate_conflict", rid, None, {}, at)
                raise DuplicateConflict(
                    f"预约 {rid!r} 复用了编号却换了内容"
                )
            # Late / duplicate copy: absorb, change nothing.
            self._audit("late_duplicate", rid, None,
                        {"device_id": incoming.device_id}, at)
            return {
                "duplicate": True,
                "reservation": existing,
                "quota_remaining": self.quota_remaining(existing.reader_id),
            }

        self.reservations[rid] = incoming
        self._audit("received", rid, None,
                    {"device_id": incoming.device_id, "signed": incoming.signed},
                    at)
        return {
            "duplicate": False,
            "reservation": incoming,
            "quota_remaining": self.quota_remaining(incoming.reader_id),
        }

    # -- windows accept and keep their own ledger ----------------------

    def accept(self, rid: str, window_id: str,
               at: float | None = None) -> dict:
        """Window accepts the reservation and records serial/state/allowance."""
        res = self._require(rid)
        window = self._require_window(window_id)
        if not res.signed:
            self._fail(rid, window_id, "no_permit", at, NoPermitError)
            raise NoPermitError("无签妥预约，窗口不得受理出样")

        self._earmark(rid)

        key = (window_id, rid)
        if key in self.ledgers:
            return self.ledgers[key]

        n = self._serial_counter.get(window_id, 0) + 1
        self._serial_counter[window_id] = n
        serial = f"{window_id}#{n:04d}"
        ledger = {
            "window_id": window_id,
            "reservation_id": rid,
            "serial": serial,
            "physical_state": "none",  # none | held | issued | failed | returned
            "paper_allowance": self.quota_remaining(res.reader_id),
            "reconciled": window.reconciled,
        }
        self.ledgers[key] = ledger
        res.serial = res.serial or serial
        self._audit("accepted", rid, window_id,
                    {"serial": serial,
                     "paper_allowance": ledger["paper_allowance"]}, at)
        return ledger

    # -- rendering the physical page -----------------------------------

    def _render_page(self, res: Reservation, tag: str) -> tuple[Path, str]:
        page = self.pages[res.page_id]
        # 可受理版次 (acceptable editions): prefer the canonical edition, but
        # fall back to any acceptable edition that is actually loaded here.
        edition = self.editions.get(page.edition_id)
        if edition is None:
            for ed_id in page.acceptable_editions:
                if ed_id in self.editions:
                    edition = self.editions[ed_id]
                    break
        if edition is None:
            raise CapabilityError(
                f"可受理版次 {page.acceptable_editions or [page.edition_id]!r} "
                "均未在本台加载，无法制作打印件"
            )
        letter = edition.letter(res.letter_id)
        if page.kind == "guidance":
            from .reader import render_guidance_html

            text = render_guidance_html(
                edition, letter, page.event_number, mode=page.mode
            )
        else:
            from .reader import render_letter_html

            text = render_letter_html(edition, letter)

        # Compliance gate: the produced page must actually match its spec.
        if page.kind == "guidance":
            if page.event_number not in text:
                raise DeskError("打印件不符合预约的活动号")
            if page.mode == routing.STEP_FREE and (
                "[楼梯]" in text or "本路线全程无楼梯" not in text
            ):
                raise DeskError("无障碍打印件仍含楼梯，不合规")
        if self.out_dir is None:
            raise DeskError("未指定出样目录，不能实际制作打印件")
        fname = f"{_safe_name(res.reservation_id)}__{tag}.html"
        path = self.out_dir / fname
        path.write_text(text, encoding="utf-8")
        return path, text

    def _held_or_render(self, res: Reservation, window_id: str,
                        tag: str) -> tuple[Path, str, bool]:
        hold = self.holds.get(res.reservation_id)
        if hold is not None and hold["window_id"] == window_id and Path(
            hold["physical_file"]
        ).exists():
            return Path(hold["physical_file"]), "", True
        path, text = self._render_page(res, tag)
        return path, text, False

    # -- issuing / delivering ------------------------------------------

    def issue(self, rid: str, window_id: str, copy_kind: str = "original",
              at: float | None = None) -> dict:
        """Actually make a compliant printout and record one physical issuance.

        Idempotent on ``(rid, copy_kind)``: repeated calls (more windows, more
        resends) return the first issuance without printing again or moving
        quota.
        """
        res = self._require(rid)
        window = self._require_window(window_id)
        page = self.pages[res.page_id]

        if not res.signed:
            self._fail(rid, window_id, "no_permit", at, NoPermitError)
            raise NoPermitError("无签妥预约，不出样")

        key = (rid, copy_kind)
        if key in self.issuances:
            # A repeated request (other window, resent machine, same reader) is
            # a resend, not a new issuance: return the first one untouched.
            self._audit("idempotent_hit", rid, window_id,
                        {"copy_kind": copy_kind}, at)
            return self.issuances[key]

        if not window.reconciled:
            self._fail(rid, window_id, "unreconciled", at, CapabilityError)
            raise CapabilityError(
                f"窗口 {window_id!r} 尚未对账，不得交付纸页"
            )
        if not window.can_produce(page.paper_size):
            self._fail(rid, window_id, "paper_capability", at, CapabilityError)
            raise CapabilityError(
                f"窗口 {window_id!r} 只有 {sorted(window.paper_sizes)}，"
                f"无法出 {page.paper_size} 页面"
            )

        if copy_kind == "original":
            if rid not in self.earmarks:
                self._earmark(rid)  # direct issue without a prior accept
            path, _text, from_hold = self._held_or_render(res, window_id, "original")
            self._release_earmark(rid)
            self.redeemed[res.reader_id] = self.redeemed.get(res.reader_id, 0) + 1
            self.redeemed_pages.setdefault(res.reader_id, set()).add(page.page_id)
            if res.reservation_id in self.holds:
                self.holds[res.reservation_id]["consumed"] = True
            res.state = "claimed"
            self._mark_ledger(window_id, rid, "issued")
        elif copy_kind == "reprint":
            if (rid, "original") not in self.issuances:
                self._fail(rid, window_id, "reprint_wo_original", at,
                           ReprintNotAllowed)
                raise ReprintNotAllowed("未确认的领取不能补印")
            if (rid, "reprint") in self.issuances:
                raise ReprintNotAllowed("同一领取只能补印一次")
            path, _text, from_hold = self._held_or_render(res, window_id, "reprint")
            # A reprint spends no page allowance.
            self._mark_ledger(window_id, rid, "issued")
        else:
            raise DeskError(f"未知的 copy_kind {copy_kind!r}")

        issuance = {
            "record_kind": "issuance",
            "issuance_id": f"issue:{_safe_name(rid)}:{copy_kind}",
            "reservation_id": rid,
            "reader_id": res.reader_id,
            "copy_kind": copy_kind,
            "window_id": window_id,
            "serial": self.ledgers.get((window_id, rid), {}).get("serial", res.serial),
            "physical_file": str(path),
            "from_hold": from_hold,
            "paper_allowance_after": self.quota_remaining(res.reader_id),
            "at": at,
        }
        self.issuances[key] = issuance
        self._audit("issued", rid, window_id,
                    {"copy_kind": copy_kind, "physical_file": str(path),
                     "quota_remaining": self.quota_remaining(res.reader_id)}, at)
        return issuance

    def reprint(self, rid: str, window_id: str, at: float | None = None) -> dict:
        return self.issue(rid, window_id, copy_kind="reprint", at=at)

    def hold(self, rid: str, window_id: str,
             at: float | None = None) -> dict:
        """Hold the approved page's *physical output* without delivering it.

        A hold needs the paper capability but not reconciliation: a window that
        can physically print but has not yet reconciled may keep the output
        safe, while it must not hand it out.
        """
        res = self._require(rid)
        window = self._require_window(window_id)
        page = self.pages[res.page_id]

        if not res.signed:
            self._fail(rid, window_id, "no_permit", at, NoPermitError)
            raise NoPermitError("无签妥预约，不得留住/制作批准页出件")
        if (rid, "original") in self.issuances:
            raise DeskError("该预约的原件已交付，不能再次留住")
        existing = self.holds.get(rid)
        if existing is not None and not existing.get("consumed"):
            self._audit("hold_idempotent", rid, window_id, {}, at)
            return existing
        if not window.can_produce(page.paper_size):
            self._fail(rid, window_id, "paper_capability", at, CapabilityError)
            raise CapabilityError(
                f"窗口 {window_id!r} 无法出 {page.paper_size} 页面，不能留住出件"
            )
        self._earmark(rid)
        path, _text = self._render_page(res, "held")
        hold = {
            "record_kind": "hold",
            "reservation_id": rid,
            "window_id": window_id,
            "physical_file": str(path),
            "consumed": False,
            "at": at,
        }
        self.holds[rid] = hold
        res.state = "held"
        self._mark_ledger(window_id, rid, "held")
        self._audit("held", rid, window_id, {"physical_file": str(path)}, at)
        return hold

    def _mark_ledger(self, window_id: str, rid: str, state: str) -> None:
        ledger = self.ledgers.get((window_id, rid))
        if ledger is None:
            return
        ledger["physical_state"] = state
        ledger["paper_allowance"] = self.quota_remaining(
            self.reservations[rid].reader_id
        )

    # -- returning unclaimed allowance ---------------------------------

    def return_unclaimed(self, rid: str, reason: str = "",
                         at: float | None = None) -> dict:
        """Return the unclaimed page allowance; nothing is redeemed."""
        res = self._require(rid)
        if (rid, "original") in self.issuances:
            raise DeskError("原件已兑付，不能再退回名额")
        self._release_earmark(rid)
        if rid in self.holds:
            self.holds[rid]["consumed"] = True
        res.state = "returned"
        self._audit("returned", rid, None, {"reason": reason}, at)
        return {
            "reservation_id": rid,
            "quota_remaining": self.quota_remaining(res.reader_id),
            "redeemed": self.pages_redeemed(res.reader_id),
        }

    # -- queryability ---------------------------------------------------

    def history(self, rid: str) -> list[dict]:
        """Every audited event for this reservation, failures included."""
        return [e for e in self.audit if e["reservation_id"] == rid]

    def ledger_entries(self, rid: str) -> list[dict]:
        return [dict(l) for (wid, r), l in self.ledgers.items() if r == rid]

    def issuance_count(self, rid: str) -> int:
        return sum(1 for (r, _k) in self.issuances if r == rid)

    def physical_issuance_total(self) -> int:
        return len(self.issuances)

    def entitlement(self, rid: str, window_id: str | None = None) -> dict:
        """Remaining claim: what copies are still legally obtainable, and
        whether the given window can deliver them now."""
        res = self._require(rid)
        page = self.pages[res.page_id]
        original_done = (rid, "original") in self.issuances
        reprint_done = (rid, "reprint") in self.issuances

        pending = []
        if not original_done:
            pending.append("original")
        # The one permitted reprint stays obtainable until it is actually made.
        if res.signed and not reprint_done:
            pending.append("reprint")

        deliverable = list(pending)
        if window_id is not None:
            window = self.windows.get(window_id)
            if window is None or not window.can_deliver(page.paper_size):
                deliverable = []
        return {
            "reservation_id": rid,
            "reader_id": res.reader_id,
            "pending_copies": pending,
            "deliverable_here": deliverable,
            "quota_remaining": self.quota_remaining(res.reader_id),
            "redeemed": self.pages_redeemed(res.reader_id),
            "physical_issuances": self.issuance_count(rid),
        }

    def switch_device(self, rid: str, new_window_id: str,
                      at: float | None = None) -> dict:
        """Point the same signed reservation at a device that lost capability.

        The reader's *legal* allowance is unchanged; only what the new device
        can still deliver changes.  Report both sides so the difference in
        remaining claim is explicit.
        """
        res = self._require(rid)
        self._require_window(new_window_id)
        prev_device = res.device_id or None
        if prev_device is not None and prev_device not in self.windows:
            prev_device = None
        before = self.entitlement(rid, prev_device)
        res.device_id = new_window_id
        after = self.entitlement(rid, new_window_id)
        self._audit("device_switched", rid, new_window_id,
                    {"before_deliverable": before["deliverable_here"],
                     "after_deliverable": after["deliverable_here"]}, at)
        return {
            "reservation_id": rid,
            "previous_window_id": prev_device,
            "new_window_id": new_window_id,
            "before": before,
            "after": after,
            "quota_unchanged": before["quota_remaining"] == after["quota_remaining"],
            "deliverable_change": (
                len(after["deliverable_here"]) - len(before["deliverable_here"])
            ),
        }

    # -- two-window resolution (chosen: hold-then-late) -----------------

    def resolve_two_windows(self, rid: str, window_ids, at: float | None = None) -> dict:
        """Resolve a reservation seen by two windows via *hold-then-late*.

        Exactly one genuine delivery is made to the entitled reader; late /
        duplicate receipts add nothing, and the remainder stays consistent.
        """
        res = self._require(rid)
        page = self.pages[res.page_id]
        windows = [self._require_window(w) for w in window_ids]

        if not res.signed:
            self._fail(rid, None, "no_permit", at, NoPermitError)
            raise NoPermitError("无签妥预约，不能保证真交")

        produced = [w for w in windows if w.can_produce(page.paper_size)]
        if not produced:
            self._fail(rid, None, "no_producer", at, CapabilityError)
            raise CapabilityError(
                f"没有窗口能出 {page.paper_size} 页面，无法真交"
            )

        # Prefer a reconciled producer so the hold can become a delivery.
        producer = next((w for w in produced if w.reconciled), produced[0])

        # 1) hold the approved page's physical output *before* late receipts.
        self.hold(rid, producer.window_id, at=at)

        # 2) record what the non-producing windows observed (no output).
        for w in windows:
            if w is producer:
                continue
            if not w.can_produce(page.paper_size):
                self._audit("capability_observed", rid, w.window_id,
                            {"paper_sizes": sorted(w.paper_sizes)}, at)
            else:
                self._audit("late_accept", rid, w.window_id, {}, at)
                self.accept(rid, w.window_id, at=at)

        # 3) reconcile the producer if it had not reconciled yet.
        if not producer.reconciled:
            self.reconcile(producer.window_id, at=at)

        # 4) deliver the held original exactly once.
        issuance = self.issue(rid, producer.window_id, "original", at=at)

        delivery_count = sum(
            1 for (r, k) in self.issuances
            if r == rid and k in ("original", "reprint")
        )
        result = {
            "reservation_id": rid,
            "strategy": "hold_then_late",
            "producer": producer.window_id,
            "deliveries": delivery_count,
            "delivered_once": delivery_count >= 1,
            "issuance": issuance,
            "quota_remaining": self.quota_remaining(res.reader_id),
            "redeemed": self.pages_redeemed(res.reader_id),
            "window_ledgers": self.ledger_entries(rid),
        }
        self._audit("two_window_resolved", rid, producer.window_id,
                    {"deliveries": delivery_count, "strategy": "hold_then_late"},
                    at)
        return result

    # -- helpers --------------------------------------------------------

    def _require(self, rid: str) -> Reservation:
        res = self.reservations.get(rid)
        if res is None:
            raise DeskError(f"未知预约 {rid!r}")
        return res

    def _require_window(self, window_id: str) -> Window:
        window = self.windows.get(window_id)
        if window is None:
            raise DeskError(f"未知窗口 {window_id!r}")
        return window

    def _fail(self, rid, window_id, reason, at, exc_type) -> None:
        self._audit("failure", rid, window_id,
                    {"reason": reason, "error": exc_type.__name__}, at)

    # -- persistence ----------------------------------------------------

    def to_dict(self) -> dict:
        return {
            "format": "reading-room-print-desk/1",
            "quota_total": self.quota_total,
            "issue": self.manifest.get("issue"),
            "windows": {k: w.to_dict() for k, w in self.windows.items()},
            "reservations": {k: r.to_dict() for k, r in self.reservations.items()},
            "redeemed": dict(self.redeemed),
            "redeemed_pages": {k: sorted(v) for k, v in self.redeemed_pages.items()},
            "earmarks": sorted(self.earmarks),
            "issuances": [dict(v) for v in self.issuances.values()],
            "holds": dict(self.holds),
            "ledgers": [
                dict(l) for l in self.ledgers.values()
            ],
            "serial_counter": dict(self._serial_counter),
            "audit": self.audit,
        }

    def save(self, path) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(self.to_dict(), fh, ensure_ascii=False, indent=2)
        return path

    @classmethod
    def from_dict(cls, raw: dict, manifest: dict,
                  editions: dict[str, Edition], out_dir=None) -> "PrintDesk":
        desk = cls(manifest, editions, out_dir=out_dir,
                   quota_total=raw.get("quota_total", 2))
        desk.windows = {
            k: Window.from_dict(v) for k, v in raw.get("windows", {}).items()
        }
        desk.reservations = {
            k: Reservation.from_dict(v)
            for k, v in raw.get("reservations", {}).items()
        }
        desk.redeemed = dict(raw.get("redeemed", {}))
        desk.redeemed_pages = {
            k: set(v) for k, v in raw.get("redeemed_pages", {}).items()
        }
        desk.earmarks = set(raw.get("earmarks", []))
        for rec in raw.get("issuances", []):
            key = (rec["reservation_id"], rec["copy_kind"])
            desk.issuances[key] = rec
        desk.holds = {k: dict(v) for k, v in raw.get("holds", {}).items()}
        for l in raw.get("ledgers", []):
            desk.ledgers[(l["window_id"], l["reservation_id"])] = dict(l)
        desk._serial_counter = dict(raw.get("serial_counter", {}))
        desk.audit = list(raw.get("audit", []))
        desk._seq = max((e.get("seq", 0) for e in desk.audit), default=0)
        return desk

    @classmethod
    def load(cls, path, manifest: dict, editions: dict[str, Edition],
             out_dir=None) -> "PrintDesk":
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        return cls.from_dict(raw, manifest, editions, out_dir=out_dir)
