FROM python:3.13-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt \
    && useradd --create-home --uid 10001 ecohawk

COPY manage.py ./
COPY ecohawk/ ./ecohawk/

USER ecohawk
CMD ["python", "manage.py", "runbot"]
