"""Opt-in anonymous reports to the community map.

Only the NBN serving area (CSA), suburb, state/postcode, access technology and
the centre of the ~1 km grid square around the address are shared — never the
address, LOC ID (except encrypted, during an outage, if recovery watch is on),
router password or IP address. The device id is random.
"""

from __future__ import annotations

import json
import math
import secrets
import sys
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import niquests

from . import nbn_api
from .util import redact

if TYPE_CHECKING:
    from pathlib import Path

    from .router_watch import Observation
    from .speedtest import SpeedState

REPORT_VERSION = 1
ZONE_TTL = timedelta(days=7)
SPEED_MAX_AGE = timedelta(minutes=60)
GRID_DEG = 0.01  # ~1 km
NEARBY_KM = 3.0
OPEN_MAX_AGE = timedelta(days=30)  # an official outage left open longer is a stale record


def grid_centre(value: float) -> float:
    """Centre of the ``GRID_DEG`` cell containing ``value`` (never the exact spot)."""
    return round((math.floor(value / GRID_DEG) + 0.5) * GRID_DEG, 3)


@dataclass
class CommunityState:
    device_id: str = ""
    zone: nbn_api.Zone | None = None
    zone_checked: datetime | None = None
    last_sent: datetime | None = None

    @classmethod
    def load(cls, path: Path) -> CommunityState:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            z = data.get("zone")

            def dt(v: object) -> datetime | None:
                return datetime.fromisoformat(v) if isinstance(v, str) and v else None

            return cls(
                str(data.get("device_id", "")),
                nbn_api.Zone(**z) if isinstance(z, dict) else None,
                dt(data.get("zone_checked")),
                dt(data.get("last_sent")),
            )
        except FileNotFoundError:
            return cls()
        except (OSError, ValueError, TypeError, AttributeError) as e:
            print(f"community state unreadable: {redact(e)}", file=sys.stderr)
            return cls()

    def save(self, path: Path) -> None:
        data = {
            "device_id": self.device_id,
            "zone": asdict(self.zone) if self.zone else None,
            "zone_checked": self.zone_checked.isoformat() if self.zone_checked else None,
            "last_sent": self.last_sent.isoformat() if self.last_sent else None,
        }
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        if sys.platform != "win32":
            tmp.chmod(0o600)  # the device id is also the alert-relay secret
        tmp.replace(path)


def ensure_device_id(path: Path) -> str:
    state = CommunityState.load(path)
    if not state.device_id:
        state.device_id = secrets.token_hex(16)
        state.save(path)
    return state.device_id


def nbn_state(status: nbn_api.NbnStatus) -> str:
    if status.error:
        return "error"
    if status.outage:
        return "unplanned"
    if status.degraded:
        return "degraded"
    if status.display.startswith("PLANNED"):
        return "planned"
    return "ok"


def build_report(
    state: CommunityState,
    status: nbn_api.NbnStatus,
    router: Observation | None,
    speed: SpeedState | None,
    now: datetime,
    *,
    watch_loc_id: str | None = None,
) -> dict[str, Any] | None:
    if state.zone is None or not state.device_id:
        return None
    connection, mobile_tech, mobile_since, nbn_since = "unknown", "", None, None
    if router is not None and router.error is None:
        connection = router.state.wan
        if router.live is not None:
            mobile_tech = router.live.technology
        if router.state.since:
            since = router.state.since.astimezone(UTC).isoformat(timespec="minutes")
            if connection == "mobile":
                mobile_since = since
            else:
                nbn_since = since
    down = None
    if (
        speed is not None
        and speed.last_run is not None
        and now - speed.last_run <= SPEED_MAX_AGE
        and speed.last_connection
        and (connection == "unknown" or speed.last_connection == connection)
    ):
        history = speed.history.get(speed.last_connection) or []
        if history:
            down = round(history[-1], 1)
    z = state.zone
    nbn = nbn_state(status)
    report: dict[str, Any] = {
        "v": REPORT_VERSION,
        "device": state.device_id,
        "zone": z.csa_id,
        "suburb": z.suburb,
        "state": z.state,
        "postcode": z.postcode,
        "lat": grid_centre(z.lat) if z.lat is not None else None,
        "lng": grid_centre(z.lng) if z.lng is not None else None,
        "tech": z.tech,
        "nbn": nbn,
        "connection": connection,
        "mobile_tech": mobile_tech if connection == "mobile" else "",
        "mobile_since": mobile_since,
        "nbn_since": nbn_since,
        "down_mbps": down,
    }
    # The router is authoritative; NBN Co's status decides only without one.
    problem = connection == "mobile" or (
        connection == "unknown" and nbn in ("unplanned", "degraded")
    )
    if problem and watch_loc_id:
        report["loc_id"] = watch_loc_id
    return report


