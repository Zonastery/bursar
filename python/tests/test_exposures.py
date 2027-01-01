"""Public names are opt-in and survive publication in a canonical catalog."""

import pytest

from bursar.config import ConfigError, canonical_bursar_config_dict


def test_operation_and_feature_exposure_round_trip() -> None:
    exposure = {"as": "books", "kind": "capacity"}
    document = canonical_bursar_config_dict(
        {
            "version": 1,
            "pricing": {"operations": {"write": {"charge": 10, "expose": "publish"}, "internal": {"charge": 1}}},
            "entitlements": {
                "features": {
                    "slots": {"type": "integer", "default": 1, "expose": exposure},
                    "mobile": {"type": "boolean", "default": False, "expose": True},
                }
            },
        }
    )
    assert document["pricing"]["operations"]["write"]["expose"] == "publish"
    assert "expose" not in document["pricing"]["operations"]["internal"]
    assert document["entitlements"]["features"]["slots"]["expose"] == exposure
    assert canonical_bursar_config_dict(document) == document


@pytest.mark.parametrize("expose", ["publish", "invalid key", ""])
def test_reject_invalid_or_ambiguous_public_names(expose: str) -> None:
    with pytest.raises(ConfigError):
        canonical_bursar_config_dict(
            {
                "version": 1,
                "pricing": {"operations": {"publish": {"charge": 10, "expose": True}}},
                "entitlements": {"features": {"mobile": {"type": "boolean", "default": False, "expose": expose}}},
            }
        )


@pytest.mark.parametrize("expose", [True, 0, 0.0, "slots"])
def test_integer_requires_capacity_semantics(expose: object) -> None:
    with pytest.raises(ConfigError):
        canonical_bursar_config_dict(
            {
                "version": 1,
                "entitlements": {"features": {"size": {"type": "integer", "default": 1, "expose": expose}}},
            }
        )


@pytest.mark.parametrize(("default", "override"), [(-1, 0), (0, -1)])
def test_negative_capacity_is_invalid(default: int, override: int) -> None:
    with pytest.raises(ConfigError, match=r"capacity.*nonnegative"):
        canonical_bursar_config_dict(
            {
                "version": 1,
                "catalog": {"default_plan": "free"},
                "plans": {"free": {"display_name": "Free", "features": {"slots": override}}},
                "entitlements": {
                    "features": {
                        "slots": {"type": "integer", "default": default, "expose": {"as": "books", "kind": "capacity"}}
                    }
                },
            }
        )
