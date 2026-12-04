FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /srv
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app ./app
COPY seed.py ./seed.py
COPY docs-sample ./docs-sample

RUN useradd --system --uid 10001 appuser
USER 10001

EXPOSE 8080
CMD ["python", "-m", "app"]
