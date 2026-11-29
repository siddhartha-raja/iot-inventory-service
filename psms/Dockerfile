FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY common /app/common
COPY psms /app/psms

EXPOSE 8095

CMD ["uvicorn", "psms.app:app", "--host", "0.0.0.0", "--port", "8095"]
