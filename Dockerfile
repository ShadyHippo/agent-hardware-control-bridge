FROM python:3.12-alpine

LABEL org.opencontainers.image.title="agent-hardware-control-bridge" \
      org.opencontainers.image.source="https://github.com/ShadyHippo/agent-hardware-control-bridge" \
      org.opencontainers.image.description="Small safe hardware API for optical drives and Intel Arc B580 GPU wedge reset"

# Deliberately tiny: stdlib only, no compilers, no shells in the request path.
# PCI config access (ReBAR restore) is implemented with pread/pwrite against
# sysfs, so no pciutils/setpci package is required.
WORKDIR /app
COPY server.py /app/server.py
RUN mkdir -p /var/lib/agent-hardware-control-bridge

# Runs as root because device/config/sysfs attributes are root-owned. The
# compose file is read_only:true with only /dev, PCI sysfs and the state
# volume mounted; there is no docker socket and no request-supplied path.
USER root

ENV LISTEN=0.0.0.0
ENV PORT=9000

EXPOSE 9000
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s \
  CMD python3 -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:9000/health',timeout=2).status==200 else 1)"

CMD ["python3", "-u", "/app/server.py"]
