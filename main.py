# main.py
#
# Entry point. Run this file to start the app: `python main.py`
#
# IMPORTANT: Kivy reads its window settings (fullscreen, borderless, size,
# the Escape-quits-app shortcut, ...) the first time anything touches
# `kivy.core.window` / `kivy.app` -- which happens the moment you import
# them. So all `Config.set(...)` calls below MUST happen before those
# imports, or they'll silently have no effect. Don't reorder the imports
# in this file without keeping that in mind.

import os
import threading

from kivy.config import Config

import theme


def _detect_dev_screen_size():
    """Best-effort detection of the current screen's usable work area
    (screen resolution minus the taskbar), used to size the initial dev
    window so it actually fits. Returns None if detection isn't available
    (e.g. not running on Windows) -- callers fall back to a fixed fraction
    of SCREEN_WIDTH/HEIGHT instead."""
    try:
        import ctypes
        import ctypes.wintypes

        rect = ctypes.wintypes.RECT()
        # SPI_GETWORKAREA = 0x0030 -- the screen area excluding the taskbar.
        ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0)
        return rect.right - rect.left, rect.bottom - rect.top
    except Exception:
        return None


if theme.DEV_MODE:
    Config.set("graphics", "fullscreen", "0")
    Config.set("graphics", "borderless", "0")
    if theme.DEV_FIT_TO_SCREEN:
        # Open a smaller, resizable window instead of forcing the literal
        # 1080x1920 kiosk resolution (taller than most dev monitors). The
        # whole UI is still laid out at exactly SCREEN_WIDTH x
        # SCREEN_HEIGHT and just rendered scaled down to fit whatever
        # window it's in (see build()/_fit_content_to_window below), so
        # resizing or maximizing this window is enough to "fit to screen"
        # -- the content keeps rescaling itself automatically.
        screen_size = _detect_dev_screen_size()
        if screen_size is not None:
            screen_width, screen_height = screen_size
            initial_scale = min(
                (screen_width * theme.DEV_FIT_SCREEN_MARGIN) / theme.SCREEN_WIDTH,
                (screen_height * theme.DEV_FIT_SCREEN_MARGIN) / theme.SCREEN_HEIGHT,
            )
        else:
            initial_scale = theme.DEV_FIT_INITIAL_SCALE
        Config.set("graphics", "width", str(int(theme.SCREEN_WIDTH * initial_scale)))
        Config.set("graphics", "height", str(int(theme.SCREEN_HEIGHT * initial_scale)))
        Config.set("graphics", "resizable", "1")
    else:
        Config.set("graphics", "width", str(theme.SCREEN_WIDTH))
        Config.set("graphics", "height", str(theme.SCREEN_HEIGHT))
    # Lets a second, simulated touch point be added by holding Ctrl and
    # clicking, so two-finger gestures (rotate, pinch-resize) can be tested
    # with just a mouse. Not needed (and turned off) on the real touchscreen.
    Config.set("input", "mouse", "mouse,multitouch_on_demand")
else:
    # True fullscreen kiosk mode with no window border, for the Pi.
    Config.set("graphics", "fullscreen", "auto")
    Config.set("graphics", "borderless", "1")
    # NOTE: Kivy's docked on-screen keyboard (keyboard_mode="dock") was
    # tried here for the email entry field but never actually rendered on
    # this kiosk's Wayland/labwc + portrait setup, despite the keyboard
    # request succeeding at the API level -- see _SimpleKeyboard in
    # menu_widgets.py, which replaces it with a keyboard built from this
    # app's own widgets instead. Not set here anymore; DEV_MODE never used
    # it either (dev testing just uses the laptop's real keyboard).
    # See theme.TOUCH_JITTER_DISTANCE -- absorbs small raw-coordinate noise
    # from the touch panel so a held/slow touch doesn't register as a tiny
    # unintended drag.
    Config.set("postproc", "jitter_distance", str(theme.TOUCH_JITTER_DISTANCE))
    # Kivy's own kivy/config.py adds this "%(name)s = probesysfs,..." entry
    # by default on Linux -- a direct-from-/dev/input touch provider that
    # runs independently of SDL2's own window input, and turned out to be
    # the ONLY thing actually delivering touch on this kiosk's
    # Wayland/labwc session (SDL2 wasn't reliably feeding touch through on
    # its own -- an earlier attempt to remove this entirely left the app
    # with no working touch at all). It defaults to reading the touch
    # device raw (no rotation), which doesn't match the screen's OS-level
    # rotation -- `param=rotation=90,param=invert_x=1` is forwarded
    # through to the underlying mtdev provider (its own rotation/invert_x/
    # invert_y options, see kivy/input/providers/mtdev.py) to correct
    # that. This exact combination was solved from mtdev.py's own
    # coordinate math against three real touch points measured directly
    # through this provider (see deploy/README.md and git history) --
    # not inferred from a different pipeline (that was tried first and
    # was wrong).
    Config.set("input", "%(name)s", "probesysfs,provider=mtdev,param=rotation=90,param=invert_x=1")
    # Kivy's default "mouse" input provider (Config.setdefault("input",
    # "mouse", "mouse") in kivy/config.py, always present unless
    # overridden) turns out to ALSO deliver a touch for every physical
    # tap here -- confirmed via debug logging: each tap produced both an
    # mtdev touch (raw, unrotated) and a "mouse" touch with sx/sy swapped
    # relative to it, almost certainly SDL2/XWayland synthesizing a
    # pointer event from the touchscreen. Disabling it removes that
    # duplicate, leaving mtdev above as the sole touch source.
    Config.remove_option("input", "mouse")

