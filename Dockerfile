FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py .
COPY proxy/ proxy/

RUN useradd --create-home proxy && mkdir -p /app/data && chown -R proxy /app
USER proxy

EXPOSE 7080
CMD ["python", "main.py"]
