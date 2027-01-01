"""Entitlements config parser."""

from __future__ import annotations

from bursar.config.types import (
    EntitlementsConfig,
    _validate_map_keys,
)


def _validate_entitlements(entitlements: EntitlementsConfig) -> EntitlementsConfig:
    _validate_map_keys(entitlements.features, "entitlements.features")
    return entitlements
