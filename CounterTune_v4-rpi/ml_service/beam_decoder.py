"""Stateful Beam Fretboard Tracker, high-certainty display stabilizer, and 21-template chord namer.

Exact 1-to-1 Python port of beam_decoder.js (https://blog.mgechev.com/assets/guitar-ml/beam_decoder.js).
The beam search runs each frame's hypotheses x voicings together with numpy (same arithmetic, same output).
"""

import math

import numpy as np

OPEN_MIDI = [40, 45, 50, 55, 59, 64]  # E2 A2 D3 G3 B3 E4
GUITAR_MIN_MIDI = 40
NUM_STRINGS = 6
NUM_PITCHES = 49
MAX_FRET = 19
SILENT = 20

NOTE_NAMES = ['C', 'C#', 'D', 'Eb', 'E', 'F', 'F#', 'G', 'Ab', 'A', 'Bb', 'B']
INTERVAL_LABELS = ['R', 'b2', '2', 'b3', '3', '4', 'b5', '5', '#5', '6', 'b7', '7']

# Mirrors src/guitar_ml/decoding/chords.py (21 templates with optional 5ths for guitar shell voicings)
CHORD_TEMPLATES = [
    {'suffix': '', 'quality': 'major', 'req': [0, 4, 7], 'opt': [], 'prio': 1.00},
    {'suffix': 'm', 'quality': 'minor', 'req': [0, 3, 7], 'opt': [], 'prio': 1.00},
    {'suffix': '5', 'quality': 'power', 'req': [0, 7], 'opt': [], 'prio': 0.96},
    {'suffix': '7', 'quality': 'dom7', 'req': [0, 4, 10], 'opt': [7], 'prio': 0.99},
    {'suffix': 'maj7', 'quality': 'maj7', 'req': [0, 4, 11], 'opt': [7], 'prio': 0.99},
    {'suffix': 'm7', 'quality': 'min7', 'req': [0, 3, 10], 'opt': [7], 'prio': 0.99},
    {'suffix': 'mMaj7', 'quality': 'minMaj7', 'req': [0, 3, 11], 'opt': [7], 'prio': 0.92},
    {'suffix': 'dim', 'quality': 'dim', 'req': [0, 3, 6], 'opt': [], 'prio': 0.94},
    {'suffix': 'dim7', 'quality': 'dim7', 'req': [0, 3, 6, 9], 'opt': [], 'prio': 0.95},
    {'suffix': 'm7b5', 'quality': 'half-dim', 'req': [0, 3, 6, 10], 'opt': [], 'prio': 0.95},
    {'suffix': 'aug', 'quality': 'aug', 'req': [0, 4, 8], 'opt': [], 'prio': 0.93},
    {'suffix': 'sus2', 'quality': 'sus2', 'req': [0, 2, 7], 'opt': [], 'prio': 0.95},
    {'suffix': 'sus4', 'quality': 'sus4', 'req': [0, 5, 7], 'opt': [], 'prio': 0.95},
    {'suffix': '7sus4', 'quality': '7sus4', 'req': [0, 5, 10], 'opt': [7], 'prio': 0.93},
    {'suffix': 'add9', 'quality': 'add9', 'req': [0, 2, 4, 7], 'opt': [], 'prio': 0.96},
    {'suffix': 'madd9', 'quality': 'madd9', 'req': [0, 2, 3, 7], 'opt': [], 'prio': 0.94},
    {'suffix': '6', 'quality': 'maj6', 'req': [0, 4, 7, 9], 'opt': [], 'prio': 0.95},
    {'suffix': 'm6', 'quality': 'min6', 'req': [0, 3, 7, 9], 'opt': [], 'prio': 0.94},
    {'suffix': '9', 'quality': 'dom9', 'req': [0, 2, 4, 10], 'opt': [7], 'prio': 0.94},
    {'suffix': 'maj9', 'quality': 'maj9', 'req': [0, 2, 4, 11], 'opt': [7], 'prio': 0.94},
    {'suffix': 'm9', 'quality': 'min9', 'req': [0, 2, 3, 10], 'opt': [7], 'prio': 0.94},
]

# Mirrors WINNING_BEAM_CONFIG in src/guitar_ml/live/ensemble_backend.py
BEAM_CFG = {
    'beamWidth': 8,
    'topKPerString': 3,
    'maxCandidates': 24,
    'silentLogitBias': -0.20,
    'pitchLogitWeight': 0.35,
    'offsetThreshold': 0.70,
    'onsetGuardThreshold': 0.42,
    'offsetPenalty': 1.8,
    'sameFretHoldBonus': 0.50,
    'samePitchSwitchPenalty': 1.90,
    'handMoveCost': 0.09,
    'maxComfortableSpan': 4,
    'spanOverflowCost': 0.90,
    'duplicatePitchPenalty': 3.50,
    'handEmaAlpha': 0.25,
}

