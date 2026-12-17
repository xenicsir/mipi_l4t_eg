#!/usr/bin/env python3
"""
check_packages.py — Verify .deb package contents for all L4T versions.

For each (version_dir, variant) pair, picks the .deb built from the most recent
git commit, extracts it to a temp directory, and verifies:
  - usr/bin/eg_dt_camera_config_set.sh present + executable
  - etc/version_eg_cams present
  - All boot/*.dtbo parseable by dtc
  - At least one *-cams-dione.dtbo present
  - At least one *-cam*-ilumos.dtbo present
  - At least one *-cam*-microlynx.dtbo present
  - At least one *-cam*-ocelot.dtbo present
  - Expected .ko camera drivers (32.x: ec + dione only; all others also
    ilumos + microlynx + ocelot)

Vendors with `pristine_kernel: true` in eg_config.yaml omit the iLumos,
MicroLynx and Ocelot drivers and overlays. Those camera checks are skipped for
these vendors.

Runs on host. Requires: dpkg-deb, dtc, git.
"""

import glob
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
EG_CONFIG = REPO_ROOT / "eg_config.yaml"
sys.path.insert(0, str(REPO_ROOT / "test" / "packaging"))
from jetson_io_checks import check_tree


GREEN = "\033[92m"
RED   = "\033[91m"
NC    = "\033[0m"

PASS = f"{GREEN}PASS{NC}"
FAIL = f"{RED}FAIL{NC}"


# ---------------------------------------------------------------------------
# Git commit ordering
# ---------------------------------------------------------------------------

def get_commit_order():
    """Return list of short hashes, index 0 = most recent."""
    result = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "log", "--format=%h"],
        capture_output=True, text=True, check=True,
    )
    return [h.strip() for h in result.stdout.strip().splitlines() if h.strip()]


def commit_rank(short_hash, commit_order):
    """Lower rank = more recent. Unknown hash → oldest."""
    for i, h in enumerate(commit_order):
        if h.startswith(short_hash) or short_hash.startswith(h):
            return i
    return len(commit_order)


def pick_latest_deb(debs, commit_order):
    """From a list of .deb paths containing +g<hash>, return the most recent."""
    def rank(p):
        m = re.search(r"\+g([0-9a-f]+)_arm64", p)
        return commit_rank(m.group(1), commit_order) if m else len(commit_order)
    return min(debs, key=rank)


# ---------------------------------------------------------------------------
# Vendor identification
# ---------------------------------------------------------------------------

def load_camera_db():
    """Read the cameras section of eg_config.yaml, the source of truth the
    package manifest is generated from."""
    with open(EG_CONFIG) as f:
        return yaml.safe_load(f)


def load_vendors():
    """Read eg_config.yaml, return (infix → vendor, vendor → pristine_kernel).

    A non-generic package carries a "<vendor>-<carrier dir_suffix>" infix right
    before "-eg-cams" (e.g. "forecr-dsboard-ornxs", "cti-hadron-dm"); generic
    packages have no infix at all.
    """
    with open(EG_CONFIG) as f:
        cfg = yaml.safe_load(f)

    infixes = {}
    pristine = {}
    for vendor, spec in cfg["vendors"].items():
        pristine[vendor] = bool(spec.get("pristine_kernel", False))
        for carrier in spec.get("carriers", []):
            suffix = cfg["carriers"].get(carrier, {}).get("dir_suffix", "")
            if suffix:
                # l4t_gen_delivery_package.sh maps EVERY underscore in the .deb
                # name to a dash (DEB_PACKAGE_NAME="${PACKAGE_NAME//_/-}"), so the
                # vendor part must be dashed too — not just the carrier suffix.
                # A vendor whose own name has an underscore (cti_pristine) would
                # otherwise never match its .deb ("cti-pristine-hadron-dm") and
                # get misclassified as generic, dragging its (legitimately
                # iLumos/Microlynx-free, being pristine) package into the generic
                # group and failing that group's .ko checks.
                infix = f"{vendor}-{suffix}".replace('_', '-')
                infixes[infix] = vendor
    return infixes, pristine


def extract_vendor(deb_name, vendor_infixes):
    """Return the vendor a .deb belongs to ('generic' when it carries no infix)."""
    for infix, vendor in vendor_infixes.items():
        if f"-{infix}-eg-cams" in deb_name:
            return vendor
    return "generic"


# ---------------------------------------------------------------------------
# Package checks
# ---------------------------------------------------------------------------

def version_family(version_dir):
    """'32', '35', or '36' from version directory name like '35.6.2'."""
    return version_dir.split(".")[0]


