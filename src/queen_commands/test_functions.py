# ============================================================================ #
# queen_commands/test_functions.py
# Testing functions which run on the control computer.
# James Burgoyne jburgoyne@phas.ubc.ca 
# CCAT Prime 2025
# ============================================================================ #

import numpy as np
import json
import pickle
import tempfile
import time
import traceback
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4

import queen
import alcove
import alcove_commands.alcove_base as alcove_base
import queen_commands.control_io as io
from timestream import TimeStream, parsePtpTimestamp
from bluefors_controller import BlueFTController




# ============================================================================ #
# 1 INTERNAL
# ============================================================================ #
"""
     ==
    ===
 ======
     ==
     ==
     ==
     ==
     ==
 ==========
 ==========
 """


# ============================================================================ #
# _sendCom
def _sendCom(bid, drid, com_str, args_str=None):
    """
    """

    com_num = alcove.comNumFromStr(com_str)
    return queen.alcoveCommand(
        com_num, bid=bid, drid=drid, all_boards=False, args=args_str)


# ============================================================================ #
# _sendComAll
def _sendComAll(com_str, args_str=None):
    """
    """

    com_num = alcove.comNumFromStr(com_str)
    return queen.alcoveCommand(
        com_num, all_boards=True, args=args_str)


# ============================================================================ #
# attenuation survey helpers
def _surveyCommand(bid, drid, command, args=None, timeout=120):
    number = alcove.comNumFromStr(command)
    clients, responses = queen.alcoveCommand(
        number, bid=bid, drid=drid, args=args, timeout=timeout)
    if clients != 1 or len(responses) != 1:
        raise RuntimeError(
            f"{command}: expected one drone and one response, got "
            f"{clients} drones and {len(responses)} responses")
    return pickle.loads(responses[0]['data'])


def _surveyValues(values, name):
    if values is None:
        raise ValueError(f"{name} must be a colon-separated list of dB values")
    try:
        result = [float(value) for value in str(values).split(':')]
    except ValueError as exc:
        raise ValueError(f"Invalid {name}: {values}") from exc
    if (not result or any(not np.isfinite(value) or value < 0 or value > 31.75
                          or not np.isclose(value * 4, round(value * 4), rtol=0, atol=1e-8)
                          for value in result)):
        raise ValueError(f"{name} must contain values from 0 to 31.75 dB in 0.25 dB steps")
    if len(set(result)) != len(result):
        raise ValueError(f"{name} must not contain duplicates")
    return sorted(result, reverse=True)


def _surveyReadAtten(bid, drid, direction, timeout):
    value = _surveyCommand(bid, drid, 'getAtten', direction, timeout)
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not np.isfinite(value) or not 0 <= value <= 31.75):
        raise RuntimeError(f"Could not read {direction} attenuation: {value!r}")
    return float(value)


def _surveySetAtten(bid, drid, direction, value, timeout):
    response = _surveyCommand(
        bid, drid, 'setAtten2025', f'{direction} {value}', timeout)
    if response != 'Command 81 executed.':
        raise RuntimeError(f"Failed to set {direction} attenuation: {response!r}")
    actual = _surveyReadAtten(bid, drid, direction, timeout)
    if not np.isclose(actual, value, rtol=0, atol=1e-6):
        raise RuntimeError(f"{direction} readback {actual} dB differs from requested {value} dB")


def _surveyWrappedData(result, bid, drid, command):
    if isinstance(result, str) and result.startswith('An exception of type '):
        raise RuntimeError(f"{command} failed on drone {bid}.{drid}: {result}")
    if (not isinstance(result, dict) or result.get('wrapped') is not True
            or str(result.get('bid')) != str(bid) or str(result.get('drid')) != str(drid)
            or 'data' not in result):
        raise RuntimeError(f"{command}: invalid or wrong-drone response: {result!r}")
    return result['data']


def _surveySave(path, report):
    with path.open('w') as handle:
        json.dump(report, handle, indent=2, allow_nan=False)


def _surveyId(value):
    try:
        parsed = UUID(str(value))
    except ValueError as exc:
        raise ValueError("Invalid target_run_id") from exc
    if parsed.hex != value:
        raise ValueError("target_run_id must be a lowercase UUID hex string")
    return value


def _surveySweep(bid, drid, command, timeout, directory, filename, run_id, sweep_id=None):
    args = run_id if sweep_id is None else f'{run_id} {sweep_id}'
    result = _surveyCommand(bid, drid, command, args, timeout)
    if (not isinstance(result, dict) or result.get('survey_run_id') != run_id
            or (sweep_id is not None and result.get('survey_sweep_id') != sweep_id)):
        raise RuntimeError(f"{command}: wrong survey or sweep identifier")
    sweep = np.asarray(_surveyWrappedData(result, bid, drid, command))
    if (sweep.ndim != 2 or sweep.shape[0] != 2 or sweep.shape[1] == 0
            or not np.isfinite(sweep).all() or np.any(np.imag(sweep[0]) != 0)):
        raise RuntimeError(f"{command}: invalid sweep data")
    np.savez_compressed(directory / filename, frequency_hz=np.real(sweep[0]),
                        s21=sweep[1])


