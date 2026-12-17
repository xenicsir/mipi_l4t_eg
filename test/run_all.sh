#!/bin/bash
# Top-level test runner. Runs all 3 phases sequentially:
#
#   P0  Matrix coherence check (host), then the TC358746 C <-> Python
#       equivalence: standalone tc358746_configure.py must compute exactly
#       what the driver's tc358746_calculation.c does.
#       Verifies eg_config.yaml ↔ hardware.yaml ↔ build outputs.
#       Output: test/config/test_matrix.py --check
#
#   P1  Script integration tests (Docker x86)
#       Runs eg_dt_camera_config_set.sh directly with mocked CBH, detect_jetson_board,
#       find, grep, sudo, against real DTBOs from the build tree, across all
#       (version, platform, camera, port, extlinux_state) combinations.
#       Output: test/integration/run_all.sh
#
#   P2  Package install via dpkg-deb -x + maintscripts (Docker x86)
#       For every built .deb, runs preinst/postinst in the same container. Validates
#       preinst version check, vendor detection, postinst default + upgrade paths.
#       Output: test/integration/run_inside_container.sh (chained after P1)
#
#   P3  Real dpkg -i inside aarch64 container (Docker arm64 via qemu)
#       Runs dpkg -i <pkg> natively under aarch64 emulation. Skipped on hosts
#       without qemu-user-static / binfmt_misc for aarch64.
#       Output: test/qemu_install/run_all.sh
#
# Usage:
#   bash test/run_all.sh               # all phases, rebuild containers
#   bash test/run_all.sh --no-build    # all phases, skip container rebuild
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

# Release mode requires ARM64 package execution. Other arguments remain available
# to the existing Docker runners (for example --no-build).
runner_args=()
for arg in "$@"; do
    if [[ "$arg" == "--release" ]]; then
        export EG_RELEASE_TESTS=1
    else
        runner_args+=("$arg")
    fi
done
set -- "${runner_args[@]}"
if [[ "${EG_RELEASE_TESTS:-0}" == "1" ]]; then
    python3 "$SCRIPT_DIR/config/check_release_scope.py"
fi

echo ""
echo "══════════════════════════════════════════════════════════════════════"
echo "  P0 — Matrix coherence (eg_config.yaml ↔ hardware.yaml ↔ .debs)"
echo "══════════════════════════════════════════════════════════════════════"
python3 "$SCRIPT_DIR/config/test_matrix.py" --check

echo ""
echo "══════════════════════════════════════════════════════════════════════"
echo "  TC358746 C ↔ Python equivalence"
echo "══════════════════════════════════════════════════════════════════════"
python3 "$SCRIPT_DIR/config/test_tc358746_equivalence.py"

echo ""
echo "Ocelot driver transactions and shared camera control"
python3 "$SCRIPT_DIR/config/test_ocelot_driver.py"
python3 "$SCRIPT_DIR/config/test_ilumos_driver.py"
python3 "$SCRIPT_DIR/config/test_v4l2_enumeration.py"
python3 "$SCRIPT_DIR/config/test_rgb_memory_formats.py"
python3 "$SCRIPT_DIR/config/test_camera_native_geometry.py"
python3 "$SCRIPT_DIR/config/test_bsp_vendor_features.py"
python3 "$SCRIPT_DIR/config/test_l4t_3922.py"
python3 "$SCRIPT_DIR/config/test_cti_pristine.py"
python3 "$SCRIPT_DIR/config/test_jetson_io_delivery.py"
python3 "$SCRIPT_DIR/config/test_dione_gpio_compat.py"
python3 "$SCRIPT_DIR/config/test_camera_config_helpers.py"
python3 "$SCRIPT_DIR/config/test_camera_pixels.py"
python3 "$SCRIPT_DIR/config/test_camera_regression.py"
python3 "$SCRIPT_DIR/config/test_camera_contract_oracles.py"
python3 "$SCRIPT_DIR/config/test_rt_frame_monitor_backends.py"
python3 "$SCRIPT_DIR/config/test_camera_endurance.py"
python3 "$SCRIPT_DIR/config/test_release_validation.py"
python3 "$SCRIPT_DIR/config/test_deployment_hw_pipeline.py"
python3 "$SCRIPT_DIR/config/test_nvmm_delivery.py"
python3 "$SCRIPT_DIR/config/test_nv_initrd.py"
python3 "$SCRIPT_DIR/config/test_dione_ctrl.py"
python3 "$SCRIPT_DIR/config/test_eg_cam_ctrl.py"
python3 "$SCRIPT_DIR/config/test_enginecore_internal_transport.py"
python3 "$SCRIPT_DIR/config/test_vi_create_buffers.py"
python3 "$SCRIPT_DIR/config/test_vi5_stop_cancel.py"
python3 "$SCRIPT_DIR/config/test_camera_stop_tests.py"
python3 "$SCRIPT_DIR/config/test_gencp_transport.py"
python3 "$SCRIPT_DIR/config/test_gencp_exchange.py"
python3 "$SCRIPT_DIR/config/test_microlynx_chardev.py"

echo ""
echo "══════════════════════════════════════════════════════════════════════"
echo "  DTSI structure verification"
echo "══════════════════════════════════════════════════════════════════════"
python3 "$REPO_ROOT/tools/verify_dtsi_structure.py"

echo ""
echo "══════════════════════════════════════════════════════════════════════"
echo "  Package content verification (check_packages.py)"
echo "══════════════════════════════════════════════════════════════════════"
python3 "$SCRIPT_DIR/integration/check_packages.py"

echo ""
echo "══════════════════════════════════════════════════════════════════════"
echo "  P1 + P2 — Script tests + package install (Docker x86_64)"
echo "══════════════════════════════════════════════════════════════════════"
bash "$SCRIPT_DIR/integration/run_all.sh" "$@"

echo ""
echo "══════════════════════════════════════════════════════════════════════"
echo "  P3 — Real dpkg -i inside aarch64 container (Docker arm64 + qemu)"
echo "══════════════════════════════════════════════════════════════════════"
bash "$SCRIPT_DIR/qemu_install/run_all.sh" "$@"

echo ""
echo "══════════════════════════════════════════════════════════════════════"
echo "  Requested phases completed; review skips and expected failures in the reports."
echo "══════════════════════════════════════════════════════════════════════"
