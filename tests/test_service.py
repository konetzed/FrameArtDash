import asyncio
import io
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

import pytest
from PIL import Image, ImageDraw

from frameartdash import frame as frame_mod, service as service_mod
from frameartdash.config import Settings
from frameartdash.ha import HATrouble
from frameartdash.service import Service


def _png(text: str) -> bytes:
    image = Image.new("RGB", (480, 270), (20, 20, 20))
    ImageDraw.Draw(image).text((40, 60), text, fill=(255, 255, 255), font_size=120)
    buf = io.BytesIO()
    image.save(buf, "PNG")
    return buf.getvalue()


class FakeFrame:
    def __init__(self, power="art"):
        self.power = power
        self.images: list[str] = ["MY_F0001"]  # someone else's upload
        self.selected: str | None = None
        self.calls: list[str] = []
        self.shown: list[bool] = []
        self.fail_select = False
        self._n = 100

    async def power_state(self):
        return self.power

    async def upload(self, jpeg):
        self._n += 1
        cid = f"MY_F{self._n:04d}"
        self.images.append(cid)
        self.calls.append(f"upload {cid}")
        return cid

    async def select(self, cid, show=False):
        if self.fail_select:
            raise RuntimeError("select failed")
        assert cid in self.images
        self.selected = cid
        self.shown.append(show)
        self.calls.append(f"select {cid}")

    async def delete(self, cids):
        assert self.selected not in cids, "must never delete the selected image"
        self.images = [c for c in self.images if c not in cids]
        self.calls.append(f"delete {','.join(cids)}")

    async def my_photos(self):
        return list(self.images)


def _service(tmp_path, fake, texts, hour=12, **env):
    settings = Settings.from_env(
        {"TARGET_URL": "http://x", "FRAME_HOST": "tv", "DATA_DIR": str(tmp_path), "RETRIES": "1", **env}
    )
    shots = iter(texts)

    async def renderer(_settings):
        return _png(next(shots))

    @asynccontextmanager
    async def factory(_settings):
        yield fake

    return Service(
        settings, renderer=renderer, frame_factory=factory, clock=lambda: datetime(2026, 1, 1, hour)
    )


async def test_upload_select_then_delete_previous(tmp_path):
    fake = FakeFrame()
    svc = _service(tmp_path, fake, ["11.1", "99.9"])

    first = await svc.run_cycle()
    assert first.status == "uploaded"
    second = await svc.run_cycle()
    assert second.status == "uploaded"
    assert second.deleted == [first.content_id]

    assert fake.calls == [
        f"upload {first.content_id}",
        f"select {first.content_id}",
        f"upload {second.content_id}",
        f"select {second.content_id}",
        f"delete {first.content_id}",
    ]
    assert "MY_F0001" in fake.images  # unmanaged images stay
    state = svc.store.load()
    assert state.current_id == second.content_id
    assert state.managed_ids == [second.content_id]


async def test_unchanged_skips_upload(tmp_path):
    fake = FakeFrame()
    svc = _service(tmp_path, fake, ["11.1", "11.1", "11.1"])
    assert (await svc.run_cycle()).status == "uploaded"
    assert (await svc.run_cycle()).status == "unchanged"
    assert (await svc.run_cycle(force=True)).status == "uploaded"


async def test_skips_when_tv_off_or_outside_hours(tmp_path):
    assert (await _service(tmp_path, FakeFrame("off"), ["a"]).run_cycle()).status == "skipped"
    assert (await _service(tmp_path, FakeFrame(), ["a"], hour=3).run_cycle()).status == "skipped"
    only_art = _service(tmp_path, FakeFrame("tv"), ["a"], ONLY_IN_ARTMODE="true")
    assert (await only_art.run_cycle()).status == "skipped"


