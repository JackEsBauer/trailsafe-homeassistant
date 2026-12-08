"""Arrival-check sensors: per family member, their "I'll be there by …".

Two sensors per member, on the member's device:
- ``Arrival check``: none / active / overdue_self / overdue_family, with the
  destination and times as attributes. Automate on it, or on the
  ``trailsafe_arrival_check`` event.
- ``Arrival due``: a timestamp, so a dashboard shows "in 42 minutes" by
  itself. Unknown when the member has no check running.

Read only: an API key can't start, change or end a check.
"""

from __future__ import annotations

from datetime import UTC, datetime
import math
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import TrailsafeConfigEntry
from .const import ARRIVAL_STATES, DOMAIN
from .coordinator import TrailsafeCoordinator


def _members(coordinator: TrailsafeCoordinator) -> dict[str, str]:
    """user_sub → display name, for the members in the positions feed.

    Only those: a sub that shows up in arrival checks alone never creates
    devices or entities (the server can't grow the registry that way).
    """
    out: dict[str, str] = {}
    for d in (coordinator.data or {}).values():
        out.setdefault(d["user_sub"], d.get("display_name") or d["user_sub"])
    return out


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TrailsafeConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    added: set[str] = set()

    @callback
    def _sync() -> None:
        new: list[SensorEntity] = []
        for sub, name in _members(coordinator).items():
            if sub in added:
                continue
            added.add(sub)
            new += [ArrivalStateSensor(coordinator, sub, name), ArrivalDueSensor(coordinator, sub, name)]
        if new:
            async_add_entities(new)

    _sync()
    entry.async_on_unload(coordinator.async_add_listener(_sync))


class _ArrivalBase(CoordinatorEntity[TrailsafeCoordinator], SensorEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator: TrailsafeCoordinator, sub: str, name: str) -> None:
        super().__init__(coordinator)
        self._sub = sub
        self._name = name

    @property
    def _check(self) -> dict[str, Any] | None:
        return self.coordinator.arrival_checks.get(self._sub)

    @property
    def device_info(self) -> DeviceInfo:
        # Same identifiers as the member's trackers: the sensors join that device.
        return DeviceInfo(identifiers={(DOMAIN, self._sub)}, name=self._name, manufacturer="PaceGuard")

    @property
    def available(self) -> bool:
        # Arrival checks don't depend on a fresh position.
        return self.coordinator.last_update_success


class ArrivalStateSensor(_ArrivalBase):
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ARRIVAL_STATES
    _attr_translation_key = "arrival_check"
    _attr_icon = "mdi:map-marker-check-outline"

    def __init__(self, coordinator: TrailsafeCoordinator, sub: str, name: str) -> None:
        super().__init__(coordinator, sub, name)
        self._attr_unique_id = f"{DOMAIN}_arrival_{sub}"

    @property
    def native_value(self) -> str:
        c = self._check
        state = c.get("state") if c else None
        return state if state in ARRIVAL_STATES else "none"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        c = self._check
        if not c:
            return {}
        dest = c.get("destination") or {}
        attrs: dict[str, Any] = {
            "check_id": c.get("id"),
            "destination": dest.get("label") or None,
            "destination_kind": dest.get("kind"),
            "zone_id": dest.get("zone_id"),
            "due_at": _ts(c.get("due_at")),
            "alert_at": _ts(c.get("alert_at")),
            "margin_min": c.get("margin_min"),
            "started_at": _ts(c.get("started_at")),
        }
        if dest.get("lat") is not None and dest.get("lng") is not None:
            # Not "latitude"/"longitude": Home Assistant would read those as
            # where the member IS, and they are where the member is going.
            attrs["destination_latitude"] = dest["lat"]
            attrs["destination_longitude"] = dest["lng"]
            attrs["destination_radius_m"] = dest.get("radius_m")
        return attrs


class ArrivalDueSensor(_ArrivalBase):
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_translation_key = "arrival_due"
    _attr_icon = "mdi:timer-sand"

    def __init__(self, coordinator: TrailsafeCoordinator, sub: str, name: str) -> None:
        super().__init__(coordinator, sub, name)
        self._attr_unique_id = f"{DOMAIN}_arrival_due_{sub}"

    @property
    def native_value(self) -> datetime | None:
        c = self._check
        return _ts(c.get("due_at")) if c else None


def _ts(unix: Any) -> datetime | None:
    if not isinstance(unix, (int, float)) or isinstance(unix, bool) or not math.isfinite(unix) or unix <= 0:
        return None
    try:
        return datetime.fromtimestamp(unix, UTC)
    except (OverflowError, OSError, ValueError):  # e.g. milliseconds by mistake
        return None
