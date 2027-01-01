#!/usr/bin/env python3
"""
build_epg.py - make a Jellyfin-ready playlist + XMLTV guide for the 0.m3u playlist.

What it does
  1. Downloads your playlist and writes jellyfin.m3u with clean, unique tvg-id's.
  2. Downloads the free guide feeds your channels need (epgshare01, plus GlobeTV's
     per-country files on GitHub for countries epgshare01 doesn't cover).
  3. Finds each channel in those feeds by name AND country, keeps only its
     programmes, fixes known time errors, removes duplicates/overlaps, renames
     them to your tvg-id's, and writes epg.xml.
  4. Writes epg_report.csv so you can see what matched (and to what).

Python 3.9+, standard library only. Run it once a day (the free feeds only
cover ~3-4 days ahead), e.g. cron:  15 5 * * *  python3 /path/build_epg.py

Fixing a wrong or missing match
  Look the channel up in epg_report.csv, find the right channel id in the feed,
  and pin it in PIN below, e.g.  "BBC One": "BBC.One.Lon.HD.uk".
"""
import csv, datetime as dt, gzip, os, re, sys, time, unicodedata, urllib.request
import xml.etree.ElementTree as ET

PLAYLIST_URL = os.environ.get("PLAYLIST_URL",      # GitHub sets this to its fresh local copy
    "https://raw.githubusercontent.com/efterk/pers/refs/heads/main/0.m3u")
EPGSHARE = "https://epgshare01.online/epgshare01/epg_ripper_{}.xml.gz"
GLOBETV = "https://raw.githubusercontent.com/globetvapp/epg/main/{0}/{1}{2}.xml"   # Folder/folder1.xml
GLOBETV_PARTS = 4                  # GlobeTV splits big countries into folder1..folderN
FALLBACK = "ALL_SOURCES1"          # big combined epgshare01 feed, used only for leftovers
OUT_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(OUT_DIR, "epg_cache")
CACHE_HOURS = 6

# Channels with no guide get placeholder programmes so Jellyfin can still record them:
# "No information" in fixed blocks, aligned to midnight in this time zone.
PLACEHOLDER_TITLE = "No information"
PLACEHOLDER_HOURS = 3
PLACEHOLDER_DAYS = 4               # how far ahead to fill
PLACEHOLDER_TZ = "Europe/Amsterdam"

# Pin exact XMLTV channel ids here when the automatic match is wrong.
PIN = {
    # "BBC One": "BBC.One.Lon.HD.uk",
    # Checked 28 Dec 2026 against the CY1, GR1, RO1, RO2 and ALL_SOURCES1 feeds:
    "RIK Sat": "RIK.1.cy",                          # RIK Sat's own listings are mostly "RIK HD"/"RIK Sat" filler blocks
    "Comedy Central USA": "Comedy.Central.HD.us2",  # East Coast schedule (there is also a Pacific one)
    "NBC Comedy Vault": "NBC.Comedy.Vault.us2",
    "PBS Kids Pacific": "PBS.Kids.West.Stream.us2",  # not PBS.KIDS.HD.us2: that is the Eastern schedule, 3 hours earlier
    "TVSlo1": "Slovenija.1.cz",
    "TVSlo2": "Slovenija.2.cz",
    "Eurovision Sport": "UK:.Eurovision.Sport.be",
    "Eurosport 1": "Eurosport.HD.hu",               # Hungarian Eurosport 1 (not the separate Eurosport 4K)
    "Eurosport 2": "Eurosport.2.HD.hu",
    "Nova HD": "Нова.телевизия.bg",                 # Bulgarian Nova (listed in Cyrillic only)
    "NRK1": "NRK1.dk",
    "M4 Sport": "m4.hu",
    "RTS Svet": "RTS.Svet.hr",
    "Azteca Uno": "Canal.Azteca.Uno.mx",            # not the "-2 Horas" delayed version
    "TVCG MNE": "TVMNE.(RTCG.Sat.(RS)).rs",         # RTCG satellite channel
    "TMF": "NL:.TMF.be",
}

# Feeds that have the right programmes at the wrong clock time.
# Minutes to add to every programme. Checked 11 Dec 2026 against known news slots:
#   France 2's 20:00 news was listed at 19:00 -> +60
#   RTL Letzebuerg's 19:30 Journal was listed at 20:30 -> -60
# If a feed gets fixed upstream, a correction here would make it wrong again: if
# the report shows these channels an hour off, delete their line.
TIME_FIX_MIN = {
    "France 2": 60,
    "RTL Lëtzebuerg": -60,
}

