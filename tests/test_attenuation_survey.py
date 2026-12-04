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
                'surveyPrepareVna': 83, 'surveyVnaSweep': 84, 'surveyBuildTarget': 85,
                'surveyTargetSweep': 86, 'surveyActivateTarget': 87}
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
            peak = 29490 if self.settings['sense'] == 20 else 13107
            data = {'wrapped': True, 'bid': bid, 'drid': drid,
                    'data': (np.array([peak, -peak]), np.array([3, -3]))}
        elif number == 86:
            data = ('An exception of type RuntimeError occurred.' if self.fail_sweep
                    else {'wrapped': True, 'bid': bid, 'drid': drid,
                          'survey_run_id': args,
                          'data': np.array([[1.0, 2.0], [1 + 1j, 2 + 2j]])})
        elif number == 83:
            center, run_id = args.split()
            data = {'wrapped': True, 'bid': bid, 'drid': drid,
                    'data': {'f_center_mhz': float(center), 'tone_count': 1024,
                             'run_id': run_id}}
        elif number == 84:
            run_id, sweep_id = args.split()
            self.vna_drives.append(self.settings['drive'])
            data = {'wrapped': True, 'bid': bid, 'drid': drid,
                    'survey_run_id': run_id, 'survey_sweep_id': sweep_id,
                    'data': np.array([[1.0, 2.0], [1 + 1j, 2 + 2j]])}
        elif number == 85:
            run_id, sweep_id = args.split()
            data = ('An exception of type RuntimeError occurred.' if self.fail_target_build
                    else {'wrapped': True, 'bid': bid, 'drid': drid,
                          'data': {'resonator_frequencies_hz': [1.0, 2.0],
                                   'target_tone_count': 2, 'run_id': run_id,
                                   'sweep_id': sweep_id, 'amplitude_scale': 0.5,
                                   'amplitude_reduction_db': 6.0206}})
        elif number == 87:
            data = {'wrapped': True, 'bid': bid, 'drid': drid,
                    'data': {'run_id': args, 'target_tone_count': 2,
                             'amplitude_scale': 0.5, 'amplitude_reduction_db': 6.0206}}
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
                    snapshots=2, settle=0, target_run_id='a' * 32)
        args.update(kwargs)
        if args.get('mode') == 'bootstrap' and 'target_run_id' not in kwargs:
            del args['target_run_id']
        return self.module.attenuationSurvey(**args)

    def read_report(self):
        path, = Path('tmp').glob('atten_survey_*/report.json')
        return json.loads(path.read_text())

    def test_survey_saves_data_recommends_only_passing_sense_and_restores(self):
        path = Path(self.run_survey())
        report = json.loads(path.read_text())
        self.assertEqual(self.drone.settings, {'drive': 0, 'sense': 23})
        self.assertEqual(report['status'], 'completed')
        self.assertEqual(report['adc_full_scale'], 32767)
        self.assertEqual(report['peak_limit'], 0.8)
        self.assertEqual(report['recommendations'][0]['sense_db'], 23)
        self.assertEqual(report['target_comb']['amplitude_scale'], 0.5)
        self.assertEqual([x['within_peak_limit'] for x in report['measurements']],
                         [True, False])
        self.assertEqual(sum(call[0] == 86 for call in self.drone.calls), 1)
        passing = report['measurements'][0]
        with np.load(path.parent / passing['adc_file']) as samples:
            self.assertEqual(samples['I'].shape, (2, 2))
        with np.load(path.parent / passing['sweep_file']) as sweep:
            np.testing.assert_array_equal(sweep['frequency_hz'], [1, 2])
            self.assertFalse(np.iscomplexobj(sweep['frequency_hz']))

    def test_sweep_failure_restores_and_persists_partial_result(self):
        self.drone.fail_sweep = True
        with self.assertRaisesRegex(RuntimeError, 'surveyTargetSweep'):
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
                       {'peak_limit': 1}, {'adc_full_scale': 100}, {'drid': 5}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.run_survey(**kwargs)
        self.assertEqual(self.drone.calls, [])

    def test_existing_full_scale_argument_remains_compatible(self):
        self.run_survey(adc_full_scale='32767')
        self.assertEqual(self.read_report()['adc_full_scale'], 32767)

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
        self.assertEqual(sum(call[0] == 86 for call in self.drone.calls), 0)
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
        self.assertEqual(report['target_comb']['amplitude_reduction_db'], 6.0206)
        self.assertEqual(len(report['broadband_measurements']), 6)
        self.assertEqual(len(report['measurements']), 6)
        self.assertEqual(len(report['recommendations']), 3)
        self.assertEqual(self.drone.calls[[n for n, _ in self.drone.calls].index(85)][1],
                         f"{report['survey_run_id']} {report['bootstrap_sweep_id']}")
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

    def test_target_mode_requires_explicit_source(self):
        with self.assertRaisesRegex(ValueError, 'target_run_id'):
            self.run_survey(target_run_id=None)
        with self.assertRaisesRegex(ValueError, 'target_run_id'):
            self.run_survey(target_run_id='../other')
        self.assertEqual(self.drone.calls, [])

    def test_bootstrap_rejects_resonances_from_another_sweep(self):
        original_command = self.drone.command

        def stale_target(number, bid, drid, args=None, timeout=None):
            count, responses = original_command(number, bid, drid, args, timeout)
            if number == 85:
                data = pickle.loads(responses[0]['data'])
                data['data']['resonator_frequencies_hz'] = [1.5, 2.0]
                responses[0]['data'] = pickle.dumps(data)
            return count, responses

        self.module.queen.alcoveCommand = stale_target
        with self.assertRaisesRegex(RuntimeError, 'not from the selected VNA sweep'):
            self.run_survey(mode='bootstrap', f_center_mhz=700, bootstrap_drive=4)
        self.assertNotIn(86, [number for number, _ in self.drone.calls])
        self.assertEqual(self.drone.settings, {'drive': 0, 'sense': 23})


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


