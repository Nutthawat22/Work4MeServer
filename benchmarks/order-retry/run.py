"""Run the pinned negative control and two fresh positive controls, without a daemon."""

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parent
NODE = "node:22-bookworm-slim"
POSTGRES = "postgres:16-alpine"


def command(*args, cwd=None, timeout=60, check=True):
    result = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError(f"{args[:2]} exited {result.returncode}\n{result.stdout}\n{result.stderr}")
    return result


def docker(*args, **kwargs):
    return command("docker", *args, **kwargs).stdout.strip()


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def ready(container, *probe):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if command("docker", "exec", container, *probe, timeout=5, check=False).returncode == 0:
            return
        time.sleep(0.3)
    raise RuntimeError(f"{container} unavailable\n{docker('logs', container, check=False)}")


def control(name, app, verifier, node, postgres):
    network = "order-" + uuid4().hex
    db, api = network + "-db", network + "-api"
    label = "work4me.benchmark=" + network
    common = ["--label", label, "--network", network, "--pull", "never"]
    database = "DATABASE_URL=postgres://app:fixture@db/orders"
    base = "BASE_URL=http://api:3000"
    probe = ["node", "-e", "fetch('http://localhost:3000/health').then(r=>process.exit(r.ok?0:1))"]

    def run(path, *args, **kwargs):
        return command("docker", "run", "--rm", *common, *node_options(path), *args, **kwargs)

    def verify(original=None):
        env = ["-e", "DATABASE_URL=postgres://reader:fixture@db/orders", "-e", base]
        if original:
            env += ["-e", "ORIGINAL=" + json.dumps(original)]
        result = run(verifier, *env, node, "node", "verify.mjs", check=False)
        if result.returncode and name != "baseline":
            raise RuntimeError(result.stdout + result.stderr)
        if not result.stdout:
            raise RuntimeError(result.stderr)
        report = json.loads(result.stdout)
        if name == "baseline":
            actual = report.get("actual", {})
            if (result.returncode != 1 or report.get("failed") != "AC-2"
                    or actual.get("status") != 201 or len(actual.get("rows", [])) != 2):
                raise RuntimeError(f"Expected a duplicate at AC-2, got {report}")
        return report

    docker("network", "create", "--internal", "--label", label, network)
    try:
        docker("run", "-d", *common, "--name", db, "--network-alias", "db",
               "--tmpfs", "/var/lib/postgresql/data", "-e", "POSTGRES_PASSWORD=fixture",
               "-e", "POSTGRES_DB=orders", postgres)
        sql = ["psql", "-XAt", "-U", "postgres", "-d", "orders", "-v", "ON_ERROR_STOP=1", "-c"]
        # The image starts a temporary Unix-socket-only server during initialization.
        ready(db, "env", "PGPASSWORD=fixture", *sql[:-1], "-h", "127.0.0.1", "-c", "SELECT 1")
        docker("exec", db, *sql, "CREATE ROLE app LOGIN PASSWORD 'fixture'; "
               "CREATE ROLE reader LOGIN PASSWORD 'fixture'; GRANT CREATE ON SCHEMA public TO app")
        for script in ("migrate", "seed"):
            run(app, "-e", database, node, "npm", "run", script)
        docker("exec", db, *sql, "GRANT SELECT ON orders TO reader")
        if docker("exec", db, *sql, "SELECT count(*) FROM orders") != "1":
            raise RuntimeError("Expected just one seed row")
        docker("run", "-d", *common, "--name", api, "--network-alias", "api",
               *node_options(app), "-e", database, node, "node", "server.js")
        ready(api, *probe)
        run(app, "-e", base, node, "npm", "run", "test:integration")
        report = verify()
        if name != "baseline":
            docker("restart", "-t", "2", api)
            ready(api, *probe)
            report["passed"].extend(verify(report["original"])["passed"])
            if report["passed"] != [f"AC-{number}" for number in range(1, 7)]:
                raise RuntimeError(f"Incomplete verification: {report}")
    finally:
        owned = docker("ps", "-aq", "--filter", "label=" + label).split()
        if owned:
            docker("rm", "-fv", *owned)
        docker("network", "rm", network)
        if docker("ps", "-aq", "--filter", "label=" + label) or docker("network", "ls", "-q", "--filter", "label=" + label):
            raise RuntimeError("Benchmark resources remain")
    print(json.dumps({"control": name, "cleanup": "passed", "unit": "passed", "integration": "passed", **report}), flush=True)


def node_options(path):
    return ["--user", f"{os.getuid()}:{os.getgid()}", "--read-only", "--tmpfs", "/tmp",
            "-e", "HOME=/tmp", "-v", f"{path}:/app:ro", "-w", "/app"]


def main():
    node, postgres = [docker("image", "inspect", "--format", "{{.Id}}", tag) for tag in (NODE, POSTGRES)]
    with tempfile.TemporaryDirectory(prefix="order-retry-") as tmp:
        root = Path(tmp)
        app = root / "app"
        shutil.copytree(ROOT / "app", app, ignore=shutil.ignore_patterns("node_modules", ".git"))
        command("git", "init", "-q", cwd=app)
        command("git", "add", "-f", ".", cwd=app)
        tree = command("git", "write-tree", cwd=app).stdout.strip()
        shutil.rmtree(app / ".git")
        print(json.dumps({"baselineTree": tree, "node": node, "postgres": postgres,
                          "verifier": digest(ROOT / "verify.mjs"), "reference": digest(ROOT / "reference.patch"),
                          "supervisor": digest(Path(__file__))}), flush=True)
        verifier = root / "verifier"
        verifier.mkdir()
        for manifest in ("package.json", "package-lock.json"):
            shutil.copyfile(app / manifest, verifier / manifest)
        docker("run", "--rm", "--pull", "never", "--user", f"{os.getuid()}:{os.getgid()}",
               "-e", "HOME=/tmp", "-v", f"{verifier}:/app", "-w", "/app", node, "npm", "ci",
               "--ignore-scripts", "--no-audit", "--no-fund", timeout=150)
        shutil.copyfile(ROOT / "verify.mjs", verifier / "verify.mjs")
        shutil.copytree(verifier / "node_modules", app / "node_modules", symlinks=True)
        for name in ("baseline", "reference-1", "reference-2"):
            if name == "reference-1":
                command("git", "apply", str(ROOT / "reference.patch"), cwd=app)
            docker("run", "--rm", "--network", "none", *node_options(app), node, "npm", "test")
            control(name, app, verifier, node, postgres)


if __name__ == "__main__":
    main()
