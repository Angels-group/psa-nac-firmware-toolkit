#!/usr/bin/env python3
"""All-in-one toolkit for PSA/Continental NAC (OVIP) firmware archives.

Drop this script next to a firmware .tar (e.g.
"PSA_ovip-int-firmware-version_21-08-87-32_NAC-r1_NAC_EUR_WAVE2.tar") and its
matching .key file (e.g. "21.08.87-32-r1.key"), then run it with no
arguments:

    python3 psa_firmware_toolkit.py

It will:
  1. find the firmware .tar and the .key next to the script (or ask you to
     pick, if more than one pair is found),
  2. show a menu of what to run,
  3. untar -> decrypt (S/MIME) -> merge split parts,
  4. extract every container found inside (.tar.gz, .ipk, .fsn UBIFS images)
     into plain files/folders under unpacked_extracted/,
  5. generate a single self-contained firmware_map.html next to the script,
  6. print a progress bar for every long-running step.

Everything runs locally, read-only on the source .tar; all output goes into
new "unpacked/" and "unpacked_extracted/" folders plus the html report.

Requires on macOS: system `openssl`, `tar`, `bsdtar` (all preinstalled), and
the pure-Python package `ubi_reader` (the script offers to `pip install` it
for you if missing). No other third-party dependency.
"""
from __future__ import annotations

import argparse
import fnmatch
import html
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
from dataclasses import dataclass, field
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent

