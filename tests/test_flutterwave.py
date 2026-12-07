"""Avenza against the Flutterwave v4 Transfers API (integration brief §4, §5, §7, §8, §10.1).

These tests drive the real ``FlutterwaveBank`` adapter against
``avenza.bank.flutterwave_sim``, through ``SimTransport`` so network faults
(refused, reply dropped before or after processing) can be injected. They were
written from the brief before the adapter existed. Every money test asserts the
final state *and* the simulator's payout count, so "never pays twice" is
checked, not assumed.

Contract the adapter must meet (from the brief):

* module ``avenza.bank.flutterwave`` with ``FlutterwaveBank(settings, session_factory)``,
  using ``httpx.AsyncClient`` and a module-level ``POLL_INTERVAL_S``;
* ``verify_flutterwave_webhook(raw, headers, secret)`` and ``POST /hooks/flutterwave`` in ``avenza.main``;
* the ``FLW_*`` settings of §9 as ``Settings`` fields.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from avenza.bank.adapter import BankNotFound, BankTimeout, BankUnavailable
from avenza.bank.flutterwave_sim import (
    CLIENT_ID,
    CLIENT_SECRET,
    Simulator,
    SimTransport,
    create_sim_app,
)
from avenza.config import Settings
from avenza.models import AuditLog, Transfer
from avenza.security import ApprovalError
from avenza.state_machine import TransferState
from tests.conftest import make_customer

BASE = "http://flw.test"
ACCESS_31 = "send five thousand naira to access bank 0690000031"  # Ngozi Adaobi Eze (simulator)
WEBHOOK_SECRET = "flw-secret-hash"


def flw_settings(**changes) -> Settings:
    base = {
        "bank_mode": "flutterwave",
        "flw_env": "sandbox",
        "flw_base_url": BASE,
        "flw_token_url": f"{BASE}/oauth/token",
        "flw_client_id": CLIENT_ID,
        "flw_client_secret": CLIENT_SECRET,
        "flw_webhook_secret_hash": WEBHOOK_SECRET,
        "flw_settle_wait_s": 0.8,
        "flw_test_scenario": "",
        "flw_single_customer_demo": True,
        "flw_allowed_user_ids": "",
        # flw_replay_on_timeout is left at its shipped default (true).
    }
    base.update(changes)
    return Settings().for_test(**base)


@pytest.fixture()
def sim(monkeypatch):
    from avenza.bank import flutterwave as flw_module

    simulator = Simulator()
    sim_app = create_sim_app(simulator)
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = SimTransport(sim_app, simulator)
        return real(*args, **kwargs)

    monkeypatch.setattr("avenza.bank.flutterwave.httpx.AsyncClient", factory)
    monkeypatch.setattr(flw_module, "POLL_INTERVAL_S", 0.05)
    return simulator


@pytest.fixture()
def settings(sim):
    return flw_settings()


# -- helpers -----------------------------------------------------------------


def prompts_of(events):
    return [e for e in events if e.get("type") == "prompt.play"]


def states(events):
    return [e["state"] for e in events if e.get("type") == "state.changed"]


def payout_posts(sim):
    """Every payout POST that left Avenza, including ones the network then lost."""
    return [r for r in sim.sent if r["method"] == "POST" and r["path"] == "/direct-transfers"]


async def pay(services, text=ACCESS_31, customer=None):
    o = services["orchestrator"]
    c = customer or make_customer(services)
    readback = await o.process_text(c.ctx, text)
    await o.process_text(c.ctx, "yes")
    done = await o.handle_approval(c.ctx, None, dev=True)
    return c, readback, done


def only_transfer(services) -> Transfer:
    with services["session_factory"]() as db:
        rows = db.scalars(select(Transfer)).all()
    assert len(rows) == 1
    return rows[0]


def audit_events(services, name: str) -> list[AuditLog]:
    with services["session_factory"]() as db:
        return list(db.scalars(select(AuditLog).where(AuditLog.event == name)).all())


def provider_rows(services):
    from avenza.models import ProviderTransfer

    with services["session_factory"]() as db:
        return list(db.scalars(select(ProviderTransfer)).all())


def direct_kwargs(customer_ref: str, **changes) -> dict:
    kwargs = dict(
        idempotency_key="avz_" + "k" * 30,
        customer_ref=customer_ref,
        amount_kobo=300_000,
        bank_code="044",
        account_number="0690000032",
        recipient_name="Aisha Hauwa Bello",
        nonce="n",
    )
    kwargs.update(changes)
    return kwargs


async def settle_later(services, sim, seconds: float = 0.5):
    await asyncio.sleep(seconds)
    return await services["transfers"].reconcile(stale_after_s=0, resubmit_after_s=0)


# ---------------------------------------------------------------------------
# Wiring
# ---------------------------------------------------------------------------


def test_build_bank_picks_flutterwave(services, sim):
    from avenza.bank import FlutterwaveBank

    bank = services["bank"]
    assert isinstance(bank, FlutterwaveBank)
    assert bank.name == "flutterwave" and bank.simulated is False
    assert bank.allows_resend_on_not_found is False


@pytest.mark.parametrize("value", ["flutterwave", "flw", "FLW"])
def test_bank_mode_names(monkeypatch, value):
    from avenza.config import load_settings

    monkeypatch.setenv("BANK_MODE", value)
    monkeypatch.delenv("RECONCILE_INTERVAL_S", raising=False)
    settings = load_settings()
    assert settings.bank_mode == "flutterwave"
    assert settings.reconcile_interval_s == 10.0  # §7: Flutterwave asks clients not to poll too often


def test_reference_and_idempotency_header_rules(sim):
    from avenza.bank.flutterwave import FlutterwaveBank
    from avenza.bank.sandbox import XtradotBank

    key = "avz_3f2a-91c0_ab"
    assert FlutterwaveBank.reference_for(key) == XtradotBank.reference_for(key)
    header = FlutterwaveBank.idempotency_header(key)
    assert header == FlutterwaveBank.idempotency_header(key)  # deterministic
    assert header.isascii() and header.isalnum() and 12 <= len(header) <= 255
    assert header != FlutterwaveBank.idempotency_header(key + "x")


# ---------------------------------------------------------------------------
# Name enquiry
# ---------------------------------------------------------------------------


async def test_resolve_returns_display_cased_name_and_blacklist_is_not_found(services, sim):
    bank = services["bank"]
    info = await bank.name_enquiry("044", "0690000031")
    assert info.account_name == "Ngozi Adaobi Eze"
    assert info.bank_name == "Access Bank"
    body = next(r for r in sim.requests if r["path"] == "/banks/account-resolve")["json"]
    assert body == {"account": {"code": "044", "number": "0690000031"}, "currency": "NGN"}
    with pytest.raises(BankNotFound):
        await bank.name_enquiry("044", "0690000036")  # blacklisted in the sandbox
    with pytest.raises(BankNotFound):
        await bank.name_enquiry("044", "0690000099")


async def test_resolve_server_error_is_unavailable(services, sim):
    sim.fail_next("500", path="/banks/account-resolve")
    with pytest.raises(BankUnavailable):
        await services["bank"].name_enquiry("044", "0690000031")
    sim.fail_next("refuse", path="/banks/account-resolve")
    with pytest.raises(BankUnavailable):
        await services["bank"].name_enquiry("044", "0690000031")


async def test_token_is_cached_and_fetched_once_under_concurrency(services, sim):
    bank = services["bank"]
    await asyncio.gather(*(bank.name_enquiry("044", "0690000031") for _ in range(4)))
    await bank.name_enquiry("044", "0690000032")
    assert sim.token_requests == 1
    token_call = next(r for r in sim.requests if r["path"] == "/oauth/token")
    assert token_call["method"] == "POST"


async def test_expired_token_is_refreshed(services, sim):
    bank = services["bank"]
    await bank.name_enquiry("044", "0690000031")
    sim.advance(sim.token_ttl_s + 1)  # Flutterwave now refuses the cached token
    info = await bank.name_enquiry("044", "0690000032")
    assert info.account_name == "Aisha Hauwa Bello"
    assert sim.token_requests == 2


# ---------------------------------------------------------------------------
# Happy path and the request we send
# ---------------------------------------------------------------------------


async def test_happy_path_settles_and_speaks_the_fee_from_the_status_read(services, sim):
    _c, readback, done = await pay(services)
    assert "Ngozi Adaobi Eze" in prompts_of(readback)[-1]["text"]
    assert states(done) == [TransferState.SETTLED.value]
    # ₦10 + 7.5% VAT from GET /transfers/{id}; the create response has no fee.
    assert "The bank charge was ₦10.75." in prompts_of(done)[-1]["text"]
    assert sim.payout_count == 1 and len(payout_posts(sim)) == 1

    t = only_transfer(services)
    assert t.bank_reference.startswith("AVZ-")
    assert t.bank_status["provider_id"].startswith("trf_")
    assert t.bank_status["fee"] == 10.75 and t.bank_status["currency"] == "NGN"
    assert any(r["method"] == "GET" and r["path"] == f"/transfers/{t.bank_status['provider_id']}" for r in sim.requests)

    rows = provider_rows(services)
    assert len(rows) == 1
    assert rows[0].reference == t.bank_reference and rows[0].provider_id == t.bank_status["provider_id"]
    assert rows[0].idempotency_key == t.idempotency_key


async def test_payout_request_carries_the_documented_headers_and_body(services, sim):
    await pay(services)
    post = payout_posts(sim)[0]
    body, headers = post["json"], post["headers"]
    assert body["action"] == "instant" and body["type"] == "bank"
    assert body["reference"].startswith("AVZ-") and body["narration"]
    instruction = body["payment_instruction"]
    assert instruction["source_currency"] == instruction["destination_currency"] == "NGN"
    assert instruction["amount"] == {"applies_to": "destination_currency", "value": 5000.0}  # naira, not kobo
    assert instruction["recipient"] == {"bank": {"account_number": "0690000031", "code": "044"}}
    assert "callback_url" not in body
    key = headers["x-idempotency-key"]
    assert key.isalnum() and 12 <= len(key) <= 255
    assert headers["authorization"].startswith("Bearer simtok_")
    assert headers["x-trace-id"]
    assert "x-scenario-key" not in headers  # FLW_TEST_SCENARIO is empty
    trace_ids = [r["headers"].get("x-trace-id") for r in sim.requests if r["path"] != "/oauth/token"]
    assert len(set(trace_ids)) == len(trace_ids)  # fresh per call


async def test_callback_url_is_sent_when_configured(sim):
    from avenza.bank.flutterwave import FlutterwaveBank

    settings = flw_settings(flw_callback_url="https://avenza.example/hooks/flutterwave", flw_allowed_user_ids="cust-1")
    services = _services(settings)
    try:
        result = await services["bank"].create_transfer(**direct_kwargs("cust-1"))
        assert result.status == "SETTLED"
        assert payout_posts(sim)[0]["json"]["callback_url"] == "https://avenza.example/hooks/flutterwave"
        assert isinstance(services["bank"], FlutterwaveBank)
    finally:
        services["engine"].dispose()


def _services(settings):
    """A small service graph for tests that need settings other than the fixture's."""
    from avenza.audit import AuditService
    from avenza.bank import build_bank
    from avenza.db import init_db, make_engine, make_session_factory

    engine = make_engine(settings.database_url)
    init_db(engine)
    session_factory = make_session_factory(engine)
    return {
        "engine": engine,
        "session_factory": session_factory,
        "audit": AuditService(session_factory, engine.dialect.name),
        "bank": build_bank(settings, session_factory),
    }


