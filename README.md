# Residential Exit Pool Agent

An autonomous agent that lives on [Archil](https://archil.com) and maintains a
pool of **residential** VPN exit nodes in Japan and Korea — harvesting the
public [VPN Gate](https://www.vpngate.net/) list, filtering out datacenter
IPs, probing nodes in parallel, remembering every node it has ever seen, and
publishing a ready-to-import [Mihomo](https://github.com/MetaCubeX/mihomo)
(Clash) configuration plus a live status page.

Built for the **Archil Holiday Hackathon** (Dec 2026).

**Demo video:** https://youtube.com/shorts/JHT02PlR7O8
**Entry post:** https://x.com/sinkcoax/status/2132002822334144852

## Why

Free public VPN nodes are mostly useless for anything that checks IP
reputation: datacenter ranges get flagged instantly, nodes die within days,
and hand-maintaining a config is a chore. The interesting exits are the
residential ones — a home connection in Osaka or Busan — but finding them
means continuously sifting hundreds of volunteer nodes, classifying their
IPs, testing which are alive, and tracking which ones *stay* alive.

That is exactly the shape of work Archil is built for: an agent whose
**state lives on a durable disk**, whose **compute is ephemeral** (one
serverless tool call per harvest cycle), and which can **fork a sandbox** to
publish its results — no server to babysit, and it costs cents.

## How it works

```
                ┌─────────────────────────────────────────────┐
                │            Archil disk (persistent)          │
                │  agent.py   data/history.json   data/ip_cache│
                │  out/pool.json  out/mihomo.yaml  out/status  │
                └────────▲───────────────────────┬─────────────┘
                         │ writes state          │ reads artifacts
        ┌────────────────┴───────────────┐  ┌────▼──────────────────┐
        │ disk.exec() harvest cycle      │  │ persistent sandbox    │
        │ (fresh Firecracker microVM,    │  │ python -m http.server │
        │  disk mounted at /mnt/archil)  │  │ exposed port -> URL   │
        └────────────────┬───────────────┘  └───────────────────────┘
                         │
   1. fetch VPN Gate list (official API, public mirror fallback)
   2. filter JP/KR, TCP only, dedupe by IP, pre-rank by Score
   3. classify IPs via ip-api (proxy / hosting flags, cached on disk)
      - hosting=true  -> datacenter, excluded (marked spare only)
      - proxy=true    -> demoted, not excluded (nearly all exits flag)
      - neither       -> clean residential, ranked first
   4. parallel TCP probes -> real latency per node
   5. rank, keep top 8/country, append run to history.json
      (node longevity & reachability accumulate across cycles)
   6. emit pool.json + mihomo.yaml + status.html
```

Key details:

- **Pure Python standard library.** Nothing to install in the sandbox;
  a harvest cycle is one `disk.exec()` serverless tool call
  ($0.05 per 1,000 calls on Archil).
- **State survives compute.** `history.json` (every run, every node's
  first/last seen and reachability) and the IP-classification cache live
  on the Archil disk, so each ephemeral microVM picks up where the last
  one left off. Over days, the pool favors nodes with a track record.
- **Never publishes an empty pool.** If a harvest yields zero usable
  nodes, the agent exits non-zero and leaves the previous config intact.
  All writes are atomic (tmp file + rename).
- **Hostile-input hygiene.** Node-supplied strings are whitelist-checked
  before they enter YAML; a crafted hostname cannot inject config.
- **Mihomo specifics handled:** OpenVPN proxy type (needs Mihomo
  ≥ 1.19.34), per-node declared cipher only in `data-ciphers` (listing
  GCM ahead of a CBC node's cipher handshakes but blackholes traffic),
  url-test groups per country, fallback group JP → KR → REJECT.

## Run it locally

```bash
python3 agent.py                      # harvest JP+KR, write out/*
python3 agent.py --serve 8080         # ...and serve the status page
python3 agent.py --loop-minutes 360   # repeat every 6 hours
python3 agent.py --csv snapshot.csv   # offline, from a saved VPN Gate CSV
```

Outputs in `out/`: `mihomo.yaml` (import into FlClash / Clash Meta),
`pool.json`, `status.html`. State in `data/`: `history.json`,
`ip_cache.json`.

## Deploy on Archil

```bash
pip install archil
export ARCHIL_API_KEY=...             # from console.archil.com
export ARCHIL_REGION=aws-us-east-1
python3 deploy_archil.py
```

`deploy_archil.py` finds or creates the `residential-exit-pool` disk,
uploads `agent.py` via the object API, runs a harvest cycle with
`disk.exec()`, then starts a 1-vCPU sandbox serving the status page and
prints its public URL (the Mihomo config is at `<url>/mihomo.yaml`, so a
phone client can subscribe to it directly).

Archil has no built-in cron, so refreshes are triggered externally —
`.github/workflows/refresh.yml` runs the deploy every 6 hours from GitHub
Actions (needs `ARCHIL_API_KEY` / `ARCHIL_REGION` repo secrets). Each
refresh reuses the same disk, so history keeps accumulating; each deploy
creates a fresh status sandbox, so prune old ones in the console
(or pass `--no-status` for harvest-only refreshes).

> SDK note: `deploy_archil.py` uses only documented `archil` Python SDK
> surface (`list_disks`, `create_disk`, `put_object`, `get_object`,
> `disk.exec`, `create_sandbox`, `sandbox.exec/run`, `expose_port`),
> verified against docs.archil.com and the PyPI README. It has not yet
> been run against a live account at the time of writing — see
> `docs/local-run.log` for the local verification run.

## Local verification

Two harvest cycles against a VPN Gate snapshot (2026-12-13) produced a
16-node pool (JP 8 + KR 8; 4 clean-residential, 12 proxy-flagged,
0 datacenter), a valid Mihomo YAML (16 proxies, 4 groups), and a history
file tracking 18 distinct nodes across runs. Full log:
[`docs/local-run.log`](docs/local-run.log); sample artifacts:
[`docs/sample-pool.json`](docs/sample-pool.json),
[`docs/sample-status.html`](docs/sample-status.html).

Caveat: the local run's TCP latencies (0–2 ms) are an artifact of the
development machine's egress proxy answering connects instantly — they
prove reachability of the probe path, not node latency. On Archil, the
sandbox has real egress, so probe numbers are meaningful.

## Safety & terms

- VPN Gate is a free academic project run by volunteers. Respect its
  [terms of use](https://www.vpngate.net/en/about_terms.aspx); this agent
  only reads the public list at a modest refresh cadence and probes
  listed servers with single TCP connects.
- These are **free, shared exits**: never use them for important
  accounts, passwords, or payments. Pin one node for a whole session
  rather than letting auto-switch change your exit IP mid-login.
- Direct OpenVPN handshakes are blocked on some networks; the generated
  config also works behind a front proxy (`dialer-proxy`) if needed.

## Credits

Node-pool approach inspired by
[erick-hj010/vpngate-auto-sub](https://github.com/erick-hj010/vpngate-auto-sub)
(MIT). IP classification by [ip-api.com](https://ip-api.com). Node data by
[VPN Gate](https://www.vpngate.net/) (University of Tsukuba).

## License

MIT — see [LICENSE](LICENSE).
