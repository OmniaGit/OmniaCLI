"""Where the builds' results are uploaded (omniacli/uploads.py): the
destinations kept 0600 without showing their passwords, the program of
each protocol, a real https upload read back from its download address."""

import asyncio
import base64
import email.parser
import http.server
import ssl
import stat
import subprocess
import threading

import pytest

from omniacli import ops, uploads
from omniacli.jobs import Job, JobFailed


def https(**more):
    return {"protocol": "https", "host": "www.example.com", "username": "up", "password": 's3cr"et\\x',
            "channels": {"candidate": {"path": "/upload", "download": "https://www.example.com/download/candidate/"},
                         "stable": "/upload_stable"}, **more}


def test_destinations_are_kept_0600_without_showing_the_password(tmp_path):
    path = tmp_path / "uploads.yaml"
    assert uploads.load(path) == {}
    dest = uploads.check("download-omnia", https())
    assert dest.channels["candidate"] == uploads.Channel("/upload", "https://www.example.com/download/candidate")
    assert dest.channels["stable"] == uploads.Channel("/upload_stable")
    uploads.save(path, {dest.name: dest})
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert uploads.load(path) == {"download-omnia": dest}
    public = dest.public()
    assert public["password_set"] is True and "s3cr" not in str(public)
    assert uploads.resolve({dest.name: dest}, "download-omnia:stable") == (dest, "stable")
    for target, why in (("nope:stable", "no upload destination nope"), ("download-omnia:release", "no channel release"),
                        ("download-omnia", "<destination>:<channel>")):
        with pytest.raises(uploads.UploadError, match=why):
            uploads.resolve({dest.name: dest}, target)


@pytest.mark.parametrize("more, why", [
    ({"protocol": "scp"}, "the protocol is one of"),
    ({"host": "a b"}, "not a host name"),
    ({"port": 70000}, "the port is"),
    ({"username": ""}, "a user is needed"),
    ({"password": ""}, "a password is needed"),
    ({"key": "/k"}, "key and host key are for sftp"),
    ({"channels": {}}, "at least one channel"),
    ({"channels": {"Stable": "/x"}}, "not a channel's name"),
    ({"channels": {"stable": "x"}}, "the path is absolute"),
    ({"channels": {"stable": "/a/../b"}}, "the path is absolute"),
    ({"channels": {"stable": {"path": "/x", "download": "http://h/x"}}}, "download is an https address"),
    ({"protocol": "sftp"}, "not a password"),
    ({"protocol": "sftp", "password": ""}, "sftp needs key"),
    ({"protocol": "sftp", "password": "", "key": "/k"}, "host key"),
    ({"protocol": "sftp", "password": "", "key": "/k", "host_key": "nonsense"}, "not a known_hosts line"),
])
def test_a_destination_that_is_wrong_is_refused(more, why):
    with pytest.raises(uploads.UploadError, match=why):
        uploads.check("d", https(**more))


HOST_KEY = "frs.example.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOqx4mR0K1QeW0b7c0b0aWb1f8Q1m2Ylq0cX3Wm1t7pD"


def test_the_program_of_each_protocol(tmp_path):
    file = tmp_path / "setup.exe"
    file.write_bytes(b"x")
    # https: a multipart POST, the login on curl's standard input
    cmd, given = uploads.command(uploads.check("d", https()), "candidate", file, "test_P_2026.1.4.exe")
    assert cmd[:4] == ["curl", "-sS", "--fail", "--connect-timeout"] and cmd[cmd.index("-K") + 1] == "-"
    assert cmd[-2:] == [f"files=@{file};filename=test_P_2026.1.4.exe;type=application/octet-stream",
                        "https://www.example.com/upload"]
    assert given == b'user = "up:s3cr\\"et\\\\x"\n' and not any("s3cr" in c for c in cmd)
    # ftps: TLS required, the folder made when missing
    dest = uploads.check("d", https(protocol="ftps", host="62.149.141.10", port=21,
                                    channels={"release": "/www/release"}))
    cmd, given = uploads.command(dest, "release", file, "P.exe")
    assert "--ssl-reqd" in cmd and "--ftp-create-dirs" in cmd
    assert cmd[-3:] == ["-T", str(file), "ftp://62.149.141.10:21/www/release/P.exe"]
    cmd, _ = uploads.command(uploads.check("d", https(protocol="ftp", channels={"r": "/"})), "r", file, "P.exe")
    assert "--ssl-reqd" not in cmd and cmd[-1] == "ftp://www.example.com/P.exe"
    # sftp: OpenSSH's sftp, a key, the host key checked strictly
    dest = uploads.check("sf", {"protocol": "sftp", "host": "frs.example.com", "username": "me", "key": "/srv/id",
                                "host_key": HOST_KEY + "\n\n", "channels": {"candidate": "/home/pfs/Candidate/"}})
    known = uploads.known_hosts_file(tmp_path / "uploads.yaml", dest)
    assert known.read_text() == HOST_KEY + "\n" and stat.S_IMODE(known.stat().st_mode) == 0o600
    cmd, given = uploads.command(dest, "candidate", file, "P.exe", known)
    assert cmd[0] == "sftp" and cmd[-1] == "me@frs.example.com" and "StrictHostKeyChecking=yes" in cmd
    assert f"UserKnownHostsFile={known}" in cmd and "BatchMode=yes" in cmd
    assert given == (f'-mkdir "/home"\n-mkdir "/home/pfs"\n-mkdir "/home/pfs/Candidate"\n'
                     f'put "{file}" "/home/pfs/Candidate/P.exe"\n').encode()
    for name in ("../x.exe", "a b.exe", ""):
        with pytest.raises(uploads.UploadError, match="cannot be uploaded"):
            uploads.command(dest, "candidate", file, name, known)