async def test_receipt_and_amount_mismatch(services, sim):
    c, _r, done = await pay(services)
    t = only_transfer(services)
    receipt = await services["bank"].get_receipt(t.bank_reference)
    assert receipt["bank"] == "Flutterwave" and receipt["fee"] == 10.75
    assert receipt["amount_kobo"] == 500_000 and receipt["status"] == "SETTLED"
    # A status read for a different amount than we sent never counts as settled.
    payout = next(iter(sim.payouts.values()))
    payout.amount = 4_999.0
    status = await services["bank"].get_transfer_status(reference=t.bank_reference)
    assert status.status == "PENDING"


# ---------------------------------------------------------------------------
# Refusals before anything is sent
# ---------------------------------------------------------------------------


async def test_name_changed_between_readback_and_submit_pays_nobody(services, sim):
    c = make_customer(services)
    result = await services["bank"].create_transfer(
        **direct_kwargs(c.user_id, recipient_name="Someone Else")
    )
    assert result.status == "FAILED" and result.failure_reason == "recipient_changed"
    assert sim.payout_count == 0 and payout_posts(sim) == []


async def test_account_gone_at_submit_is_account_not_found(services, sim):
    c = make_customer(services)
    result = await services["bank"].create_transfer(
        **direct_kwargs(c.user_id, account_number="0690000036", recipient_name="X")
    )
    assert result.status == "FAILED" and result.failure_reason == "account_not_found"
    assert payout_posts(sim) == []


