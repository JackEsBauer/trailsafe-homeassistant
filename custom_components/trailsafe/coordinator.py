"""Data update coordinator for PaceGuard."""

from __future__ import annotations

from datetime import timedelta
import json
import logging
import re
from typing import TYPE_CHECKING, Any

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    ARRIVAL_STATES,
    CONF_API_KEY,
    CONF_SERVER_URL,
    DOMAIN,
    EVENT_ARRIVAL_CHECK,
    ISSUE_PAID_PLAN,
    MAX_ARRIVAL_CHECKS,
    MAX_JSON_BYTES,
    MAX_TEXT,
)

if TYPE_CHECKING:
    from . import TrailsafeConfigEntry

_LOGGER = logging.getLogger(__name__)

# A user_sub as the backend issues them (Google digits, Apple dotted ids,
# uuids): anything else from the server is dropped, not turned into ids.
_SUB_RE = re.compile(r"[A-Za-z0-9_.:@-]{1,128}")


async def read_capped(resp: aiohttp.ClientResponse, limit: int) -> bytes:
    """The response body, or ValueError when it is larger than limit."""
    buf = bytearray()
    async for chunk in resp.content.iter_chunked(65536):
        buf += chunk
        if len(buf) > limit:
            raise ValueError("response too large")
    return bytes(buf)


def clip(value: Any) -> str | None:
    """A server string, bounded; None for anything that isn't a string."""
    return value[:MAX_TEXT] if isinstance(value, str) else None


