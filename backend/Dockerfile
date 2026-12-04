FROM python:3.12-slim

WORKDIR /app
COPY server.py ./server.py
COPY nvidia_nemotron ./nvidia_nemotron

# Fail the image build early if a model module has a syntax or import error.
RUN python -m compileall -q nvidia_nemotron && python -c "import nvidia_nemotron"

ENV PYTHONUNBUFFERED=1
EXPOSE 10000

CMD ["sh", "-c", "python server.py"]