# Mirrors CERTAINTY_PRESETS["high"] in src/guitar_ml/decoding/stability.py
STAB_HIGH = {
    'enterConfidence': 0.68,
    'onsetEnterConfidence': 0.52,
    'exitConfidence': 0.34,
    'switchConfidence': 0.85,
    'onsetThreshold': 0.35,
    'minStableFrames': 6,
    'relativeCertaintyRatio': 0.68,
    'dedupeSamePitch': True,
}


def midi_to_name(midi):
    return f"{NOTE_NAMES[midi % 12]}{math.floor(midi / 12) - 1}"


def _sigmoid(x):
    return 1 / (1 + math.exp(-max(-30, min(30, x))))


def _softmax21(logits, offset):
    max_v = -math.inf
    for i in range(21):
        if logits[offset + i] > max_v:
            max_v = logits[offset + i]
    out = [0.0] * 21
    s = 0.0
    for i in range(21):
        out[i] = math.exp(logits[offset + i] - max_v)
        s += out[i]
    inv = 1 / (s + 1e-12)
    for i in range(21):
        out[i] *= inv
    return out


def _log_softmax21_into(src, src_off, dst, dst_off):
    max_v = -math.inf
    for i in range(21):
        if src[src_off + i] > max_v:
            max_v = src[src_off + i]
    s = 0.0
    for i in range(21):
        s += math.exp(src[src_off + i] - max_v)
    log_z = max_v + math.log(s + 1e-12)
    for i in range(21):
        dst[dst_off + i] = src[src_off + i] - log_z


def _softmax21_rows(logits, num_rows):
    """_softmax21 for num_rows consecutive rows of 21 at once.

    Same arithmetic as _softmax21: differences in the input's own float type, math.exp on each,
    a strictly left-to-right sum (np.add.accumulate), then multiply by 1 / (sum + 1e-12).
    Returns a list of rows, each a list of 21 Python floats.
    """
    x = np.asarray(logits)[:num_rows * 21].reshape(num_rows, 21)
    d = x - x.max(axis=1)[:, None]
    e = np.array(list(map(math.exp, d.ravel().tolist())), dtype=np.float64).reshape(num_rows, 21)
    s = np.add.accumulate(e, axis=1)[:, -1]
    inv = 1 / (s + 1e-12)
    return (e * inv[:, None]).tolist()


def _prepare_beam_scores(frame_logits, onset_logits, offset_logits, pitch_logits, num_frames):
    """Combine fret logits, onset-guarded offset suppression, and soft pitch log-odds.

    Same arithmetic as the original per-element loops, done for all rows at once with numpy in the
    input's own float type (float32 from onnx_engine), so every value comes out bit-identical.
    Returns scores as an array of shape [num_frames * 6, 21] and onset_probs as a list.
    """
    n = num_frames * NUM_STRINGS
    fl = np.asarray(frame_logits)[:n * 21].reshape(n, 21)
    dt = fl.dtype
    onset_probs = [_sigmoid(x) for x in np.asarray(onset_logits)[:n].tolist()]
    if offset_logits is not None:
        off_probs = [_sigmoid(x) for x in np.asarray(offset_logits)[:n].tolist()]
    else:
        off_probs = [0] * n
    release_pen = [(BEAM_CFG['offsetPenalty'] * off_p
                    if off_p >= BEAM_CFG['offsetThreshold'] and on_p < BEAM_CFG['onsetGuardThreshold']
                    else 0)
                   for on_p, off_p in zip(onset_probs, off_probs)]

    tmp = np.empty((n, 21), dtype=dt)
    tmp[:, :SILENT] = fl[:, :SILENT] - np.array(release_pen, dtype=np.float64).astype(dt)[:, None]
    if pitch_logits is not None:
        pl = np.asarray(pitch_logits)[:num_frames * NUM_PITCHES].reshape(num_frames, NUM_PITCHES)
        # Pitch index used by each (string, fret): min(48, open-string offset + fret)
        p_idx = np.array([[min(NUM_PITCHES - 1, OPEN_MIDI[s] - GUITAR_MIN_MIDI + f) for f in range(SILENT)]
                          for s in range(NUM_STRINGS)], dtype=np.int64)
        tmp[:, :SILENT] += (dt.type(BEAM_CFG['pitchLogitWeight']) * pl[:, p_idx]).reshape(n, SILENT)
    tmp[:, SILENT] = fl[:, SILENT] + dt.type(BEAM_CFG['silentLogitBias'])

    # log-softmax of each row: math.exp of each difference, left-to-right sum, math.log
    max_v = tmp.max(axis=1)
    d = tmp - max_v[:, None]
    e = np.array(list(map(math.exp, d.ravel().tolist())), dtype=np.float64).reshape(n, 21)
    ssum = np.add.accumulate(e, axis=1)[:, -1]
    log_term = np.array([math.log(x + 1e-12) for x in ssum.tolist()], dtype=np.float64).astype(dt)
    scores = tmp - (max_v + log_term)[:, None]
    return scores, onset_probs


