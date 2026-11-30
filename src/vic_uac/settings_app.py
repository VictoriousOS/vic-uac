"""'User Account Control Settings' - the slider window. Runs as the user; applying a
change goes through pkexec, and changing UAC itself always requires a password."""

import os
import subprocess
import sys

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk  # noqa: E402

from . import LIBEXEC_DIR  # noqa: E402
from . import config  # noqa: E402

SET_CONFIG = os.path.join(LIBEXEC_DIR, "set-config")

# Top of the slider = strictest, like Windows.
STOPS = [
    ("password", "Always ask for a password",
     "Every change to the system needs a password, like classic Linux, but in the "
     "UAC prompt.\n\nUse this if you share the computer or want the most caution."),
    ("consent-secure", "Yes/No for trusted programs, only on secure sessions",
     "Programs installed from your package manager get a Yes/No prompt, but only on "
     "Wayland sessions, where other programs cannot click the prompt for you. "
     "Everything else needs a password."),
    ("consent-verified", "Yes/No for trusted programs (default)",
     "Programs that belong to an installed package (checksum verified) get a Yes/No "
     "prompt. Unknown programs and scripts need a password.\n\nRecommended."),
    ("consent", "Yes/No for everything",
     "Every request from an administrator gets a Yes/No prompt, including programs you "
     "downloaded or wrote yourself.\n\nNot recommended if you run untrusted software."),
]


class SettingsWindow(Gtk.Window):
    def __init__(self):
        super().__init__(title="User Account Control Settings")
        self.set_default_size(640, 420)
        self.set_border_width(18)
        self.set_icon_name("security-high")
        self.cfg = config.load()

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        head = Gtk.Label(xalign=0)
        head.set_markup("<span size='large' weight='bold'>Choose when to be asked about "
                        "changes to your computer</span>")
        outer.pack_start(head, False, False, 0)
        sub = Gtk.Label(xalign=0, wrap=True,
                        label="User Account Control stops programs from changing system "
                              "settings or installing software without your say-so. "
                              "Users who are not administrators always need an "
                              "administrator's password.")
        outer.pack_start(sub, False, False, 0)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=18)
        self.scale = Gtk.Scale.new_with_range(Gtk.Orientation.VERTICAL, 0, len(STOPS) - 1, 1)
        self.scale.set_draw_value(False)
        self.scale.set_inverted(False)
        self.scale.set_size_request(-1, 220)
        for i in range(len(STOPS)):
            self.scale.add_mark(i, Gtk.PositionType.LEFT, None)
        idx = next((i for i, s in enumerate(STOPS) if s[0] == self.cfg.level), 2)
        self.scale.set_value(idx)
        self.scale.connect("value-changed", self._on_changed)
        labels = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        top = Gtk.Label(label="Always ask", xalign=0)
        bottom = Gtk.Label(label="Ask less", xalign=0)
        labels.pack_start(top, False, False, 0)
        labels.pack_end(bottom, False, False, 0)
        row.pack_start(labels, False, False, 0)
        row.pack_start(self.scale, False, False, 0)

        frame = Gtk.Frame()
        desc_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        desc_box.set_border_width(14)
        self.title_lbl = Gtk.Label(xalign=0, wrap=True)
        self.desc_lbl = Gtk.Label(xalign=0, wrap=True)
        self.desc_lbl.set_max_width_chars(48)
        desc_box.pack_start(self.title_lbl, False, False, 0)
        desc_box.pack_start(self.desc_lbl, False, False, 0)
        frame.add(desc_box)
        row.pack_start(frame, True, True, 0)
        outer.pack_start(row, True, True, 0)

        self.sudo_check = Gtk.CheckButton(
            label="Also use the prompt for sudo in terminals on this desktop")
        self.sudo_check.set_active(self.cfg.sudo)
        outer.pack_start(self.sudo_check, False, False, 0)

        btns = Gtk.Box(spacing=8)
        cancel = Gtk.Button(label="Cancel")
        cancel.connect("clicked", lambda *_: self.close())
        ok = Gtk.Button(label="OK")
        ok.get_style_context().add_class("suggested-action")
        ok.connect("clicked", self._apply)
        btns.pack_end(ok, False, False, 0)
        btns.pack_end(cancel, False, False, 0)
        outer.pack_end(btns, False, False, 0)
        self.add(outer)
        self._on_changed(self.scale)

    def _current(self):
        return STOPS[int(round(self.scale.get_value()))]

    def _on_changed(self, scale):
        v = int(round(scale.get_value()))
        if scale.get_value() != v:
            scale.set_value(v)
            return
        _key, title, desc = self._current()
        self.title_lbl.set_markup("<b>%s</b>" % title.replace("&", "&amp;").replace("<", "&lt;"))
        self.desc_lbl.set_text(desc)

    def _apply(self, *_):
        level = self._current()[0]
        sudo = "yes" if self.sudo_check.get_active() else "no"
        if level == self.cfg.level and (sudo == "yes") == self.cfg.sudo:
            self.close()
            return
        r = subprocess.run(["pkexec", SET_CONFIG, "--level", level, "--sudo", sudo])
        if r.returncode == 0:
            self.close()
        elif r.returncode not in (126, 127):
            dlg = Gtk.MessageDialog(transient_for=self, message_type=Gtk.MessageType.ERROR,
                                    buttons=Gtk.ButtonsType.CLOSE,
                                    text="The settings could not be changed.")
            dlg.run()
            dlg.destroy()


def main():
    win = SettingsWindow()
    win.connect("destroy", Gtk.main_quit)
    win.show_all()
    Gtk.main()
    return 0


if __name__ == "__main__":
    sys.exit(main())