async def test_connection_refused_fails_and_says_money_has_not_moved(services, sim):
    sim.fail_next("refuse")
    _c, _r, done = await pay(services)
    assert states(done) == [TransferState.FAILED.value]
    assert "No money moved" in prompts_of(done)[-1]["text"]
    assert sim.payout_count == 0
    t = only_transfer(services)
    # The saved request is never replayed for a transfer that was refused.
    status = await services["bank"].get_transfer_status(reference=t.bank_reference, idempotency_key=t.idempotency_key)
    assert status.status == "NOT_FOUND"
    assert len(payout_posts(sim)) == 1 and sim.payout_count == 0  # only the refused attempt


async def test_insufficient_balance_is_a_definite_failure(services, sim):
    sim.wallet_kobo = 100_000  # ₦1,000 in the merchant wallet
    _c, _r, done = await pay(services)
    assert states(done) == [TransferState.FAILED.value]
    assert "not have enough money" in prompts_of(done)[-1]["text"]
    assert only_transfer(services).failure_reason == "insufficient_funds"
    assert sim.payout_count == 0


# ---------------------------------------------------------------------------
# 401 / 429 / 5xx on the payout
# ---------------------------------------------------------------------------


async def test_401_refreshes_the_token_once_and_resends_the_same_key(services, sim):
    _c, _r, done = await pay(services)  # warm: one token
    assert sim.token_requests == 1
    sim.fail_next("401")
    bank = services["bank"]
    result = await bank.create_transfer(**direct_kwargs(_c.user_id))
    assert result.status == "SETTLED"
    assert sim.token_requests == 2
    posts = payout_posts(sim)[1:]
    assert len(posts) == 2
    assert posts[0]["headers"]["x-idempotency-key"] == posts[1]["headers"]["x-idempotency-key"]
    assert posts[0]["json"] == posts[1]["json"]
    assert sim.payout_count == 2  # the first payment and this one, nothing doubled


async def test_second_401_is_not_sent(services, sim):
    sim.fail_next("401", times=2)
    _c, _r, done = await pay(services)
    assert states(done) == [TransferState.FAILED.value]
    assert "No money moved" in prompts_of(done)[-1]["text"]
    assert sim.payout_count == 0


async def test_429_retries_the_same_key_once(services, sim):
    sim.fail_next("429")
    _c, _r, done = await pay(services)
    assert states(done) == [TransferState.SETTLED.value]
    posts = payout_posts(sim)
    assert len(posts) == 2 and posts[0]["headers"]["x-idempotency-key"] == posts[1]["headers"]["x-idempotency-key"]
    assert sim.payout_count == 1


async def test_429_twice_is_bank_busy(services, sim):
    sim.fail_next("429", times=2)
    _c, _r, done = await pay(services)
    assert states(done) == [TransferState.FAILED.value]
    assert only_transfer(services).failure_reason == "bank_busy"
    assert sim.payout_count == 0


async def test_5xx_on_the_payout_is_an_unknown_outcome(services, sim):
    sim.fail_next("500")
    bank = services["bank"]
    c = make_customer(services)
    with pytest.raises(BankTimeout):
        await bank.create_transfer(**direct_kwargs(c.user_id))


# ---------------------------------------------------------------------------
# Lost replies: one identical replay by default; never resend when switched off
# ---------------------------------------------------------------------------


