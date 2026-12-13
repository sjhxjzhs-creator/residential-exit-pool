#!/usr/bin/env python3
"""Residential Exit Pool Agent.

An autonomous agent that maintains a pool of *residential* VPN Gate exit
nodes (Japan / Korea by default) and publishes a ready-to-import Mihomo
(Clash) configuration plus a status page.

Pipeline (one "harvest cycle"):
  1. Fetch the public VPN Gate node list (official API, public mirror as
     fallback, or a local CSV snapshot).
  2. Filter to the target countries, TCP transport only by default,
     de-duplicated by IP, pre-ranked by VPN Gate Score.
  3. Classify candidate IPs with ip-api.com (proxy / hosting flags).
     hosting=true means a datacenter range -> excluded from the main pool
     (only used as a marked spare if the pool would otherwise be too
     small). proxy=true merely demotes: almost every public VPN exit is
     flagged proxy, so excluding it would empty the pool.
  4. Probe candidates in parallel with real TCP connects and record
     latency.
  5. Rank (clean first, then reachable, then latency, then Score), keep
     the top N per country, append the run to a persistent history file
     so node longevity/uptime accumulates across cycles.
  6. Emit pool.json, mihomo.yaml and a static status.html.

Designed to run on Archil: the working directory lives on an Archil disk,
so data/history.json, the IP-check cache and every generated artifact
survive between serverless `disk.exec()` calls and sandbox sessions.
Pure Python standard library - no dependencies to install in the sandbox.

Safety: VPN Gate nodes are free, shared, volunteer-run exits. Never use
them for important accounts, passwords or payments. See README.md.
"""
import argparse
import base64
import csv
import hashlib
import html
import io
import json
import os
import re
import socket
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

PRIMARY_URL = "https://www.vpngate.net/api/iphone/"
# Public read-only mirror of the same list, used only if the official
# endpoint is unreachable from the agent's egress.
MIRROR_URL = ("https://cdn.jsdelivr.net/gh/GeorgeXie2333/"
              "vpngate-list-mirror@latest/data/vpngate.csv")
IP_API_BATCH = "http://ip-api.com/batch?fields=query,status,proxy,hosting"
USER_AGENT = "residential-exit-pool-agent/1.0 (+https://www.vpngate.net/)"


def log(msg):
    print("[agent] %s" % msg, file=sys.stderr, flush=True)


def atomic_write(path, text):
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


# ---------------------------------------------------------------- fetch

def fetch_csv(csv_path=None, timeout=30):
    """Return (raw_text, source_label). Raises RuntimeError if all fail."""
    if csv_path:
        with open(csv_path, "rb") as fh:
            return (fh.read().decode("utf-8", errors="replace"),
                    "local:%s" % os.path.basename(csv_path))
    errors = []
    for url in (PRIMARY_URL, MIRROR_URL):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                text = resp.read().decode("utf-8", errors="replace")
            if "OpenVPN_ConfigData_Base64" in text:
                return text, url
            errors.append("%s: unexpected payload" % url)
        except Exception as exc:  # noqa: BLE001 - report and try next source
            errors.append("%s: %s" % (url, exc))
    raise RuntimeError("could not fetch VPN Gate list: " + "; ".join(errors))


def parse_rows(raw, country):
    lines = [ln for ln in raw.splitlines() if ln and not ln.startswith("*")]
    lines = [ln[1:] if ln.startswith("#") else ln for ln in lines]
    reader = csv.DictReader(io.StringIO("\n".join(lines)))
    rows = []
    for r in reader:
        if r.get("CountryShort") != country:
            continue
        try:
            score = int(r["Score"]); speed = int(r["Speed"])
            sessions = int(r["NumVpnSessions"])
        except (KeyError, TypeError, ValueError):
            continue
        rows.append({"score": score, "speed_bps": speed,
                     "sessions": sessions, "row": r})
    rows.sort(key=lambda x: -x["score"])
    seen, deduped = set(), []
    for item in rows:  # same box listed several times -> keep best Score
        ip = item["row"].get("IP")
        if ip in seen:
            continue
        seen.add(ip)
        deduped.append(item)
    return deduped


