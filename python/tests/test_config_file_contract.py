from pathlib import Path

import pytest

from bursar.errors import ConfigError
from bursar.load_config_file import load_config_file, load_config_text

FIXTURE = Path(__file__).resolve().parents[2] / "common/testdata/yaml-core.yaml"


def test_yaml_core_shared_fixture() -> None:
    data = load_config_file(FIXTURE)
    assert data["catalog"]["default_plan"] == "on"
    assert data["plans"]["on"]["display_name"] == "2025-01-01"
    assert data["plans"]["on"]["rank"] == 12
    assert load_config_text("label: yes", is_yaml=True)["label"] == "yes"


@pytest.mark.parametrize(
    "content",
    ["x: &a value\ny: *a", "x: 1\n---\ny: 2", "1: value", "x: 1\nx: 2", "x: .nan", "x: !!timestamp 2020-01-01"],
)
def test_invalid_yaml(content: str) -> None:
    with pytest.raises(ConfigError):
        load_config_text(content, is_yaml=True)


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity"])
def test_invalid_json_constants(value: str) -> None:
    with pytest.raises(ConfigError):
        load_config_text('{"x": ' + value + "}", is_yaml=False)


def test_shared_config_file_cases() -> None:
    import json

    from bursar.config import load_config_from_dict

    cases = json.loads((FIXTURE.parent / "config-file-cases.json").read_text())
    for case in cases:
        if not case["accepted"]:
            with pytest.raises(ConfigError):
                load_config_from_dict(load_config_text(case["content"], is_yaml=case.get("format") != "json"))
            continue
        config = load_config_from_dict(load_config_text(case["content"], is_yaml=case.get("format") != "json"))
        assert config.pricing is not None
        charge = config.pricing.rate_cards["standard"].operations["export_report"].charge
        assert str(getattr(charge, case.get("field", "amount"))) == case["amount"], case["name"]
        assert config.plans["on"].rank == 12, case["name"]
