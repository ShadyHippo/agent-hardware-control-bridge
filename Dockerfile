FROM python:3.12-alpine

LABEL org.opencontainers.image.title="agent-hardware-control-bridge" \
      org.opencontainers.image.source="https://github.com/ShadyHippo/agent-hardware-control-bridge" \
      org.opencontainers.image.description="Small safe hardware API for optical drives and Intel Arc B580 GPU wedge reset"

# Deliberately tiny: stdlib only, no compilers, no shells in the request path.
WORKDIR /app
COPY server.py /app/server.py

# Runs as root only because the device nodes are root:root. The container is
# given four device nodes and nothing else - no doughnut, no host paths.
USER root

ENV DRIVES=/dev/sr0,/dev/sr1,/dev/sr2,/dev/sr3
ENV LISTEN=0.0.0.0
ENV PORT=9000

EXPOSE 9000
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s \
  CMD python3 -c "import os,urllib.request,sys; r=urllib.request.Request('http://127.0.0.1:9000/health'); t=os.environ.get('OPTICAL_TOKEN',''); t and r.add_header('X-Optical-Token',t); sys.exit(0 if urllib.request.urlopen(r,timeout=2).status==200 else 1)"

CMD ["python3", "-u", "/app/server.py"]
