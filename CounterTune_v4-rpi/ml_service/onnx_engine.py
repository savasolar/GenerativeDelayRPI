"""ONNX engine running Basic Pitch (225 KB) + guitar-ml 2D Harmonic-Axial INT8 (23.8 MB).

Exact 1-to-1 Python port of onnx_engine.js (https://blog.mgechev.com/assets/guitar-ml/onnx_engine.js).
Only dependencies: numpy, onnxruntime.
"""

import math
import os
import time

import numpy as np
import onnxruntime as ort

from beam_decoder import decode_beam_and_stabilize

BP_SR = 22050
BP_WIN = 43844
HCQT_SR = 25600
HCQT_WIN = 51200
NUM_FRAMES = 100
NUM_STRINGS = 6
NUM_PITCHES = 49
LIVE_TAIL_FRAMES = 16  # 320 ms tail for smooth beam & stabilizer continuity
GUITAR_BP_OFFSET = 19  # A0 (MIDI 21) -> E2 (MIDI 40)


def _js_round(x):
    """JavaScript Math.round: nearest integer, halves toward +infinity."""
    return math.floor(x + 0.5)


def resample_linear_scalar(inp, src_rate, dst_rate, target_len=None):
    """Reference scalar transcription of resampleLinear (onnx_engine.js lines 39-78), for parity checks."""
    inp = np.asarray(inp, dtype=np.float32)
    ratio = src_rate / dst_rate
    out_len = target_len if target_len is not None else max(1, _js_round(len(inp) / ratio))
    out = np.zeros(out_len, dtype=np.float32)
    last = len(inp) - 1
    if last < 0:
        return out

    if ratio > 1.05:
        cutoff = 0.92 / ratio
        half_span = min(12, max(6, math.ceil(4 * ratio)))
        for i in range(out_len):
            center = i * ratio
            start = max(0, math.ceil(center - half_span))
            end = min(last, math.floor(center + half_span))
            acc = 0.0
            w_sum = 0.0
            for k in range(start, end + 1):
                dx = k - center
                win = 0.5 * (1 + math.cos((math.pi * dx) / half_span))
                x = math.pi * cutoff * dx
                sinc = 1.0 if abs(x) < 1e-6 else math.sin(x) / x
                w = win * sinc
                acc += inp[k].item() * w
                w_sum += w
            if w_sum > 1e-8:
                out[i] = acc / w_sum
            else:
                v = inp[min(last, _js_round(center))]
                out[i] = v if v else 0
        return out

    for i in range(out_len):
        pos = i * ratio
        idx = math.floor(pos)
        if idx >= last:
            out[i] = inp[last] if inp[last] else 0
            continue
        frac = pos - idx
        out[i] = inp[idx].item() * (1 - frac) + inp[idx + 1].item() * frac
    return out


def resample_linear(inp, src_rate, dst_rate, target_len=None):
    """Anti-aliased Hann-windowed sinc resampler (onnx_engine.js lines 39-78), vectorized with NumPy."""
    inp = np.asarray(inp, dtype=np.float32)
    ratio = src_rate / dst_rate
    out_len = target_len if target_len is not None else max(1, _js_round(len(inp) / ratio))
    out = np.zeros(out_len, dtype=np.float32)
    last = len(inp) - 1
    if last < 0:
        return out
    x64 = inp.astype(np.float64)

    # When downsampling significantly, apply a lightweight Hann-windowed sinc low-pass filter
    if ratio > 1.05:
        cutoff = 0.92 / ratio
        half_span = min(12, max(6, math.ceil(4 * ratio)))
        center = np.arange(out_len, dtype=np.float64) * ratio
        start = np.maximum(0, np.ceil(center - half_span)).astype(np.int64)
        end = np.minimum(last, np.floor(center + half_span)).astype(np.int64)
        n_taps = int(2 * half_span + 3)
        k = start[:, None] + np.arange(n_taps, dtype=np.int64)[None, :]
        valid = (k <= end[:, None]) & (k <= last)
        kc = np.minimum(k, last)
        dx = kc - center[:, None]
        win = 0.5 * (1 + np.cos((np.pi * dx) / half_span))
        xx = np.pi * cutoff * dx
        small = np.abs(xx) < 1e-6
        sinc = np.where(small, 1.0, np.sin(xx) / np.where(small, 1.0, xx))
        w = np.where(valid, win * sinc, 0.0)
        # Sum in tap order k = start..end, same order as the JS inner loop.
        acc = np.sum(x64[kc] * w, axis=1)
        w_sum = np.sum(w, axis=1)
        fb = x64[np.minimum(last, np.floor(center + 0.5).astype(np.int64))]
        fb = np.where(fb == 0, 0.0, fb)  # JS "|| 0"
        out[:] = np.where(w_sum > 1e-8, acc / np.where(w_sum > 1e-8, w_sum, 1.0), fb)
        return out

    pos = np.arange(out_len, dtype=np.float64) * ratio
    idx = np.floor(pos).astype(np.int64)
    tail = idx >= last
    idx_c = np.minimum(idx, max(last - 1, 0))
    frac = pos - idx
    lin = x64[idx_c] * (1 - frac) + x64[np.minimum(idx_c + 1, last)] * frac
    lastv = x64[last] if x64[last] else 0.0
    out[:] = np.where(tail, lastv, lin)
    return out


