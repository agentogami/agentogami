# The agent appliance: one container, one port (Docker feature; design doc "one container, one port, one UI").
# PostgreSQL 16 with pgvector, the agentogami wheel built from this tree and one agent bundle. The supervisor
# (`python -m agentogami.hosts.appliance`, hosts/appliance.py) runs the database on a Unix socket only and the existing host on one port.
#
# Two images from one file. The runtime has everything but the agent and is built once per release; the agent image
# adds only the bundle (the 05.44 export), a layer of kilobytes, staged with `agentogami package`'s filter so no env
# file, key, VCS or cache folder of the project folder reaches the image:
#
#   npm --prefix ui ci && npm --prefix ui run build          # the UI files: the chat page and the widget script
#   sg docker -c 'docker build -f deploy/appliance/Dockerfile --build-context ui=ui/dist --target runtime -t <runtime tag> .'
#   sg docker -c 'docker build -f deploy/appliance/Dockerfile --build-context ui=ui/dist \
#       --build-context agent=<agent project dir> -t <tag> .'
#
# Run it (deploy/appliance/README.md): one volume, one port, a read-only root file system:
#
#   docker run -d --name bakery -p 127.0.0.1:8080:8080 -v bakery-data:/data -e APPLIANCE_DAY_BUDGET=20.00 \
#     --read-only --tmpfs /run/agentogami:uid=10001,gid=10001,mode=0700 --tmpfs /tmp \
#     --stop-timeout 70 --restart unless-stopped <tag>
#
# One port: the host serves the UI files itself, with the Compose package's nginx headers (hosts/ui_files.py).
# `/` opens the owner's console (`/console`); visitors use `/chat` and the widget. Still to come, on purpose: transitive
# Python dependencies are resolved at build time (the release build locks them with hashes).

# The base `agentogami package` already pins (hosts/package.py BASE_IMAGE): Debian 13, Python 3.12.
ARG BASE_IMAGE=python:3.12-slim@sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1

FROM ${BASE_IMAGE} AS wheel
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /src
COPY pyproject.toml README.md THIRD_PARTY_NOTICES.md ./
COPY agentogami/ agentogami/
RUN pip wheel --no-deps --wheel-dir /wheels .