async def test_failed_select_keeps_previous_and_cleans_up_later(tmp_path):
    fake = FakeFrame()
    svc = _service(tmp_path, fake, ["11.1", "55.5", "99.9"])
    first = await svc.run_cycle()

    fake.fail_select = True
    failed = await svc.run_cycle()
    assert failed.status == "error"
    assert fake.selected == first.content_id
    state = svc.store.load()
    assert state.current_id == first.content_id
    orphan = state.stale_ids()
    assert len(orphan) == 1

    fake.fail_select = False
    third = await svc.run_cycle()
    assert sorted(third.deleted) == sorted([first.content_id, *orphan])


async def test_cleanup_unmanaged(tmp_path):
    fake = FakeFrame()
    svc = _service(tmp_path, fake, ["11.1"], CLEANUP_UNMANAGED="true")
    result = await svc.run_cycle()
    assert result.deleted == ["MY_F0001"]
    assert fake.images == [result.content_id]


async def test_unreachable_tv_is_skipped(tmp_path):
    from frameartdash.frame import FrameUnreachable

    svc = _service(tmp_path, FakeFrame(), ["a"])

    @asynccontextmanager
    async def unreachable(_settings):
        raise FrameUnreachable("tv not reachable")
        yield

    svc.frame_factory = unreachable
    result = await svc.run_cycle()
    assert result.status == "skipped"
    assert "not reachable" in result.reason


async def test_history_keeps_current_plus_three(tmp_path):
    fake = FakeFrame()
    texts = ["11.1", "22.2", "33.3", "44.4", "55.5"]
    svc = _service(tmp_path, fake, texts)
    for i in range(len(texts)):
        svc.clock = lambda i=i: datetime(2026, 1, 1, 12, i)
        assert (await svc.run_cycle()).status == "uploaded"
    entries = svc.history.entries()
    assert len(entries) == 4
    assert entries[0]["content_id"] == fake.selected
    assert svc.history.preview_info()["content_id"] == fake.selected
    assert len(list((tmp_path / "history").glob("2026*.jpg"))) == 4
    assert (tmp_path / "history" / "current.jpg").exists()


async def test_not_configured_is_skipped(tmp_path):
    svc = _service(tmp_path, FakeFrame(), ["a"])
    svc.apply_settings(Settings.from_env({"DATA_DIR": str(tmp_path)}))
    result = await svc.run_cycle()
    assert result.status == "skipped" and "URL" in result.reason


async def test_preview_rendered_when_tv_off_after_settings_change(tmp_path):
    fake = FakeFrame("off")
    svc = _service(tmp_path, fake, ["11.1", "22.2", "33.3"])
    # First start without a preview renders one even though the TV is off.
    first = await svc.run_cycle()
    assert first.status == "skipped" and "preview rendered" in first.reason
    assert svc.history.preview_info() is not None
    assert (tmp_path / "history" / "preview.jpg").exists()
    assert (tmp_path / "history" / "preview-raw.png").exists()
    # Later cycles with the TV off do not render again...
    second = await svc.run_cycle()
    assert "preview" not in second.reason
    # ...until the settings change.
    svc.apply_settings(svc.settings)
    third = await svc.run_cycle()
    assert "preview rendered" in third.reason
    assert fake.calls == []


async def test_dry_run_never_contacts_tv(tmp_path):
    svc = _service(tmp_path, FakeFrame(), ["11.1"], DRY_RUN="true")

    @asynccontextmanager
    async def boom(_settings):
        raise AssertionError("TV must not be contacted in test mode")
        yield

    svc.frame_factory = boom
    result = await svc.run_cycle()
    assert result.status == "rendered" and "test mode" in result.reason
    assert svc.history.preview_info()["seconds"] >= 0


