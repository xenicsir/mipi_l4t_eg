#!/bin/bash

# Integration-only packages preserve the board vendor's camera graph. Generic
# MIPI overlays must not replace an existing board-specific configuration.
if [[ -r /etc/eg-camera-configuration ]] && grep -qx manual /etc/eg-camera-configuration; then
    echo "This package requires a board-specific camera Device Tree; automatic EG overlays are unavailable." >&2
    exit 1
fi

# Camera database: camera_name -> MIPI lane overlay suffix (empty = no overlay needed)
#
# Spell each camera ONCE, in its canonical form. What the user types is matched
# case-insensitively by _canonical_camera(), so "ilumos", "iLumos" and "ILUMOS"
# all resolve to the [iLumos] entry -- no need for a lowercase twin per camera,
# which is how the earlier duplicated entries came about and how they drifted
# (CAMERA_X4 had them commented out one way, CAMERA_GREY_ONLY the other).
#
# One entry per camera, so this table doubles as the list shown to the user.
declare -A CAMERA_LANES=(
	[Dione]=""
	[MicroCube]="EC_1_lane"
	[SmartIR640]="EC_2_lanes"
	[Crius1280]="EC_2_lanes"
	[iLumos]="iLumos"
	[Microlynx]="Microlynx"
	[Ocelot]="Ocelot"
)

# Obsolete names, kept working for backward compatibility and mapped to the
# camera they used to designate. Not case variants (those are handled on their
# own): these are former product names still used in existing scripts and
# notes. Deliberately absent from "Supported cameras" -- the list advertises the
# current name only, one line per camera, while an old script keeps running.
declare -A CAMERA_ALIASES=(
	[MicroCube640]="MicroCube"      # obsolete name for MicroCube
	[Titan]="Ocelot"
)

# Cameras that only ever stream 14/16-bit greyscale (no RGB or YUV mode)
declare -A CAMERA_GREY_ONLY=(
	[iLumos]=1
	[Microlynx]=1
	[Ocelot]=1
)

# Cameras requiring x4 MIPI lanes
declare -A CAMERA_X4=(
#   [iLumos]=1
)

# Cameras this package actually ships, from /etc/eg_cameras (generated at build
# time from eg_config.yaml). A camera can be built and installed yet disabled
# in this package, for example when development is on hold or a mode has not
# been validated. The manifest applies that availability setting on the target.
#
# No manifest means no restriction: an older package, or a hand-assembled
# rootfs, must keep working exactly as before rather than refuse every camera.
EG_CAMERA_MANIFEST="${EG_CAMERA_MANIFEST:-/etc/eg_cameras}"
ENABLED_CAMERAS=""
if [[ -r "$EG_CAMERA_MANIFEST" ]]; then
	ENABLED_CAMERAS=$(sed -n 's/^ENABLED=//p' "$EG_CAMERA_MANIFEST" | head -1)
fi

# Resolve user input to the canonical spelling used by the tables above: any
# capitalisation, and any alternate name. Everything downstream -- lane lookup,
# grey-only and x4 restrictions, manifest check, messages -- then works on that
# single spelling, so an alias can never take a different path from the camera
# it names. Prints nothing and returns 1 when the camera is unknown.
_canonical_camera() {
	local want="${1,,}" name
	for name in "${!CAMERA_LANES[@]}"; do
		if [[ "${name,,}" == "$want" ]]; then
			printf '%s' "$name"
			return 0
		fi
	done
	for name in "${!CAMERA_ALIASES[@]}"; do
		if [[ "${name,,}" == "$want" ]]; then
			printf '%s' "${CAMERA_ALIASES[$name]}"
			return 0
		fi
	done
	return 1
}

# Is <canonical name> shipped in this package? Always called with the output of
# _canonical_camera(), so the manifest only ever needs the canonical names that
# eg_config.yaml carries -- no alias handling here.
_camera_enabled() {
	[[ -z "$ENABLED_CAMERAS" ]] && return 0     # no manifest: everything allowed
	local cam
	for cam in $ENABLED_CAMERAS; do
		[[ "${cam,,}" == "${1,,}" ]] && return 0
	done
	return 1
}

