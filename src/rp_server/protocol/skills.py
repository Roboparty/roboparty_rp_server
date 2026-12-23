# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""Skill catalog service: the only skill-facing view of the robot catalog.

The robot publishes every playback entry (policy/motion/latent/live/interrupt/
return) on /policy_catalog. This service keeps only ``kind="motion"`` entries so
internal policy entries never leak through the skill API. It mirrors
``StatusService``: consumers read a full snapshot and updates are broadcast as
complete envelopes.
"""

from __future__ import annotations

import logging
import time
from typing import Callable, Optional

from roboparty.v1 import skill_pb2

from .codec import Envelope

logger = logging.getLogger("rp_server.skills")


class SkillCatalogService:
    def __init__(self, *, broadcast: Optional[Callable] = None):
        self._broadcast = broadcast
        self._entries: list[tuple[str, str]] = []
        self._policies: list[str] = []

    def attach(self, broadcast) -> None:
        self._broadcast = broadcast

    @property
    def entries(self) -> list[tuple[str, str]]:
        return list(self._entries)

    @property
    def policies(self) -> list[str]:
        """Policy names reported by the robot's policy catalog (order preserved)."""
        return list(self._policies)

    @property
    def allowed_ids(self) -> set[str]:
        return {entry_id for entry_id, _ in self._entries}

    def snapshot(self) -> Envelope:
        env = Envelope()
        env.header.timestamp_ms = int(time.time() * 1000)
        env.skill_catalog.CopyFrom(skill_pb2.SkillCatalog(
            entries=[
                skill_pb2.SkillEntry(id=entry_id, kind=kind)
                for entry_id, kind in self._entries
            ],
        ))
        return env

    async def update_catalog(self, raw_entries, *, force: bool = False) -> bool:
        """Replace the cached catalog from bridge entries; broadcast on change.

        Accepts the bridge JSON shape (``{"id", "kind"}`` dicts). Invalid items
        and non-motion kinds are ignored. Returns True when the exposed catalog
        changed. ``force=True`` re-broadcasts the snapshot even when entries are
        identical, so an inference restart that republishes /policy_catalog
        still refreshes connected pads.
        """
        if not isinstance(raw_entries, list):
            return False
        filtered: list[tuple[str, str]] = []
        seen: set[str] = set()
        policies: list[str] = []
        for item in raw_entries:
            if not isinstance(item, dict):
                continue
            policy = str(item.get("policy") or "").strip()
            if policy and policy not in policies:
                policies.append(policy)
            entry_id = str(item.get("id") or item.get("name") or "").strip()
            kind = str(item.get("kind") or "").strip()
            if kind != "motion" or not entry_id or entry_id in seen:
                continue
            seen.add(entry_id)
            filtered.append((entry_id, kind))
        changed_entries = filtered != self._entries
        changed_policies = policies != self._policies
        changed = changed_entries or changed_policies
        if not changed and not force:
            return False
        self._entries = filtered
        self._policies = policies
        if changed_entries:
            logger.info("skill catalog updated: %d motion entries", len(filtered),
                        extra={"event_type": "skill"})
        if self._broadcast is not None:
            try:
                await self._broadcast(self.snapshot())
            except Exception as exc:
                logger.warning("skill catalog broadcast failed: %s", exc)
        return changed

    async def republish(self) -> None:
        """Broadcast the current catalog snapshot (e.g. after bridge reconnect)."""
        if self._broadcast is not None:
            try:
                await self._broadcast(self.snapshot())
            except Exception as exc:
                logger.warning("skill catalog broadcast failed: %s", exc)