def parse_ovpn(b64):
    cfg = base64.b64decode(b64).decode("utf-8", errors="replace")

    def block(tag):
        m = re.search(r"<%s>\s*(.*?)\s*</%s>" % (tag, tag), cfg, re.S)
        return m.group(1).strip() if m else None

    remote = re.search(r"^remote\s+(\S+)\s+(\d+)", cfg, re.M)
    proto = re.search(r"^proto\s+(\w+)", cfg, re.M)
    cipher = re.search(r"^cipher\s+(\S+)", cfg, re.M)
    auth = re.search(r"^auth\s+(\S+)", cfg, re.M)
    return {
        "server": remote.group(1) if remote else None,
        "port": int(remote.group(2)) if remote else 1194,
        "proto": (proto.group(1).lower() if proto else "tcp"),
        "cipher": cipher.group(1) if cipher else "AES-128-CBC",
        "auth": auth.group(1).upper() if auth else "SHA1",
        "ca": block("ca"), "cert": block("cert"), "key": block("key"),
    }


_TOKEN_RE = re.compile(r"^[A-Za-z0-9._:-]+$")


def safe_token(value):
    """Node-supplied scalars go into YAML unquoted; reject anything odd
    instead of sanitizing it into a different value (YAML injection)."""
    return bool(value) and bool(_TOKEN_RE.match(str(value)))


def clean_name_part(s, limit=20):
    s = re.sub(r"[^A-Za-z0-9._-]", "-", str(s or ""))
    s = re.sub(r"-{2,}", "-", s).strip("-._")[:limit].strip("-._")
    return s or "node"


def node_name(country, row):
    host = str(row.get("HostName", "")).replace("public-vpn", "pubvpn")
    suffix = hashlib.sha1(
        ("%s|%s" % (row.get("IP", ""), host)).encode()).hexdigest()[:4]
    return "%s-%s-%s" % (country, clean_name_part(host), suffix)


# ------------------------------------------------------- IP classification

def classify_ips(ips, cache_path, ttl=6 * 3600, budget=25.0):
    """ip-api proxy/hosting verdicts, cached on disk between cycles.

    Returns {ip: {"proxy": bool, "hosting": bool} or None}. Any failure
    degrades to None (unknown) for the affected IPs; ranking still works.
    Note: ip-api's free tier is plain HTTP. Verdicts only affect ranking,
    never admission to execute anything, so a spoofed answer can at worst
    mis-rank nodes for one cycle.
    """
    verdicts = {ip: None for ip in dict.fromkeys(ips)}
    cache = {}
    try:
        with open(cache_path, encoding="utf-8") as fh:
            cache = json.load(fh)
    except Exception:
        cache = {}
    now = time.time()
    todo = []
    for ip in verdicts:
        ent = cache.get(ip)
        if ent and now - ent.get("ts", 0) < ttl:
            verdicts[ip] = ent["v"]
        else:
            todo.append(ip)
    if todo:
        started = time.monotonic()
        try:
            for i in range(0, len(todo), 100):  # ip-api /batch hard limit
                chunk = todo[i:i + 100]
                body = json.dumps([{"query": ip} for ip in chunk]).encode()
                req = urllib.request.Request(
                    IP_API_BATCH, data=body,
                    headers={"Content-Type": "application/json",
                             "User-Agent": USER_AGENT})
                timeout = max(1.0, min(15.0, budget - (time.monotonic() - started)))
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                for item in data if isinstance(data, list) else []:
                    if isinstance(item, dict) and item.get("status") == "success":
                        v = {"proxy": bool(item.get("proxy")),
                             "hosting": bool(item.get("hosting"))}
                        if item.get("query") in verdicts:
                            verdicts[item["query"]] = v
                            cache[item["query"]] = {"ts": now, "v": v}
            cache = {ip: e for ip, e in cache.items() if now - e.get("ts", 0) < ttl}
            atomic_write(cache_path, json.dumps(cache))
        except Exception as exc:  # noqa: BLE001
            log("IP classification degraded (%s); unknown IPs rank mid-tier" % exc)
    return verdicts


