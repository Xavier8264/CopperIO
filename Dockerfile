ARG KICAD=10.0-full
FROM kicad/kicad:${KICAD}
ARG EXTRAS=[test]
USER root
RUN apt-get update && apt-get install -y --no-install-recommends python3-venv git && rm -rf /var/lib/apt/lists/*
RUN python3 -m venv --system-site-packages /opt/copperio
COPY . /src
RUN /opt/copperio/bin/pip install --no-cache-dir "/src$EXTRAS"
ENV PATH=/opt/copperio/bin:$PATH HOME=/tmp NUMBA_CACHE_DIR=/tmp/numba
WORKDIR /work
ENTRYPOINT ["copperio"]
