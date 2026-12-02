"""File-based Bursar config loader — mirrors JS SDK's ``load-config-file.ts``.

Loads a Bursar configuration from a JSON or YAML file.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.composer import Composer
from ruamel.yaml.constructor import SafeConstructor
from ruamel.yaml.error import YAMLError
from ruamel.yaml.events import AliasEvent
from ruamel.yaml.resolver import VersionedResolver

from bursar.errors import ConfigError


class _NoAliasComposer(Composer):
    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.parser.check_event(AliasEvent):
            raise ValueError("YAML aliases are not supported")
        return super().compose_node(parent, index)


class _StringKeyConstructor(SafeConstructor):
    def construct_mapping(self, node: Any, deep: bool = False) -> Any:
        if any(key.tag != "tag:yaml.org,2002:str" for key, _ in node.value):
            raise ValueError("YAML configuration keys must be strings")
        return super().construct_mapping(node, deep=deep)


class _CoreResolver(VersionedResolver):
    @property
    def versioned_resolver(self) -> Any:
        # ruamel also enables the optional timestamp tag; YAML core leaves
        # unquoted dates as strings, matching the other SDKs.
        return {
            key: [(tag, pattern) for tag, pattern in values if tag != "tag:yaml.org,2002:timestamp"]
            for key, values in super().versioned_resolver.items()
        }


def _reject_yaml_version_directive(content: str) -> None:
    # Directives only occur in the header, before the first content line.
    for line in content.lstrip("\ufeff").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line.startswith("%YAML") and (len(line) == 5 or line[5].isspace()):
            raise ValueError("YAML version directives are not supported")
        if not line.startswith("%"):
            break


def _load_yaml(content: str) -> Any:
    _reject_yaml_version_directive(content)
    parser = YAML(typ="safe", pure=True)
    parser.Composer = _NoAliasComposer
    parser.Constructor = _StringKeyConstructor
    parser.Resolver = _CoreResolver
    return parser.load(content)


class _DuplicateJsonKeyError(ValueError):
    """Internal parse error used to preserve JSON source context."""


def _construct_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    mapping: dict[str, Any] = {}
    for key, value in pairs:
        if key in mapping:
            raise _DuplicateJsonKeyError(f"duplicate key: {key!r}")
        mapping[key] = value
    return mapping


def _validate_json_values(value: Any) -> None:
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float) and math.isfinite(value):
        return
    if isinstance(value, list):
        for child in value:
            _validate_json_values(child)
        return
    if isinstance(value, dict):
        for key, child in value.items():
            if not isinstance(key, str):
                raise ValueError("object keys must be strings")
            _validate_json_values(child)
        return
    raise ValueError("document must contain JSON values")


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"invalid JSON constant: {value}")


def _read_clean(path: Path) -> str:
    if path.is_dir():
        raise ConfigError(f"Not a file (is a directory): {path}")
    try:
        return path.read_text("utf-8")
    except OSError as exc:
        raise ConfigError(f"Could not read {path}: {exc}") from exc


def _assert_non_empty_object(data: Any, source: str | Path) -> dict[str, Any]:
    if data is None:
        raise ConfigError(f"Bursar config is empty: {source}")
    if not isinstance(data, dict):
        raise ConfigError(f"Bursar config must be a JSON/YAML object, got {type(data).__name__}: {source}")
    if not data:
        raise ConfigError(f"Bursar config is empty: {source}")
    return data


def load_config_text(content: str, *, is_yaml: bool, source: str | Path = "<string>") -> dict[str, Any]:
    """Parse one complete JSON or YAML config document.

    Duplicate object keys are rejected in both formats. Silently taking the
    final value is unsafe for financial configuration and makes reviews
    misleading, especially when the duplicate is nested far from the root.
    """

    if is_yaml:
        try:
            parsed = _load_yaml(content)
            _validate_json_values(parsed)
        except (YAMLError, ValueError, TypeError) as exc:
            raise ConfigError(f"Invalid YAML in {source}: {exc}") from exc
    else:
        try:
            parsed = json.loads(content, object_pairs_hook=_construct_json_object, parse_constant=_reject_json_constant)
            _validate_json_values(parsed)
        except ValueError as exc:
            raise ConfigError(f"Invalid JSON in {source}: {exc}") from exc
    return _assert_non_empty_object(parsed, source)


def load_config_file(path: str | Path) -> dict[str, Any]:
    """Load a Bursar configuration from a JSON or YAML file.

    Args:
        path: Path to the Bursar config file (.json or .yaml/.yml).

    Returns:
        The parsed configuration dictionary.

    Raises:
        ConfigError: If the file is missing, is a directory, has an unsupported
            format, contains invalid content, or is empty.
    """
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"Config file not found: {path}")

    suffix = path.suffix.lower()
    if suffix == ".json":
        return load_config_text(_read_clean(path), is_yaml=False, source=path)

    if suffix in (".yaml", ".yml"):
        return load_config_text(_read_clean(path), is_yaml=True, source=path)

    raise ConfigError(f"Unsupported config file format: {suffix}. Expected .json, .yaml, or .yml")
