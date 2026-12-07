from __future__ import annotations

from sqlalchemy.orm import sessionmaker

from ..config import Settings
from .adapter import (
    AccountInfo,
    BankAdapter,
    BankAccountRestricted,
    BankError,
    BankNotFound,
    BankNotSent,
    BankResult,
    BankTimeout,
    BankUnavailable,
)
from .flutterwave import FlutterwaveBank
from .mock import BANK_NAMES, BANK_MODES, DEMO_ACCOUNTS, MockBank, seed_mock_bank
from .sandbox import SandboxBank, XtradotBank


def build_bank(settings: Settings, session_factory: sessionmaker, audit=None) -> BankAdapter:
    if settings.bank_mode == "sandbox":
        return SandboxBank(settings)
    if settings.bank_mode == "flutterwave":
        return FlutterwaveBank(settings, session_factory, audit=audit)
    return MockBank(session_factory)


__all__ = [
    "AccountInfo",
    "BankAdapter",
    "BankAccountRestricted",
    "BankError",
    "BankNotFound",
    "BankNotSent",
    "BankResult",
    "BankTimeout",
    "BankUnavailable",
    "FlutterwaveBank",
    "MockBank",
    "SandboxBank",
    "XtradotBank",
    "BANK_NAMES",
    "BANK_MODES",
    "DEMO_ACCOUNTS",
    "build_bank",
    "seed_mock_bank",
]
