FROM python:3.12-slim AS app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN useradd --system --create-home --uid 10001 binah
USER binah
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "binah.wsgi:application"]

FROM app AS tests
USER root
RUN pip install --no-cache-dir -r requirements-test.txt
USER binah
CMD ["pytest", "-q", "binah/tests"]

FROM app AS production
