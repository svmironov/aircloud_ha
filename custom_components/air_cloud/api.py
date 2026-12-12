from __future__ import annotations

import asyncio
import calendar
import json
import logging
import math
import re
import uuid
from datetime import datetime
from typing import Any

import aiohttp
from aiohttp import WSMsgType

from .const import (
    HOST_API,
    SYS_TYPE_G_PAC,
    SYS_TYPE_G_RAC,
    SYS_TYPE_YUTAMPO,
    URN_AUTH,
    URN_CONTROL_PAC_STATUS,
    URN_CONTROL_STATUS,
    URN_CONTROL_YUTAMPO_STATUS,
    URN_ENERGY_ALL_RACS,
    URN_ENERGY_CONSUMPTION_SUMMARY,
    URN_ENERGY_SETTINGS,
    URN_FROST_WASH,
    URN_RAC_CONFIGURATION,
    URN_REFRESH_TOKEN,
    URN_WHO,
    URN_WSS,
    USER_AGENT,
)

_LOGGER = logging.getLogger(__name__)

NO_HUMIDITY_VALUE: int = 2_147_483_647
ENERGY_SUMMARY_CACHE_SECONDS: float = 3600.0
ENERGY_SUMMARY_RATE_LIMIT_SECONDS: float = 1800.0

DEFAULT_POWER = "OFF"
DEFAULT_MODE = "COOLING"
DEFAULT_FAN_SPEED = "AUTO"
DEFAULT_FAN_SWING = "OFF"

FAN_SPEED_ORDER: tuple[str, ...] = (
    "AUTO",
    "LV1",
    "LV2",
    "LV3",
    "LV4",
    "LV5",
    "LV6",
    "LVA",
    "NOWIND",
)

def _fan_sort_key(speed: str) -> int:
    try:
        return FAN_SPEED_ORDER.index(speed.upper())
    except ValueError:
        return len(FAN_SPEED_ORDER)


def get_current_month_date_range() -> tuple[str, str]:
    now = datetime.now()
    start_date = now.strftime("%Y-%m-01")
    _, last_day = calendar.monthrange(now.year, now.month)
    end_date = f"{now.year:04d}-{now.month:02d}-{last_day:02d}"
    return start_date, end_date


def get_current_year_date_range() -> tuple[str, str]:
    now = datetime.now()
    return f"{now.year:04d}-01-01", f"{now.year:04d}-12-31"


class AirCloudAuthenticationError(RuntimeError):
    """An authentication response did not contain a usable token pair."""