# Second source for channels whose own feed sometimes stops updating: name -> (feed, exact id).
# Used only for the time after the first source ends, and only if the two agree where they
# overlap. (Added 1 Jan 2027: the French feed had no new listings since 30 Dec.)
BACKUP = {
    "TF1": ("CH1", "TF1.ch"),
    "France 2": ("CH1", "France.2.ch"),
    "France 3": ("CH1", "France.3.ch"),
    "Melody": ("CH1", "Melody.ch"),
    "TV Monaco": ("CH1", "TV.Monaco.ch"),
}

# Playlist name -> (countries, feeds, names the guide may use)
#  countries: guide channel ids ending in another country code (".cz", ".tr") are
#             rejected; ids with no country code are allowed but ranked lower.
#             [] = any country.
#  feeds:     epgshare01 codes ("BG1") or "G:<GlobeTV folder>" ("G:Slovenia").
#             Every channel also falls back to the big combined feed.
#  names:     matched ignoring case, accents, spaces, punctuation and HD/SD/4K.
#             A name starting with "~" may also match inside a longer guide name.
# Which country's Eurosport schedule to use for "Eurosport 1" / "Eurosport 2".
# Eurosport runs different programmes per country. Change both lines together,
# e.g. (["de"], ["DE1"]) for German, (["uk", "gb"], ["UK1"]) for UK, (["bg"], ["BG1"]).
EUROSPORT_COUNTRY = ["hu"]
EUROSPORT_FEEDS = ["HU1"]

