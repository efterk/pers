#!/usr/bin/env python3
"""Finish an XMLTV guide: add the channels that only the broadcasters list.

Usage:  python extra_epg.py 0.xml epg.xml    new guide from build_epg.py -> 0.xml
        python extra_epg.py 0.xml            only refresh the channels below

Channels in CHANNELS are read from the broadcasters' own schedule pages. If a
source fails, a channel keeps the listings it already had in 0.xml. Needs
Python 3.9+ (on Windows also: pip install tzdata).
"""
import html, json, re, sys, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

TARGET = ZoneInfo("Europe/Amsterdam")   # guide times are written in this zone
NO_INFO = "No information"
CHUNK = timedelta(hours=3)              # length of filler blocks
MIN_DAYS = 7                            # filler reaches at least this far ahead
DEFAULT_LEN = timedelta(hours=1)        # last item before a gap, end unknown
SMALL_GAP = timedelta(minutes=15)       # shorter gaps are closed


def fetch(url, data=None):
    headers = {"User-Agent": "Mozilla/5.0 (personal XMLTV guide builder)"}
    if data is not None:
        data = urllib.parse.urlencode(data).encode()
        headers["X-Requested-With"] = "XMLHttpRequest"
    with urllib.request.urlopen(urllib.request.Request(url, data, headers), timeout=60) as r:
        return r.read().decode("utf-8", "replace")


def text(s):
    s = re.sub(r"<br\s*/?>", "\n", s or "")
    s = html.unescape(re.sub(r"<[^>]+>", " ", s))
    return re.sub(r" *\n\s*", "\n", re.sub(r"[ \t\r\xa0]+", " ", s)).strip()


def prog(start, end, title, desc="", sub="", icon="", lang=""):
    return dict(start=start, end=end, title=text(title), desc=text(desc),
                sub=text(sub), icon=icon, lang=lang)


def roll(day, hhmm, prev):
    """Local time on `day`; moves to the next day once the clock passes midnight."""
    t = datetime.combine(day, datetime.strptime(hhmm, "%H:%M").time(), prev.tzinfo)
    return t + timedelta(days=1) if t < prev - timedelta(hours=6) else t


# ---- one reader per site -------------------------------------------------

def cctv15(today):
    out = []
    for i in range(-1, 8):
        d = (today + timedelta(days=i)).strftime("%Y%m%d")
        data = json.loads(fetch("https://api.cntv.cn/epg/getEpgInfoByChannelNew"
                                f"?c=cctv15&serviceId=tvcctv&d={d}&t=json")).get("data") or {}
        for p in (data.get("cctv15") or {}).get("list") or []:
            s, e = (datetime.fromtimestamp(p[k], timezone.utc) for k in ("startTime", "endTime"))
            if e.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%H:%M") == "23:59":
                e = None                                   # cut off at midnight, really runs on
            out.append(prog(s, e, p["title"], lang="zh"))
    return out


def lrt_lituanica(today):
    tz, out = ZoneInfo("Europe/Vilnius"), []
    page = fetch("https://www.lrt.lt/programa")
    for block in page.split('data-match-key="')[1:]:
        if not block.startswith("lituanica"):
            continue
        for m in re.finditer(r'id="start(\d{12})"(.*?)(?=id="start\d{12}"|$)', block, re.S):
            title = re.search(r'__title">(.*?)</h5>', m[2], re.S)
            desc = re.search(r'__description">(.*?)</div>', m[2], re.S)
            if title and text(title[1]):
                s = datetime.strptime(m[1], "%Y%m%d%H%M").replace(tzinfo=tz)
                out.append(prog(s, None, title[1], desc[1] if desc else "", lang="lt"))
    return out


