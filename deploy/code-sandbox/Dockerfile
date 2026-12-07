# S1 / the code sandbox sidecar beside each built (internal) agent, the same image in every door.
#
# FROM the local 04.57 runtime image BY DIGEST (Python 3.11, numpy, pandas, httpx; USER 65534; its notices in
# /opt/agentogami/THIRD_PARTY_NOTICES.md and /opt/agentogami/licenses/). Never a tag or a registry pull: build with
#   DOCKER_BUILDKIT=0 docker build --network none -f deploy/code-sandbox/Dockerfile agentogami/adapters/code_sandbox
# (the classic builder uses the local image by digest; BuildKit resolves a name@digest base on a registry, which this
# local-only image is not on).
# The build context is agentogami/adapters/code_sandbox: the server and the script helper, standard library only.
# The container runs with no network, a read-only root, no-new-privileges and pids, memory and CPU limits, as root with
# every capability dropped but SETUID, SETGID, KILL and CHOWN (the server refuses to start with any other set): the server gives each conversation a uid of its
# own (--uid-pool) and every call drops to it, holding no capability (review round 1). /work and /run/agentogami-sandbox
# are tmpfs or volumes the door mounts (docs/refactor/hermes-class/S1-API.md). No --init: the server is PID 1.
ARG BASE=agentogami-0457-runtime-server@sha256:1b4914b9d8adba9b30ef009d76bd5f807e6ec85d151270635d986c66cc34c062
FROM ${BASE}
USER 0:0
# A named volume mounted on these takes the image's ownership on first use: both are root's, the socket's folder 0755
# (no sandbox uid may delete or replace the socket) and the work root 0711 (nobody may list it).
# No setuid or setgid program stays in the image (review round 2, S3): no-new-privileges already voids them; this is
# the second lock.
RUN mkdir -p /run/agentogami-sandbox /work /skills /opt/agentogami/lib \
 && chown 0:0 /run/agentogami-sandbox /work && chmod 0755 /run/agentogami-sandbox && chmod 0711 /work \
 && find / -xdev -type f -perm /6000 -exec chmod a-s {} +
COPY server.py /opt/agentogami/code_sandbox_server.py
COPY sandbox_tools.py /opt/agentogami/lib/sandbox_tools.py
USER 0:0
WORKDIR /work
ENTRYPOINT ["python3", "-I", "/opt/agentogami/code_sandbox_server.py"]
CMD ["--socket", "/run/agentogami-sandbox/sandbox.sock", "--work", "/work", "--skills", "/skills", "--lib", "/opt/agentogami/lib", "--uid-pool", "20000:256"]
