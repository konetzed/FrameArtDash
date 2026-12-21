"""One render → compose → push → cleanup cycle, plus the scheduling loop."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import math
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any

from frameartdash import compose, frame as frame_mod, render as render_mod
from frameartdash.backgrounds import Backgrounds
from frameartdash.cards.store import LayoutStore
from frameartdash.config import Settings, in_window
from frameartdash.files import atomic_write
from frameartdash.ha import HATrouble
from frameartdash.history import History
from frameartdash.state import State, StateStore

log = logging.getLogger(__name__)

Renderer = Callable[[Settings], Awaitable[bytes]]
CardPage = Callable[[Settings, dict], Awaitable[tuple[str, str | None]]]  # (html, time zone)
CardRenderer = Callable[[Settings, str, str | None], Awaitable[bytes]]


async def build_card_page(settings: Settings, layout: dict) -> tuple[str, str | None]:
    from frameartdash.cards import page

    return await page.build(settings, layout, inline=True, check=True)


async def build_warning_page(settings: Settings, layout: dict) -> tuple[str, str | None]:
    from frameartdash.cards import page

    return await page.build_warning(settings, layout, inline=True)


def page_fingerprint(html: str, timezone_id: str | None) -> str:
    """Identifies everything a card page shows: values, icons, dates and the background."""
    return hashlib.sha256(f"{timezone_id}\n{html}".encode()).hexdigest()


FrameFactory = Callable[[Settings], Any]  # returns an async context manager yielding a Frame

# art_mode() answers a caller that gives up after two minutes, so these four stay below 120 together:
# the wait for another use of the TV to end, asking it what it is doing, waiting for a fresh picture,
# and the switch itself. Then: how long the TV has to confirm Art Mode, and the pause between asking.
ART_TURN_S = 25.0
ART_ASK_S = 20.0
ART_CYCLE_WAIT_S = 35.0
ART_SWITCH_S = 30.0
ART_CONFIRM_S = 20.0
ART_RETRY_S = 2.0
# tv_screen(): how long one change and read of the TV's settings may take.
SCREEN_SESSION_S = 30.0
# While Home Assistant cannot fill the cards (a restart, say), the picture on the TV is kept for this
# many checks, then replaced by the painting with a warning; and how soon the next check comes.
HA_GRACE = 2
HA_RETRY_S = 180.0
# How long the web page waits for a picture that is on its way to the TV before giving up.
TV_TURN_S = 60.0


class TVBusy(RuntimeError):
    """The app is still busy with the TV."""


@dataclass
class CycleResult:
    status: str  # uploaded | unchanged | skipped | rendered | error
    reason: str = ""
    content_id: str | None = None
    distance: int | None = None
    deleted: list[str] = field(default_factory=list)
    finished: str = field(default_factory=lambda: datetime.now().astimezone().isoformat(timespec="seconds"))

    def as_dict(self) -> dict:
        return asdict(self)


async def retry(op: Callable[[], Awaitable[Any]], attempts: int, what: str, base_delay: float = 2.0) -> Any:
    for attempt in range(1, attempts + 1):
        try:
            return await op()
        except Exception as e:
            if attempt == attempts:
                raise
            delay = base_delay * 2 ** (attempt - 1)
            log.warning("%s failed (%s), retry %d/%d in %.0fs", what, e, attempt, attempts - 1, delay)
            await asyncio.sleep(delay)


class Service:
    def __init__(
        self,
        settings: Settings,
        renderer: Renderer = render_mod.render,
        frame_factory: FrameFactory = frame_mod.connect,
        clock: Callable[[], datetime] = datetime.now,
        card_renderer: CardRenderer = render_mod.render_html,
        card_page: CardPage = build_card_page,
        warning_page: CardPage = build_warning_page,
    ) -> None:
        self.settings = settings
        self.renderer = renderer
        self.card_renderer = card_renderer
        self.card_page = card_page
        self.warning_page = warning_page
        self._ha_failures = 0  # checks in a row that found Home Assistant in trouble
        self._ha_failed_at: datetime | None = None
        self._ha_retry = False  # the last cycle found it in trouble, so look again soon
        self._look_again_task: asyncio.Task | None = None
        self.ha_status: dict | None = None  # what the last look at Home Assistant for the TV found
        self._upload_wait = 0.0  # seconds the last cycle was held back by MIN_UPLOAD_MIN
        self.frame_factory = frame_factory
        self.clock = clock
        self.store = StateStore(settings.state_file)
        self.history = History(settings.data_dir / "history")
        self.lock = asyncio.Lock()
        self._art_lock = asyncio.Lock()
        self.tv_lock = asyncio.Lock()  # one connection to the TV at a time
        self.last_result: CycleResult | None = None
        self.last_success: str | None = None
        self.last_jpeg: bytes | None = None
        self.next_run: datetime | None = None
        self._changes = 0  # counts saved settings
        self._seen_changes = 0  # that count when the running cycle read the state
        self._wake = asyncio.Event()
        self._show_queued = False
        self._tasks: set[asyncio.Task] = set()  # cycles nobody waits for
        # Render a preview even if the TV is off: on first start and after settings changes.
        self.preview_pending = self.history.preview_info() is None

    def apply_settings(self, settings: Settings) -> None:
        """Use new settings from the next cycle on and reschedule right away."""
        self.settings = settings
        self._changes += 1
        # The look may have changed even if the dashboard did not: skip the diff once.
        state = self.store.load()
        state.last_hash = None
        state.last_page = None
        self.store.save(state)
        self.preview_pending = True
        self._wake.set()

    async def show_now(self, settings: Settings) -> CycleResult:
        """Use new look settings and push right away (the user asked for this picture)."""
        self.settings = settings
        self.preview_pending = True
        if self._show_queued:  # the waiting cycle will use these settings
            return CycleResult("skipped", reason="already queued")
        self._show_queued = True
        return await self.run_cycle(force=True)

    async def render_draft(self, settings: Settings, layout: dict | None = None):
        """The finished picture for trial settings or a trial card layout. Saves nothing and
        never contacts the TV."""
        async with self.lock:
            if settings.layout == "cards":
                layout = layout or LayoutStore(settings.cards_file).load()
                try:
                    html, tz = await self.card_page(settings, layout)
                except HATrouble as trouble:
                    if not trouble.page:
                        raise
                    html, tz = trouble.page  # a preview shows things as they are
                shot = compose.load(await self.card_renderer(settings, html, tz))
                return shot if shot.size == settings.output_size else shot.resize(settings.output_size)
            shot = compose.load(await self.renderer(settings))
            return await asyncio.to_thread(compose.compose, shot, settings)

    # -- cards on demand -------------------------------------------------------

    @property
    def on_demand(self) -> bool:
        return self.settings.layout == "cards" and self.settings.cards_on_demand

    def cards_until(self) -> datetime | None:
        """When the cards that were asked for leave again; None if nobody asked or time is up."""
        try:
            until = datetime.fromisoformat(self.settings.cards_until_file.read_text().strip())
            return until if self.clock().astimezone() < until else None
        except (OSError, ValueError, TypeError):
            return None

    def cards_wanted(self) -> bool:
        """Whether the picture should carry the cards right now."""
        return not self.on_demand or self.cards_until() is not None

    def show_cards(self, minutes: int | None = None) -> datetime:
        """Put the cards on the painting for ``minutes`` (default CARDS_MINUTES) from now."""
        until = self.clock().astimezone() + timedelta(minutes=minutes or self.settings.cards_minutes)
        path = self.settings.cards_until_file
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, until.isoformat(timespec="seconds"))
        self._wake.set()
        return until

    def hide_cards(self) -> None:
        self.settings.cards_until_file.unlink(missing_ok=True)
        self._wake.set()

    @staticmethod
    def _card_layout(settings: Settings, cards: bool) -> dict:
        layout = LayoutStore(settings.cards_file).load()
        if cards:
            return layout
        # The painting alone, and not dimmed for text that is not there.
        return {**layout, "cards": [], "style": {**layout["style"], "dim": 0}}

    # -- art mode ------------------------------------------------------------

    async def art_mode(self) -> dict:
        """Switch a TV that is on to Art Mode, with a fresh picture. Never switches it off.

        Returns ``status``: art, tv_off, unreachable, not_allowed, not_paired, not_confirmed, busy,
        test_mode, not_configured or error. After a switch, ``cycle`` says how the fresh picture
        went, or "started" if it is still on its way.
        """
        s = self.settings
        if s.dry_run:
            return {"status": "test_mode"}
        if not s.frame_host:
            return {"status": "not_configured"}
        if self._art_lock.locked():
            return {"status": "busy"}
        async with self._art_lock:
            try:
                return await self._enter_art_mode(s)
            except frame_mod.FrameNotPaired as e:
                return {"status": "not_paired", "error": str(e)}
            except frame_mod.FrameNotAllowed as e:
                return {"status": "not_allowed", "error": str(e)}
            except frame_mod.FrameUnreachable as e:
                return {"status": "unreachable", "error": str(e)}
            except TVBusy as e:
                return {"status": "busy", "error": str(e)}
            except TimeoutError:
                return {"status": "not_confirmed", "error": "the TV did not answer in time"}
            except Exception as e:
                log.warning("Switching to Art Mode failed: %s", e)
                return {"status": "error", "error": str(e) or type(e).__name__}

    async def _enter_art_mode(self, s: Settings) -> dict:
        async with self.tv_turn(ART_TURN_S):
            try:
                async with asyncio.timeout(ART_ASK_S), self.frame_factory(s) as frame:
                    power = await frame.power_state()
            except TimeoutError:  # nothing has been asked of the TV yet
                return {"status": "unreachable", "error": "the TV did not answer in time"}
        if power not in frame_mod.POWER_ON_STATES:
            return {"status": "tv_off", "power_before": power}
        if power == "art":
            return {"status": "art", "power_before": power, "changed": False}

        # Fresh picture first, so an old one does not show. A slow or failed cycle does not stop the
        # switch: the caller is waiting for an answer.
        fresh = self._background(self.run_cycle(force=True))
        await asyncio.wait({fresh}, timeout=ART_CYCLE_WAIT_S)
        done = fresh.done()
        cycle = fresh.result().status if done else "started"
        log.info("Switching the TV to Art Mode (it was %s, cycle %s)", power, cycle)
        # A picture that is still on its way holds the TV. The switch goes ahead beside it.
        lock = self.tv_lock if done or not self.tv_lock.locked() else contextlib.nullcontext()
        async with asyncio.timeout(ART_SWITCH_S), lock, self.frame_factory(s) as frame:
            if not await self._confirm_art_mode(frame):
                return {"status": "not_confirmed", "power_before": power, "cycle": cycle}
            # Some Frames keep showing the previous picture until the new one is selected again.
            if cycle == "uploaded":
                await self._show_current(frame)
        if not done:
            self._background(self._show_when_ready(s, fresh))
        elif cycle == "skipped":  # held back while an app was on (ONLY_IN_ARTMODE)
            self._background(self.run_cycle(force=True))
            cycle = "started"
        return {"status": "art", "power_before": power, "changed": True, "cycle": cycle}

    async def _show_current(self, frame) -> None:
        """Put the uploaded picture on screen. A TV that does not is left as it is."""
        if current := self.store.load().current_id:
            try:
                await frame.select(current, show=True)
            except Exception as e:
                log.warning("Showing %s after the Art Mode switch failed: %s", current, e)

    async def _show_when_ready(self, s: Settings, fresh: asyncio.Task) -> None:
        """Finish a switch that did not wait for its picture, without sending it a second time."""
        status = (await fresh).status
        if status == "skipped":  # held back while an app was on: now it can go
            await self.run_cycle(force=True)
        elif status == "uploaded":  # sent while the TV still showed something else
            try:
                async with self.tv_lock, asyncio.timeout(ART_SWITCH_S), self.frame_factory(s) as frame:
                    await self._show_current(frame)
            except Exception as e:
                log.warning("Showing the new picture failed: %s", e)

    def _background(self, work) -> asyncio.Task:
        task = asyncio.create_task(work)
        self._tasks.add(task)  # the loop only holds a weak reference
        task.add_done_callback(self._tasks.discard)
        return task

    async def _confirm_art_mode(self, frame) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + ART_CONFIRM_S
        while (left := deadline - loop.time()) > 0:
            try:
                if await frame.enter_art_mode(left) or await frame.art_mode():
                    return True
            except Exception as e:  # the TV may not answer in the middle of a switch
                log.debug("Art Mode not there yet: %s", e)
            await asyncio.sleep(ART_RETRY_S)
        return False

    # -- the TV's own settings -----------------------------------------------

    @asynccontextmanager
    async def tv_turn(self, wait: float | None = None):
        """Wait for a running upload, so that a second connection to the TV is not opened."""
        try:
            await asyncio.wait_for(self.tv_lock.acquire(), TV_TURN_S if wait is None else wait)
        except TimeoutError:
            raise TVBusy("The app is busy with the TV. Try again in a moment.") from None
        try:
            yield
        finally:
            self.tv_lock.release()

    async def tv_screen(self, change: tuple[str, Any] | None = None) -> dict:
        """The TV's Art Mode settings, after making ``change`` (name, value) if one is given.

        Returns ``status``: ok (with ``screen``), tv_off, unreachable, not_allowed, not_paired,
        test_mode, not_configured, busy or error.
        """
        s = self.settings
        if s.dry_run:
            return {"status": "test_mode"}
        if not s.frame_host:
            return {"status": "not_configured"}
        try:
            async with self.tv_turn(), asyncio.timeout(SCREEN_SESSION_S):
                async with self.frame_factory(s) as frame:
                    power = await frame.power_state()
                    if power not in frame_mod.POWER_ON_STATES:
                        return {"status": "tv_off", "power": power}
                    if change:
                        await frame.set_screen(*change)
                        log.info("TV setting %s set to %s", *change)
                    return {"status": "ok", "screen": await frame.screen()}
        except frame_mod.FrameNotPaired as e:
            return {"status": "not_paired", "error": str(e)}
        except frame_mod.FrameNotAllowed as e:
            return {"status": "not_allowed", "error": str(e)}
        except frame_mod.FrameUnreachable as e:
            return {"status": "unreachable", "error": str(e)}
        except TVBusy as e:
            return {"status": "busy", "error": str(e)}
        except TimeoutError:
            return {"status": "error", "error": "the TV did not answer in time"}
        except Exception as e:
            log.warning("TV settings: %s", e)
            return {"status": "error", "error": str(e) or type(e).__name__}

    # -- cycle ---------------------------------------------------------------

    async def run_cycle(self, force: bool = False, upload: bool = True) -> CycleResult:
        """Run one cycle. ``force`` ignores the active hours and the diff check."""
        async with self.lock:
            try:
                await asyncio.to_thread(Backgrounds(self.settings.backgrounds_dir).expire_trash)
            except OSError as e:
                log.warning("Could not tidy the trash: %s", e)
            self._show_queued = False  # from here on the settings are being read
            self._ha_retry = False
            try:
                result = await self._cycle(force=force, upload=upload)
            except Exception as e:
                log.error("Cycle failed: %s", e, exc_info=log.isEnabledFor(logging.DEBUG))
                result = CycleResult("error", reason=str(e) or type(e).__name__)
            self.last_result = result
            if force and self._ha_retry:  # the loop did not run this one, so it does not know
                self._look_again_soon()
            if result.status in ("uploaded", "unchanged", "rendered"):
                self.last_success = result.finished
            if result.status != "error":
                log.info("Cycle %s%s", result.status, f": {result.reason}" if result.reason else "")
            return result

    async def _cycle(self, force: bool, upload: bool) -> CycleResult:
        s = self.settings
        if not s.configured:
            return CycleResult("skipped", reason=s.not_configured_reason)

        state = self._load_state()
        self._upload_wait = 0.0
        if not upload:
            await self._render_and_compose(state, force=True)
            return CycleResult("rendered", reason="preview, not uploaded")
        if s.dry_run:
            if not force and not in_window(s.active_hours, self.clock().time()):
                return CycleResult("skipped", reason="outside active hours")
            await self._render_and_compose(state, force=True)
            return CycleResult("rendered", reason="test mode, TV not contacted")

        # Cards that were just asked for, or whose time is up, do not wait.
        # Nor do they while the warning is up, so the cards come back as soon as they can.
        due = state.ha_warning or (self.on_demand and self.cards_wanted() != state.cards_on_screen)
        hold = not force and not due
        if not s.frame_host:
            result = CycleResult("skipped", reason="no TV IP address configured")
        elif hold and not in_window(s.active_hours, self.clock().time()):
            result = CycleResult("skipped", reason="outside active hours")
        elif (
            hold
            and (wait := self._seconds_to_wait(state))
            and (same := await self._cards_unchanged(state)) is not None  # trouble does not wait
        ):
            if same:
                result = CycleResult("unchanged", reason="nothing on the cards changed")
            else:
                self._upload_wait = wait
                result = CycleResult(
                    "skipped", reason=f"{math.ceil(wait / 60)} min left before another upload is allowed"
                )
        else:
            try:
                async with self.tv_lock:
                    result = await self._push(state, force)
            except frame_mod.FrameUnreachable as e:
                result = CycleResult("skipped", reason=str(e))

        if result.status == "skipped" and self.preview_pending and not self._ha_retry:
            try:
                await self._render_and_compose(state, force=True)
                result.reason += "; preview rendered"
            except HATrouble as trouble:
                log.warning("No preview: %s", trouble)
        return result

    def _load_state(self) -> State:
        self._seen_changes = self._changes
        return self.store.load()

    def _save_state(self, state: State) -> None:
        """Save what a cycle knows, without undoing settings saved while it ran."""
        if self._changes != self._seen_changes:
            state.last_hash = state.last_page = None  # as apply_settings left it
            self.preview_pending = True
        self.store.save(state)

    def _look_again_soon(self) -> None:
        """Wake the loop after HA_RETRY_S, so the cards do not wait for the next interval."""

        async def later() -> None:
            await asyncio.sleep(HA_RETRY_S)
            self._wake.set()

        if self._look_again_task is None or self._look_again_task.done():
            self._look_again_task = self._background(later())
            soon = self.clock() + timedelta(seconds=HA_RETRY_S)
            self.next_run = min(self.next_run or soon, soon)

    def _saw_ha(self, state: str, reason: str = "") -> None:
        checked = self.clock().astimezone().isoformat(timespec="seconds")
        self.ha_status = {"state": state, "reason": reason, "checked": checked}

    def _count_trouble(self, trouble: HATrouble) -> int:
        """How many checks in a row have found Home Assistant in trouble, this one included."""
        now = self.clock()
        if self._ha_failed_at and now - self._ha_failed_at > timedelta(seconds=4 * HA_RETRY_S):
            self._ha_failures = 0  # too long ago to be the same outage
        self._ha_failures += 1
        self._ha_failed_at = now
        self._ha_retry = True
        self._saw_ha(trouble.kind, str(trouble))
        log.warning("Home Assistant trouble, check %d: %s", self._ha_failures, trouble)
        return self._ha_failures

    async def _load_cards(self, s: Settings, layout: dict, state: State) -> tuple[str, str | None]:
        """The card page. Many unavailable entities only keep an outage going that was already seen:
        a printer or a lamp that is switched off must not take the cards off the picture by itself."""
        try:
            return await retry(lambda: self.card_page(s, layout), s.retries, "Load cards")
        except HATrouble as trouble:
            if trouble.kind == "not_ready" and trouble.page and not (self._ha_failures or state.ha_warning):
                return trouble.page
            raise

    async def _cards_unchanged(self, state: State) -> bool | None:
        """Whether there is nothing to wait for: the cards say what the TV already shows.
        None if Home Assistant is in trouble."""
        s = self.settings
        if s.layout != "cards" or not s.diff_threshold:
            return False
        layout = self._card_layout(s, self.cards_wanted())
        try:
            html, tz = await self._load_cards(s, layout, state)
        except HATrouble as trouble:
            self._saw_ha(trouble.kind, str(trouble))
            return None
        if layout["cards"]:
            self._saw_ha("ok")
        return page_fingerprint(html, tz) == state.last_page

    def _seconds_to_wait(self, state: State) -> float:
        """How much of MIN_UPLOAD_MIN is left. Nothing right after the settings changed."""
        minimum = self.settings.min_upload_min * 60
        if not minimum or not state.last_upload or state.last_hash is None:
            return 0.0
        try:
            since = self.clock().astimezone() - datetime.fromisoformat(state.last_upload)
        except (TypeError, ValueError):
            return 0.0
        # A clock that was set back must not hold uploads for longer than the minimum.
        return max(0.0, min(minimum, minimum - since.total_seconds()))

    async def _push(self, state: State, force: bool) -> CycleResult:
        s = self.settings
        async with self.frame_factory(s) as frame:
            power = await frame.power_state()
            if power not in frame_mod.POWER_ON_STATES:
                return CycleResult("skipped", reason=f"TV is {power}")
            if s.only_in_artmode and power != "art":
                return CycleResult("skipped", reason=f"TV is not in art mode ({power})")

            cards = self.cards_wanted()
            warning = ""
            try:
                rendered = await self._render_and_compose(state, force=force, cards=cards, gate=True)
                self._ha_failures = 0
                if s.layout == "cards" and cards:
                    self._saw_ha("ok")
                elif self.ha_status and self.ha_status["state"] != "ok":
                    self.ha_status = None  # no cards asked for, so nothing says how it is now
            except HATrouble as trouble:
                count = self._count_trouble(trouble)
                if count <= HA_GRACE:  # a push by hand or /refresh gets the same grace as the schedule
                    return CycleResult(
                        "skipped", reason=f"{trouble}; keeping the picture (check {count} of {HA_GRACE})"
                    )
                warning = f"{trouble}; showing the connection warning"
                rendered = await self._render_and_compose(state, force=force, cards=cards, warning=True)
            image, jpeg, new_hash, new_page, distance = rendered
            back = ""
            if state.ha_warning and cards and not warning:
                back = "Home Assistant is back; cards restored"
            if jpeg is None:
                if (state.cards_on_screen, state.ha_warning) != (cards, bool(warning)):
                    state.cards_on_screen, state.ha_warning = cards, bool(warning)  # already right
                    self._save_state(state)
                reason = "nothing on the cards changed" if new_page else f"hash distance {distance}"
                reason = warning or back or reason
                return CycleResult("unchanged", reason=reason, distance=distance)

            content_id = await retry(lambda: frame.upload(jpeg), s.retries, "Upload")
            log.info("Uploaded %s (%d KiB)", content_id, len(jpeg) // 1024)
            # Track it right away so a failing select does not leave an orphan behind.
            state.add(content_id)
            self._save_state(state)

            # Only show it right away while the TV is already in Art Mode, so live TV is never interrupted.
            await retry(lambda: frame.select(content_id, show=power == "art"), s.retries, "Select")
            state.current_id = content_id
            state.last_hash = new_hash
            state.last_page = new_page
            state.cards_on_screen = cards
            state.ha_warning = bool(warning)
            now = self.clock().astimezone()
            state.last_upload = now.isoformat(timespec="seconds")
            self._save_state(state)
            await asyncio.to_thread(self.history.add, image, content_id, now)
            self.history.mark_preview_uploaded(content_id)

            deleted = await self._delete_stale(frame, state)
            return CycleResult(
                "uploaded", reason=warning or back, content_id=content_id, distance=distance, deleted=deleted
            )

    async def _render_and_compose(
        self,
        state: State,
        force: bool,
        cards: bool | None = None,
        gate: bool = False,
        warning: bool = False,
    ):
        """Returns (image, jpeg, hash, page, distance); image and jpeg are None if unchanged.

        Cards are compared by what the page says, so a changed digit counts and nothing has to be
        rendered when it is the same. A dashboard can only be compared as a picture.

        With ``gate`` (the picture is for the TV), Home Assistant trouble raises HATrouble; without
        it, a preview shows things as they are. ``warning`` draws the connection warning instead.
        """
        s = self.settings
        started = time.monotonic()
        compare = not force and s.diff_threshold > 0
        new_page = None
        if s.layout == "cards":
            layout = self._card_layout(s, self.cards_wanted() if cards is None else cards)
            if warning:
                html, tz = await self.warning_page(s, layout)
            else:
                try:
                    html, tz = await self._load_cards(s, layout, state)
                except HATrouble as trouble:
                    if gate or not trouble.page:
                        raise
                    html, tz = trouble.page
            new_page = page_fingerprint(html, tz)
            if compare and new_page == state.last_page:
                return None, None, state.last_hash, new_page, None
            png = await retry(lambda: self.card_renderer(s, html, tz), s.retries, "Render")
        else:
            png = await retry(lambda: self.renderer(s), s.retries, "Render")
        shot = compose.load(png)
        new_hash = await asyncio.to_thread(compose.image_hash, shot)
        distance = compose.hash_distance(state.last_hash, new_hash)
        if compare and new_page is None and distance is not None and distance < s.diff_threshold:
            return None, None, new_hash, new_page, distance

        if s.layout == "cards":
            # The card page already is the finished picture.
            image = shot if shot.size == s.output_size else shot.resize(s.output_size)
        else:
            image = await asyncio.to_thread(compose.compose, shot, s)
        jpeg = await asyncio.to_thread(compose.to_jpeg, image, s.jpeg_quality)
        self.last_jpeg = jpeg
        self.preview_pending = False
        info = {
            "time": self.clock().astimezone().isoformat(timespec="seconds"),
            "seconds": round(time.monotonic() - started, 1),
            "url": s.target_url,
            "size_kb": len(jpeg) // 1024,
        }
        await asyncio.to_thread(self.history.save_preview, jpeg, png, info)
        if s.debug_images:
            self._save_debug(png, jpeg)
        return image, jpeg, new_hash, new_page, distance

    def _save_debug(self, png: bytes, jpeg: bytes) -> None:
        try:
            self.settings.debug_dir.mkdir(parents=True, exist_ok=True)
            (self.settings.debug_dir / "screenshot.png").write_bytes(png)
            (self.settings.debug_dir / "frame.jpg").write_bytes(jpeg)
        except OSError as e:
            log.warning("Could not write debug images: %s", e)

    # -- cleanup -------------------------------------------------------------

    async def _delete_stale(self, frame, state: State) -> list[str]:
        """Delete every managed image except the selected one. Never raises."""
        stale = state.stale_ids()
        if self.settings.cleanup_unmanaged:
            try:
                for cid in await frame.my_photos():
                    if cid != state.current_id and cid not in stale:
                        stale.append(cid)
            except Exception as e:
                log.warning("Listing My Photos failed: %s", e)
        if not stale:
            return []
        try:
            await frame.delete(stale)
        except Exception as e:
            log.warning("Deleting %s failed, will retry next cycle: %s", ", ".join(stale), e)
            return []
        state.forget(stale)
        self._save_state(state)
        log.info("Deleted %s", ", ".join(stale))
        return stale

    async def cleanup(self) -> list[str]:
        """Remove orphaned images left over from earlier runs."""
        async with self.lock:
            state = self._load_state()
            if not self.settings.frame_host:
                return []
            if not state.stale_ids() and not self.settings.cleanup_unmanaged:
                return []
            async with self.tv_lock, self.frame_factory(self.settings) as frame:
                if (await frame.power_state()) not in frame_mod.POWER_ON_STATES:
                    log.info("TV is not on, skipping startup cleanup")
                    return []
                return await self._delete_stale(frame, state)

    # -- loop ----------------------------------------------------------------

    async def run_forever(self) -> None:
        try:
            await self.cleanup()
        except frame_mod.FrameUnreachable as e:
            log.info("Startup cleanup skipped: %s", e)
        except Exception as e:
            log.warning("Startup cleanup failed: %s", e)
        while True:
            self._wake.clear()
            ending = self.cards_until() if self.on_demand else None
            await self.run_cycle()
            interval = self.settings.interval_min * 60
            if self._upload_wait:  # look again as soon as the minimum time is over
                interval = min(interval, self._upload_wait + 1)
            if self._ha_retry:
                interval = min(interval, HA_RETRY_S)
            # Wake when the cards are due to leave, also if that moment passed during the cycle.
            if self.on_demand and (until := self.cards_until() or ending):
                left = (until - self.clock().astimezone()).total_seconds()
                interval = min(interval, max(0.0, left) + 1)
            self.next_run = self.clock() + timedelta(seconds=interval)
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=interval)
            except TimeoutError:
                pass
