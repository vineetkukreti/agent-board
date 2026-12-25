FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y curl && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN mkdir -p /app/data

# Reachable from outside the container; docker-compose.yml limits it to this machine.
ENV BIND_HOST=0.0.0.0
EXPOSE 8001

CMD ["python", "run.py"]
