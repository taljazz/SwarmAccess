"""Swarm II's settings page: find, read and change its controls.

This is everything the add-on does to Swarm II, kept apart from NVDA's
speech and keyboard handling so ``tools/probe.py`` can drive the very same
code against the live app:

* the settings list, rebuilt from a fresh UI Automation snapshot;
* scrolling a control into view through the page scrollbar's RangeValue
  pattern, which Swarm II does expose;
* reading a switch or slider from the screen, but only after checking that
  nothing is covering it;
* changing one with a mouse click or drag at a position worked out from its
  rectangle, then reading it back to confirm what actually happened.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Optional

from . import model, pixels, screen, uia
from .model import Rect, Setting

# How long to wait for Swarm II to repaint after a scroll or a click.
SCROLL_SETTLE = 0.12
CHANGE_TIMEOUT = 0.8
CHANGE_POLL = 0.05
UNSEEN_TIMEOUT = 1.5  # how long a slider's thumb may stay out of sight after a drag
SLIDER_ATTEMPTS = 5
SMALL_DRAG = 10  # pixels
POPUP_SETTLE = 0.35

VIEWPORT_NAME = "qt_scrollarea_viewport"
PAGE_CONTAINERS = {model.OVERLAY_NAME, "qt_tabwidget_stackedwidget"}
SCROLLBAR_CLASS = "roccat_scrollbar_c"


@dataclass
class Scroller:
    """One Qt scroll area: what shows, what moves, and the bar that moves it."""

    viewport: object   # live UIA elements
    content: object
    scrollbar: object


@dataclass
class Reading:
    """What a control showed when it was looked at."""

    value: object = None      # True/False for a switch, a number for a slider, text otherwise
    enabled: bool = True
    hidden: bool = False      # covered, scrolled away or off screen: nothing could be read

    def describe(self, setting: Setting) -> str:
        if self.hidden:
            return "not visible"
        if setting.kind == model.SWITCH:
            text = pixels.describe_switch(self.value)
        elif setting.kind == model.SLIDER:
            text = setting.format_value(self.value)
        else:
            text = model.value_text(str(self.value)) if self.value else "blank"
        return text if self.enabled else text + ", unavailable"


class SwarmPage:
    """The live settings page of one Swarm II window."""

    def __init__(self, client, interfaces, hwnd: int):
        """``interfaces`` is comtypes' generated UIAutomationClient module."""
        self.client = client
        self.interfaces = interfaces
        self.range_value_interface = interfaces.IUIAutomationRangeValuePattern
        self.hwnd = hwnd
        self.settings: list[Setting] = []
        self._live: list = []
        self._scrollers: dict[str, Scroller] = {}
        self._page_parts: list = []      # live elements whose children say which page shows
        self._signature: tuple = ()
        self._snap: Optional[model.Snapshot] = None
        self.unspeakable = False         # Swarm II's text is in a script the user's speech cannot read

    # -- snapshot -----------------------------------------------------------

    def refresh(self) -> None:
        """Rebuild the list.  Raises COMError if the window has gone away."""
        root = self.client.ElementFromHandle(self.hwnd)
        snap, live = uia.take_snapshot(self.client, root)
        self._live = live
        self._snap = snap
        self.settings = model.build_settings(snap)
        self.unspeakable = any(model.is_unspeakable(label.name) for label in snap.labels)
        # Which page is showing comes down to the children of two containers:
        # the overlay (an app Settings panel is added over the device page)
        # and the module stack (home screen or device page).
        self._page_parts = [live[e.index] for e in snap.elements
                            if e.object_name in PAGE_CONTAINERS]
        self._signature = self._current_signature()
        self._scrollers = {}
        # Every scroll area: the device page has one, the app Settings screen
        # another.  A scroll area's bar has no object name, so it is matched
        # by standing against the viewport's right edge.
        bars = [e for e in snap.elements if e.class_name == SCROLLBAR_CLASS and e.rect is not None]
        for viewport in snap.elements:
            if viewport.object_name != VIEWPORT_NAME or viewport.rect is None:
                continue
            content = next((e for e in snap.elements if e.parent_path == viewport.automation_id), None)
            bar = next((b for b in bars
                        if abs(b.rect.left - viewport.rect.right) <= 8
                        and abs(b.rect.top - viewport.rect.top) <= 8), None)
            if content is not None and bar is not None:
                self._scrollers[viewport.automation_id] = Scroller(
                    live[viewport.index], live[content.index], live[bar.index])

    def _current_signature(self) -> tuple:
        children = []
        for part in self._page_parts:
            found = part.FindAll(uia.TreeScope_Children, self.client.CreateTrueCondition())
            children.append(tuple(found.GetElement(i).CurrentAutomationId for i in range(found.Length)))
        return tuple(children)

    def page_changed(self) -> bool:
        """True when Swarm II has switched screens since the list was built (under a millisecond)."""
        try:
            return self._current_signature() != self._signature
        except Exception:  # the containers themselves are gone
            return True

    def live(self, element: model.Element):
        return self._live[element.index]

    def rect(self, setting: Setting) -> Optional[Rect]:
        return uia.current_rect(self.live(setting.element))

    def _showing(self, rect: Rect) -> bool:
        """True when nothing covers ``rect``, once any value bubble there has gone."""
        screen.wait_for_bubble(self.hwnd, rect)
        return screen.is_showing(self.hwnd, rect)

    # -- scrolling ----------------------------------------------------------

    def bring_into_view(self, setting: Setting) -> Optional[Rect]:
        """Scroll until the control is wholly on screen; its rectangle, or None if it cannot be seen."""
        rect = self.rect(setting)
        if rect is None:
            return None
        scroller = self._scroller_for(setting)
        viewport = uia.current_rect(scroller.viewport) if scroller is not None else None
        if viewport is not None and not viewport.contains(rect) and self._scroll_to(scroller, rect, viewport):
            time.sleep(SCROLL_SETTLE)
            rect = self.rect(setting)
        if rect is None or not self._showing(rect):
            return None
        return rect

    def _scroller_for(self, setting: Setting) -> Optional[Scroller]:
        """The innermost scroll area holding the control."""
        aid = setting.element.automation_id
        holders = [v for v in self._scrollers if aid.startswith(v + ".")]
        return self._scrollers[max(holders, key=len)] if holders else None

    def _scroll_to(self, scroller: Scroller, rect: Rect, viewport: Rect) -> bool:
        content = uia.current_rect(scroller.content)
        pattern = uia.range_value_pattern(scroller.scrollbar, self.range_value_interface)
        if content is None or pattern is None:
            return False
        low, high = pattern.CurrentMinimum, pattern.CurrentMaximum
        travel = content.height - viewport.height
        if high <= low or travel <= 0:
            return False
        # The scrollbar counts in Qt's logical pixels; the rectangles are
        # physical.  At 150% scaling one step of the bar is 1.5 pixels.
        per_step = travel / (high - low)
        wanted_top = (rect.top - content.top) + rect.height / 2 - viewport.height / 2
        pattern.SetValue(max(low, min(high, low + wanted_top / per_step)))
        return True

    # -- reading ------------------------------------------------------------

    def read(self, setting: Setting, scroll: bool = True) -> Reading:
        if setting.kind in (model.STATUS, model.DEVICE):
            text = ""
            if setting.value_element is not None:
                text = uia.current_name(self.live(setting.value_element)).strip()
            return Reading(text or setting.status_value)
        if setting.kind == model.COMBO:
            return Reading(uia.current_value(self.live(setting.element)))
        rect = self.bring_into_view(setting) if scroll else self.rect(setting)
        if rect is None or not self._showing(rect):
            return Reading(hidden=True)
        return self._read_pixels(setting, rect)

    def _read_pixels(self, setting: Setting, rect: Rect) -> Reading:
        captured = screen.capture(rect)
        if setting.kind == model.SWITCH:
            state = pixels.read_switch(captured)
            return Reading(state)
        value, enabled = pixels.read_slider(captured, setting)
        return Reading(None if value is None else setting.snap(value), enabled)

    # -- changing -----------------------------------------------------------

    def toggle(self, setting: Setting) -> tuple[Reading, Reading]:
        """Click a switch; returns the readings before and after."""
        return self.set_switch(setting, None)

    def set_switch(self, setting: Setting, on: Optional[bool]) -> tuple[Reading, Reading]:
        """Turn a switch on or off (None flips it).  Clicks only if it needs to change."""
        rect = self.bring_into_view(setting)
        if rect is None:
            return Reading(hidden=True), Reading(hidden=True)
        before = self._read_pixels(setting, rect)
        if before.value is None or (on is not None and before.value == on):
            return before, before
        screen.click(int(rect.center_x), int(rect.center_y))
        return before, self._wait_for_change(setting, before)

    def set_slider(self, setting: Setting, target: float) -> tuple[Reading, Reading]:
        """Move a slider to ``target`` by dragging its thumb; returns the readings before and after.

        Where Swarm II puts the thumb for a given drag wobbles by about one
        step (0.1 dB on the equalizer, under 3 pixels), so the slider is read
        back after each drag.  If it landed short or long, the aim is moved by
        that many steps' worth of pixels (half as far once it has overshot) and
        the thumb dragged again, up to ``SLIDER_ATTEMPTS`` drags in all.
        """
        rect = self.bring_into_view(setting)
        if rect is None:
            return Reading(hidden=True), Reading(hidden=True)
        before = self._read_pixels(setting, rect)
        if before.value is None or not before.enabled:
            return before, before
        target = setting.snap(target)
        length, thickness = (rect.height, rect.width) if setting.vertical else (rect.width, rect.height)
        insets = pixels.insets_for(setting, thickness)
        goal = pixels.position_for_value(target, length, setting.minimum, setting.maximum, setting.vertical, insets)
        pixels_per_unit = (length - insets[0] - insets[1]) / (setting.maximum - setting.minimum)
        latest = before
        gain = 1.0
        last_miss = 0.0
        for _attempt in range(SLIDER_ATTEMPTS):
            if latest.value == target:
                break
            if not self._drag_thumb(setting, rect, goal):
                break
            landed = self._settled_reading(setting)
            if landed.hidden or landed.value is None:
                return before, landed
            if landed.value != target:
                # Aim off by however far it missed (upwards is smaller on a
                # vertical slider).  If the last correction overshot, halve
                # the next one, so the aim closes in from both sides.
                miss = (target - landed.value) * pixels_per_unit
                if miss * last_miss < 0:
                    gain /= 2
                last_miss = miss
                goal += (-miss if setting.vertical else miss) * gain
            latest = landed
        return before, latest

    def _drag_thumb(self, setting: Setting, rect: Rect, goal: float) -> bool:
        """Drag the thumb from where it is drawn to ``goal`` (pixels from the slider's start)."""
        center = self._thumb(setting, rect)
        if center is None:
            return False
        if abs(goal - center) < SMALL_DRAG:
            # Swarm II ignores a drag of only a few pixels, and one that swings
            # out and back within a single press.  So a small correction is two
            # drags: well away first, then back to the goal.
            away = center - SMALL_DRAG * 2 if center - SMALL_DRAG * 2 > 0 else center + SMALL_DRAG * 2
            self._drag_along(setting, rect, center, away)
            time.sleep(CHANGE_POLL * 2)
            center = self._thumb(setting, rect)
            if center is None:
                return False
        self._drag_along(setting, rect, center, goal)
        return True

    def _thumb(self, setting: Setting, rect: Rect) -> Optional[float]:
        center, enabled = pixels.thumb_center(screen.capture(rect), setting.vertical)
        return center if enabled else None

    @staticmethod
    def _drag_along(setting: Setting, rect: Rect, start: float, end: float) -> None:
        """Drag along the slider's axis between two positions measured from its start.

        The pointer then walks 60 pixels along the slider and off its side,
        which is what makes Swarm II take its value bubble down.
        """
        length, thickness = (rect.height, rect.width) if setting.vertical else (rect.width, rect.height)
        along = 60 if end < length / 2 else -60
        path = [(along, 0), (along + 4, 0), (along + 4, thickness * 0.7), (along + 4, thickness * 1.4)]
        if setting.vertical:
            x = int(rect.center_x)
            screen.drag(x, int(round(rect.top + start)), x, int(round(rect.top + end)),
                        leave=[(aside, forward) for forward, aside in path])
        else:
            y = int(rect.center_y)
            screen.drag(int(round(rect.left + start)), y, int(round(rect.left + end)), y,
                        leave=path)

    def _settled_reading(self, setting: Setting) -> Reading:
        """Read a control once it has stopped moving after a drag.

        Two equal readings mean it has settled, but only if they are values.
        Just after an equalizer band is first moved its thumb can be out of
        sight for a moment (seen twice on 2026-12-22, cause not known); two
        blanks in a row were then spoken as "unknown, unavailable" although
        Swarm II had made the change.
        """
        time.sleep(SCROLL_SETTLE)
        previous = None
        started = time.monotonic()
        while True:
            rect = self.rect(setting)
            if rect is None or not self._showing(rect):
                return Reading(hidden=True)
            reading = self._read_pixels(setting, rect)
            elapsed = time.monotonic() - started
            if reading.value is None:
                if elapsed > UNSEEN_TIMEOUT:
                    return reading
            elif (previous is not None and reading.value == previous.value) or elapsed > CHANGE_TIMEOUT:
                return reading
            previous = reading
            time.sleep(CHANGE_POLL)

    def _wait_for_change(self, setting: Setting, before: Reading) -> Reading:
        """Read again until the control shows something new, or the timeout passes."""
        deadline = time.monotonic() + CHANGE_TIMEOUT
        latest = before
        while time.monotonic() < deadline:
            time.sleep(CHANGE_POLL)
            rect = self.rect(setting)
            if rect is None or not self._showing(rect):
                return Reading(hidden=True)
            latest = self._read_pixels(setting, rect)
            if latest.value != before.value and latest.value is not None:
                # A switch animates; give it one more beat to finish moving.
                time.sleep(CHANGE_POLL)
                return self._read_pixels(setting, rect)
        return latest

    def choose_option(self, setting: Setting, step: int = 0,
                      name: Optional[str] = None) -> tuple[Reading, Reading, list[str]]:
        """Pick the next (+1) or previous (-1) option of a combo box, or the one called ``name``.

        Swarm II's combo boxes open a standard Qt list, and UI Automation can
        open it and name its items.  But neither Invoke nor Select on an item
        commits the choice (tried 2026-10-14), so the option is clicked, once
        the click point is confirmed to be Swarm II's own popup.
        Returns the readings before and after, and the option names.
        """
        combo = self.live(setting.element)
        before = Reading(uia.current_value(combo))
        expander = uia.pattern(combo, uia.UIA_ExpandCollapsePatternId,
                               self.interfaces.IUIAutomationExpandCollapsePattern)
        if expander is None:
            return before, before, []
        expander.Expand()
        try:
            items = []
            deadline = time.monotonic() + CHANGE_TIMEOUT
            while not items and time.monotonic() < deadline:
                time.sleep(CHANGE_POLL)
                items = uia.list_items(self.client, combo)
            names = [item.CurrentName for item in items]
            if not items:
                return before, before, names
            # The popup slides open; a click while it moves can change what the
            # combo box shows without Swarm II acting on it (seen 2026-10-14).
            time.sleep(POPUP_SETTLE)
            current = names.index(before.value) if before.value in names else 0
            if name is not None:
                wanted = names.index(name) if name in names else -1
            else:
                wanted = current + step
            if not 0 <= wanted < len(items):
                return before, before, names
            target = uia.current_rect(items[wanted])
            if target is None or not screen.belongs_to_process(self.hwnd, target):
                return before, Reading(hidden=True), names
            screen.click(int(target.center_x), int(target.center_y))
        finally:
            time.sleep(CHANGE_POLL)
            if expander.CurrentExpandCollapseState != uia.ExpandCollapseState_Collapsed:
                expander.Collapse()
        deadline = time.monotonic() + CHANGE_TIMEOUT
        after = before
        while time.monotonic() < deadline:
            after = Reading(uia.current_value(combo))
            if after.value != before.value:
                break
            time.sleep(CHANGE_POLL)
        return before, after, names

    def open_list(self, setting: Setting) -> bool:
        """Open a combo box's popup and give focus to its chosen option."""
        combo = self.live(setting.element)
        expander = uia.pattern(combo, uia.UIA_ExpandCollapsePatternId,
                               self.interfaces.IUIAutomationExpandCollapsePattern)
        if expander is None:
            return False
        combo.SetFocus()
        expander.Expand()
        current = uia.current_value(combo)
        deadline = time.monotonic() + CHANGE_TIMEOUT
        while time.monotonic() < deadline:
            items = uia.list_items(self.client, combo)
            if items:
                chosen = next((i for i in items if i.CurrentName == current), items[0])
                chosen.SetFocus()
                return True
            time.sleep(CHANGE_POLL)
        return False

    def open_device(self, setting: Setting) -> bool:
        """Click a headset's tile on the home screen to open its settings page.

        Only the click point has to be Swarm II's: the tile fills the window,
        so a window covering one corner of it does not matter.
        """
        rect = self.rect(setting)
        if rect is None:
            return False
        x, y = int(rect.center_x), int(rect.center_y)
        if screen.window_at(x, y) != self.hwnd:
            return False
        screen.click(x, y)
        return True

    # -- language -----------------------------------------------------------

    def _click_element(self, element: Optional[model.Element]) -> bool:
        """Click an unlisted control (a sidebar tool, Back) if Swarm II is what shows there."""
        rect = uia.current_rect(self.live(element)) if element is not None else None
        if rect is None or not self._showing(rect):
            return False
        screen.click(int(rect.center_x), int(rect.center_y))
        return True

    def open_app_settings(self) -> bool:
        """Click the gear in the sidebar.  Swarm II takes about a second to open its Settings."""
        tools = model.sidebar_tools(self._snap)
        return self._click_element(tools.get("Settings"))

    @property
    def language_setting(self) -> Optional[Setting]:
        return next((s for s in self.settings if s.element.object_name == model.LANGUAGE_COMBO), None)

    def choose_english(self) -> bool:
        """On Swarm II's Settings screen, pick English; True once the combo box says so."""
        setting = self.language_setting
        if setting is None:
            return False
        if uia.current_value(self.live(setting.element)) == "English":
            return True
        _before, after, _names = self.choose_option(setting, name="English")
        return after.value == "English"

    def close_app_settings(self) -> bool:
        """The Back button, which returns from Settings to the headset's page."""
        return self._click_element(self._snap.find("btn_back"))

    def focus(self, setting: Setting) -> None:
        """Give keyboard focus to a real Swarm II control (the combo boxes can take it)."""
        self.live(setting.element).SetFocus()
