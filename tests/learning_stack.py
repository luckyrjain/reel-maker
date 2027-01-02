"""Runs the learning module in its real containers and practises a restore. Not a pytest file.

  python tests/learning_stack.py

For an empty checkout on a test machine: it writes .env and data/, and removes the containers and the
database when it is done. It refuses to start where either already exists. Content is invented.
"""
import base64
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import time
import urllib.parse
import uuid
import zipfile
from pathlib import Path

HOST = "family.test"
PASSWORD = "stack-test-password-01"
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><circle r="4"/></svg>'
SOUND = b"ID3" + bytes(200)


def compose(*args, check=True, quiet=False):
    print("$ docker compose", *args, flush=True)
    r = subprocess.run(["docker", "compose", "--profile", "learning", *args], text=True, capture_output=True)
    if not quiet or r.returncode:
        print((r.stdout + r.stderr)[-3000:], flush=True)
    if check and r.returncode:
        sys.exit(f"docker compose {args[0]} failed")
    return r


def ok(condition, what):
    print("ok  " if condition else "FAIL", what, flush=True)
    if not condition:
        sys.exit(1)


class Site:
    """A small browser: keeps cookies, does not follow redirects."""

    def __init__(self, connect, headers):
        self.connect, self.headers, self.cookie = connect, headers, None

    def __call__(self, method, path, data=None, *, body=None, kind="application/x-www-form-urlencoded", host=None):
        headers = dict(self.headers)
        if self.cookie:
            headers["Cookie"] = self.cookie
        if host:
            headers["Host"] = host
        if data is not None or body is not None:
            headers["Content-Type"] = kind
            body = body if body is not None else urllib.parse.urlencode(data, doseq=True).encode()
        c = self.connect()
        c.request(method, path, body, headers)
        r = c.getresponse()
        content = r.read()
        if r.getheader("Set-Cookie"):
            self.cookie = r.getheader("Set-Cookie").partition(";")[0]
        c.close()
        return r.status, content.decode("utf-8", "replace"), r


def wait(site, path, status):
    for _ in range(60):
        try:
            last = site("GET", path)[0]
            if last == status:
                return
        except (OSError, http.client.HTTPException) as e:
            last = repr(e)
        time.sleep(1)
    subprocess.run("docker ps; sudo -n ss -ltnp", shell=True)
    sys.exit(f"{path} did not answer {status}, last: {last}")


parent = Site(lambda: http.client.HTTPConnection("127.0.0.1", 8000, timeout=30),
              {"Authorization": "Basic " + base64.b64encode(f"parent:{PASSWORD}".encode()).decode()})


def tablet():
    """Trusts only the proxy's own certificate, as a tablet does, and checks the name on it."""
    compose("cp", "proxy:/data/caddy/pki/authorities/local/root.crt", "data/root.crt", quiet=True)
    trust = ssl.create_default_context(cafile="data/root.crt")

    class Connection(http.client.HTTPSConnection):
        def connect(self):
            http.client.HTTPConnection.connect(self)
            self.sock = trust.wrap_socket(self.sock, server_hostname=HOST)

    return Site(lambda: Connection("127.0.0.1", 443, timeout=30), {"Host": HOST})


def bundle():
    media = [{"kind": "audio", "sha256": hashlib.sha256(SOUND).hexdigest(), "alt": "Read aloud", "rights": "Test"},
             {"kind": "image", "sha256": hashlib.sha256(SVG).hexdigest(), "alt": "A shape", "rights": "Test"}]
    scene = {"text": "Text.", "narration": "Text.", "media": media}
    contents = [
        {"type": "LESSON", "schema_version": 1, "skill": "L02", "theme": "neutral", "scenes": [
            scene | {"scene_id": "s1", "kind": "teach"},
            scene | {"scene_id": "s2", "kind": "worked_example", "family": "L02-F90"}]},
        {"type": "CHECK", "schema_version": 1, "skill": "L02", "role": "ACQUIRE", "family": "L02-F01",
         "prompt": "Pick the test word.", "narration": "Pick the test word.", "media": media,
         "options": [{"option_id": f"o{i}", "text": f"word {i}", "media": []} for i in (1, 2, 3)],
         "correct_option_id": "o2", "hint": "A hint.", "explanation": "An explanation."}]
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for i, c in enumerate(contents):
            z.writestr(f"packages/{i}.json", json.dumps(c))
        z.writestr("media/a.mp3", SOUND)
        z.writestr("media/b.svg", SVG)
    return out.getvalue()