async def test_cards_layout_uses_card_renderer(tmp_path):
    settings = Settings.from_env(
        {
            "LAYOUT": "cards",
            "HA_URL": "http://ha",
            "HA_TOKEN": "t",
            "FRAME_HOST": "tv",
            "DATA_DIR": str(tmp_path),
            "RETRIES": "1",
        }
    )
    calls = []

    async def card_page(s, layout):
        calls.append(layout)
        return "<p>cards</p>", None

    async def card_renderer(s, html, tz):
        assert html == "<p>cards</p>"
        return _png("cards")

    async def renderer(s):
        raise AssertionError("dashboard renderer must not be used")

    @asynccontextmanager
    async def factory(_settings):
        yield FakeFrame()

    svc = Service(
        settings,
        renderer=renderer,
        frame_factory=factory,
        card_renderer=card_renderer,
        card_page=card_page,
        clock=lambda: datetime(2026, 1, 1, 12),
    )
    result = await svc.run_cycle()
    assert result.status == "uploaded"
    assert calls and calls[0]["cards"] == []
    assert svc.history.entries()


def test_cards_mode_needs_ha_credentials():
    s = Settings.from_env({"LAYOUT": "cards"})
    assert not s.configured and "Home Assistant" in s.not_configured_reason


async def test_select_shows_immediately_only_in_art_mode(tmp_path):
    art = FakeFrame(power="art")
    await _service(tmp_path / "a", art, ["11.1"]).run_cycle()
    assert art.shown == [True]

    watching_tv = FakeFrame(power="tv")
    await _service(tmp_path / "b", watching_tv, ["11.1"]).run_cycle()
    assert watching_tv.shown == [False]  # never interrupt live TV

    on = FakeFrame(power="on")
    await _service(tmp_path / "c", on, ["11.1"]).run_cycle()
    assert on.shown == [False]


# -- cards: upload on change, minimum time ------------------------------------


class Cards:
    """A service in cards mode whose page, clock and TV the test controls."""

    def __init__(self, tmp_path, fake=None, **env):
        self.text, self.now, self.renders = "71", datetime(2026, 1, 1, 12).astimezone(), 0
        self.fake = fake or FakeFrame()
        self.settings = Settings.from_env(
            {
                "LAYOUT": "cards",
                "HA_URL": "http://ha",
                "HA_TOKEN": "t",
                "FRAME_HOST": "tv",
                "DATA_DIR": str(tmp_path),
                "RETRIES": "1",
                **env,
            }
        )

        async def card_page(s, layout):
            return f"<p>{self.text}</p>", None

        async def card_renderer(s, html, tz):
            self.renders += 1
            return _png("same picture")  # too small a change to see in the picture

        @asynccontextmanager
        async def factory(_settings):
            if isinstance(self.fake, Exception):
                raise self.fake
            yield self.fake

        self.svc = Service(
            self.settings,
            frame_factory=factory,
            card_renderer=card_renderer,
            card_page=card_page,
            clock=lambda: self.now,
        )

    async def cycle(self, minutes=0, text=None, **kw):
        self.now += timedelta(minutes=minutes)
        if text is not None:
            self.text = text
        return await self.svc.run_cycle(**kw)


async def test_cards_upload_when_what_they_say_changes(tmp_path):
    cards = Cards(tmp_path)
    assert (await cards.cycle()).status == "uploaded"
    same = await cards.cycle(10)
    assert same.status == "unchanged" and same.reason == "nothing on the cards changed"
    assert cards.renders == 1  # nothing was drawn for an unchanged page
    # The picture looks the same to the difference hash, but the page says something else.
    assert (await cards.cycle(10, "72")).status == "uploaded"
    assert (await cards.cycle(10, force=True)).status == "uploaded"


async def test_change_threshold_zero_uploads_every_cycle(tmp_path):
    cards = Cards(tmp_path, DIFF_THRESHOLD="0")
    await cards.cycle()
    assert (await cards.cycle(10)).status == "uploaded"


async def test_minimum_time_holds_a_change_and_sends_the_latest(tmp_path):
    cards = Cards(tmp_path, MIN_UPLOAD_MIN="15")
    await cards.cycle()
    held = await cards.cycle(10, "72")
    assert held.status == "skipped" and held.reason.startswith("5 min left")
    assert cards.svc._upload_wait == 300
    assert (await cards.cycle(5, "73")).status == "uploaded"
    assert cards.svc._upload_wait == 0
    # Inside the minimum again, but with nothing new there is nothing to wait for.
    same = await cards.cycle(1)
    assert same.status == "unchanged" and cards.svc._upload_wait == 0
    assert (await cards.cycle(20)).status == "unchanged"