# Only advertise what this package ships -- a disabled camera must not show up
# in the usage message either. Aliases are intentionally left out: one line per
# camera, not per accepted spelling.
_supported_camera_list() {
	local name out=()
	for name in "${!CAMERA_LANES[@]}"; do
		_camera_enabled "$name" && out+=("$name")
	done
	# paste -sd takes a LIST of delimiters and cycles through them, so ', '
	# would alternate comma and space between entries. Join on a single
	# character, then space it out.
	printf '%s\n' "${out[@]}" | sort | paste -sd, | sed 's/,/, /g'
}

SUPPORTED_CAMERAS=$(_supported_camera_list)

DEFAULT_CAMERA="Dione"

# Ports left unnamed on the command line fall back to DEFAULT_CAMERA, which
# would quietly configure a camera the package no longer ships. Fail loudly
# instead: this can only happen through an eg_config.yaml edit, and the person
# who made it is the one who needs to hear about it.
if ! _camera_enabled "$DEFAULT_CAMERA"; then
	echo "Error: the default camera ($DEFAULT_CAMERA) is not available in this package." >&2
	echo "Set DEFAULT_CAMERA to one of: $SUPPORTED_CAMERAS" >&2
	exit 1
fi

usage() {
	echo "Usage: $(basename "$0") [<port/camera_type>] ..."
	echo ""
	echo "Configure Exosens camera device tree overlays on Jetson boards."
	echo ""
	echo "Arguments:"
	echo "  port/camera_type  Pair of port number and camera type separated by '/'"
	echo ""
	echo "Without arguments, all detected ports are configured with $DEFAULT_CAMERA."
	echo ""
	echo "Supported cameras: $SUPPORTED_CAMERAS"
	echo ""
	echo "Examples:"
	echo "  $(basename "$0")                                              # all ports with $DEFAULT_CAMERA"
	echo "  $(basename "$0") 0/Dione"
	echo "  $(basename "$0") 0/MicroCube 1/SmartIR640"
	echo "  $(basename "$0") 0/Dione 1/MicroCube 2/SmartIR640 3/Crius1280"
}

if [[ "$1" == "-h" || "$1" == "--help" ]]; then
	usage
	exit 0
fi

# Returns 0 (true) if any node matching PATTERN is active in the given DTB file.
# A node is considered active if it does not have an explicit status = "disabled".
# Per the DT spec, absence of status property means "okay" (active).
# Usage: _camera_node_active_in_dtb <dtb_file> <node_pattern>
# Example: _camera_node_active_in_dtb merged.dtb "rbpcv2_imx219"
_camera_node_active_in_dtb() {
    local dtb="$1"
    local pattern="$2"
    command -v dtc &>/dev/null || return 1
    dtc -I dtb -O dts "$dtb" 2>/dev/null | awk -v pat="$pattern" '
        $0 ~ (pat "[^{]*{") { p=1; d=1; disabled=0 }
        p && $0 !~ pat && /{/ { d++ }
        p && /status = "disabled"/ { disabled=1 }
        p && /}/ { d--; if (d<=0) { if (!disabled) found=1; p=0 } }
        END { exit !found }
    '
}

# Returns 0 (true) if any live /proc/device-tree node matching GLOB exists and
# is NOT disabled. Mere existence isn't enough: our own eg-cams overlays
# always define the alternate-sensor slots (imx219/imx477/ilumos/...) sharing
# a port with Dione/EC, just disabled unless explicitly selected — so a naive
# existence check flags a false conflict on every board, harmless only where
# the disable-imx219/477 overlay's hardcoded target path happens to still
# resolve (cam_i2cmux carriers). On a carrier with a different I2C topology
# (e.g. Hadron DM's tca9540 chip mux) that overlay targets a path that no
# longer exists post-merge, and fdtoverlay fails outright instead of no-op'ing.
# Usage: _live_node_active <node_glob>
# Example: _live_node_active "rbpcv2_imx219*"
_live_node_active() {
    local glob="$1"
    local d status
    for d in $(find -L /proc/device-tree -iname "$glob" -type d 2>/dev/null); do
        # An absent status property means available in the device tree.
        status=""
        if [[ -r "$d/status" ]]; then
            status=$(tr -d '\0' < "$d/status")
        fi
        [[ "$status" != "disabled" ]] && return 0
    done
    return 1
}

if [[ -n "$EG_FORCE_BOARD" ]]; then
	BOARD="$EG_FORCE_BOARD"
elif grep -q "dsboard-ornxs" /boot/extlinux/extlinux.conf 2>/dev/null; then
	# A dsboard-ornxs overlay is already active — stay on Forecr config
	# regardless of what detect_jetson_board.sh returns (e.g. p3767-0005 with
	# no Forecr DTB in QSPI will wrongly return nvidia/p3768 without this check).
	BOARD="dsboard-ornxs"
