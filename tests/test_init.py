"""Setting the integration up and tearing it down."""

from __future__ import annotations

import pathlib
import subprocess
import sys
import textwrap
from unittest.mock import Mock, patch

from homeassistant.components.apple_tv.media_player import AppleTvMediaPlayer
from homeassistant.components.sonos import media_browser
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
import pytest

from custom_components.manifold.applemusic.api import UserTokenInvalid
from custom_components.manifold.applemusic.dev_token import TokenError
from custom_components.manifold.const import DOMAIN
from custom_components.manifold.simkl.const import CONF_SIMKL_TOKEN

from .conftest import no_grafts

SONOS_GRAFT = "custom_components.manifold.applemusic.patch.async_install"
SIMKL_WATCH = "custom_components.manifold.simkl.watch.async_start"


async def setup(hass, config_entry) -> None:
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()


async def test_setup_installs_the_patches(
    hass, config_entry, resolved_storefront
) -> None:
    original = media_browser.async_browse_media
    await setup(hass, config_entry)

    assert config_entry.state is ConfigEntryState.LOADED
    assert media_browser.async_browse_media is not original
    assert DOMAIN in hass.data

    await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()


async def test_unload_restores_sonos_completely(
    hass, config_entry, resolved_storefront
) -> None:
    """A removed add-on must leave no trace in an integration it does not own."""
    original = media_browser.async_browse_media
    await setup(hass, config_entry)
    await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()

    assert media_browser.async_browse_media is original
    assert DOMAIN not in hass.data


async def test_a_failed_scrape_skips_sonos_but_keeps_other_grafts(
    hass, config_entry, no_token_scraping
) -> None:
    """An Apple Music scrape failure must not take down Apple TV grafts."""
    original_browse = media_browser.async_browse_media
    original_atv = AppleTvMediaPlayer.async_play_media
    no_token_scraping.side_effect = TokenError("unreachable")
    await setup(hass, config_entry)

    assert config_entry.state is ConfigEntryState.LOADED
    assert media_browser.async_browse_media is original_browse
    assert AppleTvMediaPlayer.async_play_media is not original_atv
    assert hass.data[DOMAIN].apple_music is None
    assert hass.data[DOMAIN].grafted["Sonos"] is False


async def test_a_failed_scrape_retries_when_nothing_else_can_run(
    hass, config_entry, no_token_scraping
) -> None:
    """With no other graft and no SIMKL, a failed scrape still retries."""
    no_token_scraping.side_effect = TokenError("unreachable")
    with no_grafts():
        await setup(hass, config_entry)

    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert DOMAIN not in hass.data


async def test_unload_restores_the_apple_tv_completely(
    hass, config_entry, resolved_storefront
) -> None:
    original = AppleTvMediaPlayer.async_play_media
    await setup(hass, config_entry)
    assert AppleTvMediaPlayer.async_play_media is not original

    await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()

    assert AppleTvMediaPlayer.async_play_media is original


async def test_sonos_is_left_alone_when_it_cannot_be_patched(
    hass, config_entry, resolved_storefront
) -> None:
    """Breaking Sonos would be worse than not adding Apple Music, and the two
    grafts answer for different rooms: one absent speaker is no reason to
    withhold the other player."""
    original = media_browser.async_browse_media
    with patch(SONOS_GRAFT, return_value=False):
        await setup(hass, config_entry)

    assert config_entry.state is ConfigEntryState.LOADED
    assert media_browser.async_browse_media is original
    assert AppleTvMediaPlayer.async_play_media is not original

    await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()


async def test_nothing_to_graft_onto_waits_rather_than_failing(
    hass, config_entry, resolved_storefront
) -> None:
    """A household with neither player is usually one that has not finished
    starting, and a retry costs nothing where a failure needs a restart."""
    with no_grafts():
        await setup(hass, config_entry)

    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert DOMAIN not in hass.data


async def test_an_expired_cookie_asks_for_a_new_one(
    hass, config_entry, resolved_storefront
) -> None:
    """Prompt for a fresh cookie while keeping catalog and Apple TV working."""
    resolved_storefront.side_effect = UserTokenInvalid("expired")
    await setup(hass, config_entry)

    assert config_entry.state is ConfigEntryState.LOADED
    assert hass.data[DOMAIN].apple_music is not None
    assert hass.data[DOMAIN].apple_music.has_user_token is False
    assert [
        flow
        for flow in hass.config_entries.flow.async_progress()
        if flow["context"]["source"] == SOURCE_REAUTH
    ]


async def test_a_cookie_rejected_later_asks_for_a_new_one(
    hass, config_entry, resolved_storefront
) -> None:
    """A cookie expires while Home Assistant runs, not while it starts.

    A check that only runs at setup never fires for the case that matters.
    """
    await setup(hass, config_entry)

    hass.data[DOMAIN].apple_music._on_token_invalid()
    await hass.async_block_till_done()

    assert [
        flow
        for flow in hass.config_entries.flow.async_progress()
        if flow["context"]["source"] == SOURCE_REAUTH
    ]


@pytest.mark.parametrize("absent", ["soco", "pyatv"])
def test_the_package_imports_without_what_it_grafts_onto(absent: str) -> None:
    """soco and pyatv belong to Sonos and Apple TV; this integration declares no
    requirements of its own, so each is absent until its own integration has
    been set up.

    Home Assistant imports the package to reach the config flow, which happens
    long before either `async_install` can decline to patch anything. An import
    at module scope therefore turns "Sonos is not set up yet" into an
    integration that cannot even be added.

    Run in a subprocess: blocking a module already imported by the test session
    would not reproduce a cold import.
    """
    script = textwrap.dedent(
        f"""
        import sys

        class Blocker:
            def find_spec(self, name, path=None, target=None):
                if name == "{absent}" or name.startswith("{absent}."):
                    raise ImportError("not set up, so {absent} is absent")
                return None

        sys.meta_path.insert(0, Blocker())
        import custom_components.manifold.config_flow  # noqa: F401
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=pathlib.Path(__file__).resolve().parent.parent,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


async def test_the_scrobbler_is_started_and_stopped_with_the_entry(
    hass, config_entry, resolved_storefront
) -> None:
    """It hangs off the entry, not the grafts, so nothing else takes it down."""
    scrobbler = Mock()
    with patch(SIMKL_WATCH, return_value=scrobbler) as start:
        await setup(hass, config_entry)
        assert start.call_count == 1
        assert hass.data[DOMAIN].scrobbler is scrobbler
        scrobbler.async_stop.assert_not_called()

        await hass.config_entries.async_unload(config_entry.entry_id)
        await hass.async_block_till_done()

    scrobbler.async_stop.assert_called_once()


async def test_a_linked_household_scrobbles_even_when_no_graft_takes(
    hass, config_entry, resolved_storefront
) -> None:
    """Scrobbling reads states Home Assistant publishes and touches neither seam.

    An upstream rename of a Sonos or Apple TV method must not take it down with
    the grafts it has nothing to do with.
    """
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry, data={**config_entry.data, CONF_SIMKL_TOKEN: "simkl-token"}
    )
    with no_grafts():
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.LOADED
    assert hass.data[DOMAIN].scrobbler is not None


async def test_an_entry_with_nothing_to_do_waits(
    hass, config_entry, resolved_storefront
) -> None:
    """No graft and no SIMKL is a household that has not finished starting."""
    with no_grafts():
        await setup(hass, config_entry)

    assert config_entry.state is ConfigEntryState.SETUP_RETRY
