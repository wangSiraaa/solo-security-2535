"""Seal-side page manifest: what a printable page actually contains.

The seal (`edition.seal_issue`) already decides, per image, its *owner*
(addressing namespace) and *provenance* (inline / public / substituted).  This
module turns a sealed (or a set of sealed) editions into a **page manifest**:

* a **page** is a printable artefact for one letter / activity / mode, and it
  records the *material scope* -- the exact set of sealed assets that the page
  really contains, each with owner, provenance and content digest -- plus the
  **acceptable editions** (版次) whose material scope is identical;
* a **reservation** (预约) is a request that arrived from the old machine
  before it was cut off from the registration desk;
* a **legacy item** (旧件) is an original claim emitted before the
  disconnection.

These three are easy to confuse because a reservation and a legacy item both
point at a page, and both may carry a serial.  The manifest therefore emits
explicit ``record_kind`` tags, namespaced ids (``page:`` / ``resv:`` /
``legacy:``) and the fields that distinguish one kind from another.  See
:func:`distinction_report`.

Nothing here contacts the network or the supply station: it is pure
bookkeeping over an already sealed edition.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path

from .edition import ISSUE_OWNER, Edition

MANIFEST_FORMAT = "reading-room-page-manifest/1"

PAGE = "page"
RESERVATION = "reservation"
LEGACY = "legacy"

PAGE_PREFIX = "page:"
RESERVATION_PREFIX = "resv:"
LEGACY_PREFIX = "legacy:"

#: Every page needs a stock size.  Multi-item letter pages carry illustrations
#: side by side and therefore need *wide* stock; a window that is down to
#: narrow paper cannot produce them.
WIDE = "wide"
NARROW = "narrow"


def _digest(payload) -> str:
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _material_entry(asset) -> dict:
    """One contained asset, described by *identity and ownership* only."""
    return {
        "key": asset.key,
        "asset_id": asset.asset_id,
        "owner": asset.owner,
        "provenance": asset.provenance,
        "sha256": asset.sha256,
        "substituted": asset.substituted,
        "label": asset.label,
    }


def _letter_material(edition: Edition, letter) -> list[dict]:
    """Sealed assets actually contained on a letter's own page.

    The page shows the letter's own illustrations *and*, when present, its
    accompanying map.  The issue-wide common map is not drawn on the letter
    page, so it is not part of this material scope.
    """
    keys = list(letter.assets)
    if letter.letter_map is not None:
        keys.append(letter.letter_map["key"])
    out = []
    for key in keys:
        asset = edition.assets[key]
        # Ownership gate: never describe another letter's asset as if it were
        # this page's material.  ``assert_visible`` raises on cross-ownership.
        edition.assert_visible(letter, key)
        out.append(_material_entry(asset))
    return out


def _guidance_material(edition: Edition, letter) -> list[dict]:
    """Assets a printed entry-guidance page actually draws on / discloses.

    Guidance is signed from delivered *descriptions*; the only documents whose
    substitute status a guidance page discloses are the accompanying map (when
    present) and the shared common map.  Illustrations drawn on the letter
    page are not part of the guidance page.
    """
    keys = []
    if letter.letter_map is not None:
        keys.append(letter.letter_map["key"])
    keys.append(edition.common_map_key)
    out = []
    for key in keys:
        asset = edition.assets[key]
        # The common map is issue-owned; the ownership gate still applies.
        edition.assert_visible(letter, key)
        out.append(_material_entry(asset))
    return out


def _identity(kind: str, letter_id: str, event_number: str | None, mode: str | None):
    return (kind, letter_id, event_number, mode)


def _pages_for_edition(edition: Edition) -> dict[tuple, tuple[str, list]]:
    """Return ``{identity: (material_digest, material_scope)}`` for one edition."""
    found: dict[tuple, tuple[str, list]] = {}
    for letter in edition.letters:
        material = _letter_material(edition, letter)
        digest = _digest([_material_fingerprint(material)])
        ident = _identity("letter", letter.letter_id, None, None)
        found[ident] = (digest, material)
        for ev in letter.events:
            for mode in ("standard", "step_free"):
                gmat = _guidance_material(edition, letter)
                gdigest = _digest([_material_fingerprint(gmat)])
                gident = _identity("guidance", letter.letter_id,
                                   ev["event_number"], mode)
                found[gident] = (gdigest, gmat)
    return found


def _material_fingerprint(material: list[dict]) -> list:
    """Stable, order-independent fingerprint of a material scope."""
    return sorted(
        (m["key"], m["owner"], m["provenance"], m["sha256"], m["substituted"])
        for m in material
    )


@dataclass
class PageSpec:
    page_id: str
    kind: str  # "letter" | "guidance"
    letter_id: str
    edition_id: str
    acceptable_editions: list[str]
    material_scope: list[dict]
    digest: str
    event_number: str | None = None
    mode: str | None = None
    paper_size: str = WIDE

    def material_keys(self) -> list[str]:
        return [m["key"] for m in self.material_scope]

    def to_dict(self) -> dict:
        return {
            "record_kind": PAGE,
            "page_id": self.page_id,
            "kind": self.kind,
            "letter_id": self.letter_id,
            "event_number": self.event_number,
            "mode": self.mode,
            "edition_id": self.edition_id,
            "acceptable_editions": list(self.acceptable_editions),
            "material_scope": list(self.material_scope),
            "digest": self.digest,
            "paper_size": self.paper_size,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "PageSpec":
        return cls(
            page_id=raw["page_id"],
            kind=raw["kind"],
            letter_id=raw["letter_id"],
            edition_id=raw["edition_id"],
            acceptable_editions=list(raw.get("acceptable_editions", [])),
            material_scope=list(raw.get("material_scope", [])),
            digest=raw["digest"],
            event_number=raw.get("event_number"),
            mode=raw.get("mode"),
            paper_size=raw.get("paper_size", WIDE),
        )


def build_page_manifest(editions: list[Edition]) -> dict:
    """Build a manifest over one or more editions of the same issue.

    Pages with the *same* material fingerprint that appear in several editions
    list all those editions as acceptable; pages whose material differs (for
    example a letter whose accompanying map was revised) get a distinct
    ``page_id`` and only list the editions that really carry it.
    """
    if not editions:
        raise ValueError("need at least one edition to build a manifest")

    # Group pages by (identity, digest) so equivalent editions coalesce.
    grouped: dict[tuple, dict] = {}
    for edition in editions:
        pages = _pages_for_edition(edition)
        for ident, (digest, material) in pages.items():
            kind, letter_id, event_number, mode = ident
            gkey = (ident, digest)
            entry = grouped.setdefault(
                gkey,
                {
                    "kind": kind,
                    "letter_id": letter_id,
                    "event_number": event_number,
                    "mode": mode,
                    "digest": digest,
                    "material_scope": material,
                    "editions": [],
                },
            )
            if edition.edition_id not in entry["editions"]:
                entry["editions"].append(edition.edition_id)

    pages_out = []
    for (ident, digest), entry in grouped.items():
        page_id = f"{PAGE_PREFIX}{entry['kind']}:{entry['letter_id']}"
        if entry["event_number"]:
            page_id += f":{entry['event_number']}:{entry['mode']}"
        page_id += f":{digest[:12]}"
        pages_out.append(
            PageSpec(
                page_id=page_id,
                kind=entry["kind"],
                letter_id=entry["letter_id"],
                edition_id=sorted(entry["editions"])[0],
                acceptable_editions=sorted(entry["editions"]),
                material_scope=entry["material_scope"],
                digest=digest,
                event_number=entry["event_number"],
                mode=entry["mode"],
                paper_size=WIDE,
            ).to_dict()
        )

    pages_out.sort(key=lambda p: p["page_id"])
    manifest = {
        "format": MANIFEST_FORMAT,
        "issue": editions[0].issue,
        "editions": [e.edition_id for e in editions],
        "pages": pages_out,
        "record_kinds": [PAGE, RESERVATION, LEGACY],
        "record_schema": _record_schema(),
        "manifest_digest": _digest(pages_out),
    }
    return manifest


def _record_schema() -> dict:
    """Describe how the three record kinds are told apart.

    This is the seal-side evidence that a page is not a reservation and a
    reservation is not a legacy item, even when they point at the same page or
    reuse the same serial.
    """
    return {
        PAGE: {
            "id_prefix": PAGE_PREFIX,
            "distinguishing_fields": [
                "digest", "material_scope", "acceptable_editions",
            ],
            "meaning": "封存版里实际含有的素材范围与可受理版次",
        },
        RESERVATION: {
            "id_prefix": RESERVATION_PREFIX,
            "distinguishing_fields": [
                "origin", "device_id", "signed", "received_at", "serial",
            ],
            "meaning": "旧机器断开登记台前发出的打印预约",
        },
        LEGACY: {
            "id_prefix": LEGACY_PREFIX,
            "distinguishing_fields": [
                "disconnected_at", "original_claim_ref", "serial",
            ],
            "meaning": "断开登记台之前遗留的原始领取件",
        },
    }


def write_manifest(manifest: dict, path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=2)
    return path


def load_manifest(path) -> dict:
    with open(path, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
    if manifest.get("format") != MANIFEST_FORMAT:
        raise ValueError(f"unsupported manifest format {manifest.get('format')!r}")
    return manifest


def page_lookup(manifest: dict) -> dict[str, PageSpec]:
    return {p["page_id"]: PageSpec.from_dict(p) for p in manifest["pages"]}


def pages_for(manifest: dict, letter_id: str, kind: str | None = None) -> list[PageSpec]:
    out = []
    for p in manifest["pages"]:
        if p["letter_id"] != letter_id:
            continue
        if kind is not None and p["kind"] != kind:
            continue
        out.append(PageSpec.from_dict(p))
    return out


# ---------------------------------------------------------------------------
# Distinguishing page / reservation / legacy item
# ---------------------------------------------------------------------------

def classify_record(record: dict) -> str:
    """Return the record's kind, defending against ids that claim a wrong kind."""
    declared = record.get("record_kind")
    rid = record.get("id") or record.get("page_id") or record.get(
        "reservation_id"
    ) or record.get("legacy_id") or ""
    if declared in (PAGE, RESERVATION, LEGACY):
        kind = declared
    elif rid.startswith(PAGE_PREFIX):
        kind = PAGE
    elif rid.startswith(RESERVATION_PREFIX):
        kind = RESERVATION
    elif rid.startswith(LEGACY_PREFIX):
        kind = LEGACY
    else:
        kind = None
    if kind is None:
        raise ValueError(f"cannot classify record without a recognised kind: {record!r}")
    # A record may not masquerade under another kind's namespace.
    if rid and not rid.startswith(
        {PAGE: PAGE_PREFIX, RESERVATION: RESERVATION_PREFIX, LEGACY: LEGACY_PREFIX}[kind]
    ):
        raise ValueError(
            f"record declared {kind!r} but id {rid!r} is in another namespace"
        )
    return kind


