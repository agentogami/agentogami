# Lane B e2e app image (test deployment only): the product host (API, worker, scanner), the offline directive gateway and
# the delivered agent's host all run from this one image. Built from a `git archive` of the tree under test, so the tree is
# never touched (see build_image.sh). No MySQL, no fake CA: lane B needs neither a shop nor a database connector.
FROM docker:27-cli AS dockercli
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY src/pyproject.toml src/README.md src/THIRD_PARTY_NOTICES.md ./
COPY src/agentogami/ agentogami/
RUN pip install ".[kernel,service]"
# the docker CLI, for the workspace sandbox (the host talks to the server's Docker through a mounted socket)
COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker
RUN useradd -m -u 10001 agent && mkdir -p /data/artifacts /data/workspaces && chown -R agent /data
USER agent
ENV AGENTOGAMI_ARTIFACTS_DIR=/data/artifacts AGENTOGAMI_DATA_DIR=/data HOME=/tmp
