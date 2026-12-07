#!/usr/bin/env python3
"""Build a curated IPTV playlist plus a matching, trimmed XMLTV guide.

Reads channels.conf, picks the best working stream per channel from the
iptv-org country playlists, and writes
  <out>/dach.m3u      playlist, tvg-id == guide channel id, url-tvg header set
  <out>/dach-epg.xml  guide for exactly these channels, a few days only

Standard library only. Run daily (stream URLs and guide data both go stale).
"""
import argparse
import concurrent.futures
import hashlib
import json
import shlex
import subprocess
import html
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

PLAYLIST_URL = "https://iptv-org.github.io/iptv/countries/{cc}.m3u"
EPG_URL = "https://iptv-epg.org/files/epg-{cc}.xml"
LANGUAGE_URL = "https://iptv-org.github.io/iptv/languages/{lang}.m3u"
COUNTRIES = ("ch", "de", "at")
# Further public lists. Their streams compete with the iptv-org ones for every
# channel they share. A list with a category map also adds its own channels
# (German-language list); without one it only supplies alternative streams.
KODINERDS_GROUPS = {
    "Vollprogramm": "Weitere Sender", "Spartenprogramm": "Weitere Sender",
    "Regional": "Regional", "Lokal": "Regional", "Nachrichten": "Nachrichten",
    "Musik": "Musik", "Sport": "Sport", "Kinder": "Kinder", "Extra": "Event-Kanäle",
    "Religion": "Religion", "Teleshopping": "Shopping",
}
EXTRA_PLAYLISTS = (
    ("https://raw.githubusercontent.com/jnk22/kodinerds-iptv/master/iptv/kodi/kodi_tv.m3u",
     KODINERDS_GROUPS),
    ("https://raw.githubusercontent.com/Free-TV/IPTV/master/playlists/playlist_germany.m3u8", None),
    ("https://raw.githubusercontent.com/Free-TV/IPTV/master/playlists/playlist_switzerland.m3u8", None),
    ("https://raw.githubusercontent.com/Free-TV/IPTV/master/playlists/playlist_austria.m3u8", None),
)
# Categories for channels taken over automatically (--auto-lang), keyed by the
# first group-title of the source playlist, in the order they appear on the TV.
AUTO_GROUPS = {
    "Serien & Unterhaltung": ("Series", "Comedy", "Entertainment", "Animation", "Family", "Classic"),
    "Filme": ("Movies",),
    "Doku & Wissen": ("Documentary", "Education", "Culture", "Cooking", "Lifestyle", "Travel",
                      "Outdoor", "Science", "Weather", "Auto", "Business"),
    "Kinder": ("Kids",),
    "Sport": ("Sports",),
    "Musik": ("Music",),
    "Nachrichten": ("News", "Legislative"),
    "Regional": ("General",),
    "Event-Kanäle": (),
    "Weitere Sender": ("Undefined",),
    "Shopping": ("Shop",),
    "Religion": ("Religious",),
}
UA = "Mozilla/5.0 (X11; Linux x86_64) dach-playlist-builder"
ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')