def upload(data):
    edge = uuid.uuid4().hex
    body = (f'--{edge}\r\nContent-Disposition: form-data; name="bundle"; filename="b.zip"\r\n'
            "Content-Type: application/zip\r\n\r\n").encode() + data + f"\r\n--{edge}--\r\n".encode()
    return parent("POST", "/api/learning/packages", body=body, kind=f"multipart/form-data; boundary={edge}")


def port_is_taken():
    """GitHub's machines sometimes run a program of their own ("outbound-proxy") on 127.0.0.2:443. Docker then
    cannot open port 443 for every address, and a second `up` starts the proxy with the port silently closed."""
    return bool(subprocess.run(["ss", "-ltnH", "( sport = :443 )"], capture_output=True, text=True, check=True).stdout.strip())


def new_system():
    compose("run", "--rm", "api", "alembic", "upgrade", "head", quiet=True)


def start():
    compose("up", "-d", quiet=True)
    wait(parent, "/api/learning/packages", 200)
    t = tablet()
    wait(t, "/home", 401)
    return t


def connect(t):
    page = parent("POST", "/api/learning/children/1/pairing-code")[1]
    code = re.search(r"[A-Z2-9]{4}-[A-Z2-9]{4}", page)[0]
    ok(t("POST", "/pair", {"code": code})[0] == 303 and t("GET", "/home")[0] == 200, "the tablet connects over HTTPS")


