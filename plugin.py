"""Multibox Launcher: a plugin for EDLogistics (2.5.6 or newer) that adds the tab "Launcher".

Keeps a list of commanders (each with its own Windows user) and a list of
programs, provides the tab that edits, sorts and selects them, and starts the
checked programs once per checked commander - under that commander's Windows
user where one is set (Windows ``runas /savecred``). The checked commanders
can also be added to a Raven Colonial build, each with its own key from the
application's Raven Colonial settings; the keys stay in the application.

Install: unpack the release's zip into the application's folder, or put this
file into a folder of its own inside the application's ``plugins`` folder
(``plugins\\MultiboxLauncher\\plugin.py``), and tick the plugin in Setup. Its data is ``data\\launcher.json`` beside this file.

Updates: each time the application starts, the plugin asks GitHub for the
newest release of its own repository and, if that is newer, replaces this file
with the release's. The new version is used from the next start on.

Everything is in this one file: the launcher's logic, the tab's page (markup,
styles, script) and, at the end, the updater and the plugin's entry points.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

PLUGIN_VERSION = "1.0.5"
DATA_FILE = "launcher.json"

logger = logging.getLogger("EDLogisticsWebView2.Plugins.MultiboxLauncher")   # the plugin's own logger once started

CONFIG_KEY = "launcher"
LIST_NAMES = ("commanders", "programs")
PROGRAM_FILE_TYPES = ("Programs (*.exe;*.cmd;*.bat)", "All files (*.*)")
IMPORT_FILE_TYPES = ("Launcher configuration (*.json)", "All files (*.*)")

IMPORT_FILL_FIELDS = ("windows_user", "min_ed_profile", "email", "raven_cmdr")   # filled in for a commander that is already there
# What the Programs list holds before the launcher is used for the first time.
DEFAULT_PROGRAMS = (
    {
        "name": "Elite Dangerous",
        "path": r"C:\Program Files (x86)\Frontier\EDLaunch\MinEdLauncher.exe",
        "arguments": "/frontier {MinEdProfile} /edo /autorun /autoquit",
    },
)

# Starting programs
START_PAUSE_S = 0.25            # pause after each started program
RUNAS_POLL_S = 0.1              # how often a hidden runas is looked at
RUNAS_TIMEOUT_S = 10.0          # a hidden runas that says nothing is stopped after this
RUNAS_QUESTION_WAIT_S = 1.5     # output ending in an open question for this long = runas asks for a password
RUNAS_OUTPUT_GRACE_S = 0.5      # how long the rest of the output is waited for after runas ended
RUNAS_ERROR_LINE = re.compile(r"^\s*(\d{3,5})\s*:", re.MULTILINE)   # "1326: ..." in every Windows language
RUNAS_OPEN_QUESTION = re.compile(r"[:\uff1a][ \t]*\Z")
RUNAS_WRONG_PASSWORD = (1326,)
RUNAS_EXPIRED_PASSWORD = (1330, 1907)
CMDKEY_SAVED_LINE = re.compile(r"(?im)interactive=(.+?)\s*$")
CONSOLE_ENCODING = "oem" if os.name == "nt" else "utf-8"
COMMAND_PROMPT_NAME = "Command prompt"

# Windows passwords
PASSWORD_OLD_WRONG = (86,)              # NetUserChangePassword: the old password is wrong
PASSWORD_RULES = (2245,)                # ... the new password breaks the password rules
ACCOUNT_PASSWORD_NEVER_EXPIRES = 0x10000
ACCOUNT_PASSWORD_EXPIRED = 0x800000
ELEVATION_DECLINED = 1223               # exit code when the Windows administrator prompt was not confirmed
ELEVATION_TIMEOUT_S = 300

# Raven Colonial
RAVEN_BUILD_ID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
RAVEN_LINK_EXAMPLE = "https://ravencolonial.com/#build=098d851d-883a-4e01-9979-810bcc1f51d2"
RAVEN_KEY_REFUSED = (401, 403)          # HTTP answers that mean the commander's key was not accepted
RAVEN_LINK_MAX = 400                    # a clipboard text longer than this is not a build link
CLIPBOARD_TEXT = 13                     # CF_UNICODETEXT: text on the Windows clipboard
CLIPBOARD_TRIES = 5                     # the clipboard can be held by another program for a moment

# Updates
UPDATE_REPO = "Pin-Lui/EDLogistics-MultiboxLauncher"    # the plugin's own repository: updates come from its releases only
UPDATE_FILE = "plugin.py"                               # the file a release carries
UPDATE_TIMEOUT_S = 15
UPDATE_MAX_BYTES = 2 * 1024 * 1024                      # a file bigger than this is not this plugin
UPDATE_VERSION_LINE = re.compile(r'(?m)^PLUGIN_VERSION = "(\d+(?:\.\d+){1,3})"[ \t]*\r?$')


# ── Data ─────────────────────────────────────────────────────────────────────

def _text(value: Any) -> str:
    return str(value if value is not None else "").strip()


def normalize_commander(raw: Any) -> Dict[str, Any]:
    """Return a commander entry with every field present and typed.

    ``id`` is what groups know a commander by; ``selected`` is its check mark
    while it is in no group.
    """
    src = raw if isinstance(raw, dict) else {}
    use_runas = src.get("use_runas")
    return {
        "id": _text(src.get("id")),
        "name": _text(src.get("name")),
        "raven_cmdr": _text(src.get("raven_cmdr")),
        "windows_user": _text(src.get("windows_user")),
        "min_ed_profile": _text(src.get("min_ed_profile")),
        "use_runas": True if use_runas is None else bool(use_runas),
        "email": _text(src.get("email")),
        "selected": bool(src.get("selected")),
    }


def normalize_program(raw: Any) -> Dict[str, Any]:
    """Return a program entry with every field present and typed."""
    src = raw if isinstance(raw, dict) else {}
    return {
        "name": _text(src.get("name")),
        "path": _text(src.get("path")),
        "arguments": str(src.get("arguments") if src.get("arguments") is not None else ""),
        "selected": bool(src.get("selected")),
    }


def normalize_groups(raw: Any, commander_ids: List[str]) -> List[Dict[str, Any]]:
    """Return clean groups: named, no name twice, only known commanders, none twice in a group.

    A group is ``{"name", "members": [{"id", "selected"}]}``: its commanders
    in the group's own order, each with its own check mark for that group.
    """
    groups: List[Dict[str, Any]] = []
    names = set()
    for item in raw if isinstance(raw, list) else []:
        name = _text(item.get("name")) if isinstance(item, dict) else ""
        if not name or name.lower() in names:
            continue
        names.add(name.lower())
        members: List[Dict[str, Any]] = []
        for member in item.get("members") if isinstance(item.get("members"), list) else []:
            member_id = _text(member.get("id")) if isinstance(member, dict) else ""
            if member_id in commander_ids and member_id not in [m["id"] for m in members]:
                members.append({"id": member_id, "selected": bool(member.get("selected"))})
        groups.append({"name": name, "members": members})
    return groups


def normalize_config(raw: Any) -> Dict[str, Any]:
    """Return a clean launcher section; entries without a name are dropped.

    Every commander gets an ``id`` here if it has none (or shares one).
    """
    src = raw if isinstance(raw, dict) else {}
    raw_commanders = src.get("commanders") if isinstance(src.get("commanders"), list) else []
    raw_programs = src.get("programs") if isinstance(src.get("programs"), list) else []
    commanders = [c for c in (normalize_commander(c) for c in raw_commanders if isinstance(c, dict)) if c["name"]]
    programs = [normalize_program(p) for p in raw_programs if isinstance(p, dict)]
    ids: List[str] = []
    for commander in commanders:
        if not commander["id"] or commander["id"] in ids:
            commander["id"] = uuid.uuid4().hex[:12]
        ids.append(commander["id"])
    return {
        "commanders": commanders,
        "programs": [p for p in programs if p["name"]],
        "groups": normalize_groups(src.get("groups"), ids),
    }


def checked_commanders(cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return the checked commanders in the order they stand on screen, each once.

    A commander in groups is checked when one of its group check marks is
    set; a commander in no group by its own check mark.
    """
    by_id = {c["id"]: c for c in cfg["commanders"]}
    grouped = {m["id"] for g in cfg["groups"] for m in g["members"]}
    out: List[Dict[str, Any]] = []
    for group in cfg["groups"]:
        for member in group["members"]:
            if member["selected"] and by_id[member["id"]] not in out:
                out.append(by_id[member["id"]])
    out.extend(c for c in cfg["commanders"] if c["id"] not in grouped and c["selected"])
    return out


def validate_commander(entry: Dict[str, Any]) -> str:
    """Return an error message for an invalid commander entry, or an empty string."""
    if not entry["name"]:
        return "Display name is required."
    if entry["use_runas"] and not entry["windows_user"]:
        return "Windows user is required when Use RunAs is enabled."
    if '"' in entry["windows_user"]:
        return 'Windows user cannot contain a double-quote (") character.'
    return ""


def validate_program(entry: Dict[str, Any]) -> str:
    """Return an error message for an invalid program entry, or an empty string."""
    if not entry["name"] or not entry["path"]:
        return "Program name and path are required."
    return ""


def match_raven_cmdr(name: Any, raven_cmdrs: Any) -> str:
    """Return the Raven Colonial commander whose name equals ``name`` (case ignored), or an empty string."""
    wanted = _text(name).lower()
    if not wanted:
        return ""
    for cmdr in raven_cmdrs or []:
        if _text(cmdr).lower() == wanted:
            return _text(cmdr)
    return ""


def move_item(items: List[Any], src: int, dst: int) -> bool:
    """Move ``items[src]`` to position ``dst`` in place. Return True when the order changed."""
    count = len(items)
    if not (0 <= src < count) or not (0 <= dst < count) or src == dst:
        return False
    items.insert(dst, items.pop(src))
    return True


def convert_old_config(old: Any, raven_cmdrs: Any) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, str]]:
    """Translate a config.json of the stand-alone Elite Multibox Launcher.

    Returns the commanders, the programs and the Raven Colonial keys found in
    it (Raven commander name -> key). Raises ValueError for any other file.
    """
    if not isinstance(old, dict) or not (isinstance(old.get("commanders"), list) or isinstance(old.get("programs"), list)):
        raise ValueError("This is not a config.json of the Elite Multibox Launcher.")

    def _checked(keys: Any) -> set:
        return {str(k) for k in keys} if isinstance(keys, list) else set()

    checked_commanders = _checked(old.get("selectedCommanderKeys"))
    checked_programs = _checked(old.get("selectedProgramKeys"))
    known_raven = [str(c) for c in (raven_cmdrs or [])]

    commanders: List[Dict[str, Any]] = []
    keys: Dict[str, str] = {}
    for raw in old.get("commanders") or []:
        if not isinstance(raw, dict):
            continue
        name = _text(raw.get("name"))
        if not name:
            continue
        raven_name = _text(raw.get("ravenCmdr")) or name
        raven_key = _text(raw.get("ravenApiKey"))
        matched = match_raven_cmdr(raven_name, known_raven)
        if not matched and raven_key:
            matched = raven_name
            keys[raven_name] = raven_key
            known_raven.append(raven_name)
        use_runas = raw.get("useRunAs")
        commanders.append(normalize_commander({
            "name": name,
            "raven_cmdr": matched,
            "windows_user": raw.get("windowsUser"),
            "min_ed_profile": raw.get("minEdProfile"),
            "use_runas": True if use_runas is None else use_runas,
            "email": raw.get("email"),
            "selected": ("id|" + _text(raw.get("id"))) in checked_commanders,
        }))

    programs: List[Dict[str, Any]] = []
    for raw in old.get("programs") or []:
        if not isinstance(raw, dict) or not _text(raw.get("name")):
            continue
        programs.append(normalize_program({
            "name": raw.get("name"),
            "path": raw.get("path"),
            "arguments": raw.get("arguments"),
            "selected": ("id|" + _text(raw.get("id"))) in checked_programs,
        }))
    return commanders, programs, keys


def merge_import(cfg: Dict[str, Any], commanders: List[Dict[str, Any]], programs: List[Dict[str, Any]]) -> Dict[str, int]:
    """Append imported entries that are not in ``cfg`` yet.

    A commander that is already there keeps everything it has and only gets
    the details it is missing. Returns how many entries were added, skipped
    and completed.
    """
    counts = {"commanders_added": 0, "commanders_skipped": 0, "commanders_completed": 0, "programs_added": 0, "programs_skipped": 0}
    have_commanders = {c["name"].lower(): c for c in cfg["commanders"]}
    for entry in commanders:
        existing = have_commanders.get(entry["name"].lower())
        if existing is not None:
            counts["commanders_skipped"] += 1
            missing = [field for field in IMPORT_FILL_FIELDS if not existing[field] and entry[field]]
            for field in missing:
                existing[field] = entry[field]
            counts["commanders_completed"] += 1 if missing else 0
            continue
        have_commanders[entry["name"].lower()] = entry
        cfg["commanders"].append(entry)
        counts["commanders_added"] += 1
    have_programs = {(p["name"].lower(), p["path"].lower(), p["arguments"]) for p in cfg["programs"]}
    for entry in programs:
        ident = (entry["name"].lower(), entry["path"].lower(), entry["arguments"])
        if ident in have_programs:
            counts["programs_skipped"] += 1
            continue
        have_programs.add(ident)
        cfg["programs"].append(entry)
        counts["programs_added"] += 1
    return counts


# ── Engine ───────────────────────────────────────────────────────────────────

# ── Starting programs ────────────────────────────────────────────────────────

def raven_link_in(text: Any) -> str:
    """Return the Raven Colonial build link (or bare build ID) a short text consists of, else an empty string."""
    text = _text(text)
    found = RAVEN_BUILD_ID.search(text)
    if found is None or len(text) > RAVEN_LINK_MAX:
        return ""
    if text == found.group(0):
        return text
    for word in text.split():
        if "ravencolonial" in word.lower() and RAVEN_BUILD_ID.search(word):
            return word.strip("<>\"'")
    return ""


def expand_variables(text: Any, commander: Dict[str, Any], current_user: str) -> str:
    """Replace {Commander}, {WindowsUser} and {MinEdProfile} in a program path or its arguments."""
    result = str(text if text is not None else "")
    result = result.replace("{Commander}", commander["name"])
    result = result.replace("{WindowsUser}", commander["windows_user"] or current_user)
    return result.replace("{MinEdProfile}", commander["min_ed_profile"])


def runas_target(windows_user: str, computer: str) -> str:
    """Return the name Windows saves a runas password under: ``<PC>\\<user>``."""
    user = windows_user.strip()
    if user.startswith(".\\"):
        return computer + user[1:]
    if "\\" not in user and "@" not in user:
        return computer + "\\" + user
    return user


def saved_runas_targets(cmdkey_output: str) -> List[str]:
    """Return the names with a saved runas password from the output of ``cmdkey /list`` (lower case)."""
    return [m.group(1).strip().lower() for m in CMDKEY_SAVED_LINE.finditer(cmdkey_output or "")]


def runas_command_line(runas_exe: str, windows_user: str, path: str, arguments: str) -> str:
    """Return the command line that starts a program as another Windows user with the saved password."""
    command = f'"{path}"'
    if arguments.strip():
        command += " " + arguments
    escaped = command.replace('"', '\\"')
    return f'"{runas_exe}" /user:"{windows_user}" /savecred "{escaped}"'


