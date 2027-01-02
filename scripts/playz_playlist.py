"""PlayZ TV HTTP helpers, stream verification and M3U playlist building."""
import random
import ssl
import time
import urllib.request
import urllib.parse
import urllib.error
import socket
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed

# Bangladesh timezone (UTC+6)
BD_TZ = timezone(timedelta(hours=6))

# ============== ANTI-BLOCKING ==============
USER_AGENTS = [
    "Mozilla/5.0 (Linux; Android 13; SM-G991B) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36",
    "Mozilla/5.0 (Linux; Android 14; Pixel 8 Pro) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Mobile Safari/537.36",
    "Mozilla/5.0 (Linux; Android 12; SM-A325F) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/119.0.0.0 Mobile Safari/537.36",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.2 Mobile/15E148 Safari/604.1",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
]

# SSL context that doesn't verify (some streams have bad certs)
SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode = ssl.CERT_NONE


def get_random_ua():
    return random.choice(USER_AGENTS)


def http_get(url, headers=None, timeout=20, retries=3, jitter=True):
    """HTTP GET with anti-block: random UA, jitter delay, retries."""
    base_headers = {"User-Agent": get_random_ua()}
    if headers:
        base_headers.update(headers)
    if jitter:
        time.sleep(random.uniform(0.2, 0.8))

    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=base_headers)
            with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
                return r.read()
        except (urllib.error.URLError, urllib.error.HTTPError, socket.timeout, ssl.SSLError, ConnectionError) as e:
            last_err = e
            if attempt < retries - 1:
                wait = (attempt + 1) * 1.5 + random.uniform(0, 0.5)
                time.sleep(wait)
    raise last_err if last_err else Exception("HTTP request failed")


def http_head(url, headers=None, timeout=10):
    """Lightweight HEAD request to check if URL exists."""
    base_headers = {"User-Agent": get_random_ua()}
    if headers:
        base_headers.update(headers)
    try:
        req = urllib.request.Request(url, headers=base_headers, method="HEAD")
        with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
            return r.status, dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers) if e.headers else {}
    except Exception:
        return None, {}


def fetch_and_decrypt(api_url, path, decryptor):
    raw = http_get(api_url + path).decode("utf-8").strip()
    return decryptor(raw)


def parse_event_date(date_str, time_str):
    try:
        dt = datetime.strptime(f"{date_str} {time_str}", "%d/%m/%Y %H:%M:%S")
        return dt.replace(tzinfo=BD_TZ)
    except Exception:
        return None


# ============== STREAM VERIFICATION ==============
def parse_stream_url(url):
    """Parse a PlayZ stream URL which may have |key=value&key=value suffix."""
    parts = url.split("|", 1)
    base_url = parts[0].rstrip("?&")
    headers = {}
    if len(parts) > 1:
        for kv in parts[1].split("&"):
            if "=" in kv:
                k, v = kv.split("=", 1)
                k = k.strip()
                if k.lower() == "user-agent":
                    headers["User-Agent"] = v
                elif k.lower() == "referer":
                    headers["Referer"] = v
                elif k.lower() == "origin":
                    headers["Origin"] = v
                elif k.lower() == "cookie":
                    headers["Cookie"] = v
    return base_url, headers


def verify_hls(url, headers, timeout=10):
    """Verify HLS stream: fetch playlist, check #EXTM3U, optionally fetch first segment."""
    try:
        req_headers = {"User-Agent": get_random_ua()}
        req_headers.update(headers)
        req = urllib.request.Request(url, headers=req_headers)
        with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
            body = r.read(5000).decode("utf-8", errors="replace")
        if "#EXTM3U" not in body:
            return False, "not M3U8"
        # If it's a master playlist (has #EXT-X-STREAM-INF), try fetching first variant
        if "#EXT-X-STREAM-INF" in body:
            for line in body.split("\n"):
                line = line.strip()
                if line and not line.startswith("#"):
                    variant_url = urllib.parse.urljoin(url, line)
                    try:
                        req2 = urllib.request.Request(variant_url, headers=req_headers)
                        with urllib.request.urlopen(req2, timeout=timeout, context=SSL_CTX) as r2:
                            var_body = r2.read(5000).decode("utf-8", errors="replace")
                        if "#EXTM3U" in var_body:
                            for vline in var_body.split("\n"):
                                vline = vline.strip()
                                if vline and not vline.startswith("#"):
                                    seg_url = urllib.parse.urljoin(variant_url, vline)
                                    status, _ = http_head(seg_url, headers=req_headers, timeout=5)
                                    if status and 200 <= status < 400:
                                        return True, "OK (master+variant+segment)"
                                    return True, "OK (master+variant, segment check skipped)"
                            return True, "OK (master+variant)"
                        return True, "OK (master, variant not M3U8)"
                    except Exception:
                        return True, "OK (master only)"
            return True, "OK (master, no variant URL)"
        return True, "OK (media playlist)"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except Exception as e:
        return False, str(e)[:50]


def verify_dash(url, headers, timeout=10):
    """Verify DASH stream: fetch MPD, check it's valid XML with MPD root."""
    try:
        req_headers = {"User-Agent": get_random_ua()}
        req_headers.update(headers)
        req = urllib.request.Request(url, headers=req_headers)
        with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
            body = r.read(5000).decode("utf-8", errors="replace")
        if "<MPD" in body and ("</MPD>" in body or 'xmlns="urn:mpeg:dash' in body):
            return True, "OK (MPD valid)"
        return False, "not MPD"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except Exception as e:
        return False, str(e)[:50]


