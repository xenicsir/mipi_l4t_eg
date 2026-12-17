#!/usr/bin/env python3
"""Run paced camera regression tests on a Jetson using its generated commands."""

import argparse
import array
import datetime
import hashlib
import json
import math
import pwd
from contextlib import contextmanager
import os
from pathlib import Path
import re
import resource
import shlex
import signal
import shutil
import subprocess
import sys
import tempfile
import time

from v4l2_contract import validate_metadata, check_rejections, parse_current, parse_details


def corruption_policy(camera_name, count, first_index=None, last_index=None):
    """Temporary Dione exception: exactly one error on the first dequeued buffer."""
    tolerated = (camera_name.lower().startswith('dione') and count == 1
                 and first_index == 0 and last_index == 0)
    return dict(accepted=count == 0 or tolerated, startup_exception=tolerated,
                corrupt_buffers=count, first_corrupt_index=first_index,
                last_corrupt_index=last_index)


class Camera:
    """Plain record, compatible with the Python 3.6 runtime on legacy targets."""
    def __init__(self, port, name, connected, sysfs='', device='', video='',
                 conformant_y14=False, groups=None):
        self.port = port
        self.name = name
        self.connected = connected
        self.sysfs = sysfs
        self.device = device
        self.video = video
        self.conformant_y14 = conformant_y14
        self.nvmm_exclusions = {}
        self.native_size = None
        self.reported_format = None
        self.unsupported_reason = None
        self.groups = [] if groups is None else groups

    @property
    def enginecore(self):
        return Path(self.device).name.startswith('eg-ec-mipi-')

    @property
    def key(self):
        return Path(self.sysfs).name


def parse_configuration(text):
    text = re.sub(r'\x1b\[[0-9;]*m', '', text)
    headers = list(re.finditer(
        r'^\s*Port (\d+): (.*?) \((connected|not connected)\)\s*$', text, re.M))
    cameras = []
    for i, match in enumerate(headers):
        block = text[match.end():headers[i + 1].start() if i + 1 < len(headers) else len(text)]
        camera = Camera(int(match[1]), match[2], match[3] == 'connected')
        resolution = re.search(r'^\s*Resolution:\s*(\d+)x(\d+)', block, re.M)
        pixel = re.search(r"^\s*Pixel format:\s*'([^']+)'", block, re.M)
        warning = re.search(r'^\s*Warning:\s*(.+)', block, re.M)
        if resolution: camera.native_size = (int(resolution[1]), int(resolution[2]))
        if pixel: camera.reported_format = pixel[1]
        if warning: camera.unsupported_reason = warning[1]
        camera.conformant_y14 = bool(re.search(r'Y14 layout:\s*14 bits right-aligned', block))
        camera.nvmm_exclusions = dict(re.findall(r'^\s*NVMM unavailable for ([A-Z0-9_]+): (.+)$', block, re.M))
        for field, label in [('sysfs', 'Sysfs'), ('device', 'I2C device'), ('video', 'Video device')]:
            value = re.search(r'^\s*' + label + r':\s*(\S+)', block, re.M)
            if value:
                setattr(camera, field, value[1])
        for line in block.splitlines():
            line = line.strip()
            for prefix, tool in [('v4l2-ctl ', 'v4l2'), ('rt_frame_monitor.py ', 'monitor'),
                                 ('gst-launch-1.0 ', 'gst'), ('env __GL_YIELD=USLEEP gst-launch-1.0 ', 'gst')]:
                if not line.startswith(prefix):
                    continue
                if tool == 'v4l2':
                    camera.groups.append({})
                if not camera.groups:
                    raise ValueError('Streaming command without a V4L2 command')
                # Keep the primary command when optional variants follow it
                # (for example the MicroLynx single-line crop).
                words = shlex.split(line)
                if tool == 'gst' and 'egv4l2camerasrc' in words:
                    tool = 'gst_nvmm'
                camera.groups[-1].setdefault(tool, words)
                if tool in ('gst', 'gst_nvmm') and 'videocrop' not in words:
                    camera.groups[-1].setdefault('_gst_commands', []).append(words)
        if camera.connected and not (all((camera.sysfs, camera.device, camera.video)) and (camera.groups or camera.unsupported_reason)):
            raise ValueError('Incomplete connected camera description: ' + camera.name)
        cameras.append(camera)
    return cameras


def format_spec(group):
    spec = next(x for x in group['v4l2'] if x.startswith('--set-fmt-video='))
    dimensions = re.search(r'width=(\d+),height=(\d+)', spec)
    if not dimensions or 'pixelformat=' not in spec:
        raise ValueError('Missing format or dimensions')
    return int(dimensions[1]), int(dimensions[2]), spec.split('pixelformat=', 1)[1]


def parse_negotiated_format(text):
    fmt = re.search(r"Pixel Format\s*:\s*'([^']+)'", text)
    dimensions = re.search(r'Width/Height\s*:\s*(\d+)\s*/\s*(\d+)', text)
    size = re.search(r'Size Image\s*:\s*(\d+)', text)
    return dict(format=fmt[1] if fmt else None,
                width=int(dimensions[1]) if dimensions else None,
                height=int(dimensions[2]) if dimensions else None,
                image_size=int(size[1]) if size else 0)


def parse_format_enumeration(text):
    headers = list(re.finditer(r"^\s*(?:\[\d+\]:\s*'([^']+)'|Pixel Format\s*:\s*'([^']+)')", text, re.M))
    formats = [m[1] or m[2] for m in headers]
    errors = []
    duplicates = sorted({fmt for fmt in formats if formats.count(fmt) > 1})
    if duplicates:
        errors.append('Duplicate fourcc: ' + ', '.join(duplicates))
    for i, header in enumerate(headers):
        block = text[header.end():headers[i + 1].start() if i + 1 < len(headers) else len(text)]
        sizes = re.findall(r'Size:\s*Discrete (\d+x\d+)', block)
        duplicates = sorted({size for size in sizes if sizes.count(size) > 1})
        if duplicates:
            errors.append('Duplicate dimensions for %s: %s' % (formats[i], ', '.join(duplicates)))
    return [fmt for i,fmt in enumerate(formats) if fmt not in formats[:i]], errors


def ec_code(pixel_format):
    match = re.search(r"'([^']+)'", pixel_format)
    fmt = (match[1] if match else pixel_format).strip()
    if fmt == 'Y16':
        return 20
    if fmt in ('AR24', 'AB24'):
        return 21
    if fmt == 'YUYV':
        return 22
    raise ValueError('Unsupported EngineCore pixel format: ' + pixel_format)


def streaming_command(tool, group, frames, folder, raw=None):
    args = list(group[tool])
    if tool == 'v4l2':
        args += ['--stream-count=' + str(frames), '--stream-to=' + str(raw)]
    elif tool == 'monitor':
        args += ['--num-frames=' + str(frames), '--base-dir=' + str(folder)]
    else:
        source = 'egv4l2camerasrc' if 'egv4l2camerasrc' in args else 'v4l2src'
        args.insert(args.index(source) + 1, 'num-buffers=' + str(frames))
        i = next(args.index(name) for name in ('videoconvert', 'nvvidconv', 'nv3dsink', 'fakesink') if name in args)
        args[i:i] = ['identity', 'name=regression_probe', 'silent=false', '!']
    return args


def camera_family(device):
    family = Path(device).name.split('-', 1)[0]
    return 'ocelot' if family == 'titan' else family


def register_read_plan(camera):
    """Build read-only control checks from the discovered camera, not its port."""
    if camera.enginecore:
        if camera.groups:
            width,height,pixel=format_spec(camera.groups[0])
        else:
            width,height=camera.native_size;pixel=camera.reported_format
        return [dict(name=name,command=['ECSwCtrl','-i','i2c','-d',camera.device,'-c','ru '+hex(address)],
                     kind='ec_integer',expected=value)
                for name,address,value in [('width',0x180,width),('height',0x184,height),('pixel-format',0x260,ec_code(pixel))]]
    family = camera_family(camera.device)
    if family == 'dioneir':
        match = re.fullmatch(r'dioneir-i2c-(\d+)-[0-9a-fA-F]{4}-([0-9a-fA-F]{2})',
                             Path(camera.device).name)
        if not match:
            raise ValueError('Cannot determine Dione bus and FPGA address: ' + camera.device)
        prefix = ['dioneCtrl.py', '--device-type', 'I2C', '--bus', match[1],
                  '--dev-addr', hex(int(match[2], 16))]
        registers = (0x2f028, 0x2f02c, 0x80194)
        pixel_formats = [0x01080001, 0x01100007, 0x02180014]
    elif family in ('ilumos', 'ocelot', 'microlynx'):
        prefix = ['egCamCtrl.py', camera.device]
        registers = {'ilumos': (0x50000000, 0x50000004, 0x50000008),
                     'ocelot': (0x500e0000, 0x500e0004, 0x500e0010),
                     'microlynx': (0x500e0008, 0x500e000c, 0x500e0018)}[family]
        pixel_formats = [0x01100007, 0x01100025]
    else:
        return []
    width, height, _ = format_spec(camera.groups[0])
    checks = []
    for name, address, expected in [('width', registers[0], width),
                                    ('height', registers[1], height),
                                    ('pixel-format', registers[2], pixel_formats)]:
        checks.append(dict(name=name, command=prefix + ['read_reg32', hex(address)],
                           kind='integer', expected=expected))
    for name, address in [('model', 0x44), ('serial', 0x144)]:
        checks.append(dict(name=name, command=prefix + ['read_string', hex(address), '64'],
                           kind='string'))
    return checks


def validate_register_read(check, returncode, text):
    if returncode:
        return False, None
    if check['kind'] == 'ec_integer':
        value = parse_ec_integer(text)
        return value==check['expected'],value
    if check['kind'] == 'integer':
        # egCamCtrl prints address = value; dioneCtrl prints just value.
        match = re.search(r'=\s*(0x[0-9a-fA-F]+)', text)
        if not match:
            match = re.search(r'^\s*(0x[0-9a-fA-F]+)', text, re.M)
        if not match:
            return False, None
        value = int(match[1], 16)
        expected = check['expected']
        return (value in expected if isinstance(expected, list) else value == expected), value
    value = text.split(' = ', 1)[-1].strip().strip("'\"\x00\xff\ufffd")
    # An empty string can be printed as "address =" without a trailing space.
    if re.fullmatch(r'0x[0-9a-fA-F]+\s*=', value):
        value = ''
    return bool(value), value


def parse_ec_integer(text):
    match = re.fullmatch(r'\s*(0x[0-9a-fA-F]+)\s+(\d+)\s*', text)
    if match and int(match[1], 16) == int(match[2]):
        return int(match[2])
    return None