def split_windows_user(windows_user: str, computer: str) -> Tuple[str, str]:
    """Return ``(domain, account name)`` of a Windows user; the domain of a local user is the PC."""
    user = windows_user.strip()
    cut = user.find("\\")
    if cut > 0 and not user.startswith(".\\"):
        return user[:cut], user[cut + 1:]
    return computer, user.split("\\")[-1]


def never_expires_script(powershell_exe: str, account_names: List[str], never_expires: bool) -> str:
    """Return the PowerShell command that sets "Password never expires" for local accounts as administrator.

    It starts a second, elevated PowerShell (Windows shows its administrator
    prompt), waits for it and ends with its exit code, or with
    ``ELEVATION_DECLINED`` when the prompt was not confirmed. The command
    holds no double quote, so it survives being passed on a command line.
    """
    def quoted(text: str) -> str:
        return "'" + text.replace("'", "''") + "'"

    value = "$true" if never_expires else "$false"
    lines = "".join(f"Set-LocalUser -Name {quoted(name)} -PasswordNeverExpires {value}; " for name in account_names)
    elevated = f"$ErrorActionPreference = 'Stop'; try {{ {lines}exit 0 }} catch {{ exit 1 }}"
    arguments = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -Command " + elevated
    return (f"try {{ $p = Start-Process -FilePath {quoted(powershell_exe)} -ArgumentList {quoted(arguments)} "
            f"-Verb RunAs -WindowStyle Hidden -Wait -PassThru; exit $p.ExitCode }} catch {{ exit {ELEVATION_DECLINED} }}")


def runas_failure(output: str, exit_code: int, stopped: bool, windows_user: str, expired: bool = False) -> Dict[str, str]:
    """Say why a hidden runas did not start its program: ``{"kind", "message"}``.

    Only the Windows error number in the output is read, never its wording, so
    the result is the same in every Windows language. ``expired`` is what
    Windows itself says about the account; it outweighs the number, because a
    hidden runas can report an expired password as a wrong one. A runas that
    fails without any number could not use the saved password either: it
    asked for one and, hidden, got no answer.
    """
    code = 0
    detail = ""
    for line in (output or "").splitlines():
        match = RUNAS_ERROR_LINE.match(line)
        if match:
            code = int(match.group(1))
            detail = line.strip()
    if code in RUNAS_EXPIRED_PASSWORD or expired:
        return {"kind": "expired", "message": f"The password for Windows user '{windows_user}' has expired or must be changed."}
    if code in RUNAS_WRONG_PASSWORD or code == 0:
        return {"kind": "wrong", "message": f"Windows did not accept the saved password for Windows user '{windows_user}'. "
                                            "The password was probably changed."}
    return {"kind": "failed", "message": f"RUNAS failed for Windows user '{windows_user}': {detail}"}


def watch_runas(proc: Any) -> Tuple[str, int, bool]:
    """Follow a hidden runas and return ``(output, exit code, stopped)``.

    With a saved password that Windows no longer accepts, runas does not end:
    it asks for the password and waits. So it is stopped as soon as it prints
    a Windows error number, leaves an open question (output ending in a
    colon) or stays silent for too long.
    """
    data = bytearray()
    guard = threading.Lock()
    last_output = [time.monotonic()]

    def pump(stream: Any) -> None:
        try:
            while True:
                chunk = os.read(stream.fileno(), 4096)
                if not chunk:
                    return
                with guard:
                    data.extend(chunk)
                    last_output[0] = time.monotonic()
        except (OSError, ValueError):
            return

    def text() -> str:
        with guard:
            return bytes(data).decode(CONSOLE_ENCODING, "replace")

    streams = [stream for stream in (proc.stdout, proc.stderr) if stream is not None]
    readers = [threading.Thread(target=pump, args=(stream,), daemon=True) for stream in streams]
    for reader in readers:
        reader.start()

    started = time.monotonic()
    stopped = False
    while proc.poll() is None:
        now = time.monotonic()
        output = text()
        asks = RUNAS_OPEN_QUESTION.search(output) is not None and now - last_output[0] >= RUNAS_QUESTION_WAIT_S
        if RUNAS_ERROR_LINE.search(output) or asks or now - started >= RUNAS_TIMEOUT_S:
            stopped = True
            try:
                proc.kill()
            except OSError:
                pass
            break
        time.sleep(RUNAS_POLL_S)

    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    for reader, stream in zip(readers, streams):
        reader.join(RUNAS_OUTPUT_GRACE_S)
        if not reader.is_alive():
            stream.close()
    exit_code = -1 if stopped or proc.returncode is None else int(proc.returncode)
    return text(), exit_code, stopped


@contextlib.contextmanager
def _default_dll_search() -> Iterator[None]:
    """Start a program with the DLL search order Windows normally uses.

    The packed application looks for DLLs in its own folder first, and a
    program it starts would inherit that. The setting is put back afterwards.
    """
    kernel32 = None
    previous = ""
    if os.name == "nt" and getattr(sys, "frozen", False):
        try:
            import ctypes

            kernel32 = ctypes.WinDLL("kernel32")
            buffer = ctypes.create_unicode_buffer(32768)
            if kernel32.GetDllDirectoryW(len(buffer), buffer):
                previous = buffer.value
            kernel32.SetDllDirectoryW(None)
        except Exception as exc:
            logger.warning("Could not reset the DLL search path: %s", exc)
            kernel32 = None
    try:
        yield
    finally:
        if kernel32 is not None and previous:
            try:
                kernel32.SetDllDirectoryW(previous)
            except Exception as exc:
                logger.warning("Could not restore the DLL search path: %s", exc)


