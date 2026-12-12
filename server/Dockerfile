FROM python:3.13-slim

WORKDIR /app

COPY requirements.txt /app/

RUN pip install --no-cache-dir -r requirements.txt

# CLIP-modellen voor het AI-filter (zie fetch_models.py; vastgezet op revisie + checksum).
COPY fetch_models.py /tmp/fetch_models.py
RUN python /tmp/fetch_models.py

COPY app/ /app/

CMD ["python", "main.py"]