"""Config flow: provide a session credential and pick the water card."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import timedelta
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.util import dt as dt_util

from .api import (
    MastApiError,
    MastAuthError,
    MastClient,
    MastCompanyError,
    MastConnectionError,
)
from .const import (
    CONF_BILLING_ONLY,
    CONF_CARD,
    CONF_COMPANY_ID,
    CONF_HIGH_RATE,
    CONF_LOW_RATE,
    CONF_RESIDENTS,
    CONF_TOKEN,
    CONF_USER_TOKEN,
    COST_UNIT,
    DEFAULT_COMPANY_ID,
    DEFAULT_HIGH_RATE,
    DEFAULT_LOW_RATE,
    DOMAIN,
)
from .helpers import Card, token_expiry

USER_TOKEN_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


class MastAssetsInvalidError(Exception):
    """MAST explicitly rejected the account's assets during session restore."""


async def _resume_credentials(
    hass: HomeAssistant, card: str, token: str, company: str, user_token: str
) -> dict[str, str]:
    """Validate a resume credential against the existing meter before saving it."""
    client = MastClient(
        async_get_clientsession(hass), token, card, company, user_token=user_token
    )
    await client.async_resume_session()
    if not await client.async_restore_session():
        raise MastAssetsInvalidError
    cards = await client.async_get_cards()
    if not any(item.number == card for item in cards):
        raise MastAuthError("The resumed session cannot access this water card")
    return {
        CONF_TOKEN: client.token,
        CONF_USER_TOKEN: client.user_token,
        CONF_COMPANY_ID: client.company_id,
    }


async def _validate(
    hass: HomeAssistant,
    card: str,
    token: str,
    company: str,
    billing_only: bool = False,
) -> str | None:
    """Return an error key, or None when the credentials work.

    Billing-only corporations have no daily readings (the WaterMeter endpoints
    answer 401 "Company Not valid"), so they are validated against the billing
    endpoint instead. An empty answer is fine there: a new account may not have
    been billed yet.
    """
    expiry = token_expiry(token)
    if expiry is None or expiry <= dt_util.utcnow():
        return "invalid_auth"
    client = MastClient(async_get_clientsession(hass), token, card, company)
    if billing_only:
        try:
            await client.async_get_billing_periods()
        except MastCompanyError:
            return "invalid_company"
        except MastAuthError:
            return "invalid_auth"
        except MastConnectionError:
            return "cannot_connect"
        except MastApiError:
            return "invalid_card"
        return None
    today = dt_util.now().date()
    try:
        readings = await client.async_get_readings(today - timedelta(days=14), today)
    except MastCompanyError:
        return "invalid_company"
    except MastAuthError:
        return "invalid_auth"
    except MastConnectionError:
        return "cannot_connect"
    except MastApiError as err:
        if err.status == 404:
            return "no_data"  # the web app treats 404 as "no readings"
        # The API answers an unknown card number with a generic HTTP 500.
        return "invalid_card"
    return None if readings else "no_data"


class MastConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> MastOptionsFlow:
        return MastOptionsFlow()

    def __init__(self) -> None:
        self._token = ""
        self._user_token = ""
        self._company = DEFAULT_COMPANY_ID
        self._cards: list[Card] = []
        self._companies: list[dict[str, Any]] = []
        self._billing_only = False
        self._entry_data: dict[str, Any] = {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            user_token = user_input.get(CONF_USER_TOKEN, "").strip()
            if not user_token:
                errors["base"] = "session_token_required"
            else:
                client = MastClient(
                    async_get_clientsession(self.hass),
                    "",
                    "",
                    DEFAULT_COMPANY_ID,
                    user_token=user_token,
                )
                cards: list[Card] = []
                billing_only = False
                try:
                    await client.async_resume_session()
                    if (
                        client.companies
                        and len(client.companies) > 1
                        and not any(
                            c.get("isActiveCompany")
                            for c in client.companies
                            if isinstance(c, dict)
                        )
                    ):
                        self._token = client.token
                        self._user_token = client.user_token
                        self._companies = client.companies
                        return await self.async_step_company()
                    if not await client.async_restore_session():
                        errors["base"] = "assets_invalid"
                except MastCompanyError:
                    # Both the WaterMeter and the payer card lists were refused.
                    return self.async_abort(
                        reason="no_water_cards",
                        description_placeholders={"company": client.company_id},
                    )
                except MastAuthError:
                    errors["base"] = "invalid_user_token"
                except MastConnectionError:
                    errors["base"] = "cannot_connect"
                except MastApiError:
                    errors["base"] = "mast_error"
                if errors:
                    return self._show_user_form(errors)
                try:
                    cards = await client.async_get_cards()
                    # Cards that only exist as payer cards mean this corporation
                    # serves billing periods but no daily readings.
                    billing_only = any(c.source == "payer" for c in cards)
                except MastCompanyError:
                    return self.async_abort(
                        reason="no_water_cards",
                        description_placeholders={"company": client.company_id},
                    )
                except MastAuthError:
                    errors["base"] = "invalid_auth"
                except MastConnectionError:
                    errors["base"] = "cannot_connect"
                except MastApiError:
                    cards = []  # fall back to typing the card number by hand
                if not errors:
                    self._token = client.token
                    self._user_token = client.user_token
                    self._company = client.company_id
                    self._cards = cards
                    self._billing_only = billing_only
                    return await self.async_step_card()
        return self._show_user_form(errors)

    def _show_user_form(self, errors: dict[str, str]) -> ConfigFlowResult:
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_USER_TOKEN): USER_TOKEN_SELECTOR,
                }
            ),
            errors=errors,
            description_placeholders={"mast_url": "https://mast.co.il"},
        )

    async def async_step_company(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            company = str(user_input[CONF_COMPANY_ID]).strip()
            client = MastClient(
                async_get_clientsession(self.hass),
                self._token,
                "",
                company,
                user_token=self._user_token,
            )
            cards: list[Card] = []
            billing_only = False
            try:
                if not await client.async_restore_session():
                    errors["base"] = "assets_invalid"
            except MastCompanyError:
                return self.async_abort(
                    reason="no_water_cards",
                    description_placeholders={"company": company},
                )
            except MastAuthError:
                errors["base"] = "invalid_user_token"
            except MastConnectionError:
                errors["base"] = "cannot_connect"
            except MastApiError:
                errors["base"] = "mast_error"
            if errors:
                pass
            else:
                try:
                    cards = await client.async_get_cards()
                    billing_only = any(c.source == "payer" for c in cards)
                except MastCompanyError:
                    return self.async_abort(
                        reason="no_water_cards",
                        description_placeholders={"company": company},
                    )
                except MastAuthError:
                    errors["base"] = "invalid_auth"
                except MastConnectionError:
                    errors["base"] = "cannot_connect"
                except MastApiError:
                    cards = []
            if not errors:
                self._token = client.token
                self._user_token = client.user_token
                self._company = client.company_id
                self._cards = cards
                self._billing_only = billing_only
                return await self.async_step_card()

        schema = vol.Schema(
            {
                vol.Required(CONF_COMPANY_ID): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(
                                value=str(c.get("companyId")),
                                label=str(c.get("companyName") or c.get("companyId")),
                            )
                            for c in self._companies
                            if isinstance(c, dict) and c.get("companyId") is not None
                        ]
                    )
                )
            }
        )
        return self.async_show_form(
            step_id="company",
            data_schema=schema,
            errors=errors,
        )

    async def async_step_card(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is None and len(self._cards) == 1:
            user_input = {CONF_CARD: self._cards[0].number}  # nothing to choose
        if user_input is not None:
            card = str(user_input[CONF_CARD]).strip()
            await self.async_set_unique_id(card)
            self._abort_if_unique_id_configured()
            if error := await _validate(
                self.hass, card, self._token, self._company, self._billing_only
            ):
                errors["base"] = error
            else:
                self._entry_data = {
                    CONF_CARD: card,
                    CONF_TOKEN: self._token,
                    CONF_COMPANY_ID: self._company,
                    CONF_USER_TOKEN: self._user_token,
                    # Only stored when true, so existing entries are unchanged.
                    **({CONF_BILLING_ONLY: True} if self._billing_only else {}),
                }
                if self._billing_only:
                    # No daily readings, so there is no usage to price.
                    return self.async_create_entry(
                        title="MAST water meter", data=self._entry_data
                    )
                return await self.async_step_cost()

        if self._cards:
            schema = vol.Schema(
                {
                    vol.Required(
                        CONF_CARD, default=self._cards[0].number
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(
                                    value=c.number,
                                    label=f"{c.number} {c.address}".strip(),
                                )
                                for c in self._cards
                            ]
                        )
                    )
                }
            )
        else:
            schema = vol.Schema({vol.Required(CONF_CARD): str})
        return self.async_show_form(step_id="card", data_schema=schema, errors=errors)

    async def async_step_cost(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the tariff during setup; Configure changes it later."""
        if user_input is not None:
            return self.async_create_entry(
                title="MAST water meter",
                data=self._entry_data,
                options=_cost_options(user_input),
            )
        return self.async_show_form(step_id="cost", data_schema=_cost_schema({}))

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Update the remembered-session credential for an existing meter."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            user_token = user_input.get(CONF_USER_TOKEN, "").strip()
            if not user_token:
                return self.async_abort(reason="reconfigure_successful")
            try:
                updates = await _resume_credentials(
                    self.hass,
                    entry.data[CONF_CARD],
                    entry.data[CONF_TOKEN],
                    entry.data.get(CONF_COMPANY_ID, DEFAULT_COMPANY_ID),
                    user_token,
                )
            except MastAuthError:
                errors["base"] = "invalid_user_token"
            except MastAssetsInvalidError:
                errors["base"] = "assets_invalid"
            except MastConnectionError:
                errors["base"] = "cannot_connect"
            except MastApiError:
                errors["base"] = "mast_error"
            else:
                return self.async_update_reload_and_abort(entry, data_updates=updates)
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {vol.Optional(CONF_USER_TOKEN): USER_TOKEN_SELECTOR}
            ),
            errors=errors,
            description_placeholders={"mast_url": "https://mast.co.il"},
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        if user_input is not None:
            user_token = user_input.get(CONF_USER_TOKEN, "").strip()
            if not user_token:
                errors["base"] = "session_token_required"
            else:
                try:
                    updates = await _resume_credentials(
                        self.hass,
                        entry.data[CONF_CARD],
                        entry.data[CONF_TOKEN],
                        entry.data.get(CONF_COMPANY_ID, DEFAULT_COMPANY_ID),
                        user_token,
                    )
                except MastAuthError:
                    errors["base"] = "invalid_user_token"
                except MastAssetsInvalidError:
                    errors["base"] = "assets_invalid"
                except MastConnectionError:
                    errors["base"] = "cannot_connect"
                except MastApiError:
                    errors["base"] = "mast_error"
            if not errors and (
                error := await _validate(
                    self.hass,
                    entry.data[CONF_CARD],
                    updates[CONF_TOKEN],
                    updates.get(
                        CONF_COMPANY_ID,
                        entry.data.get(CONF_COMPANY_ID, DEFAULT_COMPANY_ID),
                    ),
                    entry.data.get(CONF_BILLING_ONLY, False),
                )
            ):
                errors["base"] = error
            if not errors:
                return self.async_update_reload_and_abort(entry, data_updates=updates)
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_USER_TOKEN): USER_TOKEN_SELECTOR,
                }
            ),
            errors=errors,
            description_placeholders={"mast_url": "https://mast.co.il"},
        )


RATE_SELECTOR = NumberSelector(
    NumberSelectorConfig(
        min=0,
        max=1000,
        step=0.01,
        mode=NumberSelectorMode.BOX,
        unit_of_measurement=f"{COST_UNIT}/m³",
    )
)
RESIDENTS_SELECTOR = NumberSelector(
    NumberSelectorConfig(min=0, max=50, step=1, mode=NumberSelectorMode.BOX)
)


def _cost_schema(options: Mapping[str, Any]) -> vol.Schema:
    """Residents and rates, prefilled from the current options."""
    return vol.Schema(
        {
            vol.Required(
                CONF_RESIDENTS, default=options.get(CONF_RESIDENTS, 0)
            ): RESIDENTS_SELECTOR,
            vol.Required(
                CONF_LOW_RATE, default=options.get(CONF_LOW_RATE, DEFAULT_LOW_RATE)
            ): RATE_SELECTOR,
            vol.Required(
                CONF_HIGH_RATE, default=options.get(CONF_HIGH_RATE, DEFAULT_HIGH_RATE)
            ): RATE_SELECTOR,
        }
    )


def _cost_options(user_input: Mapping[str, Any]) -> dict[str, Any]:
    """The number selector returns floats; residents is a whole number."""
    return {
        CONF_RESIDENTS: int(user_input[CONF_RESIDENTS]),
        CONF_LOW_RATE: float(user_input[CONF_LOW_RATE]),
        CONF_HIGH_RATE: float(user_input[CONF_HIGH_RATE]),
    }


class MastOptionsFlow(OptionsFlowWithReload):
    """Tariff for the cost statistic: residents and the two water rates."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if self.config_entry.data.get(CONF_BILLING_ONLY):
            # The cost statistic prices daily readings, which these corporations lack.
            return self.async_abort(reason="no_daily_readings")
        if user_input is not None:
            return self.async_create_entry(data=_cost_options(user_input))
        return self.async_show_form(
            step_id="init", data_schema=_cost_schema(self.config_entry.options)
        )
