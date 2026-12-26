#!/usr/bin/env python3
"""Exercise native key-index splits, reopening, migration, and log reconciliation."""
import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import tempfile

from http_e2e import ROOT, expect, running


def fixture(path, mode):
    env = dict(os.environ, AFLAT_DB_PATH=str(path), FIXTURE_MODE=mode)
    result = subprocess.run([str(ROOT / "bin/history-fixture")], env=env,
                            cwd=path.parent, capture_output=True, timeout=20)
    assert result.returncode == 0, result


def run():
    create = {"If-None-Match": "*"}
    with tempfile.TemporaryDirectory(prefix="aflat-index-") as directory:
        root = Path(directory)
        path = root / "split.db"
        names = [f"k{i:03d}_" + "x" * 55 for i in range(140)]
        with running(path) as server:
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                responses = list(pool.map(lambda i: server.request("POST", names[i], {"i": i}, create), range(len(names))))
            for response in responses:
                expect(response, 201)
            for i in (0, 47, 70, 139):
                expect(server.request("PUT", names[i], {"updated": i}, {"If-Match": '"1"'}), 200)
                expect(server.request("DELETE", names[i], headers={"If-Match": '"2"'}), 204)
                made = expect(server.request("POST", names[i], {"recreated": i}, create), 201)
                assert made[1]["etag"] == '"4"'
                expect(server.request("PUT", names[i], {}, {"If-Match": '"1"'}), 412)
        with running(path) as server:
            for i, name in enumerate(names):
                response = expect(server.request("GET", name), 200)
                changed = i in (0, 47, 70, 139)
                assert response[1]["etag"] == ('"4"' if changed else '"1"'), response
                assert json.loads(response[2]) == ({"recreated": i} if changed else {"i": i})
            expect(server.request("GET", "absent"), 404)

        legacy = root / "legacy.db"
        fixture(legacy, "create")
        with running(legacy) as server:
            first = expect(server.request("GET", "legacy"), 200)
            assert first[1]["etag"] == '"2"'
            assert json.loads(first[2]) == {"legacy": True}
            expect(server.request("GET", "gone"), 404)
            for i in range(80):
                expect(server.request("GET", f"legacy_{i}_" + "x" * 42), 200)
        # Append complete history records without updating document_heads to
        # model an interrupted pointer update. Startup must reconcile them.
        fixture(legacy, "append")
        with running(legacy) as server:
            for name, version in (("legacy", 3), ("gone", 3), ("new_from_history", 1)):
                response = expect(server.request("GET", name), 200)
                assert response[1]["etag"] == f'"{version}"'
                assert json.loads(response[2]) == {"reconciled": True}
            expect(server.request("PUT", "legacy", {}, {"If-Match": '"2"'}), 412)
            expect(server.request("PUT", "legacy", {"next": True}, {"If-Match": '"3"'}), 200)
        with running(legacy) as server:
            assert expect(server.request("GET", "legacy"), 200)[1]["etag"] == '"4"'
    print("PASS: native index splits/reopen, legacy migration, tombstones, and stale-head reconciliation")


if __name__ == "__main__":
    run()
