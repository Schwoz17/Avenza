"""Local simulator of the Flutterwave v4 Transfers API, for development and tests.

It covers the seven calls Avenza makes (integration brief §4) and the failure
cases the adapter must survive (§10.1):

    python -m avenza.bank.flutterwave_sim         # http://127.0.0.1:9200
    BANK_MODE=flutterwave FLW_ENV=sandbox FLW_BASE_URL=http://127.0.0.1:9200 \
      FLW_TOKEN_URL=http://127.0.0.1:9200/oauth/token \
      FLW_CLIENT_ID=sim-client FLW_CLIENT_SECRET=sim-secret python run.py

What it follows, from the v4 docs as summarised in the brief:

* OAuth client-credentials token (``access_token``, ``expires_in``); every
  other call needs ``Authorization: Bearer <token>``.
* ``X-Idempotency-Key`` (12-255 alphanumeric) on every POST. A reused key with
  the same body replays the first response with ``X-Idempotency-Cache-Hit: true``.
* A second transfer with the same ``reference`` is refused with 400,
  ``error.type`` ``REFERENCE_ALREADY_EXISTS``, ``error.code`` ``201409``.
* Transfer statuses ``NEW`` -> ``PENDING`` -> ``SUCCESSFUL`` | ``FAILED``,
  plus ``REVERSED``; ``X-Scenario-Key: scenario:<name>`` forces an outcome.
* Sandbox test accounts: Access Bank ``044``, ``0690000031``-``34`` resolve,
  ``0690000036`` is blacklisted (400).
* The create response has no fee; ``GET /transfers/{id}`` carries ``fee``.

It is a stand-in. The facts the brief lists as "not yet confirmed" (webhook
signature header, key lifetime, error code for insufficient balance, bank-list
and balance paths) are guesses here, so re-test with ``scripts/flw_smoke.py``
against the real sandbox.

Fault switches (``Simulator.fail_next``) cover what a network can do to a
payout: refuse the connection, drop the reply before or after processing, 401
once, 429 once and 500. The connection-level faults need ``SimTransport``,
which wraps the ASGI app the way a real network would fail.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

CLIENT_ID = "sim-client"
CLIENT_SECRET = "sim-secret"
ACCESS_BANK = "044"

BANKS = [
    {"code": "044", "name": "Access Bank"},
    {"code": "058", "name": "Guaranty Trust Bank"},
    {"code": "057", "name": "Zenith Bank"},
    {"code": "011", "name": "First Bank of Nigeria"},
    {"code": "033", "name": "United Bank for Africa"},
    {"code": "035", "name": "Wema Bank"},
    {"code": "50211", "name": "Kuda Bank"},
    {"code": "999992", "name": "OPay"},
    {"code": "50515", "name": "Moniepoint MFB"},
]

# Synthetic holders. The real sandbox returns its own names for these numbers.
ACCOUNTS = {
    (ACCESS_BANK, "0690000031"): "NGOZI ADAOBI EZE",
    (ACCESS_BANK, "0690000032"): "AISHA HAUWA BELLO",
    (ACCESS_BANK, "0690000033"): "CHUKWUEMEKA IFEANYI NWOSU",
    (ACCESS_BANK, "0690000034"): "FUNMILAYO ABIOLA OGUNLEYE",
}
BLACKLISTED = {(ACCESS_BANK, "0690000036")}

SCENARIOS = {"successful", "failed", "reversed", "pending", "insufficient_balance"}
INSUFFICIENT_BALANCE = ("INSUFFICIENT_BALANCE", "110402")
REFERENCE_EXISTS = ("REFERENCE_ALREADY_EXISTS", "201409")

# Connection-level faults (need SimTransport) and HTTP-level ones (the app).
TRANSPORT_FAULTS = {"refuse", "drop_before", "drop_after"}
HTTP_FAULTS = {"401", "429", "500"}


def fee_naira(amount_naira: float) -> float:
    """A plausible NGN payout fee: ₦10 / ₦25 / ₦50 plus 7.5% VAT."""
    base = 10.0 if amount_naira <= 5_000 else 25.0 if amount_naira <= 50_000 else 50.0
    return round(base * 1.075, 2)


@dataclass
class SimPayout:
    id: str
    reference: str
    bank_code: str
    account_number: str
    name: str
    amount: float  # naira, as sent
    scenario: str
    created: float
    narration: str = ""
    created_iso: str = ""
    callback_url: str = ""


@dataclass
class Simulator:
    """State behind the simulated API. Tests read ``payouts`` to count money moved."""

    pending_s: float = 0.1  # NEW -> PENDING
    settle_s: float = 0.3  # -> SUCCESSFUL / FAILED
    reverse_s: float = 60.0  # SUCCESSFUL -> REVERSED (scenario:reversed)
    token_ttl_s: int = 600
    clock: Callable[[], float] = time.monotonic
    offset: float = 0.0
    client_id: str = CLIENT_ID
    client_secret: str = CLIENT_SECRET
    wallet_kobo: int = 50_000_000  # merchant NGN balance: ₦500,000

    tokens: dict[str, float] = field(default_factory=dict)  # token -> expiry (sim clock)
    token_requests: int = 0
    payouts: dict[str, SimPayout] = field(default_factory=dict)  # trf_ id -> payout
    idempotency: dict[str, tuple[str, int, dict]] = field(default_factory=dict)
    faults: list[tuple[str, str, str]] = field(default_factory=list)  # (method, path prefix, fault)
    calls: list[tuple[str, str]] = field(default_factory=list)
    requests: list[dict] = field(default_factory=list)  # reached the app: method, path, headers, json
    sent: list[dict] = field(default_factory=list)  # left the client (SimTransport), even if then lost

    # -- clock -----------------------------------------------------------
    def now(self) -> float:
        return self.clock() + self.offset

    def advance(self, seconds: float) -> None:
        self.offset += seconds

    # -- test controls ---------------------------------------------------
    def fail_next(self, fault: str, *, method: str = "POST", path: str = "/direct-transfers", times: int = 1) -> None:
        """Make the next ``times`` matching requests fail with ``fault``."""
        if fault not in TRANSPORT_FAULTS | HTTP_FAULTS:
            raise ValueError(f"unknown fault {fault!r}")
        for _ in range(times):
            self.faults.append((method.upper(), path, fault))

    def take_fault(self, method: str, path: str, kinds: set[str]) -> str | None:
        for i, (m, prefix, fault) in enumerate(self.faults):
            if m == method.upper() and path.startswith(prefix) and fault in kinds:
                del self.faults[i]
                return fault
        return None

    def revoke_tokens(self) -> None:
        self.tokens.clear()

    def expire_idempotency_keys(self) -> None:
        """What Flutterwave does when a key's replay window has passed."""
        self.idempotency.clear()

    @property
    def payout_count(self) -> int:
        return len(self.payouts)

    def by_reference(self, reference: str) -> SimPayout | None:
        return next((p for p in self.payouts.values() if p.reference == reference), None)

    # -- outcomes ----------------------------------------------------------
    def status_of(self, p: SimPayout) -> str:
        age = self.now() - p.created
        if age < self.pending_s:
            return "NEW"
        if p.scenario == "pending" or age < self.settle_s:
            return "PENDING"
        if p.scenario == "failed":
            return "FAILED"
        if p.scenario == "reversed" and age >= self.reverse_s:
            return "REVERSED"
        return "SUCCESSFUL"

    def payout_body(self, p: SimPayout, *, with_fee: bool) -> dict:
        status = self.status_of(p) if with_fee else "NEW"
        body = {
            "id": p.id,
            "type": "bank",
            "action": "instant",
            "reference": p.reference,
            "status": status,
            "narration": p.narration,
            "source_currency": "NGN",
            "destination_currency": "NGN",
            "amount": {"value": p.amount, "applies_to": "destination_currency"},
            "recipient": {
                "type": "bank",
                "name": {"first": p.name.split()[0], "last": p.name.split()[-1]},
                "bank": {"account_number": p.account_number, "code": p.bank_code},
            },
            "created_datetime": p.created_iso,
            "meta": {},
        }
        if p.callback_url:
            body["callback_url"] = p.callback_url
        if with_fee:
            body["fee"] = {"currency": "NGN", "value": fee_naira(p.amount)}
        if status == "FAILED":
            body["disburse_option"] = {"reason": "Transfer failed at the destination bank"}
        return body


