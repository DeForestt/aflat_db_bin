#!/usr/bin/env python3
"""Black-box checks against the compiled AFlat service and real aflat_db files."""
import concurrent.futures
import contextlib
import http.client
import json
import os
import resource
from pathlib import Path
import socket
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "integration-test-secret-32-characters-long"
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Service:
    def __init__(self, path):
        self.path = path
        self.cwd = Path(path).parent
        self.port = free_port()
        self.env = dict(os.environ, AFLAT_DB_TOKEN=TOKEN, AFLAT_DB_PATH=str(path),
                        AFLAT_DB_PORT=str(self.port), LOG_LEVEL="INFO")
        self.env.pop("AFLAT_DB_MAX_CONNECTIONS", None)
        self.log = tempfile.TemporaryFile()
        self.process = None

    def start(self):
        self.process = subprocess.Popen([str(ROOT / "bin/a.out")], env=self.env,
                                        stdout=self.log, stderr=self.log, cwd=self.cwd)
        end = time.monotonic() + 10
        while time.monotonic() < end:
            if self.process.poll() is not None:
                self.log.seek(0)
                raise AssertionError(self.log.read().decode(errors="replace"))
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=.2):
                    return self
            except OSError:
                time.sleep(.03)
        raise AssertionError("Service did not start")

    def stop(self):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            self.process.wait(timeout=10)

    def request(self, method, key, body=None, headers=None, auth=True, raw=None):
        values = {"Authorization": "Bearer " + TOKEN} if auth else {}
        if body is not None:
            raw = json.dumps(body, ensure_ascii=False).encode()
            values["Content-Type"] = "application/json"
        values.update(headers or {})
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        try:
            conn.request(method, "/documents/" + key, raw, values)
            response = conn.getresponse()
            return response.status, {key.lower(): value for key, value in response.getheaders()}, response.read()
        finally:
            conn.close()


@contextlib.contextmanager
def running(path):
    service = Service(path)
    try:
        yield service.start()
    except Exception:
        import sys
        logs = os.pread(service.log.fileno(), os.fstat(service.log.fileno()).st_size, 0)
        print(logs.decode(errors="replace"), file=sys.stderr)
        raise
    finally:
        service.stop()
        service.log.close()


def expect(response, status):
    assert response[0] == status, (status, response)
    return response


def raw_status(server, request):
    with socket.create_connection(("127.0.0.1", server.port), timeout=7) as sock:
        sock.sendall(request)
        response = b""
        while b"\r\n" not in response:
            chunk = sock.recv(4096)
            assert chunk, "Connection closed without an HTTP status"
            response += chunk
        return int(response.split(b" ", 2)[1])


