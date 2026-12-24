# LLM broker plus one official model CLI, for subscription logins.
# The operator supplies the CLI binary and its published checksum. Nothing is downloaded here, and
# the CLI cannot update itself because the root filesystem is read-only.
ARG PYTHON_IMAGE
FROM ${PYTHON_IMAGE}

COPY requirements/gateway.txt /tmp/requirements.txt
RUN python -m pip install --no-cache-dir --no-compile --require-hashes --only-binary :all: \
        -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt \
    && python -c "import pathlib, site; pathlib.Path(site.getsitepackages()[0], 'police_archive.pth').write_text('/opt/app\n')"

ARG CLI_NAME
ARG CLI_SHA256
COPY --chown=0:0 --chmod=0755 vendor/${CLI_NAME} /usr/local/bin/${CLI_NAME}
RUN test -n "${CLI_SHA256}" \
    && echo "${CLI_SHA256}  /usr/local/bin/${CLI_NAME}" | sha256sum --check --strict

# /auth holds the CLI's own login on a named volume, which copies this ownership when first used.
RUN groupadd --gid 10006 llm \
    && useradd --uid 10006 --gid 10006 --no-create-home --home-dir /tmp llm \
    && mkdir -m 0700 /auth \
    && chown 10006:10006 /auth

COPY --chown=0:0 src/police_archive /opt/app/police_archive

USER 10006:10006
WORKDIR /
ENTRYPOINT ["python", "-I", "-m"]
CMD ["police_archive.llm.broker", "--help"]