def _enumerate_all_voicings(scores, num_frames):
    """Prune 21^6 voicings per frame down to top-scoring acoustic chord candidates, all frames at once.

    Same rules as the original: per string the top-K frets (stable order, like JS Array.sort) plus
    SILENT, item-major expansion, stable sort by score, keep maxCandidates. A string whose top-K
    already contains SILENT gets a 4th placeholder scored -inf, which always sorts last and is gone
    by the third string (at least 27 real candidates), so it never changes the result.
    Returns (sc [T, V], frets [T, V, 6]), best first.
    """
    dt = scores.dtype
    k = BEAM_CFG['topKPerString']
    T = num_frames
    rows = scores.reshape(T, NUM_STRINGS, 21)
    top = np.argsort(-rows, axis=2, kind='stable')[:, :, :k]                    # [T, 6, k]
    has_silent = (top == SILENT).any(axis=2)                                    # [T, 6]
    cands = np.concatenate([top, np.full((T, NUM_STRINGS, 1), SILENT, dtype=top.dtype)], axis=2)
    cand_sc = np.take_along_axis(rows, cands, axis=2)                           # [T, 6, k+1]
    cand_sc[:, :, k] = np.where(has_silent, dt.type(-np.inf), cand_sc[:, :, k])

    sc = np.zeros((T, 1), dtype=dt)
    frets = np.zeros((T, 1, 0), dtype=np.int64)
    for s in range(NUM_STRINGS):
        m = sc.shape[1]
        c = cands.shape[2]
        nxt_sc = (sc[:, :, None] + cand_sc[:, s, None, :]).reshape(T, m * c)    # item-major
        nxt_frets = np.concatenate([np.repeat(frets, c, axis=1),
                                    np.tile(cands[:, s, :], (1, m))[:, :, None]], axis=2)
        keep = np.argsort(-nxt_sc, axis=1, kind='stable')[:, :BEAM_CFG['maxCandidates']]
        sc = np.take_along_axis(nxt_sc, keep, axis=1)
        frets = np.take_along_axis(nxt_frets, keep[:, :, None], axis=1)
    return sc, frets


def _voicing_ergonomic_cost(frets):
    min_f, max_f, fretted_n = 99, 0, 0
    cost = 0
    seen = set()
    for s in range(NUM_STRINGS):
        f = frets[s]
        if f == SILENT:
            continue
        if 0 < f <= MAX_FRET:
            fretted_n += 1
            if f < min_f:
                min_f = f
            if f > max_f:
                max_f = f
        midi = OPEN_MIDI[s] + f
        if midi in seen:
            cost += BEAM_CFG['duplicatePitchPenalty']
        else:
            seen.add(midi)
    if fretted_n >= 2 and max_f - min_f > BEAM_CFG['maxComfortableSpan']:
        cost += BEAM_CFG['spanOverflowCost'] * (max_f - min_f - BEAM_CFG['maxComfortableSpan'])
    return cost


