"""Shared helpers for the bursar notebook series.

Every notebook in this series tells one chapter of the same story: you are
building an AI application and integrating Bursar to meter
usage, sell credits, and bill your users.

Helpers here:

- ``start_postgres_store`` / ``cleanup`` — spin up a throwaway Postgres
  container with the bursar schema migrated and one tenant provisioned.
- ``base_config`` — illustrative expanded authoring used across the series
  (models, rate cards, plans, offers). It omits some canonical defaults.
- ``publish_config`` — validate + publish + activate a config on a store.
- ``USER_*`` — the recurring demo users of the story.
"""

import atexit
import copy
import os
import subprocess
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from bursar import Bursar

# --------------------------------------------------------------------------
# The cast.  Every notebook refers to the same users so the story is coherent.
# --------------------------------------------------------------------------
USER_ADA = "11111111-1111-4111-8111-111111111111"  # individual Pro subscriber
USER_ALEX = "22222222-2222-4222-8222-222222222222"
USER_JAMAL = "33333333-3333-4333-8333-333333333333"


# --------------------------------------------------------------------------
# The shared authoring example. One versioned document drives pricing,
# credits, plans, entitlements, admission, and commerce for the whole SaaS.
# --------------------------------------------------------------------------
def base_config() -> dict:
    """Return a fresh copy of the illustrative expanded authoring example.

    Notebooks that need a variation (e.g. adding a quota or an offer) mutate
    the copy instead of rebuilding the whole document.
    """
    return copy.deepcopy(_BASE_CONFIG)


_BASE_CONFIG = {
    "version": 1,
    "catalog": {"default_plan": "free"},
    "pricing": {
        "operations": {
            "completion": {
                "measures": {
                    "input_tokens": {"unit": "token"},
                    "output_tokens": {"unit": "token"},
                    "cache_read_tokens": {"unit": "token", "default": "0"},
                },
                "dimensions": {"model": {"type": "string"}},
            },
            "execution": {
                "measures": {
                    "jobs": {"unit": "job"},
                    "compute_seconds": {"unit": "second", "default": "0"},
                },
                "dimensions": {"model": {"type": "string"}},
            },
        },
        "rate_cards": {
            "standard": {
                "operations": {
                    "completion": {
                        "rules": [
                            {
                                "when": {
                                    "model": {
                                        "op": "in",
                                        "values": ["gpt-4o", "gpt-4o-mini"],
                                    }
                                },
                                "charge": {
                                    "type": "sum",
                                    "components": [
                                        {
                                            "type": "per_unit",
                                            "measure": "input_tokens",
                                            "rate": "0.0025",
                                            "unit_size": "1000000",
                                        },
                                        {
                                            "type": "per_unit",
                                            "measure": "output_tokens",
                                            "rate": "0.0100",
                                            "unit_size": "1000000",
                                        },
                                        {
                                            "type": "per_unit",
                                            "measure": "cache_read_tokens",
                                            "rate": "0.00125",
                                            "unit_size": "1000000",
                                        },
                                    ],
                                },
                            }
                        ],
                        "charge": {
                            "type": "expression",
                            "formula": "input_tokens * 0.005 + output_tokens * 0.015",
                        },
                    },
                    "execution": {
                        "rules": [
                            {
                                "when": {"model": {"op": "eq", "value": "gpt-4o"}},
                                "charge": {
                                    "type": "per_unit",
                                    "measure": "jobs",
                                    "rate": "0.04",
                                },
                            }
                        ],
                    },
                }
            }
        },
    },
    "credits": {
        "buckets": {
            "promotional": {"priority": 1},
            "purchased": {"priority": 10},
        },
        "default_bucket": "purchased",
    },
    "entitlements": {
        "features": {
            "voice_mode": {"type": "boolean", "default": False},
            "max_context": {
                "type": "integer",
                "default": 128000,
                "minimum": 8000,
                "maximum": 200000,
            },
        }
    },
    "plans": {
        "free": {
            "display_name": "Free",
            "rank": 0,
            "rate_card": "standard",
            "allowed_operations": ["completion"],
            "credit_allowance": {
                "amount": "10000",
                "priority": 5,
                "window": {"type": "calendar", "unit": "month", "count": 1},
            },
        },
        "pro": {
            "display_name": "Pro",
            "rank": 1,
            "rate_card": "standard",
            "allowed_operations": ["completion", "execution"],
            "features": {"voice_mode": True, "max_context": 200000},
            "quotas": {
                "daily_tokens": {
                    "operation": "completion",
                    "measure": "output_tokens",
                    "limit": "500000",
                    "window": {"type": "calendar", "unit": "day", "count": 1},
                    "enforcement": "block",
                    "emit_at_percent": [80, 100],
                }
            },
            "concurrency": {"max_in_flight": 4},
        },
    },
    "commerce": {
        "providers": {"stripe": {"type": "stripe"}},
        "offers": {
            "pro_monthly": {
                "type": "subscription",
                "display_name": "Pro Monthly",
                "description": "Pro plan with a 50,000-credit monthly grant",
                "price": {
                    "amount_minor": 2000,
                    "currency": "USD",
                    "tax_behavior": "unspecified",
                },
                "providers": {
                    "stripe": {"type": "stripe_price", "price_id": "price_pro_monthly"}
                },
                "plan": "pro",
                "billing_interval": {"unit": "month", "count": 1},
                "cycle_grant": {
                    "amount": "50000",
                    "bucket": "purchased",
                    "renewal": "replace_previous",
                },
            },
            "credits_10k": {
                "type": "topup",
                "display_name": "10,000 Credits",
                "description": "Prepaid credit pack",
                "price": {
                    "amount_minor": 500,
                    "currency": "USD",
                    "tax_behavior": "unspecified",
                },
                "providers": {
                    "stripe": {"type": "stripe_price", "price_id": "price_credits_10k"}
                },
                "credits_per_unit": "10000",
                "quantity": {"minimum": 1, "maximum": 10, "default": 1},
                "bucket": "purchased",
            },
        },
        "auto_recharge": {
            "eligible_topups": ["credits_10k"],
            "balance_below": {"minimum": "1000", "maximum": "5000", "default": "2000"},
            "quantity": {"minimum": 1, "maximum": 10, "default": 1},
            "limits": {
                "max_purchases": 5,
                "window": {"type": "calendar", "unit": "day", "count": 1},
                "cooldown": {"unit": "hour", "count": 1},
                "max_consecutive_failures": 3,
            },
        },
    },
}


