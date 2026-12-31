# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""Read per-policy command limits from the robot's local inference YAML files.

The inference node does not publish its ``clip_cmd`` values. rp_server runs on
the robot host and reads the same suite configuration that launch points at:

* a suite file has ``policies:`` entries (a policy name/reference or a
  ``{ref, name, override}`` mapping);
* a single-policy file is named after itself;
* a policy without ``clip_cmd`` uses the inference default
  ``[-0.4, 0.6, -0.4, 0.4, -0.8, 0.8]``.
"""

from __future__ import annotations

import copy
import logging
import math
import os
from pathlib import Path

import yaml

logger = logging.getLogger("rp_server.policy_config")

DEFAULT_CLIP_CMD = (-0.4, 0.6, -0.4, 0.4, -0.8, 0.8)


def _read_yaml(path: Path) -> dict:
    with open(path, encoding="utf-8") as stream:
        data = yaml.safe_load(stream)
    if not isinstance(data, dict):
        raise ValueError(f"policy config must be a YAML map: {path}")
    return data


def _ref_path(base_dir: Path, ref: str) -> Path:
    name = str(ref).strip()
    if not name:
        raise ValueError("empty policy reference")
    if not name.endswith(".yaml"):
        name += ".yaml"
    return base_dir / name


def _clip_cmd(spec: dict, ctx: str) -> tuple[float, float, float, float, float, float]:
    raw = spec.get("clip_cmd", DEFAULT_CLIP_CMD)
    if not isinstance(raw, (list, tuple)) or len(raw) != 6:
        raise ValueError(f"{ctx}: clip_cmd must contain 6 values")
    values = []
    for value in raw:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{ctx}: clip_cmd values must be numbers")
        number = float(value)
        if not math.isfinite(number):
            raise ValueError(f"{ctx}: clip_cmd values must be finite")
        values.append(number)
    for index in (0, 2, 4):
        if values[index] > values[index + 1]:
            raise ValueError(f"{ctx}: clip_cmd pairs must have min <= max")
    return tuple(values)  # type: ignore[return-value]


def load_policy_limits(config_dir: str | os.PathLike, suite_name: str) -> list[tuple[str, tuple[float, ...]]]:
    """Return ``[(policy, clip_cmd), ...]`` for the loaded suite; [] if unreadable."""
    base_dir = Path(config_dir)
    suite = str(suite_name or "").strip()
    if not base_dir.is_dir() or not suite:
        return []
    suite_file = suite if suite.endswith(".yaml") else f"{suite}.yaml"
    suite_path = base_dir / suite_file
    try:
        root = _read_yaml(suite_path)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        logger.debug("unable to read policy suite %s: %s", suite_path, exc)
        return []

    entries: list[tuple[str, tuple[float, ...]]] = []
    policies = root.get("policies")
    try:
        if isinstance(policies, list) and policies:
            resolved: list[tuple[str, dict, str]] = []
            for index, item in enumerate(policies):
                ctx = f"{suite_path} policies[{index}]"
                if isinstance(item, str):
                    ref, alias, override = item, "", None
                elif isinstance(item, dict):
                    ref = str(item.get("ref") or "")
                    alias = str(item.get("name") or "")
                    override = item.get("override")
                    if not isinstance(override, dict) and override is not None:
                        raise ValueError(f"{ctx}: override must be a map")
                else:
                    raise ValueError(f"{ctx}: entry must be a policy ref or map")
                ref_file = _ref_path(base_dir, ref)
                merged = copy.deepcopy(_read_yaml(ref_file))
                if override:
                    for key, value in override.items():
                        merged[key] = copy.deepcopy(value)
                name = alias.strip() or Path(ref).stem
                resolved.append((name, merged, ctx))
            initial = root.get("initial")
            if initial:
                position = next(
                    (i for i, (name, _, _) in enumerate(resolved) if name == str(initial)), -1)
                if position > 0:
                    resolved = resolved[position:] + resolved[:position]
            for name, spec, ctx in resolved:
                entries.append((name, _clip_cmd(spec, ctx)))
        else:
            name = suite_path.stem
            entries.append((name, _clip_cmd(root, str(suite_path))))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        logger.debug("unable to resolve policy suite %s: %s", suite_path, exc)
        return []
    return entries


class PolicyLimitReader:
    """Cache suite limits keyed by the suite file's path/mtime."""

    def __init__(self, config_dir: str | os.PathLike = "", suite_provider=None):
        self._config_dir = str(config_dir or "")
        self._suite_provider = suite_provider or (lambda: "")
        self._cache: dict[tuple[str, int, int], list[tuple[str, tuple[float, ...]]]] = {}

    def limits(self) -> list[tuple[str, tuple[float, ...]]]:
        suite = str(self._suite_provider() or "").strip()
        if not self._config_dir or not suite:
            return []
        base = Path(self._config_dir)
        suite_file = suite if suite.endswith(".yaml") else f"{suite}.yaml"
        path = base / suite_file
        try:
            stat = path.stat()
            key = (str(path), stat.st_mtime_ns, stat.st_size)
        except OSError:
            key = (str(path), 0, 0)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        # Drop stale entries for the same suite when its file changes.
        for old_key in [k for k in self._cache if k[0] == str(path)]:
            self._cache.pop(old_key, None)
        result = load_policy_limits(base, suite)
        self._cache[key] = result
        return result