def parse_frame_rate(text):
    value = text.strip()
    if not re.fullmatch(r'[+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?', value):
        raise ValueError('Invalid ECSwCtrl framerate response: ' + repr(value))
    rate = float(value)
    if not math.isfinite(rate) or rate <= 0:
        raise ValueError('Camera framerate must be finite and positive')
    return rate


def read_enginecore(runner, camera, label, command, *, before=None, parse=parse_ec_integer):
    """Retry a failed read without changing camera state or accepting a wrong value."""
    delay = runner.enginecore_control_pause()
    if before:
        runner.pause(delay, before)
    for attempt in range(runner.options.register_read_retries + 1):
        if attempt:
            runner.pause(delay, 'before retrying EngineCore register read')
        record, text = runner.run(label, ['ECSwCtrl', '-i', 'i2c', '-d', camera.device, '-c', command])
        value = None
        if record['returncode'] == 0:
            try:
                value = parse(text)
            except ValueError:
                pass
        if value is not None:
            if attempt:
                runner.event('EngineCore register read succeeded after retry', camera=camera.name,
                             command=command, attempt=attempt + 1, log=record.get('log'))
            break
        runner.event('EngineCore register read failed', camera=camera.name, command=command,
                     attempt=attempt + 1, response=text.strip(), log=record.get('log'))
    return record, text, value


def timestamp_cadence(values, warmup=1.0):
    if not values or any(b <= a for a, b in zip(values, values[1:])):
        return dict(steady_fps=None, steady_seconds=0, steady_frames=0)
    kept = [v for v in values if v >= values[0] + warmup]
    span = kept[-1] - kept[0] if len(kept) > 1 else 0
    return dict(steady_fps=(len(kept)-1)/span if span else None,
                steady_seconds=span, steady_frames=len(kept))


def v4l2_buffers(text):
    modern = re.findall(r'^cap dqbuf:.*$', text, re.M)
    if modern:
        result = []
        for line in modern:
            stamp = re.search(r'\bts:\s*([0-9]+\.[0-9]+)', line)
            result.append(dict(timestamp=float(stamp[1]) if stamp else None,
                               corrupt=bool(re.search(r'\([^)]*\berror\b', line))))
        return result
    result = []
    for block in re.split(r'^\s*Index\s*:', text, flags=re.M)[1:]:
        stamp = re.search(r'^\s*Timestamp\s*:\s*([0-9]+\.[0-9]+)s', block, re.M)
        flags = re.search(r'^\s*Flags\s*:\s*([^\r\n]*)', block, re.M)
        if stamp and re.search(r'^\s*Sequence\s*:\s*\d+', block, re.M):
            result.append(dict(timestamp=float(stamp[1]),
                               corrupt=bool(flags and re.search(r'\berror\b', flags[1], re.I))))
    return result


def stream_cadence(tool, text):
    if tool == 'monitor':
        rows = re.findall(r'FPS_RESULT (\{[^\r\n]+\})', text)
        return json.loads(rows[-1]) if rows else {}
    if tool == 'v4l2':
        buffers = v4l2_buffers(text)
        values = [b['timestamp'] for b in buffers] if all(b['timestamp'] is not None for b in buffers) else []
    else:
        values = [int(h)*3600+int(m)*60+float(s) for h,m,s in
                  re.findall(r'last-message = chain.*?\bpts:\s*(\d+):(\d+):(\d+\.\d+)', text)]
        # Older v4l2src can clamp several pre-base-time startup buffers to
        # PTS zero. Keep their counts/integrity checks, but do not let repeated
        # startup zeros invalidate cadence measured after the warmup period.
        zeros = 0
        for value in values:
            if value != 0:
                break
            zeros += 1
        measured = timestamp_cadence(values[max(0, zeros-1):])
        measured['startup_zero_pts'] = zeros
        return dict(capture=measured, processing=measured)
    measured = timestamp_cadence(values)
    return dict(capture=measured, processing=measured)


def rate_matches(measured, expected, tolerance):
    return bool(measured and measured.get('steady_fps') is not None
                and measured.get('steady_seconds', 0) >= 1.0
                and abs(measured['steady_fps'] - expected) <= expected*tolerance)


def local_x11(display):
    return bool(re.fullmatch(r'(?:unix/?)?:[0-9]+(?:\.[0-9]+)?', display or ''))


def raw_capture_directory(required_bytes):
    """Prefer RAM for transient frame dumps, leaving headroom for the pipeline."""
    reserve = 256 * 1024 * 1024
    try:
        filesystem = os.statvfs('/dev/shm')
        free_bytes = filesystem.f_bavail * filesystem.f_frsize
        available = re.search(r'^MemAvailable:\s+(\d+)\s+kB$',
                              Path('/proc/meminfo').read_text(), re.M)
        if (available and free_bytes >= required_bytes + reserve
                and int(available[1]) * 1024 >= required_bytes + reserve):
            return '/dev/shm'
    except OSError:
        pass
    return None


def active_x11_outputs(text):
    """XRandR connector status and active mode; a bare X server is insufficient."""
    return re.findall(r'^(\S+)\s+connected(?:\s+primary)?\s+\d+x\d+[+-]\d+[+-]\d+(?:\s|$)', text, re.M)


def capture_accepted(record, functional=False):
    if functional and 'functional_pass' in record:
        return record['functional_pass']
    return record.get('pass', record.get('status') in ('not_run', 'not applicable'))


def capture_check(record):
    if record.get('status') == 'not_run':
        return dict(status='not_run', reason=record['reason'])
    return dict(passed=record['pass'])


