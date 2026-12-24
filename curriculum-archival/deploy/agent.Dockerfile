# From ../images/pins.conf, through compose.yaml. No default, so that nothing is built on an unpinned image.
ARG PYTHON_IMAGE
FROM ${PYTHON_IMAGE} AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements/agent.txt requirements/agent.txt
RUN pip install --no-cache-dir -r requirements/agent.txt
COPY config/default.toml config/default.toml
COPY registry registry
COPY archiver archiver

FROM base AS test
COPY services/common.py services/common.py
COPY services/inference services/inference
COPY tests tests
USER 1000:1000
CMD ["python", "-m", "unittest", "-v"]

FROM base AS agent
USER 1000:1000
ENTRYPOINT ["python", "-m", "archiver"]
CMD ["--help"]
