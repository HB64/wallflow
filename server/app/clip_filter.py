"""
clip_filter.py

AI-filter voor nieuw gedownloade afbeeldingen, met CLIP (OpenAI, MIT-licentie)
via ONNX Runtime op de CPU. Het model draait lokaal; er gaat niets naar buiten.

Werking: CLIP vergelijkt de afbeelding met korte omschrijvingen. De omschrijvingen
komen uit jouw eigen tags (te beheren in /ui):
  - gewenst   = de include-tags + een paar brede natuurcategorieen (NATURE_BASE)
  - ongewenst = de exclude-tags + een paar brede categorieen (OTHER_BASE)
De score (0.0 - 1.0) is het aandeel van de gewenste omschrijvingen in de totale
kansverdeling. Een prominent dier, gebouw of persoon geeft dus een lage score,
een landschap een hoge. De brede categorieen houden de scheiding scherp, ook
als de tags er maar deels op aansluiten.

De tekstvectoren van de omschrijvingen worden bij het eerste gebruik uitgerekend
(tekstmodel) en bewaard in CACHE_PATH; daarna wordt het tekstmodel alleen nog
geladen als er een nieuwe tag bij is gekomen.
"""

import os
import threading
from pathlib import Path

import numpy as np
import onnxruntime as ort
from PIL import Image

MODEL_DIR = Path(os.environ.get("CLIP_MODEL_DIR", "/app/models"))
VISION_MODEL = MODEL_DIR / "clip_vision_quantized.onnx"
TEXT_MODEL = MODEL_DIR / "clip_text_quantized.onnx"
TOKENIZER = MODEL_DIR / "clip_tokenizer.json"
CACHE_PATH = Path(os.environ.get("CLIP_CACHE_PATH", "/config/clip_text_cache.npz"))

TEMPLATE = "a photo of {}"

NATURE_BASE = [
    "a natural landscape",
    "mountains",
    "a forest",
    "the sea or a beach",
    "a lake or a river",
    "a desert",
    "a waterfall",
    "a meadow or a field",
    "the night sky with stars",
    "a sunset over nature",
]

OTHER_BASE = [
    "city or buildings",
    "person",
    "animal",
    "cow",
    "car or vehicle",
    "illustration or digital artwork",
    "3d render",
    "logo or text",
    "room interior",
    "screenshot",
    "food",
]

LOGIT_SCALE = 100.0
INPUT_SIZE = 224
_MEAN = np.array([0.48145466, 0.4578275, 0.40821073], dtype=np.float32)
_STD = np.array([0.26862954, 0.26130258, 0.27577711], dtype=np.float32)

_lock = threading.Lock()
_vision = None
_text = None        # (tokenizer, session), pas geladen als er iets uit te rekenen valt
_vectors = None     # omschrijving -> genormaliseerde tekstvector


def _load_vision():
    global _vision
    with _lock:
        if _vision is None:
            options = ort.SessionOptions()
            options.intra_op_num_threads = 1  # zuinig; er is geen haast
            _vision = ort.InferenceSession(str(VISION_MODEL), options, providers=["CPUExecutionProvider"])


def _load_cache() -> dict:
    global _vectors
    if _vectors is None:
        _vectors = {}
        if CACHE_PATH.exists():
            try:
                data = np.load(CACHE_PATH, allow_pickle=False)
                for prompt, vec in zip(data["prompts"].tolist(), data["vectors"]):
                    _vectors[prompt] = vec
            except Exception:
                _vectors = {}  # kapotte cache: gewoon opnieuw uitrekenen
    return _vectors


def _save_cache():
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = CACHE_PATH.with_suffix(".part.npz")
        np.savez(tmp, prompts=np.array(list(_vectors.keys())), vectors=np.array(list(_vectors.values())))
        tmp.replace(CACHE_PATH)
    except OSError:
        pass  # alleen een cache; volgende keer opnieuw uitrekenen


def _text_vectors(prompts: list) -> np.ndarray:
    """Tekstvectoren voor de omschrijvingen; rekent alleen de ontbrekende uit."""
    global _text
    with _lock:
        vectors = _load_cache()
        missing = [p for p in dict.fromkeys(prompts) if p not in vectors]

        if missing:
            if _text is None:
                from tokenizers import Tokenizer  # pas hier: alleen nodig bij nieuwe tags
                tokenizer = Tokenizer.from_file(str(TOKENIZER))
                tokenizer.no_padding()
                tokenizer.enable_truncation(77)
                session = ort.InferenceSession(str(TEXT_MODEL), providers=["CPUExecutionProvider"])
                _text = (tokenizer, session)

            tokenizer, session = _text
            for prompt in missing:
                ids = np.array([tokenizer.encode(prompt).ids], dtype=np.int64)
                vec = session.run(None, {"input_ids": ids})[0][0].astype(np.float32)
                vectors[prompt] = vec / np.linalg.norm(vec)
            _save_cache()

        return np.array([vectors[p] for p in prompts], dtype=np.float32)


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


def _prompts(include_tags, exclude_tags):
    """(gewenste, ongewenste) omschrijvingen, zonder dubbelen."""
    wanted = list(dict.fromkeys(NATURE_BASE + list(include_tags)))
    unwanted = [t for t in dict.fromkeys(OTHER_BASE + list(exclude_tags)) if t not in wanted]
    return wanted, unwanted


def score(path, include_tags, exclude_tags):
    """
    Geeft (score, beste_match). score: 0.0 (zeker ongewenst) tot 1.0 (zeker
    gewenst). beste_match: de tag/categorie die het best bij de afbeelding past,
    handig om te zien waarom iets is afgekeurd.
    """
    _load_vision()
    wanted, unwanted = _prompts(include_tags, exclude_tags)
    names = wanted + unwanted
    matrix = _text_vectors([TEMPLATE.format(n) for n in names])

    emb = _vision.run(None, {"pixel_values": _preprocess(path)})[0][0]
    emb = emb / np.linalg.norm(emb)

    logits = LOGIT_SCALE * (matrix @ emb)
    probs = np.exp(logits - logits.max())
    probs /= probs.sum()
    return float(probs[: len(wanted)].sum()), names[int(probs.argmax())]