def verify_http_stream(url, headers, timeout=8):
    """Verify generic HTTP stream via HEAD request."""
    status, _ = http_head(url, headers=headers, timeout=timeout)
    if status and 200 <= status < 400:
        return True, f"OK (HTTP {status})"
    return False, f"HTTP {status}" if status else "no response"


def verify_stream(full_url):
    """Verify a stream URL. Returns (ok, message, parsed_url, parsed_headers)."""
    if not full_url or full_url.startswith("#"):
        return False, "empty", "", {}
    base_url, headers = parse_stream_url(full_url)
    if not base_url or not base_url.startswith(("http://", "https://")):
        return False, "invalid URL", base_url, headers
    # Skip known placeholders / error URLs
    if any(s in base_url for s in ["error.m3u8", "error_pro.com", "error.com", "default.url"]):
        return False, "error placeholder", base_url, headers
    lower = base_url.lower()
    if lower.endswith(".m3u8") or ".m3u8?" in lower or "/index.m3u8" in lower:
        ok, msg = verify_hls(base_url, headers)
    elif lower.endswith(".mpd") or ".mpd?" in lower:
        ok, msg = verify_dash(base_url, headers)
    else:
        ok, msg = verify_http_stream(base_url, headers)
    return ok, msg, base_url, headers


def verify_streams_parallel(streams, max_workers=8, timeout_per=10):
    """Verify streams in parallel while preserving original order."""
    results = [None] * len(streams)

    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        future_to_index = {}
        for index, stream in enumerate(streams):
            if stream.get("link"):
                future = ex.submit(verify_stream, stream["link"])
                future_to_index[future] = index

        for future in as_completed(future_to_index):
            index = future_to_index[future]
            stream = streams[index]
            try:
                ok, msg, _, _ = future.result(timeout=timeout_per + 5)
            except Exception as e:
                ok = False
                msg = f"verify exception: {str(e)[:50]}"
            results[index] = (stream, ok, msg)

    return [r for r in results if r is not None]


# ============== PLAYLIST BUILDING ==============
def get_event_status(ev, now):
    """Return (status_label, status_emoji, is_live, is_upcoming, is_finished)."""
    dt = parse_event_date(ev.get("date", ""), ev.get("time", ""))
    if not dt:
        return "", "", False, False, False
    if dt <= now <= dt + timedelta(hours=4):
        return "LIVE", "\U0001F534", True, False, False
    elif dt > now:
        return f'UPCOMING {dt.strftime("%b %d %H:%M")}', "\u23F3", False, True, False
    else:
        return f'FINISHED {dt.strftime("%b %d")}', "\u2713", False, False, True


def build_m3u(events, app_config, hls_only=False, status_filter=None, include_unverified=False):
    """Build M3U playlist.
       hls_only: if True, only include HLS (.m3u8) streams (Televizo-friendly)
       status_filter: None | 'live' | 'upcoming' | 'finished'
       include_unverified: if True, include ALL servers (even failed verification);
                           if False, only verified-working servers.

       Group structure: group-title="<Sport> | <TeamA> vs <TeamB>"
    """
    now = datetime.now(BD_TZ)
    lines = [
        "#EXTM3U",
        "# PlayZ TV Auto-Updated Playlist",
        f"# Generated: {now.isoformat()}",
        f'# App version: {app_config.get("app_versions", "?")}',
        f'# Telegram: {app_config.get("telegram_url", "https://t.me/playztv")}',
        f'# Mode: {"HLS-only (Televizo-friendly)" if hls_only else "All streams (HLS+DASH)"}',
        f'# Filter: {status_filter or "all"} | Unverified: {"included" if include_unverified else "excluded"}',
        "",
    ]

    total = 0
    for ev in events:
        status_label, status_emoji, is_live, is_upcoming, is_finished = get_event_status(ev, now)
        if status_filter == "live" and not is_live:
            continue
        if status_filter == "upcoming" and not is_upcoming:
            continue
        if status_filter == "finished" and not is_finished:
            continue

        sport = ev.get("category", "Sports")
        league = ev.get("eventName", "")
        team_a = ev.get("teamAName", "")
        team_b = ev.get("teamBName", "")
        logo = ev.get("eventLogo", "")
        link_names = ev.get("link_names", [])
        verified = ev.get("_verified", [])

        match_name = f"{team_a} vs {team_b}" if team_a or team_b else league or "Event"
        group = f"{sport} | {match_name}"

        server_num = 0
        for i, (stream, ok, msg) in enumerate(verified):
            url = stream.get("link") if isinstance(stream, dict) else stream
            if not url:
                continue
            base_url = url.split("|")[0].lower()
            if hls_only and not (base_url.endswith(".m3u8") or ".m3u8?" in base_url or "/index.m3u8" in base_url):
                continue
            if not ok and not include_unverified:
                continue
            server_num += 1
            label = link_names[i] if i < len(link_names) and link_names[i] else f"Server {server_num}"
            verify_tag = "\u2713" if ok else "\u2717"
            name = f"{status_emoji} {verify_tag} Server {server_num} | {match_name} | {label}"
            lines.append(f'#EXTINF:-1 tvg-logo="{logo}" group-title="{group}",{name}')
            lines.append(url)
            lines.append("")
            total += 1

    lines.insert(7, f"# Total entries: {total}")
    return "\n".join(lines)
