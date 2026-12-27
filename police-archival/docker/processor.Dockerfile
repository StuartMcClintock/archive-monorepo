# Offline document processor. Runs with no network and only reads quarantine.
ARG PYTHON_IMAGE
FROM ${PYTHON_IMAGE}

# Only the language data. The library that uses it is locked in requirements/processor.txt.
RUN apt-get update \
    && apt-get install --yes --no-install-recommends tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*

COPY requirements/processor.txt /tmp/requirements.txt
RUN python -m pip install --no-cache-dir --no-compile --require-hashes --only-binary :all: \
        -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt \
    && python -c "import pathlib, site; pathlib.Path(site.getsitepackages()[0], 'police_archive.pth').write_text('/opt/app\n')"

COPY --chown=0:0 src/police_archive /opt/app/police_archive

# Keep identical to collector.Dockerfile; see the note there.
RUN mkdir -p /data/archive /data/quarantine /data/staging/jobs /data/staging/results \
    && chown 10001:10001 /data/archive /data/quarantine /data/staging/jobs \
    && chown 10002:10002 /data/staging/results

USER 10002:10002
WORKDIR /
ENTRYPOINT ["python", "-I", "-m", "police_archive.processing.service"]