def _surveyGrid(bid, drid, drives, senses, full_scale, peak_limit, snapshots,
                settle, timeout, directory, report_path, report, stage):
    measurements = report['broadband_measurements' if stage == 'broadband' else 'measurements']
    recommendations = report['broadband_recommendations' if stage == 'broadband'
                             else 'recommendations']
    for drive in drives:
        _surveySetAtten(bid, drid, 'sense', senses[0], timeout)
        _surveySetAtten(bid, drid, 'drive', drive, timeout)
        drive_measurements = []
        for sense in senses:
            _surveySetAtten(bid, drid, 'sense', sense, timeout)
            time.sleep(settle)
            samples = []
            for _ in range(snapshots):
                data = _surveyWrappedData(
                    _surveyCommand(bid, drid, 'getSnapData', '0', timeout),
                    bid, drid, 'getSnapData')
                if not isinstance(data, (tuple, list)) or len(data) != 2:
                    raise RuntimeError("getSnapData: expected I and Q arrays")
                i, q = (np.asarray(component, dtype=float) for component in data)
                if (i.ndim != 1 or q.ndim != 1 or i.size == 0 or i.shape != q.shape
                        or not np.isfinite(i).all() or not np.isfinite(q).all()):
                    raise RuntimeError("getSnapData: invalid ADC samples")
                samples.append((i, q))
            try:
                i = np.stack([sample[0] for sample in samples])
                q = np.stack([sample[1] for sample in samples])
            except ValueError as exc:
                raise RuntimeError("ADC snapshot lengths differ") from exc
            peak = float(max(np.max(np.abs(i)), np.max(np.abs(q))))
            rms = float(np.sqrt(np.mean(i * i + q * q)))
            stem = f'{stage}_drive_{drive:g}_sense_{sense:g}'
            snapshot_file = f'{stem}_adc.npz'
            np.savez_compressed(directory / snapshot_file, I=i, Q=q)
            measurement = {
                'drive_db': drive, 'sense_db': sense, 'adc_peak': peak,
                'measured_utc': datetime.now(timezone.utc).isoformat(),
                'adc_complex_rms': rms, 'peak_fraction': peak / full_scale,
                'within_peak_limit': peak < peak_limit * full_scale,
                'adc_file': snapshot_file, 'sweep_file': None,
            }
            measurements.append(measurement)
            drive_measurements.append(measurement)
            _surveySave(report_path, report)
            print(f"{stage} drive={drive:g} sense={sense:g}: peak={peak:g}, RMS={rms:g}, "
                  f"within limit={measurement['within_peak_limit']}")
            if not measurement['within_peak_limit']:
                print("Skipping sweep at this setting: measured ADC peak exceeds limit.")
                continue
            if stage == 'target':
                sweep_file = f'{stem}_sweep.npz'
                _surveySweep(bid, drid, 'surveyTargetSweep', timeout, directory,
                             sweep_file, report['survey_run_id'])
                measurement['sweep_file'] = sweep_file
                _surveySave(report_path, report)

        eligible = [m for m in drive_measurements
                    if m['within_peak_limit'] and m['adc_complex_rms'] > 0
                    and (stage == 'broadband' or m['sweep_file'] is not None)]
        if not eligible:
            print(f"No {stage} ADC headroom candidate at drive={drive:g} dB.")
            if stage == 'broadband' and drive == report['bootstrap_drive_db']:
                raise RuntimeError("No broadband headroom candidate at bootstrap drive")
            continue
        best = max(eligible, key=lambda m: m['adc_complex_rms'])
        if stage == 'broadband':
            _surveySetAtten(bid, drid, 'sense', best['sense_db'], timeout)
            time.sleep(settle)
            sweep_file = f'broadband_drive_{drive:g}_sense_{best["sense_db"]:g}_sweep.npz'
            sweep_id = uuid4().hex
            _surveySweep(bid, drid, 'surveyVnaSweep', timeout, directory, sweep_file,
                         report['survey_run_id'], sweep_id)
            best['sweep_file'] = sweep_file
            best['survey_sweep_id'] = sweep_id
            if drive == report['bootstrap_drive_db']:
                report['bootstrap_sweep_id'] = sweep_id
        recommendations.append({
            'drive_db': drive, 'sense_db': best['sense_db'],
            'adc_complex_rms': best['adc_complex_rms'],
        })
        _surveySave(report_path, report)
        print(f"{stage} ADC headroom candidate at drive={drive:g}: "
              f"sense={best['sense_db']:g} dB")


