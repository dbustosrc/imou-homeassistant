"""Enable loading custom integrations in the HA test harness."""

import pytest
from contextlib import ExitStack
import importlib
from unittest import mock


@pytest.fixture(autouse=True, scope="session")
def mock_bluetooth_adapters():
    """Keep unused Bluetooth hardware isolated across HA backend versions.

    The external harness still patches recover_adapter on habluetooth.util,
    which newer habluetooth removed. Patch only interfaces that exist; retain
    the adapter/management isolation without altering any installed source.
    """
    with ExitStack() as stack:
        for target, replacement in [
            ("habluetooth.util.recover_adapter", mock.AsyncMock()),
            ("bluetooth_auto_recovery.recover_adapter", mock.AsyncMock()),
            ("habluetooth.channels.bluez.MGMTBluetoothCtl.setup", mock.AsyncMock(side_effect=OSError)),
            ("bluetooth_adapters.systems.linux.LinuxAdapters.refresh", mock.AsyncMock()),
            ("bluetooth_adapters.systems.linux.LinuxAdapters.adapters", {}),
        ]:
            path, name = target.rsplit(".", 1)
            try:
                module_name, _, class_name = path.rpartition(".")
                try:
                    obj = importlib.import_module(path)
                except ModuleNotFoundError:
                    obj = getattr(importlib.import_module(module_name), class_name)
            except (ImportError, AttributeError):
                continue
            if hasattr(obj, name):
                stack.enter_context(mock.patch.object(obj, name, replacement))
        yield


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture(autouse=True)
def khong_mo_cong_rtsp(request):
    """HA test harness blocks sockets: skip starting the RTSP intercom server during setup, except
    in tests marked ``may_chu_rtsp`` (which start the server explicitly with ``socket_enabled``)."""
    if request.node.get_closest_marker("may_chu_rtsp"):
        yield
        return
    from unittest import mock
    with mock.patch("custom_components.dahua_talk.rtsp_intercom.MayChuBoDam.async_start",
                    return_value=False):
        yield
