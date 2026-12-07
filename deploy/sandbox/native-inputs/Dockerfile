# INERT PROPOSAL: 04.57 / ,; requires explicit policy/dependency/build approval.
# reviewed-base MUST be the verified local OCI context; never substitute a registry/tag.
FROM reviewed-base AS installed
COPY wheelhouse/ /opt/wheelhouse/
COPY requirements.image.txt /opt/requirements.image.txt
RUN --network=none python -I -m pip install --no-index --find-links=/opt/wheelhouse --no-deps --require-hashes --only-binary=:all: --no-cache-dir --no-compile --target=/opt/image-site -r /opt/requirements.image.txt

FROM reviewed-base
COPY --from=installed /opt/image-site/ /usr/local/lib/python3.11/site-packages/
COPY agentogami_tools.py /usr/local/lib/python3.11/site-packages/agentogami_tools.py
COPY THIRD_PARTY_NOTICES.md /opt/agentogami/THIRD_PARTY_NOTICES.md
COPY licenses/ /opt/agentogami/licenses/
USER 65534:65534
WORKDIR /workspace