def run():
    with tempfile.TemporaryDirectory(prefix="aflat-http-db-") as directory:
        path = Path(directory) / "test.db"
        with running(path) as server:
            expect(server.request("GET", "example", auth=False), 401)
            expect(server.request("POST", "example", {"v": 1}), 428)
            create = {"If-None-Match": "*"}
            document = {"text": 'quotes " newline\n café', "items": [1, True, None]}
            made = expect(server.request("POST", "example", document, create), 201)
            assert made[1]["etag"] == '"1"'
            assert json.loads(made[2]) == document
            expect(server.request("POST", "example", {}, create), 412)
            fresh = expect(server.request("GET", "example"), 200)
            assert json.loads(fresh[2]) == document
            assert fresh[1].get("x-cache") != "HIT"
            cached = expect(server.request("GET", "example"), 200)
            assert cached[1].get("x-cache") == "HIT", cached
            assert cached[1]["etag"] == '"1"'
            assert json.loads(cached[2]) == document
            expect(server.request("GET", "example", auth=False), 401)
            expect(server.request("GET", "example", headers={"Authorization": "Bearer wrong"}), 401)
            variant = expect(server.request("GET", "example?view=1"), 200)
            assert variant[1].get("x-cache") != "HIT"
            assert expect(server.request("GET", "example?view=1"), 200)[1].get("x-cache") == "HIT"
            expect(server.request("PUT", "example", {}), 428)
            expect(server.request("PUT", "example", {}, {"If-Match": '"2"'}), 412)
            updated = expect(server.request("PUT", "example", {"v": 2}, {"If-Match": '"1"'}), 200)
            assert updated[1]["etag"] == '"2"'
            current = expect(server.request("GET", "example"), 200)
            assert current[1].get("x-cache") != "HIT", current
            assert current[1]["etag"] == '"2"'
            assert json.loads(current[2]) == {"v": 2}
            assert expect(server.request("GET", "example"), 200)[1].get("x-cache") == "HIT"
            query_updated = expect(server.request("GET", "example?view=1"), 200)
            assert query_updated[1].get("x-cache") != "HIT"
            assert query_updated[1]["etag"] == '"2"'
            expect(server.request("DELETE", "example", headers={"If-Match": '"1"'}), 412)
            assert expect(server.request("GET", "example"), 200)[1].get("x-cache") == "HIT"
            expect(server.request("DELETE", "example", headers={"If-Match": '"2"'}), 204)
            for _ in range(2):
                missing = expect(server.request("GET", "example"), 404)
                assert missing[1].get("x-cache") != "HIT"
            recreated = expect(server.request("POST", "example", {}, create), 201)
            assert recreated[1]["etag"] == '"4"', recreated
            expect(server.request("PUT", "example", {}, {"If-Match": '"1"'}), 412)

            # Exactly one competing create can observe an absent document.
            with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
                results = list(pool.map(lambda i: server.request("POST", "race", {"winner": i}, create), range(16)))
            assert [r[0] for r in results].count(201) == 1, results
            assert [r[0] for r in results].count(412) == 15, results

            # Exactly one update using the same ETag may commit.
            with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
                results = list(pool.map(lambda i: server.request("PUT", "race", {"winner": i}, {"If-Match": '"1"'}), range(16)))
            assert [r[0] for r in results].count(200) == 1, results
            assert [r[0] for r in results].count(412) == 15, results
            assert expect(server.request("GET", "race"), 200)[1]["etag"] == '"2"'

            # Force page growth with unrelated concurrent writes and reads.
            with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
                results = list(pool.map(lambda i: server.request("POST", f"key_{i}", {"i": i, "data": "x" * 600}, create), range(24)))
            for response in results:
                expect(response, 201)
            for i in range(24):
                assert json.loads(expect(server.request("GET", f"key_{i}"), 200)[2])["i"] == i

            # Race reads/cache fills against writes, then verify every read
            # started after each write acknowledgment sees its new revision.
            expect(server.request("POST", "coherence", {"v": 0}, create), 201)
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                for version in range(1, 5):
                    readers = [pool.submit(server.request, "GET", "coherence") for _ in range(8)]
                    expect(server.request("PUT", "coherence", {"v": version}, {"If-Match": f'"{version}"'}), 200)
                    for reader in readers:
                        expect(reader.result(), 200)
                    after = list(pool.map(lambda _: server.request("GET", "coherence"), range(8)))
                    for response in after:
                        expect(response, 200)
                        assert response[1]["etag"] == f'"{version + 1}"', response
                        assert json.loads(response[2]) == {"v": version}, response

            # Existing-file and hard-link aliases cannot bypass process ownership.
            for alias in (path, Path(directory) / "alias.db"):
                if alias != path:
                    os.link(path, alias)
                second = Service(alias)
                result = subprocess.run([str(ROOT / "bin/a.out")], env=second.env,
                                        capture_output=True, timeout=10, cwd=second.cwd)
                second.log.close()
                assert result.returncode != 0, result
                assert b"already owned" in result.stdout, result

            expect(server.request("GET", "bad/key"), 400)
            expect(server.request("POST", "invalid", raw=b"not-json", headers={"Content-Type": "application/json", **create}), 400)
            expect(server.request("POST", "invalid", raw=b"[]", headers={"Content-Type": "application/json", **create}), 400)
            expect(server.request("POST", "invalid", {"data": "x" * 2100}, create), 413)
            deep = b'{"a":' * 33 + b'0' + b'}' * 33
            expect(server.request("POST", "invalid", raw=deep, headers={"Content-Type": "application/json", **create}), 400)
            expect(server.request("POST", "invalid", raw=b"{}", headers=create), 415)
            for invalid in (b'{} trailing', b'{} {}', b'{"x":1,}',
                            b'{"x":[1,]}', b'{"x":2147483648}', b'{"x":01}',
                            b'{"x":-1}', b'{"x":1.5}', b'{}\0junk',
                            b'{"x":"\xc0\x80"}', b'{"x":"\xed\xa0\x80"}'):
                expect(server.request("POST", "invalid", raw=invalid,
                                      headers={"Content-Type": "application/json", **create}), 400)
            assert raw_status(server, b"POST /documents/x HTTP/1.1\r\nContent-Length: 9000\r\n\r\n") == 413
            assert raw_status(server, b"GET /documents/x HTTP/1.1\r\nX-Large: " + b"x" * 5000 + b"\r\n\r\n") == 431
            assert raw_status(server, b"POST /documents/x HTTP/1.1\r\nContent-Length: 0\r\nContent-Length: 1\r\n\r\n") == 400
            assert raw_status(server, b"GET /documents/x HTTP/1.1\r\nIncomplete: ") == 408
            escaped = b'{"nul":"\\u0000","unicode":"\\u20ac","quoted":"\\\\\\\""}'
            saved = expect(server.request("POST", "escaped", raw=escaped,
                                          headers={"Content-Type": "application/json", **create}), 201)
            assert saved[2] == escaped, saved
            assert path.stat().st_mode & 0o777 == 0o600
            logs = os.pread(server.log.fileno(), os.fstat(server.log.fileno()).st_size, 0).decode()
            assert "[request_id=" in logs, logs
            assert "[GET] /documents/example 401 Unauthorized" in logs, logs
            assert "[GET] /documents/example 200 OK" in logs, logs
            assert "[WARNING]" in logs and "[INFO]" in logs, logs
            assert TOKEN not in logs and "Bearer wrong" not in logs
            assert document["text"] not in logs

        with running(path) as server:
            assert expect(server.request("GET", "example"), 200)[1]["etag"] == '"4"'
            assert expect(server.request("GET", "race"), 200)[1]["etag"] == '"2"'
            for i in range(24):
                assert json.loads(expect(server.request("GET", f"key_{i}"), 200)[2])["i"] == i

        # Drain detached tasks and release resources on a normal finite run.
        finite = Service(path)
        finite.env["AFLAT_DB_MAX_CONNECTIONS"] = "2"
        try:
            finite.start()  # The readiness connection is the first acceptance.
            expect(finite.request("GET", "race"), 200)
            assert finite.process.wait(timeout=10) == 0
        finally:
            finite.stop()
            finite.log.close()

        # Invalid existing files must survive startup byte-for-byte.
        corrupt = Path(directory) / "corrupt.db"
        corrupt.write_bytes(b"do not truncate me")
        service = Service(corrupt)
        failed = subprocess.run([str(ROOT / "bin/a.out")], env=service.env, capture_output=True, timeout=10, cwd=service.cwd)
        service.log.close()
        assert failed.returncode != 0
        assert corrupt.read_bytes() == b"do not truncate me"

        corrupt.write_bytes(b"BAD" + b"\0" * 8189)
        original = corrupt.read_bytes()
        service = Service(corrupt)
        failed = subprocess.run([str(ROOT / "bin/a.out")], env=service.env, capture_output=True, timeout=10, cwd=service.cwd)
        service.log.close()
        assert failed.returncode != 0
        assert corrupt.read_bytes() == original
    print("PASS: HTTP CRUD, logging, authenticated caching/invalidation, concurrent creates/CAS, page growth, restart, locking, and validation")


if __name__ == "__main__":
    run()