def fetch(url, timeout=120, limit=None, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(limit) if limit else r.read()


def read_config(path):
    """Lines: Category | Display name | playlist id base | guide id (optional)."""
    wanted, skip = [], {"groups": set(), "ids": set()}
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            if line.startswith("!"):
                # "!group Name" or "!id playlist-id": leave these out of --auto-lang.
                kind, _, value = line[1:].strip().partition(" ")
                if kind not in ("group", "id") or not value.strip():
                    sys.exit(f"{path}:{n}: expected '!group <category>' or '!id <playlist-id>'")
                skip[kind + "s"].add(value.strip().lower())
                continue
            parts = [p.strip() for p in line.split("|")]
            if len(parts) < 3 or not all(parts[:3]):
                sys.exit(f"{path}:{n}: expected 'Category | Name | playlist-id [| guide-id]'")
            wanted.append({
                "group": parts[0], "name": parts[1], "pid": parts[2],
                "epg": parts[3] if len(parts) > 3 and parts[3] else parts[2],
            })
    return wanted, skip


def parse_playlist(text):
    """Yield dicts with attrs, title, extra option lines and the stream URL."""
    entry = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#EXTINF"):
            attrs = dict(ATTR_RE.findall(line))
            # The title follows the last comma outside the quoted attributes.
            title = ATTR_RE.sub("", line).rsplit(",", 1)[-1].strip()
            entry = {"attrs": attrs, "title": title, "opts": []}
        elif entry is not None and line.startswith("#"):
            entry["opts"].append(line)
        elif entry is not None and line:
            entry["url"] = line
            yield entry
            entry = None


def score(entry):
    """Higher is better: no warning tags first, then resolution.

    The resolution measured by alive() counts before the one the title claims.
    """
    title = entry["title"]
    penalty = 0
    if "[Geo-blocked]" in title or "\u24bc" in title:
        penalty += 2
    if "[Not 24/7]" in title:
        penalty += 1
    res = re.search(r"\((\d{3,4})p\)", title)
    return (-penalty, entry.get("height") or (int(res.group(1)) if res else 0))


def alive(entry):
    """True when the stream URL answers with something that looks like media.

    Stores the highest resolution a master playlist offers in entry["height"].
    """
    headers = stream_headers(entry)
    try:
        body = fetch(entry["url"], timeout=10, limit=32768, headers=headers)
    except Exception:
        return False
    head = body.lstrip()[:200]
    if head.startswith(b"<!DOCTYPE html") or head.startswith(b"<html"):
        return False
    heights = [int(h) for h in re.findall(rb"RESOLUTION=\d+x(\d+)", body)]
    if heights:
        entry["height"] = max(heights)
    # Audio as a separate track without codec information (Pluto TV): the TV
    # app plays such a stream without sound.
    if re.search(rb"#EXT-X-MEDIA:[^\n]*TYPE=AUDIO[^\n]*URI=", body) and b"CODECS=" not in body:
        entry["split_audio"] = True
    return len(body) > 0


def mirror_logo(url, out_dir, base_url):
    """Copy a logo next to the playlist once and return its new address.

    Image hosts such as imgur refuse the requests a TV web app makes, so the
    logos are served from the same place as the playlist. On failure the
    original address stays.
    """
    ext = os.path.splitext(url.split("?")[0])[1].lower()
    if ext not in (".png", ".jpg", ".jpeg", ".svg", ".webp", ".gif"):
        ext = ".png"
    name = hashlib.sha1(url.encode()).hexdigest()[:16] + ext
    path = os.path.join(out_dir, "logos", name)
    if not os.path.exists(path):
        try:
            data = fetch(url, timeout=15, limit=2_000_000, headers={
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                              "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"})
            if len(data) < 100 or data.lstrip()[:15].lower().startswith((b"<!doctype html", b"<html")):
                return url
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path + ".tmp", "wb") as f:
                f.write(data)
            os.replace(path + ".tmp", path)
        except Exception:
            return url
    return f"{base_url}/logos/{name}"


def stream_headers(entry):
    """Request headers a playlist entry asks for."""
    headers = {}
    for opt in entry["opts"]:
        m = re.match(r"#EXTVLCOPT:http-(user-agent|referrer)=(.*)", opt)
        if m:
            headers["User-Agent" if m.group(1) == "user-agent" else "Referer"] = m.group(2)
    if entry["attrs"].get("http-user-agent"):
        headers["User-Agent"] = entry["attrs"]["http-user-agent"]
    if entry["attrs"].get("http-referrer"):
        headers["Referer"] = entry["attrs"]["http-referrer"]
    return headers


def ffmpeg_input(entry):
    """ffmpeg arguments that open the stream of a playlist entry."""
    headers = stream_headers(entry)
    args = []
    if "User-Agent" in headers:
        args += ["-user_agent", headers["User-Agent"]]
    if "Referer" in headers:
        args += ["-referer", headers["Referer"]]
    return args + ["-i", entry["url"]]


