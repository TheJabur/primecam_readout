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
                'targetSweep': 42, 'surveyPrepareVna': 83,
                'surveyVnaSweep': 84, 'surveyBuildTarget': 85}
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
        self.fail_target_build = False
        self.vna_drives = []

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
        elif number == 83:
            data = {'wrapped': True, 'bid': bid, 'drid': drid,
                    'data': {'f_center_mhz': float(args), 'tone_count': 1024}}
        elif number == 84:
            self.vna_drives.append(self.settings['drive'])
            data = {'wrapped': True, 'bid': bid, 'drid': drid,
                    'data': np.array([[1.0, 2.0], [1 + 1j, 2 + 2j]])}
        elif number == 85:
            data = ('An exception of type RuntimeError occurred.' if self.fail_target_build
                    else {'wrapped': True, 'bid': bid, 'drid': drid,
                          'data': {'resonator_frequencies_hz': [1.0, 2.0],
                                   'target_tone_count': 2}})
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

    def test_bootstrap_uses_selected_drive_last_and_rechecks_target_comb(self):
        path = Path(self.run_survey(mode='bootstrap', f_center_mhz=700,
                                    drive_values='0:4:8', bootstrap_drive=4))
        report = json.loads(path.read_text())
        self.assertEqual(self.drone.vna_drives, [8, 0, 4])
        self.assertEqual(sum(call[0] == 83 for call in self.drone.calls), 1)
        self.assertEqual(sum(call[0] == 85 for call in self.drone.calls), 1)
        self.assertEqual(report['hardware_state'], 'target_comb')
        self.assertEqual(report['target_comb']['target_tone_count'], 2)
        self.assertEqual(len(report['broadband_measurements']), 6)
        self.assertEqual(len(report['measurements']), 6)
        self.assertEqual(len(report['recommendations']), 3)
        self.assertTrue(all((path.parent / m['sweep_file']).exists()
                            for m in report['broadband_measurements']
                            if m['sweep_file']))
        self.assertEqual(self.drone.settings, {'drive': 0, 'sense': 23})

    def test_bootstrap_requires_headroom_at_selected_drive(self):
        with self.assertRaisesRegex(RuntimeError, 'No broadband headroom'):
            self.run_survey(mode='bootstrap', f_center_mhz=700,
                            bootstrap_drive=4, peak_limit=0.4)
        self.assertNotIn(85, [number for number, _ in self.drone.calls])
        report = self.read_report()
        self.assertEqual(report['hardware_state'], 'broadband_comb')
        self.assertEqual(self.drone.settings, {'drive': 0, 'sense': 23})

    def test_bootstrap_failure_reports_comb_state_and_restores_attenuators(self):
        self.drone.fail_target_build = True
        with self.assertRaisesRegex(RuntimeError, 'surveyBuildTarget'):
            self.run_survey(mode='bootstrap', f_center_mhz=700, bootstrap_drive=4)
        report = self.read_report()
        self.assertEqual(report['hardware_state'], 'target_build_started')
        self.assertEqual(report['status'], 'failed')
        self.assertEqual(self.drone.settings, {'drive': 0, 'sense': 23})

    def test_bootstrap_validates_parameters_before_commands(self):
        for kwargs in ({'mode': 'bootstrap', 'bootstrap_drive': 4},
                       {'mode': 'bootstrap', 'f_center_mhz': 700, 'bootstrap_drive': 8},
                       {'mode': 'bootstrap', 'f_center_mhz': 700.5, 'bootstrap_drive': 4}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.run_survey(**kwargs)
        self.assertEqual(self.drone.calls, [])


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


class BootstrapBoardTest(unittest.TestCase):
    def setUp(self):
        names = ('alcove_commands', 'alcove_commands.alcove_base',
                 'alcove_commands.analysis', 'alcove_commands.tones',
                 'alcove_commands.board_io', 'alcove_commands.sweeps_gen2',
                 'gateware')
        self.modules = {name: types.ModuleType(name) for name in names}
        self.modules['alcove_commands'].__path__ = []
        self.base = self.modules['alcove_commands.alcove_base']
        self.analysis = self.modules['alcove_commands.analysis']
        self.tones = self.modules['alcove_commands.tones']
        self.sweeps = self.modules['alcove_commands.sweeps_gen2']
        self.modules['gateware'].isGen2 = lambda: True
        self.base.setScaleFactors = mock.Mock()
        self.base.setScaleFactorsFromConfig = mock.Mock()
        self.base.setNCLO = mock.Mock()
        self.base.setFineNCLO = mock.Mock()
        self.base.checkWaveformOverflow = mock.Mock(return_value=False)
        self.tones.writeNewVnaComb = mock.Mock(
            return_value=[{'data': np.arange(1024)}])
        self.tones.writeTargCombFromVnaSweep = mock.Mock(
            return_value=[{'data': np.array([100.0, 200.0])}])
        self.analysis.findVnaResonators = mock.Mock(
            return_value={'data': np.array([100.0, 200.0])})
        board_io = self.modules['alcove_commands.board_io']
        board_io.file = types.SimpleNamespace(IQ_generic={})
        board_io.returnWrapper = lambda file, data: {'data': data}
        spec = importlib.util.spec_from_file_location(
            'bootstrap_under_test', ROOT / 'src/alcove_commands/atten_survey.py')
        self.module = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, self.modules):
            spec.loader.exec_module(self.module)

    def test_prepare_creates_one_broadband_comb_and_checks_overflow(self):
        result = self.module.surveyPrepareVna(700)
        self.assertEqual(result['data']['tone_count'], 1024)
        self.base.setNCLO.assert_called_once_with(700)
        frequencies = self.tones.writeNewVnaComb.call_args.args[0]
        self.assertEqual(len(frequencies), 1024)
        self.assertEqual((frequencies[0], frequencies[-1]), (-512e6, 511e6))
        self.base.checkWaveformOverflow.assert_called_once()

    def test_empty_resonance_list_does_not_write_target(self):
        self.analysis.findVnaResonators.return_value = {'data': np.array([])}
        with self.assertRaisesRegex(RuntimeError, 'resonance list'):
            self.module.surveyBuildTarget()
        self.tones.writeTargCombFromVnaSweep.assert_not_called()
        self.base.setScaleFactorsFromConfig.assert_not_called()

    def test_target_build_fails_on_waveform_overflow(self):
        self.base.checkWaveformOverflow.return_value = True
        with self.assertRaisesRegex(RuntimeError, 'waveform overflow'):
            self.module.surveyBuildTarget()
        self.analysis.findVnaResonators.assert_called_once_with(stitch_bw=1000)
        self.base.setScaleFactorsFromConfig.assert_called_once()

    def test_target_build_rejects_lost_or_duplicate_tones(self):
        for frequencies in (np.array([100.0]), np.array([100.0, 100.0])):
            self.tones.writeTargCombFromVnaSweep.return_value = [{'data': frequencies}]
            with self.subTest(frequencies=frequencies), self.assertRaisesRegex(
                    RuntimeError, 'lost or duplicated'):
                self.module.surveyBuildTarget()

    def test_broadband_sweep_resets_fine_lo_on_failure(self):
        self.sweeps._vnaSweep = mock.Mock(side_effect=RuntimeError('sweep failed'))
        with mock.patch.dict(sys.modules, self.modules):
            with self.assertRaisesRegex(RuntimeError, 'sweep failed'):
                self.module.surveyVnaSweep()
        self.base.setFineNCLO.assert_called_once_with(0)


if __name__ == '__main__':
    unittest.main()