# ============================================================================ #
# attenuationSurvey
def attenuationSurvey(bid=None, drid=None, drive_values=None, sense_values=None,
                      adc_full_scale=None, peak_limit=0.8, snapshots=5,
                      settle=0.25, timeout=120, mode='target',
                      f_center_mhz=None, bootstrap_drive=None, target_run_id=None):
    """Survey attenuation settings and restore the original settings.

    Values are colon-separated dB lists. The assumed ADC full-scale code is
    32767; peak_limit is the allowed fraction of that code.
    Target mode reloads the comb from an explicit previous target_run_id.
    Bootstrap mode creates one using the broadband sweep at bootstrap_drive.
    """
    if bid is None or drid is None:
        raise ValueError("A single board and drone ID are required")
    bid, drid = int(bid), int(drid)
    if bid < 1 or drid not in (1, 2, 3, 4):
        raise ValueError("Expected a positive board ID and drone ID 1-4")
    drives = _surveyValues(drive_values, 'drive_values')
    senses = _surveyValues(sense_values, 'sense_values')
    if mode not in ('target', 'bootstrap'):
        raise ValueError("mode must be target or bootstrap")
    if mode == 'bootstrap':
        if target_run_id is not None:
            raise ValueError("target_run_id is only valid in target mode")
        if f_center_mhz is None or bootstrap_drive is None:
            raise ValueError("bootstrap requires f_center_mhz and bootstrap_drive")
        center = float(f_center_mhz)
        if not np.isfinite(center) or center <= 0 or not center.is_integer():
            raise ValueError("f_center_mhz must be a positive whole number of MHz")
        chosen = _surveyValues(bootstrap_drive, 'bootstrap_drive')
        if len(chosen) != 1 or chosen[0] not in drives:
            raise ValueError("bootstrap_drive must be one of drive_values")
        bootstrap_drive = chosen[0]
        run_id = uuid4().hex
    else:
        if target_run_id is None:
            raise ValueError("target mode requires an explicit target_run_id")
        run_id = _surveyId(target_run_id)
    full_scale = 32767.0
    if adc_full_scale is not None and float(adc_full_scale) != full_scale:
        raise ValueError("adc_full_scale is fixed at 32767")
    peak_limit = float(peak_limit)
    snapshots, settle, timeout = int(snapshots), float(settle), float(timeout)
    if not np.isfinite(peak_limit) or not 0 < peak_limit < 1:
        raise ValueError("peak_limit must be strictly between 0 and 1")
    if (snapshots < 1 or not np.isfinite(settle) or settle < 0
            or not np.isfinite(timeout) or timeout <= 0):
        raise ValueError("snapshots must be positive, settle non-negative, and timeout positive")

    original = {
        direction: _surveyReadAtten(bid, drid, direction, timeout)
        for direction in ('drive', 'sense')
    }
    Path('tmp').mkdir(exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix=f'atten_survey_{bid}_{drid}_', dir='tmp'))
    report_path = directory / 'report.json'
    report = {
        'board': bid, 'drone': drid, 'original': original,
        'started_utc': datetime.now(timezone.utc).isoformat(),
        'drive_values_db': drives, 'sense_values_db': senses,
        'adc_full_scale': full_scale, 'peak_limit': peak_limit,
        'snapshots_per_setting': snapshots, 'settle_seconds': settle,
        'mode': mode, 'survey_run_id': run_id, 'status': 'running',
        'measurements': [], 'recommendations': [],
    }
    if mode == 'bootstrap':
        report.update({
            'f_center_mhz': center, 'bootstrap_drive_db': bootstrap_drive,
            'broadband_measurements': [], 'broadband_recommendations': [],
            'hardware_state': 'original',
        })
    _surveySave(report_path, report)
    print(f"Attenuation survey results: {directory}")
    error = None
    try:
        if mode == 'bootstrap':
            _surveySetAtten(bid, drid, 'sense', senses[0], timeout)
            _surveySetAtten(bid, drid, 'drive', drives[0], timeout)
            report['hardware_state'] = 'broadband_prepare_started'
            _surveySave(report_path, report)
            prepared = _surveyWrappedData(
                _surveyCommand(bid, drid, 'surveyPrepareVna', f'{center} {run_id}', timeout),
                bid, drid, 'surveyPrepareVna')
            if (not isinstance(prepared, dict) or prepared.get('tone_count') != 1024
                    or prepared.get('run_id') != run_id
                    or prepared.get('f_center_mhz') != center):
                raise RuntimeError("surveyPrepareVna: invalid comb metadata")
            report['broadband_comb'] = prepared
            report['hardware_state'] = 'broadband_comb'
            _surveySave(report_path, report)
            vna_drives = [d for d in drives if d != bootstrap_drive] + [bootstrap_drive]
            _surveyGrid(bid, drid, vna_drives, senses, full_scale, peak_limit,
                        snapshots, settle, timeout, directory, report_path, report,
                        'broadband')
            report['hardware_state'] = 'target_build_started'
            _surveySave(report_path, report)
            sweep_id = report['bootstrap_sweep_id']
            target = _surveyWrappedData(
                _surveyCommand(bid, drid, 'surveyBuildTarget', f'{run_id} {sweep_id}', timeout),
                bid, drid, 'surveyBuildTarget')
            if (not isinstance(target, dict) or target.get('target_tone_count', 0) < 1
                    or not target.get('resonator_frequencies_hz')
                    or target.get('run_id') != run_id or target.get('sweep_id') != sweep_id):
                raise RuntimeError("surveyBuildTarget: invalid target metadata")
            selected = next(m for m in report['broadband_measurements']
                            if m.get('survey_sweep_id') == sweep_id)
            with np.load(directory / selected['sweep_file'], allow_pickle=False) as data:
                frequency = data['frequency_hz']
            resonances = np.asarray(target['resonator_frequencies_hz'], dtype=float)
            if (frequency.ndim != 1 or np.any(np.diff(frequency) <= 0)
                    or resonances.ndim != 1
                    or resonances.size != target['target_tone_count']
                    or np.unique(resonances).size != resonances.size
                    or not np.isfinite(resonances).all()):
                raise RuntimeError("Selected sweep or resonance frequencies are invalid")
            indices = np.searchsorted(frequency, resonances)
            if (np.any(indices >= frequency.size)
                    or not np.array_equal(frequency[indices], resonances)):
                raise RuntimeError("Target frequencies are not from the selected VNA sweep")
            report['target_comb'] = target
            report['hardware_state'] = 'target_comb'
            _surveySave(report_path, report)
        else:
            _surveySetAtten(bid, drid, 'sense', senses[0], timeout)
            _surveySetAtten(bid, drid, 'drive', drives[0], timeout)
            report['hardware_state'] = 'target_activation_started'
            _surveySave(report_path, report)
            target = _surveyWrappedData(
                _surveyCommand(bid, drid, 'surveyActivateTarget', run_id, timeout),
                bid, drid, 'surveyActivateTarget')
            if (not isinstance(target, dict) or target.get('run_id') != run_id
                    or target.get('target_tone_count', 0) < 1):
                raise RuntimeError("surveyActivateTarget: invalid target metadata")
            report['target_comb'] = target
            report['hardware_state'] = 'target_comb'
            _surveySave(report_path, report)
        if target.get('amplitude_reduction_db') is not None:
            print(f"Target comb digital amplitude reduction: "
                  f"{target['amplitude_reduction_db']:g} dB")
        _surveyGrid(bid, drid, drives, senses, full_scale, peak_limit, snapshots,
                    settle, timeout, directory, report_path, report, 'target')
        report['status'] = 'completed'
    except BaseException as exc:
        error = exc
        report['status'] = 'failed'
        report['error'] = f'{type(exc).__name__}: {exc}'
        raise
    finally:
        restore_errors = []
        for direction in ('sense', 'drive'):
            try:
                _surveySetAtten(bid, drid, direction, original[direction], timeout)
            except Exception as exc:
                restore_errors.append(f'{direction}: {exc}')
        report['restore_errors'] = restore_errors
        report['finished_utc'] = datetime.now(timezone.utc).isoformat()
        if restore_errors:
            report['status'] = 'restore_failed'
        _surveySave(report_path, report)
        if restore_errors:
            message = ("Could not verify restoration; inspect hardware settings: "
                       + '; '.join(restore_errors))
            if error is not None:
                print(f"ERROR: {message}")
            else:
                raise RuntimeError(message)
    print(f"Survey complete. Original attenuations restored; results: {report_path}")
    return str(report_path)