CHANNELS = {
    "Mystery Science Theatre 3K": (["us"], ["PLEX1", "DISTROTV1", "US2"], ["Mystery Science Theater 3000", "MST3K", "Mystery Science Theatre 3K", "~Mystery Science Theater"]),
    "AMC Thrillers":       (["us"], ["AMCCHANNELS1", "US2"], ["AMC Thrillers", "~AMC Thrillers"]),
    "Azteca Uno":          (["mx"], ["MX1"], ["Azteca Uno", "Azteca 1", "~Azteca Uno"]),
    "Arirang TV":          (["kr"], ["KR1"], ["Arirang TV", "Arirang", "Arirang World"]),
    "H1 Sat":              (["am"], [], ["First Channel Global", "1TV Global", "Armenia 1 Global", "Armenia 1 International", "H1 International"]),   # the international channel, not Armenia 1
    "BBC One":             (["uk", "gb"], ["UK1"], ["BBC One", "BBC 1", "BBC One London", "BBC One Lon", "~BBC One"]),
    "BBC Two":             (["uk", "gb"], ["UK1"], ["BBC Two", "BBC 2", "BBC Two England", "~BBC Two"]),
    "BBC Four":            (["uk", "gb"], ["UK1"], ["BBC Four", "BBC 4"]),
    "Bold & Beautiful":    (["us"], ["PLEX1", "DISTROTV1", "US2"], ["The Bold and the Beautiful", "Bold and Beautiful", "~Bold and the Beautiful"]),
    "BR Sud":              (["de"], ["DE1"], ["BR Süd", "BR Fernsehen Süd", "Bayerisches Fernsehen Süd", "BR Fernsehen", "BR"]),
    "BNT1 SD":             (["bg"], ["BG1", "G:Bulgaria"], ["BNT 1", "БНТ 1", "BNT1 HD", "~BNT 1", "~БНТ 1"]),
    "BNT1 HD":             (["bg"], ["BG1", "G:Bulgaria"], ["BNT 1", "БНТ 1", "BNT1 HD", "~BNT 1", "~БНТ 1"]),
    "Nova HD":             (["bg"], ["BG1", "G:Bulgaria"], ["Nova", "Nova TV", "Nova Bulgaria", "Нова", "Нова ТВ", "Nova Television"]),
    "bTV SD":              (["bg"], ["BG1"], ["bTV"]),
    "bTV HD":              (["bg"], ["BG1"], ["bTV"]),
    "Carol Burnett Show":  (["us"], ["PLEX1", "DISTROTV1", "US2"], ["The Carol Burnett Show", "Carol Burnett Show", "~Carol Burnett"]),
    "Cartoon Network TR":  (["tr"], ["TR1", "TR3"], ["Cartoon Network"]),
    "CCTV-15":             (["cn", "hk"], ["HK1", "G:China"], ["CCTV 15", "CCTV-15 Music", "CCTV 音乐", "CCTV15音乐", "~CCTV 15"]),
    "CH4 UK":              (["uk", "gb"], ["UK1"], ["Channel 4", "C4"]),
    "CT1 HD":              (["cz"], ["CZ1"], ["CT1", "ČT1"]),
    "CT2 HD":              (["cz"], ["CZ1"], ["CT2", "ČT2"]),
    "Disney Channel BG":   (["bg"], ["BG1", "G:Bulgaria"], ["Disney Channel"]),
    "ERT Cosmos":          (["gr"], ["GR1"], ["ERT World", "ERT Cosmos", "ERTWorld"]),
    "ERT Kids":            (["gr"], ["GR1", "G:Greece"], ["ERT Kids", "ΕΡΤ Kids", "ERTkids", "Παιδικά", "ΕΡΤ Παιδικά", "ERT Paidika", "~ERT Kids", "~Παιδικά"]),
    "Eurovision Sport":    ([], [], ["Eurovision Sport", "Eurovision Sports", "~Eurovision Sport"]),
    "Filmbox+ Festival":   (["pl", "cz", "bg", "ro"], ["PL1", "CZ1", "BG1", "RO1"], ["FilmBox Festival", "Filmbox Plus Festival", "~FilmBox Festival"]),
    "TF1":                 (["fr"], ["FR1"], ["TF1"]),
    "France 2":            (["fr"], ["FR1"], ["France 2"]),
    "France 3":            (["fr"], ["FR1"], ["France 3"]),
    "GPB 1TV":             (["ge"], ["G:Georgia"], ["GPB 1TV", "1TV Georgia", "პირველი არხი", "Pirveli Arkhi", "GPB First Channel", "~პირველი არხი", "~GPB"]),
    "hr-fernsehen":        (["de"], ["DE1"], ["hr-fernsehen", "hr fernsehen", "HR"]),
    "HRT1":                (["hr"], ["HR1"], ["HRT 1", "HTV 1"]),
    "Johnny Carson TV":    (["us"], ["PLEX1", "DISTROTV1", "US2"], ["Johnny Carson TV", "Johnny Carson", "~Johnny Carson"]),
    "Klara":               (["be"], ["BE2"], ["Klara"]),
    "KCTV DPRK":           (["kp"], ["G:North Korea"], ["KCTV", "Korean Central Television", "Korean Central TV", "조선중앙텔레비죤", "조선중앙TV"]),
    "Love Nature 4K":      ([], ["PLEX1"], ["Love Nature 4K", "Love Nature", "~Love Nature"]),
    "LRT Lituanica":       (["lt"], ["LT1", "G:Lithuania"], ["LRT Lituanica", "LRT Litvanica", "LRT World", "~Lituanica"]),
    "MBC Korea HLAT":      (["kr"], ["KR1"], ["MBC", "MBC TV"]),
    "Melody":              (["fr"], ["FR1"], ["Melody", "Melody TV"]),
    "M1 Moldova":          (["md"], ["G:Moldova"], ["Moldova 1", "TV Moldova 1", "Moldova 1 HD", "~Moldova 1"]),   # RO1 has "M1" = Hungary's M1, and "Moldova TV" = a Romanian regional channel: not this one
    "MTV3 Finland":        (["fi"], ["FI1"], ["MTV3", "MTV 3"]),
    "NRK1":                (["no"], ["NO1"], ["NRK1"]),
    "ORF1 HD":             (["at"], ["AT1"], ["ORF1", "ORF eins"]),
    "PBS WEDQ":            (["us"], ["US_LOCALS1", "US2"], ["~WEDQ4", "~WEDQ DT4"]),   # channel 3.4 only: WEDU, and some entries called just "WEDQ", carry other programmes
    "PBS Kids Pacific":    (["us"], ["US2"], ["PBS Kids West Stream", "PBS Kids West", "PBS Kids Pacific"]),
    "RAI1":                (["it"], ["IT1"], ["Rai 1", "Rai Uno"]),
    "RAI Movie":           (["it"], ["IT1"], ["Rai Movie"]),
    "RAI Storia":          (["it"], ["IT1"], ["Rai Storia"]),
    "RCN Novelas":         (["co"], ["CO1"], ["RCN Novelas"]),
    "RIK Sat":             (["cy", "gr"], ["CY1", "GR1"], ["RIK Sat", "CyBC Sat", "ΡΙΚ Sat", "RIK Satellite", "CyBC Satellite", "~RIK Sat", "~CyBC Sat"]),
    "RTL 102.5 Disco":     (["it"], ["IT1", "G:Italy"], ["RTL 102.5 Disco", "~RTL 102.5 Disco", "~102.5 Disco"]),
    "RTL Lëtzebuerg":      (["lu"], ["LU1"], ["RTL Lëtzebuerg", "RTL Tele Lëtzebuerg", "~RTL Lëtzebuerg"]),
    "RTK SAT":             (["al", "xk"], ["AL1"], ["RTK SAT", "RTK 1", "RTK"]),
    "RTP Mundo":           (["pt"], ["PT1"], ["RTP Mundo", "RTP Internacional"]),
    "RTS1 CH":             (["ch"], ["CH1"], ["RTS 1", "RTS Un"]),
    "RTS Svet":            (["rs"], ["RS1"], ["RTS Svet"]),
    "RÚV1":                (["is"], ["G:Iceland"], ["RÚV", "RÚV 1", "RUV", "Sjónvarp 1", "Sjónvarpið", "RÚV Sjónvarp", "~Sjónvarp 1"]),
    "TCM LatAm":           (["ar", "mx", "co", "cl", "pe"], ["AR1", "MX1", "CO1"], ["TCM", "TCM Latin America", "TCM Latinoamérica", "Turner Classic Movies", "~TCM"]),
    "TMF":                 (["nl"], ["NL1", "G:Netherlands"], ["TMF", "TMF NL", "The Music Factory"]),
    "TravelXP 4K":         ([], ["IN1"], ["Travelxp 4K", "Travelxp", "~Travelxp"]),
    "TRT1":                (["tr"], ["TR1"], ["TRT 1"]),
    "TVCG MNE":            (["me"], [], ["TVCG 1", "TVCG", "RTCG"]),
    "TV Monaco":           (["mc", "fr"], ["FR1"], ["TV Monaco"]),
    "TVE La2 Cat":         (["es"], ["ES1"], ["La 2 Catalunya", "La 2 Cat", "~La 2 Cat"]),
    "TVE Int":             (["es"], ["ES1"], ["TVE Internacional", "TVE Int", "~TVE Internacional"]),
    "TVR1 HD":             (["ro"], ["RO1", "RO2"], ["TVR 1"]),
    "TVP Polonia":         (["pl"], ["PL1"], ["TVP Polonia"]),
    "YLE TV1":             (["fi"], ["FI1"], ["Yle TV1"]),
    "CT Sport":            (["cz"], ["CZ1"], ["CT Sport", "ČT sport", "CT4 Sport"]),
    "M4 Sport":            (["hu"], ["HU1"], ["M4 Sport"]),
    "KVF1":                (["fo"], ["G:Faroe Islands"], ["KVF", "KVF 1", "Kringvarp Føroya", "Kringvarp Foroya", "KVF Sjónvarp", "~Kringvarp"]),
    "RÚV2":                (["is"], ["G:Iceland"], ["RÚV 2", "RUV 2", "Sjónvarp 2", "RÚV Íþróttir", "~Sjónvarp 2"]),
    "SRF info":            (["ch"], ["CH1"], ["SRF info"]),
    "TVSlo1":              (["si"], ["G:Slovenia"], ["TV SLO 1", "TV Slovenija 1", "RTV Slovenija 1", "RTV SLO 1", "SLO 1", "~Slovenija 1"]),
    "TVSlo2":              (["si"], ["G:Slovenia"], ["TV SLO 2", "TV Slovenija 2", "RTV Slovenija 2", "RTV SLO 2", "SLO 2", "~Slovenija 2"]),
    "Cartoon Network SG":  (["sg"], ["SG1"], ["Cartoon Network", "Cartoon Network Asia", "Cartoon Network Singapore"]),
    "Eurosport 1":         (EUROSPORT_COUNTRY, EUROSPORT_FEEDS, ["Eurosport 1", "Eurosport"]),
    "Eurosport 2":         (EUROSPORT_COUNTRY, EUROSPORT_FEEDS, ["Eurosport 2"]),
    "RTBF La Une":         (["be"], ["BE2"], ["La Une", "RTBF La Une", "La Une RTBF", "~La Une"]),
    "NPO1":                (["nl"], ["NL1"], ["NPO 1", "NPO1", "Nederland 1"]),
    "NPO2":                (["nl"], ["NL1"], ["NPO 2", "NPO2", "Nederland 2"]),
    "NPO3":                (["nl"], ["NL1"], ["NPO 3", "NPO3", "Nederland 3"]),
    "Comedy Central France": (["fr"], ["FR1"], ["Comedy Central"]),
    "Comedy Central UK":   (["uk", "gb"], ["UK1"], ["ComedyCentHD", "ComedyCentral", "Comedy Central"]),
    "Comedy Central USA":  (["us"], ["US2"], ["Comedy Central"]),
    "NBC Comedy Vault":    (["us"], ["US2"], ["NBC Comedy Vault"]),
}

