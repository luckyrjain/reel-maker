# ruff: noqa: F811 -- pytest fixtures are imported by name
"""The child's app with its own database user, on a real PostgreSQL (migration 0024). Skipped where no server
is installed; tests/learning_stack.py checks the same in the real containers, and the rules of pg_hba.conf."""
import glob
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import yaml
from sqlalchemy import create_engine, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import sessionmaker

from api import child_app, models
from api.db import get_db
from engine.learning import children as C
from test_child_app import KEY, Clock, clock, content, learn, offered, start  # noqa: F401
from test_learning_packages import _media_dir, lesson, released  # noqa: F401

ROOT = Path(__file__).parent.parent
CHILD = "kls_child_app"
SERVERS = sorted(glob.glob("/usr/lib/postgresql/*/bin"))
ALL_TABLES = {t.name for t in models.Base.metadata.sorted_tables}


@pytest.fixture(scope="module")
def server():
    """(the owner's engine, the child app's engine), after all migrations."""
    if not SERVERS and not os.environ.get("CI"):    # there, a missing server must not pass unseen
        pytest.skip("PostgreSQL is not installed")
    folder = Path(tempfile.mkdtemp(prefix="pg", dir="/tmp"))
    as_user = {"user": "postgres"} if os.geteuid() == 0 else {}   # PostgreSQL refuses to run as root
    if as_user:
        shutil.chown(folder, "postgres")

    def run(tool, *args):
        subprocess.run([f"{SERVERS[-1]}/{tool}", *args], check=True, capture_output=True, cwd="/", **as_user)

    run("initdb", "-D", f"{folder}/data", "-U", "reelmaker", "--auth=scram-sha-256", f"--pwfile={_password(folder)}")
    run("pg_ctl", "-D", f"{folder}/data", "-w", "-l", f"{folder}/log", "-o", f"-c listen_addresses= -k {folder}", "start")
    try:
        url = "postgresql+psycopg2://{0}:{1}@/{2}?host=" + str(folder)
        first = create_engine(url.format("reelmaker", "reelmaker", "postgres"), isolation_level="AUTOCOMMIT")
        with first.connect() as c:
            c.execute(text("CREATE DATABASE reelmaker"))
        first.dispose()
        owner = url.format("reelmaker", "reelmaker", "reelmaker")
        for step in (["upgrade", "head"], ["downgrade", "0023"], ["upgrade", "head"]):   # the user stays, so twice
            subprocess.run([sys.executable, "-m", "alembic", *step], check=True, cwd=ROOT, capture_output=True,
                           env={**os.environ, "DATABASE_URL": owner})
        engines = create_engine(owner), create_engine(url.format(CHILD, CHILD, "reelmaker"))
        yield engines
        for engine in engines:
            engine.dispose()
    finally:
        run("pg_ctl", "-D", f"{folder}/data", "-m", "immediate", "stop")
        shutil.rmtree(folder, ignore_errors=True)


def _password(folder):
    file = folder / "password"
    file.write_text("reelmaker")
    file.chmod(0o644)
    return file


def test_everything_a_child_does_works_with_the_few_rights(server, clock):
    from fastapi.testclient import TestClient
    owner, limited = server
    child_sessions = sessionmaker(bind=limited, autoflush=False)

    def session():
        with child_sessions() as db:
            yield db

    child_app.app.dependency_overrides[get_db] = session
    client = TestClient(child_app.app, base_url="https://localhost", follow_redirects=False)
    try:
        with sessionmaker(bind=owner, autoflush=False)() as db:
            codes = content(db)
            child = C.add_child(db, "Asha", confirmed_age_band=True)
            assert client.post("/pair", data={"code": "WRNG-CODE"}).status_code == 403
            assert client.post("/pair", data={"code": C.create_pairing_code(db, child.id)}).status_code == 303
            released(db, lesson("M01-F90", theme="trains"))
            assert client.post("/theme", data={"theme": "trains"}).status_code == 303
            db.refresh(child)
            assert child.theme == "trains"
            child.theme = "neutral"
            db.commit()
            learn(client)
            child.next_code = codes[0]
            db.commit()
            code = start(client)
            page = client.get(f"/activities/{code}").text
            for sound in re.findall(r"/media/\w{64}", page)[:1]:
                assert client.get(sound).status_code == 200
            assert client.post(f"/activities/{code}/hint").status_code < 400
            assert client.post(f"/activities/{code}/answer", data={"choice": 1, "key": KEY}).status_code == 303
            code = start(client)
            assert client.post(f"/activities/{code}/skip").status_code == 303
            assert client.get("/journal").status_code == client.get("/again").status_code == 200
            offered(client)
            db.expire_all()
            assert child.next_code is None
            kinds = [e.type for e in db.query(models.LearningEvent).order_by(models.LearningEvent.seq)]
            assert kinds == ["open", "finish", "open", "hint", "answer", "open", "skip"]
    finally:
        child_app.app.dependency_overrides.clear()


