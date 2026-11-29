"""The UAC prompt window.

Started by the root daemon as the unprivileged 'winnux-uac' user (or, as a fallback,
by the session agent as the user). Talks JSON lines over stdin/stdout:

  in  (first line) {"mode": "consent"|"password", "program": ..., ...}
  out              {"result": "yes"} | {"result": "no"} |
                   {"result": "password", "uid": 1000, "password": "..."}
  in  (later)      {"status": "retry", "error": "..."} | {"status": "done"}

Every string from the request is rendered as plain text, never as markup.
"""

import json
import os
import sys

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk, Pango  # noqa: E402

YES_DELAY_MS = 750  # ignore clicks that were already in flight when the prompt appeared

CSS = b"""
.uac-backdrop { background-color: rgba(0, 0, 0, 0.62); }
.uac-card { background-color: #ffffff; color: #1b1b1b; border-radius: 10px;
            border: 1px solid rgba(0,0,0,0.25);
            box-shadow: 0 12px 40px rgba(0,0,0,0.55); }
.uac-card.plain, .uac-card.plain .uac-header { border-radius: 0; box-shadow: none; border: none; }
.uac-header { padding: 14px 20px; border-radius: 10px 10px 0 0; color: #ffffff; }
.uac-header.verified { background-color: #0f4c81; }
.uac-header.unknown  { background-color: #9a5b00; }
.uac-header.password { background-color: #0f4c81; }
.uac-header label { color: #ffffff; }
.uac-kicker { font-size: 9pt; opacity: 0.85; }
.uac-question { font-size: 13pt; font-weight: bold; }
.uac-body { padding: 18px 22px 8px 22px; }
.uac-program { font-size: 14pt; font-weight: bold; }
.uac-key { color: #5a5a5a; }
.uac-value { color: #1b1b1b; }
.uac-warning { color: #9a3b00; font-weight: bold; }
.uac-error { color: #b00020; }
.uac-footer { padding: 10px 22px 18px 22px; }
.uac-timer { color: #777777; font-size: 9pt; }
.uac-card entry, .uac-card combobox { color: #1b1b1b; }
.uac-card button { min-width: 96px; padding: 6px 14px; }
.uac-card button.uac-yes { background-image: none; background-color: #0f62b8; color: #ffffff;
                           border-color: #0b4f96; }
.uac-card button.uac-yes:disabled { opacity: 0.55; }
.uac-card expander title label { color: #0f4c81; }
"""


def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def _label(text, css=None, wrap=True, xalign=0.0, selectable=False):
    lbl = Gtk.Label()
    lbl.set_text(text or "")
    lbl.set_xalign(xalign)
    lbl.set_selectable(selectable)
    if wrap:
        lbl.set_line_wrap(True)
        lbl.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        lbl.set_max_width_chars(60)
    if css:
        for c in css.split():
            lbl.get_style_context().add_class(c)
    return lbl


def _clip(text, n=400):
    text = (text or "").replace("\r", " ")
    return text if len(text) <= n else text[: n - 1] + "…"


