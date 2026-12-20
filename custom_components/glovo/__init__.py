"""The Glovo integration."""

from __future__ import annotations

import logging

from homeassistant.core import HomeAssistant

from . import glovo
from .const import CONF_TOKEN, DOMAIN, PLATFORMS
from .coordinator import GlovoConfigEntry, GlovoDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)


def _async_migrate_unique_id(hass: HomeAssistant, entry: GlovoConfigEntry) -> None:
    """Replace the legacy unique id (None or the domain) with the account id.

    Entries created before multi-account support used a fixed unique id, which
    defeats duplicate detection. The account id is read offline from the stored
    token, so this works even when the token itself is no longer accepted.
    """
    if entry.unique_id not in (None, DOMAIN):
        return
    account_id = glovo.get_account_id(entry.data.get(CONF_TOKEN, ""))
    if account_id is None:
        _LOGGER.warning(
            "Could not read the Glovo account id for '%s'; duplicate detection "
            "is unavailable for it. Re-authenticate to fix this",
            entry.title,
        )
        return
    for other in hass.config_entries.async_entries(DOMAIN):
        if other.entry_id != entry.entry_id and other.unique_id == account_id:
            _LOGGER.warning(
                "Glovo entries '%s' and '%s' use the same account. Two entries "
                "refreshing one rotating token will invalidate each other; "
                "remove one of them",
                entry.title,
                other.title,
            )
            return
    hass.config_entries.async_update_entry(entry, unique_id=account_id)


async def async_setup_entry(hass: HomeAssistant, entry: GlovoConfigEntry) -> bool:
    """Set up Glovo from a config entry."""
    # Done before the update listener is registered so it does not trigger a reload.
    _async_migrate_unique_id(hass, entry)
    coordinator = GlovoDataUpdateCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: GlovoConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_update_listener(hass: HomeAssistant, entry: GlovoConfigEntry) -> None:
    """Reload the entry when options change."""
    await hass.config_entries.async_reload(entry.entry_id)
