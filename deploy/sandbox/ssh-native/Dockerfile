# Test-only D186/D190 OS utilities; no application distribution.
FROM python@sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e
COPY packages/ /packages/
COPY policy-rc.d /usr/sbin/policy-rc.d
# systemd's Pre-Depends requires this exact library configured before unpack.
RUN cd /packages && sha256sum -c SHA256SUMS && chmod 755 /usr/sbin/policy-rc.d && dpkg -i ./libsystemd-shared.deb && dpkg -i ./*.deb
COPY server.py /fixture.py
ENTRYPOINT ["/usr/local/bin/python", "-B", "/fixture.py"]