DROP = {"hd", "sd", "uhd", "fhd", "4k", "hevc", "h265"}   # ignored when comparing names
COUNTRY = {"sg", "uk", "gb", "bg", "ro", "de", "fr", "it", "cz", "tr", "jp", "kr", "fi", "no", "at", "ch",
           "pt", "es", "pl", "lt", "lu", "rs", "hu", "sk", "mx", "co", "ar", "us", "hr", "gr", "cy",
           "al", "nl", "be", "in", "hk", "ba", "si", "is", "fo", "ge", "md", "me", "mc", "kp", "cn",
           "am", "lv", "ee", "ua", "ru", "se", "dk", "ie", "ca", "au", "br", "cl", "pe", "xk", "mk"}
NOW = dt.datetime.now(dt.timezone.utc)

# Keep the tvg-id values that are already in your playlist, so the guide matches the
# playlist file as it is (e.g. your 0.m3u on GitHub). Channels without a tvg-id, or
# with one that another channel already uses, get a generated id instead.
KEEP_PLAYLIST_IDS = True

LOG = print                         # the GUI replaces this to show progress


def log(msg=""):
    LOG(msg)


def tokens(s):
    s = unicodedata.normalize("NFKD", s.replace("&", " and "))
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = s.replace("ð", "d").replace("þ", "th").replace("ø", "o").replace("æ", "ae")
    toks = [t for t in re.split(r"[^\w]+", s) if t and t not in DROP]
    while len(toks) > 1 and toks[-1] in COUNTRY:   # "Cartoon Network BG" -> "cartoon network"
        toks.pop()
    return toks


