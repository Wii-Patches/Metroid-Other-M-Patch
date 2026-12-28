"""Patch a whole disc image: extract with wit, patch sys/main.dol, rebuild.

The rebuilt image replaces the original in place, keeping its filename and
folder (USB loaders key off the `/wbfs/<Title> [ID6]/` layout); the untouched
original is kept next to it as `<name>.bak`.
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import features
import patcher
import preflight
from dol import Dol
from regions import REGIONS


# Windows can still hold a file in the temporary folder; failing to delete it must not fail the patch.
CLEANUP = {"ignore_cleanup_errors": True} if sys.version_info >= (3, 10) else {}


def find_wit():
    """A wit bundled with this app (PyInstaller build) wins over PATH.

    --add-binary'd files land next to sys._MEIPASS: a plain onedir build puts
    them in _internal/, and a windowed macOS .app puts them in
    Contents/Frameworks/ instead of Contents/MacOS/ alongside the binary.
    """
    name = "wit.exe" if os.name == "nt" else "wit"
    if getattr(sys, "frozen", False):
        for base in (getattr(sys, "_MEIPASS", None), os.path.dirname(sys.executable)):
            if base:
                bundled = os.path.join(base, name)
                if os.path.isfile(bundled):
                    return bundled
    return shutil.which("wit")


def find_file(root, name):
    for r, _, files in os.walk(root):
        if name in files:
            return os.path.join(r, name)
    return None


def read_disc_id(fst):
    boot = find_file(fst, "boot.bin")
    if not boot:
        return None
    with open(boot, "rb") as f:
        header = f.read(8)
    return header[0:6].decode("ascii", "replace"), header[7]


# The pad class in game.rel drops the pointer unless event flag 8 is set:
#   li r3,8 ; bl IsFlag ; cmpwi r3,0 ; bne +0xC ; li r0,0 ; stw r0,396(r31)
# The training simulation's "point at the screen and hold B" step leaves it clear, so the
# Classic Controller pointer did nothing there.  On a patched disc the bne becomes a b.
# (The Gecko list does the same at run time; see docs/TECHNICAL.md.)
GATE_RE = re.compile(
    rb"\x38\x60\x00\x08[\x48-\x4B]...\x2C\x03\x00\x00(\x40\x82|\x48\x00)\x00\x0C"
    rb"\x38\x00\x00\x00\x90\x1F\x01\x8C",
    re.S,
)


def patch_gate(fst, log):
    rel = find_file(fst, "game.rel")
    if not rel:
        log("  game.rel not found, leaving the training pointer check alone")
        return False
    data = bytearray(open(rel, "rb").read())
    hits = list(GATE_RE.finditer(data))
    if len(hits) != 1:
        log("  game.rel: pointer check not found, leaving it alone")
        return False
    at = hits[0].start() + 12
    if data[at : at + 2] == b"\x48\x00":
        log("  game.rel already patched")
        return False
    data[at : at + 2] = b"\x48\x00"
    open(rel, "wb").write(data)
    log("  patched game.rel (pointer in the training simulation)")
    return True


def run_patch(image_path, log, done, which=("cc", "gc")):
    """Patch `image_path` in place.  `which` names the features."""
    try:
        preflight.check_type(image_path)
        wit = find_wit()
        if wit is None:
            raise RuntimeError("wit (Wiimms ISO Tool) not found: not bundled with this build and not on PATH")
        which = features.expand(which)
        if not which:
            raise RuntimeError("nothing selected: tick at least one patch")
        fmt = "--iso" if image_path.lower().endswith(".iso") else "--wbfs"

        # next to the image: a disc is several GB, and the system temp volume is often small
        with tempfile.TemporaryDirectory(
            prefix=".otherm_patch_", dir=os.path.dirname(os.path.abspath(image_path)), **CLEANUP
        ) as tmp:
            tmp = os.path.realpath(tmp)  # no 8.3 short names for wit
            fst = os.path.join(tmp, "fst")
            preflight.check_space(image_path, tmp)
            log("extracting %s..." % os.path.basename(image_path))
            r = subprocess.run(
                [wit, "extract", image_path, "--dest", fst, "--psel", "data", "--overwrite", "-q"],
                capture_output=True,
                text=True,
            )
            if r.returncode:
                raise RuntimeError(
                    "extract failed:\n" + ((r.stderr or r.stdout).strip() or "wit exit code %d" % r.returncode)
                )

            got = read_disc_id(fst)
            if not got:
                raise RuntimeError("could not read sys/boot.bin from the extracted disc")
            disc_id, disc_ver = got
            if disc_id not in REGIONS or disc_ver not in REGIONS[disc_id]["versions"]:
                raise RuntimeError(
                    "%s v%d is not a Metroid: Other M release this patcher knows.\n\n"
                    "Supported: %s"
                    % (disc_id, disc_ver, ", ".join("%s (%s)" % (k, v["short"]) for k, v in REGIONS.items()))
                )
            region = disc_id
            log("disc: %s (%s)" % (region, REGIONS[region]["label"]))

            dol_path = find_file(fst, "main.dol")
            if not dol_path or os.path.basename(os.path.dirname(dol_path)) != "sys":
                raise RuntimeError("could not find sys/main.dol in the extracted disc")
            dol = Dol(dol_path)

            have = patcher.status(dol, region)
            todo = []
            for name in which:
                st = have.get(name)
                if st == "patched":
                    log("%s is already in this disc, skipping" % features.TITLES[name])
                elif st == "clean":
                    todo.append(name)
                else:
                    raise RuntimeError(
                        "the main.dol does not match the retail %s (%s) -- already modified "
                        "by something else, or not an unmodified dump. Not patching it."
                        % (REGIONS[region]["label"], features.TITLES[name])
                    )
            if todo:
                for t in patcher.patch(dol, region, todo):
                    log("  added %s" % t)
                dol.save(dol_path)
                log("  patched main.dol")
            # a disc patched by an earlier release only lacks this one
            gate = "cc" in which and patch_gate(fst, log)
            if not todo and not gate:
                raise RuntimeError("nothing left to add: the selected patches are already in this disc.")

            preflight.check_space(image_path, tmp, fst)
            staged = os.path.join(tmp, "patched.img")
            log("rebuilding...")
            cmd = [wit, "copy", fst, "--dest", staged, fmt, "--overwrite", "-q"]
            r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode:
                raise RuntimeError(
                    "rebuild failed:\n" + ((r.stderr or r.stdout).strip() or "wit exit code %d" % r.returncode)
                )

            # Only touch the user's file once the rebuild has actually succeeded.
            backup = image_path + ".bak"
            if os.path.exists(backup):
                log("  backup already exists, keeping it: %s" % os.path.basename(backup))
            else:
                shutil.copyfile(image_path, backup)
                log("  backed up original -> %s" % os.path.basename(backup))
            shutil.move(staged, image_path)
            log("done: patched in place, %s" % os.path.basename(image_path))
            done(True, image_path)
    except Exception as e:
        log("ERROR: %s" % e)
        done(False, str(e))