def align_basic_pitch_scalar(notes_data, onsets_data, src_frames):
    """Reference scalar transcription of alignBasicPitch (onnx_engine.js lines 81-97)."""
    out = np.zeros(NUM_FRAMES * 98, dtype=np.float32)
    for t in range(NUM_FRAMES):
        src_pos = (t / (NUM_FRAMES - 1)) * (src_frames - 1)
        i0 = math.floor(src_pos)
        i1 = min(src_frames - 1, i0 + 1)
        f = src_pos - i0
        dst_base = t * 98
        s0 = i0 * 88 + GUITAR_BP_OFFSET
        s1 = i1 * 88 + GUITAR_BP_OFFSET
        for p in range(NUM_PITCHES):
            out[dst_base + p] = notes_data[s0 + p].item() * (1 - f) + notes_data[s1 + p].item() * f
            out[dst_base + NUM_PITCHES + p] = onsets_data[s0 + p].item() * (1 - f) + onsets_data[s1 + p].item() * f
    return out


def align_basic_pitch(notes_data, onsets_data, src_frames):
    """Slice & align Basic Pitch [172, 88] notes+onsets into [100, 98] guitar features (vectorized)."""
    t = np.arange(NUM_FRAMES, dtype=np.float64)
    src_pos = (t / (NUM_FRAMES - 1)) * (src_frames - 1)
    i0 = np.floor(src_pos).astype(np.int64)
    i1 = np.minimum(src_frames - 1, i0 + 1)
    f = (src_pos - i0)[:, None]
    notes = np.asarray(notes_data, dtype=np.float64).reshape(-1, 88)[:, GUITAR_BP_OFFSET:GUITAR_BP_OFFSET + NUM_PITCHES]
    onsets = np.asarray(onsets_data, dtype=np.float64).reshape(-1, 88)[:, GUITAR_BP_OFFSET:GUITAR_BP_OFFSET + NUM_PITCHES]
    out = np.empty((NUM_FRAMES, 98), dtype=np.float32)
    out[:, :NUM_PITCHES] = notes[i0] * (1 - f) + notes[i1] * f
    out[:, NUM_PITCHES:] = onsets[i0] * (1 - f) + onsets[i1] * f
    return out.reshape(-1)


def _build_window_weights(num_frames):
    """Linear ramp weight (0.5 at window edges -> 1.0 in center) for seamless 50%-overlap logit blending."""
    w = np.zeros(num_frames, dtype=np.float32)
    half = num_frames // 2
    for i in range(num_frames):
        dist_edge = min(i, num_frames - 1 - i)
        w[i] = 0.5 + 0.5 * min(1, dist_edge / (half - 1)) if half > 1 else 1.0
    return w


def _now_ms():
    return time.perf_counter() * 1000.0


