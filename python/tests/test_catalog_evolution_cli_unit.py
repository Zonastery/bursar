from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from bursar import __main__ as cli
from bursar.config import canonical_bursar_config_dict
from bursar.credits.postgres.repositories.plan import PlanRepository
from bursar.credits.types import CatalogRolloutPreview


def test_rollout_flags_are_flat_and_unique(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli._validated_rollout(["pro=immediate", "free=next_renewal"]) == {
        "pro": "immediate",
        "free": "next_renewal",
    }
    for values in (["pro=immediate", "pro=next_renewal"], ["pro"], ["pro=unknown"]):
        with pytest.raises(SystemExit):
            cli._validated_rollout(values)
        assert "Rollout validation failed" in capsys.readouterr().err


def test_move_plan_repeats_until_empty(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    store = SimpleNamespace(move_plan_accounts=Mock(side_effect=[2, 1, 0]))
    monkeypatch.setattr(cli, "_store_from_env", lambda: nullcontext(store))
    cli.main(["config", "move-plan", "old", "new"])
    assert store.move_plan_accounts.call_count == 3
    store.move_plan_accounts.assert_called_with("old", "new")
    assert capsys.readouterr().out == "Moved 3 accounts.\n"


def test_move_plan_allows_large_positive_batches() -> None:
    callproc = Mock(return_value=[3])
    repository = PlanRepository(callproc)
    assert repository.move_plan_accounts("old", "new", limit=2000) == 3
    callproc.assert_called_once_with("move_plan_accounts", ["old", "new", 2000])
    with pytest.raises(ValueError, match="positive integer"):
        repository.move_plan_accounts("old", "new", limit=0)


def test_preview_row_contract() -> None:
    row = CatalogRolloutPreview(plan_key="old", change="removed", accounts=3, affected=3, pinned=1, rollout=None)
    assert row.model_dump() == {
        "plan_key": "old",
        "change": "removed",
        "accounts": 3,
        "affected": 3,
        "pinned": 1,
        "rollout": None,
    }


def test_plan_prints_diff_and_removed_hint_without_writes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    raw = {"version": 1, "catalog": {"default_plan": "pro"}, "plans": {"pro": {"display_name": "Pro"}}}
    config = canonical_bursar_config_dict(raw)
    previous = canonical_bursar_config_dict(raw)
    previous["plans"]["pro"]["display_name"] = "Old plan"
    row = CatalogRolloutPreview(plan_key="retired", change="removed", accounts=2, affected=2, pinned=1, rollout=None)
    store = SimpleNamespace(
        get_active_catalog=Mock(return_value=SimpleNamespace(version=1, config=previous)),
        preview_catalog_rollout=Mock(return_value=[row]),
        publish_and_activate_catalog=Mock(),
    )
    monkeypatch.setattr(cli, "_validated_config", lambda _: config)
    monkeypatch.setattr(cli, "_store_from_env", lambda: nullcontext(store))
    monkeypatch.setenv("BURSAR_PROVIDER_ENVIRONMENT", "test")
    cli.main(["config", "plan", "catalog.json", "--rollout", "pro=immediate"])
    output = capsys.readouterr().out
    assert "--- v1" in output and "+++ catalog.json" in output and "Old plan" in output
    assert "retired\tremoved\t2\t2\t1" in output
    assert "accounts keep their terms until config move-plan" in output
    store.preview_catalog_rollout.assert_called_once_with(config, {"pro": "immediate"})
    store.publish_and_activate_catalog.assert_not_called()


@pytest.mark.parametrize("command", ["plan", "diff"])
def test_config_diff_sorts_nested_objects_but_preserves_arrays(
    command: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    raw = {
        "version": 1,
        "catalog": {"default_plan": "pro"},
        "plans": {"pro": {"display_name": "Pro"}},
        "pricing": {
            "operations": {
                "completion": {
                    "measures": {"input_tokens": {"unit": "token"}, "output_tokens": {"unit": "token"}},
                    "dimensions": {},
                }
            },
            "rate_cards": {"standard": {"operations": {"completion": {"charge": {"type": "flat", "amount": "1"}}}}},
        },
        "entitlements": {"features": {"level": {"type": "enum", "values": ["basic", "full"], "default": "basic"}}},
    }
    previous = canonical_bursar_config_dict(raw)
    proposed = deepcopy(previous)
    measures = proposed["pricing"]["operations"]["completion"]["measures"]
    proposed["pricing"]["operations"]["completion"]["measures"] = dict(reversed(list(measures.items())))
    assert list(measures) != list(proposed["pricing"]["operations"]["completion"]["measures"])

    first = SimpleNamespace(version=1, config=previous)
    second = SimpleNamespace(version=2, config=proposed)
    store = SimpleNamespace(
        get_active_catalog=Mock(return_value=first),
        get_catalog_revision=Mock(side_effect=lambda version: first if version == 1 else second),
        preview_catalog_rollout=Mock(return_value=[]),
    )
    monkeypatch.setattr(cli, "_validated_config", lambda _: proposed)
    monkeypatch.setattr(cli, "_store_from_env", lambda: nullcontext(store))

    def invoke() -> str:
        cli.main(["config", "plan", "catalog.json"] if command == "plan" else ["config", "diff", "1", "2"])
        return capsys.readouterr().out

    assert "--- " not in invoke()
    proposed["pricing"]["operations"]["completion"]["measures"]["input_tokens"]["unit"] = "character"
    changed = invoke()
    assert "--- v1" in changed
    assert '-            "unit": "token"' in changed
    assert '+            "unit": "character"' in changed

    proposed["pricing"]["operations"]["completion"]["measures"]["input_tokens"]["unit"] = "token"
    proposed["entitlements"]["features"]["level"]["values"].reverse()
    reordered = invoke()
    assert "--- v1" in reordered
    assert '-          "basic",' in reordered
    assert '+          "basic"' in reordered