FROM ${BASE_IMAGE} AS runtime
# The product's display name lives here and in the supervisor's environment only, so a rename is one build argument.
ARG PRODUCT_NAME=agentogami
# PostgreSQL 16 from the PGDG repository: the same major version as the pgvector/pgvector:pg16 image the stacks run.
# The signing key's fingerprint is checked before the repository is trusted.
ARG PGDG_SIGNING_FPR=B97B0AFCAA1A47F044F244A07FCC7D46ACCC4CF8
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
# JIT is off (`jit=off`, hosts/appliance.py), so LLVM is never loaded: libllvm19 and its libz3-4 (153 MB) and the JIT
# bitcode (25 MB) are removed after PostgreSQL is installed. No other package depends on them; the check below proves
# the server and pgvector still link, and the server starts. Even `SET jit = on` finds no llvmjit.so, so PostgreSQL
# quietly runs without JIT. The removal leaves dpkg recording postgresql-16's dependency as missing: an `apt-get
# install` in an image derived from this one would fail or bring LLVM back, so derive from it only to add files.
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates curl gnupg tini; \
    install -d /usr/share/postgresql-common/pgdg; \
    curl -fsSL -o /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc https://www.postgresql.org/media/keys/ACCC4CF8.asc; \
    gpg --show-keys --with-colons /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc | grep -q "^fpr:::::::::${PGDG_SIGNING_FPR}:"; \
    echo "deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] https://apt.postgresql.org/pub/repos/apt trixie-pgdg main" > /etc/apt/sources.list.d/pgdg.list; \
    apt-get update; \
    apt-get install -y --no-install-recommends postgresql-common; \
    sed -ri 's/#?\s*create_main_cluster.*/create_main_cluster = false/' /etc/postgresql-common/createcluster.conf; \
    apt-get install -y --no-install-recommends postgresql-16 postgresql-16-pgvector; \
    apt-get purge -y curl gnupg; \
    apt-get autoremove -y; \
    test "$(apt-cache rdepends --installed libllvm19 libz3-4 | grep -v -E '^(libllvm19|libz3-4|Reverse Depends:|  postgresql-16|  libllvm19)$' | wc -l)" = 0; \
    dpkg --purge --force-depends libllvm19 libz3-4; \
    rm -rf /usr/lib/postgresql/16/lib/bitcode /usr/lib/postgresql/16/lib/llvmjit.so /usr/lib/postgresql/16/lib/llvmjit_types.bc; \
    if ldd /usr/lib/postgresql/16/bin/postgres /usr/lib/postgresql/16/lib/vector.so | grep 'not found'; then exit 1; fi; \
    /usr/lib/postgresql/16/bin/postgres --version; \
    rm -rf /var/lib/apt/lists/*; \
    { dpkg-query -W -f='${Package}=${Version}\n' postgresql-16 postgresql-16-pgvector tini; \
      echo "removed: libllvm19 libz3-4 and the JIT files (jit=off)"; } > /etc/appliance-packages.txt
COPY --from=wheel /wheels/ /wheels/
RUN set -eux; whl="$(ls /wheels/agentogami-*.whl)"; pip install "${whl}[kernel,service]"; rm -rf /wheels; \
    pip freeze > /etc/appliance-python.txt
# The UI files, part of the release like the wheel: the chat page, the widget script and their assets. Studio's own page
# (index.html) is left out, because the appliance has no Studio; so are dot-files.
COPY --from=ui . /app/ui/
RUN set -eux; test -f /app/ui/chat.html; test -f /app/ui/console.html; test -f /app/ui/widget.js; rm -f /app/ui/index.html; \
    find /app/ui -mindepth 1 -name '.*' -prune -exec rm -rf {} +
RUN set -eux; useradd --system --uid 10001 --create-home --home-dir /home/agent --shell /usr/sbin/nologin agent; \
    install -d -o agent -g agent -m 0700 /data /run/agentogami
ENV APPLIANCE_PRODUCT_NAME=${PRODUCT_NAME} APPLIANCE_DATA=/data APPLIANCE_RUN=/run/agentogami APPLIANCE_AGENT=/app/agent \
    AGENTOGAMI_ENV=prod AGENTOGAMI_BIND=0.0.0.0 AGENTOGAMI_PORT=8080 AGENTOGAMI_ARTIFACTS_DIR=/data/artifacts AGENTOGAMI_DATA_DIR=/data \
    AGENTOGAMI_UI_DIR=/app/ui \
    HOME=/home/agent PATH=/usr/lib/postgresql/16/bin:${PATH}
LABEL org.opencontainers.image.title="${PRODUCT_NAME} agent appliance" \
      org.opencontainers.image.vendor="${PRODUCT_NAME}"
USER agent
VOLUME ["/data"]
EXPOSE 8080
STOPSIGNAL SIGTERM
# The host's own healthcheck (hosts/package.py), on the port the container serves; the start period covers PostgreSQL's
# ready wait after a kill (hosts/appliance.py PG_READY_S, 120 s) and a migration. Never through a proxy: Docker gives a
# container the client's own proxy settings, and 127.0.0.1 is this container (an ENV NO_PROXY here would lose
# to the one Docker adds).
HEALTHCHECK --interval=10s --timeout=4s --start-period=180s --retries=5 \
    CMD ["python", "-c", "import json, os, sys, urllib.request; o = urllib.request.build_opener(urllib.request.ProxyHandler({})); b = json.load(o.open('http://127.0.0.1:' + os.environ.get('AGENTOGAMI_PORT', '8080') + '/api/healthz', timeout=3)); sys.exit(0 if b.get('status') == 'ok' else 1)"]
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-m", "agentogami.hosts.appliance"]

# The agent bundle, staged: the raw project folder stays in this build stage, and only the filtered copy reaches the
# image (hosts/appliance.py stage_bundle; the build fails on a link or a project without agent.yaml).
FROM runtime AS bundle
USER root
COPY --from=agent . /stage/project/
RUN python -m agentogami.hosts.appliance stage /stage/project /stage/agent

# The agent image: the runtime plus one bundle, read-only at run time.
FROM runtime
COPY --from=bundle /stage/agent/ /app/agent/