def tier_of(verdict):
    """0 clean residential, 1 proxy-flagged, 2 unknown, 3 datacenter."""
    if verdict is None:
        return 2
    if verdict["hosting"]:
        return 3
    return 1 if verdict["proxy"] else 0


# ----------------------------------------------------------------- probe

def tcp_probe(server, port, timeout=4.0):
    started = time.monotonic()
    try:
        with socket.create_connection((server, port), timeout=timeout):
            return round((time.monotonic() - started) * 1000)
    except OSError:
        return None


def probe_all(nodes, workers=16, timeout=4.0):
    def job(node):
        node["latency_ms"] = tcp_probe(node["ovpn"]["server"],
                                       node["ovpn"]["port"], timeout)
        return node
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(job, nodes))


# ------------------------------------------------------------- pool build

def build_country_pool(raw, country, top_n, min_main, tcp_only,
                       verdicts, probe, probe_timeout):
    rows = parse_rows(raw, country)
    # Prefer the well-known public-vpn segment but backfill from the rest
    # so the candidate net is always top_n + 6 wide.
    pub = [x for x in rows if x["row"]["HostName"].startswith("public-vpn")]
    oth = [x for x in rows if not x["row"]["HostName"].startswith("public-vpn")]
    cand_n = top_n + 6
    picked = pub[:min(6, cand_n)]
    candidates = picked + oth[:cand_n - len(picked)]

    nodes = []
    for item in candidates:
        row = item["row"]
        try:
            ovpn = parse_ovpn(row["OpenVPN_ConfigData_Base64"])
        except Exception:
            continue
        if tcp_only and ovpn["proto"] == "udp":
            continue
        if not ovpn["server"] or not ovpn["ca"]:
            continue
        if not all(safe_token(ovpn[k]) for k in ("server", "cipher", "auth")):
            continue
        verdict = verdicts.get(row["IP"])
        nodes.append({
            "name": node_name(country, row),
            "country": country,
            "host": row["HostName"],
            "ip": row["IP"],
            "score": item["score"],
            "speed_mbps": round(item["speed_bps"] / 1e6),
            "sessions": item["sessions"],
            "verdict": verdict,
            "tier": tier_of(verdict),
            "ovpn": ovpn,
            "latency_ms": None,
        })

    if probe and nodes:
        nodes = probe_all(nodes, timeout=probe_timeout)

    def rank_key(n):
        # clean first; reachable before unreachable; then latency; then Score
        return (n["tier"], 0 if n["latency_ms"] is not None else 1,
                n["latency_ms"] if n["latency_ms"] is not None else 10 ** 9,
                -n["score"])

    ordered = sorted(nodes, key=rank_key)
    main = [n for n in ordered if n["tier"] < 3][:top_n]
    spares = []
    if len(main) < min_main:  # datacenter spares only to reach the floor
        spares = [n for n in ordered if n["tier"] == 3][:min_main - len(main)]
    pool = main + spares
    for i, n in enumerate(pool, 1):
        n["spare"] = n in spares
        n["name"] = "%s-%02d-%s%s" % (
            country, i, n["name"][len(country) + 1:],
            "-spare-datacenter" if n["spare"] else "")
    return pool, len(candidates)


# ---------------------------------------------------------------- outputs

def _indent(text, spaces):
    pad = " " * spaces
    return "\n".join(pad + ln for ln in text.splitlines())


def proxy_block(node):
    o = node["ovpn"]
    lines = [
        '  - name: "%s"' % node["name"],
        "    type: openvpn",
        "    server: %s" % o["server"],
        "    port: %d" % o["port"],
        "    proto: %s" % o["proto"],
        "    udp: %s" % ("true" if o["proto"] == "udp" else "false"),
        '    username: "vpn"',
        '    password: "vpn"',
        "    cipher: %s" % o["cipher"],
        # Only the node's own declared cipher: Mihomo >= 1.19.34 uses the
        # first data-ciphers entry; listing GCM ahead of a CBC node's
        # cipher handshakes but blackholes data traffic.
        "    data-ciphers: [%s]" % o["cipher"],
        "    data-ciphers-fallback: %s" % o["cipher"],
        "    auth: %s" % o["auth"],
        '    comp-lzo: "no"',
        "    ca: |",
        _indent(o["ca"], 6),
    ]
    if o["cert"]:
        lines += ["    cert: |", _indent(o["cert"], 6)]
    if o["key"]:
        lines += ["    key: |", _indent(o["key"], 6)]
    return "\n".join(lines)


