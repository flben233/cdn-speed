#!/usr/bin/env python3
"""Check public APK endpoints and refresh the existing CDN coverage slots."""

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache, partial
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
GLOBALPING = "https://api.globalping.io/v1/measurements"
MAX_RTT_MS = 100
CARRIERS = {
    "电信": {4134, 4809, 4812, 58563},
    "联通": {4837, 9929, 4808, 17621, 17623},
    "移动": {9808, 56040, 56041, 56046, 56047, 58453, 24400},
}

# Each existing label is a coverage slot. Province-only labels use a DNS
# probe in the provincial capital and check the candidate's province.
CHINA = {
    "广东广州": ("Guangzhou", ""),
    "江苏南京": ("Nanjing", ""),
    "北京": ("Beijing", ""),
    "四川成都": ("Chengdu", ""),
    "山东青岛": ("Qingdao", ""),
    "江西南昌": ("Nanchang", ""),
    "上海": ("Shanghai", ""),
    "湖南长沙": ("Changsha", ""),
    "山东济南": ("Jinan", ""),
    "广西南宁": ("Nanning", ""),
    "江苏": ("Nanjing", "Jiangsu"),
    "河南郑州": ("Zhengzhou", ""),
    "广东深圳": ("Shenzhen", ""),
}
INTERNATIONAL = {
    "美国 洛杉矶": ("US", "Los Angeles"),
    "美国 西雅图": ("US", "Seattle"),
    "德国 法兰克福": ("DE", "Frankfurt"),
    "西班牙 马德里": ("ES", "Madrid"),
    "非洲 南非": ("ZA", ""),
    "亚洲 马来西亚": ("MY", ""),
    "亚洲 新加坡": ("SG", ""),
    "南美洲 巴西": ("BR", ""),
}


@dataclass(frozen=True)
class Source:
    endpoint_variable: str
    endpoint: str
    hosts: frozenset
    apk_path: re.Pattern


GENSHIN = Source(
    "GENSHIN_DOWNLOAD_ENDPOINT",
    "https://api-takumi.mihoyo.com/event/download_porter/link/ys_cn/official/android_default",
    frozenset({"api-takumi.mihoyo.com", "ys.mihoyo.com", "autopatchcn.yuanshen.com"}),
    re.compile(r"/client_app/download/Android/.+/yuanshen_(\d+(?:\.\d+)+)\.apk"),
)
ARKNIGHTS = Source(
    "ARKNIGHTS_DOWNLOAD_ENDPOINT",
    "https://ak.hypergryph.com/downloads/android_last",
    frozenset({"ak.hypergryph.com", "ak.hycdn.cn"}),
    re.compile(r"/.+/Android/.+/arknights-hg-(\d+)\.apk"),
)
CONFIGS = (
    ("nodes.json", GENSHIN, 4),
    ("nodes_v6.json", GENSHIN, 6),
    ("nodes_internation.json", ARKNIGHTS, 4),
)


def allowed_url(url, hosts):
    parsed = urllib.parse.urlsplit(url)
    return (
        parsed.scheme == "https" and parsed.hostname in hosts
        and parsed.netloc == parsed.hostname and not parsed.fragment
    )


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@contextmanager
def request(url, *, token="", payload=None, headers=None):
    headers = dict(headers or {})
    if token:
        headers["Authorization"] = "Bearer " + token
    if payload is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        url, None if payload is None else json.dumps(payload).encode(), headers
    )
    try:
        response = urllib.request.build_opener(NoRedirect()).open(req, timeout=15)
    except urllib.error.HTTPError as error:
        if error.code not in (301, 302, 303, 307, 308):
            error.close()
            raise ValueError(f"{req.host}: HTTP {error.code}") from None
        response = error
    with response:
        yield response


@lru_cache
def discover(source):
    url = os.environ.get(source.endpoint_variable) or source.endpoint
    for _ in range(6):
        if not allowed_url(url, source.hosts):
            raise ValueError("官方入口跳转到了未允许的域名")
        if source.apk_path.fullmatch(urllib.parse.urlsplit(url).path):
            return url
        with request(url, headers={"Range": "bytes=0-0"}) as response:
            location = response.headers.get("Location")
            if not location or response.status not in (301, 302, 303, 307, 308):
                raise ValueError("官方入口未返回 APK 跳转")
            url = urllib.parse.urljoin(url, location)
    raise ValueError("官方下载入口跳转次数过多")


def json_request(url, **kwargs):
    with request(url, **kwargs) as response:
        if not 200 <= response.status < 300:
            raise ValueError("API 返回了意外的重定向")
        data = response.read(2_000_001)
        if len(data) > 2_000_000:
            raise ValueError("API 响应过大")
        return json.loads(data)


