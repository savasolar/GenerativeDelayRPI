#!/usr/bin/env python3
"""CounterTune guitar-ml note service.

Uses the guitar-ml model exactly as wav_di_test.py --offline-clip runs it:
GuitarOnnxEngine(model_dir, intra_op_num_threads=3).analyze_clip(audio, sample_rate)
from onnx_engine.py / beam_decoder.py, unmodified. Each update analyzes the newest
2.0 s of CounterTune's dry guitar input. This file only (1) gets that audio from
CounterTune, (2) takes the MIDI note numbers out of analyze_clip's frames, and
(3) sends them back to CounterTune.

CounterTune connects to the Unix socket below. This service asks for audio when it
is ready, so it always gets the newest 2.0 s and old audio never piles up.

Messages (little-endian). Every message starts with: uint32 magic, uint32 type, uint32 payload bytes.
  service -> CounterTune  REQ_AUDIO (1): float32 seconds wanted
  CounterTune -> service  AUDIO     (3): int64 generation, int64 end sample, float64 sample rate,
                                         uint32 n, float32[n] samples (the newest n samples)
  service -> CounterTune  RESULT    (2): int64 generation, int64 window end sample,
                                         int64 checked-up-to sample, float32 model ms, float32 unused (0),
                                         uint32 count, count x (int32 midi, int32 sounding at end, int64 last heard sample)
Sample numbers count from CounterTune's last audio restart (the same clock cPdct uses).
"""

import argparse
import math
import os
import socket
import struct
import sys
import time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from beam_decoder import OPEN_MIDI, midi_to_name  # noqa: E402
from onnx_engine import GuitarOnnxEngine  # noqa: E402

MAGIC = 0x4C4D5443  # bytes "CTML"
REQ_AUDIO, RESULT, AUDIO = 1, 2, 3
HDR = struct.Struct("<III")

WINDOW_S = 2.0          # the model takes 2.0 s of audio
FPS = 50                # analyze_clip returns one reading every 20 ms (100 per 2.0 s)
RMS_GATE = 0.0025       # same gate as wav_di_test.py / live_demo.js
END_HOLDBACK_S = 0.25   # the last 0.25 s of a window is decided by the NEXT update (no future context yet)
OVERLAP_S = 0.05        # re-read 50 ms before that point, so nothing falls between updates
END_FRAMES = 5          # notes in the last 5 readings (100 ms) count as "still sounding"
SILENT_POLL_S = 0.10    # in silence, look again every 100 ms
ONSET_WAIT_S = 0.50     # sound just started: wait 500 ms so the first notes are well inside the window
MAX_PAYLOAD = 64 * 1024 * 1024


def log(msg):
    print(msg, flush=True)


def recv_exact(conn, n):
    buf = bytearray(n)
    view = memoryview(buf)
    got = 0
    while got < n:
        k = conn.recv_into(view[got:], n - got)
        if k == 0:
            raise ConnectionError("CounterTune closed the connection")
        got += k
    return bytes(buf)


def send_msg(conn, mtype, payload):
    conn.sendall(HDR.pack(MAGIC, mtype, len(payload)) + payload)


def recv_msg(conn):
    magic, mtype, size = HDR.unpack(recv_exact(conn, HDR.size))
    if magic != MAGIC or size > MAX_PAYLOAD:
        raise ConnectionError("bad message from CounterTune")
    return mtype, recv_exact(conn, size)


def send_result(conn, gen, end_sample, checked_sample, model_ms, notes):
    body = struct.pack("<qqqffI", gen, end_sample, checked_sample, model_ms, 0.0, len(notes))
    body += b"".join(struct.pack("<iiq", m, int(a), last) for m, (a, last) in sorted(notes.items()))
    send_msg(conn, RESULT, body)


def note_numbers(frames, start_sample, from_sample, sr):
    """Take the MIDI note numbers out of analyze_clip's frames.

    Each frame has 'frets' (one per string, -1 = silent). MIDI note = open-string note + fret,
    the same way wav_di_test.py prints them. Only frames from from_sample onward are used.
    Returns {midi: (still sounding at the end, last sample it was heard)}.
    """
    n = len(frames)
    first = max(0, min(n, int(math.floor((from_sample - start_sample) * FPS / sr))))
    notes = {}
    for t in range(first, n):
        at = start_sample + int(round(t * sr / FPS))
        for s, f in enumerate(frames[t]["frets"]):
            if f is not None and f >= 0:
                notes[OPEN_MIDI[s] + f] = (t >= n - END_FRAMES, at)
    return notes


