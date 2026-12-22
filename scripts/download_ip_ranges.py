#!/usr/bin/env python3
"""
Download the latest IP range files for all supported cloud providers.
Writes files into <repo_root>/lambda/json/.

Usage:
    python scripts/download_ip_ranges.py
"""

import csv
import ipaddress
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

OUT_DIR = Path(__file__).parent.parent / "lambda" / "json"
OUT_DIR.mkdir(parents=True, exist_ok=True)


# Transient failures (timeouts, connection resets, 429, 5xx) are retried with
# backoff; anything else (404, 403 auth, ...) fails at once.
FETCH_ATTEMPTS = 3
FETCH_BACKOFF = (5, 15)       # seconds before attempt 2 and 3
MAX_RETRY_AFTER = 60          # cap on a server-requested Retry-After wait
RETRY_STATUS = {429, 500, 502, 503, 504}


def _headers(url: str) -> dict:
    headers = {"User-Agent": "whereismyinstance/1.0"}
    # api.github.com allows 60 unauthenticated requests/hour per IP, and
    # GitHub-hosted runners share IPs, so the meta call hit 403 rate limits.
    # The workflow's GITHUB_TOKEN gets its own, much higher quota.
    token = os.environ.get("GITHUB_TOKEN")
    if token and url.startswith("https://api.github.com/"):
        headers["Authorization"] = f"Bearer {token}"
    return headers


def fetch(url: str, *, text=False) -> bytes | str:
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        print(f"  GET {url}" + (f" (attempt {attempt})" if attempt > 1 else ""))
        req = urllib.request.Request(url, headers=_headers(url))
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read()
            return data.decode() if text else data
        except urllib.error.HTTPError as exc:
            if exc.code not in RETRY_STATUS or attempt == FETCH_ATTEMPTS:
                raise
            wait = FETCH_BACKOFF[attempt - 1]
            retry_after = exc.headers.get("Retry-After", "") if exc.headers else ""
            if retry_after.isdigit():
                wait = min(int(retry_after), MAX_RETRY_AFTER)
            print(f"    HTTP {exc.code}, retrying in {wait}s", file=sys.stderr)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            if attempt == FETCH_ATTEMPTS:
                raise
            wait = FETCH_BACKOFF[attempt - 1]
            print(f"    {exc}, retrying in {wait}s", file=sys.stderr)
        time.sleep(wait)


def save(name: str, data: bytes | str):
    path = OUT_DIR / name
    if isinstance(data, str):
        data = data.encode()
    path.write_bytes(data)
    print(f"  Saved {path} ({len(data):,} bytes)")


# ── AWS ───────────────────────────────────────────────────
def download_aws():
    print("AWS...")
    save("aws_ranges.json", fetch("https://ip-ranges.amazonaws.com/ip-ranges.json"))


# ── GCP ───────────────────────────────────────────────────
def download_gcp():
    print("GCP...")
    save("gcp_ranges.json", fetch("https://www.gstatic.com/ipranges/cloud.json"))


# ── Oracle ────────────────────────────────────────────────
def download_oracle():
    print("Oracle...")
    save(
        "oracle_ranges.json",
        fetch("https://docs.oracle.com/en-us/iaas/tools/public_ip_ranges.json"),
    )


# ── Azure ─────────────────────────────────────────────────
def download_azure():
    """
    Azure's download URL is a rotating GUID link on the download page.
    We scrape the page to find the current direct URL.
    """
    print("Azure (scraping download page)...")
    page = fetch(
        "https://www.microsoft.com/en-us/download/details.aspx?id=56519", text=True
    )
    # The JSON download link looks like:
    # https://download.microsoft.com/download/.../ServiceTags_Public_YYYYMMDD.json
    match = re.search(
        r'https://download\.microsoft\.com/download/[^"\']+ServiceTags_Public_\d+\.json',
        page,
    )
    if not match:
        # Fallback: try the confirmation page pattern
        match = re.search(
            r'"(https://download\.microsoft\.com/download/[^"]+\.json)"', page
        )
    if not match:
        print("  WARNING: could not find Azure download URL, skipping.")
        return
    url = match.group(0).strip('"')
    save("azure_ranges.json", fetch(url))


# ── Cloudflare ────────────────────────────────────────────
def download_cloudflare():
    """
    Cloudflare publishes separate IPv4 and IPv6 lists.
    We combine them into one newline-delimited file.
    """
    print("Cloudflare...")
    ipv4 = fetch("https://www.cloudflare.com/ips-v4", text=True).strip()
    ipv6 = fetch("https://www.cloudflare.com/ips-v6", text=True).strip()
    combined = "\n".join(filter(None, [ipv4, ipv6]))
    save("cloudflare_ranges.json", combined)  # kept as .json for compat with Lambda


# ── DigitalOcean ──────────────────────────────────────────
def download_digitalocean():
    print("DigitalOcean...")
    save(
        "digitalocean_ranges.csv",
        fetch("https://digitalocean.com/geo/google.csv"),
    )


