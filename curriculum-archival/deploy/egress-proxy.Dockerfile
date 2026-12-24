# From ../images/pins.conf, through compose.yaml. No default, so that nothing is built on an unpinned image.
ARG DEBIAN_IMAGE
FROM ${DEBIAN_IMAGE}
RUN apt-get update && apt-get install -y --no-install-recommends squid ca-certificates && rm -rf /var/lib/apt/lists/*
# llm-proxy uses the same image with another file; see compose.yaml.
ARG CONFIG=deploy/squid.conf
COPY ${CONFIG} /etc/squid/squid.conf
RUN squid -k parse -f /etc/squid/squid.conf
USER proxy
CMD ["squid", "-N", "-f", "/etc/squid/squid.conf"]