# ============================================================================ #
# _captureTimestream
def _captureTimestream(N_packets, timestream=None, source_ip=None):
    """
    fs = 512e6/(1024*1024) # 488.28125 Hz
    e.g. N_packets=1000 is 2.048 s timestream
    """

    if not timestream:
        ip = "192.168.3.40" # TODO: get from cfg
        port = 4096

        timestream = TimeStream(host=ip, port=port)

    # print(timestream)

    # capture an N packets timestream
    if source_ip is None:
        timestream.capturePackets(N_packets)
    else:
        timestream.capturePackets(N_packets, source_ip=source_ip)

    # get the sender IPs
    packet_ips = timestream.packetsIP()

    # slice out II and QQ tods (1024 channel I and Q arrays)    
    II, QQ = timestream.packetsIIQQ()

    # slice out packet info and convert from bytes
    packet_infos = np.array([
        int.from_bytes(p, byteorder='big')
        for p in timestream.packetsHH('packet info')]) 
    
    # slice out channel count and convert from bytes
    channel_counts = np.array([
        int.from_bytes(p, byteorder='big')
        for p in timestream.packetsHH('channel count')]) 

    # slice out packet count tod and convert from bytes
    packet_counts = np.array([
        int.from_bytes(p, byteorder='big')
        for p in timestream.packetsHH('packet count')])    
    
    # slice out ptp timestamps tod
    ptp_timestamps = np.array([
        # parsePtpTimestamp(p)
        parsePtpTimestamp(p)
        for p in timestream.packetsHH('ptp timestamp')
    ])

    return timestream, II, QQ, packet_counts, ptp_timestamps, packet_infos, channel_counts, packet_ips


# ============================================================================ #
# _progressBar
def _progressBar(i, N, msg="", S=10):
    """Progress bar.
    """

    s = int((i/N)*S) 
    bar = f"[{'▮'*s}{'_'*(S-s)}]"
    end = '\r' if i<N else '\n'
    print(f"{msg} {bar} ({i}/{N})", end=end)


# ============================================================================ #
# _setupBlueforsController
def _setupBlueforsController():

    # avoid warnings if no https connection can be established
    import requests
    from requests.packages.urllib3.exceptions import InsecureRequestWarning
    requests.packages.urllib3.disable_warnings(InsecureRequestWarning)

    controller = BlueFTController(
        # ip   = '192.168.62.210', 
        ip   = '192.168.0.186', 
        port = 49098, 
        key  = '868c978c-9375-4e74-ae98-512725fe5934', 
        mixing_chamber_channel_id = 6,
        mixing_chamber_heater_id = 4
        )

    # active_channels = [1, 2, 5, 6]

    return controller

# Base – 300 mK:
# In this temperature region, the DR can be operated normally. Simply set the desired value to the PID controller and let it do the job. The PID parameters: P=0.001, I=50, D=0.
# Just in case, set the maximum allowed heater value to 1 mW.

# 300 – 800 mK:
# Still heating should be switched off, parameter P = 0.01, and I = 250 to make it faster to reach the desired temperature. The maximum allowed heater value can be set to 100 mW.

# 800 mK – 4 K:
# The turbo pump should be switched off. At some point above 1 K, the pressure p4 will increase above 1 bar, and the overpressure protection valve BPV3 will allow the mixture back into the tanks. When this happens, valve V13 can be opened to set the system in safe circulation mode. Since the main source of cooling power is changing from mixing 3He to 4He to evaporating the mixture, it will take a longer time for the system to reach the setpoint temperature. The maximum allowed heater value can be set to 1 W.


