#!/usr/bin/env python3
"""Operator procedures for the inverter coordination loop (migration 004 must be applied).

    DATABASE_URL=... python scripts/inverter_operator.py status
    DATABASE_URL=... python scripts/inverter_operator.py override on  --reason "working on the inverter"
    DATABASE_URL=... python scripts/inverter_operator.py override off --reason "work finished"
    DATABASE_URL=... python scripts/inverter_operator.py reconcile-charger --command-id ID --note "checked display"
    DATABASE_URL=... python scripts/inverter_operator.py reconcile-trial   --command-id ID --note "checked display"

The override suspends every automatic output write and discretionary charger
write; emergency charging keeps precedence. Reconciliation closes one uncertain
charger command against a fresh, read-only DESS readback and records it.
Uncertain output-priority commands still require manual journal reconciliation
(EASUNOutputActuator.resolve refuses without proof of request quiescence).
This tool never sends an inverter command. The DSN is never printed.
"""
import argparse
import asyncio
import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.api import DessAPI  # noqa: E402
from app.config import Config  # noqa: E402
from app.control.easun_live_output_transport import LiveDessTransport  # noqa: E402
from app.control.easun_output_actuator import PostgresJournal  # noqa: E402
from app.control.inverter_state_observations import (  # noqa: E402
    load_operator_override, open_charger_intent, open_intent, operator_reconcile_charger,
    operator_reconcile_trial, set_operator_override,
)
from app.control.runtime_utility_hold import build_authorization  # noqa: E402


async def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    override = sub.add_parser("override")
    override.add_argument("state", choices=("on", "off"))
    override.add_argument("--reason", required=True)
    reconcile = sub.add_parser("reconcile-charger")
    reconcile.add_argument("--command-id", required=True)
    reconcile.add_argument("--note", required=True)
    trial = sub.add_parser("reconcile-trial")
    trial.add_argument("--command-id", required=True)
    trial.add_argument("--note", required=True)
    args = parser.parse_args(argv)
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        parser.error("DATABASE_URL is not set")
    import asyncpg
    api = DessAPI(Config(), logging.getLogger("inverter-operator"))
    digest = build_authorization(api).device_identity_digest
    if digest is None:
        print("device identity unavailable", file=sys.stderr)
        return 2
    pool = await asyncpg.create_pool(database_url, min_size=1, max_size=1, command_timeout=10)
    journal = PostgresJournal(pool)
    try:
        if args.command == "override":
            ok = await set_operator_override(journal, digest, active=args.state == "on", reason=args.reason,
                                             at=datetime.now(timezone.utc))
            print(json.dumps({"override": args.state, "recorded": ok}))
            return 0 if ok else 1
        if args.command == "reconcile-trial":
            if not api.token:
                api.authenticate()
            transport = LiveDessTransport(api, enabled=False)   # read-only
            ok, reason = await operator_reconcile_trial(journal, transport, digest,
                                                        command_id=args.command_id, note=args.note)
            print(json.dumps({"reconciled": ok, "reason": reason}))
            return 0 if ok else 1
        if args.command == "reconcile-charger":
            if not api.token:
                api.authenticate()
            transport = LiveDessTransport(api, enabled=False)   # read-only: writes are refused
            ok, reason = await operator_reconcile_charger(journal, transport, digest,
                                                          command_id=args.command_id, note=args.note)
            print(json.dumps({"reconciled": ok, "reason": reason}))
            return 0 if ok else 1
        if not await journal.acquire():
            print("journal lock unavailable", file=sys.stderr)
            return 1
        try:
            await journal.available()
            status = {"override_active": await load_operator_override(journal, digest),
                      "open_charger_intent": await open_charger_intent(journal, digest),
                      "open_grid_current_intent": await open_intent(journal, digest, "GRID_CURRENT_INTENT",
                                                                    "GRID_CURRENT_OUTCOME"),
                      "unresolved_output_command": bool(await journal.unresolved())}
        finally:
            await journal.release()
        print(json.dumps(status, default=str))
        return 0
    finally:
        await pool.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
