"""A TCP proxy that can stop forwarding without closing anything, the way a
dropped route looks to both ends."""

import asyncio
from collections.abc import AsyncGenerator
import contextlib


class SilentProxy:
    def __init__(self, host: str, port: int) -> None:
        self._upstream = (host, port)
        self._silenced: list[asyncio.Event] = []
        self._server: asyncio.Server

    @property
    def port(self) -> int:
        return int(self._server.sockets[0].getsockname()[1])

    def silence(self) -> None:
        """Every connection open now stops forwarding; later ones work."""
        for silenced in self._silenced:
            silenced.set()

    async def _forward(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        silenced: asyncio.Event,
    ) -> None:
        while data := await reader.read(65536):
            if not silenced.is_set():
                writer.write(data)
        writer.close()

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        silenced = asyncio.Event()
        self._silenced.append(silenced)
        upstream_reader, upstream_writer = await asyncio.open_connection(
            *self._upstream
        )
        with contextlib.suppress(ConnectionError):
            await asyncio.gather(
                self._forward(reader, upstream_writer, silenced),
                self._forward(upstream_reader, writer, silenced),
            )

    @contextlib.asynccontextmanager
    async def running(self) -> AsyncGenerator[SilentProxy]:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        try:
            yield self
        finally:
            self._server.close()
