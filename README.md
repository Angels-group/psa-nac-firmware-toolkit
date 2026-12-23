# PSA / Continental NAC Firmware Toolkit

A single-file, dependency-light Python tool that unpacks a PSA/Continental **NAC (OVIP)**
head-unit firmware archive (as distributed by PSA/Stellantis for Peugeot, Citroën, DS and
Opel infotainment units) all the way down to plain files and folders — **no partition
mounting required** — and generates an interactive HTML map of what is inside.

Built on top of the decryption know-how from
[`ludwig-v/psa-nac-firmware-reverse-engineering`](https://github.com/ludwig-v/psa-nac-firmware-reverse-engineering).

## What it does

Given a firmware `.tar` and its matching `.key` (decryption key for the S/MIME-wrapped
update files), the tool runs a full pipeline:

```
.tar  --untar-->  SWL/ (S/MIME-encrypted)
      --decrypt-->  SWL/ (plain .ini / .FRG / .tar.gz / .ipk / .fsn)
      --merge-->    split parts (*.gz01, *.gz02, *.fsn01, ...) glued back together
      --extract-->  unpacked_extracted/  (every container expanded to plain files)
      --map-->      firmware_map.html    (interactive report)
```

Every step is **read-only** on the original `.tar`; everything it produces is new files
next to the script.

- **`.tar.gz`** application-data bundles → extracted to a `<name>.tar.gz_extracted/` folder
- **`.ipk`** opkg packages → unpacked into `control/` and `data/`
- **`.fsn`** UBIFS filesystem images (the NAC's root filesystem and the touchscreen
  controller's filesystem) → extracted to plain files via [`ubi_reader`](https://github.com/onekey-sec/ubi_reader),
  **without mounting any UBI/MTD device** — this works on a plain macOS or Linux machine,
  no kernel modules, no root
- **`.ini` / `.FRG` / `.crt` / `.crl` / `.xml` / `.inst`** → copied as-is (bootloader and
  sub-ECU firmware blobs, metadata, certificates)

The result is a full, browsable copy of the firmware's file system — the same thing you'd
get by mounting the real UBIFS partition on the actual hardware, but produced entirely
offline from the downloaded update archive.

## Why a map, not just a file tree

A stock NAC rootfs has on the order of **130,000 files**. Finding "everything related to
CarPlay" or "where does the navigation engine live" by browsing `usr/lib/ovip/...` by hand
is painful. The tool classifies every file into one of ~20 functional domains (CarPlay,
Android Auto, MirrorLink, Navigation, Audio/Radio, Speech, Telephony/Bluetooth,
Connectivity, Vehicle, UI themes, UI framework, Bootloader/sub-ECU, System base, ...) using
path-based rules learned from the real `usr/lib/ovip/AppFwk/Domains/*`,
`usr/share/ovip/AppFwk/InstalledApplications/*.xml` and SWL module layout, and renders a
single self-contained HTML report:

1. **Domains overview** — one row per domain, with file count, total size and a
   proportion bar. Clicking a row filters the tree below to that domain.

   ![Domains overview](screens/domains-overview.png)

2. **SWL modules** — the top-level, independently signed update packages (the numeric IDs
   you see in the SWL tree, e.g. `1010103` = main rootfs, `1010401` = DAB tuner firmware,
   `1010640` = GPS firmware), with a plain-language description of what each one is and the
   files it carries.

   ![SWL modules](screens/swl-modules.png)

3. **File tree** — the full extracted tree, color-coded and tagged by domain, with a
   free-text filter box that searches the whole tree and auto-expands matching branches
   (the screenshot below is filtered to `carplay`).

   ![File tree, filtered to "carplay"](screens/file-tree-carplay.png)

## Requirements

- macOS (tested) or Linux
- Python 3.9+ (standard library only for the core logic)
- System tools already present on macOS: `openssl`, `tar`, `bsdtar`
- [`ubi_reader`](https://pypi.org/project/ubi-reader/) — pure Python, only needed to unpack
  the `.fsn` UBIFS images. The script detects if it's missing and offers to
  `pip install` it for you.

No compiler, no root, no kernel modules, no USB/JTAG access to the actual head unit.

## Usage

1. Drop the firmware archive and its key next to the script:
   ```
   PSA_ovip-int-firmware-version_21-08-87-32_NAC-r1_NAC_EUR_WAVE2.tar
   21.08.87-32-r1.key
   psa_firmware_toolkit.py
   ```
   (any file matching `PSA_ovip-int-firmware*.tar` and any `*.key` next to it; if several
   are found, the tool asks you to pick).

2. Run it:
   ```sh
   python3 psa_firmware_toolkit.py
   ```

3. Pick what to do from the menu:
   - **Full run** — untar → decrypt → merge split parts → extract every container →
     build the HTML report. Use this the first time.
   - **Extract + HTML** — if `unpacked/SWL` is already decrypted but you want to redo the
     extraction and the report (e.g. after editing the domain rules).
   - **HTML only** — if `unpacked_extracted/` already exists and you just want to rebuild
     `firmware_map.html` (fast, a few seconds).

   Every step prints a live progress bar (falls back to periodic plain-line updates when
   output isn't a terminal, e.g. when redirected to a log file).

4. Open the report:
   ```sh
   open firmware_map.html
   ```

Non-interactive usage (skips the menu and the file auto-detection):

```sh
python3 psa_firmware_toolkit.py --mode full \
  --firmware PSA_ovip-int-firmware-version_21-08-87-32_NAC-r1_NAC_EUR_WAVE2.tar \
  --key 21.08.87-32-r1.key
```

`--mode extract-only` and `--mode html-only` are also available for re-runs.

## Output layout

```
.
├── psa_firmware_toolkit.py
├── PSA_ovip-int-firmware-version_..._WAVE2.tar   (yours, untouched)
├── 21.08.87-32-r1.key                            (yours, untouched)
├── unpacked/                                     (decrypted SWL tree, as in the .tar)
│   └── SWL/<media-id>/Firmware/AUTO/<module-id>/...
├── unpacked_extracted/                           (every container expanded)
│   └── <media-id>/Firmware/AUTO/<module-id>/.../rootfs.fsn_extracted/{bin,etc,usr,...}
└── firmware_map.html                             (the report)
```

`unpacked/` and `unpacked_extracted/` are plain directories you can browse, `grep`, or
open in any file manager — delete them and re-run the tool any time to regenerate.

## Known limitations

- Tested against **NAC Wave 2** firmware (`PSA_ovip-int-firmware-version_*_NAC_EUR_WAVE2.tar`).
  Wave 1/3/4 archives use the same SWL/S-MIME container format and should untar and
  decrypt the same way, but the domain-classification rules and the SWL module
  descriptions were written by inspecting a Wave 2 image and may need adjusting for a
  different wave's module layout.
- A couple of `.tar.gz` resource bundles contain same-archive hardlinks that Python's
  strict `tarfile` "data" extraction filter mis-flags as absolute-path links; the tool
  uses the less strict "tar" filter for these vendor-provided archives, which is safe here
  since the source is the firmware you downloaded yourself, not arbitrary untrusted input.
- `firmware_map.html` is a single static file with the whole tree inlined — for a full
  firmware image (~130k files) it comes out to ~60-70 MB. It opens fine in any modern
  browser; just don't expect it to be a lightweight page.

## Credits

Decryption approach (S/MIME `openssl smime -decrypt`, split-part merging) ported from the
shell scripts in
[`ludwig-v/psa-nac-firmware-reverse-engineering`](https://github.com/ludwig-v/psa-nac-firmware-reverse-engineering).
UBIFS extraction via [`ubi_reader`](https://github.com/onekey-sec/ubi_reader) (ONEKEY).
