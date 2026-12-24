# From ../images/pins.conf, through compose.yaml. No default, so that nothing is built on an unpinned image.
ARG PYTHON_IMAGE
FROM ${PYTHON_IMAGE}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PLAYWRIGHT_BROWSERS_PATH=/opt/browsers
WORKDIR /app
COPY requirements/browser.txt requirements.txt
RUN pip install --no-cache-dir -r requirements.txt \
 && playwright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/* \
 && chmod -R a+rX /opt/browsers
COPY services/common.py common.py
COPY services/browser browser
# The same URL rules as the agent, and nothing else from it.
COPY archiver/netguard.py archiver/netguard.py
USER 1000:1000
CMD ["python", "browser/server.py"]
