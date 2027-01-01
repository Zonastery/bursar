"""Bursar CLI for database migrations and catalog management.

Built on :mod:`argparse` so flags, ``--help``, exit codes and type coercion are
handled by the stdlib rather than hand-rolled ``argv`` slicing.

Connection secrets are taken from role-specific environment variables, never
the command line.
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import sys
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID

from bursar.providers.types import ProviderEnvironment
from bursar.retry import BursarRetryOptions, retry_bursar_operation

if TYPE_CHECKING:
    from bursar.credits.store import CreditStore
    from bursar.credits.types import CatalogRevision

# ── Retry tuning ────────────────────────────────────────────────────────────
# Retry typed transient PostgreSQL failures, but never a mutation whose commit
# outcome is indeterminate.
_RETRY_INITIAL_DELAY = 1.0
_RETRY_MAX_DELAY = 8.0
_RETRIES = 5


# Extra name → top-level import names needed
_EXTRAS: dict[str, list[str]] = {
    "postgres": ["psycopg2"],
    "clickhouse": ["clickhouse_connect"],
}


def _require_extra(extra: str) -> None:
    """Exit (code 1) with an install hint if any import for *extra* is missing."""
    for mod in _EXTRAS.get(extra, []):
        try:
            __import__(mod)
        except ImportError:
            print(
                f"bursar[{extra}] extra required (missing: {mod}). pip install bursar[{extra}]",
                file=sys.stderr,
            )
            raise SystemExit(1) from None


def _is_safe_to_retry(exc: BaseException) -> bool:
    """Return whether a typed transient failure is safe to replay."""
    from bursar.errors import StoreError, is_retryable_bursar_error

    return is_retryable_bursar_error(exc) and not (isinstance(exc, StoreError) and exc.indeterminate)


def _retry_store_operation[T](op: Callable[[], T], *, what: str) -> T:
    """Run *op*, retrying only replay-safe transient PostgreSQL failures.

    A non-transient error (auth, validation, a write that already committed)
    is surfaced immediately so we never create a duplicate immutable catalog
    revision by blind-retrying a non-idempotent write.
    """
    try:
        return retry_bursar_operation(
            op,
            retry_options=BursarRetryOptions(
                max_attempts=_RETRIES,
                base_delay_seconds=_RETRY_INITIAL_DELAY,
                max_delay_seconds=_RETRY_MAX_DELAY,
                factor=2,
                jitter=False,
                should_retry=_is_safe_to_retry,
            ),
        )
    except Exception as exc:
        print(f"Failed to {what}: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


@contextmanager
def _store_from_env(
    *,
    tenant_id: str | None = None,
) -> Iterator[CreditStore]:
    """Yield and deterministically close a tenant-scoped CLI store."""
    _require_extra("postgres")
    database_url = _database_url_from_env("DATABASE_URL")
    provider_environment = _provider_environment_from_env()
    resolved_tenant_id = tenant_id or os.environ.get("BURSAR_TENANT_ID")
    if not resolved_tenant_id:
        print("BURSAR_TENANT_ID required", file=sys.stderr)
        raise SystemExit(1)
    from bursar.credits.postgres.store import PostgresStore

    store = PostgresStore(
        database_url=database_url,
        tenant_id=resolved_tenant_id,
        provider_environment=provider_environment,
    )
    try:
        yield store
    finally:
        store.close()


# ── File loading ─────────────────────────────────────────────────────────────


def _database_url_from_env(variable: str) -> str:
    """Return one explicit role-specific database URL or exit cleanly."""
    database_url = os.environ.get(variable, "").strip()
    if not database_url:
        print(f"{variable} is required", file=sys.stderr)
        raise SystemExit(1)
    return database_url


def _provider_environment_from_env() -> ProviderEnvironment:
    """Return the explicit financial namespace for database-backed commands."""
    value = os.environ.get("BURSAR_PROVIDER_ENVIRONMENT", "").strip()
    if value not in ("live", "test", "sandbox"):
        print(
            "BURSAR_PROVIDER_ENVIRONMENT must be one of: live, test, sandbox",
            file=sys.stderr,
        )
        raise SystemExit(1)
    return cast(ProviderEnvironment, value)


def _read_config_file(filepath: str) -> dict[str, Any]:
    """Read a JSON or YAML Bursar config, preserving typed parse errors."""
    from bursar.load_config_file import load_config_file, load_config_text

    if filepath == "-":
        # JSON is a YAML subset, so stdin uses one strict documented grammar.
        return load_config_text(sys.stdin.read(), is_yaml=True, source="<stdin>")
    return load_config_file(filepath)


def _load_config_file(filepath: str) -> dict[str, Any]:
    """Read a JSON or YAML Bursar config into a dict.

    All failure modes (missing file, directory, permission denied, parse error,
    empty/non-object payload) print a clean message to stderr and exit 1 — no
    tracebacks.
    """
    from bursar.errors import ConfigError

    try:
        return _read_config_file(filepath)
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from None


# ── Command handlers ─────────────────────────────────────────────────────────


def _cmd_migrate(_args: argparse.Namespace) -> None:
    _require_extra("postgres")
    database_url = _database_url_from_env("BURSAR_MIGRATION_DATABASE_URL")
    from bursar.credits.postgres.store import run_migrations
    from bursar.errors import StoreError

    try:
        run_migrations(database_url)
    except StoreError as exc:
        print(f"Migration failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    print("Migrations applied successfully.")


def _cmd_maintenance(args: argparse.Namespace) -> None:
    _require_extra("postgres")
    import psycopg2

    try:
        with (
            closing(psycopg2.connect(_database_url_from_env("BURSAR_OPERATOR_DATABASE_URL"))) as connection,
            connection,
            connection.cursor() as cursor,
        ):
            cursor.execute("SET LOCAL ROLE bursar_operator")
            cursor.execute("SELECT bursar.run_maintenance(%s)", (args.limit,))
            row = cursor.fetchone()
            if row is None:
                raise RuntimeError("maintenance returned no result")
            result = row[0]
    except psycopg2.Error as exc:
        print(f"Maintenance failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(json.dumps(result))
    if result["status"] == "partial":
        raise SystemExit(1)


def _provision_tenant(
    *,
    tenant_id: UUID | None,
    slug: str,
    display_name: str | None,
) -> UUID:
    _require_extra("postgres")
    database_url = _database_url_from_env("BURSAR_OPERATOR_DATABASE_URL")

    import psycopg2

    try:
        with (
            closing(psycopg2.connect(database_url)) as connection,
            connection,
            connection.cursor() as cursor,
        ):
            cursor.execute("SET LOCAL ROLE bursar_operator")
            cursor.execute(
                "SELECT bursar.create_tenant(%s::uuid, %s::text, %s::text, %s::text)",
                (
                    str(tenant_id) if tenant_id is not None else None,
                    slug,
                    display_name,
                    _provider_environment_from_env(),
                ),
            )
            row = cursor.fetchone()
            if row is None:
                print("Failed to create tenant: no result returned", file=sys.stderr)
                raise SystemExit(1)
            created_id = row[0]
    except psycopg2.Error as exc:
        print(f"Failed to create tenant: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    return UUID(str(created_id))


def _parse_tenant_id(raw_tenant_id: str | None) -> UUID:
    if raw_tenant_id is None:
        print("BURSAR_TENANT_ID or --id is required", file=sys.stderr)
        raise SystemExit(1)
    try:
        return UUID(raw_tenant_id)
    except ValueError:
        print("Tenant ID must be a UUID", file=sys.stderr)
        raise SystemExit(1) from None


def _cmd_tenant_create(args: argparse.Namespace) -> None:
    tenant_id = _parse_tenant_id(args.id) if args.id is not None else None
    created_id = _provision_tenant(
        tenant_id=tenant_id,
        slug=args.slug,
        display_name=args.display_name,
    )
    print(str(created_id))


def _cmd_tenant_status(args: argparse.Namespace) -> None:
    _require_extra("postgres")
    database_url = _database_url_from_env("BURSAR_OPERATOR_DATABASE_URL")

    try:
        tenant_id = UUID(args.id)
    except ValueError:
        print("Tenant ID must be a UUID", file=sys.stderr)
        raise SystemExit(1) from None

    import psycopg2

    try:
        with (
            closing(psycopg2.connect(database_url)) as connection,
            connection,
            connection.cursor() as cursor,
        ):
            cursor.execute("SET LOCAL ROLE bursar_operator")
            cursor.execute(
                "SELECT bursar.set_tenant_status(%s::uuid, %s::text)",
                (str(tenant_id), args.status),
            )
            row = cursor.fetchone()
            if row is None:
                print("Failed to update tenant: no result returned", file=sys.stderr)
                raise SystemExit(1)
            updated = row[0]
    except psycopg2.Error as exc:
        print(f"Failed to update tenant: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    if not updated:
        print("Tenant not found", file=sys.stderr)
        raise SystemExit(1)
    print(str(tenant_id))


def _cmd_config_init(args: argparse.Namespace) -> None:
    """Write the packaged starter once, without overwriting an existing file."""
    from importlib.resources import files
    from pathlib import Path

    try:
        starter = files("bursar").joinpath("starter.yaml").read_text(encoding="utf-8")
        with Path(args.path).open("x", encoding="utf-8") as destination:
            destination.write(starter)
    except OSError as exc:
        print(f"Could not create config: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(json.dumps({"path": args.path, "created": True}))


def _cmd_config_quote(args: argparse.Namespace) -> None:
    """Calculate a quote locally without database or provider access."""
    from bursar.config import ConfigError, load_config_from_dict
    from bursar.engine import PricingEngine
    from bursar.metrics import UsageMetrics

    def pairs(items: list[str], *, json_values: bool) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for item in items:
            key, separator, value = item.partition("=")
            if not separator or not key or key in result:
                raise ValueError(f"expected unique NAME=VALUE, got {item!r}")
            if json_values:
                try:
                    result[key] = json.loads(value)
                except json.JSONDecodeError:
                    result[key] = value
            else:
                result[key] = value
        return result

    try:
        config = load_config_from_dict(_read_config_file(args.file), args.environment)
        metrics = UsageMetrics(
            operation=args.operation,
            measures=pairs(args.measure, json_values=False),
            dimensions=pairs(args.dimension, json_values=True),
        )
        result = PricingEngine(config).calculate(metrics, rate_card=args.rate_card)
    except (ConfigError, ValueError, OSError) as exc:
        print(f"Quote failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(result.model_dump_json(indent=2))


def _cmd_config_validate(args: argparse.Namespace) -> None:
    from bursar.config import ConfigError, load_config_from_dict

    try:
        data = _read_config_file(args.file)
        environments: set[str] = set()
        if data.get("version") == 1:
            commerce = data.get("commerce", {})
            if isinstance(commerce, dict) and isinstance(commerce.get("offers", {}), dict):
                for offer in commerce.get("offers", {}).values():
                    if isinstance(offer, dict) and isinstance(offer.get("providers"), dict):
                        for reference in offer["providers"].values():
                            if isinstance(reference, dict):
                                for field in ("price_id", "product_id", "external_id"):
                                    if isinstance(reference.get(field), dict):
                                        environments.update(reference[field])
        if environments:
            for environment in sorted(environments, key=str):
                load_config_from_dict(data, environment)
        else:
            load_config_from_dict(data)
    except ConfigError as exc:
        if args.json:
            print(json.dumps({"valid": False, "errors": exc.errors()}, indent=2, default=str))
        else:
            print(f"Validation failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    if args.json:
        print(json.dumps({"valid": True, "errors": []}, indent=2))
    else:
        print("Bursar config is valid.")


def _validated_config(filepath: str) -> dict[str, Any]:
    from bursar.config import ConfigError, canonical_bursar_config_dict

    data = _load_config_file(filepath)
    try:
        return canonical_bursar_config_dict(data, _provider_environment_from_env())
    except ConfigError as exc:
        print(f"Validation failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from None


def _validated_rollout(
    entries: list[str] | None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if not entries:
        return None

    from bursar.config import ConfigError, load_config_from_dict, validate_catalog_rollout

    try:
        data: dict[str, Any] = {}
        for entry in entries:
            key, separator, strategy = entry.partition("=")
            if not separator or not key or not strategy or key in data:
                raise ConfigError(f"expected unique PLAN=STRATEGY, got {entry!r}")
            data[key] = strategy
        parsed_config = load_config_from_dict(config, _provider_environment_from_env()) if config is not None else None
        return validate_catalog_rollout(parsed_config, data)
    except ConfigError as exc:
        print(f"Rollout validation failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from None


def _set_config(
    data: dict[str, Any],
    *,
    tenant_id: str | None = None,
    label: str | None = None,
    rollout: dict[str, Any] | None = None,
) -> bool:
    with _store_from_env(tenant_id=tenant_id) as store:
        # Abort if identical to the currently active version to avoid pointless
        # version churn. First-time setup always proceeds.
        active = store.get_active_catalog()
        if active is not None and data == active.config:
            if rollout:
                _retry_store_operation(
                    lambda: store.activate_catalog_revision(active.version, rollout),
                    what="apply catalog rollout",
                )
                return True
            return False

        _retry_store_operation(
            lambda: store.publish_and_activate_catalog(data, label=label, rollout=rollout),
            what="publish catalog",
        )
        return True


def _cmd_config_set(args: argparse.Namespace) -> None:
    data = _validated_config(args.file)
    rollout = _validated_rollout(args.rollout, data)
    if not _set_config(
        data,
        label=args.label,
        rollout=rollout,
    ):
        print("No changes — config is identical to the active version.")
        return
    print("Bursar config set successfully.")


def _cmd_tenant_bootstrap(args: argparse.Namespace) -> None:
    # Validate before provisioning so malformed config cannot leave behind a
    # tenant that can never start. Provisioning and config publication are both
    # idempotent, so an operational failure can be retried safely.
    data = _validated_config(args.file)
    tenant_id = _parse_tenant_id(
        args.id or os.environ.get("BURSAR_TENANT_ID"),
    )
    # Resolve every runtime target before the operator mutation so a missing or
    # invalid config credential cannot leave a partially bootstrapped tenant.
    _database_url_from_env("DATABASE_URL")
    _provider_environment_from_env()
    created_id = _provision_tenant(
        tenant_id=tenant_id,
        slug=args.slug,
        display_name=args.display_name,
    )
    changed = _set_config(
        data,
        tenant_id=str(created_id),
        label=args.label,
    )
    outcome = "config applied" if changed else "config unchanged"
    print(f"Tenant {created_id} bootstrapped successfully ({outcome}).")


def _cmd_config_get(_args: argparse.Namespace) -> None:
    with _store_from_env() as store:
        result = _retry_store_operation(store.get_active_catalog, what="get active catalog")
    if result is None:
        print("No active Bursar config.", file=sys.stderr)
        raise SystemExit(1)
    print(json.dumps(result.model_dump(mode="json"), indent=2))


def _cmd_config_list(_args: argparse.Namespace) -> None:
    with _store_from_env() as store:
        rows = _retry_store_operation(store.get_catalog_history, what="list catalog revisions")
    if not rows:
        print("No Bursar configs found.", file=sys.stderr)
        raise SystemExit(1)
    for r in rows:
        marker = "*" if r.active else " "
        label = f"  {r.label}" if r.label else ""
        print(f"  {marker} v{r.version}  (id={r.id[:8]}...){label}  {r.created_at[:19]}")


def _cmd_config_activate(args: argparse.Namespace) -> None:
    rollout = _validated_rollout(args.rollout)
    with _store_from_env() as store:
        _retry_store_operation(
            lambda: store.activate_catalog_revision(args.version, rollout),
            what="activate catalog revision",
        )
    print(f"Catalog revision {args.version} activated.")


def _cmd_config_pin(args: argparse.Namespace) -> None:
    pinned = not args.unpin
    with _store_from_env() as store:
        changed = _retry_store_operation(
            lambda: store.set_plan_revision_pin(args.subject_id, pinned),
            what="update plan revision pin",
        )
    if not changed:
        print("No current plan assignment found.", file=sys.stderr)
        raise SystemExit(1)
    state = "pinned" if pinned else "unpinned"
    print(f"Plan revision {state} for {args.subject_id}.")


def _cmd_config_export(args: argparse.Namespace) -> None:
    from bursar.config import BursarConfig

    with _store_from_env() as store:
        result = _retry_store_operation(
            lambda: store.get_catalog_revision(args.version),
            what="fetch catalog revision",
        )
    if result is None:
        print(f"Version {args.version} not found.", file=sys.stderr)
        raise SystemExit(1)
    print(json.dumps(BursarConfig.model_validate(result.config).model_dump(mode="json"), indent=2))


def _write_config_diff(previous: dict[str, Any], proposed: dict[str, Any], *, fromfile: str, tofile: str) -> None:
    sys.stdout.writelines(
        difflib.unified_diff(
            json.dumps(previous, indent=2, sort_keys=True).splitlines(keepends=True),
            json.dumps(proposed, indent=2, sort_keys=True).splitlines(keepends=True),
            fromfile=fromfile,
            tofile=tofile,
        )
    )


def _cmd_config_diff(args: argparse.Namespace) -> None:
    from bursar.config import BursarConfig

    with _store_from_env() as store:

        def _fetch() -> tuple[CatalogRevision | None, CatalogRevision | None]:
            return store.get_catalog_revision(args.version_a), store.get_catalog_revision(args.version_b)

        a, b = _retry_store_operation(_fetch, what="fetch catalog revisions")
    if a is None:
        print(f"Version {args.version_a} not found.", file=sys.stderr)
        raise SystemExit(1)
    if b is None:
        print(f"Version {args.version_b} not found.", file=sys.stderr)
        raise SystemExit(1)

    _write_config_diff(
        BursarConfig.model_validate(a.config).model_dump(mode="json"),
        BursarConfig.model_validate(b.config).model_dump(mode="json"),
        fromfile=f"v{args.version_a}",
        tofile=f"v{args.version_b}",
    )


def _cmd_config_plan(args: argparse.Namespace) -> None:
    from bursar.config import BursarConfig

    data = _validated_config(args.file)
    rollout = _validated_rollout(args.rollout, data)
    with _store_from_env() as store:
        active = _retry_store_operation(store.get_active_catalog, what="get active catalog")
        rows = _retry_store_operation(lambda: store.preview_catalog_rollout(data, rollout), what="preview rollout")
    previous = BursarConfig.model_validate(active.config).model_dump(mode="json") if active else {}
    proposed = BursarConfig.model_validate(data).model_dump(mode="json")
    _write_config_diff(
        previous,
        proposed,
        fromfile=f"v{active.version}" if active else "active",
        tofile=args.file,
    )
    print("\nPLAN\tCHANGE\tACCOUNTS\tAFFECTED\tPINNED\tROLLOUT")
    for row in rows:
        print(f"{row.plan_key}\t{row.change}\t{row.accounts}\t{row.affected}\t{row.pinned}\t{row.rollout or '-'}")
        if row.change == "removed":
            print(f"  {row.plan_key}: accounts keep their terms until config move-plan.")


def _cmd_config_move_plan(args: argparse.Namespace) -> None:
    total = 0
    with _store_from_env() as store:
        while True:
            moved = _retry_store_operation(
                lambda: store.move_plan_accounts(args.from_plan, args.to_plan), what="move plan accounts"
            )
            total += moved
            if moved == 0:
                break
    print(f"Moved {total} accounts.")


def _cmd_config_schema(_args: argparse.Namespace) -> None:
    """Print the Bursar config JSON Schema for editors and validation."""
    from bursar.config.authoring import authoring_json_schema

    print(json.dumps(authoring_json_schema(), indent=2))


def _cmd_usage_cutover(args: argparse.Namespace) -> None:
    from datetime import datetime

    _require_extra("postgres")
    _require_extra("clickhouse")
    import importlib

    import psycopg2

    from bursar.storage.cutover import run_cutover

    tenant = args.tenant_id or os.environ.get("BURSAR_TENANT_ID")
    if not tenant:
        raise SystemExit("BURSAR_TENANT_ID or --tenant-id is required")
    try:
        cutoff = datetime.fromisoformat(args.cutoff)
        if cutoff.tzinfo is None:
            raise ValueError("cutoff must include a timezone")
        connection = psycopg2.connect(_database_url_from_env("BURSAR_OPERATOR_DATABASE_URL"))
        try:
            client = importlib.import_module("clickhouse_connect").get_client(
                host=os.environ.get("BURSAR_CLICKHOUSE_HOST", "localhost"),
                port=int(os.environ.get("BURSAR_CLICKHOUSE_PORT", "8123")),
                username=os.environ.get("BURSAR_CLICKHOUSE_USER", "default"),
                password=os.environ.get("BURSAR_CLICKHOUSE_PASSWORD", ""),
                database=os.environ.get("BURSAR_CLICKHOUSE_DATABASE", "default"),
                secure=os.environ.get("BURSAR_CLICKHOUSE_SECURE", "false").lower() == "true",
            )
            try:
                count = run_cutover(
                    connection, client, tenant, args.target, cutoff, args.table, _provider_environment_from_env()
                )
            finally:
                client.close()
        finally:
            connection.close()
    except Exception as exc:
        # Driver exceptions can include connection strings or credentials.
        safe_messages = (
            "another cutover driver is running for this tenant",
            "retained PostgreSQL usage payload is missing; restore it before cutover",
            "imported PostgreSQL usage payload is missing",
            "duplicate ClickHouse usage identity",
            "ClickHouse contains extra retained usage records; reconcile the target before retrying",
            "usage outbox claim was lost; retry cutover",
            "unsupported usage outbox payload version",
            "usage outbox event has no matching tenant charge",
        )
        message = str(exc)
        if message in safe_messages:
            detail = message
        elif message.startswith("usage verification failed for charge "):
            detail = "source and destination usage records differ"
        elif message.startswith("ClickHouse table "):
            detail = "ClickHouse projection table is missing or incompatible"
        elif (diagnostics := getattr(exc, "diag", None)) is not None:
            server_message = diagnostics.message_primary
            allowed = (
                "usage cutover has unverified records or pending required exports",
                "cutover cutoff is outside PostgreSQL usage retention",
                "cutover cutoff would truncate retained usage analytics",
                "usage cutover item differs from retained receipt",
                "billable usage receipt missing",
                "different usage cutover already in progress",
                "usage backend is already selected",
            )
            detail = server_message if server_message in allowed else type(exc).__name__
        else:
            detail = type(exc).__name__
        print(f"Usage cutover failed: {detail}. Tenant may remain paused; retry or abort.", file=sys.stderr)
        raise SystemExit(1) from None
    print(f"Usage cutover complete: {count} retained records verified.")


def _cmd_usage_cutover_abort(args: argparse.Namespace) -> None:
    _require_extra("postgres")
    import psycopg2

    tenant = args.tenant_id or os.environ.get("BURSAR_TENANT_ID")
    if not tenant:
        raise SystemExit("BURSAR_TENANT_ID or --tenant-id is required")
    try:
        tenant = str(UUID(tenant))
        with closing(psycopg2.connect(_database_url_from_env("BURSAR_OPERATOR_DATABASE_URL"))) as connection:
            connection.autocommit = True
            with connection.cursor() as cursor:
                cursor.execute("SET ROLE bursar_operator")
                cursor.execute(
                    "SELECT pg_try_advisory_lock(hashtextextended('bursar.usage.cutover.driver:' || %s, 0))",
                    (tenant,),
                )
                lock_result = cursor.fetchone()
                if lock_result is None or not lock_result[0]:
                    raise RuntimeError("another cutover driver is running")
                cursor.execute("SELECT bursar.abort_usage_backend_cutover(%s::uuid)", (tenant,))
    except Exception as exc:
        print(f"Usage cutover abort failed ({type(exc).__name__}).", file=sys.stderr)
        raise SystemExit(1) from None
    print("Usage cutover aborted; original routing remains selected.")


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level argument parser with subcommands."""
    parser = argparse.ArgumentParser(
        prog="bursar",
        description="Bursar SDK: database migrations and catalog management.",
    )
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    p_usage = sub.add_parser("usage-cutover", help="Copy and verify retained tenant usage before switching backend")
    p_usage.add_argument("target", choices=("postgres", "clickhouse"))
    p_usage.add_argument("--tenant-id", help="Tenant UUID (or BURSAR_TENANT_ID)")
    p_usage.add_argument("--cutoff", required=True, help="Oldest retained event timestamp (ISO 8601, with timezone)")
    p_usage.add_argument("--table", default="bursar_usage_events", help="Existing ClickHouse projection table")
    p_usage.set_defaults(func=_cmd_usage_cutover)

    p_usage_abort = sub.add_parser("usage-cutover-abort", help="Abort a paused tenant cutover")
    p_usage_abort.add_argument("--tenant-id", help="Tenant UUID (or BURSAR_TENANT_ID)")
    p_usage_abort.set_defaults(func=_cmd_usage_cutover_abort)

    # migrate
    p_migrate = sub.add_parser(
        "migrate",
        help="Run database migrations (bursar[postgres])",
        description=("Run bundled SQL migrations using BURSAR_MIGRATION_DATABASE_URL."),
    )
    p_migrate.set_defaults(func=_cmd_migrate)

    p_maintenance = sub.add_parser("maintenance", help="Run one operator maintenance pass")
    p_maintenance.add_argument("--limit", type=int, default=100, help="Tenant batch limit (1-1000)")
    p_maintenance.set_defaults(func=_cmd_maintenance)

    # tenant
    p_tenant = sub.add_parser(
        "tenant",
        help="Manage SaaS tenants",
        description="Provision and inspect Bursar tenants.",
    )
    tenant_sub = p_tenant.add_subparsers(
        dest="subcommand",
        metavar="<subcommand>",
    )
    p_tenant_create = tenant_sub.add_parser(
        "create",
        help="Provision an idempotent tenant",
    )
    p_tenant_create.add_argument("slug", help="Unique tenant slug")
    p_tenant_create.add_argument(
        "--id",
        default=None,
        help="Tenant UUID (generated when omitted)",
    )
    p_tenant_create.add_argument(
        "--display-name",
        default=None,
        help="Optional display name",
    )
    p_tenant_create.set_defaults(func=_cmd_tenant_create)
    p_tenant_bootstrap = tenant_sub.add_parser(
        "bootstrap",
        help="Provision a tenant and apply its initial config",
    )
    p_tenant_bootstrap.add_argument("slug", help="Unique tenant slug")
    p_tenant_bootstrap.add_argument(
        "file",
        help="JSON/YAML Bursar config file, or '-' for stdin",
    )
    p_tenant_bootstrap.add_argument(
        "--id",
        default=None,
        help="Tenant UUID (defaults to BURSAR_TENANT_ID)",
    )
    p_tenant_bootstrap.add_argument(
        "--display-name",
        default=None,
        help="Optional display name",
    )
    p_tenant_bootstrap.add_argument(
        "--label",
        default=None,
        help="Optional label/message for the initial config version",
    )
    p_tenant_bootstrap.set_defaults(func=_cmd_tenant_bootstrap)
    p_tenant_status = tenant_sub.add_parser(
        "status",
        help="Activate, suspend, or close a tenant",
    )
    p_tenant_status.add_argument("id", help="Tenant UUID")
    p_tenant_status.add_argument(
        "status",
        choices=["active", "suspended", "closed"],
    )
    p_tenant_status.set_defaults(func=_cmd_tenant_status)

    # config
    p_config = sub.add_parser(
        "config",
        help="Manage Bursar config",
        description="Manage immutable Bursar catalog versions.",
    )
    psub = p_config.add_subparsers(dest="subcommand", metavar="<subcommand>")

    p_init = psub.add_parser("init", help="Create a starter config without overwriting a file")
    p_init.add_argument("path", nargs="?", default="bursar.yaml", help="Output path (default: bursar.yaml)")
    p_init.set_defaults(func=_cmd_config_init)

    p_quote = psub.add_parser("quote", help="Calculate a local quote without a database")
    p_quote.add_argument("file", help="JSON/YAML Bursar config file, or '-' for stdin")
    p_quote.add_argument("--operation", required=True, help="Operation to price")
    p_quote.add_argument(
        "--measure", action="append", default=[], metavar="NAME=VALUE", help="Usage measure (repeatable)"
    )
    p_quote.add_argument(
        "--dimension",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="Dimension, with JSON values for numbers or booleans (repeatable)",
    )
    p_quote.add_argument("--rate-card", help="Rate card to use")
    p_quote.add_argument(
        "--environment", choices=["test", "live", "sandbox"], help="Provider environment for provider bindings"
    )
    p_quote.set_defaults(func=_cmd_config_quote)

    p_set = psub.add_parser("set", help="Apply config when it differs from the active version")
    p_set.add_argument("file", help="JSON/YAML Bursar config file, or '-' for stdin")
    p_set.add_argument("--label", default=None, help="Optional label/message for this version")
    p_set.add_argument(
        "--rollout",
        action="append",
        metavar="PLAN=STRATEGY",
        help="Per-plan rollout override (repeatable)",
    )
    p_set.set_defaults(func=_cmd_config_set)

    p_get = psub.add_parser("get", help="Show the active Bursar config as JSON")
    p_get.set_defaults(func=_cmd_config_get)

    p_list = psub.add_parser("list", help="List catalog revisions (* = active)")
    p_list.set_defaults(func=_cmd_config_list)

    p_activate = psub.add_parser("activate", help="Switch the active version")
    p_activate.add_argument("version", type=int, help="Version number to activate")
    p_activate.add_argument(
        "--rollout",
        action="append",
        metavar="PLAN=STRATEGY",
        help="Per-plan rollout override (repeatable)",
    )
    p_activate.set_defaults(func=_cmd_config_activate)

    p_pin = psub.add_parser(
        "pin",
        help="Pin or unpin one subject's current plan revision",
    )
    p_pin.add_argument("subject_id", help="Subject UUID")
    p_pin.add_argument(
        "--unpin",
        action="store_true",
        help="Remove the pin; re-activate the catalog explicitly to catch up",
    )
    p_pin.set_defaults(func=_cmd_config_pin)

    p_validate = psub.add_parser("validate", help="Validate a Bursar config without applying it")
    p_validate.add_argument("file", help="JSON/YAML Bursar config file, or '-' for stdin")
    p_validate.add_argument("--json", action="store_true", help="Emit native validator errors as JSON")
    p_validate.set_defaults(func=_cmd_config_validate)

    p_schema = psub.add_parser("schema", help="Print the Bursar config JSON Schema")
    p_schema.set_defaults(func=_cmd_config_schema)

    p_diff = psub.add_parser("diff", help="Unified diff between two versions")
    p_diff.add_argument("version_a", type=int, help="First version")
    p_diff.add_argument("version_b", type=int, help="Second version")
    p_diff.set_defaults(func=_cmd_config_diff)

    p_plan = psub.add_parser("plan", help="Preview a catalog change without applying it")
    p_plan.add_argument("file")
    p_plan.add_argument("--rollout", action="append", metavar="PLAN=STRATEGY")
    p_plan.set_defaults(func=_cmd_config_plan)

    p_move = psub.add_parser("move-plan", help="Move unpinned accounts between plan keys")
    p_move.add_argument("from_plan")
    p_move.add_argument("to_plan")
    p_move.set_defaults(func=_cmd_config_move_plan)

    p_export = psub.add_parser("export", help="Dump a version as JSON")
    p_export.add_argument("version", type=int, help="Version number to export")
    p_export.set_defaults(func=_cmd_config_export)

    p_config.set_defaults(_config_parser=p_config)
    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command is None:
        parser.print_help()
        raise SystemExit(1)

    # `config` with no subcommand: show its help and exit non-zero.
    if not hasattr(args, "func"):
        sub_parser = getattr(args, "_config_parser", parser)
        sub_parser.print_help(sys.stderr)
        raise SystemExit(1)

    args.func(args)


if __name__ == "__main__":
    main()