def _ok(data, status_code: int = 200, message: str = "success", headers: dict | None = None) -> JSONResponse:
    return JSONResponse({"status": "success", "message": message, "data": data}, status_code=status_code, headers=headers)


def _err(http: int, type_: str, code: str, message: str = "") -> JSONResponse:
    return JSONResponse(
        {
            "status": "failed",
            "error": {
                "type": type_,
                "code": code,
                "message": message or type_.replace("_", " ").lower(),
                "validation_errors": [],
            },
        },
        status_code=http,
    )


def _valid_key(key: str) -> bool:
    return 12 <= len(key) <= 255 and key.isascii() and key.isalnum()


def create_sim_app(sim: Simulator | None = None) -> FastAPI:
    sim = sim or Simulator()
    app = FastAPI(title="Flutterwave v4 simulator")
    app.state.sim = sim

    @app.middleware("http")
    async def record_and_auth(request: Request, call_next):
        path = request.url.path
        sim.calls.append((request.method, path))
        raw = await request.body()
        try:
            parsed = json.loads(raw) if raw and "json" in request.headers.get("content-type", "") else None
        except ValueError:
            parsed = None
        sim.requests.append(
            {"method": request.method, "path": path, "headers": dict(request.headers), "json": parsed}
        )
        if path == "/oauth/token":
            return await call_next(request)
        fault = sim.take_fault(request.method, path, HTTP_FAULTS)
        if fault == "401":
            return _err(401, "UNAUTHORIZED", "10401", "token is not valid")
        if fault == "429":
            return JSONResponse(
                {"status": "failed", "error": {"type": "RATE_LIMITED", "code": "10429", "message": "slow down"}},
                status_code=429,
                headers={"Retry-After": "0"},
            )
        if fault == "500":
            return JSONResponse({"status": "failed", "error": {"type": "INTERNAL", "code": "10500"}}, status_code=500)
        auth = request.headers.get("authorization", "")
        token = auth[7:] if auth.lower().startswith("bearer ") else ""
        expiry = sim.tokens.get(token)
        if expiry is None or sim.now() >= expiry:
            return _err(401, "UNAUTHORIZED", "10401", "token is not valid")
        return await call_next(request)

    @app.post("/oauth/token")
    async def token(request: Request):
        form = await request.form()
        sim.token_requests += 1
        if (
            form.get("grant_type") != "client_credentials"
            or form.get("client_id") != sim.client_id
            or form.get("client_secret") != sim.client_secret
        ):
            return JSONResponse({"error": "invalid_client"}, status_code=401)
        value = "simtok_" + uuid.uuid4().hex
        sim.tokens[value] = sim.now() + sim.token_ttl_s
        return {"access_token": value, "expires_in": sim.token_ttl_s, "token_type": "Bearer"}

    @app.get("/banks")
    def banks(country: str = "NG"):
        return _ok(BANKS if country.upper() == "NG" else [])

    @app.post("/banks/account-resolve")
    async def resolve(request: Request):
        body = await request.json()
        account = body.get("account") or {}
        key = (str(account.get("code", "")), str(account.get("number", "")))
        if key in BLACKLISTED:
            return _err(400, "INVALID_ACCOUNT", "10400", "account is blacklisted")
        name = ACCOUNTS.get(key)
        if name is None:
            return _err(400, "INVALID_ACCOUNT", "10400", "account could not be resolved")
        return _ok({"bank_code": key[0], "account_number": key[1], "account_name": name})

    @app.post("/direct-transfers")
    async def direct_transfer(request: Request):
        raw = await request.body()
        key = request.headers.get("x-idempotency-key", "")
        if not _valid_key(key):
            return _err(400, "INVALID_IDEMPOTENCY_KEY", "10400", "X-Idempotency-Key must be 12-255 alphanumeric")
        digest = hashlib.sha256(raw).hexdigest()
        if key in sim.idempotency:
            prior_digest, prior_status, prior_body = sim.idempotency[key]
            if prior_digest != digest:
                return _err(409, "IDEMPOTENCY_KEY_MISMATCH", "10409", "key reused with a different body")
            return JSONResponse(prior_body, status_code=prior_status, headers={"X-Idempotency-Cache-Hit": "true"})

        def remember(resp: JSONResponse) -> JSONResponse:
            sim.idempotency[key] = (digest, resp.status_code, json.loads(resp.body))
            return resp

        body = json.loads(raw or b"{}")
        reference = str(body.get("reference", ""))
        instruction = body.get("payment_instruction") or {}
        recipient = (instruction.get("recipient") or {}).get("bank") or {}
        amount = instruction.get("amount") or {}
        if (
            body.get("action") != "instant"
            or body.get("type") != "bank"
            or not reference
            or instruction.get("source_currency") != "NGN"
            or instruction.get("destination_currency") != "NGN"
            or amount.get("applies_to") != "destination_currency"
        ):
            return remember(_err(400, "INVALID_REQUEST", "10400"))
        try:
            value = float(amount.get("value"))
        except (TypeError, ValueError):
            return remember(_err(400, "INVALID_REQUEST", "10400", "amount.value"))
        if value <= 0:
            return remember(_err(400, "INVALID_REQUEST", "10400", "amount.value"))
        if sim.by_reference(reference) is not None:
            return remember(_err(400, *REFERENCE_EXISTS, "reference already exists"))
        bank_key = (str(recipient.get("code", "")), str(recipient.get("account_number", "")))
        if bank_key in BLACKLISTED or bank_key not in ACCOUNTS:
            return remember(_err(400, "INVALID_ACCOUNT", "10400", "recipient account is not valid"))
        scenario = request.headers.get("x-scenario-key", "").removeprefix("scenario:").strip().lower()
        scenario = scenario if scenario in SCENARIOS else "successful"
        cost_kobo = int(round((value + fee_naira(value)) * 100))
        if scenario == "insufficient_balance" or cost_kobo > sim.wallet_kobo:
            return remember(_err(400, *INSUFFICIENT_BALANCE, "insufficient balance in NGN wallet"))
        sim.wallet_kobo -= cost_kobo
        payout = SimPayout(
            id="trf_" + uuid.uuid4().hex[:20],
            reference=reference,
            bank_code=bank_key[0],
            account_number=bank_key[1],
            name=ACCOUNTS[bank_key].title(),
            amount=value,
            scenario=scenario,
            created=sim.now(),
            narration=str(body.get("narration", "")),
            created_iso=time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()),
            callback_url=str(body.get("callback_url", "")),
        )
        sim.payouts[payout.id] = payout
        return remember(_ok(sim.payout_body(payout, with_fee=False), status_code=201, message="Transfer created"))

    @app.get("/transfers/{transfer_id}")
    def get_transfer(transfer_id: str):
        payout = sim.payouts.get(transfer_id)
        if payout is None:
            return _err(404, "RESOURCE_NOT_FOUND", "10404", "transfer not found")
        return _ok(sim.payout_body(payout, with_fee=True))

    @app.get("/wallet-balances/{currency}")
    def wallet_balance(currency: str):
        if currency.upper() != "NGN":
            return _err(404, "RESOURCE_NOT_FOUND", "10404")
        value = sim.wallet_kobo / 100
        return _ok({"currency": "NGN", "available_balance": value, "total_balance": value})

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
    def not_implemented(path: str):
        return _err(404, "RESOURCE_NOT_FOUND", "10404", "not in the simulator")

    return app


