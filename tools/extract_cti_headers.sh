#!/bin/bash
#******************************************************************************
# extract_cti_headers.sh - Extract Connect Tech (CTI) precompiled kernel/nvidia-oot
# headers from a CTI BSP archive into sources/<L4T_VERSION>/Linux_for_Tegra_cti_pristine/
#
# The public CTI BSP ships a precompiled kernel + camera framework (see
# cti_pristine_kernel_porting.md / cti_bsp_orin_nx_analysis.md in shared memory).
# The BSP does provide two header-only .deb packages that we DO need to compile
# our own EG driver modules (dione_ir.ko, eg-ec-mipi.ko) against CTI's real
# kernel ABI, instead of our own generic-build kernel:
#
#   nvidia-l4t-kernel-headers      -> a real, configured kernel build directory
#                                     (.config, Module.symvers, scripts/) for
#                                     CTI's actual running kernel.
#   nvidia-l4t-kernel-oot-headers  -> nvidia-oot/hwpm/nvgpu headers + their real
#                                     Module.symvers (as CTI compiled them) —
#                                     headers only, no .c. Needed to resolve
#                                     symbols our drivers depend on
#                                     (tegracam_core, camera_common) via
#                                     KBUILD_EXTRA_SYMBOLS.
#   CTI 39.x uses the cti-l4t-* package prefix and nvidia-public directory.
#
# This is not an EG source patch: the extracted headers are a
# vendored binary/header blob, ~200MB, that must NEVER be committed to git
# (sources/*/Linux_for_Tegra_cti_pristine/cti-kdir/ and cti-oot-headers/ are
# .gitignore'd). It's regenerated on demand from the CTI archive, exactly like
# the NVIDIA BSP archives under archives/<version>/ are never committed either
# and get re-extracted by l4t_make.sh --prepare.
#
# Usage:
#   ./tools/extract_cti_headers.sh <L4T_VERSION> [ARCHIVE_PATH]
#
# ARCHIVE_PATH (optional): exact path to the CTI archive to use — passed by
# l4t_prepare.sh, which resolves it from eg_config.yaml's
# version.<ver>.sources.cti_pristine entry (downloading it first if a `url` is
# configured there and the file isn't present yet). If omitted (manual /
# standalone use), uses the public archive configured in eg_config.yaml
# (as placed by the user, mirroring the archives/<nvidia-version>/
# convention). Errors out clearly if the resolved archive doesn't exist.
#
# Example:
#   ./tools/extract_cti_headers.sh 36.5.0
#   ./tools/extract_cti_headers.sh 36.5.0 archives/CTI/CTI-L4T-ORIN-NX-NANO-36.5.0-V003.tgz
#
# Output:
#   sources/<L4T_VERSION>/Linux_for_Tegra_cti_pristine/cti-kdir/...         (kernel-headers payload)
#   sources/<L4T_VERSION>/Linux_for_Tegra_cti_pristine/cti-oot-headers/...  (kernel-oot-headers payload)
#******************************************************************************

set -e

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

if [[ $# -lt 1 ]]; then
   echo "Usage: $0 <L4T_VERSION> [ARCHIVE_PATH]"
   echo ""
   echo "Example:"
   echo "  $0 36.5.0"
   echo "  $0 36.5.0 archives/CTI/CTI-L4T-ORIN-NX-NANO-36.5.0-V003.tgz"
   echo ""
   echo "Without ARCHIVE_PATH, uses the configured public CTI BSP under archives/CTI/"
   exit 1
fi

L4T_VERSION="$1"
ARCHIVE_PATH_ARG="$2"

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
ARCHIVE_DIR="$ROOT_DIR/archives/CTI"
DEST="$ROOT_DIR/sources/$L4T_VERSION/Linux_for_Tegra_cti_pristine"

if [[ -n "$ARCHIVE_PATH_ARG" ]]; then
   CTI_ARCHIVE="$ARCHIVE_PATH_ARG"
   if [[ ! -f "$CTI_ARCHIVE" ]]; then
      echo -e "${RED}Error: CTI archive not found: $CTI_ARCHIVE${NC}"
      exit 1
   fi
else
   CTI_FILENAME=$(python3 "$ROOT_DIR/tools/egcfg.py" "version.$L4T_VERSION.sources.cti_pristine.filename" "$ROOT_DIR/eg_config.yaml")
   CTI_ARCHIVE="$ARCHIVE_DIR/$CTI_FILENAME"
   if [[ -z "$CTI_FILENAME" || ! -f "$CTI_ARCHIVE" ]]; then
      echo "Error: configured public CTI archive missing: $CTI_ARCHIVE" >&2
      echo "Run --prepare for this version or pass the exact public BSP archive path." >&2
      exit 1
   fi
fi

echo "============================================"
echo "Extracting CTI headers for L4T $L4T_VERSION"
echo "============================================"
echo "  Archive:     $(basename "$CTI_ARCHIVE")"
echo "  Destination: ${DEST#$ROOT_DIR/}"
echo ""

# Pull just the 2 needed .deb members out of the archive (it also contains the
# bootloader, kernel Image, dtbs... ~200MB we don't need here).
KHDR_MEMBER=$(tar tzf "$CTI_ARCHIVE" | grep -E 'kernel/(nvidia|cti)-l4t-kernel-headers_.*\.deb$' || true)
OOTHDR_MEMBER=$(tar tzf "$CTI_ARCHIVE" | grep -E 'kernel/(nvidia|cti)-l4t-kernel-oot-headers_.*\.deb$' || true)

if [[ -z "$KHDR_MEMBER" || -z "$OOTHDR_MEMBER" ]]; then
   echo -e "${RED}Error: could not find kernel-headers/kernel-oot-headers .deb inside $CTI_ARCHIVE${NC}"
   echo "  Looked for: */kernel/{nvidia,cti}-l4t-kernel-{headers,oot-headers}_*.deb"
   exit 1
fi

if [[ "$KHDR_MEMBER" == *$'\n'* || "$OOTHDR_MEMBER" == *$'\n'* ]]; then
   echo "Error: ambiguous CTI header packages in $CTI_ARCHIVE" >&2
   exit 1
fi

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

echo -e "${BLUE}Extracting .deb members from archive...${NC}"
tar xzf "$CTI_ARCHIVE" -C "$TMP" "$KHDR_MEMBER" "$OOTHDR_MEMBER"

# Feature probes depend on the exact extracted kernel configuration.
rm -rf "$DEST/cti-kdir" "$DEST/cti-oot-headers" "$DEST/conftest"
mkdir -p "$DEST/cti-kdir" "$DEST/cti-oot-headers"

echo -e "${BLUE}Extracting kernel-headers...${NC}"
dpkg-deb -x "$TMP/$KHDR_MEMBER" "$DEST/cti-kdir"

echo -e "${BLUE}Extracting kernel-oot-headers...${NC}"
dpkg-deb -x "$TMP/$OOTHDR_MEMBER" "$DEST/cti-oot-headers"

# Validate both layouts: 36.x linux-jammy/kernel-source + nvidia-oot,
# and 39.x linux-noble + nvidia-public. An incomplete extraction is an error.
python3 "$ROOT_DIR/tools/cti_headers.py" "$DEST"
sha256sum "$CTI_ARCHIVE" > "$DEST/archive.sha256"
printf '%s\n' "$(basename "$CTI_ARCHIVE")" > "$DEST/archive.name"
echo "Done. l4t_build.sh reads these headers directly from $DEST."