def id_country(cid):
    """'Nova.cz' -> 'cz', 'BBCOne.uk@London' -> 'uk', 'whatever' -> None"""
    m = re.search(r"\.([a-z]{2})$", cid.split("@")[0].strip().lower())
    return m.group(1) if m else None


def slug(name):
    return "-".join(tokens(name) or ["channel"])


def parse_time(s):
    s = (s or "").strip()
    d = dt.datetime.strptime(s[:14].ljust(14, "0"), "%Y%m%d%H%M%S")
    off = s[14:].strip() or "+0000"
    sign = 1 if off[0] == "+" else -1
    tz = dt.timezone(sign * dt.timedelta(hours=int(off[1:3]), minutes=int(off[3:5])))
    return d.replace(tzinfo=tz)


def fmt_time(d):
    return d.strftime("%Y%m%d%H%M%S %z")


def placeholder_slots():
    """Fixed blocks from local midnight today until PLACEHOLDER_DAYS ahead (DST-safe)."""
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(PLACEHOLDER_TZ)
    except Exception:
        tz = dt.timezone.utc
    day = NOW.astimezone(tz).date()
    slots = []
    for d in range(PLACEHOLDER_DAYS + 1):
        date = day + dt.timedelta(days=d)
        for h in range(0, 24, PLACEHOLDER_HOURS):
            st = dt.datetime(date.year, date.month, date.day, h, tzinfo=tz)
            end_h = h + PLACEHOLDER_HOURS
            nxt = date + dt.timedelta(days=end_h // 24)
            sp = dt.datetime(nxt.year, nxt.month, nxt.day, end_h % 24, tzinfo=tz)
            slots.append((st, sp))
    return slots


def fetch(url, dest, quiet=False, max_age_hours=None):
    age = CACHE_HOURS if max_age_hours is None else max_age_hours
    if age > 0 and os.path.exists(dest) and time.time() - os.path.getmtime(dest) < age * 3600:
        return dest
    if not quiet:
        log(f"  downloading {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 build_epg.py"})
    try:
        with urllib.request.urlopen(req, timeout=300) as r, open(dest + ".part", "wb") as f:
            while True:
                b = r.read(1 << 20)
                if not b:
                    break
                f.write(b)
        os.replace(dest + ".part", dest)
        return dest
    except Exception as e:
        if not quiet:
            log(f"  !! could not download {url}: {e}")
        return None


