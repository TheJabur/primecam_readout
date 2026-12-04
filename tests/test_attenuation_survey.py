import importlib.util
import json
import pickle
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import numpy as np


ROOT = Path(__file__).resolve().parents[1]


def load_survey_module():
    modules = {name: types.ModuleType(name) for name in (
        'queen', 'alcove', 'alcove_commands', 'alcove_commands.alcove_base',
        'queen_commands', 'queen_commands.control_io', 'timestream',
        'bluefors_controller')}
    modules['alcove_commands'].__path__ = []
    modules['queen_commands'].__path__ = []
    modules['timestream'].TimeStream = object
    modules['timestream'].parsePtpTimestamp = lambda value: value
    modules['bluefors_controller'].BlueFTController = object
    commands = {'getAtten': 82, 'setAtten2025': 81, 'getSnapData': 25,
                'targetSweep': 42}
    modules['alcove'].comNumFromStr = commands.__getitem__
    spec = importlib.util.spec_from_file_location(
        'survey_under_test', ROOT / 'src/queen_commands/test_functions.py')
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, modules):
        spec.loader.exec_module(module)
    return module


class FakeDrone:
    def __init__(self):
        self.settings = {'drive': 0.0, 'sense': 23.0}
        self.calls = []
        self.fail_sweep = False
        self.fail_restore = False

    def command(self, number, bid, drid, args=None, timeout=None):
        self.calls.append((number, args))
        if number == 82:
            data = self.settings[args]
        elif number == 81:
            direction, value = args.split()
            value = float(value)
            if not (self.fail_restore and direction == 'drive' and value == 0):
                self.settings[direction] = value
            data = 'Command 81 executed.'
        elif number == 25:
            peak = 90 if self.settings['sense'] == 20 else 40
            data = {'wrapped': True, 'bid': bid, 'drid': drid,
                    'data': (np.array([peak, -peak]), np.array([3, -3]))}
        elif number == 42:
            data = ('An exception of type RuntimeError occurred.' if self.fail_sweep
                    else {'wrapped': True, 'bid': bid, 'drid': drid,
                          'data': np.array([[1.0, 2.0], [1 + 1j, 2 + 2j]])})
        else:
            raise AssertionError(number)
        return 1, [{'data': pickle.dumps(data)}]