# ============================================================================ #
# _waitForBlueforsTemperatureStable
def _waitForBlueforsTemperatureStable(
    controller,
    setpoint,                    # K not mK!
    sample_period=60.0,          # seconds
    window_size=5,               # number of samples
    tol_mean=0.002,              # K
    tol_slope=1e-4,              # K / minute
    tol_std=0.001,               # K
    timeout=None                 # seconds, or None
):
    """
    Blocks until temperature is stable according to slope + variance criteria.
    """

    temps = deque(maxlen=window_size)
    times = deque(maxlen=window_size)
    t_start = time.time()
    while True:

        # print(f"temps={temps}")
        # print(f"times={times}")

        temps.append(controller.get_mxc_temperature())
        times.append(time.time())

        if len(temps) == window_size: # wait for enough samples
            T_arr = np.array(temps)
            t_arr = np.array(times)

            # Mean & std
            T_mean = T_arr.mean()
            T_std = T_arr.std()

            # Linear slope (K / minute)
            t_min = (t_arr - t_arr[0]) / 60.0
            slope, _ = np.polyfit(t_min, T_arr, 1)

            # print(T_mean - setpoint, T_std, slope)

            if (abs(T_mean - setpoint) < tol_mean and
                abs(slope) < tol_slope and
                T_std < tol_std):
                return True

        if (timeout is not None and
            (times[-1] - t_start) > timeout):
            return False

        time.sleep(sample_period)




# ============================================================================ #
# 2 TESTS
# ============================================================================ #
"""
===========
===========
         ==
         ==
===========
===========
==
==
===========
===========
"""


# _sendCom()
# _sendComAll()

# _sendComAll("setNCLO", nclo)
# _sendComAll("startChains")

# _sendComAll("writeNewVnaComb")
# _sendComAll("vnaSweep")
# _sendComAll("findVnaResonators")

# _sendComAll("writeTargCombFromVnaSweep")
# _sendComAll("targetSweep")
# _sendComAll("findTargResonators")
# _sendComAll("writeTargCombFromTargSweep")

# _sendComAll("timestreamOn", 1)

# _sendComAll("modifyCustomCombAmps",factor)
# _sendComAll("writeCombFromCustomList")
# _sendComAll("createCustomCombFilesFromCurrentComb")

# _sendComAll("findCalTones")


