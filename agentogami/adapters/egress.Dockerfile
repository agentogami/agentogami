# 04.52/D167: context contains only the reviewed broker and verified h11 0.16.0
# installed files with its MIT licence. No installs, downloads or RUN steps.
FROM python@sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e
COPY broker.py /app/broker.py
COPY h11 /app/h11
COPY h11-0.16.0.dist-info /app/h11-0.16.0.dist-info
COPY THIRD_PARTY_NOTICES.md /app/THIRD_PARTY_NOTICES.md
WORKDIR /app
ENTRYPOINT ["python", "-B", "-u", "/app/broker.py"]