def render_mihomo(pools, generated_at):
    """pools: {country: [node, ...]} -> Mihomo YAML text."""
    blocks, groups, auto_groups = [], [], []
    for country, nodes in pools.items():
        if not nodes:
            continue
        blocks += [proxy_block(n) for n in nodes]
        gname = "Residential-%s" % country
        auto_groups.append(gname)
        members = "\n".join('      - "%s"' % n["name"] for n in nodes)
        groups.append(
            '  - name: "%s"\n'
            "    type: url-test\n"
            '    url: "https://1.1.1.1/cdn-cgi/trace"\n'
            "    expected-status: 200\n"
            "    interval: 180\n"
            "    tolerance: 80\n"
            "    lazy: false\n"
            "    proxies:\n%s" % (gname, members))
    if len(auto_groups) > 1:
        members = "\n".join('      - "%s"' % g for g in auto_groups)
        groups.append(
            '  - name: "Residential-Auto"\n'
            "    type: fallback\n"
            '    url: "https://1.1.1.1/cdn-cgi/trace"\n'
            "    expected-status: 200\n"
            "    interval: 180\n"
            "    lazy: false\n"
            "    proxies:\n%s\n      - REJECT" % members)
        select_first = "Residential-Auto"
    else:
        select_first = auto_groups[0]
    all_names = [n["name"] for nodes in pools.values() for n in nodes]
    select_members = [select_first] + [g for g in auto_groups if g != select_first]
    groups.append(
        '  - name: "Select"\n'
        "    type: select\n"
        "    proxies:\n%s\n%s" % (
            "\n".join('      - "%s"' % g for g in select_members),
            "\n".join('      - "%s"' % n for n in all_names)))
    return (
        "# Generated by Residential Exit Pool Agent at %s\n"
        "# Free shared volunteer exits - never use for important accounts.\n"
        "# Requires a Mihomo >= 1.19.34 core (OpenVPN proxy type).\n"
        "mixed-port: 7890\n"
        "allow-lan: false\n"
        "mode: rule\n"
        "log-level: info\n"
        "ipv6: false\n"
        "dns:\n"
        "  enable: true\n"
        "  listen: 127.0.0.1:1053\n"
        "  ipv6: false\n"
        "  enhanced-mode: redir-host\n"
        "  nameserver:\n"
        "    - https://8.8.8.8/dns-query#%s\n"
        "    - https://1.1.1.1/dns-query#%s\n"
        "  proxy-server-nameserver:\n"
        "    - 223.5.5.5\n"
        "    - 8.8.8.8\n"
        "  default-nameserver:\n"
        "    - 223.5.5.5\n"
        "\nproxies:\n%s\n"
        "\nproxy-groups:\n%s\n"
        "\nrules:\n"
        "  - MATCH,Select\n"
    ) % (generated_at, select_first, select_first,
         "\n".join(blocks), "\n".join(groups))


TIER_LABEL = {0: "clean residential", 1: "proxy-flagged",
              2: "unknown", 3: "datacenter (spare)"}


