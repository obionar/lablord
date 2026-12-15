"""Legacy bridge only. Do not start with the built-in Unix listener; see README."""
import asyncio
import os
import runpy
import stat
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


async def relay(reader, writer, port):
    async def copy(source, target):
        while chunk := await source.read(65536):
            target.write(chunk)
            await target.drain()
        target.write_eof()

    upstream = None
    try:
        incoming, upstream = await asyncio.open_connection("127.0.0.1", port)
        await asyncio.gather(copy(reader, upstream), copy(incoming, writer))
    except OSError:
        pass  # The browser can retry if the web app is restarting.
    finally:
        writer.close()
        if upstream is not None:
            upstream.close()


async def main():
    state = ROOT / ".run"
    state.mkdir(mode=0o700, exist_ok=True)
    info = state.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise RuntimeError(f"{state} must be a private directory owned by the LabLord service user")
    path = state / "browser.sock"
    port = runpy.run_path(str(ROOT / "config.py"))["DEFAULT_PORT"]
    async with await asyncio.start_unix_server(lambda r, w: relay(r, w, port), path=path) as server:
        path.chmod(0o600)
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())