class WindowsSystem:
    """The calls into Windows that start programs. Replaced by a stand-in in the tests."""

    @staticmethod
    def _tool(name: str) -> str:
        return os.path.join(os.environ.get("SystemRoot") or r"C:\Windows", "System32", name)

    def current_user(self) -> str:
        return os.environ.get("USERNAME", "")

    def computer(self) -> str:
        return os.environ.get("COMPUTERNAME", "")

    def command_prompt(self) -> str:
        return os.environ.get("ComSpec") or self._tool("cmd.exe")

    def exists(self, path: str) -> bool:
        return os.path.exists(path)

    def pause(self, seconds: float) -> None:
        time.sleep(seconds)

    def saved_passwords(self) -> str:
        """Return the output of ``cmdkey /list`` (the passwords Windows has saved), or an empty string."""
        try:
            done = subprocess.run(
                [self._tool("cmdkey.exe"), "/list"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return done.stdout.decode(CONSOLE_ENCODING, "replace")
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("Could not read the saved Windows passwords: %s", exc)
            return ""

    def start(self, path: str, arguments: str) -> None:
        """Start a program as the current Windows user."""
        with _default_dll_search():
            os.startfile(path, "open", arguments)  # type: ignore[attr-defined]

    def runas_hidden(self, windows_user: str, path: str, arguments: str) -> Tuple[str, int, bool]:
        """Start a program as another Windows user with the saved password; see ``watch_runas``."""
        proc = subprocess.Popen(
            runas_command_line(self._tool("runas.exe"), windows_user, path, arguments),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return watch_runas(proc)

    def runas_visible(self, windows_user: str, path: str, arguments: str) -> int:
        """Start a program as another Windows user in a console window where Windows asks for the password."""
        proc = subprocess.Popen(
            runas_command_line(self._tool("runas.exe"), windows_user, path, arguments),
            creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
        )
        return int(proc.wait())

    def delete_saved_password(self, windows_user: str) -> None:
        """Make Windows forget the password it saved for runas as this Windows user."""
        target = runas_target(windows_user, self.computer())
        try:
            subprocess.run(
                f'"{self._tool("cmdkey.exe")}" /delete:"Domain:interactive={target}"', stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("Could not delete the saved password of Windows user '%s': %s", windows_user, exc)

    def account_state(self, windows_user: str) -> Optional[Dict[str, bool]]:
        """Ask Windows about a local account: ``{"expired", "never_expires"}`` of its password, or None when unknown."""
        if os.name != "nt":
            return None
        domain, name = split_windows_user(windows_user, self.computer())
        if not name or domain.lower() != self.computer().lower():
            return None
        try:
            import ctypes
            from ctypes import wintypes

            text, number = wintypes.LPWSTR, wintypes.DWORD

            class UserInfo3(ctypes.Structure):  # USER_INFO_3 of the Windows network management API
                _fields_ = [
                    ("name", text), ("password", text), ("password_age", number), ("priv", number),
                    ("home_dir", text), ("comment", text), ("flags", number), ("script_path", text),
                    ("auth_flags", number), ("full_name", text), ("usr_comment", text), ("parms", text),
                    ("workstations", text), ("last_logon", number), ("last_logoff", number),
                    ("acct_expires", number), ("max_storage", number), ("units_per_week", number),
                    ("logon_hours", ctypes.c_void_p), ("bad_pw_count", number), ("num_logons", number),
                    ("logon_server", text), ("country_code", number), ("code_page", number), ("user_id", number),
                    ("primary_group_id", number), ("profile", text), ("home_dir_drive", text),
                    ("password_expired", number),
                ]

            netapi32 = ctypes.WinDLL("netapi32")
            netapi32.NetUserGetInfo.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, number, ctypes.POINTER(ctypes.c_void_p)]
            netapi32.NetUserGetInfo.restype = number
            netapi32.NetApiBufferFree.argtypes = [ctypes.c_void_p]
            buffer = ctypes.c_void_p()
            if netapi32.NetUserGetInfo(None, name, 3, ctypes.byref(buffer)) != 0 or not buffer:
                return None
            try:
                info = ctypes.cast(buffer, ctypes.POINTER(UserInfo3)).contents
                if (info.name or "").lower() != name.lower():
                    return None
                return {
                    "expired": bool(info.password_expired) or bool(info.flags & ACCOUNT_PASSWORD_EXPIRED),
                    "never_expires": bool(info.flags & ACCOUNT_PASSWORD_NEVER_EXPIRES),
                }
            finally:
                netapi32.NetApiBufferFree(buffer)
        except Exception as exc:
            logger.warning("Could not read the account of Windows user '%s': %s", windows_user, exc)
            return None

    def change_password(self, windows_user: str, old_password: str, new_password: str) -> int:
        """Change a Windows user's password with its old one (no administrator rights needed). Returns the Windows result, 0 = done."""
        import ctypes
        from ctypes import wintypes

        domain, name = split_windows_user(windows_user, self.computer())
        change = ctypes.WinDLL("netapi32").NetUserChangePassword
        change.argtypes = [wintypes.LPCWSTR] * 4
        change.restype = wintypes.DWORD
        return int(change(domain, name, old_password, new_password))

    def clipboard_text(self) -> str:
        """Return the text on the Windows clipboard, at most RAVEN_LINK_MAX characters and a little more; empty if there is none."""
        import ctypes
        from ctypes import wintypes

        user32, kernel32 = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
        user32.OpenClipboard.argtypes = [wintypes.HWND]
        user32.GetClipboardData.argtypes = [wintypes.UINT]
        user32.GetClipboardData.restype = wintypes.HANDLE
        kernel32.GlobalLock.argtypes = [wintypes.HANDLE]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [wintypes.HANDLE]
        kernel32.GlobalSize.argtypes = [wintypes.HANDLE]
        kernel32.GlobalSize.restype = ctypes.c_size_t
        for attempt in range(CLIPBOARD_TRIES):
            if user32.OpenClipboard(None):
                break
            time.sleep(0.02)
        else:
            return ""
        try:
            handle = user32.GetClipboardData(CLIPBOARD_TEXT)
            if not handle:
                return ""
            address = kernel32.GlobalLock(handle)
            if not address:
                return ""
            try:
                characters = min(kernel32.GlobalSize(handle) // ctypes.sizeof(ctypes.c_wchar), RAVEN_LINK_MAX + 2)
                return ctypes.wstring_at(address, characters).split("\0")[0]
            finally:
                kernel32.GlobalUnlock(handle)
        finally:
            user32.CloseClipboard()

    def error_text(self, code: int) -> str:
        """Return Windows' own text for one of its error numbers."""
        try:
            import ctypes

            return f"{ctypes.FormatError(code).strip()} (error {code})"  # type: ignore[attr-defined]
        except Exception:
            return f"Windows error {code}."

    def set_never_expires(self, windows_users: List[str], never_expires: bool) -> int:
        """Set "Password never expires" for local accounts; Windows shows its administrator prompt. Returns the exit code."""
        powershell = self._tool(os.path.join("WindowsPowerShell", "v1.0", "powershell.exe"))
        names = [split_windows_user(user, self.computer())[1] for user in windows_users]
        done = subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-Command", never_expires_script(powershell, names, never_expires)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=ELEVATION_TIMEOUT_S,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return int(done.returncode)


class MultiboxLauncher:
    """Launcher state and actions behind the Launcher tab.

    ``host`` keeps the data and knows the application (``PluginHost`` below).
    Used from it: ``lock``, ``user_config``, ``_save_user_config()``,
    ``_get_rc_api_commanders()`` and ``_window``. ``raven_fetch_build(build)``
    and ``raven_link_commander(build, commander)`` are the application's
    Raven Colonial functions; the application fills in the commander's key.
    """

    def __init__(self, host: Any, system: Optional[Any] = None,
                 raven_fetch_build: Optional[Callable[..., Dict[str, Any]]] = None,
                 raven_link_commander: Optional[Callable[..., Any]] = None):
        self._host = host
        self._system = system if system is not None else WindowsSystem()
        self._raven_fetch_build = raven_fetch_build
        self._raven_link_commander = raven_link_commander
        self._launching = threading.Lock()
        self._actions: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]] = {
            "get_state": self._get_state,
            "save_commander": self._save_commander,
            "save_program": self._save_program,
            "remove": self._remove,
            "set_selected": self._set_selected,
            "select_all": self._select_all,
            "move": self._move,
            "save_group": self._save_group,
            "remove_group": self._remove_group,
            "select_group": self._select_group,
            "set_member": self._set_member,
            "move_member": self._move_member,
            "browse_program": self._browse_program,
            "import_old_config": self._import_old_config,
            "launch": self._launch,
            "forget_password": self._forget_password,
            "change_password": self._change_password,
            "password_state": self._password_state,
            "set_never_expires": self._set_never_expires,
            "raven_default": self._raven_default,
            "raven_add": self._raven_add,
        }

    # ── Storage ──────────────────────────────────────────────────────────────

    def _load(self, defaults: bool = True) -> Dict[str, Any]:
        """Return the launcher's section; one that was never stored starts with the default programs."""
        with self._host.lock:
            raw = self._host.user_config.get(CONFIG_KEY)
            if not isinstance(raw, dict) and defaults:
                raw = {"programs": [dict(program) for program in DEFAULT_PROGRAMS]}
            cfg = normalize_config(raw)
            stored = raw.get("commanders") if isinstance(raw, dict) and isinstance(raw.get("commanders"), list) else []
            if [c["id"] for c in cfg["commanders"]] != [c.get("id") for c in stored if isinstance(c, dict) and _text(c.get("name"))]:
                self._host.user_config[CONFIG_KEY] = cfg  # keep the ids just given, so they stay the same from now on
            return cfg

    def _store(self, cfg: Dict[str, Any]) -> None:
        with self._host.lock:
            self._host.user_config[CONFIG_KEY] = cfg
        self._host._save_user_config()

    def _raven_cmdrs(self) -> List[str]:
        getter = getattr(self._host, "_get_rc_api_commanders", None)
        if getter is None:
            return []
        try:
            with self._host.lock:
                return [str(c) for c in (getter() or [])]
        except Exception as exc:
            logger.warning("Could not read the Raven Colonial commanders: %s", exc)
            return []

    def _state(self, cfg: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "ok": True,
            "commanders": cfg["commanders"],
            "programs": cfg["programs"],
            "groups": cfg["groups"],
            "checked": [c["id"] for c in checked_commanders(cfg)],
            "raven_cmdrs": self._raven_cmdrs(),
            "updated_to": _text(getattr(self._host, "updated_to", "")),   # a newer version was put in place and waits for the next start
        }
        out.update(extra)
        return out

    # ── Bridge ───────────────────────────────────────────────────────────────

    def call(self, action: Any, data: Any = None) -> Dict[str, Any]:
        """Run one request of the Launcher tab and return its JSON-ready answer."""
        handler = self._actions.get(str(action or ""))
        if handler is None:
            return {"ok": False, "error": f"Unknown launcher action: {action}"}
        try:
            return handler(data if isinstance(data, dict) else {})
        except Exception as exc:
            logger.exception("Launcher action '%s' failed", action)
            return {"ok": False, "error": str(exc)}

    # ── Actions ──────────────────────────────────────────────────────────────

    def _get_state(self, data: Dict[str, Any]) -> Dict[str, Any]:
        return self._state(self._load())

    @staticmethod
    def _list_name(data: Dict[str, Any]) -> str:
        name = str(data.get("list") or "")
        if name not in LIST_NAMES:
            raise ValueError(f"Unknown launcher list: {name}")
        return name

    @staticmethod
    def _index(data: Dict[str, Any], key: str, count: int) -> int:
        try:
            idx = int(data.get(key))
        except (TypeError, ValueError):
            raise ValueError("No entry selected.")
        if not 0 <= idx < count:
            raise ValueError("That entry no longer exists.")
        return idx

    def _save_entry(self, list_name: str, data: Dict[str, Any], entry: Dict[str, Any], error: str) -> Dict[str, Any]:
        if error:
            return {"ok": False, "error": error}
        cfg = self._load()
        items = cfg[list_name]
        raw_index = data.get("index")
        if raw_index is None or int(raw_index) < 0:
            entry["selected"] = False
            items.append(entry)
            index = len(items) - 1
        else:
            index = self._index(data, "index", len(items))
            entry["selected"] = items[index]["selected"]
            if list_name == "commanders":
                entry["id"] = items[index]["id"]
            items[index] = entry
        cfg = normalize_config(cfg)
        self._store(cfg)
        logger.info("Launcher %s saved: %s", list_name[:-1], entry["name"])
        return self._state(cfg, index=index)

    def _save_commander(self, data: Dict[str, Any]) -> Dict[str, Any]:
        entry = normalize_commander(data.get("entry"))
        return self._save_entry("commanders", data, entry, validate_commander(entry))

    def _save_program(self, data: Dict[str, Any]) -> Dict[str, Any]:
        entry = normalize_program(data.get("entry"))
        return self._save_entry("programs", data, entry, validate_program(entry))

    def _remove(self, data: Dict[str, Any]) -> Dict[str, Any]:
        list_name = self._list_name(data)
        cfg = self._load()
        index = self._index(data, "index", len(cfg[list_name]))
        removed = cfg[list_name].pop(index)
        cfg = normalize_config(cfg)  # a removed commander leaves its groups too
        self._store(cfg)
        logger.info("Launcher %s removed: %s", list_name[:-1], removed["name"])
        return self._state(cfg)

    def _set_selected(self, data: Dict[str, Any]) -> Dict[str, Any]:
        list_name = self._list_name(data)
        cfg = self._load()
        index = self._index(data, "index", len(cfg[list_name]))
        cfg[list_name][index]["selected"] = bool(data.get("selected"))
        self._store(cfg)
        return self._state(cfg)

    def _select_all(self, data: Dict[str, Any]) -> Dict[str, Any]:
        list_name = self._list_name(data)
        cfg = self._load()
        for entry in cfg[list_name]:
            entry["selected"] = bool(data.get("selected"))
        if list_name == "commanders":
            for group in cfg["groups"]:
                for member in group["members"]:
                    member["selected"] = bool(data.get("selected"))
        self._store(cfg)
        return self._state(cfg)

    def _move(self, data: Dict[str, Any]) -> Dict[str, Any]:
        list_name = self._list_name(data)
        cfg = self._load()
        items = cfg[list_name]
        src = self._index(data, "from", len(items))
        dst = self._index(data, "to", len(items))
        if move_item(items, src, dst):
            self._store(cfg)
        return self._state(cfg, index=dst)

    # ── Groups of commanders ─────────────────────────────────────────────────

    def _save_group(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Add a group (``index`` -1) or change one: its name and which commanders are in it.

        Commanders that stay keep their place and check mark in the group;
        new ones are added at its end, unchecked.
        """
        cfg = self._load()
        groups = cfg["groups"]
        raw_index = data.get("index")
        index = -1 if raw_index is None or int(raw_index) < 0 else self._index(data, "index", len(groups))
        name = _text(data.get("name"))
        if not name:
            return {"ok": False, "error": "Group name is required."}
        if any(g["name"].lower() == name.lower() for i, g in enumerate(groups) if i != index):
            return {"ok": False, "error": f"There is already a group '{name}'."}
        wanted = [str(m) for m in data.get("members")] if isinstance(data.get("members"), list) else []
        old = groups[index]["members"] if index >= 0 else []
        members = [m for m in old if m["id"] in wanted]
        kept = [m["id"] for m in members]
        was_grouped = {m["id"] for g in groups for m in g["members"]}
        for commander in cfg["commanders"]:
            if commander["id"] in wanted and commander["id"] not in kept:
                members.append({"id": commander["id"], "selected": False})
                if commander["id"] not in was_grouped:
                    commander["selected"] = False
        group = {"name": name, "members": members}
        if index >= 0:
            groups[index] = group
        else:
            groups.append(group)
        self._store(cfg)
        logger.info("Launcher group saved: %s (%d commanders)", name, len(members))
        return self._state(cfg)

    def _remove_group(self, data: Dict[str, Any]) -> Dict[str, Any]:
        cfg = self._load()
        removed = cfg["groups"].pop(self._index(data, "index", len(cfg["groups"])))
        self._store(cfg)
        logger.info("Launcher group removed: %s", removed["name"])
        return self._state(cfg)

    def _select_group(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Check a whole group - and nothing else in the commander list - or uncheck the group."""
        cfg = self._load()
        index = self._index(data, "index", len(cfg["groups"]))
        selected = bool(data.get("selected"))
        for i, group in enumerate(cfg["groups"]):
            for member in group["members"]:
                if i == index:
                    member["selected"] = selected
                elif selected:
                    member["selected"] = False
        if selected:
            for commander in cfg["commanders"]:
                commander["selected"] = False
        self._store(cfg)
        return self._state(cfg)

    def _set_member(self, data: Dict[str, Any]) -> Dict[str, Any]:
        cfg = self._load()
        group = cfg["groups"][self._index(data, "group", len(cfg["groups"]))]
        for member in group["members"]:
            if member["id"] == str(data.get("id")):
                member["selected"] = bool(data.get("selected"))
                self._store(cfg)
                return self._state(cfg)
        raise ValueError("That commander is not in the group any more.")

    def _move_member(self, data: Dict[str, Any]) -> Dict[str, Any]:
        cfg = self._load()
        members = cfg["groups"][self._index(data, "group", len(cfg["groups"]))]["members"]
        if move_item(members, self._index(data, "from", len(members)), self._index(data, "to", len(members))):
            self._store(cfg)
        return self._state(cfg)

    def _pick_file(self, file_types: Tuple[str, ...]) -> str:
        """Show the open-file dialog and return the chosen path, or an empty string."""
        window = getattr(self._host, "_window", None)
        if window is None:
            raise RuntimeError("The file dialog is not available.")
        import webview

        dialog_type = webview.FileDialog.OPEN if hasattr(webview, "FileDialog") else webview.OPEN_DIALOG
        result = window.create_file_dialog(dialog_type, allow_multiple=False, file_types=file_types)
        if not result:
            return ""
        return str(result[0] if isinstance(result, (list, tuple)) else result)

    def _browse_program(self, data: Dict[str, Any]) -> Dict[str, Any]:
        path = self._pick_file(PROGRAM_FILE_TYPES)
        return {"ok": True, "cancelled": not path, "path": path}

    def _import_old_config(self, data: Dict[str, Any]) -> Dict[str, Any]:
        path = _text(data.get("path")) or self._pick_file(IMPORT_FILE_TYPES)
        if not path:
            return {"ok": True, "cancelled": True}
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                old = json.load(f)
        except (OSError, ValueError) as exc:
            return {"ok": False, "error": f"The file could not be read: {exc}"}
        try:
            commanders, programs, keys = convert_old_config(old, self._raven_cmdrs())
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        # A plugin cannot add keys to the application: count the ones it has no key for, so the tab can say so.
        have = {name.lower() for name in self._raven_cmdrs()}
        keys_missing = sum(1 for name in keys if name.lower() not in have)
        cfg = self._load(defaults=False)  # an import into a launcher that was never used brings its own programs
        counts = merge_import(cfg, commanders, programs)
        cfg = normalize_config(cfg)
        if counts["commanders_added"] or counts["commanders_completed"] or counts["programs_added"]:
            self._store(cfg)
        logger.info(
            "Launcher import from %s: commanders +%d (%d already there, %d of them completed), programs +%d (%d already there), Raven keys not in the application: %d",
            path, counts["commanders_added"], counts["commanders_skipped"], counts["commanders_completed"],
            counts["programs_added"], counts["programs_skipped"], keys_missing,
        )
        return self._state(cfg, cancelled=False, raven_keys_missing=keys_missing, **counts)

    # ── Starting programs ────────────────────────────────────────────────────

    def _password_saved(self, windows_user: str) -> bool:
        target = runas_target(windows_user, self._system.computer()).lower()
        return target in saved_runas_targets(self._system.saved_passwords())

    def _launch(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Start the given programs - or a command prompt - for one commander.

        Answers ``started`` (how many were started), ``errors`` (one line for
        every program that could not be started) and ``failure`` when Windows
        did not let the commander's Windows user in; its programs are then
        left alone. ``failure["index"]`` is the program it happened at, so
        the start can be taken up there again once the password is repaired -
        then with ``ask_password``, which lets Windows ask for the password
        even if it still has one saved.
        """
        commander = normalize_commander(data.get("commander"))
        open_cmd = bool(data.get("cmd"))
        ask_password = bool(data.get("ask_password"))
        if open_cmd:
            programs = [{"name": COMMAND_PROMPT_NAME, "path": self._system.command_prompt(), "arguments": ""}]
        else:
            raw = data.get("programs")
            programs = [normalize_program(p) for p in (raw if isinstance(raw, list) else [])]
        if not self._launching.acquire(blocking=False):
            return {"ok": False, "error": "A start is still running."}
        try:
            return self._launch_for(commander, programs, open_cmd, ask_password)
        finally:
            self._launching.release()

    def _launch_for(self, commander: Dict[str, Any], programs: List[Dict[str, Any]], open_cmd: bool, ask: bool) -> Dict[str, Any]:
        system = self._system
        name = commander["name"]
        user = commander["windows_user"]
        use_runas = bool(commander["use_runas"] and user)
        ask_password = use_runas and (ask or not self._password_saved(user))
        started = 0
        errors: List[str] = []
        failure: Optional[Dict[str, Any]] = None

        def problem(program: Dict[str, Any], message: str) -> str:
            if open_cmd:
                return f"Could not open a command prompt for {name}: {message}"
            return f"{name} / {program['name']}: {message}"

        for index, program in enumerate(programs):
            path = expand_variables(program["path"], commander, system.current_user())
            arguments = expand_variables(program["arguments"], commander, system.current_user())
            if not system.exists(path):
                errors.append(problem(program, f"Program not found: {path}"))
                continue
            try:
                if not use_runas:
                    system.start(path, arguments)
                elif ask_password:
                    if system.runas_visible(user, path, arguments) != 0:
                        failure = {"kind": "not_entered", "index": index,
                                   "message": f"The password for Windows user '{user}' was not entered or not accepted."}
                        break
                    ask_password = not self._password_saved(user)
                else:
                    output, exit_code, stopped = system.runas_hidden(user, path, arguments)
                    if stopped or exit_code != 0:
                        logger.warning("RUNAS for Windows user '%s' failed (exit code %s, stopped: %s): %s", user, exit_code, stopped, output.strip())
                        account = system.account_state(user)
                        failure = runas_failure(output, exit_code, stopped, user, bool(account and account["expired"]))
                        failure["index"] = index
                        break
            except OSError as exc:
                errors.append(problem(program, str(exc)))
                continue
            started += 1
            logger.info("Launcher started %s for %s", program["name"], name)
            system.pause(START_PAUSE_S)

        if failure is not None:
            failure["line"] = (f"Could not open a command prompt for {name}: {failure['message']}" if open_cmd
                               else f"{name}: {failure['message']} Its programs were not started.")
        return {"ok": True, "started": started, "errors": errors, "failure": failure}

    # ── Windows passwords ────────────────────────────────────────────────────
    # Passwords pass through here on their way to Windows only: they are never stored and never logged.

    def _runas_users(self) -> List[str]:
        users: List[str] = []
        for commander in self._load()["commanders"]:
            user = commander["windows_user"]
            if commander["use_runas"] and user and user.lower() not in [u.lower() for u in users]:
                users.append(user)
        return users

    def _apply_never_expires(self, windows_users: List[str], never_expires: bool) -> str:
        """Set "Password never expires"; return an empty string, or why it could not be set."""
        try:
            code = self._system.set_never_expires(windows_users, never_expires)
        except (OSError, subprocess.SubprocessError) as exc:
            return str(exc)
        if code == ELEVATION_DECLINED:
            return "Windows administrator permission was not given."
        if code != 0:
            return f"Windows reported an error (exit code {code})."
        logger.info("Launcher set 'Password never expires' to %s for: %s", never_expires, ", ".join(windows_users))
        return ""

    def _forget_password(self, data: Dict[str, Any]) -> Dict[str, Any]:
        user = _text(data.get("windows_user"))
        if user:
            self._system.delete_saved_password(user)
        return {"ok": True}

    def _change_password(self, data: Dict[str, Any]) -> Dict[str, Any]:
        user = _text(data.get("windows_user"))
        old_password = str(data.get("old_password") or "")
        new_password = str(data.get("new_password") or "")
        if not user:
            return {"ok": False, "error": "No Windows user given."}
        if not new_password:
            return {"ok": False, "error": "Enter a new password."}
        try:
            code = self._system.change_password(user, old_password, new_password)
        except Exception:
            logger.warning("The Windows password function could not be used for Windows user '%s'.", user)
            return {"ok": False, "error": f"The password for Windows user '{user}' could not be changed: "
                                          "the Windows password function could not be used."}
        if code != 0:
            if code in PASSWORD_OLD_WRONG:
                reason = "the old password is wrong."
            elif code in PASSWORD_RULES:
                reason = "the new password does not meet the Windows password rules (length, complexity or history)."
            else:
                reason = self._system.error_text(code)
            return {"ok": False, "error": f"The password for Windows user '{user}' could not be changed: {reason}"}
        logger.info("Launcher changed the password of Windows user '%s'", user)
        self._system.delete_saved_password(user)
        warning = ""
        if data.get("never_expires"):
            problem = self._apply_never_expires([user], True)
            if problem:
                warning = f"'Password never expires' could not be set: {problem}"
        return {"ok": True, "warning": warning}

    def _password_state(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Answer whether "Password never expires" is set for a Windows user (None when Windows does not say)."""
        user = _text(data.get("windows_user"))
        account = self._system.account_state(user) if user else None
        return {"ok": True, "never_expires": account["never_expires"] if account else None}

    def _set_never_expires(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Set "Password never expires" for one Windows user, or (``all``) also for every commander that uses RunAs."""
        user = _text(data.get("windows_user"))
        users = [user] if user else []
        if data.get("all"):
            users += [u for u in self._runas_users() if u.lower() != user.lower()]
        if not users:
            return {"ok": False, "error": "No commander uses RunAs with a Windows user."}
        problem = self._apply_never_expires(users, bool(data.get("never_expires", True)))
        if problem:
            return {"ok": False, "error": f"'Password never expires' could not be set: {problem}"}
        return {"ok": True, "users": users}

    # ── Raven Colonial ───────────────────────────────────────────────────────

    def _raven_default(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """The build link to offer in the question: the one on the clipboard, if it holds a Raven Colonial build link.

        A plugin is not told which build the application works with. The clipboard is read only here, when the
        user asks to add commanders to a build; what it holds is used only if it is such a link, and never logged.
        """
        try:
            url = raven_link_in(self._system.clipboard_text())
        except Exception as exc:
            logger.debug("The clipboard could not be read: %s", type(exc).__name__)
            url = ""
        return {"ok": True, "url": url}

    def _raven_add(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Add commanders to a Raven Colonial build; the application links each with its own key.

        Answers the build's name and system and four lists of lines:
        ``added``, ``already`` (in the build before), ``skipped`` (no Raven
        CMDR chosen for the commander) and ``failed``.
        """
        if self._raven_fetch_build is None or self._raven_link_commander is None:
            return {"ok": False, "error": "Raven Colonial is not available."}
        found = RAVEN_BUILD_ID.search(_text(data.get("url")))
        if found is None:
            return {"ok": False, "error": f"This is not a valid Raven Colonial build link. Example: {RAVEN_LINK_EXAMPLE}"}
        build_id = found.group(0)
        try:
            build = self._raven_fetch_build(build_id)
        except Exception as exc:
            logger.warning("Could not load Raven Colonial build %s: %s", build_id, exc)
            return {"ok": False, "error": f"Could not load the build from Raven Colonial: {exc}"}
        in_build = {_text(c.get("name")).lower() for c in (build.get("commanders") or []) if isinstance(c, dict)}
        known = {name.lower(): name for name in self._raven_cmdrs()}   # the commanders the application has a key for

        raw = data.get("commanders")
        added: List[str] = []
        already: List[str] = []
        skipped: List[str] = []
        failed: List[str] = []
        for commander in [normalize_commander(c) for c in (raw if isinstance(raw, list) else [])]:
            name, raven = commander["name"], commander["raven_cmdr"]
            if not raven:
                skipped.append(name)
                continue
            has_key = raven.lower() in known
            raven = known.get(raven.lower(), raven)
            label = name if name.lower() == raven.lower() else f"{name} (CMDR {raven})"
            if not has_key:
                failed.append(f"{label}: no Raven Colonial key in Setup.")
            elif raven.lower() in in_build:
                already.append(label)
            else:
                try:
                    self._raven_link_commander(build_id, raven)
                    added.append(label)
                except Exception as exc:
                    hint = " - check the Raven API key in Setup." if getattr(exc, "code", None) in RAVEN_KEY_REFUSED else ""
                    failed.append(f"{label}: {exc}{hint}")
        logger.info("Launcher added commanders to Raven Colonial build %s: %d added, %d already in, %d skipped, %d failed",
                    build_id, len(added), len(already), len(skipped), len(failed))
        return {"ok": True, "build_name": _text(build.get("build_name")) or build_id, "system_name": _text(build.get("system_name")),
                "added": added, "already": already, "skipped": skipped, "failed": failed}


# ── The tab's page ───────────────────────────────────────────────────────────
# The application shows these three parts in a frame of their own: nothing of its own page is in there, so the
# page brings its panels, cards, buttons, windows, notices and tips along. The rules and the helper functions
# at the top of TAB_JS follow the application's own (EDLogistics, GPL v3), so the tab looks like its other tabs;
# the colours are the application's theme variables.

TAB_TITLE = "Launcher"

TAB_HTML = r"""<div id="tab-launcher">
    <div class="toolbar">
      <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;">
        <span style="font-size:13px;font-weight:700;">Multibox Launcher</span>
        <span class="card-sub" id="launcher-version">v%VERSION%</span>
      </div>
      <span class="card-sub" id="launcher-count"></span>
    </div>
    <div class="launcher-cols">
      <div class="dispatch-panel launcher-pane">
        <div class="dispatch-panel-hdr">
          <span class="dispatch-panel-title">Commanders</span>
          <div class="launcher-pane-buttons">
            <button type="button" class="btn btn-sm" onclick="launcherSelectAll('commanders', true)">Select All</button>
            <button type="button" class="btn btn-sm" onclick="launcherSelectAll('commanders', false)">Clear</button>
            <button type="button" class="btn btn-sm" onclick="launcherEditCommander(-1)">Add</button>
            <button type="button" class="btn btn-sm" onclick="launcherEditGroup(-1)">Add group</button>
          </div>
        </div>
        <div class="launcher-list" id="launcher-commanders-body" data-list="commanders"></div>
      </div>
      <div class="dispatch-panel launcher-pane">
        <div class="dispatch-panel-hdr">
          <span class="dispatch-panel-title">Programs</span>
          <div class="launcher-pane-buttons">
            <button type="button" class="btn btn-sm" onclick="launcherSelectAll('programs', true)">Select All</button>
            <button type="button" class="btn btn-sm" onclick="launcherSelectAll('programs', false)">Clear</button>
            <button type="button" class="btn btn-sm" onclick="launcherEditProgram(-1)">Add</button>
          </div>
        </div>
        <div class="launcher-list" id="launcher-programs-body" data-list="programs"></div>
      </div>
    </div>
    <div class="launcher-foot">
      <button type="button" class="btn" id="launcher-raven-btn" onclick="launcherAddToRaven()" data-tip="Add every checked commander to a Raven Colonial build">Add to Raven build</button>
      <button type="button" class="btn launcher-start" id="launcher-start-btn" onclick="launcherStart()" data-tip="Start every checked program for every checked commander">START SELECTED</button>
      <button type="button" class="btn" id="launcher-cmd-btn" onclick="launcherOpenCmd()" data-tip="Open a command prompt as the Windows user of every checked commander">Open CMD</button>
    </div>
  </div>
<div id="launcher-cmdr-modal" class="modal-backdrop launcher-modal">
  <div class="modal">
    <h3 id="launcher-cmdr-title">Add Commander</h3>
    <div class="modal-field">
      <label for="launcher-cmdr-name">Commander (display name)</label>
      <input type="text" id="launcher-cmdr-name" autocomplete="off" />
    </div>
    <div class="modal-field">
      <label for="launcher-cmdr-user">Windows user</label>
      <input type="text" id="launcher-cmdr-user" autocomplete="off" />
    </div>
    <div class="modal-field">
      <label for="launcher-cmdr-profile">MinEd profile</label>
      <input type="text" id="launcher-cmdr-profile" autocomplete="off" />
    </div>
    <label class="launcher-checkline"><input type="checkbox" id="launcher-cmdr-runas" /> Use RunAs (start as this Windows user)</label>
    <div class="launcher-inline" id="launcher-cmdr-never-line">
      <label class="launcher-checkline"><input type="checkbox" id="launcher-cmdr-never" /> Password never expires</label>
      <button type="button" class="btn btn-sm" id="launcher-cmdr-never-all" onclick="launcherNeverExpiresAll()" data-tip="Set 'Password never expires' for every commander that uses RunAs (Windows asks for administrator permission)">Apply to all</button>
    </div>
    <div class="modal-field">
      <label for="launcher-cmdr-raven">Raven CMDR</label>
      <div id="launcher-cmdr-raven-pick"><select id="launcher-cmdr-raven" style="width:100%;"></select></div>
      <span id="launcher-cmdr-raven-none">No Raven Colonial keys are set. Add them in the menu under Carrier &amp; App Setup.</span>
    </div>
    <div class="modal-field">
      <label for="launcher-cmdr-email">E-mail (optional, shown as a tooltip)</label>
      <input type="text" id="launcher-cmdr-email" autocomplete="off" />
    </div>
    <div class="modal-actions">
      <button type="button" class="btn" onclick="launcherCloseModals()">Cancel</button>
      <button type="button" class="btn" onclick="launcherSaveCommander()">Save</button>
    </div>
  </div>
</div>
<div id="launcher-prog-modal" class="modal-backdrop launcher-modal">
  <div class="modal" style="width:560px;">
    <h3 id="launcher-prog-title">Add Program</h3>
    <div class="modal-field">
      <label for="launcher-prog-name">Name</label>
      <input type="text" id="launcher-prog-name" autocomplete="off" />
    </div>
    <div class="modal-field">
      <label for="launcher-prog-path">Path</label>
      <div style="display:flex;gap:6px;">
        <input type="text" id="launcher-prog-path" style="flex:1;" autocomplete="off" />
        <button type="button" class="btn" onclick="launcherBrowseProgram()">Browse...</button>
      </div>
    </div>
    <div class="modal-field">
      <label for="launcher-prog-args">Arguments</label>
      <input type="text" id="launcher-prog-args" autocomplete="off" />
      <span>Variables: {Commander} &nbsp; {WindowsUser} &nbsp; {MinEdProfile}</span>
    </div>
    <div class="modal-actions">
      <button type="button" class="btn" onclick="launcherCloseModals()">Cancel</button>
      <button type="button" class="btn" onclick="launcherSaveProgram()">Save</button>
    </div>
  </div>
</div>
<div id="launcher-group-modal" class="modal-backdrop launcher-modal">
  <div class="modal">
    <h3 id="launcher-group-title">Add Group</h3>
    <div class="modal-field">
      <label for="launcher-group-name">Name</label>
      <input type="text" id="launcher-group-name" autocomplete="off" />
    </div>
    <div class="modal-field">
      <label>Commanders in this group</label>
    </div>
    <div class="launcher-members" id="launcher-group-members"></div>
    <div class="modal-actions">
      <button type="button" class="btn" id="launcher-group-delete" style="margin-right:auto;" onclick="launcherDeleteGroup()">Delete group</button>
      <button type="button" class="btn" onclick="launcherCloseModals()">Cancel</button>
      <button type="button" class="btn" onclick="launcherSaveGroup()">Save</button>
    </div>
  </div>
</div>
<div id="launcher-pw-modal" class="modal-backdrop launcher-modal">
  <div class="modal">
    <h3>Change Windows password</h3>
    <div id="launcher-pw-info" class="launcher-result"></div>
    <div class="modal-field">
      <label for="launcher-pw-old">Old password</label>
      <input type="password" id="launcher-pw-old" autocomplete="off" />
    </div>
    <div class="modal-field">
      <label for="launcher-pw-new">New password</label>
      <input type="password" id="launcher-pw-new" autocomplete="off" />
    </div>
    <div class="modal-field">
      <label for="launcher-pw-confirm">Confirm new password</label>
      <input type="password" id="launcher-pw-confirm" autocomplete="off" />
    </div>
    <label class="launcher-checkline"><input type="checkbox" id="launcher-pw-never" /> Password never expires</label>
    <div class="modal-field">
      <span>After the change, Windows asks for the new password once more so the launcher can use it. "Password never expires" shows the Windows administrator prompt.</span>
    </div>
    <div class="modal-actions">
      <button type="button" class="btn" onclick="launcherPasswordCancel()">Cancel</button>
      <button type="button" class="btn" id="launcher-pw-ok" onclick="launcherPasswordChange()">Change</button>
    </div>
  </div>
</div>
<div id="launcher-link-modal" class="modal-backdrop launcher-modal">
  <div class="modal launcher-linkbox">
    <h3>Add to Raven Colonial</h3>
    <div class="modal-field">
      <label for="launcher-link-input">Raven Colonial build link (or build ID)</label>
      <input type="text" id="launcher-link-input" autocomplete="off" spellcheck="false" />
    </div>
    <div class="modal-actions">
      <button type="button" class="btn" onclick="launcherLinkCancel()">Cancel</button>
      <button type="button" class="btn launcher-ok" onclick="launcherLinkOk()">OK</button>
    </div>
  </div>
</div>
<div id="launcher-result-modal" class="modal-backdrop launcher-modal">
  <div class="modal" style="width:min(560px,94vw);">
    <h3 id="launcher-result-title">Launcher</h3>
    <div id="launcher-result-message" class="launcher-result"></div>
    <div class="modal-actions">
      <button type="button" class="btn launcher-ok" id="launcher-result-ok" onclick="launcherCloseModals()">OK</button>
    </div>
  </div>
</div>
<div id="edl-dialog-modal" class="modal-backdrop" style="z-index:850;">
  <div class="modal" style="width:min(440px,94vw);">
    <h3 id="edl-dialog-title">Notice</h3>
    <div id="edl-dialog-message" style="font-size:13px;color:var(--fg-primary);white-space:pre-wrap;line-height:1.45;"></div>
    <div class="modal-field" id="edl-dialog-input-wrap">
      <input type="text" id="edl-dialog-input" style="display:none;width:100%;" />
    </div>
    <div class="modal-actions">
      <button type="button" id="edl-dialog-cancel" class="btn" onclick="_closeAppDialog(false)">Cancel</button>
      <button type="button" id="edl-dialog-ok" class="btn" style="background:var(--accent);color:var(--accent-fg);border-color:var(--accent);" onclick="_submitAppDialog()">OK</button>
    </div>
  </div>
</div>
<div id="edl-toast-container"></div>
"""

TAB_CSS = r"""/* Before 2.5.6 the app did not pass these four colours. :where() keeps this rule weaker than the app's own. */
:where(:root) { --fg-ok: #34d399; --fg-warn: #f59e0b; --fg-danger: #f87171; --accent-fg: color-mix(in srgb, var(--accent) 12%, #000); }
:root { color-scheme: dark; --fg-main: var(--fg-primary); --fg: var(--fg-primary); --muted: var(--fg-muted); }
/* See-through, so the app's own background runs on behind the tab without a seam. */
html, body { height: 100%; overflow: hidden; background: transparent; }
/* The app's panel around the frame already keeps the usual distance to the window's edge. */
body { padding: 0; font-family: "Segoe UI", Arial, sans-serif; }
#tab-launcher { display: flex; flex-direction: column; height: 100vh; min-height: 0; }
* { box-sizing: border-box; }
.toolbar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    margin-bottom: 10px;
    flex-wrap: wrap;
  }
select {
    color-scheme: dark;
    background: var(--bg-card);
    color: var(--fg-primary);
    font-family: inherit;
  }
select option {
    color-scheme: dark;
    background: var(--bg-select);
    color: var(--fg-primary);
  }
.btn {
    background: var(--bg-btn);
    color: var(--fg-primary);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 6px 12px;
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
  }
.btn:hover { background: var(--bg-btn-hover); }
.btn-sm { padding: 3px 8px; font-size: 11px; }
.dispatch-panel {
    background: var(--bg-panel);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 10px 12px;
    display: flex;
    flex-direction: column;
    gap: 8px;
  }
.dispatch-panel-hdr {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    flex-wrap: wrap;
    border-bottom: 1px solid var(--border);
    padding-bottom: 6px;
  }
.dispatch-panel-title {
    font-size: 13px;
    font-weight: 700;
    color: var(--fg-primary);
  }
.dispatch-carrier-card {
    background: var(--bg-card);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 10px 12px;
    display: flex;
    flex-direction: column;
    gap: 6px;
  }
.dispatch-badge {
    display: inline-flex;
    align-items: center;
    padding: 2px 7px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 700;
    border: 1px solid var(--border);
    text-transform: uppercase;
  }
.dispatch-badge.inactive { color: var(--muted); border-color: rgba(148, 163, 184, 0.35); background: rgba(148, 163, 184, 0.08); }
.dispatch-badge.star-primary {
    color: var(--accent);
    border-color: color-mix(in srgb, var(--accent) 40%, var(--border));
    background: color-mix(in srgb, var(--accent) 10%, transparent);
  }
.card-sub { font-size: 12px; color: var(--fg-muted); }
#inflight-floating-tip {
    display: none;
    position: fixed;
    top: 0;
    left: 0;
    z-index: 9999;
    min-width: 190px;
    max-width: 340px;
    padding: 6px 9px;
    border-radius: 6px;
    background: var(--bg-panel);
    border: 1px solid var(--border);
    box-shadow: 0 4px 14px rgba(0,0,0,0.55);
    color: var(--fg-primary);
    font-family: "Segoe UI", Arial, sans-serif;
    font-size: 11px;
    line-height: 1.45;
    text-align: left;
    white-space: pre-line;
    pointer-events: none;
  }
.empty {
    padding: 24px;
    text-align: center;
    color: var(--fg-muted);
    font-size: 13px;
  }
.themed-select {
    position: relative;
    display: inline-flex;
    align-items: stretch;
    min-width: 0;
  }
.themed-select-btn {
    width: 100%;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    background: var(--bg-card);
    color: var(--fg-main);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 6px 10px;
    font-size: 12px;
    font-family: inherit;
    cursor: pointer;
    text-align: left;
    min-width: 0;
  }
.themed-select-btn:hover,
  .themed-select.open .themed-select-btn {
    border-color: var(--accent);
  }
.themed-select-label {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    flex: 1;
    min-width: 0;
  }
.themed-select-caret {
    color: var(--fg-muted);
    font-size: 10px;
    flex-shrink: 0;
  }
.themed-select-menu {
    display: none;
    position: fixed;
    z-index: 950;
    max-height: 240px;
    overflow-y: auto;
    background: var(--bg-panel);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 4px;
    box-shadow: 0 8px 24px rgba(0, 0, 0, 0.55);
    flex-direction: column;
    gap: 2px;
  }
.themed-select-menu.open {
    display: flex;
  }
.themed-select-opt {
    width: 100%;
    background: transparent;
    color: var(--fg-primary);
    border: 1px solid transparent;
    border-radius: 5px;
    padding: 5px 8px;
    font-size: 12px;
    font-family: inherit;
    text-align: left;
    cursor: pointer;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    flex-shrink: 0;
  }
.themed-select-opt:hover:not(:disabled) {
    background: var(--bg-btn-hover);
    border-color: var(--border);
    color: var(--fg-primary);
  }
.themed-select-opt.active {
    background: var(--bg-btn);
    border-color: var(--accent);
    color: var(--fg-primary);
    font-weight: 600;
  }
.themed-select-opt:disabled {
    color: var(--fg-muted);
    opacity: 0.65;
    cursor: default;
  }
.modal-backdrop {
    display: none;
    position: fixed;
    inset: 0;
    background: rgba(0, 0, 0, 0.65);
    z-index: 100;
    align-items: center;
    justify-content: center;
  }
.modal-backdrop.open { display: flex; }
.modal {
    background: var(--bg-panel);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 18px;
    width: 460px;
    max-width: 92vw;
    display: flex;
    flex-direction: column;
    gap: 12px;
  }
.modal h3 { margin: 0; font-size: 15px; }
.modal-field { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--fg-muted); }
.modal-field textarea, .modal-field input {
    background: var(--bg-card);
    color: var(--fg-main);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 7px 9px;
    font-size: 12px;
    font-family: Consolas, monospace;
  }
.modal-field input[type="range"] {
    padding: 0;
    margin: 0;
    border: none;
    background: transparent;
  }
.modal-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 4px; }
#edl-toast-container { position: fixed; right: 16px; bottom: 16px; z-index: 900; display: flex; flex-direction: column; gap: 8px; max-width: 380px; pointer-events: none; }
.edl-toast { pointer-events: auto; background: var(--bg-panel); color: var(--fg); border: 1px solid var(--border); border-left: 4px solid var(--accent); border-radius: 8px; padding: 10px 14px; font-size: 12px; line-height: 1.4; box-shadow: 0 10px 26px rgba(0, 0, 0, 0.55); white-space: pre-wrap; word-break: break-word; }
.edl-toast.ok { border-left-color: var(--fg-ok); }
.edl-toast.warn { border-left-color: #facc15; }
.edl-toast.error { border-left-color: #f87171; }

  #tab-launcher .launcher-cols { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); grid-template-rows: minmax(0, 1fr); gap: 12px; flex: 1; min-height: 0; }
  #tab-launcher .launcher-pane { min-width: 0; min-height: 0; container: launcher-pane / inline-size; }
  #tab-launcher .launcher-pane-buttons { display: flex; gap: 6px; flex-wrap: wrap; }
  #tab-launcher .launcher-pane-buttons .btn { white-space: nowrap; }
  /* Each entry is one line; the parts of all entries of a list stand in common columns, as wide as their longest text.
     The name keeps its width (up to a limit that fits the list); the details beside it give way first.
     A commander's name stands left and its badge at the right edge; the details stand between them, nearer to the
     badge: the room that is left goes to the name's column and the badge's, three parts to one. */
  #tab-launcher .launcher-list { display: grid; align-content: start; gap: 8px 16px; flex: 1; min-height: 0; overflow-y: auto; padding-right: 2px; }
  #launcher-commanders-body { grid-template-columns: auto minmax(max-content, 3fr) repeat(2, minmax(0, max-content)) minmax(max-content, 1fr); }
  #launcher-commanders-body .launcher-name { max-width: 40ch; }
  #launcher-programs-body { grid-template-columns: auto minmax(0, max-content) minmax(0, 1fr); }
  #tab-launcher .launcher-list .empty { grid-column: 1 / -1; }
  #tab-launcher .launcher-row { display: grid; grid-template-columns: subgrid; grid-column: 1 / -1; align-items: center; padding: 6px 12px; position: relative; cursor: grab; }
  #tab-launcher .launcher-row > * { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  #tab-launcher .launcher-row > input { min-width: 13px; overflow: visible; }
  #tab-launcher .launcher-row.on { border-color: color-mix(in srgb, var(--accent) 42%, var(--border)); background: color-mix(in srgb, var(--accent) 7%, var(--bg-card)); box-shadow: inset 3px 0 0 var(--accent); }
  #tab-launcher .launcher-row.off > * { opacity: 0.55; }
  #tab-launcher .launcher-row.dragging { opacity: 0.4; }
  #tab-launcher .launcher-row.drop-before::before, #tab-launcher .launcher-row.drop-after::after { content: ""; position: absolute; left: 0; right: 0; height: 2px; background: var(--accent); }
  #tab-launcher .launcher-row.drop-before::before { top: -6px; }
  #tab-launcher .launcher-row.drop-after::after { bottom: -6px; }
  #tab-launcher .launcher-name { font-size: 13px; }
  /* The heading of a group of commanders: its check box and name stand above those of its entries.
     It takes the width the list has and never widens the list's columns, however long its name is. */
  #tab-launcher .launcher-group { grid-column: 1 / -1; display: flex; align-items: center; column-gap: 6px; width: 0; min-width: 100%; box-sizing: border-box; padding: 8px 13px 0; }
  #tab-launcher .launcher-group:first-child { padding-top: 0; }
  #tab-launcher .launcher-group > input, #tab-launcher .launcher-group-gap { flex: none; }
  #tab-launcher .launcher-group-gap { width: 13px; margin: 3px 3px 3px 4px; }
  #tab-launcher .launcher-group .dispatch-panel-title { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  #tab-launcher .launcher-group-count { flex: none; margin-left: 6px; white-space: nowrap; }
  #tab-launcher .launcher-group .launcher-row-buttons { flex: none; margin-left: auto; }
  #tab-launcher .launcher-badges { display: flex; gap: 6px; overflow: visible; justify-self: end; }
  #tab-launcher .launcher-row-buttons { display: flex; gap: 6px; justify-self: end; overflow: visible; }
  #tab-launcher .launcher-row-buttons .btn { min-width: 24px; padding-left: 5px; padding-right: 5px; }
  /* A narrow list gives up, in this order: the MinEd profile, then the Raven badge. */
  @container launcher-pane (max-width: 560px) {
    #launcher-commanders-body .launcher-name { max-width: 26ch; }
  }
  @container launcher-pane (max-width: 430px) {
    #launcher-commanders-body { grid-template-columns: auto minmax(max-content, 3fr) minmax(0, max-content) minmax(max-content, 1fr); }
    #launcher-commanders-body .launcher-name { max-width: 24ch; }
    .launcher-profile { display: none; }
  }
  /* A narrow list has its title above its buttons - both lists alike, so they stay equal - and the buttons stay in one row. */
  @container launcher-pane (max-width: 350px) {
    .dispatch-panel-title { flex-basis: 100%; }
    #tab-launcher .launcher-pane-buttons { flex-wrap: nowrap; min-width: 0; }
    #tab-launcher .launcher-pane-buttons .btn { flex: 0 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; }
  }
  @container launcher-pane (max-width: 350px) {
    #launcher-commanders-body { grid-template-columns: auto max-content minmax(0, 1fr); }
    #launcher-commanders-body .launcher-name { max-width: 20ch; }
    .launcher-list { column-gap: 8px; }
    .launcher-group-count { display: none; }
    .launcher-badges { display: none !important; }
  }
  @supports not (grid-template-columns: subgrid) {
    #tab-launcher .launcher-list { display: flex; flex-direction: column; }
    #tab-launcher .launcher-row { display: flex; gap: 12px; }
    #tab-launcher .launcher-row-buttons { margin-left: auto; }
  }
  #tab-launcher .btn:disabled { opacity: 0.5; cursor: default; }
  #tab-launcher .launcher-foot { display: grid; grid-template-columns: 1fr auto 1fr; align-items: center; gap: 10px; margin-top: 10px; flex: none; }
  #tab-launcher .launcher-foot .btn { white-space: nowrap; justify-self: center; }
  #tab-launcher .launcher-foot .btn:first-child { justify-self: start; }
  #tab-launcher .launcher-foot .btn:last-child { justify-self: end; }
  #tab-launcher .launcher-start { background: var(--accent); color: var(--accent-fg); border-color: var(--accent); font-weight: 700; font-size: 14px; letter-spacing: 0.3px; padding: 11px 46px; }
  @media (max-width: 560px) {
    #tab-launcher .launcher-foot { grid-template-columns: 1fr 1fr; }
    #tab-launcher .launcher-start { grid-column: 1 / -1; grid-row: 1; }
  }
  .launcher-modal { z-index: 95; }
  .launcher-modal .themed-select { display: flex; width: 100%; }
  .launcher-modal .themed-select-btn { padding: 7px 9px; }
  .launcher-modal input:focus, .launcher-modal select:focus,
  .launcher-modal button:focus-visible { outline: 1px solid var(--accent); outline-offset: 0; }
  .launcher-modal input[type="checkbox"]:focus { outline-offset: 2px; }
  .launcher-members { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 6px 14px; max-height: 40vh; overflow-y: auto; padding: 2px; }
  .launcher-members .launcher-checkline, .launcher-members .launcher-checkline span { min-width: 0; }
  .launcher-members .launcher-checkline span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .launcher-members .launcher-checkline input { flex: none; }
  .launcher-linkbox { width: auto; max-width: 94vw; }
  .launcher-linkbox input { width: calc(70ch + 20px); max-width: 100%; }
  .launcher-result { font-size: 13px; color: var(--fg-primary); line-height: 1.45; max-height: 60vh; overflow-y: auto; overflow-wrap: anywhere; }
  .launcher-result div + div { margin-top: 8px; }
  .launcher-result .build { font-size: 15px; font-weight: 700; }
  .launcher-result .build + .system { margin-top: 2px; color: var(--fg-muted); }
  .launcher-result .head { margin-top: 12px; font-weight: 700; }
  .launcher-result .head + div, .launcher-result .item + .item { margin-top: 2px; }
  .launcher-result .head.ok { color: var(--fg-ok); }
  .launcher-result .head.muted { color: var(--fg-muted); }
  .launcher-result .head.warn { color: var(--fg-warn); }
  .launcher-result .head.danger { color: var(--fg-danger); }
  .launcher-ok { background: var(--accent); color: var(--accent-fg); border-color: var(--accent); }
  .launcher-inline { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .launcher-modal .btn:disabled { opacity: 0.5; cursor: default; }
  .launcher-inline.off .launcher-checkline { opacity: 0.5; cursor: default; }
  .launcher-checkline { display: flex; align-items: center; gap: 8px; font-size: 12px; color: var(--fg-primary); cursor: pointer; }
  .launcher-link { background: none; border: none; padding: 0; font: inherit; color: var(--accent); cursor: pointer; text-decoration: underline; }
  /* Our right-click menu, in the look of the application's dropdown menu. */
  .launcher-menu { position: fixed; z-index: 960; min-width: 200px; max-width: calc(100vw - 8px); display: flex; flex-direction: column; gap: 2px; padding: 4px;
    background: var(--bg-panel); border: 1px solid var(--border); border-radius: 8px; box-shadow: 0 8px 24px rgba(0, 0, 0, 0.55); }
  .launcher-menu button { width: 100%; background: transparent; color: var(--fg-primary); border: 1px solid transparent; border-radius: 5px; padding: 5px 8px;
    font-size: 12px; font-family: inherit; text-align: left; cursor: pointer; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; flex-shrink: 0; }
  .launcher-menu button:hover:not(:disabled), .launcher-menu button:focus-visible { background: var(--bg-btn-hover); border-color: var(--border); outline: none; }
  .launcher-menu button:disabled { color: var(--fg-muted); opacity: 0.65; cursor: default; }
  .launcher-menu-line { height: 1px; background: var(--border); margin: 3px 4px; flex-shrink: 0; }
"""

TAB_JS = r"""let _appDialogResolve = null, _appDialogMode = "confirm";

  function showAppToast(message, level = "info", durationMs = 4000) {
    const container = document.getElementById("edl-toast-container");
    if (!container) return;
    const toast = document.createElement("div");
    toast.className = "edl-toast " + (level || "info");
    toast.textContent = String(message || "");
    container.appendChild(toast);
    setTimeout(() => {
      toast.remove();
    }, Math.max(1500, Number(durationMs || 4000)));
  }

  function _closeAppDialog(result) {
    const modal = document.getElementById("edl-dialog-modal");
    if (modal) modal.classList.remove("open");
    if (_appDialogResolve) {
      const fn = _appDialogResolve;
      _appDialogResolve = null;
      fn(_appDialogMode === "prompt" ? null : !!result);
    }
  }

  function _submitAppDialog() {
    const modal = document.getElementById("edl-dialog-modal");
    const inp = document.getElementById("edl-dialog-input");
    if (modal) modal.classList.remove("open");
    if (_appDialogResolve) {
      const fn = _appDialogResolve;
      _appDialogResolve = null;
      fn(_appDialogMode === "prompt" ? (inp ? inp.value : "") : true);
    }
  }

  function showAppConfirm(message, title = "Confirm") {
    return new Promise((resolve) => {
      _appDialogResolve = resolve;
      _appDialogMode = "confirm";
      const modal = document.getElementById("edl-dialog-modal");
      const titleEl = document.getElementById("edl-dialog-title");
      const msgEl = document.getElementById("edl-dialog-message");
      const inp = document.getElementById("edl-dialog-input");
      if (titleEl) titleEl.textContent = title;
      if (msgEl) msgEl.textContent = String(message || "");
      if (inp) inp.style.display = "none";
      if (modal) modal.classList.add("open");
    });
  }

  function syncThemedSelects(rootSelector = "#tab-navigation") {
    const root = document.querySelector(rootSelector);
    if (!root) return;
    root.querySelectorAll("select").forEach(sel => {
      sel.style.display = "none";
      let wrap = sel.nextElementSibling;
      if (!wrap || !wrap.classList || !wrap.classList.contains("themed-select")) {
        wrap = document.createElement("div");
        wrap.className = "themed-select";
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "themed-select-btn";
        const lbl = document.createElement("span");
        lbl.className = "themed-select-label";
        const caret = document.createElement("span");
        caret.className = "themed-select-caret";
        caret.innerHTML = "&#9662;";
        btn.appendChild(lbl);
        btn.appendChild(caret);

        const menu = document.createElement("div");
        menu.className = "themed-select-menu";
        wrap.appendChild(btn);
        document.body.appendChild(menu);
        wrap._btnEl = btn;
        wrap._lblEl = lbl;
        wrap._menuEl = menu;
        sel.insertAdjacentElement("afterend", wrap);

        btn.addEventListener("click", (ev) => {
          ev.stopPropagation();
          const willOpen = !wrap.classList.contains("open");
          closeAllThemedSelects();
          if (!willOpen) return;
          wrap.classList.add("open");
          menu.classList.add("open");
          const r = btn.getBoundingClientRect();
          menu.style.minWidth = `${Math.max(r.width, 130)}px`;
          menu.style.maxWidth = `${Math.max(r.width + 120, 280)}px`;
          const spaceBelow = window.innerHeight - r.bottom - 8;
          const menuH = Math.min(240, menu.scrollHeight || 160);
          if (spaceBelow < menuH && r.top > menuH + 8) {
            menu.style.top = `${Math.max(6, r.top - menuH - 4)}px`;
          } else {
            menu.style.top = `${Math.min(window.innerHeight - 40, r.bottom + 4)}px`;
          }
          menu.style.left = `${Math.max(6, Math.min(window.innerWidth - menu.offsetWidth - 6, r.left))}px`;
        });
      }

      if (sel.style.minWidth) wrap.style.minWidth = sel.style.minWidth;
      if (sel.style.width) wrap.style.width = sel.style.width;
      if (sel.style.marginLeft) wrap.style.marginLeft = sel.style.marginLeft;

      const menu = wrap._menuEl;
      const opts = Array.from(sel.options || []);
      const activeOpt = opts.find(o => o.selected) || opts[sel.selectedIndex] || opts[0];
      wrap._lblEl.textContent = activeOpt ? activeOpt.textContent : "-- Select --";
      menu.innerHTML = "";
      opts.forEach((opt) => {
        const item = document.createElement("button");
        item.type = "button";
        item.textContent = opt.textContent;
        item.disabled = Boolean(opt.disabled);
        if (opt.title) item.title = opt.title;
        if (opt.value === "__REROUTE__") {
          item.className = "btn btn-sm";
          item.style.width = "100%";
          item.style.textAlign = "center";
          item.style.margin = "2px 0 4px 0";
          item.style.flexShrink = "0";
        } else {
          item.className = "themed-select-opt" + (opt.value === sel.value && !opt.disabled ? " active" : "");
        }
        item.addEventListener("click", (ev) => {
          ev.stopPropagation();
          if (opt.disabled) return;
          const changed = sel.value !== opt.value;
          sel.value = opt.value;
          wrap._lblEl.textContent = opt.textContent;
          closeAllThemedSelects();
          if (changed) {
            sel.dispatchEvent(new Event("change", { bubbles: true }));
          }
        });
        menu.appendChild(item);
      });
    });
  }

  function closeAllThemedSelects(exceptMenu = null) {
    document.querySelectorAll(".themed-select.open").forEach(w => {
      if (exceptMenu && w._menuEl === exceptMenu) return;
      w.classList.remove("open");
      if (w._menuEl) w._menuEl.classList.remove("open");
    });
  }

  function getInFlightFloatingTip() {
    let tip = document.getElementById("inflight-floating-tip");
    if (!tip) {
      tip = document.createElement("div");
      tip.id = "inflight-floating-tip";
      document.body.appendChild(tip);
    }
    return tip;
  }

  function showInFlightTip(el) {
    if (!el) return;
    const tipText = el.getAttribute("data-tip") || "";
    if (!tipText) {
      hideInFlightTip();
      return;
    }
    const tip = getInFlightFloatingTip();
    tip.textContent = tipText;
    tip.style.visibility = "hidden";
    tip.style.display = "block";
    const tipRect = tip.getBoundingClientRect();
    const rect = el.getBoundingClientRect();
    let top = rect.top - tipRect.height - 6;
    if (top < 8) {
      top = rect.bottom + 6;
    }
    top = Math.min(top, Math.max(8, window.innerHeight - tipRect.height - 8));
    let left = rect.right - tipRect.width;
    left = Math.max(8, Math.min(left, window.innerWidth - tipRect.width - 8));
    tip.style.top = `${Math.round(top)}px`;
    tip.style.left = `${Math.round(left)}px`;
    tip.style.visibility = "visible";
  }

  function hideInFlightTip() {
    const tip = document.getElementById("inflight-floating-tip");
    if (tip) tip.style.display = "none";
  }

(function () {
  const state = { commanders: [], programs: [], groups: [], checked: [], ravenCmdrs: [] };
  let editIndex = -1;
  let groupIndex = -1;
  let ravenTouched = false;
  let drag = null;
  let busy = false;
  let never = { user: "", value: null };  // what Windows said about "Password never expires", and for which Windows user
  let neverToken = 0;
  let confirmOpen = false;
  let passwordUser = "";
  let passwordDone = null;                // answers the open change-password window
  let linkDone = null;                    // answers the open build-link window
  const TIP_DELAY_MS = 400;
  let tipFor = null;
  let tipTimer = null;

  const byId = (id) => document.getElementById(id);
  const esc = (v) => String(v == null ? "" : v).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const toast = (msg, level, ms) => { if (typeof showAppToast === "function") showAppToast(msg, level || "info", ms || 4000); };

  async function call(action, data) {
    if (!(window.edl && window.edl.call)) {
      return { ok: false, error: "The launcher is not available." };
    }
    try {
      return (await window.edl.call(action, data || {})) || { ok: false, error: "No answer." };
    } catch (e) {
      return { ok: false, error: String(e && e.message ? e.message : e) };
    }
  }

  let updateTold = "";   // the update the user was told about

  function apply(res) {
    if (Array.isArray(res.commanders)) state.commanders = res.commanders;
    if (Array.isArray(res.programs)) state.programs = res.programs;
    if (Array.isArray(res.groups)) state.groups = res.groups;
    if (Array.isArray(res.checked)) state.checked = res.checked;
    if (Array.isArray(res.raven_cmdrs)) state.ravenCmdrs = res.raven_cmdrs;
    if (res.updated_to && res.updated_to !== updateTold) {
      updateTold = res.updated_to;
      toast(`Launcher updated to ${res.updated_to}. Restart EDLogistics to use it.`, "ok", 10000);
    }
    render();
  }

  async function run(action, data) {
    const res = await call(action, data);
    if (!res.ok) {
      toast(res.error || "Launcher error.", "error");
      return null;
    }
    apply(res);
    return res;
  }

  // The checked commanders in the order they stand in the list, each once - also one that is checked in several groups.
  function checkedCommanders() {
    return state.checked.map((id) => state.commanders.find((c) => c.id === id)).filter(Boolean);
  }

  // One entry. `selected` is its check mark here; `place` says where a commander stands inside a group.
  function rowHtml(list, entry, idx, selected, place) {
    const check = `<input type="checkbox"${selected ? " checked" : ""} />`;
    let cells;
    if (list === "commanders") {
      const user = entry.use_runas ? entry.windows_user : "(this Windows user)";
      const userTip = entry.email ? `data-tip="${esc("E-mail: " + entry.email)}" data-tip-whole="${esc(user)}"` : `data-tip="${esc(user)}" data-tip-cut`;
      const raven = entry.raven_cmdr ? `<span class="dispatch-badge star-primary" data-tip="${esc("Raven CMDR: " + entry.raven_cmdr)}">Raven</span>` : "";
      cells = `<strong class="launcher-name" data-tip="${esc(entry.name)}" data-tip-cut>${esc(entry.name)}</strong>`
        + `<span class="card-sub" ${userTip}>${esc(user)}</span>`
        + `<span class="card-sub launcher-profile" data-tip="${esc(entry.min_ed_profile)}" data-tip-cut>${esc(entry.min_ed_profile)}</span>`
        + `<span class="launcher-badges">${raven}</span>`;
    } else {
      cells = `<strong class="launcher-name" data-tip="${esc(entry.path)}">${esc(entry.name)}</strong>`
        + `<span class="card-sub" data-tip="${esc(entry.arguments)}" data-tip-cut>${esc(entry.arguments)}</span>`;
    }
    return `<div class="dispatch-carrier-card launcher-row ${selected ? "on" : "off"}" draggable="true" data-idx="${idx}"${place || ""}>${check}${cells}</div>`;
  }

  function groupHtml(name, count, group) {
    const counted = `<span class="card-sub launcher-group-count">${count} commander${count === 1 ? "" : "s"}</span>`;
    if (!group) {
      return `<div class="launcher-group"><span class="launcher-group-gap"></span><span class="dispatch-panel-title">${esc(name)}</span>${counted}</div>`;
    }
    const all = count > 0 && group.members.every((m) => m.selected);
    return `<div class="launcher-group" data-group="${group.index}">`
      + `<input type="checkbox"${all ? " checked" : ""}${count ? "" : " disabled"} data-tip="Check the commanders of this group and uncheck all others" />`
      + `<span class="dispatch-panel-title" data-tip="${esc(name)}" data-tip-cut>${esc(name)}</span>${counted}`
      + '<span class="launcher-row-buttons"><button type="button" class="btn btn-sm" data-act="group" data-tip="Edit group">&#9998;</button></span></div>';
  }

  // The commander list: without groups one entry after the other; with groups one section for each group - a commander
  // stands in every group it is in, with a check mark of its own there - and the commanders without a group last.
  function commandersHtml() {
    if (!state.groups.length) return state.commanders.map((entry, idx) => rowHtml("commanders", entry, idx, entry.selected)).join("");
    const indexOf = new Map(state.commanders.map((c, idx) => [c.id, idx]));
    const grouped = new Set();
    let html = "";
    state.groups.forEach((group, g) => {
      html += groupHtml(group.name, group.members.length, { index: g, members: group.members });
      group.members.forEach((member, pos) => {
        const idx = indexOf.get(member.id);
        if (idx == null) return;
        grouped.add(member.id);
        html += rowHtml("commanders", state.commanders[idx], idx, member.selected, ` data-group="${g}" data-pos="${pos}"`);
      });
    });
    const rest = state.commanders.map((entry, idx) => [entry, idx]).filter(([entry]) => !grouped.has(entry.id));
    if (rest.length) {
      html += groupHtml("No group", rest.length, null);
      html += rest.map(([entry, idx]) => rowHtml("commanders", entry, idx, entry.selected)).join("");
    }
    return html;
  }

  // Explanations on hover use the application's own floating tip, so they look like the rest of the application:
  // [data-tip] is the text; with [data-tip-cut] it shows only while the element's own text is cut short;
  // [data-tip-whole] is put in front of it while the element's own text is cut short.
  function hideTip() {
    clearTimeout(tipTimer);
    tipFor = null;
    if (typeof hideInFlightTip === "function") hideInFlightTip();
  }

  function wireTips() {
    const ours = "#tab-launcher, .launcher-modal";
    document.addEventListener("mouseover", (ev) => {
      const el = ev.target.closest ? ev.target.closest("[data-tip]") : null;
      if (!el || !el.closest(ours)) return;
      if (el === tipFor) return;
      hideTip();
      tipFor = el;
      if (typeof showInFlightTip !== "function") {
        el.title = el.dataset.tip;
        return;
      }
      const own = el.querySelector("span > span") || el;
      const cut = own.scrollWidth > own.clientWidth;
      if (el.hasAttribute("data-tip-cut") && !cut) return;
      tipTimer = setTimeout(() => {
        if (tipFor !== el || !el.isConnected) return;
        const text = el.dataset.tip;
        if (cut && el.dataset.tipWhole) el.dataset.tip = el.dataset.tipWhole + "\n" + text;
        showInFlightTip(el);
        el.dataset.tip = text;
      }, TIP_DELAY_MS);
    });
    document.addEventListener("mouseout", (ev) => {
      if (tipFor && !tipFor.contains(ev.relatedTarget)) hideTip();
    });
    document.addEventListener("mousedown", hideTip, true);
  }

  function render() {
    hideTip();
    closeMenu();
    for (const list of ["commanders", "programs"]) {
      const body = byId("launcher-" + list + "-body");
      if (!body) continue;
      if (!state[list].length) body.innerHTML = `<div class="empty">No ${list} yet. Click Add.</div>`;
      else if (list === "commanders") body.innerHTML = commandersHtml();
      else body.innerHTML = state[list].map((entry, idx) => rowHtml(list, entry, idx, entry.selected)).join("");
    }
    const cmdrs = state.checked.length;
    const progs = state.programs.filter((p) => p.selected).length;
    const count = byId("launcher-count");
    if (count) {
      count.textContent = `${cmdrs} commander${cmdrs === 1 ? "" : "s"} \u00d7 ${progs} program${progs === 1 ? "" : "s"}`;
    }
  }

  // An entry on screen: `idx` is its place in its list; inside a group, `group` is the group and `place` its place there.
  function rowOf(target) {
    const row = target && target.closest ? target.closest(".launcher-row") : null;
    if (!row) return null;
    const inGroup = row.dataset.group != null;
    return { row, idx: Number(row.dataset.idx), group: inGroup ? Number(row.dataset.group) : -1, place: Number(inGroup ? row.dataset.pos : row.dataset.idx) };
  }

  // ── The right-click menu ─────────────────────────────────────────────────
  // The application shows no menu of its own on a right-click. Ours offers what belongs to the place that was
  // clicked: a commander, a program, a group's heading, or the tab itself. An entry is edited and removed here:
  // it has no buttons of its own.

  let menu = null;

  function closeMenu() {
    if (!menu) return;
    menu.remove();
    menu = null;
  }

  // An item is { text, run, off } or null for a dividing line.
  function menuItems(target) {
    const importItem = { text: "Import from Elite Multibox Launcher", run: () => window.launcherImport() };
    const head = target.closest(".launcher-group[data-group]");
    if (head) return [{ text: "Edit group", run: () => window.launcherEditGroup(Number(head.dataset.group)) }, null, importItem];
    const hit = rowOf(target);
    if (!hit) return [importItem];
    if (hit.row.closest(".launcher-list").dataset.list === "programs") {
      return [{ text: "Edit", run: () => window.launcherEditProgram(hit.idx) }, { text: "Remove", run: () => removeEntry("programs", hit.idx) }, null, importItem];
    }
    const commander = state.commanders[hit.idx];
    return [
      { text: "Start only this commander", off: busy, run: () => launch(false, commander) },
      { text: "Open CMD as this commander", off: busy, run: () => launch(true, commander) },
      null,
      { text: "Edit", run: () => window.launcherEditCommander(hit.idx) },
      { text: "Remove", run: () => removeEntry("commanders", hit.idx) },
      null,
      importItem,
    ];
  }

  function openMenu(x, y, items) {
    closeMenu();
    hideTip();
    menu = document.createElement("div");
    menu.className = "launcher-menu";
    menu.setAttribute("role", "menu");
    for (const item of items) {
      if (!item) {
        const line = document.createElement("div");
        line.className = "launcher-menu-line";
        menu.appendChild(line);
        continue;
      }
      const button = document.createElement("button");
      button.type = "button";
      button.setAttribute("role", "menuitem");
      button.textContent = item.text;
      button.disabled = Boolean(item.off);
      button.addEventListener("click", () => { closeMenu(); item.run(); });
      menu.appendChild(button);
    }
    document.body.appendChild(menu);
    // At the pointer, moved in where it would leave the tab
    const box = menu.getBoundingClientRect();
    menu.style.left = Math.max(4, Math.min(x, window.innerWidth - box.width - 4)) + "px";
    menu.style.top = Math.max(4, Math.min(y, window.innerHeight - box.height - 4)) + "px";
  }

  function wireMenu() {
    document.addEventListener("contextmenu", (ev) => {
      if (!ev.target.closest) return;
      if (ev.target.closest(".launcher-menu")) { ev.preventDefault(); return; }
      if (!ev.target.closest("#tab-launcher")) { closeMenu(); return; }     // our windows have no menu
      ev.preventDefault();
      openMenu(ev.clientX, ev.clientY, menuItems(ev.target));
    });
    document.addEventListener("mousedown", (ev) => { if (menu && !menu.contains(ev.target)) closeMenu(); }, true);
    document.addEventListener("keydown", (ev) => {
      if (!menu || ev.key !== "Escape") return;
      ev.stopPropagation();
      closeMenu();
    }, true);
    document.addEventListener("scroll", closeMenu, true);
    window.addEventListener("resize", closeMenu);
    window.addEventListener("blur", closeMenu);
  }

  function clearDropMarks() {
    document.querySelectorAll("#tab-launcher .drop-before, #tab-launcher .drop-after").forEach((r) => r.classList.remove("drop-before", "drop-after"));
  }

  function wireList(list) {
    const body = byId("launcher-" + list + "-body");
    if (!body) return;

    body.addEventListener("click", (ev) => {
      const head = ev.target.closest ? ev.target.closest(".launcher-group[data-group]") : null;
      if (head) {
        const index = Number(head.dataset.group);
        if (ev.target.matches('input[type="checkbox"]')) run("select_group", { index, selected: ev.target.checked });
        else if (ev.target.closest('[data-act="group"]')) window.launcherEditGroup(index);
        return;
      }
      const hit = rowOf(ev.target);
      if (!hit) return;
      if (ev.target.matches('input[type="checkbox"]')) {
        if (hit.group >= 0) run("set_member", { group: hit.group, id: state.commanders[hit.idx].id, selected: ev.target.checked });
        else run("set_selected", { list, index: hit.idx, selected: ev.target.checked });
      }
    });

    body.addEventListener("dragstart", (ev) => {
      const hit = rowOf(ev.target);
      if (!hit) return;
      hideTip();
      drag = { list, group: hit.group, from: hit.place };
      hit.row.classList.add("dragging");
      ev.dataTransfer.effectAllowed = "move";
      ev.dataTransfer.setData("text/plain", String(hit.idx));
    });

    body.addEventListener("dragover", (ev) => {
      const hit = rowOf(ev.target);
      if (!drag || drag.list !== list || !hit || hit.group !== drag.group) return;  // entries are sorted inside their group
      ev.preventDefault();
      ev.dataTransfer.dropEffect = "move";
      const box = hit.row.getBoundingClientRect();
      const after = ev.clientY > box.top + box.height / 2;
      clearDropMarks();
      hit.row.classList.add(after ? "drop-after" : "drop-before");
      drag.over = hit.place;
      drag.after = after;
    });

    body.addEventListener("drop", (ev) => {
      if (!drag || drag.list !== list || drag.over == null) return;
      ev.preventDefault();
      let to = drag.over + (drag.after ? 1 : 0);
      if (drag.from < to) to -= 1;
      const from = drag.from;
      const group = drag.group;
      drag = null;
      clearDropMarks();
      if (to === from) return;
      if (group >= 0) run("move_member", { group, from, to });
      else run("move", { list, from, to });
    });

    body.addEventListener("dragend", () => {
      drag = null;
      clearDropMarks();
      document.querySelectorAll("#tab-launcher .dragging").forEach((r) => r.classList.remove("dragging"));
    });
  }

  function showRavenValue() {
    if (typeof syncThemedSelects === "function") syncThemedSelects("#launcher-cmdr-raven-pick");
  }

  function fillRavenSelect(current) {
    const select = byId("launcher-cmdr-raven");
    const names = state.ravenCmdrs.slice();
    if (current && !names.some((n) => n.toLowerCase() === current.toLowerCase())) names.push(current);
    const hasKeys = names.length > 0;
    byId("launcher-cmdr-raven-pick").style.display = hasKeys ? "" : "none";
    byId("launcher-cmdr-raven-none").style.display = hasKeys ? "none" : "";
    select.innerHTML = '<option value="">(none)</option>' + names.map((n) => `<option value="${esc(n)}">${esc(n)}</option>`).join("");
    const match = names.find((n) => n.toLowerCase() === String(current || "").toLowerCase());
    select.value = match || "";
    showRavenValue();
  }

  function matchRaven(name) {
    const wanted = String(name || "").trim().toLowerCase();
    return state.ravenCmdrs.find((n) => n.toLowerCase() === wanted) || "";
  }

  async function confirmBox(message, title) {
    if (typeof showAppConfirm !== "function") return window.confirm(message);
    confirmOpen = true;
    try {
      return await showAppConfirm(message, title);
    } finally {
      confirmOpen = false;
    }
  }

  // Opens the build-link window; answers the text, or null when it was cancelled.
  function askLink(value) {
    byId("launcher-link-input").value = value || "";
    openModal("launcher-link-modal", "launcher-link-input");
    return new Promise((resolve) => { linkDone = resolve; });
  }

  function closeLink(answer) {
    byId("launcher-link-modal").classList.remove("open");
    const done = linkDone;
    linkDone = null;
    if (done) done(answer);
  }

  window.launcherLinkCancel = function () { closeLink(null); };
  window.launcherLinkOk = function () { closeLink(byId("launcher-link-input").value); };

  function openModal(id, focusId) {
    byId(id).classList.add("open");
    const el = byId(focusId);
    if (el) { el.focus(); if (el.select) el.select(); }
  }

  window.launcherCloseModals = function () {
    if (typeof closeAllThemedSelects === "function") closeAllThemedSelects();
    byId("launcher-cmdr-modal").classList.remove("open");
    byId("launcher-prog-modal").classList.remove("open");
    byId("launcher-group-modal").classList.remove("open");
    byId("launcher-result-modal").classList.remove("open");
    closePassword(false);
    closeLink(null);
  };

  window.launcherSelectAll = function (list, selected) { run("select_all", { list, selected }); };

  async function removeEntry(list, idx) {
    const kind = list === "commanders" ? "commander" : "program";
    const entry = state[list][idx];
    const inGroups = list === "commanders" && state.groups.some((g) => g.members.some((m) => m.id === entry.id));
    if (!(await confirmBox(`Remove ${kind} '${entry.name}'?` + (inGroups ? "\nIt is removed from its groups as well." : ""), "Remove"))) return;
    run("remove", { list, index: idx });
  }

  window.launcherEditGroup = function (index) {
    groupIndex = index;
    const group = index >= 0 ? state.groups[index] : { name: "", members: [] };
    const inGroup = new Set(group.members.map((m) => m.id));
    byId("launcher-group-title").textContent = index >= 0 ? "Edit Group" : "Add Group";
    byId("launcher-group-name").value = group.name;
    byId("launcher-group-members").innerHTML = state.commanders.length
      ? state.commanders.map((c) => `<label class="launcher-checkline"><input type="checkbox" value="${esc(c.id)}"${inGroup.has(c.id) ? " checked" : ""} />`
          + `<span data-tip="${esc(c.name)}" data-tip-cut>${esc(c.name)}</span></label>`).join("")
      : '<span class="card-sub">No commanders yet.</span>';
    byId("launcher-group-delete").style.display = index >= 0 ? "" : "none";
    openModal("launcher-group-modal", "launcher-group-name");
  };

  window.launcherSaveGroup = async function () {
    const members = Array.from(byId("launcher-group-members").querySelectorAll("input:checked"), (box) => box.value);
    const res = await run("save_group", { index: groupIndex, name: byId("launcher-group-name").value, members });
    if (res) window.launcherCloseModals();
  };

  window.launcherDeleteGroup = async function () {
    const group = state.groups[groupIndex];
    if (!group) return;
    if (!(await confirmBox(`Delete group '${group.name}'?\nIts commanders stay.`, "Delete group"))) return;
    if (await run("remove_group", { index: groupIndex })) window.launcherCloseModals();
  };

  window.launcherEditCommander = function (idx) {
    editIndex = idx;
    const c = idx >= 0 ? state.commanders[idx] : { name: "", windows_user: "", min_ed_profile: "", use_runas: true, raven_cmdr: "", email: "" };
    ravenTouched = idx >= 0;
    byId("launcher-cmdr-title").textContent = idx >= 0 ? "Edit Commander" : "Add Commander";
    byId("launcher-cmdr-name").value = c.name;
    byId("launcher-cmdr-user").value = c.windows_user;
    byId("launcher-cmdr-profile").value = c.min_ed_profile;
    byId("launcher-cmdr-runas").checked = !!c.use_runas;
    byId("launcher-cmdr-email").value = c.email;
    fillRavenSelect(c.raven_cmdr);
    never = { user: "", value: null };
    byId("launcher-cmdr-never").checked = false;
    syncNever();
    const token = ++neverToken;
    if (idx >= 0 && c.use_runas && c.windows_user) {
      readNever(c.windows_user).then((value) => {
        if (token !== neverToken) return;
        never = { user: c.windows_user, value };
        byId("launcher-cmdr-never").checked = !!value;
      });
    }
    openModal("launcher-cmdr-modal", "launcher-cmdr-name");
  };

  function syncNever() {
    const on = byId("launcher-cmdr-runas").checked;
    byId("launcher-cmdr-never").disabled = !on;
    byId("launcher-cmdr-never-all").disabled = !on;
    byId("launcher-cmdr-never-line").classList.toggle("off", !on);
  }

  async function readNever(windowsUser) {
    const res = await call("password_state", { windows_user: windowsUser });
    return res.ok && typeof res.never_expires === "boolean" ? res.never_expires : null;
  }

  window.launcherNeverExpiresAll = async function () {
    const user = byId("launcher-cmdr-user").value.trim();
    const button = byId("launcher-cmdr-never-all");
    button.disabled = true;
    const res = await call("set_never_expires", { windows_user: user, all: true, never_expires: true });
    syncNever();
    if (!res.ok) {
      toast(res.error || "'Password never expires' could not be set.", "error", 8000);
      return;
    }
    neverToken++;
    never = { user, value: true };
    byId("launcher-cmdr-never").checked = true;
    toast("'Password never expires' is now set for: " + res.users.join(", "), "ok", 7000);
  };

  window.launcherSaveCommander = async function () {
    const entry = {
      name: byId("launcher-cmdr-name").value,
      windows_user: byId("launcher-cmdr-user").value,
      min_ed_profile: byId("launcher-cmdr-profile").value,
      use_runas: byId("launcher-cmdr-runas").checked,
      raven_cmdr: byId("launcher-cmdr-raven").value,
      email: byId("launcher-cmdr-email").value,
    };
    const wanted = byId("launcher-cmdr-never").checked;
    const res = await run("save_commander", { index: editIndex, entry });
    if (!res) return;
    window.launcherCloseModals();
    render();
    const user = entry.windows_user.trim();
    if (!entry.use_runas || !user) return;
    const known = never.user.toLowerCase() === user.toLowerCase() ? never.value : await readNever(user);
    if ((known === null && wanted) || (known !== null && wanted !== known)) {
      const set = await call("set_never_expires", { windows_user: user, never_expires: wanted });
      if (!set.ok) toast(set.error || "'Password never expires' could not be set.", "error", 8000);
    }
  };

  window.launcherEditProgram = function (idx) {
    editIndex = idx;
    const p = idx >= 0 ? state.programs[idx] : { name: "", path: "", arguments: "" };
    byId("launcher-prog-title").textContent = idx >= 0 ? "Edit Program" : "Add Program";
    byId("launcher-prog-name").value = p.name;
    byId("launcher-prog-path").value = p.path;
    byId("launcher-prog-args").value = p.arguments;
    openModal("launcher-prog-modal", "launcher-prog-name");
  };

  window.launcherSaveProgram = async function () {
    const entry = {
      name: byId("launcher-prog-name").value,
      path: byId("launcher-prog-path").value,
      arguments: byId("launcher-prog-args").value,
    };
    const res = await run("save_program", { index: editIndex, entry });
    if (!res) return;
    window.launcherCloseModals();
    render();
  };

  window.launcherBrowseProgram = async function () {
    const res = await call("browse_program");
    if (!res.ok) {
      toast(res.error || "The file dialog could not be opened.", "error");
      return;
    }
    if (res.path) byId("launcher-prog-path").value = res.path;
  };

  window.launcherImport = async function () {
    const res = await call("import_old_config");
    if (!res.ok) {
      toast(res.error || "The import failed.", "error");
      return;
    }
    if (res.cancelled) return;
    apply(res);
    const part = (added, skipped, word) => `${added} ${word}${added === 1 ? "" : "s"}` + (skipped ? ` (${skipped} already there)` : "");
    let msg = "Imported " + part(res.commanders_added, res.commanders_skipped, "commander") + " and " + part(res.programs_added, res.programs_skipped, "program") + ".";
    if (res.commanders_completed) msg += ` ${res.commanders_completed} commander${res.commanders_completed === 1 ? " that was" : "s that were"} already there got ${res.commanders_completed === 1 ? "its" : "their"} missing details.`;
    if (res.raven_keys_missing) msg += ` ${res.raven_keys_missing} Raven Colonial key${res.raven_keys_missing === 1 ? " was" : "s were"} not taken over: add ${res.raven_keys_missing === 1 ? "it" : "them"} in Setup.`;
    toast(msg, "ok", 7000);
  };

  function setBusy(on) {
    busy = on;
    byId("launcher-start-btn").disabled = on;
    byId("launcher-cmd-btn").disabled = on;
    byId("launcher-raven-btn").disabled = on;
  }

  // Shows the result window; a line is a text or [text, class].
  function showResult(title, lines) {
    byId("launcher-result-title").textContent = title;
    const box = byId("launcher-result-message");
    box.textContent = "";
    for (const line of lines) {
      const row = document.createElement("div");
      row.textContent = Array.isArray(line) ? line[0] : line;
      if (Array.isArray(line)) row.className = line[1];
      box.appendChild(row);
    }
    openModal("launcher-result-modal", "launcher-result-ok");
  }

  // Opens the change-password window; answers true once Windows has changed the password.
  function askPasswordChange(windowsUser) {
    passwordUser = windowsUser;
    byId("launcher-pw-info").textContent = `The password for Windows user '${windowsUser}' has expired. Enter the old password and choose a new one.`;
    for (const id of ["launcher-pw-old", "launcher-pw-new", "launcher-pw-confirm"]) byId(id).value = "";
    byId("launcher-pw-never").checked = false;
    byId("launcher-pw-ok").disabled = false;
    openModal("launcher-pw-modal", "launcher-pw-old");
    return new Promise((resolve) => { passwordDone = resolve; });
  }

  function closePassword(changed) {
    for (const id of ["launcher-pw-old", "launcher-pw-new", "launcher-pw-confirm"]) byId(id).value = "";
    byId("launcher-pw-modal").classList.remove("open");
    const done = passwordDone;
    passwordDone = null;
    if (done) done(changed);
  }

  window.launcherPasswordCancel = function () { closePassword(false); };

  window.launcherPasswordChange = async function () {
    const newPassword = byId("launcher-pw-new").value;
    if (!newPassword) {
      toast("Enter a new password.", "error");
      return;
    }
    if (newPassword !== byId("launcher-pw-confirm").value) {
      toast("The two new passwords do not match.", "error");
      return;
    }
    const button = byId("launcher-pw-ok");
    if (button.disabled) return;
    button.disabled = true;
    const res = await call("change_password", {
      windows_user: passwordUser,
      old_password: byId("launcher-pw-old").value,
      new_password: newPassword,
      never_expires: byId("launcher-pw-never").checked,
    });
    button.disabled = false;
    if (!res.ok) {
      toast(res.error || "The password could not be changed.", "error", 8000);
      return;
    }
    if (res.warning) toast(res.warning, "warn", 8000);
    closePassword(true);
  };

  // Offers to repair a saved password Windows refused; answers true when the start can be tried again.
  async function repair(commander, failure) {
    if (failure.kind === "wrong") {
      if (!(await confirmBox(failure.message + "\n\nEnter the new password now?", "Launcher"))) return false;
      await call("forget_password", { windows_user: commander.windows_user });
      return true;
    }
    if (failure.kind === "expired") return askPasswordChange(commander.windows_user);
    return false;
  }

  // Starts the checked programs (or a command prompt) for every checked commander, one commander after the other -
  // or, from the right-click menu, for that one commander whatever is ticked.
  async function launch(cmd, only) {
    if (busy) return;
    const commanders = only ? [only] : checkedCommanders();
    const programs = cmd ? [] : state.programs.filter((p) => p.selected);
    if (!commanders.length) {
      toast("Select at least one commander.", "warn");
      return;
    }
    if (!cmd && !programs.length) {
      toast("Select at least one program.", "warn");
      return;
    }
    const errors = [];
    setBusy(true);
    try {
      for (const commander of commanders) {
        let rest = programs;
        let ask = false;
        while (true) {
          const res = await call("launch", { commander, programs: rest, cmd, ask_password: ask });
          if (!res.ok) {
            errors.push(`${commander.name}: ${res.error || "The start failed."}`);
            break;
          }
          errors.push(...(res.errors || []));
          if (!res.failure) break;
          if (!ask && (await repair(commander, res.failure))) {
            ask = true;
            rest = rest.slice(res.failure.index);
            continue;
          }
          errors.push(res.failure.line);
          break;
        }
      }
    } finally {
      setBusy(false);
    }
    if (errors.length) showResult("Launcher", (cmd ? [] : ["Some programs could not be started:"]).concat(errors));
  }

  window.launcherStart = function () { return launch(false); };
  window.launcherOpenCmd = function () { return launch(true); };

  // Adds every checked commander to a Raven Colonial build, each with its own key from Setup.
  window.launcherAddToRaven = async function () {
    if (busy) return;
    const commanders = checkedCommanders();
    if (!commanders.length) {
      toast("Select at least one commander.", "warn");
      return;
    }
    setBusy(true);
    try {
      const current = await call("raven_default");
      const url = await askLink(current.ok ? current.url : "");
      if (url === null || !String(url).trim()) return;
      const res = await call("raven_add", { url, commanders });
      if (!res.ok) {
        toast(res.error || "The commanders could not be added.", "error", 8000);
        return;
      }
      const lines = [[res.build_name, "build"]];
      if (res.system_name) lines.push([res.system_name, "system"]);
      for (const [heading, cls, items] of [["Added:", "ok", res.added], ["Already in the build:", "muted", res.already],
                                           ["Skipped (no Raven CMDR):", "warn", res.skipped], ["Failed:", "danger", res.failed]]) {
        if (!items || !items.length) continue;
        lines.push([heading, "head " + cls]);
        for (const item of items) lines.push([item, "item"]);
      }
      showResult("Add to Raven Colonial", lines);
    } finally {
      setBusy(false);
    }
  };

  async function reloadFromApp() {
    const res = await call("get_state");
    if (!res.ok) return;
    apply(res);
    if (byId("launcher-cmdr-modal").classList.contains("open")) {
      const current = byId("launcher-cmdr-raven").value;
      fillRavenSelect(current || (ravenTouched ? "" : matchRaven(byId("launcher-cmdr-name").value)));
    }
  }

  function init() {
    wireList("commanders");
    wireList("programs");
    wireTips();
    wireMenu();

    byId("launcher-cmdr-name").addEventListener("input", (ev) => {
      if (ravenTouched) return;
      byId("launcher-cmdr-raven").value = matchRaven(ev.target.value);
      showRavenValue();
    });
    byId("launcher-cmdr-raven").addEventListener("change", () => { ravenTouched = true; });

    byId("launcher-result-modal").addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") window.launcherCloseModals();
    });
    byId("launcher-cmdr-runas").addEventListener("change", syncNever);
    byId("launcher-pw-modal").addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" && ev.target.tagName === "INPUT" && ev.target.type !== "checkbox") window.launcherPasswordChange();
    });
    byId("launcher-link-modal").addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" && ev.target.tagName === "INPUT") window.launcherLinkOk();
    });
    // Esc answers the question window and the windows a start is waiting for with "no", so the start can go on -
    // after the key press is through, so that it does not close the window that follows as well.
    document.addEventListener("keydown", (ev) => {
      if (ev.key !== "Escape" || !(confirmOpen || passwordDone || linkDone)) return;
      setTimeout(() => {
        if (confirmOpen && typeof _closeAppDialog === "function") _closeAppDialog(false);
        else if (passwordDone) closePassword(false);
        else if (linkDone) closeLink(null);
      }, 0);
    }, true);
    // Esc closes an open window of ours also while the keyboard is in none of its fields.
    document.addEventListener("keydown", (ev) => {
      if (ev.key !== "Escape" || !ev.target.closest || ev.target.closest(".modal-backdrop")) return;
      if (document.querySelector(".launcher-modal.open")) window.launcherCloseModals();
    });
    for (const [modalId, save] of [["launcher-cmdr-modal", () => window.launcherSaveCommander()], ["launcher-prog-modal", () => window.launcherSaveProgram()],
                                   ["launcher-group-modal", () => window.launcherSaveGroup()]]) {
      byId(modalId).addEventListener("keydown", (ev) => {
        if (ev.key === "Escape") {
          if (document.querySelector(".themed-select.open")) {
            ev.stopPropagation();
            if (typeof closeAllThemedSelects === "function") closeAllThemedSelects();
            return;
          }
          window.launcherCloseModals();
        }
        else if (ev.key === "Enter" && ev.target.tagName === "INPUT" && ev.target.type !== "checkbox") save();
      });
    }

    render();
    reloadFromApp();
    // The application sends its theme whenever the tab is opened: the moment to read the lists and the
    // Raven Colonial commanders again (they may have changed in Setup).
    window.addEventListener("message", (ev) => { if (ev.data && ev.data.edl === "theme") reloadFromApp(); });
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
"""


# ── The plugin ───────────────────────────────────────────────────────────────

class PluginHost:
    """What the launcher needs around it: its data file and the application's Raven Colonial commanders."""

    def __init__(self, context: Any):
        self._context = context
        self.lock = threading.RLock()
        self._file = os.path.join(context.data_dir, DATA_FILE)
        self.updated_to = ""   # set by the updater once a newer version is in place
        self.user_config: Dict[str, Any] = {}
        section = self._read_data()
        if isinstance(section, dict):
            self.user_config[CONFIG_KEY] = section

    def _read_data(self) -> Any:
        """The stored lists; on the very first start the ones a launcher build of EDLogistics left in its settings."""
        if os.path.isfile(self._file):
            try:
                with open(self._file, "r", encoding="utf-8-sig") as f:
                    return json.load(f)
            except (OSError, ValueError) as exc:
                logger.warning("The launcher's data could not be read (%s); a copy is kept as %s.bad", exc, DATA_FILE)
                with contextlib.suppress(OSError):
                    os.replace(self._file, self._file + ".bad")
                return None
        for folder in self._settings_folders():
            try:
                with open(os.path.join(folder, "user_config.json"), "r", encoding="utf-8-sig") as f:
                    section = json.load(f).get(CONFIG_KEY)
            except (OSError, ValueError, AttributeError):
                continue
            if isinstance(section, dict):
                logger.info("Launcher lists taken over from the settings in %s", folder)
                self._write_data(section)
                return section
        return None

    def _settings_folders(self) -> List[str]:
        """Where the application keeps user_config.json: beside its exe, or in the user's local application data."""
        folders = [os.path.dirname(os.path.dirname(os.path.abspath(self._context.plugin_dir)))]
        local = os.environ.get("LOCALAPPDATA")
        if local:
            folders.append(os.path.join(local, "EDLogistics"))
        return folders

    def _write_data(self, section: Any) -> None:
        os.makedirs(os.path.dirname(self._file), exist_ok=True)
        temp = self._file + ".tmp"
        with open(temp, "w", encoding="utf-8") as f:
            json.dump(section, f, indent=2, ensure_ascii=False)
        os.replace(temp, self._file)

    def _save_user_config(self) -> None:
        with self.lock:
            self._write_data(self.user_config.get(CONFIG_KEY) or {})

    def _get_rc_api_commanders(self) -> List[str]:
        """The names of the commanders that have a Raven Colonial key in Setup. The keys are not kept here."""
        rows = self._context.raven_commanders() or []
        return [_text(row.get("name")) for row in rows
                if isinstance(row, dict) and _text(row.get("name")) and _text(row.get("key"))]

    @property
    def _window(self) -> Any:
        """The application's window, for the open-file dialog."""
        try:
            import webview
            return webview.windows[0] if webview.windows else None
        except Exception:
            return None


# ── Updates ──────────────────────────────────────────────────────────────────

def version_numbers(text: Any) -> Tuple[int, ...]:
    """"v1.2.3" or "1.2.3" as numbers; empty if the text is not a version."""
    text = _text(text).lstrip("vV")
    if not re.fullmatch(r"\d+(\.\d+){1,3}", text):
        return ()
    return tuple(int(part) for part in text.split("."))


def is_newer(candidate: Any, current: Any) -> bool:
    new, old = version_numbers(candidate), version_numbers(current)
    if not new or not old:
        return False
    width = max(len(new), len(old))
    return new + (0,) * (width - len(new)) > old + (0,) * (width - len(old))


def http_get(url: str, accept: str) -> bytes:
    """Fetch an address; at most one byte more than an update may have, so a wrong file is not read to its end."""
    request = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": f"MultiboxLauncher/{PLUGIN_VERSION}"})
    with urllib.request.urlopen(request, timeout=UPDATE_TIMEOUT_S) as answer:
        return answer.read(UPDATE_MAX_BYTES + 1)


def update_file_problem(data: bytes, version: str) -> str:
    """Say why a downloaded file is not taken as this plugin in that version; empty if it is fine. Nothing of it is run."""
    if len(data) > UPDATE_MAX_BYTES:
        return "it is too big"
    try:
        text = data.decode("utf-8")
        compile(text, UPDATE_FILE, "exec")
    except (UnicodeDecodeError, SyntaxError, ValueError) as exc:
        return f"it is not a Python file ({exc})"
    found = UPDATE_VERSION_LINE.findall(text)
    if len(found) != 1 or version_numbers(found[0]) != version_numbers(version):
        return f"it does not say version {version}"
    if not all(re.search(rf"(?m)^def {hook}\(", text) for hook in ("plugin_start", "plugin_tab", "plugin_call")):
        return "it is not this plugin"
    return ""


class Updater:
    """Replaces the plugin's file with the one of a newer release of UPDATE_REPO. Runs once, in the background."""

    def __init__(self, plugin_file: str, on_updated: Callable[[str], None]):
        self._plugin_file = plugin_file
        self._on_updated = on_updated

    def start(self) -> None:
        threading.Thread(target=self.run, name="launcher-update", daemon=True).start()

    def run(self) -> None:
        try:
            self.check()
        except Exception as exc:   # no network, GitHub not reachable, a file that cannot be written: try again next start
            logger.info("The update check did not get through: %s", exc)

    def check(self) -> str:
        """Install a newer release if there is one; answer its version, or an empty string."""
        try:
            release = json.loads(http_get(f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest", "application/vnd.github+json"))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:    # nothing released yet
                return ""
            raise
        version = _text(release.get("tag_name") if isinstance(release, dict) else "").lstrip("vV")
        if not is_newer(version, PLUGIN_VERSION):
            return ""
        assets = release.get("assets") if isinstance(release.get("assets"), list) else []
        address = next((_text(a.get("browser_download_url")) for a in assets if isinstance(a, dict) and a.get("name") == UPDATE_FILE), "")
        if not address.startswith(f"https://github.com/{UPDATE_REPO}/releases/download/"):
            logger.warning("Release %s has no %s to update from; staying on %s", version, UPDATE_FILE, PLUGIN_VERSION)
            return ""
        data = http_get(address, "application/octet-stream")
        problem = update_file_problem(data, version)
        if problem:
            logger.warning("The file of release %s was not taken: %s; staying on %s", version, problem, PLUGIN_VERSION)
            return ""
        self._install(data)
        logger.info("Multibox Launcher updated from %s to %s; the new version is used after the next start of EDLogistics", PLUGIN_VERSION, version)
        self._on_updated(version)
        return version

    def _install(self, data: bytes) -> None:
        """Put the new file in place; the one that ran until now stays beside it as plugin.py.previous."""
        new = self._plugin_file + ".new"
        with open(new, "wb") as f:
            f.write(data)
        with open(self._plugin_file, "rb") as f:
            running = f.read()
        with open(self._plugin_file + ".previous", "wb") as f:
            f.write(running)
        os.replace(new, self._plugin_file)


_launcher: Optional[MultiboxLauncher] = None


def plugin_start(context: Any) -> None:
    global logger, _launcher
    logger = context.logger
    host = PluginHost(context)
    _launcher = MultiboxLauncher(
        host,
        raven_fetch_build=context.fetch_ravencolonial_build,
        raven_link_commander=context.link_ravencolonial_commander,
    )
    logger.info("Multibox Launcher %s started", PLUGIN_VERSION)
    Updater(os.path.join(context.plugin_dir, "plugin.py"), lambda version: setattr(host, "updated_to", version)).start()


def plugin_tab() -> Dict[str, str]:
    # The page shows the version of the code that is running: after an update, the new one from the next start on.
    return {"title": TAB_TITLE, "html": TAB_HTML.replace("%VERSION%", PLUGIN_VERSION), "css": TAB_CSS, "js": TAB_JS}


def plugin_call(action: str, data: Any) -> Dict[str, Any]:
    if _launcher is None:
        return {"ok": False, "error": "The launcher is not running."}
    return _launcher.call(action, data)


def plugin_stop() -> None:
    global _launcher
    _launcher = None