# ── GitHub ────────────────────────────────────────────────
def download_github():
    """GitHub publishes its own IP ranges (and its Actions runner ranges) at
    api.github.com/meta, grouped by service (actions, web, api, git, hooks, ...)."""
    print("GitHub...")
    save("github_ranges.json", fetch("https://api.github.com/meta"))


# ── Fastly ────────────────────────────────────────────────
def download_fastly():
    """Fastly publishes its edge CDN ranges as {addresses, ipv6_addresses}."""
    print("Fastly...")
    save("fastly_ranges.json", fetch("https://api.fastly.com/public-ip-list"))


# ── Linode (Akamai Connected Cloud) ───────────────────────
def download_linode():
    """Linode publishes an RFC 8805 geofeed CSV (ip_prefix, alpha2, region, city,
    postal) covering its whole network — gives per-prefix location for free."""
    print("Linode (Akamai)...")
    save("linode_ranges.csv", fetch("https://geoip.linode.com/", text=True))


# ── Bunny.net ─────────────────────────────────────────────
def download_bunny():
    """Bunny.net publishes its edge server IPs as JSON arrays of host addresses
    (one list for IPv4, one for IPv6). Combine them into one file."""
    print("Bunny.net...")
    v4 = json.loads(fetch("https://bunnycdn.com/api/system/edgeserverlist", text=True))
    v6 = json.loads(fetch("https://bunnycdn.com/api/system/edgeserverlist/ipv6", text=True))
    save("bunny_ranges.json", json.dumps({"ipv4": v4, "ipv6": v6}))


# ── Main ──────────────────────────────────────────────────
DOWNLOADERS = [
    download_aws,
    download_gcp,
    download_oracle,
    download_azure,
    download_cloudflare,
    download_digitalocean,
    download_github,
    download_fastly,
    download_linode,
    download_bunny,
]

def _ipv4_count(cidr: str) -> int:
    try:
        net = ipaddress.ip_network(cidr, strict=False)
        return net.num_addresses if net.version == 4 else 0
    except Exception:
        return 0


def _cidr_version(cidr: str) -> int:
    try:
        return ipaddress.ip_network(cidr, strict=False).version
    except Exception:
        return 0