def probe_interlace(entry, ffmpeg):
    """Decode a few seconds and count frames that show interlacing combs.

    A stream whose frames are flagged as interlaced is left alone, the TV
    deinterlaces that itself. The trouble is interlaced video encoded as if it
    were progressive.
    """
    cmd = shlex.split(ffmpeg) + ["-nostdin", "-hide_banner", "-t", "30"] + ffmpeg_input(entry) + [
        "-an", "-vf", "idet", "-f", "null", "-"]
    try:
        err = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=120).stderr
    except Exception:
        return None
    # ffmpeg prints the line twice, the first time with zeros.
    counts = re.findall(r"Multi frame detection: TFF:\s*(\d+) BFF:\s*(\d+) Progressive:\s*(\d+)", err)
    video = re.search(r"Stream #0[^\n]*Video:[^\n]*", err)
    if not counts or not video:
        return None
    tff, bff, progressive = (int(n) for n in counts[-1])
    combed, total = tff + bff, tff + bff + progressive
    if not total:
        return None
    size = re.search(r"\b\d{3,4}x(\d{3,4})\b", video.group(0))
    return {
        "combed": combed, "frames": total,
        "flagged": bool(re.search(r"(?:top|bottom)(?: coded)? first", video.group(0))),
        "height": int(size.group(1)) if size else 0,
    }


def find_interlaced(selected, ffmpeg, cache_path):
    """Mark the entries whose stream needs deinterlacing with entry["deint"]."""
    try:
        with open(cache_path, encoding="utf-8") as f:
            cache = json.load(f)
    except (OSError, ValueError):
        cache = {}
    now = time.time()

    def fresh(entry):
        hit = cache.get(entry["url"])
        if not hit:
            return False
        # Combing comes and goes with the programme: a hit stays for a month,
        # SD streams without one are tested on every run, HD ones weekly.
        if hit["bad"]:
            return now - hit["t"] < 30 * 86400
        return hit["height"] > 576 and now - hit["t"] < 7 * 86400

    # Streams with several quality levels are left alone: those are the
    # broadcasters' own adaptive streams, and relaying would cost that.
    single = [c for _, c in selected if "height" not in c]
    todo = [c for c in single if not fresh(c)]
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        for c, r in zip(todo, pool.map(lambda c: probe_interlace(c, ffmpeg), todo)):
            if r is None:
                continue
            old = cache.get(c["url"])
            bad = (not r["flagged"] and r["frames"] >= 50
                   and r["combed"] >= r["frames"] * 0.1)
            if not bad and old and old["bad"] and now - old["t"] < 30 * 86400:
                continue
            cache[c["url"]] = {"bad": bad, "height": r["height"], "t": now}
    host = lambda url: url.split("/")[2] if url.count("/") >= 2 else url
    # A provider that does this to three channels does it to all of them,
    # it only does not show in every sample.
    hits = {}
    for c in single:
        if cache.get(c["url"], {}).get("bad"):
            hits[host(c["url"])] = hits.get(host(c["url"]), 0) + 1
    bad_hosts = {h for h, n in hits.items() if n >= 3}
    count = 0
    for c in single:
        hit = cache.get(c["url"])
        if hit and (hit["bad"] or host(c["url"]) in bad_hosts):
            c["deint"] = hit["height"]
            count += 1
    os.makedirs(os.path.dirname(cache_path), exist_ok=True)
    write_atomic(cache_path, json.dumps(cache, indent=1))
    return count


def read_home_report(path):
    """Stream URL -> reachable from the TV, from the report tv-home-check.sh uploads.

    Only a refusal (HTTP 4xx) counts as blocked, a timeout proves nothing.
    """
    try:
        if time.time() - os.path.getmtime(path) > 30 * 86400:
            return {}
        with open(path, encoding="utf-8", errors="replace") as f:
            rows = [line.split(None, 1) for line in f]
    except OSError:
        return {}
    home = {}
    for row in rows:
        if len(row) == 2 and row[0].isdigit():
            code = int(row[0])
            if 200 <= code < 300 or 400 <= code < 500:
                home[row[1].strip()] = code < 300
    return home


