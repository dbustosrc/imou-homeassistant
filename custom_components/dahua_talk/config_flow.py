"""Add a camera: choose the camera TYPE first, then fill only the fields that type needs.

* **Imou / Dahua** — talk over port 37777: IP, port, username, password.
* **EZVIZ** — RTSP backchannel: IP and VERIFICATION CODE only (username is always ``admin``, port
  554, stream ``/Streaming/Channels/101`` — fixed on EZVIZ).
* **Hikvision / other ONVIF cameras** — RTSP backchannel: IP, port, stream path,
  username, password.

Edit after setup via "Reconfigure" — shows the same fields for that camera type while keeping the intercom key.
"""

from __future__ import annotations

import logging
import importlib.util
from typing import Any
from urllib.parse import quote

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PASSWORD, CONF_PORT, CONF_USERNAME

from .const import (CONF_LOAI, CONF_MIC_URL, CONF_NGHE_MIC, CONF_RTSP_PATH, CONF_TALK, DEFAULT_PORT,
                    DEFAULT_RTSP_PATH, DEFAULT_RTSP_PORT, DOMAIN, LOAI_EZVIZ, LOAI_IMOU,
                    HIK_SDK_DIR, LOAI_ONVIF, TALK_DAHUA, TALK_HIK, TALK_RTSP)
from .hik_talk import check_hik_talk
from .sdk_tai import async_dam_bao_sdk
from .rtsp_talk import NoBackchannelError, check_rtsp_talk
from .const import (CONF_RTSP_PROFILE, RTSP_PROFILE_GENERIC, RTSP_PROFILE_REOLINK_PCMU,
                    RTSP_PROFILE_REOLINK_HYBRID)
from .talk import AuthError, TalkError, check_login

_LOGGER = logging.getLogger(__name__)


def loai_cua(d: dict[str, Any]) -> str:
    """Camera type for an entry; legacy entries (pre-0.2.1) infer it from the talk protocol."""
    return d.get(CONF_LOAI) or (LOAI_ONVIF if d.get(CONF_TALK) == TALK_RTSP else LOAI_IMOU)


def _schema(loai: str, v: dict[str, Any], *, sua: bool = False) -> vol.Schema:
    """Form schema for the given camera type. ``sua``: password is NOT pre-filled (never sent back
    to the browser), leaving it blank keeps the existing one; rename via HA's standard rename."""
    s: dict[Any, Any] = {}
    if not sua:
        s[vol.Required(CONF_NAME, default=v.get(CONF_NAME, ""))] = str
    s[vol.Required(CONF_HOST, default=v.get(CONF_HOST, ""))] = str
    if loai == LOAI_IMOU:
        s[vol.Required(CONF_PORT, default=v.get(CONF_PORT, DEFAULT_PORT))] = int
    elif loai == LOAI_ONVIF:
        s[vol.Required(CONF_PORT, default=v.get(CONF_PORT, DEFAULT_RTSP_PORT))] = int
        s[vol.Required(CONF_RTSP_PATH, default=v.get(CONF_RTSP_PATH, DEFAULT_RTSP_PATH))] = str
        s[vol.Optional(CONF_RTSP_PROFILE, default=v.get(CONF_RTSP_PROFILE, RTSP_PROFILE_GENERIC))] = vol.In({
            RTSP_PROFILE_GENERIC: "Generic RTSP",
            RTSP_PROFILE_REOLINK_PCMU: "Reolink PCMU (1024-byte frames)",
            RTSP_PROFILE_REOLINK_HYBRID: "Reolink: Baichuan busy check + RTSP PCMU",
        })
    if loai != LOAI_EZVIZ:
        s[vol.Required(CONF_USERNAME, default=v.get(CONF_USERNAME, "admin"))] = str
    if sua:
        s[vol.Optional(CONF_PASSWORD, default="")] = str
    else:
        s[vol.Required(CONF_PASSWORD, default=v.get(CONF_PASSWORD, ""))] = str
    if loai == LOAI_EZVIZ:
        # EZVIZ: checking listen-to-mic auto-builds the URL from IP + password (avoids manual URL
        # typing and forgetting to percent-encode "@"). The URL field overrides with a custom source (e.g. go2rtc).
        s[vol.Optional(CONF_NGHE_MIC, default=bool(v.get(CONF_NGHE_MIC, False)))] = bool
        s[vol.Optional(CONF_MIC_URL, default=v.get(_MIC_RIENG, ""))] = str
    else:
        s[vol.Optional(CONF_MIC_URL, default=v.get(CONF_MIC_URL, ""))] = str
    return vol.Schema(s)


