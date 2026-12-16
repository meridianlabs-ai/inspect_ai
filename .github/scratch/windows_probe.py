"""Scratch probe: how a generated log directory file is rewritten on Windows. Not for merge."""

import getpass
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from inspect_ai.log._file import write_log_dir_file

if os.environ.get("PROBE_SIMULATE_WINDOWS"):
    del os.O_NOFOLLOW  # local simulation only

print("python", sys.version.split()[0], "| platform", sys.platform)
root = Path(tempfile.mkdtemp())
target = root / "logs.json"
write_log_dir_file(str(target), b"old")


def acl(path: Path) -> str:
    out = subprocess.run(["icacls", str(path)], capture_output=True, text=True).stdout
    return " | ".join(line.strip() for line in out.splitlines()[:-1] if line.strip())


def ident(path: Path) -> tuple[int, int]:
    st = os.stat(path)
    return (st.st_dev, st.st_ino)


def attempt(label: str, path: Path, data: bytes) -> None:
    try:
        write_log_dir_file(str(path), data)
        print(f"{label}: written")
    except OSError as ex:
        print(f"{label}: {type(ex).__name__}: {str(ex)[-90:]}")


print("== 1. a file with a DACL set by hand, across a rewrite")
user = os.environ.get("USERNAME") or getpass.getuser()
try:
    subprocess.run(
        ["icacls", str(target), "/inheritance:r", "/grant:r", f"{user}:F"],
        check=True,
        capture_output=True,
    )
    before_acl, before_id = acl(target), ident(target)
    write_log_dir_file(str(target), b"new")
    after_acl, after_id = acl(target), ident(target)
    print("before:", before_acl.replace(str(target), "<file>"))
    print("after :", after_acl.replace(str(target), "<file>"))
    print("DACL kept:", before_acl == after_acl, "| same file:", before_id == after_id)
except (OSError, subprocess.CalledProcessError) as ex:
    print("skipped:", type(ex).__name__, ex)

print("== 2. identity of an open file against the name")
fd = os.open(target, os.O_WRONLY | getattr(os, "O_BINARY", 0))
opened, entry = os.fstat(fd), os.lstat(target)
os.close(fd)
print(
    "fstat", (opened.st_dev, opened.st_ino),
    "lstat", (entry.st_dev, entry.st_ino),
    "samestat:", os.path.samestat(opened, entry),
)

print("== 3. rewrite while another handle has the file open for reading")
with open(target, "rb"):
    start = time.time()
    attempt("held open", target, b"while open")
    print("took %.2fs, content %r" % (time.time() - start, target.read_bytes()))

print("== 4. links at the name")
referent = root / "outside.txt"
referent.write_text("original")
link = root / "link.json"
try:
    os.symlink(referent, link)
except OSError as ex:
    print("cannot make a symbolic link here:", ex)
    sys.exit(0)
attempt("link to a file", link, b"x")
print("referent:", referent.read_text(), "| still a link:", link.is_symlink())
dangling = root / "dangling.json"
os.symlink(root / "nowhere", dangling)
attempt("dangling link", dangling, b"x")
print("created through the dangling link:", (root / "nowhere").exists())
adir = root / "adir"
adir.mkdir()
dirlink = root / "dirlink.json"
os.symlink(adir, dirlink, target_is_directory=True)
attempt("directory link", dirlink, b"x")
if sys.platform == "win32":
    junction = root / "junction.json"
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(adir)], capture_output=True
    )
    attempt("junction", junction, b"x")
print("directory contents:", sorted(p.name for p in adir.iterdir()))

print("== 5. a link flipped in and out at the name while it is written")
name = root / "race.json"
victim = root / "victim.txt"
victim.write_text("original")
stop = threading.Event()
flips = 0


def flip() -> None:
    global flips
    while not stop.is_set():
        try:
            if name.is_symlink():
                name.unlink()
                name.write_bytes(b"decoy")
            else:
                name.unlink(missing_ok=True)
                os.symlink(victim, name)
            flips += 1
        except OSError:
            pass


thread = threading.Thread(target=flip)
thread.start()
outcomes: dict[str, int] = {}
reached = False
deadline = time.time() + float(os.environ.get("PROBE_SECONDS", "20"))
while time.time() < deadline and not reached:
    try:
        write_log_dir_file(str(name), b"WRITTEN-THROUGH-THE-LINK")
        kind = "written"
    except OSError as ex:
        text = str(ex)
        kind = type(ex).__name__ + (
            ":link" if "symbolic link" in text else ":replaced" if "replaced" in text else ""
        )
    outcomes[kind] = outcomes.get(kind, 0) + 1
    try:
        reached = victim.read_text() != "original"
    except OSError:
        pass
stop.set()
thread.join()
print("flips:", flips, "| writes:", sum(outcomes.values()), "|", outcomes)
print("LINKED FILE WRITTEN" if reached else "linked file never written", "|", victim.read_text()[:40])