def refused(engine, sql):
    with engine.connect() as c, pytest.raises(ProgrammingError, match="permission denied|must be owner"):
        c.execute(text(sql))


def test_it_sees_nothing_of_the_reels_and_cannot_rewrite_history(server):
    _, limited = server
    readable = {"kls_package", "kls_lesson", "kls_course", "kls_chapter", "kls_studio", "kls_child", "kls_pairing_code",
                "kls_device", "kls_shown", "kls_event"}
    assert {"credentials", "reels", "kls_approval"} <= ALL_TABLES - readable
    for table in ALL_TABLES - readable:
        refused(limited, f"SELECT 1 FROM {table}")
    for table in ALL_TABLES:
        refused(limited, f"DELETE FROM {table}")
        refused(limited, f"TRUNCATE {table}")
    for table in ALL_TABLES - {"kls_device", "kls_shown", "kls_event"}:
        refused(limited, f"INSERT INTO {table} DEFAULT VALUES")
    for change in ("kls_event SET correct = true", "kls_package SET status = 'released'", "kls_child SET status = 'active'",
                   "kls_child SET alias = 'x'", "kls_device SET revoked_at = NULL", "kls_pairing_code SET expires_at = now()",
                   "kls_shown SET family = NULL"):
        refused(limited, f"UPDATE {change}")
    with limited.connect() as c:
        granted = c.execute(text("SELECT privilege_type, table_name, column_name FROM information_schema.column_privileges "
                                 "WHERE grantee = current_user AND privilege_type <> 'SELECT'")).all()
    added = {"kls_device", "kls_shown", "kls_event"}
    assert {(kind, table) for kind, table, _ in granted if kind == "INSERT"} == {("INSERT", t) for t in added}
    assert {(table, column) for kind, table, column in granted if kind != "INSERT"} == {
        ("kls_child", "theme"), ("kls_child", "next_code"), ("kls_pairing_code", "used_at")}
    refused(limited, "CREATE TABLE mine (id int)")
    refused(limited, f"ALTER ROLE {CHILD} SUPERUSER")
    with limited.connect() as c:
        for table in readable:
            c.execute(text(f"SELECT * FROM {table} LIMIT 1"))
        assert c.scalar(text("SELECT rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls "
                             "FROM pg_roles WHERE rolname = current_user")) is False


def test_from_the_childs_network_nobody_else_gets_in():
    """Two files name the same addresses. The order of the rules is what counts."""
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    subnet = compose["networks"]["child_network"]["ipam"]["config"][0]["subnet"]
    rules = [line.split() for line in (ROOT / "docker/pg_hba.conf").read_text().splitlines() if line and line[0] != "#"]
    assert rules == [
        ["local", "all", "all", "trust"],                       # these three: inside the database's own container
        ["host", "all", "all", "127.0.0.1/32", "trust"],
        ["host", "all", "all", "::1/128", "trust"],
        ["host", "reelmaker", CHILD, subnet, "scram-sha-256"],
        ["host", "all", "all", subnet, "reject"],
        ["host", "all", "all", "all", "scram-sha-256"],
    ]
    database = compose["services"]["postgres"]
    assert "hba_file=/etc/postgresql/pg_hba.conf" in database["command"]
    assert "./docker/pg_hba.conf:/etc/postgresql/pg_hba.conf:ro" in database["volumes"]
    assert compose["services"]["child"]["networks"] == ["child_network"]
    assert f"//{CHILD}:{CHILD}@postgres:5432/reelmaker" in compose["services"]["child"]["environment"]["DATABASE_URL"]