def write_stats(downloaded_at: str):
    """Compute IP counts per provider and write stats.json next to the range files."""
    print("Computing stats...")
    providers = {}

    # AWS
    try:
        d = json.loads((OUT_DIR / "aws_ranges.json").read_text())
        raw = d.get("createDate", "")
        try:
            from datetime import datetime, timezone
            dt = datetime.strptime(raw, "%Y-%m-%d-%H-%M-%S").replace(tzinfo=timezone.utc)
            updated = dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            updated = downloaded_at
        ipv4_prefixes = [p["ip_prefix"] for p in d.get("prefixes", [])]
        ipv6_prefixes = [p["ipv6_prefix"] for p in d.get("ipv6_prefixes", [])]
        providers["aws"] = {
            "ip_count": sum(_ipv4_count(c) for c in ipv4_prefixes),
            "ipv4_ranges": len(ipv4_prefixes),
            "ipv6_ranges": len(ipv6_prefixes),
            "updated": updated,
        }
    except Exception as e:
        print(f"  stats AWS error: {e}")

    # GCP
    try:
        d = json.loads((OUT_DIR / "gcp_ranges.json").read_text())
        v4 = [p["ipv4Prefix"] for p in d.get("prefixes", []) if "ipv4Prefix" in p]
        v6 = [p["ipv6Prefix"] for p in d.get("prefixes", []) if "ipv6Prefix" in p]
        providers["gcp"] = {
            "ip_count": sum(_ipv4_count(c) for c in v4),
            "ipv4_ranges": len(v4),
            "ipv6_ranges": len(v6),
            "updated": downloaded_at,
        }
    except Exception as e:
        print(f"  stats GCP error: {e}")

    # Oracle
    try:
        d = json.loads((OUT_DIR / "oracle_ranges.json").read_text())
        all_cidrs = [c["cidr"] for r in d.get("regions", []) for c in r["cidrs"]]
        v4 = [c for c in all_cidrs if _cidr_version(c) == 4]
        v6 = [c for c in all_cidrs if _cidr_version(c) == 6]
        providers["oracle"] = {
            "ip_count": sum(_ipv4_count(c) for c in v4),
            "ipv4_ranges": len(v4),
            "ipv6_ranges": len(v6),
            "updated": downloaded_at,
        }
    except Exception as e:
        print(f"  stats Oracle error: {e}")

    # Azure
    try:
        d = json.loads((OUT_DIR / "azure_ranges.json").read_text())
        all_cidrs = [cidr for v in d.get("values", []) for cidr in v["properties"]["addressPrefixes"]]
        v4 = [c for c in all_cidrs if _cidr_version(c) == 4]
        v6 = [c for c in all_cidrs if _cidr_version(c) == 6]
        providers["azure"] = {
            "ip_count": sum(_ipv4_count(c) for c in v4),
            "ipv4_ranges": len(v4),
            "ipv6_ranges": len(v6),
            "updated": downloaded_at,
        }
    except Exception as e:
        print(f"  stats Azure error: {e}")

    # Cloudflare
    try:
        lines = [l.strip() for l in (OUT_DIR / "cloudflare_ranges.json").read_text().splitlines() if l.strip()]
        v4 = [l for l in lines if _cidr_version(l) == 4]
        v6 = [l for l in lines if _cidr_version(l) == 6]
        providers["cloudflare"] = {
            "ip_count": sum(_ipv4_count(c) for c in v4),
            "ipv4_ranges": len(v4),
            "ipv6_ranges": len(v6),
            "updated": downloaded_at,
        }
    except Exception as e:
        print(f"  stats Cloudflare error: {e}")

    # DigitalOcean
    try:
        rows = list(csv.reader((OUT_DIR / "digitalocean_ranges.csv").read_text().splitlines()))
        cidrs = [r[0] for r in rows if r]
        v4 = [c for c in cidrs if _cidr_version(c) == 4]
        v6 = [c for c in cidrs if _cidr_version(c) == 6]
        providers["digitalocean"] = {
            "ip_count": sum(_ipv4_count(c) for c in v4),
            "ipv4_ranges": len(v4),
            "ipv6_ranges": len(v6),
            "updated": downloaded_at,
        }
    except Exception as e:
        print(f"  stats DigitalOcean error: {e}")

    # GitHub — the meta file groups CIDRs by service; count the distinct CIDRs.
    try:
        d = json.loads((OUT_DIR / "github_ranges.json").read_text())
        cidrs = {entry for val in d.values() if isinstance(val, list)
                 for entry in val if _cidr_version(entry) in (4, 6)}
        v4 = [c for c in cidrs if _cidr_version(c) == 4]
        v6 = [c for c in cidrs if _cidr_version(c) == 6]
        providers["github"] = {
            "ip_count": sum(_ipv4_count(c) for c in v4),
            "ipv4_ranges": len(v4),
            "ipv6_ranges": len(v6),
            "updated": downloaded_at,
        }
    except Exception as e:
        print(f"  stats GitHub error: {e}")

    # Fastly
    try:
        d = json.loads((OUT_DIR / "fastly_ranges.json").read_text())
        v4 = d.get("addresses", [])
        v6 = d.get("ipv6_addresses", [])
        providers["fastly"] = {
            "ip_count": sum(_ipv4_count(c) for c in v4),
            "ipv4_ranges": len(v4),
            "ipv6_ranges": len(v6),
            "updated": downloaded_at,
        }
    except Exception as e:
        print(f"  stats Fastly error: {e}")

    # Linode (Akamai) — geofeed CSV, skip comment/blank lines
    try:
        cidrs = []
        for line in (OUT_DIR / "linode_ranges.csv").read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            first = line.split(",", 1)[0].strip()
            if first:
                cidrs.append(first)
        v4 = [c for c in cidrs if _cidr_version(c) == 4]
        v6 = [c for c in cidrs if _cidr_version(c) == 6]
        providers["linode"] = {
            "ip_count": sum(_ipv4_count(c) for c in v4),
            "ipv4_ranges": len(v4),
            "ipv6_ranges": len(v6),
            "updated": downloaded_at,
        }
    except Exception as e:
        print(f"  stats Linode error: {e}")

    # Bunny.net — JSON arrays of host IPs (each counts as a single address)
    try:
        d = json.loads((OUT_DIR / "bunny_ranges.json").read_text())
        v4 = [c for c in d.get("ipv4", []) if _cidr_version(c) == 4]
        v6 = [c for c in d.get("ipv6", []) if _cidr_version(c) == 6]
        providers["bunny"] = {
            "ip_count": sum(_ipv4_count(c) for c in v4),
            "ipv4_ranges": len(v4),
            "ipv6_ranges": len(v6),
            "updated": downloaded_at,
        }
    except Exception as e:
        print(f"  stats Bunny error: {e}")

    stats = {"providers": providers, "last_updated": downloaded_at}
    path = OUT_DIR / "stats.json"
    path.write_text(json.dumps(stats, indent=2))
    print(f"  Wrote {path}")


def write_metadata():
    """Record the UTC timestamp of this download run."""
    from datetime import datetime, timezone
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    meta = {"downloaded_at": ts}
    path = OUT_DIR / "metadata.json"
    path.write_text(json.dumps(meta))
    print(f"  Wrote {path} (downloaded_at={ts})")
    return ts


if __name__ == "__main__":
    errors = []
    for fn in DOWNLOADERS:
        try:
            fn()
        except Exception as exc:
            print(f"  ERROR in {fn.__name__}: {exc}", file=sys.stderr)
            errors.append(fn.__name__)

    ts = write_metadata()
    write_stats(ts)

    if errors:
        print(f"\nFailed: {', '.join(errors)}", file=sys.stderr)
        sys.exit(1)
    else:
        print("\nAll IP range files downloaded successfully.")
