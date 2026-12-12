FROM python:3.13-slim

WORKDIR /app

COPY requirements.txt /app/

RUN pip install --no-cache-dir -r requirements.txt

# CLIP-beeldmodel (89 MB, MIT) voor de optionele natuurfilter. Vastgezet op een
# vaste revisie en SHA-256, zodat een gewijzigd bestand de build laat falen.
RUN mkdir -p /app/models && python -c "import hashlib, urllib.request as u; d = u.urlopen('https://huggingface.co/Xenova/clip-vit-base-patch32/resolve/6b7c523703ae26e39be4b03774966f8571c7f523/onnx/vision_model_quantized.onnx', timeout=600).read(); assert hashlib.sha256(d).hexdigest() == '583fd1110a514667812fee7d684952aaf82a99b959760c8d7dca7e0ab9839299', 'checksum klopt niet'; open('/app/models/clip_vision_quantized.onnx', 'wb').write(d)"

COPY app/ /app/

CMD ["python", "main.py"]