#!/usr/bin/env python3
"""Deploy the Residential Exit Pool Agent on Archil.

What this does, using only the official `archil` Python SDK
(https://docs.archil.com, https://pypi.org/project/archil/):

  1. Finds or creates a persistent Archil disk (the agent's home:
     code, data/history.json, IP cache, generated artifacts).
  2. Uploads agent.py to the disk with the object API (`put_object`).
  3. Runs one harvest cycle as a serverless tool call (`disk.exec`) -
     a fresh Firecracker microVM with the disk mounted at /mnt/archil.
     State written by the agent persists on the disk after the VM exits.
  4. Starts a small persistent sandbox that serves the generated
     status.html / pool.json / mihomo.yaml, and exposes its port
     publicly (`create_sandbox(..., ports=[...])` + `expose_port`).

Re-running is safe: the disk is reused by name, so history accumulates
across deploys. Each deploy creates a fresh status sandbox; delete old
ones from the Archil console (or pass --no-status).

Credentials come from the environment - never hard-code them:
    pip install archil
    export ARCHIL_API_KEY=...        # from console.archil.com
    export ARCHIL_REGION=aws-us-east-1
    python3 deploy_archil.py

Scheduling refreshes: Archil has no built-in cron, so trigger this
script (or just step 3) from GitHub Actions / any scheduler - see
.github/workflows/refresh.yml. Each refresh is one serverless tool
call ($0.05 per 1,000) plus a few seconds of sandbox time if you also
republish the status page.

SDK surface used (verified against docs.archil.com / PyPI README,
archil 0.27.x): archil.configure, archil.list_disks,
archil.create_disk(name=...).disk, disk.put_object(key, data),
disk.get_object(key), disk.exec(cmd) -> .stdout/.stderr/.exit_code,
archil.create_sandbox(name=..., base_image=..., ports=[...]),
sandbox.exec(cmd), sandbox.run(cmd).disconnect(),
sandbox.expose_port(port) -> hostname.
Not verified live against a real account yet - if a signature drifts,
check docs.archil.com/sdks and adjust; the agent itself has no Archil
dependency and runs anywhere Python 3.10+ runs.
"""
import argparse
import os
import sys
import time

DISK_NAME = "residential-exit-pool"
STATUS_PORT = 8080


def find_or_create_disk(archil, name):
    for disk in archil.list_disks():
        if getattr(disk, "name", None) == name:
            print("reusing disk %s (%s)" % (name, disk.id))
            return disk
    disk = archil.create_disk(name=name).disk
    print("created disk %s (%s)" % (name, disk.id))
    return disk


def upload_agent(disk, here):
    with open(os.path.join(here, "agent.py"), "rb") as fh:
        disk.put_object("agent.py", fh.read())
    print("uploaded agent.py to disk")


def run_harvest(disk, countries):
    # disk.exec runs with the disk mounted at /mnt/archil as cwd, so the
    # agent's data/ and out/ directories land on the persistent disk.
    cmd = ("python3 agent.py --countries %s --data-dir data --out-dir out"
           % countries)
    print("running harvest cycle via disk.exec: %s" % cmd)
    res = disk.exec(cmd)
    if res.stdout:
        print(res.stdout)
    if res.exit_code != 0:
        print(res.stderr, file=sys.stderr)
        raise SystemExit("harvest failed with exit code %s" % res.exit_code)
    return res


def publish_status(archil, disk):
    """Serve the disk's out/ artifacts from a persistent sandbox.

    The agent disk is mounted into the sandbox at /mnt/archil, so later
    harvest cycles update the served files in place - no republishing.
    (mounts=[{"disk_id": ..., "path": ...}] mirrors the REST API's
    create-sandbox payload; verify against your SDK version.)
    """
    sandbox = archil.create_sandbox(
        name="exit-pool-status-%d" % int(time.time()),
        base_image="python:3.12-slim",
        vcpu_count=1,
        mem_size_mib=512,
        ports=[STATUS_PORT],
        mounts=[{"disk_id": disk.id, "path": "/mnt/archil"}],
    )
    print("created status sandbox with agent disk mounted")
    sandbox.exec("cp /mnt/archil/out/status.html /mnt/archil/out/index.html")
    server = sandbox.run(
        "python3 -m http.server %d --bind 0.0.0.0 --directory /mnt/archil/out"
        % STATUS_PORT)
    server.disconnect()  # server keeps running; sandbox pauses when idle
    hostname = sandbox.expose_port(STATUS_PORT)
    url = hostname if hostname.startswith("http") else "https://" + hostname
    print("status page: %s" % url)
    print("mihomo config: %s/mihomo.yaml" % url.rstrip("/"))
    return url


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--countries", default="JP,KR")
    ap.add_argument("--disk-name", default=DISK_NAME)
    ap.add_argument("--no-status", action="store_true",
                    help="only harvest on the disk, skip the status sandbox")
    ap.add_argument("--status-only", action="store_true",
                    help="skip harvest, just republish the status page")
    args = ap.parse_args()

    if not os.environ.get("ARCHIL_API_KEY"):
        raise SystemExit("ARCHIL_API_KEY is not set (see module docstring)")
    try:
        import archil
    except ImportError:
        raise SystemExit("archil SDK not installed: pip install archil")
    archil.configure(api_key=os.environ["ARCHIL_API_KEY"],
                     region=os.environ.get("ARCHIL_REGION", "aws-us-east-1"))

    here = os.path.dirname(os.path.abspath(__file__))
    disk = find_or_create_disk(archil, args.disk_name)
    if not args.status_only:
        upload_agent(disk, here)
        run_harvest(disk, args.countries)
    if not args.no_status:
        publish_status(archil, disk)
    print("done. Disk %s holds agent.py, data/history.json, out/*" % disk.id)


if __name__ == "__main__":
    main()
