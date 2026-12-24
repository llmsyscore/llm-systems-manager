"""ci-admin-login.sh keeps the cookie the manager renews on a password change."""
import json
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "ci-admin-login.sh"


class _Manager(BaseHTTPRequestHandler):
    """Sign-in with a temporary password; changing it replaces the session cookie."""

    def _answer(self, code, cookie=None):
        self.send_response(code)
        if cookie:
            self.send_header("Set-Cookie", f"session={cookie}; Path=/")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        cookie = self.headers.get("Cookie", "")
        changed = self.server.changed
        self._answer(200 if changed and "new" in cookie else 403 if not changed and "temp" in cookie else 401)

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path == "/login":
            self._answer(302, "temp")
            return
        self.server.changed = json.loads(body)["current_password"] == "temp-pw"
        self._answer(200, "new")

    def log_message(self, *_a):
        pass


@pytest.mark.skipif(not (shutil.which("curl") and shutil.which("jq")), reason="needs curl and jq")
def test_first_sign_in_stays_signed_in_after_the_change(tmp_path):
    srv = HTTPServer(("127.0.0.1", 0), _Manager)
    srv.changed = False
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        r = subprocess.run(
            ["bash", "-c", f'. "{SCRIPT}"; ci_first_signin "{tmp_path}/jar" llmadmin temp-pw'],
            env={"PATH": "/usr/bin:/bin", "MGR_URL": f"http://127.0.0.1:{srv.server_port}"},
            capture_output=True, text=True, timeout=60)
    finally:
        srv.shutdown()
        srv.server_close()
    assert r.returncode == 0, r.stdout + r.stderr