def measure(kind, target, locations, options):
    token = os.environ.get("GLOBALPING_TOKEN", "")
    created = json_request(GLOBALPING, token=token, payload={
        "type": kind, "target": target, "locations": locations,
        "measurementOptions": options,
    })
    measurement_id = created["id"]
    if not re.fullmatch(r"[A-Za-z0-9_-]+", measurement_id):
        raise ValueError("Globalping 返回了无效的测量 ID")
    for _ in range(10):
        time.sleep(1)
        measurement = json_request(f"{GLOBALPING}/{measurement_id}", token=token)
        if measurement["status"] == "finished":
            return measurement_id, measurement["results"]
    raise ValueError(f"Globalping 测量超时 ({measurement_id})")


def lookup(city_db, asn_db, ip):
    city = city_db.get(ip) or {}
    asn = asn_db.get(ip) or {}
    subdivisions = city.get("subdivisions") or []
    return {
        "country": city.get("country", {}).get("iso_code"),
        "city": city.get("city", {}).get("names", {}).get("en"),
        "regions": [region.get("names", {}).get("en", "") for region in subdivisions],
        "asn": asn.get("autonomous_system_number"),
    }


def public_ip(value, version):
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return None
    if ip.version != version or not ip.is_global or ip.is_multicast:
        return None
    if version == 6 and (ip.ipv4_mapped or ip.scope_id):
        return None
    return str(ip)


def dns_candidates(result, host, record, version):
    if result.get("status") != "finished" or result.get("statusCodeName") != "NOERROR":
        return set()
    answers = result.get("answers") or []
    canonical = host.lower().rstrip(".")
    seen = set()
    while canonical not in seen:
        seen.add(canonical)
        matching = [
            answer for answer in answers
            if answer.get("name", "").lower().rstrip(".") == canonical
        ]
        addresses = {
            public_ip(answer.get("value"), version)
            for answer in matching if answer.get("type") == record
        } - {None}
        if addresses:
            return addresses
        aliases = [answer["value"] for answer in matching if answer.get("type") == "CNAME"]
        if len(aliases) != 1:
            return set()
        canonical = aliases[0].lower().rstrip(".")
    return set()


def same_city(actual, expected):
    actual = (actual or "").casefold()
    if expected == "Frankfurt":
        return actual in {"frankfurt", "frankfurt am main"}
    return actual == expected.casefold()


@dataclass(frozen=True)
class Slot:
    country: str
    city: str
    province: str = ""
    carrier: str = ""

    def matches_probe(self, probe):
        return (
            probe.get("country") == self.country
            and (not self.city or same_city(probe.get("city"), self.city))
            and (not self.carrier or probe.get("asn") in CARRIERS[self.carrier])
        )

    def matches_ip(self, info):
        if info.get("country") != self.country:
            return False
        if self.carrier and info.get("asn") not in CARRIERS[self.carrier]:
            return False
        if self.province:
            return any(region.casefold() == self.province.casefold() for region in info["regions"])
        return not self.city or same_city(info.get("city"), self.city)


def slot_for(name):
    carrier, _, place = name.partition(" ")
    if carrier in CARRIERS:
        city, province = CHINA[place]
        return Slot("CN", city, province, carrier)
    return Slot(*INTERNATIONAL[name])


def zip_probe(url, ip):
    host = urllib.parse.urlsplit(url).hostname
    address = f"[{ip}]" if ":" in ip else ip
    # Disable the proxy for this request so the destination really is the
    # validated public CDN IP. Curl still validates the origin certificate.
    with subprocess.Popen(
        ["curl", "-q", "--silent", "--fail", "--noproxy", "*",
         "--connect-timeout", "5", "--max-time", "10", "--proto", "=https",
         "--resolve", f"{host}:443:{address}", "--range", "0-3",
         "--max-filesize", "4", "--dump-header", "-", "--", url],
        stdout=subprocess.PIPE,
    ) as curl:
        response, _ = curl.communicate(timeout=12)
    headers, _, body = response.partition(b"\r\n\r\n")
    return (
        curl.returncode == 0 and body == b"PK\x03\x04"
        and re.match(rb"HTTP/\S+ 206\b", headers) is not None
        and re.search(rb"(?im)^content-range: bytes 0-3/([1-9]\d+)\r?$", headers) is not None
    )


def verify_ping(ip, version, slot, measurement_id):
    ping_id, results = measure("ping", ip, [{"magic": measurement_id}], {
        "packets": 3, "ipVersion": version,
    })
    for item in results:
        if not slot.matches_probe(item["probe"]):
            continue
        result = item["result"]
        stats = result.get("stats") or {}
        rtt = stats.get("avg")
        if (result.get("status") == "finished"
                and public_ip(result.get("resolvedAddress"), version) == ip
                and (stats.get("rcv") or 0) >= 2
                and isinstance(rtt, (float, int)) and 0 <= rtt <= MAX_RTT_MS):
            return ping_id, rtt
    return None