# This is a kiosk app with no exit button anywhere in the UI, so the
# default "Escape key quits the app" shortcut must be turned off in both
# DEV_MODE and deployment -- otherwise a stray Escape press closes the app.
Config.set("kivy", "exit_on_escape", "0")

# --- Only safe to import kivy.app / kivy.core.window / kivy.uix.* below ---

from kivy.app import App
from kivy.clock import Clock
from kivy.core.window import Window
from kivy.graphics import Color, Rectangle
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.floatlayout import FloatLayout

from kivy.uix.scatter import Scatter

import email_sender
import image_assets
import translations
from app_state import AppState
from canvas_widgets import CanvasArea
from intro_screen import IntroScreen
from menu_widgets import (
    BottomBar,
    CategoryBar,
    CategoryPickerPanel,
    EmailSendBar,
    SendingOverlay,
    TopBar,
    TutorialPanel,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ASSETS_DIR = os.path.join(BASE_DIR, theme.ASSETS_DIR_NAME)
EXPORT_DIR = os.path.join(BASE_DIR, theme.EXPORT_DIR_NAME)


class GalandaApp(App):

    def build(self):
        self.title = "Galanda"
        # This is a touch-only kiosk app -- no mouse pointer is ever needed
        # (even in DEV_MODE, where the mouse only simulates touches; see
        # Config.set("input", "mouse", ...) above), so the OS cursor arrow
        # has no reason to be visible over it.
        Window.show_cursor = False

        self.state = AppState(ASSETS_DIR)
        # Keeps retrying emails that couldn't be sent because the Wi-Fi was
        # down (see email_sender.queue_for_later()), including ones left
        # over from before a reboot.
        email_sender.start_outbox_worker()
        # (widget, translation_key, attribute_name) triples -- see
        # register_i18n()/refresh_all_text() below.
        self.i18n_registry = []
        self.state.bind(current_language=self.refresh_all_text)

        # Pre-generates (or refreshes, if the source artwork changed) every
        # category's picker thumbnails on a background thread -- pure
        # file/Pillow work, no Kivy widgets touched, so it's safe off the
        # UI thread. Started here so it's very likely done before the user
        # even reaches the compose screen; get_category_thumbnail() in
        # menu_widgets.py's show_category() still generates on demand as a
        # fallback for anything not yet ready.
        threading.Thread(target=image_assets.pregenerate_thumbnails, args=(ASSETS_DIR,), daemon=True).start()

        # `content` is always laid out at the exact kiosk resolution
        # (theme.SCREEN_WIDTH x SCREEN_HEIGHT), regardless of the actual
        # window size. It's wrapped in a Scatter below, which scales (and
        # centers) it to fit whatever window/screen it's actually shown
        # in -- so every size in theme.py keeps meaning "pixels at kiosk
        # resolution" even while dev-testing in a smaller window.
        content = FloatLayout(size=(theme.SCREEN_WIDTH, theme.SCREEN_HEIGHT), size_hint=(None, None))
        with content.canvas.before:
            Color(rgba=theme.BACKGROUND_COLOR)
            self._background_rect = Rectangle(pos=content.pos, size=content.size)
        content.bind(pos=self._update_background_rect, size=self._update_background_rect)

        # -- canvas, centered in the space between the bars ---------------------
        canvas_area = CanvasArea(ASSETS_DIR, pos_hint={"center_x": 0.5, "center_y": 0.5})
        self.state.canvas_area = canvas_area

        canvas_holder = FloatLayout(size_hint=(1, 1))
        canvas_holder.add_widget(canvas_area)

        # -- top bar / category bar / canvas / bottom bar, stacked -----------
        # top_bar is kept on self (unlike category_bar/bottom_bar) so
        # _maybe_close_tutorial below can check touches against its Info
        # button specifically.
        self.top_bar = TopBar()
        category_bar = CategoryBar()
        bottom_bar = BottomBar()

        self.compose_screen = BoxLayout(orientation="vertical", size_hint=(1, 1))
        self.compose_screen.add_widget(self.top_bar)
        self.compose_screen.add_widget(category_bar)
        self.compose_screen.add_widget(canvas_holder)
        self.compose_screen.add_widget(bottom_bar)

        # -- intro screen: shown on first launch, and again after a send ----
        self.intro_screen = IntroScreen()

        self.root_layout = content

        # Only one of compose_screen/intro_screen is ever a child of
        # `content` at a time -- see _refresh_screen(), which also runs
        # once now to add whichever AppState.screen starts as ("intro").
        self.state.bind(screen=self._refresh_screen)
        self._refresh_screen()

        # The tutorial dropdown and category picker both float directly on
        # `content`, on top of compose_screen -- each only added while
        # visible, so neither blocks touches to the rest of the app while
        # hidden. Being added (and so re-added to the front of `content`'s
        # children) after compose_screen already exists is what makes them
        # draw on top of the canvas rather than underneath it.
        self.tutorial_panel = TutorialPanel()
        self.state.bind(tutorial_open=self._refresh_tutorial_panel)
        self._refresh_tutorial_panel()

        self.category_picker_panel = CategoryPickerPanel()
        self.category_picker_panel.pos_hint = {"x": 0}
        self.category_picker_panel.top = theme.SCREEN_HEIGHT - (theme.TOP_BAR_HEIGHT + theme.CATEGORY_BAR_HEIGHT)
        self.state.bind(open_category=self._refresh_category_picker)
        self._refresh_category_picker()

        # The email-send bar also floats above everything in `content`,
        # only added while visible.
        self.email_send_bar = EmailSendBar()
        self.email_send_bar.pos_hint = {"x": 0}
        self.email_send_bar.y = 0
        self.state.bind(email_bar_open=self._refresh_email_bar)

        # The SENDING/POSIELAM overlay -- added last (see _refresh_sending),
        # so it always ends up on top of the email bar it's shown over.
        self.sending_overlay = SendingOverlay()
        self.state.bind(sending=self._refresh_sending)
        self._refresh_sending()

        # Auto-reset to the start screen after theme.IDLE_TIMEOUT_SECONDS of
        # no touch input anywhere -- bound at the Window level (not on
        # `content` or its children) so it fires regardless of which widget,
        # if any, ends up handling a given touch. Covers both the start and
        # end of a gesture: on_touch_down alone would let a single drag
        # longer than the timeout reset the app mid-gesture.
        self._idle_event = Clock.schedule_once(self._on_idle_timeout, theme.IDLE_TIMEOUT_SECONDS)
        Window.bind(on_touch_down=self._reset_idle_timer, on_touch_up=self._reset_idle_timer)

        # Closes the info/tutorial dropdown on a tap anywhere else on the
        # screen -- bound at the Window level (like the idle timer above)
        # so it fires no matter what's underneath the touch, rather than
        # every widget that might be tapped needing its own
        # close_tutorial() call. Excludes the Info button itself (its own
        # on_press already toggles tutorial_open -- closing it here first
        # would have that toggle immediately reopen it) and the dropdown
        # itself (TutorialPanel.on_touch_down already closes it on a tap
        # there, while still swallowing the touch so it doesn't also reach
        # the category bar/canvas it's covering).
        Window.bind(on_touch_down=self._maybe_close_tutorial)

        # -- scale `content` to fit whatever window it actually ends up in --
        scaler = Scatter(
            size=(theme.SCREEN_WIDTH, theme.SCREEN_HEIGHT),
            size_hint=(None, None),
            do_translation=False,
            do_rotation=False,
            do_scale=False,
        )
        scaler.add_widget(content)
        Window.bind(size=lambda *_a: self._fit_content_to_window(scaler))
        self._fit_content_to_window(scaler)
        return scaler

    def _fit_content_to_window(self, scaler):
        """Scale+center `scaler` (holding the fixed SCREEN_WIDTH x
        SCREEN_HEIGHT `content`) so it fits entirely inside the current
        window, preserving its aspect ratio (letterboxed if the window's
        aspect ratio doesn't match). On the real kiosk, the window IS
        SCREEN_WIDTH x SCREEN_HEIGHT, so this ends up being a no-op scale
        of 1."""
        scale = min(Window.width / theme.SCREEN_WIDTH, Window.height / theme.SCREEN_HEIGHT)
        scaler.scale = scale
        scaler.pos = (
            (Window.width - theme.SCREEN_WIDTH * scale) / 2,
            (Window.height - theme.SCREEN_HEIGHT * scale) / 2,
        )

    def _update_background_rect(self, instance, _value):
        self._background_rect.pos = instance.pos
        self._background_rect.size = instance.size

    # -- idle timeout -------------------------------------------------------

    def _reset_idle_timer(self, *_args):
        self._idle_event.cancel()
        self._idle_event = Clock.schedule_once(self._on_idle_timeout, theme.IDLE_TIMEOUT_SECONDS)

    def _on_idle_timeout(self, *_args):
        # Skip the reset if already sitting at the very first screen --
        # nothing to abandon, and avoids a needless new_session() call every
        # theme.IDLE_TIMEOUT_SECONDS while the kiosk just sits idle.
        if self.state.screen != "intro" or self.state.intro_button_key != "start_button":
            self.state.reset_to_start()

    def _maybe_close_tutorial(self, _window, touch):
        if not self.state.tutorial_open:
            return
        # touch.pos is in raw window coordinates; to_widget() converts it
        # into each widget's own coordinate space, accounting for the
        # scaler Scatter's scale/translation (a no-op on the real kiosk,
        # where the window already matches SCREEN_WIDTH x SCREEN_HEIGHT,
        # but not in DEV_MODE's resized window).
        for widget in (self.top_bar.tutorial_button, self.tutorial_panel):
            if widget.collide_point(*widget.to_widget(*touch.pos)):
                return
        self.state.close_tutorial()

    # -- language / translation --------------------------------------------

    def register_i18n(self, widget, text_key, attr="text"):
        """Register a widget so its `attr` (almost always "text") is kept in
        sync with translations.py whenever the language changes. Also sets
        it immediately, so callers don't need to set the text themselves."""
        self.i18n_registry.append((widget, text_key, attr))
        setattr(widget, attr, translations.get_text(self.state.current_language, text_key))

    def refresh_all_text(self, *_args):
        for widget, text_key, attr in self.i18n_registry:
            setattr(widget, attr, translations.get_text(self.state.current_language, text_key))

    # -- screen switching -----------------------------------------------------

    def _refresh_screen(self, *_args):
        screen = self.state.screen
        shown, hidden = (self.compose_screen, self.intro_screen) if screen == "compose" else (
            self.intro_screen,
            self.compose_screen,
        )
        if hidden.parent is not None:
            self.root_layout.remove_widget(hidden)
        if shown.parent is None:
            self.root_layout.add_widget(shown)

    # -- tutorial dropdown ---------------------------------------------------

    def _refresh_tutorial_panel(self, *_args):
        if self.state.tutorial_open:
            if self.tutorial_panel.parent is None:
                self.root_layout.add_widget(self.tutorial_panel)
        elif self.tutorial_panel.parent is not None:
            self.root_layout.remove_widget(self.tutorial_panel)

    # -- category picker -------------------------------------------------------

    def _refresh_category_picker(self, *_args):
        category = self.state.open_category
        if category:
            self.category_picker_panel.show_category(category)
            if self.category_picker_panel.parent is None:
                self.root_layout.add_widget(self.category_picker_panel)
        elif self.category_picker_panel.parent is not None:
            self.root_layout.remove_widget(self.category_picker_panel)

    # -- email send bar ---------------------------------------------------

    def _refresh_email_bar(self, *_args):
        if self.state.email_bar_open:
            # Added to the tree BEFORE show() focuses the email TextInput --
            # focusing it is what triggers Kivy's docked on-screen keyboard
            # (see keyboard_mode in main.py's kiosk Config), and that request
            # needs the widget's get_root_window() to already resolve, which
            # it can't do while still parentless.
            if self.email_send_bar.parent is None:
                self.root_layout.add_widget(self.email_send_bar)
            self.email_send_bar.show()
        elif self.email_send_bar.parent is not None:
            self.root_layout.remove_widget(self.email_send_bar)

    def _refresh_sending(self, *_args):
        if self.state.sending:
            if self.sending_overlay.parent is None:
                self.root_layout.add_widget(self.sending_overlay)
        elif self.sending_overlay.parent is not None:
            self.root_layout.remove_widget(self.sending_overlay)

    def confirm_send(self, email_address):
        """Called by EmailSendBar once a validated email address is
        confirmed (AppState.sending is already True by this point, showing
        the SENDING/POSIELAM overlay): exports the current canvas as a
        timestamped PNG, then hands the actual emailing off to a background
        thread -- see _send_in_background() below.

        The SMTP call (a few seconds) must NOT run on this, the UI thread:
        doing so used to freeze Kivy's event loop for that whole stretch,
        during which any tap (e.g. an impatient re-tap while it said
        SENDING) got queued at the OS level and was only delivered once the
        freeze ended -- landing, stale, on whatever the screen had just
        switched to (the aftersent screen's New composition button),
        firing it immediately and jumping straight into a new composition.
        _finish_send() below, scheduled back onto this thread once the
        background thread completes, does the actual screen switch."""
        import datetime

        # Deselecting first hides the selection highlight and the X delete
        # badge on whatever image was selected -- both are drawn as part
        # of that image's own canvas/children, so without this they'd show
        # up in the exported picture too.
        self.state.select_target("canvas")

        os.makedirs(EXPORT_DIR, exist_ok=True)
        filename = "galanda_" + datetime.datetime.now().strftime("%Y%m%d_%H%M%S") + ".png"
        filepath = os.path.join(EXPORT_DIR, filename)
        # export_to_png is called on the canvas widget specifically (not the
        # whole window), so the exported image contains only the picture,
        # not the side panels/bars around it. This is local GL/file work,
        # not network I/O, so it's fine to keep on the UI thread.
        self.state.canvas_area.export_to_png(filepath)

        def _send_in_background():
            error = None
            try:
                email_sender.send_image(email_address, filepath)
            except email_sender.EmailSendError as caught:
                if caught.transient:
                    # Network trouble (flaky Wi-Fi) even after retries: hand
                    # the picture to the outbox, which keeps retrying in the
                    # background -- the visitor just sees the normal
                    # "sent" flow and gets the mail a bit later.
                    try:
                        email_sender.queue_for_later(email_address, filepath)
                    except OSError as queue_error:
                        error = queue_error
                else:
                    error = caught
            finally:
                # The exported PNG is only ever a means to email it --
                # nothing else reads it afterwards, so it shouldn't pile up
                # on the Pi's disk across kiosk sessions. Removed even on a
                # failed send: the bar stays open and confirm_send()
                # re-exports a fresh file on retry, so there's nothing to
                # keep this one around for.
                if os.path.exists(filepath):  # moved away if queued
                    os.remove(filepath)
            # Clock.schedule_once is thread-safe to call from a background
            # thread (unlike touching widgets/properties directly here) --
            # it marshals _finish_send() back onto the main thread.
            Clock.schedule_once(lambda _dt: self._finish_send(error))

        threading.Thread(target=_send_in_background, daemon=True).start()

    def _finish_send(self, error):
        self.state.sending = False
        if error is not None:
            self.email_send_bar.show_send_error(str(error))
            return

        self.state.close_send_bar()
        # In case the tutorial dropdown or a category picker was left open
        # behind the email bar -- both float independently of which screen
        # is showing, so they must be closed explicitly or they'd stay
        # stuck open on top of the intro screen we're about to switch to.
        self.state.close_tutorial()
        self.state.close_category_picker()
        self.state.intro_button_key = "new_session_button"
        self.state.screen = "intro"


if __name__ == "__main__":
    GalandaApp().run()
