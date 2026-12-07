# Lane A (project e2e-a) app image: the host, the migrate step and the scripted gateway all run from this one image.
# Built from a `git archive` of the tree under test (build_image.sh), so the worktree is never touched.
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY src/pyproject.toml src/README.md src/THIRD_PARTY_NOTICES.md ./
COPY src/agentogami/ agentogami/
RUN pip install ".[kernel,service]"
RUN useradd -m -u 10001 agent && mkdir -p /data/artifacts /data/workspaces && chown -R agent /data
USER agent
ENV AGENTOGAMI_ARTIFACTS_DIR=/data/artifacts AGENTOGAMI_DATA_DIR=/data HOME=/tmp
