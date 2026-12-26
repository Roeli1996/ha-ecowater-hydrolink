"""Init for Ecowater Hydrolink Custom integration."""
import logging
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import (
    CONF_REGION, DOMAIN, PLATFORMS, REGION_EU,
    SCAN_INTERVAL_MINUTES, valid_interval,
)
from .coordinator import EcowaterCoordinator

_LOGGER = logging.getLogger(__name__)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate version 1 entries without changing existing region selections."""
    if entry.version > 2:
        return False
    if entry.version == 1:
        data, options = dict(entry.data), dict(entry.options)
        data.setdefault(CONF_REGION, REGION_EU)
        for values in (data, options):
            if SCAN_INTERVAL_MINUTES in values:
                values[SCAN_INTERVAL_MINUTES] = valid_interval(values[SCAN_INTERVAL_MINUTES])
        hass.config_entries.async_update_entry(
            entry, data=data, options=options, version=2, minor_version=1
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Ecowater Hydrolink Custom from a config entry."""
    coordinator = EcowaterCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    entry.async_on_unload(entry.add_update_listener(update_listener))

    return True

async def update_listener(hass: HomeAssistant, entry: ConfigEntry):
    """Reload integration when options are changed."""
    _LOGGER.debug("update_listener: options changed for entry %s, reloading", entry.entry_id)
    await hass.config_entries.async_reload(entry.entry_id)

async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id)

    return unload_ok