async def test_minimum_time_does_not_hold_what_was_asked_for(tmp_path):
    cards = Cards(tmp_path, MIN_UPLOAD_MIN="60")
    await cards.cycle()
    assert (await cards.cycle(1, force=True)).status == "uploaded"
    cards.svc.apply_settings(cards.settings)  # saving the settings shows the result at once
    assert (await cards.cycle(1)).status == "uploaded"


async def test_minimum_time_survives_a_clock_set_back(tmp_path):
    cards = Cards(tmp_path, MIN_UPLOAD_MIN="15")
    await cards.cycle()
    await cards.cycle(-60 * 24, "72")
    assert cards.svc._upload_wait == 15 * 60


# -- art mode -------------------------------------------------------------------


class ArtFrame(FakeFrame):
    def __init__(self, power="tv", confirm=True):
        super().__init__(power)
        self.confirm, self.switched = confirm, 0

    async def enter_art_mode(self, timeout):
        self.switched += 1
        self.calls.append("art mode")
        if self.confirm:
            self.power = "art"
        return self.confirm

    async def art_mode(self):
        return self.confirm


async def test_art_mode_sends_a_fresh_picture_then_switches_and_shows_it(tmp_path):
    cards = Cards(tmp_path, ArtFrame("tv"))
    result = await cards.svc.art_mode()
    assert result == {"status": "art", "power_before": "tv", "changed": True, "cycle": "uploaded"}
    fake = cards.fake
    cid = fake.images[-1]
    assert fake.calls.index(f"upload {cid}") < fake.calls.index("art mode")
    assert fake.shown == [False, True]  # held back while the app was on, shown after the switch


async def test_art_mode_leaves_a_tv_that_is_already_there_or_off(tmp_path):
    art = Cards(tmp_path / "a", ArtFrame("art"))
    assert (await art.svc.art_mode()) == {"status": "art", "power_before": "art", "changed": False}
    for power in ("off", "standby"):
        off = Cards(tmp_path / power, ArtFrame(power))
        assert (await off.svc.art_mode())["status"] == "tv_off"
        assert off.fake.switched == 0 and off.renders == 0
    assert art.fake.switched == 0 and art.renders == 0


async def test_art_mode_uploads_after_the_switch_if_only_in_art_mode(tmp_path):
    cards = Cards(tmp_path, ArtFrame("tv"), ONLY_IN_ARTMODE="true")
    result = await cards.svc.art_mode()
    assert result["cycle"] == "started"  # the answer does not wait for this upload
    await asyncio.gather(*cards.svc._tasks)
    assert cards.fake.calls.index("art mode") < cards.fake.calls.index(f"upload {cards.fake.images[-1]}")
    assert cards.fake.shown == [True]


async def test_art_mode_failures(tmp_path, monkeypatch):
    monkeypatch.setattr(service_mod, "ART_CONFIRM_S", 0.05)
    monkeypatch.setattr(service_mod, "ART_RETRY_S", 0.01)
    stubborn = Cards(tmp_path / "a", ArtFrame("tv", confirm=False))
    result = await stubborn.svc.art_mode()
    assert result["status"] == "not_confirmed" and stubborn.fake.switched > 1
    assert stubborn.fake.shown == [False]

    gone = Cards(tmp_path / "b", frame_mod.FrameUnreachable("tv not reachable"))
    assert (await gone.svc.art_mode())["status"] == "unreachable"

    dry = Cards(tmp_path / "c", ArtFrame(), DRY_RUN="true")
    assert (await dry.svc.art_mode())["status"] == "test_mode"
    assert dry.fake.switched == 0

    async with stubborn.svc._art_lock:
        assert (await stubborn.svc.art_mode())["status"] == "busy"


