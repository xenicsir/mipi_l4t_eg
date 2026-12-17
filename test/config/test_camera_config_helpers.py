#!/usr/bin/env python3
"""Exercise live DT availability checks, including stock nodes without status."""
from pathlib import Path
import json
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'sources/common/Linux_for_Tegra/rootfs/usr/bin/eg_dt_camera_config_set.sh'


class LiveNodeTests(unittest.TestCase):
    def test_ocelot_name_from_current_and_legacy_device_tree(self):
        getter = SCRIPT.with_name('eg_dt_camera_config_get.sh')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            device_tree = root / 'device-tree'
            for port, node in enumerate(('ocelot_b@30', 'titan_c@30')):
                path = device_tree / 'cam_i2cmux' / f'i2c@{port}' / node
                path.mkdir(parents=True)
                (path / 'status').write_bytes(b'okay\0')

            script = getter.read_text().replace('/proc/device-tree', str(device_tree))
            script = script.replace('/sys/bus/i2c/devices', str(root / 'i2c-devices'))
            output = subprocess.check_output(['bash', '-s', '--', '--json'], text=True, input=script)
            cameras = json.loads(output)['cameras']
            self.assertEqual({port: info['type'] for port, info in cameras.items()},
                             {'port_0': 'Ocelot', 'port_1': 'Ocelot'})

    def test_status_defaults_and_multiple_nodes(self):
        source = SCRIPT.read_text()
        function = re.search(r'^_live_node_active\(\) \{.*?^\}', source, re.M | re.S).group()
        for values, expected in [([], 1), ([None], 0), ([b'okay\0'], 0),
                                 ([b'disabled\0'], 1), ([b'disabled\0', None], 0)]:
            with self.subTest(values=values), tempfile.TemporaryDirectory() as tmp:
                paths = []
                for i, value in enumerate(values):
                    node = Path(tmp) / ('sensor' + str(i))
                    node.mkdir()
                    if value is not None:
                        (node / 'status').write_bytes(value)
                    paths.append(str(node))
                # Only replace discovery; execute the production helper unchanged.
                body = 'find() { for node in "${nodes[@]}"; do printf "%s\\n" "$node"; done; }\n'
                body += 'nodes=("$@")\n' + function + '\n_live_node_active "sensor*"\n'
                result = subprocess.run(['bash', '-c', body, 'helper-test'] + paths,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertEqual(result.stderr, '')


if __name__ == '__main__':
    unittest.main()
