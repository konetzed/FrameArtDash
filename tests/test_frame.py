"""The Frame wrapper: transfer-socket address handling."""

import json

import pytest
from samsungframetv.async_art import SamsungTVAsyncArt
from websockets.asyncio.server import serve

from frameartdash import frame as frame_mod
from frameartdash.config import SettingsStore
from frameartdash.frame import FrameError, FrameNotAllowed, FrameUnreachable, _FrameArt


@pytest.mark.parametrize("named", ["0.0.0.0", "::", "127.0.0.1", "localhost", "", None])
async def test_unusable_transfer_address_falls_back_to_the_tv_host(monkeypatch, named):
    seen = {}

    async def fake_open(self, conn_info, secured=None):
        seen["conn_info"] = conn_info
        return "connection"

    monkeypatch.setattr(SamsungTVAsyncArt, "_open_d2d_connection", fake_open)
    tv = object.__new__(_FrameArt)
    tv.host = "192.0.2.10"
    assert await tv._open_d2d_connection({"ip": named, "port": 5000}) == "connection"
    assert seen["conn_info"] == {"ip": "192.0.2.10", "port": 5000}


async def test_real_transfer_address_is_left_alone(monkeypatch):
    seen = {}

    async def fake_open(self, conn_info, secured=None):
        seen["conn_info"] = conn_info
        return "connection"

    monkeypatch.setattr(SamsungTVAsyncArt, "_open_d2d_connection", fake_open)
    tv = object.__new__(_FrameArt)
    tv.host = "192.0.2.10"
    await tv._open_d2d_connection({"ip": "192.0.2.99", "port": 5000})
    assert seen["conn_info"] == {"ip": "192.0.2.99", "port": 5000}


@pytest.mark.parametrize(
    ("reply", "power", "error", "words"),
    [
        (None, "on", FrameNotAllowed, "did not answer"),  # silent, as a TV showing the question is
        ("ms.channel.timeOut", "on", FrameNotAllowed, "answered that it would not"),
        (None, "standby", FrameUnreachable, "not reachable"),
        (None, None, FrameUnreachable, "not reachable"),  # its status page does not answer either
        ("ms.channel.unauthorized", "on", FrameError, "refused this app"),
    ],
)
async def test_says_why_the_tv_did_not_let_the_app_in(
    tmp_path, monkeypatch, caplog, reply, power, error, words
):
    """Against a real socket, so a library update that words or raises this differently shows up."""

    async def tv(socket):
        if reply:
            await socket.send(json.dumps({"event": reply}))
        await socket.wait_closed()

    async def device_info(self):
        return {"device": {"PowerState": power}} if power else None

    monkeypatch.setattr(frame_mod, "OPEN_TIMEOUT", 0.3)
    monkeypatch.setattr(SamsungTVAsyncArt, "_get_device_info", device_info)
    async with serve(tv, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        env = {"DATA_DIR": str(tmp_path), "FRAME_HOST": "127.0.0.1", "FRAME_PORT": str(port)}
        settings = SettingsStore(env).load()
        settings.token_file.parent.mkdir(parents=True, exist_ok=True)
        settings.token_file.write_text("12345678")  # without one the library goes pairing first
        with pytest.raises(error, match=words) as caught:
            async with frame_mod.connect(settings):
                pass
    assert type(caught.value) is error
    if error is FrameNotAllowed:
        assert "did not let the app in" in caplog.text
        assert "12345678" not in caplog.text  # the token


async def test_a_tv_without_a_token_is_not_contacted(tmp_path, monkeypatch):
    """Connecting without one puts the Allow question on the TV, which only pairing should do."""

    async def never(self):
        raise AssertionError("connected")

    monkeypatch.setattr(frame_mod.Frame, "open", never)
    settings = SettingsStore({"DATA_DIR": str(tmp_path), "FRAME_HOST": "192.0.2.10"}).load()
    with pytest.raises(frame_mod.FrameNotPaired, match="Start pairing"):
        async with frame_mod.connect(settings):
            pass


def test_an_empty_token_file_is_not_a_pairing(tmp_path):
    settings = SettingsStore({"DATA_DIR": str(tmp_path), "FRAME_HOST": "192.0.2.10"}).load()
    settings.token_file.parent.mkdir(parents=True, exist_ok=True)
    assert not frame_mod.paired(settings)
    settings.token_file.write_text("")
    assert not frame_mod.paired(settings)
    settings.token_file.write_text("12345678")
    assert frame_mod.paired(settings)
