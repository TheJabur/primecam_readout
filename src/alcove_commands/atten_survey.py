"""Board-side primitives for the Queen attenuation survey."""

from pathlib import Path
from uuid import UUID

import numpy as np

from alcove_commands import alcove_base, analysis, tones
import alcove_commands.board_io as io
import gateware as gw

try:
    from config import board as cfg_b
except ImportError:
    cfg_b = None


_active = None


def _require_gen2():
    if not gw.isGen2():
        raise RuntimeError("Attenuation survey requires gen2 gateware")


def _id(value):
    try:
        parsed = UUID(str(value))
    except ValueError as exc:
        raise ValueError("Invalid survey identifier") from exc
    if parsed.hex != value:
        raise ValueError("Survey identifiers must be lowercase UUID hex strings")
    return value


def _run_dir(run_id):
    return Path(cfg_b.drone_dir) / 'atten_survey' / _id(run_id)


def _require_active(run_id, stage):
    if _active != (_id(run_id), stage):
        raise RuntimeError(f"Survey {run_id} does not have the active {stage} comb")


def _save_new(path, **arrays):
    with path.open('xb') as handle:
        np.savez(handle, **arrays)


def _target(run_id):
    with np.load(_run_dir(run_id) / 'target_comb.npz', allow_pickle=False) as data:
        amplitude_scale = (float(data['amplitude_scale'])
                           if 'amplitude_scale' in data else None)
        if amplitude_scale is not None and not 0 < amplitude_scale <= 1:
            raise RuntimeError("Invalid saved target amplitude scale")
        return (float(data['center_hz']), data['frequencies_hz'].copy(),
                data['amplitudes'].copy(), data['phases'].copy(),
                data['actual_frequencies_hz'].copy(), data['scale_factors'].copy(),
                amplitude_scale)


def _check_scales(scales):
    if not np.array_equal(scales, np.asarray(cfg_b.scale_factors[cfg_b.drid])):
        raise RuntimeError("Configured scale factors differ from the saved target comb")


def _write_target(center, freqs, amps, phis):
    from alcove_commands import tones_gen2
    actual, _, _ = tones_gen2._writeTargComb(center, freqs, amps, phis)
    actual = np.asarray(actual)
    if (actual.ndim != 1 or actual.size != freqs.size
            or not np.isfinite(actual).all() or np.unique(actual).size != actual.size):
        raise RuntimeError("Target comb lost or duplicated resonator tones")
    return actual


def surveyPrepareVna(f_center, run_id):
    """Write one broadband comb and save its exact frequencies under run_id."""
    global _active
    _require_gen2()
    f_center = float(f_center)
    if not np.isfinite(f_center) or f_center <= 0 or not f_center.is_integer():
        raise ValueError("f_center must be a positive whole number of MHz")
    directory = _run_dir(run_id)
    directory.mkdir(parents=True, exist_ok=False)
    _active = None
    alcove_base.setScaleFactors(IFFT_scale=7, PSB_scale=1.0, FFT_scale=3)
    alcove_base.setNCLO(f_center)
    comb = tones.writeNewVnaComb(np.arange(-512e6, 512e6, 1e6),
                                 f_center=f_center * 1e6)
    freqs = np.asarray(comb[0]['data'])
    if (freqs.ndim != 1 or freqs.size != 1024 or not np.isfinite(freqs).all()
            or np.unique(freqs).size != 1024):
        raise RuntimeError("Broadband comb has invalid frequencies")
    if alcove_base.checkWaveformOverflow():
        raise RuntimeError("Broadband comb has waveform overflow")
    _save_new(directory / 'vna_comb.npz', center_hz=f_center * 1e6, frequencies_bb=freqs)
    _active = (run_id, 'broadband')
    return io.returnWrapper(io.file.IQ_generic, {
        'run_id': run_id, 'f_center_mhz': f_center, 'tone_count': int(freqs.size)})


def surveyVnaSweep(run_id, sweep_id):
    """Sweep the exact broadband comb belonging to run_id."""
    _require_gen2()
    _require_active(run_id, 'broadband')
    directory = _run_dir(run_id)
    path = directory / f'vna_sweep_{_id(sweep_id)}.npz'
    if path.exists():
        raise FileExistsError(f"Survey sweep already exists: {sweep_id}")
    with np.load(directory / 'vna_comb.npz', allow_pickle=False) as data:
        center = float(data['center_hz'])
        freqs = data['frequencies_bb'].copy()
    from alcove_commands import sweeps_gen2
    try:
        sweep = np.asarray(sweeps_gen2._sweep(cfg_b.drid, center / 1e6, freqs, 1000))
    finally:
        alcove_base.setFineNCLO(0)
    _save_new(path, sweep=sweep)
    io.save(io.file.s21_vna, sweep)
    result = io.returnWrapper(io.file.s21_vna, sweep)
    result.update(survey_run_id=run_id, survey_sweep_id=sweep_id)
    return result


