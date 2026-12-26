"""Offline regression cases for an environment with Home Assistant installed."""

from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import voluptuous as vol
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.ecowater_hydrolink_custom import (
    api, async_migrate_entry, config_flow, coordinator,
)
from custom_components.ecowater_hydrolink_custom.binary_sensor import EcoWaterBinarySensor


def response(status, body=None):
    context = MagicMock()
    context.__aenter__.return_value = SimpleNamespace(
        status=status, json=AsyncMock(return_value=body)
    )
    return context


def make_coordinator(*responses):
    """Isolate the update logic from scheduling, storage and real HTTP."""
    obj = object.__new__(coordinator.EcowaterCoordinator)
    obj.entry = SimpleNamespace(data={"username": "fixture", "password": "dummy"})
    obj.session = Mock()
    obj.session.request.side_effect = responses
    obj.region = "US"
    obj.token = "old"
    obj.device_id = "42"
    obj.unit_system = "metric"
    obj._store = Mock()
    obj._previous_total = obj._last_date = None
    obj._daily_total = obj._water_used_last_regen = 0.0
    obj._prev_regen = False
    return obj


class RegressionTests(IsolatedAsyncioTestCase):
    async def test_renew_on_detail_401(self):
        obj = make_coordinator(
            response(204), response(401), response(200, {"access_token": "new"}),
            response(204), response(200, {"device": {"id": 42}}),
        )
        await obj._async_update_data()
        calls = obj.session.request.call_args_list
        self.assertEqual(len(calls), 5)
        self.assertTrue(all(c.kwargs["allow_redirects"] is False for c in calls))
        self.assertEqual(calls[-1].kwargs["headers"]["Authorization"], "Bearer new")
        self.assertTrue(calls[-1].args[1].endswith("/devices/42/detail-or-summary"))

    async def test_repeated_401_stops(self):
        obj = make_coordinator(response(401), response(200, {"token": "new"}), response(401))
        with self.assertRaises(ConfigEntryAuthFailed):
            await obj._async_update_data()
        self.assertIsNone(obj.token)
        self.assertEqual(obj.session.request.call_count, 3)

    async def test_login_errors_never_echo_response(self):
        for status, error in ((307, UpdateFailed), (308, UpdateFailed),
                              (401, ConfigEntryAuthFailed), (200, UpdateFailed)):
            obj = make_coordinator(response(status, {"private": "sentinel"}))
            with self.assertRaises(error) as caught:
                await api.authenticate(obj.session, "EU", "fixture", "dummy")
            self.assertNotIn("sentinel", str(caught.exception))
            self.assertIs(obj.session.request.call_args.kwargs["allow_redirects"], False)
            self.assertEqual(obj.session.request.call_count, 1)

    async def test_missing_or_malformed_alert_is_unknown(self):
        obj = make_coordinator()
        result = await obj._parse_device_data({})
        for key in ("salt_alert", "leak_alert", "error_alert", "alarm_beeping"):
            self.assertIsNone(result[key])
        sensor = SimpleNamespace(coordinator=SimpleNamespace(data={"other": True}),
                                 _data_key="leak_alert")
        self.assertIsNone(EcoWaterBinarySensor.is_on.fget(sensor))
        for raw, expected in ((False, False), (1, True), ("false", None), (None, None)):
            status = {"flow_monitor_alert": raw}
            device = {"enriched_data": {"water_treatment": {"water_treatment_status": status}}}
            self.assertIs((await obj._parse_device_data(device))["leak_alert"], expected)

    async def test_wrong_device_rejected(self):
        obj = make_coordinator(response(204), response(200, {"device": {"id": 7}}))
        with self.assertRaises(UpdateFailed):
            await obj._async_update_data()

    async def test_discovery_renews_and_restores_first_device(self):
        obj = make_coordinator(
            response(401), response(200, {"token": "new"}),
            response(200, {"data": [{"id": 42}, {"id": 7}]}),
        )
        obj.device_id = None
        obj._store.async_load = AsyncMock(return_value={
            "device_id": "42", "unit_system": "metric", "previous_total": 123,
        })
        data = await obj._async_update_data()
        self.assertEqual(obj.device_id, "42")
        self.assertEqual(obj._previous_total, 123)
        self.assertIsNone(data["calculated_daily_use"])
        self.assertEqual(obj.session.request.call_count, 3)

    async def test_wake_failure_still_fetches_details(self):
        obj = make_coordinator(response(503), response(200, {"device": {"id": "42"}}))
        await obj._async_update_data()
        self.assertEqual(obj.session.request.call_count, 2)

    async def test_missing_regen_status_does_not_end_cycle(self):
        obj = make_coordinator()
        obj._prev_regen = True
        obj._water_at_regen_start = 10
        data = await obj._parse_device_data({
            "properties": {"total_outlet_water_gals": {"converted_value": 12}},
            "enriched_data": {"water_treatment": None},
        })
        self.assertIsNone(data["is_regenerating"])
        self.assertTrue(obj._prev_regen)
        self.assertEqual(obj._water_at_regen_start, 10)

    async def test_unit_switch_restores_both_counters(self):
        obj = make_coordinator()
        stored = {"device_id": "42", "unit_system": "imperial",
                  "daily_total": 2, "previous_total": 100}
        obj._store.async_load = AsyncMock(return_value=stored)
        await obj.async_restore_daily_usage()
        self.assertAlmostEqual(obj._daily_total, 7.570823568)
        self.assertAlmostEqual(obj._previous_total, 378.5411784)
        obj._save_daily_usage()
        saved = obj._store.async_delay_save.call_args.args[0]()
        self.assertEqual(saved["unit_system"], "metric")
        self.assertEqual(saved["device_id"], "42")
        obj.unit_system = "imperial"
        obj._store.async_load.return_value = saved
        await obj.async_restore_daily_usage()
        self.assertAlmostEqual(obj._previous_total, 100)
        self.assertAlmostEqual(obj._daily_total, 2)

    async def test_legacy_and_unrelated_storage_ignored(self):
        for extra in ({}, {"unit_system": "metric", "device_id": "7"}):
            obj = make_coordinator()
            obj._store.async_load = AsyncMock(return_value={"previous_total": 123, **extra})
            await obj.async_restore_daily_usage()
            self.assertIsNone(obj._previous_total)

    async def test_migration_and_interval_bounds(self):
        hass = Mock()
        entry = SimpleNamespace(version=1, data={}, options={"scan_interval_minutes": -1})
        self.assertTrue(await async_migrate_entry(hass, entry))
        kwargs = hass.config_entries.async_update_entry.call_args.kwargs
        self.assertEqual(kwargs["version"], 2)
        self.assertEqual(kwargs["data"]["region"], "EU")
        self.assertEqual(kwargs["options"]["scan_interval_minutes"], 5)
        for minutes in (-1, 0, 1441):
            with self.assertRaises(vol.Invalid):
                config_flow.INTERVAL(minutes)
        for minutes in (1, 1440):
            self.assertEqual(config_flow.INTERVAL(minutes), minutes)

    async def test_reauth_keeps_account_and_region(self):
        flow = Mock()
        entry = flow._get_reauth_entry.return_value
        entry.data = {"region": "US", "username": "fixture"}
        validate = AsyncMock(return_value=None)
        with patch.object(config_flow, "_validate_login", validate):
            await config_flow.EcowaterConfigFlow.async_step_reauth_confirm(
                flow, {"password": "dummy"}
            )
        validate.assert_awaited_once_with(flow.hass, "US", "fixture", "dummy")
        flow.async_update_reload_and_abort.assert_called_once_with(
            entry, data_updates={"password": "dummy"}
        )

    async def test_reauth_failure_leaves_entry_unchanged(self):
        flow = Mock()
        flow._get_reauth_entry.return_value.data = {"region": "EU", "username": "fixture"}
        with patch.object(config_flow, "_validate_login", AsyncMock(return_value="invalid_auth")):
            await config_flow.EcowaterConfigFlow.async_step_reauth_confirm(
                flow, {"password": "dummy"}
            )
        self.assertEqual(flow.async_show_form.call_args.kwargs["errors"], {"base": "invalid_auth"})
        flow.async_update_reload_and_abort.assert_not_called()
