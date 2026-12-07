"""Owned web HTTP lifetime (04.49); reuse retrieval/http.py's acknowledged cleanup."""
from __future__ import annotations

import asyncio
from typing import Any

from pydantic_ai.toolsets import FunctionToolset


class WebToolset(FunctionToolset):
    # Reused with changes from agentogami@d6253a4 capabilities/retrieval/http.py:
    # HttpRetrievalToolset. Bind the same owned guarded client to both web tools;
    # preserve nested entry, failed-entry cleanup and cancellation-safe bounded close.
    def __init__(self, tools, *, backend, client_factory):
        super().__init__(tools)
        self._backend, self._client_factory = backend, client_factory
        self._client = None
        self._entries = 0
        self._cleanup_failed = False
        self._lifecycle = asyncio.Lock()

    async def __aenter__(self):
        async with self._lifecycle:
            if self._cleanup_failed or (self._entries == 0 and self._client is not None):
                raise RuntimeError("Web client cleanup did not finish")
            if self._entries == 0:
                client = self._client_factory()
                self._client = client
                try:
                    await client.__aenter__()
                except BaseException:
                    try:
                        await self._close_client()
                    except BaseException:
                        pass
                    raise
                self._backend._client = client
            self._entries += 1
        return self

    async def __aexit__(self, *exc_info: Any):
        async with self._lifecycle:
            if self._entries > 0:
                self._entries -= 1
            if self._entries == 0:
                try:
                    await self._close_client()
                except BaseException:
                    if len(exc_info) > 1 and exc_info[1] is not None:
                        raise exc_info[1]
                    raise

    async def _close_client(self):
        if self._cleanup_failed:
            raise RuntimeError("Web client cleanup did not finish")
        client = self._client
        if client is None:
            return
        close = asyncio.create_task(asyncio.wait_for(client.aclose(), timeout=self._backend._timeout_s))
        cancelled = None
        while not close.done():
            try:
                await asyncio.shield(close)
            except asyncio.CancelledError as error:
                if cancelled is None:
                    cancelled = error
            except Exception:
                break
        try:
            close.result()
        except BaseException:
            self._cleanup_failed = True
            self._backend._client = None
            if cancelled is not None:
                raise cancelled from None
            raise
        self._client = None
        self._backend._client = None
        if cancelled is not None:
            raise cancelled
