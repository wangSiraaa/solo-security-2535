"""Command-line reading-room: import, browse, print, manifest, desk.

Subcommands
-----------
``import``    Seal a wire mailbox into a local edition, optionally fetching
              shared public illustrations from a running local supply station.
``browse``    Print the (offline) contents of a sealed letter.
``print``     Sign out and print entry guidance for a selected event.
``bases``     Show which delivered route bases can sign guidance for an event.
``manifest``  Emit the seal-side page manifest (material scope + acceptable
              editions) and the page / reservation / legacy distinction report.
``desk``      Operate the paper-page claim desk: receive reservations,
              reconcile, issue/reprint, hold-then-late, switch device, query.

No ``browse``/``print``/``bases``/``manifest``/``desk`` invocation contacts
the network.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import routing
from .edition import load_edition, seal_issue
from .loopdesk import PrintDesk
from .manifest import (
    build_page_manifest,
    distinction_report,
    load_manifest,
    write_manifest,
)
from .reader import (
    ReaderError,
    available_bases,
    render_guidance_html,
    render_guidance_text,
    render_letter_html,
    render_letter_text,
)
from .wire import load_mailbox


def _cmd_import(args) -> int:
    mailbox = load_mailbox(args.mailbox)
    edition = seal_issue(
        mailbox,
        args.edition,
        base_url=args.base_url,
        allow_network=bool(args.base_url),
    )
    summary = {
        "edition_id": edition.edition_id,
        "issue": edition.issue,
        "letters": [l.letter_id for l in edition.letters],
        "assets": len(edition.assets),
        "substitutions": edition.substitutions,
        "source": edition.source,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _cmd_browse(args) -> int:
    edition = load_edition(args.edition)
    letter = edition.letter(args.letter)
    if args.format == "html":
        out = render_letter_html(edition, letter, selected_event=args.event)
    else:
        out = render_letter_text(edition, letter, selected_event=args.event)
    _emit(out, args.output)
    return 0


def _cmd_print(args) -> int:
    edition = load_edition(args.edition)
    letter = edition.letter(args.letter)
    try:
        if args.format == "html":
            out = render_guidance_html(
                edition, letter, args.event, mode=args.mode, basis=args.basis
            )
        else:
            out = render_guidance_text(
                edition, letter, args.event, mode=args.mode, basis=args.basis
            )
    except (routing.RouteError, ReaderError, KeyError) as exc:
        print(f"无法签出指引：{exc}", file=sys.stderr)
        return 2
    _emit(out, args.output)
    return 0


def _cmd_bases(args) -> int:
    edition = load_edition(args.edition)
    letter = edition.letter(args.letter)
    for mode in routing.MODES:
        bases = available_bases(edition, letter, args.event, mode)
        print(f"{mode}: {', '.join(bases) or '（无可用依据）'}")
    return 0


def _load_editions(paths):
    editions = {}
    for p in paths:
        ed = load_edition(p)
        editions[ed.edition_id] = ed
    return editions


def _cmd_manifest(args) -> int:
    editions = _load_editions(args.edition)
    manifest = build_page_manifest(list(editions.values()))
    write_manifest(manifest, args.output)
    print(f"写入封刊清单 {args.output}（{len(manifest['pages'])} 个页面）")
    for p in manifest["pages"]:
        keys = ", ".join(m["key"] for m in p["material_scope"])
        print(f"  {p['page_id']}  [{p['paper_size']}]  {keys}")
    return 0


def _cmd_desk(args) -> int:
    editions = _load_editions(args.edition)
    manifest = load_manifest(args.manifest)
    desk = PrintDesk.load(args.state, manifest, editions, out_dir=args.out) \
        if Path(args.state).exists() else PrintDesk(
            manifest, editions, out_dir=args.out, quota_total=args.quota)

    if args.action == "window":
        desk.register_window(args.window_id, _sizes(args.paper),
                             reconciled=not args.unreconciled)
        desk.save(args.state)
        print(json.dumps({"window": args.window_id,
                          "paper": args.paper}, ensure_ascii=False))
        return 0

    if args.action == "receive":
        payload = json.loads(Path(args.payload).read_text(encoding="utf-8"))
        result = desk.receive(payload)
        desk.save(args.state)
        res = result["reservation"]
        print(json.dumps({
            "reservation_id": res.reservation_id,
            "duplicate": result["duplicate"],
            "quota_remaining": result["quota_remaining"],
        }, ensure_ascii=False))
        return 0

    if args.action == "reconcile":
        desk.reconcile(args.window_id)
        desk.save(args.state)
        print(f"已对账窗口 {args.window_id}")
        return 0

    if args.action == "resolve":
        result = desk.resolve_two_windows(
            args.reservation_id, [w.strip() for w in args.windows.split(",")]
        )
        desk.save(args.state)
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return 0

    if args.action == "issue":
        issuance = desk.issue(args.reservation_id, args.window_id,
                              copy_kind=args.copy_kind)
        desk.save(args.state)
        print(json.dumps({
            "issuance_id": issuance["issuance_id"],
            "physical_file": issuance["physical_file"],
            "copy_kind": issuance["copy_kind"],
            "paper_allowance_after": issuance["paper_allowance_after"],
        }, ensure_ascii=False, indent=2))
        return 0

    if args.action == "switch":
        result = desk.switch_device(args.reservation_id, args.window_id)
        desk.save(args.state)
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return 0

    if args.action == "query":
        print(json.dumps(desk.entitlement(args.reservation_id, args.window_id),
                         ensure_ascii=False, indent=2))
        print("audit:")
        for entry in desk.history(args.reservation_id):
            print(f"  #{entry['seq']} {entry['kind']} {entry['window_id']} "
                  f"{json.dumps(entry['detail'], ensure_ascii=False)}")
        return 0

    if args.action == "distinguish":
        reservations = []
        reserved_items = []
        if args.payload:
            payload = json.loads(Path(args.payload).read_text(encoding="utf-8"))
            reservations = payload.get("reservations", [])
            reserved_items = payload.get("legacy", [])
        report = distinction_report(manifest, reservations, reserved_items)
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
        return 0

    print(f"未知动作 {args.action!r}", file=sys.stderr)
    return 2


def _sizes(text: str) -> list[str]:
    return [s.strip() for s in text.split(",") if s.strip()]


def _emit(text: str, output: str | None) -> None:
    if output:
        Path(output).write_text(text, encoding="utf-8")
        print(f"写入 {output}")
    else:
        print(text)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="reading-room", description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)

    pi = sub.add_parser("import", help="封存一期刊物为本地版")
    pi.add_argument("--mailbox", required=True, help="wire 邮箱 JSON")
    pi.add_argument("--edition", required=True, help="本地版目录")
    pi.add_argument("--base-url", default=None,
                    help="本地供图站基址；省略则完全离线（公共图记为替代）")
    pi.set_defaults(func=_cmd_import)

    pb = sub.add_parser("browse", help="翻阅已封存信件（离线）")
    pb.add_argument("--edition", required=True)
    pb.add_argument("--letter", required=True)
    pb.add_argument("--event", default=None)
    pb.add_argument("--format", choices=["text", "html"], default="text")
    pb.add_argument("--output", default=None)
    pb.set_defaults(func=_cmd_browse)

    pp = sub.add_parser("print", help="签出入场指引（离线）")
    pp.add_argument("--edition", required=True)
    pp.add_argument("--letter", required=True)
    pp.add_argument("--event", required=True, help="活动号")
    pp.add_argument("--mode", choices=list(routing.MODES), default=routing.STANDARD)
    pp.add_argument("--basis", default="auto",
                    choices=["auto", routing.LETTER_MAP, routing.LETTER_TEXT,
                             routing.COMMON_MAP])
    pp.add_argument("--format", choices=["text", "html"], default="text")
    pp.add_argument("--output", default=None)
    pp.set_defaults(func=_cmd_print)

    pbs = sub.add_parser("bases", help="列出某活动可用的路线依据")
    pbs.add_argument("--edition", required=True)
    pbs.add_argument("--letter", required=True)
    pbs.add_argument("--event", required=True)
    pbs.set_defaults(func=_cmd_bases)

    pm = sub.add_parser("manifest", help="输出封刊清单（素材范围与可受理版次）")
    pm.add_argument("--edition", required=True, action="append",
                    help="本地版目录；可重复给出多份版次")
    pm.add_argument("--output", required=True, help="清单 JSON 输出路径")
    pm.set_defaults(func=_cmd_manifest)

    pd = sub.add_parser("desk", help="纸页领取端（预约/补印/名额/对账）")
    pd.add_argument("--manifest", required=True, help="封刊清单 JSON")
    pd.add_argument("--edition", required=True, action="append",
                    help="本地版目录；可重复")
    pd.add_argument("--state", required=True, help="领取端状态文件（JSON）")
    pd.add_argument("--out", default=None, help="实际打印件输出目录")
    pd.add_argument("--quota", type=int, default=2, help="每位读者的纸页名额")
    pd.add_argument("--action", required=True,
                    choices=["window", "receive", "reconcile", "resolve",
                             "issue", "switch", "query", "distinguish"])
    pd.add_argument("--window-id", default=None)
    pd.add_argument("--paper", default="wide,narrow",
                    help="窗口可出的纸张规格（逗号分隔）")
    pd.add_argument("--unreconciled", action="store_true",
                    help="登记窗口时标记为尚未对账")
    pd.add_argument("--payload", default=None, help="receive/distinguish 的 JSON")
    pd.add_argument("--reservation-id", default=None)
    pd.add_argument("--windows", default=None, help="resolve 的窗口列表，逗号分隔")
    pd.add_argument("--copy-kind", dest="copy_kind", default="original",
                    choices=["original", "reprint"])
    pd.set_defaults(func=_cmd_desk)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
