# Runs police-archival's tests on the EC2 host. Holds the locked dependencies only; the code is mounted read-only from the release.
ARG PYTHON_IMAGE
FROM ${PYTHON_IMAGE}
COPY requirements/gateway.txt requirements/collector.txt requirements/processor.txt /tmp/requirements/
RUN python -m pip install --no-cache-dir --no-compile --require-hashes --only-binary :all: \
        -r /tmp/requirements/gateway.txt -r /tmp/requirements/collector.txt -r /tmp/requirements/processor.txt
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/work/src HOME=/tmp
USER 10008:10008
WORKDIR /work
CMD ["python", "-m", "unittest", "discover", "-s", "tests", "-t", "."]
