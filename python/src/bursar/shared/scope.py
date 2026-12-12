"""Validate the tenant and provider environment of assembled SDK components."""

from __future__ import annotations

from uuid import UUID

from bursar.errors import ConfigError


def validate_scopes(*components: object) -> str | None:
    """Return the canonical tenant ID when one or more adapters declare a scope."""
    try:
        tenants = {
            str(UUID(str(value)))
            for component in components
            if (value := getattr(component, "tenant_id", None)) is not None
        }
    except ValueError as error:
        raise ConfigError("Bursar tenant IDs must be UUIDs") from error
    if len(tenants) > 1:
        raise ConfigError("Bursar tenant IDs must match")
    environments = {
        value for component in components if (value := getattr(component, "provider_environment", None)) is not None
    }
    if len(environments) > 1:
        raise ConfigError("Bursar provider environments must match")
    return next(iter(tenants), None)
