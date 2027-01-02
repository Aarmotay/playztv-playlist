#!/usr/bin/env python3
"""
PlayZ TV — Auto-updating Live + Upcoming playlist extractor
with stream verification and anti-blocking.

This script:
  1. Fetches the live API URL from Firebase Remote Config
  2. Decrypts app.txt, events.txt, stream files (see playz_codec.py)
  3. Fetches per-event stream files
  4. Verifies each stream (HLS / DASH / HTTP play-test)
  5. Filters out dead streams
  6. Generates multiple M3U variants
  7. Writes a status.json with run metadata

Designed to run in GitHub Actions (ubuntu-latest, Python 3.11).
No external browser needed — pure HTTP requests.
"""
import json
import os
import sys
import time
import urllib.request
from datetime import datetime

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)
from playz_codec import (  # noqa: E402,F401
    KEY1, IV1, KEY2, IV2, PX_KEY, PX_IV,
    PLAYZ_XOR_KEY, PLAYZ_CATEGORY_XOR_SUFFIX, PLAYZ_OUTER_MARKER,
    aes_decrypt, decrypt_app_txt, decrypt_other,
    playz_decrypt_xor, playz_decrypt_category,
)
from playz_playlist import (  # noqa: E402,F401
    BD_TZ, SSL_CTX, get_random_ua, http_get, http_head, fetch_and_decrypt,
    parse_event_date, get_event_status, verify_stream, verify_streams_parallel,
    build_m3u,
)

# ============== CONSTANTS ==============
FIREBASE_PROJECT = "playz-tv"
FIREBASE_API_KEY = "AIzaSyDKRqLlbaZBIpHzLBiQTUrJqr3gN-nDWWc"
FIREBASE_APP_ID  = "1:516859456626:android:12a75869902c4f8a6826eb"

REPO_ROOT = os.path.dirname(SCRIPT_DIR)
OUTPUT_DIR = os.path.join(REPO_ROOT, "output")
os.makedirs(OUTPUT_DIR, exist_ok=True)


# ============== MAIN PIPELINE ==============
def get_live_api_url():
    print("[1/7] Fetching Firebase Remote Config...")
    url = f"https://firebaseremoteconfig.googleapis.com/v1/projects/{FIREBASE_PROJECT}/namespaces/firebase:fetch?key={FIREBASE_API_KEY}"
    body = json.dumps({
        "appId": FIREBASE_APP_ID,
        "appInstanceId": "default",
        "appInstanceIdToken": "default",
        "languageCode": "en-US"
    }).encode()
    req = urllib.request.Request(url, data=body, headers={
        "Content-Type": "application/json",
        "X-Android-Package": "com.playz.tv",
        "X-Android-Cert": "12a75869902c4f8a6826eb"
    })
    with urllib.request.urlopen(req, timeout=30) as r:
        result = json.loads(r.read())
    api_url = result.get("entries", {}).get("api_url")
    if not api_url:
        raise RuntimeError(f"No api_url: {result}")
    print(f"      ✓ Live API URL: {api_url}  (template v{result.get('templateVersion','?')})")
    return api_url


def fetch_app_config(api_url):
    print("[2/7] Fetching app.txt...")
    text = fetch_and_decrypt(api_url, "app.txt", decrypt_app_txt)
    obj = json.loads(text)
    if isinstance(obj, list):
        obj = obj[0] if obj else {}
    print(f"      ✓ App v{obj.get('app_versions')}, Telegram: {obj.get('telegram_url')}")
    return obj


def fetch_events(api_url):
    """Fetch, decrypt and parse events.txt. Hidden events are skipped."""
    print("[3/7] Fetching events.txt...")
    if not api_url:
        raise RuntimeError("API URL is empty")

    raw = http_get(api_url.rstrip("/") + "/events.txt").decode("utf-8", errors="replace")
    data = json.loads(decrypt_other(raw))
    if not isinstance(data, list):
        raise RuntimeError(f"Expected a list of events, got {type(data).__name__}")

    events = []
    failures = 0
    hidden = 0
    for index, item in enumerate(data):
        try:
            if not isinstance(item, dict):
                raise TypeError(f"Expected object, got {type(item).__name__}")
            event = json.loads(item["event"]) if "event" in item else item
            if not isinstance(event, dict):
                raise TypeError(f"Decoded event is {type(event).__name__}")
            # Hidden entries are old/disabled in the PlayZ app; skip them.
            if event.get("visible") is False:
                hidden += 1
                continue
            events.append(event)
        except Exception as e:
            failures += 1
            if failures <= 10:
                print(f"      ! Event {index} parse failure: {type(e).__name__}: {e}")

    print(f"      ✓ Events: {len(events)} visible, {hidden} hidden skipped, {failures} failed")
    return events