elif grep -q "cti-eg-cams-dione" /boot/extlinux/extlinux.conf 2>/dev/null; then
	# Same rationale as dsboard-ornxs above — if the Hadron DM overlay is
	# already active, stay on it even if hardware detection were to fail.
	BOARD="hadron-dm"
else
	BOARD=$(detect_jetson_board.sh --short)
fi

TEGRA_SOC=$(detect_jetson_board.sh --json 2>/dev/null | grep -oP '"tegra":\s*"\K[^"]+')

# Detect number of camera ports from device tree
CAMERA_PORTS=$(detect_jetson_board.sh --camera-ports 2>/dev/null)
if [[ -z "$CAMERA_PORTS" || "$CAMERA_PORTS" -eq 0 ]] 2>/dev/null; then
	echo "Warning: could not detect camera port count, defaulting to 8"
	CAMERA_PORTS=8
fi
MAX_PORT=$(( CAMERA_PORTS - 1 ))

# Remember whether the caller passed explicit ports (default expansion deferred until
# after 2-port detection, so MAX_PORT reflects the board's actual capabilities).
_default_all_ports=0
[[ $# -eq 0 ]] && _default_all_ports=1

case "$BOARD" in
  dsboard-*|milboard-*|raiboard-*)
	  echo "Forecr board detected: $BOARD"
	  ;;
  seeed-recomputer-j4012)
	  echo "Seeed Studio reComputer J4012 detected: CAM0 lane swap corrected on carrier"
	  ;;
  hadron-dm)
	  echo "Connect Tech board detected: $BOARD"
	  ;;
  nvidia-*)
	  echo "Nvidia official board"
	  ;;
  connecttech-*|auvidea-*)
	  echo "Third-party board: $BOARD"
	  ;;
esac

# Select base overlay name
if [[ x$BOARD == xdsboard-ornxs ]]; then
   base_devicetree="Exosens Cameras for DSBOARD-ORNXS"
elif [[ x$BOARD == xseeed-recomputer-j4012 ]]; then
   base_devicetree="Exosens Cameras - CAM0 lane swap"
elif [[ x$BOARD == xhadron-dm ]]; then
   base_devicetree="Exosens Cameras for Connect Tech Hadron DM"
else
   base_devicetree="Exosens Cameras"
fi

# Resolve the primary boot DTB (the base kernel DTB that config-by-hardware.py
# applies overlays to at boot time). On tegra234 boards it is the authoritative
# source for IMX219/IMX477 and channel@N presence — more reliable than the live
# /proc/device-tree which reflects the currently-booted user-custom.dtb.
_primary_dtb=""
if grep -q 'nvidia,tegra234' /proc/device-tree/compatible 2>/dev/null; then
   _primary_dtb=$(awk '/^LABEL primary/{f=1} f && /^[[:space:]]*FDT /{print $2; exit}' \
                  /boot/extlinux/extlinux.conf 2>/dev/null)
fi

# 2-port overlay selection — Auvidea X230D on L4T 35.1 ships a kernel DTB that
# only exposes NVCSI channels 0 and 1 (csi_chan0_port0/1, csi_chan1_port0/1 in
# __symbols__). Using the regular 4-port overlay would silently fail at
# fdtoverlay time (FDT_ERR_NOTFOUND on csi_chan{2,3}_port* phandles).
# Gate: "Exosens Cameras" base + the 2ports DTBO is installed + channel@2 absent
# in the primary boot DTB.
if [[ $base_devicetree == "Exosens Cameras" ]] && \
   [[ -n "$_primary_dtb" ]] && \
   [[ -f "/boot/tegra234-p3737-camera-eg-cams-dione-2ports.dtbo" ]] && \
   command -v fdtget >/dev/null 2>&1 && \
   ! fdtget "$_primary_dtb" /host1x@13e00000/nvcsi@15a00000/channel@2 reg >/dev/null 2>&1 && \
   ! fdtget "$_primary_dtb" /bus@0/host1x@13e00000/nvcsi@15a00000/channel@2 reg >/dev/null 2>&1; then
   base_devicetree="Exosens Cameras - 2 ports"
   MAX_PORT=1
fi

