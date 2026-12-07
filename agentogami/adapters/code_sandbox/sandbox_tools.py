"""S1 / the helper an execute_code script imports to call the agent's own read tools (standard library only).

    from sandbox_tools import call
    page = call('web_fetch', url='https://example.com')

`call(name, **args)` sends one request over the private channel the sandbox server gave this process (the inherited
socket named by AGENTOGAMI_TOOLS_FD) and returns the tool's result; a refusal or a tool error raises ToolError with its
text. `from sandbox_tools import web_fetch` works too (PEP 562). The host's dispatch decides every call: only the agent's
own read tools are reachable, at most 50 per execute_code, and a write is refused and recorded.

Pattern from hermes-agent@89a6e05d tools/code_execution_tool.py (the generated `hermes_tools` module: one function per
tool, each a request over the session's socket), with changes: one generic `call`, no generated stubs.
"""
import json
import os
import socket

__all__ = ['ToolError', 'call']

_CHANNEL = None


class ToolError(Exception):
    """A tool call the host refused or that failed; the message says why."""


def _channel():
    global _CHANNEL
    if _CHANNEL is None:
        value = os.environ.get('AGENTOGAMI_TOOLS_FD')
        if value is None or not value.isdigit():
            raise ToolError('no tool channel: sandbox_tools works only inside execute_code')
        sock = socket.socket(fileno=int(value))
        _CHANNEL = (sock, sock.makefile('rb'))
    return _CHANNEL


def call(name, **args):
    sock, reader = _channel()
    sock.sendall(json.dumps({'tool': name, 'args': args}, ensure_ascii=True).encode('ascii') + b'\n')
    line = reader.readline()
    if not line:
        raise ToolError('the tool channel closed')
    answer = json.loads(line)
    if 'error' in answer:
        raise ToolError(str(answer['error']))
    return answer.get('result')


def __getattr__(name):
    if name.startswith('_'):
        raise AttributeError(name)
    return lambda **args: call(name, **args)
