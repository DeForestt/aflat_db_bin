#!/usr/bin/env python3
"""File-only checks of index splitting, restart and history migration."""
from pathlib import Path
import os
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def invoke(binary, path, **settings):
    env = dict(os.environ, AFLAT_DB_PATH=str(path), **settings)
    done = subprocess.run([str(ROOT / "bin" / binary)], env=env, cwd=path.parent,
                          capture_output=True, timeout=60)
    assert done.returncode == 0, done.stdout.decode(errors="replace") + done.stderr.decode(errors="replace")


def run():
    with tempfile.TemporaryDirectory(prefix="aflat-index-storage-") as directory:
        root = Path(directory)
        invoke("index-storage", root / "split.db", INDEX_TEST_MODE="bulk")
        legacy = root / "legacy.db"
        invoke("history-fixture", legacy, FIXTURE_MODE="create")
        invoke("index-storage", legacy, INDEX_TEST_MODE="legacy")
        invoke("history-fixture", legacy, FIXTURE_MODE="append")
        invoke("index-storage", legacy, INDEX_TEST_MODE="reconcile")
        invoke("index-storage", legacy, INDEX_TEST_MODE="reconcile")
        invoke("history-fixture", legacy, FIXTURE_MODE="ahead")
        before = legacy.read_bytes()
        env = dict(os.environ, AFLAT_DB_PATH=str(legacy), INDEX_TEST_MODE="reconcile")
        failed = subprocess.run([str(ROOT / "bin/index-storage")], env=env,
                                cwd=root, capture_output=True, timeout=30)
        assert failed.returncode != 0
        assert b"newer than readable revision history" in failed.stdout, failed
        assert legacy.read_bytes() == before, "Rejected startup must not downgrade the index"
    print("PASS: native index splits/reopen, migration, tombstones, pointer reconciliation, and corrupt-head rejection")


if __name__ == "__main__":
    run()
