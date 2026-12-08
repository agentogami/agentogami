"""Adapted from Agentogami lane7's reviewed .tmp-0458-ssh-server.py fixture.

Only inspected numeric targets supplied by the owned controller enter PermitOpen.
Keys are freshly generated inside private tmpfs, never image layers or argv.
"""
import ipaddress
import json
import os
from pathlib import Path
import subprocess

targets = json.loads(os.environ["AGENTOGAMI_SSH_TARGETS"])
if set(targets) != {"postgresql", "mysql"}:
    raise ValueError("Exact SQL target pair required")
for kind, port in (("postgresql", 5432), ("mysql", 3306)):
    if (set(targets[kind]) != {"ip", "port"} or targets[kind]["port"] != port
            or ipaddress.ip_address(targets[kind]["ip"]).version != 4):
        raise ValueError("Exact inspected IPv4 SQL target required")
root = Path("/run/ssh0458")
root.mkdir(mode=0o700)
os.chmod("/run", 0o755)
Path("/run/sshd").mkdir(mode=0o755, exist_ok=True)
for name in ("host", "client"):
    subprocess.run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(root / name)], check=True)
permitted = " ".join(targets[kind]["ip"] + ":" + str(targets[kind]["port"]) for kind in ("postgresql", "mysql"))
config = f'''Port 2222
ListenAddress 0.0.0.0
HostKey {root}/host
PidFile {root}/pid
AuthorizedKeysFile {root}/client.pub
StrictModes yes
PermitRootLogin prohibit-password
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
UsePAM yes
AllowTcpForwarding local
PermitOpen {permitted}
AllowAgentForwarding no
X11Forwarding no
PermitTunnel no
PermitTTY no
MaxSessions 0
LogLevel ERROR
'''
(root / "sshd_config").write_text(config)
(root / "public.json").write_text(json.dumps({"host_key": (root / "host.pub").read_text().strip().rsplit(" ", 1)[0]}))
os.execv("/usr/sbin/sshd", ["/usr/sbin/sshd", "-D", "-e", "-f", str(root / "sshd_config")])