class AttenuationSurveyTest(unittest.TestCase):
    def setUp(self):
        self.module = load_survey_module()
        self.drone = FakeDrone()
        self.module.queen.alcoveCommand = self.drone.command
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cwd = Path.cwd()
        import os
        os.chdir(self.temp.name)
        self.addCleanup(os.chdir, self.cwd)

    def run_survey(self, **kwargs):
        args = dict(bid=1, drid=4, drive_values='4', sense_values='20:23',
                    adc_full_scale=100, peak_limit=0.8, snapshots=2, settle=0)
        args.update(kwargs)
        return self.module.attenuationSurvey(**args)

    def read_report(self):
        path, = Path('tmp').glob('atten_survey_*/report.json')
        return json.loads(path.read_text())

    def test_survey_saves_data_recommends_only_passing_sense_and_restores(self):
        path = Path(self.run_survey())
        report = json.loads(path.read_text())
        self.assertEqual(self.drone.settings, {'drive': 0, 'sense': 23})
        self.assertEqual(report['status'], 'completed')
        self.assertEqual(report['recommendations'][0]['sense_db'], 23)
        self.assertEqual([x['within_peak_limit'] for x in report['measurements']],
                         [True, False])
        self.assertEqual(sum(call[0] == 42 for call in self.drone.calls), 1)
        passing = report['measurements'][0]
        with np.load(path.parent / passing['adc_file']) as samples:
            self.assertEqual(samples['I'].shape, (2, 2))
        with np.load(path.parent / passing['sweep_file']) as sweep:
            np.testing.assert_array_equal(sweep['frequency_hz'], [1, 2])
            self.assertFalse(np.iscomplexobj(sweep['frequency_hz']))

    def test_sweep_failure_restores_and_persists_partial_result(self):
        self.drone.fail_sweep = True
        with self.assertRaisesRegex(RuntimeError, 'targetSweep'):
            self.run_survey()
        self.assertEqual(self.drone.settings, {'drive': 0, 'sense': 23})
        report = self.read_report()
        self.assertEqual(report['status'], 'failed')
        self.assertEqual(len(report['measurements']), 1)
        self.assertEqual(report['restore_errors'], [])

    def test_restoration_failure_is_reported(self):
        self.drone.fail_restore = True
        with self.assertRaisesRegex(RuntimeError, 'Could not verify restoration'):
            self.run_survey()
        report = self.read_report()
        self.assertEqual(report['status'], 'restore_failed')
        self.assertIn('drive', report['restore_errors'][0])

    def test_invalid_inputs_do_not_touch_hardware(self):
        for kwargs in ({'drive_values': '32'}, {'sense_values': '20.1'},
                       {'peak_limit': 1}, {'adc_full_scale': 0}, {'drid': 5}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.run_survey(**kwargs)
        self.assertEqual(self.drone.calls, [])

    def test_wrong_drone_response_aborts_and_restores(self):
        original_command = self.drone.command

        def wrong_drone(number, bid, drid, args=None, timeout=None):
            count, responses = original_command(number, bid, drid, args, timeout)
            if number == 25:
                data = pickle.loads(responses[0]['data'])
                data['drid'] = 1
                responses[0]['data'] = pickle.dumps(data)
            return count, responses

        self.module.queen.alcoveCommand = wrong_drone
        with self.assertRaisesRegex(RuntimeError, 'wrong-drone'):
            self.run_survey()
        self.assertEqual(self.drone.settings, {'drive': 0, 'sense': 23})

    def test_no_passing_peak_does_not_recommend_a_setting(self):
        self.run_survey(peak_limit=0.4)
        report = self.read_report()
        self.assertEqual(report['recommendations'], [])
        self.assertEqual(sum(call[0] == 42 for call in self.drone.calls), 0)
        self.assertEqual(self.drone.settings, {'drive': 0, 'sense': 23})

    def test_missing_response_aborts_and_restores(self):
        original_command = self.drone.command

        def timeout_snapshot(number, bid, drid, args=None, timeout=None):
            if number == 25:
                return 1, []
            return original_command(number, bid, drid, args, timeout)

        self.module.queen.alcoveCommand = timeout_snapshot
        with self.assertRaisesRegex(RuntimeError, 'one response'):
            self.run_survey()
        self.assertEqual(self.drone.settings, {'drive': 0, 'sense': 23})
        self.assertEqual(self.read_report()['status'], 'failed')


class Gen2SnapshotTest(unittest.TestCase):
    def test_snapshot_releases_mmap_buffer(self):
        import mmap

        modules = {name: types.ModuleType(name) for name in (
            'alcove_commands', 'alcove_commands.board_io', 'queen_commands',
            'queen_commands.control_io', 'config', 'gateware')}
        modules['alcove_commands'].__path__ = []
        modules['queen_commands'].__path__ = []
        modules['config'].board = types.SimpleNamespace(drid=1)
        gpio = types.SimpleNamespace(write=lambda *args: None)
        modules['gateware'].gw_chan = lambda chan: types.SimpleNamespace(
            GPIO=types.SimpleNamespace(axi_gpio_3=gpio))
        spec = importlib.util.spec_from_file_location(
            'gen2_under_test', ROOT / 'src/alcove_commands/alcove_base_gen2.py')
        module = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, modules):
            spec.loader.exec_module(module)
        real_mmap = mmap.mmap
        mapping = real_mmap(-1, 65536)
        with (mock.patch.object(module.os, 'open', return_value=123),
              mock.patch.object(module.os, 'close'),
              mock.patch.object(module.mmap, 'mmap', return_value=mapping),
              mock.patch.object(module.time, 'sleep')):
            i, q = module._getSnapData(1, 0)
        self.assertTrue(mapping.closed)
        self.assertEqual(i.shape, (8192,))
        self.assertEqual(q.shape, (8192,))


if __name__ == '__main__':
    unittest.main()
