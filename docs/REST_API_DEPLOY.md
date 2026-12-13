# Deploying via the Archil REST API (no SDK)

`deploy_archil.py` uses the official Python SDK, which needs the raw API
key. If your key lives in a vault/helper that only exposes authenticated
REST calls, the same deployment works over the control-plane REST API.
Endpoints below were verified against docs.archil.com API reference
(2026-12-13). Base URL for `aws-us-east-1`:
`https://control.green.us-east-1.aws.prod.archil.com`
Auth: `Authorization: Bearer <ARCHIL_API_KEY>` (including the `key-` prefix).
Responses are wrapped: `{"success": true, "data": {...}}`.

Note the casing inconsistency in the API: disk exec uses camelCase
(`baseImage`), sandbox creation uses snake_case (`base_image`).

## 1. Create (or reuse) the disk

```
POST /api/disks
{"name": "residential-exit-pool"}
```

- Name: 1–100 chars, `^[a-zA-Z0-9_-]+$`. Omit `mounts` for
  Archil-managed storage.
- Idempotent: same name + same config returns the existing disk.
- Response `data` contains the disk object; take its `id`
  (`dsk-<16 hex>`). It also contains a one-time disk token in
  `authorizedUsers[].token` — do not log or commit it; we don't need it
  (exec and mounts use the API key).
- To list existing disks first: `GET /api/disks` (assumed RESTful
  counterpart of create; verify on first use).

## 2. Upload agent.py onto the disk

There is no plain REST "put file" endpoint (the object API is
S3-compatible on a separate endpoint). Use disk exec with chunked
base64 — each call is one serverless tool call:

```
POST /api/disks/{disk_id}/exec
{"command": "rm -f agent.py.b64", "baseImage": "python:3.13"}

POST /api/disks/{disk_id}/exec        (repeat per ~60 KB chunk)
{"command": "printf %s '<base64 chunk>' >> agent.py.b64",
 "baseImage": "python:3.13"}

POST /api/disks/{disk_id}/exec
{"command": "base64 -d agent.py.b64 > agent.py && rm agent.py.b64 && wc -c agent.py",
 "baseImage": "python:3.13"}
```

Exec details (verified): body fields `command` (required), `baseImage`,
`vcpuCount` (default 2), `memSizeMib` (default 4096), `network`
(omit = unrestricted egress on paid plans). Disk is mounted at
`/mnt/archil`, which is also the working directory. Response `data`:
`{exitCode, stdout, stderr, timing{totalMs, queueMs, executeMs}}`.
Commands stop after 5 minutes; stdout/stderr keep the trailing 128 KiB.

## 3. Run a harvest cycle

```
POST /api/disks/{disk_id}/exec
{"command": "python3 agent.py --countries JP,KR --data-dir data --out-dir out",
 "baseImage": "python:3.13"}
```

Check `data.exitCode == 0`; `data.stdout` is the JSON summary.
Artifacts land on the disk: `out/mihomo.yaml`, `out/pool.json`,
`out/status.html`, plus persistent `data/history.json`.
Repeating this call is the refresh operation (schedule externally).

To read an artifact back without the object API, exec
`cat out/pool.json` (mind the 128 KiB stdout cap; `mihomo.yaml` is
~90 KB, status.html ~4 KB).

## 4. Create the status sandbox (disk mounted)

```
POST /api/sandboxes?wait=true
{
  "name": "exit-pool-status",
  "base_image": "python:3.13",
  "vcpu_count": 1,
  "mem_size_mib": 512,
  "ports": [8080],
  "idle_ttl_seconds": 0,
  "mounts": [{"disk_id": "dsk-...", "path": "/mnt/archil"}]
}
```

- `name`: 1–63 chars, lowercase/digits/hyphens, unique per account.
- `ports` exposes TCP ports publicly at creation. `idle_ttl_seconds: 0`
  disables idle pause (default pauses after 30 min without a process
  connection; traffic to an exposed port wakes it). Sessions still
  pause at `max_ttl_seconds` (default/max 86400 = 24 h), preserving
  processes for resume.
- Response `data.sandbox_id` is the sandbox UUID; `data.status` is
  `pending` unless `wait=true` held until running.

## 5. Start the status server — the one non-REST step

Starting a long-running process inside a sandbox goes through Archil's
native process API (short-lived WebSocket per process), which the SDKs
wrap as `sandbox.run()` / `sandbox.exec()`. There is no documented
plain-REST endpoint for it. Options:

1. **SDK** (what `deploy_archil.py` does):
   `sandbox.run("python3 -m http.server 8080 --bind 0.0.0.0 --directory /mnt/archil/out")`,
   then `process.disconnect()` — the server keeps running.
2. **Supervised service**: inside the sandbox,
   `archil services create` runs a command as a supervised service that
   restarts on exit — but issuing that still needs one process-API exec.
3. Skip the sandbox entirely for the demo and serve `out/` from
   anywhere static; the agent + disk are the Archil-native part.

Whichever route: serve `/mnt/archil/out` (the mounted disk), copy
`status.html` to `index.html` first if you want it at `/`. Because the
disk is mounted, later harvest cycles update the served files in place
— no republishing step.

## 6. Expose the port (if not exposed at creation)

```
PUT /api/sandboxes/{sandbox_id}/ports/8080
(no body)
```

Creates or returns public access to that TCP port (verified endpoint).
Response `data` carries the endpoint/hostname — inspect the first
response for the exact field name. Exposed ports are public, no auth,
reached over HTTPS on the returned hostname. The Mihomo subscription
URL is then `https://<hostname>/mihomo.yaml`.

## Cost sketch

- Harvest cycle: 1 serverless tool call ($0.05 / 1,000) at default size.
- Status sandbox: 1 vCPU + 0.5 GiB ≈ $0.065/hour while running;
  pauses when idle if you keep the default idle TTL.
- Disk storage: $0.20/GiB-month active; this project uses kilobytes.
