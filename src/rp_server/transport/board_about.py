# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""Read-only robot information for the public and authenticated about views.

The data collected here is the robot-side half of the pad's "About device"
page: installed Roboparty deb package versions, the optional product profile
written by the board provisioning plugin, the software SN file and an optional
firmware version supplied by product/ops configuration. Missing sources stay
empty/None so the client can show "unknown" instead of inventing a value.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from pathlib import Path

logger = logging.getLogger("rp_server.transport")

PACKAGES_FORMAT = "${Package}\t${Version}\t${db:Status-Abbrev}\n"
PRODUCT_KEYS = ("schema", "board", "product", "profile", "dof", "sku", "capabilities")


class BoardAbout:
    def __init__(self, *, config, software_sn_path: Path, product_path: Path,
                 package_cache_s: float = 60.0, package_timeout_s: float = 2.0,
                 package_runner=None, clock=time.monotonic):
        self._software_sn_path = Path(software_sn_path)
        self._product_path = Path(product_path)
        self._log_cfg = (config or {}).get("log_server", {}) or {}
        self._package_cache_s = package_cache_s
        self._package_timeout_s = package_timeout_s
        self._package_runner = package_runner or subprocess.run
        self._clock = clock
        self._packages_cache = {"at": None, "packages": [], "status": "unavailable"}

    def software_sn(self) -> str:
        try:
            return self._software_sn_path.read_text(
                encoding="utf-8", errors="replace").replace("\x00", "").strip()
        except OSError:
            return ""

    def firmware_version(self) -> str | None:
        raw = os.environ.get("RP_FIRMWARE_VERSION")
        if raw is None:
            raw = self._log_cfg.get("firmware_version", "")
        text = str(raw or "").strip()
        return text or None

    def product(self) -> dict | None:
        try:
            data = json.loads(self._product_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        return {key: data[key] for key in PRODUCT_KEYS if key in data}

    def deb_packages(self) -> tuple[list[dict[str, str]], str]:
        now = self._clock()
        cached_at = self._packages_cache["at"]
        if cached_at is not None and now - cached_at < self._package_cache_s:
            return ([dict(item) for item in self._packages_cache["packages"]],
                    self._packages_cache["status"])
        packages, status = self._query_packages()
        self._packages_cache.update(at=now, packages=packages, status=status)
        return [dict(item) for item in packages], status

    def _query_packages(self) -> tuple[list[dict[str, str]], str]:
        try:
            proc = self._package_runner(
                ["dpkg-query", "-W", f"-f={PACKAGES_FORMAT}",
                 "roboparty-*", "robopi-*"],
                capture_output=True, text=True, timeout=self._package_timeout_s,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("deb package query failed: %s", exc)
            return [], "unavailable"
        if proc.returncode != 0:
            logger.warning("deb package query returned %s: %s",
                           proc.returncode, (proc.stderr or "").strip())
            return [], "unavailable"
        packages: list[dict[str, str]] = []
        for line in (proc.stdout or "").splitlines():
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            name = parts[0].strip()
            version = parts[1].strip()
            state = parts[2].strip() if len(parts) > 2 else "ii"
            # dpkg-query also lists known-but-not-installed names as state "un".
            if not name or not state.startswith("ii"):
                continue
            packages.append({"name": name, "version": version})
        packages.sort(key=lambda item: item["name"])
        return packages, "ok"
