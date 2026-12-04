FROM python:3.12-slim

WORKDIR /app
COPY server.py ./server.py
COPY nvidia_nemotron ./nvidia_nemotron

ENV PYTHONUNBUFFERED=1
EXPOSE 10000

CMD ["sh", "-c", "python server.py"]
