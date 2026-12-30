# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

from pathlib import Path

import yaml

from rp_server.policy_config import (
    DEFAULT_CLIP_CMD,
    PolicyLimitReader,
    load_policy_limits,
)


def _write(path: Path, data: dict):
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


def test_load_policy_limits_resolves_suite_refs_overrides_and_default(tmp_path):
    configs = tmp_path / "configs"
    configs.mkdir()
    _write(configs / "default.yaml", {"model": "p.onnx", "clip_cmd": [-0.4, 0.6, -0.4, 0.4, -0.8, 0.8]})
    _write(configs / "wave.yaml", {"model": "w.onnx"})  # missing clip_cmd -> default
    _write(configs / "amp.yaml", {"model": "a.onnx", "clip_cmd": [-0.5, 2.0, -0.6, 0.6, -1.57, 1.57]})
    _write(configs / "app.yaml", {
        "policies": [
            "default",
            "amp",
            {"ref": "wave", "name": "reach", "override": {
                "model": "r.onnx", "clip_cmd": [-0.3, 0.9, -0.3, 0.3, -0.7, 0.7]}},
        ],
        "initial": "amp",
    })

    limits = load_policy_limits(configs, "app")
    assert [name for name, _ in limits] == ["amp", "reach", "default"]
    assert limits[0][1] == (-0.5, 2.0, -0.6, 0.6, -1.57, 1.57)
    assert limits[1][1] == (-0.3, 0.9, -0.3, 0.3, -0.7, 0.7)
    assert limits[2][1] == (-0.4, 0.6, -0.4, 0.4, -0.8, 0.8)


def test_load_policy_limits_single_policy_and_errors(tmp_path):
    configs = tmp_path / "configs"
    configs.mkdir()
    _write(configs / "default.yaml", {"model": "p.onnx"})
    assert load_policy_limits(configs, "default") == [
        ("default", DEFAULT_CLIP_CMD)
    ]
    _write(configs / "bad.yaml", {"model": "p.onnx", "clip_cmd": [1, 2]})
    assert load_policy_limits(configs, "bad") == []
    assert load_policy_limits(configs, "missing") == []
    assert load_policy_limits(tmp_path / "nope", "default") == []


def test_policy_limit_reader_caches_by_suite_file(tmp_path):
    configs = tmp_path / "configs"
    configs.mkdir()
    _write(configs / "app.yaml", {"policies": ["default"]})
    _write(configs / "default.yaml", {"clip_cmd": [-0.4, 0.6, -0.4, 0.4, -0.8, 0.8]})
    suite = {"name": "app"}
    reader = PolicyLimitReader(configs, suite_provider=lambda: suite["name"])
    first = reader.limits()
    assert first[0][0] == "default"
    # A different suite name resolves a different file.
    suite["name"] = "missing"
    assert reader.limits() == []
