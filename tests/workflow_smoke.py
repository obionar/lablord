"""Exercise the installed-style CLI and the web UI against one disposable store."""
import json
import os
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.error import URLError
from http.cookiejar import CookieJar
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, build_opener
import re
import secrets
import sys

LAUNCHER = Path(__file__).resolve().parents[1] / "bin" / "lablord"
ENV = {key: value for key, value in os.environ.items() if key not in ("PYTHONPATH", "PYTHONHOME", "NOTIFY_SOCKET")}
ENV["PYTHONDONTWRITEBYTECODE"] = "1"


def check(store):
    command = [str(LAUNCHER), "--data-dir", store]

    def cli(*args):
        output = subprocess.check_output([*command, *args], env=ENV, text=True, timeout=10)
        return json.loads(output) if "--json" in args else output

    cli("init")
    sys.path.insert(0, str(LAUNCHER.parents[1] / "src"))
    from lablord import operator
    password = secrets.token_urlsafe(24)
    operator.save(store, "smoke", password)
    browser = build_opener(HTTPCookieProcessor(CookieJar()))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"

    def get(path, data=None):
        with browser.open(url + path, data, timeout=4) as response:
            return response.read().decode("utf-8")

    with subprocess.Popen([*command, "serve", "--port", str(port)], env=ENV, stdout=subprocess.DEVNULL) as server:
        try:
            for _ in range(50):
                try:
                    login = get("/login")
                    break
                except URLError:
                    if server.poll() is not None:
                        raise RuntimeError(f"LabLord exited before serving, code {server.returncode}")
                    time.sleep(.1)
            else:
                raise RuntimeError("LabLord never answered on loopback")

            token = re.search(r'name="_csrf" value="([^"]+)"', login)[1]
            assert "Pending repairs" in get("/login", urlencode(dict(username="smoke", password=password, _csrf=token)).encode())
            cid = str(cli("customers", "add", "--name", "Smoke customer", "--json")["id"])
            assert cli("customers", "show", cid, "--json")["customer"]["name"] == "Smoke customer"
            tid = str(cli("tickets", "new", "--customer", cid, "--model", "Bench Smoke",
                          "--issue", "Synthetic no-power intake", "--json")["id"])
            ticket = cli("tickets", "show", tid, "--json")
            assert ticket["customer_id"] == int(cid) and ticket["reported_issue"] == "Synthetic no-power intake"
            path = f"/tickets/{tid}"
            page = get(path)
            assert "Bench Smoke" in page and "Synthetic no-power intake" in page
            before = json.loads(get(path + "/version"))
            cli("tickets", "edit", tid, "--report", "Synthetic repair complete")
            assert json.loads(get(path + "/version"))["report_snapshot"] != before["report_snapshot"]
            assert "Synthetic repair complete" in get(path)

            cli("parts", "add", "--name", "Smoke test resistor", "--qty", "4")
            [part] = cli("parts", "list", "--search", "Smoke test resistor", "--json")
            pid = str(part["id"])
            cli("tickets", "parts", "add", tid, "--part", pid, "--qty", "2")
            assert cli("parts", "show", pid, "--json")["quantity"] == 2
            [used] = cli("tickets", "parts", "list", tid, "--json")
            assert used["component_id"] == int(pid) and used["quantity"] == 2
            assert "Smoke test resistor" in get(path)

            cli("tickets", "set", tid, "--status", "closed")
            cli("tickets", "set", tid, "--repaired", "yes")
            assert any(row["id"] == int(tid) for row in cli("tickets", "list", "--awaiting-pickup", "--json"))
            cli("tickets", "set", tid, "--picked-up", "yes")
            assert any(row["id"] == int(tid) for row in cli("tickets", "list", "--picked-up", "--unpaid", "--json"))
            cli("tickets", "set", tid, "--paid", "yes")
            ticket = cli("tickets", "show", tid, "--json")
            assert all(ticket[key] for key in ("closed", "repaired", "picked_up", "paid"))
        finally:
            if server.poll() is None:
                server.terminate()
                server.wait(timeout=5)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="lablord-workflow-") as data_dir:
        check(data_dir)
    print("Repair workflow passed: CLI intake, web visibility, report update, stock, pickup, and payment.")