def decode_beam_sequence(frame_logits, onset_logits, offset_logits, pitch_logits, num_frames, init_state=None):
    """Decode [T, 6, 21] logits via StatefulBeamFretboardTracker Viterbi beam search.

    Same algorithm and arithmetic as the original per-hypothesis/per-voicing loops; each frame's
    (hypothesis x voicing) scores are computed together with numpy. Output is bit-identical.
    """
    scores, onset_probs = _prepare_beam_scores(frame_logits, onset_logits, offset_logits, pitch_logits, num_frames)
    dt = scores.dtype
    init_frets = ([SILENT if f < 0 else f for f in init_state['frets']]
                  if init_state is not None and init_state.get('frets') is not None
                  else [SILENT] * 6)
    hc = init_state.get('handCenter') if init_state is not None else None
    if num_frames <= 0:
        return [], onset_probs, []

    all_sc, all_frets = _enumerate_all_voicings(scores, num_frames)               # [T, V], [T, V, 6]
    T, V = all_sc.shape
    erg_cache = {}
    erg_list = []
    for fr in map(tuple, all_frets.reshape(T * V, NUM_STRINGS).tolist()):
        c = erg_cache.get(fr)
        if c is None:
            c = erg_cache[fr] = _voicing_ergonomic_cost(fr)
        erg_list.append(c)
    all_erg = np.array(erg_list, dtype=np.float64).astype(dt).reshape(T, V)

    # Per-voicing values that do not depend on the previous hypothesis
    active_all = all_frets != SILENT                                              # [T, V, 6]
    open_midi = np.array(OPEN_MIDI, dtype=np.int64)
    midi_all = np.where(active_all, open_midi + all_frets, 0)
    fretted_all = (all_frets > 0) & (all_frets <= MAX_FRET)
    f_n_all = fretted_all.sum(axis=2)
    f_sum_all = np.where(fretted_all, all_frets, 0).sum(axis=2)
    has_all = f_n_all > 0
    mean_all = np.where(has_all, f_sum_all / np.maximum(f_n_all, 1), 0.0)       # [T, V] float64
    guard_all = (np.asarray(onset_probs, dtype=np.float64).reshape(T, NUM_STRINGS)
                 < BEAM_CFG['onsetGuardThreshold'])                              # [T, 6]
    string_idx = np.arange(NUM_STRINGS)
    hold_b = BEAM_CFG['sameFretHoldBonus']
    switch_p = -BEAM_CFG['samePitchSwitchPenalty']
    move_c = BEAM_CFG['handMoveCost']
    ema_a = BEAM_CFG['handEmaAlpha']
    beam_w = BEAM_CFG['beamWidth']
    v_range = np.arange(V)

    beam_frets = np.array([init_frets], dtype=np.int64)          # [P, 6]
    beam_score = np.zeros(1, dtype=dt)                           # [P]
    beam_center = np.array([3.0 if hc is None else hc], dtype=np.float64)
    backpointers = [None] * T

    for t in range(T):
        v_frets = all_frets[t]
        active = active_all[t]
        P = len(beam_score)

        # Previous pitches per hypothesis: pitch -> string (later strings win, like the original dict)
        prev_string = np.full((P, 128), -1, dtype=np.int64)
        p_active = beam_frets != SILENT
        p_midi = open_midi + beam_frets
        for s in range(NUM_STRINGS):
            rows = np.nonzero(p_active[:, s])[0]
            prev_string[rows, p_midi[rows, s]] = s

        # Transition bonus per string, summed left to right over strings (float64, like Python floats)
        same = (v_frets[None, :, :] == beam_frets[:, None, :]) & active[None, :, :]          # [P, V, 6]
        prev_s = prev_string[np.arange(P)[:, None, None], midi_all[t][None, :, :]]            # [P, V, 6]
        switch = (active[None, :, :] & ~same & (prev_s >= 0) & (prev_s != string_idx)
                  & guard_all[t][None, None, :])
        terms = np.where(same, hold_b, np.where(switch, switch_p, 0.0))
        bonus = np.add.accumulate(terms, axis=2)[:, :, -1]                                   # [P, V]
        has = has_all[t][None, :]
        mean_f = mean_all[t][None, :]
        centers = beam_center[:, None]
        bonus = np.where(has, bonus - move_c * np.abs(mean_f - centers), bonus)
        new_center = np.where(has, (1 - ema_a) * centers + ema_a * mean_f, centers)

        tot = ((beam_score[:, None] + all_sc[t][None, :]) - all_erg[t][None, :]) + bonus.astype(dt)   # [P, V]

        # Best hypothesis per voicing (first one wins ties), then rank voicings (stable)
        best_p = np.argmax(tot, axis=0)                          # [V]
        best_tot = tot[best_p, v_range]
        ranked = np.argsort(-best_tot, kind='stable')[:beam_w]
        max_sc = best_tot[ranked[0]]
        r_prev = best_p[ranked]
        r_frets = v_frets[ranked]
        r_center = new_center[r_prev, ranked]
        backpointers[t] = (r_prev, r_frets, r_center)
        beam_score = best_tot[ranked] - max_sc
        beam_frets = r_frets
        beam_center = r_center

    raw_frets = [None] * T
    centers_out = [0.0] * T
    cur = 0
    for t in range(T - 1, -1, -1):
        prev_idx, frets_arr, center_arr = backpointers[t]
        raw_frets[t] = frets_arr[cur].tolist()
        centers_out[t] = center_arr[cur].item()
        cur = int(prev_idx[cur])
    return raw_frets, onset_probs, centers_out