def moldova1(today):
    tz, out = ZoneInfo("Europe/Chisinau"), []
    local = datetime.now(tz).date() if today is None else today
    monday = local - timedelta(days=local.weekday())       # the site shows one Mon-Sun week
    for n in range(1, 8):
        reply = json.loads(fetch("https://trm.md/index.php?ajaxCall=Programs/ajaxUpdateProgramsLst",
                                 {"data": json.dumps({"args": {"day": n, "broadcastId": "1516"}})}))
        reply = reply.values() if isinstance(reply, dict) else reply
        block = "".join(x.get("html") or "" for x in reply)
        day = monday + timedelta(days=n - 1)
        midnight = datetime.combine(day, datetime.min.time(), tz)
        items = []
        for a, b, title in re.findall(r'class="date">\s*(\d\d:\d\d) - (\d\d:\d\d)\s*</p>.*?<h4[^>]*>(.*?)</h4>',
                                      block, re.S):
            s = roll(day, a, midnight)
            items.append(prog(s, roll(day, b, s), title, lang="ro"))
        # Some days hold two versions of the schedule: follow the first unbroken one.
        chosen = []
        while items:
            cur = chosen[-1]["end"] if chosen else items[0]["start"]
            nxt = next((p for p in items if p["start"] == cur), None) or \
                next((p for p in items if p["start"] > cur), None)
            if not nxt:
                break
            items = items[items.index(nxt) + 1:]
            if nxt["title"].upper() == "PUBLICITATE" and chosen:
                chosen[-1]["end"] = nxt["end"]             # ad break: part of the programme
            elif chosen and chosen[-1]["title"] == nxt["title"] and chosen[-1]["end"] == nxt["start"]:
                chosen[-1]["end"] = nxt["end"]             # same programme after the break
            else:
                chosen.append(nxt)
        out += chosen
    return out


_ruv = {}

def ruv(channel, today):
    out = []
    for i in range(14):
        d = str(today + timedelta(days=i))
        if d not in _ruv:                                  # one page holds both channels
            page = fetch(f"https://www.ruv.is/sjonvarp/dagskra/ruv/{d}")
            m = re.search(r"window\.__APOLLO_STATE__ = (\{.*?\});?\s*</script>", page, re.S)
            if not m:
                raise ValueError(f"no schedule data on the page for {d}")
            _ruv[d] = json.loads(m[1])
        state = _ruv[d]
        for key, val in state["ROOT_QUERY"].items():
            if not key.startswith("Schedule("):
                continue
            args = json.loads(key[len("Schedule("):-1])
            if (args["channel"], args["date"]) != (channel, d):
                continue
            items = []
            for ref in val["events"]:
                p = state[ref["__ref"]]
                s = datetime.fromisoformat(p["start_time"]).replace(tzinfo=ZoneInfo("Atlantic/Reykjavik"))
                sub = p.get("subtitle") or p.get("original_title") or ""
                items.append(prog(s, roll(s.date(), p["end_time_friendly"], s), p["title"],
                                  p.get("description"), sub, p.get("image") or "", "is"))
            # "KrakkaRÚV" is only the heading of the children's block
            out += [p for n, p in enumerate(items) if not (
                p["title"] == "KrakkaRÚV" and n + 1 < len(items)
                and items[n + 1]["start"] - p["start"] <= timedelta(minutes=2))]
    return out


def kvf1(today):
    tz, out = ZoneInfo("Atlantic/Faroe"), []
    for i in range(-1, 8):
        day = today + timedelta(days=i)
        page = fetch(f"https://kvf.fo/nskra/sv?date={day}")
        prev = datetime.combine(day, datetime.min.time(), tz)
        for row in page.split('<div class="views-row')[1:]:
            t = re.search(r'<div class="s-[\w -]+">\s*(\d\d:\d\d)', row)
            title = re.search(r'class="s-heiti">(.*?)</div>', row, re.S)
            if not (t and title):
                continue
            sub = re.search(r'class="s-subtitle">(.*?)</div>', row, re.S)
            desc = re.search(r'class="s-text">(.*?)</div>', row, re.S)
            prev = roll(day, t[1], prev)
            p = prog(prev, None, title[1], desc[1] if desc else "",
                     re.sub(r"^\s*-\s*", "", sub[1]) if sub else "", lang="fo")
            if p["title"].startswith("Veðrið"):
                p["end"] = prev + timedelta(minutes=5)     # weather, usually closes the evening
            out.append(p)
    return out