# --------------------------------------------------------------------------
# Small UI helpers
# --------------------------------------------------------------------------
class Progress:
    """Minimal single-line progress bar, no deps.

    Falls back to periodic plain-line updates when stdout is not a TTY
    (e.g. redirected to a file or captured by a non-interactive wrapper),
    so logs stay readable either way.
    """

    def __init__(self, total: int, label: str, width: int = 36):
        self.total = max(total, 1)
        self.label = label
        self.width = width
        self.count = 0
        self._last_len = 0
        self._start = time.time()
        self._is_tty = sys.stdout.isatty()
        self._last_pct_printed = -1

    def update(self, count: int | None = None, suffix: str = "") -> None:
        if count is None:
            self.count += 1
        else:
            self.count = count
        frac = min(self.count / self.total, 1.0)
        pct = frac * 100
        elapsed = time.time() - self._start

        if self._is_tty:
            filled = int(self.width * frac)
            bar = "#" * filled + "-" * (self.width - filled)
            line = f"\r{self.label} [{bar}] {pct:5.1f}%  {self.count}/{self.total}  {elapsed:5.1f}s  {suffix}"
            pad = max(self._last_len - len(line), 0)
            sys.stdout.write(line + " " * pad)
            sys.stdout.flush()
            self._last_len = len(line)
        else:
            # Non-interactive output: print at most every 5% to avoid log spam.
            bucket = int(pct // 5)
            if bucket != self._last_pct_printed or self.count == self.total:
                self._last_pct_printed = bucket
                print(f"{self.label}: {pct:5.1f}%  {self.count}/{self.total}  {elapsed:5.1f}s  {suffix}")

    def finish(self, suffix: str = "done") -> None:
        self.update(self.total, suffix=suffix)
        if self._is_tty:
            sys.stdout.write("\n")
            sys.stdout.flush()


def section(title: str) -> None:
    print()
    print(f"== {title} ==")


def ask_choice(prompt: str, options: list[str]) -> int:
    print(prompt)
    for i, opt in enumerate(options, 1):
        print(f"  {i}) {opt}")
    while True:
        raw = input(f"Choice [1-{len(options)}]: ").strip()
        if raw.isdigit() and 1 <= int(raw) <= len(options):
            return int(raw) - 1
        print("Invalid choice, try again.")


def ask_yes_no(prompt: str, default: bool = True) -> bool:
    suffix = "[Y/n]" if default else "[y/N]"
    raw = input(f"{prompt} {suffix}: ").strip().lower()
    if not raw:
        return default
    return raw in ("y", "yes")


# --------------------------------------------------------------------------
# Discovery: firmware .tar + matching .key next to this script
# --------------------------------------------------------------------------
FIRMWARE_GLOB = "PSA_ovip-int-firmware*.tar"


def find_firmware_candidates(directory: Path) -> list[Path]:
    return sorted(directory.glob(FIRMWARE_GLOB))


def find_key_candidates(directory: Path) -> list[Path]:
    return sorted(directory.glob("*.key"))


def guess_key_for_firmware(firmware: Path, keys: list[Path]) -> Path | None:
    """Try to match a .key file to a firmware .tar by shared version digits."""
    if len(keys) == 1:
        return keys[0]
    digits = re.findall(r"\d+", firmware.stem)
    best, best_score = None, -1
    for k in keys:
        kdigits = re.findall(r"\d+", k.stem)
        score = len(set(digits) & set(kdigits))
        if score > best_score:
            best, best_score = k, score
    return best


def select_firmware_and_key(directory: Path) -> tuple[Path, Path]:
    firmwares = find_firmware_candidates(directory)
    keys = find_key_candidates(directory)

    if not firmwares:
        raise SystemExit(
            f"No firmware .tar found in {directory} matching '{FIRMWARE_GLOB}'.\n"
            "Place the PSA_ovip-int-firmware-version_...tar file next to this script."
        )
    if not keys:
        raise SystemExit(f"No .key file found in {directory}.")

    if len(firmwares) == 1:
        firmware = firmwares[0]
    else:
        idx = ask_choice("Multiple firmware archives found, pick one:", [f.name for f in firmwares])
        firmware = firmwares[idx]

    if len(keys) == 1:
        key = keys[0]
    else:
        guessed = guess_key_for_firmware(firmware, keys)
        names = [f.name for f in keys]
        hint = f" (best guess: {guessed.name})" if guessed else ""
        idx = ask_choice(f"Multiple .key files found, pick the one matching {firmware.name}{hint}:", names)
        key = keys[idx]

    return firmware, key


# --------------------------------------------------------------------------
# Step 1: untar
# --------------------------------------------------------------------------
def step_untar(firmware_tar: Path, dest: Path) -> None:
    section(f"Extracting {firmware_tar.name} -> {dest.name}/")
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(firmware_tar, "r") as tf:
        members = tf.getmembers()
        prog = Progress(len(members), "untar")
        for i, member in enumerate(members, 1):
            tf.extract(member, path=dest, filter="tar")
            if i % 25 == 0 or i == len(members):
                prog.update(i)
        prog.finish()


# --------------------------------------------------------------------------
# Step 2: decrypt S/MIME files + merge split parts (port of decrypt_SWL.sh)
# --------------------------------------------------------------------------
SPLIT_PART_RE = re.compile(r"^(?P<base>.+)0(?P<idx>[1-9])$")


def is_smime_wrapped(path: Path) -> bool:
    """Mirrors the original decrypt_SWL.sh check: `head -2 file | grep "smime."`.

    Only the first two lines are inspected on purpose — S/MIME *signed*
    (not encrypted) files such as MediaVersion.ini also contain the string
    "smime.p7s" further down and must NOT be treated as encrypted, or
    `openssl smime -decrypt` fails with "wrong content type".
    """
    try:
        with open(path, "rb") as f:
            head = f.readline() + f.readline()
    except OSError:
        return False
    return b"smime." in head


def decrypt_file(path: Path, key: Path) -> tuple[bool, str]:
    """Decrypt one S/MIME file in place. Returns (changed, message)."""
    if not is_smime_wrapped(path):
        return False, "already decrypted"
    backup = path.with_suffix(path.suffix + ".bak")
    shutil.copyfile(path, backup)
    try:
        result = subprocess.run(
            ["openssl", "smime", "-decrypt", "-in", str(backup), "-inkey", str(key)],
            stdout=open(path, "wb"),
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError:
        backup.unlink(missing_ok=True)
        raise SystemExit("openssl not found. Install Xcode command line tools: xcode-select --install")

    if result.returncode == 0 and path.exists():
        backup.unlink(missing_ok=True)
        return True, "decrypted"
    else:
        shutil.move(str(backup), str(path))
        err = result.stderr.decode(errors="replace").strip()
        raise RuntimeError(f"Decryption failed for {path} (key likely invalid): {err}")


def step_decrypt_and_merge(swl_dir: Path, key: Path) -> None:
    section(f"Decrypting SWL files with {key.name}")
    files = [p for p in swl_dir.rglob("*") if p.is_file()]
    prog = Progress(len(files), "decrypt")
    decrypted = 0
    errors: list[str] = []
    for i, f in enumerate(files, 1):
        try:
            changed, _msg = decrypt_file(f, key)
            if changed:
                decrypted += 1
        except RuntimeError as e:
            errors.append(str(e))
        prog.update(i, suffix=f"{decrypted} decrypted")
    prog.finish(f"{decrypted} files decrypted")
    if errors:
        print(f"\n{len(errors)} file(s) failed to decrypt (key may not cover these, or they are signed-only):")
        for e in errors[:20]:
            print(f"  - {e}")
        if len(errors) > 20:
            print(f"  ... and {len(errors) - 20} more")

    section("Merging split parts (*.01, *.02, ... -> base file)")
    # Re-scan since decryption may have changed nothing structurally.
    files = sorted(p for p in swl_dir.rglob("*") if p.is_file())
    candidates = [p for p in files if (p.parent / (p.name + "01")).exists()]
    prog = Progress(max(len(candidates), 1), "merge")
    merged = 0
    for i, base in enumerate(candidates, 1):
        parts_found = []
        for n in range(1, 10):
            part = base.parent / f"{base.name}0{n}"
            if part.exists():
                parts_found.append(part)
            else:
                break
        if parts_found:
            with open(base, "ab") as out:
                for part in parts_found:
                    out.write(part.read_bytes())
                    part.unlink()
            merged += 1
        prog.update(i, suffix=f"{merged} merged")
    prog.finish(f"{merged} files merged")


# --------------------------------------------------------------------------
# Step 3: extract containers (.tar.gz, .ipk, .fsn UBIFS) into plain files
# --------------------------------------------------------------------------
def ensure_ubireader() -> None:
    try:
        import ubireader  # noqa: F401
        return
    except ImportError:
        pass
    print("Python package 'ubi_reader' is required to unpack UBIFS (.fsn) images.")
    if ask_yes_no("Install it now via 'pip3 install --user ubi_reader'?", default=True):
        cmd = [sys.executable, "-m", "pip", "install", "--user", "--break-system-packages", "ubi_reader"]
        subprocess.run(cmd, check=True)
    else:
        raise SystemExit("Cannot continue without ubi_reader. Install it manually and re-run.")


def extract_tar_gz(src: Path, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(src, "r:gz") as tf:
            # "tar" filter (not the stricter "data"): these archives are the
            # vendor's own firmware resource bundles and legitimately contain
            # same-archive hardlinks with relative paths that the "data"
            # filter mis-flags as absolute-path links.
            tf.extractall(out_dir, filter="tar")
    except tarfile.ReadError:
        # not a tar, just a plain gzip file
        import gzip
        target = out_dir / src.stem  # strip .gz
        with gzip.open(src, "rb") as fin, open(target, "wb") as fout:
            shutil.copyfileobj(fin, fout)


def extract_ipk(src: Path, out_dir: Path) -> None:
    (out_dir / "control").mkdir(parents=True, exist_ok=True)
    (out_dir / "data").mkdir(parents=True, exist_ok=True)
    subprocess.run(["bsdtar", "xf", str(src)], cwd=out_dir, check=True,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    control_tgz = out_dir / "control.tar.gz"
    data_tgz = out_dir / "data.tar.gz"
    if control_tgz.exists():
        with tarfile.open(control_tgz, "r:gz") as tf:
            tf.extractall(out_dir / "control", filter="tar")
    if data_tgz.exists():
        with tarfile.open(data_tgz, "r:gz") as tf:
            tf.extractall(out_dir / "data", filter="tar")


def extract_ubifs(src: Path, out_dir: Path) -> None:
    if out_dir.exists():
        shutil.rmtree(out_dir, onerror=lambda f, p, e: (os.chmod(p, 0o700), f(p)))
    # No -k (keep-permissions): we want plain, user-readable/removable files,
    # not a faithful root-owned device filesystem. This also avoids leaving
    # behind files the current user cannot delete without sudo.
    cmd = [sys.executable, "-m", "ubireader.scripts.ubireader_extract_files",
           "-o", str(out_dir), str(src)]
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if result.returncode != 0 or not out_dir.exists():
        raise RuntimeError(
            f"ubireader failed on {src.name}:\n{result.stdout.decode(errors='replace')[-2000:]}"
        )


PLAIN_COPY_SUFFIXES = {".ini", ".inst", ".crt", ".crl", ".xml", ".frg"}


def step_extract_containers(swl_dir: Path, extracted_root: Path) -> None:
    section(f"Extracting containers (.tar.gz / .ipk / .fsn) -> {extracted_root.name}/")
    ensure_ubireader()

    all_files = [p for p in swl_dir.rglob("*") if p.is_file()]

    # Mirror directory tree first.
    for d in [p for p in swl_dir.rglob("*") if p.is_dir()]:
        rel = d.relative_to(swl_dir)
        (extracted_root / rel).mkdir(parents=True, exist_ok=True)
    extracted_root.mkdir(parents=True, exist_ok=True)

    prog = Progress(len(all_files), "extract")
    counts = {"copied": 0, "tar.gz": 0, "ipk": 0, "ubifs": 0, "skipped": 0}
    errors: list[str] = []

    for i, f in enumerate(all_files, 1):
        rel = f.relative_to(swl_dir)
        suffix = f.suffix.lower()
        dest = extracted_root / rel
        try:
            if suffix in PLAIN_COPY_SUFFIXES:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, dest)
                counts["copied"] += 1
            elif suffix == ".gz":
                out_dir = dest.parent / f"{f.name}_extracted"
                extract_tar_gz(f, out_dir)
                counts["tar.gz"] += 1
            elif suffix == ".ipk":
                out_dir = dest.parent / f"{f.name}_extracted"
                extract_ipk(f, out_dir)
                counts["ipk"] += 1
            elif suffix == ".fsn":
                out_dir = dest.parent / f"{f.name}_extracted"
                extract_ubifs(f, out_dir)
                counts["ubifs"] += 1
            else:
                counts["skipped"] += 1
        except Exception as e:  # noqa: BLE001 - we want to keep going and report at the end
            errors.append(f"{rel}: {e}")
        prog.update(i, suffix=f"copied={counts['copied']} tar.gz={counts['tar.gz']} "
                              f"ipk={counts['ipk']} ubifs={counts['ubifs']}")
    prog.finish()

    print(f"Summary: {counts}")
    if errors:
        print(f"\n{len(errors)} error(s) during extraction:")
        for e in errors[:20]:
            print(f"  - {e}")
        if len(errors) > 20:
            print(f"  ... and {len(errors) - 20} more")


# ==========================================================================
# HTML report generation (domain classification + renderer)
# ==========================================================================
DOMAINS: dict[str, dict] = {
    "carplay": {"label": "CarPlay", "color": "#1b9e77", "icon": "\U0001F697"},
    "androidauto": {"label": "Android Auto", "color": "#2ca02c", "icon": "\U0001F916"},
    "mirrorlink": {"label": "MirrorLink / Projection", "color": "#66a61e", "icon": "\U0001F4F1"},
    "navigation": {"label": "Navigation / Maps", "color": "#1f78b4", "icon": "\U0001F5FA\uFE0F"},
    "audio_radio": {"label": "Audio / Radio / Media", "color": "#e6550d", "icon": "\U0001F3B5"},
    "speech": {"label": "Speech / Voice recognition", "color": "#ff7f00", "icon": "\U0001F399\uFE0F"},
    "telephony_bt": {"label": "Telephony / Bluetooth / Contacts", "color": "#6a3d9a", "icon": "\U0001F4DE"},
    "connectivity": {"label": "Connectivity (Wi-Fi, USB, ConnMan, Telematics)", "color": "#8856a7", "icon": "\U0001F4F6"},
    "vehicle": {"label": "Vehicle (Climate, Drive, Diagnosis, PAS)", "color": "#a6611a", "icon": "\U0001F697"},
    "ui_theme": {"label": "UI themes / Branding (universes)", "color": "#c51b7d", "icon": "\U0001F3A8"},
    "ui_framework": {"label": "UI Framework / HMI core", "color": "#d6604d", "icon": "\U0001F5BC\uFE0F"},
    "webbrowser": {"label": "Web Browser / Portal", "color": "#4393c3", "icon": "\U0001F310"},
    "settings": {"label": "Settings", "color": "#737373", "icon": "\u2699\uFE0F"},
    "security": {"label": "Security / Certificates / Signing", "color": "#b2182b", "icon": "\U0001F510"},
    "diagnostics": {"label": "Diagnostics / Logging / DLT", "color": "#969696", "icon": "\U0001FA7A"},
    "bootloader_subecu": {"label": "Bootloader / Sub-ECU firmware (.FRG)", "color": "#bf812d", "icon": "\U0001F527"},
    "packaging": {"label": "Package management (opkg/.ipk)", "color": "#542788", "icon": "\U0001F4E6"},
    "system_base": {"label": "System base (init, busybox, libc, kernel)", "color": "#555555", "icon": "\U0001F427"},
    "appfwk_other": {"label": "App Framework (other services)", "color": "#998ec3", "icon": "\U0001F9F0"},
    "metadata": {"label": "SWL metadata (hash/version/firmware lists)", "color": "#41ab5d", "icon": "\U0001F4CB"},
    "other": {"label": "Other / Unclassified", "color": "#bbbbbb", "icon": "\U0001F4C1"},
}

RULES: list[tuple[str, str]] = [
    (r"(^|/)(hashlist|firmwarelist|mediaversion)\.ini$", "metadata"),
    (r"carplay", "carplay"),
    (r"androidauto|/aauto/|aautohmi|android/androidautoapp|libandroidauto", "androidauto"),
    (r"usr/bin/ovip/android/|usr/lib/ovip/android/", "androidauto"),
    (r"mirrorlink|mirror_link|conn_mirrorlink|usr/lib/ovip/mirror/", "mirrorlink"),
    (r"nav-app-data|usr/lib/ovip/nav/|navkit|libnavi|libnavigation|freetextsearch|poiservice|"
     r"mapdataaccess|mapviewer|guidancesync|safetylocationmanagement|tomtominternal|"
     r"enhancedpositioning|contactbasednavigation|afwnavexport", "navigation"),
    (r"usr/lib/ovip/audio/|audiomanager|libaudio|radio-app-data|libradio|"
     r"usr/lib/ovip/media/|libmedia(?!ssagingt)|qtspcaudioservice|qtspcmediaservice|"
     r"qtspcradioservice|alsa-lib|pulseaudio|pulse-2\.1|soundgen|cinemo", "audio_radio"),
    (r"speech|vrarbitrator|qtspcdialogservice", "speech"),
    (r"bluetooth|addressbook|contactbook|phoneapp|phonehmi|qtspcphone|libbt|/bt_|messagingframework|"
     r"messagingapp|libmessaging", "telephony_bt"),
    (r"connman|connectionmanager|wififramework|wifiapp|usbframework|usbmanager|telematicbox|"
     r"telematicservicemanager|onstar|connectedplugin|connectedservicestatus|afwconn", "connectivity"),
    (r"climate|drivehmi|drivefunctionlib|diagnosisservice|passtatehandler|ppsapplicationlogic|"
     r"odometer|sensorfw|vehicle/", "vehicle"),
    (r"universe|ui-pixel-app-data|ui-hypnose-app-data|ui-essentiel-app-data|ui-toyota-app-data|"
     r"ui-gm-app-data|ui2-app-data|splashscreenstatic", "ui_theme"),
    (r"uiframework|hmiafwk|hmicommon|hmikeyboard|hmispeecheventhandler|screenmanager|"
     r"dispmgrservices|listadapters|listcontrollers|qml|x11|wayland|fonts|tabset", "ui_framework"),
    (r"webbrowser|portalbrowser|urlback", "webbrowser"),
    (r"usr/lib/ovip/settings/|settingadaptor|settinginternal|settingshmi|/settingsmanifest", "settings"),
    (r"certificate|\.crt$|\.crl$|smime|pkcs7|publickeyinfrastructure|security/|usergroup-helper|"
     r"ssw/|ainp/", "security"),
    (r"dlt|diag-svc|diagmgrprocess|logread|logger|coredump|failure-analysis|dlt2uart", "diagnostics"),
    (r"\.frg$|nac_bl_0|bootloader", "bootloader_subecu"),
    (r"\.ipk|opkg|packages\.gz|installlist\.inst", "packaging"),
    (r"(^|/)(bin|sbin)/|(^|/)lib/(?!ovip)|usr/bin/(?!ovip)|usr/sbin/|"
     r"usr/lib/(systemd|udev|security|ssl|modules-load\.d|tmpfiles\.d|sysctl\.d|binfmt\.d|"
     r"depmod\.d|icu|pkgconfig)(/|$)|"
     r"etc/(init\.d|fstab|hosts|hostname|group|passwd|modprobe|depmod)|(^|/)boot/|linuxrc", "system_base"),
    (r"appfwk|usr/lib/ovip/|usr/share/ovip|usr/share/oip|installedapplications", "appfwk_other"),
    (r"(^|/)etc/", "system_base"),
]
COMPILED_RULES = [(re.compile(pat), dom) for pat, dom in RULES]


def classify(rel_path: str) -> str:
    p = rel_path.lower()
    for regex, domain in COMPILED_RULES:
        if regex.search(p):
            return domain
    return "other"


SWL_MODULE_INFO: dict[str, str] = {
    "1010101": "Sub-ECU firmware blob (.FRG) — companion controller image",
    "1010102": "Sub-ECU firmware blob (.FRG) — companion controller image",
    "1010103": "Main NAC rootfs (UBIFS) — the Linux root filesystem of the head unit",
    "1010104": "Sub-ECU firmware (.FRG), HIFI / no_HIFI variants — amplifier related",
    "1010107": "NAC bootloader (.FRG), BL_01/BL_02 — EU bootloader stages",
    "1010108": "NAC bootloader (.FRG), BL_01/BL_02 — EU bootloader stages",
    "101010a": "Sub-ECU firmware blob (.FRG)",
    "101010b": "Secondary UBIFS image (tsw.fsn) — touchscreen/peripheral controller filesystem",
    "1010110": "Sub-ECU firmware blob (.FRG)",
    "1010113": "EFS application data/resources (efs-app-data-resource.tar.gz)",
    "1010121": "Radio application data/resources (radio-app-data-resource.tar.gz)",
    "1010123": "Navigation application data/resources (nav-app-data-resource.tar.gz)",
    "1010124": "UI2 application data/resources (ui2-app-data-resource.tar.gz)",
    "1010181": "Speech engine data part 1 (speech1-app-data-resource.tar.gz)",
    "1010182": "Speech engine data part 2 (speech2-app-data-resource.tar.gz)",
    "1010183": "Speech engine data part 3 (speech3-app-data-resource.tar.gz)",
    "1010184": "Speech engine data part 4 (speech4-app-data-resource.tar.gz)",
    "1010185": "Speech engine data part 5 (speech5-app-data-resource.tar.gz)",
    "1010186": "Read-write datastore resources (datastore_rw-app-data-resource.tar.gz)",
    "1010190": "UI theme/universe: Pixel (ui-pixel-app-data.tar.gz)",
    "1010191": "UI theme/universe: Hypnose (ui-hypnose-app-data.tar.gz)",
    "1010192": "UI theme/universe: Essentiel (ui-essentiel-app-data.tar.gz)",
    "1010193": "UI theme/universe: Toyota (ui-toyota-app-data.tar.gz)",
    "1010194": "UI theme/universe: GM (ui-gm-app-data.tar.gz)",
    "1010401": "DAB tuner firmware (.FRG), noDAB / HW2016 / HW2019 variants",
    "1010640": "GPS receiver firmware (.FRG), GPS / noGPS variants",
    "4010212": "Sub-ECU firmware blob (.FRG)",
    "4010214": "Sub-ECU firmware blob (.FRG)",
    "backup": "Bluetooth pairing backup creation package (installed during update)",
    "packages": "opkg packages installed on top of the base rootfs (patches, registry IDs, installer helpers)",
}
SWL_MODULE_DOMAIN: dict[str, str] = {
    "1010101": "bootloader_subecu", "1010102": "bootloader_subecu",
    "1010103": "system_base", "1010104": "bootloader_subecu",
    "1010107": "bootloader_subecu", "1010108": "bootloader_subecu",
    "101010a": "bootloader_subecu", "101010b": "system_base",
    "1010110": "bootloader_subecu", "1010113": "appfwk_other",
    "1010121": "audio_radio", "1010123": "navigation", "1010124": "ui_framework",
    "1010181": "speech", "1010182": "speech", "1010183": "speech",
    "1010184": "speech", "1010185": "speech", "1010186": "appfwk_other",
    "1010190": "ui_theme", "1010191": "ui_theme", "1010192": "ui_theme",
    "1010193": "ui_theme", "1010194": "ui_theme",
    "1010401": "audio_radio", "1010640": "navigation",
    "4010212": "bootloader_subecu", "4010214": "bootloader_subecu",
    "backup": "telephony_bt", "packages": "packaging",
}


@dataclass
class Node:
    name: str
    path: str
    is_dir: bool
    size: int = 0
    domain: str = "other"
    children: dict = field(default_factory=dict)
    file_count: int = 0

    def add_child(self, part: str, is_dir: bool) -> "Node":
        if part not in self.children:
            rel = f"{self.path}/{part}" if self.path else part
            self.children[part] = Node(name=part, path=rel, is_dir=is_dir)
        return self.children[part]


def build_tree(root: Path) -> tuple[Node, dict[str, dict]]:
    tree = Node(name=root.name, path="", is_dir=True)
    domain_stats: dict[str, dict] = {d: {"files": 0, "size": 0} for d in DOMAINS}

    all_files = [p for p in root.rglob("*") if p.is_file() and p.name != ".DS_Store"]
    prog = Progress(len(all_files), "indexing")
    for i, p in enumerate(all_files, 1):
        rel = p.relative_to(root)
        node = tree
        parts = rel.parts
        for j, part in enumerate(parts):
            node = node.add_child(part, is_dir=(j != len(parts) - 1))
        try:
            size = p.stat().st_size
        except OSError:
            size = 0
        domain = classify(str(rel))
        node.size = size
        node.domain = domain
        node.file_count = 1
        domain_stats[domain]["files"] += 1
        domain_stats[domain]["size"] += size
        if i % 500 == 0 or i == len(all_files):
            prog.update(i)
    prog.finish()

    _propagate(tree)
    return tree, domain_stats


def _propagate(node: Node) -> tuple[int, int, dict[str, int]]:
    if not node.children:
        return node.size, node.file_count, {node.domain: node.file_count}
    total_size = 0
    total_files = 0
    domain_counts: dict[str, int] = {}
    for child in node.children.values():
        s, f, dc = _propagate(child)
        total_size += s
        total_files += f
        for d, c in dc.items():
            domain_counts[d] = domain_counts.get(d, 0) + c
    node.size = total_size
    node.file_count = total_files
    if node.is_dir:
        node.domain = max(domain_counts.items(), key=lambda kv: kv[1])[0]
    return total_size, total_files, domain_counts


def human_size(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def render_node(node: Node, depth: int = 0) -> str:
    dom = DOMAINS[node.domain]
    icon = "\U0001F4C2" if node.is_dir else "\U0001F4C4"
    label = html.escape(node.name)
    size_str = human_size(node.size)
    count_str = f"{node.file_count} files" if node.is_dir else ""
    meta = " &middot; ".join(x for x in (size_str, count_str) if x)

    if node.is_dir:
        children_sorted = sorted(node.children.values(), key=lambda n: (not n.is_dir, n.name.lower()))
        children_html = "".join(render_node(c, depth + 1) for c in children_sorted)
        open_attr = " open" if depth < 1 else ""
        return (
            f'<details class="node dir" data-domain="{node.domain}" data-path="{html.escape(node.path.lower())}"{open_attr}>'
            f'<summary style="border-left-color:{dom["color"]}">'
            f'<span class="icon">{icon}</span><span class="name">{label}/</span>'
            f'<span class="badge" style="background:{dom["color"]}">{dom["icon"]} {dom["label"]}</span>'
            f'<span class="meta">{meta}</span></summary>'
            f'<div class="children">{children_html}</div></details>'
        )
    return (
        f'<div class="node file" data-domain="{node.domain}" data-path="{html.escape(node.path.lower())}" '
        f'style="border-left-color:{dom["color"]}">'
        f'<span class="icon">{icon}</span><span class="name">{label}</span>'
        f'<span class="badge" style="background:{dom["color"]}">{dom["icon"]} {dom["label"]}</span>'
        f'<span class="meta">{meta}</span></div>'
    )


def render_domain_legend(domain_stats: dict[str, dict]) -> str:
    rows = []
    total_files = sum(v["files"] for v in domain_stats.values()) or 1
    for key, info in DOMAINS.items():
        stats = domain_stats.get(key, {"files": 0, "size": 0})
        if stats["files"] == 0:
            continue
        pct = 100 * stats["files"] / total_files
        rows.append(
            f'<tr class="legend-row" data-domain-filter="{key}">'
            f'<td><span class="dot" style="background:{info["color"]}"></span>{info["icon"]} {html.escape(info["label"])}</td>'
            f'<td>{stats["files"]}</td><td>{human_size(stats["size"])}</td>'
            f'<td><div class="bar"><div class="bar-fill" style="width:{pct:.1f}%;background:{info["color"]}"></div></div></td>'
            f'</tr>'
        )
    return "\n".join(rows)


def render_swl_modules_table(swl_root: Path) -> str:
    auto_dir = swl_root / "Firmware" / "AUTO"
    if not auto_dir.exists():
        candidates = list(swl_root.glob("*/Firmware/AUTO"))
        if candidates:
            auto_dir = candidates[0]
        else:
            return "<p><em>Could not locate Firmware/AUTO under the SWL tree.</em></p>"

    rows = []
    for mod_dir in sorted(auto_dir.iterdir(), key=lambda p: p.name):
        if not mod_dir.is_dir():
            continue
        name = mod_dir.name
        files = [str(f.relative_to(mod_dir)) for f in mod_dir.rglob("*") if f.is_file()]
        desc = SWL_MODULE_INFO.get(name, "Unidentified module — inspect file names below")
        domain = SWL_MODULE_DOMAIN.get(name, "other")
        dom_info = DOMAINS[domain]
        files_html = "<br>".join(html.escape(f) for f in sorted(files)) or "<em>(no files)</em>"
        rows.append(
            f'<tr data-domain-filter="{domain}">'
            f'<td><code>{html.escape(name)}</code></td>'
            f'<td><span class="badge" style="background:{dom_info["color"]}">{dom_info["icon"]} {dom_info["label"]}</span></td>'
            f'<td>{html.escape(desc)}</td><td class="files-col">{files_html}</td></tr>'
        )
    return (
        '<table class="swl-table"><thead><tr>'
        "<th>Module ID</th><th>Domain</th><th>Description</th><th>Files</th>"
        "</tr></thead><tbody>" + "\n".join(rows) + "</tbody></table>"
    )


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{title}</title>
<style>
  :root {{ color-scheme: light; }}
  * {{ box-sizing: border-box; }}
  body {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    margin: 0; padding: 0; background: #f5f6f8; color: #1a1a1a;
  }}
  header {{ background: #0f1724; color: #fff; padding: 20px 28px; }}
  header h1 {{ margin: 0 0 4px 0; font-size: 22px; }}
  header p {{ margin: 0; color: #9fb0c3; font-size: 13px; }}
  .container {{ max-width: 1280px; margin: 0 auto; padding: 20px 28px 60px; }}
  .panel {{ background: #fff; border-radius: 10px; padding: 18px 22px; margin-bottom: 22px; box-shadow: 0 1px 3px rgba(0,0,0,.08); }}
  .panel h2 {{ margin-top: 0; font-size: 16px; text-transform: uppercase; letter-spacing: .04em; color: #333; }}
  table.legend {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  table.legend td {{ padding: 6px 8px; border-bottom: 1px solid #eee; vertical-align: middle; }}
  .legend-row {{ cursor: pointer; }}
  .legend-row:hover {{ background: #f0f4f8; }}
  .dot {{ display: inline-block; width: 10px; height: 10px; border-radius: 50%; margin-right: 6px; }}
  .bar {{ background: #eee; border-radius: 4px; height: 8px; width: 160px; overflow: hidden; }}
  .bar-fill {{ height: 100%; }}
  #search {{ width: 100%; padding: 10px 14px; font-size: 14px; border: 1px solid #ccc; border-radius: 8px; margin-bottom: 10px; }}
  .hint {{ font-size: 12px; color: #777; margin: 0 0 14px 0; }}
  details.node {{ margin: 1px 0; }}
  summary {{ list-style: none; cursor: pointer; }}
  summary::-webkit-details-marker {{ display: none; }}
  .node summary, .node.file {{ display: flex; align-items: center; gap: 8px; padding: 3px 8px; border-left: 3px solid #ccc; border-radius: 4px; font-size: 13px; }}
  .node summary:hover, .node.file:hover {{ background: #eef2f7; }}
  .children {{ margin-left: 22px; border-left: 1px dashed #ddd; padding-left: 8px; }}
  .icon {{ flex: 0 0 auto; }}
  .name {{ flex: 0 0 auto; font-weight: 500; }}
  .node.file .name {{ font-weight: 400; color: #333; }}
  .badge {{ color: #fff; font-size: 10px; padding: 1px 7px; border-radius: 10px; white-space: nowrap; }}
  .meta {{ margin-left: auto; color: #888; font-size: 11px; white-space: nowrap; }}
  .swl-table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  .swl-table th, .swl-table td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid #eee; vertical-align: top; }}
  .swl-table th {{ background: #f0f2f5; }}
  .files-col {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11.5px; color: #555; }}
  .hidden {{ display: none !important; }}
  footer {{ text-align: center; color: #999; font-size: 12px; padding: 20px; }}
  code {{ background: #f0f2f5; padding: 1px 5px; border-radius: 4px; }}
</style>
</head>
<body>
<header><h1>{title}</h1><p>{subtitle}</p></header>
<div class="container">
  <div class="panel">
    <h2>Domains overview</h2>
    <p class="hint">Click a row to filter the tree below by that domain. Clear the search box to reset.</p>
    <table class="legend"><tbody>{legend_rows}</tbody></table>
  </div>
  <div class="panel">
    <h2>SWL modules (top-level update packages)</h2>
    <p class="hint">Each numeric ID is one independently signed/updatable module inside the SWL package.</p>
    {swl_table}
  </div>
  <div class="panel">
    <h2>File tree ({root_label})</h2>
    <input id="search" type="text" placeholder="Filter by path, e.g. 'carplay', 'nav', 'speech', 'bin/'...">
    <p class="hint">Top directory level is expanded by default. The filter box searches the whole tree.</p>
    <div id="tree">{tree_html}</div>
  </div>
</div>
<footer>Generated by psa_firmware_toolkit.py &middot; {node_count} files indexed</footer>
<script>
const search = document.getElementById('search');
const tree = document.getElementById('tree');
document.querySelectorAll('.legend-row').forEach(row => {{
  row.addEventListener('click', () => {{
    search.value = row.getAttribute('data-domain-filter');
    applyFilter(search.value);
  }});
}});
function applyFilter(term) {{
  term = term.trim().toLowerCase();
  const nodes = tree.querySelectorAll('.node');
  if (!term) {{ nodes.forEach(n => n.classList.remove('hidden')); return; }}
  nodes.forEach(n => {{
    const path = n.getAttribute('data-path') || '';
    const domain = n.getAttribute('data-domain') || '';
    n.classList.toggle('hidden', !(path.includes(term) || domain.includes(term)));
  }});
  tree.querySelectorAll('.node:not(.hidden)').forEach(n => {{
    let p = n.parentElement;
    while (p && p !== tree) {{
      if (p.classList && p.classList.contains('node')) {{
        p.classList.remove('hidden');
        if (p.tagName === 'DETAILS') p.open = true;
      }}
      p = p.parentElement;
    }}
  }});
}}
search.addEventListener('input', () => applyFilter(search.value));
</script>
</body>
</html>
"""


def step_generate_html(extracted_root: Path, swl_root: Path, out_path: Path, title: str) -> None:
    section(f"Building HTML report -> {out_path.name}")
    tree, domain_stats = build_tree(extracted_root)
    node_count = sum(v["files"] for v in domain_stats.values())

    legend_rows = render_domain_legend(domain_stats)
    swl_table = render_swl_modules_table(swl_root) if swl_root.exists() else \
        "<p><em>SWL source tree not found — module table skipped.</em></p>"

    children_sorted = sorted(tree.children.values(), key=lambda n: (not n.is_dir, n.name.lower()))
    tree_html = "".join(render_node(c, depth=0) for c in children_sorted)

    html_out = HTML_TEMPLATE.format(
        title=html.escape(title),
        subtitle=html.escape(f"Scanned: {extracted_root}"),
        legend_rows=legend_rows,
        swl_table=swl_table,
        tree_html=tree_html,
        root_label=html.escape(extracted_root.name),
        node_count=node_count,
    )
    out_path.write_text(html_out, encoding="utf-8")
    print(f"Written: {out_path}  ({out_path.stat().st_size / 1e6:.1f} MB, {node_count} files)")


# --------------------------------------------------------------------------
# Dependency checks
# --------------------------------------------------------------------------
def check_system_tools() -> None:
    missing = [t for t in ("openssl", "tar", "bsdtar") if shutil.which(t) is None]
    if missing:
        raise SystemExit(f"Missing required system tools: {', '.join(missing)}. "
                          "Install Xcode command line tools: xcode-select --install")


# --------------------------------------------------------------------------
# Main orchestration
# --------------------------------------------------------------------------
def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mode", choices=["full", "extract-only", "html-only"], default=None,
                         help="Skip the menu and run this mode directly.")
    parser.add_argument("--firmware", default=None, help="Explicit path to the firmware .tar")
    parser.add_argument("--key", default=None, help="Explicit path to the .key file")
    args = parser.parse_args()

    check_system_tools()

    unpacked_dir = SCRIPT_DIR / "unpacked"
    extracted_dir = SCRIPT_DIR / "unpacked_extracted"
    html_out = SCRIPT_DIR / "firmware_map.html"

    mode = args.mode
    if mode is None:
        options = [
            "Full run: untar + decrypt + extract containers + build HTML report",
            "Extract containers + build HTML (assumes 'unpacked/SWL' already decrypted)",
            "Build HTML report only (assumes 'unpacked_extracted' already exists)",
        ]
        idx = ask_choice("What do you want to do?", options)
        mode = ["full", "extract-only", "html-only"][idx]

    swl_dir = unpacked_dir / "SWL"

    if mode == "full":
        firmware = Path(args.firmware).resolve() if args.firmware else None
        key = Path(args.key).resolve() if args.key else None
        if firmware is None or key is None:
            found_fw, found_key = select_firmware_and_key(SCRIPT_DIR)
            firmware = firmware or found_fw
            key = key or found_key
        print(f"Firmware: {firmware.name}")
        print(f"Key:      {key.name}")

        if swl_dir.exists():
            if not ask_yes_no(f"'{unpacked_dir.name}/' already exists, re-extract the tar (overwrites)?", default=False):
                print("Skipping untar, reusing existing unpacked/ folder.")
            else:
                shutil.rmtree(unpacked_dir)
                step_untar(firmware, unpacked_dir)
        else:
            step_untar(firmware, unpacked_dir)

        if not swl_dir.exists():
            raise SystemExit(f"Expected an 'SWL' folder inside the tar, found none at {swl_dir}")

        step_decrypt_and_merge(swl_dir, key)
        step_extract_containers(swl_dir, extracted_dir)
        step_generate_html(extracted_dir, swl_dir, html_out, "PSA / Continental NAC firmware map")

    elif mode == "extract-only":
        if not swl_dir.exists():
            raise SystemExit(f"'{swl_dir}' not found. Run the full mode first.")
        step_extract_containers(swl_dir, extracted_dir)
        step_generate_html(extracted_dir, swl_dir, html_out, "PSA / Continental NAC firmware map")

    elif mode == "html-only":
        if not extracted_dir.exists():
            raise SystemExit(f"'{extracted_dir}' not found. Run extraction first.")
        step_generate_html(extracted_dir, swl_dir, html_out, "PSA / Continental NAC firmware map")

    section("Done")
    print(f"Open the report: open {html_out}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nInterrupted.")
        sys.exit(130)