class TrailsafeCoordinator(DataUpdateCoordinator[dict[str, dict]]):
    """Polls /api/integration/positions and exposes per-device position data.

    The feed returns one entry per device (a user signed in on several
    devices yields several entries, each carrying a ``device_id``). Members
    with no live device fix are returned as a single per-user fallback entry
    without a ``device_id``. Data is keyed by ``device_id`` when present,
    falling back to ``user_sub`` so legacy single-device entities keep their
    identity.
    """

    config_entry: TrailsafeConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: TrailsafeConfigEntry,
        update_interval: timedelta,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=update_interval,
        )
        self.server_url = entry.data[CONF_SERVER_URL].rstrip("/")
        self._api_key = entry.data[CONF_API_KEY]
        self.session = async_get_clientsession(hass)
        # Open arrival checks ("I'll be there by …") by member user_sub, read
        # alongside the positions. Empty when the server has no such feed.
        self.arrival_checks: dict[str, dict] = {}
        self._arrival_states: dict[str, str] | None = None
        self._arrival_feed_seen = False

    async def _async_update_data(self) -> dict[str, dict]:
        url = f"{self.server_url}/api/integration/positions"
        headers = {"Authorization": f"Bearer {self._api_key}"}
        issue_id = f"{ISSUE_PAID_PLAN}_{self.config_entry.entry_id}"

        try:
            async with self.session.get(
                url, headers=headers, timeout=aiohttp.ClientTimeout(total=15)
            ) as resp:
                if resp.status == 401:
                    # Revoked or invalid key: let Home Assistant ask for a new
                    # one (reauth flow) instead of failing silently forever.
                    raise ConfigEntryAuthFailed(
                        "The PaceGuard API key is no longer valid"
                    )
                if resp.status == 403:
                    # The key is fine but the owner's plan no longer includes
                    # the API. A new key won't help, so raise a repair issue
                    # rather than a reauth, and keep retrying (an upgrade
                    # brings it back without any action in HA).
                    ir.async_create_issue(
                        self.hass,
                        DOMAIN,
                        issue_id,
                        is_fixable=False,
                        severity=ir.IssueSeverity.ERROR,
                        translation_key=ISSUE_PAID_PLAN,
                        translation_placeholders={"title": self.config_entry.title},
                    )
                    raise UpdateFailed("The PaceGuard plan no longer includes API access")
                if resp.status != 200:
                    raise UpdateFailed(f"PaceGuard server returned {resp.status}")
                data = json.loads(await read_capped(resp, MAX_JSON_BYTES))
        except (aiohttp.ClientError, TimeoutError) as err:
            raise UpdateFailed(f"Connection error: {err}") from err
        except ValueError as err:
            raise UpdateFailed(f"Unreadable reply from PaceGuard: {err}") from err
        if not isinstance(data, dict):
            raise UpdateFailed("Unexpected reply from PaceGuard")

        ir.async_delete_issue(self.hass, DOMAIN, issue_id)

        positions: dict[str, dict] = {}
        for p in data.get("positions", []):
            sub = p.get("user_sub")
            if not sub:
                continue
            device_id = p.get("device_id")
            # The backend's per-user fallback row carries a synthetic
            # ``user:<sub>`` device id (for clients that connect without their
            # own device id). Treat that as the legacy per-user entry: drop the
            # device id so the tracker keeps its stable ``user_sub`` identity
            # and entity id, rather than spawning a new colon-laden one.
            if device_id == f"user:{sub}":
                device_id = None
            # Key by device so a user with several devices yields several
            # trackers. The per-user fallback entry (no device_id) keeps the
            # user_sub key, preserving the legacy entity for that member.
            key = device_id or sub
            positions[key] = {
                "key": key,
                "user_sub": sub,
                "device_id": device_id,
                "display_name": p.get("display_name") or sub,
                "device_name": p.get("device_name"),
                "lat": p.get("lat", 0),
                "lng": p.get("lng", 0),
                "accuracy": p.get("accuracy", 0),
                "recorded_at": p.get("recorded_at", 0),
                "online": p.get("online", False),
                "sos": p.get("sos", False),
                "avatar_url": p.get("avatar_url"),
            }
        await self._async_update_arrival_checks(headers)
        return positions

    async def _async_update_arrival_checks(self, headers: dict[str, str]) -> None:
        """Read the open arrival checks; never fails the position update.

        A server without the feed (404, or 403 without the plan) simply has
        no checks. Once the feed has answered, a 404/403 (a rolling deploy
        hitting an older node) or any other failure keeps the last known
        checks, so automations never see a check "end" that didn't.
        """
        url = f"{self.server_url}/api/integration/arrival-checks"
        try:
            async with self.session.get(
                url, headers=headers, timeout=aiohttp.ClientTimeout(total=15)
            ) as resp:
                if resp.status in (403, 404) and not self._arrival_feed_seen:
                    checks: dict[str, dict] = {}
                elif resp.status != 200:
                    _LOGGER.debug("Arrival checks: server returned %s", resp.status)
                    return
                else:
                    checks = _parse_checks(json.loads(await read_capped(resp, MAX_JSON_BYTES)))
                    self._arrival_feed_seen = True
            previous = self.arrival_checks
            self._fire_arrival_events(previous, checks)
            self.arrival_checks = checks
        except Exception as err:  # noqa: BLE001 - a bad feed must never stop the trackers
            _LOGGER.debug("Arrival checks: %s", err)

    def _fire_arrival_events(self, previous: dict[str, dict], checks: dict[str, dict]) -> None:
        """Fire trailsafe_arrival_check on every state change, for automations.

        The first read after start-up only records the states: a restart of
        Home Assistant must not replay "overdue" for a check that was already
        late.
        """
        states = {sub: c["state"] for sub, c in checks.items()}
        if self._arrival_states is None:
            self._arrival_states = states
            return
        for sub in set(states) | set(self._arrival_states):
            old = self._arrival_states.get(sub, "none")
            new = states.get(sub, "none")
            if old == new:
                continue
            check = checks.get(sub) or previous.get(sub) or {}
            dest = check.get("destination") or {}
            self.hass.bus.async_fire(
                EVENT_ARRIVAL_CHECK,
                {
                    "member_sub": sub,
                    "name": check.get("name"),
                    "state": new,
                    "previous_state": old,
                    "check_id": check.get("id"),
                    "destination": dest.get("label"),
                    "due_at": check.get("due_at"),
                    "alert_at": check.get("alert_at"),
                },
            )
        self._arrival_states = states


def _num(value: Any) -> int | float | None:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _parse_checks(body: Any) -> dict[str, dict]:
    """The feed's checks by member, with every field type-checked and bounded.

    Unknown states read as "none"; malformed entries are dropped.
    """
    if not isinstance(body, dict) or not isinstance(body.get("arrival_checks"), list):
        raise ValueError("unexpected arrival checks reply")
    out: dict[str, dict] = {}
    for c in body["arrival_checks"][:MAX_ARRIVAL_CHECKS]:
        if not isinstance(c, dict):
            continue
        sub = c.get("member_sub")
        if not isinstance(sub, str) or not _SUB_RE.fullmatch(sub):
            continue
        state = c.get("state")
        dest = c.get("destination") if isinstance(c.get("destination"), dict) else {}
        out[sub] = {
            "id": clip(c.get("id")),
            "name": clip(c.get("name")),
            "state": state if state in ARRIVAL_STATES else "none",
            "due_at": _num(c.get("due_at")),
            "alert_at": _num(c.get("alert_at")),
            "started_at": _num(c.get("started_at")),
            "margin_min": _num(c.get("margin_min")),
            "destination": {
                "kind": clip(dest.get("kind")),
                "label": clip(dest.get("label")),
                "zone_id": clip(dest.get("zone_id")),
                "lat": _num(dest.get("lat")),
                "lng": _num(dest.get("lng")),
                "radius_m": _num(dest.get("radius_m")),
            },
        }
    return out