def main():
    if Path(".env").exists() or Path("data").exists():
        sys.exit("This needs an empty checkout: .env or data/ already exists.")
    example = Path(".env.example").read_text()
    env = re.sub(r"(?m)^#?\s*(APP_PASSWORD|LEARNING_CHILD_HOST)=.*\n", "", example)
    Path(".env").write_text(f"{env}\nAPP_PASSWORD={PASSWORD}\nLEARNING_CHILD_HOST={HOST}\n")
    Path("data").mkdir()
    os.chmod("data", 0o777)  # the containers run as another user; Docker Desktop hides this
    try:
        compose("build", quiet=True)
        new_system()
        Path("data/learning").mkdir(exist_ok=True)
        os.chmod("data/learning", 0o777)
        expected = {"443"}
        if port_is_taken():
            print("Port 443 is taken on this machine: using it on 127.0.0.1 only", flush=True)
            Path("../only-here.yml").write_text('services:\n  proxy:\n    ports: !override ["127.0.0.1:443:443"]\n')
            os.environ["COMPOSE_FILE"] = f"docker-compose.yml{os.pathsep}../only-here.yml"
            expected = set()  # tests/test_learning_ready.py checks the ports written in docker-compose.yml
        t = start()

        ok("Imported 2" in upload(bundle())[1], "a bundle is imported")
        page = parent("GET", "/api/learning/packages")[1]
        codes = sorted(set(re.findall(r'name="codes" value="(\w{64})"', page)))
        for code in codes:
            parent("GET", f"/api/learning/packages/{code}")
            ok(parent("POST", f"/api/learning/packages/{code}/approvals", {"name": "A. Parent"})[0] == 303, "the parent approves")
        parent("POST", "/api/learning/educator-approvals", {
            "codes": codes, "name": "A. Teacher", "qualification": "B.Ed.",
            "approved_on": re.search(r'max="([\d-]+)"', page)[1], "reply": " ".join(codes)})
        ok("Released 2" in parent("POST", "/api/learning/releases")[1], "both items are released")
        ok(parent("POST", "/api/learning/children", {"alias": "Testy", "confirmed": "true"})[0] == 303, "a child is added")
        connect(t)

        home = t("GET", "/home")[1]
        lesson = re.search(r"/activities/(\w+)/open", home)[1]
        t("POST", f"/activities/{lesson}/open")
        page = t("GET", f"/activities/{lesson}")[1]
        sound = re.search(r'<audio[^>]*src="(/media/\w{64})"', page)[1]
        status, _, r = t("GET", sound)
        ok(status == 200 and r.getheader("Content-Type").startswith("audio/"), "the child app serves the recording")
        t.headers["Range"] = "bytes=0-1"
        status, _, r = t("GET", sound)
        del t.headers["Range"]
        ok(status == 206 and r.getheader("Content-Range") == f"bytes 0-1/{len(SOUND)}", "part of a file gets through the proxy, as iPads need for video")
        t("POST", f"/activities/{lesson}/finish")
        question = re.search(r"/activities/(\w+)/open", t("GET", "/home")[1])[1]
        t("POST", f"/activities/{question}/open")
        ok(t("POST", f"/activities/{question}/answer", {"choice": 1, "key": "k" * 22})[0] == 303, "an answer is stored")

        # The proxy answers an unknown name itself, with an empty page (NET-3 for the app: test_child_app.py).
        ok(t("GET", "/home", host="evil.example")[1] == "", "another name gets nothing")
        ok(t("GET", "/api/learning/packages")[0] == 404, "the parent's screens are not on the tablet's address")
        way_out = "import socket; socket.create_connection(('1.1.1.1', 443), 5)"
        ok(compose("exec", "-T", "api", "python", "-c", way_out, check=False).returncode == 0, "the test machine is online")
        ok(compose("exec", "-T", "child", "python", "-c", way_out, check=False).returncode != 0, "the child app cannot reach the internet")
        ok(compose("exec", "-T", "child", "sh", "-c", 'test -z "$APP_PASSWORD$NVIDIA_API_KEY"', check=False).returncode == 0,
           "the child app holds no password or key")
        log_in = ("import psycopg2; c = psycopg2.connect('postgresql://{0}:{0}@postgres/reelmaker').cursor(); "
                  "c.execute('SELECT count(*) FROM {1}')")
        for user, table, allowed in (("kls_child_app", "kls_event", True), ("kls_child_app", "credentials", False),
                                     ("reelmaker", "kls_event", False)):
            r = compose("exec", "-T", "child", "python", "-c", log_in.format(user, table), check=False, quiet=True)
            ok((r.returncode == 0) == allowed, f"from the child app's container, {user} {'can' if allowed else 'cannot'} read {table}")
            ok(allowed or "permission denied" in r.stderr or "rejects connection" in r.stderr, "and for the right reason")
        ports = subprocess.run(["docker", "ps", "--format", "{{.Ports}}"], capture_output=True, text=True, check=True).stdout
        ok(set(re.findall(r"(?:0\.0\.0\.0|\[::\]):(\d+)->", ports)) == expected, f"open to the network: {expected or 'nothing'}")

        compose("exec", "-T", "api", "python", "-c",
                "from worker.tasks.learning_backup import back_up_learning as b; b.delay()")
        for _ in range(60):
            made = compose("exec", "-T", "api", "sh", "-c", "ls data/learning-backups", check=False, quiet=True).stdout.split()
            if made:
                break
            time.sleep(1)
        ok(len(made) == 1, "the worker makes the daily backup")
        key = parent("POST", "/api/learning/children/1/backup-key")
        name = re.search(r'filename="([^"]+)"', key[2].getheader("Content-Disposition"))[1]
        history = parent("GET", "/api/learning/children/1/progress")[1]
        ok("Pick the test word." in history, "the parent sees the answer")

        # Another computer: only the backup folder and the spare key come across.
        began = time.time()
        compose("exec", "-T", "-u", "0", "api", "sh", "-c", "cp -r data/learning-backups /tmp/b && chmod -R a+rX /tmp/b", quiet=True)
        compose("cp", "api:/tmp/b", "../carried", quiet=True)
        compose("exec", "-T", "-u", "0", "api", "sh", "-c", "rm -rf data/* data/.[!.]*", check=False, quiet=True)
        compose("down", "-v", quiet=True)
        ok(not list(Path("data").iterdir()), "the old computer is gone")
        shutil.copytree("../carried", "data/learning-backups")
        Path("data/learning-keys").mkdir()
        Path("data/learning-keys", name).write_text(key[1])
        for folder in ("data/learning-backups", "data/learning-keys", "data/learning"):
            Path(folder).mkdir(exist_ok=True)
            os.chmod(folder, 0o777)
        new_system()
        restored = compose("run", "--rm", "api", "python", "-m", "engine.learning.backup", "restore", f"data/learning-backups/{made[0]}")
        ok("Children restored: 1" in restored.stdout, "the backup is restored")
        old, t = t, start()
        t.cookie = old.cookie
        ok(t("GET", "/home")[0] == 401, "the old tablet is disconnected")
        ok("Released 2" in parent("POST", "/api/learning/releases")[1], "the items are released again")
        parent("POST", "/api/learning/children/1/status", {"status": "active"})
        connect(t)
        again = parent("GET", "/api/learning/children/1/progress")[1]
        ok("Pick the test word." in again, "the child's history came back")
        print(f"Restored in {time.time() - began:.0f} seconds")
    finally:
        if sys.exc_info()[0] is None:  # after a failure the containers stay, for their logs
            compose("down", "-v", check=False, quiet=True)


if __name__ == "__main__":
    main()