class Gen2CombIdentityTest(unittest.TestCase):
    def test_explicit_center_does_not_load_timestamp_selected_center(self):
        names = ('alcove_commands', 'alcove_commands.alcove_base',
                 'alcove_commands.board_io', 'gateware', 'config')
        modules = {name: types.ModuleType(name) for name in names}
        modules['alcove_commands'].__path__ = []
        modules['config'].board = types.SimpleNamespace()
        board_io = modules['alcove_commands.board_io']
        board_io.file = types.SimpleNamespace(
            f_center_vna='center', f_rf_tones_comb='frequency',
            a_tones_comb='amplitude', p_tones_comb='phase')
        board_io.load = mock.Mock(return_value=600e6)
        board_io.save = mock.Mock()
        spec = importlib.util.spec_from_file_location(
            'tones_under_test', ROOT / 'src/alcove_commands/tones_gen2.py')
        module = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, modules):
            spec.loader.exec_module(module)
        module._clearTones = mock.Mock()
        module._filterAndSnapCombTones = lambda f, a, p: {
            'freqs': np.asarray(f), 'amps': np.asarray(a), 'phis': np.asarray(p)}
        module._resolveCombBinCollisions = lambda chan, sig: sig
        module._ampsToUnitAmps = lambda chan, sig: sig
        module._executeCombHwWrite = mock.Mock()
        module._writeComb(4, np.array([100.]), np.array([1.]), np.array([0.]),
                          f_center=700e6)
        board_io.load.assert_not_called()
        np.testing.assert_array_equal(board_io.save.call_args_list[0].args[1],
                                      np.array([700e6 + 100]))
        board_io.save.reset_mock()
        module._writeComb(4, np.array([100.]), np.array([1.]), np.array([0.]))
        board_io.load.assert_called_once_with('center')
        np.testing.assert_array_equal(board_io.save.call_args_list[0].args[1],
                                      np.array([600e6 + 100]))