def test_replay_is_on_by_default_and_can_be_switched_off(monkeypatch):
    from avenza.config import load_settings

    assert Settings().flw_replay_on_timeout is True
    monkeypatch.setenv("BANK_MODE", "flutterwave")
    monkeypatch.delenv("FLW_REPLAY_ON_TIMEOUT", raising=False)
    assert load_settings().flw_replay_on_timeout is True
    monkeypatch.setenv("FLW_REPLAY_ON_TIMEOUT", "false")
    assert load_settings().flw_replay_on_timeout is False


@pytest.mark.parametrize("settings", [flw_settings(flw_replay_on_timeout=False)], ids=["replay_off"])
async def test_dropped_reply_is_never_resent_when_replay_is_off(services, sim):
    """FLW_REPLAY_ON_TIMEOUT=false: on a timeout, never resend."""
    assert services["settings"].flw_replay_on_timeout is False
    sim.fail_next("drop_after")
    _c, _r, done = await pay(services)
    assert states(done) == [TransferState.PENDING_UNKNOWN.value]
    assert "Do not send again" in prompts_of(done)[-1]["text"]
    assert sim.payout_count == 1
    for _ in range(3):
        await settle_later(services, sim, 0.1)
    t = only_transfer(services)
    assert services["transfers"].get(t.id).state == TransferState.PENDING_UNKNOWN.value
    assert len(payout_posts(sim)) == 1 and sim.payout_count == 1
    assert audit_events(services, "flw.needs_manual_check")
    row = provider_rows(services)[0]
    assert row.provider_id is None and row.request_json["reference"] == t.bank_reference


@pytest.mark.parametrize("settings", [flw_settings(flw_replay_on_timeout=False)], ids=["replay_off"])
async def test_lost_reply_is_never_given_up_as_failed_with_replay_off(services, sim):
    """Replay off, reply dropped after Flutterwave paid: past the reconciler's 15-minute
    give-up the transfer must not become FAILED ("no money moved" would be false)."""
    from datetime import timedelta

    from avenza.timeutil import utcnow

    assert services["settings"].flw_replay_on_timeout is False
    transfers = services["transfers"]
    sim.fail_next("drop_after")
    _c, _r, done = await pay(services)
    assert states(done) == [TransferState.PENDING_UNKNOWN.value]
    t = only_transfer(services)
    status = await services["bank"].get_transfer_status(reference=t.bank_reference, idempotency_key=t.idempotency_key)
    assert status.status == "PENDING"  # never NOT_FOUND for "sent, no reply"

    with services["session_factory"]() as db:
        row = db.get(Transfer, t.id)
        row.submitted_at = utcnow() - timedelta(seconds=1000)  # past give_up_after_s=900
        db.commit()
    for _ in range(2):
        await transfers.reconcile(stale_after_s=0, resubmit_after_s=60, give_up_after_s=900)
    final = transfers.get(t.id)
    assert final.state == TransferState.PENDING_UNKNOWN.value
    assert final.state != TransferState.FAILED.value and final.failure_reason is None
    assert sim.payout_count == 1 and len(payout_posts(sim)) == 1


@pytest.mark.parametrize("settings", [flw_settings(flw_replay_on_timeout=False)], ids=["replay_off"])
async def test_stale_sending_row_is_pending_not_not_found(services, sim):
    """A row left in SENDING (process died mid-POST) is unknown, never NOT_FOUND."""
    assert services["settings"].flw_replay_on_timeout is False
    from datetime import timedelta

    from avenza.bank.flutterwave import SENDING
    from avenza.models import ProviderTransfer
    from avenza.timeutil import utcnow

    bank = services["bank"]
    key = "avz_crashed_mid_post_0001"
    body = bank._transfer_body(bank.reference_for(key), 300_000, "044", "0690000032")
    with services["session_factory"]() as db:
        db.add(ProviderTransfer(reference=bank.reference_for(key), idempotency_key=key, request_json=body,
                                last_status=SENDING, updated_at=utcnow() - timedelta(minutes=30)))
        db.commit()
    status = await bank.get_transfer_status(idempotency_key=key)
    assert status.status == "PENDING"
    assert payout_posts(sim) == []  # replay is off: nothing sent


async def test_reply_dropped_after_processing_replays_and_gets_the_cached_reply(sim):
    settings = flw_settings()  # replay on: the shipped default
    assert settings.flw_replay_on_timeout is True
    services = _full_services(settings)
    try:
        sim.fail_next("drop_after")
        _c, _r, done = await pay(services)
        assert states(done) == [TransferState.PENDING_UNKNOWN.value]
        await settle_later(services, sim)
        t = only_transfer(services)
        assert services["transfers"].get(t.id).state == TransferState.SETTLED.value
        assert sim.payout_count == 1  # exactly one payout
        posts = payout_posts(sim)
        assert len(posts) == 2  # the original and one identical replay
        assert posts[0]["json"] == posts[1]["json"]
        assert posts[0]["headers"]["x-idempotency-key"] == posts[1]["headers"]["x-idempotency-key"]
        assert provider_rows(services)[0].provider_id.startswith("trf_")
    finally:
        services["engine"].dispose()


async def test_reply_dropped_before_processing_replay_creates_it_once(sim):
    settings = flw_settings()  # replay on: the shipped default
    assert settings.flw_replay_on_timeout is True
    services = _full_services(settings)
    try:
        sim.fail_next("drop_before")
        _c, _r, done = await pay(services)
        assert states(done) == [TransferState.PENDING_UNKNOWN.value]
        await settle_later(services, sim)
        t = only_transfer(services)
        assert services["transfers"].get(t.id).state == TransferState.SETTLED.value
        assert sim.payout_count == 1
        assert len(payout_posts(sim)) == 2
    finally:
        services["engine"].dispose()