def feed_files(code):
    """A feed code -> list of local files (GlobeTV countries may have several parts)."""
    if code.startswith("G:"):
        folder = code[2:]
        stem = folder.lower().replace(" ", "")
        files = []
        for n in range(1, GLOBETV_PARTS + 1):
            dest = os.path.join(CACHE_DIR, f"globetv_{stem}{n}.xml")
            p = fetch(GLOBETV.format(folder.replace(" ", "%20"), stem, n), dest, quiet=True)
            if not p:
                break
            files.append(p)
        log(f"  GlobeTV {folder}: {len(files) or 'no'} file(s)")
        return files
    p = fetch(EPGSHARE.format(code), os.path.join(CACHE_DIR, code + ".xml.gz"))
    return [p] if p else []


def open_feed(path):
    with open(path, "rb") as f:
        magic = f.read(2)
    return gzip.open(path, "rb") if magic == b"\x1f\x8b" else open(path, "rb")


def read_playlist():
    path = os.path.join(CACHE_DIR, "playlist.m3u")
    if not fetch(PLAYLIST_URL, path, max_age_hours=0):
        raise RuntimeError("Could not download the playlist: " + PLAYLIST_URL)
    lines = open(path, encoding="utf-8", errors="replace").read().splitlines()
    out, names, used = ["#EXTM3U"], [], set()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if line.startswith("#EXTINF"):
            name = line.rsplit(",", 1)[-1].strip()
            url = ""
            j = i + 1
            while j < len(lines):
                nxt = lines[j].strip()
                if nxt and not nxt.startswith("#"):
                    url = nxt
                    break
                j += 1
            m = re.search(r'tvg-id="([^"]*)"', line)
            own = m.group(1).strip() if m else ""
            if KEEP_PLAYLIST_IDS and own and own not in used:
                sid = own
            else:
                if KEEP_PLAYLIST_IDS and own:
                    log(f"  !! tvg-id \"{own}\" is used by more than one channel; "
                        f"'{name}' gets its own id in the guide")
                sid = slug(name)
            base, n = sid, 2
            while sid in used:
                sid = f"{base}-{n}"; n += 1
            used.add(sid)
            attrs = re.sub(r'\s(tvg-id|tvg-name)="[^"]*"', "", line.split(",", 1)[0])
            attrs = attrs.replace("#EXTINF:", "").strip()
            dur, _, rest = attrs.partition(" ")
            new = f'#EXTINF:{dur or "-1"} tvg-id="{sid}" tvg-name="{name}"'
            if rest.strip():
                new += " " + rest.strip()
            out.append(new + f",{name}")
            for k in range(i + 1, j):     # keep #EXTVLCOPT / #KODIPROP lines
                s = lines[k].strip()
                if s.startswith("#") and not s.startswith("#EXTINF"):
                    out.append(s)
            out.append(url)
            names.append((name, sid))
            i = j + 1
        else:
            i += 1
    with open(os.path.join(OUT_DIR, "jellyfin.m3u"), "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")
    return names


def match_rank(aliases, forms):
    """Lower is better; None = no match."""
    best = None
    for rank, a in enumerate(aliases):
        loose = a.startswith("~")
        at = tokens(a.lstrip("~"))
        if not at:
            continue
        for ft in forms:
            if not ft:
                continue
            if ft == at or "".join(ft) == "".join(at):          # "BNT 1" == "BNT1"
                r = rank
            elif loose and len(ft) > len(at) and any(ft[k:k + len(at)] == at for k in range(len(ft) - len(at) + 1)):
                r = 100 + rank
            else:
                continue
            best = r if best is None else min(best, r)
    return best


def clean_programmes(progs):
    """progs: list of Elements. Drops duplicates, overlapping second sources, stale items."""
    items = []
    for p in progs:
        try:
            st, sp = parse_time(p.get("start")), parse_time(p.get("stop") or p.get("start"))
        except (ValueError, IndexError):
            continue
        items.append((st, sp, p))
    # If the feed mixes two sources for one channel (different UTC offsets, same hours),
    # keep the one with more future programmes.
    groups = {}
    for it in items:
        groups.setdefault(it[0].utcoffset(), []).append(it)
    if len(groups) > 1:
        ranked = sorted(groups.values(), key=lambda g: sum(1 for x in g if x[1] > NOW), reverse=True)
        keep = ranked[0]
        lo, hi = min(x[0] for x in keep), max(x[1] for x in keep)
        for g in ranked[1:]:     # add others only where they don't overlap the main one
            keep += [x for x in g if x[1] <= lo or x[0] >= hi]
        items = keep
    items.sort(key=lambda x: (x[0], -(x[1] - x[0]).total_seconds()))
    out, last_stop, seen = [], None, set()
    for st, sp, p in items:
        key = (st, (p.findtext("title") or "").strip().lower())
        if key in seen:
            continue
        if last_stop and st < last_stop - dt.timedelta(minutes=2):
            continue             # overlaps the previous programme
        seen.add(key)
        out.append((st, sp, p))
        last_stop = max(sp, last_stop) if last_stop else sp
    return out


