"""
SensPanel / DIBL FarmHub Live IoT Client (senspanel_client.py)
- Authenticates directly to OpenRemote / Keycloak on master.senspanel.com (realm: dibl-iot).
- Fetches live 7-in-1 Soil NPK & Substrate Sensor readings (VWC %, Temp C, EC uS/cm, pH, N, P, K)
  directly from the FarmHub asset when the physical OLED/LCD screen is damaged or unreadable.
- Supports all 4 RS-485 NPK probe ports (01..04), auto-detecting the active connected probe,
  and handles both long firmware keys (moisture01, temperature01, n-nitrogen01, ...) and
  legacy short keys (m01, t01, n01, ...).
- Uses only httpx (already installed in container) + stdlib.
"""

import json
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import httpx

from . import field_data_db as fdb

# In-memory token cache keyed by (host, realm, username)
_TOKEN_CACHE: Dict[Tuple[str, str, str], Dict[str, Any]] = {}


def clear_token_cache() -> None:
    _TOKEN_CACHE.clear()


def _parse_float(raw: Any) -> Optional[float]:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or s in ("--", "-", "null", "None", "NaN", "nan"):
        return None
    try:
        val = float(s)
        if val != val:  # NaN check
            return None
        return val
    except (TypeError, ValueError):
        return None


def _parse_attr_map(attr_obj: Any) -> Tuple[Dict[str, Any], Optional[int]]:
    """Extract dict value and optional epoch-ms timestamp from an OpenRemote attribute object."""
    if not isinstance(attr_obj, dict):
        return {}, None
    ts = attr_obj.get("timestamp")
    raw_val = attr_obj.get("value")
    if isinstance(raw_val, str) and (raw_val.startswith("{") or raw_val.startswith("[")):
        try:
            parsed = json.loads(raw_val)
            if isinstance(parsed, dict):
                return parsed, ts
        except Exception:
            return {}, ts
    if isinstance(raw_val, dict):
        return raw_val, ts
    # Some APIs flatten attributes directly as dicts
    if "value" not in attr_obj:
        return attr_obj, ts
    return {}, ts