@dataclass(frozen=True)
class Nearby:
    """Problems around this home, from public data only (nothing is sent)."""

    homes: int = 0  # other homes within NEARBY_KM with an NBN problem now
    suburbs: tuple[str, ...] = ()
    official: tuple[str, ...] = ()  # sources with an open official outage for our postcode

    def describe(self) -> str:
        parts = []
        if self.homes:
            where = f" ({', '.join(self.suburbs)})" if self.suburbs else ""
            parts.append(f"⚠️ {self.homes} other home{'s' if self.homes > 1 else ''} nearby{where}")
        if self.official:
            parts.append(f"📋 open official outage ({', '.join(self.official)})")
        return " · ".join(parts) or "✅ no other problems reported nearby"


def _km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    dy = (lat2 - lat1) * 111.0
    dx = (lng2 - lng1) * 111.0 * math.cos(math.radians((lat1 + lat2) / 2))
    return math.hypot(dx, dy)


def _when(v: object) -> datetime | None:
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")) if v else None
    except ValueError:
        return None


def nearby_from(
    alerts: list[dict[str, Any]],
    official: list[dict[str, Any]],
    zone: nbn_api.Zone,
    now: datetime,
    *,
    me_reported_down: bool,
) -> Nearby:
    homes, suburbs = 0, []
    if zone.lat is not None and zone.lng is not None:
        mine = (grid_centre(zone.lat), grid_centre(zone.lng))
        for a in alerts:
            try:
                lat, lng, n = float(a["lat"]), float(a["lng"]), int(a.get("devices") or 0)
            except (KeyError, TypeError, ValueError):
                continue
            if me_reported_down and (round(lat, 3), round(lng, 3)) == mine:
                n -= 1  # that cell counts this home too
            if n > 0 and _km(zone.lat, zone.lng, lat, lng) <= NEARBY_KM:
                homes += n
                sub = str(a.get("suburb") or "").strip()
                if sub and sub not in suburbs:
                    suburbs.append(sub)
    sources = []
    utc_now = now.astimezone(UTC)
    for o in official:
        start = _when(o.get("start_at"))
        open_ = o.get("end_at") is None and o.get("duration_h") is None
        if not (open_ and start and utc_now - start < OPEN_MAX_AGE):
            continue
        if zone.postcode and zone.postcode in (o.get("postcodes") or []):
            name = {"nbnco": "NBN Co", "tpg": "TPG", "abb": "Aussie BB"}.get(
                str(o.get("source")), "register"
            )
            if name not in sources:
                sources.append(name)
    return Nearby(homes, tuple(suburbs[:3]), tuple(sources))


def neighbourhood(
    base_url: str, state_file: Path, loc_id: str, now: datetime, *, me_reported_down: bool
) -> Nearby | None:
    """Read public community alerts and official outages around this home. Never raises."""
    try:
        state = CommunityState.load(state_file)
        if _refresh_zone(state, loc_id, now):
            state.save(state_file)
        if state.zone is None:
            return None
        base = base_url.rstrip("/")
        alerts = niquests.get(f"{base}/api/alerts", timeout=15)
        alerts.raise_for_status()
        official: list[dict[str, Any]] = []
        try:
            r = niquests.get(f"{base}/api/official?days=30", timeout=15)
            r.raise_for_status()
            official = r.json().get("outages") or []
        except niquests.RequestException as e:
            print(f"official outages unavailable: {redact(e)}", file=sys.stderr)
        return nearby_from(
            alerts.json().get("alerts") or [],
            official,
            state.zone,
            now,
            me_reported_down=me_reported_down,
        )
    except Exception as e:  # noqa: BLE001 - the neighbourhood view must never break monitoring
        print(f"neighbourhood check failed: {type(e).__name__}: {redact(e)}", file=sys.stderr)
        return None


def _refresh_zone(state: CommunityState, loc_id: str, now: datetime) -> bool:
    stale = state.zone_checked is None or now - state.zone_checked > ZONE_TTL
    if state.zone is None or stale:
        z = nbn_api.zone(loc_id)
        if z is not None:
            state.zone, state.zone_checked = z, now
            return True
    return False


def send_report(base_url: str, report: dict[str, Any]) -> bool:
    try:
        niquests.post(
            f"{base_url.rstrip('/')}/api/report", json=report, timeout=10
        ).raise_for_status()
        return True
    except niquests.RequestException as e:
        print(f"community report failed: {redact(e)}", file=sys.stderr)
        return False


def report_cycle(
    base_url: str,
    state_file: Path,
    loc_id: str,
    status: nbn_api.NbnStatus,
    router: Observation | None,
    speed: SpeedState | None,
    *,
    recovery_watch: bool,
    now: datetime,
) -> bool:
    """Send one report (refreshing the zone weekly). Never raises."""
    try:
        ensure_device_id(state_file)
        state = CommunityState.load(state_file)
        _refresh_zone(state, loc_id, now)
        report = build_report(
            state, status, router, speed, now, watch_loc_id=loc_id if recovery_watch else None
        )
        sent = report is not None and send_report(base_url, report)
        if sent:
            state.last_sent = now
        state.save(state_file)
        return sent
    except Exception as e:  # noqa: BLE001 - reporting must never break monitoring
        print(f"community report error: {redact(e)}", file=sys.stderr)
        return False