def deint_config(selected, prefix):
    """MediaMTX configuration: one on-demand ffmpeg per relayed stream.

    Streams marked "deint" are deinterlaced and re-encoded, streams marked
    "relay" (blocked at home) are passed on as they are.
    """
    lines = [
        "# Written by build_dach.py, do not edit.",
        "logLevel: info", "rtmp: no", "webrtc: no", "srt: no",
        "hls: yes", "hlsAddress: :8888", "hlsVariant: mpegts",
        "hlsSegmentCount: 7", "hlsSegmentDuration: 2s", "hlsAlwaysRemux: no",
        "paths:",
    ]
    for w, c in selected:
        if "deint" not in c and not c.get("relay"):
            continue
        cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", "-reconnect", "1",
               "-reconnect_streamed", "1", "-reconnect_delay_max", "5"] + ffmpeg_input(c)
        if "deint" in c:
            rate = "4M" if c["deint"] <= 576 else "8M"
            cmd += ["-vf", "bwdif=mode=send_frame:parity=auto:deint=all",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-maxrate", rate,
                    "-bufsize", rate, "-g", "50", "-c:a", "aac", "-b:a", "128k"]
        else:
            # The picture is passed on untouched; AAC from MPEG-TS has to be
            # encoded again to fit into RTSP.
            # Without -map ffmpeg takes the best quality level on its own.
            cmd += ["-c:v", "copy", "-c:a", "aac", "-b:a", "160k"]
        cmd += ["-f", "rtsp", "-rtsp_transport", "tcp"]
        command = " ".join(shlex.quote(a) for a in cmd) + " rtsp://localhost:8554/$MTX_PATH"
        lines += [
            f"  {json.dumps(prefix + '/' + c['slug'])}:",
            f"    runOnDemand: {json.dumps(command)}",
            "    runOnDemandRestart: yes",
            "    runOnDemandStartTimeout: 25s",
            "    runOnDemandCloseAfter: 20s",
        ]
    return "\n".join(lines) + "\n"


def clean_title(title):
    """'ZDFneo (1080p) [Geo-blocked]' -> 'ZDFneo'."""
    title = re.sub(r"\s*\[[^\]]*\]", "", title)
    title = re.sub(r"\s*\((?:\d{3,4}p|Germany)\)", "", title)
    title = re.sub(r"[\u24b6-\u24e9]", "", title)
    return title.strip()


def name_key(name):
    """'Das Erste HD' and 'Das Erste' compare equal."""
    name = re.sub(r"\([^)]*\)", "", clean_title(name).lower())
    name = re.sub(r"\b(?:hd|fhd|uhd|sd)\b", "", name)
    return re.sub(r"[^a-z0-9äöü+]", "", name)


def add_extra(wanted, by_id, skip):
    """Attach the streams of EXTRA_PLAYLISTS to known channels, add new ones."""
    wanted = list(wanted)
    pids = {w["pid"].lower() for w in wanted}
    names = {}
    for w in wanted:
        names.setdefault(name_key(w["name"]), w["pid"].lower())
    urls = {}
    for pid, entries in by_id.items():
        for e in entries:
            names.setdefault(name_key(e["title"]), pid)
            urls.setdefault(e["url"], pid)
    order = list(AUTO_GROUPS)
    new = []
    for url, groups in EXTRA_PLAYLISTS:
        try:
            entries = list(parse_playlist(fetch(url).decode("utf-8", "replace")))
        except Exception as exc:
            print(f"extra list skipped ({exc}): {url}", file=sys.stderr)
            continue
        for e in entries:
            guide = e["attrs"].get("tvg-id", "").split("@")[0]
            raw = guide.lower()
            key = name_key(e["title"])
            if not key:
                continue
            pid = raw if raw and (raw in by_id or raw in pids) else None
            pid = pid or urls.get(e["url"]) or names.get(key)
            if pid is None:
                group = (groups or {}).get(e["attrs"].get("group-title", "").split(";")[0])
                pid = raw or key
                if not group or pid in skip["ids"] or group.lower() in skip["groups"]:
                    continue
                name = re.sub(r"\s+(?:HD|FHD|UHD)$", "", clean_title(e["title"]))
                new.append({"group": group, "name": name, "pid": pid, "epg": guide or pid})
                pids.add(pid)
                names[key] = pid
            urls.setdefault(e["url"], pid)
            by_id.setdefault(pid, []).append(e)
    new.sort(key=lambda w: (order.index(w["group"]), w["name"].lower()))
    return wanted + new