# ============================================================================ #
# tls_array_test
def tls_array_test(bid=None, drid=None):
    """
    TLS test array test.

    Quantify how long this will take.
    Max current through heater?
    Attenuate enough that final tone power doesn't exceed DAC max.
    Confirm attenuation with VNA first.

    At 488 Hz, a 60 s timestream is ~240 MB of UDP payload per drone.
    """

    if bid is None or drid is None:
        raise ValueError("A single board and drone ID are required")
    bid, drid = int(bid), int(drid)
    if bid < 1 or drid not in (1, 2, 3, 4):
        raise ValueError("Expected a positive board ID and drone ID 1-4")

    print(f"TLS test starting for drone {bid}.{drid}.")
    
    t_start = time.time()

    def sendCom(com_str, args_str=None):
        result = _surveyCommand(bid, drid, com_str, args_str)
        if isinstance(result, str) and (
                result.startswith('An exception of type ')
                or result.startswith('Command execution error:')
                or result.startswith('invalid key:')):
            raise RuntimeError(f"{com_str} failed on drone {bid}.{drid}: {result}")
        if com_str in ("timestreamOn", "createCustomCombFilesFromCurrentComb",
                       "modifyCustomCombAmps"):
            expected = f"Command {alcove.comNumFromStr(com_str)} executed."
            if result != expected:
                raise RuntimeError(f"{com_str}: unexpected response: {result!r}")
        return result

    stream_config = sendCom("timestreamConfig")
    if (not isinstance(stream_config, dict)
            or str(stream_config.get('bid')) != str(bid)
            or str(stream_config.get('drid')) != str(drid)):
        raise RuntimeError(f"Invalid timestream configuration for drone {bid}.{drid}")
    host = stream_config['destination_ip']
    source_ip = stream_config['source_ip']
    port = int(stream_config['port'])
    fs = float(stream_config['sample_rate'])
    if not host or not source_ip or not 1 <= port <= 65535 or not np.isfinite(fs) or fs <= 0:
        raise ValueError("Invalid timestream endpoint or sample rate")
    probe = TimeStream(host=host, port=port)
    probe.sock.close()
    
    # test params
    # steps_temp = [50, 75, 100, 125, 150, 175, 200, 300, 400, 500] # mK
    steps_temp = [50, 75, 100, 125, 150, 175, 200, 300] # mK
    t_stabilize_max = 2*60*60 # max seconds trying to stabilize T before giving up
    steps_tone = [-10, -8, -5, -2, 0] # dB
    t_tod = 60 # s; tod length at each step
    
    # setup the bluefors controller
    controller = _setupBlueforsController()

    # number of steps
    N_steps_T = len(steps_temp) # temp steps
    N_steps_P = len(steps_tone) # tone power steps
    N_steps = N_steps_T*N_steps_P # total steps

    # number of packets to collect at each step
    N_packets_tod = int(t_tod*fs) 
    N_packets_total = N_packets_tod*N_steps

    i_T = i_P = 0
    msg = f"Running: (max {N_steps_T*t_stabilize_max} s; {N_packets_total} packets):"
    _progressBar(i_T*N_steps_P + i_P + 1, N_steps, msg)

    T_stablized = True

    try:
        # Startup the timestream. performFullVnaSweep sets the LO to 700 MHz.
        sendCom("timestreamOn", 1)

        if not controller.toggle_mxc_heater('on'):
            raise RuntimeError("Could not enable the mixing chamber heater.")

        for i_T,T in enumerate(steps_temp): # step in temperature
            
            # set step cryostat temperature
            if not controller.set_mxc_heater_setpoint(T):
                raise RuntimeError(
                    f"Could not set the mixing chamber heater setpoint to {T} mK.")
            T_stablized = _waitForBlueforsTemperatureStable(
                controller, T*1e-3, timeout=t_stabilize_max)
            if not T_stablized: 
                break # T didn't stabilise, end test

            for i_P,P in enumerate(steps_tone): # step in probe tone power
                
                # perform the current full VNA workflow
                vna_result = sendCom("performFullVnaSweep")
                if not isinstance(vna_result, list) or len(vna_result) < 5:
                    raise RuntimeError("VNA sweep did not produce a target comb")
                resonances = _surveyWrappedData(vna_result[1], bid, drid, "performFullVnaSweep")
                if np.asarray(resonances).size == 0:
                    raise RuntimeError("VNA sweep found no resonators")

                sweep = sendCom("targetSweep")
                _surveyWrappedData(sweep, bid, drid, "targetSweep")
                target_result = sendCom("findTargResonators")
                target_resonances = _surveyWrappedData(
                    target_result, bid, drid, "findTargResonators")
                if np.asarray(target_resonances).size == 0:
                    raise RuntimeError("Target sweep found no resonators")
                target_comb = sendCom("writeTargCombFromTargSweep")
                if not isinstance(target_comb, list) or len(target_comb) != 3:
                    raise RuntimeError("Target sweep did not produce a target comb")
                for item in target_comb:
                    _surveyWrappedData(item, bid, drid, "writeTargCombFromTargSweep")

                # The sweep workflow creates a fresh comb on every step.
                sendCom("createCustomCombFilesFromCurrentComb", 'fap')

                # change tone amplitudes for this step
                factor = 10**(P/20)
                sendCom("modifyCustomCombAmps", factor)

                # write custom comb
                comb = sendCom("writeCombFromCustomList")
                if not isinstance(comb, list) or len(comb) != 3:
                    raise RuntimeError("Custom comb write did not return comb data")
                for item in comb:
                    _surveyWrappedData(item, bid, drid, "writeCombFromCustomList")
                # comb should now be on resonances
                # with amplitudes adjusted for this step
                # adjust initial tone power tuning to test max

                # take timestreams
                timestream = TimeStream(host=host, port=port)
                try:
                    timestream.sock.settimeout(5.0)
                    packets = _captureTimestream(N_packets_tod, timestream, source_ip)
                finally:
                    timestream.sock.close()

                # save timestreams as separate files
                test_name = f"tls_{bid}_{drid}_{T}_{P}_"
                packets_tod, packets_I, packets_Q, packets_count, packets_ts, packets_info, packets_chans, packets_ip = packets
                io.saveToTmp(packets_ip, filename=f'{test_name}_ip_', use_timestamp=True)
                io.saveToTmp(packets_I, filename=f'{test_name}_I_', use_timestamp=True)
                io.saveToTmp(packets_Q, filename=f'{test_name}_Q_', use_timestamp=True)
                io.saveToTmp(packets_info, filename=f'{test_name}_info_', use_timestamp=True)
                io.saveToTmp(packets_count, filename=f'{test_name}_count_', use_timestamp=True)
                io.saveToTmp(packets_chans, filename=f'{test_name}_chans_', use_timestamp=True)
                io.saveToTmp(packets_ts, filename=f'{test_name}_ts_',  use_timestamp=True)
                
                _progressBar(i_T*N_steps_P + i_P + 1, N_steps, msg)

        if not T_stablized:
            print(f"Test ended prematurely: (T={T} didn't stabilise).")

        print(f"TLS test complete. Elapsed time: {time.time() - t_start:.6f} seconds")

    finally:
        try:
            sendCom("timestreamOn", 0)
        finally:
            if not controller.toggle_mxc_heater('off'):
                raise RuntimeError("Could not disable the mixing chamber heater.")


# ============================================================================ #
# loopbackCapture
def loopbackCapture():

    print("Running loopback capture...")

    packet_per_second = 488 # 512e6/2**20
    # packet_per_second = 976
    t_obs = 60 # s, ~1 GB @ 488 Hz
    # t_obs = 30 # s, ~1 GB @ 976 Hz
    # N_packets = 4*packet_per_second*t_obs
    N_packets = packet_per_second*t_obs
    # N_packets = 4096*4 # 4096 samples ~ 8.4 s
    # N_packets = 10

    # _sendCom(bid, drid, "setNCLO", 600) # set LO
    # _sendComAll("writeNewVnaComb") # gen. tone comb
    # _sendComAll("timestreamOn", 1) # start streaming

    # N_packets = 1

    start = time.time()

    print(f" Assumed packet rate = {packet_per_second} /s")
    print(f" Expected number of packets = {N_packets}")
    print(f" Obs. length = {t_obs} s")
    print(f" Start time = {start}")

    print(f" Attempting to capture packets...", end='')
    packets = _captureTimestream(N_packets)    # capture tods
    print(f"success!")
    print(f" Elapsed time: {time.time() - start:.6f} seconds")

    # _sendComAll("timestreamOn", 0) # stop streaming

    timestream, II, QQ, packet_counts, ptp_timestamps, packet_infos, channel_counts, packet_ips = packets

    fname = io.saveToTmp(packet_ips, filename=f'loopback_packet_ips_', 
                         use_timestamp=True)
    fname = io.saveToTmp(II, filename=f'loopback_II_', 
                         use_timestamp=True)
    fname = io.saveToTmp(QQ, filename=f'loopback_QQ_', 
                         use_timestamp=True)
    fname = io.saveToTmp(packet_infos, filename=f'loopback_packet_infos_',
                         use_timestamp=True)
    fname = io.saveToTmp(packet_counts, filename=f'loopback_packet_counts_', 
                         use_timestamp=True)
    fname = io.saveToTmp(channel_counts, filename=f'loopback_channel_counts_', 
                         use_timestamp=True)
    fname = io.saveToTmp(ptp_timestamps, filename=f'loopback_ptp_timestamps_',
                         use_timestamp=True)


