import json
from copy import deepcopy
from pathlib import Path

import jsonschema
import psycopg2
import pytest
import yaml
from psycopg2.extras import Json

from bursar.config import canonical_bursar_config_dict
from bursar.config.authoring import _SHORT_FORMS, _expand, _shortforms, authoring_json_schema
from bursar.config.types import canonical_json_schema
from tests.conftest import TEST_TENANT_ID

FIXTURES = Path(__file__).resolve().parents[2] / "common" / "testdata"


def test_shorthand_fixture_round_trip_and_schema() -> None:
    raw = yaml.safe_load((FIXTURES / "shorthand.yaml").read_text())
    canonical = json.loads((FIXTURES / "shorthand.canonical.json").read_text())
    assert canonical_bursar_config_dict(raw) == canonical
    assert canonical_bursar_config_dict(canonical) == canonical
    jsonschema.validate(raw, authoring_json_schema())
    jsonschema.validate(canonical, authoring_json_schema())
    jsonschema.validate(canonical, canonical_json_schema())


def test_authoring_schema_rejects_misspelled_operation_keys() -> None:
    raw = yaml.safe_load((FIXTURES / "shorthand.yaml").read_text())
    raw["pricing"]["operations"]["report"]["chagre"] = 1
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(raw, authoring_json_schema())


def test_canonical_schema_requires_defaults() -> None:
    raw = {"version": 1}
    jsonschema.validate(raw, authoring_json_schema())
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(raw, canonical_json_schema())
    raw = {"version": 1, "catalog": {"default_plan": "p"}, "plans": {"p": {"display_name": "P"}}}
    canonical = canonical_bursar_config_dict(raw)
    assert canonical["catalog"]["subscription_end_plan"] == "p"
    raw["catalog"]["subscription_end_plan"] = None
    assert canonical_bursar_config_dict(raw)["catalog"]["subscription_end_plan"] == "p"
    raw = {
        "version": 1,
        "catalog": {"default_plan": "p"},
        "pricing": {"operations": {"report": {"charge": 1}}},
        "plans": {"p": {"display_name": "P"}},
    }
    canonical = canonical_bursar_config_dict(raw)
    raw["plans"]["p"]["description"] = None
    jsonschema.validate(raw, authoring_json_schema())
    canonical = canonical_bursar_config_dict(raw)
    canonical["plans"]["p"]["description"] = None
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(canonical, canonical_json_schema())


def test_database_rejects_explicit_null_default(pg_database_url: str) -> None:
    document = canonical_bursar_config_dict(
        {"version": 1, "catalog": {"default_plan": "p"}, "plans": {"p": {"display_name": "P"}}}
    )
    document["plans"]["p"]["description"] = None
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
        with pytest.raises(psycopg2.errors.InvalidParameterValue):
            cursor.execute("SELECT bursar.require_catalog_document_shape(%s)", (Json(document),))


@pytest.mark.parametrize("place", [path for path, _ in _SHORT_FORMS])
def test_each_short_form_place_agrees_with_authoring_schema(place: str) -> None:
    raw = yaml.safe_load((FIXTURES / "shorthand.yaml").read_text())
    raw["pricing"]["rate_cards"]["partner"]["operations"]["chat"] = {
        "rules": [{"when": {"model": "fast"}, "charge": 1}]
    }
    raw["plans"]["free"]["credit_line"] = 10
    raw["commerce"]["auto_recharge"]["quantity"] = 1
    raw["commerce"]["auto_recharge"]["limits"]["cooldown"] = "1 hour"
    jsonschema.validate(raw, authoring_json_schema())
    canonical_bursar_config_dict(raw)
    before: list = []
    _expand(raw, place.split("."), lambda value, path: (before.append(deepcopy(value)), value)[1])
    expanded = deepcopy(raw)
    _shortforms(expanded)
    after: list = []
    _expand(expanded, place.split("."), lambda value, path: (after.append(deepcopy(value)), value)[1])
    assert before and before != after, place


def test_shorthand_fixture_publishes(pg_database_url: str) -> None:
    canonical = json.loads((FIXTURES / "shorthand.canonical.json").read_text())
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
        cursor.execute("SELECT set_config('bursar.provider_environment', 'test', true)")
        cursor.execute("SELECT bursar.publish_and_activate_catalog(1, %s)", (Json(canonical),))
        cursor.execute("SELECT source_document FROM bursar.active_catalog_revision()")
        assert cursor.fetchone() == (canonical_bursar_config_dict(canonical, "test"),)


@pytest.mark.parametrize(
    "field",
    ["catalog", "on_signup", "charge"],
)
def test_database_reports_unexpanded_fields(pg_database_url: str, field: str) -> None:
    if field == "catalog":
        document = {"version": 1}
    elif field == "on_signup":
        document = canonical_bursar_config_dict({"version": 1})
        document["credits"]["on_signup"] = "1"
    else:
        document = canonical_bursar_config_dict({"version": 1, "pricing": {"operations": {"report": {"charge": 1}}}})
        document["pricing"]["operations"]["report"]["charge"] = 1
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT set_config('bursar.tenant_id', %s, true)", (TEST_TENANT_ID,))
        with pytest.raises(psycopg2.errors.InvalidParameterValue, match=field):
            cursor.execute("SELECT bursar.require_catalog_document_shape(%s)", (Json(document),))