class BootstrapBoardTest(unittest.TestCase):
    def setUp(self):
        names = ('alcove_commands', 'alcove_commands.alcove_base',
                 'alcove_commands.analysis', 'alcove_commands.tones',
                 'alcove_commands.board_io', 'alcove_commands.sweeps_gen2',
                 'alcove_commands.tones_gen2', 'gateware', 'config')
        self.modules = {name: types.ModuleType(name) for name in names}
        self.modules['alcove_commands'].__path__ = []
        self.base = self.modules['alcove_commands.alcove_base']
        self.analysis = self.modules['alcove_commands.analysis']
        self.tones = self.modules['alcove_commands.tones']
        self.tones_gen2 = self.modules['alcove_commands.tones_gen2']
        self.sweeps = self.modules['alcove_commands.sweeps_gen2']
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.modules['config'].board = types.SimpleNamespace(
            drone_dir=self.temp.name, drid=4, sweep_steps=500, sweep_chan_bw=1,
            scale_factors={4: [6, 1.0, 3]})
        self.modules['gateware'].isGen2 = lambda: True
        self.base.setScaleFactors = mock.Mock()
        self.base.setScaleFactorsFromConfig = mock.Mock()
        self.base.setNCLO = mock.Mock()
        self.base.setFineNCLO = mock.Mock()
        self.base.checkWaveformOverflow = mock.Mock(return_value=False)
        self.tones.writeNewVnaComb = mock.Mock(
            return_value=[{'data': np.arange(1024)}])
        self.tones.genAmpsAndPhis = mock.Mock(
            side_effect=lambda f: (np.ones(len(f)), np.zeros(len(f))))
        self.tones_gen2._writeTargComb = mock.Mock(
            side_effect=lambda center, f, a, p: (f.copy(), a, p))
        self.analysis._findResonatorsVna = mock.Mock(
            side_effect=lambda f, z, stitch_bw: f[:2])
        self.sweeps._sweep = mock.Mock(
            return_value=(np.array([100., 200., 300.]), np.array([1j, 2j, 3j])))
        board_io = self.modules['alcove_commands.board_io']
        board_io.file = types.SimpleNamespace(
            IQ_generic={}, s21_vna={}, s21_targ={}, f_res_vna={}, f_res_targ={},
            a_res_targ={}, p_res_targ={})
        board_io.returnWrapper = lambda file, data: {'data': data}
        board_io.save = mock.Mock()
        board_io.load = mock.Mock(side_effect=AssertionError('unexpected latest-file read'))
        spec = importlib.util.spec_from_file_location(
            'bootstrap_under_test', ROOT / 'src/alcove_commands/atten_survey.py')
        self.module = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, self.modules):
            spec.loader.exec_module(self.module)
        self.run_id = 'a' * 32
        self.sweep_id = 'b' * 32

    def prepare_and_sweep(self):
        self.module.surveyPrepareVna(700, self.run_id)
        with mock.patch.dict(sys.modules, self.modules):
            return self.module.surveyVnaSweep(self.run_id, self.sweep_id)

    def test_prepare_creates_one_broadband_comb_and_checks_overflow(self):
        result = self.module.surveyPrepareVna(700, self.run_id)
        self.assertEqual(result['data']['tone_count'], 1024)
        self.base.setNCLO.assert_called_once_with(700)
        frequencies = self.tones.writeNewVnaComb.call_args.args[0]
        self.assertEqual(len(frequencies), 1024)
        self.assertEqual((frequencies[0], frequencies[-1]), (-512e6, 511e6))
        self.assertEqual(self.tones.writeNewVnaComb.call_args.kwargs['f_center'], 700e6)
        self.base.checkWaveformOverflow.assert_called_once()

    def test_empty_resonance_list_does_not_write_target(self):
        self.prepare_and_sweep()
        self.analysis._findResonatorsVna.side_effect = None
        self.analysis._findResonatorsVna.return_value = np.array([])
        with mock.patch.dict(sys.modules, self.modules):
            with self.assertRaisesRegex(RuntimeError, 'resonance list'):
                self.module.surveyBuildTarget(self.run_id, self.sweep_id)
        self.tones_gen2._writeTargComb.assert_not_called()
        self.base.setScaleFactorsFromConfig.assert_not_called()

    def test_target_build_fails_on_waveform_overflow(self):
        self.prepare_and_sweep()
        self.base.checkWaveformOverflow.return_value = True
        with mock.patch.dict(sys.modules, self.modules):
            with self.assertRaisesRegex(RuntimeError, '0, 3, 6 and 9 dB'):
                self.module.surveyBuildTarget(self.run_id, self.sweep_id)
        self.assertEqual(self.analysis._findResonatorsVna.call_args.kwargs['stitch_bw'], 1000)
        self.base.setScaleFactorsFromConfig.assert_called_once()
        self.assertEqual(self.tones_gen2._writeTargComb.call_count, 4)
        self.assertFalse((Path(self.temp.name) / 'atten_survey' / self.run_id
                          / 'target_comb.npz').exists())
        self.assertIsNone(self.module._active)

    def test_target_overflow_retry_saves_and_reactivates_reduced_amplitudes(self):
        self.prepare_and_sweep()
        self.base.checkWaveformOverflow.side_effect = [True, True, False, False]
        with mock.patch.dict(sys.modules, self.modules):
            target = self.module.surveyBuildTarget(self.run_id, self.sweep_id)['data']
            written = self.tones_gen2._writeTargComb.call_args_list[:]
            for attempt, call in enumerate(written):
                np.testing.assert_allclose(call.args[2], np.ones(2) * 10 ** (-3 * attempt / 20))
            self.assertEqual(target['amplitude_reduction_db'], 6)
            self.assertAlmostEqual(target['amplitude_scale'], 10 ** (-6 / 20))
            path = Path(self.temp.name) / 'atten_survey' / self.run_id / 'target_comb.npz'
            with np.load(path) as saved:
                np.testing.assert_allclose(saved['amplitudes'], written[-1].args[2])
                self.assertAlmostEqual(float(saved['amplitude_scale']), target['amplitude_scale'])
            self.module._active = None
            activated = self.module.surveyActivateTarget(self.run_id)['data']
        self.assertEqual(self.tones_gen2._writeTargComb.call_count, 4)
        np.testing.assert_allclose(self.tones_gen2._writeTargComb.call_args.args[2],
                                   written[-1].args[2])
        self.assertAlmostEqual(activated['amplitude_reduction_db'], 6)

    def test_reactivation_does_not_reduce_amplitudes_on_overflow(self):
        self.prepare_and_sweep()
        with mock.patch.dict(sys.modules, self.modules):
            self.module.surveyBuildTarget(self.run_id, self.sweep_id)
            self.base.checkWaveformOverflow.return_value = True
            with self.assertRaisesRegex(RuntimeError, 'Restored target comb has waveform overflow'):
                self.module.surveyActivateTarget(self.run_id)
        self.assertEqual(self.tones_gen2._writeTargComb.call_count, 2)
        self.assertIsNone(self.module._active)

    def test_older_target_artifact_reports_unknown_amplitude_reduction(self):
        self.prepare_and_sweep()
        with mock.patch.dict(sys.modules, self.modules):
            self.module.surveyBuildTarget(self.run_id, self.sweep_id)
            path = Path(self.temp.name) / 'atten_survey' / self.run_id / 'target_comb.npz'
            with np.load(path) as saved:
                old = {key: saved[key] for key in saved.files if key != 'amplitude_scale'}
            np.savez(path, **old)
            result = self.module.surveyActivateTarget(self.run_id)['data']
        self.assertIsNone(result['amplitude_scale'])
        self.assertIsNone(result['amplitude_reduction_db'])

    def test_target_build_rejects_lost_or_duplicate_tones(self):
        for idx, frequencies in enumerate((np.array([100.0]), np.array([100.0, 100.0]))):
            run_id = f'{idx + 1:032x}'
            self.module.surveyPrepareVna(700, run_id)
            self.tones_gen2._writeTargComb.side_effect = None
            self.tones_gen2._writeTargComb.return_value = (frequencies, [], [])
            with mock.patch.dict(sys.modules, self.modules):
                self.module.surveyVnaSweep(run_id, self.sweep_id)
                with self.subTest(frequencies=frequencies), self.assertRaisesRegex(
                        RuntimeError, 'lost or duplicated'):
                    self.module.surveyBuildTarget(run_id, self.sweep_id)

    def test_broadband_sweep_resets_fine_lo_on_failure(self):
        self.module.surveyPrepareVna(700, self.run_id)
        self.sweeps._sweep.side_effect = RuntimeError('sweep failed')
        with mock.patch.dict(sys.modules, self.modules):
            with self.assertRaisesRegex(RuntimeError, 'sweep failed'):
                self.module.surveyVnaSweep(self.run_id, self.sweep_id)
        self.base.setFineNCLO.assert_called_once_with(0)

    def test_explicit_sweep_selected_even_after_newer_sweep(self):
        self.prepare_and_sweep()
        self.sweeps._sweep.return_value = (np.array([400., 500., 600.]),
                                           np.array([4j, 5j, 6j]))
        with mock.patch.dict(sys.modules, self.modules):
            self.module.surveyVnaSweep(self.run_id, 'c' * 32)
            target = self.module.surveyBuildTarget(self.run_id, self.sweep_id)
            self.module.surveyTargetSweep(self.run_id)
        self.assertEqual(target['data']['resonator_frequencies_hz'], [100., 200.])
        self.assertEqual(target['data']['sweep_id'], self.sweep_id)
        self.assertEqual(target['data']['amplitude_reduction_db'], 0)
        np.testing.assert_array_equal(self.tones_gen2._writeTargComb.call_args.args[2],
                                      np.ones(2))
        self.assertEqual(self.sweeps._sweep.call_args.args[1], 700)
        np.testing.assert_array_equal(self.sweeps._sweep.call_args.args[2],
                                      np.array([100., 200.]) - 700e6)
        self.modules['alcove_commands.board_io'].load.assert_not_called()

    def test_real_broadband_frequency_axis_uses_saved_comb_and_center(self):
        requested = np.arange(-512e6, 512e6, 1e6)
        self.tones.writeNewVnaComb.return_value = [{'data': requested}]
        self.module.surveyPrepareVna(700, self.run_id)
        spec = importlib.util.spec_from_file_location(
            'alcove_commands.sweeps_gen2', ROOT / 'src/alcove_commands/sweeps_gen2.py')
        actual_sweeps = importlib.util.module_from_spec(spec)
        self.modules['alcove_commands.sweeps_gen2'] = actual_sweeps
        samples = np.zeros(8192)
        self.base.getSnapData = mock.Mock(return_value=(samples, samples))
        with mock.patch.dict(sys.modules, self.modules):
            spec.loader.exec_module(actual_sweeps)
            with mock.patch.object(actual_sweeps.time, 'sleep'):
                result = self.module.surveyVnaSweep(self.run_id, self.sweep_id)
        f = np.real(result['data'][0])
        self.assertEqual(f.size, 1024 * 1000)
        self.assertEqual((f[0], f[-1]), (187500000, 1211499000))
        self.assertTrue(np.all(np.diff(f) == 1000))
        self.modules['alcove_commands.board_io'].load.assert_not_called()

    def test_missing_or_wrong_run_fails_without_fallback(self):
        self.prepare_and_sweep()
        with self.assertRaisesRegex(RuntimeError, 'active broadband comb'):
            self.module.surveyVnaSweep('d' * 32, self.sweep_id)
        with self.assertRaises(FileNotFoundError):
            self.module.surveyBuildTarget(self.run_id, 'd' * 32)

    def test_reactivate_target_after_process_state_is_lost(self):
        self.prepare_and_sweep()
        with mock.patch.dict(sys.modules, self.modules):
            self.module.surveyBuildTarget(self.run_id, self.sweep_id)
            self.module._active = None
            result = self.module.surveyActivateTarget(self.run_id)
            self.module.surveyTargetSweep(self.run_id)
        self.assertEqual(result['data']['run_id'], self.run_id)
        self.assertEqual(self.base.setNCLO.call_count, 2)

    def test_reactivate_refuses_changed_scale_factors(self):
        self.prepare_and_sweep()
        with mock.patch.dict(sys.modules, self.modules):
            self.module.surveyBuildTarget(self.run_id, self.sweep_id)
            self.modules['config'].board.scale_factors[4] = [7, 1.0, 3]
            with self.assertRaisesRegex(RuntimeError, 'scale factors differ'):
                self.module.surveyActivateTarget(self.run_id)
        self.assertEqual(self.base.setNCLO.call_count, 1)


if __name__ == '__main__':
    unittest.main()
