"""The NVDA side: which control Space and Enter act on.

NVDA cannot be imported outside itself, so the few parts of it the app module
touches are stood in for here.  What is checked is the add-on's own decision:
Space must act on whatever was heard last.  Before 0.6.0 it pressed a focused
button even after the arrow keys had moved to a setting, so toggling a switch
while "Reset Audio" had focus reset the whole section.
"""

import enum
import pathlib
import sys
import types
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "addon" / "appModules"))


class Role(enum.Enum):
    BUTTON = 1
    TOGGLEBUTTON = 2
    LIST = 3
    LISTITEM = 4
    MENU = 5
    MENUITEM = 6
    POPUPMENU = 7
    EDITABLETEXT = 8
    SWITCH = 9
    SLIDER = 10
    COMBOBOX = 11
    PANE = 12

    @property
    def displayString(self):
        return {"COMBOBOX": "combo box"}.get(self.name, self.name.lower())


class FakeAppModuleBase:
    def __init__(self, *args, **kwargs):
        self.processID = 1
        self.bound = {}

    def bindGesture(self, gesture, name):
        self.bound[gesture] = name

    def removeGestureBinding(self, gesture):
        del self.bound[gesture]


class FakeUIA:
    pass


def install_fakes():
    def module(name, **attributes):
        fake = types.ModuleType(name)
        fake.__dict__.update(attributes)
        sys.modules[name] = fake
        return fake

    log = types.SimpleNamespace(info=lambda *a, **k: None, debugWarning=lambda *a, **k: None,
                                exception=lambda *a, **k: None)
    module("addonHandler", initTranslation=lambda: None)
    module("api")
    module("appModuleHandler", AppModule=FakeAppModuleBase)
    module("controlTypes", Role=Role)
    module("core", callLater=lambda *a, **k: None)
    module("languageHandler", getLanguage=lambda: "en")
    module("mouseHandler")
    module("ui", message=lambda text: None)
    module("UIAHandler")
    module("winUser")
    module("logHandler", log=log)
    module("NVDAObjects")
    module("NVDAObjects.UIA", UIA=FakeUIA)
    module("scriptHandler", script=lambda **kwargs: (lambda function: function))


REPLACED = ("addonHandler", "api", "appModuleHandler", "controlTypes", "core", "languageHandler",
            "mouseHandler", "ui", "UIAHandler", "winUser", "logHandler", "NVDAObjects",
            "NVDAObjects.UIA", "scriptHandler")


class Focus:
    windowHandle = 10

    def __init__(self, app, role):
        self.appModule = app
        self.role = role


class Gesture:
    def __init__(self):
        self.sent = 0

    def send(self):
        self.sent += 1


class SpaceAndEnterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.saved = {name: sys.modules.get(name) for name in REPLACED}
        install_fakes()
        import builtins
        builtins._ = lambda text: text
        from _swarmAccess import swarmAppModule
        cls.module = swarmAppModule

    @classmethod
    def tearDownClass(cls):
        import builtins
        del builtins._
        sys.modules.pop("_swarmAccess.swarmAppModule", None)
        for name, module in cls.saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module

    def setUp(self):
        app = self.app = self.module.AppModule()
        app._hinted = app._language_checked = True
        app._main_window = lambda hwnd: 10
        page = types.SimpleNamespace(settings=["Waves 3D"], page_changed=lambda: False, unspeakable=False)
        app._page = page
        app._ensure_page = lambda hwnd: page

    def focus(self, control):
        sys.modules["api"].getFocusObject = lambda: control
        self.module.api.getFocusObject = lambda: control
        self.app.event_gainFocus(control, lambda: None)

    def test_space_presses_a_button_tab_has_just_reached(self):
        self.focus(Focus(self.app, Role.BUTTON))
        self.assertNotIn("kb:space", self.app.bound)
        self.assertFalse(self.app._list_ready(activating=True))

    def test_space_acts_on_the_setting_once_an_arrow_key_has_moved_to_it(self):
        reset = Focus(self.app, Role.BUTTON)
        self.focus(reset)
        self.assertFalse(self.app._pass_through(Gesture()))  # Down arrow
        self.assertEqual(self.app.bound.get("kb:space"), "activate")
        self.assertEqual(self.app.bound.get("kb:enter"), "activate")
        space = Gesture()
        self.assertFalse(self.app._pass_through(space, activating=True))
        self.assertEqual(space.sent, 0)

    def test_swarm_ii_reporting_the_same_button_again_changes_nothing(self):
        reset = Focus(self.app, Role.BUTTON)
        self.focus(reset)
        self.app._pass_through(Gesture())
        self.focus(reset)
        self.assertIn("kb:space", self.app.bound)

    def test_tabbing_to_another_button_gives_space_back_to_it(self):
        self.focus(Focus(self.app, Role.BUTTON))
        self.app._pass_through(Gesture())
        self.focus(Focus(self.app, Role.BUTTON))
        self.assertNotIn("kb:space", self.app.bound)

    def test_returning_to_swarm_ii_gives_space_back_to_the_button(self):
        reset = Focus(self.app, Role.BUTTON)
        self.focus(reset)
        self.app._pass_through(Gesture())
        self.app._refresh = lambda: None
        self.app.event_appModule_gainFocus()
        self.assertNotIn("kb:space", self.app.bound)

    def test_a_stray_arrow_key_cannot_change_swarm_iis_language(self):
        model = self.module.model
        element = model.Element("wg_language_content.cb_language", model.COMBO_CLASS, value="English")
        self.app._page.settings = [model.Setting("k", model.COMBO, "Select language", "Language", element)]
        reading = types.SimpleNamespace(describe=lambda setting: "English")
        self.app._page.read = lambda setting: reading
        self.app._page.choose_option = lambda *a, **k: self.fail("the language was changed")
        said = []
        self.app._say = said.append
        self.focus(Focus(self.app, Role.COMBOBOX))
        self.app.script_increase(Gesture())
        self.assertEqual(said, ["Select language, combo box, English. Press Enter to choose a language"])

    def test_an_open_list_keeps_every_key(self):
        self.focus(Focus(self.app, Role.LISTITEM))
        self.assertEqual(self.app.bound, {})


if __name__ == "__main__":
    unittest.main()
