"""Stone Connect heater device.

Wraps the StoneConnectHeater async client. Polls /status on a configurable
interval and reflects state into Homey capabilities. Capability writes
(onoff, target_temperature, boost_duration) are forwarded to the heater
via PUT /setpoint. The full mode enum (Comfort/Eco/Antifreeze/High/Medium/
Low/Manual) is not exposed as a UI capability — it's driven from Homey Flow
via the `set_heater_mode` action registered in the driver.
"""

import sys
from pathlib import Path

# See driver.py — make drivers/heater/lib/ importable so vendored stone_connect
# is reachable.
_LIB = str(Path(__file__).resolve().parent / "lib")
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

import asyncio
from typing import Any, Dict

from homey.device import Device

from stone_connect import (
    Info,
    OperationMode,
    SetpointResponse,
    Status,
    StoneConnectError,
    StoneConnectHeater,
    StoneConnectValidationError,
)


class HeaterDevice(Device):
    # Set_Point > 30 on the heater is interpreted as a boost timer in minutes
    # (max 120), only valid alongside Operative_Mode=BOOST. Values below
    # BOOST_MINUTES_MIN on the slider mean "boost off".
    BOOST_MINUTES_DEFAULT = 120
    BOOST_MINUTES_MIN = 30
    BOOST_MINUTES_MAX = 120

    # Mode used when the user turns the heater on from the UI, when they set a
    # temperature (which is only meaningful in MANUAL), and when boost ends.
    # Other modes are reachable via the `set_heater_mode` flow action.
    DEFAULT_ON_MODE = OperationMode.MANUAL

    # Delay between a PUT /setpoint and the confirmation /status poll. The
    # heater applies writes near-instantly on the happy path; this window lets
    # a slow apply settle before we call it a mismatch and retry.
    POST_WRITE_POLL_DELAY_S = 0.5

    # Consecutive /status failures before alarm_offline fires and the device is
    # marked unavailable. The firmware is known to drop off Wi-Fi periodically
    # (see README) and a single blip shouldn't flap the alarm.
    OFFLINE_THRESHOLD_FAILURES = 2

    async def on_init(self) -> None:
        await super().on_init()

        self._client: StoneConnectHeater | None = None
        self._poll_task: asyncio.Task | None = None
        self._supports_power: bool = False
        self._consecutive_failures: int = 0

        await self._migrate_capabilities()

        self.register_capability_listener("onoff", self._on_onoff)
        self.register_capability_listener(
            "target_temperature", self._on_target_temperature
        )
        self.register_capability_listener("boost_duration", self._on_boost_duration)

        await self._connect()
        self._poll_task = asyncio.create_task(self._poll_loop())

    async def _migrate_capabilities(self) -> None:
        # v1.1.0 dropped the heater_mode picker in favor of onoff + a flow
        # action for the advanced modes.
        if self.has_capability("heater_mode"):
            await self.remove_capability("heater_mode")
        if not self.has_capability("onoff"):
            await self.add_capability("onoff")
        # v1.1.0 replaced the power_boost button with the boost_duration slider.
        if not self.has_capability("boost_duration"):
            await self.add_capability("boost_duration")
            await self.set_capability_value("boost_duration", 0)
        if self.has_capability("power_boost"):
            await self.remove_capability("power_boost")
        # v1.2.0 added alarm_offline to surface Wi-Fi drop-offs.
        if not self.has_capability("alarm_offline"):
            await self.add_capability("alarm_offline")
            await self.set_capability_value("alarm_offline", False)

    async def on_uninit(self) -> None:
        if self._poll_task is not None:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
        if self._client is not None:
            await self._client.close()
            self._client = None
        await super().on_uninit()

    async def on_settings(
        self,
        *,
        old_settings: Dict[str, Any],
        new_settings: Dict[str, Any],
        changed_keys: list,
    ) -> None:
        if any(k in changed_keys for k in ("host", "port")):
            await self._connect()

    async def _connect(self) -> None:
        if self._client is not None:
            await self._client.close()
        settings = self.get_settings()
        self._client = StoneConnectHeater(
            host=settings["host"],
            port=int(settings.get("port") or 443),
        )
        try:
            self._supports_power = await self._client.has_power_measurement_support()
        except StoneConnectError as e:
            self.error(f"could not query power support: {e}")
            self._supports_power = False

    def _poll_interval(self) -> float:
        return float(self.get_settings().get("poll_interval") or 30)

    async def _poll_loop(self) -> None:
        while True:
            try:
                await self._refresh()
                await self._mark_online()
            except asyncio.CancelledError:
                raise
            except StoneConnectError as e:
                self.error(f"poll failed: {e}")
                await self._mark_failure(e)
            except Exception as e:
                self.error(f"unexpected poll error: {e}")
                await self._mark_failure(e)
            await asyncio.sleep(self._poll_interval())

    async def _mark_failure(self, error: Exception) -> None:
        self._consecutive_failures += 1
        if self._consecutive_failures < self.OFFLINE_THRESHOLD_FAILURES:
            return
        try:
            just_went_offline = (
                self.has_capability("alarm_offline")
                and not self.get_capability_value("alarm_offline")
            )
            if just_went_offline:
                await self.set_capability_value("alarm_offline", True)
            await self.set_unavailable(f"Heater unreachable: {error}")
            if just_went_offline:
                message = (
                    f"**{self.get_name()}** is unreachable: {error}"
                )
                try:
                    await self.homey.notifications.create_notification(message)
                except Exception as e:
                    self.error(f"failed to post offline notification: {e}")
                try:
                    card = self.homey.flow.get_device_trigger_card(
                        "WarningRadiator"
                    )
                    await card.trigger(self, {"reason": str(error)}, {})
                except Exception as e:
                    self.error(f"failed to fire WarningRadiator trigger: {e}")
        except Exception as e:
            self.error(f"failed to mark unavailable: {e}")

    async def _mark_online(self) -> None:
        was_offline = self._consecutive_failures >= self.OFFLINE_THRESHOLD_FAILURES
        self._consecutive_failures = 0
        try:
            if self.has_capability("alarm_offline") and self.get_capability_value(
                "alarm_offline"
            ):
                await self.set_capability_value("alarm_offline", False)
            if was_offline:
                await self.set_available()
        except Exception as e:
            self.error(f"failed to mark available: {e}")

    async def _refresh(self) -> None:
        assert self._client is not None
        status = await self._client.get_status()

        in_boost = status.operative_mode == OperationMode.BOOST

        if status.operative_mode is not None:
            await self.set_capability_value(
                "onoff", status.operative_mode != OperationMode.STANDBY
            )

        if status.set_point is not None and not in_boost:
            # During BOOST, Set_Point is the remaining timer in minutes, not
            # the target temperature — don't clobber the slider with it.
            await self.set_capability_value(
                "target_temperature", float(status.set_point)
            )

        if in_boost:
            remaining = int(status.set_point) if status.set_point is not None else 0
            remaining = self._snap_boost_value(remaining)
            await self.set_capability_value("boost_duration", float(remaining))
        else:
            await self.set_capability_value("boost_duration", 0)

        if status.error_code is not None:
            await self.set_capability_value("alarm_generic", status.error_code != 0)

        if self._supports_power:
            if status.power_consumption_watt is not None:
                await self.set_capability_value(
                    "measure_power", float(status.power_consumption_watt)
                )
            # daily_energy is reported in Wh; convert to kWh for meter_power
            if status.daily_energy is not None:
                await self.set_capability_value(
                    "meter_power", float(status.daily_energy) / 1000.0
                )

    def _snap_boost_value(self, minutes: int) -> int:
        # Slider step is 30; snap arbitrary heater-reported values onto the
        # nearest allowed preset so the UI doesn't display an out-of-step tick.
        if minutes < self.BOOST_MINUTES_MIN:
            return 0
        minutes = min(self.BOOST_MINUTES_MAX, minutes)
        return int(round(minutes / 30) * 30)

    async def _put_setpoint(
        self, mode: OperationMode, set_point: float | int
    ) -> tuple[Dict[str, Any], SetpointResponse]:
        # Bypass client.set_temperature_and_mode so the raw response dict is
        # observable — the heater sometimes echoes a body without
        # Operative_Mode / Set_Point and we need the raw keys to diagnose it.
        assert self._client is not None
        raw_info = await self._client._request("GET", "info")
        info = Info.from_dict(raw_info) if isinstance(raw_info, dict) else Info()
        if not info.client_id:
            # The heater sometimes answers /info with just {"Error_Message": ...}
            # (seen when it's in some dormant/error state). A PUT /setpoint
            # without a valid Client_ID is silently dropped by the firmware —
            # fail loudly instead so the retry / notification path can surface it.
            self.error(f"/info returned no Client_ID; raw={raw_info}")
            raise StoneConnectError(
                f"heater /info returned no Client_ID: {raw_info!r}"
            )
        body = {
            "Client_ID": info.client_id,
            "Operative_Mode": mode.value,
            "Set_Point": set_point,
        }
        data = await self._client._request("PUT", "setpoint", body)
        self.log(f"PUT /setpoint request={body} response={data}")
        return data, SetpointResponse.from_dict(data)

    def _state_matches(
        self,
        status: Status,
        requested_mode: OperationMode,
        requested_set_point: float | int,
    ) -> bool:
        if status.operative_mode != requested_mode:
            return False
        # BOOST: Set_Point is remaining minutes and decays; any positive value
        # means boost is running. MANUAL: expect the temperature we asked for.
        # Other modes: mode match is authoritative — the heater picks its own
        # Set_Point (preset temp, 0 for power modes, prior value for standby).
        if requested_mode == OperationMode.BOOST:
            return status.set_point is not None and status.set_point > 0
        if requested_mode == OperationMode.MANUAL:
            return (
                status.set_point is not None
                and abs(float(status.set_point) - float(requested_set_point)) < 0.5
            )
        return True

    async def _write_and_verify(
        self, mode: OperationMode, set_point: float | int
    ) -> None:
        """Send a PUT /setpoint, poll /status to confirm the heater actually
        applied it, retry once on divergence, and post a timeline notification
        with the observed state."""
        assert self._client is not None
        await self._put_setpoint(mode, set_point)
        await asyncio.sleep(self.POST_WRITE_POLL_DELAY_S)
        status = await self._client.get_status()
        retried = False
        if not self._state_matches(status, mode, set_point):
            observed_mode = (
                status.operative_mode.value if status.operative_mode else "?"
            )
            self.log(
                f"observed {observed_mode}/{status.set_point} did not match "
                f"requested {mode.value}/{set_point}; retrying once"
            )
            await self._put_setpoint(mode, set_point)
            await asyncio.sleep(self.POST_WRITE_POLL_DELAY_S)
            status = await self._client.get_status()
            retried = True
        await self._notify_state(mode, set_point, status, retried)

    async def _notify_state(
        self,
        requested_mode: OperationMode,
        requested_set_point: float | int,
        observed: Status,
        retried: bool,
    ) -> None:
        obs_mode = observed.operative_mode.value if observed.operative_mode else "?"
        obs_sp = observed.set_point if observed.set_point is not None else "?"
        matched = self._state_matches(observed, requested_mode, requested_set_point)
        suffix = ""
        if retried and matched:
            suffix = " _(retried)_"
        elif not matched:
            suffix = " _(mismatch)_"
        message = (
            f"**{self.get_name()}** wrote **{requested_mode.value}**/"
            f"**{requested_set_point}** → observed **{obs_mode}**/"
            f"**{obs_sp}**{suffix}"
        )
        try:
            await self.homey.notifications.create_notification(message)
        except Exception as e:
            self.error(f"failed to post timeline notification: {e}")

    async def _send_boost(self, minutes: int | None = None) -> None:
        if minutes is None:
            minutes = self.BOOST_MINUTES_DEFAULT
        minutes = max(self.BOOST_MINUTES_MIN, min(self.BOOST_MINUTES_MAX, int(minutes)))
        await self._write_and_verify(OperationMode.BOOST, minutes)

    async def _cancel_boost(self) -> None:
        # The heater has no explicit "end boost" command; drop back to the
        # default on-mode. Any prior mode set via flow is not preserved — the
        # user can re-trigger it if needed.
        await self._change_mode(self.DEFAULT_ON_MODE)

    async def set_mode(self, mode: OperationMode) -> None:
        """Send an operation-mode change. Used by the driver's flow action."""
        await self._change_mode(mode)

    async def _change_mode(self, mode: OperationMode) -> None:
        # Compute the Set_Point the heater expects for each mode family, then
        # let _write_and_verify do the write+confirm+retry. We avoid the
        # client's set_operation_mode / set_temperature_and_mode wrappers
        # because they read Set_Point from the heater to reuse as a
        # temperature — during BOOST that value is a timer in minutes (e.g.
        # 86) and fails the client's 0-30°C validation. Preset modes source
        # their fixed setpoint from Info; power modes ignore Set_Point (send
        # 0); MANUAL/STANDBY/etc. reuse our target_temperature capability,
        # which the poll loop leaves at the pre-boost value while boost runs.
        assert self._client is not None
        if mode.is_power_mode():
            set_point: float | int = 0
        elif mode.is_preset_mode():
            info = await self._client.get_info()
            preset_temp = mode.get_preset_setpoint(info)
            if preset_temp is None:
                raise ValueError(f"No preset setpoint on device for {mode.value}")
            set_point = preset_temp
        else:
            current_temp = self.get_capability_value("target_temperature")
            set_point = float(current_temp) if current_temp is not None else 20.0
        await self._write_and_verify(mode, set_point)

    async def _on_onoff(
        self, value: bool, opts: Dict[str, Any] | None = None
    ) -> None:
        mode = self.DEFAULT_ON_MODE if value else OperationMode.STANDBY
        await self._change_mode(mode)
        if not value and self.get_capability_value("boost_duration"):
            await self.set_capability_value("boost_duration", 0)

    async def _on_target_temperature(
        self, value: float, opts: Dict[str, Any] | None = None
    ) -> None:
        # Setting a temperature only makes sense in MANUAL — the presets have
        # their own fixed setpoints on the heater.
        try:
            StoneConnectHeater._validate_temperature(value)
        except StoneConnectValidationError as e:
            raise ValueError(str(e))
        await self._write_and_verify(self.DEFAULT_ON_MODE, value)
        # Sending any non-BOOST mode ends the boost timer on the heater; snap
        # the slider back to 0 now so the UI matches without waiting for the
        # next /status poll.
        if self.get_capability_value("boost_duration"):
            await self.set_capability_value("boost_duration", 0)

    async def _on_boost_duration(
        self, value: float, opts: Dict[str, Any] | None = None
    ) -> None:
        minutes = int(value)
        if minutes < self.BOOST_MINUTES_MIN:
            await self._cancel_boost()
        else:
            await self._send_boost(minutes)


homey_export = HeaterDevice
