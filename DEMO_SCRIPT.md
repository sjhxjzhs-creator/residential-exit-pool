# Demo video script (~2 minutes)

Format: screen recording, English voiceover (or captions). Record at
1080p, terminal font large. Assets: `docs/local-run.log`,
`docs/sample-status.html`, Archil console, phone with FlClash (optional).

## 0:00–0:15 — Hook

**Screen:** status page (sample or live Archil URL), pool table visible.

> "Free VPN nodes are everywhere — but most exits are datacenter IPs that
> get flagged instantly, and the good residential ones die within days.
> This agent lives on Archil and maintains a pool of residential exits in
> Japan and Korea, all by itself."

## 0:15–0:40 — One harvest cycle

**Screen:** terminal, run `python3 agent.py` (or show deploy_archil.py
output). Highlight log lines as they appear: fetched → classification →
JP/KR pools → artifacts written. Use `docs/local-run.log` if live network
is slow.

> "Each cycle, it fetches the public VPN Gate list, filters to Japan and
> Korea, and classifies every candidate IP. Datacenter ranges are thrown
> out, clean residential IPs rank first. Then it probes the survivors in
> parallel with real TCP connects."

## 0:40–1:05 — Why Archil

**Screen:** Archil console — the `residential-exit-pool` disk, files:
`agent.py`, `data/history.json`, `out/mihomo.yaml`. Open history.json,
show runs accumulating and per-node first-seen/reachability.

> "The agent's brain is a disk. History, the IP cache, and every
> generated config persist on Archil, while each harvest runs as a single
> serverless tool call in a fresh microVM. No server to babysit — and it
> remembers which nodes actually stay alive, cycle after cycle."

## 1:05–1:30 — Publish & use

**Screen:** `python3 deploy_archil.py` → printed status URL → open it in
browser → status page with pool table and recent runs. Then phone:
import `<url>/mihomo.yaml` into FlClash, show Residential-JP/KR groups
with latencies, select a node, open an IP-check page showing a Japanese
residential ISP.

> "Deploying starts a small sandbox that serves the status page and the
> Mihomo config at a public URL — my phone subscribes to it directly.
> Sixteen nodes, auto-switching per country, refreshed every six hours
> from GitHub Actions."

## 1:30–1:50 — Safety + cost

**Screen:** README safety section / status page warning banner.

> "These are free shared exits, so the agent says so loudly: never for
> important accounts. And the whole thing costs cents — a harvest is one
> serverless call, the status sandbox pauses when idle."

## 1:50–2:00 — Close

**Screen:** GitHub repo page.

> "Residential Exit Pool Agent — an agent that does real work, on a disk
> that remembers. Code's on GitHub, link below."

## Recording checklist

- [ ] Fresh harvest run so timestamps look current
- [ ] Archil console logged in, disk + sandbox visible
- [ ] Status URL open in a clean browser tab
- [ ] Phone: FlClash with config imported, IP-check page ready
      (mask your own IP/subscription details in any screenshot)
- [ ] No API keys, card details, or personal email visible anywhere
- [ ] Export ≤ 2:00, upload to YouTube (unlisted is fine), link in X post
      with @archildata and #ArchilHolidayHack