async def test_replay_is_sent_at_most_once(sim):
    settings = flw_settings()  # replay on: the shipped default
    assert settings.flw_replay_on_timeout is True
    services = _full_services(settings)
    try:
        sim.fail_next("drop_before", times=2)  # the original and the replay both lost
        _c, _r, done = await pay(services)
        assert states(done) == [TransferState.PENDING_UNKNOWN.value]
        for _ in range(3):
            await settle_later(services, sim, 0.05)
        assert len(payout_posts(sim)) == 2 and sim.payout_count == 0
        t = only_transfer(services)
        assert services["transfers"].get(t.id).state == TransferState.PENDING_UNKNOWN.value
        assert audit_events(services, "flw.needs_manual_check")
    finally:
        services["engine"].dispose()


async def test_replay_is_sent_at_most_once_when_both_replies_are_lost_after_processing(sim):
    """Flutterwave paid, then both the reply and the replay's reply were lost: one payout,
    two POSTs, and later checks never send a third."""
    settings = flw_settings()  # replay on: the shipped default
    assert settings.flw_replay_on_timeout is True
    services = _full_services(settings)
    try:
        sim.fail_next("drop_after", times=2)
        _c, _r, done = await pay(services)
        assert states(done) == [TransferState.PENDING_UNKNOWN.value]
        for _ in range(3):
            await settle_later(services, sim, 0.05)
        assert len(payout_posts(sim)) == 2 and sim.payout_count == 1
        t = only_transfer(services)
        assert services["transfers"].get(t.id).state == TransferState.PENDING_UNKNOWN.value
        assert audit_events(services, "flw.needs_manual_check")
    finally:
        services["engine"].dispose()


async def test_reused_reference_with_expired_key_stays_pending_and_never_sends_a_new_reference(sim):
    settings = flw_settings(flw_allowed_user_ids="cust-1")  # replay on: the shipped default
    assert settings.flw_replay_on_timeout is True
    services = _full_services(settings)
    try:
        bank = services["bank"]
        sim.fail_next("drop_after")
        kwargs = direct_kwargs("cust-1")
        with pytest.raises(BankTimeout):
            await bank.create_transfer(**kwargs)
        sim.expire_idempotency_keys()
        status = await bank.get_transfer_status(idempotency_key=kwargs["idempotency_key"])
        assert status.status == "PENDING"
        again = await bank.get_transfer_status(idempotency_key=kwargs["idempotency_key"])
        assert again.status == "PENDING"
        posts = payout_posts(sim)
        assert len(posts) == 2  # original + one replay, never a third
        assert {p["json"]["reference"] for p in posts} == {bank.reference_for(kwargs["idempotency_key"])}
        assert sim.payout_count == 1
        assert audit_events(services, "flw.needs_manual_check")
    finally:
        services["engine"].dispose()


async def test_status_with_no_saved_row_is_not_found(services, sim):
    status = await services["bank"].get_transfer_status(idempotency_key="avz_never_sent_000000")
    assert status.status == "NOT_FOUND"
    assert sim.requests == [] or all(r["path"] != "/direct-transfers" for r in sim.requests)


def _full_services(settings):
    """The conftest ``services`` graph, for settings other than the module fixture's."""
    from avenza.audit import AuditService
    from avenza.bank import build_bank, seed_mock_bank
    from avenza.db import init_db, make_engine, make_session_factory
    from avenza.intent import IntentClassifier
    from avenza.orchestrator import TurnOrchestrator
    from avenza.prompts import PromptLibrary
    from avenza.providers import MockSTT, MockTTS
    from avenza.security import WebAuthnService
    from avenza.services import DeviceService, SessionService, TransferService

    engine = make_engine(settings.database_url)
    init_db(engine)
    session_factory = make_session_factory(engine)
    seed_mock_bank(session_factory)
    audit = AuditService(session_factory, engine.dialect.name)
    security = WebAuthnService(settings)
    prompts = PromptLibrary(settings.prompt_dir)
    bank = build_bank(settings, session_factory)
    devices = DeviceService(session_factory, audit, security, settings)
    sessions = SessionService(session_factory, audit, settings)
    transfers = TransferService(session_factory, audit, bank, security, prompts, settings)
    orchestrator = TurnOrchestrator(
        settings, prompts, MockSTT(), MockTTS(), IntentClassifier(settings), bank, transfers, sessions
    )
    return {
        "settings": settings,
        "engine": engine,
        "session_factory": session_factory,
        "audit": audit,
        "bank": bank,
        "devices": devices,
        "sessions": sessions,
        "transfers": transfers,
        "orchestrator": orchestrator,
    }


# ---------------------------------------------------------------------------
# Scenarios: failed, reversed
# ---------------------------------------------------------------------------


async def test_failed_scenario_fails(sim):
    services = _full_services(flw_settings(flw_test_scenario="failed"))
    try:
        _c, _r, done = await pay(services)
        assert states(done) == [TransferState.FAILED.value]
        assert "No money moved" in prompts_of(done)[-1]["text"]
        assert payout_posts(sim)[0]["headers"]["x-scenario-key"] == "scenario:failed"
        assert sim.payout_count == 1
    finally:
        services["engine"].dispose()