class SimTransport(httpx.AsyncBaseTransport):
    """An ASGI transport that can fail like a network.

    ``refuse`` raises ``ConnectError`` (nothing reached Flutterwave);
    ``drop_before`` raises ``ReadTimeout`` without processing;
    ``drop_after`` processes the request, then raises ``ReadTimeout``.
    """

    def __init__(self, app: FastAPI, sim: Simulator):
        self.sim = sim
        self.inner = httpx.ASGITransport(app=app)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        try:
            parsed = json.loads(body) if body and "json" in request.headers.get("content-type", "") else None
        except ValueError:
            parsed = None
        self.sim.sent.append(
            {"method": request.method, "path": request.url.path, "headers": dict(request.headers), "json": parsed}
        )
        fault = self.sim.take_fault(request.method, request.url.path, TRANSPORT_FAULTS)
        if fault == "refuse":
            raise httpx.ConnectError("connection refused (simulated)", request=request)
        if fault == "drop_before":
            raise httpx.ReadTimeout("no reply (simulated, not processed)", request=request)
        response = await self.inner.handle_async_request(request)
        if fault == "drop_after":
            await response.aread()
            raise httpx.ReadTimeout("no reply (simulated, processed)", request=request)
        return response

    async def aclose(self) -> None:
        await self.inner.aclose()


def main() -> None:  # pragma: no cover - manual tool
    import uvicorn

    uvicorn.run(create_sim_app(), host="127.0.0.1", port=9200)


if __name__ == "__main__":  # pragma: no cover
    main()
