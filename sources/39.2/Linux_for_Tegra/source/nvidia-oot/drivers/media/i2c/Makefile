# SPDX-FileCopyrightText: Copyright (c) 2023-2025, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: GPL-2.0-only
#
# This program is free software; you can redistribute it and/or modify it
# under the terms and conditions of the GNU General Public License,
# version 2, as published by the Free Software Foundation.
#
# This program is distributed in the hope it will be useful, but WITHOUT
# ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or
# FITNESS FOR A PARTICULAR PURPOSE. See the GNU General Public License for
# more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <http://www.gnu.org/licenses/>.

subdir-ccflags-y += -Werror
ifneq ($(NV_BUILD_SYSTEM_TYPE),embedded-linux)
obj-m += max9295.o
obj-m += max9296.o
ifndef CONFIG_TEGRA_SYSTEM_TYPE_ACK
obj-m += max96712.o

ifdef CONFIG_MEDIA_SUPPORT
obj-m += ar1335_common.o
obj-m += lt6911uxc.o
obj-m += nv_imx185.o
obj-m += nv_imx219.o
obj-m += nv_imx274.o
obj-m += nv_imx318.o
obj-m += nv_imx390.o
obj-m += nv_imx477.o
obj-m += nv_ov5693.o
obj-m += nv_ar0234.o
obj-m += nv_hawk_owl.o
obj-m += max929x.o
obj-m += dione_ir.o
dione_ir-y += dioneir.o tc358746_calculation.o
eg-ec-mipi-objs := eg_ec_mipi_src.o ecctrl_i2c_common.o
obj-m += eg-ec-mipi.o

# Descriptive RGB label for pristine consumers of the CTI camera framework.
# eg_rgb_capture_name.h uses this define for its unpatched-framework fallback;
# it does not select a V4L2 capture format or change VI pixel packing.
# With our modified framework, the DT-aware policy instead selects AR24 by
# default for Dione/EngineCore, regardless of this fallback define.
ccflags-y += -DEG_RGB888_AB24
ifndef PRISTINE_KERNEL
# ilumos/microlynx need Y16/Y16_BE/Y14 negotiation support in the shared
# nvidia-oot camera framework (sensor_common.c, vi5_formats.h...), which
# can't be patched into a PRISTINE_KERNEL vendor's precompiled tegra-camera.ko.
ilumos-objs := ilumos_core.o gencp-over-i2c/libunio.o gencp-over-i2c/gencp_transport.o gencp-over-i2c/gencp_common.o gencp-over-i2c/gencp_client.o
obj-m += ilumos.o
microlynx-objs := microlynx_core.o gencp-over-i2c/libunio.o gencp-over-i2c/gencp_transport.o gencp-over-i2c/gencp_common.o gencp-over-i2c/gencp_client.o
obj-m += microlynx.o
ocelot-objs := ocelot_core.o gencp-over-i2c/libunio.o gencp-over-i2c/gencp_transport.o gencp-over-i2c/gencp_common.o gencp-over-i2c/gencp_client.o
obj-m += ocelot.o
endif
ifdef PRISTINE_KERNEL
ccflags-y += -DPRISTINE_KERNEL
endif

endif

obj-m += pca9570.o
obj-m += virtual_i2c_mux.o
endif
endif