def publish_config(store, config: dict, label: str = "notebooks") -> "Bursar":
    """Validate, publish, and activate ``config`` on ``store``'s tenant.

    Returns a ready-to-use ``Bursar`` facade bound to the same store.
    """
    from bursar import Bursar

    bursar = Bursar(credit_store=store)
    bursar.catalog.publish_and_activate(config, label=label)
    return bursar


# --------------------------------------------------------------------------
# Throwaway Postgres container (schema + tenant + store).
# --------------------------------------------------------------------------
def start_postgres_store() -> tuple:
    """Start an isolated Docker Postgres with the required Bursar extensions.

    Build the repository test image first: ``docker build -t bursar/postgres-test:17.12-pg-jsonschema-0.3.4 tests/postgres``.
    Returns ``(store, container_id)``; call ``cleanup(container_id)`` when done.
    """
    import psycopg2
    from bursar.credits.postgres.store import PostgresStore, run_migrations

    image = os.environ.get(
        "BURSAR_TEST_PG_IMAGE", "bursar/postgres-test:17.12-pg-jsonschema-0.3.4"
    )
    container = subprocess.check_output(
        [
            "docker",
            "run",
            "--rm",
            "-d",
            "-e",
            "POSTGRES_PASSWORD=notebook",
            "-p",
            "127.0.0.1::5432",
            image,
        ],
        text=True,
    ).strip()
    atexit.register(cleanup, container)
    try:
        port = (
            subprocess.check_output(
                ["docker", "port", container, "5432/tcp"], text=True
            )
            .strip()
            .rsplit(":", 1)[1]
        )
        dsn = f"host=127.0.0.1 port={port} dbname=postgres user=postgres password=notebook"
        for attempt in range(100):
            try:
                with psycopg2.connect(dsn):
                    break
            except psycopg2.OperationalError:
                if attempt == 99:
                    raise
                time.sleep(0.2)
        run_migrations(dsn)
        tenant_id = os.environ.get(
            "BURSAR_TENANT_ID", "00000000-0000-0000-0000-000000000001"
        )
        with psycopg2.connect(dsn) as connection, connection.cursor() as cursor:
            cursor.execute(
                "CREATE ROLE bursar_notebook_app LOGIN PASSWORD 'notebook' NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS"
            )
            cursor.execute(
                "GRANT bursar_client TO bursar_notebook_app WITH INHERIT FALSE, SET TRUE"
            )
            cursor.execute("SET LOCAL ROLE bursar_operator")
            cursor.execute(
                "SELECT bursar.create_tenant(%s, %s, %s, 'test')",
                (tenant_id, "notebook-demo", "Notebook demo"),
            )
        runtime_dsn = f"host=127.0.0.1 port={port} dbname=postgres user=bursar_notebook_app password=notebook"
        return PostgresStore(
            runtime_dsn, tenant_id=tenant_id, provider_environment="test"
        ), container
    except BaseException:
        cleanup(container)
        raise


def cleanup(container: str) -> None:
    """Stop only the disposable container created by this notebook."""
    if container:
        subprocess.run(["docker", "stop", container], capture_output=True, check=False)
