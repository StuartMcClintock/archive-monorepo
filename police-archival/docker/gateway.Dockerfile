# Restricted network gateway. The API brokers and egress proxies use this image with other commands.
ARG PYTHON_IMAGE
FROM ${PYTHON_IMAGE}

COPY requirements/gateway.txt /tmp/requirements.txt
RUN python -m pip install --no-cache-dir --no-compile --require-hashes --only-binary :all: \
        -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt \
    && python -c "import pathlib, site; pathlib.Path(site.getsitepackages()[0], 'police_archive.pth').write_text('/opt/app\n')"

COPY --chown=0:0 src/police_archive /opt/app/police_archive

USER 10004:10004
WORKDIR /
ENTRYPOINT ["python", "-I", "-m"]
CMD ["police_archive.gateway.app"]