class GuitarOnnxEngine:
    def __init__(self, model_dir=".", intra_op_num_threads=1):
        self.model_dir = model_dir
        self.intra_op_num_threads = intra_op_num_threads
        self.bp_sess = None
        self.model_sess = None

    def ensure_loaded(self):
        if self.bp_sess is not None and self.model_sess is not None:
            return
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = self.intra_op_num_threads
        self.bp_sess = ort.InferenceSession(os.path.join(self.model_dir, "basic_pitch.onnx"), opts,
                                            providers=["CPUExecutionProvider"])
        self.model_sess = ort.InferenceSession(os.path.join(self.model_dir, "guitar_v9_int8.onnx"), opts,
                                               providers=["CPUExecutionProvider"])

    def infer_raw_logits(self, mono_audio, sample_rate):
        """Run raw Basic Pitch + Harmonic-Axial ONNX inference on one 2.0 s audio window -> raw logits."""
        self.ensure_loaded()
        mono_audio = np.asarray(mono_audio, dtype=np.float32)
        t0 = _now_ms()
        wav22k = resample_linear(mono_audio, sample_rate, BP_SR, BP_WIN)
        wav25k6 = resample_linear(mono_audio, sample_rate, HCQT_SR, HCQT_WIN)
        t1 = _now_ms()

        bp_input = wav22k.reshape(1, BP_WIN, 1).astype(np.float32)
        bp_out = self.bp_sess.run(["StatefulPartitionedCall:1", "StatefulPartitionedCall:2"],
                                  {"serving_default_input_2:0": bp_input})
        notes, onsets = bp_out
        t2 = _now_ms()
        bp_features = align_basic_pitch(notes.reshape(-1), onsets.reshape(-1), notes.shape[1])
        t3 = _now_ms()

        model_out = self.model_sess.run(
            ["frame_logits", "onset_logits", "offset_logits", "pitch_logits"],
            {
                "wav_25k6": wav25k6.reshape(1, HCQT_WIN).astype(np.float32),
                "bp_features": bp_features.reshape(1, NUM_FRAMES, 98).astype(np.float32),
            },
        )
        t4 = _now_ms()

        return {
            "frameLogits": np.asarray(model_out[0], dtype=np.float32).reshape(-1),
            "onsetLogits": np.asarray(model_out[1], dtype=np.float32).reshape(-1),
            "offsetLogits": np.asarray(model_out[2], dtype=np.float32).reshape(-1) if model_out[2] is not None else None,
            "pitchLogits": np.asarray(model_out[3], dtype=np.float32).reshape(-1),
            "ms": t4 - t0,
            "timing": {"resample_ms": t1 - t0, "bp_ms": t2 - t1, "align_ms": t3 - t2, "v9_ms": t4 - t3},
        }

    def infer_live_hop(self, mono_audio, sample_rate, prev_state=None):
        """Run live hop inference on a rolling 2.0 s buffer, decoding the 320 ms tail with persistent state."""
        raw = self.infer_raw_logits(mono_audio, sample_rate)
        td0 = _now_ms()
        start_t = max(0, NUM_FRAMES - LIVE_TAIL_FRAMES)
        tail_len = NUM_FRAMES - start_t
        off = raw["offsetLogits"]
        frames = decode_beam_and_stabilize(
            raw["frameLogits"][start_t * NUM_STRINGS * 21:],
            raw["onsetLogits"][start_t * NUM_STRINGS:],
            off[start_t * NUM_STRINGS:] if off is not None else None,
            raw["pitchLogits"][start_t * NUM_PITCHES:],
            tail_len,
            {"prevState": prev_state, "minStableFrames": 2},
        )
        td1 = _now_ms()
        # Use penultimate frame (20 ms lookahead) matching src/guitar_ml/live/engine.py
        pick = max(0, len(frames) - 2)
        timing = dict(raw["timing"])
        timing["decode_ms"] = td1 - td0
        timing["total_ms"] = td1 - (td0 - raw["ms"])
        return {"frame": frames[pick], "frames": frames, "ms": raw["ms"], "timing": timing, "raw": raw}

    def infer_window(self, mono_audio, sample_rate, prev_state=None):
        """Backwards-compatible single-window decode helper."""
        raw = self.infer_raw_logits(mono_audio, sample_rate)
        frames = decode_beam_and_stabilize(
            raw["frameLogits"], raw["onsetLogits"], raw["offsetLogits"], raw["pitchLogits"], NUM_FRAMES,
            {"prevState": prev_state, "minStableFrames": 6},
        )
        return {"frames": frames, "ms": raw["ms"]}

    def analyze_clip(self, mono, sample_rate, on_progress=None):
        """Analyze a clip with 50%-overlap ramp-blended 2.0 s windows and ONE continuous beam+stabilizer pass."""
        mono = np.asarray(mono, dtype=np.float32)
        sr = sample_rate
        duration = len(mono) / sr
        total_frames = max(NUM_FRAMES, _js_round(duration * 50))
        win_samples = _js_round(sr * 2.0)
        stride_frames = NUM_FRAMES // 2  # 1.0 s stride (50% overlap)

        starts = list(range(0, max(0, total_frames - NUM_FRAMES) + 1, stride_frames))
        if starts[-1] + NUM_FRAMES < total_frames:
            starts.append(max(0, total_frames - NUM_FRAMES))

        f_sum = np.zeros(total_frames * NUM_STRINGS * 21, dtype=np.float64)
        on_sum = np.zeros(total_frames * NUM_STRINGS, dtype=np.float64)
        off_sum = np.zeros(total_frames * NUM_STRINGS, dtype=np.float64)
        p_sum = np.zeros(total_frames * NUM_PITCHES, dtype=np.float64)
        w_sum = np.zeros(total_frames, dtype=np.float64)
        win_weights = _build_window_weights(NUM_FRAMES)
        has_offset = False
        total_ms = 0.0

        for idx, start_frame in enumerate(starts):
            if on_progress:
                on_progress(f"Running ONNX inference ({idx + 1}/{len(starts)})...")
            start_sample = _js_round((start_frame / 50) * sr)
            sl = np.zeros(win_samples, dtype=np.float32)
            end_sample = min(len(mono), start_sample + win_samples)
            if start_sample < len(mono):
                sl[:end_sample - start_sample] = mono[start_sample:end_sample]

            raw = self.infer_raw_logits(sl, sr)
            total_ms += raw["ms"]
            if raw["offsetLogits"] is not None:
                has_offset = True

            for t in range(NUM_FRAMES):
                g_t = start_frame + t
                if g_t >= total_frames:
                    break
                w = win_weights[t].item()
                w_sum[g_t] += w
                fs, fd = t * NUM_STRINGS * 21, g_t * NUM_STRINGS * 21
                f_sum[fd:fd + NUM_STRINGS * 21] += raw["frameLogits"][fs:fs + NUM_STRINGS * 21] * w
                ss, sd = t * NUM_STRINGS, g_t * NUM_STRINGS
                on_sum[sd:sd + NUM_STRINGS] += raw["onsetLogits"][ss:ss + NUM_STRINGS] * w
                if raw["offsetLogits"] is not None:
                    off_sum[sd:sd + NUM_STRINGS] += raw["offsetLogits"][ss:ss + NUM_STRINGS] * w
                ps, pd = t * NUM_PITCHES, g_t * NUM_PITCHES
                p_sum[pd:pd + NUM_PITCHES] += raw["pitchLogits"][ps:ps + NUM_PITCHES] * w

        # JS accumulates into Float32Arrays; round the sums to float32 to match.
        f_sum = f_sum.astype(np.float32)
        on_sum = on_sum.astype(np.float32)
        off_sum = off_sum.astype(np.float32)
        p_sum = p_sum.astype(np.float32)
        w_sum = w_sum.astype(np.float32)
        for t in range(total_frames):
            inv = np.float32(1 / max(w_sum[t].item(), 1e-6))
            fd = t * NUM_STRINGS * 21
            f_sum[fd:fd + NUM_STRINGS * 21] *= inv
            sd = t * NUM_STRINGS
            on_sum[sd:sd + NUM_STRINGS] *= inv
            if has_offset:
                off_sum[sd:sd + NUM_STRINGS] *= inv
            pd = t * NUM_PITCHES
            p_sum[pd:pd + NUM_PITCHES] *= inv

        frames = decode_beam_and_stabilize(f_sum, on_sum, off_sum if has_offset else None, p_sum, total_frames,
                                          {"minStableFrames": 6})
        return {
            "frames": frames,
            "fps": 50,
            "durationSec": duration,
            "avgWindowMs": total_ms / len(starts),
            "totalMs": total_ms,
        }
