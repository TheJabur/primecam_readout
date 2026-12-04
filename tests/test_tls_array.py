import importlib.util
import pickle
import socket
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

import numpy as np


ROOT = Path(__file__).resolve().parents[1]


def load_module(path, name):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_tls_module():
    modules = {name: types.ModuleType(name) for name in (
        'queen', 'alcove', 'alcove_commands', 'alcove_commands.alcove_base',
        'queen_commands', 'queen_commands.control_io', 'timestream',
        'bluefors_controller')}
    modules['alcove_commands'].__path__ = []
    modules['queen_commands'].__path__ = []
    modules['timestream'].TimeStream = object
    modules['timestream'].parsePtpTimestamp = lambda value: value
    modules['bluefors_controller'].BlueFTController = object
    with mock.patch.dict(sys.modules, modules):
        return load_module('src/queen_commands/test_functions.py', 'tls_under_test')


class TlsArrayTest(unittest.TestCase):
    def setUp(self):
        self.module = load_tls_module()
        self.commands = {
            'timestreamConfig': 63, 'timestreamOn': 70, 'performFullVnaSweep': 41,
            'targetSweep': 42, 'findTargResonators': 51,
            'writeTargCombFromTargSweep': 33,
            'createCustomCombFilesFromCurrentComb': 35, 'modifyCustomCombAmps': 36,
            'writeCombFromCustomList': 34,
        }
        self.module.alcove.comNumFromStr = self.commands.__getitem__
        self.calls = []
        self.events = []
        self.no_resonators = False
        self.no_target_resonators = False

        def command(number, bid, drid, **kwargs):
            self.calls.append((number, bid, drid, kwargs.get('args')))
            self.events.append(number)
            if number == 63:
                data = {'bid': 3, 'drid': 2, 'destination_ip': '192.0.2.10',
                        'source_ip': '192.0.2.12', 'port': 4096,
                        'sample_rate': 0.1}
            elif number == 41:
                wrapped = {'wrapped': True, 'bid': bid, 'drid': drid,
                           'data': np.array([100.0])}
                data = [wrapped, wrapped, wrapped, wrapped, wrapped]
                if self.no_resonators:
                    data = data[:2]
            elif number in (42, 51):
                data = {'wrapped': True, 'bid': bid, 'drid': drid,
                        'data': np.array([] if number == 51 and self.no_target_resonators
                                         else [100.0])}
            elif number in (33, 34):
                wrapped = {'wrapped': True, 'bid': bid, 'drid': drid,
                           'data': np.array([100.0])}
                data = [wrapped, wrapped, wrapped]
            else:
                data = f'Command {number} executed.'
            return 1, [{'data': pickle.dumps(data)}]

        self.module.queen.alcoveCommand = mock.Mock(side_effect=command)
        self.controller = mock.Mock()
        self.controller.toggle_mxc_heater.return_value = True
        self.controller.set_mxc_heater_setpoint.return_value = True
        self.module._setupBlueforsController = mock.Mock(return_value=self.controller)
        self.module._waitForBlueforsTemperatureStable = mock.Mock(return_value=True)
        self.module._progressBar = mock.Mock()
        self.module.io.saveToTmp = mock.Mock()
        self.streams = []

        def stream(**kwargs):
            instance = mock.Mock()
            instance.endpoint = kwargs
            self.streams.append(instance)
            return instance

        self.module.TimeStream = mock.Mock(side_effect=stream)
        def capture(*args):
            self.events.append('capture')
            return (None, *([np.array([1])] * 7))
        self.module._captureTimestream = mock.Mock(side_effect=capture)

    def test_selected_drone_and_fresh_comb_each_power_step(self):
        self.module.tls_array_test(bid='3', drid='2')
        self.assertTrue(all(call[1:3] == (3, 2) for call in self.calls))
        self.assertEqual(len(self.streams), 41)
        self.assertTrue(all(stream.endpoint == {'host': '192.0.2.10', 'port': 4096}
                            for stream in self.streams))
        self.assertTrue(all(stream.sock.close.called for stream in self.streams))
        self.assertEqual(self.module._captureTimestream.call_count, 40)
        self.assertEqual(self.events, [63, 70] +
                         [41, 42, 51, 33, 35, 36, 34, 'capture'] * 40 + [70])
        for call in self.module._captureTimestream.call_args_list:
            self.assertEqual(call.args[0], 6)
            self.assertEqual(call.args[2], '192.0.2.12')
        self.assertEqual([call[3] for call in self.calls if call[0] == 35], ['fap'] * 40)
        factors = [call[3] for call in self.calls if call[0] == 36]
        np.testing.assert_allclose(factors, [10 ** (p / 20) for p in (-10, -8, -5, -2, 0)] * 8)
        self.assertTrue(all('tls_3_2_' in call.kwargs['filename']
                            for call in self.module.io.saveToTmp.call_args_list))
        self.assertEqual(self.calls[-1], (70, 3, 2, 0))
        self.controller.toggle_mxc_heater.assert_called_with('off')

    def test_missing_target_comb_stops_and_cleans_up(self):
        self.no_resonators = True
        with self.assertRaisesRegex(RuntimeError, 'did not produce a target comb'):
            self.module.tls_array_test(3, 2)
        self.module._captureTimestream.assert_not_called()
        self.assertEqual(self.calls[-1], (70, 3, 2, 0))
        self.controller.toggle_mxc_heater.assert_called_with('off')

    def test_empty_target_resonances_stop_before_capture(self):
        self.no_target_resonators = True
        with self.assertRaisesRegex(RuntimeError, 'Target sweep found no resonators'):
            self.module.tls_array_test(3, 2)
        self.module._captureTimestream.assert_not_called()
        self.assertNotIn(33, self.events)
        self.assertEqual(self.calls[-1], (70, 3, 2, 0))
        self.controller.toggle_mxc_heater.assert_called_with('off')

    def test_invalid_or_missing_drone_rejected_before_hardware(self):
        for ids in ((None, None), (3, 5), (0, 1)):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                self.module.tls_array_test(*ids)
        self.module.queen.alcoveCommand.assert_not_called()

    def test_wrong_drone_configuration_is_rejected(self):
        response = {'bid': 1, 'drid': 1}
        self.module.queen.alcoveCommand.return_value = (1, [{'data': pickle.dumps(response)}])
        self.module.queen.alcoveCommand.side_effect = None
        with self.assertRaisesRegex(RuntimeError, 'Invalid timestream configuration'):
            self.module.tls_array_test(3, 2)
        self.module._setupBlueforsController.assert_not_called()
        self.module.TimeStream.assert_not_called()

    def test_failed_drone_command_stops_and_cleans_up(self):
        original = self.module.queen.alcoveCommand.side_effect

        def command(number, bid, drid, **kwargs):
            if number == 41:
                return 0, []
            return original(number, bid, drid, **kwargs)

        self.module.queen.alcoveCommand.side_effect = command
        with self.assertRaisesRegex(RuntimeError, 'performFullVnaSweep'):
            self.module.tls_array_test(3, 2)
        self.module._captureTimestream.assert_not_called()
        self.assertEqual(self.calls[-1], (70, 3, 2, 0))
        self.controller.toggle_mxc_heater.assert_called_with('off')