def auto_channels(entries, known, skip):
    """Config-style entries for every listed channel that the config lacks."""
    group_of = {src: name for name, srcs in AUTO_GROUPS.items() for src in srcs}
    order = list(AUTO_GROUPS)
    found = {}
    for e in entries:
        raw = e["attrs"].get("tvg-id", "").split("@")[0]
        if not raw or raw.lower() in known or raw.lower() in found:
            continue
        source_group = e["attrs"].get("group-title", "Undefined").split(";")[0]
        group = group_of.get(source_group, "Weitere Sender")
        if raw.lower() in skip["ids"] or group.lower() in skip["groups"]:
            continue
        found[raw.lower()] = {
            "group": group,
            "name": clean_title(e["title"]), "pid": raw, "epg": raw,
        }
    return sorted(found.values(), key=lambda w: (order.index(w["group"]), w["name"].lower()))


def build_playlist(wanted, base_url, check, auto_lang=None, skip=None, out_dir=None, extra=False,
                   deint=None, home_report=None):
    by_id = {}
    sources = [PLAYLIST_URL.format(cc=cc) for cc in COUNTRIES]
    if auto_lang:
        sources.append(LANGUAGE_URL.format(lang=auto_lang))
    for url in sources:
        entries = list(parse_playlist(fetch(url).decode("utf-8", "replace")))
        for e in entries:
            pid = e["attrs"].get("tvg-id", "").split("@")[0].lower()
            if pid:
                by_id.setdefault(pid, []).append(e)
        if auto_lang and url == sources[-1]:
            wanted = wanted + auto_channels(
                entries, {w["pid"].lower() for w in wanted}, skip or {"groups": set(), "ids": set()})
    if extra:
        wanted = add_extra(wanted, by_id, skip or {"groups": set(), "ids": set()})

    picks, missing, dead = [], [], []
    for w in wanted:
        cands = sorted(by_id.get(w["pid"].lower(), []), key=score, reverse=True)
        # The same stream is often listed in several country playlists.
        seen, uniq = set(), []
        for c in cands:
            if c["url"] not in seen:
                seen.add(c["url"])
                uniq.append(c)
        if not uniq:
            missing.append(w["name"])
        picks.append((w, uniq))

    if check:
        flat = [c for _, cands in picks for c in cands]
        with concurrent.futures.ThreadPoolExecutor(16) as pool:
            for c, ok in zip(flat, pool.map(alive, flat)):
                c["alive"] = ok

    # A stream the TV cannot reach comes last, however good it looks from here.
    # One that only the TV can reach counts as working and is played directly.
    home = read_home_report(home_report) if home_report else {}
    selected, to_check = [], []
    for w, cands in picks:
        live = sorted((c for c in cands if c.get("alive", True)
                       or (home.get(c["url"]) and re.search(r"\.(?:m3u8|mpd|ts)\b", c["url"]))),
                      key=lambda c: (home.get(c["url"]) is not False, score(c)), reverse=True)
        to_check += [c["url"] for c in cands if not stream_headers(c)]
        if live and deint and home.get(live[0]["url"]) is not False:
            # With a relay at hand, a blocked HD stream beats a reachable one
            # that is not known to be HD.
            best = max(live, key=score)
            if (home.get(best["url"]) is False and best.get("height", 0) >= 720
                    and live[0].get("height", 0) < 720):
                live.insert(0, best)
        if live:
            selected.append((w, dict(live[0])))
        elif cands:
            dead.append(w["name"])
    if out_dir:
        write_atomic(os.path.join(out_dir, "home-check.txt"),
                     "".join(u + "\n" for u in dict.fromkeys(to_check)))
    n_deint = n_relay = 0
    if deint:
        for w, c in selected:
            if home.get(c["url"]) is False or c.get("split_audio"):
                c["relay"] = True
                n_relay += 1
        # deint["url"] ends in the MediaMTX path prefix, e.g. https://host/live/<secret>.
        prefix = deint["url"].split("/", 3)[3].strip("/")
        for w, c in selected:
            c["slug"] = re.sub(r"[^a-z0-9]+", "", w["pid"].lower()) or hashlib.sha1(
                w["pid"].encode()).hexdigest()[:10]
        n_deint = find_interlaced(selected, deint["ffmpeg"], os.path.join(deint["dir"], "cache.json"))
        # MediaMTX reloads the file when it changes; leave it alone otherwise.
        config, config_path = deint_config(selected, prefix), os.path.join(deint["dir"], "mediamtx.yml")
        try:
            with open(config_path, encoding="utf-8") as f:
                unchanged = f.read() == config
        except OSError:
            unchanged = False
        if not unchanged:
            write_atomic(config_path, config)

    lines = [f'#EXTM3U url-tvg="{base_url}/dach-epg.xml"']
    chosen = []
    for w, c in selected:
        logo = c["attrs"].get("tvg-logo", "")
        if logo and out_dir:
            logo = mirror_logo(logo, out_dir, base_url)
        attrs = {
            "tvg-id": w["epg"], "tvg-name": w["name"],
            "tvg-logo": logo, "group-title": w["group"],
        }
        relayed = "deint" in c or c.get("relay")
        for k in ("http-user-agent", "http-referrer"):
            if c["attrs"].get(k) and not relayed:
                attrs[k] = c["attrs"][k]
        attr_text = " ".join(f'{k}="{v}"' for k, v in attrs.items() if v)
        lines.append(f'#EXTINF:-1 {attr_text},{w["name"]}')
        if relayed:
            lines.append(f'{deint["url"].rstrip("/")}/{c["slug"]}/index.m3u8')
        else:
            lines.extend(c["opts"])
            lines.append(c["url"])
        chosen.append(w)
    return "\n".join(lines) + "\n", chosen, missing, dead, (n_deint, n_relay)