def kctv(today):
    tz, out = ZoneInfo("Asia/Pyongyang"), []
    for i in range(-1, MIN_DAYS + 1):
        base = datetime.combine(today + timedelta(days=i), datetime.min.time(), tz)
        on, off = base + timedelta(hours=9), base + timedelta(hours=22, minutes=30)
        out += filler(on, off, "Broadcasting time")
        out += filler(off, on + timedelta(days=1), "No broadcast")
    return out


CHANNELS = {   # display name in the guide: reader (None = no official source)
    "CCTV-15": cctv15,
    "ERT Kids": None,
    "GPB 1TV": None,
    "KCTV DPRK": kctv,
    "LRT Lituanica": lrt_lituanica,
    "M1 Moldova": moldova1,
    "RTL 102.5 Disco": None,
    "RÚV1": lambda today: ruv("ruv", today),
    "RÚV2": lambda today: ruv("ruv2", today),
    "KVF1": kvf1,
}
NO_CARRY = {"H1 Sat"}      # earlier listings were another channel's (domestic Armenia 1): never keep them
OUTDATED = {"pbs-wedq"}   # ids in the first guide whose listings were another channel's (WEDU)


# ---- shared clean-up and output -------------------------------------------

def filler(start, end, title=NO_INFO):
    out = []
    while start < end:
        stop = min(start + CHUNK, end)
        out.append(prog(start, stop, title, lang="en"))
        start = stop
    return out


def tidy(items, begin):
    """Sort, remove overlaps, fill gaps, and drop what ended before `begin`."""
    items = [dict(p, start=p["start"].astimezone(timezone.utc),
                  end=p["end"] and p["end"].astimezone(timezone.utc)) for p in items]
    items.sort(key=lambda p: p["start"])
    out, pos = [], begin
    for i, p in enumerate(items):
        nxt = items[i + 1]["start"] if i + 1 < len(items) else None
        if nxt == p["start"]:
            continue
        end = p["end"]
        if p["title"] == "Dagskrárlok":                    # RÚV's own "end of broadcast"
            end = nxt or p["start"] + DEFAULT_LEN
        if end is None:
            end = nxt if nxt and nxt - p["start"] <= timedelta(hours=4) else p["start"] + DEFAULT_LEN
        if nxt and (end > nxt or nxt - end <= SMALL_GAP):
            end = nxt
        if end <= begin or end <= p["start"]:
            continue
        if out and p["start"] - pos <= SMALL_GAP:
            out[-1]["end"] = p["start"]
        elif p["start"] > pos:
            out += filler(pos, p["start"])
        out.append(dict(p, end=end))
        pos = end
    return out + filler(pos, begin + timedelta(days=MIN_DAYS))