async def test_reversed_after_settling_is_reversed(sim):
    services = _full_services(flw_settings(flw_test_scenario="reversed"))
    try:
        o = services["orchestrator"]
        c, _r, done = await pay(services)
        assert states(done) == [TransferState.SETTLED.value]
        sim.advance(sim.reverse_s + 1)
        changed = await services["transfers"].reconcile(stale_after_s=0, reversal_watch_s=180)
        assert [x.state for x in changed] == [TransferState.REVERSED.value]
        events = await o.tick(c.ctx)
        assert "reversed by the bank" in prompts_of(events)[-1]["text"]
        assert sim.payout_count == 1 and len(payout_posts(sim)) == 1
    finally:
        services["engine"].dispose()


async def test_pending_then_settled_by_the_reconciler(services, sim):
    sim.settle_s = 3.0  # longer than FLW_SETTLE_WAIT_S
    _c, _r, done = await pay(services)
    assert states(done) == [TransferState.PENDING_UNKNOWN.value]
    sim.advance(5)
    await services["transfers"].reconcile(stale_after_s=0)
    t = only_transfer(services)
    assert services["transfers"].get(t.id).state == TransferState.SETTLED.value
    assert sim.payout_count == 1 and len(payout_posts(sim)) == 1


# ---------------------------------------------------------------------------
# Sandbox controls never reach live
# ---------------------------------------------------------------------------


async def test_scenario_key_is_never_sent_when_live(sim):
    services = _services(
        flw_settings(flw_env="live", flw_test_scenario="failed", flw_allowed_user_ids="cust-1")
    )
    try:
        result = await services["bank"].create_transfer(**direct_kwargs("cust-1"))
        assert result.status == "SETTLED"
        assert all("x-scenario-key" not in r["headers"] for r in sim.requests)
    finally:
        services["engine"].dispose()


def test_live_refuses_to_start_outside_production(sim):
    from avenza.main import create_app

    with pytest.raises(RuntimeError):
        create_app(flw_settings(flw_env="live"))  # env=test, dev approval on
    with pytest.raises(RuntimeError):
        create_app(flw_settings(flw_env="live", env="production", allow_dev_approval=True))
    create_app(flw_settings(flw_env="live", env="production", allow_dev_approval=False, dev_tools=False))


def test_default_base_urls():
    from avenza.bank.flutterwave import FlutterwaveBank

    sandbox = FlutterwaveBank(flw_settings(flw_base_url=""), None)
    live = FlutterwaveBank(flw_settings(flw_base_url="", flw_env="live"), None)
    assert sandbox.base_url == "https://developersandbox-api.flutterwave.com"
    assert live.base_url == "https://f4bexperience.flutterwave.com"


async def test_logs_never_carry_the_token_or_full_account_numbers(services, sim, caplog):
    caplog.set_level(logging.DEBUG)
    await pay(services)
    text = caplog.text
    token = next(iter(sim.tokens))
    assert token not in text and CLIENT_SECRET not in text
    assert "0690000031" not in text


# ---------------------------------------------------------------------------
# Single-customer demo (§8)
# ---------------------------------------------------------------------------


def test_second_user_cannot_enrol_in_single_customer_demo(services, sim):
    devices = services["devices"]
    devices.dev_register(display_name="First")
    with pytest.raises(ApprovalError):
        devices.dev_register(display_name="Second")
    with pytest.raises(ApprovalError):
        devices.begin_registration(display_name="Second")


def test_mock_and_sandbox_enrol_many_users():
    for mode in ("mock", "sandbox"):
        services = _full_services(Settings().for_test(bank_mode=mode))
        try:
            services["devices"].dev_register(display_name="A")
            services["devices"].dev_register(display_name="B")
        finally:
            services["engine"].dispose()


def test_allowed_user_list_lets_a_listed_user_add_a_device(sim):
    services = _full_services(flw_settings())
    try:
        first = services["devices"].dev_register(display_name="First")
        options = services["devices"].begin_registration(
            display_name="First", user_id=first["user_id"], device_token=first["device_token"]
        )
        assert options["user_id"] == first["user_id"]
    finally:
        services["engine"].dispose()


async def test_adapter_refuses_a_customer_not_on_the_allowed_list(services, sim):
    make_customer(services)  # the demo customer
    result = await services["bank"].create_transfer(**direct_kwargs("somebody-else"))
    assert result.status == "FAILED" and result.failure_reason == "not_permitted"
    assert sim.payout_count == 0 and payout_posts(sim) == []


async def test_allowed_ids_override_the_first_user(sim):
    services = _services(flw_settings(flw_allowed_user_ids="cust-1, cust-2"))
    try:
        assert (await services["bank"].create_transfer(**direct_kwargs("cust-2"))).status == "SETTLED"
        refused = await services["bank"].create_transfer(**direct_kwargs("cust-3", idempotency_key="avz_other_key_123"))
        assert refused.failure_reason == "not_permitted"
    finally:
        services["engine"].dispose()


def test_customer_ref_is_the_user_id_in_flutterwave_mode(services, sim):
    c = make_customer(services)
    assert services["transfers"].customer_ref_for(c.user_id) == c.user_id


async def test_history_is_avenzas_own_and_balance_is_demo_only(services, sim):
    from datetime import timedelta

    from avenza.timeutil import utcnow

    c, _r, _d = await pay(services)
    bank = services["bank"]
    assert await bank.list_transactions(c.user_id, utcnow() - timedelta(days=1), utcnow()) == []
    events = await services["orchestrator"].process_text(c.ctx, "show my transactions today")
    data = next(e for e in events if e["type"] == "history.data")
    assert len(data["transactions"]) == 1  # Avenza's own record
    balance = await bank.get_balance(c.user_id)
    assert balance["available_kobo"] == sim.wallet_kobo and balance["currency"] == "NGN"
    with pytest.raises(BankUnavailable):
        await bank.get_balance("somebody-else")