def build_epg(chosen, days):
    """Copy channel and programme elements for the chosen guide ids only."""
    want = {html.unescape(w["epg"]).lower(): w for w in chosen}
    now = datetime.now(timezone.utc)
    lo = (now - timedelta(hours=6)).strftime("%Y%m%d%H%M%S")
    hi = (now + timedelta(days=days)).strftime("%Y%m%d%H%M%S")
    channels, programmes, found = [], [], set()
    for cc in COUNTRIES:
        try:
            text = fetch(EPG_URL.format(cc=cc), timeout=300).decode("utf-8", "replace")
        except Exception as e:
            print(f"guide {cc}: {e}", file=sys.stderr)
            continue
        # A channel can appear in several country files; the first one wins.
        local = {}
        for m in re.finditer(r'<channel id="([^"]*)">.*?</channel>', text, re.S):
            key = html.unescape(m.group(1)).lower()
            if key in want and key not in found:
                local[m.group(1)] = want[key]
                w = want[key]
                channels.append(
                    f'  <channel id="{html.escape(w["epg"], quote=True)}">'
                    f'<display-name>{html.escape(w["name"])}</display-name></channel>')
        for m in re.finditer(r'<programme ([^>]*)>(.*?)</programme>', text, re.S):
            head = m.group(1)
            ch = re.search(r'channel="([^"]*)"', head)
            if not ch or ch.group(1) not in local:
                continue
            start = re.search(r'start="(\d{14})', head)
            stop = re.search(r'stop="(\d{14})', head)
            if not start or start.group(1) > hi or (stop and stop.group(1) < lo):
                continue
            w = local[ch.group(1)]
            head = head.replace(ch.group(0), f'channel="{html.escape(w["epg"], quote=True)}"')
            programmes.append(f"  <programme {head}>{m.group(2)}</programme>")
        found.update(html.unescape(k).lower() for k in local)
    xml = ('<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="dach-playlist-builder">\n'
           + "\n".join(channels) + "\n" + "\n".join(programmes) + "\n</tv>\n")
    no_guide = [w["name"] for k, w in want.items() if k not in found]
    return xml, len(programmes), no_guide


