"""
make_clip_text_emb.py

Rekent de tekstvectoren van de omschrijvingen in app/clip_filter.py uit en
schrijft ze naar app/clip_text_emb.npy. Alleen nodig als je een omschrijving
wijzigt; hoort NIET in de Docker-image (alleen app/ wordt gekopieerd).

Gebruik (vanuit de map server/):
    pip install onnxruntime tokenizers numpy
    python tools/make_clip_text_emb.py <map met text_model_quantized.onnx en tokenizer.json>

Beide bestanden komen uit https://huggingface.co/Xenova/clip-vit-base-patch32
(onnx/text_model_quantized.onnx en tokenizer.json).
"""

import sys
from pathlib import Path

import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
import clip_filter  # noqa: E402


def main():
    model_dir = Path(sys.argv[1])
    tokenizer = Tokenizer.from_file(str(model_dir / "tokenizer.json"))
    tokenizer.no_padding()
    tokenizer.enable_truncation(77)
    session = ort.InferenceSession(str(model_dir / "text_model_quantized.onnx"), providers=["CPUExecutionProvider"])

    vectors = []
    for prompt in clip_filter.ALL_PROMPTS:
        ids = np.array([tokenizer.encode(prompt).ids], dtype=np.int64)
        vectors.append(session.run(None, {"input_ids": ids})[0][0])

    matrix = np.array(vectors, dtype=np.float32)
    matrix /= np.linalg.norm(matrix, axis=1, keepdims=True)
    np.save(clip_filter.TEXT_EMB_PATH, matrix)
    print(f"{len(matrix)} vectoren opgeslagen in {clip_filter.TEXT_EMB_PATH}")


if __name__ == "__main__":
    main()
