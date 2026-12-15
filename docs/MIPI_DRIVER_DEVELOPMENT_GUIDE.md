# MIPI Driver Development Guide

This guide covers the common development scenarios for Exosens MIPI camera drivers on NVIDIA Jetson platforms. It provides step-by-step procedures with the exact files to modify.

---

## Table of Contents

- [Architecture Overview](#architecture-overview)
- [Scenario A: Adding a new camera to an existing BSP version](#scenario-a-adding-a-new-camera-to-an-existing-bsp-version)
- [Scenario B: Porting a camera to another existing BSP version](#scenario-b-porting-a-camera-to-another-existing-bsp-version)
- [Scenario C: Porting to a new hardware platform](#scenario-c-porting-to-a-new-hardware-platform)
- [Scenario D: Adding support for a new Nvidia BSP version](#scenario-d-adding-support-for-a-new-nvidia-bsp-version)
- [Scenario E: Adding a PRISTINE_KERNEL vendor (precompiled kernel/nvidia-oot, no source access)](#scenario-e-adding-a-pristine_kernel-vendor-precompiled-kernelnvidia-oot-no-source-access)
- [Reference: Device tree differences between L4T 32+/35.x and 36.x](#reference-device-tree-differences-between-l4t-3235x-and-36x)

---

## Architecture Overview

### Source organization

```
sources/
├── common/                             # Shared across ALL L4T versions
│   ├── Linux_for_Tegra/               # Target scripts (config_set, config_get, etc.)
│   │   ├── rootfs/opt/eg/             # Exosens tools (jetson-io, docs)
│   │   └── rootfs/usr/bin/            # User scripts
│   └── source/
│       ├── hardware_36+/              # Device tree overlays for L4T 36.x+
│       ├── hardware_32+/              # Device tree overlays for L4T 32.x-35.x
│       │   ├── nvidia/platform/t210/porg/kernel-dts/    # Jetson Nano overlays
│       │   ├── nvidia/platform/t19x/jakku/kernel-dts/   # Xavier NX overlays
│       │   ├── nvidia/platform/t23x/concord/kernel-dts/ # AGX Orin 35.x overlays
│       │   ├── nvidia/platform/t23x/p3768/kernel-dts/   # Orin NX/Nano overlays
│       │   └── nvidia/platform/t18x/quill/kernel-dts/   # TX2/TX2i/TX2 NX overlays
│       └── nvidia-oot/               # Camera kernel drivers (.c, .h)
│           └── drivers/media/i2c/     # V4L2 sensor drivers
│
├── <version>/                          # Version-specific files
│   ├── Linux_for_Tegra/               # Generic (Nvidia) boards
│   │   └── source/                    # Kconfig, Makefile, defconfig
│   ├── Linux_for_Tegra_t210/          # SoM-specific (32.x only) — Jetson Nano/porg
│   ├── Linux_for_Tegra_t186/          # SoM-specific (32.x only) — Jetson TX2/quill
│   └── Linux_for_Tegra_<vendor>/      # Vendor-specific additions
│       └── source/                    # Vendor defconfigs, Makefiles, DT
```

### Build system layering and 3-way merge

When running `./l4t_copy_sources.sh -v <version> [-s <som>] [-V <vendor>]`, sources are copied in layers:

1. **Layer 1**: `sources/common/` — shared Exosens files
2. **Layer 2**: `sources/<version>/Linux_for_Tegra/` — version-specific generic files
3. **Layer 3** *(32.x only, when `-s <som>` is given)*: `sources/<version>/Linux_for_Tegra_<som>/` — SoM-specific files (e.g., `Linux_for_Tegra_t186/`, `Linux_for_Tegra_t210/`)
4. **Layer 4** *(vendor only)*: `sources/<version>/Linux_for_Tegra_<vendor>/` — vendor-specific files

The source of truth is always `sources/<version>/` + `sources/common/` — re-running `l4t_copy_sources.sh` on a fresh BSP reproduces the build tree exactly.

When multiple layers modify the same file (e.g., a Makefile), a **3-way merge** is performed using the original Nvidia BSP as the common ancestor. This means:
- **You only need to modify files in `Linux_for_Tegra/` (generic)**. SoM- and vendor-specific Makefiles will automatically inherit additions via the merge.
- Only add files to `Linux_for_Tegra_<som>/` or `Linux_for_Tegra_<vendor>/` when the SoM or vendor needs **different** content (e.g., SoM-specific BSP archives, vendor defconfigs, device trees).

**SoM support (32.x only):** L4T 32.x targets two SoMs via the `-s/--som` flag:
- `t210` — Jetson Nano / porg (tegra210): has device tree overlays
- `t186` — Jetson TX2 / TX2i / TX2 NX (tegra186): has device tree overlays (`tegra186-camera-eg-*`)

Neither SoM supports 14- or 16-bit greyscale: their VI format tables (`vi2_formats.h`, `vi4_formats.h`) carry no such entry; this BSP does not add those formats on L4T 32.x. **Greyscale-only cameras are therefore not supported on 32.x at all** — no overlays, no kernel modules. The 32.x kernel modules are `dione_ir` and `eg-ec-mipi` only.

For L4T 35.x and 36.x, the SoM is always Orin-family and no `-s` flag is needed.

### eg_config.yaml structure

`eg_config.yaml` is the single source of truth for the build system. It contains the following top-level sections:

| Section | Purpose |
|---------|---------|
| `versions` | L4T version registry: `jetpack` version, BSP download URLs, toolchain, vendor list, `platform_ids`, `vendor_soms`, `sources_by_som` |
| `soms` | SoM definitions: display name, supported L4T version families (e.g. `32.x only`) |
| `vendors` | Vendor definitions: list of carriers, default carrier |
| `carriers` | Carrier board definitions: defconfig name, directory suffix |
| `pixel_format_map` | Maps pixel format names (`Y16`, `RGB888`, …) to DT field values (`mode_type`, `pixel_phase`, `csi_pixel_bit_depth`) |
| `platform_restrictions` | Per-platform unsupported formats (e.g. `nano_t210` cannot do `Y16` or `Y14`). A camera whose *every* mode uses a restricted format is not supported on that platform at all: its node must be absent from the platform DTSI, and the deployment matrix shows `not_supported` |
| `dtsi_platforms` | DTSI files to verify: path relative to `sources/common/source/`, `num_cams`, associated `platform_ids`, EC overlay pattern |
| `cameras` | Camera specifications: resolutions, data lanes, modes, DT timing fields (`line_length`, `pix_clk_hz`, …) |

The sensor's CSI-2 RGB888 data type and the V4L2 buffer byte order are separate.
In the EG camera framework, Dione and EngineCore integrations expose AR24/BGRA
by default. For another integration requiring RGBA buffers, set
`exosens,rgb-capture-format = "AB24";` in the sensor node; `"AR24"` selects BGRA.
On L4T 35.x and later, this optional property constrains enumeration and format negotiation for that
camera without removing either packing mode from the platform table. Without
an explicit property, unrelated sensors retain the platform's format selection.
This policy requires the EG-patched camera framework and does not modify a
pristine vendor kernel. Validate byte order with independent known-color inputs,
including the initial capture and explicit format requests.

The EG framework on L4T 35.x and later uses the dimensions detected at probe
for Exosens integrations with fixed native geometry. V4L2 frame-size enumeration
excludes the dimensions of other models sharing the same device tree. Requests
for another size are rejected without changing the active format. EngineCore
and Dione also reject a pixel format different from the active configuration;
Drivers supporting runtime pixel-format selection retain that capability. Enumeration reports the possible camera formats at the detected size, while
`--get-fmt-video` reports the current format. Reconfigure the
camera and reload its driver to establish a new native format. The internal mode
tables retain their original indices because NVCSI uses those indices to read
the matching device-tree timing properties; do not compact these tables to
restrict enumeration. Other sensor integrations retain their scalable modes.


Within a `versions` entry:
- `jetpack` — corresponding JetPack SDK version (e.g. `"6.2.1"`); included in the generated Debian package name as `jp<version>`
- `vendor_soms` — maps each vendor to its list of SoMs (used to enumerate packages for 32.x)
- `sources_by_som` — maps each SoM to its source archive subdirectory (used by `l4t_prepare.sh` to download the correct BSP)

The last four sections feed `tools/verify_dtsi_structure.py`, which cross-checks every DTSI file against the expected modes and DT field values on every build.

`pixel_format_map` and `platform_restrictions` are global and version-independent. `dtsi_platforms` and `cameras` are also global — they describe the shared DTSI files in `sources/common/source/`, not per-version files.

After any scenario that adds or validates camera support, update `deployment_matrix_data.yaml` to record `tested` entries for the verified (platform, camera, L4T version) combinations. Until then, the deployment matrix shows ⚠️ `theoretically_supported` for combinations derived from `platform_ids`.

### Device tree file conventions

| Element | L4T 32.x/35.x | L4T 36.x |
|---------|---------------|----------|
| Common source | `sources/common/source/hardware_32+/` | `sources/common/source/hardware_36+/` |
| DT path (Orin NX/Nano) | `.../platform/t23x/p3768/kernel-dts/` | `.../t23x/nv-public/overlay/` |
| Common DTSI | `tegra234-p3767-camera-common-eg-cams-dione.dtsi` | Same filename |
| Per-camera overlays | `tegra234-p3767-camera-p3768-eg-cam<N>-<camera>.dts` | Same naming convention |
| Forecr variant DTS | `tegra234-p3767-camera-dsboard-ornxs-eg-cams-dione.dts` | Same naming convention |

The Forecr variant DTS defines `DSBOARD_ORNXS` before including the common DTSI, enabling conditional sections for Forecr hardware.

---

## Scenario A: Adding a new camera to an existing BSP version

This scenario covers adding an entirely new camera type — called "NewCam" throughout this
section — that has never been supported.

### Step 1: Kernel driver

Create the V4L2 sensor driver in `sources/common/source/nvidia-oot/drivers/media/i2c/<camera>.c`.

The driver must:
- Register with a unique compatible string (e.g., `"exosens,newcam"`)
- Implement V4L2 subdev operations via the tegracam framework
- Expose sysfs attributes for `eg_dt_camera_config_get.sh`:
  - `model` — camera model name
  - `serial_number` — camera serial number
  - `resolution` — native resolution (e.g., "1024x128")
  - `pixel_format` — pixel format string (e.g., "'Y16 ' (16-bit Greyscale)")

Use an existing driver as template: `dione_ir.c` (I2C register access) or `eg_ec_mipi_src.c`
(EngineCore). Other sensor drivers in `media/i2c` cover further transports — GenCP over I2C
among them — if the new camera needs one.

For GenCP control, see [the camera control ABI and transport extension guide](GENCP_CONTROL_INTERFACE.md).
It describes atomic transactions on the existing character device, per-camera
state and transport callbacks. A reference SDK packet client is provided in
[`tools/xeneth`](../tools/xeneth/README.md).

### Step 2: Driver build integration (per version)

**For L4T 36.x (out-of-tree build):**

Modify `sources/<version>/Linux_for_Tegra/source/nvidia-oot/drivers/media/i2c/Makefile`:

```makefile
# Single-file driver:
obj-m += <camera>.o

# Multi-file driver (e.g., with GenCP library):
<camera>-objs := <camera>_core.o gencp-over-i2c/libunio.o gencp-over-i2c/gencp_transport.o gencp-over-i2c/gencp_common.o gencp-over-i2c/gencp_client.o
obj-m += <camera>.o
```

Add inside the `ifdef CONFIG_MEDIA_SUPPORT` block, alongside existing drivers (dione_ir, eg-ec-mipi).

**For L4T 32.x/35.x (in-tree build):**

Three files to modify in `sources/<version>/Linux_for_Tegra/source/public/kernel/nvidia/drivers/media/i2c/`:

1. **Kconfig** — add config entry:
   ```
   config VIDEO_<CAMERA>
       tristate "<Camera> MIPI camera support"
       depends on I2C && VIDEO_V4L2 && VIDEO_V4L2_SUBDEV_API
       select V4L2_FWNODE
       help
           V4L2 sensor driver for Exosens <Camera> MIPI cameras.
   ```

2. **Makefile** — add build rule:
   ```makefile
   obj-$(CONFIG_VIDEO_<CAMERA>) += <camera>.o
   # or for multi-file:
   <camera>-objs := <camera>_core.o gencp-over-i2c/libunio.o ...
   obj-$(CONFIG_VIDEO_<CAMERA>) += <camera>.o
   ```

3. **defconfig** — enable the module in `sources/<version>/Linux_for_Tegra/source/public/kernel/kernel-5.10/arch/arm64/configs/defconfig`:
   ```
   CONFIG_VIDEO_<CAMERA>=m
   ```
   Also enable in all vendor-specific defconfigs (e.g., `dsboard_ornx_defconfig`, `milboard_ornx_defconfig`, etc.) in `Linux_for_Tegra_<vendor>/`.

> **Kernel API compatibility (32.x — kernel 4.9):** The 32.x kernel (4.9) does not have `timer_setup()` / `from_timer()` (added in kernel 4.15). If a driver uses these timer APIs, guard them with:
> ```c
> #include <linux/version.h>
> #if LINUX_VERSION_CODE >= KERNEL_VERSION(4, 15, 0)
>     timer_setup(&t, cb, 0);
> #else
>     setup_timer(&t, cb, (unsigned long)data);
> #endif
> ```
> The callback signature also differs: `void cb(struct timer_list *t)` for 4.15+, `void cb(unsigned long data)` for older kernels.

### Step 3: Device tree — common DTSI

Add camera sensor nodes to the common DTSI file for each supported hardware family.

For Orin NX/Nano (T23x), the common DTSI files are:
- **L4T 36.x**: `sources/common/source/hardware_36+/nvidia/t23x/nv-public/overlay/tegra234-p3767-camera-common-eg-cams-dione.dtsi`
- **L4T 32.x/35.x**: `sources/common/source/hardware_32+/nvidia/platform/t23x/p3768/kernel-dts/tegra234-p3767-camera-common-eg-cams-dione.dtsi`

Add nodes for **each camera port** (CAM0 and CAM1), inside the `cam_i2cmux` block:
- Under `i2c@0` (CAM0): `<camera>_b@<i2c_addr>` — after existing camera nodes
- Under `i2c@1` (CAM1): `<camera>_c@<i2c_addr>` — after existing camera nodes

Each camera node must define:
- `compatible`, `reg` (I2C address), `status = "disabled"` (enabled by overlay)
- `sensor_model` (for identification)
- One or more `mode` sub-nodes with MIPI configuration
- A `ports/port@0/endpoint` with `port-index`, `bus-width`, and `remote-endpoint`

**Port-index rules:**
- CAM0 on Forecr boards (`#ifdef DSBOARD_ORNXS`): `port-index = <0>`
- CAM0 on Nvidia devkit: `port-index = <1>`
- CAM1 (all boards): `port-index = <2>`

**Special case for x4 cameras on CAM0:** If the camera requires 4 MIPI lanes, the entire CAM0 node must be guarded by `#ifdef DSBOARD_ORNXS`, because the Nvidia devkit CAM0 only supports x2 (due to the CSI lane swap). See [CSI_LANE_AND_POLARITY_SWAP_P3768.md](CSI_LANE_AND_POLARITY_SWAP_P3768.md).

**Endpoint remote-endpoint references:**
- CAM0: `remote-endpoint = <&eg_cams_csi_in0>` (36.x) or `<&csi_in0>` (32.x t186/quill) or `<&rbpcv2_imx219_csi_in0>` (32+/35.x t210/porg)
- CAM1: `remote-endpoint = <&eg_cams_csi_in1>` (36.x) or `<&csi_in1>` (32.x t186/quill) or `<&rbpcv2_imx219_csi_in1>` (32+/35.x t210/porg)

> **Note t186 (quill):** `csi_in0`/`csi_in1` are labels already present in the base DTB `__symbols__` (see [below](#csi-endpoint-remote-endpoint-labels)). Do NOT create new labels for these existing nodes — use the base DTB labels directly.

### Step 4: Device tree — per-port overlays

Create two overlay DTS files per camera, one for each port:

```
tegra234-p3767-camera-p3768-eg-cam0-<camera>.dts   # Port 0
tegra234-p3767-camera-p3768-eg-cam1-<camera>.dts   # Port 1
```

Place them in the same directory as the common DTSI.

The `overlay-name` must follow: `"Exosens Cameras. CAM<N>:<DisplayName>"` (e.g., `"Exosens Cameras. CAM0:NewCam"`).

Each overlay must:
1. Set `bus-width` on the VI capture endpoint
2. Set `bus-width` and `remote-endpoint` on the NVCSI channel endpoint
3. Disable Dione cameras on the same port
4. Enable the new camera node on the same port
5. Update `tegra-camera-platform` module drivernode (devname, proc-device-tree)
6. *(36.x only)* Disable IMX477 and IMX219 on the same port

See the [DT differences reference](#reference-device-tree-differences-between-l4t-3235x-and-36x) for exact target-path formats.

### Step 5: Device tree Makefile (per version)

Add dtbo build targets to the version-specific overlay Makefile:

**L4T 36.x:** `sources/<version>/Linux_for_Tegra/source/hardware/nvidia/t23x/nv-public/overlay/Makefile`

**L4T 32.x/35.x:** `sources/<version>/Linux_for_Tegra/source/public/hardware/nvidia/platform/t23x/p3768/kernel-dts/Makefile`

```makefile
dtbo-y += tegra234-p3767-camera-p3768-eg-cam0-<camera>.dtbo
dtbo-y += tegra234-p3767-camera-p3768-eg-cam1-<camera>.dtbo
```

### Step 6: Target scripts

**`sources/common/Linux_for_Tegra/rootfs/usr/bin/eg_dt_camera_config_set.sh`:**

Add to `CAMERA_LANES`:
```bash
[<Camera>]="<Camera>"
[<camera>]="<Camera>"    # case-insensitive alias
```

If the camera requires x4 MIPI lanes, add to `CAMERA_X4`:
```bash
[<Camera>]=1
[<camera>]=1
```

**`sources/common/Linux_for_Tegra/rootfs/usr/bin/eg_dt_camera_config_get.sh`:**

Add to `CAMERA_DATABASE`:
```bash
"<camera>:<i2c_addr>:<camera>_([a-h])@<i2c_addr>:<DisplayName>:<mipi_lanes>"
```

### Step 7: Build scripts (host)

**`l4t_gen_delivery_package.sh`** — add camera type normalization in postinst:
```bash
*<Camera>*|*<camera>*) cam_type="<Camera>" ;;
```

### Step 8: Update eg_config.yaml

The DTSI verification tool (`verify_dtsi_structure.py`) and the deployment matrix both derive their data from `eg_config.yaml`. Three sections may need updating:

**`pixel_format_map`** — only if the camera uses a pixel format not already listed (e.g., a new raw depth). Add an entry mapping the format name to its DT fields:

```yaml
pixel_format_map:
  <FORMAT>: {mode_type: "raw", pixel_phase: "<phase>", csi_pixel_bit_depth: <N>}
```

**`cameras`** — add a complete entry describing every resolution and mode the camera exposes:

```yaml
cameras:
  <camera_id>:
    name: "<Display Name>"
    dt_node_label_prefix: "<camera>_cam"   # matches label in DTSI: <camera>_cam0, _cam1, …
    resolutions:
      - res: "<W>x<H>"
        active_w: <W>
        active_h: <H>
        data_lanes: <N>
        discontinuous_clk: "no"            # or "yes"
        modes:
          - pixel_format: "<FORMAT>"       # must exist in pixel_format_map
            line_length: <value>
            pix_clk_hz: <value>
```

The CSI (MIPI D-PHY HS) clock shown in the deployment matrix is derived automatically from
`pix_clk_hz`, `data_lanes`, and the format's `csi_pixel_bit_depth` — no field to fill in here.

For EC-based cameras (EngineCore), also add:
```yaml
    ec_overlay_variant: "1-lane"           # or "2-lanes"
    ec_dtsi_mode_labels: [EC_MODE_WxH_FORMAT, …]   # comment labels in the eg_ec node
```

**`dtsi_platforms`** — only if a new DTSI file was created for a new hardware family (Scenario C). For an existing platform, no change is needed here.

Once updated, the next build will run `verify_dtsi_structure.py` automatically and report any mismatch between the DTSI and `eg_config.yaml`. Use `--no-verify-dtsi` to skip this check during active DT development.

### Step 9: Build

```bash
./l4t_make.sh -v <BSP version>

# For 32.x, build once per SoM:
./l4t_make.sh -v 32.7.x -s t210
./l4t_make.sh -v 32.7.x -s t186
```

---

## Scenario B: Porting a camera to another existing BSP version

This is the most common scenario: a camera already works on one L4T version family (e.g., 32+/35.x) and needs to be added to another (e.g., 36.x).

### Prerequisites

- The camera driver exists in `sources/common/source/nvidia-oot/drivers/media/i2c/`
- The camera nodes exist in the common DTSI for the source version
- The camera overlays exist for the source version
- The target scripts already support the camera

### Step 1: Identify what exists and what's missing

Check which files already exist for the camera:

```bash
# Check common DTSI for target version family
grep -l "<camera>" sources/common/source/hardware_36+/.../*.dtsi
grep -l "<camera>" sources/common/source/hardware_32+/.../*.dtsi

# Check overlay DTS files
ls sources/common/source/hardware_36+/.../*<camera>*.dts
ls sources/common/source/hardware_32+/.../*<camera>*.dts

# Check driver Makefile for target version
grep "<camera>" sources/<target_version>/Linux_for_Tegra/source/.../i2c/Makefile
```

### Step 2: Add camera nodes to the target DTSI

Copy the camera node definitions from the source DTSI and adapt them for the target format. See the [DT differences reference](#reference-device-tree-differences-between-l4t-3235x-and-36x) for the exact changes.

Key adaptations when porting from 32+/35.x to 36.x:
- `remote-endpoint`: change from `<&rbpcv2_imx219_csi_in0>` (t210/porg) or `<&csi_in0>` (t186/quill) to `<&eg_cams_csi_in0>` (CAM0); same pattern for CAM1
- The rest of the node properties (modes, lanes, polarity, etc.) remain identical

Insert the new nodes in the `cam_i2cmux` block:
- After `eg_ec_b@16` in `i2c@0` (CAM0)
- After `eg_ec_c@16` in `i2c@1` (CAM1)

### Step 3: Create overlay DTS files for the target version

Copy existing overlays from the source version and adapt target-paths.

Key adaptations when porting from 32+/35.x to 36.x:

| Element | L4T 32+/35.x | L4T 36.x |
|---------|-------------|----------|
| Include | `#include <dt-common/jetson/tegra234-p3767-0000-common.h>` | `#include <dt-bindings/tegra234-p3767-0000-common.h>` |
| CSI target-path | `/host1x@13e00000/nvcsi@...` | `/bus@0/host1x@13e00000/nvcsi@...` |
| I2C target-path | `/cam_i2cmux/i2c@<N>/...` | `/bus@0/cam_i2cmux/i2c@<N>/...` |
| VI target-path | `/tegra-capture-vi/...` | `/tegra-capture-vi/...` *(unchanged)* |
| Camera platform | `/tegra-camera-platform/...` | `/tegra-camera-platform/...` *(unchanged)* |
| devname bus | bus `8` (CAM0), `9` (CAM1) | bus `9` (CAM0), `10` (CAM1) |
| proc-device-tree | `/proc/device-tree/i2c@31e0000/<node>` | `/proc/device-tree/cam_i2cmux/i2c@<N>/<node>` |
| Disable others | Only Dione | Dione + IMX477 + IMX219 |

### Step 4: Add dtbo targets to the Makefile

Add entries to the version-specific overlay Makefile (see [Scenario A Step 5](#step-5-device-tree-makefile-per-version)).

Only modify `Linux_for_Tegra/` (generic). The vendor Makefile entries will be merged automatically.

### Step 5: Add driver to the Makefile

If the driver is not already in the target version's Makefile, add it (see [Scenario A Step 2](#step-2-driver-build-integration-per-version)).

### Step 6: Update Kconfig and defconfig (L4T 32+/35.x only)

This step is required for in-tree kernel builds (32+/35.x). For 36.x (out-of-tree `nvidia-oot`), skip it.

**Kconfig** — add the `config VIDEO_<CAMERA>` entry in:
```
sources/<version>/Linux_for_Tegra/source/public/kernel/nvidia/drivers/media/i2c/Kconfig
```
Insert after the `config VIDEO_DIONE_IR` block:
```kconfig
config VIDEO_<CAMERA>
	tristate "<Camera> MIPI camera support"
	depends on I2C && VIDEO_V4L2 && VIDEO_V4L2_SUBDEV_API
	select V4L2_FWNODE
	help
		This driver supports <Camera> from Exosens.
		To compile this driver as a module, choose M here: the
		module will be called <camera>.
```

**defconfig** — enable the module in:
```
sources/<version>/Linux_for_Tegra/source/public/kernel/kernel-5.10/arch/arm64/configs/defconfig
```
Add after `CONFIG_VIDEO_EG_EC_MIPI=m`:
```
CONFIG_VIDEO_<CAMERA>=m
```

Also add to all vendor defconfigs in `Linux_for_Tegra_<vendor>/source/public/kernel/kernel-5.10/arch/arm64/configs/`:
```
CONFIG_VIDEO_<CAMERA>=m
```

### Step 7: Build

```bash
./l4t_make.sh -v <BSP version>
```

Note: `eg_config.yaml` does not need to be modified for this scenario — the camera is already in `cameras:`, the target DTSI platform is already in `dtsi_platforms:`, and the target version's `platform_ids` already lists the relevant platforms.

---

## Scenario C: Porting to a new hardware platform

This covers adding support for a new SoM / carrier board combination (e.g., a new Forecr board, or a completely new vendor) **that ships full kernel/nvidia-oot source** (i.e. the usual layered-copy + 3-way-merge build applies unchanged). If the vendor instead ships a **precompiled** kernel/nvidia-oot with no source access (so the Exosens `nvidia-oot` framework patches — `camera_common.c`, `sensor_common.c`, `vi5_formats.h`, `channel.c`, … — cannot be applied), see [Scenario E](#scenario-e-adding-a-pristine_kernel-vendor-precompiled-kernelnvidia-oot-no-source-access) instead.

### Step 1: Identify hardware differences

Gather from the carrier board schematics:
- **CSI port mapping**: Which NVCSI bricks are connected to which camera connectors
- **I2C bus**: Which I2C controller connects to the camera, and if there's a MUX (GPIO-controlled)
- **GPIO assignments**: Camera reset, power-down, I2C MUX control pins
- **CSI lane polarity**: Check if there are P/N swaps on the SoM or carrier board (see [CSI_LANE_AND_POLARITY_SWAP_P3768.md](CSI_LANE_AND_POLARITY_SWAP_P3768.md))

### Step 2: Create common device tree files

Copy from an existing platform and adapt to your hardware:

```bash
cd sources/common/source/hardware_36+/nvidia/t23x/nv-public/overlay/
# (or hardware_32+/nvidia/platform/t23x/p3768/kernel-dts/ for L4T 32+/35.x)

# 1. Common DTSI — camera sensor node definitions
cp tegra234-p3767-camera-common-eg-cams-dione.dtsi \
   tegra234-pXXXX-camera-common-eg-cams-dione.dtsi

# Edit to match your hardware:
# - CSI port mappings (port-index)
# - I2C bus numbers in cam_i2cmux
# - GPIO assignments (reset, power-down, I2C MUX control)
# - Clock configurations
# - exosens,probe-timeout-ms (see below)
```

**`exosens,probe-timeout-ms`** — how long the driver keeps retrying its first I2C
access while the camera boots, in milliseconds, on each camera node. This one is
worth a thought when porting, because the right value is a property of *your*
board, not of the camera alone.

A camera needs on the order of a second after power-up before it answers I2C. On
a carrier whose camera rails are wired straight to the board supply, the camera
has been running since power-on and is long ready by the time the driver probes:
the first attempt succeeds and the timeout is never spent. On a carrier that
switches camera power or releases camera reset late — through a GPIO expander,
for instance — the driver can probe within tens of milliseconds of the camera
waking up, and without this margin it never binds.

```dts
exosens,probe-timeout-ms = <2000>;   /* what the shipped device trees carry */
exosens,probe-timeout-ms = <0>;      /* single attempt, no retry */
```

**Absent is the same as `<0>`: one attempt, no retry.** The driver default is
deliberately "no wait", so a device tree that says nothing about the timeout
cannot inflict a silent boot delay on anyone; the value that matters is the one
written in the device tree. The Exosens device trees carry `<2000>`.

The first attempt is never delayed, so raising the value costs nothing on a board
that powers its cameras early — it only bounds how long a boot may be delayed on
one that does not. `tools/verify_dtsi_structure.py` fails the build if a camera
node is missing the property, since the omission is otherwise silent.

2. **Per-camera overlay DTS files**: Copy existing overlays and adapt target-paths for the new hardware:

```bash
# Dione base overlay
cp tegra234-p3767-camera-p3768-eg-cams-dione.dts \
   tegra234-pXXXX-camera-pYYYY-eg-cams-dione.dts

# Per-port overlays for each camera type
cp tegra234-p3767-camera-p3768-eg-cam0-ec-1-lane.dts \
   tegra234-pXXXX-camera-pYYYY-eg-cam0-ec-1-lane.dts
cp tegra234-p3767-camera-p3768-eg-cam0-ec-2-lanes.dts \
   tegra234-pXXXX-camera-pYYYY-eg-cam0-ec-2-lanes.dts
cp tegra234-p3767-camera-p3768-eg-cam1-ec-1-lane.dts \
   tegra234-pXXXX-camera-pYYYY-eg-cam1-ec-1-lane.dts
# ... repeat for every camera type the platform carries
```

3. **Vendor variant DTS** (if needed): Create a file that defines a preprocessor macro before including the common DTSI:

```bash
# Example for a Forecr board
cp tegra234-p3767-camera-dsboard-ornxs-eg-cams-dione.dts \
   tegra234-pXXXX-camera-<board>-eg-cams-dione.dts

# The file defines e.g. DSBOARD_ORNXS before #include of the common DTSI,
# enabling conditional sections (x4 on CAM0, different GPIO, etc.)
```

### Step 3: Create version-specific build files

1. **Add dtbo targets** to the overlay Makefile:

```makefile
# In sources/<version>/Linux_for_Tegra/source/hardware/.../overlay/Makefile
dtbo-y += tegra234-pXXXX-camera-pYYYY-eg-cams-dione.dtbo
dtbo-y += tegra234-pXXXX-camera-pYYYY-eg-cam0-ec-1-lane.dtbo
dtbo-y += tegra234-pXXXX-camera-pYYYY-eg-cam0-ec-2-lanes.dtbo
dtbo-y += tegra234-pXXXX-camera-pYYYY-eg-cam1-ec-1-lane.dtbo
dtbo-y += tegra234-pXXXX-camera-pYYYY-eg-cam1-ec-2-lanes.dtbo
# ... all camera type overlays
```

2. **For vendor boards: build with the VENDOR's defconfig, not NVIDIA's generic one.**
   A vendor that builds its own kernel almost always ships its own defconfig
   (e.g. `dsboard_ornx_defconfig`, `cti_tegra_defconfig`). Building with the
   generic `defconfig` instead produces a kernel that *boots* but behaves
   subtly wrong — the vendor typically enables board-critical drivers as
   **built-in** (`=y`) where the generic config leaves them as modules (`=m`).

   > **CTI Hadron DM configuration:** `cti_tegra_defconfig` sets
   > `BLK_DEV_NVME=y` and `PCIE_TEGRA194_HOST=y` (built-in), whereas the generic
   > `defconfig` sets both to `=m`. Building these root-filesystem drivers as
   > modules requires the initramfs to load them and can delay mounting the
   > NVMe rootfs. AppArmor and Bluetooth configuration can differ as well.
   > Verify boot behavior in addition to camera operation.

   Where the vendor defconfig comes from depends on how its sources arrive:
   - **Vendor ships a defconfig file you commit** (Forecr): put it under
     `Linux_for_Tegra_<vendor>/.../configs/` and reference it by name (Step 3).
     `l4t_build.sh` merges the EG `CONFIG_VIDEO_*` options into it.
   - **Vendor defconfig comes from extracted vendor sources** (CTI non-pristine):
     it is already in the build tree after `--copy-sources` (e.g.
     `arch/arm64/configs/cti_tegra_defconfig`), so just reference it by name.

   ⚠️ **The defconfig is normally PER-CARRIER — keep it that way.** Forecr has
   several boards (dsboard_ornxs, milboard_ornx, raiboard_ornx, …), each a
   distinct carrier with its **own** defconfig; moving that to the vendor level
   would collapse them into one and break the multi-board builds. Do **not**
   make the defconfig a plain per-vendor field.

   The exception is one carrier built by **two vendors that need different
   defconfigs**: CTI's `hadron_dm` is built as `cti` (from vendor sources, has
   `cti_tegra_defconfig`) and as `cti_pristine` (precompiled kernel, headers
   only, **does not** contain that file). Putting `cti_tegra_defconfig` on the
   carrier would break the `cti_pristine` build (missing file). The right shape
   is an **optional per-vendor override that wins over the carrier's defconfig
   only when set** — forecr sets none (stays fully carrier-driven, multi-board
   intact), `cti` sets `cti_tegra_defconfig`, `cti_pristine` sets none (falls
   back to the carrier's generic `defconfig`, which only needs to compile a
   throwaway kernel anyway). See `KERNEL_DEFCONFIG` resolution in
   `l4t_environment.sh`.

3. **Update `eg_config.yaml`** to register the new vendor/carrier board and its DTSI:

```yaml
vendors:
  <vendor>:
    carriers: [<carrier_board>]
    default_carrier: <carrier_board>

carriers:
  <carrier_board>:
    defconfig: <vendor>_defconfig
    dir_suffix: <carrier_board>
```

Add the new platform to `dtsi_platforms` so that `verify_dtsi_structure.py` checks the new DTSI on every build:

```yaml
dtsi_platforms:
  <platform_key>:
    dtsi: "hardware_36+/nvidia/t23x/nv-public/overlay/<common-dtsi-file>.dtsi"
    num_cams: <N>                             # number of camera ports
    platform_ids: [<platform_id>, …]          # links to versions.*.platform_ids
    ec_overlay_cam0_pattern: "hardware_36+/.../tegra234-pXXXX-camera-pYYYY-eg-cam0-ec-{variant}.dts"
```

If the new hardware has format restrictions (e.g., no Y16 support), add an entry to `platform_restrictions`:

```yaml
platform_restrictions:
  <platform_id>:
    unsupported_formats: [Y16]
```

Finally, add the new `platform_id` to the `platform_ids` list of each supported L4T version in `versions:`. This automatically populates `theoretically_supported` cells in the deployment matrix for all cameras on this platform — except cameras ruled out entirely by `platform_restrictions`, which need an explicit `not_supported` entry in `deployment_matrix_data.yaml`.

### Step 4: Update target scripts

- **`eg_dt_camera_config_set.sh`**: If the board uses different x4 lane constraints, update the validation logic
- **`eg_dt_camera_config_get.sh`**: No change needed (camera database is board-independent)

### Step 5: Build

```bash
./l4t_make.sh
```

---

## Scenario D: Adding support for a new Nvidia BSP version

Before changing the support declaration, check the [NVIDIA JetPack archive](https://developer.nvidia.com/embedded/jetpack-archive)
for the exact JetPack/L4T pairing, then check each carrier independently:
[Auvidea firmware](https://auvidea.eu/firmware/),
[Forecr branches and tags](https://github.com/forecr/forecr_xavier_kernel), and
the Connect Tech BSP for CTI carriers. Record the downloaded archive, revision
and checksum. A release for one carrier family does not establish availability
for another carrier from the same vendor. Verify the L4T version inside the BSP
when a download-page label is ambiguous.

### Carrier-source checks before porting

For Forecr, inspect the repository's **branches and tags**, not only its Releases
page. Select the branch matching the exact JetPack/L4T pairing. Keep a clean clone
outside the EG repository (this project uses a sibling `forecr/` directory), and
record its remote URL, branch/tag and full commit ID. Check its kernel/BSP contents;
a download label alone does not establish the version.

After preparing both the NVIDIA generic and Forecr build trees for the new BSP,
extract the vendor delta against that exact pristine NVIDIA version:

```sh
./l4t_prepare.sh -v <L4T_VERSION> -V generic
./l4t_prepare.sh -v <L4T_VERSION> -V forecr -c dsboard_ornxs
./tools/extract_forecr_sources.sh <L4T_VERSION> ../forecr/<MATCHING_FORECR_CLONE>
./l4t_copy_sources.sh -v <L4T_VERSION> -V forecr -c dsboard_ornxs
```

Review the extracted vendor layer and resulting three-way merge before building.
Do not copy the previous vendor layer blindly or manually edit Forecr Makefiles;
the extractor and merge workflow preserve the supplier changes. Keep supplier
clones unchanged so they remain useful comparison references.

For Auvidea, check the exact **carrier/SoM family** on the firmware page and inspect
the downloaded archive's internal L4T references. AGX Orin X230D support cannot be
inferred from an Orin NX/Nano release. Availability adds an explicit carrier/BSP
**target-validation candidate**; it does not by itself require an EG driver change
or prove hardware qualification. Do not assume a JetPack release supports every
patch release. Keep the pending board test separate from software availability.

Handle CTI only for versions explicitly in the current project scope. Adding a
NVIDIA/Forecr version must not automatically copy `cti` or `cti_pristine` support
from a predecessor. Retain existing CTI declarations until a separate port is requested.

The current integration test matrix is generated from `eg_config.yaml` and
`test/config/hardware.yaml`. Add the necessary real fixtures or explicit mappings;
do not maintain an obsolete parallel list in `test/integration/matrix.py`.

Declare a new version only after its sources, build, packaging and applicable
carrier profiles are ready. Regenerate the deployment matrix and the
[release qualification plan](../test/RELEASE_VALIDATION.md) from that declaration.

#### Forecr DSBOARD-ORNXS: JetPack 7.2.2 / L4T 39.2.2

The vendor layer was extracted from
[`forecr_xavier_kernel`, branch `JetPack-7.2.2`](https://github.com/forecr/forecr_xavier_kernel/tree/493bc321c520a8bc6059acfafd050cdb70348d50),
commit `493bc321c520a8bc6059acfafd050cdb70348d50`. Its kernel-noble changelog
matches NVIDIA's `6.8.0-1029.30` source package. The NVIDIA R39.2.2
`public_sources.tbz2` used for comparison has SHA-256
`5cab0eff33610f0605ebda3e7d9c5deb950a538556cb4cdf198021d48f9897ef`.

The extraction contains 249 files, including the extractor's DTB-copy
normalization in `Makefile.generic`. The upstream clone is unchanged.
The three-way merge adds the EG overlays to Forecr's overlay Makefile;
no manual C or DTS conflict resolution is required.

With the checked-in source layers, build and package this profile with:

```sh
./l4t_prepare.sh -v 39.2.2 -V forecr -c dsboard_ornxs
./l4t_copy_sources.sh -v 39.2.2 -V forecr -c dsboard_ornxs
NPROC=16 ./l4t_make.sh -v 39.2.2 -V forecr -c dsboard_ornxs \
  --build --gen-package -p <PACKAGE_VERSION> -j 1
```

This is a standalone EG kernel build using `dsboard_ornx_defconfig`.
Integration tests use the actual Forecr
`tegra234-p3768-0000+p3767-0000-nv-dsboard-ornxs.dtb` from the build output.
Boot, CSI capture on both connectors, and the advertised camera formats
still require qualification on a DSBOARD-ORNXS running this BSP.

This covers adding support for an entirely new L4T version (e.g., 36.5.0) that is not yet in the build system.

### Step 1: Update eg_config.yaml

Use `versions.<version>.vendor_carriers` to
restrict each version to the carriers matching its BSP, and set
`carriers.<carrier>.camera_configuration: manual` for an integration candidate.
Its optional `camera_overlays` list declares the compiled draft DTBOs to include
in the package. They are delivered without changing the boot configuration;
incomplete sensor nodes must remain disabled and carry explicit TODO comments.

Add the new version entry with BSP download URLs, toolchain info, vendor list, and supported platforms:

```yaml
versions:
  "36.5.0":
    jetpack: "6.2.2"
    platform_ids: [agx_orin_devkit, orin_nx_nano_devkit, forecr_ornxs]  # platforms supported by this version
    vendors: [generic, forecr]
    standalone:
      forecr: {dsboard_ornxs: true}
      generic: {generic: true}
    sources:
      public:
        filename: public_sources.tbz2
        url: https://developer.nvidia.com/downloads/embedded/l4t/r36_release_v5.0/sources/public_sources.tbz2
      release:
        filename: jetson_linux_r36.5.0_aarch64.tbz2
        url: https://developer.nvidia.com/downloads/embedded/l4t/r36_release_v5.0/release/jetson_linux_r36.5.0_aarch64.tbz2
      sample_fs:
        filename: tegra_linux_sample-root-filesystem_r36.5.0_aarch64.tbz2
        url: https://developer.nvidia.com/downloads/embedded/l4t/r36_release_v5.0/release/tegra_linux_sample-root-filesystem_r36.5.0_aarch64.tbz2
    toolchain:
      archive: aarch64--glibc--stable-2022.08-1.tar.bz2
      url: https://developer.nvidia.com/downloads/embedded/l4t/r36_release_v3.0/toolchain/aarch64--glibc--stable-2022.08-1.tar.bz2
      dir: aarch64--glibc--stable-2022.08-1
      prefix: aarch64--glibc--stable-2022.08-1/bin/aarch64-buildroot-linux-gnu-
```

Once `platform_ids` is set, `generate_deployment_matrix.py` automatically populates `theoretically_supported` cells for all cameras on those platforms.

Also add the version's link metadata under `l4t_versions` in
`tools/deployment_matrix_data.yaml`, and its test mode in
`test/config/hardware.yaml`. Declare the hardware-pipeline profile in
`eg_config.yaml` only after integrating that BSP's plugin. Regenerate the matrix
and run `python3 tools/generate_deployment_matrix.py --check`; do not mark new
camera/carrier combinations as tested based on compilation alone.

No changes are needed to `dtsi_platforms`, `cameras`, `pixel_format_map`, or `platform_restrictions` — those sections describe the shared DTSI files in `sources/common/source/`, which are version-independent.

Download URLs can be found on the [NVIDIA L4T Archive](https://developer.nvidia.com/embedded/jetson-linux-archive).

### Step 2: Rebase the actual EG changes on pristine vendor sources

Prepare the new BSP in an isolated build directory. Obtain the previous and new
NVIDIA originals from their archives (including the original JetsonIO Debian
package), not from a tree that has already passed through `--copy-sources`.
Compare the previous pristine file with its EG overlay to identify the intended
feature change, then apply only that change to the new pristine file.

Do not copy old complete snapshots or vendor layers blindly. A clean three-way
merge can still carry old deletions of NVIDIA features. Review every resulting
hunk: retain vendor formats, safety checks, compatibility branches and copyright
headers. If NVIDIA already supplies a feature, avoid adding it again. Omit an
unchanged file rather than keeping an unnecessary snapshot in `sources/`.

Persist the result under `sources/<new_version>/Linux_for_Tegra/`, and obtain
Forecr's layer using the extraction workflow above. Do not edit supplier clones.
Then run copy-sources and inspect the generated tree's Git diff against its initial
pristine commit. That diff is verification output, not the ancestor for the next port.

For example, a 36.5.2 review must preserve NVIDIA SMBus block-read support,
multimaster/ACPI/RT safeguards and Bayer14/WDR formats while retaining the EG I2C
timeout, monochrome formats and VI queue fixes. Existing modified files can predate
those NVIDIA additions even when their directory name matches the previous BSP.

Include the NVMM source overlay with this BSP's native NvBufSurface header. Check
runtime ABI/library changes separately from kernel source changes. A successful
plugin link does not qualify allocation, pixel integrity or rendering on hardware.

### Step 2a: Preserve the complete JetsonIO delivery tree

Inventory **regular files, symbolic links (including directory links) and executable
modes** before seeding a new version. A file-only walk is incomplete:
`Path.is_file()` follows symlinks and returns false for absolute target links that
are intentionally dangling on the development host. Test `is_symlink()` first;
use `lstat()`/`readlink()` for the link itself. Do not dereference target links
against the host's `/opt` directory.

If copying a directory layout, use `rsync -a --links`, `cp -a`, or Python
`copytree(..., symlinks=True)` with `copy2` for regular files. Then perform the
pristine-source review/rebase above; preserving metadata does not justify copying
old NVIDIA code unchanged. Compare the expected input inventory with the new
source tree, applied tree **and extracted delivery package**.

For EG JetsonIO, retain the NVIDIA-backed `Headers` and `Utils` links, the
`Jetson`/`Linux` package initializers and helper-module links, plus our modified
`board.py`, `extlinux.py` and executable `config-by-hardware.py`. Validate the
absolute links against the matching **target sysroot**, where
`/opt/nvidia/jetson-io` comes from NVIDIA's installed package.

A missing `Jetson/__init__.py` can make Python select the unrelated system
`Jetson.GPIO` package instead of `Jetson.board`. Removing that system package or
merely adjusting PYTHONPATH is not the repair: deliver the complete EG package
graph and preserve entrypoint permissions. The same applies to `Linux` helpers.

Run the regression guard and package checks on the exact new package:

```sh
python3 test/config/test_jetson_io_delivery.py
python3 test/integration/check_packages.py
```

On a matching target (or a software-complete test root), verify imports before
attempting board configuration:

```sh
/opt/eg/jetson-io/config-by-hardware.py --help
sudo /opt/eg/jetson-io/config-by-hardware.py -l
sudo detect_jetson_board.sh --camera-ports
```

`--help` must succeed without a camera graph or physical Jetson sysfs. Test with
the system `Jetson.GPIO` package present to catch namespace collisions. `-l`
additionally verifies real board/header discovery. On a freshly flashed BSP,
missing live camera nodes do not establish the physical connector count: use
known carrier identity where available and verify the result (for example, two
ports on a P3768 Orin Nano/NX devkit).

### Step 2b: Keep installation failures separate from emulation limits

An `ImportError`, `ModuleNotFoundError`, syntax error, missing executable, broken
supplier link or permission error is a **software-delivery failure**, never an
expected physical-sysfs limitation. Import preflight must gate both fresh-install
and upgrade tests, even if a best-effort postinst returns success. The presence of
`/etc/version_eg_cams` only proves unpacking; it does not prove configuration.
Retain the precise error output when classifying any expected environment failure.

A mocked configuration script cannot validate the real Python import tree.
Require package graph/mode checks and a real entrypoint import test in addition
to mocked DT tests. Before declaring a release hardware-qualified, install its
exact package on a freshly flashed matching board, require `dpkg --audit` to be
empty and the package state to be `install ok installed`, inspect the boot
configuration, then reboot and check the intended cameras. Report unavailable
hardware tests explicitly rather than treating an emulation XFAIL as a pass.

### Step 3: Adapt version-specific files

Review and update:
- **Makefiles**: Check for any path or target changes in the new BSP
- **Kconfig** (32+/35.x only): Verify config options still exist
- **defconfig** (32+/35.x only): Verify config options
- **Camera platform files**: Check if `camera_common.c`, `sensor_common.c` have API changes
- **Device tree bindings**: Check if new required properties were added

### Step 4: Test the build

```bash
./l4t_make.sh -v <new_version> --prepare --copy-sources --build

# For 32.x, test each SoM separately:
./l4t_make.sh -v <new_version> -s t210 --prepare --copy-sources --build
./l4t_make.sh -v <new_version> -s t186 --prepare --copy-sources --build
```

Fix any compilation errors. Common issues:
- Kernel API changes (function signatures, struct fields)
- Device tree binding changes (new required properties)
- Makefile structure changes (new directories, renamed targets)

The build runs NVIDIA's initrd updater through `tools/update_bsp_initrd.py`.
Carrier kernels may link a driver directly into the kernel (`CONFIG_...=y`)
while NVIDIA's manifest requests its `.ko` file. The helper temporarily omits
only missing module files recorded in that image's `modules.builtin`. It keeps
loadable drivers for other images, restores the original manifests after the
update, and propagates updater failures. A genuinely missing module remains an
error. Standalone packages also generate their dedicated `/boot/eg/initrd-eg`.

### Step 5: Build

```bash
./l4t_make.sh -v <BSP version>

# For 32.x, build once per SoM:
./l4t_make.sh -v <BSP version> -s t210
./l4t_make.sh -v <BSP version> -s t186
```

---

## Scenario E: Adding a PRISTINE_KERNEL vendor (precompiled kernel/nvidia-oot, no source access)

Some vendors (e.g. Connect Tech's Hadron DM carrier, `vendors.cti` / `carriers.hadron_dm`) ship a **precompiled** kernel + `nvidia-oot` — headers and `Module.symvers` only, no `.c` files. The Exosens `nvidia-oot` framework patches (`camera_common.c`, `sensor_common.c`, `vi5_formats.h`, `channel.c`, `tegra_camera_core.h`, …) genuinely cannot be applied to such a vendor: even recompiling these files ourselves produces a `.ko` whose ABI (`Module.symvers` CRCs, struct layouts) will never match the vendor's real, flashed `tegra-camera.ko`. Only our own driver files (`drivers/media/i2c/*.c` — `dioneir.c`, `eg_ec_mipi_src.c`, …) can be rebuilt and shipped for this vendor.

The design is intentionally **one flag, propagated through existing native mechanisms** (bash env export, Make `ifdef`, cpp `#ifdef`) — no bespoke abstraction layer. Every step below reuses a mechanism that already exists in the build system for another purpose.

### Step 1: Update eg_config.yaml

```yaml
vendors:
  <vendor>:
    carriers: [<carrier>]
    default_carrier: <carrier>
    # No source available for the nvidia-oot camera framework — see
    # Scenario E in MIPI_DRIVER_DEVELOPMENT_GUIDE.md. Exported by
    # l4t_environment.sh as PRISTINE_KERNEL, consumed by
    # l4t_copy_sources.sh (skips framework-patch files), Makefiles
    # (ifdef/ifndef), and DTSI/DTS (#ifdef).
    pristine_kernel: true

carriers:
  <carrier>:
    # Verify the literal defconfig name in the real kernel's
    # arch/arm64/configs/ — don't assume "tegra_defconfig" (that's a
    # 32.x/35.x convention; 36.x kernel-jammy-src typically just uses
    # "defconfig"). Don't guess, check.
    #
    # The defconfig is per-carrier (Forecr: one per board). This stays the
    # authoritative value for almost everything. The ONE exception is a carrier
    # built by two vendors needing different defconfigs (cti vs cti_pristine on
    # hadron_dm): that is handled by an optional per-vendor OVERRIDE that wins
    # only when set (see Scenario C step 2), NOT by moving the field to the
    # vendor. This carrier value remains the fallback.
    # Verify the literal name in the real kernel's arch/arm64/configs/ — don't
    # assume "tegra_defconfig" (32.x/35.x convention; 36.x usually "defconfig").
    defconfig: defconfig
    dir_suffix: <carrier>
```

> **Note on the source-built counterpart.** The pristine variant above uses
> the vendor's precompiled kernel, so its defconfig only needs to *compile* a
> throwaway generic kernel — `defconfig` is fine. But if you also add a
> *source-built* variant of the same board (the `cti` vendor is CTI's Hadron DM
> built from its real kernel sources), that one MUST use the vendor's own
> defconfig (`cti_tegra_defconfig`, already present in the extracted sources
> after `--copy-sources`) — see Scenario C step 2 for the full rationale and
> the CTI boot-time regression it caused.

In the version entry:

```yaml
versions:
  "<version>":
    vendors: [generic, forecr, <vendor>]
    standalone:
      # MUST be false for a normal (non-standalone) PRISTINE_KERNEL vendor.
      # l4t_gen_delivery_package.sh auto-detects standalone mode by looking
      # for a "-eg"-suffixed kernel module directory in rootfs — it does
      # NOT read this flag directly. Setting it true by mimicry with
      # forecr/generic silently switches on the wrong packaging path (bulk
      # "-eg" kernel module copy instead of auto-detected EG-module-only
      # copy).
      <vendor>: {<carrier>: false}
    sources:
      # Only needed if the vendor's real headers must be downloaded (see
      # Step 8). If the vendor's real GPL source is used instead (once
      # available) and it's confidential, omit `url` entirely — never
      # auto-download a confidential archive; require manual placement
      # under archives/<VENDOR>/, same convention as e.g. Forecr's
      # extract_forecr_sources.sh.
      <vendor>:
        filename: <vendor-archive-name>.tgz
        url: https://<vendor-download-url>
```

### Step 2: Vendor source directory placeholder

```bash
mkdir -p sources/<version>/Linux_for_Tegra_<vendor>
touch sources/<version>/Linux_for_Tegra_<vendor>/.gitkeep
```

`l4t_copy_sources.sh` already skips copying the nvidia-oot framework-patch files (`*/drivers/media/platform/*`, `*/include/media/*`) whenever `PRISTINE_KERNEL=1` — this is generic, already implemented, nothing to change here. Only Exosens's own driver files (`drivers/media/i2c/*`) are copied, unaffected by this vendor.

### Step 3: Driver Makefile — gate framework-dependent drivers, propagate the define

```makefile
# sources/<version>/Linux_for_Tegra/source/nvidia-oot/drivers/media/i2c/Makefile
# (36.x; equivalent path for 32+/35.x public/kernel/nvidia/drivers/media/i2c/)

obj-m += dione_ir.o
dione_ir-y += dioneir.o tc358746_calculation.o
eg-ec-mipi-objs := eg_ec_mipi_src.o ecctrl_i2c_common.o
obj-m += eg-ec-mipi.o
ifndef PRISTINE_KERNEL
# Greyscale sensors need Y16/Y16_BE/Y14 negotiation support in the shared
# nvidia-oot camera framework (sensor_common.c, vi5_formats.h...), which
# can't be patched into a PRISTINE_KERNEL vendor's precompiled tegra-camera.ko,
# so they are built only when we control the kernel.
obj-m += newcam.o
othercam-objs := othercam_core.o gencp-over-i2c/libunio.o ...
obj-m += othercam.o
endif
ifdef PRISTINE_KERNEL
ccflags-y += -DPRISTINE_KERNEL
endif
```

`PRISTINE_KERNEL` is exported by `l4t_environment.sh`'s `l4t_init` (from `eg_config.yaml`'s flag) into the process environment — `make` (even under `sudo -E`) imports it automatically as a Make variable, so plain `ifdef`/`ifndef` works with no extra plumbing in `l4t_build.sh`.

Do the same in the overlay Makefile (`hardware/.../overlay/Makefile`, 36.x — or the per-platform Kconfig/dtb-y for 32+/35.x) around any `dtbo-y` that depends on a framework-only feature (greyscale-only camera overlays, for instance), and add an **unconditional** `dtbo-y` line for the new vendor's own camera overlay (every vendor compiles every `dtbo-y`; selection happens at flash/config time, not compile time).

### Step 4: Shared driver C code — guard framework-dependent code paths

In `sources/common/source/nvidia-oot/drivers/media/i2c/*.c`, guard any code path that only works because of a framework patch (e.g. a Y16/RAW16 mode entry that depends on `sensor_common.c`'s extended pixel-format table):

```c
#if LINUX_VERSION_CODE >= KERNEL_VERSION(5,0,0) && !defined(PRISTINE_KERNEL)
   /* RAW16/Y16 mode — depends on nvidia-oot framework patches unavailable
    * on a PRISTINE_KERNEL vendor's precompiled tegra-camera.ko */
   ...
#endif
```

### Step 5: Common DTSI — shared body, one `#ifdef` per node-opening line, never a duplicated block

When the vendor's real hardware topology differs from the generic one (e.g. a real I2C mux **chip** instead of the generic GPIO mux), branch **only the node's opening line and any differing property**, keeping one shared property body — do not duplicate the whole node:

```dts
#ifdef <VENDOR>_CAM_I2C_MUX
   i2c@<addr> {
      #address-cells = <1>;
      #size-cells = <0>;
      <vendor_mux_chip>@<addr> {
         status = "okay";
         compatible = "<vendor,chip>";
         reg = <...>;
         #address-cells = <1>;
         #size-cells = <0>;
#else
   cam_i2cmux {
      compatible = "i2c-mux-gpio";
      ...
#endif
      i2c@0 {
         #ifdef <VENDOR>_CAM_I2C_MUX
         i2c-mux,deselect-on-exit;   /* needed for sensor_common.c's chip-mux
                                        detection path — see reference below */
         #endif
         ...
      };
   };
#ifdef <VENDOR>_CAM_I2C_MUX
   };
#endif
```

If `PRISTINE_KERNEL` also removes some modes from a shared sensor node (e.g. a Y16 mode unavailable without the framework patch), the **remaining** modes must be renumbered — wrap the node whose modes disappear entirely in `#ifndef PRISTINE_KERNEL ... #endif`, and give the surviving modes two possible opening lines (generic numbering vs. renumbered):

```dts
#ifndef PRISTINE_KERNEL
mode0 { // RAW16 — removed entirely under PRISTINE_KERNEL
   ...
};
#endif
#ifndef PRISTINE_KERNEL
mode1 { // RGB888
#else
mode0 { // RGB888 (Y16 disabled: PRISTINE_KERNEL, modes renumbered)
#endif
   ... /* single shared property body */
};
```

Reference implementation: `sources/common/source/hardware_36+/nvidia/t23x/nv-public/overlay/tegra234-p3767-camera-common-eg-cams-dione.dtsi` (search `HADRON_DM_CAM_I2C_MUX` and `PRISTINE_KERNEL`).

### Step 6: Per-camera-type overlay DTS files — the same renumbering applies here too

**Gotcha found while porting a second camera type (MicroCube/EngineCore) to a PRISTINE_KERNEL vendor**: any *other* overlay that targets a `modeN` node on a sensor affected by Step 5's renumbering must apply the **same** mode-index remap — it is easy to fix Step 5 (the base sensor DTSI) and forget that every per-camera-type overlay targeting that sensor's modes needs the identical treatment. A missing or wrong renumbering here produces the exact same opaque `fdtoverlay` error (`FDT_ERR_NOTFOUND`) as a missing mux-path substitution — the message doesn't distinguish which `target-path` failed, so check **both** independently:
1. Does any `target-path` reference the vendor's differing I2C topology (Step 5's mux macro)?
2. Does any `target-path` reference a `modeN` node whose parent is renumbered under `PRISTINE_KERNEL`?

Fix each existing per-camera-type overlay using the **wrapper/shared-body split** (same technique as any DTSI, applied to a `.dts` overlay file):

1. Move the overlay's body into a new shared `.dtsi` (e.g. `..._common-eg-cam0-ec-1-lane.dtsi`), wrapping every vendor-topology-dependent `target-path`/`proc-device-tree` line in `#ifdef <VENDOR>_CAM_I2C_MUX ... #else ... #endif`, and every `PRISTINE_KERNEL`-renumbered `modeN` target in a nested `#ifdef <VENDOR>_CAM_I2C_MUX` → `#ifndef PRISTINE_KERNEL` (keeping the `num_lanes`/`pix_clk_hz` override values identical — those describe the physical mode, not its index).
2. Keep the **original filename** as a thin wrapper (`#include` of the shared `.dtsi` only, no macros defined) — used unchanged by generic/devkit/other-vendor boards.
3. Add a **new vendor-named wrapper** `.dts` that `#define`s the vendor macro(s) and `#include`s the same shared `.dtsi`, with its **own distinct `overlay-name`** — required because jetson-io/`config-by-hardware.py` select overlays by `overlay-name` string, not filename; two `.dtbo`s sharing one `overlay-name` would be ambiguous.
4. `eg_dt_camera_config_set.sh`: any code that builds an `overlay-name` string for `config-by-hardware.py` (e.g. the per-port camera-type argument) must branch on the board (`$BOARD`) to construct the vendor-specific `overlay-name` instead of the generic one.
5. Add the new vendor `.dtbo` targets to the overlay Makefile (Step 3).

### Step 7: `tools/verify_dtsi_structure.py`

Two things this tool needs whenever the above techniques are used:

1. Add the vendor's new macro(s) (and `PRISTINE_KERNEL`, if not already present) to `ASSUMED_UNDEFINED_MACROS` — the tool resolves `#ifdef`/`#ifndef`/`#else`/`#endif` textually before brace-counting/parsing, and needs every conditional macro used by the "one shared body, `#ifdef`'d opening line" technique to be treated as **not defined** (= generic/non-vendor behavior) by default, otherwise brace-counting breaks (one branch's `{` has no matching `}` in a naive count).
2. If any overlay becomes a thin `#include`-only wrapper (Step 6), the tool's overlay parsers (`parse_overlay_bus_width`, `parse_overlay_mode_overrides`) must follow that one level of local `#include "foo.dtsi"` before regex-searching for `bus-width`/`modeN` — otherwise it reports false "NOT FOUND" errors against the *unmodified*, generic path. See `_read_overlay_text()` in `tools/verify_dtsi_structure.py` for the existing helper.

Run `python3 tools/verify_dtsi_structure.py` (no arguments — it re-checks the whole hardcoded set from `eg_config.yaml`) after any change in this area; it must report 0 errors.

### Step 8 (optional): Compiling EG modules against the vendor's real kernel ABI

If the vendor's `.ko` ABI genuinely differs from a from-source generic build (confirmed by `modinfo <ours>.ko` `vermagic` mismatching the real target, or a driver load failure on real hardware), the vendor's own precompiled-headers package (if it provides one) can be used to recompile just the Exosens modules against it:

1. A small extraction script (see `tools/extract_cti_headers.sh` as a template) pulls the vendor's header-only package(s) out of their BSP archive into `sources/<version>/Linux_for_Tegra_<vendor>/` (gitignored — regenerated on demand, never committed, same convention as `archives/`).
2. `l4t_prepare.sh`, gated on `PRISTINE_KERNEL`, downloads the vendor's archive (if `sources.<vendor>.url` is set in `eg_config.yaml`) and invokes the extraction script.
3. `l4t_build.sh`, gated on `PRISTINE_KERNEL` and running **after** the normal generic build (kept for pipeline consistency, never flashed for this vendor), targets only the Exosens `.ko` files by name (never the generic `modules` target — the vendor's own stock drivers in the same Makefile may need generated headers, like `nvidia/conftest.h`, that aren't produced here) against the vendor's real `KDIR`/`Module.symvers`, then overwrites the already-installed `.ko` files in `rootfs/`.

### Step 9: Packaging — don't ship a kernel Image/initrd we don't own

For a PRISTINE_KERNEL vendor, the target keeps booting its **own** kernel — never ship `/boot/eg/Image`/`initrd-eg` in the vendor's `.deb`:

- `l4t_gen_delivery_package.sh`: gate the `boot/eg/` copy on `[[ "$PRISTINE_KERNEL" != "1" ]]`.
- `l4t_verify_packages.sh`: make the `boot/eg/` check optional (`required=0`) for this vendor.
- `config-by-hardware.py` (jetson-io): the JetsonIO label must only point at `/boot/eg/Image` if that file **actually exists** on the target (`os.path.exists("/boot/eg/Image")`) — before this fix, the label was set purely from "an Exosens camera is configured", which is also true for a PRISTINE_KERNEL vendor that never ships that file, risking a non-boot label if selected.

### Validating any DTSI/overlay change before shipping it

1. **Syntax**: run the real preprocessor+compiler pipeline directly, no full `make dtbs` needed:
   ```bash
   cpp -nostdinc -undef -x assembler-with-cpp \
       -I <platform's dt-bindings include dir> -I <kernel's generic include dir> -I <overlay dir> \
       file.dts | dtc -@ -I dts -O dtb -o out.dtbo
   ```
2. **Semantic correctness of the new/changed variant**: decompile (`dtc -I dtb -O dts out.dtbo`) and grep for the target-paths/values that matter — a file can compile cleanly while still targeting the wrong (but syntactically valid) node.
3. **Regression-safety of the unchanged/generic path**: compile `git show HEAD:<path>` (pre-change version) standalone in a temp dir, decompile both old and new `.dtbo`, and `diff` the decompiled `.dts` texts. A real regression shows as a content diff; a harmless refactor (e.g. a wrapper/shared-body split moving *where* a property is declared) shows only as property *reordering* — device tree property order has no semantic meaning to any consumer (`dtc`, `fdtoverlay`, the kernel).
4. `python3 tools/verify_dtsi_structure.py` (Step 7) should report 0 errors.

## Reference: Device tree differences between L4T 32+/35.x and 36.x

### Include header

```c
// L4T 32+/35.x:
#include <dt-common/jetson/tegra234-p3767-0000-common.h>

// L4T 36.x:
#include <dt-bindings/tegra234-p3767-0000-common.h>
```

### Target-path prefixes in overlay DTS

| Node type | L4T 32+/35.x | L4T 36.x |
|-----------|-------------|----------|
| VI capture | `/tegra-capture-vi/ports/port@<N>/endpoint` | `/tegra-capture-vi/ports/port@<N>/endpoint` |
| NVCSI (CAM0) | `/host1x@13e00000/nvcsi@15a00000/channel@0/ports/port@0/endpoint@0` | `/bus@0/host1x@13e00000/nvcsi@15a00000/channel@0/ports/port@0/endpoint@0` |
| NVCSI (CAM1) | `/host1x@13e00000/nvcsi@15a00000/channel@1/ports/port@0/endpoint@2` | `/bus@0/host1x@13e00000/nvcsi@15a00000/channel@1/ports/port@0/endpoint@2` |
| I2C MUX (CAM0) | `/cam_i2cmux/i2c@0/<node>` | `/bus@0/cam_i2cmux/i2c@0/<node>` |
| I2C MUX (CAM1) | `/cam_i2cmux/i2c@1/<node>` | `/bus@0/cam_i2cmux/i2c@1/<node>` |
| Camera platform | `/tegra-camera-platform/modules/module<N>/drivernode0` | `/tegra-camera-platform/modules/module<N>/drivernode0` |

### Module drivernode0 properties

```c
// L4T 32+/35.x (CAM0):
devname = "<driver> 8-00<addr>";
proc-device-tree = "/proc/device-tree/i2c@31e0000/<node>";

// L4T 36.x (CAM0):
devname = "<driver> 9-00<addr>";
proc-device-tree = "/proc/device-tree/cam_i2cmux/i2c@0/<node>";

// L4T 32+/35.x (CAM1):
devname = "<driver> 9-00<addr>";
proc-device-tree = "/proc/device-tree/i2c@31e0000/<node>";

// L4T 36.x (CAM1):
devname = "<driver> 10-00<addr>";
proc-device-tree = "/proc/device-tree/cam_i2cmux/i2c@1/<node>";
```

### CSI endpoint remote-endpoint labels

| Endpoint | L4T 32.x t186 (quill) | L4T 32+/35.x t210 (porg) | L4T 36.x |
|----------|-----------------------|--------------------------|----------|
| CSI input CAM0 | `csi_in0` | `rbpcv2_imx219_csi_in0` | `eg_cams_csi_in0` |
| CSI input CAM1 | `csi_in1` | `rbpcv2_imx219_csi_in1` | `eg_cams_csi_in1` |

These are the labels used in `remote-endpoint` references in the camera sensor endpoint.

**Critical — t186:** `csi_in0` and `csi_in1` are labels defined in the base DTB's `__symbols__` node, pointing to the existing `nvcsi@150c0000` endpoints. Multiple stock camera overlays share these same labels (e.g., `imx390_csi_in0`, `liimx274_csi_in0` all alias the same node). When writing an overlay, reference these labels directly — do NOT define new labels for these existing nodes inside an `__overlay__` block, as this creates duplicate phandles on the same node and produces an incorrect DT graph topology.

The nvcsi↔vi output connection (`csi_out0` → `vi_in0`) is already bidirectionally wired in the base DTB and must not be overridden. Only the nvcsi input side (`csi_in0.remote-endpoint` → sensor) needs to be set by the EG overlay.

### Driver Makefile

```makefile
// L4T 32.x/35.x (in-tree, Kconfig-controlled):
obj-$(CONFIG_VIDEO_<CAMERA>) += <camera>.o

// L4T 36.x (out-of-tree, always built):
obj-m += <camera>.o
```

### Overlay: disabling other cameras

L4T 36.x overlays should disable IMX477 and IMX219 nodes in addition to Dione, because these sensors are present in the 36.x common DTSI:

```dts
// Disable IMX477 on same port
fragment@30 {
    target-path = "/bus@0/cam_i2cmux/i2c@<N>/rbpcv3_imx477_<x>@1a";
    __overlay__ { status = "disabled"; };
};
// Disable IMX219 on same port
fragment@31 {
    target-path = "/bus@0/cam_i2cmux/i2c@<N>/rbpcv2_imx219_<x>@10";
    __overlay__ { status = "disabled"; };
};
```

Where `<N>` is `0` (CAM0) or `1` (CAM1), and `<x>` is `a` (CAM0) or `c` (CAM1).

---

**For additional support or questions, contact the Exosens support team.**
