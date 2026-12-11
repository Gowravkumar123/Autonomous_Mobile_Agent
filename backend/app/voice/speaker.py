"""
Speaker verification ("only MY voice"): a voiceprint of the user, compared with every
utterance, so other people talking nearby are ignored.

Model: WeSpeaker ResNet34 (VoxCeleb, CC-BY-4.0) as ONNX — 26 MB, CPU, no torch. Input is
Kaldi-style 80-band log-mel filterbanks (25 ms frames, 10 ms shift, mean-normalised);
output a 256-dim embedding. Same speaker -> high cosine similarity.

The voiceprint (average embedding of a few enrolment clips) is stored on the server per
owner; the raw enrolment audio is NOT kept.
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
from pathlib import Path
from typing import Optional

import numpy as np

log = logging.getLogger("agent.voice.speaker")

MODEL_URL = ("https://huggingface.co/Wespeaker/wespeaker-voxceleb-resnet34-LM/resolve/main/"
             "voxceleb_resnet34_LM.onnx")
MODEL_SHA256 = "7bb2f06e9df17cdf1ef14ee8a15ab08ed28e8d0ef5054ee135741560df2ec068"
RATE = 16000
MIN_MS = 700            # shorter clips give unreliable voiceprints (not checked)

_lock = threading.Lock()
_session = None


# ---------------------------------------------------------------------------- features
def _mel_bank(n_mels: int = 80, n_fft: int = 512, low: float = 20.0,
              high: float = RATE / 2) -> np.ndarray:
    def mel(f):
        return 1127.0 * np.log(1.0 + f / 700.0)
    mlo, mhi = mel(low), mel(high)
    centers = np.linspace(mlo, mhi, n_mels + 2)
    freqs = np.arange(n_fft // 2 + 1) * RATE / n_fft
    m = mel(freqs)
    bank = np.zeros((n_mels, n_fft // 2 + 1), dtype=np.float32)
    for i in range(n_mels):
        l, c, r = centers[i], centers[i + 1], centers[i + 2]
        up = (m - l) / (c - l)
        down = (r - m) / (r - c)
        bank[i] = np.maximum(0.0, np.minimum(up, down))
    return bank


_BANK = _mel_bank()


def fbank(pcm16: np.ndarray) -> np.ndarray:
    """Kaldi-like log-mel fbank (T, 80), mean-normalised over time."""
    x = pcm16.astype(np.float32)                    # int16 scale, as Kaldi/WeSpeaker use
    flen, shift = 400, 160
    if len(x) < flen:
        x = np.pad(x, (0, flen - len(x)))
    n = 1 + (len(x) - flen) // shift
    idx = np.arange(flen)[None, :] + shift * np.arange(n)[:, None]
    frames = x[idx]
    frames = frames - frames.mean(axis=1, keepdims=True)            # remove DC
    frames = np.concatenate([frames[:, :1] * (1 - 0.97),
                             frames[:, 1:] - 0.97 * frames[:, :-1]], axis=1)   # pre-emphasis
    win = (0.5 - 0.5 * np.cos(2 * np.pi * np.arange(flen) / (flen - 1))) ** 0.85  # povey
    spec = np.abs(np.fft.rfft(frames * win, n=512)) ** 2
    feats = np.log(np.maximum(spec @ _BANK.T, np.finfo(np.float32).eps))
    return (feats - feats.mean(axis=0, keepdims=True)).astype(np.float32)


# ---------------------------------------------------------------------------- model
def model_path() -> Path:
    from ..config import get_settings
    d = Path(get_settings().models_dir if hasattr(get_settings(), "models_dir") else "models")
    return d / "wespeaker_resnet34_LM.onnx"


def _ensure_model() -> Path:
    p = model_path()
    if p.is_file() and hashlib.sha256(p.read_bytes()).hexdigest() == MODEL_SHA256:
        return p
    import httpx
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".part")
    with httpx.stream("GET", MODEL_URL, follow_redirects=True, timeout=120) as r:
        r.raise_for_status()
        with open(tmp, "wb") as f:
            for chunk in r.iter_bytes():
                f.write(chunk)
    if hashlib.sha256(tmp.read_bytes()).hexdigest() != MODEL_SHA256:
        tmp.unlink(missing_ok=True)
        raise RuntimeError("speaker model failed its checksum — not used")
    tmp.replace(p)
    return p


def _model():
    global _session
    with _lock:
        if _session is None:
            import onnxruntime as ort
            _session = ort.InferenceSession(str(_ensure_model()),
                                            providers=["CPUExecutionProvider"])
        return _session


def embed(pcm: bytes) -> Optional[np.ndarray]:
    """256-dim unit voiceprint of 16 kHz PCM16 audio (None if too short)."""
    a = np.frombuffer(pcm, dtype=np.int16)
    if len(a) < RATE * MIN_MS // 1000:
        return None
    feats = fbank(a)[None, :, :]
    e = _model().run(None, {"feats": feats})[0][0]
    return e / (np.linalg.norm(e) + 1e-9)


def similarity(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.dot(a, b) / ((np.linalg.norm(a) + 1e-9) * (np.linalg.norm(b) + 1e-9)))


LONG_MS = 3000          # clips longer than this are also checked window by window
WIN_MS, HOP_MS = 1500, 500


def best_window(pcm: bytes, vp: np.ndarray, threshold: float) -> tuple[float, bytes | None]:
    """The user speaking OVER music or other talk: the room never goes quiet, so the
    command arrives inside one long clip whose overall similarity the other sound drags
    down (live: 8.4 s clips at 0.41 / 0.22 while YouTube played). Score 1.5 s windows;
    if some clearly match the user, return the best score and ONLY the audio around
    those windows (so the transcript isn't polluted by the other sound either)."""
    a = np.frombuffer(pcm, dtype=np.int16)
    win, hop = RATE * WIN_MS // 1000, RATE * HOP_MS // 1000
    if len(a) < RATE * LONG_MS // 1000:
        return -1.0, None
    scores = []
    for start in range(0, len(a) - win + 1, hop):
        e = embed(a[start:start + win].tobytes())
        scores.append((similarity(e, vp) if e is not None else -1.0, start))
    best = max(s for s, _ in scores)
    hits = [st for s, st in scores if s >= threshold]
    if not hits:
        return best, None
    pad = RATE * 300 // 1000
    lo, hi = max(0, hits[0] - pad), min(len(a), hits[-1] + win + pad)
    return best, a[lo:hi].tobytes()


# ---------------------------------------------------------------------------- store
class VoiceprintStore:
    """Per-owner voiceprints in a JSON file (only the 256 numbers; no audio)."""

    def __init__(self, path: Path):
        self.path = path
        self._data: dict = {}
        try:
            self._data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._data = {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self._data), encoding="utf-8")

    def get(self, owner: str) -> Optional[np.ndarray]:
        rec = self._data.get(owner)
        if not rec or rec.get("clips", 0) < 1:
            return None
        return np.asarray(rec["mean"], dtype=np.float32)

    def clips(self, owner: str) -> int:
        return int((self._data.get(owner) or {}).get("clips", 0))

    def add(self, owner: str, emb: np.ndarray) -> int:
        rec = self._data.get(owner) or {"mean": [0.0] * len(emb), "clips": 0}
        n = rec["clips"]
        mean = (np.asarray(rec["mean"], dtype=np.float32) * n + emb) / (n + 1)
        self._data[owner] = {"mean": [round(float(x), 6) for x in mean], "clips": n + 1}
        self._save()
        return n + 1

    def clear(self, owner: str) -> None:
        self._data.pop(owner, None)
        self._save()

    # Zoro has one owner: ONE voiceprint for the account, shared by every device they sign
    # in on (live: the desktop had a voiceprint, the phone answered anyone).
    ACCOUNT = "account"

    def account(self) -> str:
        """The account's key; a print made earlier on one device (stored under that
        device's id) is folded in the first time, so it protects every device at once."""
        if self.ACCOUNT not in self._data:
            old = [r for r in self._data.values()
                   if isinstance(r, dict) and r.get("clips", 0) >= 1]
            if old:
                n = sum(int(r["clips"]) for r in old)
                mean = sum(np.asarray(r["mean"], dtype=np.float32) * int(r["clips"])
                           for r in old) / n
                self._data = {self.ACCOUNT: {"mean": [round(float(x), 6) for x in mean],
                                             "clips": n}}
                self._save()
        return self.ACCOUNT

    def clear_all(self) -> None:
        """"Forget my voice": the account's print and any older per-device ones."""
        self._data = {}
        self._save()