# Default all-ports expansion — done here so MAX_PORT reflects 2-port detection above.
if [[ $_default_all_ports -eq 1 ]]; then
   args=()
   for port in $(seq 0 $MAX_PORT); do
      args+=("$port/$DEFAULT_CAMERA")
   done
   set -- "${args[@]}"
fi

# IMX219/IMX477 conflict detection — all boards
# Cache jetson-io overlay list once (avoid multiple sudo calls)
disable_imx219_arg=""
disable_imx477_arg=""
_jetson_io_overlays=$(sudo /opt/eg/jetson-io/config-by-hardware.py -l 2>/dev/null)

# jetson-io header index of the CSI camera connector — NOT necessarily "2".
# Nvidia devkit / Forecr boards expose 2 headers (40-pin GPIO + CSI connector
# as header 2); Connect Tech Hadron DM exposes only the CSI connector, as the
# board's sole header (header 1). Detect it from the "-l" listing instead of
# hardcoding "2", so both layouts work.
HEADER_IDX=$(echo "$_jetson_io_overlays" | grep -oP '^Header \K[0-9]+(?=.*CSI Connector)' | head -1)
[[ -z "$HEADER_IDX" ]] && HEADER_IDX=2

# IMX219/IMX477 detection: check both the live DT and the primary boot DTB.
# The live DT may not reflect active nodes if a previous user-custom.dtb already
# disabled them; the kernel DTB is the authoritative source for what will be in
# the new merged DTB.
_imx219_active=0
_imx477_active=0
if _live_node_active "rbpcv2_imx219*"; then
   _imx219_active=1
fi
if [[ -n "$_primary_dtb" ]] && _camera_node_active_in_dtb "$_primary_dtb" "rbpcv2_imx219"; then
   _imx219_active=1
fi
if [[ $_imx219_active -eq 1 ]]; then
   # In 2-port mode the 2ports DTBO already folds the IMX219 disable for
   # cam0/cam1 directly into its fragments — a separate disable-imx219 DTBO
   # would target cam2/cam3 paths that don't exist on the 2-channel kernel DTB
   # and would fail fdtoverlay with FDT_ERR_NOTFOUND.
   if [[ $base_devicetree != "Exosens Cameras - 2 ports" ]] && \
      echo "$_jetson_io_overlays" | grep -q "Exosens Cameras. Disable imx219"; then
      disable_imx219_arg="$HEADER_IDX=Exosens Cameras. Disable imx219"
   fi
fi

if _live_node_active "rbpcv3_imx477*"; then
   _imx477_active=1
fi
if [[ -n "$_primary_dtb" ]] && _camera_node_active_in_dtb "$_primary_dtb" "rbpcv3_imx477"; then
   _imx477_active=1
fi
if [[ $_imx477_active -eq 1 ]]; then
   if echo "$_jetson_io_overlays" | grep -q "Exosens Cameras. Disable imx477"; then
      disable_imx477_arg="$HEADER_IDX=Exosens Cameras. Disable imx477"
   fi
fi

dtboarg=()

