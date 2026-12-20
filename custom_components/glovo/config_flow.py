"""Config and options flow for the Glovo integration."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector

from . import glovo
from .const import (
    CONF_REFRESH_TOKEN,
    CONF_NAME,
    CONF_SCAN_INTERVAL,
    CONF_TOKEN,
    DEFAULT_NAME,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
)
from .coordinator import GlovoConfigEntry

_LOGGER = logging.getLogger(__name__)

_REFRESH_TOKEN_SELECTOR = selector.TextSelector(
    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
)


def _scan_interval_selector() -> selector.NumberSelector:
    return selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=MIN_SCAN_INTERVAL,
            max=MAX_SCAN_INTERVAL,
            step=1,
            mode=selector.NumberSelectorMode.BOX,
            unit_of_measurement="s",
        )
    )


async def _validate_refresh_token(hass, refresh_token: str) -> tuple[str | None, str | None]:
    """Validate a refresh token. Returns (token_json, error_code)."""
    if refresh_token.strip().startswith("dh:"):
        # /oauth/refresh answers 401 for these, so say why instead of
        # reporting an invalid token.
        return None, "unsupported_token_format"
    try:
        token_json = await hass.async_add_executor_job(
            glovo.build_token_json, refresh_token
        )
    except glovo.GlovoApiError as err:
        if err.status in (400, 401, 403):
            return None, "invalid_auth"
        return None, "cannot_connect"
    except Exception:  # noqa: BLE001 - surface any failure as a flow error
        _LOGGER.exception("Unexpected error validating Glovo refresh token")
        return None, "cannot_connect"
    return token_json, None


def _is_legacy_unique_id(unique_id: str | None) -> bool:
    """Entries created before multi-account support have no real account id."""
    return unique_id in (None, DOMAIN)


async def _default_account_name(
    hass: HomeAssistant, token_json: str, account_id: str
) -> tuple[str, str]:
    """Build a default entry name tied to the account. Returns (name, token_json).

    Uses the account email username (before the "@") when the profile can be fetched, otherwise the
    account id. Never fails: the profile lookup is display-only. The returned
    token JSON must be stored, as the lookup may have rotated the refresh token.
    """
    try:
        email, token_json = await hass.async_add_executor_job(
            glovo.get_profile_email, token_json
        )
    except Exception:  # noqa: BLE001 - cosmetic lookup must never block setup
        _LOGGER.debug("Could not fetch Glovo profile for the default name")
        email = None
    if email:
        return f"{DEFAULT_NAME} ({glovo.email_username(email)})", token_json
    return f"{DEFAULT_NAME} {account_id}", token_json


def _account_in_use(
    hass: HomeAssistant, account_id: str, exclude: ConfigEntry | None = None
) -> bool:
    """Return True when another entry already uses this account id."""
    return any(
        e.unique_id == account_id and (exclude is None or e.entry_id != exclude.entry_id)
        for e in hass.config_entries.async_entries(DOMAIN)
    )


def _check_entry_account(
    hass: HomeAssistant, entry: ConfigEntry, token_json: str
) -> tuple[str | None, str | None]:
    """Check a new token belongs to the account an existing entry tracks.

    Returns (unique_id_to_store, error_code). For legacy entries (no real
    account id yet) the id read from the token is returned so the caller can
    persist it, unless another entry already tracks that account.
    """
    account_id = glovo.get_account_id(token_json)
    if _is_legacy_unique_id(entry.unique_id):
        if account_id is None:
            return None, None  # nothing to compare against; keep legacy state
        if _account_in_use(hass, account_id, exclude=entry):
            return None, "account_in_use"
        return account_id, None
    if account_id is None:
        return None, "cannot_identify_account"
    if account_id != entry.unique_id:
        return None, "wrong_account"
    return None, None


class _ValidatedTokenMixin:
    """Reuse a validated token when the same form is submitted again.

    Validating exchanges the pasted refresh token, which can invalidate it. If
    a later check fails and the form is shown again, the already validated
    token JSON is used instead of exchanging the pasted token a second time.
    """

    hass: HomeAssistant
    _validated: tuple[str, str] | None = None  # (pasted token, token_json)

    async def _async_validate_token(
        self, pasted: str
    ) -> tuple[str | None, str | None]:
        """Validate a pasted token, or return the result of an earlier call."""
        pasted = pasted.strip()
        if self._validated is not None and self._validated[0] == pasted:
            return self._validated[1], None
        token_json, error = await _validate_refresh_token(self.hass, pasted)
        if token_json is not None and error is None:
            self._validated = (pasted, token_json)
        return token_json, error

    def _remember_token_json(self, pasted: str, token_json: str) -> None:
        """Replace the stored result after the token was rotated again."""
        self._validated = (pasted.strip(), token_json)


class GlovoConfigFlow(_ValidatedTokenMixin, ConfigFlow, domain=DOMAIN):
    """Handle the Glovo config flow."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: GlovoConfigEntry) -> GlovoOptionsFlow:
        """Return the options flow handler."""
        return GlovoOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}
        if user_input is not None:
            token_json, error = await self._async_validate_token(
                user_input[CONF_REFRESH_TOKEN]
            )
            if error:
                errors["base"] = error
            else:
                # One entry per Glovo account; dedupe on the account id.
                account_id = glovo.get_account_id(token_json)
                if account_id is None:
                    errors["base"] = "cannot_identify_account"
                else:
                    # Dedupe on the account first, so re-adding an account never
                    # reports a misleading name clash.
                    await self.async_set_unique_id(account_id)
                    self._abort_if_unique_id_configured()
                    # Blank name -> tie it to the account, e.g.
                    # "Glovo (jane.doe)" or "Glovo 69769802".
                    name = (user_input.get(CONF_NAME) or "").strip()
                    if not name:
                        name, token_json = await _default_account_name(
                            self.hass, token_json, account_id
                        )
                        # The profile lookup may have rotated the token again.
                        self._remember_token_json(
                            user_input[CONF_REFRESH_TOKEN], token_json
                        )
                    if name.casefold() in {
                        e.title.casefold()
                        for e in self.hass.config_entries.async_entries(DOMAIN)
                    }:
                        errors[CONF_NAME] = "name_exists"
                    else:
                        return self.async_create_entry(
                            title=name,
                            data={CONF_TOKEN: token_json},
                            options={
                                CONF_SCAN_INTERVAL: int(
                                    user_input[CONF_SCAN_INTERVAL]
                                ),
                            },
                        )

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_NAME): str,
                    vol.Required(CONF_REFRESH_TOKEN): _REFRESH_TOKEN_SELECTOR,
                    vol.Required(
                        CONF_SCAN_INTERVAL, default=DEFAULT_SCAN_INTERVAL
                    ): _scan_interval_selector(),
                }
            ),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Handle re-authentication when the token gets rejected."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask the user for a new refresh token."""
        errors: dict[str, str] = {}
        if user_input is not None:
            token_json, error = await self._async_validate_token(
                user_input[CONF_REFRESH_TOKEN]
            )
            if error:
                errors["base"] = error
            else:
                entry = self._get_reauth_entry()
                unique_id, error = _check_entry_account(self.hass, entry, token_json)
                if error:
                    errors["base"] = error
                else:
                    kwargs: dict[str, Any] = {}
                    if unique_id:
                        kwargs["unique_id"] = unique_id
                    return self.async_update_reload_and_abort(
                        entry,
                        data={**entry.data, CONF_TOKEN: token_json},
                        **kwargs,
                    )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {vol.Required(CONF_REFRESH_TOKEN): _REFRESH_TOKEN_SELECTOR}
            ),
            errors=errors,
        )


