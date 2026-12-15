# arb-radar in a container. Written by Roman Baranov.
# Build:  docker build -t arb-radar .
# Run:    docker run --rm -p 8000:8000 arb-radar            (demo, no network needed)
#         docker run --rm -p 8000:8000 arb-radar arb-radar serve --host 0.0.0.0 --port 8000
FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir .

# Run as a normal user. The tool only reads public data and needs no secrets.
RUN useradd --create-home radar
USER radar

EXPOSE 8000
CMD ["arb-radar", "serve", "--demo", "--host", "0.0.0.0", "--port", "8000"]