# ============================================================================ #
# loopbackCaptureLong
def loopbackCaptureLong():
    """Capture some aspects of a longer timestream.
    Make sure NCLO is set and a waveform being generated on all chans.
    E.g. run setNCLO and writeNewVnaComb (for all drones) first.
    """

    t_obs = 60*30 # s; ~0.4 MB/s memory usage    
    t_obs_per_loop = 15 # s; ~100 MB/s memory usage
    # t_obs=1800, t_obs_per_loop=15 -> ~2 GB memory, ~25%

    # sample_rate = 488 # 512e6/2**20
    sample_rate = 976
    num_drones = 4
    packets_per_s = sample_rate*num_drones
    N_packets = packets_per_s*t_obs
    max_packets_per_loop = packets_per_s*t_obs_per_loop

    msg = f"Running long loopback capture ({t_obs} s; {N_packets} packets):"

    _sendComAll("writeNewVnaComb")

    _sendComAll("timestreamOn", 1)
    start = time.time()

    packet_counts  = []
    ptp_timestamps = []
    packet_ips     = []
    i_packet = 0
    timestream = None
    _progressBar(i_packet, N_packets, msg)
    while i_packet < N_packets:
        num_packets_this_loop = min(N_packets - i_packet, max_packets_per_loop)

        packets = _captureTimestream(num_packets_this_loop, timestream)
        timestream, _,_, cnts, tss, _,_, ips = packets
        packet_counts.extend(cnts)
        ptp_timestamps.extend(tss)
        packet_ips.extend(ips)

        i_packet += num_packets_this_loop

        _progressBar(i_packet, N_packets, msg)

    print(f"Elapsed time: {time.time() - start:.6f} seconds")
    _sendComAll("timestreamOn", 0)     # stop streaming

    packet_counts  = np.array(packet_counts)
    ptp_timestamps = np.array(ptp_timestamps)
    packet_ips     = np.array(packet_ips)

    fname = io.saveToTmp(packet_ips, filename=f'loopback_packet_ips_', 
                         use_timestamp=True)
    fname = io.saveToTmp(packet_counts, filename=f'loopback_packet_counts_', 
                         use_timestamp=True)
    fname = io.saveToTmp(ptp_timestamps, filename=f'loopback_ptp_timestamps_',
                         use_timestamp=True)
    

# I and Q too much to hold in memory for longtimestreams
# could save as binary instead, and append each loop
# then convert to array using np.memmap


# ============================================================================ #
# timestreamMonitorTest
def timestreamMonitorTest():

    running = True
 
    _sendComAll("startChains")
    _sendComAll("writeNewVnaComb")

    _sendComAll("timestreamOn", 1)

    import signal
    def signal_handler(sig, frame):
        nonlocal running
        running = False
    signal.signal(signal.SIGINT, signal_handler)

    try:
        timestream = None
        while running:
            print(f" "*100, end='\r')
            packets = _captureTimestream(122, timestream)
            timestream, _,_,_,_,_,_, ips = packets
            ips_unique = np.unique(ips)
            print(ips_unique, end='\r')
            time.sleep(0.75)

    except KeyboardInterrupt:
        running = False
    finally:
        print()

        _sendComAll("timestreamOn", 0)


# ============================================================================ #
# timestreamMonitorTest
def timestreamMonitorTest_monitorOnly():

    running = True

    import signal
    def signal_handler(sig, frame):
        nonlocal running
        running = False
    signal.signal(signal.SIGINT, signal_handler)

    try:
        timestream = None
        while running:
            print(f" "*100, end='\r')
            packets = _captureTimestream(122, timestream)
            timestream, _,_,_,_,_,_, ips = packets
            ips_unique = np.unique(ips)
            print(ips_unique, end='\r')
            time.sleep(0.75)

    except KeyboardInterrupt:
        running = False
    finally:
        print()