#: User-supplied custom mic URL (EZVIZ) — kept separately so Reconfigure does not expose the
#: auto-built URL (which embeds the password) in the text input.
_MIC_RIENG = "mic_url_rieng"


def url_mic_ezviz(host: str, password: str) -> str:
    """EZVIZ substream (``/Streaming/Channels/102``, 16 kHz AAC) — verified 2026-09-26."""
    return f"rtsp://admin:{quote(password, safe='')}@{host}:554/Streaming/Channels/102"


def _day_du(loai: str, v: dict[str, Any], hik: bool = False) -> dict[str, Any]:
    """Fill in fixed defaults for the camera type (talk protocol, port, username, stream path).

    ``hik``: EZVIZ talks via HCNetSDK port 8000 (SDK present in /config/hcnetsdk/lib) instead of RTSP
    backchannel — measured 2026-09-28: H6C has no backchannel, and some EZVIZ models accept RTSP but stay silent."""
    v = {**v, CONF_LOAI: loai}
    if loai == LOAI_IMOU:
        v[CONF_TALK] = TALK_DAHUA
        v.setdefault(CONF_PORT, DEFAULT_PORT)
        return v
    v[CONF_TALK] = TALK_HIK if (hik and loai == LOAI_EZVIZ) else TALK_RTSP
    if loai == LOAI_EZVIZ:
        v.update({CONF_USERNAME: "admin", CONF_PORT: DEFAULT_RTSP_PORT,
                  CONF_RTSP_PATH: DEFAULT_RTSP_PATH})
        # Custom mic URL typed by the user (e.g. via go2rtc) takes precedence; otherwise, if
        # "listen to mic" is enabled, derive it from current IP + password (updates on password change).
        rieng = str(v.get(_MIC_RIENG) or "").strip()
        v[_MIC_RIENG] = rieng
        v[CONF_MIC_URL] = rieng or (url_mic_ezviz(v[CONF_HOST], v.get(CONF_PASSWORD, ""))
                                    if v.get(CONF_NGHE_MIC) else "")
    duong = str(v.get(CONF_RTSP_PATH) or DEFAULT_RTSP_PATH).strip()
    v[CONF_RTSP_PATH] = duong if duong.startswith("/") else "/" + duong
    return v


def _tu_form(loai: str, vao: dict[str, Any]) -> dict[str, Any]:
    """On the EZVIZ form, mic_url is the user's custom URL; the effective URL is built by ``_day_du``."""
    return {**vao, _MIC_RIENG: vao.get(CONF_MIC_URL, "")} if loai == LOAI_EZVIZ else vao


def _url_mic(v: dict[str, Any]) -> str | None:
    """Trimmed mic URL, or None if the scheme is invalid."""
    mic = str(v.get(CONF_MIC_URL) or "").strip()
    if mic and not mic.lower().startswith(("rtsp://", "http://", "https://")):
        return None
    return mic


def _ket_noi(v: dict[str, Any]) -> tuple:
    """Connection parameters governing talkback — changing any of these triggers a fresh login check."""
    t = (v.get(CONF_HOST), v.get(CONF_TALK), v.get(CONF_PORT), v.get(CONF_USERNAME),
         v.get(CONF_PASSWORD))
    return t + ((v.get(CONF_RTSP_PATH), v.get(CONF_RTSP_PROFILE, RTSP_PROFILE_GENERIC))
                if v.get(CONF_TALK) == TALK_RTSP else ())


class DahuaTalkConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def _dang_nhap_thu(self, v: dict[str, Any], errors: dict[str, str]) -> bool:
        # Single login attempt: report failure without retrying — cameras lock accounts after a few
        # bad attempts. For RTSP, only probe backchannel support (DESCRIBE) without emitting audio.
        try:
            if v[CONF_TALK] == TALK_HIK:
                await self.hass.async_add_executor_job(
                    check_hik_talk, v[CONF_HOST], v[CONF_USERNAME], v[CONF_PASSWORD],
                    self.hass.config.path(HIK_SDK_DIR))
            elif v[CONF_TALK] == TALK_RTSP:
                profile = v.get(CONF_RTSP_PROFILE, RTSP_PROFILE_GENERIC)
                if profile == RTSP_PROFILE_REOLINK_HYBRID and importlib.util.find_spec('reolink_aio') is None:
                    errors['base'] = 'reolink_sdk_missing'
                    return False
                check = check_rtsp_talk
                if profile != RTSP_PROFILE_GENERIC:
                    from functools import partial
                    check = partial(check_rtsp_talk, profile=RTSP_PROFILE_REOLINK_PCMU)
                await self.hass.async_add_executor_job(
                    check, v[CONF_HOST], v[CONF_USERNAME], v[CONF_PASSWORD],
                    v[CONF_PORT], v[CONF_RTSP_PATH])
            else:
                await self.hass.async_add_executor_job(
                    check_login, v[CONF_HOST], v[CONF_USERNAME], v[CONF_PASSWORD], v[CONF_PORT])
        except AuthError:
            errors["base"] = "invalid_auth"
        except NoBackchannelError:
            errors["base"] = "no_backchannel"
        except (TalkError, OSError) as exc:
            _LOGGER.debug("dahua_talk login check failed: %s", exc)
            errors["base"] = "cannot_connect"
        return not errors

    async def _co_hik(self, loai: str) -> bool:
        """Return whether EZVIZ can use HCNetSDK — auto-downloads the SDK via ``sdk_tai`` if missing."""
        return loai == LOAI_EZVIZ and await async_dam_bao_sdk(self.hass)

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="user", menu_options=[LOAI_IMOU, LOAI_EZVIZ, LOAI_ONVIF])

    async def async_step_imou(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._them(LOAI_IMOU, user_input)

    async def async_step_ezviz(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._them(LOAI_EZVIZ, user_input)

    async def async_step_onvif(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._them(LOAI_ONVIF, user_input)

    async def _them(self, loai: str, user_input: dict[str, Any] | None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            v = _day_du(loai, _tu_form(loai, user_input), await self._co_hik(loai))
            await self.async_set_unique_id(f"{v[CONF_HOST]}:{v[CONF_PORT]}")
            self._abort_if_unique_id_configured()
            if (mic := _url_mic(v)) is None:
                errors[CONF_MIC_URL] = "invalid_mic_url"
            elif await self._dang_nhap_thu(v, errors):
                return self.async_create_entry(title=v[CONF_NAME], data={**v, CONF_MIC_URL: mic})
        return self.async_show_form(step_id=loai, data_schema=_schema(loai, user_input or {}),
                                    errors=errors)

    async def async_step_reconfigure(
            self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Update IP / credentials / mic URL while preserving the intercom key (go2rtc config stays valid)."""
        entry = self._get_reconfigure_entry()
        loai = loai_cua(entry.data)
        errors: dict[str, str] = {}
        if user_input is not None:
            moi = _day_du(loai, {**entry.data, **_tu_form(loai, user_input), CONF_PASSWORD:
                                 user_input.get(CONF_PASSWORD) or entry.data[CONF_PASSWORD]},
                          await self._co_hik(loai))
            uid = f"{moi[CONF_HOST]}:{moi[CONF_PORT]}"
            if uid != entry.unique_id:
                await self.async_set_unique_id(uid)
                self._abort_if_unique_id_configured()
            if (mic := _url_mic(moi)) is None:
                errors[CONF_MIC_URL] = "invalid_mic_url"
            elif (_ket_noi(moi) == _ket_noi(_day_du(loai, dict(entry.data),
                                                    entry.data.get(CONF_TALK) == TALK_HIK))
                  or await self._dang_nhap_thu(moi, errors)):
                # Skip camera re-login when only the mic URL changed.
                return self.async_update_reload_and_abort(
                    entry, unique_id=uid, data_updates={**moi, CONF_MIC_URL: mic})
        return self.async_show_form(
            step_id="reconfigure", data_schema=_schema(loai, user_input or dict(entry.data), sua=True),
            errors=errors, description_placeholders={"loai": loai})