async def test_balance_is_unavailable_outside_demo_mode(sim):
    services = _full_services(flw_settings(flw_single_customer_demo=False))
    try:
        c = make_customer(services)
        with pytest.raises(BankUnavailable):
            await services["bank"].get_balance(c.user_id)
        events = await services["orchestrator"].process_text(c.ctx, "what is my balance")
        assert prompts_of(events)[-1]["id"] == "balance_unavailable"
    finally:
        services["engine"].dispose()


# ---------------------------------------------------------------------------
# Webhooks (§7)
# ---------------------------------------------------------------------------


def _v4(body: dict, secret: str = WEBHOOK_SECRET):
    raw = json.dumps(body).encode()
    sig = base64.b64encode(hmac.new(secret.encode(), raw, hashlib.sha256).digest()).decode()
    return raw, {"flutterwave-signature": sig, "content-type": "application/json"}


def _v3(body: dict, secret: str = WEBHOOK_SECRET):
    return json.dumps(body).encode(), {"verif-hash": secret, "content-type": "application/json"}


def test_webhook_signature_check():
    from avenza.main import verify_flutterwave_webhook

    raw = b'{"type":"transfer.disburse"}'
    good = base64.b64encode(hmac.new(b"s", raw, hashlib.sha256).digest()).decode()
    assert verify_flutterwave_webhook(raw, {"flutterwave-signature": good}, "s")
    assert not verify_flutterwave_webhook(raw + b" ", {"flutterwave-signature": good}, "s")
    assert not verify_flutterwave_webhook(raw, {"flutterwave-signature": good}, "other")
    assert verify_flutterwave_webhook(raw, {"verif-hash": "s"}, "s")
    assert not verify_flutterwave_webhook(raw, {"verif-hash": "x"}, "s")
    assert not verify_flutterwave_webhook(raw, {}, "s")


def test_webhook_route_verifies_dedupes_and_only_triggers_a_recheck(sim, monkeypatch):
    from avenza.main import create_app

    app = create_app(flw_settings())
    seen: list[str] = []

    async def fake_apply(reference):
        seen.append(reference)

    monkeypatch.setattr(app.state.transfers, "apply_bank_event", fake_apply)
    event = {"type": "transfer.disburse", "data": {"id": "trf_1", "reference": "AVZ-1", "status": "SUCCESSFUL"}}
    with TestClient(app) as client:
        raw, headers = _v4(event)
        assert client.post("/hooks/flutterwave", content=raw, headers=headers).json() == {"ok": True}
        dup = client.post("/hooks/flutterwave", content=raw, headers=headers)
        assert dup.status_code == 200 and dup.json().get("duplicate") is True
        v3 = {"event": "transfer.completed", "data": {"id": "trf_2", "reference": "AVZ-2", "status": "FAILED"}}
        raw3, headers3 = _v3(v3)
        assert client.post("/hooks/flutterwave", content=raw3, headers=headers3).json() == {"ok": True}
        bad_raw, bad_headers = _v4(event, secret="wrong")
        assert client.post("/hooks/flutterwave", content=bad_raw, headers=bad_headers).status_code == 401
        other = {"type": "charge.completed", "data": {"id": "chg_1", "reference": "AVZ-3", "status": "x"}}
        raw_o, headers_o = _v4(other)
        assert client.post("/hooks/flutterwave", content=raw_o, headers=headers_o).json() == {"ok": True}
    assert seen == ["AVZ-1", "AVZ-2"]
    with TestClient(create_app(flw_settings(flw_webhook_secret_hash=""))) as client:
        raw, headers = _v4(event)
        assert client.post("/hooks/flutterwave", content=raw, headers=headers).status_code == 503


async def test_webhook_changes_state_only_after_a_status_read(services, sim):
    sim.settle_s = 3.0
    transfers = services["transfers"]
    _c, _r, done = await pay(services)
    assert states(done) == [TransferState.PENDING_UNKNOWN.value]
    t = only_transfer(services)
    # The webhook says SUCCESSFUL, but Flutterwave's status read still says PENDING.
    await transfers.apply_bank_event(t.bank_reference)
    assert transfers.get(t.id).state == TransferState.PENDING_UNKNOWN.value
    sim.advance(5)
    await transfers.apply_bank_event(t.bank_reference)
    assert transfers.get(t.id).state == TransferState.SETTLED.value
    assert sim.payout_count == 1


# ---------------------------------------------------------------------------
# /config and /health
# ---------------------------------------------------------------------------


def test_config_and_health_in_flutterwave_sandbox(sim):
    from avenza.main import create_app

    with TestClient(create_app(flw_settings())) as client:
        cfg = client.get("/config").json()
        assert cfg["bank"]["mode"] == "flutterwave" and cfg["bank"]["test_mode"] is True
        assert cfg["bank"]["simulated"] is False
        numbers = {a["account_number"] for a in cfg["demo_accounts"]}
        assert numbers == {"0690000031", "0690000032", "0690000033", "0690000034"}
        assert {a["bank_code"] for a in cfg["demo_accounts"]} == {"044"}
        assert cfg["source_accounts"] == []
        health = client.get("/health").json()
        assert health["bank"]["mode"] == "flutterwave" and health["bank"]["test_mode"] is True
        before = len(sim.requests)
        assert client.get("/healthz").json() == {"ok": True}
        assert len(sim.requests) == before


# ---------------------------------------------------------------------------
# Provider table and migrations
# ---------------------------------------------------------------------------


