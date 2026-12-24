# Recipe only: CPU stage image that runs one trading strategy (tessera_trading_strategy).
# The base is an owner-supplied, digest-pinned official Python 3.12 image on Debian bookworm.
# There is no default. Wheels come from requirements.lock with --require-hashes. No data, model or
# credential is in the image, and it needs no network at run time. See README.md.
#
# Build from the repository root (the context is cut down by Dockerfile.dockerignore):
#   docker build --platform linux/amd64 -f workloads/trading-strategy/Dockerfile \
#     --build-arg STRATEGY_PYTHON_BASE=<name@sha256:64 hex> .
ARG STRATEGY_PYTHON_BASE
FROM --platform=linux/amd64 ${STRATEGY_PYTHON_BASE}
ARG STRATEGY_PYTHON_BASE
USER root
RUN printf '%s' "$STRATEGY_PYTHON_BASE" | grep -Eq '^[a-z0-9][a-z0-9./_-]*@sha256:[a-f0-9]{64}$' \
 && test "$(uname -m)" = x86_64 \
 && grep -q '^VERSION_CODENAME=bookworm$' /etc/os-release \
 && /usr/local/bin/python3 -I -c 'import sys; assert sys.version_info[:2] == (3, 12)' \
 && mkdir -p /tessera/bin /tessera/lib /tessera/work \
 && chown 65532:65532 /tessera/work
COPY workloads/trading-strategy/requirements.lock /tmp/requirements.lock
RUN /usr/local/bin/python3 -m pip install --no-cache-dir --disable-pip-version-check \
      --require-hashes --only-binary=:all: --no-deps -r /tmp/requirements.lock \
 && rm -rf /tmp/requirements.lock /root/.cache
COPY workloads/trading-strategy/run /tessera/bin/run
COPY workloads/trading-strategy/entry.py /tessera/lib/entry.py
# Importing any tessera_control module imports its API, so the package is copied whole. It in turn
# imports two modules of tessera_agent; Dockerfile.dockerignore lets only those through.
COPY src/tessera_control /tessera/lib/tessera_control
COPY src/tessera_agent /tessera/lib/tessera_agent
COPY src/tessera_stats /tessera/lib/tessera_stats
# The security master imports the public EDGAR connector.
COPY packages/tessera-connector-edgar/src/tessera_connector_edgar /tessera/lib/tessera_connector_edgar
COPY packages/tessera-trading/src/tessera_trading /tessera/lib/tessera_trading
COPY packages/tessera-trading-panel/src/tessera_trading_panel /tessera/lib/tessera_trading_panel
COPY packages/tessera-trading-forecast/src/tessera_trading_forecast /tessera/lib/tessera_trading_forecast
COPY packages/tessera-trading-book/src/tessera_trading_book /tessera/lib/tessera_trading_book
COPY packages/tessera-trading-historicaldata/src/tessera_trading_historicaldata /tessera/lib/tessera_trading_historicaldata
COPY packages/tessera-trading-securitymaster/src/tessera_trading_securitymaster /tessera/lib/tessera_trading_securitymaster
COPY packages/tessera-trading-strategy/src/tessera_trading_strategy /tessera/lib/tessera_trading_strategy
# --help imports the runner and everything it joins, so a missing package fails the build.
RUN chmod 0555 /tessera/bin/run && chmod -R a+rX /tessera/lib \
 && /tessera/bin/run --help >/dev/null
WORKDIR /tessera/work
USER 65532:65532
ENTRYPOINT ["/tessera/bin/run"]
