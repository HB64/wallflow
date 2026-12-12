"""
clip_filter.py

Beoordeelt of een afbeelding op een natuurfoto lijkt, met CLIP (OpenAI,
MIT-licentie) via ONNX Runtime op de CPU. Het model draait lokaal; er gaat
niets naar buiten.

Werking: CLIP vergelijkt de afbeelding met korte omschrijvingen. De score is
het aandeel (0.0 - 1.0) van de omschrijvingen uit NATURE_PROMPTS in de
totale kansverdeling over NATURE_PROMPTS + OTHER_PROMPTS. Een prominent dier,
gebouw of persoon geeft dus een lage score, een landschap een hoge.

De tekstvectoren van de omschrijvingen staan vooraf uitgerekend in
clip_text_emb.npy (volgorde: NATURE_PROMPTS, dan OTHER_PROMPTS), zodat het
tekstmodel niet in de image hoeft. Wijzig je een omschrijving, genereer dat
bestand dan opnieuw met tools/make_clip_text_emb.py.
"""

import os
import threading
from pathlib import Path

import numpy as np
import onnxruntime as ort
from PIL import Image

MODEL_PATH = Path(os.environ.get("CLIP_MODEL_PATH", "/app/models/clip_vision_quantized.onnx"))
TEXT_EMB_PATH = Path(__file__).with_name("clip_text_emb.npy")

NATURE_PROMPTS = [
    "a photo of a natural landscape",
    "a photo of mountains",
    "a photo of a forest",
    "a photo of the sea or a beach",
    "a photo of a lake or a river",
    "a photo of a desert",
    "a photo of a waterfall",
    "a photo of a meadow or a field",
    "a photo of the night sky with stars",
    "a photo of a sunset over nature",
]

OTHER_PROMPTS = [
    "a photo of a city or buildings",
    "a photo of a person",
    "a photo of an animal",
    "a photo of a cow",
    "a photo of a car or a vehicle",
    "an illustration or digital artwork",
    "a 3d render",
    "a logo or text",
    "a photo of a room interior",
    "a screenshot",
    "a photo of food",
]

ALL_PROMPTS = NATURE_PROMPTS + OTHER_PROMPTS

LOGIT_SCALE = 100.0
INPUT_SIZE = 224
_MEAN = np.array([0.48145466, 0.4578275, 0.40821073], dtype=np.float32)
_STD = np.array([0.26862954, 0.26130258, 0.27577711], dtype=np.float32)

_lock = threading.Lock()
_session = None
_text_emb = None


def _load():
    """Laadt model en tekstvectoren bij het eerste gebruik (niet bij opstarten)."""
    global _session, _text_emb
    with _lock:
        if _session is not None:
            return

        text_emb = np.load(TEXT_EMB_PATH).astype(np.float32)
        if text_emb.shape != (len(ALL_PROMPTS), 512):
            raise RuntimeError(
                "clip_text_emb.npy past niet bij de omschrijvingen in clip_filter.py - "
                "genereer het opnieuw met tools/make_clip_text_emb.py"
            )

        options = ort.SessionOptions()
        options.intra_op_num_threads = 1  # zuinig; er is geen haast
        session = ort.InferenceSession(str(MODEL_PATH), options, providers=["CPUExecutionProvider"])

        _text_emb = text_emb
        _session = session


def _preprocess(path) -> np.ndarray:
    """Zoals CLIP: korte zijde naar 224, bicubic, middenuitsnede, normaliseren."""
    with Image.open(path) as im:
        im = im.convert("RGB")
        w, h = im.size
        scale = INPUT_SIZE / min(w, h)
        im = im.resize((max(INPUT_SIZE, round(w * scale)), max(INPUT_SIZE, round(h * scale))), Image.BICUBIC)
        w, h = im.size
        left = (w - INPUT_SIZE) // 2
        top = (h - INPUT_SIZE) // 2
        im = im.crop((left, top, left + INPUT_SIZE, top + INPUT_SIZE))
        arr = (np.asarray(im, dtype=np.float32) / 255.0 - _MEAN) / _STD
    return arr.transpose(2, 0, 1)[None]


def nature_score(path) -> float:
    """Geeft 0.0 (zeker geen natuur) tot 1.0 (zeker natuur) voor het bestand."""
    _load()
    emb = _session.run(None, {"pixel_values": _preprocess(path)})[0][0]
    emb = emb / np.linalg.norm(emb)
    logits = LOGIT_SCALE * (_text_emb @ emb)
    probs = np.exp(logits - logits.max())
    probs /= probs.sum()
    return float(probs[: len(NATURE_PROMPTS)].sum())