def parse_farmhub_asset_payload(
    asset_json: Dict[str, Any],
    requested_port: int = 0,
    parameter_key: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Parse an OpenRemote FarmHub asset JSON into standardized PhD Field Data keys.

    Mapping (verified against FarmHub prototype_03 firmware npk_soil_sensor.cpp & auto_provisioning.cpp):
      moisture01 / m01        -> hh_soil_vwc_pct   (%)
      temperature01 / t01     -> hh_soil_temp_c    (C)
      ec01                    -> hh_soil_ec_uscm   (uS/cm)
      ph01                    -> hh_soil_ph        (pH)
      n-nitrogen01 / n01      -> hh_soil_n_mgkg    (mg/kg)
      p-phosphorus01 / p01    -> hh_soil_p_mgkg    (mg/kg)
      k-potassium01 / k01     -> hh_soil_k_mgkg    (mg/kg)
    """
    attrs = asset_json.get("attributes") or {}
    npk_map, npk_ts = _parse_attr_map(attrs.get("NPKData"))
    sys_map, sys_ts = _parse_attr_map(attrs.get("SystemData"))
    env_map, env_ts = _parse_attr_map(attrs.get("EnvData"))

    ports_data: Dict[int, Dict[str, float]] = {}
    available_ports: List[int] = []

    for port_idx in (1, 2, 3, 4):
        p2 = f"{port_idx:02d}"
        candidates = {
            "hh_soil_vwc_pct": (f"moisture{p2}", f"m{p2}"),
            "hh_soil_temp_c": (f"temperature{p2}", f"t{p2}"),
            "hh_soil_ec_uscm": (f"ec{p2}",),
            "hh_soil_ph": (f"ph{p2}",),
            "hh_soil_n_mgkg": (f"n-nitrogen{p2}", f"n{p2}"),
            "hh_soil_p_mgkg": (f"p-phosphorus{p2}", f"p{p2}"),
            "hh_soil_k_mgkg": (f"k-potassium{p2}", f"k{p2}"),
        }
        port_vals: Dict[str, float] = {}
        for phd_key, key_options in candidates.items():
            for k_opt in key_options:
                if k_opt in npk_map:
                    v = _parse_float(npk_map.get(k_opt))
                    if v is not None:
                        port_vals[phd_key] = round(v, 3)
                        break
        ports_data[port_idx] = port_vals
        if port_vals:
            available_ports.append(port_idx)

    # Choose port: explicit requested_port (1..4), or auto-pick first port with live data
    port_used: Optional[int] = None
    if requested_port in (1, 2, 3, 4):
        port_used = requested_port
    elif available_ports:
        port_used = available_ports[0]
    else:
        port_used = 1

    extra_fields: Dict[str, float] = dict(ports_data.get(port_used, {}))

    # Determine primary value for 1-by-1 mode
    primary_value: Optional[float] = None
    if parameter_key and parameter_key in extra_fields:
        primary_value = extra_fields[parameter_key]
    elif extra_fields:
        # Prefer VWC, then EC, then pH, then first available
        for pref in (
            "hh_soil_vwc_pct",
            "hh_soil_ec_uscm",
            "hh_soil_ph",
            "hh_soil_temp_c",
            "hh_soil_n_mgkg",
            "hh_soil_p_mgkg",
            "hh_soil_k_mgkg",
        ):
            if pref in extra_fields:
                primary_value = extra_fields[pref]
                break

    system_data = {
        "name": sys_map.get("Name") or asset_json.get("name") or "FarmHub",
        "heartbeat": sys_map.get("Heartbeat") or "",
        "uptime": sys_map.get("Uptime") or "",
        "rssi": sys_map.get("NetworkStrength") or "",
        "board_temp_c": _parse_float(env_map.get("temperature0") or env_map.get("t0")),
        "board_rh_pct": _parse_float(env_map.get("humidity0") or env_map.get("h0")),
        "light_lux": _parse_float(env_map.get("light")),
        "npk_timestamp_ms": npk_ts,
        "system_timestamp_ms": sys_ts or env_ts,
    }

    has_probe_data = len(extra_fields) > 0
    hb_note = f"Heartbeat: {system_data['heartbeat']}" if system_data["heartbeat"] else "Live"
    rssi_note = f"RSSI: {system_data['rssi']} dBm" if system_data["rssi"] else ""
    meta_parts = [p for p in (hb_note, rssi_note) if p]

    if has_probe_data:
        msg = (
            f"Fetched {len(extra_fields)} live FarmHub 7-in-1 readings from "
            f"{system_data['name']} (Port {port_used:02d}"
            + (f" • {' | '.join(meta_parts)}" if meta_parts else "")
            + ")."
        )
    else:
        msg = (
            f"Connected to {system_data['name']}"
            + (f" ({' | '.join(meta_parts)})" if meta_parts else "")
            + f", but Port {port_used:02d} currently reports '--' (no 7-in-1 soil probe plugged in or probe still stabilizing)."
        )

    return {
        "status": "ok" if has_probe_data else "no_probe_data",
        "asset_id": asset_json.get("id") or "",
        "asset_name": system_data["name"],
        "port_used": port_used,
        "available_ports": available_ports,
        "ports_data": {str(k): v for k, v in ports_data.items()},
        "primary_value": primary_value,
        "ai_value": primary_value,
        "extra_fields": extra_fields,
        "system_data": system_data,
        "instrument_detected": f"SensPanel FarmHub ({system_data['name']} P{port_used:02d})",
        "instrument_type": "dibl_farmhub_7in1",
        "verification_status": "iot_direct",
        "ai_model": "senspanel_farmhub_iot",
        "screen_time": system_data["heartbeat"] or None,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "message": msg,
    }


async def _get_access_token(
    client: httpx.AsyncClient,
    host: str,
    realm: str,
    username: str,
    password: str,
    force_refresh: bool = False,
) -> str:
    cache_key = (host, realm, username)
    now = time.time()
    cached = _TOKEN_CACHE.get(cache_key)
    if not force_refresh and cached and cached.get("expires_at", 0) > now + 30:
        return cached["access_token"]

    token_url = f"{host}/auth/realms/{realm}/protocol/openid-connect/token"
    form_data = {
        "client_id": "openremote",
        "grant_type": "password",
        "username": username,
        "password": password,
    }
    resp = await client.post(
        token_url,
        data=form_data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    if resp.status_code != 200:
        detail = resp.text[:240].strip()
        raise RuntimeError(
            f"SensPanel login failed (HTTP {resp.status_code}) for '{username}' on {host}: {detail}"
        )
    data = resp.json()
    access_token = data.get("access_token")
    if not access_token:
        raise RuntimeError("SensPanel login response did not include an access_token.")
    expires_in = int(data.get("expires_in") or 300)
    _TOKEN_CACHE[cache_key] = {
        "access_token": access_token,
        "expires_at": now + max(60, expires_in),
    }
    return access_token


async def list_senspanel_assets() -> Dict[str, Any]:
    """List all assets linked to the configured SensPanel account."""
    cfg = fdb.get_senspanel_settings(include_secrets=True)
    if not cfg.get("password"):
        return {
            "status": "not_configured",
            "assets": [],
            "message": "SensPanel password is not saved yet. Open Settings (⚙️) and enter your SensPanel password once.",
        }

    host = cfg["host"]
    realm = cfg["realm"]
    username = cfg["username"]
    password = cfg["password"]

    async with httpx.AsyncClient(timeout=15.0) as client:
        token = await _get_access_token(client, host, realm, username, password)
        url = f"{host}/api/{realm}/asset/user/current"
        resp = await client.get(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
        if resp.status_code == 401:
            token = await _get_access_token(client, host, realm, username, password, force_refresh=True)
            resp = await client.get(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
        if resp.status_code != 200:
            raise RuntimeError(f"Failed to list SensPanel assets (HTTP {resp.status_code}): {resp.text[:200]}")

        raw_assets = resp.json()
        assets_out = []
        for a in raw_assets if isinstance(raw_assets, list) else []:
            sys_map, _ = _parse_attr_map((a.get("attributes") or {}).get("SystemData"))
            assets_out.append({
                "id": a.get("id"),
                "name": a.get("name") or sys_map.get("Name") or "Unnamed Device",
                "type": a.get("type") or "",
                "heartbeat": sys_map.get("Heartbeat") or "",
                "rssi": sys_map.get("NetworkStrength") or "",
            })
        return {
            "status": "ok",
            "assets": assets_out,
            "count": len(assets_out),
        }


async def fetch_live_farmhub_reading(
    parameter_key: Optional[str] = None,
    port: Optional[int] = None,
    asset_id_override: Optional[str] = None,
) -> Dict[str, Any]:
    """Fetch live 7-in-1 Soil NPK data directly from the SensPanel FarmHub IoT server."""
    cfg = fdb.get_senspanel_settings(include_secrets=True)
    if not cfg.get("password"):
        return {
            "status": "not_configured",
            "asset_id": cfg.get("asset_id") or "",
            "asset_name": cfg.get("asset_name") or "Atauni Horticulture Lab",
            "extra_fields": {},
            "primary_value": None,
            "ai_value": None,
            "message": "SensPanel IoT password is not configured yet. Open Settings (⚙️) to save your SensPanel password.",
        }

    host = cfg["host"]
    realm = cfg["realm"]
    username = cfg["username"]
    password = cfg["password"]
    asset_id = (asset_id_override or cfg.get("asset_id") or "").strip()
    if not asset_id:
        return {
            "status": "not_configured",
            "extra_fields": {},
            "primary_value": None,
            "ai_value": None,
            "message": "SensPanel Asset ID is not configured. Open Settings (⚙️) and select your FarmHub device.",
        }

    req_port = port if port in (0, 1, 2, 3, 4) else int(cfg.get("default_port") or 0)

    async with httpx.AsyncClient(timeout=15.0) as client:
        token = await _get_access_token(client, host, realm, username, password)
        url = f"{host}/api/{realm}/asset/{asset_id}"
        resp = await client.get(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
        if resp.status_code == 401:
            token = await _get_access_token(client, host, realm, username, password, force_refresh=True)
            resp = await client.get(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
        if resp.status_code != 200:
            raise RuntimeError(
                f"SensPanel asset fetch failed (HTTP {resp.status_code}) for asset {asset_id}: {resp.text[:220]}"
            )
        asset_json = resp.json()

    return parse_farmhub_asset_payload(
        asset_json=asset_json,
        requested_port=req_port,
        parameter_key=parameter_key,
    )