def _suppress_short_runs(stable, min_frames):
    """Suppress transient single-string fret flashes shorter than minFrames (mirrors stability.py)."""
    if min_frames <= 1 or not stable:
        return
    n = len(stable)
    for s in range(NUM_STRINGS):
        t = 0
        while t < n:
            val = stable[t][s]
            end = t + 1
            while end < n and stable[end][s] == val:
                end += 1
            if val != SILENT and end - t < min_frames:
                left = stable[t - 1][s] if t > 0 else SILENT
                right = stable[end][s] if end < n else SILENT
                fill = left if left == right else SILENT
                for k in range(t, end):
                    stable[k][s] = fill
            t = end


def stabilize_for_display(frame_logits, raw_frets, onset_probs, num_frames, options=None):
    """High-certainty Schmitt-trigger display stabilizer (exact port of src/guitar_ml/decoding/stability.py)."""
    options = options or {}
    cfg = {**STAB_HIGH, **options}
    init_locked = options.get('initialLockedFrets')
    locked = ([SILENT if f < 0 else f for f in init_locked] if init_locked
              else [SILENT] * 6)

    all_probs = [None] * num_frames
    stable = [None] * num_frames
    probs_rows = _softmax21_rows(frame_logits, num_frames * NUM_STRINGS) if num_frames > 0 else []

    for t in range(num_frames):
        frame_probs = probs_rows[t * NUM_STRINGS:(t + 1) * NUM_STRINGS]
        all_probs[t] = frame_probs

        nxt = locked[:]
        for s in range(NUM_STRINGS):
            cand = raw_frets[t][s]
            cur = locked[s]
            has_onset = onset_probs[t * NUM_STRINGS + s] >= cfg['onsetThreshold']
            enter_thr = cfg['onsetEnterConfidence'] if has_onset else cfg['enterConfidence']

            if cur == SILENT:
                if cand != SILENT and frame_probs[s][cand] >= enter_thr:
                    nxt[s] = cand
            elif cand == cur or cand == SILENT:
                # Hold currently locked fret until its OWN probability drops below exitConfidence
                if frame_probs[s][cur] < cfg['exitConfidence']:
                    nxt[s] = SILENT
            else:
                cand_p = frame_probs[s][cand]
                cur_p = frame_probs[s][cur]
                if has_onset and cand_p >= cfg['onsetEnterConfidence']:
                    nxt[s] = cand
                elif cand_p >= cfg['switchConfidence'] and cur_p < cfg['exitConfidence']:
                    nxt[s] = cand
                elif cur_p < cfg['exitConfidence']:
                    nxt[s] = SILENT

        if cfg['dedupeSamePitch']:
            pitch_best = {}
            for s in range(NUM_STRINGS):
                f = nxt[s]
                if f == SILENT or f > MAX_FRET:
                    continue
                midi = OPEN_MIDI[s] + f
                score = frame_probs[s][f] + (0.12 if locked[s] == f else 0)
                existing = pitch_best.get(midi)
                if existing is None:
                    pitch_best[midi] = {'score': score, 's': s}
                elif score > existing['score']:
                    nxt[existing['s']] = SILENT
                    pitch_best[midi] = {'score': score, 's': s}
                else:
                    nxt[s] = SILENT

        if cfg['relativeCertaintyRatio'] > 0:
            max_conf, active_n = 0, 0
            for s in range(NUM_STRINGS):
                if nxt[s] != SILENT:
                    active_n += 1
                    if frame_probs[s][nxt[s]] > max_conf:
                        max_conf = frame_probs[s][nxt[s]]
            if active_n >= 2:
                floor = max_conf * cfg['relativeCertaintyRatio']
                for s in range(NUM_STRINGS):
                    f = nxt[s]
                    if f == SILENT or locked[s] == f:
                        continue
                    if frame_probs[s][f] < floor and onset_probs[t * NUM_STRINGS + s] < cfg['onsetThreshold']:
                        nxt[s] = SILENT

        stable[t] = nxt
        locked = nxt

    _suppress_short_runs(stable, cfg['minStableFrames'])

    result = []
    for t, row in enumerate(stable):
        out_frets = [-1 if f == SILENT else f for f in row]
        out_confs = [0 if f == SILENT else all_probs[t][s][f] for s, f in enumerate(row)]
        chord = identify_chord(out_frets)
        active_confs = [x for x in out_confs if x > 0]
        certainty = sum(active_confs) / len(active_confs) if active_confs else 0
        result.append({
            'frets': out_frets,
            'confs': out_confs,
            'chord': chord['symbol'],
            'quality': chord['quality'],
            'notes': chord['notes'],
            'intervals': chord['intervals'],
            'certainty': certainty,
        })
    return result