class GlovoOptionsFlow(_ValidatedTokenMixin, OptionsFlow):
    """Handle Glovo options: scan interval and optional refresh token change."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the options."""
        errors: dict[str, str] = {}
        current_interval = self.config_entry.options.get(
            CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
        )

        if user_input is not None:
            refresh_token = (user_input.get(CONF_REFRESH_TOKEN) or "").strip()
            if refresh_token:
                token_json, error = await self._async_validate_token(refresh_token)
                if error:
                    errors["base"] = error
                else:
                    unique_id, error = _check_entry_account(
                        self.hass, self.config_entry, token_json
                    )
                    if error:
                        errors["base"] = error
                    else:
                        kwargs: dict[str, Any] = {}
                        if unique_id:
                            kwargs["unique_id"] = unique_id
                        self.hass.config_entries.async_update_entry(
                            self.config_entry,
                            data={**self.config_entry.data, CONF_TOKEN: token_json},
                            **kwargs,
                        )
            if not errors:
                return self.async_create_entry(
                    data={CONF_SCAN_INTERVAL: int(user_input[CONF_SCAN_INTERVAL])}
                )

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_SCAN_INTERVAL, default=current_interval
                    ): _scan_interval_selector(),
                    vol.Optional(CONF_REFRESH_TOKEN): _REFRESH_TOKEN_SELECTOR,
                }
            ),
            errors=errors,
        )