def find_ko(extract_dir, name):
    """Find <name>.ko anywhere under lib/modules/**/drivers/media/i2c/."""
    pattern = str(extract_dir / "lib" / "modules" / "**" / "drivers" / "media" / "i2c" / name)
    return bool(glob.glob(pattern, recursive=True))


def check_package(deb_path, version_dir, label, som="", pristine_kernel=False):
    """
    Extract deb_path and run all checks.
    Returns (passed, failed, errors) where errors is a list of strings.
    """
    passed = 0
    errors = []

    family = version_family(version_dir)
    has_dtbos = (som != "t186")  # t186 has no device tree overlays
    # iLumos/Microlynx are Y14/Y16-only: absent from a pristine kernel, and absent
    # from 32.x altogether — the T210/T186 VI format tables have no 14- or 16-bit
    # greyscale entry, so neither their drivers nor their overlays are built there.
    has_y16_cams = (not pristine_kernel) and family != "32"

    with tempfile.TemporaryDirectory(prefix="eg_pkg_") as tmpdir:
        extract_dir = Path(tmpdir) / "pkg"
        extract_dir.mkdir()

        # Extract
        r = subprocess.run(
            ["dpkg-deb", "--extract", str(deb_path), str(extract_dir)],
            capture_output=True,
        )
        if r.returncode != 0:
            return 0, 1, [f"dpkg-deb extract failed: {r.stderr.decode().strip()}"]

        policy = extract_dir / 'etc/eg-camera-configuration'
        if policy.exists() and policy.read_text().strip() == 'manual':
            has_dtbos = False
            cfg = load_camera_db()
            carriers = [spec for name, spec in cfg.get('carriers', {}).items()
                        if f'-{name.replace("_", "-")}-eg-cams_' in Path(deb_path).name]
            allowed = set(carriers[0].get('camera_overlays', [])) if len(carriers) == 1 else set()
            delivered = {str(p.relative_to(extract_dir/'boot'))
                         for p in (extract_dir/'boot').rglob('*') if p.is_file()}
            if delivered != allowed:
                errors.append('Manual integration package must contain exactly its declared draft overlays')

        # Absolute NVIDIA links must be checked without dereferencing on the host.
        jetsonio_errors = check_tree(extract_dir / "opt/eg/jetson-io")
        if jetsonio_errors:
            errors.extend(jetsonio_errors)
        else:
            passed += 1

        # --- Script present and executable ---
        for script_name in ("eg_dt_camera_config_set.sh", "egCamCtrl.py",
                            "ilumosCtrl.py", "microlynxCtrl.py"):
            script = extract_dir / "usr" / "bin" / script_name
            if script.exists() and os.access(script, os.X_OK):
                passed += 1
            else:
                errors.append(f"usr/bin/{script_name} missing or not executable")

        # --- Version file present ---
        ver_file = extract_dir / "etc" / "version_eg_cams"
        if ver_file.exists():
            passed += 1
        else:
            errors.append("etc/version_eg_cams missing")

        # --- Camera manifest matches eg_config.yaml ---
        # The manifest is the only package content an `enabled: false` flag
        # changes, so it is also the only place the flag can silently fail to
        # take effect. Compare it against the source of truth rather than
        # merely checking the file exists.
        man_file = extract_dir / "etc" / "eg_cameras"
        if not man_file.exists():
            errors.append("etc/eg_cameras missing")
        else:
            listed = ""
            for line in man_file.read_text().splitlines():
                if line.startswith("ENABLED="):
                    listed = line[len("ENABLED="):].strip()
                    break
            expected = " ".join(sorted(
                c.get("name", cid)
                for cid, c in load_camera_db().get("cameras", {}).items()
                if c.get("enabled", True)
            ))
            if listed == expected:
                passed += 1
            else:
                errors.append(
                    f"etc/eg_cameras ENABLED mismatch: package has {listed!r}, "
                    f"eg_config.yaml says {expected!r}"
                )

        # --- DTBOs: collect all ---
        boot_dir = extract_dir / "boot"
        dtbos = sorted(boot_dir.glob("*.dtbo")) if boot_dir.exists() else []

        if not has_dtbos:
            pass  # t186: no DTBOs expected, skip all DTBO checks
        elif not dtbos:
            errors.append("No .dtbo files found in boot/")
        else:
            # All DTBOs parseable
            bad_dtbos = []
            for dtbo in dtbos:
                r = subprocess.run(
                    ["dtc", "-I", "dtb", "-O", "dts", "-q", str(dtbo)],
                    capture_output=True,
                )
                if r.returncode != 0:
                    bad_dtbos.append(dtbo.name)
            if bad_dtbos:
                errors.append(f"DTBOs not parseable by dtc: {', '.join(bad_dtbos)}")
            else:
                passed += 1  # all DTBOs OK

            dtbo_names = {d.name for d in dtbos}
            if any(name.endswith('-titan.dtbo') for name in dtbo_names):
                errors.append('Obsolete Ocelot overlay filename found in boot/')

            # cams-dione.dtbo present
            if any("cams-dione" in n for n in dtbo_names):
                passed += 1
            else:
                errors.append("No *-cams-dione.dtbo found in boot/")

            if has_y16_cams:
                # cam*-ilumos.dtbo present
                if any(re.search(r"cam\d+-ilumos", n) for n in dtbo_names):
                    passed += 1
                else:
                    errors.append("No *-cam*-ilumos.dtbo found in boot/")

                if any(re.search(r"cam\d+-ocelot", n) for n in dtbo_names):
                    passed += 1
                else:
                    errors.append("No *-cam*-ocelot.dtbo found in boot/")

                # cam*-microlynx.dtbo present
                if any(re.search(r"cam\d+-microlynx", n) for n in dtbo_names):
                    passed += 1
                else:
                    errors.append("No *-cam*-microlynx.dtbo found in boot/")

        # --- Kernel modules ---
        # All families: eg-ec-mipi.ko and dione_ir.ko
        for ko in ("eg-ec-mipi.ko", "dione_ir.ko"):
            if find_ko(extract_dir, ko):
                passed += 1
            else:
                errors.append(f"{ko} missing from lib/modules/")

        # 14/16-bit greyscale drivers — see has_y16_cams above.
        if find_ko(extract_dir, 'titan.ko'):
            errors.append('Obsolete Ocelot module filename found in lib/modules/')
        if has_y16_cams:
            for ko in ("ilumos.ko", "microlynx.ko", "ocelot.ko"):
                if find_ko(extract_dir, ko):
                    passed += 1
                else:
                    errors.append(f"{ko} missing from lib/modules/")

    failed = len(errors)
    return passed, failed, errors


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def extract_som(deb_name):
    """Return the SoM name (e.g. 't210', 't186') from a .deb filename, or ''.

    Handles both old format (jetson-l4t-32.7.1-t210-eg-cams) and new format
    with JetPack infix (jetson-l4t-32.7.1-jp4.6.1-t210-eg-cams).
    """
    m = re.search(r"jetson-l4t-[\d.]+(?:-jp[\d.]+)?-(t\d+)-eg-cams", deb_name)
    return m.group(1) if m else ""