@pytest.mark.parametrize(
    ("failure", "status"),
    [
        (frame_mod.FrameNotAllowed("waiting"), "not_allowed"),
        (frame_mod.FrameNotPaired("no token"), "not_paired"),
    ],
)
async def test_art_mode_says_what_the_tv_is_waiting_for(tmp_path, failure, status):
    assert (await Cards(tmp_path, failure).svc.art_mode())["status"] == status


async def test_art_mode_timeout_before_asking_for_anything_is_unreachable(tmp_path, monkeypatch):
    class Silent(ArtFrame):
        async def power_state(self):
            await asyncio.sleep(1)

    monkeypatch.setattr(service_mod, "ART_ASK_S", 0.05)
    assert (await Cards(tmp_path, Silent()).svc.art_mode())["status"] == "unreachable"


async def test_art_mode_does_not_wait_for_a_slow_picture(tmp_path, monkeypatch):
    monkeypatch.setattr(service_mod, "ART_CYCLE_WAIT_S", 0.05)
    cards = Cards(tmp_path, ArtFrame("tv"))
    release = asyncio.Event()
    build = cards.svc.card_page

    async def slow(settings, layout):
        await release.wait()
        return await build(settings, layout)

    cards.svc.card_page = slow
    result = await cards.svc.art_mode()
    assert (result["status"], result["cycle"]) == ("art", "started")
    assert cards.fake.switched == 1 and cards.fake.images == ["MY_F0001"]  # nothing uploaded yet
    release.set()
    await asyncio.gather(*cards.svc._tasks)
    assert len(cards.fake.images) == 2  # sent once, and not a second time to get it shown
    assert cards.fake.shown == [False, True]  # it still ends up on screen


async def test_art_mode_opens_one_connection_at_a_time(tmp_path, monkeypatch):
    cards = Cards(tmp_path, ArtFrame("tv"))
    async with cards.svc.tv_lock:  # as while a scheduled upload runs
        asking = asyncio.create_task(cards.svc.art_mode())
        await asyncio.sleep(0.05)
        assert not asking.done() and cards.fake.switched == 0
    assert (await asking)["status"] == "art"

    monkeypatch.setattr(service_mod, "ART_TURN_S", 0.05)
    cards.fake.power = "tv"
    async with cards.svc.tv_lock:
        assert (await cards.svc.art_mode())["status"] == "busy"


def test_art_mode_answers_before_the_caller_gives_up():
    """The example rest_command waits 120 seconds."""
    waits = ("ART_TURN_S", "ART_ASK_S", "ART_CYCLE_WAIT_S", "ART_SWITCH_S")
    assert sum(getattr(service_mod, name) for name in waits) < 120


@pytest.mark.parametrize("call", ["upload", "delete"])
async def test_settings_saved_while_a_cycle_runs_are_not_lost(tmp_path, call):
    """The cycle must not write back what it read before the save, or nothing would be sent."""
    cards = Cards(tmp_path, MIN_UPLOAD_MIN="60")
    await cards.cycle()
    original = getattr(cards.fake, call)

    async def save_meanwhile(*args, **kwargs):
        setattr(cards.fake, call, original)
        cards.svc.apply_settings(cards.settings)  # e.g. a new matte, which no card page shows
        return await original(*args, **kwargs)

    setattr(cards.fake, call, save_meanwhile)
    assert (await cards.cycle(61, "72")).status == "uploaded"
    assert cards.svc.preview_pending
    assert (await cards.cycle(1)).status == "uploaded"
    assert (await cards.cycle(61)).status == "unchanged"


