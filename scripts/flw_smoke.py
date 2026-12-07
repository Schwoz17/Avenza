"""Check Flutterwave v4 sandbox credentials and answer the brief's open questions (task 2).

    python scripts/flw_smoke.py                       # token, bank list, name checks
    python scripts/flw_smoke.py --transfer            # also pays ₦100 to Access Bank 0690000031
    python scripts/flw_smoke.py --transfer --twice    # and re-sends the same POST: is it replayed?
    python scripts/flw_smoke.py --transfer --scenario failed    # forced outcome (sandbox only)

Reads FLW_CLIENT_ID / FLW_CLIENT_SECRET (and FLW_BASE_URL / FLW_TOKEN_URL for
the local simulator) from .env. Never prints the token or the secret. Refuses
to send money when FLW_ENV=live. The provider_transfers rows go to an
in-memory database, so nothing touches Avenza's own data.

What it prints, for section 12 of the brief: the token's expires_in; whether
every parser bank code is in GET /banks?country=NG; the resolved names and the
blacklisted account's error; whether amount.value is in naira and where the
fee appears; whether a repeated POST comes back with X-Idempotency-Cache-Hit.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import argparse
import asyncio
import json
import time
import uuid
from dataclasses import replace

from avenza.bank.adapter import BankError, BankNotFound
from avenza.bank.flutterwave import FlutterwaveBank
from avenza.config import load_settings
from avenza.db import init_db, make_engine, make_session_factory

SMOKE_USER = "flw-smoke"


async def main(send: bool, twice: bool, scenario: str) -> int:
    settings = load_settings()
    settings = replace(
        settings,
        bank_mode="flutterwave",
        database_url="sqlite:///:memory:",
        flw_allowed_user_ids=SMOKE_USER,
        flw_test_scenario=scenario or settings.flw_test_scenario,
    )
    engine = make_engine(settings.database_url)
    init_db(engine)
    bank = FlutterwaveBank(settings, make_session_factory(engine))
    ok = True

    def report(label: str, value: object, good: bool = True) -> None:
        nonlocal ok
        ok = ok and good
        print(f"[{'ok' if good else 'FAIL'}] {label}: {value}")

    if not bank.ready:
        print("FLW_CLIENT_ID and FLW_CLIENT_SECRET are not set (check with ${#FLW_CLIENT_ID}).", file=sys.stderr)
        return 2
    print(f"Flutterwave {settings.flw_env} at {bank.base_url}")
    try:
        await bank._access_token()
        left = bank._token_expires_at - time.monotonic()
        report("token", f"received (refresh in about {max(int(left), 0)} s)")

        missing = await bank.check_bank_list()
        report("bank list GET /banks?country=NG", f"{len(await bank.banks())} banks; parser codes missing: {missing or 'none'}")

        info = await bank.name_enquiry("044", "0690000031")
        report("resolve Access Bank 0690000031", info.account_name)
        try:
            await bank.name_enquiry("044", "0690000036")
            report("blacklisted 0690000036 is refused", "resolved", False)
        except BankNotFound as exc:
            report("blacklisted 0690000036 is refused", exc)

        try:
            balance = await bank.get_balance(SMOKE_USER)
            report("merchant NGN balance (GET /wallet-balances/NGN)", balance)
        except BankError as exc:
            report("merchant NGN balance (GET /wallet-balances/NGN)", f"unavailable: {exc}", False)

        if send:
            if settings.flw_is_live:
                print("Refusing to send money with FLW_ENV=live.", file=sys.stderr)
                return 2
            key = "avz_smoke_" + uuid.uuid4().hex
            result = await bank.create_transfer(
                idempotency_key=key,
                customer_ref=SMOKE_USER,
                amount_kobo=10_000,
                bank_code="044",
                account_number="0690000031",
                recipient_name=info.account_name,
                nonce=uuid.uuid4().hex,
            )
            report("₦100 payout", f"{result.status} {result.failure_reason or ''} raw={json.dumps(result.raw)}")
            row = bank._row(idempotency_key=key)
            if row is not None and row.provider_id:
                resp = await bank._call("GET", f"/transfers/{row.provider_id}")
                data = resp.json().get("data", {})
                report("status read", f"status={data.get('status')} amount={data.get('amount')} fee={data.get('fee')}")
                if twice:
                    headers = {"X-Idempotency-Key": bank.idempotency_header(key), **bank._scenario_headers()}
                    again = await bank._call("POST", "/direct-transfers", json=row.request_json, headers=headers)
                    report(
                        "same POST again",
                        f"HTTP {again.status_code} cache-hit={again.headers.get('X-Idempotency-Cache-Hit')} "
                        f"id={(again.json().get('data') or {}).get('id')} (first was {row.provider_id})",
                    )
    except BankError as exc:
        report("Flutterwave", f"{type(exc).__name__}: {exc}", False)
    finally:
        engine.dispose()
    return 0 if ok else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--transfer", action="store_true", help="also send ₦100 to Access Bank 0690000031 (sandbox only)")
    parser.add_argument("--twice", action="store_true", help="with --transfer: send the same POST again")
    parser.add_argument("--scenario", default="", help="sandbox X-Scenario-Key, e.g. failed or reversed")
    args = parser.parse_args()
    sys.exit(asyncio.run(main(args.transfer, args.twice, args.scenario)))
