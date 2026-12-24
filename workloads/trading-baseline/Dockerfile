# Recipe only: CPU stage image for the stage-1 trading baseline (ridge or LightGBM).
# The base is an owner-supplied, digest-pinned official Python 3.12 image on Debian bookworm.
# There is no default. libgomp1, which LightGBM loads, comes from a Debian snapshot pinned by an
# owner-supplied timestamp; wheels come from requirements.lock with --require-hashes. No data and
# no model is in the image, and it needs no network at run time. See README.md.
#
# Build from the repository root (the context is cut down by Dockerfile.dockerignore):
#   docker build --platform linux/amd64 -f workloads/trading-baseline/Dockerfile \
#     --build-arg BASELINE_PYTHON_BASE=<name@sha256:64 hex> \
#     --build-arg DEBIAN_SNAPSHOT=<YYYYMMDDTHHMMSSZ> .
ARG BASELINE_PYTHON_BASE
FROM --platform=linux/amd64 ${BASELINE_PYTHON_BASE}
ARG BASELINE_PYTHON_BASE
ARG DEBIAN_SNAPSHOT
USER root
RUN printf '%s' "$BASELINE_PYTHON_BASE" | grep -Eq '^[a-z0-9][a-z0-9./_-]*@sha256:[a-f0-9]{64}$' \
 && printf '%s' "$DEBIAN_SNAPSHOT" | grep -Eq '^[0-9]{8}T[0-9]{6}Z$' \
 && test "$(uname -m)" = x86_64 \
 && grep -q '^VERSION_CODENAME=bookworm$' /etc/os-release \
 && /usr/local/bin/python3 -I -c 'import sys; assert sys.version_info[:2] == (3, 12)' \
 && rm -f /etc/apt/sources.list.d/* \
 && printf 'deb http://snapshot.debian.org/archive/debian/%s bookworm main\n' "$DEBIAN_SNAPSHOT" \
      > /etc/apt/sources.list \
 && apt-get -o Acquire::Check-Valid-Until=false update \
 && apt-get install -y --no-install-recommends libgomp1 \
 && rm -rf /var/lib/apt/lists/* /var/cache/apt/* \
 && mkdir -p /tessera/bin /tessera/lib /tessera/work \
 && chown 65532:65532 /tessera/work
COPY workloads/trading-baseline/requirements.lock /tmp/requirements.lock
RUN /usr/local/bin/python3 -m pip install --no-cache-dir --disable-pip-version-check \
      --require-hashes --only-binary=:all: --no-deps -r /tmp/requirements.lock \
 && rm -rf /tmp/requirements.lock /root/.cache
COPY workloads/trading-baseline/run /tessera/bin/run
COPY workloads/trading-baseline/entry.py /tessera/lib/entry.py
COPY src/tessera_stats /tessera/lib/tessera_stats
COPY packages/tessera-trading-forecast/src/tessera_trading_forecast /tessera/lib/tessera_trading_forecast
RUN chmod 0555 /tessera/bin/run && chmod -R a+rX /tessera/lib \
 && /usr/local/bin/python3 -I -c 'import lightgbm' && /tessera/bin/run --help >/dev/null
ENV PYTHONDONTWRITEBYTECODE=1
WORKDIR /tessera/work
USER 65532:65532
ENTRYPOINT ["/tessera/bin/run"]
