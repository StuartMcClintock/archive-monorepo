# Headless Chromium, which opens the source websites. See chromium.py for what it is told to do.
ARG PYTHON_IMAGE
FROM ${PYTHON_IMAGE}

# From Debian, whose signature is checked. The version is not fixed: rebuild often, because each release
# fixes security problems (docker compose build --no-cache browser).
RUN apt-get update \
    && apt-get install --yes --no-install-recommends chromium fonts-liberation \
    && rm -rf /var/lib/apt/lists/*

COPY requirements/gateway.txt /tmp/requirements.txt
RUN python -m pip install --no-cache-dir --no-compile --require-hashes --only-binary :all: \
        -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt \
    && python -c "import pathlib, site; pathlib.Path(site.getsitepackages()[0], 'police_archive.pth').write_text('/opt/app\n')"

COPY --chown=0:0 src/police_archive /opt/app/police_archive

RUN groupadd --gid 10009 browser \
    && useradd --uid 10009 --gid 10009 --no-create-home --home-dir /tmp browser

ENV CHROMIUM=/usr/bin/chromium HOME=/tmp
USER 10009:10009
WORKDIR /
ENTRYPOINT ["python", "-I", "-m"]
CMD ["police_archive.browser.service"]
