#!/usr/bin/env python3
"""CTI carrier isolation, header layouts and real package/ABI checks.

Set CTI_TEST_DEB to a built pristine .deb to also exercise its maintscripts
in a temporary filesystem with mocked system commands (no target required).
"""
import importlib.util
import os
from pathlib import Path
import subprocess
import struct
import sys
import tarfile
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tools'))
from cti_headers import locate
from verify_cti_modules import verify, versions
from generate_deployment_matrix import DeploymentMatrixGenerator


class ConfigurationTests(unittest.TestCase):
    def test_jammy_and_noble_symbol_version_formats(self):
        fixed = struct.pack('<Q56s', 0x12345678, b'module_layout')
        flexible = struct.pack('<II', 24, 0x12345678) + b'module_layout\0\0\0' + b'\0'
        self.assertEqual(list(versions(fixed, False)), [('module_layout', 0x12345678)])
        self.assertEqual(list(versions(flexible, True)), [('module_layout', 0x12345678)])
        with self.assertRaises(ValueError):
            list(versions(struct.pack('<II',4,0), True))

    def shell(self, command):
        return subprocess.run(['bash', '-c', '. ./l4t_environment.sh; ' + command],
                              cwd=ROOT, capture_output=True, text=True)

    def test_version_carrier_isolation(self):
        for version, carrier in [('36.5.0', 'hadron_dm'), ('39.2', 'rogue_rx')]:
            with self.subTest(version=version):
                result = self.shell(f'enumerate_configs {version} cti_pristine "" ""')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), f'{version}:cti_pristine::{carrier}')
                result = self.shell(f'l4t_init -v {version} -V cti_pristine; echo "$CARRIER_BOARD"')
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stdout.splitlines()[-1], carrier)

    def test_wrong_carrier_and_standalone_are_rejected(self):
        for args in ('-v 39.2 -c hadron_dm', '-v 36.5.0 -c rogue_rx',
                     '-v 39.2 -c rogue_rx --standalone'):
            with self.subTest(args=args):
                result = self.shell(f'l4t_init -V cti_pristine {args}')
                self.assertNotEqual(result.returncode, 0)

    def test_hadron_and_rogue_deployment_statuses_are_distinct(self):
        matrix = DeploymentMatrixGenerator(ROOT / 'tools/deployment_matrix_data.yaml')
        self.assertEqual(matrix.get_status('cti_rogue_rx_pristine', 'microcube', '39.2')[0],
                         'integration_required')
        self.assertFalse(matrix.get_hardware_pipeline('cti_rogue_rx_pristine', 'microcube', '39.2')['available'])
        self.assertIsNone(matrix.get_status('cti_hadron_dm_pristine', 'microcube', '39.2')[0])
        self.assertEqual(matrix.get_status('cti_hadron_dm_pristine', 'microcube', '36.5.0')[0],
                         'theoretically_supported')

    def test_both_header_layouts_and_incomplete_tree(self):
        for kernel, oot in [('linux-jammy/kernel-source', 'nvidia-oot'),
                            ('linux-noble', 'nvidia-public')]:
            with self.subTest(kernel=kernel), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                k = root / 'cti-kdir/usr/src/linux-headers-test/3rdparty/canonical' / kernel
                o = root / 'cti-oot-headers/usr/src/nvidia' / oot
                for p in (k/'Makefile', k/'.config', k/'Module.symvers',
                          k/'include/config/kernel.release', k/'include/generated/autoconf.h',
                          o/'Module.symvers', o/'include/media/tegracam_core.h'):
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text('6.8.12-1021-tegra\n')
                self.assertEqual(locate(root), (k, o, '6.8.12-1021-tegra'))
                (k/'Module.symvers').unlink()
                with self.assertRaises(ValueError):
                    locate(root)