def test_existing_database_gains_the_provider_transfers_table(tmp_path):
    from sqlalchemy import create_engine, inspect

    from avenza.db import init_db

    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE users (id VARCHAR(64) PRIMARY KEY, display_name VARCHAR(200))")
    init_db(engine)
    assert inspect(engine).has_table("provider_transfers")
    engine.dispose()


# ---------------------------------------------------------------------------
# The simulator itself follows the brief
# ---------------------------------------------------------------------------


def _token(client) -> dict:
    tok = client.post(
        "/oauth/token",
        data={"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET, "grant_type": "client_credentials"},
    ).json()
    return {"Authorization": f"Bearer {tok['access_token']}"}


def _payout_body(reference="AVZ-SIM1", value=1000.0):
    return {
        "action": "instant",
        "type": "bank",
        "reference": reference,
        "narration": "t",
        "payment_instruction": {
            "source_currency": "NGN",
            "destination_currency": "NGN",
            "amount": {"applies_to": "destination_currency", "value": value},
            "recipient": {"bank": {"account_number": "0690000031", "code": "044"}},
        },
    }


def test_simulator_token_idempotency_and_duplicate_reference():
    sim = Simulator()
    with TestClient(create_sim_app(sim)) as client:
        assert client.get("/banks?country=NG").status_code == 401  # no token
        auth = _token(client)
        assert any(b["code"] == "044" for b in client.get("/banks?country=NG", headers=auth).json()["data"])
        key = {**auth, "X-Idempotency-Key": "a" * 32}
        first = client.post("/direct-transfers", json=_payout_body(), headers=key)
        again = client.post("/direct-transfers", json=_payout_body(), headers=key)
        assert first.status_code == again.status_code == 201
        assert first.json()["data"]["status"] == "NEW" and "fee" not in first.json()["data"]
        assert again.headers["x-idempotency-cache-hit"] == "true"
        assert sim.payout_count == 1
        dup = client.post("/direct-transfers", json=_payout_body(), headers={**auth, "X-Idempotency-Key": "b" * 32})
        assert dup.status_code == 400
        assert dup.json()["error"]["type"] == "REFERENCE_ALREADY_EXISTS" and dup.json()["error"]["code"] == "201409"
        short = client.post("/direct-transfers", json=_payout_body("AVZ-2"), headers={**auth, "X-Idempotency-Key": "short"})
        assert short.status_code == 400
        trf = first.json()["data"]["id"]
        sim.advance(1)
        status = client.get(f"/transfers/{trf}", headers=auth).json()["data"]
        assert status["status"] == "SUCCESSFUL" and status["fee"] == {"currency": "NGN", "value": 10.75}


def test_simulator_scenarios_and_resolve():
    sim = Simulator()
    with TestClient(create_sim_app(sim)) as client:
        auth = _token(client)
        ok = client.post(
            "/banks/account-resolve",
            json={"account": {"code": "044", "number": "0690000034"}, "currency": "NGN"},
            headers=auth,
        )
        assert ok.json()["data"]["account_name"] == "FUNMILAYO ABIOLA OGUNLEYE"
        bad = client.post(
            "/banks/account-resolve",
            json={"account": {"code": "044", "number": "0690000036"}, "currency": "NGN"},
            headers=auth,
        )
        assert bad.status_code == 400
        ids = {}
        for n, scenario in enumerate(["failed", "reversed"]):
            resp = client.post(
                "/direct-transfers",
                json=_payout_body(f"AVZ-SC{n}"),
                headers={**auth, "X-Idempotency-Key": f"key{scenario}0000000", "X-Scenario-Key": f"scenario:{scenario}"},
            )
            ids[scenario] = resp.json()["data"]["id"]
        sim.advance(1)
        assert client.get(f"/transfers/{ids['failed']}", headers=auth).json()["data"]["status"] == "FAILED"
        assert client.get(f"/transfers/{ids['reversed']}", headers=auth).json()["data"]["status"] == "SUCCESSFUL"
        sim.advance(sim.reverse_s)
        assert client.get(f"/transfers/{ids['reversed']}", headers=auth).json()["data"]["status"] == "REVERSED"


async def test_simulator_transport_faults():
    sim = Simulator()
    transport = SimTransport(create_sim_app(sim), sim)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        tok = (
            await client.post(
                "/oauth/token",
                data={"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET, "grant_type": "client_credentials"},
            )
        ).json()["access_token"]
        headers = {"Authorization": f"Bearer {tok}", "X-Idempotency-Key": "c" * 20}
        sim.fail_next("refuse")
        with pytest.raises(httpx.ConnectError):
            await client.post("/direct-transfers", json=_payout_body(), headers=headers)
        sim.fail_next("drop_before")
        with pytest.raises(httpx.ReadTimeout):
            await client.post("/direct-transfers", json=_payout_body(), headers=headers)
        assert sim.payout_count == 0
        sim.fail_next("drop_after")
        with pytest.raises(httpx.ReadTimeout):
            await client.post("/direct-transfers", json=_payout_body(), headers=headers)
        assert sim.payout_count == 1
        replay = await client.post("/direct-transfers", json=_payout_body(), headers=headers)
        assert replay.headers["x-idempotency-cache-hit"] == "true" and sim.payout_count == 1
        sim.fail_next("401", method="GET", path="/banks")
        assert (await client.get("/banks", headers=headers)).status_code == 401
        sim.fail_next("429", method="GET", path="/banks")
        assert (await client.get("/banks", headers=headers)).status_code == 429
        assert (await client.get("/banks", headers=headers)).status_code == 200