class Prompt:
    def __init__(self, req):
        self.req = req
        self.mode = req.get("mode", "consent")
        self.done = False
        self.remaining = int(req.get("timeout", 120))

        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        self.win = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        self.win.set_title("User Account Control")
        self.win.set_icon_name("security-high")
        self.win.set_keep_above(True)
        self.win.connect("delete-event", self._on_delete)
        self.win.connect("key-press-event", self._on_key)

        screen = self.win.get_screen()
        visual = screen.get_rgba_visual()
        self.dimmed = bool(req.get("dim", True) and visual is not None and screen.is_composited())

        card = self._build_card()
        if self.dimmed:
            self.win.set_visual(visual)
            self.win.set_app_paintable(True)
            self.win.set_decorated(False)
            self.win.get_style_context().add_class("uac-backdrop")
            outer = Gtk.Box()
            outer.set_halign(Gtk.Align.CENTER)
            outer.set_valign(Gtk.Align.CENTER)
            outer.pack_start(card, False, False, 0)
            self.win.add(outer)
            self.win.fullscreen()
        else:
            card.get_style_context().add_class("plain")
            self.win.set_resizable(False)
            self.win.set_position(Gtk.WindowPosition.CENTER_ALWAYS)
            self.win.add(card)

        self.win.connect("map-event", self._on_map)
        self.win.show_all()
        self.error_label.hide()
        self.win.present()

        GLib.timeout_add_seconds(1, self._tick)
        ch = GLib.IOChannel.unix_new(sys.stdin.fileno())
        GLib.io_add_watch(ch, GLib.PRIORITY_DEFAULT, GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR,
                          self._on_stdin)
        self._stdin_buf = b""

    # ------------------------------------------------------------------ layout

    def _build_card(self):
        req = self.req
        verified = bool(req.get("verified"))
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        card.get_style_context().add_class("uac-card")
        card.set_size_request(520, -1)

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        header.get_style_context().add_class("uac-header")
        header.get_style_context().add_class("verified" if verified else "unknown")
        icon = Gtk.Image.new_from_icon_name(
            "security-high" if verified else "security-medium", Gtk.IconSize.DIALOG)
        header.pack_start(icon, False, False, 0)
        htext = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        htext.pack_start(_label("User Account Control", "uac-kicker"), False, False, 0)
        if self.mode == "consent":
            q = "Do you want to allow this app to make changes to your system?"
        else:
            q = req.get("question") or "To continue, enter an administrator password."
        htext.pack_start(_label(q, "uac-question"), False, False, 0)
        header.pack_start(htext, True, True, 0)
        card.pack_start(header, False, False, 0)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        body.get_style_context().add_class("uac-body")
        body.pack_start(_label(_clip(req.get("program") or "Unknown program", 160),
                               "uac-program"), False, False, 0)

        grid = Gtk.Grid(column_spacing=12, row_spacing=4)
        row = 0
        pub_key = "Verified publisher:" if verified else "Publisher:"
        for key, value in [(pub_key, req.get("publisher") or "Unknown"),
                           ("Action:", req.get("action") or ""),
                           ("Program location:", req.get("location") or "")]:
            if not value:
                continue
            grid.attach(_label(key, "uac-key", wrap=False), 0, row, 1, 1)
            v = _label(_clip(value), "uac-value")
            v.set_hexpand(True)
            grid.attach(v, 1, row, 1, 1)
            row += 1
        body.pack_start(grid, False, False, 4)

        if not verified:
            body.pack_start(_label("This program is not a verified part of your system. "
                                   "Only continue if you trust where it came from.",
                                   "uac-warning"), False, False, 2)

        details = req.get("details") or []
        if details:
            exp = Gtk.Expander(label="Show more details")
            dgrid = Gtk.Grid(column_spacing=12, row_spacing=3)
            dgrid.set_margin_top(6)
            for i, (k, v) in enumerate(details[:12]):
                dgrid.attach(_label(_clip(k, 60) + ":", "uac-key", wrap=False), 0, i, 1, 1)
                vl = _label(_clip(v, 600), "uac-value", selectable=True)
                vl.set_hexpand(True)
                dgrid.attach(vl, 1, i, 1, 1)
            exp.add(dgrid)
            body.pack_start(exp, False, False, 4)

        self.entry = None
        self.combo = None
        self.identities = req.get("identities") or []
        if self.mode == "password":
            body.pack_start(Gtk.Separator(), False, False, 6)
            if len(self.identities) > 1:
                self.combo = Gtk.ComboBoxText()
                for ident in self.identities:
                    text = ident.get("real_name") or ident.get("name")
                    if ident.get("real_name") and ident.get("real_name") != ident.get("name"):
                        text = "%s (%s)" % (ident["real_name"], ident["name"])
                    self.combo.append(str(ident["uid"]), text)
                self.combo.set_active(0)
                body.pack_start(self.combo, False, False, 0)
            elif self.identities:
                ident = self.identities[0]
                body.pack_start(_label("User: %s" % (ident.get("real_name") or ident.get("name")),
                                       "uac-key"), False, False, 0)
            self.entry = Gtk.Entry()
            self.entry.set_visibility(False)
            self.entry.set_input_purpose(Gtk.InputPurpose.PASSWORD)
            self.entry.set_placeholder_text("Password")
            self.entry.connect("activate", lambda *_: self._submit())
            body.pack_start(self.entry, False, False, 0)

        self.error_label = _label("", "uac-error")
        body.pack_start(self.error_label, False, False, 0)
        card.pack_start(body, True, True, 0)

        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        footer.get_style_context().add_class("uac-footer")
        self.timer_label = _label("", "uac-timer", wrap=False)
        footer.pack_start(self.timer_label, True, True, 0)
        yes_text = "Yes" if self.mode == "consent" else "OK"
        no_text = "No" if self.mode == "consent" else "Cancel"
        self.yes_btn = Gtk.Button.new_with_mnemonic("_" + yes_text)
        self.yes_btn.get_style_context().add_class("uac-yes")
        self.yes_btn.set_sensitive(False)
        self.yes_btn.connect("clicked", lambda *_: self._submit())
        self.no_btn = Gtk.Button.new_with_mnemonic("_" + no_text)
        self.no_btn.connect("clicked", lambda *_: self._finish({"result": "no"}))
        footer.pack_end(self.no_btn, False, False, 0)
        footer.pack_end(self.yes_btn, False, False, 0)
        card.pack_start(footer, False, False, 0)
        self._update_timer()
        return card

    # ------------------------------------------------------------------ events

    def _on_map(self, *_):
        if self.entry is not None:
            self.entry.grab_focus()
        else:
            self.no_btn.grab_focus()  # Enter on a fresh prompt never means "Yes"
        GLib.timeout_add(YES_DELAY_MS, self._enable_yes)
        return False

    def _enable_yes(self):
        if not self.done:
            self.yes_btn.set_sensitive(True)
        return False

    def _on_key(self, _w, event):
        if event.keyval == Gdk.KEY_Escape:
            self._finish({"result": "no"})
            return True
        return False

    def _on_delete(self, *_):
        self._finish({"result": "no"})
        return True

    def _tick(self):
        if self.done:
            return False
        self.remaining -= 1
        if self.remaining <= 0:
            self._finish({"result": "no", "reason": "timeout"})
            return False
        self._update_timer()
        return True

    def _update_timer(self):
        m, s = divmod(max(self.remaining, 0), 60)
        self.timer_label.set_text("Closes automatically in %d:%02d" % (m, s))

    def _submit(self):
        if self.done or not self.yes_btn.get_sensitive():
            return
        if self.mode == "consent":
            self._finish({"result": "yes"})
            return
        password = self.entry.get_text()
        if not password:
            self._show_error("Enter a password.")
            return
        if self.combo is not None:
            uid = int(self.combo.get_active_id())
        elif self.identities:
            uid = int(self.identities[0]["uid"])
        else:
            uid = -1
        self.entry.set_text("")
        self._set_busy(True)
        emit({"result": "password", "uid": uid, "password": password})

    def _set_busy(self, busy):
        self.yes_btn.set_sensitive(not busy)
        if self.entry is not None:
            self.entry.set_sensitive(not busy)
        if self.combo is not None:
            self.combo.set_sensitive(not busy)
        if busy:
            self.error_label.set_text("Checking…")
            self.error_label.show()

    def _show_error(self, text):
        self.error_label.set_text(text)
        self.error_label.show()

    def _on_stdin(self, _ch, cond):
        if cond & (GLib.IO_HUP | GLib.IO_ERR) and not cond & GLib.IO_IN:
            self._quit()
            return False
        data = os.read(sys.stdin.fileno(), 4096)
        if not data:
            self._quit()
            return False
        self._stdin_buf += data
        while b"\n" in self._stdin_buf:
            line, self._stdin_buf = self._stdin_buf.split(b"\n", 1)
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            status = msg.get("status")
            if status == "retry":
                self._set_busy(False)
                self._show_error(msg.get("error") or "The password is incorrect. Try again.")
                if self.entry is not None:
                    self.entry.grab_focus()
            elif status in ("done", "cancel"):
                self._quit()
                return False
        return True

    def _finish(self, result):
        if self.done:
            return
        emit(result)
        self._quit()

    def _quit(self):
        self.done = True
        Gtk.main_quit()


def main():
    line = sys.stdin.buffer.readline()
    try:
        req = json.loads(line)
    except ValueError:
        emit({"result": "no", "reason": "bad request"})
        return 2
    ok = Gtk.init_check(sys.argv[:1])
    if isinstance(ok, tuple):
        ok = ok[0]
    if not ok or Gdk.Screen.get_default() is None:
        emit({"result": "error", "reason": "cannot open display"})
        return 1
    Prompt(req)
    Gtk.main()
    return 0


if __name__ == "__main__":
    sys.exit(main())