@unittest.skipUnless(os.environ.get('CTI_TEST_DEB'), 'Set CTI_TEST_DEB for real package checks')
class PackageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.pkg, self.control = self.root/'pkg', self.root/'control'
        self.deb = Path(os.environ['CTI_TEST_DEB']).resolve()
        subprocess.run(['dpkg-deb', '-x', str(self.deb), str(self.pkg)], check=True)
        subprocess.run(['dpkg-deb', '-e', str(self.deb), str(self.control)], check=True)
        self.manual = (self.pkg/'etc/eg-camera-configuration').read_text().strip() == 'manual'
        self.version = '39.2' if self.manual else '36.5.0'

    def test_only_eg_modules_and_correct_cti_symbol_versions(self):
        modules = sorted(self.pkg.glob('lib/modules/**/*.ko'))
        self.assertEqual({p.name for p in modules}, {'dione_ir.ko', 'eg-ec-mipi.ko'})
        results = verify(ROOT/'sources'/self.version/'Linux_for_Tegra_cti_pristine', modules)
        self.assertEqual(len(results), 2)

    def test_boot_payload_matches_integration_policy(self):
        if self.manual:
            expected = {'tegra234-cti-rogue-camera-eg-cams.dtbo'} | {
                f'tegra234-cti-rogue-camera-eg-cam{i}-ec.dtbo' for i in range(8)}
            self.assertEqual({str(p.relative_to(self.pkg/'boot')) for p in
                              (self.pkg/'boot').rglob('*') if p.is_file()}, expected)
            for name in expected:
                status = subprocess.check_output(['fdtget',str(self.pkg/'boot'/name),
                                                  '/','exosens,integration-status'],text=True)
                self.assertEqual(status.strip(), 'incomplete')
        else:
            self.assertEqual(len(list((self.pkg/'boot').glob('*cti*eg*.dtbo'))), 5)
        self.assertFalse((self.pkg/'boot/eg/Image').exists())

    def test_rogue_drafts_apply_to_cti_reference_without_enabling_sensors(self):
        if not self.manual:
            self.skipTest('Rogue draft overlays only')
        archive = ROOT/'archives/CTI/CTI-L4T-ORIN-AGX-39.2.0-V002.tgz'
        with tarfile.open(archive) as tar:
            members = [m for m in tar if '/cti-l4t-kernel-dtbs_' in m.name and m.isfile()]
            self.assertEqual(len(members), 1)
            deb = self.root/'cti-dtbs.deb';deb.write_bytes(tar.extractfile(members[0]).read())
        subprocess.run(['dpkg-deb','-x',str(deb),str(self.root/'cti')],check=True)
        refs = self.root/'cti/boot'
        get = lambda p,n,k: subprocess.check_output(['fdtget',str(p),n,k],text=True).strip()
        boot = self.pkg/'boot'
        base_overlay = boot/'tegra234-cti-rogue-camera-eg-cams.dtbo'
        nvcsi = '/bus@0/host1x@13e00000/nvcsi@15a00000'
        for som in ('agx','agxi'):
            for adapter in (False, True):
                base = refs/f'tegra234-orin-{som}-cti-AGX202-JCB002-AVT-CSI2-8CAM.dtb'
                overlays = ([refs/'tegra234-orin-agx-cti-JCB022-overlay.dtbo'] if adapter else [])
                additive = self.root/'additive.dtb'
                subprocess.run(['fdtoverlay','-i',str(base),'-o',str(additive),
                                *map(str,overlays),str(base_overlay)],check=True,capture_output=True)
                # The base overlay must not replace existing camera links.
                for slot in range(8):
                    vi = f'/tegra-capture-vi/ports/port@{slot}/endpoint'
                    self.assertEqual(get(base,vi,'remote-endpoint'),get(additive,vi,'remote-endpoint'))
                for slot in range(8):
                    port = boot/f'tegra234-cti-rogue-camera-eg-cam{slot}-ec.dtbo'
                    merged = self.root/'selected.dtb'
                    subprocess.run(['fdtoverlay','-i',str(additive),'-o',str(merged),str(port)],
                                   check=True,capture_output=True)
                    node = f'/bus@0/i2c@31e0000/tca9544@72/i2c@{slot//2}/cti_max9296@48/i2c@0/eg_ec@{0x16+slot%2:x}'
                    endpoint = node+'/ports/port@0/endpoint'
                    csi = f'{nvcsi}/channel@{slot}/ports/port@0/endpoint@{slot*2}'
                    vi = f'/tegra-capture-vi/ports/port@{slot}/endpoint'
                    self.assertEqual(get(merged,node,'status'),'disabled')
                    self.assertEqual(get(merged,endpoint,'remote-endpoint'),get(merged,csi,'phandle'))
                    self.assertEqual(get(merged,csi,'remote-endpoint'),get(merged,endpoint,'phandle'))
                    self.assertEqual(get(merged,csi,'port-index'),get(base,csi,'port-index'))
                    self.assertEqual(get(merged,vi,'port-index'),get(base,vi,'port-index'))
                    modes=subprocess.check_output(['fdtget','-l',str(merged),node],text=True).splitlines()
                    self.assertEqual(sorted(m for m in modes if m.startswith('mode')),['mode0','mode1','mode2','mode3'])
                    for other in range(8):
                        if other != slot:
                            path=f'/tegra-capture-vi/ports/port@{other}/endpoint'
                            self.assertEqual(get(merged,path,'remote-endpoint'),get(base,path,'remote-endpoint'))
                # All per-input overlays must compose without exported-label collisions.
                merged = self.root/'all-inputs.dtb'
                subprocess.run(['fdtoverlay','-i',str(additive),'-o',str(merged),
                                *(str(boot/f'tegra234-cti-rogue-camera-eg-cam{i}-ec.dtbo') for i in range(8))],
                               check=True,capture_output=True)
                for slot in range(8):
                    node = f'/bus@0/i2c@31e0000/tca9544@72/i2c@{slot//2}/cti_max9296@48/i2c@0/eg_ec@{0x16+slot%2:x}'
                    csi = f'{nvcsi}/channel@{slot}/ports/port@0/endpoint@{slot*2}'
                    self.assertEqual(get(merged,node,'status'),'disabled')
                    self.assertEqual(get(merged,csi,'remote-endpoint'),
                                     get(merged,node+'/ports/port@0/endpoint','phandle'))

    def test_hadron_overlays_apply_to_real_cti_dtbs(self):
        if self.manual:
            self.skipTest('Rogue-RX has no completed EG camera overlay')
        archive = ROOT/'archives/CTI/CTI-L4T-ORIN-NX-NANO-36.5.0-V003.tgz'
        with tarfile.open(archive) as tar:
            for som in ('nx', 'nano'):
                base = self.root/f'{som}.dtb'
                base.write_bytes(tar.extractfile(f'CTI-L4T/kernel/dtb/tegra234-orin-{som}-cti-NGX024.dtb').read())
                for port in (0, 1):
                    for lanes in ('1-lane', '2-lanes'):
                        out = self.root/'merged.dtb'
                        subprocess.run(['fdtoverlay','-i',str(base),'-o',str(out),
                            str(self.pkg/'boot/tegra234-p3767-camera-cti-eg-cams-dione.dtbo'),
                            str(self.pkg/f'boot/tegra234-p3767-camera-p3768-cti-eg-cam{port}-ec-{lanes}.dtbo')],
                            check=True, capture_output=True)
                        node = f'/bus@0/i2c@3180000/tca9540@70/i2c@{port}/eg_ec_{"b" if port == 0 else "c"}@16'
                        modes = subprocess.check_output(['fdtget','-l',str(out),node],text=True).splitlines()
                        self.assertIn('mode0',modes)
                        self.assertNotIn('mode4',modes)

    def sandbox_script(self, name):
        sandbox = self.root/'target'
        sandbox.mkdir(exist_ok=True)
        text = (self.control/name).read_text()
        for directory in ('etc', 'boot', 'proc', 'sys', 'run', 'lib/modules'):
            text = text.replace('/'+directory+'/', str(sandbox/directory)+'/')
        script = self.root/(name+'.sh')
        script.write_text(text)
        bin_dir = self.root/'bin'; bin_dir.mkdir(exist_ok=True)
        for command, body in {'depmod':'exit 0', 'getent':'exit 0', 'groupadd':'exit 99',
                              'dpkg-query':'exit 1', 'dpkg':'exit 0',
                              'uname':'echo 6.8.12-1021-tegra',
                              'eg_dt_camera_config_set.sh':'exit 99'}.items():
            p = bin_dir/command; p.write_text('#!/bin/sh\n'+body+'\n');p.chmod(0o755)
        return sandbox, script, dict(os.environ, PATH=str(bin_dir)+':'+os.environ['PATH'])

    def test_manual_install_upgrade_remove_preserve_boot(self):
        if not self.manual:
            self.skipTest('Hadron retains the existing automatic overlay path')
        for name, action in [('postinst','configure'), ('postrm','remove')]:
            target, script, env = self.sandbox_script(name)
            p = target/'boot/extlinux/extlinux.conf';p.parent.mkdir(parents=True, exist_ok=True)
            for label in ('CTI', 'JetsonIO'):
                boot = f'DEFAULT {label}\nLABEL primary\n LINUX /boot/Image\nLABEL {label}\n FDT /boot/cti-cameras.dtb\n'
                p.write_text(boot)
                r = subprocess.run(['bash',str(script),action],env=env,capture_output=True,text=True)
                self.assertEqual(r.returncode,0,r.stdout+r.stderr)
                self.assertEqual(p.read_text(),boot)

    def test_hadron_postinst_retains_automatic_overlay_selection(self):
        if self.manual:
            self.skipTest('Rogue-RX deliberately has manual camera configuration')
        target, script, env = self.sandbox_script('postinst')
        trace = self.root/'camera-config-calls'
        setter = self.root/'bin/eg_dt_camera_config_set.sh'
        setter.write_text('#!/bin/sh\nprintf "%s:%s\\n" "$EG_FORCE_BOARD" "$*" >> "'+str(trace)+'"\n')
        getter = self.root/'bin/eg_dt_camera_config_get.sh'
        getter.write_text('#!/bin/sh\necho "  Port 0: MicroCube (connected)"\n')
        getter.chmod(0o755)
        conf = target/'boot/extlinux/extlinux.conf';conf.parent.mkdir(parents=True,exist_ok=True)
        for content, expected in [('DEFAULT primary\nLABEL primary\n','hadron-dm:'),
                                  ('DEFAULT JetsonIO\nLABEL primary\nLABEL JetsonIO\n',
                                   'hadron-dm:0/MicroCube640')]:
            conf.write_text(content)
            r = subprocess.run(['bash',str(script),'configure'],env=env,capture_output=True,text=True)
            self.assertEqual(r.returncode,0,r.stdout+r.stderr)
            self.assertEqual(trace.read_text().splitlines()[-1],expected)

    def test_manual_preinst_rejects_wrong_bsp_and_kernel(self):
        if not self.manual:
            self.skipTest('39.2 BSP identity check')
        target, script, env = self.sandbox_script('preinst')
        p=target/'etc/cti/CTI-L4T.version';p.parent.mkdir(parents=True)
        (target/'etc/nv_tegra_release').write_text('# R39 (release), REVISION: 2.0, GCID: test\n')
        for bsp, rc in [('ORIN-AGX-39.2.0-V001',1),('ORIN-AGX-39.2.0-V002',0)]:
            p.write_text(bsp+'\n')
            r=subprocess.run(['bash',str(script),'install'],env=env,capture_output=True,text=True)
            self.assertEqual(r.returncode,rc,r.stdout+r.stderr)
        (self.root/'bin/uname').write_text('#!/bin/sh\necho 6.8.12-other\n')
        r=subprocess.run(['bash',str(script),'install'],env=env,capture_output=True,text=True)
        self.assertNotEqual(r.returncode,0)


if __name__ == '__main__':
    unittest.main()
