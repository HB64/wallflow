"""
fetch_models.py

Haalt tijdens de Docker-build de CLIP-modellen op voor het AI-filter
(app/clip_filter.py). Elk bestand staat vast op een revisie en een SHA-256;
klopt de checksum niet, dan faalt de build in plaats van een ander bestand
in de image te zetten.

Bron: https://huggingface.co/Xenova/clip-vit-base-patch32 (MIT-licentie).
"""

import hashlib
import os
import sys
import urllib.request
from pathlib import Path

REVISION = "6b7c523703ae26e39be4b03774966f8571c7f523"
BASE_URL = f"https://huggingface.co/Xenova/clip-vit-base-patch32/resolve/{REVISION}/"
DEST_DIR = Path(os.environ.get("MODEL_DIR", "/app/models"))

# (pad in de repository, bestandsnaam in de image, SHA-256)
FILES = [
    ("onnx/vision_model_quantized.onnx", "clip_vision_quantized.onnx",
     "583fd1110a514667812fee7d684952aaf82a99b959760c8d7dca7e0ab9839299"),
    ("onnx/text_model_quantized.onnx", "clip_text_quantized.onnx",
     "73baab855d406190da9faa498cfedf65f15cf309f4cc7385b7b032e6d08e5c3a"),
    ("tokenizer.json", "clip_tokenizer.json",
     "f7f3b7af117d467b58374797691a6438d3e6b9e9cef800dfd5dced7f697a90cd"),
]


def main():
    DEST_DIR.mkdir(parents=True, exist_ok=True)

    for repo_path, name, expected in FILES:
        data = urllib.request.urlopen(BASE_URL + repo_path, timeout=600).read()
        actual = hashlib.sha256(data).hexdigest()
        if actual != expected:
            sys.exit(f"Checksum klopt niet voor {name}: {actual}")
        (DEST_DIR / name).write_bytes(data)
        print(f"{name}: {len(data)} bytes, checksum ok")


if __name__ == "__main__":
    main()
