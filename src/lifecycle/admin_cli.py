"""`levenscyclus-beheer`: de CLI van de functioneel beheerder (ONTWERP §4.7).

Subcommando's: `overzicht`, `controle`, `bevestig <agent> --als <eigenaar>`,
`logboek [--controleer]`, `klok --vooruit <duur>`. Tokens komen uit de geheimenmap.
"""

from __future__ import annotations

import argparse
import json
from typing import Any

from rich.console import Console
from rich.table import Table

from lifecycle.admin import Admin, AdminError, Scim, read_token, verify_audit_log
from lifecycle.config import Settings

console = Console(highlight=False)


def _admin(cfg: Settings) -> Admin:
    return Admin(cfg.registry_url, read_token(cfg.lab_secrets_dir / "administrator.token"))


def show_overview(overview: dict[str, Any]) -> None:
    """Toon het agentoverzicht als tabel."""
    table = Table(title=f"Agents (registertijd {overview['timestamp']})", header_style="bold")
    for column in ("agent", "owner", "teams", "status", "reason", "expiry_date", "deadline"):
        table.add_column(column)
    for a in overview["agents"]:
        table.add_row(
            a["agent"],
            str(a["owner"]),
            ", ".join(a["teams"]),
            a["status"],
            str(a["reason"] or ""),
            a["expiry_date"][:10],
            (a.get("confirmation_deadline") or "")[:10],
            style="red" if a["status"] not in ("active",) else None,
        )
    console.print(table)


def _confirm(cfg: Settings, admin: Admin, agent_name: str, owner: str) -> None:
    rule = admin.agent(agent_name)
    source = Scim(cfg.scim_url, read_token(cfg.lab_secrets_dir / "administrator.token"))
    people = source.search("Users", f'userName eq "{owner}"')
    if not people:
        raise AdminError(404, f"eigenaar {owner!r} bestaat niet")
    token = read_token(cfg.lab_secrets_dir / "owners" / f"{people[0]['id']}.token")
    outcome = admin.confirm(rule["id"], token, rule["purpose"], rule["version"])
    console.print(json.dumps(outcome, ensure_ascii=False, indent=2))


def _audit_log(cfg: Settings, admin: Admin, verify: bool) -> None:
    records = admin.audit_log()
    for r in records:
        console.print(json.dumps(r, ensure_ascii=False))
    if verify:
        outcome = verify_audit_log(records, cfg.anchor_path)
        console.print(f"[bold]{len(records)} records; keten en anker: {outcome.reason}[/bold]")
        if not outcome.intact or outcome.not_anchored:
            raise SystemExit(1)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lifecycle-admin", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("overview", help="alle agents met effectieve status")
    sub.add_parser("check", help="statussen persistent maken, tuples herbouwen")
    confirm = sub.add_parser("confirm", help="bevestig een agent als eigenaar")
    confirm.add_argument("agent", help="userName van de agent")
    confirm.add_argument("--as_value", required=True, metavar="OWNER", help="userName eigenaar")
    audit_log = sub.add_parser("audit_log", help="alle records; --controleer toetst keten en anker")
    audit_log.add_argument("--verify", action="store_true")
    clock = sub.add_parser("clock", help="demoklok vooruit (alleen met DEMO_CLOCK=1)")
    clock.add_argument("--forward", required=True, metavar="DURATION", help="ISO 8601, bv. P31D")
    return parser


def main(argv: list[str] | None = None) -> None:
    """Startpunt van `levenscyclus-beheer`."""
    args = _parser().parse_args(argv)
    cfg = Settings.from_environment()
    try:
        admin = _admin(cfg)
        if args.command == "overview":
            show_overview(admin.overview())
        elif args.command == "check":
            console.print(json.dumps(admin.check(), ensure_ascii=False, indent=2))
        elif args.command == "confirm":
            _confirm(cfg, admin, args.agent, args.as_value)
        elif args.command == "audit_log":
            _audit_log(cfg, admin, args.verify)
        elif args.command == "clock":
            console.print(json.dumps(admin.clock(args.forward), ensure_ascii=False))
    except AdminError as error:
        console.print(f"[bold red]{error}[/bold red]")
        raise SystemExit(1) from error


if __name__ == "__main__":
    main()
