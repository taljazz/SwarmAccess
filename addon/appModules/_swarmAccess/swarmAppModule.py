"""The NVDA app module for Turtle Beach Swarm II.

Two things happen here:

1. **Names.**  Swarm II's combo boxes and buttons can take keyboard focus but
   have no names, so Tab lands on "combo box, BOLD" or just "button".  An
   overlay class gives each one the name ``model.name_for_focusable`` works
   out from the label beside it.

2. **The settings list.**  Swarm II's switches and sliders cannot take focus
   at all.  While Swarm II's main window has focus, the arrow keys walk a
   list of every setting instead, and Left/Right, Space and Home/End change
   the one you are on.  See ``SwarmAppModule.__gestures`` for the keys.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes

import time

import addonHandler
import api
import appModuleHandler
import controlTypes
import core
import languageHandler
import mouseHandler
import ui
import UIAHandler
import winUser
from logHandler import log
from NVDAObjects.UIA import UIA
from scriptHandler import script

from . import model
from .page import SwarmPage

try:
    addonHandler.initTranslation()
except Exception:  # running from NVDA's developer scratchpad, outside an add-on
    pass

WINDOW_TITLE = "Turtle Beach Swarm II"
CATEGORY = "SwarmAccess"
# Swarm II classes that can take focus or be reached by object navigation
# but arrive without a name.
UNNAMED_CLASSES = {
    "roccat_combobox_c",
    "roccat_rotation_button_c",
    "roccat_fade_button_c",
    "roccat_colorize_button_c",
}
# Space and Enter belong to these when they have focus (Reset, Help, Save...).
BUTTON_ROLES = {controlTypes.Role.BUTTON, controlTypes.Role.TOGGLEBUTTON}
# Focus in any of these means a popup or text field is in charge of the arrows.
PASS_THROUGH_ROLES = {
    controlTypes.Role.LIST,
    controlTypes.Role.LISTITEM,
    controlTypes.Role.MENU,
    controlTypes.Role.MENUITEM,
    controlTypes.Role.POPUPMENU,
    controlTypes.Role.EDITABLETEXT,
}
# Spoken for each kind of setting, through NVDA's own role names so they
# follow the user's language.
ROLE_FOR_KIND = {
    model.DEVICE: controlTypes.Role.BUTTON,
    model.SWITCH: controlTypes.Role.SWITCH,
    model.SLIDER: controlTypes.Role.SLIDER,
    model.COMBO: controlTypes.Role.COMBOBOX,
}
# Keys that belong to the settings list.  They are bound only while the list
# is in charge (see AppModule._update_bindings), so inside a combo box's
# popup or on a button every keystroke reaches Swarm II untouched.
LIST_GESTURES = {
    "kb:downArrow": "next",
    "kb:upArrow": "previous",
    "kb:control+home": "first",
    "kb:control+end": "last",
    "kb:pageDown": "next_section",
    "kb:pageUp": "previous_section",
    "kb:rightArrow": "increase",
    "kb:leftArrow": "decrease",
    "kb:shift+rightArrow": "increase_fine",
    "kb:shift+leftArrow": "decrease_fine",
    "kb:end": "maximum",
    "kb:home": "minimum",
}
# Space and Enter go to whatever was heard last: the setting, once an arrow key
# has moved to one, or the button Tab has just reached (Reset, Help, Save...).
ACTIVATE_GESTURES = {"kb:space": "activate", "kb:enter": "activate"}
# How long a snapshot of the page stays good enough for naming focus.
NAME_SNAPSHOT_AGE = 2.0


def _uia_class(obj) -> str:
    try:
        return obj.UIAElement.cachedClassName
    except Exception:  # not in NVDA's cache request on every version
        return obj.UIAElement.currentClassName


def _find_main_window(process_id: int) -> int | None:
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(hwnd, _):
        if (ctypes.windll.user32.IsWindowVisible(hwnd)
                and winUser.getWindowThreadProcessID(hwnd)[0] == process_id
                and winUser.getWindowText(hwnd) == WINDOW_TITLE
                and winUser.getClassName(hwnd).endswith("QWindowIcon")):
            rect = wintypes.RECT()
            ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect))
            found.append(((rect.right - rect.left) * (rect.bottom - rect.top), hwnd))
        return True

    ctypes.windll.user32.EnumWindows(visit, 0)
    return max(found)[1] if found else None


class NamedSwarmControl(UIA):
    """A Swarm II control named from the label beside it."""

    def _get_name(self):
        name = super().name
        if name:
            return name
        return self.appModule.name_for(self) or name


class AppModule(appModuleHandler.AppModule):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._page: SwarmPage | None = None
        self._position = 0
        self._name_snapshot = None
        self._name_snapshot_time = 0.0
        self._hinted = False
        self._language_checked = False
        # True once a list key has spoken a setting, until focus moves to another control.
        self._on_list = False
        self._last_focus = None
        model.speech_reads_cjk = languageHandler.getLanguage()[:2] in ("zh", "ja", "ko")

    # -- naming -------------------------------------------------------------

    def chooseNVDAObjectOverlayClasses(self, obj, clsList):
        if isinstance(obj, UIA) and _uia_class(obj) in UNNAMED_CLASSES:
            clsList.insert(0, NamedSwarmControl)

    def name_for(self, obj) -> str | None:
        snap = self._snapshot_for_names(obj)
        if snap is None:
            return None
        automation_id = obj.UIAAutomationId
        if automation_id:
            element = next((e for e in snap.elements if e.automation_id == automation_id), None)
            return model.name_for_focusable(snap, element) if element else None
        if _uia_class(obj) == "roccat_colorize_button_c":
            return self._sidebar_name(snap, obj)
        return None

    def _sidebar_name(self, snap, obj) -> str | None:
        """The left-hand tool buttons have no object names, only an order."""
        location = obj.location
        if location is None:
            return None
        for name, element in model.sidebar_tools(snap).items():
            if (element.rect.left, element.rect.top) == (location.left, location.top):
                return name
        return None

    def _snapshot_for_names(self, obj):
        now = time.monotonic()
        if self._name_snapshot is None or now - self._name_snapshot_time > NAME_SNAPSHOT_AGE:
            page = self._ensure_page(obj.windowHandle)
            if page is None:
                return None
            from .uia import take_snapshot
            try:
                root = page.client.ElementFromHandle(page.hwnd)
                self._name_snapshot, _ = take_snapshot(page.client, root)
            except Exception:
                log.debugWarning("SwarmAccess: snapshot for names failed", exc_info=True)
                return None
            self._name_snapshot_time = now
        return self._name_snapshot

    # -- the page -----------------------------------------------------------

    def _main_window(self, hwnd: int) -> int | None:
        """Swarm II's visible main window, if ``hwnd`` belongs to Swarm II.

        Swarm II keeps hidden top-level windows with the same title and class
        as the real one, and a combo box's popup also shares the title (class
        Qt...QWindowPopup...).  So the main window is found from the process,
        as the largest visible Qt...QWindowIcon window titled like Swarm II,
        never from wherever focus happens to be.
        """
        if not hwnd or winUser.getWindowThreadProcessID(hwnd)[0] != self.processID:
            return None
        return _find_main_window(self.processID)

    def _ensure_page(self, hwnd: int) -> SwarmPage | None:
        main = self._main_window(hwnd)
        if main is None:
            return None
        if self._page is None or self._page.hwnd != main:
            self._page = SwarmPage(UIAHandler.handler.clientObject, UIAHandler.UIA, main)
            self._refresh()
        return self._page

    def _refresh(self) -> None:
        previous = self._current_key()
        try:
            self._page.refresh()
        except Exception:
            # Most often the window was replaced; the next key press finds the new one.
            log.debugWarning("SwarmAccess: could not read Swarm II's controls", exc_info=True)
            self._page.settings = []
            self._page.hwnd = 0
        settings = self._page.settings
        keys = [s.key for s in settings]
        self._position = keys.index(previous) if previous in keys else min(self._position, max(0, len(keys) - 1))

    def _current_key(self) -> str | None:
        if self._page and 0 <= self._position < len(self._page.settings):
            return self._page.settings[self._position].key
        return None

    def _list_ready(self, activating: bool = False) -> bool:
        """True when a key belongs to the settings list rather than to Swarm II.

        ``activating`` is for Space and Enter, which a focused button keeps
        until an arrow key has moved to a setting.
        """
        focus = api.getFocusObject()
        if focus is None or focus.appModule is not self or focus.role in PASS_THROUGH_ROLES:
            return False
        if activating and focus.role in BUTTON_ROLES and not self._on_list:
            return False
        if self._ensure_page(focus.windowHandle) is None:
            return False
        if not self._page.settings or self._page.page_changed():
            # Swarm II switched screens (home, device page, app Settings).
            self._position = 0
            self._refresh()
        return bool(self._page.settings)

    def _update_bindings(self, focus) -> None:
        """Attach the list's keys when the list is in charge, detach them otherwise.

        Detaching rather than re-sending keys matters: a key NVDA re-sends is
        injected, and Swarm II's popups did not act on injected arrow keys.
        """
        in_list = (
            focus is not None and focus.appModule is self
            and focus.role not in PASS_THROUGH_ROLES
            and self._main_window(focus.windowHandle) is not None
        )
        activating = in_list and (self._on_list or focus.role not in BUTTON_ROLES)
        for table, wanted in ((LIST_GESTURES, in_list), (ACTIVATE_GESTURES, activating)):
            for gesture, name in table.items():
                if wanted:
                    self.bindGesture(gesture, name)
                else:
                    try:
                        self.removeGestureBinding(gesture)
                    except LookupError:
                        pass

    def event_appModule_gainFocus(self):
        # Swarm II's pages change behind our back (device unplugged, another
        # page opened), so start each visit from a fresh look at the window.
        if self._page is not None:
            self._refresh()
        self._language_checked = False
        self._on_list = False
        self._update_bindings(api.getFocusObject())

    def event_gainFocus(self, obj, nextHandler):
        nextHandler()
        # Our own clicks can make Swarm II report the same control again; only
        # a move to a different one takes Space and Enter off the list.
        # Compared as controls: the sidebar buttons have no AutomationId to tell them apart.
        if self._last_focus is None or obj != self._last_focus:
            self._last_focus = obj
            self._on_list = False
        self._update_bindings(obj)
        if not self._hinted and self._main_window(obj.windowHandle):
            self._hinted = True
            self._say(_("SwarmAccess: arrow keys move through the settings"))
        self._check_language(obj)
        # Tabbing to a combo box that is in the list moves the list there too.
        if self._page and isinstance(obj, UIA) and obj.UIAAutomationId:
            for i, s in enumerate(self._page.settings):
                if s.element.automation_id == obj.UIAAutomationId:
                    self._position = i
                    break

    def _check_language(self, obj) -> None:
        """Once a visit, say so if Swarm II's text is in a script the user's speech cannot read."""
        if self._language_checked or self._ensure_page(obj.windowHandle) is None:
            return
        self._language_checked = True
        if self._page.unspeakable:
            self._say(_("Swarm II is not showing English. Press NVDA+Shift+F5 to switch it to English."))

    # -- speaking -----------------------------------------------------------

    def _say(self, text: str) -> None:
        """Speak, and leave the same words in NVDA's log so a problem can be traced afterwards."""
        log.info(f"SwarmAccess: {text}")
        ui.message(text)

    @property
    def _setting(self) -> model.Setting:
        return self._page.settings[self._position]

    def _describe(self, setting: model.Setting, reading, with_section: bool = False) -> str:
        parts = []
        if with_section and setting.section:
            parts.append(setting.section)
        if setting.kind == model.STATUS:
            parts.append(f"{setting.label}: {reading.describe(setting)}")
        elif setting.kind == model.DEVICE:
            parts.append(setting.label)
            parts.append(ROLE_FOR_KIND[setting.kind].displayString)
            if reading.value:
                parts.append(reading.describe(setting))
            parts.append(_("press Enter to open its settings"))
        else:
            parts.append(setting.label)
            parts.append(ROLE_FOR_KIND[setting.kind].displayString)
            parts.append(reading.describe(setting))
        return ", ".join(parts)

    def _announce_current(self, previous_section: str | None = None) -> None:
        setting = self._setting
        try:
            reading = self._page.read(setting)
        except Exception:
            # The control has gone: Swarm II moved to another page (home
            # screen, app settings) since the list was built.  Start again.
            log.debugWarning("SwarmAccess: stale control, rebuilding the list", exc_info=True)
            self._position = 0
            self._refresh()
            if not self._page.settings:
                self._say(_("No settings on this page"))
                return
            setting = self._setting
            reading = self._page.read(setting)
            previous_section = None
        self._say(self._describe(setting, reading, setting.section != previous_section))

    def _move_to(self, index: int) -> None:
        settings = self._page.settings
        index = max(0, min(len(settings) - 1, index))
        previous_section = self._setting.section if settings else None
        self._position = index
        self._announce_current(previous_section)

    def _take_keys(self) -> None:
        """A list key was used: Space and Enter now act on the setting, not on a focused button."""
        if not self._on_list:
            self._on_list = True
            self._update_bindings(api.getFocusObject())

    def _report_change(self, setting, before, after) -> None:
        log.info(f"SwarmAccess: changed {setting.label}: "
                 f"{before.describe(setting)} -> {after.describe(setting)}")
        if after.hidden:
            self._say(_("{label} is not visible. Bring Swarm II to the front and try again.").format(label=setting.label))
        elif before.value == after.value and not (before.value is None and after.value is None):
            self._say(_("{label} did not change, still {value}").format(label=setting.label, value=after.describe(setting)))
        else:
            self._say(after.describe(setting))

    def _after_page_change(self) -> None:
        self._position = 0
        self._refresh()
        if self._page.settings:
            self._announce_current(None)
        else:
            self._say(_("No settings on this page"))

    # -- scripts --------------------------------------------------------------

    def _pass_through(self, gesture, activating: bool = False) -> bool:
        """Send the key to Swarm II itself when the list is not in charge."""
        if self._list_ready(activating):
            self._take_keys()
            return False
        gesture.send()
        return True

    @script(description=_("Next Swarm II setting"), category=CATEGORY)
    def script_next(self, gesture):
        if not self._pass_through(gesture):
            self._move_to(self._position + 1)

    @script(description=_("Previous Swarm II setting"), category=CATEGORY)
    def script_previous(self, gesture):
        if not self._pass_through(gesture):
            self._move_to(self._position - 1)

    @script(description=_("First Swarm II setting"), category=CATEGORY)
    def script_first(self, gesture):
        if not self._pass_through(gesture):
            self._move_to(0)

    @script(description=_("Last Swarm II setting"), category=CATEGORY)
    def script_last(self, gesture):
        if not self._pass_through(gesture):
            self._move_to(len(self._page.settings) - 1)

    @script(description=_("Next section of Swarm II settings"), category=CATEGORY)
    def script_next_section(self, gesture):
        if self._pass_through(gesture):
            return
        later = [i for i in model.sections(self._page.settings) if i > self._position]
        if later:
            self._move_to(later[0])
        else:
            self._say(_("No more sections"))

    @script(description=_("Previous section of Swarm II settings"), category=CATEGORY)
    def script_previous_section(self, gesture):
        if self._pass_through(gesture):
            return
        starts = model.sections(self._page.settings)
        current = max(i for i in starts if i <= self._position)
        earlier = [i for i in starts if i < current]
        if earlier:
            self._move_to(earlier[-1])
        else:
            self._say(_("No previous section"))

    @script(description=_("Toggle the current switch, or open the current combo box"),
            category=CATEGORY)
    def script_activate(self, gesture):
        if self._pass_through(gesture, activating=True):
            return
        setting = self._setting
        if setting.kind == model.SWITCH:
            before, after = self._click(lambda: self._page.toggle(setting))
            self._report_change(setting, before, after)
        elif setting.kind == model.DEVICE:
            if not self._click(lambda: self._page.open_device(setting)):
                self._say(_("{label} is not visible. Bring Swarm II to the front and try again.").format(label=setting.label))
                return
            # Give Swarm II a moment to build the settings page, then list it.
            core.callLater(1500, self._after_page_change)
        elif setting.kind == model.COMBO:
            # Swarm II's own list takes it from here: focus lands on the chosen
            # option, the list keys detach, and Up, Down and Enter are Qt's.
            if not self._page.open_list(setting):
                self._say(_("Could not open {label}").format(label=setting.label))
        else:
            self._announce_current(setting.section)

    def _adjust(self, gesture, direction: int, fine: bool = False, to_end: bool = False):
        if self._pass_through(gesture):
            return
        setting = self._setting
        if setting.kind == model.SWITCH:
            if to_end:
                return
            before, after = self._click(lambda: self._page.set_switch(setting, direction > 0))
            self._report_change(setting, before, after)
        elif setting.kind == model.SLIDER:
            current = self._page.read(setting)
            if current.hidden:
                self._report_change(setting, current, current)
                return
            if current.value is None or not current.enabled:
                self._say(_("{label} is unavailable").format(label=setting.label))
                return
            if to_end:
                target = setting.maximum if direction > 0 else setting.minimum
            else:
                step = setting.fine_step if fine else setting.step
                target = current.value + direction * step
            if setting.clamp(target) == current.value:
                self._say(current.describe(setting))
                return
            before, after = self._click(lambda: self._page.set_slider(setting, target))
            self._report_change(setting, before, after)
        elif setting.element.object_name == model.LANGUAGE_COMBO:
            # One stray Right arrow here puts all of Swarm II into Chinese.
            self._say(_("{description}. Press Enter to choose a language").format(
                description=self._describe(setting, self._page.read(setting))))
        elif setting.kind == model.COMBO and not to_end:
            before, after, names = self._click(lambda: self._page.choose_option(setting, direction))
            if after.hidden:
                self._report_change(setting, before, after)
            elif after.value != before.value:
                self._say(after.describe(setting))
            elif names:
                edge = _("last option") if direction > 0 else _("first option")
                self._say(f"{after.describe(setting)}, {edge}")
            else:
                self._say(_("{label} did not change, still {value}").format(label=setting.label, value=after.describe(setting)))
        else:
            self._announce_current(setting.section)

    def _click(self, action):
        """Run a click or drag without NVDA's mouse tracking reporting it."""
        with mouseHandler.ignoreInjection():
            return action()

    @script(description=_("Increase the current slider, turn the switch on, or pick the next option"),
            category=CATEGORY)
    def script_increase(self, gesture):
        self._adjust(gesture, +1)

    @script(description=_("Decrease the current slider, turn the switch off, or pick the previous option"),
            category=CATEGORY)
    def script_decrease(self, gesture):
        self._adjust(gesture, -1)

    @script(description=_("Increase the current slider by one"), category=CATEGORY)
    def script_increase_fine(self, gesture):
        self._adjust(gesture, +1, fine=True)

    @script(description=_("Decrease the current slider by one"), category=CATEGORY)
    def script_decrease_fine(self, gesture):
        self._adjust(gesture, -1, fine=True)

    @script(description=_("Move the current slider to its maximum"), category=CATEGORY)
    def script_maximum(self, gesture):
        self._adjust(gesture, +1, to_end=True)

    @script(description=_("Move the current slider to its minimum"), category=CATEGORY)
    def script_minimum(self, gesture):
        self._adjust(gesture, -1, to_end=True)

    @script(description=_("Read Swarm II's settings again, after its page has changed"),
            category=CATEGORY, gesture="kb:NVDA+f5")
    def script_rescan(self, gesture):
        focus = api.getFocusObject()
        if self._ensure_page(focus.windowHandle) is None:
            gesture.send()
            return
        self._refresh()
        count = len(self._page.settings)
        self._say(_("{count} settings").format(count=count) if count else _("No settings on this page"))

    @script(description=_("Switch Swarm II's own language to English, if it has changed to another one"),
            category=CATEGORY, gesture="kb:NVDA+shift+f5")
    def script_switch_to_english(self, gesture):
        focus = api.getFocusObject()
        if self._ensure_page(focus.windowHandle) is None:
            gesture.send()
            return
        self._refresh()
        if not self._page.unspeakable:
            self._say(_("Swarm II is not showing Chinese, Japanese or Korean, so nothing needs changing"))
            return
        self._say(_("Switching Swarm II to English"))
        if self._page.language_setting is not None:
            self._choose_english()
        elif self._click(self._page.open_app_settings):
            # In steps, so NVDA keeps running while Swarm II opens each screen.
            core.callLater(1500, self._choose_english)
        else:
            self._say(_("Swarm II's Settings button is not visible. Bring Swarm II to the front and try again."))

    def _choose_english(self) -> None:
        self._refresh()
        try:
            chosen = self._click(self._page.choose_english)
        except Exception:
            log.exception("SwarmAccess: could not switch the language")
            chosen = False
        if not chosen:
            self._say(_("Could not switch Swarm II to English. The language is in Swarm II's Settings."))
            return
        core.callLater(800, self._leave_language_screen)

    def _leave_language_screen(self) -> None:
        self._refresh()
        self._say(_("Swarm II is now in English"))
        if self._click(self._page.close_app_settings):
            core.callLater(1500, self._after_page_change)
