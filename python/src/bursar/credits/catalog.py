"""Persisted catalog operations and the pricing snapshots used for charges."""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Mapping
from datetime import datetime

from bursar.catalog import PublicCatalog, project_public_catalog
from bursar.config import (
    BursarConfigData,
    ParsedBursarConfig,
    PlanRolloutStrategy,
    canonical_bursar_config_dict,
    load_config_from_dict,
)
from bursar.credits.store import CreditStore
from bursar.credits.types import CatalogRevision, CatalogRevisionSummary, CatalogRolloutPreview
from bursar.engine import PricingEngine
from bursar.errors import CatalogNotLoadedError


class CatalogService:
    """Keep each pricing engine paired with its persisted revision."""

    def __init__(
        self,
        store: CreditStore,
        *,
        cache_ttl_ms: int = 300_000,
        engine: PricingEngine | None = None,
    ) -> None:
        self._store = store
        self._environment: str | None = getattr(store, "provider_environment", None)
        self._providers: set[str] | None = None
        self._cache_ttl = cache_ttl_ms / 1_000
        self._lock = threading.RLock()
        self._active: tuple[PricingEngine, int | None] | None = (engine, None) if engine is not None else None
        self._expires_at = self._expiry() if engine is not None else 0.0
        self._versions: OrderedDict[int, PricingEngine] = OrderedDict()
        self._versions_lock = threading.Lock()

    def _configure_storefront(self, environment: str, providers: set[str]) -> None:
        self._environment = environment
        self._providers = providers

    def get_active(self) -> CatalogRevision | None:
        """Fetch the active revision without changing the pricing cache."""
        return self._store.get_active_catalog()

    def get_revision(self, version: int) -> CatalogRevision | None:
        """Fetch a specific persisted revision, including an inactive draft."""
        return self._store.get_catalog_revision(version)

    def get_history(self) -> list[CatalogRevisionSummary]:
        """List recent revisions, newest first."""
        return self._store.get_catalog_history()

    def get_config(self) -> ParsedBursarConfig:
        """Parse the current persisted configuration for this environment."""
        active = self.get_active()
        if active is None:
            raise CatalogNotLoadedError("No active Bursar catalog is available")
        return load_config_from_dict(active.config, self._environment)

    def public_view(self, *, region: str | None = None, at: datetime | None = None) -> PublicCatalog:
        """Return offers available to the storefront at the requested place and time."""
        return project_public_catalog(
            self.get_config(),
            region=region,
            at=at,
            available_only=True,
            provider_environment=self._environment,
            providers=self._providers,
        )

    @property
    def is_loaded(self) -> bool:
        """Whether this process has an active pricing engine."""
        return self._active is not None

    def has_operation(self, operation: str) -> bool:
        """Check the cached active pricing snapshot, loading it if necessary."""
        engine, _ = self._snapshot()
        pricing = engine.pricing_schema.get("pricing")
        return pricing is not None and operation in pricing.get("operations", {})

    def _expiry(self) -> float:
        return time.monotonic() + self._cache_ttl if self._cache_ttl else float("inf")

    def _remember(self, version: int, engine: PricingEngine) -> None:
        self._versions[version] = engine
        self._versions.move_to_end(version)
        if len(self._versions) > 128:
            self._versions.popitem(last=False)

    def _engine_for_version(self, version: int) -> PricingEngine:
        """Reuse an immutable historical revision for pinned plans and leases."""
        with self._versions_lock:
            cached = self._versions.get(version)
            if cached is not None:
                self._versions.move_to_end(version)
                return cached
            revision = self.get_revision(version)
            if revision is None:
                raise CatalogNotLoadedError(f"Catalog revision {version} is unavailable for the pinned plan")
            engine = PricingEngine.from_dict(revision.config, self._environment)
            self._remember(version, engine)
            return engine

    def load(self) -> None:
        """Reload pricing from the active persisted revision."""
        with self._lock:
            active = self.get_active()
            if active is None:
                raise CatalogNotLoadedError("No active catalog revision is available")
            engine = PricingEngine.from_dict(active.config, self._environment)
            with self._versions_lock:
                self._remember(active.version, engine)
            self._active = (engine, active.version)
            self._expires_at = self._expiry()

    def refresh(self) -> None:
        """Load only when missing, expired or invalidated. A zero TTL disables expiry."""
        if time.monotonic() < self._expires_at:
            return
        with self._lock:
            if time.monotonic() >= self._expires_at:
                self.load()

    def invalidate(self) -> None:
        """Force the next refresh to reload the active revision."""
        with self._lock:
            self._active = None
            self._expires_at = 0.0

    def _snapshot(self) -> tuple[PricingEngine, int | None]:
        with self._lock:
            self.refresh()
            if self._active is None:
                raise CatalogNotLoadedError("Catalog is not loaded")
            return self._active

    def publish_draft(self, config: BursarConfigData, label: str | None = None) -> str:
        """Persist an inactive draft without changing local pricing."""
        return self._store.publish_catalog_draft(canonical_bursar_config_dict(config, self._environment), label)

    def preview_catalog_rollout(
        self, config: BursarConfigData, rollout: Mapping[str, PlanRolloutStrategy] | None = None
    ) -> list[CatalogRolloutPreview]:
        return self._store.preview_catalog_rollout(canonical_bursar_config_dict(config, self._environment), rollout)

    def activate(self, version: int, rollout: Mapping[str, PlanRolloutStrategy] | None = None) -> str:
        """Activate a draft. The next quote loads the committed revision."""
        with self._lock:
            revision_id = self._store.activate_catalog_revision(version, rollout)
            self.invalidate()
            return revision_id

    def publish_and_activate(
        self,
        config: BursarConfigData,
        label: str | None = None,
        rollout: Mapping[str, PlanRolloutStrategy] | None = None,
    ) -> str:
        """Publish atomically and return the durable ID without a follow-up read."""
        canonical = canonical_bursar_config_dict(config, self._environment)
        with self._lock:
            revision_id = self._store.publish_and_activate_catalog(canonical, label, rollout)
            self.invalidate()
            return revision_id

    def set_revision_pin(self, user_id: str, pinned: bool) -> bool:
        """Pin or unpin a current assignment from automatic catalog rollout."""
        return self._store.set_plan_revision_pin(user_id, pinned)
