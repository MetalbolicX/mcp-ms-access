"""A throwaway local PostgreSQL server for live tests (Windows, portable binaries)."""

from __future__ import annotations

import os
import random
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

#: Directory holding initdb, pg_ctl and psql. The live PostgreSQL tests are skipped without it.
PG_BIN_VARIABLE = "ACCESS_MCP_TEST_PG_BIN"
USER = "ana"
#: Needs brace quoting in a connection string, so a wrong cleanup would leave part of it behind.
PASSWORD = "s3;cr}et"  # noqa: S105 - only ever used by a server that lives for one test run


@contextmanager
def throwaway_postgres(folder: Path, setup_sql: str) -> Iterator[int]:
    """Run a password-protected server on a random 127.0.0.1 port; yield the port."""
    binaries = Path(os.environ[PG_BIN_VARIABLE])
    data, password_file = folder / "pgdata", folder / "pw"
    password_file.write_text(PASSWORD, encoding="utf-8")
    quiet = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    subprocess.run(
        [binaries / "initdb", "-D", data, "-U", USER, f"--pwfile={password_file}",
         "-A", "scram-sha-256", "-E", "UTF8", "--locale=C"],
        check=True, timeout=120, **quiet,
    )
    password_file.unlink()
    for _attempt in range(3):
        port = random.randint(20000, 40000)  # noqa: S311 - a port, not a secret
        started = subprocess.run(
            [binaries / "pg_ctl", "-D", data, "-l", folder / "pg.log",
             "-o", f"-p {port} -h 127.0.0.1", "-w", "-t", "30", "start"],
            check=False, timeout=60, **quiet,
        )
        if started.returncode == 0:
            break
    else:
        raise RuntimeError((folder / "pg.log").read_text(encoding="utf-8", errors="replace"))
    try:
        subprocess.run(
            [binaries / "psql", "-h", "127.0.0.1", "-p", str(port), "-U", USER, "-d", "postgres",
             "-v", "ON_ERROR_STOP=1", "-qc", setup_sql],
            check=True, timeout=60, env={**os.environ, "PGPASSWORD": PASSWORD}, **quiet,
        )
        yield port
    finally:
        subprocess.run(
            [binaries / "pg_ctl", "-D", data, "-m", "immediate", "stop"], check=False, timeout=60, **quiet
        )
