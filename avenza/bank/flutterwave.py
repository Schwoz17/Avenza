"""Flutterwave v4 Transfers adapter (BANK_MODE=flutterwave).

Integration brief §4-§8. The money path:

1. ``name_enquiry``: ``POST /banks/account-resolve`` for the read-back.
2. ``create_transfer`` (after the fingerprint): resolve the account again and
   stop if the name changed; save the exact request in ``provider_transfers``
   and commit; then ``POST /direct-transfers`` once with
   ``X-Idempotency-Key``; then poll ``GET /transfers/{id}`` for up to
   ``FLW_SETTLE_WAIT_S``.
3. Anything still pending is finished by the reconciler or a webhook, both of
   which end in ``get_transfer_status``, a status read.

Money-safety rules (CLAUDE.md, docs/SECURITY.md), as they apply here:

* Two guards against paying twice: one Avenza key always gives the same
  ``X-Idempotency-Key`` and the same ``AVZ-`` reference, and Flutterwave
  refuses a reused reference (``REFERENCE_ALREADY_EXISTS``).
* On a lost reply (timeout, dropped connection, 5xx) the outcome is unknown:
  ``BankTimeout``, never a resend. ``allows_resend_on_not_found = False`` so
  ``TransferService`` never calls ``create_transfer`` twice either.
* The one exception, brief §5 recovery step 3: only one identical replay: same stored body, same idempotency key, same reference, at most once, approved by Henry and Muiz on 8 Dec 2026.
  It runs only from ``get_transfer_status`` for a saved request with no
  Flutterwave ID. ``FLW_REPLAY_ON_TIMEOUT=false`` switches it off; a lost reply
  then stays pending and is flagged ``flw.needs_manual_check``.
* ``FAILED`` (and so "no money moved") only for definite refusals or when the
  request certainly never left (``BankNotSent``).
* The fee is read from ``GET /transfers/{id}``, never hard-coded.
* Flutterwave pays from one merchant balance, so in single-customer demo mode
  only the enrolled customer (or ``FLW_ALLOWED_USER_IDS``) may spend or hear
  the balance, and history comes from Avenza's own records only.
* Logs carry method, path, status and trace ID: never the token, the client
  secret or a full account number.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from datetime import datetime

import httpx
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from ..config import Settings
from ..models import ProviderTransfer, User
from ..timeutil import utcnow
from .adapter import (
    AccountInfo,
    BankAdapter,
    BankError,
    BankNotFound,
    BankNotSent,
    BankResult,
    BankTimeout,
    BankUnavailable,
)
from .names import display_name, same_name

logger = logging.getLogger("avenza.bank.flutterwave")

SANDBOX_URL = "https://developersandbox-api.flutterwave.com"
LIVE_URL = "https://f4bexperience.flutterwave.com"
# Seconds between status reads while create_transfer waits for a final status.
POLL_INTERVAL_S = 2.0
_NARRATION = "Avenza voice transfer"

# Flutterwave's sandbox test accounts (testing docs): Access Bank, synthetic.
SANDBOX_TEST_ACCOUNTS = [("044", f"069000003{n}") for n in range(1, 5)]

_STATUS = {
    "NEW": "PENDING",
    "PENDING": "PENDING",
    "SUCCESSFUL": "SETTLED",
    "FAILED": "FAILED",
    "REVERSED": "REVERSED",
}

# provider_transfers.last_status values that are Avenza's own bookkeeping,
# not Flutterwave statuses.
SENDING = "SENDING"  # saved, POST about to go out (or in flight)
NOT_SENT = "NOT_SENT"  # certainly never reached Flutterwave
REFUSED = "REFUSED"  # a definite refusal: no transfer exists
UNKNOWN = "UNKNOWN"  # sent, no reply
REPLAYED = "REPLAYED"  # the one identical replay has been sent
REF_EXISTS = "REF_EXISTS"  # Flutterwave already has this reference; the key did not replay


def _map_status(raw: object) -> str:
    # Anything unknown stays PENDING: it leads to a status check, never to a
    # claim of success or failure.
    return _STATUS.get(str(raw or "").strip().upper(), "PENDING")


def _to_kobo(value: object) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(round(float(value) * 100))
    except (TypeError, ValueError):
        return None


def _parse_time(value: object) -> datetime | None:
    if not value:
        return None
    try:
        from ..timeutil import parse_iso

        return parse_iso(str(value))
    except ValueError:
        return None


def _envelope(resp: httpx.Response) -> tuple[dict | list | None, dict | None]:
    """(data, error) from a v4 response."""
    try:
        body = resp.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return None, (None if resp.is_success else {"type": f"HTTP_{resp.status_code}", "code": "", "message": ""})
    if resp.is_success and body.get("status") != "failed":
        return body.get("data"), None
    err = body.get("error") if isinstance(body.get("error"), dict) else {}
    return None, {
        "type": str(err.get("type") or f"HTTP_{resp.status_code}"),
        "code": str(err.get("code") or ""),
        "message": str(err.get("message") or body.get("message") or "")[:200],
    }


def _last4(account_number: str) -> str:
    return account_number[-4:]


class FlutterwaveBank(BankAdapter):
    name = "flutterwave"
    simulated = False
    # Never let TransferService call create_transfer twice; the only resend
    # anywhere is the gated identical replay in get_transfer_status.
    allows_resend_on_not_found = False

    def __init__(self, settings: Settings, session_factory, audit=None):
        self.settings = settings
        self.session_factory = session_factory
        default_url = LIVE_URL if settings.flw_is_live else SANDBOX_URL
        self.base_url = (settings.flw_base_url or default_url).rstrip("/")
        self.token_url = settings.flw_token_url
        self.timeout_s = settings.flw_timeout_s
        self.settle_wait_s = settings.flw_settle_wait_s
        self._token: str | None = None
        self._token_expires_at = 0.0
        self._token_lock = asyncio.Lock()
        self._flagged: set[str] = set()
        self._banks: list[dict] | None = None
        if audit is None and session_factory is not None:
            from ..audit import AuditService

            bind = session_factory.kw.get("bind")
            audit = AuditService(session_factory, bind.dialect.name if bind is not None else "sqlite")
        self.audit = audit

    # ------------------------------------------------------------------
    # Plumbing
    # ------------------------------------------------------------------
    @property
    def ready(self) -> bool:
        return bool(self.settings.flw_client_id and self.settings.flw_client_secret)

    @staticmethod
    def reference_for(idempotency_key: str) -> str:
        """``AVZ-`` plus 24 characters of our key: the same rule as Xtradot.

        Known before the call, which ``find_by_bank_reference`` relies on.
        """
        from .sandbox import XtradotBank

        return XtradotBank.reference_for(idempotency_key)

    @staticmethod
    def idempotency_header(idempotency_key: str) -> str:
        """32 hex characters: fits Flutterwave's 12-255 alphanumeric rule."""
        return uuid.uuid5(uuid.NAMESPACE_URL, "avenza-flw:" + idempotency_key).hex

    async def _access_token(self, *, stale: str | None = None) -> str:
        """A cached OAuth token. ``stale`` is a token Flutterwave just refused."""
        async with self._token_lock:
            fresh = self._token and time.monotonic() < self._token_expires_at
            if fresh and self._token != stale:
                return self._token  # type: ignore[return-value]
            if not self.ready:
                raise BankUnavailable("Flutterwave is not configured: set FLW_CLIENT_ID and FLW_CLIENT_SECRET")
            form = {
                "client_id": self.settings.flw_client_id,
                "client_secret": self.settings.flw_client_secret,
                "grant_type": "client_credentials",
            }
            try:
                async with httpx.AsyncClient(timeout=self.timeout_s) as client:
                    resp = await client.post(self.token_url, data=form)
            except httpx.HTTPError as exc:
                raise BankUnavailable(f"token request failed: {type(exc).__name__}") from exc
            try:
                body = resp.json()
            except ValueError:
                body = {}
            token = body.get("access_token") if isinstance(body, dict) else None
            if resp.status_code != 200 or not token:
                logger.error("flutterwave token request refused (%s): check FLW_CLIENT_ID/SECRET", resp.status_code)
                raise BankUnavailable(f"token request refused ({resp.status_code})")
            try:
                expires_in = float(body.get("expires_in") or 600)
            except (TypeError, ValueError):
                expires_in = 600.0
            # Refresh 60 s early (half the lifetime for very short tokens).
            margin = 60.0 if expires_in > 120 else expires_in / 2
            self._token = str(token)
            self._token_expires_at = time.monotonic() + expires_in - margin
            logger.info("flutterwave token refreshed, expires_in=%ss", int(expires_in))
            return self._token

    async def _call(
        self,
        method: str,
        path: str,
        *,
        json: dict | None = None,
        params: dict | None = None,
        headers: dict | None = None,
    ) -> httpx.Response:
        """One API call. On 401 the token is refreshed once and the call repeated.

        Raises ``BankUnavailable`` when no token can be had (nothing was sent)
        and httpx errors for the caller to classify.
        """
        token = await self._access_token()
        resp: httpx.Response | None = None
        for attempt in range(2):
            trace_id = uuid.uuid4().hex
            request_headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "X-Trace-Id": trace_id,
                **(headers or {}),
            }
            async with httpx.AsyncClient(timeout=self.timeout_s) as client:
                resp = await client.request(
                    method, f"{self.base_url}{path}", json=json, params=params, headers=request_headers
                )
            logger.info("flutterwave %s %s -> %s trace=%s", method, path, resp.status_code, trace_id)
            if resp.status_code == 401 and attempt == 0:
                token = await self._access_token(stale=token)
                continue
            break
        assert resp is not None
        return resp

    def _scenario_headers(self) -> dict:
        """``X-Scenario-Key`` in the sandbox only. Never reaches live.

        Sent on the payout only, so a forced outcome cannot break the name check.
        """
        scenario = self.settings.flw_test_scenario
        if scenario and not self.settings.flw_is_live:
            return {"X-Scenario-Key": f"scenario:{scenario}"}
        return {}

    def _record(self, event: str, details: dict) -> None:
        if self.audit is None:
            return
        try:
            self.audit.record_standalone(event, details=details)
        except Exception:  # noqa: BLE001 - never let the audit log break a status read
            logger.exception("audit %s failed", event)

    # ------------------------------------------------------------------
    # Reference data
    # ------------------------------------------------------------------
    async def banks(self) -> list[dict]:
        if self._banks is None:
            try:
                resp = await self._call("GET", "/banks", params={"country": "NG"})
            except httpx.HTTPError as exc:
                raise BankUnavailable(f"bank list unavailable: {type(exc).__name__}") from exc
            data, err = _envelope(resp)
            if err is not None or not isinstance(data, list):
                raise BankUnavailable(f"bank list unavailable ({resp.status_code})")
            self._banks = [b for b in data if isinstance(b, dict)]
        return self._banks

    async def check_bank_list(self) -> list[str]:
        """Log every parser bank code Flutterwave does not list. Run once at startup."""
        from .mock import BANK_NAMES

        try:
            listed = {str(b.get("code", "")) for b in await self.banks()}
        except BankError as exc:
            logger.warning("flutterwave bank list not loaded: %s", exc)
            return []
        missing = sorted(code for code in BANK_NAMES if code not in listed)
        for code in missing:
            logger.warning("flutterwave does not list bank code %s (%s)", code, BANK_NAMES[code])
        return missing

    # ------------------------------------------------------------------
    # Who may spend (single-customer demo, brief §8)
    # ------------------------------------------------------------------
    def permitted(self, customer_ref: str) -> bool:
        if not self.settings.flw_single_customer_demo:
            return True
        if customer_ref in self.settings.flw_allowed_ids:
            return True
        if self.session_factory is None:
            return False
        with self.session_factory() as db:
            first = db.scalar(select(User.id).order_by(User.created_at.asc(), User.id.asc()).limit(1))
        return first is not None and first == customer_ref

    # ------------------------------------------------------------------
    # Name enquiry
    # ------------------------------------------------------------------
    async def name_enquiry(self, bank_code: str, account_number: str) -> AccountInfo:
        from .mock import BANK_NAMES

        body = {"account": {"code": bank_code, "number": account_number}, "currency": "NGN"}
        try:
            resp = await self._call("POST", "/banks/account-resolve", json=body)
        except httpx.HTTPError as exc:
            raise BankUnavailable(f"name check failed: {type(exc).__name__}") from exc
        data, err = _envelope(resp)
        if err is not None:
            if resp.status_code in {400, 404}:
                raise BankNotFound(f"account not found ({err['type']})")
            raise BankUnavailable(f"name check error {resp.status_code} {err['type']}")
        name = str((data or {}).get("account_name") or "").strip() if isinstance(data, dict) else ""
        if not name:
            raise BankNotFound("Flutterwave returned no account name")
        return AccountInfo(
            bank_code=bank_code,
            bank_name=BANK_NAMES.get(bank_code, bank_code),
            account_number=account_number,
            account_name=display_name(name),
        )

    # ------------------------------------------------------------------
    # Transfers
    # ------------------------------------------------------------------
    def _transfer_body(self, reference: str, amount_kobo: int, bank_code: str, account_number: str) -> dict:
        body = {
            "action": "instant",
            "type": "bank",
            "reference": reference,
            "narration": _NARRATION,
            "payment_instruction": {
                "source_currency": "NGN",
                "destination_currency": "NGN",
                # Avenza stores kobo; Flutterwave takes naira.
                "amount": {"applies_to": "destination_currency", "value": round(amount_kobo / 100, 2)},
                "recipient": {"bank": {"account_number": account_number, "code": bank_code}},
            },
        }
        if self.settings.flw_callback_url:
            body["callback_url"] = self.settings.flw_callback_url
        return body

    async def create_transfer(
        self,
        *,
        idempotency_key: str,
        customer_ref: str,
        amount_kobo: int,
        bank_code: str,
        account_number: str,
        recipient_name: str,
        nonce: str,
    ) -> BankResult:
        reference = self.reference_for(idempotency_key)

        def refused(reason: str, raw: dict | None = None) -> BankResult:
            return BankResult(
                status="FAILED",
                reference=reference,
                amount_kobo=amount_kobo,
                account_number=account_number,
                recipient_name=recipient_name,
                failure_reason=reason,
                raw={"reference": reference, **(raw or {})},
            )

        if not self.permitted(customer_ref):
            logger.warning("flutterwave refused a payout for a customer not on the allowed list")
            return refused("not_permitted")
        if self._row(reference=reference, idempotency_key=idempotency_key) is not None:
            # Already saved (and maybe sent): never send it again from here.
            return await self.get_transfer_status(reference=reference, idempotency_key=idempotency_key)

        # 1. A fresh name check: the customer approved this exact person.
        try:
            fresh = await self.name_enquiry(bank_code, account_number)
        except BankNotFound:
            return refused("account_not_found")
        except BankError as exc:
            raise BankNotSent(f"fresh name check failed: {exc}", reason="bank_unavailable") from exc
        if recipient_name and not same_name(fresh.account_name, recipient_name):
            return refused("recipient_changed", {"bank_name": fresh.account_name})

        # 2. Save the exact request before sending, so a lost reply can be recovered.
        body = self._transfer_body(reference, amount_kobo, bank_code, account_number)
        try:
            with self.session_factory() as db:
                db.add(
                    ProviderTransfer(
                        reference=reference,
                        provider="flutterwave",
                        idempotency_key=idempotency_key,
                        request_json=body,
                        last_status=SENDING,
                    )
                )
                db.commit()
        except IntegrityError:
            return await self.get_transfer_status(reference=reference, idempotency_key=idempotency_key)

        # 3. Send once.
        try:
            resp = await self._send_payout(body, idempotency_key)
        except BankNotSent:
            self._set_status(reference, NOT_SENT)
            raise
        except BankTimeout:
            self._set_status(reference, UNKNOWN)
            raise
        return await self._payout_outcome(
            resp, reference=reference, amount_kobo=amount_kobo, account_number=account_number,
            recipient_name=recipient_name, wait=True,
        )

    async def _send_payout(self, body: dict, idempotency_key: str) -> httpx.Response:
        """POST /direct-transfers with the same key and body; 429 is retried once."""
        headers = {"X-Idempotency-Key": self.idempotency_header(idempotency_key), **self._scenario_headers()}
        for attempt in range(2):
            try:
                resp = await self._call("POST", "/direct-transfers", json=body, headers=headers)
            except BankUnavailable as exc:
                raise BankNotSent(str(exc)) from exc  # no token: nothing was sent
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                raise BankNotSent(f"could not reach Flutterwave: {type(exc).__name__}") from exc
            except httpx.HTTPError as exc:
                raise BankTimeout(f"no reply from Flutterwave: {type(exc).__name__}") from exc
            if resp.status_code == 401:
                logger.error("flutterwave refused the payout token twice (401)")
                raise BankNotSent("Flutterwave refused the token", reason="bank_unavailable")
            if resp.status_code == 429:
                if attempt == 0:
                    # Rate-limited requests are not processed: the same key and
                    # body is safe to send once more.
                    try:
                        wait = float(resp.headers.get("Retry-After", "1"))
                    except ValueError:
                        wait = 1.0
                    await asyncio.sleep(min(max(wait, 0.5), 5.0))
                    continue
                raise BankNotSent("Flutterwave rate limit", reason="bank_busy")
            if resp.status_code >= 500:
                raise BankTimeout(f"Flutterwave error {resp.status_code}: outcome unknown")
            return resp
        raise BankNotSent("Flutterwave rate limit", reason="bank_busy")  # pragma: no cover

    async def _payout_outcome(
        self,
        resp: httpx.Response,
        *,
        reference: str,
        amount_kobo: int,
        account_number: str,
        recipient_name: str,
        wait: bool,
    ) -> BankResult:
        data, err = _envelope(resp)
        if err is not None:
            kind = err["type"].upper()
            raw = {"reference": reference, "http_status": resp.status_code, "error": err}
            if kind == "REFERENCE_ALREADY_EXISTS" or err["code"] == "201409":
                # A transfer with our reference exists but our key did not
                # replay it. Never send under a new reference: wait and flag.
                self._set_status(reference, REF_EXISTS)
                self._flag(reference, "reference_already_exists")
                return self._pending(reference, amount_kobo, account_number, recipient_name, raw)
            if resp.status_code == 409:
                # Key reused with a different body: something already went out.
                self._set_status(reference, UNKNOWN)
                self._flag(reference, "idempotency_conflict")
                return self._pending(reference, amount_kobo, account_number, recipient_name, raw)
            if resp.status_code in {400, 403, 404, 422}:
                self._set_status(reference, REFUSED)
                reason = "insufficient_funds" if "INSUFFICIENT" in kind else "bank_declined"
                return BankResult(
                    status="FAILED",
                    reference=reference,
                    amount_kobo=amount_kobo,
                    account_number=account_number,
                    recipient_name=recipient_name,
                    failure_reason=reason,
                    raw=raw,
                )
            self._set_status(reference, UNKNOWN)
            raise BankTimeout(f"unexpected Flutterwave answer {resp.status_code}: outcome unknown")

        data = data if isinstance(data, dict) else {}
        provider_id = str(data.get("id") or "")
        if not provider_id:
            self._set_status(reference, UNKNOWN)
            raise BankTimeout("Flutterwave accepted the payout but returned no ID")
        self._save_provider_id(reference, provider_id, str(data.get("status") or ""))
        result = self._result(
            data, reference=reference, expected_kobo=amount_kobo,
            account_number=account_number, recipient_name=recipient_name,
        )
        if wait and result.status == "PENDING" and self.settle_wait_s > 0:
            result = await self._wait_for_final(result, provider_id, amount_kobo)
        return result

    def _pending(self, reference: str, amount_kobo: int, account_number: str, recipient_name: str, raw: dict) -> BankResult:
        return BankResult(
            status="PENDING",
            reference=reference,
            amount_kobo=amount_kobo,
            account_number=account_number,
            recipient_name=recipient_name,
            raw=raw,
        )

    def _result(
        self,
        data: dict,
        *,
        reference: str,
        expected_kobo: int | None,
        account_number: str = "",
        recipient_name: str = "",
    ) -> BankResult:
        status = _map_status(data.get("status"))
        amount = _to_kobo((data.get("amount") or {}).get("value") if isinstance(data.get("amount"), dict) else None)
        if expected_kobo is not None and amount is not None and amount != expected_kobo:
            # Never trust a settlement for a different amount; reconcile instead.
            logger.error("flutterwave amount mismatch for %s: sent %s kobo, status says %s", reference, expected_kobo, amount)
            status = "PENDING"
        fee_obj = data.get("fee") if isinstance(data.get("fee"), dict) else {}
        recipient_bank = ((data.get("recipient") or {}).get("bank") or {}) if isinstance(data.get("recipient"), dict) else {}
        reason = (data.get("disburse_option") or {}).get("reason") if isinstance(data.get("disburse_option"), dict) else None
        raw = {
            "reference": reference,
            "provider_id": data.get("id"),
            "fee": fee_obj.get("value"),  # naira: _charges_kobo speaks it as the bank charge
            "currency": fee_obj.get("currency"),
            "bank_status": data.get("status"),
        }
        if reason and status == "FAILED":
            raw["provider_reason"] = str(reason)[:200]
        return BankResult(
            status=status,
            reference=reference,
            amount_kobo=amount if amount is not None else (expected_kobo or 0),
            account_number=str(recipient_bank.get("account_number") or account_number),
            recipient_name=recipient_name,
            failure_reason="bank_declined" if status == "FAILED" else None,
            raw=raw,
            created_at=_parse_time(data.get("created_datetime")),
        )

    async def _wait_for_final(self, pending: BankResult, provider_id: str, amount_kobo: int) -> BankResult:
        """NEW means created, not paid: read the status a few times before answering."""
        deadline = time.monotonic() + self.settle_wait_s
        while time.monotonic() < deadline:
            await asyncio.sleep(POLL_INTERVAL_S)
            try:
                latest = await self._read_status(pending.reference or "", provider_id, amount_kobo)
            except BankUnavailable:
                break
            if latest.status in {"SETTLED", "FAILED", "REVERSED"}:
                return BankResult(
                    status=latest.status,
                    reference=latest.reference,
                    amount_kobo=latest.amount_kobo,
                    account_number=latest.account_number or pending.account_number,
                    recipient_name=pending.recipient_name,
                    failure_reason=latest.failure_reason,
                    raw={**(pending.raw or {}), **{k: v for k, v in (latest.raw or {}).items() if v is not None}},
                    created_at=latest.created_at or pending.created_at,
                )
        return pending

    async def _read_status(self, reference: str, provider_id: str, expected_kobo: int | None) -> BankResult:
        try:
            resp = await self._call("GET", f"/transfers/{provider_id}")
        except httpx.HTTPError as exc:
            raise BankUnavailable(f"status read failed: {type(exc).__name__}") from exc
        data, err = _envelope(resp)
        if err is not None:
            # We hold Flutterwave's ID, so the transfer exists: never NOT_FOUND.
            raise BankUnavailable(f"status read error {resp.status_code} {err['type']}")
        result = self._result(data if isinstance(data, dict) else {}, reference=reference, expected_kobo=expected_kobo)
        self._set_status(reference, str((data or {}).get("status") or "")[:24] or None)
        return result

    # ------------------------------------------------------------------
    # Status and recovery
    # ------------------------------------------------------------------
    async def get_transfer_status(
        self, reference: str | None = None, idempotency_key: str | None = None
    ) -> BankResult:
        row = self._row(reference=reference, idempotency_key=idempotency_key)
        if row is None:
            # create_transfer never saved it, so nothing was sent.
            return BankResult(status="NOT_FOUND", reference=reference)
        expected = _to_kobo(row.request_json["payment_instruction"]["amount"]["value"])
        account = row.request_json["payment_instruction"]["recipient"]["bank"]["account_number"]
        if row.provider_id:
            return await self._read_status(row.reference, row.provider_id, expected)
        if row.last_status == NOT_SENT:
            return BankResult(status="NOT_FOUND", reference=row.reference)
        if row.last_status == REFUSED:
            return BankResult(
                status="FAILED", reference=row.reference, amount_kobo=expected or 0,
                account_number=account, failure_reason="bank_declined", raw={"reference": row.reference},
            )
        pending = self._pending(row.reference, expected or 0, account, "", {"reference": row.reference})
        if row.last_status == SENDING and (utcnow() - row.updated_at).total_seconds() < self.timeout_s * 2:
            return pending  # the POST may still be in flight
        if (
            self.settings.flw_replay_on_timeout
            and row.last_status in {SENDING, UNKNOWN}
            and self._claim_replay(row.reference, row.last_status)
        ):
            return await self._replay(row, expected or 0, account)
        self._flag(row.reference, "no_reply_no_provider_id")
        return pending

    def _claim_replay(self, reference: str, current: str | None) -> bool:
        """Mark the row REPLAYED atomically: only one caller ever replays."""
        with self.session_factory() as db:
            claimed = db.execute(
                update(ProviderTransfer)
                .where(ProviderTransfer.reference == reference, ProviderTransfer.last_status == current)
                .values(last_status=REPLAYED)
            ).rowcount
            db.commit()
        return claimed == 1

    async def _replay(self, row: ProviderTransfer, expected_kobo: int, account_number: str) -> BankResult:
        """Brief §5 step 3: the identical saved request, same key, exactly once.

        Flutterwave returns the original response if the first request arrived,
        or creates the transfer now if it did not: either way, one transfer.
        """
        logger.warning("flutterwave replaying %s once with the same idempotency key", row.reference)
        self._record("flw.replay", {"reference": row.reference})
        pending = self._pending(row.reference, expected_kobo, account_number, "", {"reference": row.reference})
        try:
            resp = await self._send_payout(row.request_json, row.idempotency_key)
        except (BankNotSent, BankTimeout):
            self._flag(row.reference, "replay_without_reply")
            return pending
        data, err = _envelope(resp)
        if err is not None:
            # Any refusal of the replay is ambiguous (the key may have expired
            # after the original went through): never claim "not moved".
            self._flag(row.reference, f"replay_refused:{err['type']}"[:60])
            return pending
        data = data if isinstance(data, dict) else {}
        provider_id = str(data.get("id") or "")
        if not provider_id:
            self._flag(row.reference, "replay_without_id")
            return pending
        self._save_provider_id(row.reference, provider_id, str(data.get("status") or ""))
        try:
            return await self._read_status(row.reference, provider_id, expected_kobo)
        except BankUnavailable:
            return self._result(data, reference=row.reference, expected_kobo=expected_kobo, account_number=account_number)

    def _flag(self, reference: str, reason: str) -> None:
        """``flw.needs_manual_check``, once per reference per process."""
        if reference in self._flagged:
            return
        self._flagged.add(reference)
        logger.error("flutterwave transfer %s needs a manual check: %s", reference, reason)
        self._record("flw.needs_manual_check", {"reference": reference, "reason": reason})

    # -- provider_transfers rows -------------------------------------------
    def _row(self, *, reference: str | None = None, idempotency_key: str | None = None) -> ProviderTransfer | None:
        if self.session_factory is None:
            return None
        with self.session_factory() as db:
            if reference:
                row = db.get(ProviderTransfer, reference)
                if row is not None:
                    return row
            if idempotency_key:
                row = db.get(ProviderTransfer, self.reference_for(idempotency_key))
                if row is not None:
                    return row
                return db.scalar(select(ProviderTransfer).where(ProviderTransfer.idempotency_key == idempotency_key))
        return None

    def _set_status(self, reference: str, status: str | None) -> None:
        with self.session_factory() as db:
            row = db.get(ProviderTransfer, reference)
            if row is not None:
                row.last_status = status
                db.commit()

    def _save_provider_id(self, reference: str, provider_id: str, status: str) -> None:
        with self.session_factory() as db:
            row = db.get(ProviderTransfer, reference)
            if row is not None:
                row.provider_id = provider_id
                row.last_status = status[:24] or None
                db.commit()

    # ------------------------------------------------------------------
    # Receipts, history, balance
    # ------------------------------------------------------------------
    async def get_receipt(self, reference: str) -> dict | None:
        row = self._row(reference=reference)
        if row is None or not row.provider_id:
            return None
        try:
            resp = await self._call("GET", f"/transfers/{row.provider_id}")
        except (BankUnavailable, httpx.HTTPError):
            return None
        data, err = _envelope(resp)
        if err is not None or not isinstance(data, dict):
            return None
        fee = data.get("fee") if isinstance(data.get("fee"), dict) else {}
        return {
            "reference": reference,
            "provider_id": row.provider_id,
            "amount_kobo": _to_kobo((data.get("amount") or {}).get("value") if isinstance(data.get("amount"), dict) else None),
            # Avenza's bank-verified name is the one spoken; Flutterwave's is split into parts.
            "recipient_name": None,
            "status": _map_status(data.get("status")),
            "fee": fee.get("value"),
            "currency": fee.get("currency"),
            "vat": None,
            "stamp_duty": None,
            "total_debit": None,
            "session_id": None,
            "created_at": data.get("created_datetime"),
            "simulated": False,
            "bank": "Flutterwave",
        }

    async def list_transactions(
        self, customer_ref: str, start: datetime, end: datetime, limit: int = 50
    ) -> list[BankResult]:
        # Flutterwave only knows the merchant's payouts for every user: reading
        # them back to one customer would leak other people's payments.
        return []

    async def get_balance(self, account_number: str) -> dict:
        """The merchant wallet, and only in single-customer demo mode for that customer."""
        if not self.settings.flw_single_customer_demo:
            raise BankUnavailable("balance is not available in Flutterwave mode")
        if not self.permitted(account_number):
            raise BankUnavailable("balance is not available for this customer")
        try:
            resp = await self._call("GET", "/wallet-balances/NGN")
        except httpx.HTTPError as exc:
            raise BankUnavailable(f"balance unavailable: {type(exc).__name__}") from exc
        data, err = _envelope(resp)
        if err is not None or not isinstance(data, dict):
            raise BankUnavailable(f"balance error {resp.status_code}")
        available = _to_kobo(data.get("available_balance"))
        return {
            "account_number": None,
            "available_kobo": available,
            "ledger_kobo": _to_kobo(data.get("total_balance") or data.get("ledger_balance")),
            "currency": data.get("currency", "NGN"),
            "source": "flutterwave_merchant_wallet",
        }
