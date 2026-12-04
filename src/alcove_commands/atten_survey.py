"""Board-side primitives for the Queen attenuation survey."""

import numpy as np

from alcove_commands import alcove_base, analysis, tones
import alcove_commands.board_io as io
import gateware as gw


def _require_gen2():
    if not gw.isGen2():
        raise RuntimeError("Broadband attenuation bootstrap requires gen2 gateware")


def surveyPrepareVna(f_center):
    """Write one broadband comb to be reused for all bootstrap sweeps."""
    _require_gen2()
    f_center = float(f_center)
    if not np.isfinite(f_center) or f_center <= 0 or not f_center.is_integer():
        raise ValueError("f_center must be a positive whole number of MHz")
    alcove_base.setScaleFactors(IFFT_scale=7, PSB_scale=1.0, FFT_scale=3)
    alcove_base.setNCLO(f_center)
    comb = tones.writeNewVnaComb(np.arange(-512e6, 512e6, 1e6))
    freqs = np.asarray(comb[0]['data'])
    if (freqs.ndim != 1 or freqs.size != 1024 or not np.isfinite(freqs).all()
            or np.unique(freqs).size != 1024):
        raise RuntimeError("Broadband comb has invalid frequencies")
    if alcove_base.checkWaveformOverflow():
        raise RuntimeError("Broadband comb has waveform overflow")
    return io.returnWrapper(io.file.IQ_generic, {
        'f_center_mhz': f_center, 'tone_count': int(freqs.size)})


def surveyVnaSweep():
    """Sweep the current broadband comb without rewriting it."""
    _require_gen2()
    from alcove_commands import sweeps_gen2
    try:
        return sweeps_gen2._vnaSweep(sweep_steps=1000)
    finally:
        alcove_base.setFineNCLO(0)


def surveyBuildTarget():
    """Build a target comb from the most recent broadband sweep."""
    _require_gen2()
    result = analysis.findVnaResonators(stitch_bw=1000)
    freqs = np.asarray(result['data'])
    if (freqs.ndim != 1 or not 0 < freqs.size <= 1024
            or not np.isfinite(freqs).all() or np.any(np.imag(freqs) != 0)):
        raise RuntimeError("Broadband sweep did not yield a valid target resonance list")
    alcove_base.setScaleFactorsFromConfig()
    comb = tones.writeTargCombFromVnaSweep()
    comb_freqs = np.asarray(comb[0]['data'])
    if (comb_freqs.ndim != 1 or comb_freqs.size != freqs.size
            or not np.isfinite(comb_freqs).all()
            or np.unique(comb_freqs).size != comb_freqs.size):
        raise RuntimeError("Target comb lost or duplicated resonator tones")
    if alcove_base.checkWaveformOverflow():
        raise RuntimeError("Target comb has waveform overflow")
    return io.returnWrapper(io.file.IQ_generic, {
        'resonator_frequencies_hz': np.real(freqs).tolist(),
        'target_tone_count': int(comb_freqs.size)})
