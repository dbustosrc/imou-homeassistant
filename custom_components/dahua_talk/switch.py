"""Switches for muting the mic (satellite stops listening; speaker/announcements still work) and the wake chime."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from . import DahuaTalkConfigEntry
from .entity import DahuaTalkEntity


async def async_setup_entry(hass: HomeAssistant, entry: DahuaTalkConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_entities([
        DahuaTalkMuteSwitch(entry),
        DahuaTalkTingSwitch(entry),
        DahuaTalkOnDemandSwitch(entry),
        DahuaTalkAutoResumeSwitch(entry),
    ])


class DahuaTalkMuteSwitch(DahuaTalkEntity, SwitchEntity, RestoreEntity):
    _attr_translation_key = "mute"

    def __init__(self, entry: DahuaTalkConfigEntry) -> None:
        super().__init__(entry)
        self._attr_unique_id = f"{entry.entry_id}-mute"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        cu = await self.async_get_last_state()
        self._entry.runtime_data.set_mic_muted(cu is not None and cu.state == STATE_ON)

    @property
    def is_on(self) -> bool:
        return self._entry.runtime_data.mic_muted

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._entry.runtime_data.set_mic_muted(True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._entry.runtime_data.set_mic_muted(False)
        self.async_write_ha_state()


class DahuaTalkTingSwitch(DahuaTalkEntity, SwitchEntity, RestoreEntity):
    """Play a chime on the camera speaker when wake word is detected. Defaults to ON: without audio feedback
    users cannot tell whether the camera heard them (cameras lack status LEDs like smart speakers)."""

    _attr_translation_key = "wake_sound"

    def __init__(self, entry: DahuaTalkConfigEntry) -> None:
        super().__init__(entry)
        self._attr_unique_id = f"{entry.entry_id}-wake_sound"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        cu = await self.async_get_last_state()
        self._entry.runtime_data.ting = cu is None or cu.state != "off"

    @property
    def is_on(self) -> bool:
        return self._entry.runtime_data.ting

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._entry.runtime_data.ting = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._entry.runtime_data.ting = False
        self.async_write_ha_state()


class DahuaTalkOnDemandSwitch(DahuaTalkEntity, SwitchEntity, RestoreEntity):
    """Keep microphone FFmpeg closed while idle; capture only during explicit sessions."""

    _attr_translation_key = "on_demand_mode"

    def __init__(self, entry: DahuaTalkConfigEntry) -> None:
        super().__init__(entry)
        self._attr_unique_id = f"{entry.entry_id}-on_demand_mode"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        previous = await self.async_get_last_state()
        restored_on = previous is not None and previous.state == STATE_ON
        self._entry.runtime_data.set_on_demand_mode(restored_on, from_restore=restored_on)

    @property
    def is_on(self) -> bool:
        return self._entry.runtime_data.on_demand_mode

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._entry.runtime_data.set_on_demand_mode(True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._entry.runtime_data.set_on_demand_mode(False)
        self.async_write_ha_state()


class DahuaTalkAutoResumeSwitch(DahuaTalkEntity, SwitchEntity, RestoreEntity):
    """Auto-resume background playback if the camera drops the talk channel."""

    _attr_translation_key = "auto_resume_playback"

    def __init__(self, entry: DahuaTalkConfigEntry) -> None:
        super().__init__(entry)
        self._attr_unique_id = f"{entry.entry_id}-auto_resume_playback"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        previous = await self.async_get_last_state()
        self._entry.runtime_data.auto_resume_playback = (
            previous is None or previous.state != "off"
        )

    @property
    def is_on(self) -> bool:
        return self._entry.runtime_data.auto_resume_playback

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._entry.runtime_data.auto_resume_playback = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._entry.runtime_data.auto_resume_playback = False
        self.async_write_ha_state()