def decode_beam_and_stabilize(frame_logits, onset_logits, offset_logits, pitch_logits, num_frames, options=None):
    """Run full beam decoding + high-certainty display stabilization on [T, ...] logits."""
    options = options or {}
    prev_state = options.get('prevState')
    raw_frets, onset_probs, centers = decode_beam_sequence(
        frame_logits, onset_logits, offset_logits, pitch_logits, num_frames, prev_state)
    msf = options.get('minStableFrames')
    frames = stabilize_for_display(frame_logits, raw_frets, onset_probs, num_frames, {
        'initialLockedFrets': prev_state.get('frets') if prev_state is not None else None,
        'minStableFrames': STAB_HIGH['minStableFrames'] if msf is None else msf,
    })
    for t in range(len(frames)):
        frames[t]['handCenter'] = centers[t]
    return frames


def identify_chord(frets):
    """Identify chord symbol & per-string interval labels (exact port of src/guitar_ml/decoding/chords.py)."""
    active = []
    for s in range(NUM_STRINGS):
        f = frets[s]
        if f is not None and 0 <= f <= MAX_FRET and f != SILENT:
            active.append({'s': s, 'f': f, 'midi': OPEN_MIDI[s] + f})
    if not active:
        return {'symbol': '-', 'quality': 'Listening...', 'notes': [], 'intervals': [None] * NUM_STRINGS}

    active.sort(key=lambda a: a['midi'])
    bass_pc = active[0]['midi'] % 12
    bass_name = NOTE_NAMES[bass_pc]
    unique_notes = list(dict.fromkeys(midi_to_name(a['midi']) for a in active))
    pcs = list(dict.fromkeys(a['midi'] % 12 for a in active))

    if len(pcs) == 1:
        return {
            'symbol': bass_name,
            'quality': 'Single note',
            'notes': unique_notes,
            'intervals': ['R' if (f is not None and f >= 0 and f != SILENT) else None for f in frets],
        }

    best = None
    for root_pc in pcs:
        rel = {(pc - root_pc + 12) % 12 for pc in pcs}
        for tpl in CHORD_TEMPLATES:
            if not all(iv in rel for iv in tpl['req']):
                continue
            allowed = set(tpl['req']) | set(tpl['opt'])
            extra, matched = 0, 0
            for iv in rel:
                if iv in allowed:
                    matched += 1
                else:
                    extra += 1
            if extra > 1:
                continue
            score = tpl['prio'] * 10.0 - extra * 3.5 + matched * 0.6
            if root_pc == bass_pc:
                score += 1.4
            if extra == 0:
                score += 1.2
            if best is None or score > best['score']:
                best = {'score': score, 'rootPc': root_pc, 'suffix': tpl['suffix'], 'quality': tpl['quality']}

    root_pc, suffix, quality = bass_pc, '', 'cluster'
    if best is not None:
        root_pc, suffix, quality = best['rootPc'], best['suffix'], best['quality']
    else:
        rel_bass = {(pc - bass_pc + 12) % 12 for pc in pcs}
        if len(rel_bass) == 2 and 4 in rel_bass:
            suffix, quality = '(no5)', 'major-dyad'
        elif len(rel_bass) == 2 and 3 in rel_bass:
            suffix, quality = 'm(no5)', 'minor-dyad'

    slash = f"/{bass_name}" if root_pc != bass_pc else ''
    symbol = f"{NOTE_NAMES[root_pc]}{suffix}{slash}"
    intervals = []
    for s in range(NUM_STRINGS):
        f = frets[s]
        if f is None or f < 0 or f == SILENT:
            intervals.append(None)
        else:
            intervals.append(INTERVAL_LABELS[((OPEN_MIDI[s] + f) % 12 - root_pc + 12) % 12])
    return {'symbol': symbol, 'quality': quality, 'notes': unique_notes, 'intervals': intervals}