def scan_feed(path, wanted, results, pins=None):
    """wanted: {playlist_name: (countries, aliases)} still unmatched. Updates results."""
    chans = {}
    for _, el in ET.iterparse(open_feed(path), events=("end",)):
        if el.tag == "channel":
            cid = el.get("id", "")
            icon = el.find("icon")
            chans[cid] = ([d.text or "" for d in el.findall("display-name")],
                          icon.get("src") if icon is not None else None)
            el.clear()
        elif el.tag == "programme":
            break
    cand = {}   # cid -> [(playlist_name, rank)]
    for pname, (countries, aliases) in wanted.items():
        pin = (PIN if pins is None else pins).get(pname)
        for cid, (dnames, _) in chans.items():
            if pin:
                if cid == pin:
                    cand.setdefault(cid, []).append((pname, -1))
                continue
            cc = id_country(cid)
            if countries and cc and cc in COUNTRY and cc not in countries:
                continue                                   # wrong country (e.g. Czech Nova)
            forms = [tokens(d) for d in dnames] + [tokens(cid.split("@")[0])]
            r = match_rank(aliases, forms)
            if r is None:
                continue
            if countries and cc not in countries:
                r += 50                                    # no country code: allowed, ranked lower
            cand.setdefault(cid, []).append((pname, r))
    if not cand:
        return
    progs = {cid: [] for cid in cand}
    for _, el in ET.iterparse(open_feed(path), events=("end",)):
        if el.tag == "programme":
            cid = el.get("channel")
            if cid in progs:
                progs[cid].append(ET.fromstring(ET.tostring(el)))
            el.clear()
        elif el.tag == "channel":
            el.clear()
    feed = os.path.basename(path)
    for cid, plist in cand.items():
        cleaned = clean_programmes(progs[cid])
        future = sum(1 for _, sp, _ in cleaned if sp > NOW)
        if not future:
            continue                                       # stale or empty: try other feeds
        for pname, rank in plist:
            score = (rank, -future)
            cur = results.get(pname)
            if cur is None or (cur["feed"] == feed and score < cur["score"]):
                results[pname] = dict(feed=feed, cid=cid, dname=(chans[cid][0] or [cid])[0],
                                      icon=chans[cid][1], progs=cleaned, score=score)


def add_backups(results, names):
    """Continue channels from BACKUP where their own feed ends (or is missing)."""
    wanted = {n: BACKUP[n] for n in names if n in BACKUP}
    found = {}
    for code in dict.fromkeys(c for c, _ in wanted.values()):
        ids = {n: cid for n, (c, cid) in wanted.items() if c == code}
        for path in feed_files(code):
            try:
                scan_feed(path, {n: ([], []) for n in ids}, found, pins=ids)
            except ET.ParseError as e:
                log(f"  !! {os.path.basename(path)} is not valid XML ({e}); skipped")
    near = dt.timedelta(minutes=10)
    for name, extra in found.items():
        own = results.get(name)
        if not own:
            results[name] = dict(extra, fixed=True)
            log(f"  {name}: no listings in its own feed, using {extra['feed']}")
            continue
        shift = dt.timedelta(minutes=TIME_FIX_MIN.get(name, 0))
        progs = [(st + shift, sp + shift, p) for st, sp, p in own["progs"]]
        end = max(sp for _, sp, _ in progs)
        first = extra["progs"][0][0]
        starts = [st for st, _, _ in extra["progs"]]
        both = [st for st, _, _ in progs if st >= first]
        same = sum(any(abs(st - x) <= near for x in starts) for st in both)
        more = [(max(st, end), sp, p) for st, sp, p in extra["progs"] if sp > end + near]
        if not more:
            continue
        if len(both) >= 3 and same < len(both) / 2:
            log(f"::warning::{name}: {extra['feed']} disagrees ({same} of {len(both)} times match), not used")
            continue
        results[name] = dict(own, progs=progs + more, fixed=True, feed=f"{own['feed']} + {extra['feed']}")
        log(f"  {name}: continued from {extra['feed']} ({same} of {len(both)} times match)")


