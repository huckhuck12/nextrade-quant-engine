FROM python:3.11-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
RUN pip install nautilus_trader==1.221.0 pyyaml websocket-client==1.8.0
WORKDIR /app
COPY app /app/app
COPY research /app/research
COPY config /app/config
CMD ["python", "-m", "app.main", "--mode", "paper"]
