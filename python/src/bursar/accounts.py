"""Financial lifecycle for application accounts."""

from __future__ import annotations

from pydantic import BaseModel

from bursar.credits.store import CreditStore
from bursar.credits.types import CreditMetadata, GrantProgramAwardResult
from bursar.errors import ConfigError
from bursar.retry import retry_bursar_operation


class AccountService:
    """Generic financial lifecycle operations for SaaS accounts."""

    def __init__(self, store: CreditStore) -> None:
        self._store = store

    def on_account_created(
        self,
        account_id: str,
        event_key: str,
        *,
        region: str | None = None,
        metadata: CreditMetadata | None = None,
    ) -> AccountCreatedResult:
        if not account_id.strip():
            raise ConfigError("account_id must not be empty")
        if not event_key.strip():
            raise ConfigError("event_key must not be empty")
        plan_key, plan_assigned, grants = retry_bursar_operation(
            self._store.provision_subject_account, account_id, event_key, region, metadata
        )
        return AccountCreatedResult(
            account_id=account_id,
            plan_key=plan_key,
            plan_assigned=plan_assigned,
            grants=grants,
        )


class AccountCreatedResult(BaseModel):
    """Result of applying the account-created lifecycle exactly once."""

    account_id: str
    plan_key: str
    plan_assigned: bool
    grants: list[GrantProgramAwardResult]