'''

# ============================================================================ #
# targetSweepPowerTest 
def targetSweepPowerTest():
    """Run a number of varied tone power sweeps and record output.

    Queen listen mode must be running to intercept all the files.
    """

    bid = 1
    drid = 1
    nclo = 600

    def sendCom(com_str, args_str=None):
        com_num = alcove.comNumFromStr(com_str)
        return queen.alcoveCommand(
            com_num, bid=bid, drid=drid, all_boards=False, args=args_str)

    print("setting NCLO")
    sendCom("setNCLO", nclo)
    print("done setting NCLO")

    N_sweeps = 10
    factor = 10**(-1/(2*N_sweeps))

    print("   Performing initial target sweep... ", end="", flush=True)
    sendCom("targetSweep")
    print("Done. ", end="", flush=True)

    for i in range(N_sweeps):
        print(i)
        print("   Modify comb amplitudes... ", end="", flush=True)
        sendCom("modifyCustomCombAmps",factor)
        print("  Done. ", end="", flush=True)
        print("   Write new custom comb ... ", end="", flush=True)
        sendCom("writeCombFromCustomList")
        print("  Done. ", end="", flush=True)
        print("   Performing target sweep... ", end="", flush=True)
        sendCom("targetSweep")
        print("Done. ", end="", flush=True)


# ============================================================================ #
# tonePowerTest
def tonePowerTest():
    """Run a number of varied tone power sweeps and record output.

    Queen listen mode must be running to intercept all the files.
    """

    bid = 1
    drid = 1
    nclo = 500

    def sendCom(com_str, args_str=None):
        return queen.alcoveCommand(queen.comNumFromStr(com_str), 
                        bid=bid, drid=drid, all_boards=False, args=args_str)

    sendCom("alcove_base.setNCLO", nclo)

    # vna sweep
    sendCom("tones.writeNewVnaComb")
    sendCom("sweeps.vnaSweep")
    sendCom("analysis.findVnaResonators")

    # target sweep
    sendCom("tones.writeTargCombFromVnaSweep")
    sendCom("sweeps.targetSweep")
    sendCom("analysis.findTargResonators")

    # add calibration tones
    sendCom("analysis.findCalTones")
    sendCom("tones.writeTargCombFromTargSweep", "cal_tones=True")

    # create custom comb files
    sendCom("tones.createCustomCombFilesFromCurrentComb")

    # loop with varying tone power
    # assume unmodified tone power (1.0) is overdriven
    f_step = 0.1 # start here and step by this size
    f_parts = np.arange(2, 1/f_step + 1)
    factors = f_parts/(f_parts - 1) # build factors
    factors = np.insert(factors, 0, f_step) # add first factor
    for f in factors:
        sendCom("tones.modifyCustomCombAmps", f)
        sendCom("tones.writeCombFromCustomList")
        
        # we have a comb with reduced amps running
        # how do we get a target sweep with reduced amps?
        # if we do that then we can find resonators
        # and the timestreams will be on resonance at each tone power
        # The alternative is leave the time streams where they are
        # which actually would be good info too
        
        # save timestream
        ip = "192.168.3.40"
        port = 4096
        packets = 500*10 # 10 seconds?
        I,Q = captureTimestream(packets, ip, port)
        # power: I[kid_id]**2 + Q[kid_id]**2
        # phase: np.arctan2(Q[kid_id], I[kid_id])
        fname = io.saveToTmp(np.array([I, Q]), filename=f'timestream_{f}', use_timestamp=True)
        
 
 # ============================================================================ #
# adriansNoiseTest
def adriansNoiseTest():
    """

    Queen listen mode must be running to intercept all the files.
    """

    print("Running adriansNoiseTest()...")

    bid = 1
    drid = 1
    nclo = 500
    t_tod = 10

    # fnclos = np.concatenate((-np.logspace(-4, -1, 50)[::-1], np.logspace(-4, -1, 50)))
    fnclos = np.linspace(-0.02, 0.02, 100)

    def sendCom(com_str, args_str=None):
        com_num = alcove.comNumFromStr(com_str)
        return queen.alcoveCommand(
            com_num, bid=bid, drid=drid, all_boards=False, args=args_str)
    
    def capTOD(t, fnclo):
        # save timestream
        ip = "192.168.3.40"
        port = 4096
        # packets = t*489
        packets = int(t*512e6/2**20) # assuming sample rate
        # sample rate could be different
        I,Q = captureTimestream(packets, ip, port)
        # power: I[kid_id]**2 + Q[kid_id]**2
        # phase: np.arctan2(Q[kid_id], I[kid_id])
        fname = io.saveToTmp(np.array([I, Q]), filename=f'timestream_{fnclo}', use_timestamp=True)


    try: 

        print(f"   Setting NCLO (={nclo})... ", end="", flush=True)
        sendCom("setNCLO", nclo)
        print("Done.")

        
        print("   Performing target sweep... ", end="", flush=True)
        sendCom("targetSweep")
        print("Done.")

        print("   Looping over fine NCLOs...")
        for fnclo in fnclos:
        
            print(f"   Setting fine NCLO (={fnclo})... ", end="", flush=True)
            sendCom("setFineNCLO", fnclo)
            print("Done.")

            time.sleep(1) # dont catch blip

            # capture timestream
            print("   Capturing timestream...", end="", flush=True)
            capTOD(t_tod, fnclo)
            print("Done.")

        print("Well Done! :)")

    except Exception: 
        traceback.print_exc()
'''

'''
def tonysHeatingTest():
    """

    Queen listen mode must be running to intercept all the files.
    """

    print("Running tonysHeatingTest()...")

    bid = 1
    drid = 1
    nclo = 500

    time_to_run = 
    time_between_sweeps = 
    time_tod = # tod length per temperature

    def sendCom(com_str, args_str=None):
        com_num = alcove.comNumFromStr(com_str)
        return queen.alcoveCommand(
            com_num, bid=bid, drid=drid, all_boards=False, args=args_str)

    try:

        print("   Setting NCLO... ", end="", flush=True)
        sendCom("setNCLO", nclo)
        print("Done.")

        # vna sweep
        print("   Writing VNA comb... ", end="", flush=True)
        sendCom("writeNewVnaComb")
        print("Done.")
        print("   Performing VNA sweep... ", end="", flush=True)
        sendCom("vnaSweep")
        print("Done.")

        # loop
        print("   Performing VNA sweep loop:")
        n = 0
        n_max = 48
        while n < n_max:
            n += 1

            print(f"      {n=}/{n_max}")
            
            time.sleep(900)
            sendCom("vnaSweep")

    except Exception: 
        traceback.print_exc()
'''