def choose_node(node, url, version, lookup_ip):
    slot = slot_for(node["name"])
    host = urllib.parse.urlsplit(url).hostname
    record = "A" if version == 4 else "AAAA"
    location = {"country": slot.country}
    if slot.city:
        location["city"] = slot.city
    locations = [
        {**location, "asn": asn} for asn in sorted(CARRIERS[slot.carrier])
    ] if slot.carrier else [{**location, "limit": 2}]
    dns_id, results = measure("dns", host, locations, {"query": {"type": record}})
    observed = set()
    for item in results:
        if slot.matches_probe(item["probe"]):
            observed.update(dns_candidates(item["result"], host, record, version))
    if not observed:
        raise ValueError(f"目标测点没有返回 {record} 记录 (DNS {dns_id})")

    old_ip = public_ip(node["ip"], version)
    candidates = sorted(observed, key=lambda ip: (ip != old_ip, ip))
    if old_ip and old_ip not in observed:
        candidates.append(old_ip)
    # Bound ping and HTTPS checks while still trying the previous IP.
    for ip in dict.fromkeys(candidates[:5] + ([old_ip] if old_ip else [])):
        if not slot.matches_ip(lookup_ip(ip)):
            continue
        ping = verify_ping(ip, version, slot, dns_id)
        if ping and zip_probe(url, ip):
            ping_id, rtt = ping
            return ip, f"DNS {dns_id}, ping {ping_id}, {rtt:g} ms"
    raise ValueError(f"没有同时满足地区、ping 和 APK 检查的 IP (DNS {dns_id})")


def refresh(path, source, version, lookup_ip):
    current = json.loads(path.read_text())
    url = discover(source)
    current_apk = source.apk_path.fullmatch(urllib.parse.urlsplit(current["url"]).path)
    candidate_apk = source.apk_path.fullmatch(urllib.parse.urlsplit(url).path)
    if current_apk and candidate_apk:
        current_version = tuple(map(int, current_apk[1].split(".")))
        candidate_version = tuple(map(int, candidate_apk[1].split(".")))
        if candidate_version < current_version:
            raise ValueError("官方下载入口返回的版本低于当前配置")
    servers = []
    failures = []
    for node in current["servers"]:
        try:
            ip, evidence = choose_node(node, url, version, lookup_ip)
        except (KeyError, ValueError, TypeError, OSError, subprocess.SubprocessError) as exc:
            failures.append(f"- {node['name']}：{exc}")
            continue
        print(f"- {node['name']}：`{node['ip']}` → `{ip}` ({evidence})")
        servers.append({"name": node["name"], "ip": ip})
    if len({node["ip"] for node in servers}) != len(servers):
        failures.append("- 多个覆盖分组返回了同一 IP")
    if not servers or failures:
        print("\n保留原配置。")
        for failure in failures:
            print(failure)
        return False
    updated = {"url": url, "servers": servers}
    if updated == current:
        print("\n配置无变化。")
    else:
        print(f"\nAPK：`{urllib.parse.urlsplit(url).path.rsplit('/', 1)[-1]}`")
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(updated, ensure_ascii=False, indent=2) + "\n")
        temporary.replace(path)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config-dir", type=Path, default=ROOT / "conf")
    parser.add_argument("--dbip-dir", type=Path, required=True, help="Directory containing city.mmdb and asn.mmdb")
    args = parser.parse_args()
    try:
        import maxminddb
    except ImportError:
        parser.error("Install scripts/requirements-update-nodes.txt to read DB-IP Lite databases.")

    try:
        with maxminddb.open_database(str(args.dbip_dir / "city.mmdb")) as city_db, \
                maxminddb.open_database(str(args.dbip_dir / "asn.mmdb")) as asn_db:
            print("IP geolocation and ASN data by [DB-IP](https://db-ip.com/).")
            return run_updates(args.config_dir, partial(lookup, city_db, asn_db))
    except (OSError, maxminddb.InvalidDatabaseError) as exc:
        parser.error(f"Unable to read DB-IP Lite databases: {exc}")


def run_updates(config_dir, lookup_ip):
    all_ok = True
    for filename, source, version in CONFIGS:
        print(f"\n### {filename}\n")
        try:
            if not refresh(config_dir / filename, source, version, lookup_ip):
                all_ok = False
        except (KeyError, ValueError, TypeError, OSError) as exc:
            print(f"- 保留原配置：{exc}")
            all_ok = False
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
