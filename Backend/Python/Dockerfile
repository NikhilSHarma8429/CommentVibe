FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    OMP_NUM_THREADS=1 \
    MKL_NUM_THREADS=1 \
    HF_HUB_OFFLINE=1 \
    MODEL_DIR=/app/final_model

WORKDIR /app

# CPU-only PyTorch first (the default wheel bundles CUDA and is several GB larger)
COPY requirements.txt .
RUN pip install --no-cache-dir torch --index-url https://download.pytorch.org/whl/cpu \
 && pip install --no-cache-dir -r requirements.txt

COPY Server/ ./Server/

# The model is mounted read-only at /app/final_model by docker-compose.yml
RUN useradd --create-home --uid 10001 app
USER app

EXPOSE 8000
CMD ["uvicorn", "main:app", "--app-dir", "Server", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
