# From ../images/pins.conf, through compose.yaml. No default, so that nothing is built on an unpinned image.
ARG PYTHON_IMAGE
FROM ${PYTHON_IMAGE}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl ca-certificates default-jre-headless ghostscript \
      tesseract-ocr tesseract-ocr-eng tesseract-ocr-spa tesseract-ocr-osd libgl1 libglib2.0-0 \
 && rm -rf /var/lib/apt/lists/*

# Tika. The published checksum catches a damaged download. To guard against a replaced one, set TIKA_SHA512 in .env.
ARG TIKA_VERSION=3.2.3
ARG TIKA_SHA512=
RUN set -eu; mkdir -p /opt/tika; cd /opt/tika; \
    base="https://archive.apache.org/dist/tika/${TIKA_VERSION}/tika-app-${TIKA_VERSION}.jar"; \
    curl -fsSL -o tika-app.jar "$base"; \
    wanted="${TIKA_SHA512:-$(curl -fsSL "$base.sha512" | tr -d ' \n' | grep -oiE '[0-9a-f]{128}' | head -1)}"; \
    test -n "$wanted"; echo "$wanted  tika-app.jar" | tr 'A-F' 'a-f' | sha512sum -c -
ENV TIKA_VERSION=${TIKA_VERSION}

WORKDIR /app
COPY requirements/converter.txt requirements.txt
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu torch torchvision \
 && pip install --no-cache-dir -r requirements.txt
# Models are fetched while building, because the running container has no network.
ENV DOCLING_ARTIFACTS_PATH=/opt/docling-models
RUN docling-tools models download layout tableformer -o "$DOCLING_ARTIFACTS_PATH" && chmod -R a+rX "$DOCLING_ARTIFACTS_PATH"
ENV HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 OMP_NUM_THREADS=2

COPY services/common.py common.py
COPY services/converter converter
USER 1000:1000
CMD ["python", "converter/server.py"]