def fetch_event_streams(api_url, event):
    links_path = event.get("links", "")
    if not links_path:
        return []
    try:
        text = fetch_and_decrypt(api_url, links_path, decrypt_other)
        obj = json.loads(text)
        if isinstance(obj, list):
            return obj
        elif isinstance(obj, dict) and "links" in obj:
            return obj["links"]
    except Exception as e:
        print(f"      ! Failed {links_path[:60]}: {e}")
    return []


def main():
    print("=" * 65)
    print("PlayZ TV — Auto-Update Playlist with Stream Verification")
    print("=" * 65)
    start_time = time.time()

    try:
        api_url = get_live_api_url()
        app_config = fetch_app_config(api_url)
        events = fetch_events(api_url)

        print(f"\n[4/7] Fetching streams for {len(events)} events...")
        for i, ev in enumerate(events):
            streams = fetch_event_streams(api_url, ev)
            ev["_streams"] = streams
            if streams:
                print(f"  [{i+1}/{len(events)}] {ev.get('category','?')[:12]:12} | {ev.get('teamAName','?')[:15]:15} vs {ev.get('teamBName','?')[:15]:15} | {len(streams)} streams")

        # Verify all event streams in parallel
        print("\n[5/7] Verifying streams (parallel, 8 workers)...")
        all_streams_to_verify = []
        for ev in events:
            for s in ev.get("_streams", []):
                if isinstance(s, dict) and s.get("link"):
                    all_streams_to_verify.append(s)
                elif isinstance(s, str):
                    all_streams_to_verify.append({"link": s})

        print(f"      Verifying {len(all_streams_to_verify)} streams...")
        verified = verify_streams_parallel(all_streams_to_verify, max_workers=8)

        # Map verified results back to events
        idx = 0
        for ev in events:
            ev_streams = ev.get("_streams", [])
            ev_verified = []
            for s in ev_streams:
                if idx < len(verified):
                    ev_verified.append(verified[idx])
                    idx += 1
                else:
                    ev_verified.append((s, False, "no result"))
            ev["_verified"] = ev_verified

        ok_count = sum(1 for _, ok, _ in verified if ok)
        fail_count = len(verified) - ok_count
        print(f"      ✓ Verified: {ok_count} OK, {fail_count} failed")

        # Generate M3U variants — all events-only, no channels
        print("\n[6/7] Generating M3U playlists (events only, no channels)...")
        variants = [
            ("playztv_hls_only.m3u", dict(hls_only=True, status_filter=None, include_unverified=False)),
            ("playztv_hls_all.m3u", dict(hls_only=True, status_filter=None, include_unverified=True)),
            ("playztv_master.m3u", dict(hls_only=False, status_filter=None, include_unverified=False)),
            ("playztv_live.m3u", dict(hls_only=True, status_filter="live", include_unverified=False)),
            ("playztv_live_all.m3u", dict(hls_only=True, status_filter="live", include_unverified=True)),
            ("playztv_upcoming.m3u", dict(hls_only=True, status_filter="upcoming", include_unverified=False)),
            ("playztv_upcoming_all.m3u", dict(hls_only=True, status_filter="upcoming", include_unverified=True)),
        ]
        for fname, opts in variants:
            with open(os.path.join(OUTPUT_DIR, fname), "w", encoding="utf-8") as f:
                f.write(build_m3u(events, app_config, **opts))

        # Save JSON for inspection
        with open(os.path.join(OUTPUT_DIR, "events.json"), "w", encoding="utf-8") as f:
            json.dump(events, f, indent=2, ensure_ascii=False, default=str)

        # Save stream URLs CSV
        csv_lines = ["event_id,category,league,team_a,team_b,date,time,link_name,stream_url,verified,verify_message"]
        for ev in events:
            link_names = ev.get("link_names", [])
            for i, (stream, ok, msg) in enumerate(ev.get("_verified", [])):
                label = link_names[i] if i < len(link_names) else f"Server {i+1}"
                url = stream.get("link") if isinstance(stream, dict) else stream
                csv_lines.append(f'"{ev.get("category","")}","{ev.get("eventName","")}","{ev.get("teamAName","")}","{ev.get("teamBName","")}","{ev.get("date","")}","{ev.get("time","")}","{label}","{url}",{ok},"{msg}"')
        with open(os.path.join(OUTPUT_DIR, "playztv_streams.csv"), "w", encoding="utf-8") as f:
            f.write("\n".join(csv_lines))

        # Save status.json
        now = datetime.now(BD_TZ)
        status = {
            "last_updated": now.isoformat(),
            "last_updated_unix": int(now.timestamp()),
            "api_url": api_url,
            "app_version": app_config.get("app_versions"),
            "telegram": app_config.get("telegram_url"),
            "stats": {
                "total_events": len(events),
                "total_streams": len(verified),
                "verified_ok": ok_count,
                "verified_failed": fail_count,
            },
            "note": "Events only — no channels/categories included",
            "verification_rate": f"{(ok_count / len(verified) * 100):.1f}%" if verified else "0%",
            "run_duration_seconds": round(time.time() - start_time, 1),
            "raw_playlist_urls": {
                "hls_only_verified": "output/playztv_hls_only.m3u",
                "hls_only_all": "output/playztv_hls_all.m3u",
                "master_verified": "output/playztv_master.m3u",
                "live_verified": "output/playztv_live.m3u",
                "live_all": "output/playztv_live_all.m3u",
                "upcoming_verified": "output/playztv_upcoming.m3u",
                "upcoming_all": "output/playztv_upcoming_all.m3u",
            },
            "github_raw_base": (
                "https://raw.githubusercontent.com/"
                f"{os.environ.get('GITHUB_REPOSITORY', 'Aarmotay/playztv-playlist')}"
                "/main/output/"
            ),
        }
        with open(os.path.join(OUTPUT_DIR, "status.json"), "w") as f:
            json.dump(status, f, indent=2)

        # Print summary
        live_count = sum(1 for e in events if get_event_status(e, now)[2])
        upcoming_count = sum(1 for e in events if get_event_status(e, now)[3])
        finished_count = len(events) - live_count - upcoming_count

        print(f"\n{'='*65}")
        print("SUMMARY")
        print(f"{'='*65}")
        print(f"  Events:    {len(events)} total")
        print(f"             🔴 Live: {live_count} | ⏰ Upcoming: {upcoming_count} | ✓ Finished: {finished_count}")
        print(f"  Streams:   {len(verified)} total | ✓ {ok_count} OK | ✗ {fail_count} failed")
        print(f"  Verification rate: {(ok_count / len(verified) * 100):.1f}%" if verified else "  Verification rate: N/A")
        print(f"  Run time:  {round(time.time() - start_time, 1)}s")
        print(f"\n  Generated playlists in {OUTPUT_DIR}/:")
        for fname in ["playztv_hls_only.m3u", "playztv_hls_all.m3u", "playztv_master.m3u", "playztv_live.m3u", "playztv_live_all.m3u", "playztv_upcoming.m3u", "playztv_upcoming_all.m3u", "status.json", "events.json", "playztv_streams.csv"]:
            fpath = os.path.join(OUTPUT_DIR, fname)
            if os.path.exists(fpath):
                print(f"    {fname}: {os.path.getsize(fpath)} bytes")
        print("\n  Next: commit & push to GitHub. Workflow runs hourly.")
        return 0

    except Exception as e:
        import traceback
        print(f"\n❌ FATAL ERROR: {e}")
        traceback.print_exc()
        with open(os.path.join(OUTPUT_DIR, "status.json"), "w") as f:
            json.dump({
                "last_updated": datetime.now(BD_TZ).isoformat(),
                "error": str(e),
                "traceback": traceback.format_exc(),
            }, f, indent=2)
        return 1


if __name__ == "__main__":
    sys.exit(main())
