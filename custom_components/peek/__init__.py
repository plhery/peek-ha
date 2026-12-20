"""The Peek integration: the parcels Peek follows, in Home Assistant."""

from functools import partial

from aiohttp import ClientError
import probatio

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    OAuth2TokenRequestReauthError,
)
from homeassistant.helpers import config_entry_oauth2_flow, config_validation as cv, issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType
from homeassistant.loader import async_get_integration

from .api import PeekAuthError, PeekClient, PeekError, PeekUnavailableError, revoke_token
from .card import async_setup_card
from .const import CONF_CLIENT_ID, CONF_URL, DEFAULT_URL, DOMAIN, EDIT_SCOPE, ISSUE_MISSING_EDIT_SCOPE, LOGGER
from .coordinator import PeekConfigEntry, PeekCoordinator, PeekRuntime
from .oauth import PeekConfig, async_ensure_oauth, async_setup_oauth
from .services import async_setup_services

PLATFORMS = [Platform.CALENDAR, Platform.EVENT, Platform.SENSOR]

# Only for development: point the integration at another Peek, such as a local server.
CONFIG_SCHEMA = probatio.Schema(
    {
        DOMAIN: probatio.Schema(
            {
                probatio.Optional(CONF_URL): cv.url,
                probatio.Optional(CONF_CLIENT_ID): cv.url,
            }
        )
    },
    extra=probatio.ALLOW_EXTRA,
)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Offer Peek's sign-in, register the actions and serve the card."""
    config_ = PeekConfig.from_yaml(config.get(DOMAIN) or {})
    if config_.overridden:
        LOGGER.warning("Peek is read at %s, as configuration.yaml says", config_.url)
    async_setup_oauth(hass, config_)
    async_setup_services(hass)
    await async_setup_card(hass)
    return True


async def _access_token(session: config_entry_oauth2_flow.OAuth2Session) -> str:
    """A valid access token, refreshed when it is about to expire."""
    try:
        await session.async_ensure_token_valid()
    except OAuth2TokenRequestReauthError as err:
        raise PeekAuthError("Peek refused the refresh token") from err
    except (ClientError, TimeoutError) as err:
        raise PeekUnavailableError("Peek's token endpoint can't be reached") from err
    return str(session.token["access_token"])


async def async_setup_entry(hass: HomeAssistant, entry: PeekConfigEntry) -> bool:
    """Read the parcels and set up the entities."""
    config = async_ensure_oauth(hass)
    if entry.data.get(CONF_URL, DEFAULT_URL) != config.url:
        # The token belongs to another Peek than the one configured now.
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN,
            translation_key="url_changed",
            translation_placeholders={"url": config.url},
        )
    implementation = await config_entry_oauth2_flow.async_get_config_entry_implementation(hass, entry)
    session = config_entry_oauth2_flow.OAuth2Session(hass, entry, implementation)
    integration = await async_get_integration(hass, DOMAIN)
    client = PeekClient(
        async_get_clientsession(hass),
        config.url,
        partial(_access_token, session),
        str(integration.version),
    )
    coordinator = PeekCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()
    _async_check_edit_scope(hass, entry)
    coordinator.async_track_midnight()
    entry.runtime_data = PeekRuntime(client=client, coordinator=coordinator)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


@callback
def _async_check_edit_scope(hass: HomeAssistant, entry: PeekConfigEntry) -> None:
    """Tell, in Repairs, a connection signed in before editing came to sign in again.

    Peek reports the scopes it granted with each token. Without `parcels:edit` everything but editing still works, so
    the issue is a warning the user may ignore: it is re-raised at each setup, which keeps it ignored, and goes away
    once a sign-in grants the scope. A token that doesn't say is left alone.
    """
    granted = entry.data.get("token", {}).get("scope")
    if isinstance(granted, str) and EDIT_SCOPE not in granted.split():
        ir.async_create_issue(
            hass,
            DOMAIN,
            ISSUE_MISSING_EDIT_SCOPE,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_MISSING_EDIT_SCOPE,
            translation_placeholders={"entry_url": f"/config/integrations/integration/{DOMAIN}"},
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, ISSUE_MISSING_EDIT_SCOPE)


async def async_unload_entry(hass: HomeAssistant, entry: PeekConfigEntry) -> bool:
    """Unload the entities."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: PeekConfigEntry) -> None:
    """Give the token back, so that Peek forgets the connection too."""
    ir.async_delete_issue(hass, DOMAIN, ISSUE_MISSING_EDIT_SCOPE)
    token = entry.data.get("token") or {}
    if not (secret := token.get("refresh_token") or token.get("access_token")):
        return
    config = async_ensure_oauth(hass)
    try:
        await revoke_token(
            async_get_clientsession(hass),
            entry.data.get(CONF_URL, config.url),
            config.client_id,
            secret,
        )
    except PeekError as err:
        LOGGER.warning("Peek did not take the token back (%s); remove Home Assistant in Peek's settings", err)
