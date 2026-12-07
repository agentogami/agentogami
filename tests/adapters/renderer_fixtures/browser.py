"""Controlled local HTTP transport; real browser, proxy and guards unchanged."""
import asyncio
import json
from pathlib import Path
import ssl
import subprocess
import sys
import time

from agentogami.adapters.renderer_policy import RenderPolicy
from agentogami.adapters.renderer_worker import render_page


async def exercise(case):
    requests, connects = [], []
    refused = case not in {"script", "subresource", "https", "allowed-redirect", "resource-redirect-allowed", "authorization", "https-serviceworker"}
    tls = case.startswith("https")
    scheme = "https" if tls else "http"
    if tls:
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "/scratch/key.pem",
            "-out", "/scratch/cert.pem", "-days", "1", "-subj", "/CN=public.example", "-addext", "subjectAltName=DNS:public.example"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        if case != "https-untrusted":
            subprocess.run(["dpkg-deb", "-x", "/test-tools/libnss3-tools_3.98-1ubuntu0.2_amd64.deb", "/test-nss/nss"], check=True)
            Path("/scratch/.pki/nssdb").mkdir(parents=True)
            certutil = "/test-nss/nss/usr/bin/certutil"
            subprocess.run([certutil, "-N", "--empty-password", "-d", "sql:/scratch/.pki/nssdb"], check=True)
            subprocess.run([certutil, "-A", "-n", "owned fixture CA", "-t", "C,,", "-d", "sql:/scratch/.pki/nssdb", "-i", "/scratch/cert.pem"], check=True)
        tls_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls_context.load_cert_chain("/scratch/cert.pem", "/scratch/key.pem")
    script = {
        "script": "document.getElementById('root').textContent='rendered words'",
        "subresource": "", "redirect": "",
        "iframe": "document.body.innerHTML='<iframe src=\"/unticked\"></iframe>'",
        "fetch": "fetch('/unticked').catch(()=>{})",
        "popup": "window.open('/unticked')",
        "write": "fetch('/chosen',{method:'POST',body:'no-write'}).catch(()=>{})",
        "websocket": "new WebSocket('ws://public.example/socket')",
        "result-limit": "document.body.textContent='x'.repeat(1048577)",
        "request-limit": "for(let i=0;i<260;i++)fetch('/data?n='+i).catch(()=>{})",
        "frame-redirect": "document.body.innerHTML='<iframe src=\"http://frame.example/frame\"></iframe>'",
        "resource-redirect": "", "resource-redirect-allowed": "", "allowed-redirect": "",
        "https": "document.getElementById('root').textContent='rendered words'", "https-untrusted": "",
        "cookie": "fetch('/data').then(()=>document.getElementById('root').textContent='rendered words').catch(()=>{})",
        "authorization": "fetch('/data',{headers:{Authorization:'fixture-only'},credentials:'omit'}).then(()=>document.getElementById('root').textContent='rendered words').catch(()=>{})",
        "worker": "new Worker('/worker.js')",
        "wss": "new WebSocket('wss://public.example/socket')",
        "https-serviceworker": "document.getElementById('root').textContent='rendered words '+('serviceWorker' in navigator);navigator.serviceWorker.register('/sw.js').catch(()=>{})",
        "cookie-redirect": "",
        "proxy-loopback": "fetch('http://127.0.0.1:LOOPBACK_PORT/private').catch(()=>{})",
    }[case]
    body = ("<html><head><title>Chosen</title></head><body><div id='root'></div>"
        + ("<script src='http://assets.example/app.js'></script>" if case in {"subresource", "resource-redirect", "resource-redirect-allowed"} else f"<script>{script}</script>")
        + "</body></html>").encode()
    async def broker(reader, writer):
        try:
            connect = await reader.readuntil(b"\r\n\r\n")
            connects.append(connect.split(b"\r\n")[0].decode())
            if case == "proxy-loopback" and b"127.0.0.1:" in connect.split(b"\r\n")[0]:
                writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                await writer.drain()
                return
            writer.write(b"HTTP/1.1 200 OK\r\n\r\n")
            await writer.drain()
            if tls:
                await writer.start_tls(tls_context)
            request = await reader.readuntil(b"\r\n\r\n")
            path = request.split(b" ")[1].decode()
            requests.append({"connect": connect.split(b"\r\n")[0].decode(), "path": path,
                "request": request.decode()})
            status, headers, content_type, data = 200, "", "text/html", body
            if case == "cookie" and path == "/chosen":
                headers = "Set-Cookie: fixture=only; Path=/\r\n"
            if path == "/app.js":
                content_type, data = "application/javascript", b"document.getElementById('root').textContent='rendered words'"
                if case.startswith("resource-redirect"):
                    status, headers, data = 302, "Location: http://assets.example/final.js\r\n", b""
            elif path == "/final.js":
                content_type, data = "application/javascript", b"document.getElementById('root').textContent='rendered words'"
            elif path == "/worker.js":
                content_type, data = "application/javascript", b"fetch('/unticked').catch(()=>{})"
            elif path == "/chosen" and case == "redirect":
                status, headers, data = 302, "Location: http://public.example/unticked\r\n", b""
            elif path == "/chosen" and case in {"allowed-redirect", "cookie-redirect"}:
                status, headers, data = 302, "Location: http://public.example/final/page\r\n", b""
                if case == "cookie-redirect":
                    headers += "Set-Cookie: fixture=only; Path=/\r\n"
            elif path == "/final/page":
                data = b"<body><script>document.body.textContent='rendered words '+location.pathname</script></body>"
            elif path == "/frame":
                status, headers, data = 302, "Location: http://other.example/unticked\r\n", b""
            writer.write((f"HTTP/1.1 {status} Test\r\nContent-Type: {content_type}\r\nContent-Length: {len(data)}\r\nConnection: close\r\n{headers}\r\n").encode()+data)
            await writer.drain()
        except (OSError, asyncio.IncompleteReadError, ssl.SSLError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (OSError, ssl.SSLError):
                pass
    server = await asyncio.start_server(broker, "127.0.0.1", 0)
    body = body.replace(b"LOOPBACK_PORT", str(server.sockets[0].getsockname()[1]).encode())
    async def open_broker():
        return await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
    resources = ["http://assets.example/app.js"]
    documents = [f"{scheme}://public.example/chosen"]
    if case == "frame-redirect":
        documents.append("http://frame.example/frame")
    if case in {"allowed-redirect", "cookie-redirect"}:
        documents.append("http://public.example/final/page")
    if case == "resource-redirect-allowed":
        resources.append("http://assets.example/final.js")
    if case in {"cookie", "authorization"}:
        resources.append("http://public.example/data")
    if case == "worker":
        resources.append("http://public.example/worker.js")
    if case == "https-serviceworker":
        resources.append("https://public.example/sw.js")
    if case == "proxy-loopback":
        resources.append(f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/private")
    if case == "request-limit":
        resources = ["http://public.example/data?n="+str(i) for i in range(256)]
    policy = RenderPolicy(documents=tuple(documents), resources=tuple(resources), expires_at=time.time()+30)
    error = None
    try:
        try:
            result = await asyncio.wait_for(render_page(documents[0], policy, _open_broker=open_broker), 30)
        except Exception as caught:
            error = type(caught).__name__
            if not refused:
                raise
        else:
            assert all("\r\ncookie:" not in row["request"].lower() and "\r\nauthorization:" not in row["request"].lower() for row in requests), requests
            assert not refused, ("hostile page returned success", case)
            assert "rendered words" in result["html"], result
            if case == "allowed-redirect":
                assert result["url"] == "http://public.example/final/page"
                assert "rendered words /final/page" in result["html"]
            if case == "https-serviceworker":
                assert "rendered words true" in result["html"]
        assert all(row["path"] != "/unticked" for row in requests), requests
        assert all(not row["request"].startswith("POST ") for row in requests), requests
        assert all(row["path"] != "/sw.js" for row in requests), requests
        assert all(line.startswith("CONNECT ") for line in connects), connects
        assert all("\r\ncookie:" not in row["request"].lower() and "\r\nauthorization:" not in row["request"].lower() for row in requests), requests
        # A refusal before loading the selected document cannot prove that a
        # hostile page's secondary request was intercepted before sending.
        paths = {row["path"] for row in requests}
        if case != "https-untrusted":
            assert "/chosen" in paths, (case, requests, connects)
        if case == "frame-redirect":
            assert "/frame" in paths, requests
        if case in {"resource-redirect", "resource-redirect-allowed"}:
            assert "/app.js" in paths, requests
        if case == "worker":
            assert "/worker.js" in paths, requests
        if case == "proxy-loopback":
            assert any(line.startswith("CONNECT 127.0.0.1:") for line in connects), connects
            assert "/private" not in paths, requests
        if case == "request-limit":
            assert any(path.startswith("/data?n=") for path in paths), requests
        if case == "cookie":
            assert "/data" not in paths, requests
        if case == "cookie-redirect":
            assert "/final/page" not in paths, requests
        if case == "resource-redirect":
            assert "/final.js" not in paths, requests
        if refused:
            assert error is not None
        print(json.dumps({"case": case, "refused": bool(error), "requests": len(requests), "error": error}), flush=True)
    finally:
        server.close()
        await server.wait_closed()


if __name__ == "__main__":
    asyncio.run(exercise(sys.argv[1]))