def main():
    commit_order = get_commit_order()
    vendor_infixes, pristine_by_vendor = load_vendors()

    # Discover all .deb files: REPO_ROOT/<version_dir>/*.deb
    # version_dirs start with digits (32.*, 35.*, 36.*)
    all_debs = sorted(REPO_ROOT.glob("[0-9]*/*.deb"))
    if not all_debs:
        print('FAIL: no packages found; package coverage is empty')
        return 1

    # Group by (version_dir, som, vendor) — the vendor must be part of the key,
    # otherwise two vendors sharing the same version+SoM collapse into one group
    # and only one of their .deb gets checked (under the other's label).
    groups = {}
    for deb in all_debs:
        version_dir = deb.parent.name
        som = extract_som(deb.name)
        vendor = extract_vendor(deb.name, vendor_infixes)
        key = (version_dir, som, vendor)
        groups.setdefault(key, []).append(str(deb))

    total_passed = 0
    total_failed = 0
    fail_details = []

    print(f"\n{'Label':<45} {'Result'}")
    print("-" * 60)

    for (version_dir, som, vendor), debs in sorted(groups.items()):
        som_str = f"-{som}" if som else ""
        label = f"{version_dir}{som_str} | {vendor}"

        deb_path = Path(pick_latest_deb(debs, commit_order))
        commit_m = re.search(r"\+g([0-9a-f]+)_arm64", deb_path.name)
        commit_str = commit_m.group(1) if commit_m else "?"

        passed, failed, errors = check_package(
            deb_path, version_dir, label, som=som,
            pristine_kernel=pristine_by_vendor.get(vendor, False),
        )
        total_passed += passed
        total_failed += failed

        status = PASS if failed == 0 else FAIL
        print(f"  {label:<43} {status}  (commit {commit_str}, {passed}p/{failed}f)")

        for err in errors:
            print(f"      {RED}✗{NC} {err}")
            fail_details.append(f"{label}: {err}")

    print("-" * 60)
    total = total_passed + total_failed
    print(f"\nPackage checks: {total_passed}/{total} passed", end="")
    if total_failed:
        print(f", {RED}{total_failed} FAILED{NC}")
    else:
        print(f"  {GREEN}ALL OK{NC}")

    if fail_details:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
