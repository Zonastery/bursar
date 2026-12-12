"""Protect the shared Python, TypeScript and Go application contract."""

from __future__ import annotations

import json
from pathlib import Path

from bursar import Bursar
from bursar.accounts import AccountService
from bursar.billing.billing_service import BillingService
from bursar.commerce.service import CommerceService
from bursar.credits.catalog import CatalogService
from bursar.credits.service import CreditsService
from bursar.storage.runtime import BursarRuntime

CONTRACT = json.loads((Path(__file__).parents[2] / "common" / "facade-contract.json").read_text())

SURFACES = {
    "bursar": Bursar,
    "catalog": CatalogService,
    "accounts": AccountService,
    "credits": CreditsService,
    "billing": BillingService,
    "commerce": CommerceService,
    "runtime": BursarRuntime,
}


def test_python_exposes_every_mirrored_facade_operation() -> None:
    assert CONTRACT.keys() == SURFACES.keys()
    for surface, operations in CONTRACT.items():
        assert operations and len(operations) == len(set(operations))
        for name in operations:
            member = getattr(SURFACES[surface], name, None)
            assert callable(member) or isinstance(member, property), f"Python {surface} is missing {name}"
