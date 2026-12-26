"""Coordinator for Ecowater Hydrolink Custom integration.

This module handles all API communication, data fetching, and periodic updates.
It acts as the central data hub for the integration.
"""

import logging
from datetime import date, timedelta

from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .api import Unauthorized, authenticate, device_path, request
from .const import (
    DOMAIN,
    CONF_REGION,
    REGION_EU,
    CONF_USERNAME,
    CONF_PASSWORD,
    CONF_UNIT_SYSTEM,
    UNIT_METRIC,
    valid_interval,
    UNIT_IMPERIAL,
    SCAN_INTERVAL_MINUTES,
    DEFAULT_SCAN_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)

# The API reports avg_salt_per_regen_lbs a thousand times larger than the
# average implied by total_salt_use_lbs / total_regens, so it arrives in
# thousandths of a pound rather than pounds.
AVG_SALT_PER_REGEN_SCALE = 1000

STORAGE_VERSION = 1
# Writes are debounced because the accumulator changes on every poll, but the
# value only has to survive a restart.
STORAGE_SAVE_DELAY = 60


class EcowaterCoordinator(DataUpdateCoordinator):
    """Coordinator for periodically fetching Ecowater data.

    This class extends DataUpdateCoordinator and handles:
    - Authentication and token renewal
    - Device ID discovery
    - Wake‑up calls to /live endpoint
    - Data retrieval from /detail-or-summary
    - Unit system and language awareness
    - Calculation of daily usage from total water used
    - Calculation of water used in the last regeneration cycle
    """

    def __init__(self, hass, entry):
        """Initialize the coordinator.

        Args:
            hass: HomeAssistant instance
            entry: ConfigEntry containing user configuration
        """
        self.entry = entry

        # Region selection (default to EU if not set)
        self.region = entry.data.get(CONF_REGION, REGION_EU)

        # Unit system (metric/imperial) – taken from options, falling back to data
        self.unit_system = entry.options.get(
            CONF_UNIT_SYSTEM, entry.data.get(CONF_UNIT_SYSTEM, UNIT_METRIC)
        )

        # Store the Home Assistant language (first two letters) for unit translations
        self.language = hass.config.language[:2]

        _LOGGER.debug(
            "Coordinator unit_system = %s, language = %s (from options: %s, from data: %s)",
            self.unit_system,
            self.language,
            entry.options.get(CONF_UNIT_SYSTEM),
            entry.data.get(CONF_UNIT_SYSTEM),
        )

        self.device_id = None

        # Variables for calculated daily usage (derived from total_water_used)
        self._previous_total = None   # Last known total water value
        self._daily_total = 0.0       # Accumulated usage since midnight
        self._last_date = None        # Date of the last update (used for reset)

        # These accumulate across polls, so they have to outlive a restart or an
        # options change; both tear the coordinator down and would otherwise
        # zero the running day.
        self._store = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.daily_usage"
        )

        # Variables for water used in the last regeneration
        self._prev_regen = False           # Previous regeneration state (True/False)
        self._water_at_regen_start = None  # Total water at start of regeneration
        self._water_used_last_regen = 0.0  # Water used in the last regeneration cycle

        # Update interval (in minutes) – from options, falling back to data
        interval = entry.options.get(
            SCAN_INTERVAL_MINUTES,
            entry.data.get(SCAN_INTERVAL_MINUTES, DEFAULT_SCAN_INTERVAL)
        )
        interval = valid_interval(interval)
        _LOGGER.debug(
            "Coordinator for region %s, unit system %s, update interval: %s minutes -> %s",
            self.region, self.unit_system, interval, timedelta(minutes=interval)
        )

        # Initialize the base DataUpdateCoordinator
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=entry,
            update_interval=timedelta(minutes=interval)
        )

        self.token = None
        self.session = async_get_clientsession(hass)
        _LOGGER.debug("Coordinator initialized")

    async def async_restore_daily_usage(self):
        """Reload the daily-usage accumulator saved by a previous run.

        Restore after discovery so only the same device can reuse a baseline.
        """
        stored = await self._store.async_load()
        # Untagged legacy totals have no reliable device or unit identity.
        if not isinstance(stored, dict) or stored.get("device_id") != self.device_id:
            return
        unit = stored.get("unit_system")
        if unit not in (UNIT_METRIC, UNIT_IMPERIAL):
            _LOGGER.debug("No stored daily usage found, starting fresh")
            return

        try:
            stored_date = stored.get("date")
            self._last_date = date.fromisoformat(stored_date) if stored_date else None
            self._daily_total = float(stored.get("daily_total", 0.0))
            previous_total = stored.get("previous_total")
            self._previous_total = (
                float(previous_total) if previous_total is not None else None
            )
            if unit != self.unit_system:
                # Hydrolink reports US gallons.
                factor = 3.785411784 if unit == UNIT_IMPERIAL else 1 / 3.785411784
                self._daily_total *= factor
                if self._previous_total is not None:
                    self._previous_total *= factor
        except (TypeError, ValueError):
            # A corrupt store must not block setup; the day simply restarts.
            _LOGGER.warning("Stored daily usage unreadable, ignoring it")
            self._last_date = None
            self._daily_total = 0.0
            self._previous_total = None
            return

    def _save_daily_usage(self):
        """Queue a debounced write of the daily-usage accumulator."""
        self._store.async_delay_save(
            lambda: {
                "device_id": self.device_id,
                "unit_system": self.unit_system,
                "date": self._last_date.isoformat() if self._last_date else None,
                "daily_total": self._daily_total,
                "previous_total": self._previous_total,
            },
            STORAGE_SAVE_DELAY,
        )

    async def _parse_device_data(self, device):
        """Extract sensor data from a device object.

        This method processes the raw device JSON (from either /devices or /detail-or-summary)
        and builds a dictionary of sensor values.

        Args:
            device: Device object as returned by the API

        Returns:
            dict: Mapped sensor data ready for use by sensor entities.
        """
        props = device.get("properties") or {}
        enriched = device.get("enriched_data") or {}
        wt = enriched.get("water_treatment") or {}
        wts = wt.get("water_treatment_status") or {}
        dealership = device.get("dealership") or {}

        # Helper to safely extract a property value (e.g., "value" field)
        def get_prop_value(key, subkey="value", default=None):
            prop = props.get(key) or {}
            return prop.get(subkey, default)

        # Helper to safely extract the converted (metric) value
        def get_prop_converted(key, default=None):
            prop = props.get(key) or {}
            return prop.get("converted_value", default)

        # Helper to rescale a raw API value that is reported in sub-units
        def _scaled(value, divisor):
            if value is None:
                return None
            return round(value / divisor, 2)

        # Helper to get the appropriate measurement based on the selected unit system
        def get_measurement(prop_key, default=None):
            if self.unit_system == UNIT_METRIC:
                return get_prop_converted(prop_key, default)
            else:
                return get_prop_value(prop_key, "value", default)

        def alert(value):
            if type(value) in (bool, int) and value in (0, 1):
                return bool(value)
            return None

        regen_status = wt.get("regeneration_status")

        # Build the main data dictionary
        data = {
            "last_update": dt_util.now(),
            "salt_level_percent": wt.get("salt_level_percent"),
            "salt_level_rounded": (wt.get("salt_level") or {}).get("salt_level_percent_rounded"),
            "out_of_salt_days": get_prop_value("out_of_salt_estimate_days"),
            "low_salt_trip_days": get_prop_value("low_salt_trip_level_days"),
            "service_reminder": wts.get("service_reminder_message"),

            # Unit‑dependent fields (metric/imperial)
            "water_used_today": get_measurement("gallons_used_today"),
            "total_water_used": get_measurement("total_outlet_water_gals"),
            "water_available": get_measurement("treated_water_avail_gals"),
            "current_flow": get_measurement("current_water_flow_gpm"),
            "avg_daily_use": get_measurement("avg_daily_use_gals"),
            "avg_salt_per_regen": _scaled(
                get_measurement("avg_salt_per_regen_lbs"),
                AVG_SALT_PER_REGEN_SCALE,
            ),

            # Other fields (not unit‑sensitive)
            "hardness": get_prop_value("hardness_grains"),
            "total_regens": get_prop_value("total_regens"),
            "manual_regens": get_prop_value("manual_regens"),
            "days_since_regen": wt.get("days_since_last_recharge") or get_prop_value("days_since_last_regen"),
            "avg_days_between_regens": get_prop_value("avg_days_between_regens"),
            "model": wt.get("model") or get_prop_value("model_description"),
            "serial": device.get("serial_number"),
            "software_version": get_prop_value("base_software_version"),
            "rssi": wt.get("rf_signal_strength_dbm"),
            "wifi_ssid": wt.get("wifi_ssid_name"),
            "days_in_operation": get_prop_value("days_in_operation"),
            "power_outages": get_prop_value("power_outage_count"),
            "dealer_name": dealership.get("name"),
            "dealer_phone": dealership.get("phone_number"),
            "is_regenerating": regen_status != "none" if regen_status else None,
            "salt_alert": alert(wts.get("salt_level_alert")),
            "leak_alert": alert(wts.get("flow_monitor_alert")),
            "error_alert": alert(wts.get("error_code_alert")),
            "alarm_beeping": alert(get_prop_value("alarm_is_beeping")),
        }

        # Rock removed since last regeneration – store both metric and imperial values
        rock_metric = get_prop_converted("rock_removed_since_rech_lbs")
        rock_imperial = get_prop_value("rock_removed_since_rech_lbs")
        data["rock_removed_since_regen"] = rock_metric if self.unit_system == UNIT_METRIC else rock_imperial
        data["rock_removed_since_regen_metric"] = rock_metric
        data["rock_removed_since_regen_imperial"] = rock_imperial

        # Total rock removed – both metric and imperial
        total_rock_metric = get_prop_converted("total_rock_removed_lbs")
        total_rock_imperial = get_prop_value("total_rock_removed_lbs")
        data["total_rock_removed"] = total_rock_metric if self.unit_system == UNIT_METRIC else total_rock_imperial
        data["total_rock_removed_metric"] = total_rock_metric
        data["total_rock_removed_imperial"] = total_rock_imperial

        # Total salt used – both metric and imperial
        total_salt_metric = get_prop_converted("total_salt_use_lbs")
        total_salt_imperial = get_prop_value("total_salt_use_lbs")
        data["total_salt_use"] = total_salt_metric if self.unit_system == UNIT_METRIC else total_salt_imperial
        data["total_salt_use_metric"] = total_salt_metric
        data["total_salt_use_imperial"] = total_salt_imperial

        # ----- Calculated daily usage -----
        # This is an alternative to the sometimes delayed "water_used_today" from the cloud.
        # It accumulates the difference of total_water_used between updates and resets at midnight.
        current_total = data.get("total_water_used")
        if current_total is not None:
            now = dt_util.now()
            # Reset at midnight
            if self._last_date is None:
                self._last_date = now.date()
                self._daily_total = 0.0
            elif self._last_date != now.date():
                self._daily_total = 0.0
                self._last_date = now.date()

            # If we have a previous total, compute the delta and add to daily total
            if self._previous_total is not None:
                delta = current_total - self._previous_total
                # Ignore negative delta (could happen if counter resets)
                if delta > 0:
                    self._daily_total += delta
                elif delta < 0:
                    _LOGGER.warning("Water meter decreased, resetting baseline")
            # Store current total for next time
            self._previous_total = current_total

            self._save_daily_usage()
            data["calculated_daily_use"] = self._daily_total
        else:
            data["calculated_daily_use"] = None

        # ----- Water used in the last regeneration -----
        # This calculates the amount of water consumed during the most recent regeneration cycle.
        # It uses the transition of the 'is_regenerating' flag to capture total water at start and end.
        current_regen = data.get("is_regenerating", False)
        current_total_water = data.get("total_water_used")

        if current_total_water is not None and current_regen is not None:
            # Regeneration started: transition False -> True
            if not self._prev_regen and current_regen:
                self._water_at_regen_start = current_total_water

            # Regeneration ended: transition True -> False
            elif self._prev_regen and not current_regen:
                if self._water_at_regen_start is not None:
                    self._water_used_last_regen = current_total_water - self._water_at_regen_start
                    if self._water_used_last_regen < 0:
                        self._water_used_last_regen = 0.0
                    self._water_at_regen_start = None
                else:
                    _LOGGER.warning("Regeneration ended but start value missing")

            # Update previous state for next run
            self._prev_regen = current_regen

        # Store the calculated value (already in the current unit system)
        data["water_used_in_last_regen"] = self._water_used_last_regen

        _LOGGER.debug("Data assembled (unit system: %s)", self.unit_system)
        return data

    async def _fetch_data(self):
        """Use the first listed device on setup, then refresh that device."""
        if self.device_id is None:
            result = await request(
                self.session, self.region, "/devices?all=false&per_page=200", token=self.token
            )
            devices = result.get("data")
            if not isinstance(devices, list) or not devices or not isinstance(devices[0], dict):
                raise UpdateFailed("No valid Hydrolink device found")
            device = devices[0]
            device_path(device.get("id"))
            self.device_id = str(device["id"])
            await self.async_restore_daily_usage()
            return await self._parse_device_data(device)

        path = device_path(self.device_id)
        try:
            await request(self.session, self.region, path + "/live", token=self.token, wake=True)
        except UpdateFailed:
            _LOGGER.warning("Hydrolink wake-up failed, requesting details anyway")

        result = await request(
            self.session, self.region, path + "/detail-or-summary", token=self.token
        )
        device = result.get("device")
        if not isinstance(device, dict) or device_path(device.get("id")) != path:
            raise UpdateFailed("Missing or mismatched Hydrolink device")
        return await self._parse_device_data(device)

    async def _async_update_data(self):
        """Retry once with a fresh token, then request user reauthentication."""
        for attempt in range(2):
            if not self.token:
                self.token = await authenticate(
                    self.session, self.region,
                    self.entry.data[CONF_USERNAME], self.entry.data[CONF_PASSWORD],
                )
            try:
                return await self._fetch_data()
            except Unauthorized:
                self.token = None
                if attempt:
                    raise ConfigEntryAuthFailed("Hydrolink token rejected") from None
