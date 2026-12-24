# Collector and agent. Has no route to the internet and holds no credentials.
ARG PYTHON_IMAGE
FROM ${PYTHON_IMAGE}

COPY requirements/collector.txt /tmp/requirements.txt
RUN python -m pip install --no-cache-dir --no-compile --require-hashes --only-binary :all: \
        -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt \
    && python -c "import pathlib, site; pathlib.Path(site.getsitepackages()[0], 'police_archive.pth').write_text('/opt/app\n')"

COPY --chown=0:0 src/police_archive /opt/app/police_archive

# A new named volume copies ownership from the first image that mounts it, so the collector and
# processor images must create these directories identically.
RUN mkdir -p /data/archive /data/quarantine /data/staging/jobs /data/staging/results \
    && chown 10001:10001 /data/archive /data/quarantine /data/staging/jobs \
    && chown 10002:10002 /data/staging/results

USER 10001:10001
WORKDIR /
ENTRYPOINT ["python", "-I", "-m", "police_archive.cli"]
CMD ["--help"]