class Runner:
    def __init__(self, options):
        self.options = options
        self.out = options.output.resolve()
        self.out.mkdir(parents=True, exist_ok=False)
        self.incoming_env = os.environ.copy()
        self.forwarded_env = None
        self.local_display_available = False
        self.local_display_reason = 'Local display has not been checked'
        self.skipped_captures = []
        self.env = os.environ.copy()
        self.env.update(DISPLAY=options.display or ":0", QT_X11_NO_MITSHM='1', PYTHONUNBUFFERED='1')
        self.results = []
        self.register_results = []
        self.format_results = []
        self.xeneth_results = []
        self.events = []
        self.environment_results = []
        self.pixel_results = []
        self.camera_state_results = []
        self.control_results = []
        self.reference_results = []
        self.reference_capabilities = {}
        self.stop_results = []
        self.kernel = None
        self.rejection_results = []
        release = Path("/etc/nv_tegra_release")
        match = re.search(r"# R(\d+)", release.read_text()) if release.is_file() else None
        self.l4t_major = int(match[1]) if match else None
        self.fps_reads = []
        self.fps_targets = {}
        self.counter = 0
        self.cancelled = False
        self.lock = None

    def event(self, message, **fields):
        record = dict(time=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                      message=message, **fields)
        self.events.append(record)
        print(record['time'], message, json.dumps(fields), flush=True)
        self.save()

    def save(self):
        tmp = self.out / 'results.json.new'
        tmp.write_text(json.dumps(dict(options=vars(self.options), results=self.results, register_results=self.register_results, format_results=self.format_results, xeneth_results=self.xeneth_results,
                                       kernel_checks=self.kernel.summary() if self.kernel else dict(available=False, complete=False),
                                       kernel_coverage_complete=self.kernel.summary()['complete'] if self.kernel else False,
                                       stop_results=self.stop_results,
                                       stop_coverage_complete=bool(self.stop_results) and all(x.get("coverage_complete", False) for x in self.stop_results),
                                       events=self.events, environment_results=self.environment_results, pixel_results=self.pixel_results,
                                       camera_reference_results=self.reference_results, native_rejection_results=self.rejection_results, control_results=self.control_results, camera_state_results=self.camera_state_results,
                                       camera_reference_coverage=self.reference_coverage(),
                                       camera_reference_coverage_complete=self.reference_coverage()['complete'],
                                       environment_coverage_complete=not self.skipped_captures and not any(x.get("status")=="not_run" for x in self.environment_results),
                                       pixel_coverage_complete=not any(x.get('status')=='not_run' for x in self.pixel_results),
                                       local_display=dict(available=self.local_display_available, reason=self.local_display_reason),
                                       skipped_captures=self.skipped_captures,
                                       display_coverage_complete=self.local_display_available and not self.skipped_captures,
                                       fps_reads=self.fps_reads), indent=2, default=str) + '\n')
        tmp.replace(self.out / 'results.json')

    def reference_coverage(self):
        expected = {(key, fmt.strip()) for key, formats in getattr(self, 'reference_capabilities', {}).items() for fmt in formats}
        checked = {(r['key'], r['format'].strip()) for r in self.reference_results if r.get('passed') is True}
        missing = sorted(expected - checked)
        return dict(complete=bool(expected) and not missing and all(r.get('passed') is True for r in self.reference_results),
                    missing=[dict(key=key, format=fmt) for key, fmt in missing])

    def pause(self, seconds, reason):
        if seconds:
            self.event('Waiting', seconds=seconds, reason=reason)
            time.sleep(seconds)

    def enginecore_control_pause(self):
        # Keep --control-pause as a common minimum, including existing overrides.
        return max(self.options.control_pause, self.options.ec_control_pause)

    def run(self, label, args, check=False, timeout=None):
        if self.kernel:
            self.kernel.collect(label+'-before')
        self.counter += 1
        path = self.out / ('%04d-' % self.counter + re.sub(r'[^\w.-]', '_', label) + '.log')
        usage_before = resource.getrusage(resource.RUSAGE_CHILDREN)
        start = time.monotonic()
        process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   env=self.env, start_new_session=True)
        data = b''
        try:
            data, _ = process.communicate(timeout=timeout or self.options.timeout)
            rc = process.returncode
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as error:
            # Kill the entire capture pipeline, including children of the monitor.
            for sig, delay in ((signal.SIGINT, 2), (signal.SIGTERM, 1), (signal.SIGKILL, 1)):
                try:
                    os.killpg(process.pid, sig)
                except ProcessLookupError:
                    data, _ = process.communicate()
                    break
                try:
                    data, _ = process.communicate(timeout=delay)
                    break
                except subprocess.TimeoutExpired:
                    continue
            else:
                data, _ = process.communicate()
            rc = 124
            if isinstance(error, KeyboardInterrupt):
                path.write_bytes(data)
                if self.kernel:
                    self.kernel.collect(label+'-interrupted')
                raise
        elapsed = time.monotonic() - start
        usage_after = resource.getrusage(resource.RUSAGE_CHILDREN)
        cpu_user = usage_after.ru_utime - usage_before.ru_utime
        cpu_system = usage_after.ru_stime - usage_before.ru_stime
        text = data.decode(errors='replace')
        path.write_text(text)
        record = dict(command=args, returncode=rc, seconds=round(elapsed, 3),
                      cpu_user_seconds=round(cpu_user, 6), cpu_system_seconds=round(cpu_system, 6),
                      cpu_percent_one_core=round(100 * (cpu_user + cpu_system) / elapsed, 3),
                      cpu_scope='process and waited children; startup/shutdown included', log=path.name)
        if self.kernel:
            record['kernel'] = self.kernel.collect(label)
        if check and rc:
            raise RuntimeError(str(record))
        return record, text

    def qualify_kernel(self, record, camera, integrity):
        if 'kernel' in record:
            from kernel_capture_log import qualify
            qualify(record['kernel'], camera.name, integrity)

    def finish_kernel(self):
        if self.kernel is not None:
            self.kernel.collect('campaign-tail')

    def test_stop_suite(self, cameras):
        if getattr(self.options, 'skip_stop_tests', False):
            self.stop_results.append(dict(status='not_run', reason='Explicit --skip-stop-tests', coverage_complete=False))
            self.save()
            return True
        from camera_stop_tests import StopSuite
        suite = StopSuite(self)
        self.stop_results.append(suite.report)
        try:
            return suite.execute(cameras)
        finally:
            self.save()

    def discover(self):
        _, text = self.run('generated-commands', ['eg_dt_camera_config_get.sh', '--all-streaming-backends'], check=True)
        return parse_configuration(text)

    def refresh(self, key):
        for camera in self.discover():
            if camera.key == key and camera.connected:
                return camera
        raise RuntimeError('Camera no longer detected: ' + key)

    def idle(self, cameras):
        for camera in cameras:
            if camera.video:
                record, text = self.run('check-camera-idle', ['fuser', camera.video])
                if record['returncode'] == 0:
                    raise RuntimeError('Camera already in use: ' + camera.video + ' ' + text)
                if record['returncode'] != 1:
                    raise RuntimeError('Cannot verify camera is idle: ' + camera.video)

    def setup(self):
        from kernel_capture_log import KernelCaptureLog
        self.kernel = KernelCaptureLog(self.out)
        import fcntl
        self.lock = open('/run/lock/eg-camera-regression.lock', 'w')
        fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.run('inventory', ['sh', '-c', '''uname -a
cat /etc/nv_tegra_release
dpkg-query -W 'jetson-l4t-*eg*'
gst-launch-1.0 --version
media-ctl -p
for m in eg_ec_mipi dione_ir ilumos microlynx ocelot titan tegra_camera; do
 if test -d /sys/module/$m; then
  echo MODULE=$m
  cat /sys/module/$m/srcversion 2>/dev/null
  modinfo -F srcversion $m
  modinfo -n $m | xargs sha256sum
  if test -f /sys/module/$m/notes/.note.gnu.build-id; then od -An -tx1 /sys/module/$m/notes/.note.gnu.build-id; fi
 fi
done
sha256sum /usr/bin/eg_dt_camera_config_get.sh /usr/bin/rt_frame_monitor.py
cat /proc/sys/kernel/random/boot_id
'''], check=True)
        if not self.options.registers_only and not getattr(self.options, "contracts_only", False) and not getattr(self.options, 'camera_references_only', False) and not getattr(self.options, 'stop_tests_only', False):
            self.setup_displays()
        if shutil.which('gst-inspect-1.0'):
            plugin_record, plugin_text = self.run('nvmm-plugin', ['gst-inspect-1.0', 'egv4l2camerasrc'])
            plugin_path = re.search(r'^\s*Filename\s+(.+)$', plugin_text, re.M)
            if plugin_record['returncode'] == 0 and plugin_path and Path(plugin_path[1]).is_file():
                self.event('NVMM plugin identity', path=plugin_path[1],
                           sha256=hashlib.sha256(Path(plugin_path[1]).read_bytes()).hexdigest())
        self.event('Test script', sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
        self.event('Test kit', sha256={p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                   for p in sorted(Path(__file__).resolve().parent.iterdir()) if p.suffix in ('.py', '.c')})
        self.run('dmesg-before', ['dmesg'])

    def check_local_display(self):
        if not self.local_display_available:
            return False
        if not shutil.which('xrandr'):
            reason = 'Cannot verify an active monitor: xrandr is unavailable'
        else:
            record, text = self.run('check-active-monitor', ['xrandr', '--current'], timeout=3)
            outputs = active_x11_outputs(text) if record['returncode'] == 0 else []
            if outputs:
                self.local_display_reason = None
                return True
            reason = ('No active monitor reported by XRandR' if record['returncode'] == 0
                      else 'Cannot query the local monitor with XRandR')
        self.local_display_available = False
        self.local_display_reason = reason
        return False

    def setup_displays(self):
        _, text = self.run('xorg-process', ['pgrep', '-a', 'Xorg'])
        authorities = ([self.options.xauthority] if self.options.xauthority else [])
        authorities += re.findall(r'-auth\s+(\S+)', text)
        authorities += [str(Path.home() / '.Xauthority'), '/home/jetson/.Xauthority']
        displays = ([self.options.display] if self.options.display else
                    [':' + path.name[1:] for path in sorted(Path('/tmp/.X11-unix').glob('X[0-9]*'))])
        found = False
        active = False
        x11_query_available = bool(shutil.which('xdpyinfo'))
        for display in ([] if self.options.no_local_display or not x11_query_available else displays):
            for authority in authorities:
                if not Path(authority).is_file():
                    continue
                self.env.update(DISPLAY=display, XAUTHORITY=authority)
                record, _ = self.run('check-local-display', ['xdpyinfo'], timeout=3)
                if record['returncode'] == 0:
                    found = True
                    self.local_display_available = True
                    active = self.check_local_display()
                    break
            if active: break
        if not found:
            self.local_display_reason = ('Local display explicitly disabled' if self.options.no_local_display
                                         else 'xdpyinfo is unavailable' if not x11_query_available
                                         else 'No accessible local X11 server')
        if not self.local_display_available:
            self.environment_results.append(dict(context='local-display', status='not_run',
                                                 reason=self.local_display_reason))
            self.event('Local display tests unavailable', reason=self.local_display_reason)
        else:
            self.event('Display available', display=self.env.get('DISPLAY'), authority=self.env.get('XAUTHORITY'))
        forwarded = self.options.forwarded_display or self.incoming_env.get('DISPLAY')
        if forwarded and not local_x11(forwarded) and x11_query_available:
            candidates = [self.options.forwarded_xauthority, self.incoming_env.get('XAUTHORITY')]
            sudo_user = self.incoming_env.get('SUDO_USER')
            if sudo_user:
                candidates.append(str(Path(pwd.getpwnam(sudo_user).pw_dir)/'.Xauthority'))
            candidates += [str(Path.home()/'.Xauthority'), '/home/jetson/.Xauthority']
            for authority in candidates:
                if not authority or not Path(authority).is_file(): continue
                environment = dict(self.env, DISPLAY=forwarded, XAUTHORITY=authority)
                with self.environment(environment):
                    record, _ = self.run('check-forwarded-display', ['xdpyinfo'], timeout=3)
                if record['returncode'] == 0:
                    self.forwarded_env = environment
                    self.event('Forwarded X11 available', display=forwarded, authority=authority)
                    break
        if self.forwarded_env is None:
            self.environment_results.append(dict(context='forwarded-streams', status='not_run',
                reason='No working forwarded X11 connection; use ssh -X and preserve DISPLAY/XAUTHORITY',
                **({'passed': False} if self.options.require_forwarded_x11 else {})))
            self.event('Forwarded X11 unavailable', required=self.options.require_forwarded_x11)
            if self.options.require_forwarded_x11:
                raise RuntimeError('A working SSH X11 connection is required; preserve DISPLAY and XAUTHORITY through sudo')

    @contextmanager
    def environment(self, environment):
        previous = self.env
        self.env = environment
        try:
            yield
        finally:
            self.env = previous

    def read_frame_rate(self, camera):
        if not camera.enginecore:
            return None
        record, text, value = read_enginecore(self, camera, 'framerate-' + camera.key, 'rf 0x210',
                                             before='before EngineCore framerate read', parse=parse_frame_rate)
        result = dict(key=camera.key, command=record, passed=value is not None)
        self.fps_reads.append(result)
        if value is None:
            self.save()
            raise RuntimeError('Invalid ECSwCtrl framerate response: ' + repr(text.strip()))
        result['fps'] = value
        self.fps_targets[camera.key] = value
        self.event('Camera framerate reference', camera=camera.name, fps=value, feature='rf 0x210')
        return value

    def test_environments(self, camera, group, label):
        expected_format = format_spec(group)
        headless = dict(self.env)
        headless.pop('DISPLAY', None)
        headless.pop('WAYLAND_DISPLAY', None)
        simulated = dict(self.env, DISPLAY='localhost:65530.0')
        contexts = [('local', self.env), ('forwarded-selection', simulated), ('no-display', headless)]
        reference_json = None
        passed = True
        for context, environment in contexts:
            for args in ([], ['--all-streaming-backends'], ['--json']):
                variant = 'json' if '--json' in args else 'all' if args else 'default'
                with self.environment(environment):
                    record, text = self.run(label+'-config-'+context+'-'+variant,
                                            ['eg_dt_camera_config_get.sh']+args)
                okay = record['returncode'] == 0
                reason = None
                try:
                    if variant == 'json':
                        data = json.loads(text)
                        entry = data['cameras']['port_'+str(camera.port)]
                        assert entry['video_device'] == camera.video and entry['status'] == 'connected'
                        assert data['camera_count'] == len(data['cameras'])
                        if reference_json is None: reference_json = data
                        assert data == reference_json
                    else:
                        current = next(c for c in parse_configuration(text) if c.key == camera.key)
                        candidate = next(g for g in current.groups if format_spec(g) == expected_format)
                        expected = set()
                        if context == 'local' and 'gst_nvmm' in group:
                            expected.add('gst_nvmm')
                        if 'gst' in group and (variant == 'all' or not expected): expected.add('gst')
                        actual = {key for key in ('gst', 'gst_nvmm') if key in candidate}
                        assert actual == expected, (actual, expected)
                        assert len(candidate.get('_gst_commands', [])) == len(expected)
                        assert candidate['monitor'] == group['monitor']
                except (ValueError, KeyError, StopIteration, AssertionError) as error:
                    okay, reason = False, str(error)
                self.environment_results.append(dict(key=camera.key, format=expected_format[2], context=context,
                    test='config-'+variant, passed=okay, reason=reason, record=record))
                passed = passed and okay
        # This rejection must occur before any attempt to access a camera.
        with self.environment(simulated):
            record, text = self.run(label+'-reject-forwarded-nvmm', ['rt_frame_monitor.py',
                '-d', '/dev/eg-regression-nonexistent', '--backend', 'nvmm', '--display'])
        okay = record['returncode'] == 2 and 'local X11' in text
        self.environment_results.append(dict(key=camera.key, format=expected_format[2],
            context='forwarded-selection', test='forced-nvmm-rejected', passed=okay, record=record))
        passed = passed and okay
        stream_contexts = [('headless', headless, group)]
        if self.forwarded_env is not None:
            with self.environment(self.forwarded_env):
                record, text = self.run(label+'-forwarded-config', ['eg_dt_camera_config_get.sh'])
            forwarded_camera = next(c for c in parse_configuration(text) if c.key == camera.key)
            remote_group = next(g for g in forwarded_camera.groups if format_spec(g) == expected_format)
            stream_contexts.append(('forwarded', self.forwarded_env, remote_group))
        for context, environment, selected_group in stream_contexts:
            selected_group = {k: list(v) if isinstance(v, list) else v for k,v in selected_group.items()}
            if context == 'headless':
                selected_group['monitor'] = [v for v in selected_group['monitor'] if v != '--display']
                for tool in ('gst', 'gst_nvmm'):
                    if tool not in selected_group: continue
                    selected_group[tool] = ['fakesink' if v in ('nv3dsink','autovideosink','ximagesink') else v
                                           for v in selected_group[tool]]
            for backend in ('classic', 'auto', 'nvmm'):
                if backend == 'nvmm' and 'gst_nvmm' not in selected_group: continue
                with self.environment(environment):
                    record = self.capture(camera, selected_group, 'monitor', label+'-'+context+'-'+backend,
                                          backend, display_context=context)
                self.environment_results.append(dict(key=camera.key, format=expected_format[2], context=context,
                    test='monitor-'+backend, record=record, **capture_check(record)))
                passed = passed and capture_accepted(record)
            for tool in ('gst','gst_nvmm'):
                if tool not in selected_group: continue
                with self.environment(environment):
                    record = self.capture(camera, selected_group, tool, label+'-'+context, display_context=context)
                self.environment_results.append(dict(key=camera.key, format=expected_format[2], context=context,
                    test=tool, record=record, **capture_check(record)))
                passed = passed and capture_accepted(record)
        self.event('Environment cases complete', camera=camera.name, format=expected_format[2], passed=passed)
        return passed

    def test_registers(self, camera, phase):
        checks = register_read_plan(camera)
        if not checks:
            self.event('Register checks not applicable', camera=camera.name,
                       reason='No dioneCtrl/egCamCtrl interface for this family')
            return True
        result = dict(key=camera.key, camera=camera.name, phase=phase, reads=[], passed=False)
        self.register_results.append(result)
        for check in checks:
            label = '%s-%s-register-%s' % (camera.key, phase, check['name'])
            if camera.enginecore:
                record, _, value = read_enginecore(self, camera, label, check['command'][-1],
                                                  before='before register read')
                passed = value == check['expected']
            else:
                self.pause(self.options.control_pause, 'before register read')
                record, text = self.run(label, check['command'])
                passed, value = validate_register_read(check, record['returncode'], text)
            result['reads'].append(dict(record, name=check['name'], value=value,
                                        expected=check.get('expected'), passed=passed))
            self.save()
            if not passed:
                self.event('Register read failed', camera=camera.name, phase=phase,
                           register=check['name'], log=record['log'])
                return False
        result['passed'] = True
        self.event('Register reads complete', camera=camera.name, phase=phase, count=len(checks))
        return True

    def test_fixed_preview(self, camera, group, label):
        """Also cover the default mapping when generated commands request normalization."""
        if '--normalize' not in group.get('monitor', []):
            return True
        fixed = dict(group)
        fixed['monitor'] = [arg for arg in group['monitor'] if arg != '--normalize']
        if 'gst_nvmm' in group:
            fixed['gst_nvmm'] = ['normalize=false' if arg == 'normalize=true' else arg
                                 for arg in group['gst_nvmm']]
        cases = [('local', self.env, 'monitor', 'classic')]
        if 'gst_nvmm' in group:
            cases += [('local', self.env, 'monitor', 'nvmm'), ('local', self.env, 'gst_nvmm', None)]
        if self.forwarded_env is not None:
            cases.append(('forwarded', self.forwarded_env, 'monitor', 'classic'))
        passed = True
        for context, environment, tool, backend in cases:
            with self.environment(environment):
                record = self.capture(camera, fixed, tool,
                    label + '-fixed-' + context + '-' + (backend or tool), backend, display_context=context)
            self.environment_results.append(dict(key=camera.key, format=format_spec(group)[2],
                context=context, test='fixed-' + tool + '-' + (backend or 'default'),
                record=record, **capture_check(record)))
            passed = passed and capture_accepted(record)
            self.save()
        return passed

    def test_xeneth(self, camera, phase):
        family = camera_family(camera.device)
        if self.options.skip_xeneth or family not in ('ilumos', 'microlynx', 'ocelot'):
            return True
        result = dict(key=camera.key, camera=camera.name, phase=phase, commands=[], passed=False)
        self.xeneth_results.append(result)
        binary = self.options.xeneth_minimal
        if not shutil.which(binary):
            result['error'] = 'Build egXenethMinimal or provide --xeneth-minimal PATH'
            self.event('Xeneth test unavailable', camera=camera.name, error=result['error'])
            return False
        width = register_read_plan(camera)[0]
        commands = [['probe'], ['read32', width['command'][-1], str(self.options.xeneth_reads)]]
        for args in commands:
            self.pause(self.options.control_pause, 'before Xeneth minimal control test')
            record, text = self.run('%s-%s-xeneth-%s' % (camera.key, phase, args[0]),
                                    [binary, camera.device] + args)
            result['commands'].append(record)
            if record['returncode'] == 3 and args[0] == 'probe' and family == 'ilumos':
                result.update(status='not applicable', reason='Firmware uses basic I2C, not GenCP', passed=True)
                self.event('Xeneth not applicable', camera=camera.name, reason=result['reason'])
                return True
            passed = record['returncode'] == 0
            if args[0] == 'read32':
                value = re.search(r'reads=(\d+) value=([0-9a-fA-F]{8})', text)
                passed = passed and value is not None and int(value[1]) == self.options.xeneth_reads
                passed = passed and value is not None and int(value[2], 16) == width['expected']
            record['passed'] = bool(passed)
            self.save()
            if not passed:
                self.event('Xeneth test failed', camera=camera.name, phase=phase, log=record['log'])
                return False
        result['passed'] = True
        self.event('Xeneth tests complete', camera=camera.name, phase=phase)
        return True

    def ec_control(self, camera, address, value, reboot=False):
        # ECSwCtrl can report a device error (!-128, etc.) with exit status 0.
        # Reboot is not retried here: the device may already be restarting.
        attempts = 1 if reboot else self.options.recoveries + 1
        for attempt in range(attempts):
            label = 'ec-reboot' if reboot else 'ec-write-' + address
            record, text = self.run(label, ['ECSwCtrl', '-i', 'i2c', '-d', camera.device,
                                           '-c', 'wu %s %d' % (address, value)])
            failed = (record.get('returncode', 0) != 0
                      or re.search(r'^\s*!\s*-?\d+', text, re.M)
                      or re.search(r'\b(?:error|failed)\b', text, re.I)
                      or not re.search(r'^\s*OK\s*$', text, re.M))
            if not failed:
                return True
            self.event('EngineCore control failed', camera=camera.name, address=address,
                       value=value, attempt=attempt + 1, response=text.strip(), log=record.get('log'))
            if int(address,0)==0x260 and not reboot:
                self.pause(self.enginecore_control_pause(),'settling after uncertain format acknowledgement')
                observed=self.read_ec_format(camera)
                if observed==value:
                    self.control_results.append(dict(camera=camera.name,address=address,value=value,
                        passed=False,state_applied=True,response=text.strip(),log=record.get('log')))
                    self.event('Format applied despite bad acknowledgement',camera=camera.name,value=value,
                               reason='Continue readback/reboot validation and restoration; retain control failure')
                    return False
            if reboot and record.get('returncode', 0) == 0 and text.strip() == '!-128':
                self.event('EngineCore reboot acknowledgement uncertain', camera=camera.name,
                           reason='Do not repeat reset; validate readback and subsequent capture')
                return False
            if attempt + 1 == attempts:
                raise RuntimeError('EngineCore control error: ' + text)
            self.pause(self.enginecore_control_pause(), 'before retrying rejected EngineCore control')

    def read_ec_format(self, camera):
        _, text, value = read_enginecore(self, camera, 'ec-read-format', 'ru 0x260')
        if value in (20, 21, 22):
            self.pause(self.enginecore_control_pause(), 'EngineCore format read completed')
            return value
        raise RuntimeError('Cannot read actual EngineCore format: ' + text)

    def set_ec_format(self, key, code, reboot=False):
        camera = self.refresh(key)
        if not camera.enginecore:
            raise ValueError('Reboot is only supported for EngineCore cameras')
        cached = ec_code(Path(camera.sysfs, 'pixel_format').read_text())
        actual = self.read_ec_format(camera)
        if actual == code and cached == code and not reboot:
            return
        self.idle([c for c in self.discover() if c.connected and c.enginecore])
        if actual != code:
            for address, value in (('0x260', code), ('0x2F0', 0)):
                self.ec_control(camera, address, value)
                self.pause(self.enginecore_control_pause(), 'EngineCore control command completed')
        reboot_ack = self.ec_control(camera, '0x8', 1, reboot=True)
        self.pause(self.options.boot_wait, 'camera reboot')
        self.run('ec-unload', ['rmmod', 'eg_ec_mipi'], check=True)
        self.pause(self.enginecore_control_pause(), 'EngineCore module unloaded')
        self.run('ec-load', ['modprobe', 'eg_ec_mipi'], check=True)
        self.pause(self.options.probe_wait, 'camera and driver settling after probe')
        camera = self.refresh(key)
        actual = ec_code(Path(camera.sysfs, 'pixel_format').read_text())
        live = self.read_ec_format(camera)
        if actual != code or live != code:
            raise RuntimeError('Camera format mismatch: driver=%s camera=%s requested=%s' % (actual, live, code))
        self.event('EngineCore ready', camera=camera.name, key=key, code=code, recovery=reboot, reboot_acknowledged=reboot_ack)

    def fixed_capture(self, camera):
        return camera.enginecore or Path(camera.device).name.startswith('dioneir-')

    def expected_camera_formats(self, camera, enumeration):
        if not camera.enginecore:
            return None
        formats = [entry['format'] for entry in parse_details(enumeration)]
        codes = self.available_ec_codes(camera,formats)
        prop=Path(camera.sysfs)/'of_node/exosens,rgb-capture-format'
        rgb=prop.read_text().rstrip('\x00') if prop.is_file() else 'AR24'
        return [{20:'Y16',21:rgb,22:'YUYV'}[code] for code in codes]

    def check_metadata(self, camera, expected_format=None, label='metadata'):
        if getattr(self.options, 'skip_format_contract', False):
            self.format_results.append(dict(key=camera.key, test='metadata', status='not_run',
                                            reason='Explicit --skip-format-contract'))
            self.save(); return True
        first = format_spec(camera.groups[0]) if camera.groups else tuple(camera.native_size)+(camera.reported_format,)
        width, height = camera.native_size or first[:2]
        enum_record, enumeration = self.run(label+'-list-'+camera.key,
            ['v4l2-ctl','-d',camera.video,'--list-formats-ext'])
        fmt_record, current = self.run(label+'-get-'+camera.key,
            ['v4l2-ctl','-d',camera.video,'--get-fmt-video'])
        fixed = self.fixed_capture(camera)
        wanted = expected_format or (camera.reported_format or first[2] if fixed else None)
        result = validate_metadata(enumeration,current,width,height,wanted,
            active_only=False,
            expected_formats=self.expected_camera_formats(camera,enumeration),
            expected_fps=self.fps_targets.get(camera.key),fps_tolerance=self.options.fps_tolerance)
        if fixed:
            prop=Path(camera.sysfs)/'of_node/exosens,rgb-capture-format'
            rgb=prop.read_text().rstrip('\x00') if prop.is_file() else 'AR24'
            unexpected=[e['format'] for e in result['entries'] if e['format'] in ('AR24','AB24','RGB3','BGR3') and e['format']!=rgb]
            if unexpected:
                result['errors'].append('RGB aliases inconsistent with camera byte order: '+repr(unexpected))
                result['passed']=False
        self.reference_capabilities[camera.key] = self.expected_camera_formats(camera, enumeration) or [entry['format'] for entry in result['entries']]
        result.update(key=camera.key,camera=camera.name,test='metadata',phase=label,
                      records=[enum_record,fmt_record],legacy_observation=self.l4t_major==32)
        result['passed'] = result['passed'] and enum_record['returncode']==0 and fmt_record['returncode']==0
        self.format_results.append(result)
        self.event('V4L2 metadata checked',camera=camera.name,passed=result['passed'],errors=result['errors'])
        return result['passed']

    def test_native_rejections(self, camera, label):
        fixed_pixel_format=self.fixed_capture(camera)
        native_geometry=fixed_pixel_format or camera_family(camera.device) in ('ilumos','microlynx','ocelot')
        if not native_geometry:
            self.rejection_results.append(dict(key=camera.key,status='not_applicable',reason='No qualified native geometry policy'))
            return True
        if getattr(self.options, 'skip_format_contract', False):
            self.rejection_results.append(dict(key=camera.key,status='not_run',reason='Explicit --skip-format-contract'))
            return True
        self.pause(self.options.stream_gap,'before direct V4L2 rejection checks')
        startup_row,startup_text=self.run(label+'-native-before-format-ioctls',
            ['v4l2-ctl','-d',camera.video,'--stream-mmap','--stream-count=30','--verbose'])
        startup_buffers=v4l2_buffers(startup_text)
        bad=[i for i,b in enumerate(startup_buffers) if b['corrupt']]
        integrity=corruption_policy(camera.name,len(bad),bad[0] if bad else None,bad[-1] if bad else None)
        self.qualify_kernel(startup_row,camera,integrity)
        startup_ok=(startup_row['returncode']==0 and len(startup_buffers)-len(bad)==30 and integrity['accepted'])
        _,listing=self.run(label+'-rejection-capabilities',['v4l2-ctl','-d',camera.video,'--list-formats-ext'],check=True)
        other_sizes=[]
        for mode in (Path(camera.sysfs)/'of_node').glob('mode[0-9]*'):
            dimensions=[mode/'active_w',mode/'active_h']
            if all(p.is_file() for p in dimensions):
                other_sizes.append(tuple(int(p.read_text().rstrip('\x00')) for p in dimensions))
        if self.kernel:
            self.kernel.collect(label+'-direct-ioctls-before')
        try:
            record = check_rejections(camera.video,[entry['format'] for entry in parse_details(listing)],
                                      fixed_pixel_format=fixed_pixel_format,other_sizes=other_sizes)
        finally:
            rejection_kernel = self.kernel.collect(label+'-direct-ioctls') if self.kernel else None
        if rejection_kernel:
            record['kernel'] = rejection_kernel
        record.update(key=camera.key,camera=camera.name,label=label,required=self.l4t_major!=32,
                      initial_capture_without_s_fmt=dict(passed=startup_ok,command=startup_row,integrity=integrity))
        record['passed']=record['passed'] and startup_ok
        if not record['required']:record['status']='legacy_observation'
        self.rejection_results.append(record)
        self.event('Native rejection checks complete',camera=camera.name,passed=record['passed'],required=record['required'])
        return record['passed'] if record['required'] else startup_ok

    def available_ec_codes(self, camera, enumerated):
        # Use the DT integration as an independent capability reference, even
        # if a broken ENUM_FMT implementation omits an available camera mode.
        modes = list((Path(camera.sysfs)/'of_node').glob('mode[0-9]*'))
        codes = set()
        for mode in modes:
            def value(key):
                path=mode/key
                return path.read_text().rstrip('\x00') if path.is_file() else ''
            kind,phase,bits=value('mode_type'),value('pixel_phase'),value('csi_pixel_bit_depth')
            pixel=value('pixel_t')
            if kind=='rgb' or pixel.startswith('rgb_'):codes.add(21)
            if kind=='yuv' or pixel.startswith('yuv_'):codes.add(22)
            if kind=='raw' and phase=='grey' and bits=='16':codes.add(20)
        if not modes:
            codes={21,22}
            if any(fmt.strip()=='Y16' for fmt in enumerated):codes.add(20)
        if self.l4t_major==32:codes.discard(20)
        return sorted(codes)

    def enumerate_formats(self, camera):
        record, text = self.run('enumeration-' + camera.key,
                                ['v4l2-ctl', '-d', camera.video, '--list-formats-ext'], check=True)
        formats, errors = parse_format_enumeration(text)
        result = dict(key=camera.key, camera=camera.name, formats=formats, errors=errors,
                      passed=bool(formats) and not errors, record=record)
        self.format_results.append(result)
        if not formats:
            self.save()
            raise RuntimeError('No parseable video format: ' + text)
        if errors:
            self.event('Format enumeration failed; continuing streaming checks', camera=camera.name, errors=errors)
        self.save()
        return formats

    def capture(self, camera, group, tool, label, backend=None, display_context="local"):
        if display_context == 'local' and tool != 'v4l2' and not self.check_local_display():
            record = dict(status='not_run', reason=self.local_display_reason,
                          camera=camera.name, format=format_spec(group)[2],
                          tool=tool, backend=backend, display_context=display_context, label=label)
            self.skipped_captures.append(record)
            self.event('Display capture skipped', **record)
            return record
        expected_width, expected_height, expected_format = format_spec(group)
        metadata_before = self.check_metadata(camera,label=label+'-before')
        self.pause(self.options.stream_gap, 'before ' + tool + ' stream')
        if display_context == 'local' and tool != 'v4l2' and shutil.which('xset'):
            _, display_state = self.run(label + '-display-state', ['xset', '-q'], timeout=3)
            if 'Monitor is Off' in display_state or 'Monitor is Standby' in display_state or 'Monitor is Suspend' in display_state:
                self.run(label + '-wake-display', ['xset', 'dpms', 'force', 'on'], check=True, timeout=3)
                self.event('Display woken for capture', camera=camera.name)
        expected_fps = self.fps_targets.get(camera.key)
        fps_required = expected_fps is not None and display_context != 'forwarded'
        frames = (self.options.forwarded_frames if display_context == 'forwarded' else
                  max(self.options.frames, math.ceil(expected_fps * 2.25) + 1) if expected_fps else self.options.frames)
        timeout = (max(self.options.timeout, 15) if display_context == 'forwarded' else
                   max(self.options.timeout, frames / expected_fps + 6) if expected_fps else self.options.timeout)
        # Allow row alignment when estimating capacity before VIDIOC_S_FMT.
        bpp = 4 if expected_format.strip() in ('AR24', 'AB24') else 2
        storage_bytes = ((expected_width * bpp + 511) // 512) * 512 * expected_height * frames
        raw_directory = raw_capture_directory(storage_bytes) if tool == 'v4l2' else None
        with tempfile.NamedTemporaryFile(prefix='eg-camera-test-', suffix='.raw', dir=raw_directory) as raw:
            args = streaming_command(tool, group, frames,
                                     self.out / (label + '-monitor-data'), raw.name)
            if tool == 'monitor' and backend:
                args += ['--backend=' + backend]
            if tool == 'v4l2': args.append('--verbose')
            record, text = self.run(label + '-' + tool, args, timeout=timeout)
            passed = record['returncode'] == 0
            if tool == 'v4l2':
                record['raw_storage_directory'] = str(Path(raw.name).parent)
                dequeued = v4l2_buffers(text)
                bad = [i for i,buffer in enumerate(dequeued) if buffer['corrupt']]
                integrity = corruption_policy(camera.name, len(bad), bad[0] if bad else None, bad[-1] if bad else None)
                record.update(integrity)
                passed = passed and integrity['accepted']
                _, actual = self.run(label + '-effective-format',
                                    ['v4l2-ctl', '-d', camera.video, '--get-fmt-video'])
                negotiated = parse_negotiated_format(actual)
                image_size = negotiated['image_size']
                length = Path(raw.name).stat().st_size
                record.update(bytes=length, expected_bytes=image_size * frames,
                              effective_format=negotiated['format'],
                              effective_width=negotiated['width'], effective_height=negotiated['height'])
                passed = passed and image_size > 0 and length == image_size * frames
                passed = passed and negotiated['format'] == expected_format
                passed = passed and (negotiated['width'], negotiated['height']) == (expected_width, expected_height)
                if length:
                    digest = hashlib.sha256()
                    low, high = 65535, 0
                    while True:
                        data = raw.read(1024 * 1024)
                        if not data:
                            break
                        digest.update(data)
                        if expected_format.strip() in ('Y14', 'Y16', 'Y16 -BE'):
                            values = array.array('H')
                            values.frombytes(data)
                            if expected_format == 'Y16 -BE' and sys.byteorder == 'little':
                                values.byteswap()
                            low, high = min(low, min(values)), max(high, max(values))
                    record['sha256'] = digest.hexdigest()
                    if expected_format.strip() in ('Y14', 'Y16', 'Y16 -BE'):
                        record.update(pixel_min=low, pixel_max=high)
                    if expected_format.strip() == 'Y14' and camera.conformant_y14:
                        passed = passed and high < 16384
            elif tool == 'monitor':
                reported_frames = [int(x) for x in re.findall(r'frame=\s*(\d+)', text)]
                record['frames_reported'] = max(reported_frames) + 1 if reported_frames else 0
                passed = passed and record['frames_reported'] >= frames
                corrupt_counts = [int(x) for x in re.findall(r'\bcorrupt=\s*(\d+)', text)]
                record['corrupt_buffers'] = max(corrupt_counts) if corrupt_counts else None
                integrity_lines = re.findall(r'CAPTURE_INTEGRITY (\{[^\n]+\})', text)
                counters = json.loads(integrity_lines[-1]) if integrity_lines else {}
                integrity = corruption_policy(camera.name, counters.get('corrupt', record['corrupt_buffers']),
                    counters.get('first_corrupt_index'), counters.get('last_corrupt_index'))
                record.update(integrity)
                if record['corrupt_buffers'] is not None:
                    passed = passed and integrity['accepted']
                selected = re.search(r'BACKEND requested=(\w+) selected=(\w+) reason=(.*)', text)
                record['requested_backend'] = backend or 'auto'
                record['actual_backend'] = selected[2] if selected else None
                record['backend_reason'] = selected[3] if selected else None
                if record['actual_backend'] == 'nvmm':
                    summaries = sorted((self.out / (label + '-monitor-data')).glob('nvmm-*/summary.json'))
                    if len(summaries) != 1:
                        passed = False
                        record['metadata_error'] = 'Missing or ambiguous NVMM summary'
                    else:
                        metadata = json.loads(summaries[0].read_text())
                        record['nvmm_metadata'] = metadata
                        accepted_exit = (record['returncode'] == 1 and integrity['startup_exception']
                            and metadata.get('failure') == 'Corrupted buffers reported by the driver'
                            and metadata.get('processed_frames') == frames)
                        if accepted_exit:
                            record['accepted_exit_reason'] = 'Single initial Dione corrupted buffer'
                            passed = record['frames_reported'] >= frames
                        passed = (passed and metadata.get('nvmm_caps') is True
                                  and metadata.get('nvmm_allocator') is True
                                  and metadata.get('pixel_analysis') is False
                                  and metadata.get('frames') == frames
                                  and (metadata.get('failure') is None or accepted_exit))
                if backend:
                    expected_backend = backend if backend != 'auto' else ('nvmm' if 'gst_nvmm' in group else 'classic')
                    passed = passed and record['actual_backend'] == expected_backend

            else:
                record['buffers_reported'] = len(re.findall(r'last-message = chain', text))
                passed = passed and 'Got EOS' in text and record['buffers_reported'] >= frames
                chains = [line for line in text.splitlines() if 'last-message = chain' in line]
                bad = [i for i,line in enumerate(chains) if re.search(r'\bflags:[^,\r\n]*\bcorrupted\b', line)]
                integrity = corruption_policy(camera.name, len(bad), bad[0] if bad else None, bad[-1] if bad else None)
                record.update(integrity)
                passed = passed and integrity['accepted']
        if record.get('startup_exception'):
            record['warning'] = 'Dione initial corrupted buffer accepted temporarily; investigation remains open'
            self.event('Dione startup warning', camera=camera.name, log=record['log'], corrupt_buffers=1)
        record['functional_pass'] = bool(passed)
        metadata_after = self.check_metadata(camera,expected_format,label+'-after')
        record['format_contract_passed'] = metadata_before and metadata_after
        passed = passed and record['format_contract_passed']
        record.update(requested_frames=frames, display_context=display_context)
        measured = stream_cadence(tool, text)
        record['cadence'] = measured
        if tool == 'v4l2' and not getattr(self.options,'skip_format_contract',False):
            stamps=[b['timestamp'] for b in v4l2_buffers(text) if not b['corrupt'] and b['timestamp'] is not None]
            observed=timestamp_cadence(stamps,warmup=0.1)
            latest=next((x for x in reversed(self.format_results) if x.get('test')=='metadata' and x['key']==camera.key),None)
            if latest and observed['steady_frames']>=10 and observed['steady_seconds']>=0.2:
                rates=[rate for e in latest['entries'] if e['format']==expected_format.strip() for size in e['sizes'] for rate in size['fps']]
                agrees=any(abs(rate-observed['steady_fps'])<=rate*self.options.fps_tolerance for rate in rates)
                cadence_contract=dict(key=camera.key,camera=camera.name,test='observed-vs-declared-cadence',
                    passed=agrees,declared_fps=rates,observed=observed,
                    note='A mismatch can reflect camera rate/trigger configuration or inaccurate mode metadata')
                self.format_results.append(cadence_contract)
                record['declared_cadence_match']=agrees
                passed=passed and agrees

        if expected_fps is not None:
            rate_ok = all(rate_matches(measured.get(key), expected_fps, self.options.fps_tolerance)
                          for key in ('capture', 'processing'))
            record.update(reference_fps=expected_fps, fps_tolerance=self.options.fps_tolerance, fps_match=rate_ok,
                          fps_required=fps_required, fps_policy='strict' if fps_required else 'observational: forwarded X11 rendering')
            if fps_required:
                passed = passed and rate_ok
        record['pass'] = bool(passed)
        self.event('Capture complete', camera=camera.name, format=expected_format,
                   tool=tool, backend=record.get('actual_backend'), context=display_context, passed=bool(passed),
                   reference_fps=expected_fps, fps_required=fps_required,
                   capture_fps=measured.get('capture', {}).get('steady_fps'),
                   processing_fps=measured.get('processing', {}).get('steady_fps'),
                   cpu_percent_one_core=record.get('cpu_percent_one_core'), seconds=record['seconds'], log=record['log'])
        return record

    def snapshot_ec_runtime(self, camera):
        from camera_pixel_oracles import Controls
        control=Controls(self,camera,camera.key+'-original-runtime')
        folder=self.out/(camera.key+'-original-runtime');folder.mkdir(exist_ok=False)
        before=folder/'palette.bin';second=folder/'palette-second.bin'
        control.memory('rm',before);control.memory('rm',second)
        if before.read_bytes()!=second.read_bytes():raise RuntimeError('Unstable original palette snapshot')
        record=dict(key=camera.key,palette=str(before),color_enable=control.read(0x700),restored=False)
        self.camera_state_results.append(record);self.save();return record

    def restore_ec_runtime(self, camera, record):
        from camera_pixel_oracles import Controls
        control=Controls(self,camera,camera.key+'-restore-runtime')
        before=Path(record['palette']);after=before.with_name('palette-restored.bin')
        control.memory('wm',before);control.memory('rm',after)
        if control.read(0x700)!=record['color_enable']:control.write(0x700,record['color_enable'])
        record['restored']=(before.read_bytes()==after.read_bytes() and control.read(0x700)==record['color_enable'])
        self.save()
        if not record['restored']:
            self.cancelled=True
            raise RuntimeError('Original EngineCore runtime state not restored')

    def capture_reference(self, camera, fmt, label, folder, reference):
        import gzip
        from camera_pixel_oracles import check_frame
        metadata_ok=self.check_metadata(camera,fmt,label+'-reference-metadata')
        self.pause(self.options.stream_gap,'before camera-reference capture')
        _,text=self.run(label+'-format',['v4l2-ctl','-d',camera.video,'--get-fmt-video'],check=True)
        active=parse_current(text)
        width,height=camera.native_size or format_spec(camera.groups[0])[:2]
        if (active['width'],active['height'],active['format']) != (width,height,fmt.strip()):
            raise RuntimeError('Camera-reference capture does not match active format')
        size=active['sizeimage'];stride=active['bytesperline']
        if not size or not stride:raise RuntimeError('Missing V4L2 frame layout')
        count=8
        with tempfile.NamedTemporaryFile(prefix='eg-reference-',suffix='.raw',dir=raw_capture_directory(size*count)) as raw:
            row,output=self.run(label+'-capture',['v4l2-ctl','-d',camera.video,'--stream-mmap',
                '--stream-count='+str(count),'--stream-to='+raw.name,'--verbose'])
            buffers=v4l2_buffers(output);bad=[i for i,b in enumerate(buffers) if b['corrupt']]
            integrity=corruption_policy(camera.name,len(bad),bad[0] if bad else None,bad[-1] if bad else None)
            if row['returncode'] or Path(raw.name).stat().st_size!=size*count:
                return dict(passed=False,reason='Native reference capture failed or was short',command=row,integrity=integrity)
            checks=[]
            raw.seek(size*5)
            for index in range(3):
                payload=raw.read(size)
                checks.append(check_frame(payload,fmt,width,height,stride,reference))
                if index==0:
                    with gzip.open(str(folder/(re.sub(r'\W','_',label)+'-native.raw.gz')),'wb') as saved:saved.write(payload)
        self.qualify_kernel(row,camera,integrity)
        return dict(passed=metadata_ok and integrity['accepted'] and all(c['passed'] for c in checks), metadata_passed=metadata_ok,
                    frames=checks,integrity=integrity,layout=active,command=row)

    def test_camera_reference(self, camera, group, label):
        record=dict(camera=camera.name,key=camera.key,format=format_spec(group)[2])
        self.reference_results.append(record)
        if getattr(self.options,'skip_camera_reference',False):
            record.update(status='not_run',reason='Explicit --skip-camera-reference')
            self.save();return True
        folder=self.out/(label+'-camera-reference');folder.mkdir(exist_ok=False)
        try:
            from camera_pixel_oracles import execute_reference
            passed=execute_reference(self,camera,format_spec(group)[2],label,folder,record)
        except Exception as error:
            record.update(passed=False,error=str(error));passed=False
        finally:
            self.save()
        if record.get('restored') is False:
            self.cancelled=True
            raise RuntimeError('Camera reference restoration not verified; stop before another format save')
        self.event('Independent camera pixels checked',camera=camera.name,format=record['format'],
                   passed=passed,status=record.get('status'),restored=record.get('restored'))
        return passed

    def test_pixels(self, camera, group, label):
        """Compare independent static-pattern captures using the real classic code."""
        results = getattr(self, 'pixel_results', None)
        if results is None: self.pixel_results = results = []
        record = dict(camera=camera.name, key=camera.key, format=format_spec(group)[2], passed=False)
        results.append(record)
        if getattr(self.options, 'skip_pixel_comparison', False):
            record.update(status='not_run', reason='Explicit --skip-pixel-comparison')
            record.pop('passed'); self.save(); return True
        if 'gst_nvmm' not in group:
            record.update(status='not_applicable', reason='No NVMM path for this mode')
            record.pop('passed'); self.save(); return True
        family = 'enginecore' if camera.enginecore else ('ilumos' if Path(camera.device).name.startswith('ilumos-') else 'dione' if camera.name.lower().startswith('dione') else None)
        if family is None:
            record.update(status='not_applicable', reason='No verified pattern register profile')
            record.pop('passed'); self.save(); return True
        tool = shutil.which(getattr(self.options, 'pixel_checker', 'egNvmmPixelCapture'))
        comparator = Path(__file__).with_name('compare_camera_pixels.py')
        if not tool or not comparator.is_file():
            record.update(reason='Missing pixel checker/comparator; build with --pixel-checker and deploy the test kit')
            self.save(); return False
        prefix = register_read_plan(camera)[0]['command'][:-2] if not camera.enginecore else None
        def read(address):
            label_read = label + '-pattern-read-' + hex(address)
            if camera.enginecore:
                _, text, value = read_enginecore(self, camera, label_read, 'ru ' + hex(address),
                                                before='before pattern register read')
                if value is not None:
                    return value
                raise RuntimeError('Invalid pattern read: '+text)
            self.pause(self.options.control_pause, 'before pattern register read')
            row,text=self.run(label_read,prefix+['read_reg32',hex(address)],check=True)
            match=re.search(r'=\s*(0x[0-9a-fA-F]+)',text) or re.search(r'^\s*(0x[0-9a-fA-F]+)',text,re.M)
            if not match:raise RuntimeError('Invalid pattern read: '+text)
            return int(match[1],16)
        def write(address,value):
            self.pause(self.enginecore_control_pause() if camera.enginecore else self.options.control_pause, 'before pattern register write')
            if camera.enginecore:self.ec_control(camera,hex(address),value)
            else:self.run(label+'-pattern-write-'+hex(address),prefix+['write_reg32',hex(address),str(value)],check=True)
        width,height,fmt=format_spec(group)
        fmt={'Y16 ':'Y16','Y14 ':'Y14','Y16 -BE':'Y16_BE'}.get(fmt,fmt)
        expected_ec_code = ec_code(Path(camera.sysfs, 'pixel_format').read_text()) if camera.enginecore else None
        def snapshot(saved):
            # Record the recovery values before the first persistent change.
            record['saved_pattern']={hex(k):v for k,v in saved.items()}
            self.save()
        def restart_enginecore():
            nonlocal camera
            self.pause(self.enginecore_control_pause(), 'EngineCore pattern settings saved')
            ack=self.ec_control(camera,'0x8',1,reboot=True)
            self.pause(self.options.boot_wait, 'camera reboot after pattern save')
            camera=self.refresh(camera.key)
            if self.read_ec_format(camera)!=expected_ec_code:
                raise RuntimeError('Camera pixel format changed after pattern reboot')
            self.event('EngineCore pattern reboot complete',camera=camera.name,key=camera.key,
                       reboot_acknowledged=ack)
        from camera_patterns import PatternTransaction
        # The FPGA output generator is independent of sensor acquisition. Select
        # and stream the requested pixel mode before enabling that generator.
        if family == 'ilumos':
            self.run(label+'-prime-format', ['v4l2-ctl','-d',camera.video,
                '--set-fmt-video=width=%d,height=%d,pixelformat=%s' % (width,height,format_spec(group)[2]),
                '--stream-mmap','--stream-count=30'],check=True)
            self.pause(self.options.control_pause, 'pixel mode settled before pattern activation')
        record['pattern_procedure']='save_reboot_readback' if camera.enginecore else 'volatile_readback'
        transaction=PatternTransaction(family,read,write,9 if fmt in ('Y16','Y14','Y16_BE') else 2,
            restart=restart_enginecore if camera.enginecore else None,on_snapshot=snapshot)
        record['comparisons']=[]
        try:
            with transaction:
                record['saved_pattern']={hex(k):v for k,v in transaction.saved.items()};self.save()
                for mode in (('fixed','normalized') if fmt in ('Y16','Y14','Y16_BE') else ('fixed',)):
                    output=self.out/(label+'-pixels-'+mode)
                    pixel_env = dict(self.env)
                    if not self.local_display_available:
                        pixel_env.pop('DISPLAY', None)
                        pixel_env.pop('WAYLAND_DISPLAY', None)
                    with self.environment(pixel_env):
                        row,text=self.run(label+'-pixels-'+mode,['python3',str(comparator),'--device',camera.video,
                            '--format',fmt,'--width',str(width),'--height',str(height),'--mode',mode,
                            '--capture-tool',tool,'--output',str(output)],timeout=30)
                    report=output/'comparison.json'
                    comparison=json.loads(report.read_text()) if report.is_file() else {'passed':False,'reason':'No pixel comparison report'}
                    record['comparisons'].append(dict(mode=mode,passed=row['returncode']==0 and comparison.get('passed') is True,report=comparison,command=row))
            record['restored']=transaction.restored
            record['passed']=transaction.restored and all(x['passed'] for x in record['comparisons'])
        except Exception as error:
            record.update(error=str(error),restored=transaction.restored);self.save()
            if transaction.saved and not transaction.restored:
                self.cancelled = True
                raise RuntimeError('Pattern restoration failed; stopping before any format save') from error
        self.pause(self.enginecore_control_pause() if camera.enginecore else self.options.control_pause, 'after pattern restoration')
        self.event('Pixel comparison complete',camera=camera.name,format=fmt,passed=record['passed'],restored=record.get('restored'))
        self.save();return record['passed']

    def test_group(self, key, expected_format, code=None, tools=('v4l2', 'monitor', 'gst', 'gst_nvmm')):
        attempts = []
        result = dict(key=key, format=expected_format, attempts=attempts, passed=False)
        self.results.append(result)
        contract_camera=self.refresh(key)
        contract_ok=self.test_native_rejections(contract_camera,key+'-'+re.sub(r'\W','_',expected_format))
        result['native_contract_passed']=contract_ok
        if getattr(self.options,'camera_references_only',False) and len(tools)>1:
            camera=self.refresh(key)
            group=next(g for g in camera.groups if format_spec(g)[2]==expected_format)
            self.read_frame_rate(camera)
            metadata=self.check_metadata(camera,label=key+'-reference-before')
            reference=self.test_camera_reference(camera,group,key+'-'+re.sub(r'\W','_',expected_format))
            restored=self.check_metadata(self.refresh(key),label=key+'-reference-after')
            result['passed']=bool(contract_ok and metadata and reference and restored)
            self.save();return result['passed']
        if getattr(self.options, 'pixels_only', False) and len(tools) > 1:
            camera = self.refresh(key)
            group = next(g for g in camera.groups if format_spec(g)[2] == expected_format)
            self.enumerate_formats(camera)
            metadata_ok=self.check_metadata(camera,label=key+'-pixels-before')
            result['passed'] = self.test_pixels(camera, group, key+'-'+re.sub(r'\W', '_', expected_format))
            reference_ok=self.test_camera_reference(camera,group,key+'-'+re.sub(r'\W','_',expected_format))
            result['passed']=bool(result['passed'] and reference_ok and contract_ok and metadata_ok)
            self.save()
            return result['passed']
        for attempt in range(self.options.recoveries + 1):
            camera = self.refresh(key)
            group = next(g for g in camera.groups if format_spec(g)[2] == expected_format)
            self.read_frame_rate(camera)
            label = '%s-%s-attempt%d' % (key, re.sub(r'\W', '_', expected_format), attempt)
            entry = dict(number=attempt, camera=camera.name, enumeration=self.enumerate_formats(camera), tools={})
            attempts.append(entry)
            for tool in tools:
                if tool == 'monitor':
                    if tool not in group:
                        entry['tools'][tool] = {'pass': False, 'reason': 'Missing monitor command'}
                        break
                    for backend in ('classic', 'nvmm', 'auto'):
                        name = 'monitor-' + backend
                        if backend == 'nvmm' and 'gst_nvmm' not in group:
                            required = getattr(self.options, 'require_nvmm', False) and expected_format.strip() not in camera.nvmm_exclusions and expected_format.strip() in ('YUYV', 'Y16', 'Y14', 'Y16 -BE', 'AR24', 'AB24')
                            entry['tools'][name] = dict(status='failed' if required else 'not applicable',
                                reason=camera.nvmm_exclusions.get(expected_format.strip(), 'NVMM plugin/format/display path unavailable'), **({'pass': False} if required else {}))
                            continue
                        entry['tools'][name] = self.capture(camera, group, 'monitor', label + '-' + backend, backend)
                        self.save()
                        if not capture_accepted(entry['tools'][name], functional=True):
                            break
                    if any(not capture_accepted(x, functional=True) for x in entry['tools'].values()):
                        break
                    continue
                if tool == 'gst_nvmm' and tool not in group:
                    required = getattr(self.options, 'require_nvmm', False) and expected_format.strip() not in camera.nvmm_exclusions and expected_format.strip() in ('YUYV', 'Y16', 'Y14', 'Y16 -BE', 'AR24', 'AB24')
                    entry['tools'][tool] = dict(status='failed' if required else 'not applicable',
                        reason=camera.nvmm_exclusions.get(expected_format.strip(), 'NVMM plugin/format/display path unavailable'), **({'pass': False} if required else {}))
                    continue
                if tool not in group:
                    if tool == 'gst' and expected_format.strip() == 'Y14':
                        entry['tools'][tool] = dict(status='not applicable', reason='No GStreamer Y14 command')
                        continue
                    entry['tools'][tool] = dict(reason='Missing generated command')
                    entry['tools'][tool]['pass'] = False
                    break
                entry['tools'][tool] = self.capture(camera, group, tool, label)
                self.save()
                # A display consuming buffers must not hide a failed raw capture.
                if not capture_accepted(entry['tools'][tool], functional=True):
                    break
            passed = all(capture_accepted(x)
                         for x in entry['tools'].values())
            functional = all(capture_accepted(x, functional=True)
                             for x in entry['tools'].values())
            if functional:
                environments_ok = self.test_environments(camera, group, label) if len(tools) > 1 else True
                if len(tools) > 1:
                    fixed_ok = self.test_fixed_preview(camera, group, label)
                    environments_ok = environments_ok and fixed_ok
                pixels_ok = self.test_pixels(camera, group, label) if len(tools) > 1 else True
                reference_ok=self.test_camera_reference(camera,group,label) if len(tools)>1 else True
                result['passed'] = bool(passed and environments_ok and pixels_ok and reference_ok and contract_ok)
                self.save()
                return result['passed']
            self.run(label + '-dmesg-failure', ['dmesg'])
            self.save()
            if code is None or attempt == self.options.recoveries:
                break
            self.event('Recovering EngineCore camera', camera=camera.name, attempt=attempt + 1)
            self.set_ec_format(key, code, reboot=True)
        self.save()
        return False

    def execute(self):
        self.setup()
        discovered = self.discover()
        self.idle([c for c in discovered if c.connected])
        self.event('Discovery', cameras=[vars(c) for c in discovered])
        cameras = [c for c in discovered if c.connected and
                   (not self.options.only or c.key in self.options.only or c.name in self.options.only)]
        if not cameras:
            raise RuntimeError('No matching connected cameras')
        if getattr(self.options, 'stop_tests_only', False):
            passed = self.test_stop_suite(cameras)
            self.finish_kernel()
            self.event('Stop tests finished', passed=passed)
            return 0 if passed else 1
        if self.options.registers_only:
            for camera in cameras:
                current = self.refresh(camera.key)
                self.read_frame_rate(current)
                if self.test_registers(current, 'registers-only'):
                    self.test_xeneth(current, 'registers-only')
            self.event('Register-only tests finished', passed=sum(x['passed'] for x in self.register_results),
                       total=len(self.register_results))
            self.finish_kernel()
            return 0 if all(x['passed'] for x in self.register_results + self.xeneth_results) else 1
        for initial in cameras:
            camera = self.refresh(initial.key)
            if not camera.groups:
                self.check_metadata(camera,label='unsupported-configuration')
                self.test_registers(camera,'unsupported-video-configuration')
                self.results.append(dict(key=camera.key,passed=False,status='not_run',reason=camera.unsupported_reason))
                self.event('Unsupported initial camera configuration',camera=camera.name,reason=camera.unsupported_reason)
                continue
            if getattr(self.options, 'contracts_only', False):
                self.read_frame_rate(camera)
                group=camera.groups[0]
                rejected=self.test_native_rejections(camera,camera.key+'-contract')
                row=self.capture(camera,group,'v4l2',camera.key+'-contract',display_context='headless')
                row_after=self.capture(camera,group,'v4l2',camera.key+'-after-rejections',display_context='headless')
                self.results.append(dict(key=camera.key,passed=bool(row.get('pass') and row_after.get('pass') and rejected),test='format-contract'))
                continue
            if not self.test_registers(camera, 'before-video'):
                continue
            if not self.test_xeneth(camera, 'before-video'):
                continue
            original_code = self.read_ec_format(camera) if camera.enginecore else None
            _, current = self.run('original-format-' + camera.key,
                                  ['v4l2-ctl', '-d', camera.video, '--get-fmt-video'], check=True)
            match = re.search(r"Pixel Format\s*:\s*'([^']+)'", current)
            original_format = match[1] if match else format_spec(camera.groups[0])[2]
            if camera.enginecore:
                supported = self.enumerate_formats(camera)
                # Nano/TX2 cannot capture RAW16. Reject an unusable initial
                # setup before entering a block that restores camera settings.
                available_codes = self.available_ec_codes(camera, supported)
                if original_code not in available_codes:
                    raise RuntimeError('Initial camera format is unsupported by this target')
            runtime_snapshot=self.snapshot_ec_runtime(camera) if camera.enginecore else None
            try:
                if camera.enginecore:
                    codes = [original_code] if getattr(self.options, 'current_format_only', False) else [original_code] + [x for x in available_codes if x != original_code]
                    for code in codes:
                        self.set_ec_format(camera.key, code)
                        current = self.refresh(camera.key)
                        for group in current.groups:
                            self.test_group(camera.key, format_spec(group)[2], code)
                else:
                    for group in camera.groups:
                        self.test_group(camera.key, format_spec(group)[2])
            finally:
                if not self.cancelled:
                    if camera.enginecore:
                        self.set_ec_format(camera.key, original_code)
                        if runtime_snapshot is not None:
                            self.restore_ec_runtime(self.refresh(camera.key),runtime_snapshot)
                    # Confirm a valid raw stream after restoring the camera's
                    # initial format. For GenCP cameras this happens at STREAMON.
                    current = self.refresh(camera.key)
                    target = format_spec(current.groups[0])[2] if camera.enginecore else original_format
                    self.test_group(current.key, target, original_code, tools=('v4l2',))
                    current = self.refresh(camera.key)
                    if self.test_registers(current, 'after-video'):
                        self.test_xeneth(current, 'after-video')
        if not any(getattr(self.options, name, False) for name in ('contracts_only', 'camera_references_only', 'pixels_only')):
            stop_passed = self.test_stop_suite([self.refresh(c.key) for c in cameras])
        else:
            stop_passed = True
        self.finish_kernel()
        self.run('dmesg-after', ['dmesg'])
        self.event('Finished', passed=sum(x['passed'] for x in self.results), total=len(self.results),
                   environment_checks=len(self.environment_results),
                   format_checks=len(self.format_results),
                   format_checks_passed=sum(x.get('passed',False) for x in self.format_results),
                   skipped_local_captures=len(self.skipped_captures),
                   coverage_complete=(not any(getattr(self.options,key,False) for key in ('contracts_only','camera_references_only','pixels_only'))
                       and self.local_display_available and not self.skipped_captures
                       and self.reference_coverage()['complete']
                       and self.kernel is not None and self.kernel.summary()['complete']
                       and bool(self.stop_results) and all(x.get('coverage_complete',False) for x in self.stop_results)
                       and not any(x.get('status') == 'not_run' for x in self.environment_results)))
        return 0 if stop_passed and all(x['passed'] for x in self.results + self.register_results + self.xeneth_results + self.control_results + [x for x in self.format_results if 'passed' in x] +
                           [x for x in self.environment_results if 'passed' in x]) else 1


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output', type=Path, required=True, help='New directory for all logs and JSON results')
    p.add_argument('--stop-tests-only', action='store_true', help='Capture stop/restart, SIGINT, simultaneous cameras, last pixels and kernel checks; no driver replacement')
    p.add_argument('--skip-stop-tests', action='store_true', help='Record an explicit stop-test coverage gap')
    p.add_argument('--stop-cycles', type=int, default=10, help='SIGINT/simultaneous repetitions; finite uses twice this count, early SIGINT half (minimum one)')
    p.add_argument('--stop-frames', type=int, default=10, help='Valid buffers in stop/reference captures')
    p.add_argument('--only', action='append', default=[], help='Camera name or sysfs ID; repeat to select several')
    p.add_argument('--camera-references-only', action='store_true', help='Only camera-generated absolute pixel references, control checks and restoration captures')
    p.add_argument('--skip-camera-reference', action='store_true', help='Explicitly omit independent camera pixel references; coverage remains incomplete')
    p.add_argument('--contracts-only', action='store_true', help='Only metadata, direct invalid-format ioctls and before/after native captures; no camera format cycling')
    p.add_argument('--skip-format-contract', action='store_true', help='Explicitly omit metadata/rejection checks; recorded as not run')
    p.add_argument('--registers-only', action='store_true', help='Only read control registers; no video, format changes or GUI')
    p.add_argument('--xeneth-minimal', default='egXenethMinimal', help='ARM64 reference client built with the Xeneth SDK packet codec')
    p.add_argument('--xeneth-reads', type=int, default=20)
    p.add_argument('--skip-xeneth', action='store_true', help='Explicitly omit the new GenCP interface tests for legacy driver packages')
    p.add_argument('--frames', type=int, default=60, help='Minimum frames; extended if needed for steady framerate measurement')
    p.add_argument('--forwarded-frames', type=int, default=60, help='Frames per forwarded X11 functional stream; cadence is observational')
    p.add_argument('--pixels-only', action='store_true', help='Only pattern/pixel comparisons, control checks and final restoration captures')
    p.add_argument('--pixel-checker', default='egNvmmPixelCapture', help='Version-matched diagnostic capture executable built with --pixel-checker')
    p.add_argument('--skip-pixel-comparison', action='store_true', help='Explicitly omit pattern/pixel checks; recorded as not run')
    p.add_argument('--require-nvmm', action='store_true', help='Fail if a supported camera format lacks the NVMM pipeline')
    p.add_argument('--current-format-only', action='store_true', help='Test only the connected camera format; do not cycle EC formats')
    p.add_argument('--timeout', type=float, default=10)
    p.add_argument('--control-pause', type=float, default=2,
                   help='Minimum control-command pause in seconds for all cameras')
    p.add_argument('--ec-control-pause', type=float, default=5,
                   help='EngineCore control-command pause; the larger of this and --control-pause is used')
    p.add_argument('--boot-wait', type=float, default=5)
    p.add_argument('--probe-wait', type=float, default=5)
    p.add_argument('--stream-gap', type=float, default=3)
    p.add_argument('--recoveries', type=int, default=2, help='Maximum camera reboots per failed EngineCore format')
    p.add_argument('--register-read-retries', type=int, default=1,
                   help='Additional attempts after an EngineCore register read error (default: 1)')
    p.add_argument('--no-local-display', action='store_true', help='Skip local rendering; retain headless and forwarded-X11 checks')
    p.add_argument('--display', help='Local X11 display; otherwise discover a working local session')
    p.add_argument('--forwarded-display', help='Forwarded X11 DISPLAY; otherwise use the incoming environment')
    p.add_argument('--forwarded-xauthority', help='Authority file for the forwarded X11 connection')
    p.add_argument('--require-forwarded-x11', action='store_true', help='Fail if real forwarded-X11 streams cannot be tested')
    p.add_argument('--fps-tolerance', type=float, default=0.03, help='Allowed relative deviation from EngineCore rf 0x210 (default 3%%)')
    p.add_argument('--xauthority')
    return p


def main(argv=None):
    p = parser()
    args = p.parse_args(argv)
    modes = [args.stop_tests_only, args.camera_references_only, args.contracts_only, args.registers_only, args.pixels_only]
    if sum(modes) > 1 or (args.stop_tests_only and args.skip_stop_tests):
        p.error('Only one focused test mode may be selected; stop-only cannot skip stop tests')
    if not 1 <= args.stop_cycles <= 1000 or not 1 <= args.stop_frames <= 10000:
        p.error('stop-cycles must be 1..1000 and stop-frames 1..10000')
    if args.frames <= 0 or args.forwarded_frames <= 0 or args.timeout <= 0 or args.recoveries < 0 or not 1 <= args.xeneth_reads <= 1000000:
        p.error('frames/timeout must be positive; recoveries must be nonnegative')
    if args.register_read_retries < 0:
        p.error('register-read-retries must be nonnegative')
    if min(args.control_pause, args.ec_control_pause, args.boot_wait, args.probe_wait, args.stream_gap) < 0:
        p.error('Delays must be nonnegative')
    if not 0 <= args.fps_tolerance < 1:
        p.error('fps-tolerance must be in [0, 1)')
    if args.no_local_display and args.display:
        p.error('--no-local-display and --display cannot be combined')
    if args.display and not local_x11(args.display):
        p.error('--display must be local; use --forwarded-display for SSH X11')
    if os.geteuid() != 0:
        p.error('Run as root on the Jetson')
    runner = Runner(args)
    def stop(signum, frame):
        runner.cancelled = True
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        rc = runner.execute()
    except KeyboardInterrupt:
        runner.cancelled = True
        runner.event('Interrupted; no further camera changes')
        rc = 130
    except Exception as error:
        runner.event('Error', error=repr(error))
        rc = 1
    finally:
        if runner.kernel:
            time.sleep(.1)
            runner.kernel.collect("runner-exit")
            runner.kernel.close()
        runner.save()
    return rc


if __name__ == '__main__':
    sys.exit(main())