def main():
    """Builds epg.xml, jellyfin.m3u and epg_report.csv. Returns a summary dict."""
    global NOW
    NOW = dt.datetime.now(dt.timezone.utc)
    os.makedirs(CACHE_DIR, exist_ok=True)
    log("Reading playlist...")
    playlist = read_playlist()
    log(f"  {len(playlist)} channels -> jellyfin.m3u")
    unknown = [n for n, _ in playlist if n not in CHANNELS]
    if unknown:
        log("  (not in CHANNELS, matched by name only: " + ", ".join(unknown) + ")")

    def cfg(n):
        return CHANNELS.get(n, ([], [], [n]))

    results = {}
    feeds = []
    for name, _ in playlist:
        for fd in cfg(name)[1]:
            if fd not in feeds:
                feeds.append(fd)
    feeds.append(FALLBACK)

    for fd in feeds:
        if fd == FALLBACK:
            add_backups(results, [n for n, _ in playlist])
        todo = {n: (cfg(n)[0], cfg(n)[2]) for n, _ in playlist
                if n not in results and (fd == FALLBACK or fd in cfg(n)[1])}
        if not todo:
            continue
        for path in feed_files(fd):
            log(f"Scanning {os.path.basename(path)} for {len(todo)} channel(s)...")
            try:
                scan_feed(path, todo, results)
            except ET.ParseError as e:
                log(f"  !! {os.path.basename(path)} is not valid XML ({e}); skipped")
            todo = {n: v for n, v in todo.items() if n not in results}
            if not todo:
                break

    out_path = os.path.join(OUT_DIR, "epg.xml")
    with open(out_path, "w", encoding="utf-8") as f:
        f.write('<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="build_epg.py">\n')
        for name, sid in playlist:
            c = ET.Element("channel", {"id": sid})
            ET.SubElement(c, "display-name").text = name
            r = results.get(name)
            if r and r["icon"]:
                ET.SubElement(c, "icon", {"src": r["icon"]})
            f.write("  " + ET.tostring(c, encoding="unicode") + "\n")
        for name, sid in playlist:
            r = results.get(name)
            if not r:
                for st, sp in placeholder_slots():
                    el = ET.Element("programme", {"start": fmt_time(st), "stop": fmt_time(sp), "channel": sid})
                    ET.SubElement(el, "title").text = PLACEHOLDER_TITLE
                    f.write("  " + ET.tostring(el, encoding="unicode") + "\n")
                continue
            shift = dt.timedelta(minutes=0 if r.get("fixed") else TIME_FIX_MIN.get(name, 0))
            for st, sp, el in r["progs"]:
                el.set("channel", sid)
                el.set("start", fmt_time(st + shift))
                if el.get("stop"):
                    el.set("stop", fmt_time(sp + shift))
                el.tail = None
                f.write("  " + ET.tostring(el, encoding="unicode") + "\n")
        f.write("</tv>\n")

    with open(os.path.join(OUT_DIR, "epg_report.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["playlist channel", "tvg-id", "status", "feed", "guide channel id", "guide name",
                    "programmes", "guide runs until (UTC)", "time fix (min)"])
        hit, rows = 0, []
        for name, sid in playlist:
            r = results.get(name)
            if r:
                hit += 1
                rank = r["score"][0]
                status = "matched" if rank < 50 else "CHECK (no country code in feed)" if rank < 100 else "CHECK (loose name match)"
                until = max(sp for _, sp, _ in r["progs"]).astimezone(dt.timezone.utc).strftime("%Y-%m-%d %H:%M")
                row = [name, sid, status, r["feed"], r["cid"], r["dname"], len(r["progs"]), until,
                       TIME_FIX_MIN.get(name, "")]
            else:
                row = [name, sid, f"no guide found ({PLACEHOLDER_TITLE} placeholders)", "", "", "", 0, "", ""]
            w.writerow(row)
            rows.append(row)
    log(f"\nDone: {hit}/{len(playlist)} channels have guide data.")
    log(f"  {out_path}\n  {os.path.join(OUT_DIR, 'jellyfin.m3u')}\n  {os.path.join(OUT_DIR, 'epg_report.csv')}")
    return {"xml": out_path, "rows": rows, "matched": hit, "total": len(playlist)}


if __name__ == "__main__":
    main()
