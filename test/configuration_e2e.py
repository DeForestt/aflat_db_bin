#!/usr/bin/env python3
"""Verify dotenv and auth configuration through a file/pipe-only fixture."""
from pathlib import Path
import os
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "integration-test-secret-32-characters-long"
BINARY = ROOT / "bin/config-fixture"
KEYS = ("AFLAT_DB_PATH", "AFLAT_DB_TOKEN", "AFLAT_DB_PORT",
        "AFLAT_DB_MAX_CONNECTIONS", "LOG_LEVEL")


def check(root, env, expected, changed):
    process = subprocess.Popen([str(BINARY)], env=env, cwd=root, stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        actual = [process.stdout.readline().rstrip("\n") for _ in range(5)]
        assert actual == expected + ["READY"], actual
        (root / ".env").write_text(changed)
        output, errors = process.communicate("x", timeout=10)
        assert process.returncode == 0, (output, errors)
        assert output.startswith("SNAPSHOT OK\n"), output
        assert "fixture error" in output and "fixture info" not in output and "fixture debug" not in output, output
        assert ("fixture warning" in output) == (expected[2] == "WARNING"), output
        assert TOKEN not in output
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)


def run():
    with tempfile.TemporaryDirectory(prefix="aflat-dotenv-") as directory:
        root = Path(directory)
        env = {key: value for key, value in os.environ.items() if key not in KEYS}
        contents = (f'AFLAT_DB_PATH="file.db"\nAFLAT_DB_TOKEN="{TOKEN}"\n'
                    'AFLAT_DB_PORT=8123\nAFLAT_DB_MAX_CONNECTIONS=3\nLOG_LEVEL=ERROR\n')
        (root / ".env").write_text(contents)
        changed = contents.replace(TOKEN, "different-secret-of-at-least-32-characters")
        check(root, env, ["8123", "3", "ERROR", "file.db"], changed)

        (root / ".env").write_text(contents.replace("8123", "invalid").replace(TOKEN, "wrong"))
        override = dict(env, AFLAT_DB_PATH="process.db", AFLAT_DB_TOKEN=TOKEN,
                        AFLAT_DB_PORT="8124", AFLAT_DB_MAX_CONNECTIONS="5", LOG_LEVEL="WARNING")
        check(root, override, ["8124", "5", "WARNING", "process.db"], changed)

        for invalid, supplied in ((contents, dict(override, AFLAT_DB_TOKEN="")),
                                  (contents.replace("8123", "65536"), env),
                                  (contents.replace("LOG_LEVEL=ERROR", "LOG_LEVEL=INVALID"), env)):
            (root / ".env").write_text(invalid)
            failed = subprocess.run([str(BINARY)], env=supplied, cwd=root,
                                    capture_output=True, timeout=10)
            assert failed.returncode != 0, failed
    print("PASS: dotenv fallback, process precedence, validation, and auth token snapshot")


if __name__ == "__main__":
    run()
