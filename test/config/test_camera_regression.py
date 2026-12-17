#!/usr/bin/env python3
"""Check hardware test discovery, command construction and recovery bounds."""
from pathlib import Path
import importlib.util
import sys
import json
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'test/hardware'))
SPEC = importlib.util.spec_from_file_location('camera_regression', ROOT/'test/hardware/run_camera_regression.py')
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)

CONFIG = '''  Port 0: MicroCube (connected)
    Video device: /dev/video7
    I2C device: /dev/eg-ec-mipi-42-0016
    Sysfs: /sys/bus/i2c/devices/42-0016
v4l2-ctl -d /dev/video7 --stream-mmap --set-fmt-video=width=640,height=480,pixelformat="Y16 "
rt_frame_monitor.py -d /dev/video7 --display
gst-launch-1.0 -v v4l2src device=/dev/video7 ! "video/x-raw, format=(string)GRAY16_LE, width=640, height=480" ! videoconvert ! autovideosink sync=false
  Port 1: Dione (not connected)
'''


class RegressionTests(unittest.TestCase):
    def test_legacy_buffer_details_preserve_rate_and_corruption(self):
        old=''.join('\n Index : %d\n Type : Video Capture\n Flags : mapped%s\n Sequence : %d\n Bytesused: 16\n Timestamp: %.6fs (Monotonic, End-of-Frame)\n' % (i%4,', error' if i==0 else '',i,100+i/60) for i in range(180))
        new='\n'.join('cap dqbuf: %d seq: %d bytesused: 16 ts: %.6f (%sts-monotonic)' % (i%4,i,100+i/60,'error, ' if i==0 else '') for i in range(180))
        self.assertEqual(MODULE.v4l2_buffers(old),MODULE.v4l2_buffers(new))
        self.assertTrue(MODULE.rate_matches(MODULE.stream_cadence('v4l2',old)['capture'],60,.03))
        bad=[i for i,b in enumerate(MODULE.v4l2_buffers(old)) if b['corrupt']]
        self.assertEqual(bad,[0])
        self.assertFalse(MODULE.corruption_policy('Crius1280',1,0,0)['accepted'])
        self.assertTrue(MODULE.corruption_policy('Dione1024',1,0,0)['accepted'])

    def test_enumeration_failure_keeps_the_campaign_exit_unsuccessful(self):
        with tempfile.TemporaryDirectory() as tmp:
            r=self.runner(tmp);camera=r.refresh.return_value
            r.setup=Mock();r.idle=Mock();r.discover=Mock(return_value=[camera])
            r.test_registers=Mock(return_value=True);r.test_xeneth=Mock(return_value=True)
            r.test_group=Mock(return_value=True)
            r.format_results=[dict(passed=False,errors=['Duplicate fourcc: YUYV'])]
            self.assertEqual(r.execute(),1)
            self.assertTrue(r.test_group.called)
            r.test_stop_suite.assert_called_once()

    def test_old_and_new_v4l2_output_keep_duplicate_errors_visible(self):
        modern = "[0]: 'AR24' (BGRA)\n Size: Discrete 1024x768\n[1]: 'YUYV'\n Size: Discrete 640x480\n"
        old = "Index : 0\nPixel Format: 'AR24'\n Size: Discrete 1024x768\nIndex : 1\nPixel Format: 'YUYV'\n Size: Discrete 640x480\n"
        for text in (modern,old):
            self.assertEqual(MODULE.parse_format_enumeration(text),(['AR24','YUYV'],[]))
        broken = old + "Index : 2\nPixel Format: 'YUYV'\n Size: Discrete 640x480\n Size: Discrete 640x480\n"
        formats,errors=MODULE.parse_format_enumeration(broken)
        self.assertEqual(formats,['AR24','YUYV'])
        self.assertEqual(len(errors),2)
        with tempfile.TemporaryDirectory() as tmp:
            r=self.runner(tmp);r.run=Mock(return_value=({'returncode':0},broken))
            self.assertEqual(MODULE.Runner.enumerate_formats(r,r.refresh.return_value),formats)
            self.assertFalse(r.format_results[0]['passed'])
            self.assertEqual(r.format_results[0]['errors'],errors)

    def test_raw_dump_uses_ram_only_with_filesystem_and_physical_memory_headroom(self):
        gib=1024**3
        fs=Mock(f_bavail=2*gib//4096,f_frsize=4096)
        cases=[(fs,'MemAvailable: 2097152 kB\n','/dev/shm'),
               (fs,'MemAvailable: 102400 kB\n',None),
               (Mock(f_bavail=100,f_frsize=4096),'MemAvailable: 2097152 kB\n',None),
               (fs,'MemFree: 2097152 kB\n',None)]
        for filesystem,text,expected in cases:
            with self.subTest(text=text,expected=expected), \
                 patch.object(MODULE.os,'statvfs',return_value=filesystem), \
                 patch.object(MODULE.Path,'read_text',return_value=text):
                self.assertEqual(MODULE.raw_capture_directory(700*1024**2),expected)
        with patch.object(MODULE.os,'statvfs',side_effect=FileNotFoundError):
            self.assertIsNone(MODULE.raw_capture_directory(700*1024**2))

    def test_active_monitor_requires_a_connected_output_with_an_active_mode(self):
        self.assertEqual(MODULE.active_x11_outputs('DP-0 connected primary 1920x1080+0+0 (normal)\nHDMI-0 disconnected\n'), ['DP-0'])
        self.assertEqual(MODULE.active_x11_outputs('HDMI-1 connected 1280x720-1280+0 (normal)\n'), ['HDMI-1'])
        for text in ('Screen 0: current 640 x 480\nDP-0 disconnected\n',
                     'DP-0 connected (normal left inverted right x axis y axis)\n', ''):
            self.assertEqual(MODULE.active_x11_outputs(text), [])

    def test_no_monitor_or_no_x_server_does_not_block_forwarded_tests(self):
        for accessible_x in (False, True):
            with self.subTest(accessible_x=accessible_x), tempfile.TemporaryDirectory() as tmp:
                auth = Path(tmp)/'authority';auth.touch()
                args=MODULE.parser().parse_args(['--output',str(Path(tmp)/'report'), '--display',':0',
                    '--xauthority',str(auth),'--forwarded-display','localhost:10.0',
                    '--forwarded-xauthority',str(auth),'--require-forwarded-x11'])
                r=MODULE.Runner(args)
                def run(label,args,**kwargs):
                    if label=='check-local-display':return {'returncode':0 if accessible_x else 1},''
                    if args[0]=='xrandr':return {'returncode':0},'DP-0 disconnected\n'
                    return {'returncode':0},''
                r.run=Mock(side_effect=run)
                with patch.object(MODULE.shutil,'which',return_value='/usr/bin/xrandr'):
                    r.setup_displays()
                self.assertFalse(r.local_display_available)
                self.assertIsNotNone(r.forwarded_env)
                skip=next(x for x in r.environment_results if x['context']=='local-display')
                self.assertEqual(skip['status'],'not_run');self.assertNotIn('passed',skip)
                c=MODULE.parse_configuration(CONFIG)[0];r.run.reset_mock()
                record=r.capture(c,c.groups[0],'monitor','missing-screen','classic')
                r.run.assert_not_called()
                self.assertEqual(record['status'],'not_run');self.assertNotIn('pass',record)
                self.assertTrue(MODULE.capture_accepted(record))
                self.assertFalse(json.loads((r.out/'results.json').read_text())['display_coverage_complete'])

    def test_screen_search_continues_past_an_accessible_headless_x_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            auth=Path(tmp)/'authority';auth.touch()
            r=MODULE.Runner(MODULE.parser().parse_args(['--output',str(Path(tmp)/'report'),'--xauthority',str(auth)]))
            r.incoming_env={}
            def run(label,args,**kwargs):
                if args[0]=='xrandr':
                    return {'returncode':0}, ('DP-0 disconnected\n' if r.env['DISPLAY']==':0'
                        else 'DP-0 connected primary 1920x1080+0+0 (normal)\n')
                return {'returncode':0},''
            r.run=Mock(side_effect=run)
            with patch.object(MODULE.Path,'glob',return_value=[Path('/tmp/.X11-unix/X0'),Path('/tmp/.X11-unix/X1')]), \
                 patch.object(MODULE.shutil,'which',return_value='/usr/bin/xrandr'):
                r.setup_displays()
            self.assertTrue(r.local_display_available)
            self.assertEqual(r.env['DISPLAY'],':1')

    def test_unplugged_monitor_is_detected_before_starting_gui(self):
        with tempfile.TemporaryDirectory() as tmp:
            r=MODULE.Runner(MODULE.parser().parse_args(['--output',str(Path(tmp)/'report')]))
            r.local_display_available=True
            r.run=Mock(return_value=({'returncode':0},'DP-0 disconnected\n'))
            c=MODULE.parse_configuration(CONFIG)[0]
            with patch.object(MODULE.shutil,'which',return_value='/usr/bin/xrandr'):
                record=r.capture(c,c.groups[0],'gst','unplugged')
            self.assertEqual(record['status'],'not_run')
            self.assertEqual(r.run.call_count,1)
            self.assertEqual(r.run.call_args.args[1],['xrandr','--current'])

    def test_skipped_local_gui_keeps_raw_and_headless_failures_fatal(self):
        for headless_ok in (False,True):
            with self.subTest(headless_ok=headless_ok), tempfile.TemporaryDirectory() as tmp:
                r=self.runner(tmp)
                r.capture=Mock(side_effect=lambda c,g,tool,*a,**k: {'pass':True} if tool=='v4l2'
                    else {'status':'not_run','reason':'No active monitor'})
                r.test_environments=Mock(return_value=headless_ok)
                r.test_fixed_preview=Mock(return_value=True);r.test_pixels=Mock(return_value=True)
                self.assertEqual(r.test_group('42-0016','Y16 '),headless_ok)
                r.test_environments.assert_called_once()
                self.assertTrue(any(call.args[2]=='v4l2' for call in r.capture.call_args_list))

    def test_declared_y14_exclusion_is_not_confused_with_missing_plugin(self):
        text = CONFIG.replace('Y16 ', 'Y14 ').replace('  Port 1:',
            '    NVMM unavailable for Y14: Xavier/T194 samples are not right-aligned.\n  Port 1:')
        camera = MODULE.parse_configuration(text)[0]
        self.assertIn('Y14', camera.nvmm_exclusions)
        for fmt, excluded in [('Y14 ', True), ('Y16 ', False)]:
            with self.subTest(fmt=fmt), tempfile.TemporaryDirectory() as tmp:
                runner = self.runner(tmp)
                runner.options.require_nvmm = True
                current = MODULE.parse_configuration(text.replace('Y14 ', fmt))[0]
                runner.refresh.return_value = current
                runner.capture = Mock(return_value={'pass': True})
                self.assertEqual(runner.test_group(current.key, fmt, tools=('monitor','gst_nvmm')), excluded)
                checks = runner.results[0]['attempts'][0]['tools']
                for key in ('monitor-nvmm','gst_nvmm'):
                    if key not in checks: continue
                    if excluded:
                        self.assertEqual(checks[key]['status'],'not applicable')
                        self.assertNotIn('pass',checks[key])
                        self.assertIn('Xavier/T194', checks[key]['reason'])
                    else:
                        self.assertFalse(checks[key]['pass'])

    def test_discovery_uses_generated_devices_and_skips_disconnected(self):
        cameras = MODULE.parse_configuration(CONFIG.replace('connected)', '\x1b[32mconnected\x1b[0m)'))
        self.assertEqual(len(cameras), 2)
        self.assertTrue(cameras[0].connected)
        self.assertTrue(cameras[0].enginecore)
        self.assertEqual(cameras[0].key, '42-0016')
        self.assertEqual(cameras[0].video, '/dev/video7')
        self.assertFalse(cameras[1].connected)
        self.assertEqual(MODULE.format_spec(cameras[0].groups[0]), (640, 480, 'Y16 '))
        self.assertEqual(MODULE.ec_code("'AR24' (BGRA)"), 21)
        self.assertEqual(MODULE.ec_code("'AB24' (RGBA)"), 21)
        with self.assertRaises(ValueError):
            MODULE.ec_code('unverified')

    def test_y14_range_check_follows_the_reported_layout(self):
        self.assertFalse(MODULE.parse_configuration(CONFIG)[0].conformant_y14)
        text = CONFIG.replace('v4l2-ctl -d', '    Y14 layout:   14 bits right-aligned, high bits 0\nv4l2-ctl -d', 1)
        self.assertTrue(MODULE.parse_configuration(text)[0].conformant_y14)

    def test_optional_gstreamer_variant_keeps_the_primary_full_frame_command(self):
        primary = MODULE.parse_configuration(CONFIG)[0].groups[0]['gst']
        text = CONFIG.replace('  Port 1:',
                              'gst-launch-1.0 v4l2src ! videocrop bottom=127 ! autovideosink\n  Port 1:')
        self.assertEqual(MODULE.parse_configuration(text)[0].groups[0]['gst'], primary)

    def test_hardware_pipeline_is_kept_separately(self):
        text = CONFIG.replace('  Port 1:', 'env __GL_YIELD=USLEEP gst-launch-1.0 -e -v egv4l2camerasrc device=/dev/video7 ! "video/x-raw(memory:NVMM),format=YUY2,width=640,height=480" ! nvvidconv compute-hw=2 ! nv3dsink sync=false\n  Port 1:')
        group = MODULE.parse_configuration(text)[0].groups[0]
        self.assertIn('v4l2src', group['gst'])
        self.assertIn('egv4l2camerasrc', group['gst_nvmm'])
        command = MODULE.streaming_command('gst_nvmm', group, 60, Path('/tmp/logs'))
        self.assertIn('num-buffers=60', command)
        self.assertLess(command.index('identity'), command.index('nvvidconv'))
        self.assertIn('video/x-raw(memory:NVMM),format=YUY2,width=640,height=480', command)

    def test_nvmm_not_applicable_is_not_a_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self.runner(tmp)
            runner.capture = Mock(return_value={'pass': True})
            self.assertTrue(runner.test_group('42-0016', 'Y16 ', code=20))
            tools = runner.results[0]['attempts'][0]['tools']
            self.assertEqual(tools['monitor-nvmm']['status'], 'not applicable')
            self.assertNotIn('pass', tools['monitor-nvmm'])
            self.assertEqual([c.args[4] for c in runner.capture.call_args_list if c.args[2] == 'monitor'], ['classic', 'auto'])

    def test_camera_rate_requires_a_real_positive_float(self):
        self.assertEqual(MODULE.parse_frame_rate('60.000000\n'), 60)
        self.assertEqual(MODULE.parse_frame_rate('29.97'), 29.97)
        for value in ['!-128', 'OK', 'nan', 'inf', '0', '-1', '0x3c 60']:
            with self.subTest(value=value), self.assertRaises(ValueError):
                MODULE.parse_frame_rate(value)

    def test_rate_comparison_excludes_startup_but_rejects_slow_streams(self):
        times = [0] + [0.15+i/60 for i in range(240)]
        measured = MODULE.timestamp_cadence(times)
        self.assertTrue(MODULE.rate_matches(measured,60,.03))
        slow = MODULE.timestamp_cadence([i/30 for i in range(180)])
        self.assertFalse(MODULE.rate_matches(slow,60,.03))
        self.assertFalse(MODULE.rate_matches(MODULE.timestamp_cadence([0,.1]),60,.03))
        self.assertFalse(MODULE.rate_matches(MODULE.timestamp_cadence([0,0,1]),60,.03))

    def test_real_timestamp_formats_are_parsed(self):
        raw='\n'.join('cap dqbuf: 0 seq: %d bytesused: 10 ts: %.6f delta: 16.667 ms' % (i,100+i/60) for i in range(180))
        self.assertTrue(MODULE.rate_matches(MODULE.stream_cadence('v4l2',raw)['capture'],60,.03))
        gst='\n'.join('last-message = chain   pts: 0:00:%.9f, duration: 0:00:00.016666666' % (i/60) for i in range(180))
        self.assertTrue(MODULE.rate_matches(MODULE.stream_cadence('gst_nvmm',gst)['capture'],60,.03))
        self.assertEqual(MODULE.stream_cadence('monitor','no measured rates'),{})

    def test_gstreamer_startup_zero_pts_are_excluded_but_later_duplicates_fail(self):
        def log(values):
            return '\n'.join('last-message = chain pts: 0:00:%.9f' % v for v in values)
        values=[0]*6+[i/60 for i in range(1,180)]
        measured=MODULE.stream_cadence('gst',log(values))['capture']
        self.assertEqual(measured['startup_zero_pts'],6)
        self.assertTrue(MODULE.rate_matches(measured,60,.03))
        values[100]=values[99]
        self.assertFalse(MODULE.rate_matches(MODULE.stream_cadence('gst',log(values))['capture'],60,.03))

    def test_environment_scope_restores_local_display_even_after_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner=self.runner(tmp); previous=runner.env
            with self.assertRaises(RuntimeError):
                with runner.environment({'DISPLAY':'localhost:11.0'}):
                    self.assertEqual(runner.env['DISPLAY'],'localhost:11.0')
                    raise RuntimeError('failure')
            self.assertIs(runner.env,previous)

    def test_enginecore_reference_uses_rf_feature_and_rejects_exit_zero_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self.runner(tmp)
            runner.pause = Mock()
            camera = runner.refresh.return_value
            runner.run = Mock(return_value=({'returncode': 0}, '60.000000'))
            self.assertEqual(MODULE.Runner.read_frame_rate(runner, camera), 60)
            self.assertEqual(runner.run.call_args.args[1][-1], 'rf 0x210')
            runner.run = Mock(return_value=({'returncode': 0}, '!-128'))
            with self.assertRaises(RuntimeError):
                MODULE.Runner.read_frame_rate(runner, camera)
            self.assertFalse(runner.fps_reads[-1]['passed'])

    def test_configuration_matrix_checks_defaults_all_and_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self.runner(tmp)
            runner.capture = Mock(return_value={'pass': True})
            camera = runner.refresh.return_value
            payload = dict(camera_count=2, cameras={'port_0': {'video_device':camera.video, 'status':'connected'}, 'port_1':{'status':'not connected'}})
            def run(label, args, **kwargs):
                if args[0] == 'rt_frame_monitor.py':
                    return {'returncode': 2}, 'NVMM rendering requires local X11'
                return {'returncode': 0}, json.dumps(payload) if '--json' in args else CONFIG
            runner.run = Mock(side_effect=run)
            self.assertTrue(MODULE.Runner.test_environments(runner, camera, camera.groups[0], 'selection'))
            config_results = [r for r in runner.environment_results if r['test'].startswith('config-')]
            self.assertEqual(len(config_results), 9)
            self.assertEqual({r['context'] for r in config_results}, {'local','forwarded-selection','no-display'})
            self.assertEqual(runner.env['DISPLAY'], ':0')
            # A duplicate full-frame command must not be hidden by setdefault parsing.
            runner.run = Mock(side_effect=lambda label,args,**kwargs: ({'returncode':2},'local X11') if args[0]=='rt_frame_monitor.py' else ({'returncode':0},json.dumps(payload) if '--json' in args else CONFIG.replace('  Port 1:', 'gst-launch-1.0 v4l2src ! videoconvert ! autovideosink\n  Port 1:')))
            self.assertFalse(MODULE.Runner.test_environments(runner, camera, camera.groups[0], 'duplicate'))

    def test_direct_nvmm_headless_pipeline_has_a_counting_probe(self):
        group = {'gst_nvmm': ['gst-launch-1.0', '-v', 'egv4l2camerasrc',
                 'device=/dev/video0', '!', 'video/x-raw(memory:NVMM),format=RGBA',
                 '!', 'fakesink', 'sync=false']}
        command = MODULE.streaming_command('gst_nvmm', group, 60, Path('/tmp/data'))
        self.assertIn('num-buffers=60', command)
        self.assertLess(command.index('identity'), command.index('fakesink'))

    def test_effective_format_keeps_dimensions_and_byte_order(self):
        value = MODULE.parse_negotiated_format("Width/Height : 1280/1024\nPixel Format : 'Y16 -BE'\nSize Image : 2621440\n")
        self.assertEqual(value, dict(format='Y16 -BE', width=1280, height=1024, image_size=2621440))
        self.assertEqual(MODULE.parse_negotiated_format('')['image_size'], 0)

    def test_commands_preserve_caps_and_display(self):
        group = MODULE.parse_configuration(CONFIG)[0].groups[0]
        command = MODULE.streaming_command('gst', group, 60, Path('/tmp/logs'))
        self.assertIn('num-buffers=60', command)
        self.assertIn('video/x-raw, format=(string)GRAY16_LE, width=640, height=480', command)
        self.assertIn('autovideosink', command)
        self.assertNotIn('fakesink', command)
        raw = MODULE.streaming_command('v4l2', group, 60, Path('/tmp/logs'), '/tmp/raw')
        self.assertIn('--set-fmt-video=width=640,height=480,pixelformat=Y16 ', raw)
        self.assertIn('--stream-count=60', raw)

    def runner(self, path):
        options = MODULE.parser().parse_args(['--output', str(Path(path)/'logs'), '--recoveries', '2'])
        runner = MODULE.Runner(options)
        runner.local_display_available = True
        runner.check_local_display = Mock(return_value=True)
        runner.refresh = Mock(return_value=MODULE.parse_configuration(CONFIG)[0])
        runner.enumerate_formats = Mock(return_value=['Y16 ', 'AR24', 'AB24', 'YUYV'])
        runner.check_metadata = Mock(return_value=True)
        runner.test_native_rejections = Mock(return_value=True)
        runner.test_camera_reference = Mock(return_value=True)
        runner.test_stop_suite = Mock(return_value=True)
        runner.snapshot_ec_runtime = Mock(return_value=None)
        runner.restore_ec_runtime = Mock()
        runner.run = Mock(return_value=({}, ''))
        runner.event = Mock()
        runner.set_ec_format = Mock()
        runner.read_ec_format = Mock(return_value=20)
        runner.read_frame_rate = Mock(return_value=None)
        runner.test_environments = Mock(return_value=True)
        return runner

    def test_pixel_runner_persists_reboots_and_stops_on_restore_failure(self):
        for fail_restore,transient_read in ((False,False),(True,False),(False,True)):
            with self.subTest(fail_restore=fail_restore,transient_read=transient_read), tempfile.TemporaryDirectory() as tmp:
                runner=self.runner(tmp);runner.pause=Mock()
                runner.options.recoveries = 0
                camera=runner.refresh.return_value
                camera.sysfs=str(Path(tmp)/camera.key);Path(camera.sysfs).mkdir()
                Path(camera.sysfs,'pixel_format').write_text("'Y16 ' (16-bit Greyscale)")
                group=camera.groups[0];group['gst_nvmm']=['egv4l2camerasrc']
                live={0x190:0,0x194:8};bank=dict(live);saves=0;boots=0;compared=[];injected=False
                def control(current,address,value,reboot=False):
                    nonlocal saves,boots
                    snapshot=json.loads((runner.out/'results.json').read_text())['pixel_results'][0]
                    self.assertEqual(snapshot['saved_pattern'],{'0x190':0,'0x194':8})
                    address=int(address,16)
                    if address==0x2f0:
                        saves+=1
                        if fail_restore and saves==2:raise RuntimeError('restore save failed')
                        bank.clear();bank.update(live)
                    elif address==0x8:
                        self.assertTrue(reboot);boots+=1;live.clear();live.update(bank)
                    else:live[address]=value
                    return True
                def run(label,args,**kwargs):
                    nonlocal injected
                    if args[0]=='ECSwCtrl':
                        if transient_read and not injected and args[-1]=='ru 0x194':
                            injected=True
                            return {'returncode':0},'!-128'
                        value=live[int(args[-1].split()[1],16)]
                        return {'returncode':0},'%s %d'%(hex(value),value)
                    self.assertEqual(live,{0x190:1,0x194:9})
                    self.assertEqual(boots,1)
                    compared.append(args)
                    output=Path(args[args.index('--output')+1]);output.mkdir()
                    (output/'comparison.json').write_text('{"passed":true}')
                    return {'returncode':0},''
                runner.ec_control=Mock(side_effect=control);runner.run=Mock(side_effect=run)
                with patch.object(MODULE.shutil,'which',return_value='/test/egNvmmPixelCapture'):
                    if fail_restore:
                        with self.assertRaisesRegex(RuntimeError,'Pattern restoration failed'):
                            runner.test_pixels(camera,group,'persisted')
                        self.assertTrue(runner.cancelled)
                        self.assertFalse(runner.pixel_results[0]['restored'])
                    else:
                        self.assertTrue(runner.test_pixels(camera,group,'persisted'))
                        self.assertEqual(live,{0x190:0,0x194:8});self.assertEqual(bank,live)
                        self.assertEqual(boots,2)
                self.assertEqual(len(compared),2)
                self.assertEqual(runner.pixel_results[0]['pattern_procedure'],'save_reboot_readback')
                if transient_read:
                    self.assertTrue(injected)
                    events = [c.args[0] for c in runner.event.call_args_list]
                    self.assertIn('EngineCore register read failed', events)
                    self.assertIn('EngineCore register read succeeded after retry', events)
                    self.assertIn((5, 'before retrying EngineCore register read'),
                                  [c.args for c in runner.pause.call_args_list])

    def test_pattern_read_retry_is_bounded_and_never_writes_unknown_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner=self.runner(tmp);runner.pause=Mock()
            camera=runner.refresh.return_value
            camera.sysfs=str(Path(tmp)/camera.key);Path(camera.sysfs).mkdir()
            Path(camera.sysfs,'pixel_format').write_text("'Y16 '")
            group=camera.groups[0];group['gst_nvmm']=['egv4l2camerasrc']
            runner.run=Mock(return_value=({'returncode':0},'!-128'))
            runner.ec_control=Mock()
            with patch.object(MODULE.shutil,'which',return_value='/test/checker'):
                self.assertFalse(runner.test_pixels(camera,group,'failed-read'))
            self.assertEqual(runner.run.call_count, 2)
            runner.ec_control.assert_not_called()
            self.assertEqual(runner.pixel_results[0]['comparisons'],[])

    def test_failed_capture_is_not_hidden_and_recovery_is_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self.runner(tmp)
            runner.capture = Mock(return_value={'pass': False})
            self.assertFalse(runner.test_group('42-0016', 'Y16 ', code=20))
            self.assertEqual(runner.set_ec_format.call_count, 2)
            self.assertEqual(runner.capture.call_count, 3)
            self.assertTrue(all(call.args[2] == 'v4l2' for call in runner.capture.call_args_list))
            self.assertEqual(len(runner.results[0]['attempts']), 3)

    def test_dione_startup_exception_is_narrow(self):
        self.assertTrue(MODULE.corruption_policy('Dione 1280',1,0,0)['startup_exception'])
        for args in [('MicroCube',1,0,0),('Dione 1280',1,1,1),
                     ('Dione 1280',2,0,1),('Dione 1280',1,None,None)]:
            self.assertFalse(MODULE.corruption_policy(*args)['accepted'])
        self.assertTrue(MODULE.corruption_policy('Dione 640',0)['accepted'])

    def test_dione_classic_only_initial_corruption_is_warning(self):
        for bad in (0,1):
            with self.subTest(bad=bad), tempfile.TemporaryDirectory() as tmp:
                runner=self.runner(tmp);runner.pause=Mock()
                camera=runner.refresh.return_value;camera.name='Dione 1280'
                text=('BACKEND requested=classic selected=classic reason=test\n'
                      'frame=59 corrupt=1 sequence_gaps=0\nCAPTURE_INTEGRITY '+
                      json.dumps(dict(corrupt=1,buffers=60,first_corrupt_index=bad,last_corrupt_index=bad)))
                runner.run=Mock(return_value=({'returncode':0,'seconds':2,'log':'test.log'},text))
                r=runner.capture(camera,camera.groups[0],'monitor','test','classic',display_context='headless')
                self.assertEqual(r['pass'],bad==0)
                self.assertEqual(r['corrupt_buffers'],1)
                self.assertEqual(r.get('startup_exception'),bad==0)

    def test_dione_nvmm_accepts_only_the_known_startup_exit(self):
        for first,failure,delivered,okay in [(0,'Corrupted buffers reported by the driver',60,True),
                                            (1,'Corrupted buffers reported by the driver',60,False),
                                            (0,'CUDA failed',60,False),
                                            (0,'Corrupted buffers reported by the driver',59,False)]:
            with self.subTest(first=first,failure=failure,delivered=delivered), tempfile.TemporaryDirectory() as tmp:
                runner=self.runner(tmp);runner.pause=Mock()
                camera=runner.refresh.return_value;camera.name='Dione 1280'
                folder=runner.out/'test-monitor-data/nvmm-test';folder.mkdir(parents=True)
                (folder/'summary.json').write_text(json.dumps(dict(nvmm_caps=True,nvmm_allocator=True,
                    pixel_analysis=False,frames=60,processed_frames=delivered,failure=failure)))
                text=('BACKEND requested=nvmm selected=nvmm reason=test\nframe=59 corrupt=1\n'
                      'CAPTURE_INTEGRITY '+json.dumps(dict(corrupt=1,first_corrupt_index=first,last_corrupt_index=first)))
                runner.run=Mock(return_value=({'returncode':1,'seconds':2,'log':'test.log'},text))
                result=runner.capture(camera,camera.groups[0],'monitor','test','nvmm',display_context='headless')
                self.assertEqual(result['pass'],okay)
                self.assertEqual(result['returncode'],1)

    def test_classic_monitor_corruption_fails_even_with_zero_exit_and_all_frames(self):
        for corrupt in (0, 1):
            with self.subTest(corrupt=corrupt), tempfile.TemporaryDirectory() as tmp:
                runner = self.runner(tmp)
                runner.pause = Mock()
                camera = runner.refresh.return_value
                text = ('BACKEND requested=classic selected=classic reason=test\n'
                        'frame=59 corrupt=%d sequence_gaps=0\n' % corrupt)
                runner.run = Mock(return_value=({'returncode': 0, 'seconds': 2,
                                                'log': 'monitor.log'}, text))
                record = runner.capture(camera, camera.groups[0], 'monitor',
                                        'classic', 'classic', display_context='headless')
                self.assertEqual(record['corrupt_buffers'], corrupt)
                self.assertEqual(record['functional_pass'], corrupt == 0)
                self.assertEqual(record['pass'], corrupt == 0)

    def test_gstreamer_corruption_fails_even_with_eos_and_all_buffers(self):
        for corrupt in (0, 1):
            with self.subTest(corrupt=corrupt), tempfile.TemporaryDirectory() as tmp:
                runner = self.runner(tmp)
                runner.pause = Mock()
                camera = runner.refresh.return_value
                text = '\n'.join('last-message = chain (bytes, flags: %s , meta: GstVideoMeta)' %
                                 ('00000140 discont corrupted' if corrupt and i == 0 else '00000000')
                                 for i in range(60)) + '\nGot EOS from element pipeline0\n'
                runner.run = Mock(return_value=({'returncode': 0, 'seconds': 2,
                                                'log': 'gst.log'}, text))
                record = runner.capture(camera, camera.groups[0], 'gst', 'gst',
                                        display_context='headless')
                self.assertEqual(record['corrupt_buffers'], corrupt)
                self.assertEqual(record['buffers_reported'], 60)
                self.assertEqual(record['pass'], corrupt == 0)

    def test_v4l2_discarded_error_buffer_fails_even_with_complete_raw_file(self):
        for corrupt in (0, 1):
            with self.subTest(corrupt=corrupt), tempfile.TemporaryDirectory() as tmp:
                runner = self.runner(tmp)
                runner.pause = Mock()
                camera = MODULE.parse_configuration(CONFIG.replace('640', '2').replace('480', '1'))[0]
                def run(label, args, **kwargs):
                    if '--get-fmt-video' in args:
                        return {}, "Width/Height : 2/1\nPixel Format : 'Y16 '\nSize Image : 4\n"
                    raw_path = next(a.split('=', 1)[1] for a in args if a.startswith('--stream-to='))
                    Path(raw_path).write_bytes(b'\x00\x00\x01\x00' * 60)
                    text = 'cap dqbuf: 0 seq: 0 bytesused: 4 ts: 1.0 (%sts-monotonic)\n' % (
                        'error, ' if corrupt else '')
                    return {'returncode': 0, 'seconds': 2, 'log': 'raw.log'}, text
                runner.run = Mock(side_effect=run)
                record = runner.capture(camera, camera.groups[0], 'v4l2', 'raw')
                self.assertEqual(record['bytes'], record['expected_bytes'])
                self.assertEqual(record['corrupt_buffers'], corrupt)
                self.assertEqual(record['pass'], corrupt == 0)

    def test_successful_recovery_retains_first_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self.runner(tmp)
            runner.capture = Mock(side_effect=[{'pass': False}] + [{'pass': True}] * 4)
            self.assertTrue(runner.test_group('42-0016', 'Y16 ', code=20))
            self.assertEqual(runner.set_ec_format.call_count, 1)
            self.assertFalse(runner.results[0]['attempts'][0]['tools']['v4l2']['pass'])
            self.assertTrue(runner.results[0]['passed'])

    def test_control_commands_are_paced_and_only_reload_enginecore(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self.runner(tmp)
            camera = runner.refresh.return_value
            camera.sysfs = str(Path(tmp)/'sysfs')
            Path(camera.sysfs).mkdir()
            pixel_format = Path(camera.sysfs)/'pixel_format'
            pixel_format.write_text("'Y16 ' (greyscale)")
            runner.discover = Mock(return_value=[camera])
            runner.idle = Mock()
            runner.pause = Mock()
            def run(label, args, **kwargs):
                if args == ['modprobe', 'eg_ec_mipi']:
                    pixel_format.write_text("'AR24' (BGRA)")
                return {}, 'OK'
            runner.run = Mock(side_effect=run)
            runner.read_ec_format = Mock(side_effect=[20,21])
            MODULE.Runner.set_ec_format(runner, camera.key, 21)
            commands = [call.args[1] for call in runner.run.call_args_list]
            writes = [command[-1] for command in commands if command[0] == 'ECSwCtrl']
            self.assertEqual(writes, ['wu 0x260 21', 'wu 0x2F0 0', 'wu 0x8 1'])
            self.assertEqual([c for c in commands if c[0] in ('rmmod', 'modprobe')],
                             [['rmmod', 'eg_ec_mipi'], ['modprobe', 'eg_ec_mipi']])
            self.assertEqual([call.args[0] for call in runner.pause.call_args_list], [5, 5, 5, 5, 5])

    def test_enginecore_delay_does_not_slow_other_families(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self.runner(tmp)
            self.assertEqual(runner.options.control_pause, 2)
            self.assertEqual(runner.enginecore_control_pause(), 5)
            runner.pause = Mock()
            runner.run = Mock(return_value=({'returncode': 0}, '0x14 20'))
            MODULE.Runner.read_ec_format(runner, runner.refresh.return_value)
            self.assertEqual(runner.pause.call_args.args[0], 5)
            runner.options.control_pause = 7
            self.assertEqual(runner.enginecore_control_pause(), 7)
            runner.options.ec_control_pause = 9
            self.assertEqual(runner.enginecore_control_pause(), 9)

    def test_enginecore_bad_ack_with_applied_format_remains_a_control_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner=self.runner(tmp);runner.pause=Mock()
            runner.run=Mock(return_value=({'returncode':0,'log':'bad-ack.log'},'!-128\n'))
            runner.read_ec_format=Mock(return_value=22)
            self.assertFalse(runner.ec_control(runner.refresh.return_value,'0x260',22))
            self.assertEqual(runner.run.call_count,1)
            self.assertFalse(runner.control_results[0]['passed'])
            self.assertTrue(runner.control_results[0]['state_applied'])

    def test_enginecore_zero_exit_with_protocol_error_is_retried_and_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self.runner(tmp)
            runner.pause = Mock()
            runner.read_ec_format = Mock(return_value=22)
            runner.run = Mock(side_effect=[({'returncode': 0}, '!-128'), ({'returncode': 0}, 'OK')])
            runner.ec_control(runner.refresh.return_value, '0x260', 20)
            self.assertEqual(runner.run.call_count, 2)
            self.assertEqual(runner.event.call_args.args[0], 'EngineCore control failed')
            self.assertEqual(runner.pause.call_count, 2)

    def test_enginecore_failure_is_bounded_and_reboot_not_blindly_repeated(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self.runner(tmp)
            runner.pause = Mock()
            for reboot, count in [(False, 3), (True, 1)]:
                runner.run = Mock(return_value=({'returncode': 0}, '!-128'))
                if reboot:
                    self.assertFalse(runner.ec_control(runner.refresh.return_value, '0x8', 1, True))
                else:
                    with self.assertRaisesRegex(RuntimeError, 'control error'):
                        runner.ec_control(runner.refresh.return_value, '0x260', 1)
                self.assertEqual(runner.run.call_count, count)

    def test_stale_driver_format_cannot_skip_restoration(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner=self.runner(tmp);camera=runner.refresh.return_value;camera.sysfs=tmp
            (Path(tmp)/'pixel_format').write_text("'AB24' (RGBA)")
            runner.read_ec_format=Mock(side_effect=[20,21])
            runner.discover=Mock(return_value=[camera]);runner.idle=Mock();runner.pause=Mock()
            runner.run=Mock(return_value=({'returncode':0},'OK'))
            MODULE.Runner.set_ec_format(runner,camera.key,21)
            commands=[c.args[1] for c in runner.run.call_args_list]
            self.assertIn('wu 0x260 21',[c[-1] for c in commands if c[0]=='ECSwCtrl'])

    def test_recovery_does_not_rewrite_persistent_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self.runner(tmp)
            camera = runner.refresh.return_value
            camera.sysfs = tmp
            (Path(tmp)/'pixel_format').write_text("'Y16 ' (greyscale)")
            runner.discover = Mock(return_value=[camera])
            runner.idle = Mock()
            runner.pause = Mock()
            runner.run = Mock(return_value=({}, 'OK'))
            MODULE.Runner.set_ec_format(runner, camera.key, 20, reboot=True)
            commands = [call.args[1] for call in runner.run.call_args_list]
            self.assertEqual([c[-1] for c in commands if c[0] == 'ECSwCtrl'], ['wu 0x8 1'])

    def test_timeout_stops_capture_children(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self.runner(tmp)
            code = ('import subprocess,sys,time; '
                    'p=subprocess.Popen([sys.executable,"-c","import time; time.sleep(30)"]); '
                    'print("CHILD",p.pid,flush=True); time.sleep(30)')
            record, output = MODULE.Runner.run(runner, 'timeout', [sys.executable, '-c', code], timeout=.2)
            self.assertEqual(record['returncode'], 124)
            import re
            child = int(re.search(r'CHILD (\d+)', output)[1])
            stat = Path('/proc')/str(child)/'stat'
            if stat.exists():
                self.assertIn(stat.read_text().split()[2], ('Z', 'X'))

    def test_cpu_accounting_measures_the_stream_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self.runner(tmp)
            command = [sys.executable, '-c', 'import time; end=time.process_time()+0.12; exec("while time.process_time()<end: pass")']
            record, _ = MODULE.Runner.run(runner, 'cpu', command)
            self.assertEqual(record['returncode'], 0)
            self.assertGreater(record['cpu_user_seconds'] + record['cpu_system_seconds'], 0.1)
            self.assertGreater(record['cpu_percent_one_core'], 0)
            self.assertIn('startup/shutdown included', record['cpu_scope'])

    def test_control_profiles_keep_camera_specific_register_maps(self):
        group = MODULE.parse_configuration(CONFIG)[0].groups[0]
        for family, addresses in [('ilumos', ['0x50000000', '0x50000004', '0x50000008']),
                                  ('ocelot', ['0x500e0000', '0x500e0004', '0x500e0010']),
                                  ('microlynx', ['0x500e0008', '0x500e000c', '0x500e0018'])]:
            camera = MODULE.Camera(0, family, True, device='/dev/' + family + '-42-0030', groups=[group])
            plan = MODULE.register_read_plan(camera)
            self.assertEqual([c['command'][-1] for c in plan[:3]], addresses)
            self.assertTrue(all(c['command'][0] == 'egCamCtrl.py' for c in plan))
            self.assertEqual([c['command'][-3:] for c in plan[3:]],
                             [['read_string', '0x44', '64'], ['read_string', '0x144', '64']])
        self.assertEqual([x['command'][-1] for x in MODULE.register_read_plan(MODULE.parse_configuration(CONFIG)[0])], ['ru 0x180','ru 0x184','ru 0x260'])

    def test_dione_reads_use_discovered_fpga_address_without_forcing(self):
        group = MODULE.parse_configuration(CONFIG)[0].groups[0]
        camera = MODULE.Camera(0, 'Dione', True, device='/dev/dioneir-i2c-12-000e-5b', groups=[group])
        plan = MODULE.register_read_plan(camera)
        self.assertEqual(plan[0]['command'], ['dioneCtrl.py', '--device-type', 'I2C', '--bus', '12',
                                             '--dev-addr', '0x5b', 'read_reg32', '0x2f028'])
        self.assertFalse(any('--force-slave' in c['command'] or '--gencp-enable' in c['command'] for c in plan))
        camera.device = '/dev/dioneir-invalid'
        with self.assertRaises(ValueError):
            MODULE.register_read_plan(camera)

    def test_generated_normalization_is_also_tested_without_the_option(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self.runner(tmp)
            camera = runner.refresh.return_value
            group = dict(camera.groups[0])
            group['monitor'] = group['monitor'] + ['--normalize']
            group['gst_nvmm'] = ['gst-launch-1.0', 'egv4l2camerasrc', 'preview=true', 'normalize=true']
            runner.capture = Mock(return_value={'pass': True})
            self.assertTrue(runner.test_fixed_preview(camera, group, 'preview'))
            self.assertEqual(runner.capture.call_count, 3)
            for call in runner.capture.call_args_list:
                self.assertNotIn('--normalize', call.args[1]['monitor'])
                self.assertIn('normalize=false', call.args[1]['gst_nvmm'])
                self.assertEqual(MODULE.format_spec(call.args[1]), MODULE.format_spec(group))
            self.assertIn('--normalize', group['monitor'])
            self.assertIn('normalize=true', group['gst_nvmm'])

    def test_register_values_are_checked_in_addition_to_exit_status(self):
        check = dict(kind='integer', expected=1280)
        self.assertEqual(MODULE.validate_register_read(check, 0, '0x50000000 = 0x00000500 (1280)'), (True, 1280))
        self.assertEqual(MODULE.validate_register_read(check, 0, '0x00000500 (1280)'), (True, 1280))
        self.assertFalse(MODULE.validate_register_read(check, 0, '0x50000000 = 0x00000400 (1024)')[0])
        self.assertFalse(MODULE.validate_register_read(check, 1, '0x00000500 (1280)')[0])
        self.assertFalse(MODULE.validate_register_read(dict(kind='string'), 0, '0x44 = ')[0])
        self.assertTrue(MODULE.validate_register_read(dict(kind='string'), 0, '0x44 = iLumos')[0])

    def test_control_failure_is_recorded_and_stops_remaining_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self.runner(tmp)
            camera = runner.refresh.return_value
            camera.device = '/dev/ilumos-42-0030'
            runner.pause = Mock()
            runner.run = Mock(return_value=({'returncode': 0, 'log': 'bad.log'}, '0x50000000 = 0xFFFFFFFF'))
            self.assertFalse(runner.test_registers(camera, 'before-video'))
            self.assertFalse(runner.register_results[0]['passed'])
            self.assertEqual(runner.run.call_count, 1)

    def test_registers_only_failure_sets_exit_status_without_video(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self.runner(tmp)
            camera = runner.refresh.return_value
            camera.device = '/dev/ilumos-42-0030'
            runner.options.registers_only = True
            runner.setup = Mock()
            runner.discover = Mock(return_value=[camera])
            runner.idle = Mock()
            runner.pause = Mock()
            runner.run = Mock(return_value=({'returncode': 1, 'log': 'failed.log'}, 'Error: I/O'))
            runner.capture = Mock()
            self.assertEqual(runner.execute(), 1)
            runner.capture.assert_not_called()
            runner.set_ec_format.assert_not_called()

    def test_non_enginecore_failure_does_not_reboot_camera(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self.runner(tmp)
            runner.capture = Mock(return_value={'pass': False})
            self.assertFalse(runner.test_group('42-0016', 'Y16 '))
            runner.set_ec_format.assert_not_called()

    def test_xeneth_checks_width_and_read_count(self):
        for output, expected in [('reads=20 value=00000280', True),
                                 ('reads=19 value=00000280', False),
                                 ('reads=20 value=00000400', False)]:
            with self.subTest(output=output), tempfile.TemporaryDirectory() as tmp:
                runner = self.runner(tmp)
                camera = runner.refresh.return_value
                camera.device = '/dev/microlynx-42-0030'
                runner.pause = Mock()
                runner.run = Mock(side_effect=[({'returncode': 0}, 'model=MicroLynx'),
                                               ({'returncode': 0, 'log': 'reads.log'}, output)])
                with patch.object(MODULE.shutil, 'which', return_value='/tmp/egXenethMinimal'):
                    self.assertEqual(runner.test_xeneth(camera, 'before-video'), expected)
                self.assertEqual(runner.xeneth_results[0]['passed'], expected)

    def test_xeneth_basic_not_applicable_is_specific_to_ilumos(self):
        for family, expected in [('ilumos', True), ('microlynx', False), ('ocelot', False)]:
            with self.subTest(family=family), tempfile.TemporaryDirectory() as tmp:
                runner = self.runner(tmp)
                camera = runner.refresh.return_value
                camera.device = '/dev/' + family + '-42-0030'
                runner.pause = Mock()
                runner.run = Mock(return_value=({'returncode': 3, 'log': 'probe.log'}, 'not supported'))
                with patch.object(MODULE.shutil, 'which', return_value='/tmp/egXenethMinimal'):
                    self.assertEqual(runner.test_xeneth(camera, 'before-video'), expected)
                self.assertEqual(runner.run.call_count, 1)

    def test_xeneth_missing_client_fails_and_excluded_families_do_not_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self.runner(tmp)
            camera = runner.refresh.return_value
            self.assertTrue(runner.test_xeneth(camera, 'before-video'))
            camera.device = '/dev/dioneir-i2c-42-000e-5d'
            self.assertTrue(runner.test_xeneth(camera, 'before-video'))
            self.assertEqual(runner.xeneth_results, [])
            camera.device = '/dev/ilumos-42-0030'
            with patch.object(MODULE.shutil, 'which', return_value=None):
                self.assertFalse(runner.test_xeneth(camera, 'before-video'))
            runner.run.assert_not_called()

    def test_registers_only_keeps_xeneth_failure_in_exit_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self.runner(tmp)
            runner.options.registers_only = True
            runner.setup = Mock()
            runner.discover = Mock(return_value=[runner.refresh.return_value])
            runner.idle = Mock()
            runner.test_registers = Mock(return_value=True)
            def failure(camera, phase):
                runner.xeneth_results.append({'passed': False})
                return False
            runner.test_xeneth = Mock(side_effect=failure)
            self.assertEqual(runner.execute(), 1)


    def test_target_without_raw16_never_commands_enginecore_format20(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = self.runner(tmp)
            camera = runner.refresh.return_value
            camera.sysfs = tmp
            (Path(tmp)/'pixel_format').write_text("'AR24'")
            runner.setup = Mock()
            runner.discover = Mock(return_value=[camera])
            runner.idle = Mock()
            runner.test_registers = Mock(return_value=True)
            runner.test_xeneth = Mock(return_value=True)
            runner.test_group = Mock(return_value=True)
            runner.enumerate_formats = Mock(return_value=['AR24', 'YUYV'])
            runner.run = Mock(return_value=({'returncode': 0}, "Pixel Format : 'AR24'"))
            runner.read_ec_format = Mock(return_value=21)
            runner.execute()
            self.assertEqual([c.args[1] for c in runner.set_ec_format.call_args_list], [21, 22, 21])
            runner.set_ec_format.reset_mock()
            (Path(tmp)/'pixel_format').write_text("'Y16 '")
            runner.read_ec_format = Mock(return_value=20)
            with self.assertRaisesRegex(RuntimeError, 'unsupported'):
                runner.execute()
            runner.set_ec_format.assert_not_called()

    def test_target_scripts_parse_with_legacy_python_syntax(self):
        import ast
        for name in ('run_camera_regression.py', 'run_camera_endurance.py'):
            source = (ROOT/'test/hardware'/name).read_text()
            ast.parse(source, feature_version=(3, 6))
            self.assertNotIn('import dataclasses', source)


if __name__ == '__main__':
    unittest.main()
