# Multi-stage Dockerfile for running Agentogami Studio + the resident Brain locally or self-hosted.
FROM node:22-alpine AS ui-build
WORKDIR /src
COPY packages/brand/ packages/brand/
COPY ui/package.json ui/package-lock.json ui/
RUN npm --prefix ui ci --no-audit --no-fund
COPY ui/ ui/
RUN npm --prefix ui run build

FROM docker:27-cli AS dockercli

FROM python:3.12-slim AS app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY pyproject.toml README.md LICENSE NOTICE THIRD_PARTY_NOTICES.md alembic.ini ./
COPY agentogami/ agentogami/
COPY clients/brain/ clients/brain/
RUN pip install --upgrade "pip>=25.1" \
    && pip install ".[kernel,service,mysql]" \
    && pip install --no-deps ./clients/brain
COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker
# Docker Compose, for the Go live deployer (the `golive` service of docker-compose.yml; the app itself never gets the Docker socket)
COPY --from=dockercli /usr/local/libexec/docker/cli-plugins/docker-compose /usr/local/libexec/docker/cli-plugins/docker-compose
COPY --from=ui-build /src/ui/dist /app/ui-dist
# The brain's task sandbox file. docker-compose.yml's app names it (AGENTOGAMI_TASK_SANDBOX_CONFIG); the image does not, because a live
# agent the Go live deployer serves runs this image too, with no sandbox and /tmp as a tmpfs.
RUN python -c 'import json, pathlib; pathlib.Path("/app/task-sandbox.json").write_text(json.dumps({"image_digest": "sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e", "image": "python:3.12-slim@sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e", "staging_root": "/tmp/agentogami-sandbox-staging", "limits": {"cpus": 1.0, "memory_bytes": 536870912, "max_processes": 32, "wall_time_s": 30.0, "output_bytes": 65536}, "scratch_quota_bytes": 10485760, "manifest_limit_bytes": 65536, "sandbox_python": "python3"}), encoding="utf-8")'
RUN useradd -m -u 10001 agent && mkdir -p -m 0700 /data/artifacts /data/workspaces /data/secrets /tmp/agentogami-sandbox-staging && chown -R agent:agent /data /tmp/agentogami-sandbox-staging
# The Go live deployer's user and the spool it shares with the app (hosts/golive_service.py): the app writes requests as a member of
# the group (`group_add`), the deployer answers in state/. A new spool volume takes these owners and modes from the image.
RUN groupadd -g 10002 golive && useradd -u 10002 -g 10002 -M -s /usr/sbin/nologin golive \
    && mkdir -p /golive/requests /golive/state && chown 10002:10002 /golive/requests /golive/state \
    && chmod 2770 /golive/requests && chmod 0750 /golive/state
USER agent
ENV AGENTOGAMI_ARTIFACTS_DIR=/data/artifacts \
    AGENTOGAMI_DATA_DIR=/data \
    AGENTOGAMI_CLIENT_ROOT=/app/clients/brain \
    AGENTOGAMI_UI_DIR=/app/ui-dist \
    WORKSPACES_DIR=/data/workspaces \
    HOME=/tmp
ARG AGENTOGAMI_ENGINE_COMMIT=
ARG AGENTOGAMI_ENGINE_COMMIT_DATE=
ENV AGENTOGAMI_ENGINE_COMMIT=$AGENTOGAMI_ENGINE_COMMIT \
    AGENTOGAMI_ENGINE_COMMIT_DATE=$AGENTOGAMI_ENGINE_COMMIT_DATE
EXPOSE 8000
CMD ["python", "-m", "agentogami.hosts"]