def render_status(summary, pools, history):
    rows = []
    for country, nodes in pools.items():
        for n in nodes:
            latency = ("%d ms" % n["latency_ms"]) if n["latency_ms"] is not None else "timeout"
            rows.append(
                "<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td>"
                "<td>%d</td><td>%d</td><td>%s</td></tr>" % (
                    html.escape(n["name"]), html.escape(country),
                    html.escape(TIER_LABEL[n["tier"]]), latency,
                    n["speed_mbps"], n["score"],
                    html.escape(str(n.get("seen_runs", 1)))))
    runs = history.get("runs", [])[-10:]
    run_rows = "".join(
        "<tr><td>%s</td><td>%s</td><td>%d</td><td>%d</td></tr>" % (
            html.escape(r["at"]), html.escape(r["source"]),
            r["pool_total"], r["reachable"]) for r in reversed(runs))
    return """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Residential Exit Pool - status</title>
<style>
body{font-family:system-ui,sans-serif;margin:2rem auto;max-width:880px;padding:0 1rem;background:#0b1020;color:#e6e9f5}
h1{font-size:1.5rem} table{border-collapse:collapse;width:100%%;margin:1rem 0}
th,td{border-bottom:1px solid #2a3358;padding:.45rem .6rem;text-align:left;font-size:.92rem}
th{color:#9fb0ff} .warn{background:#3a2b12;border:1px solid #8a6d2f;padding:.8rem 1rem;border-radius:8px}
.meta{color:#aab4d6} a{color:#9fb0ff}
</style></head><body>
<h1>Residential Exit Pool</h1>
<p class="meta">Last harvest: %s &middot; source: %s &middot; pool: %d nodes
(%d reachable by TCP probe) &middot; countries: %s</p>
<p class="warn">These are free, shared, volunteer-run VPN Gate exits.
Never use them for important accounts, passwords, or payments.
Pin one node for a whole session instead of letting it auto-switch.</p>
<h2>Current pool</h2>
<table><tr><th>Node</th><th>Country</th><th>IP class</th><th>TCP latency</th>
<th>Advertised Mbps</th><th>Score</th><th>Runs seen</th></tr>%s</table>
<h2>Recent harvest runs</h2>
<table><tr><th>At (UTC)</th><th>Source</th><th>Pool</th><th>Reachable</th></tr>%s</table>
<p class="meta">Agent state (history, IP cache, generated Mihomo config)
lives on an Archil disk; harvest cycles run as serverless disk.exec calls
or in a persistent Archil sandbox. Data: <a href="https://www.vpngate.net/">VPN Gate</a>,
IP classification: ip-api.com.</p>
</body></html>
""" % (html.escape(summary["generated_at"]), html.escape(summary["source"]),
       summary["pool_total"], summary["reachable"],
       html.escape(", ".join(summary["countries"])),
       "".join(rows), run_rows)


# ------------------------------------------------------------------ cycle

