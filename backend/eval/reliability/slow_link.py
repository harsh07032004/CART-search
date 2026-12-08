"""A TCP proxy that adds a fixed delay on the way to the search engine, standing in
for a hosted cluster in another data centre: python slow_link.py PORT TARGET_PORT MS"""

import asyncio
import sys

port, target, delay = int(sys.argv[1]), int(sys.argv[2]), float(sys.argv[3]) / 1000


async def pipe(reader, writer, wait):
    queue: asyncio.Queue = asyncio.Queue()

    async def read():
        while data := await reader.read(65536):
            queue.put_nowait((asyncio.get_running_loop().time() + wait, data))
        queue.put_nowait((0, b""))

    task = asyncio.create_task(read())
    while True:
        due, data = await queue.get()
        if not data:
            break
        await asyncio.sleep(max(0, due - asyncio.get_running_loop().time()))
        writer.write(data)
        await writer.drain()
    writer.close()
    task.cancel()


async def handle(reader, writer):
    up_reader, up_writer = await asyncio.open_connection("127.0.0.1", target)
    await asyncio.gather(pipe(reader, up_writer, delay), pipe(up_reader, writer, 0), return_exceptions=True)


async def main():
    async with await asyncio.start_server(handle, "127.0.0.1", port) as server:
        await server.serve_forever()


asyncio.run(main())
