# vic-uac: User Account Control for Linux

Replaces "type your password for everything" with a Windows-style **User Account Control** prompt on Debian-based desktops (Ubuntu, Kubuntu, Linux Mint, Debian, Pop!_OS, etc.). If you're an administrator, you install software or change system settings by clicking **Yes**. If you want more caution, set a stricter level and the prompt asks for a password again.

It covers:

- **polkit**: software centres (Discover, GNOME Software, Mint Software Manager), settings panels, `pkexec`, and anything else that asks for an admin password through a desktop dialog.
- **sudo in terminals** on your local desktop (optional, on by default). SSH sessions, text consoles and `sudo -n` / `-S` / `-A` keep the normal password.

## Install

Part of VictoriOS. Download **`VicUAC-Setup-<version>.deb`** from the Releases page and double-click it. That's the only file. The [Winnux Setup](../winnux-setup) wizard (the shared setup framework) then walks you through:

1. Welcome
2. License
3. Install location (default `/Program Files/VictoriOS/User Account Control`)
4. Start Menu folder (default `VictoriOS`)
5. Desktop shortcut
6. Your UAC level
7. Install
8. Finish (with "Log out now")

How you get to the wizard depends on the machine:

- **If any program packaged with Winnux Setup is already installed,** the wizard opens directly.
- **If this is the first such program on the machine,** your software installer (App Center, Discover, Mint's Package Installer) opens first. Click Install there and the wizard takes over.
- **Later,** use **Programs and Features** to Change the level, Repair, or Uninstall.
- **Silent / scripted install:** `sudo env WINNUX_SETUP_SILENT=1 WINNUX_SETUP_OPTIONS="level=consent-verified sudo=yes" apt install ./VicUAC-Setup-<version>.deb`
- **Terminal one-liner** (uses the `install.sh` attached to each release; opens the wizard if you're at the desktop):
  `curl -fsSL https://<your-gitea>/<owner>/vic-uac/releases/download/<tag>/install.sh | sudo sh`

Log out and back in afterwards. The wizard offers to do it for you.

## Building

```sh
./build-deb.sh                                     # dist/vic-uac_<v>_all.deb (plain package)
python3 ../winnux-setup/winnux-setup-build --deb dist/vic-uac_*_all.deb \
    --manifest setup/winnux-setup.json --license LICENSE --out dist   # dist/VicUAC-Setup-<v>.deb
```

On Windows, run both in Docker: `docker run --rm -v "$PWD/..:/w" -w /w/vic-uac ubuntu:24.04 sh -c '...'`. Tests: `tests/ci-test.sh` covers the plain package, `tests/setup-test.sh` covers the setup package, and `tests/upgrade-test.sh` installs the old `winnux-uac` (built from git history) and then `vic-uac` over it (all run as root in a throwaway container).

This package used to be called `winnux-uac`. Installing `vic-uac` removes it (Conflicts/Replaces), keeps its settings from `/etc/winnux-uac/uac.conf`, and removes its leftover `winnux-uac` system user.

### Gitea CI / releases

`.gitea/workflows/build.yml` runs on every push. It:

1. builds the plain `.deb`;
2. clones the sibling `winnux-setup` repo from the same Gitea owner and builds `VicUAC-Setup-<v>.deb`;
3. tests both: PAM, the service, Program Files deployment, Change, Repair, Uninstall;
4. uploads the setup package as a build artifact.

Pushing a tag such as `v1.0.0` also publishes a release with `VicUAC-Setup-<v>.deb`, `install.sh` and `SHA256SUMS`.

| Setting (repo → Settings → Actions) | When you need it |
|---|---|
| Secret `RELEASE_TOKEN` | If the built-in Actions token can't create releases or read `winnux-setup` (for example, a private repo). Use a token with repository read/write. |
| Variable `WINNUX_SETUP_REPO` | `winnux-setup` lives under another owner or name (default: `<same owner>/winnux-setup`). |
| Variable `WINNUX_SETUP_REF` | Build against a `winnux-setup` branch or tag other than `main`. |

## Levels

Open **User Account Control Settings**, or run `vic-uac level <level>`. Changing the level always needs a password.

| Level (strictest first) | Administrators see | Rough Windows equivalent |
|---|---|---|
| `password` | Password every time | "Prompt for credentials" |
| `consent-secure` | Yes/No for verified programs, **Wayland only**. X11 sessions get a password. | Default + secure desktop |
| `consent-verified` *(default)* | Yes/No for programs from installed packages (checksum checked against dpkg). Unknown programs and scripts get a password. | "Consent for non-Windows binaries" (the Windows default) |
| `consent` | Yes/No for everything | "Prompt for consent" |

Users who aren't administrators (not in `sudo` / `admin` / `wheel`) always have to enter an administrator's password, at every level.

Windows also has "never notify" (elevate silently). It's deliberately left out because it gives root to every program you run.

Other settings are in `/etc/vic-uac/uac.conf`: timeout, screen dimming, admin groups, and a list of polkit actions that always need a password. Changes apply immediately.

## How it works

```
 app ──► polkitd ──► vic-uac-agent (your session, untrusted messenger)
                              │  unix socket, peer identified by SO_PEERCRED
                              ▼
                     vic-uacd (root)  ── decides the level, checks the publisher
                              │
                              ├─► prompt window, run as the 'vic-uac' system user
                              │     on your display (Wayland fd passed in / X11 cookie copied)
                              ├─► checks passwords itself via PAM (/etc/pam.d/vic-uac)
                              └─► tells polkitd "authenticated" (AuthenticationAgentResponse2)

 sudo ──► PAM common-auth ──► pam_exec pam-hook (root) ──► vic-uacd ──► same prompt
```

Design points:

- **Your own processes can't click Yes for you through the back door.** The answer travels over a pipe between root and a process owned by a different user. Nothing running as you can read it, ptrace it or write into it. Only root can tell polkit you agreed.
- **The display is found by the daemon, not supplied by the client.** On Wayland it connects to your compositor itself. It only accepts a root-owned system compositor binary and picks the oldest one. On X11 it reads the cookie from the real X server's `-auth` file, as that server's user.
- **Publishers are verified.** A program is "verified" only if a Debian package owns it *and* the file still matches dpkg's checksum. A tampered `/usr/bin/apt` shows as `(file modified!)` and needs a password at the default level.
- **The Yes button ignores clicks for the first 0.75 s.** Focus starts on No, Esc means No, and unanswered prompts are declined after the timeout.
- **It fails safe.** If the daemon or the prompt fails, you get the classic password flow. A broken install never locks you out and never grants access by accident.
- **Everything is logged** to the journal: `journalctl -u vic-uacd`.

## Security notes (read this)

- **X11:** any X11 program can inject mouse clicks into any window, including this prompt. That's an X11 limitation. Windows has the same issue without its "secure desktop". Use `consent-secure` or `password` if that matters to you. Wayland doesn't allow click injection.
- **Prompt text:** the text that describes a polkit request comes from the session agent. Software already running as you could make it say something misleading. It still can't approve anything without your click, and that's no worse than stock Linux, where such software could just show a fake password box.
- **Microsoft's own position** is that UAC consent isn't a hard security boundary for malware already running as you. Treat `consent` the same way.

## Desktop support

| Desktop | How the built-in agent is replaced |
|---|---|
| KDE Plasma (Kubuntu) | `plasma-polkit-agent.service` masked and the autostart entry diverted |
| GNOME (Ubuntu) | Bundled shell extension turns off GNOME Shell's agent (GNOME 40–50) |
| Cinnamon (Mint) | Cinnamon's built-in agent module is diverted to a stub |
| MATE, XFCE, LXQt, LXDE | Their agents' autostart entries are diverted |

Everything is reversed on `sudo apt remove vic-uac`. `purge` also deletes the config and the `vic-uac` system user.

## Status

The package has been built and tested in a clean Ubuntu 24.04 container, including:

- install and removal (the PAM stack is generated and removed correctly, diversions are added and removed)
- password checking through PAM
- publisher and tamper detection
- sudo argument parsing
- the daemon rejecting non-root sudo requests
- rendering the prompt as the isolated user
- the setup package: silent install into `/Program Files`, UAC running through the relocation links, Change, Repair, and an uninstall that leaves nothing behind

**Not yet tested on a real desktop session** (KDE/GNOME/Cinnamon on real hardware). That includes the double-click flow through App Center, Discover and Mint's installer. Try it in a VM first.