for arg in "$@"; do
	if [[ "$arg" != */* ]]; then
		echo "Error: invalid argument '$arg'. Expected format: port_number/camera_type"
		echo ""
		usage
		exit 1
	fi

	port_number="${arg%%/*}"
	camera_type="${arg#*/}"

	if [[ ! "$port_number" =~ ^[0-9]+$ ]] || [[ "$port_number" -gt "$MAX_PORT" ]]; then
		echo "Error: invalid port number '$port_number' (from argument '$arg'). Must be 0-$MAX_PORT."
		exit 1
	fi

	if [[ $base_devicetree == "Exosens Cameras - 2 ports" ]] && [[ "$port_number" -ge 2 ]]; then
		echo "Error: port $port_number is not available on this board. Only CAM0 and CAM1 are supported on this L4T version."
		exit 1
	fi

	# Accept any capitalisation, then work with the canonical spelling from here
	# on so every lookup below (lanes, grey-only, x4, manifest) agrees.
	if ! camera_type=$(_canonical_camera "$camera_type"); then
		echo "Error: unknown camera type '${arg#*/}' (from argument '$arg')."
		echo "Supported cameras: $SUPPORTED_CAMERAS"
		exit 1
	fi

	# Disabled in this package -- distinct from the SoM
	# restriction below, which is a hardware impossibility rather than a
	# decision. Keep the two messages apart: one may change tomorrow, the
	# other never will.
	if ! _camera_enabled "$camera_type"; then
		echo "Error: $camera_type is not available in this package."
		echo "Supported cameras: $SUPPORTED_CAMERAS"
		exit 1
	fi

	# These cameras only ever stream Y14 or Y16, and the T210/T186 VI has no 14- or
	# 16-bit greyscale memory format, so no overlay is built for them there.
	if [[ -n "${CAMERA_GREY_ONLY[$camera_type]+x}" ]] && \
	   [[ "$TEGRA_SOC" == "t210" || "$TEGRA_SOC" == "t186" ]]; then
		echo "Error: $camera_type is not supported on this SoM ($TEGRA_SOC): it streams"
		echo "only 14/16-bit greyscale, which the video input of this chip cannot store."
		exit 1
	fi

	# x4 cameras on port 0 require proper CSI0_CLK routing (Forecr boards only)
	if [[ -n "${CAMERA_X4[$camera_type]+x}" ]] && [[ "$port_number" -eq 0 ]]; then
		case "$BOARD" in
			dsboard-*|milboard-*|raiboard-*)
				;; # Forecr boards support x4 on port 0 (CSI0_CLK correctly routed)
			*)
				echo "Error: $camera_type requires 4 MIPI lanes (x4) which is not supported on port 0 of $BOARD."
				echo "On Nvidia devkit, CAM0 (J20) has a lane swap and uses CSI1_CLK, limiting it to x2."
				echo "Use port 1 (CAM1/J21) which supports x4 via CSI2_CLK."
				exit 1
				;;
		esac
	fi

	lanes="${CAMERA_LANES[$camera_type]}"
	if [[ -n "$lanes" ]]; then
		# Hadron DM's real PCA9540 I2C mux needs its own EC overlay variant
		# (different target-path than the plain cam_i2cmux one — see
		# tegra234-p3767-camera-p3768-cti-eg-cam*-ec-*.dts), selected via a
		# distinct overlay-name so jetson-io doesn't ambiguously match both.
		if [[ x$BOARD == xhadron-dm ]]; then
			dtboarg+=("$HEADER_IDX=Exosens Cameras for Connect Tech Hadron DM. CAM$port_number:$lanes")
		else
			dtboarg+=("$HEADER_IDX=Exosens Cameras. CAM$port_number:$lanes")
		fi
	fi

    echo "Port number : $port_number"
    echo "Camera type : $camera_type"

done

