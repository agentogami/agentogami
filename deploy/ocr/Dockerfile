# syntax=docker/dockerfile:1.7
# agentogami's OCR service (deploy/ocr/server.py), a small container beside the app. Ubuntu 24.04 because its Tesseract
# is 5.3.4 with Leptonica 1.82, the build the evaluation measured (~/agentogami-temp/ocr-eval/REPORT.md section 3): Debian 13's
# 5.5.0 drops whole lines in the automatic layout mode. Before any upgrade of this image, the OCR Docker test must pass again
# (tests/hosts/test_knowledge_ocr_docker.py).
#
#   docker build -f deploy/ocr/Dockerfile -t agentogami-ocr:<sha> deploy/ocr
#
# Pinned: the base by digest, Tesseract and Leptonica by apt version, the two `tessdata_best` models (Apache-2.0) and the pypdfium2
# wheel (Apache-2.0 OR BSD-3-Clause; PDFium BSD-3-Clause) by sha256 (ADD --checksum refuses any other bytes). NOT pinned: `python3`
# and the packages' other dependencies come from Ubuntu 24.04's archive at build time (its security updates); the OCR Docker test
# checks every build. The
# build fetches them once; the running container needs no network: run it on an internal network only (no internet), as a
# non-root user, read-only, with 512 MB, one CPU and a low CPU weight (ops/DEVOPS-REQUESTS.md; measured peak 259 MB).
FROM ubuntu:24.04@sha256:fe81560990fae86dc4743202b2cb4d3df98d0bcf949173cecef15ce1127ef852

RUN apt-get update \
 && apt-get install -y --no-install-recommends tesseract-ocr=5.3.4-1build5 libtesseract5=5.3.4-1build5 \
      liblept5=1.82.0-3build4 python3 \
 && rm -rf /var/lib/apt/lists/* /usr/share/tesseract-ocr/5/tessdata/*.traineddata

# tesseract-ocr/tessdata_best at e12c65a915945e4c28e237a9b52bc4a8f39a0cec (Apache-2.0): the models the evaluation measured.
ADD --chmod=644 --checksum=sha256:99e420969b5ddd2cb135b416316a7ed417c59c4faf9e0d28941348f6448114df \
    https://raw.githubusercontent.com/tesseract-ocr/tessdata_best/e12c65a915945e4c28e237a9b52bc4a8f39a0cec/fas.traineddata \
    /usr/share/tessdata_best/fas.traineddata
ADD --chmod=644 --checksum=sha256:8280aed0782fe27257a68ea10fe7ef324ca0f8d85bd2fd145d1c2b560bcb66ba \
    https://raw.githubusercontent.com/tesseract-ocr/tessdata_best/e12c65a915945e4c28e237a9b52bc4a8f39a0cec/eng.traineddata \
    /usr/share/tessdata_best/eng.traineddata
ADD --chmod=644 --checksum=sha256:a6cba85bc92e0cff7a450b1d873c0eaa2e9fc96bf472df0247a26bec77bf3ff9 \
    https://raw.githubusercontent.com/tesseract-ocr/tessdata_best/e12c65a915945e4c28e237a9b52bc4a8f39a0cec/LICENSE \
    /usr/share/doc/tessdata_best/LICENSE
# pypdfium2 4.30.0 (the version the evaluation drew its pages with), x86_64 wheel; a wheel is a zip, unpacked onto the path.
ADD --chmod=644 --checksum=sha256:f1f78d2189e0ddf9ac2b7a9b9bd4f0c66f54d1389ff6c17e9fd9dc034d06eb3f \
    https://files.pythonhosted.org/packages/65/cd/3f1edf20a0ef4a212a5e20a5900e64942c5a374473671ac0780eaa08ea80/pypdfium2-4.30.0-py3-none-manylinux_2_17_x86_64.manylinux2014_x86_64.whl \
    /tmp/pypdfium2-4.30.0-py3-none-manylinux_2_17_x86_64.manylinux2014_x86_64.whl
RUN python3 -m zipfile -e /tmp/pypdfium2-4.30.0-py3-none-manylinux_2_17_x86_64.manylinux2014_x86_64.whl /opt/ocr/site \
 && rm /tmp/pypdfium2-*.whl \
 && chmod -R a+rX /opt/ocr && chmod 755 /usr/share/tessdata_best /usr/share/doc/tessdata_best \
 && useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin ocr

COPY server.py /opt/ocr/server.py
ENV PYTHONPATH=/opt/ocr/site PYTHONDONTWRITEBYTECODE=1 OMP_THREAD_LIMIT=1 OCR_PORT=8090 OCR_PAGE_TIMEOUT_S=120
USER 10001:10001
EXPOSE 8090
HEALTHCHECK --interval=30s --timeout=10s --start-period=10s --retries=3 \
  CMD ["python3", "/opt/ocr/server.py", "health"]
ENTRYPOINT ["python3", "/opt/ocr/server.py"]
