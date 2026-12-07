"""04.85 / D192: private host-only exact endpoint additions for fixed rendering.

The 04.52 Policy, authority, DNS classification, numeric dial, CONNECT parser,
lease and connection teardown remain unchanged. Only this separate fixed broker
entrypoint recognizes sequenced additions on host stdin. The worker's read-only
data-socket mount never contains that channel. No wildcard or expiry extension.
"""
import asyncio
import json
import sys
import time

from agentogami.adapters.egress_broker import Policy, authority, serve


class EndpointScope:
    def __init__(self, policy):
        self._policy, self.sequence = policy, 0

    @property
    def expires_at(self):
        return self._policy.expires_at

    def authorize(self, target):
        return self._policy.authorize(target)

    def extend(self, message):
        if (type(message) is not dict or set(message) != {"add", "sequence"}
                or type(message["sequence"]) is not int or message["sequence"] != self.sequence+1
                or time.time() >= self.expires_at):
            raise ValueError("invalid renderer broker control")
        endpoint = message["add"]
        parsed = authority(endpoint)
        endpoints = self._policy.endpoints
        if parsed not in tuple(map(authority, endpoints)):
            if len(endpoints) >= 256:
                raise ValueError("renderer endpoint limit exceeded")
            endpoints += (endpoint,)
        self._policy = Policy(endpoints, self.expires_at)
        self.sequence += 1


class _HostControl:
    def __init__(self, reader, scope):
        self.reader, self.scope = reader, scope

    async def readline(self):
        line = await self.reader.readline()
        if line in (b"live\n", b""):
            return line
        self.scope.extend(json.loads(line))
        print(json.dumps({"authorized": self.scope.sequence}), flush=True)
        return b"live\n"


async def main():
    reader = asyncio.StreamReader(limit=16384)
    protocol = asyncio.StreamReaderProtocol(reader)
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(lambda: protocol, sys.stdin.buffer)
    try:
        initial = json.loads(await asyncio.wait_for(reader.readline(), 5))
        scope = EndpointScope(Policy(tuple(initial["endpoints"]), initial["expires_at"]))
        if time.time() >= scope.expires_at:
            raise ValueError("expired renderer broker")
        await serve(scope, _HostControl(reader, scope), "/egress")
    finally:
        transport.close()


if __name__ == "__main__":
    asyncio.run(main())