class TimeStreamSourceTest(unittest.TestCase):
    def test_capture_filters_source_and_restores_timeout(self):
        module = load_module('src/timestream.py', 'timestream_under_test')
        fake_socket = mock.Mock()
        fake_socket.gettimeout.return_value = 5.0
        fake_socket.recvfrom.side_effect = [
            (b'a', ('192.0.2.1', 4096)),
            (b'b', ('192.0.2.2', 4096)),
            (b'c', ('192.0.2.2', 4096)),
        ]
        stream = module.TimeStream.__new__(module.TimeStream)
        stream.sock = fake_socket
        stream.capturePackets(2, source_ip='192.0.2.2')
        self.assertEqual(stream.addresses.tolist(), ['192.0.2.2', '192.0.2.2'])
        self.assertEqual(stream.packets[:, 0].tolist(), [ord('b'), ord('c')])
        fake_socket.settimeout.assert_called_with(5.0)

    def test_wrong_source_cannot_extend_timeout(self):
        module = load_module('src/timestream.py', 'timestream_timeout_test')
        fake_socket = mock.Mock()
        fake_socket.gettimeout.return_value = 1.0
        fake_socket.recvfrom.return_value = (b'a', ('192.0.2.1', 4096))
        stream = module.TimeStream.__new__(module.TimeStream)
        stream.sock = fake_socket
        with mock.patch.object(module.time, 'monotonic', side_effect=[0, 0.5, 1.1]):
            with self.assertRaises(socket.timeout):
                stream.capturePackets(1, source_ip='192.0.2.2')
        fake_socket.settimeout.assert_called_with(1.0)


class TimestreamConfigTest(unittest.TestCase):
    def test_selected_drone_network_settings_and_gen2_rate(self):
        modules = {name: types.ModuleType(name) for name in (
            'alcove_commands', 'alcove_commands.board_utilities',
            'alcove_commands.board_io', 'ip_addr', 'config')}
        modules['alcove_commands'].__path__ = []
        modules['config'].queen = None
        modules['config'].board = types.SimpleNamespace(
            bid=3, drid=2, fs=1024e6, psb_channel_count=2048, acc_factor=512)
        modules['ip_addr'].tIP_destination = lambda: '192.0.2.10'
        modules['ip_addr'].tIP_origin = lambda drid: f'192.0.2.{10 + drid}'
        modules['ip_addr'].getDroneTimestreamPort = lambda: 4096
        with mock.patch.dict(sys.modules, modules):
            module = load_module('src/sys_info.py', 'sys_info_under_test')
        self.assertEqual(module.timestreamConfig(), {
            'bid': 3, 'drid': 2, 'destination_ip': '192.0.2.10',
            'source_ip': '192.0.2.12', 'port': 4096, 'sample_rate': 976.5625,
        })


if __name__ == '__main__':
    unittest.main()