def _record_id(record: dict, kind: str) -> str:
    if kind == PAGE:
        return record["page_id"]
    if kind == RESERVATION:
        return record["reservation_id"]
    return record["legacy_id"]


def distinction_report(manifest: dict, reservations=(), legacy_items=()) -> dict:
    """Output evidence that distinguishes pages, reservations and legacy items.

    Each entity is emitted under its kind with a namespaced id and the
    fields that make it distinguishable.  The report also verifies that no
    two entities collide, and that a reservation / legacy item referencing
    the same page stays distinguishable from the page itself.
    """
    entries = []
    for p in manifest["pages"]:
        entries.append({
            "record_kind": PAGE,
            "id": p["page_id"],
            "basis": {
                "digest": p["digest"],
                "material_scope": [m["key"] for m in p["material_scope"]],
                "acceptable_editions": p["acceptable_editions"],
            },
        })
    for r in reservations:
        entries.append({
            "record_kind": RESERVATION,
            "id": r["reservation_id"],
            "basis": {
                "origin": r.get("origin", "old_machine"),
                "device_id": r.get("device_id"),
                "signed": bool(r.get("signed")),
                "received_at": r.get("received_at"),
                "serial": r.get("serial"),
                "references_page": r.get("page_id"),
            },
        })
    for g in legacy_items:
        entries.append({
            "record_kind": LEGACY,
            "id": g["legacy_id"],
            "basis": {
                "disconnected_at": g.get("disconnected_at"),
                "original_claim_ref": g.get("original_claim_ref"),
                "serial": g.get("serial"),
                "references_page": g.get("page_id"),
            },
        })

    # Every entry must classify as declared, and ids must be unique per kind.
    seen: dict[tuple[str, str], int] = {}
    for e in entries:
        kind = classify_record(e)
        key = (kind, e["id"])
        seen[key] = seen.get(key, 0) + 1
    collisions = [f"{k[0]}:{k[1]}" for k, n in seen.items() if n > 1]

    # A reservation and a legacy item that reference the same page must still
    # differ by kind *and* by their distinguishing fields.
    shared_page = []
    page_ids = {e["id"] for e in entries if e["record_kind"] == PAGE}
    for pid in sorted(page_ids):
        kinds = sorted(
            {e["record_kind"] for e in entries
             if e["basis"].get("references_page") == pid}
        )
        if len(kinds) > 1:
            shared_page.append({"page_id": pid, "referencing_kinds": kinds})

    return {
        "distinguishable": not collisions,
        "collisions": collisions,
        "kinds_present": sorted({e["record_kind"] for e in entries}),
        "entries": entries,
        "shared_page_referenced_by_multiple_kinds": shared_page,
        "schema": manifest.get("record_schema", _record_schema()),
    }
