FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY common /app/common
COPY engine /app/engine
COPY traffic_generator.py /app/traffic_generator.py

EXPOSE 8094
CMD ["uvicorn", "engine.app:app", "--host", "0.0.0.0", "--port", "8094"]