def _on_demand(tmp_path, fake, now, **env):
    settings = Settings.from_env(
        {
            "LAYOUT": "cards",
            "CARDS_ON_DEMAND": "true",
            "HA_URL": "http://ha",
            "HA_TOKEN": "t",
            "FRAME_HOST": "tv",
            "DATA_DIR": str(tmp_path),
            "RETRIES": "1",
            **env,
        }
    )
    settings.cards_file.parent.mkdir(parents=True, exist_ok=True)
    settings.cards_file.write_text(
        '{"version": 1, "style": {"dim": 30}, "cards": [{"id": "a", "type": "text", "options": {}}]}'
    )
    pages: list[tuple[int, int]] = []  # (cards, dim) of every page built

    async def card_page(_settings, layout):
        pages.append((len(layout["cards"]), layout["style"]["dim"]))
        return f"<p>{len(layout['cards'])}</p>", None

    async def card_renderer(_settings, html, timezone_id):
        return _png(html)

    @asynccontextmanager
    async def factory(_settings):
        yield fake

    svc = Service(
        settings,
        frame_factory=factory,
        clock=lambda: now[0],
        card_renderer=card_renderer,
        card_page=card_page,
    )
    return svc, pages


async def test_cards_on_demand_come_and_go(tmp_path):
    fake, now = FakeFrame(), [datetime(2026, 1, 1, 12)]
    svc, pages = _on_demand(tmp_path, fake, now, MIN_UPLOAD_MIN="60")

    assert (await svc.run_cycle()).status == "uploaded"
    assert pages[-1] == (0, 0) and svc.store.load().cards_on_screen is False

    svc.show_cards(5)
    assert (await svc.run_cycle()).status == "uploaded"  # does not wait for MIN_UPLOAD_MIN
    assert pages[-1] == (1, 30) and svc.store.load().cards_on_screen is True
    assert (await svc.run_cycle()).status == "unchanged"

    now[0] += timedelta(minutes=6)
    assert svc.cards_until() is None
    assert (await svc.run_cycle()).status == "uploaded"  # time is up: they leave at once
    assert pages[-1] == (0, 0) and svc.store.load().cards_on_screen is False


async def test_cards_on_demand_ignore_the_active_hours(tmp_path):
    fake, now = FakeFrame(), [datetime(2026, 1, 1, 3)]
    svc, pages = _on_demand(tmp_path, fake, now)
    svc.store.save(service_mod.State(cards_on_screen=False))

    assert (await svc.run_cycle()).status == "skipped"  # nothing asked for, outside the hours
    svc.show_cards(5)
    assert (await svc.run_cycle()).status == "uploaded"
    svc.hide_cards()
    assert (await svc.run_cycle()).status == "uploaded"
    assert pages[-1] == (0, 0)


async def test_cards_wait_for_a_tv_that_is_off(tmp_path):
    fake, now = FakeFrame("off"), [datetime(2026, 1, 1, 12)]
    svc, _ = _on_demand(tmp_path, fake, now)
    svc.show_cards(5)
    assert (await svc.run_cycle()).status == "skipped"
    fake.power = "art"
    assert (await svc.run_cycle()).status == "uploaded"
    assert svc.store.load().cards_on_screen is True


async def test_loop_wakes_when_the_cards_are_due_to_leave(tmp_path, monkeypatch):
    fake, now = FakeFrame(), [datetime(2026, 1, 1, 12)]
    svc, _ = _on_demand(tmp_path, fake, now, INTERVAL_MIN="30")
    svc.show_cards(5)
    waits = []

    async def wait_for(awaitable, timeout):
        awaitable.close()
        waits.append(timeout)
        raise asyncio.CancelledError

    monkeypatch.setattr(service_mod.asyncio, "wait_for", wait_for)
    with pytest.raises(asyncio.CancelledError):
        await svc.run_forever()
    assert waits[-1] == 5 * 60 + 1


async def test_cards_always_show_without_on_demand(tmp_path):
    fake, now = FakeFrame(), [datetime(2026, 1, 1, 12)]
    svc, pages = _on_demand(tmp_path, fake, now, CARDS_ON_DEMAND="false")
    assert (await svc.run_cycle()).status == "uploaded"
    assert pages[-1] == (1, 30)


