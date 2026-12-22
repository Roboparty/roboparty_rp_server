# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""About-device HTTP views.

/public/about is intentionally limited to non-identifying fields and needs no
bearer token (it is untrusted display data; clients must not use it for
identity or control decisions). /api/about is behind the normal HTTP read
token check and returns the full identity, package and hardware view.
"""

from __future__ import annotations

from ... import __version__


def register(app, *, board_identity, board_about, hardware_status,
             required_hardware, hardware_ready):
    @app.get("/public/about")
    async def public_about():
        full = await board_identity()
        return {
            "server": full.get("server", "rp_server"),
            "serverVersion": __version__,
            "protocolVersion": full.get("protocolVersion"),
            "features": list(full.get("features") or []),
            "model": full.get("model", "") or "",
        }

    @app.get("/api/about")
    async def api_about():
        full = await board_identity()
        packages, packages_status = board_about.deb_packages()
        ready = hardware_ready()
        return {
            "server": full.get("server", "rp_server"),
            "serverVersion": __version__,
            "protocolVersion": full.get("protocolVersion"),
            "features": list(full.get("features") or []),
            "identity": {
                "serial": full.get("serial", "") or "",
                "serialSource": full.get("serialSource", "") or "",
                "softwareSn": board_about.software_sn(),
                "machineId": full.get("machineId", "") or "",
                "model": full.get("model", "") or "",
                "hostname": full.get("hostname", "") or "",
                "identitySource": full.get("identitySource", "") or "",
            },
            "keys": {
                "spkiSha256": full.get("spkiSha256"),
                "devicePublicKey": full.get("devicePublicKey"),
                "tlsSpkiSha256": full.get("tlsSpkiSha256"),
            },
            "firmwareVersion": board_about.firmware_version(),
            "debPackages": packages,
            "debPackagesStatus": packages_status,
            "hardware": {
                "ready": bool(ready),
                "required": list(required_hardware),
                "status": dict(hardware_status),
            },
            "product": board_about.product(),
        }
