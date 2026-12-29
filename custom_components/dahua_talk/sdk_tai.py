"""Auto-download HCNetSDK (Hikvision Device Network SDK) for EZVIZ so users do not copy files manually.

Hikvision's download portal blocks automated downloads (HTTP 403 for non-browser requests, measured
2026-09-29), so the ``lib`` bundle is hosted in a separate release repo ``TriTue2011/hcnetsdk-linux``
outside the integration repo. Every package is pinned by sha256: a single mismatched byte aborts extraction.

Downloads only when adding/reconfiguring an EZVIZ camera and ``/config/hcnetsdk/lib`` is missing. On failure
the integration falls back to RTSP backchannel with a warning — never blocking camera setup.
"""

from __future__ import annotations

import hashlib
import logging
import shutil
import tarfile
from pathlib import Path

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import HIK_SDK_DIR
from .hik_talk import kien_truc, sdk_san_sang

_LOGGER = logging.getLogger(__name__)

#: Architecture -> (package URL, sha256). Only machines with both SDK and ``hik/hik_noi-<arch>`` helper.
GOI: dict[str, tuple[str, str]] = {
    "x86_64": ("https://github.com/TriTue2011/hcnetsdk-linux/releases/download/v6.1.9.4/"
               "hcnetsdk-linux-x86_64-V6.1.9.4.tar.gz",
               "a75e059f0a9aea5c7a0b52e63c513773799da3980c52e8dd29239b214df2881a"),
}
#: Real package is ~10 MB; anything much larger is unexpected.
_TOI_DA = 64 * 1024 * 1024


class SdkTaiLoi(Exception):
    """Raised when the SDK package cannot be downloaded, verified, or extracted."""


def giai_nen(du_lieu: bytes, sha256: str, sdk_dir: Path) -> None:
    """Verify sha256 and extract the package (top-level ``lib/`` folder) into ``sdk_dir``. Extracts into a
    sibling temp directory before renaming so mid-extraction errors never leave a partial ``lib`` directory."""
    if hashlib.sha256(du_lieu).hexdigest() != sha256:
        raise SdkTaiLoi("sha256 mismatch — refusing to unpack")
    tam = sdk_dir.parent / ".tai"
    shutil.rmtree(tam, ignore_errors=True)
    tam.mkdir(parents=True)
    try:
        import io
        with tarfile.open(fileobj=io.BytesIO(du_lieu), mode="r:gz") as tf:
            for m in tf.getmembers():
                if not (m.name == "lib" or m.name.startswith("lib/")) or ".." in Path(m.name).parts \
                        or not (m.isfile() or m.isdir()):
                    raise SdkTaiLoi(f"unexpected entry in package: {m.name}")
            tf.extractall(tam, filter="data")
        if not (tam / "lib" / "libhcnetsdk.so").is_file():
            raise SdkTaiLoi("package has no lib/libhcnetsdk.so")
        if sdk_dir.exists():
            shutil.rmtree(sdk_dir)
        (tam / "lib").rename(sdk_dir)
    finally:
        shutil.rmtree(tam, ignore_errors=True)


async def async_dam_bao_sdk(hass: HomeAssistant) -> bool:
    """Check if the SDK is ready; download it if missing and a package exists for this architecture. True = SDK usable."""
    sdk_dir = Path(hass.config.path(HIK_SDK_DIR))
    if sdk_san_sang(str(sdk_dir)):
        return True
    goi = GOI.get(kien_truc())
    if goi is None:
        _LOGGER.warning("HCNetSDK: no package for this machine (%s) — EZVIZ uses the RTSP "
                        "backchannel; copy the SDK lib folder to %s by hand", kien_truc(), sdk_dir)
        return False
    url, sha = goi
    try:
        async with async_get_clientsession(hass).get(url, timeout=120) as r:
            if r.status != 200:
                raise SdkTaiLoi(f"HTTP {r.status}")
            # Read chunk-by-chunk until EOF: ``content.read(n)`` only returns currently buffered bytes
            # (observed 2026-09-29 on HA OS: truncated download -> "sha256 mismatch").
            du_lieu = bytearray()
            async for khoi in r.content.iter_chunked(1 << 16):
                du_lieu += khoi
                if len(du_lieu) > _TOI_DA:
                    raise SdkTaiLoi("package too large")
        await hass.async_add_executor_job(giai_nen, bytes(du_lieu), sha, sdk_dir)
    except (SdkTaiLoi, OSError, tarfile.TarError, TimeoutError) as exc:
        _LOGGER.warning("HCNetSDK download from %s failed: %s — EZVIZ uses the RTSP backchannel",
                        url, exc)
        return False
    except Exception as exc:  # noqa: BLE001 — aiohttp network error: must not block adding the camera
        _LOGGER.warning("HCNetSDK download from %s failed: %s", url, exc)
        return False
    _LOGGER.info("HCNetSDK downloaded to %s", sdk_dir)
    return sdk_san_sang(str(sdk_dir))