def to_xml(cid, p):
    esc = lambda s: html.escape(re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", s))
    stamp = lambda t: t.astimezone(TARGET).strftime("%Y%m%d%H%M%S %z")
    lang = f' lang="{p["lang"]}"' if p["lang"] else ""
    x = [f'  <programme start="{stamp(p["start"])}" stop="{stamp(p["end"])}" channel="{esc(cid)}">',
         f'    <title{lang}>{esc(p["title"])}</title>']
    if p["sub"] and p["sub"] != p["title"]:
        x.append(f'    <sub-title{lang}>{esc(p["sub"])}</sub-title>')
    if p["desc"]:
        x.append(f'    <desc{lang}>{esc(p["desc"])}</desc>')
    if p["icon"]:
        x.append(f'    <icon src="{esc(p["icon"])}" />')
    return "\n".join(x + ["  </programme>"])


PROGRAMME = re.compile(r"[ \t]*<programme\b([^>]*?)(?:/>|>.*?</programme>)", re.S)

def read_guide(path):
    """-> text before the programmes, {channel name: id}, {id: [programme xml]}"""
    with open(path, encoding="utf-8") as f:
        guide = f.read()
    first = PROGRAMME.search(guide)
    head = guide[:first.start() if first else guide.rindex("</tv>")]
    ids = {html.unescape(n): i for i, n in
           re.findall(r'<channel id="([^"]*)">\s*<display-name[^>]*>([^<]*)<', head)}
    progs = {i: [] for i in ids.values()}
    for m in PROGRAMME.finditer(guide):
        cid = re.search(r'\bchannel="([^"]*)"', m[1])
        if cid and cid[1] in progs:
            progs[cid[1]].append(m[0].rstrip())
    return head.rstrip(), ids, progs


def fix_accents(x):
    """Some feeds lose a backslash and write "Prau00e7a" for "Praça"; repair the visible text."""
    letter = lambda m: html.escape(chr(int(m[1], 16)), quote=False)
    return re.sub(r">[^<]+<", lambda t: re.sub(r"u(00[a-f][0-9a-f]|01[0-7][0-9a-f])", letter, t[0]), x)


def stop_time(x):
    return datetime.strptime(re.search(r'\bstop="([^"]*)"', x)[1], "%Y%m%d%H%M%S %z")


def upcoming(progs, now):
    """The programmes with real listings that have not finished yet."""
    return [x for x in progs if f">{NO_INFO}</title>" not in x and 'stop="' in x and stop_time(x) > now]


def main(path, base=None):
    head, ids, progs = read_guide(base or path)
    progs = {i: [fix_accents(x) for x in xs] for i, xs in progs.items()}
    _, old_ids, old_progs = read_guide(path)
    now = datetime.now(timezone.utc)
    today = now.astimezone(TARGET).date()
    begin = datetime.combine(today, datetime.min.time(), TARGET).astimezone(timezone.utc)
    end = begin + timedelta(days=MIN_DAYS)

    def previous(name):
        """This channel's listings from the last guide, under its current id."""
        old = old_ids.get(name)
        kept = [] if old in OUTDATED or name in NO_CARRY else upcoming(old_progs.get(old, []), now)
        if not kept:
            return []
        cid = ids[name]
        kept = [re.sub(r'\bchannel="[^"]*"', lambda _: f'channel="{cid}"', x, count=1) for x in kept]
        return kept + [to_xml(html.unescape(cid), p) for p in filler(max(map(stop_time, kept)), end)]

    kept_old, empty = [], []
    for name, cid in ids.items():
        reader = CHANNELS.get(name)
        if reader:
            try:
                items = reader(today)
                if not any(p["start"] >= begin for p in items):
                    raise ValueError("the site returned no upcoming programmes")
                items = tidy(items, begin)
                progs[cid] = [to_xml(html.unescape(cid), p) for p in items]
                until = max(p["end"] for p in items if p["title"] != NO_INFO).astimezone(TARGET)
                print(f"{name}: OK, listings until {until:%d %b %H:%M}")
                continue
            except Exception as e:
                print(f"{name}: official site FAILED ({type(e).__name__}: {e})")
                progs[cid] = previous(name) or progs[cid]
                kept_old.append(name)
        elif not upcoming(progs[cid], now):
            older = previous(name)
            if older:
                progs[cid] = older
                kept_old.append(name)
        if not upcoming(progs[cid], now):
            progs[cid] = [to_xml(html.unescape(cid), p) for p in filler(begin, end)]
            empty.append(name)

    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join([head] + [x for cid in ids.values() for x in progs[cid]]) + "\n</tv>\n")
    print(f"{len(ids) - len(empty)} of {len(ids)} channels have listings")
    print("No listings:", ", ".join(empty) or "none")
    if kept_old:
        print("::warning::Could not refresh, kept earlier listings: " + ", ".join(kept_old))


if __name__ == "__main__":
    main(*(sys.argv[1:3] or ["0.xml"]))