def _flaky(tmp_path, fake, now, **env):
    """A cards service whose Home Assistant is in trouble while ``down[0]`` is set."""
    settings = Settings.from_env(
        {
            "LAYOUT": "cards",
            "HA_URL": "http://ha",
            "HA_TOKEN": "t",
            "FRAME_HOST": "tv",
            "DATA_DIR": str(tmp_path),
            "RETRIES": "1",
            **env,
        }
    )
    down, shots = [False], []

    async def card_page(_settings, layout):
        if down[0]:
            raise HATrouble("Home Assistant is starting up")
        return "<p>cards</p>", None

    async def warning_page(_settings, layout):
        return "<p>warning</p>", None

    async def card_renderer(_settings, html, timezone_id):
        shots.append(html)
        return _png(html)

    @asynccontextmanager
    async def factory(_settings):
        yield fake

    svc = Service(
        settings,
        frame_factory=factory,
        clock=lambda: now[0],
        card_renderer=card_renderer,
        card_page=card_page,
        warning_page=warning_page,
    )
    svc.preview_pending = False
    return svc, down, shots


async def test_keeps_the_picture_then_warns_then_recovers(tmp_path):
    fake, now = FakeFrame(), [datetime(2026, 1, 1, 12)]
    svc, down, shots = _flaky(tmp_path, fake, now, MIN_UPLOAD_MIN="60")
    assert (await svc.run_cycle()).status == "uploaded"

    down[0] = True
    for check in (1, 2):
        now[0] += timedelta(minutes=3)  # inside the minimum, which does not hide the trouble
        result = await svc.run_cycle()
        assert result.status == "skipped" and f"check {check} of 2" in result.reason
    assert shots == ["<p>cards</p>"]  # nothing drawn from a restarting Home Assistant

    now[0] += timedelta(minutes=3)
    result = await svc.run_cycle()
    assert result.status == "uploaded" and "connection warning" in result.reason
    assert shots[-1] == "<p>warning</p>" and svc.store.load().ha_warning is True
    now[0] += timedelta(minutes=3)
    assert (await svc.run_cycle()).status == "unchanged"

    down[0] = False
    result = await svc.run_cycle()  # the cards come back without waiting for MIN_UPLOAD_MIN
    assert result.status == "uploaded" and result.reason == "Home Assistant is back; cards restored"
    assert shots[-1] == "<p>cards</p>" and svc.store.load().ha_warning is False
    assert "back" not in (await svc.run_cycle(force=True)).reason  # said once


async def test_old_trouble_does_not_count(tmp_path):
    fake, now = FakeFrame(), [datetime(2026, 1, 1, 8)]
    svc, down, _ = _flaky(tmp_path, fake, now)
    down[0] = True
    await svc.run_cycle()
    await svc.run_cycle()
    now[0] += timedelta(hours=2)
    assert "check 1 of 2" in (await svc.run_cycle()).reason


async def test_loop_looks_again_soon_after_trouble(tmp_path, monkeypatch):
    fake, now = FakeFrame(), [datetime(2026, 1, 1, 12)]
    svc, down, _ = _flaky(tmp_path, fake, now, INTERVAL_MIN="30")
    down[0] = True
    waits = []

    async def wait_for(awaitable, timeout):
        awaitable.close()
        waits.append(timeout)
        raise asyncio.CancelledError

    monkeypatch.setattr(service_mod.asyncio, "wait_for", wait_for)
    with pytest.raises(asyncio.CancelledError):
        await svc.run_forever()
    assert waits[-1] == service_mod.HA_RETRY_S


