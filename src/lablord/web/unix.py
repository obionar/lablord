import os
import socket
import stat
from contextlib import contextmanager
from fcntl import LOCK_EX, LOCK_NB, flock
from pathlib import Path
from socketserver import TCPServer
from threading import Thread


@contextmanager
def listener(path, tcp, server_class, handler):
    path = Path(path).expanduser().absolute()
    path.parent.mkdir(mode=0o700, exist_ok=True)
    directory = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise RuntimeError(f"{path.parent} must be a private directory owned by the LabLord service user")
        flock(directory, LOCK_EX | LOCK_NB)
        if not path.is_symlink() and path.is_socket():
            with socket.socket(socket.AF_UNIX) as probe:
                probe.settimeout(1)
                try:
                    probe.connect(os.fspath(path))
                except ConnectionRefusedError:
                    path.unlink()
                except FileNotFoundError:
                    pass
                else:
                    raise RuntimeError(f"a browser listener is already using {path}")

        class UnixServer(server_class):
            address_family = socket.AF_UNIX

            def server_bind(self):
                TCPServer.server_bind(self)
                self.server_name, self.server_port = tcp.server_name, tcp.server_port
                self.setup_environ()

            def get_request(self):
                client, _ = super().get_request()
                return client, ("127.0.0.1", 0)

        with UnixServer(os.fspath(path), handler) as server:
            try:
                path.chmod(0o600)
                server.set_app(tcp.get_app())
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    yield
                finally:
                    server.shutdown()
                    thread.join()
            finally:
                path.unlink(missing_ok=True)
    finally:
        os.close(directory)
