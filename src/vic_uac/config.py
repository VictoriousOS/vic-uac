"""Configuration file handling (/etc/vic-uac/uac.conf)."""

import configparser
import fnmatch
import os
import re
import tempfile

CONF_PATH = "/etc/vic-uac/uac.conf"

# Ordered from least to most strict. Rough Windows equivalents
# (ConsentPromptBehaviorAdmin): consent=4, consent-verified=5 (Windows default),
# consent-secure=2 (secure desktop), password=1/3. Windows' 0 ("elevate without
# prompting") is deliberately not offered: it hands root to every program you run.
LEVELS = ("consent", "consent-verified", "consent-secure", "password")

LEVEL_DESCRIPTIONS = {
    "consent": "Administrators approve everything with Yes/No.",
    "consent-verified": "Yes/No for programs from installed packages (checksum verified); "
                        "unknown programs need a password. (Like the Windows default.)",
    "consent-secure": "Like consent-verified, but Yes/No only on Wayland sessions where other "
                      "apps cannot fake clicks. X11 sessions always need a password.",
    "password": "Always ask for a password (classic Linux behaviour, in the UAC prompt).",
}

# Non-administrators always have to enter an administrator's password, at every level.

DEFAULTS = {
    "level": "consent-verified",
    "sudo": "yes",
    "dim_screen": "yes",
    "timeout": "120",
    "admin_groups": "sudo admin wheel",
    "always_password": "org.victorios.uac.* org.winnux.setup.vic-uac",
}


class Config:
    def __init__(self, values):
        level = values.get("level", DEFAULTS["level"]).strip().lower()
        self.level = level if level in LEVELS else "password"  # unknown -> safest
        self.sudo = _bool(values.get("sudo", DEFAULTS["sudo"]))
        self.dim_screen = _bool(values.get("dim_screen", DEFAULTS["dim_screen"]))
        try:
            self.timeout = max(15, min(600, int(values.get("timeout", DEFAULTS["timeout"]))))
        except ValueError:
            self.timeout = int(DEFAULTS["timeout"])
        self.admin_groups = values.get("admin_groups", DEFAULTS["admin_groups"]).split()
        self.always_password = values.get("always_password", DEFAULTS["always_password"]).split()

    def action_forces_password(self, action_id):
        return any(fnmatch.fnmatchcase(action_id, pat) for pat in self.always_password)


def _bool(v):
    return str(v).strip().lower() in ("1", "yes", "true", "on")


def load(path=CONF_PATH):
    parser = configparser.ConfigParser(interpolation=None)
    values = dict(DEFAULTS)
    try:
        with open(path, encoding="utf-8") as f:
            parser.read_file(f)
        if parser.has_section("uac"):
            values.update(parser["uac"])
    except FileNotFoundError:
        pass
    except (OSError, configparser.Error):
        # A broken config must never make things *less* strict.
        values["level"] = "password"
    return Config(values)


def update(changes, path=CONF_PATH):
    """Rewrite keys in the [uac] section in place, keeping comments."""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        text = "[uac]\n"
    if not re.search(r"(?m)^\s*\[uac\]\s*$", text):
        text = text.rstrip("\n") + "\n\n[uac]\n"
    for key, value in changes.items():
        pattern = re.compile(r"(?m)^\s*%s\s*=.*$" % re.escape(key))
        line = "%s = %s" % (key, value)
        if pattern.search(text):
            text = pattern.sub(line, text, count=1)
        else:
            text = re.sub(r"(?m)^\s*\[uac\]\s*$", "[uac]\n" + line, text, count=1)
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".uac.conf.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# This package used to be called winnux-uac. Its polkit ids are renamed with it.
_OLD_IDS = (("org.winnux.uac.", "org.victorios.uac."),
            ("org.winnux.setup.winnux-uac", "org.winnux.setup.vic-uac"))


def migrate(old_path, path=CONF_PATH):
    """Carry the settings of an old winnux-uac config over into ours. Only values that
    differ are written, so an untouched old config leaves ours untouched too.
    Returns the changes made."""
    old = configparser.ConfigParser(interpolation=None)
    cur = configparser.ConfigParser(interpolation=None)
    try:
        with open(old_path, encoding="utf-8") as f:
            old.read_file(f)
        cur.read(path, encoding="utf-8")
    except (OSError, configparser.Error):
        return {}
    if not old.has_section("uac"):
        return {}
    now = dict(DEFAULTS)
    if cur.has_section("uac"):
        now.update(cur["uac"])
    changes = {}
    for key, value in old["uac"].items():
        for a, b in _OLD_IDS:
            value = value.replace(a, b)
        if now.get(key) != value:
            changes[key] = value
    if changes:
        update(changes, path)
    return changes