def write_atomic(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--config", default=os.path.join(here, "channels.conf"))
    ap.add_argument("--out", default=os.path.join(here, "out"))
    ap.add_argument("--base-url", required=True, help="public URL the out directory is served at")
    ap.add_argument("--days", type=int, default=3, help="guide days to keep (default 3)")
    ap.add_argument("--no-check", action="store_true", help="skip the stream liveness check")
    ap.add_argument("--auto-lang", metavar="CODE",
                    help="also take every channel of this iptv-org language list (e.g. deu) "
                         "that channels.conf does not name, sorted into fixed categories")
    ap.add_argument("--extra", action="store_true",
                    help="also use the lists in EXTRA_PLAYLISTS (more streams and channels)")
    ap.add_argument("--deint-url", metavar="URL",
                    help="public URL of the MediaMTX relay including a secret path, e.g. "
                         "https://host/live/<secret>; streams with unflagged interlacing go through it")
    ap.add_argument("--home-report", metavar="FILE",
                    help="report uploaded by tv-home-check.sh: streams the TV cannot reach lose "
                         "against ones it can, or go through the relay if there is no other")
    ap.add_argument("--deint-dir", default=os.path.join(here, "deint"),
                    help="where mediamtx.yml and the detection cache are written")
    ap.add_argument("--ffmpeg", default="ffmpeg",
                    help="ffmpeg command for the detection, e.g. 'docker exec iptv-deint timeout -s KILL 100 ffmpeg'")
    args = ap.parse_args()

    started = time.time()
    wanted, skip = read_config(args.config)
    os.makedirs(args.out, exist_ok=True)
    deint = None
    if args.deint_url:
        deint = {"url": args.deint_url, "dir": args.deint_dir, "ffmpeg": args.ffmpeg}
    playlist, chosen, missing, dead, n_deint = build_playlist(
        wanted, args.base_url.rstrip("/"), not args.no_check, args.auto_lang, skip, args.out,
        args.extra, deint, args.home_report)
    if not chosen:
        sys.exit("no channel left; keeping the previous files")
    xml, n_prog, no_guide = build_epg(chosen, args.days)
    write_atomic(os.path.join(args.out, "dach.m3u"), playlist)
    if n_prog:
        write_atomic(os.path.join(args.out, "dach-epg.xml"), xml)
    else:
        print("guide: no programmes found; keeping the previous guide", file=sys.stderr)

    print(f"{datetime.now():%Y-%m-%d %H:%M} channels {len(chosen)} "
          f"({len(wanted)} from channels.conf), {len(chosen) - len(no_guide)} with guide, "
          f"programmes {n_prog}, guide {len(xml) // 1024} KiB, "
          f"{n_deint[0]} deinterlaced, {n_deint[1]} relayed, {time.time() - started:.0f} s")
    named = {w["name"] for w in wanted}
    for label, names in (("not in playlists", missing), ("no working stream", dead),
                         ("no guide data", no_guide)):
        mine = [n for n in names if n in named]
        if mine:
            print(f"  {label}: {', '.join(mine)}")
        if len(names) > len(mine):
            print(f"  {label} (auto): {len(names) - len(mine)} channels")


if __name__ == "__main__":
    main()
