"""Stateful Beam Fretboard Tracker, high-certainty display stabilizer, and 21-template chord namer.

Exact 1-to-1 Python port of beam_decoder.js (https://blog.mgechev.com/assets/guitar-ml/beam_decoder.js).
"""

import math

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


def _prepare_beam_scores(frame_logits, onset_logits, offset_logits, pitch_logits, num_frames):
    """Combine fret logits, onset-guarded offset suppression, and soft pitch log-odds."""
    scores = [0.0] * (num_frames * NUM_STRINGS * 21)
    onset_probs = [0.0] * (num_frames * NUM_STRINGS)
    tmp = [0.0] * 21

    for t in range(num_frames):
        p_off = t * NUM_PITCHES
        for s in range(NUM_STRINGS):
            f_off = (t * NUM_STRINGS + s) * 21
            on_p = _sigmoid(onset_logits[t * NUM_STRINGS + s])
            onset_probs[t * NUM_STRINGS + s] = on_p
            off_p = _sigmoid(offset_logits[t * NUM_STRINGS + s]) if offset_logits is not None else 0
            release_pen = (BEAM_CFG['offsetPenalty'] * off_p
                           if off_p >= BEAM_CFG['offsetThreshold'] and on_p < BEAM_CFG['onsetGuardThreshold']
                           else 0)

            base_pitch = OPEN_MIDI[s] - GUITAR_MIN_MIDI
            for f in range(SILENT):
                v = frame_logits[f_off + f] - release_pen
                if pitch_logits is not None:
                    p_idx = min(NUM_PITCHES - 1, base_pitch + f)
                    v += BEAM_CFG['pitchLogitWeight'] * pitch_logits[p_off + p_idx]
                tmp[f] = v
            tmp[SILENT] = frame_logits[f_off + SILENT] + BEAM_CFG['silentLogitBias']
            _log_softmax21_into(tmp, 0, scores, f_off)
    return scores, onset_probs


def _enumerate_frame_voicings(scores, frame_base):
    """Prune 21^6 voicings per frame down to top-scoring acoustic chord candidates."""
    beam = [{'sc': 0, 'frets': []}]
    for s in range(NUM_STRINGS):
        row_off = frame_base + s * 21
        # Find top-K fret indices + always include SILENT
        idx = list(range(21))
        idx.sort(key=lambda f: -scores[row_off + f])  # stable, like JS Array.sort
        cands = idx[:BEAM_CFG['topKPerString']]
        if SILENT not in cands:
            cands.append(SILENT)

        nxt = []
        for item in beam:
            for fret in cands:
                nxt.append({'sc': item['sc'] + scores[row_off + fret], 'frets': item['frets'] + [fret]})
        nxt.sort(key=lambda x: -x['sc'])
        beam = nxt[:BEAM_CFG['maxCandidates']]
    return beam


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


def _transition_score(prev_hyp, frets, onset_probs, t_base):
    bonus = 0
    prev_pitches = {}
    for s in range(NUM_STRINGS):
        if prev_hyp['frets'][s] != SILENT:
            prev_pitches[OPEN_MIDI[s] + prev_hyp['frets'][s]] = s
    fretted_sum, fretted_n = 0, 0
    for s in range(NUM_STRINGS):
        f = frets[s]
        if f == SILENT:
            continue
        if 0 < f <= MAX_FRET:
            fretted_sum += f
            fretted_n += 1
        if f == prev_hyp['frets'][s]:
            bonus += BEAM_CFG['sameFretHoldBonus']
        else:
            prev_s = prev_pitches.get(OPEN_MIDI[s] + f)
            if prev_s is not None and prev_s != s and onset_probs[t_base + s] < BEAM_CFG['onsetGuardThreshold']:
                bonus -= BEAM_CFG['samePitchSwitchPenalty']
    new_center = prev_hyp['handCenter']
    if fretted_n > 0:
        mean_f = fretted_sum / fretted_n
        bonus -= BEAM_CFG['handMoveCost'] * abs(mean_f - prev_hyp['handCenter'])
        new_center = (1 - BEAM_CFG['handEmaAlpha']) * prev_hyp['handCenter'] + BEAM_CFG['handEmaAlpha'] * mean_f
    return bonus, new_center


def decode_beam_sequence(frame_logits, onset_logits, offset_logits, pitch_logits, num_frames, init_state=None):
    """Decode [T, 6, 21] logits via StatefulBeamFretboardTracker Viterbi beam search."""
    scores, onset_probs = _prepare_beam_scores(frame_logits, onset_logits, offset_logits, pitch_logits, num_frames)
    init_frets = ([SILENT if f < 0 else f for f in init_state['frets']]
                  if init_state is not None and init_state.get('frets') is not None
                  else [SILENT] * 6)
    hc = init_state.get('handCenter') if init_state is not None else None
    beam = [{'score': 0, 'frets': init_frets, 'handCenter': 3.0 if hc is None else hc}]
    backpointers = [None] * num_frames

    for t in range(num_frames):
        voicings = _enumerate_frame_voicings(scores, t * NUM_STRINGS * 21)
        erg_costs = [_voicing_ergonomic_cost(v['frets']) for v in voicings]
        candidates = {}

        for p in range(len(beam)):
            hyp = beam[p]
            for v in range(len(voicings)):
                sc, frets = voicings[v]['sc'], voicings[v]['frets']
                bonus, new_center = _transition_score(hyp, frets, onset_probs, t * NUM_STRINGS)
                tot = hyp['score'] + sc - erg_costs[v] + bonus
                key = ','.join(str(f) for f in frets)
                prev = candidates.get(key)
                if prev is None or tot > prev['tot']:
                    candidates[key] = {'tot': tot, 'newCenter': new_center, 'prevIdx': p, 'frets': frets}

        ranked = sorted(candidates.values(), key=lambda r: -r['tot'])[:BEAM_CFG['beamWidth']]
        max_sc = ranked[0]['tot']
        backpointers[t] = [{'prevIdx': r['prevIdx'], 'frets': r['frets'], 'handCenter': r['newCenter']} for r in ranked]
        beam = [{'score': r['tot'] - max_sc, 'frets': r['frets'], 'handCenter': r['newCenter']} for r in ranked]

    raw_frets = [None] * num_frames
    centers = [0.0] * num_frames
    cur = 0
    for t in range(num_frames - 1, -1, -1):
        bp = backpointers[t][cur]
        raw_frets[t] = bp['frets']
        centers[t] = bp['handCenter']
        cur = bp['prevIdx']
    return raw_frets, onset_probs, centers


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

    for t in range(num_frames):
        frame_probs = [_softmax21(frame_logits, (t * NUM_STRINGS + s) * 21) for s in range(NUM_STRINGS)]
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