class AirCloudApi:
    def __init__(self, login: str, password: str) -> None:
        self._login = login.strip() if isinstance(login, str) else str(login or "")
        self._password = password.strip() if isinstance(password, str) else str(password or "")
        self._token: str | None = None
        self._ref_token: str | None = None
        self._last_token_update: datetime = datetime.now()
        self._auth_lock = asyncio.Lock()
        self._auth_generation = 0
        self._device_cache: dict[int, dict[str, Any]] = {}
        self._device_family: dict[int, int] = {}
        self._legacy_rac_off_device_ids: set[int] = set()
        self._rac_config_cache: dict[str, dict[str, Any]] = {}
        self._energy_summary_cache: dict[tuple[int, str, str], dict[str, Any]] = {}
        self._energy_summary_timestamps: dict[tuple[int, str, str], float] = {}
        self._energy_summary_rate_limited_until: dict[int, float] = {}
        self._session = aiohttp.ClientSession()

        self._update_locks: dict[int, asyncio.Lock] = {}
        self._update_timestamps: dict[int, float] = {}
        self._energy_summary_locks: dict[int, asyncio.Lock] = {}

    def _get_update_lock(self, family_id: int) -> asyncio.Lock:
        if family_id not in self._update_locks:
            self._update_locks[family_id] = asyncio.Lock()
        return self._update_locks[family_id]

    def _get_energy_summary_lock(self, family_id: int) -> asyncio.Lock:
        if family_id not in self._energy_summary_locks:
            self._energy_summary_locks[family_id] = asyncio.Lock()
        return self._energy_summary_locks[family_id]

    async def validate_credentials(self) -> bool:
        if not self._login or not self._password:
            _LOGGER.error("AirCloud: failed to validate credentials: username and password cannot be empty")
            return False
        try:
            await self._refresh_token(forced=True)
            return True
        except Exception as exc: 
            _LOGGER.error("AirCloud: failed to validate credentials: %s", exc)
            return False

    async def _authenticate(self) -> None:
        """Sign in while the caller holds _auth_lock."""
        payload: dict[str, str] = {"password": self._password}
        if "@" in self._login:
            payload["email"] = self._login
        else:
            payload["mobileNumber"] = re.sub(r"[^\d+]", "", self._login)

        async with self._session.post(
            HOST_API + URN_AUTH,
            json=payload,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
        ) as resp:
            if resp.status != 200:
                error_state = None
                try:
                    error_data = await resp.json(content_type=None)
                    if isinstance(error_data, dict):
                        error_state = error_data.get("errorState")
                except Exception:
                    pass

                if error_state:
                    hint = ""
                    if error_state == "UNKNOWN_USER":
                        hint = " (account not found; check email/phone or account region)"
                    elif error_state == "Invalid UserId Or Password":
                        hint = " (incorrect password)"
                    elif error_state == "USER_NOT_VERIFIED":
                        hint = " (account email/phone not verified)"
                    elif "LOCK" in error_state:
                        hint = " (account locked due to failed login attempts)"

                    _LOGGER.error(
                        "AirCloud sign-in failed (status %s): %s%s",
                        resp.status,
                        error_state,
                        hint,
                    )
                    raise aiohttp.ClientResponseError(
                        resp.request_info,
                        resp.history,
                        status=resp.status,
                        message=f"{resp.reason or 'Unauthorized'} ({error_state})",
                        headers=resp.headers,
                    )
                resp.raise_for_status()

            try:
                data = await resp.json(content_type=None)
            except ValueError:
                raise AirCloudAuthenticationError("AirCloud sign-in returned invalid JSON") from None
        self._update_tokens(data)
        _LOGGER.debug("AirCloud: authenticated, token obtained")

    def _update_tokens(self, data: Any) -> None:
        """Validate both credentials before replacing either stored token."""
        if not isinstance(data, dict) or any(
            not isinstance(data.get(key), str) or not data[key].strip()
            for key in ("token", "refreshToken")
        ):
            raise AirCloudAuthenticationError("AirCloud authentication returned an invalid token pair")
        self._token, self._ref_token = data["token"], data["refreshToken"]
        self._last_token_update = datetime.now()
        self._auth_generation += 1

    async def _refresh_token(self, *, forced: bool = False) -> None:
        generation = self._auth_generation
        async with self._auth_lock:
            # Another caller may already have replaced the rejected token.
            if forced and generation != self._auth_generation:
                return
            if self._token is None or self._ref_token is None or forced:
                await self._authenticate()
                return

            age = (datetime.now() - self._last_token_update).total_seconds()
            if age <= 300:
                return

            _LOGGER.debug("AirCloud: token older than 5 min, refreshing")
            try:
                async with self._session.post(
                    HOST_API + URN_REFRESH_TOKEN,
                    headers={
                        "Authorization": f"Bearer {self._ref_token}",
                        "isRefreshToken": "true",
                        "User-Agent": USER_AGENT,
                        "Accept": "application/json",
                        "Content-Type": "application/json",
                    },
                ) as resp:
                    resp.raise_for_status()
                    data = await resp.json(content_type=None)
                self._update_tokens(data)
            except aiohttp.ClientResponseError as exc:
                if exc.status not in (401, 403):
                    raise
            except (ValueError, AirCloudAuthenticationError):
                pass
            else:
                _LOGGER.debug("AirCloud: token refreshed")
                return

            _LOGGER.warning("AirCloud: refresh rejected or malformed; signing in again")
            # Keep this outside the refresh try block: a failed login is not retried.
            await self._authenticate()

    async def load_family_ids(self) -> list[int]:
        await self._refresh_token()
        async with self._session.get(
            HOST_API + URN_WHO,
            headers=self._headers(),
        ) as resp:
            resp.raise_for_status()
            data = await resp.json(content_type=None)
        return [item["familyId"] for item in data]

    async def load_climate_data(self, family_id: int, force: bool = False) -> list[dict[str, Any]]:
        now = asyncio.get_running_loop().time()
        last_update = self._update_timestamps.get(family_id, 0.0)
        if not force and (now - last_update) < 15.0:
            return self._get_cached_family_devices(family_id)

        lock = self._get_update_lock(family_id)
        async with lock:
            now = asyncio.get_running_loop().time()
            last_update = self._update_timestamps.get(family_id, 0.0)
            if not force and (now - last_update) < 15.0:
                return self._get_cached_family_devices(family_id)

            if self._session.closed:
                return []

            await self._refresh_token()

            try:
                async with self._session.ws_connect(
                    URN_WSS,
                    timeout=aiohttp.ClientTimeout(total=60),
                    headers={"User-Agent": USER_AGENT},
                ) as ws:
                    await ws.send_str(self._build_stomp_connect(family_id))
                    raw = await self._recv_stomp_message(ws, family_id)
            except Exception as exc: 
                _LOGGER.warning("AirCloud: WebSocket error: %s", exc)
                return self._get_cached_family_devices(family_id)

            if not raw:
                return self._get_cached_family_devices(family_id)

            _LOGGER.debug("AirCloud: received WS data for family %s", family_id)
            json_part = "{" + raw.partition("{")[2].replace("\0", "")
            try:
                struct = json.loads(json_part)
            except json.JSONDecodeError as exc:
                _LOGGER.warning("AirCloud: failed to parse WS JSON: %s", exc)
                return self._get_cached_family_devices(family_id)

            devices: list[dict[str, Any]] = struct.get("data") or []
            for device in devices:
                dev_id = device.get("id")
                if dev_id is not None:
                    self._device_cache[dev_id] = device
                    self._device_family[dev_id] = family_id

            self._update_timestamps[family_id] = asyncio.get_running_loop().time()
            return devices

    def get_fresh_cached_devices(self, family_id: int, max_age: float) -> list[dict[str, Any]] | None:
        """Return cached devices for a family if refreshed within max_age seconds, else None."""
        last_update = self._update_timestamps.get(family_id)
        if last_update is None or asyncio.get_running_loop().time() - last_update > max_age:
            return None
        return self._get_cached_family_devices(family_id)

    def _get_cached_family_devices(self, family_id: int) -> list[dict[str, Any]]:
        return [
            dev for dev_id, dev in self._device_cache.items()
            if self._device_family.get(dev_id) == family_id
        ]

    def _build_stomp_connect(self, family_id: int) -> str:
        return (
            "CONNECT\naccept-version:1.1,1.2\nheart-beat:10000,10000\n"
            "Authorization:Bearer {token}\n\n\0\n"
            "SUBSCRIBE\nid:{sub_id}\ndestination:/notification/{fid}/{fid}\nack:auto\n\n\0"
        ).format(token=self._token, sub_id=uuid.uuid4(), fid=family_id)

    async def _recv_stomp_message(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        family_id: int,
        *,
        depth: int = 0,
    ) -> str | None:
        for _ in range(10):
            try:
                msg = await asyncio.wait_for(ws.receive(), timeout=10)
            except asyncio.TimeoutError:
                return None

            if msg.type == WSMsgType.TEXT:
                if msg.data.startswith("CONNECTED") and "user-name:" not in msg.data:
                    if depth >= 1:
                        _LOGGER.error("AirCloud: re-auth loop detected, giving up")
                        return None
                    _LOGGER.warning("AirCloud: WS auth failed, re-authenticating")
                    await ws.close()
                    await self._refresh_token(forced=True)
                    async with self._session.ws_connect(
                        URN_WSS,
                        timeout=aiohttp.ClientTimeout(total=60),
                        headers={"User-Agent": USER_AGENT},
                    ) as new_ws:
                        await new_ws.send_str(self._build_stomp_connect(family_id))
                        return await self._recv_stomp_message(new_ws, family_id, depth=depth + 1)

                if msg.data.startswith("MESSAGE") and "{" in msg.data:
                    return msg.data

            elif msg.type == WSMsgType.CLOSED:
                return None

        return None

    async def load_energy_consumption_summary(
        self,
        family_id: int,
        from_date: str | None = None,
        to_date: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        if from_date is None or to_date is None:
            from_date, to_date = get_current_month_date_range()

        cache_key = (family_id, from_date, to_date)
        now = asyncio.get_running_loop().time()
        cached = self._energy_summary_cache.get(cache_key)
        last_update = self._energy_summary_timestamps.get(cache_key, 0.0)
        rate_limited_until = self._energy_summary_rate_limited_until.get(family_id, 0.0)

        if not force:
            if now < rate_limited_until:
                return cached or {}
            if cached and (now - last_update) < ENERGY_SUMMARY_CACHE_SECONDS:
                return cached

        lock = self._get_energy_summary_lock(family_id)
        async with lock:
            now = asyncio.get_running_loop().time()
            cached = self._energy_summary_cache.get(cache_key)
            last_update = self._energy_summary_timestamps.get(cache_key, 0.0)
            rate_limited_until = self._energy_summary_rate_limited_until.get(family_id, 0.0)

            if not force:
                if now < rate_limited_until:
                    return cached or {}
                if cached and (now - last_update) < ENERGY_SUMMARY_CACHE_SECONDS:
                    return cached

            if self._session.closed:
                return cached or {}

            await self._refresh_token()

            try:
                async with self._session.post(
                    f"{HOST_API}{URN_ENERGY_CONSUMPTION_SUMMARY}?familyId={family_id}",
                    headers=self._headers(),
                    json={"from": from_date, "to": to_date},
                ) as resp:
                    if resp.status == 429:
                        retry_after = _retry_after_seconds(resp.headers.get("Retry-After"))
                        self._energy_summary_rate_limited_until[family_id] = (
                            asyncio.get_running_loop().time() + retry_after
                        )
                        _LOGGER.warning(
                            "AirCloud: energy summary rate limited for family %s, retrying in %.0f seconds",
                            family_id,
                            retry_after,
                        )
                        return cached or {}

                    resp.raise_for_status()
                    data = await resp.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                _LOGGER.warning(
                    "AirCloud: failed to load energy summary for family %s: %s",
                    family_id,
                    exc,
                )
                return cached or {}

            if not isinstance(data, dict):
                data = {}

            data.setdefault("from", from_date)
            data.setdefault("to", to_date)

            self._energy_summary_cache[cache_key] = data
            self._energy_summary_timestamps[cache_key] = asyncio.get_running_loop().time()
            self._energy_summary_rate_limited_until.pop(family_id, None)
            return data

    async def load_energy_all_racs(self, family_id: int) -> list[dict[str, Any]]:
        """Fetch all RACs energy configuration status."""
        if self._session.closed:
            return []
        await self._refresh_token()
        try:
            async with self._session.get(
                f"{HOST_API}{URN_ENERGY_ALL_RACS}?familyId={family_id}",
                headers=self._headers(),
            ) as resp:
                if resp.status == 429:
                    return []
                resp.raise_for_status()
                data = await resp.json(content_type=None)
                if isinstance(data, dict):
                    return data.get("allRacList") or []
                return []
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            _LOGGER.warning(
                "AirCloud: failed to load all RACs energy status for family %s: %s",
                family_id,
                exc,
            )
            return []

    async def save_energy_cost_settings(self, family_id: int, rac_ids: list[int]) -> bool:
        """Save selected RACs for energy consumption tracking."""
        if self._session.closed:
            return False
        await self._refresh_token()
        try:
            async with self._session.post(
                HOST_API + URN_ENERGY_SETTINGS,
                headers=self._headers(),
                json={"familyId": family_id, "racIds": rac_ids},
            ) as resp:
                resp.raise_for_status()
                return True
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            _LOGGER.warning(
                "AirCloud: failed to save energy cost settings for family %s: %s",
                family_id,
                exc,
            )
            return False

    async def load_rac_configuration(self, cloud_ids: list[str]) -> list[dict[str, Any]]:
        unique = list(dict.fromkeys(cid for cid in cloud_ids if cid))
        if not unique:
            return []
        await self._refresh_token()
        async with self._session.post(
            HOST_API + URN_RAC_CONFIGURATION,
            headers=self._headers(),
            json=unique,
        ) as resp:
            resp.raise_for_status()
            configs: list[dict[str, Any]] = await resp.json(content_type=None)
        for cfg in configs or []:
            cid = cfg.get("cloudId")
            if cid:
                self._rac_config_cache[cid] = cfg
        return configs or []

    def get_cached_rac_config(self, cloud_id: str | None) -> dict[str, Any] | None:
        return self._rac_config_cache.get(cloud_id) if cloud_id else None

    def set_legacy_rac_off_device_ids(self, device_ids: list[int]) -> None:
        """Enable the experimental OFF payload only for explicitly selected devices."""
        self._legacy_rac_off_device_ids = {int(device_id) for device_id in device_ids}

    def get_rac_device_options(self) -> dict[str, str]:
        """Return cached RAC choices without making configuration UI network calls."""
        return {
            str(device_id): f"{device.get('name', device_id)} ({device_id})"
            for device_id, device in self._device_cache.items()
            if _get_sys_type(device) == SYS_TYPE_G_RAC
        }

    async def execute_command(
        self,
        device_id: int,
        family_id: int,
        power: str,
        temperature: float,
        mode: str,
        fan_speed: str,
        fan_swing: str,
        humidity: int,
    ) -> None:
        if self._session.closed:
            raise RuntimeError("AirCloud session is closed")

        await self._refresh_token()

        snapshot = self._device_cache.get(device_id) or {}
        sys_type = _get_sys_type(snapshot)

        if sys_type == SYS_TYPE_G_PAC:
            await self._execute_gpac_command(device_id, family_id, snapshot, power, temperature, mode, fan_speed)
        elif sys_type == SYS_TYPE_YUTAMPO:
            await self._execute_yutampo_command(device_id, family_id, snapshot, power, temperature, mode)
        else:
            await self._execute_rac_command(device_id, family_id, snapshot, power, temperature, mode, fan_speed, fan_swing, humidity)

    async def _execute_rac_command(
        self,
        device_id: int,
        family_id: int,
        snapshot: dict[str, Any],
        power: str,
        temperature: float,
        mode: str,
        fan_speed: str,
        fan_swing: str,
        humidity: int,
    ) -> None:
        humidity_str = str(humidity) if humidity < NO_HUMIDITY_VALUE else "0"

        payload: dict[str, Any] = {
            "power": power,
            "mode": mode,
            "fanSpeed": fan_speed,
            "fanSwing": fan_swing,
            "humidity": humidity_str,
            "iduTemperature": temperature,
            "relativeTemperature": _compute_relative_temperature(temperature, mode, snapshot),
        }

        if (
            device_id in self._legacy_rac_off_device_ids
            and _get_sys_type(snapshot) == SYS_TYPE_G_RAC
            and power == "OFF"
        ):
            # Reported on a Brazilian installation; not a country-wide API rule.
            if not math.isfinite(temperature):
                raise ValueError("Legacy RAC OFF requires a finite target temperature")
            payload["iduTemperature"] = int(round(temperature))
            payload["adjustSwing"] = 0 if fan_swing == "OFF" else 1

        url = f"{HOST_API}{URN_CONTROL_STATUS}/{device_id}?familyId={family_id}"
        await self._put(url, payload)
        self._device_cache[device_id] = {**snapshot, **payload, "id": device_id}

    async def _execute_gpac_command(
        self,
        device_id: int,
        family_id: int,
        snapshot: dict[str, Any],
        power: str,
        temperature: float,
        mode: str,
        fan_speed: str,
    ) -> None:
        payload: dict[str, Any] = {
            "id": device_id,
            "buzz": False,
            "power": power,
            "mode": mode,
            "fanSpeed": fan_speed,
            "iduTemperature": temperature,
            "sysType": _get_sys_type(snapshot) or SYS_TYPE_G_PAC,
            "vendorThingId": snapshot.get("vendorThingId", ""),
            "iduIndexPosition": snapshot.get("iduIndexPosition", snapshot.get("indexPosition", 0)),
            "ENFS": snapshot.get("enableFanSpeed", snapshot.get("ENFS", 0)),
            "fanD": snapshot.get("fanDirection", snapshot.get("FanD", 0)),
            "setTAutoC": snapshot.get("setTempDuelCool", snapshot.get("SetTAutoC", temperature)),
            "setTAutoH": snapshot.get("setTempDuelHeat", snapshot.get("SetTAutoH", temperature)),
        }
        url = f"{HOST_API}{URN_CONTROL_PAC_STATUS}/{device_id}?familyId={family_id}"
        await self._put(url, payload)
        self._device_cache[device_id] = {**snapshot, **payload}

    async def _execute_yutampo_command(
        self,
        device_id: int,
        family_id: int,
        snapshot: dict[str, Any],
        power: str,
        temperature: float,
        mode: str,
    ) -> None:
        payload: dict[str, Any] = {
            "id": device_id,
            "sysType": _get_sys_type(snapshot) or SYS_TYPE_YUTAMPO,
            "power": power,
            "mode": mode,
            "iduTemperature": int(round(temperature)),
            "boost": snapshot.get("boost", "OFF"),
            "boostTemperature": snapshot.get("boostTemperature", int(round(temperature))),
        }
        url = f"{HOST_API}{URN_CONTROL_YUTAMPO_STATUS}/{device_id}?familyId={family_id}"
        await self._put(url, payload)
        self._device_cache[device_id] = {**snapshot, **payload}

    async def execute_frost_wash(self, device_id: int, family_id: int) -> None:
        if self._session.closed:
            return

        await self._refresh_token()
        snapshot = self._device_cache.get(device_id) or {}
        
        # The Android app sends the entire DetailedIduModel snapshot as payload
        payload: dict[str, Any] = {**snapshot}
        # The endpoint requires familyId in the query string
        url = f"{HOST_API}{URN_FROST_WASH}/{device_id}?familyId={family_id}"
        
        await self._put(url, payload)

    async def _put(self, url: str, payload: dict[str, Any]) -> None:
        _LOGGER.debug("AirCloud: PUT %s  payload=%s", url, payload)
        async with self._session.put(url, headers=self._headers(), json=payload) as resp:
            body = await resp.text()
            _LOGGER.debug("AirCloud: response status=%s body=%s", resp.status, body[:500])
            if resp.status >= 400:
                _LOGGER.error(
                    "AirCloud: command failed status=%s url=%s payload=%s body=%s",
                    resp.status, url, payload, body,
                )
                error_detail = None
                try:
                    error_json = json.loads(body)
                    if isinstance(error_json, dict):
                        error_detail = (
                            error_json.get("stackTrace")
                            or error_json.get("message")
                            or error_json.get("error")
                        )
                except Exception:
                    pass

                message = resp.reason or "Command failed"
                if error_detail:
                    message = f"{message} ({error_detail})"

                raise aiohttp.ClientResponseError(
                    resp.request_info,
                    resp.history,
                    status=resp.status,
                    message=message,
                    headers=resp.headers,
                )
            resp.raise_for_status()

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    async def close_session(self) -> None:
        await self._session.close()

def _get_sys_type(snapshot: dict[str, Any]) -> int | None:
    val = snapshot.get("SysType", snapshot.get("sysType"))
    try:
        return int(val)
    except (TypeError, ValueError):
        return None

def _retry_after_seconds(value: str | None) -> float:
    if value is None:
        return ENERGY_SUMMARY_RATE_LIMIT_SECONDS
    try:
        return max(float(value), ENERGY_SUMMARY_CACHE_SECONDS)
    except ValueError:
        return ENERGY_SUMMARY_RATE_LIMIT_SECONDS

def _compute_relative_temperature(
    absolute_temperature: float,
    mode: str,
    snapshot: dict[str, Any],
) -> float:
    if mode == "AUTO":
        rel = snapshot.get("relativeTemperature", 0)
        try:
            return float(rel)
        except (TypeError, ValueError):
            return 0.0
    return 0.0

def build_mode_settings_map(rac_config: dict[str, Any] | None) -> dict[str, Any]:
    if not rac_config:
        return {}
    result: dict[str, Any] = {}
    for mode_data in rac_config.get("racOperationModes", []):
        mode = str(mode_data.get("mode") or "").upper()
        if not mode:
            continue
        enable_settings = mode_data.get("enableSettings") or {}
        enabled_fan_speeds = [
            str(k).upper()
            for k, v in sorted(
                (mode_data.get("enableFanSpeed") or {}).items(),
                key=lambda item: _fan_sort_key(item[0]),
            )
            if v
        ]
        default_fan_candidates = [
            str(k).upper()
            for k, v in sorted(
                (mode_data.get("defaultFanSpeed") or {}).items(),
                key=lambda item: _fan_sort_key(item[0]),
            )
            if v
        ]
        result[mode] = {
            "mode": mode,
            "temperature_setting": str(mode_data.get("temperatureSetting", "ABSOLUTE")).upper(),
            "min_temperature": float(mode_data.get("minTemperature", 16.0)),
            "max_temperature": float(mode_data.get("maxTemperature", 32.0)),
            "default_temperature": float(mode_data.get("defaultTemperature", 24.0)),
            "reference_temperature": float(mode_data.get("referenceTemperature", 0.0)),
            "min_humidity": (float(mode_data["minHumidity"]) if mode_data.get("minHumidity") is not None else None),
            "max_humidity": (float(mode_data["maxHumidity"]) if mode_data.get("maxHumidity") is not None else None),
            "default_humidity": int(float(mode_data.get("defaultHumidity", 0))),
            "temperature_enabled": bool(enable_settings.get("temperature", True)),
            "humidity_enabled": bool(enable_settings.get("humidity", False)),
            "fan_enabled": bool(enable_settings.get("fan", True)),
            "swing_enabled": bool(enable_settings.get("swing", True)),
            "enabled_fan_speeds": enabled_fan_speeds,
            "default_fan_speed": (
                default_fan_candidates[0] if default_fan_candidates
                else enabled_fan_speeds[0] if enabled_fan_speeds
                else DEFAULT_FAN_SPEED
            ),
        }
    return result

def get_supported_swing_values(rac_config: dict[str, Any] | None) -> list[str]:
    supported = ["OFF"]
    if not rac_config:
        return supported
    swing = rac_config.get("swing") or {}
    if swing.get("VERTICAL"):
        supported.append("VERTICAL")
    if swing.get("HORIZONTAL"):
        supported.append("HORIZONTAL")
    if swing.get("VERTICAL") and swing.get("HORIZONTAL"):
        supported.append("BOTH")
    return supported