async def test_a_push_by_hand_during_trouble_schedules_another_look(tmp_path, monkeypatch):
    fake, now = FakeFrame(), [datetime(2026, 1, 1, 12)]
    svc, down, shots = _flaky(tmp_path, fake, now)
    monkeypatch.setattr(service_mod, "HA_RETRY_S", 0.01)
    down[0] = True
    # Asked for by hand, or by an automation when Home Assistant starts: the same grace as the schedule.
    result = await svc.run_cycle(force=True)
    assert result.status == "skipped" and "keeping the picture (check 1 of 2)" in result.reason
    assert shots == []
    await asyncio.wait_for(svc._wake.wait(), timeout=2)  # the loop is told to look again

    down[0] = False
    assert (await svc.run_cycle()).status == "uploaded"
    assert shots[-1] == "<p>cards</p>"


async def test_a_push_by_hand_gets_the_warning_once_the_grace_is_used(tmp_path):
    fake, now = FakeFrame(), [datetime(2026, 1, 1, 12)]
    svc, down, shots = _flaky(tmp_path, fake, now)
    down[0] = True
    reasons = []
    for _ in range(3):
        reasons.append((await svc.run_cycle(force=True)).reason)
        now[0] += timedelta(minutes=3)
    assert "check 1 of 2" in reasons[0] and "check 2 of 2" in reasons[1]
    assert "showing the connection warning" in reasons[2] and shots == ["<p>warning</p>"]


async def test_a_device_that_is_off_does_not_start_an_outage_but_extends_one(tmp_path):
    fake, now = FakeFrame(), [datetime(2026, 1, 1, 12)]
    svc, down, shots = _flaky(tmp_path, fake, now)
    mode = ["off"]

    async def card_page(_settings, layout):
        if mode[0] == "down":
            raise HATrouble("Home Assistant stopped answering")
        raise HATrouble(
            "2 of the 2 entities on the cards are unavailable", ("<p>gaps</p>", None), "not_ready"
        )

    svc.card_page = card_page
    # Home Assistant answers and a printer is off: the cards go up as they are, with gaps.
    result = await svc.run_cycle()
    assert result.status == "uploaded" and shots == ["<p>gaps</p>"]
    # After a real outage, the same answer means Home Assistant is still coming back.
    mode[0] = "down"
    now[0] += timedelta(minutes=3)
    assert "check 1" in (await svc.run_cycle()).reason
    mode[0] = "off"
    now[0] += timedelta(minutes=3)
    assert "keeping the picture" in (await svc.run_cycle()).reason


async def test_remembers_what_home_assistant_was_like(tmp_path):
    fake, now = FakeFrame(), [datetime(2026, 1, 1, 12)]
    svc, down, _ = _flaky(tmp_path, fake, now)
    svc.settings.cards_file.parent.mkdir(parents=True, exist_ok=True)
    svc.settings.cards_file.write_text('{"version": 1, "cards": [{"id": "a", "type": "text"}]}')
    assert svc.ha_status is None
    await svc.run_cycle()
    assert svc.ha_status["state"] == "ok"
    down[0] = True
    await svc.run_cycle()
    assert svc.ha_status["state"] == "unreachable" and "starting up" in svc.ha_status["reason"]
    down[0] = False
    await svc.run_cycle()
    assert svc.ha_status["state"] == "ok" and svc.ha_status["reason"] == ""


async def test_next_run_is_the_retry_after_a_push_by_hand(tmp_path):
    fake, now = FakeFrame(), [datetime(2026, 1, 1, 12)]
    svc, down, _ = _flaky(tmp_path, fake, now)
    svc.next_run = now[0] + timedelta(minutes=30)
    down[0] = True
    await svc.run_cycle(force=True)
    assert svc.next_run == now[0] + timedelta(seconds=service_mod.HA_RETRY_S)
    svc._look_again_task.cancel()


async def test_forgets_old_trouble_while_no_cards_are_shown(tmp_path):
    fake, now = FakeFrame(), [datetime(2026, 1, 1, 12)]
    svc, _down, _ = _flaky(tmp_path, fake, now, CARDS_ON_DEMAND="true")
    svc._saw_ha("unreachable", "r")
    await svc.run_cycle(force=True)
    assert svc.ha_status is None