def surveyBuildTarget(run_id, sweep_id):
    """Build a target comb from the specified sweep, never from latest files."""
    global _active
    _require_gen2()
    _require_active(run_id, 'broadband')
    directory = _run_dir(run_id)
    target_path = directory / 'target_comb.npz'
    if target_path.exists():
        raise FileExistsError(f"Survey target already exists: {run_id}")
    with np.load(directory / f'vna_sweep_{_id(sweep_id)}.npz', allow_pickle=False) as data:
        sweep = data['sweep']
    if (sweep.ndim != 2 or sweep.shape[0] != 2 or sweep.shape[1] < 2
            or not np.isfinite(sweep).all() or np.any(np.imag(sweep[0]) != 0)):
        raise RuntimeError("Invalid survey VNA sweep")
    f = np.real(sweep[0])
    if np.any(np.diff(f) <= 0):
        raise RuntimeError("Survey VNA frequency axis is not strictly increasing")
    freqs = np.asarray(analysis._findResonatorsVna(f, sweep[1], stitch_bw=1000))
    if (freqs.ndim != 1 or not 0 < freqs.size <= 1024
            or not np.isfinite(freqs).all() or np.any(np.imag(freqs) != 0)):
        raise RuntimeError("Broadband sweep did not yield a valid target resonance list")
    freqs = np.real(freqs)
    indices = np.searchsorted(f, freqs)
    if np.any(indices >= f.size) or not np.array_equal(f[indices], freqs):
        raise RuntimeError("Resonance frequencies are not from the specified VNA sweep")
    with np.load(directory / 'vna_comb.npz', allow_pickle=False) as data:
        center = float(data['center_hz'])
    amps, phis = tones.genAmpsAndPhis(freqs - center)
    _active = None
    alcove_base.setScaleFactorsFromConfig()
    for attempt in range(4):
        amplitude_scale = 10 ** (-3 * attempt / 20)
        scaled_amps = np.asarray(amps) * amplitude_scale
        actual = _write_target(center, freqs, scaled_amps, phis)
        if not alcove_base.checkWaveformOverflow():
            break
        print(f"Target comb overflow at {3 * attempt} dB digital amplitude reduction.")
    else:
        raise RuntimeError("Target comb has waveform overflow after reductions "
                           "of 0, 3, 6 and 9 dB; inspect hardware")
    _save_new(target_path, center_hz=center, frequencies_hz=freqs,
              amplitudes=scaled_amps, phases=phis, actual_frequencies_hz=actual,
              scale_factors=np.asarray(cfg_b.scale_factors[cfg_b.drid]),
              amplitude_scale=amplitude_scale)
    io.save(io.file.f_res_vna, freqs)
    io.save(io.file.f_res_targ, freqs)
    io.save(io.file.a_res_targ, scaled_amps)
    io.save(io.file.p_res_targ, phis)
    _active = (run_id, 'target')
    return io.returnWrapper(io.file.IQ_generic, {
        'run_id': run_id, 'sweep_id': sweep_id,
        'resonator_frequencies_hz': freqs.tolist(), 'target_tone_count': int(actual.size),
        'amplitude_scale': amplitude_scale, 'amplitude_reduction_db': 3 * attempt})


def surveyActivateTarget(run_id):
    """Explicitly load a target comb created by a previous survey."""
    global _active
    _require_gen2()
    center, freqs, amps, phis, expected, scales, amplitude_scale = _target(run_id)
    _check_scales(scales)
    _active = None
    alcove_base.setScaleFactorsFromConfig()
    alcove_base.setNCLO(center / 1e6)
    actual = _write_target(center, freqs, amps, phis)
    if alcove_base.checkWaveformOverflow():
        raise RuntimeError("Restored target comb has waveform overflow")
    if not np.array_equal(actual, expected):
        raise RuntimeError("Restored target comb differs from the saved comb")
    _active = (run_id, 'target')
    return io.returnWrapper(io.file.IQ_generic, {
        'run_id': run_id, 'f_center_mhz': center / 1e6,
        'target_tone_count': int(actual.size), 'amplitude_scale': amplitude_scale,
        'amplitude_reduction_db': (None if amplitude_scale is None
                                   else float(-20 * np.log10(amplitude_scale)))})


def surveyTargetSweep(run_id):
    """Sweep the active target comb using its run-scoped frequencies and LO."""
    _require_gen2()
    _require_active(run_id, 'target')
    center, _, _, _, actual, scales, _ = _target(run_id)
    _check_scales(scales)
    from alcove_commands import sweeps_gen2
    try:
        sweep = np.asarray(sweeps_gen2._sweep(
            cfg_b.drid, center / 1e6, actual - center, int(cfg_b.sweep_steps),
            chan_bandwidth=float(cfg_b.sweep_chan_bw)))
    finally:
        alcove_base.setFineNCLO(0)
    io.save(io.file.s21_targ, sweep)
    result = io.returnWrapper(io.file.s21_targ, sweep)
    result['survey_run_id'] = run_id
    return result
