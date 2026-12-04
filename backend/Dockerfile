FROM python:3.12-slim

WORKDIR /app
COPY server.py ./server.py

ENV PYTHONUNBUFFERED=1
EXPOSE 10000

CMD ["sh", "-c", "python server.py"]