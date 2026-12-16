"""Scratch probe: what can a standard Windows user plant at a file name?

Creates a local user that is a member of Users only, then tries, as that user,
to make each kind of link in a directory the user can write to. Afterwards the
administrator writes to each name with a plain open, which is how ``main``
writes the generated log directory files, and reports where the data went.
Not for merge.
"""

import _winapi
import ctypes
import os
import platform
import secrets
import shutil
import string
import subprocess
import sys
import winreg
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path

USER = "inspectprobe"
DEV_KEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\AppModelUnlock"
DEV_VALUE = "AllowDevelopmentWithoutDevLicense"

advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
advapi32.LogonUserW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    wintypes.DWORD,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.HANDLE),
]
advapi32.LogonUserW.restype = wintypes.BOOL
advapi32.ImpersonateLoggedOnUser.argtypes = [wintypes.HANDLE]
advapi32.ImpersonateLoggedOnUser.restype = wintypes.BOOL
advapi32.RevertToSelf.argtypes = []
advapi32.RevertToSelf.restype = wintypes.BOOL
advapi32.GetUserNameW.argtypes = [wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
advapi32.GetUserNameW.restype = wintypes.BOOL


def run(*args: str) -> str:
    done = subprocess.run(args, capture_output=True, text=True)
    return (done.stdout + done.stderr).strip()


def user_name() -> str:
    size = wintypes.DWORD(256)
    buffer = ctypes.create_unicode_buffer(size.value)
    if not advapi32.GetUserNameW(buffer, ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    return buffer.value


def dev_mode() -> int | None:
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, DEV_KEY) as key:
            return int(winreg.QueryValueEx(key, DEV_VALUE)[0])
    except FileNotFoundError:
        return None


def set_dev_mode(value: int | None) -> None:
    with winreg.CreateKeyEx(
        winreg.HKEY_LOCAL_MACHINE, DEV_KEY, 0, winreg.KEY_SET_VALUE
    ) as key:
        if value is None:
            try:
                winreg.DeleteValue(key, DEV_VALUE)
            except FileNotFoundError:
                pass
        else:
            winreg.SetValueEx(key, DEV_VALUE, 0, winreg.REG_DWORD, value)


def logon(password: str) -> wintypes.HANDLE:
    # interactive, then network, then batch
    for logon_type in (2, 3, 4):
        token = wintypes.HANDLE()
        if advapi32.LogonUserW(
            USER, ".", password, logon_type, 0, ctypes.byref(token)
        ):
            print(f"logged on as {USER} with logon type {logon_type}")
            return token
        print(f"logon type {logon_type} failed: {ctypes.WinError(ctypes.get_last_error())}")
    raise SystemExit("could not log on as the standard user")


def attempt(make: Callable[[], object]) -> str:
    try:
        make()
    except OSError as ex:
        return f"REFUSED ({type(ex).__name__}, winerror {ex.winerror}: {ex.strerror})"
    return "CREATED"


def plant(token: wintypes.HANDLE, shared: Path, private: Path, tag: str) -> dict[str, str]:
    """As the standard user, try to make each kind of entry in ``shared/tag``."""
    victim = private / "victim.txt"
    where = shared / tag
    results: dict[str, str] = {}
    if not advapi32.ImpersonateLoggedOnUser(token):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        results["acting as"] = user_name()
        os.mkdir(where)
        own = where / "own.txt"
        results["plain file"] = attempt(lambda: own.write_text("own"))
        results["can read the private file"] = attempt(victim.read_text)
        results["can write the private file"] = attempt(lambda: open(victim, "ab").close())
        results["file symlink"] = attempt(lambda: os.symlink(victim, where / "symlink.json"))
        results["directory symlink"] = attempt(
            lambda: os.symlink(private, where / "dirlink.json", target_is_directory=True)
        )
        results["junction"] = attempt(
            lambda: _winapi.CreateJunction(str(private), str(where / "junction.json"))
        )
        results["hard link to own file"] = attempt(
            lambda: os.link(own, where / "hardlink-own.json")
        )
        results["hard link to the private file"] = attempt(
            lambda: os.link(victim, where / "hardlink-private.json")
        )
    finally:
        if not advapi32.RevertToSelf():
            raise ctypes.WinError(ctypes.get_last_error())
    return results


def plain_writes(shared: Path, private: Path, tag: str) -> dict[str, str]:
    """As the administrator, write each planted name with a plain open."""
    victim = private / "victim.txt"
    results: dict[str, str] = {}
    for name in sorted(os.listdir(shared / tag)):
        if not name.endswith(".json"):
            continue
        victim.write_text("private")
        try:
            with open(shared / tag / name, "wb") as f:
                f.write(b"inspect")
        except OSError as ex:
            results[name] = f"write failed ({type(ex).__name__})"
            continue
        through = victim.read_text() != "private"
        results[name] = "WRITTEN THROUGH to the private file" if through else "private file untouched"
    return results


def main() -> None:
    print(platform.platform(), "| Python", sys.version.split()[0])
    print("runner account:", user_name())
    print(run("whoami", "/groups").count("S-1-5-32-544") and "runner is in Administrators")
    for line in run("whoami", "/priv").splitlines():
        if "SymbolicLink" in line:
            print("runner privilege:", line.strip())

    rights = Path(os.environ.get("RUNNER_TEMP", ".")) / "rights.inf"
    run("secedit", "/export", "/areas", "USER_RIGHTS", "/cfg", str(rights))
    for line in rights.read_text(encoding="utf-16", errors="replace").splitlines():
        if "SeCreateSymbolicLinkPrivilege" in line:
            print("policy (S-1-5-32-544 is Administrators):", line.strip())
    print("symlink evaluation:", run("fsutil", "behavior", "query", "SymlinkEvaluation"))

    found = dev_mode()
    print(f"Developer Mode registry value as found: {found}")

    alphabet = string.ascii_letters + string.digits
    # net user asks for confirmation of a password longer than 14 characters
    password = "Aa1!" + "".join(secrets.choice(alphabet) for _ in range(10))
    print(run("net", "user", USER, password, "/add"))
    for line in run("net", "user", USER).splitlines():
        if "Group Memberships" in line:
            print(line.strip())

    root = Path(f"C:\\inspect_probe_{secrets.token_hex(4)}")
    shared, private = root / "shared", root / "private"
    os.makedirs(shared)
    os.makedirs(private)
    (private / "victim.txt").write_text("private")
    # the standard user may write anything in shared, and only read private
    print(run("icacls", str(shared), "/grant", f"{USER}:(OI)(CI)F"))
    print(
        run(
            "icacls",
            str(private),
            "/inheritance:r",
            "/grant",
            "*S-1-5-32-544:(OI)(CI)F",
            "/grant",
            "*S-1-5-18:(OI)(CI)F",
            "/grant",
            f"{USER}:(OI)(CI)RX",
        )
    )

    token = logon(password)
    try:
        for tag, value in (("as-found", found), ("dev-mode-off", 0), ("dev-mode-on", 1)):
            set_dev_mode(value)
            print(f"\n=== {tag} (Developer Mode registry value {dev_mode()}) ===")
            for what, outcome in plant(token, shared, private, tag).items():
                print(f"  standard user, {what}: {outcome}")
            for name, outcome in plain_writes(shared, private, tag).items():
                print(f"  plain write by the administrator to {name}: {outcome}")
    finally:
        set_dev_mode(found)
        print(run("net", "user", USER, "/delete"))
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
