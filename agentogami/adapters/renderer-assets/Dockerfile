# 04.85 candidate: immutable official amd64 browser/runtime; offline wheels only.
FROM mcr.microsoft.com/playwright/python@sha256:80fd7c1aad9600ea348572dd46ca00b9ea31d890831f5838fc61319ab79900d2 AS prepared
COPY wheelhouse /wheels
COPY requirements.txt /app/requirements.txt
RUN --network=none python3 -m pip install --no-index --no-deps --require-hashes --find-links=/wheels -r /app/requirements.txt && rm -rf /wheels
COPY patch_driver.py /app/patch_driver.py
RUN --network=none python3 /app/patch_driver.py
COPY prune_video_tool.py /app/prune_video_tool.py
RUN --network=none python3 /app/prune_video_tool.py
COPY prune_unused_browsers.py unused_browsers.lock.json /app/
RUN --network=none python3 /app/prune_unused_browsers.py
COPY agentogami /app/agentogami
COPY THIRD_PARTY_NOTICES.md /app/THIRD_PARTY_NOTICES.md
# A whiteout alone would still distribute the omitted executable in a base
# layer. Copy the cleaned merged root; keep every library and original notice.
FROM scratch
COPY --from=prepared / /
ENV PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin LANG=C.UTF-8 LC_ALL=C.UTF-8 PLAYWRIGHT_BROWSERS_PATH=/ms-playwright HOME=/scratch TMPDIR=/scratch PYTHONDONTWRITEBYTECODE=1
LABEL org.opencontainers.image.base.name="mcr.microsoft.com/playwright/python@sha256:80fd7c1aad9600ea348572dd46ca00b9ea31d890831f5838fc61319ab79900d2"
WORKDIR /app
USER 65534:65534
ENTRYPOINT ["python3", "-B", "-u", "-m", "agentogami.adapters.renderer_worker"]