class Site(http.server.BaseHTTPRequestHandler):
    """uploadserver behind nginx, as client_utils' upload_exe posts to it:
    /upload takes the multipart field files with basic auth (204), and
    /download/<name> serves what it took."""
    files: dict = {}
    login = "Basic " + base64.b64encode(b"up:pw").decode()

    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.headers.get("Authorization") != self.login:
            self.send_response(401)
            self.end_headers()
            return
        body = self.rfile.read(int(self.headers["Content-Length"]))
        message = email.parser.BytesParser().parsebytes(
            b"Content-Type: " + self.headers["Content-Type"].encode() + b"\r\n\r\n" + body)
        for part in message.get_payload():
            if part.get_param("name", header="content-disposition") == "files":
                self.files[part.get_filename()] = part.get_payload(decode=True)
        self.send_response(204)
        self.end_headers()

    def do_HEAD(self):
        self.do_GET(body=False)

    def do_GET(self, body=True):
        data = self.files.get(self.path.rsplit("/", 1)[-1])
        if data is None:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(data) + (1 if self.path.endswith("short.exe") else 0)))
        self.end_headers()
        if body:
            self.wfile.write(data)


@pytest.fixture
def site(tmp_path, monkeypatch):
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=localhost",
                    "-addext", "subjectAltName=DNS:localhost", "-keyout", str(key), "-out", str(cert)],
                   check=True, capture_output=True)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    # curl and httpx trust the test's certificate, and nothing else changes
    monkeypatch.setitem(ops._ENV, "CURL_CA_BUNDLE", str(cert))
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    Site.files = {}
    yield server.server_address[1]
    server.shutdown()


async def test_a_real_https_upload_read_back(tmp_path, site):
    base = f"https://localhost:{site}"
    dest = uploads.check("download-omnia", {"protocol": "https", "host": "localhost", "port": site, "username": "up",
                                            "password": "pw", "channels": {"candidate": {
                                                "path": "/upload", "download": f"{base}/download"}}})
    file = tmp_path / "made.exe"
    file.write_bytes(b"MZ" + bytes(range(256)) * 100)
    job = Job(id="t", title="t", instances=[], source="test")
    done = await uploads.upload(job, tmp_path / "uploads.yaml", dest, "candidate", file, "test_P_2026.1.4.exe")
    assert Site.files["test_P_2026.1.4.exe"] == file.read_bytes()
    assert done == {"destination": "download-omnia", "channel": "candidate", "name": "test_P_2026.1.4.exe",
                    "size": file.stat().st_size, "url": f"{base}/download/test_P_2026.1.4.exe", "checked": True}
    assert not any("pw" in line.split(":")[-1] for line in job.lines if "upload" in line)
    # served back with another size: the upload fails
    with pytest.raises(JobFailed, match="serves .* bytes, not"):
        await uploads.upload(job, tmp_path / "uploads.yaml", dest, "candidate", file, "short.exe")
    # a password the server refuses: curl fails
    wrong = uploads.check("download-omnia", {**dest.to_dict(), "password": "no"})
    with pytest.raises(JobFailed, match="curl exited with 22"):
        await uploads.upload(job, tmp_path / "uploads.yaml", wrong, "candidate", file, "x.exe")


async def test_the_host_keys_of_a_server_and_their_fingerprints(monkeypatch):
    async def keyscan(cmd, timeout=None):
        assert cmd == ["ssh-keyscan", "-T", "10", "-p", "2222", "frs.example.com"]
        return 0, "# frs.example.com:2222 SSH-2.0-OpenSSH\n" + HOST_KEY + "\n"
    monkeypatch.setattr(uploads, "capture", keyscan)
    found = await uploads.scan_host_key("frs.example.com", 2222)
    digest = base64.b64encode(__import__("hashlib").sha256(base64.b64decode(HOST_KEY.split()[2])).digest())
    assert found == [{"line": HOST_KEY, "type": "ssh-ed25519",
                      "fingerprint": "SHA256:" + digest.decode().rstrip("=")}]
    with pytest.raises(uploads.UploadError, match="not a host name"):
        await uploads.scan_host_key("a b")
    assert asyncio.iscoroutinefunction(uploads.upload)
