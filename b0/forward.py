"""One open port in front of the store: forward.py HOST:PORT listens on the same port.

SeaweedFS also opens its internal gRPC port (S3 port + 10000) wherever S3 listens, and no
option closes it. The query network therefore holds this forwarder, not the store."""

import asyncio
import sys

host, port = sys.argv[1].rsplit(":", 1)


async def copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except ConnectionError:
        pass
    finally:
        writer.close()


async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        store = await asyncio.open_connection(host, int(port))
    except OSError:
        writer.close()
        return
    await asyncio.gather(copy(reader, store[1]), copy(store[0], writer))


async def main() -> None:
    async with await asyncio.start_server(serve, "0.0.0.0", int(port)) as server:
        await server.serve_forever()


asyncio.run(main())