def serve(conn, eng):
    gen_seen = None
    checked_prev = None   # sample up to which the previous update decided
    end_prev = None       # end of the previous update's window
    silent = True
    while True:
        t_ask = time.perf_counter()
        send_msg(conn, REQ_AUDIO, struct.pack("<f", WINDOW_S))
        mtype, body = recv_msg(conn)
        if mtype != AUDIO:
            raise ConnectionError(f"unexpected message type {mtype}")
        gen, end_sample, sr, n = struct.unpack_from("<qqdI", body, 0)
        audio = np.frombuffer(body, dtype="<f4", count=n, offset=struct.calcsize("<qqdI")).astype(np.float32)
        if gen != gen_seen:   # CounterTune restarted its audio: start over
            gen_seen, checked_prev, end_prev, silent = gen, None, None, True
            log(f"audio stream {gen}: {sr:.0f} Hz")
        win = int(round(sr * WINDOW_S))
        if n < win:
            audio = np.concatenate([np.zeros(win - n, np.float32), audio])
        audio = audio[-win:]
        start_sample = end_sample - win
        checked_sample = end_sample - int(round(END_HOLDBACK_S * sr))
        from_sample = start_sample if checked_prev is None else checked_prev - int(round(OVERLAP_S * sr))
        # If the previous update took longer than 2.0 s, the audio between the two windows
        # was never analyzed. Log how much.
        gap_ms = max(0.0, (start_sample - end_prev) * 1000.0 / sr) if end_prev is not None else 0.0
        from_sample = max(from_sample, start_sample)

        new_part = audio[from_sample - start_sample:]
        rms = float(np.sqrt(np.mean(new_part.astype(np.float64) ** 2))) if len(new_part) else 0.0
        if rms <= RMS_GATE:
            # Quiet since the last update: report "no notes" without running the model.
            send_result(conn, gen, end_sample, checked_sample, 0.0, {})
            checked_prev, end_prev, silent = checked_sample, end_sample, True
            time.sleep(SILENT_POLL_S)
            continue
        if silent:
            silent = False
            log(f"sound at {end_sample / sr:.2f} s (level {20 * math.log10(rms):.1f} dBFS)")
            time.sleep(ONSET_WAIT_S)   # let the new notes get well inside the 2.0 s window
            continue

        t0 = time.perf_counter()
        res = eng.analyze_clip(audio, sr)          # the model, exactly as wav_di_test.py --offline-clip
        model_ms = (time.perf_counter() - t0) * 1000.0
        notes = note_numbers(res["frames"], start_sample, from_sample, sr)
        send_result(conn, gen, end_sample, checked_sample, model_ms, notes)
        checked_prev, end_prev = checked_sample, end_sample
        text = " ".join(f"{m}:{midi_to_name(m)}{'*' if a else ''}" for m, (a, _) in sorted(notes.items())) or "-"
        log(f"update: audio {start_sample / sr:7.2f}-{end_sample / sr:7.2f} s  model {model_ms:5.0f} ms  "
            f"level {20 * math.log10(rms):5.1f} dBFS"
            f"{f'  GAP: {gap_ms:.0f} ms of audio not analyzed (update slower than 2.0 s)' if gap_ms > 0 else ''}"
            f"  notes [{text}]  (* = still sounding)")


def main():
    ap = argparse.ArgumentParser(description="CounterTune guitar-ml note service")
    ap.add_argument("--socket", default="/run/countertune-ml/ml.sock")
    ap.add_argument("--model-dir", default=os.path.dirname(os.path.abspath(__file__)))
    ap.add_argument("--threads", type=int, default=3)
    args = ap.parse_args()

    # Same model setup and warm-up as wav_di_test.py.
    eng = GuitarOnnxEngine(args.model_dir, intra_op_num_threads=args.threads)
    t0 = time.perf_counter()
    eng.ensure_loaded()
    log(f"models loaded in {(time.perf_counter() - t0) * 1000:.0f} ms from {args.model_dir}, {args.threads} threads")
    t0 = time.perf_counter()
    eng.infer_live_hop(np.zeros(int(44100 * WINDOW_S), dtype=np.float32), 44100, None)
    log(f"warm-up hop: {(time.perf_counter() - t0) * 1000:.1f} ms")

    if os.path.exists(args.socket):
        os.unlink(args.socket)
    os.makedirs(os.path.dirname(args.socket) or ".", exist_ok=True)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(args.socket)
    srv.listen(1)
    log(f"listening on {args.socket}")
    while True:
        conn, _ = srv.accept()
        log("CounterTune connected")
        try:
            serve(conn, eng)
        except (OSError, ConnectionError, struct.error) as e:
            log(f"CounterTune disconnected ({e})")
        finally:
            conn.close()


if __name__ == "__main__":
    main()