def harvest(args):
    os.makedirs(args.data_dir, exist_ok=True)
    os.makedirs(args.out_dir, exist_ok=True)
    raw, source = fetch_csv(args.csv)
    log("fetched node list from %s (%d bytes)" % (source, len(raw)))

    # Classify every candidate IP across countries in one batch.
    candidate_ips = []
    for country in args.countries:
        candidate_ips += [x["row"]["IP"]
                          for x in parse_rows(raw, country)[:args.top_n + 6]]
    verdicts = classify_ips(
        candidate_ips, os.path.join(args.data_dir, "ip_cache.json"))
    checked = sum(1 for v in verdicts.values() if v is not None)
    log("IP classification: %d/%d verdicts (%d datacenter, %d clean)" % (
        checked, len(verdicts),
        sum(1 for v in verdicts.values() if v and v["hosting"]),
        sum(1 for v in verdicts.values() if v and not v["hosting"] and not v["proxy"])))

    pools = {}
    for country in args.countries:
        pool, cand = build_country_pool(
            raw, country, args.top_n, args.min_main, not args.allow_udp,
            verdicts, probe=not args.no_probe, probe_timeout=args.probe_timeout)
        pools[country] = pool
        log("%s: %d candidates -> pool of %d (%d reachable)" % (
            country, cand, len(pool),
            sum(1 for n in pool if n["latency_ms"] is not None)))

    total = sum(len(v) for v in pools.values())
    if total == 0:
        # Never overwrite a good config with an empty one.
        log("ERROR: empty pool; keeping previous outputs untouched")
        return 1

    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    reachable = sum(1 for nodes in pools.values() for n in nodes
                    if n["latency_ms"] is not None)

    # Persistent history on the (Archil) disk: node longevity across runs.
    history_path = os.path.join(args.data_dir, "history.json")
    try:
        with open(history_path, encoding="utf-8") as fh:
            history = json.load(fh)
    except Exception:
        history = {"runs": [], "nodes": {}}
    for nodes in pools.values():
        for n in nodes:
            rec = history["nodes"].setdefault(
                n["ip"], {"first_seen": generated_at, "runs_seen": 0,
                          "runs_reachable": 0, "country": n["country"]})
            rec["runs_seen"] += 1
            rec["last_seen"] = generated_at
            if n["latency_ms"] is not None:
                rec["runs_reachable"] += 1
            n["seen_runs"] = rec["runs_seen"]
    history["runs"].append({"at": generated_at, "source": source,
                            "pool_total": total, "reachable": reachable,
                            "per_country": {c: len(v) for c, v in pools.items()}})
    history["runs"] = history["runs"][-200:]
    atomic_write(history_path, json.dumps(history, indent=2))

    summary = {"generated_at": generated_at, "source": source,
               "countries": args.countries, "pool_total": total,
               "reachable": reachable,
               "per_country": {c: len(v) for c, v in pools.items()},
               "tiers": {TIER_LABEL[t]: sum(
                   1 for nodes in pools.values() for n in nodes if n["tier"] == t)
                   for t in range(4)}}
    pool_doc = {"summary": summary, "nodes": [
        {k: n[k] for k in ("name", "country", "host", "ip", "score",
                           "speed_mbps", "sessions", "tier", "spare",
                           "latency_ms", "seen_runs")}
        | {"verdict": n["verdict"],
           "server": n["ovpn"]["server"], "port": n["ovpn"]["port"],
           "proto": n["ovpn"]["proto"]}
        for nodes in pools.values() for n in nodes]}
    atomic_write(os.path.join(args.out_dir, "pool.json"),
                 json.dumps(pool_doc, indent=2))
    atomic_write(os.path.join(args.out_dir, "mihomo.yaml"),
                 render_mihomo(pools, generated_at))
    atomic_write(os.path.join(args.out_dir, "status.html"),
                 render_status(summary, pools, history))
    log("wrote pool.json, mihomo.yaml, status.html to %s" % args.out_dir)
    print(json.dumps(summary, indent=2))
    return 0


def serve(out_dir, port):
    import functools
    import http.server
    handler = functools.partial(http.server.SimpleHTTPRequestHandler,
                                directory=out_dir)
    with http.server.ThreadingHTTPServer(("0.0.0.0", port), handler) as httpd:
        log("serving %s on port %d" % (out_dir, port))
        httpd.serve_forever()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--countries", default="JP,KR",
                    help="comma-separated country codes (default JP,KR)")
    ap.add_argument("--top-n", type=int, default=8, help="pool size per country")
    ap.add_argument("--min-main", type=int, default=3,
                    help="pool floor; datacenter spares only top up to this")
    ap.add_argument("--csv", default=None, help="local VPN Gate CSV snapshot")
    ap.add_argument("--data-dir", default="data",
                    help="persistent state dir (history, IP cache)")
    ap.add_argument("--out-dir", default="out", help="generated artifacts dir")
    ap.add_argument("--allow-udp", action="store_true",
                    help="keep UDP nodes (default TCP only: front proxies "
                         "often cannot carry UDP)")
    ap.add_argument("--no-probe", action="store_true", help="skip TCP probing")
    ap.add_argument("--probe-timeout", type=float, default=4.0)
    ap.add_argument("--loop-minutes", type=float, default=0,
                    help="repeat harvest every N minutes (0 = run once)")
    ap.add_argument("--serve", type=int, default=0, metavar="PORT",
                    help="after harvesting, serve out-dir on PORT")
    args = ap.parse_args(argv)
    args.countries = [c.strip().upper() for c in args.countries.split(",") if c.strip()]

    while True:
        try:
            code = harvest(args)
        except Exception as exc:  # noqa: BLE001 - keep loop alive, keep old outputs
            log("ERROR: harvest failed: %s" % exc)
            code = 1
        if args.serve:
            serve(args.out_dir, args.serve)
            return code
        if not args.loop_minutes:
            return code
        log("sleeping %.1f minutes until next cycle" % args.loop_minutes)
        time.sleep(args.loop_minutes * 60)


if __name__ == "__main__":
    sys.exit(main())