for (( i=0; i<${#dtboarg[@]}; i++ )); do
	echo overlay ${dtboarg[$i]}
done

# Upgrade to global DTBO on tegra234 when no per-port cam overlays are needed
# and no Disable overlay is needed. The global DTBO uses NVIDIA global NVCSI
# endpoint numbering (endpoint@2 in channel@1, etc.) — compatible with stock
# NVIDIA 35.x and Auvidea 35.4.1+ base DTBs when configuration is Dione-only.
# Per-port cam DTBOs (cam1-ilumos, cam2-ec-*, …) target endpoint@0 (per-channel
# numbering) and would fail fdtoverlay against a global base. Skip the upgrade
# whenever any per-port cam DTBO will be applied.
if [[ $base_devicetree == "Exosens Cameras" ]] && \
   [[ ${#dtboarg[@]} -eq 0 ]] && \
   [[ -z "$disable_imx219_arg" ]] && [[ -z "$disable_imx477_arg" ]] && \
   grep -q 'nvidia,tegra234' /proc/device-tree/compatible 2>/dev/null && \
   [[ -f "/boot/tegra234-p3737-camera-eg-cams-dione-global.dtbo" ]]; then
   base_devicetree="Exosens Cameras (global)"
fi

cmd="python /opt/eg/jetson-io/config-by-hardware.py -n"

# Build command arguments dynamically
cmd_args=("$HEADER_IDX=$base_devicetree")
[[ -n "$disable_imx219_arg" ]] && cmd_args+=("$disable_imx219_arg")
[[ -n "$disable_imx477_arg" ]] && cmd_args+=("$disable_imx477_arg")
cmd_args+=("${dtboarg[@]}")

# Debug: Show all command arguments
#echo "Number of arguments: ${#cmd_args[@]}"
#for (( i=0; i<${#cmd_args[@]}; i++ )); do
#	echo "  cmd_args[$i] : ${cmd_args[$i]}"
#done

# Execute the command with all arguments
# Capture output and errors
output=$(sudo $cmd "${cmd_args[@]}" 2>&1)
exit_code=$?

# Display captured output (including errors)
echo "$output"

# Check if execution failed
if [ $exit_code -ne 0 ]; then
    echo "Error: Failed to configure camera device tree." >&2
    echo "Exit code: $exit_code" >&2
    exit $exit_code
fi

# Verify the DTB file was actually created (35.x / fdtoverlay-on-apply path)
dtb_file=$(echo "$output" | sed -n 's/Configuration saved to \(.*\)\./\1/p')
if [ -n "$dtb_file" ] && [ ! -f "$dtb_file" ]; then
    echo "Error: DTB file was not created despite success message." >&2
    echo "Expected file: $dtb_file" >&2
    echo "This usually indicates a permission issue with /boot directory." >&2
    echo "Try running: sudo ls -ld /boot" >&2
    exit 1
fi

# 35.x T234 p3737 (AGX Orin): remove NVCSI extra endpoints from the IMX
# reference design that break the EG configuration.
#
# On base DTBs with NVIDIA "global" endpoint numbering (NVIDIA std, Auvidea
# X230 35.4.1+), each NVCSI channel@N/ports/port@X contains an extra
# endpoint from the IMX reference design alongside the EG endpoint@{0,1}
# created by our overlays.
#
# port@1 side: endpoint@{3,5,7} are ORPHANED — their remote-endpoint phandles
#   pointed to /tegra-capture-vi/ports/port@{1,2,3}/endpoint but our DTSI
#   common redefines those VI nodes as rbpcv2_vi_in{1,2,3}, so DTC drops the
#   original phandles. At runtime, v4l2_fwnode_parse_link fails on them ->
#   tegra_vi_graph_build_one returns error -> subdev probe fails with -EIO.
#
# port@0 side: endpoint@{2,4,6} have valid (but disabled) remote-endpoints.
#   However, the CSI driver (csi.c:803) iterates ALL children of port@0
#   WITHOUT checking 'status', so chan->port[0] gets overwritten by the last
#   endpoint's port-index. With endpoint@{2,4,6} present (port-index=2/2/3),
#   our endpoint@0 port-index (6/4/2) is lost -> wrong csi_port -> wrong
#   stream_id -> "VI channel not found" at stream_open -> 2.5s timeout.
#
# No-op on base DTBs with per-channel numbering (Auvidea X230 35.1/35.3.1)
# where these endpoints don't exist. fdtoverlay cannot /delete-node/ inside
# a target-path="/" fragment, so we post-process the merged DTB here.
#
# p3768 (Orin NX/Nano) MUST be excluded: its base DTB puts the IMX219_csi_in1
# reference at channel@1/port@0/endpoint@2 (NVIDIA global numbering, same as
# p3737), BUT our cams-dione overlay repurposes THAT node for Dione CAM1
# (keeping the phandle so sensor↔NVCSI references stay valid). Deleting it
# would strand xenics_dione_ir_c@0e's remote-endpoint phandle.
#
# "Exosens Cameras (global)" base (used on 35.1/35.3.1 p3737 when no per-port
# or disable overlay is needed) also uses endpoint@{2,4,6} as the EG endpoints
# (not IMX orphans), so the deletion would strand the Dione CAM1/CAM2/CAM3
# sensor references. The orphan-IMX-endpoint bug only affects the non-global
# base on 35.4.1+ where EG endpoints live at endpoint@0 and @{2,4,6} are the
# leftover IMX reference endpoints that must be pruned.
if [ -n "$dtb_file" ] && [ -f "$dtb_file" ] && command -v fdtput >/dev/null 2>&1 && \
   command -v fdtget >/dev/null 2>&1 && \
   fdtget "$dtb_file" / compatible 2>/dev/null | grep -q 'p3737' && \
   [[ "$base_devicetree" != *"global"* ]]; then
    _nvcsi_prefix="/host1x@13e00000/nvcsi@15a00000"
    for _ep_path in \
        "${_nvcsi_prefix}/channel@1/ports/port@0/endpoint@2" \
        "${_nvcsi_prefix}/channel@2/ports/port@0/endpoint@4" \
        "${_nvcsi_prefix}/channel@3/ports/port@0/endpoint@6" \
        "${_nvcsi_prefix}/channel@1/ports/port@1/endpoint@3" \
        "${_nvcsi_prefix}/channel@2/ports/port@1/endpoint@5" \
        "${_nvcsi_prefix}/channel@3/ports/port@1/endpoint@7"; do
        sudo fdtput -r "$dtb_file" "$_ep_path" 2>/dev/null || true
    done
fi

# 35.x: check for active IMX219/IMX477 nodes in the merged DTB
if [ -n "$dtb_file" ] && [ -f "$dtb_file" ]; then
    if _camera_node_active_in_dtb "$dtb_file" "rbpcv2_imx219"; then
        echo "" >&2
        echo "Error: IMX219 camera node(s) are still active in the merged device tree." >&2
        echo "Exosens cameras may not work correctly." >&2
        echo "The 'Exosens Cameras. Disable imx219' overlay is not configured for this board." >&2
        exit 1
    fi
    if _camera_node_active_in_dtb "$dtb_file" "rbpcv3_imx477"; then
        echo "" >&2
        echo "Error: IMX477 camera node(s) are still active in the merged device tree." >&2
        echo "Exosens cameras may not work correctly." >&2
        echo "The 'Exosens Cameras. Disable imx477' overlay is not configured for this board." >&2
        exit 1
    fi
fi

# In 36.x, jetson-io writes an OVERLAYS line to extlinux.conf and the
# bootloader applies fdtoverlay at boot time — there is no apply-time
# validation.  Perform a dry-run fdtoverlay check here so that a corrupt
# or incompatible DTBO is caught before the next reboot.
if echo "$output" | grep -q "extlinux.conf to add following DTBO"; then
    extlinux_conf="/boot/extlinux/extlinux.conf"
    base_dtb=$(grep -A30 '^LABEL JetsonIO' "$extlinux_conf" \
               | grep -oP '^\s*FDT\s+\K\S+' | head -1)
    overlays_line=$(grep -A30 '^LABEL JetsonIO' "$extlinux_conf" \
                    | grep -oP '^\s*OVERLAYS\s+\K\S+' | head -1)

    if [[ -z "$base_dtb" || -z "$overlays_line" ]]; then
        echo "Warning: could not parse FDT/OVERLAYS from $extlinux_conf — skipping fdtoverlay check." >&2
    else
        IFS=',' read -ra _dtbos <<< "$overlays_line"
        _tmpout=$(mktemp /tmp/eg_dtcheck_XXXXXX.dtb)
        _errtmp=$(mktemp /tmp/eg_dtcheck_err_XXXXXX.txt)

        echo ""
        echo "Validating DTBOs with fdtoverlay (dry-run)..."
        if fdtoverlay -i "$base_dtb" -o "$_tmpout" "${_dtbos[@]}" 2>"$_errtmp"; then
            # Check for active IMX219/IMX477 nodes in the merged device tree
            if _camera_node_active_in_dtb "$_tmpout" "rbpcv2_imx219"; then
                rm -f "$_tmpout" "$_errtmp"
                echo "" >&2
                echo "Error: IMX219 camera node(s) are still active in the merged device tree." >&2
                echo "Exosens cameras may not work correctly." >&2
                echo "The 'Exosens Cameras. Disable imx219' overlay is not configured for this board." >&2
                exit 1
            fi
            if _camera_node_active_in_dtb "$_tmpout" "rbpcv3_imx477"; then
                rm -f "$_tmpout" "$_errtmp"
                echo "" >&2
                echo "Error: IMX477 camera node(s) are still active in the merged device tree." >&2
                echo "Exosens cameras may not work correctly." >&2
                echo "The 'Exosens Cameras. Disable imx477' overlay is not configured for this board." >&2
                exit 1
            fi
            rm -f "$_tmpout" "$_errtmp"
            echo "fdtoverlay validation: OK"
        else
            _err_msg=$(cat "$_errtmp")
            rm -f "$_tmpout" "$_errtmp"
            echo "" >&2
            echo "ERROR: fdtoverlay validation FAILED!" >&2
            echo "The following DTBOs were written to extlinux.conf but cannot be applied:" >&2
            for _dtbo in "${_dtbos[@]}"; do
                echo "  $_dtbo" >&2
            done
            echo "" >&2
            echo "fdtoverlay error output:" >&2
            echo "$_err_msg" >&2
            echo "" >&2
            echo "WARNING: The system will likely FAIL TO BOOT with this configuration." >&2
            echo "Please fix the invalid DTBO(s) and re-run this script before rebooting." >&2
            echo "The previous extlinux.conf was backed up as: ${extlinux_conf}.jetson-io-backup" >&2
            exit 1
        fi
    fi
fi

