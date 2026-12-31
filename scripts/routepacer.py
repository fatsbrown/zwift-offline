#!/usr/bin/env python3
"""
routepacer.py - builds a zoffline RoboPacer (profile.bin + route.bin) from the
<highrescheckpoint> list of a Zwift route XML (e.g. routes80.xml), instead of
using a pacer recorded from the real game. Optionally registers a peloton for it
in storage/peloton.txt.

Run it from the zoffline "scripts" directory. It imports profile_pb2 and
udp_node_msgs_pb2 from ../protobuf and writes to ../storage by default.

The output is a normal RoboPacer folder, so peloton.py and zwift_offline.py need
no changes. RoboPacers are loaded at server start: restart the server afterwards.

How the route.bin is synthesized (fitted on 45 recorded pacers):
  * The route XML comes straight from the game's Worlds/worldN/data_1.wad (via zwift_wad.py).
  * The checkpoints are the road centre line, one per ~10 m, in route order.
  * One PlayerState per second (zoffline advances the pacer one state/second).
    The speed comes from a small physics simulation (power -> speed with
    gravity, rolling resistance, drag and inertia) run for two laps so the
    loop is continuous at the wrap-around. The rolling resistance follows the
    surface of each road (Zwift Insider table: 0.004 pavement, 0.016 dirt...), read
    from road.xml and roadstyle.xml, or one value for the route with --crr;
    --bike tt uses a time trial bike (more aerodynamic, heavier).
  * Power follows the slope shown by the HUD, the same in every world: +10 % when
    the real grade is at least 3 %, -20 % when it is -3 % or less (--climb-ratio,
    --descent-ratio, --slope-threshold; the HUD shows the grade rounded, so 2.5 to
    2.99 % already reads as 3). Pacers recorded with standalone_power.py used
    round(rise * 100 / run) on the raw coordinates instead, which in real grade
    depends on physicsSlopeScale (about 1.25 % in Watopia, 2.5 % in Makuri):
    --slope-raw uses that rule.
  * The pacer rides inside the real lane of each road, from ../data/road_limits.txt and ../data/road_width_profile.txt
    (made by gen_road_limits.py, the same files solo_blob.py uses).
  * roadTime = round(time * 1e6) + 5000, roadPosition = 1e7 +- lane (1 unit =
    0.01 mm), heading = pi/2 + atan2(tx, tz) in microradians, etc.

Examples (the Zwift assets are found in the usual install locations, or give --assets DIR; without both they are
downloaded from the Zwift CDN into ../cdn/gameassets/Zwift_Updates_Root/<game folder>/assets, as needed):
  python routepacer.py --world "makuri islands" --route "wandering flats" --wkg 2.5 --peloton 20
  python routepacer.py --world watopia --route "sugar cookie" --wkg 2.0 2.5 3.5 4.5
  python routepacer.py --world watopia --list
  python routepacer.py --route 240388043 --routes-dir /path/to/extracted/xmls     # already extracted XMLs
  python routepacer.py --route routes80.xml --compare "../storage/robopacers/C - 2.5 WKG - Watopia - Sugar Cookie/route.bin" --dry-run
"""

import argparse
import base64
import bisect
import collections
import json
import math
import os
import random
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from collections import namedtuple

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, SCRIPT_DIR)
sys.path.insert(0, os.path.join(SCRIPT_DIR, '..', 'protobuf'))
try:
    import profile_pb2
    import udp_node_msgs_pb2
    import zwift_wad
except ImportError as exc:
    sys.exit('Cannot import profile_pb2/udp_node_msgs_pb2 (from ../protobuf) or zwift_wad (same folder as this script): %s. '
             'Run this script from the zoffline "scripts" directory.' % exc)

STORAGE_DIR = os.path.join(SCRIPT_DIR, '..', 'storage')

# ---------------------------------------------------------------- constants

# route XML directory worldN -> (course id, name)
WORLD_TO_COURSE = {
    '1': (6, 'Watopia'),
    '2': (2, 'Richmond'),
    '3': (7, 'London'),
    '4': (8, 'New York'),
    '5': (9, 'Innsbruck'),
    '6': (10, 'Bologna'),
    '7': (11, 'Yorkshire'),
    '8': (12, 'Crit City'),
    '9': (13, 'Makuri Islands'),
    '10': (14, 'France'),
    '11': (15, 'Paris'),
    '12': (16, 'Gravel Mountain'),
    '13': (17, 'Scotland'),
}

# where the Zwift game keeps its assets (Worlds/worldN/data_1.wad holds the route XMLs)
ASSET_DIRS = (
    os.path.join(os.environ.get('ProgramFiles(x86)', r'C:\Program Files (x86)'), 'Zwift', 'assets'),
    os.path.expanduser('~/Library/Application Support/Zwift/assets'),
    os.path.expanduser('~/Documents/Zwift/assets'),
)
# when none of them exists the wad files are downloaded from the Zwift CDN, into the cdn folder of zoffline
CDN_URL = 'https://cdn.zwift.com/gameassets/Zwift_Updates_Root/'
CDN_DIR = os.path.normpath(os.path.join(SCRIPT_DIR, '..', 'cdn', 'gameassets', 'Zwift_Updates_Root'))

# RoboPacer profiles from the retail server, one per category. id, weight, route and category letter are
# overwritten for each generated pacer; the look and the name are kept. --template replaces them.
BUILTIN_PROFILES = {
    'A': (
        'COWbhQIQASICQS4qCEFucXVldGlsMABI6PsDUABYAGAAaLTasOcDcAB4porvvQOAAQCI'
        'AQCQAbeU4aAEmAEApQF66WMFtQG1UCzwvQGT1JX2xQHv389WzQEAAAAA1QEAAAAA2QHr'
        'AAAAcNteGeEBAAAAAAAAAADpAQAAAAAAAAAA8QEAAAAAAAAAAPkBAAAAAAAAAACBAgAA'
        'AAAAAAAAkAL6AZgC/DygAiGoAg6wAgC4AgDAAgDIAibQAvQN4AIA8AKNr+IE+ALUk/4E'
        'iAOIJ5ADAaADAKgDALADALgDGcgDANIDOmh0dHBzOi8vc3RhdGljLWNkbi56d2lmdC5j'
        'b20vcHJvZC9wcm9maWxlLzAzZjRiZTg0LTIxNTQ0NzDZAwkAAAAAAAAA8AMF0AQA2AQA'
        '/QQAAAAAgAUAiAUAoAVkqAUAuAXc/P//D8oFAmVukAYDwAYK4gYZMDgvMTkvMjAyMSAx'
        'ODoxMTo0NSArMDAwMJIHCAiM2/WaARAAkgcMCKCeyMoGELHg1J4KkgcICJzX2TIqAUGo'
        'B+MDsAfkDLgHkBzAB/dByAeslAHoBwGAAwo='),
    'B': (
        'CPnnpAIQASICQi4qBkJyZXZldDABSOj4BFAAWABgUGi9wNOpCHDCj8ugB3jOyIfTBIAB'
        'AIgBAJABAJgBAKUBE/CsFbUBtVAs8L0Bk9SV9sUB79/PVs0BAAAAANUBAAAAANkBVgAA'
        'AAIAAADhAQAAAAAAAAAA6QEAAAAAAAAAAPEBAAAAAAAAAAD5AQAAAAAAAAAAgQIAAAAA'
        'AAAAAJACugaYAph1oAIAqAIAsAIAuAIAwAIAyAIC0ALWDeACAPACkPEe+AKIqaYBiAOI'
        'J5ADAaADAKgDALADALgDHsgDANIDOmh0dHBzOi8vc3RhdGljLWNkbi56d2lmdC5jb20v'
        'cHJvZC9wcm9maWxlL2RlNmQ4MzExLTIxNTg3NTnZAwAAAAAAAAAA8AMF0AQA2AQA/QQA'
        'AAAAgAUAiAUAoAVkqAUAuAXc/P//D8oFAmVu0AUC2AUCwAYK4gYZMDgvMjYvMjAyMSAx'
        'ODo0NDoxMiArMDAwMJIHCAiM2/WaARAAkgcMCKCeyMoGENyQ/J8DkgcICJzX2TIqAUKo'
        'B+MDsAfkDLgHkBzAB/dByAeslAHoBwCAAwo='),
    'C': (
        'CPvBhwIQASICQy4qB0NhZGVuY2UwAEjo+wNQAFgAYABo5fXy9QtwAHgAgAEAiAEAkAEA'
        'mAEApQGbByX7tQG1UCzwvQGT1JX2xQHv389WzQEAAAAA1QEAAAAA2QGSAAAAAAAAAOEB'
        'AAAAAAAAAADpAQAAAAAAAAAA8QEAAAAAAAAAAPkBAAAAAAAAAACBAgAAAAAAAAAAkAIk'
        'mAKYdaACAagCALACALgCAMACAMgCCdAC8gzgAgDwAvDRHvgC6JImiAOIJ5ADAaADAKgD'
        'ALADALgDG8gDANIDOmh0dHBzOi8vc3RhdGljLWNkbi56d2lmdC5jb20vcHJvZC9wcm9m'
        'aWxlLzdiZTg0YTUwLTIxNTg3NzTZA0kAAAAAAAAA8AMF0AQA2AQA/QQAAAAAgAUAiAUA'
        'oAVkqAUAuAXc/P//D8oFAmVu0AUBwAYK4gYZMDgvMjYvMjAyMSAyMTowMzoxMyArMDAw'
        'MJIHCAiM2/WaARAAkgcLCKCeyMoGEMuP0HKSBwgInNfZMioBQ6gH4wOwB+QMuAeQHMAH'
        '90HIB6yUAegHAYADCg=='),
    'D': (
        'CNylhgIQASICRC4qBkRpZXNlbDABSOj4BFAAWABgAGgAcAB4AIABAIgBAJABAJgBAKUB'
        'Y39M3bUBtVAs8L0Bk9SV9sUB79/PVs0BAAAAANUBAAAAANkBHAAAAAAAAADhAQAAAAAA'
        'AAAA6QEAAAAAAAAAAPEBAAAAAAAAAAD5AQAAAAAAAAAAgQIAAAAAAAAAAJACyAaYAph1'
        'oAIAqAIAsAIAuAIAwAIAyAIA0ALWDeACAPACwN4f+ALokiaIA4gnkAMBoAMAqAMAsAMA'
        'uAMlyAMA0gM6aHR0cHM6Ly9zdGF0aWMtY2RuLnp3aWZ0LmNvbS9wcm9kL3Byb2ZpbGUv'
        'MzU4MzE3ZmUtMjE1ODc4NNkDSQAAAAAAAADwAwXQBADYBAD9BAAAAACABQCIBQCgBWSo'
        'BQC4Bdz8//8PygUCZW7ABgriBhkwOC8yNi8yMDIxIDIxOjI2OjI0ICswMDAwkgcICIzb'
        '9ZoBEACSBwwIoJ7IygYQstLIsw6SBwgInNfZMioBRKgH4wOwB+QMuAeQHMAH90HIB6yU'
        'AegHAYADCg=='),
}

ROAD_POSITION_CENTER = 10000000
ROAD_POSITION_UNITS_PER_METER = 100000   # 1 unit = 0.01 mm
ROAD_TIME_OFFSET = 5000                  # roadTime = time * 1e6 + 5000
# Each world's road.xml says how the world is driven and how its y_altitude is scaled:
#   <rightTraffic>false</rightTraffic> (London, Yorkshire, Makuri, Scotland): traffic on the left, so riders going
#       forward use the NEGATIVE side of roadPosition (below 10,000,000), everywhere else the positive one
#       (same rule as solo_blob.py);
#   <physicsSlopeScale>: y_altitude units per metre of real altitude = 100 / physicsSlopeScale (Watopia 0.5 -> 200,
#       Makuri 1 -> 100, New York 0.75 -> 133.3). Checked against the ascent of the route XMLs of all 13 worlds.
DEFAULT_Y_UNITS_PER_METER = 100.0        # unknown world and no usable ascent in the XML
Y_RIDER_OFFSET_M = 0.08                  # rider height above the road surface
MM_PER_HOUR_PER_M_PER_S = 3600000
MICRO_HZ_PER_RPM = 1000000 / 60

# Power pattern of the RoboPacers: +10 % on climbs, -20 % on descents (164 / 180 / 131 W for 2.5 W/kg and 65 kg in the
# powersim recordings; the hand-set table of standalone_power.py has 164 / 181 / 131)
POWER_CLIMB_RATIO = 1.10
POWER_DESCENT_RATIO = 0.80
SLOPE_THRESHOLD = 3          # real grade in percent (truncated) >= 3 -> climb, <= -3 -> descent; the HUD shows it rounded

# Physics. Rolling resistance by surface: the Crr values of https://zwiftinsider.com/crr/ . Checked on three powersim
# recordings (65 kg rider, road bike; Watopia and Makuri, 5500 states): a single factor on that table fits them at
# 1.01, and dirt comes out at 0.0162 against 0.016 published. With these values and CdA 0.257 the simulation
# reproduces them within 0.5 % of the lap time and 0.03-0.2 m/s of speed.
# The bike and wheels matter: the 45 older pacer recordings, made with other equipment, fit a heavier (+6 kg
# instead of +4.5) and less aerodynamic (CdA 0.27-0.30) rider, so they are slower than a pacer made with these
# values. Tune with --cda / --bike, and --crr for a whole route.
EXTRA_MASS_KG = 4.0
CRR_BY_SURFACE = {'brick': 0.0055, 'cobbles': 0.0065, 'dirt': 0.016, 'grass': 0.025, 'gravel': 0.012,
                  'snow': 0.0055, 'pavement': 0.004, 'sand': 0.004, 'wood': 0.0065}
CDA = 0.257                              # road bike, 65 kg rider (powersim recordings)
CDA_TT_FACTOR = 0.83                     # time trial setup, bike and aero position together (powersim recording, 65 kg): CdA 0.212
                                         # against 0.256 on the road bike; the ratio is the same at every grade and speed
EXTRA_MASS_TT_KG = 8.0                   # ... and about 4 kg heavier than the road bike (0.04 m/s of speed error on that recording)
AIR_DENSITY = 1.225
SIM_STEP_S = 0.25

# Other fitted relations
CALORIES_PER_WATT_PER_S = 0.2542
CALORIES_BASE_PER_S = 4.263
CADENCE_BASE_RPM = 50.71
CADENCE_RPM_PER_MPS = 1.6477
LEAN_PER_HEADING_RATE_SPEED = 8090.0     # lean = 1e6 + k * heading_rate(rad/s) * speed(m/s)

# Lane placement. The road limits (data/road_limits.txt of solo_blob.py: metres from the centre line, per
# "course:road:f|r", f = the + side of the line) hold the real usable lane of each road. Measured on 59 recorded
# RoboPacers (148k states): they ride at a median 0.59 of the way from the inner to the outer limit (0.5 outside
# Watopia, 0.72 in Watopia), wander about 0.5 m inside a road and move at most ~0.4 m/s sideways.
LANE_POSITION = 0.5                      # 0 = inner limit (centre line side), 1 = outer edge, 0.5 = centred
FALLBACK_LIMITS = (0.8, 3.2)             # inner, outer (m) of a road that is not in the table
LANE_MARGIN_M = 0.25                     # stay this far from both limits
LANE_LOOKAHEAD = 6                       # states: start narrowing/moving away from the limit this early
LANE_MAX_SPEED_MPS = 0.35                # sideways speed

# Turn signals: bits 4-7 of PlayerState.aux3 make the game flash the arrows of the direction the pacer takes at an
# intersection, and a rider who follows the pacer takes the same turn. The route XML lists the choice for each
# intersection marker (<decision>: markerId, turn) and the marker's zone on its road is in the world's road.xml
# (ENTITY_TYPE_INTERSECTIONMARKER: m_roadId, m_roadTime1..2). Measured on 50 recorded pacers: while a pacer is
# inside the zone of a marker its nibble is: turn 0 -> 1, turn 1 -> 2, turn 3 -> 4 (99.1% of 131k states).
# (some Makuri routes write the turn as text: Right = 1, Left = 2, Forward = 4, measured on their recordings)
TURN_SIGNAL = {0: 1, 1: 2, 3: 4, 'right': 1, 'left': 2, 'forward': 4}

PACE_PARTNER_ROUTE_ATTR = 1766985504     # CRC32("PACE PARTNER - ROUTE"): number_value = route nameHash
PACE_PARTNER_LETTER_ATTR = 106326940     # string_value = category letter (A/B/C/D)

RIDER_ID_BASE = 7000000                  # RoboPacer ids must stay below 8000000 (peloton followers)
RIDER_ID_RANGE = 900000
MAX_CLOSURE_GAP_M = 15.0                 # first/last checkpoint closer than this = closed loop
MAX_BRIDGE_SEGMENT_M = 100.0             # longest straight piece used to join the list to the lead-in
MAX_BRIDGE_M = 250.0                     # a longer gap is not a loop whose list stops short: leave the route open

Pt = namedtuple('Pt', 'road fwd time x y z')   # x, z in cm; y in half-cm


# ---------------------------------------------------------------- route XML

class RouteInfo:
    pass


def parse_route_xml(text, fallback_name='route'):
    """Parses a route XML (several top-level elements, so it is wrapped in a root)."""
    text = re.sub(r'^\s*<\?xml[^>]*\?>', '', text.lstrip('\ufeff'))
    root = ET.fromstring('<root>%s</root>' % text)
    route_el = root.find('route')
    if route_el is None:
        raise ValueError('no <route> element')
    info = RouteInfo()
    info.name = (route_el.get('name') or fallback_name).strip()
    info.name_hash = int(route_el.get('nameHash', 0))
    info.distance = float(route_el.get('distanceInMeters', 0))
    info.ascent = float(route_el.get('ascentInMeters', 0))
    info.leadin_distance = float(route_el.get('leadinDistanceInMeters', 0))
    info.leadin_ascent = float(route_el.get('leadinAscentInMeters', 0))
    entries = root.findall('./highrescheckpoint/entry')
    if not entries:
        raise ValueError('no <highrescheckpoint> entries in route "%s"' % info.name)
    to_point = lambda e: Pt(int(e.get('road')), int(e.get('dir')) == 1, float(e.get('time')),
                            float(e.get('x')), float(e.get('y')), float(e.get('z')))
    info.points = [to_point(e) for e in entries]
    info.leadin_points = [to_point(e) for e in root.findall('./leadinhighrescheckpoint/entry')]
    turn_value = lambda text: int(text) if text.strip().lstrip('-').isdigit() else text.strip().lower()
    info.checkpoints = [to_point(e) for e in root.findall('./checkpoint/entry')]
    info.decisions = [(int(e.get('markerId')), turn_value(e.get('turn', '')), int(e.get('forward', 1)))
                      for e in root.findall('./decision/normal/entry')]
    return info


def load_route_xml(path):
    with open(path, encoding='utf-8-sig') as f:
        return parse_route_xml(f.read(), os.path.splitext(os.path.basename(path))[0])


def world_of(path):
    found = re.search(r'world(\d+)', os.path.abspath(path).replace('\\', '/'))
    return found.group(1) if found else None


def route_head(text):
    """(name, nameHash, distance) from the <route .../> tag at the start of a route XML."""
    tag = re.search(r'<route\b[^>]*>', text[:4096])
    if not tag:
        return None
    attr = lambda key: (re.search(r'\b%s="([^"]*)"' % key, tag.group(0)) or [None, ''])[1]
    return attr('name').strip(), attr('nameHash'), attr('distanceInMeters')


def pick_route(spec, candidates):
    """candidates: [(label, name, hash, payload)]. Exact name (case-insensitive) or nameHash first,
    then a unique substring of the name."""
    wanted = spec.strip().lower()
    found = [c for c in candidates if c[2] == spec.strip() or c[1].lower() == wanted]
    if not found and len(wanted) >= 3:
        found = [c for c in candidates if wanted in c[1].lower()]
    if not found:
        raise SystemExit('route "%s" not found (use --list to see the routes of a world)' % spec)
    if len(found) > 1:
        listing = '\n'.join('  %s  %s (nameHash %s)' % (c[0], c[1], c[2]) for c in found)
        raise SystemExit('"%s" matches several routes, give the exact name, the nameHash or --world:\n%s' % (spec, listing))
    return found[0]


def find_route_xml(spec, routes_dir):
    """Route XML in a folder of extracted files: spec = nameHash or route name. Returns the path."""
    candidates = []
    for root, _, files in os.walk(routes_dir):
        for name in files:
            if re.match(r'routes\d+\.xml$', name):
                path = os.path.join(root, name)
                with open(path, encoding='utf-8-sig', errors='replace') as f:
                    head = route_head(f.read(4096))
                if head:
                    candidates.append((path, head[0], head[1], path))
    return pick_route(spec, candidates)[3]


def world_number(spec):
    """'makuri islands' / 'Makuri Islands' / '9' / 'world9' -> '9'."""
    key = re.sub(r'[^a-z0-9]', '', spec.lower())
    key = key[5:] if key.startswith('world') and key[5:].isdigit() else key
    for number, (_, name) in WORLD_TO_COURSE.items():
        if key == number or key == re.sub(r'[^a-z0-9]', '', name.lower()):
            return number
    raise SystemExit('unknown world "%s" (known: %s)' % (spec, ', '.join(n for _, n in WORLD_TO_COURSE.values())))


CDN = {}                                 # filled by cdn_assets(): assets folder, game folder, wad entries of the manifest


def file_crc32(path):
    crc = 0
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            crc = zlib.crc32(chunk, crc)
    return to_int32(crc)


def download(url, target, length=None, checksum=None, attempts=3):
    """Downloads url to target, checking the length and the CRC-32 (signed, as in the manifest) when they are given."""
    os.makedirs(os.path.dirname(target), exist_ok=True)
    part = target + '.part'
    problem = None
    for attempt in range(attempts):
        crc = size = 0
        try:
            request = urllib.request.Request(url, headers={'User-Agent': 'routepacer'})
            with urllib.request.urlopen(request, timeout=60) as response, open(part, 'wb') as f:
                for chunk in iter(lambda: response.read(1 << 20), b''):
                    f.write(chunk)
                    crc = zlib.crc32(chunk, crc)
                    size += len(chunk)
        except (urllib.error.URLError, OSError) as exc:
            problem = 'cannot download %s: %s' % (url, exc)
        else:
            if length is not None and size != length:
                problem = 'wrong length of %s: %d bytes, the manifest says %d' % (url, size, length)
            elif checksum is not None and to_int32(crc) != checksum:
                problem = 'wrong checksum of %s: %d, expected %d' % (url, to_int32(crc), checksum)
            else:
                os.replace(part, target)
                return
        if os.path.exists(part):
            os.remove(part)
        if attempt + 1 < attempts:
            print('  %s, trying again' % problem)
    raise SystemExit(problem)


def read_manifest(path):
    """(folder, {world: (length, checksum)} of assets/Worlds/worldN/data_1.wad) from a game manifest."""
    folder, wads = None, {}
    for event, element in ET.iterparse(path, events=('start', 'end')):
        if event == 'start' and element.tag == 'Zwift':
            folder = element.get('folder')
        elif event == 'end' and element.tag == 'file':
            found = re.fullmatch(r'assets/Worlds/world(\d+)/data_1\.wad', element.findtext('path', '').replace('\\', '/'))
            if found:
                wads[found.group(1)] = (int(element.findtext('length')), int(element.findtext('checksum')))
            element.clear()
    if not folder:
        raise SystemExit('no folder in the manifest %s' % path)
    return folder, wads


def cdn_assets():
    """Assets folder of the game version of Zwift_ver_cur.xml in the cdn folder of zoffline. The manifest is downloaded if
    it is missing or damaged; the wad files of the worlds are downloaded when they are needed (ensure_cdn_wad)."""
    if 'assets' in CDN:
        return CDN['assets']
    ver_cur = os.path.join(CDN_DIR, 'Zwift_ver_cur.xml')
    if not os.path.isfile(ver_cur):
        raise SystemExit('Zwift assets not found, give the directory: --assets DIR (or put the Zwift_ver_cur.xml of the game version in '
                         '%s: the assets are then downloaded from the Zwift CDN)' % CDN_DIR)
    try:
        root = ET.parse(ver_cur).getroot()
        manifest_name, manifest_checksum = root.get('manifest'), int(root.get('manifest_checksum'))
    except (ET.ParseError, TypeError, ValueError):
        raise SystemExit('%s has no valid manifest and manifest_checksum' % ver_cur)
    manifest = os.path.join(CDN_DIR, os.path.basename(manifest_name))
    if not (os.path.isfile(manifest) and file_crc32(manifest) == manifest_checksum):
        print('downloading the manifest %s ...' % manifest_name)
        download(CDN_URL + urllib.parse.quote(manifest_name), manifest, checksum=manifest_checksum)
    folder, wads = read_manifest(manifest)
    CDN.update(folder=folder, wads=wads, assets=os.path.join(CDN_DIR, folder, 'assets'))
    return CDN['assets']


def ensure_cdn_wad(world):
    """Makes sure Worlds/worldN/data_1.wad of the CDN assets is there (downloads it, checking length and checksum)."""
    entry = CDN['wads'].get(str(world))
    if entry is None:
        print('  warning: world%s/data_1.wad is not in the manifest of %s' % (world, CDN['folder']))
        return
    length, checksum = entry
    target = os.path.join(CDN['assets'], 'Worlds', 'world%s' % world, 'data_1.wad')
    if os.path.isfile(target) and os.path.getsize(target) == length:
        return
    url = '%s%s/assets/Worlds/world%s/data_1.wad' % (CDN_URL, urllib.parse.quote(CDN['folder']), world)
    print('downloading world%s/data_1.wad (%.1f MB) ...' % (world, length / 1e6))
    download(url, target, length, checksum)


def find_assets(given):
    if given:
        folder = os.path.normpath(given)
        if os.path.basename(folder).lower() == 'worlds':
            folder = os.path.dirname(folder)
        if not os.path.isdir(os.path.join(folder, 'Worlds')):
            raise SystemExit('no Worlds directory in %s' % given)
        return folder
    source = next((d for d in ASSET_DIRS if os.path.isdir(os.path.join(d, 'Worlds'))), None)
    return source if source is not None else cdn_assets()


WAD_CACHE = {}


def world_files(assets, world):
    """{file name: bytes} of the route XMLs and road.xml inside Worlds/worldN/data_1.wad (read once)."""
    if world in WAD_CACHE:
        return WAD_CACHE[world]
    if CDN.get('assets') and os.path.normpath(assets) == os.path.normpath(CDN['assets']):
        ensure_cdn_wad(world)
    wad = os.path.join(assets, 'Worlds', 'world%s' % world, 'data_1.wad')
    files = {}
    if not os.path.isfile(wad):
        print('  warning: %s not found' % wad)
    else:
        prefixes = ('Worlds/world%s/routes/routes' % world, 'Worlds/world%s/road.xml' % world,
                    'Worlds/world%s/roadstyle.xml' % world)
        try:
            files = {name: data for name, data in zwift_wad.entries(zwift_wad.read_wad(wad))
                     if name.startswith(prefixes) and name.endswith('.xml')}
        except zwift_wad.WadError as exc:
            raise SystemExit('cannot read %s: %s' % (wad, exc))
    WAD_CACHE[world] = files
    return files


def world_route_xmls(assets, world):
    """{file name: bytes} of the route XMLs of a world."""
    return {name: data for name, data in world_files(assets, world).items() if '/routes/routes' in name}


def find_world_file(name, world, xml_path, assets_arg):
    """Text of a world file (road.xml, roadstyle.xml): next to the route XMLs (worldN/), else in the game assets. None if absent."""
    if xml_path:
        folder = os.path.dirname(os.path.abspath(xml_path))
        for candidate in (os.path.join(folder, '..', name), os.path.join(folder, name)):
            if os.path.isfile(candidate):
                with open(candidate, encoding='utf-8', errors='replace') as f:
                    return f.read()
    if world:
        try:
            assets = find_assets(assets_arg)
        except SystemExit:
            return None
        data = world_files(assets, world).get('Worlds/world%s/%s' % (world, name))
        if data:
            return data.decode('utf-8', 'replace')
    return None


def find_road_xml(world, xml_path, assets_arg):
    return find_world_file('road.xml', world, xml_path, assets_arg)


def intersection_markers(road_xml):
    """{markerId: (road, roadTime1, roadTime2)} from road.xml. Roads without m_roadId (road 0) have markerId = index."""
    markers = {}
    for tag in re.findall(r'<ent type="ENTITY_TYPE_INTERSECTIONMARKER"[^>]*?/?>', road_xml):
        attr = lambda key: (re.search(r'\b%s="([^"]*)"' % key, tag) or [None, None])[1]
        marker_id, t1, t2 = attr('m_markerId'), attr('m_roadTime1'), attr('m_roadTime2')
        if marker_id is None or t1 is None or t2 is None:
            continue
        road = int(attr('m_roadId')) if attr('m_roadId') else int(marker_id) // 10000
        markers[int(marker_id)] = (road, float(t1), float(t2))
    return markers


def turn_zones(route, markers):
    """{(road, forward): [(t1, t2, nibble, k)]} for the decisions of the route; k = index in the XML decision list
    (nibble 0 when the turn has no known signal: the zone still moves the decision pointer)."""
    zones = {}
    for k, (marker_id, turn, forward) in enumerate(route.decisions):
        marker = markers.get(marker_id)
        if marker:
            zones.setdefault((marker[0], bool(forward)), []).append((marker[1], marker[2], TURN_SIGNAL.get(turn, 0), k))
    return zones


def asset_candidates(assets, worlds):
    candidates = []
    for world in worlds:
        print('reading %s world%s ...' % (WORLD_TO_COURSE[world][1], world))
        for name, data in world_route_xmls(assets, world).items():
            head = route_head(data[:4096].decode('utf-8', 'replace'))
            if head:
                candidates.append(('world%s %s' % (world, WORLD_TO_COURSE[world][1]), head[0], head[1], (world, data, head[2])))
    return candidates


def world_settings(road_xml):
    """(right_traffic, physics_slope_scale) from the world's road.xml; None for what it does not say."""
    traffic = re.search(r'<rightTraffic>\s*(true|false)\s*</rightTraffic>', road_xml)
    scale = re.search(r'<physicsSlopeScale>\s*([\d.]+)\s*</physicsSlopeScale>', road_xml)
    return (traffic.group(1) == 'true' if traffic else None), (float(scale.group(1)) if scale else None)


def y_units_per_meter(route, slope_scale):
    """Units of y_altitude per metre: 100 / physicsSlopeScale of the world, checked against the ascent written in the XML."""
    raw_ascent = sum(max(0.0, b.y - a.y) for a, b in zip(route.points, route.points[1:]))
    measured = raw_ascent / route.ascent if route.ascent >= 40 else None
    known = 100.0 / slope_scale if slope_scale else None
    if known and (measured is None or abs(measured - known) / known < 0.10):
        return known
    if measured:
        print('  note: y_altitude scale measured from the route ascent (%.0f units/m)%s'
              % (measured, '' if known is None else ', road.xml says %.0f' % known))
        return measured
    print('  warning: unknown y_altitude scale for this world, assuming %.0f units/m' % DEFAULT_Y_UNITS_PER_METER)
    return DEFAULT_Y_UNITS_PER_METER


def load_road_data():
    """(limits, width profile, directory) from ../data/road_limits.txt and ../data/road_width_profile.txt, the files
    made by gen_road_limits.py and used by solo_blob.py."""
    data_dir = os.path.normpath(os.path.join(SCRIPT_DIR, '..', 'data'))
    limits_path = os.path.join(data_dir, 'road_limits.txt')
    profile_path = os.path.join(data_dir, 'road_width_profile.txt')
    if not os.path.isfile(limits_path):
        sys.exit('%s not found: run gen_road_limits.py first, or give --lane METRES to ride at a fixed distance from the centre line'
                 % limits_path)
    with open(limits_path, encoding='utf-8') as f:
        limits = json.load(f)
    profile = {}
    if os.path.isfile(profile_path):
        with open(profile_path, encoding='utf-8') as f:
            profile = json.load(f)
    else:
        print('  note: %s not found (gen_road_limits.py --xml makes it): road width changes are ignored' % profile_path)
    return limits, profile, data_dir


def width_factor(profile, course, road, t):
    for start, end, factor in profile.get('%d:%d' % (course, road), ()):
        if start <= t <= end:
            return factor
    return 1.0


def close_loop(route):
    """Some loops (e.g. Crit City's Downtown Dolphin) have a highrescheckpoint list that stops short of the first
    checkpoint (the XML says so in distanceBetweenFirstLastLrCPsInMeters); the missing stretch is at the end of the
    lead-in list. Appends it, so the pacer rides a closed loop instead of jumping back. Returns the number of points added."""
    pts, leadin = route.points, route.leadin_points
    gap = lambda a, b: math.hypot(a.x - b.x, a.z - b.z) / 100
    if len(pts) < 3 or not leadin or gap(pts[0], pts[-1]) < MAX_CLOSURE_GAP_M or gap(pts[0], pts[-1]) > MAX_BRIDGE_M:
        return 0
    if gap(leadin[-1], pts[0]) >= MAX_CLOSURE_GAP_M:
        return 0
    nearest = min(range(len(leadin)), key=lambda i: gap(leadin[i], pts[-1]))
    if gap(leadin[nearest], pts[-1]) < MAX_CLOSURE_GAP_M and nearest < len(leadin) - 1:
        extra = leadin[nearest + 1:]               # the lead-in passes right where the list stops: continue with it
    else:                                          # the lead-in only joins the loop road later: use that last stretch
        start = len(leadin)
        while start > 0 and leadin[start - 1].road == pts[0].road and leadin[start - 1].fwd == pts[0].fwd:
            start -= 1
        if (start == len(leadin) or pts[-1].road != pts[0].road or pts[-1].fwd != pts[0].fwd
                or gap(pts[-1], leadin[start]) > MAX_BRIDGE_SEGMENT_M):
            return 0
        extra = leadin[start:]                     # joined to the end of the list by a straight piece
    route.points = pts + extra
    return len(extra)


def surface_of(style):
    """Surface of a road style name (roadstyle.xml), as a key of CRR_BY_SURFACE. Packed sand rolls like asphalt."""
    name = style.upper()
    for key, surface in (('GRAVEL', 'gravel'), ('DIRT', 'dirt'), ('GRASS', 'grass'), ('SNOW', 'snow'), ('BRICK', 'brick'),
                         ('COBBLE', 'cobbles'), ('WOOD', 'wood'), ('SAND', 'sand')):
        if key in name:
            return surface
    return 'pavement'


def road_surfaces(road_xml, roadstyle_xml):
    """surface(road, roadTime) -> key of CRR_BY_SURFACE. The style of a road is its defaultStyle (an index in the
    list of roadstyle.xml), unless a road marker with m_style covers that roadTime."""
    names = [(re.search(r'\bstyle="([^"]*)"', tag) or [None, 'NORMAL'])[1]
             for tag in re.findall(r'<segment\b([^>]*)/?>', roadstyle_xml)]
    default, marks = {}, {}
    for road in re.findall(r'<road>(.*?)</road>', road_xml, re.S):
        road_id = int(re.search(r'<id>(\d+)</id>', road).group(1))
        style = re.search(r'<defaultStyle>(\d+)</defaultStyle>', road)
        default[road_id] = int(style.group(1)) if style else 0
        for tag in re.findall(r'<ent type="ENTITY_TYPE_ROADMARKER"[^>]*?/?>', road):
            m_style, t1, t2 = (re.search(r'\b%s="([^"]*)"' % key, tag) for key in ('m_style', 'm_roadTime1', 'm_roadTime2'))
            if m_style and t1 and t2:
                marks.setdefault(road_id, []).append((float(t1.group(1)), float(t2.group(1)), int(m_style.group(1))))

    def surface(road, t):
        index = default.get(road, 0)
        for start, end, style in marks.get(road, ()):
            if start <= t <= end:
                index = style
        return surface_of(names[index]) if index < len(names) else 'pavement'
    return surface


# ---------------------------------------------------------------- route geometry

def to_int32(value):
    value &= 0xffffffff
    return value - (1 << 32) if value >= 1 << 31 else value


def clamp(value, low, high):
    return max(low, min(high, value))


class Polyline:
    """The checkpoints as a (closed or open) polyline with distances in metres."""

    def __init__(self, points, y_units=DEFAULT_Y_UNITS_PER_METER):
        self.y_units = y_units
        pts = [points[0]]
        for p in points[1:]:
            if math.hypot(p.x - pts[-1].x, p.z - pts[-1].z) > 1.0:   # drop duplicates (< 1 cm)
                pts.append(p)
        gap = math.hypot(pts[0].x - pts[-1].x, pts[0].z - pts[-1].z) / 100
        self.closed = len(pts) > 2 and gap < MAX_CLOSURE_GAP_M
        if self.closed and gap < 0.05:
            pts.pop()   # the list repeats the first checkpoint at the end
        self.pts = pts
        self.n = len(pts)
        self.cum = [0.0]
        for i in range(1, self.n + (1 if self.closed else 0)):
            a, b = pts[i - 1], pts[i % self.n]
            self.cum.append(self.cum[-1] + self._seg_length(a, b))
        self.length = self.cum[-1]
        self.segments = len(self.cum) - 1
        self.vertex_grade = [self._grade_at_vertex(i) for i in range(self.n)]
        self.ascent_cum = [0.0]
        for i in range(self.segments):
            a, b = pts[i], pts[(i + 1) % self.n]
            self.ascent_cum.append(self.ascent_cum[-1] + max(0.0, (b.y - a.y) / self.y_units))
        self.ascent = self.ascent_cum[-1]
        self.surface = None                     # per vertex surface class, set by set_surfaces()
        self.slope_raw = False                  # see slope()
        self.crr_override = None                # one Crr for the whole route (--crr)

    def set_surfaces(self, surface):
        self.surface = [surface(p.road, p.time) for p in self.pts]

    def crr_at(self, s):
        if self.crr_override is not None:
            return self.crr_override
        if self.surface is None:
            return CRR_BY_SURFACE['pavement']
        return CRR_BY_SURFACE[self.surface[self.locate(s)[0]]]

    def _seg_length(self, a, b):
        dxz = math.hypot(b.x - a.x, b.z - a.z) / 100
        dy = (b.y - a.y) / self.y_units
        return math.hypot(dxz, dy)

    def _grade_at_vertex(self, i):
        """True grade (rise/run, metres) from the neighbouring checkpoints (about +-10 m)."""
        n = self.n
        if self.closed:
            a, b = self.pts[(i - 1) % n], self.pts[(i + 1) % n]
            run = (self.cum[i] - self.cum[(i - 1) % n]) % self.length + (self.cum[(i + 1) % n] - self.cum[i]) % self.length
        else:
            a, b = self.pts[max(0, i - 1)], self.pts[min(n - 1, i + 1)]
            run = self.cum[min(n - 1, i + 1)] - self.cum[max(0, i - 1)]
        horizontal = math.sqrt(max(run * run - ((b.y - a.y) / self.y_units) ** 2, 1.0))
        return (b.y - a.y) / self.y_units / horizontal if run > 0 else 0.0

    def locate(self, s):
        s = s % self.length if self.closed else clamp(s, 0.0, self.length)
        i = min(bisect.bisect_right(self.cum, s) - 1, self.segments - 1)
        seg = self.cum[i + 1] - self.cum[i]
        return i, (s - self.cum[i]) / seg if seg > 0 else 0.0

    def grade(self, s):
        i, t = self.locate(s)
        return self.vertex_grade[i] + (self.vertex_grade[(i + 1) % self.n] - self.vertex_grade[i]) * t

    def slope(self, s):
        """Slope in percent that decides the power: the real grade truncated toward zero, so the power changes when it
        reaches 3.0 % (the HUD shows it rounded). Measured on powersim recordings in Watopia and Makuri: 97.8 % of the states
        in both worlds, against 92 % with rounding. With slope_raw it is round(rise * 100 / run) on the raw coordinates
        (x/z in cm, y_altitude in its own units), the rule of the pacers recorded with standalone_power.py: it is the real
        grade times y_units / 100 (x 2 in Watopia, x 1 in Makuri)."""
        grade = self.grade(s)
        if self.slope_raw:
            return round(grade * self.y_units)
        return math.trunc(grade * 100)

    def ascent_at(self, s):
        i, t = self.locate(s)
        a, b = self.pts[i], self.pts[(i + 1) % self.n]
        return self.ascent_cum[i] + max(0.0, (b.y - a.y) / self.y_units * t)

    def at(self, s):
        """Interpolated (road, fwd, time, x, y, z) at distance s. Road/time are never interpolated
        across a road change: the nearest checkpoint's values are used (like the recorded pacers)."""
        i, t = self.locate(s)
        a, b = self.pts[i], self.pts[(i + 1) % self.n]
        near = a if t < 0.5 else b
        same_road = a.road == b.road and a.fwd == b.fwd and abs(a.time - b.time) < 0.5
        time = a.time + (b.time - a.time) * t if same_road else near.time
        return Pt(near.road, near.fwd, time, a.x + (b.x - a.x) * t, a.y + (b.y - a.y) * t, a.z + (b.z - a.z) * t)

    def tangent_heading(self, s, half_window=10.0):
        """Direction of travel as a Zwift heading (radians)."""
        a, b = self.at(s - half_window), self.at(s + half_window)
        return (math.pi / 2 + math.atan2(b.x - a.x, b.z - a.z)) % (2 * math.pi)

    def tangent_unit(self, s, half_window=10.0):
        a, b = self.at(s - half_window), self.at(s + half_window)
        norm = math.hypot(b.x - a.x, b.z - a.z) or 1.0
        return (b.x - a.x) / norm, (b.z - a.z) / norm

    def nearest_arc(self, x, z, hint=None, window=60):
        """Distance along the polyline of the point closest to (x, z)."""
        n = self.segments
        indexes = range(n) if hint is None else [(hint + k) % n for k in range(-window, window + 1)]
        best = None
        for i in indexes:
            a, b = self.pts[i], self.pts[(i + 1) % self.n]
            abx, abz = b.x - a.x, b.z - a.z
            denom = abx * abx + abz * abz
            t = clamp(((x - a.x) * abx + (z - a.z) * abz) / denom, 0.0, 1.0) if denom else 0.0
            d2 = (a.x + abx * t - x) ** 2 + (a.z + abz * t - z) ** 2
            if best is None or d2 < best[0]:
                best = (d2, i, t)
        _, i, t = best
        return self.cum[i] + (self.cum[i + 1] - self.cum[i]) * t, i


# ---------------------------------------------------------------- pacer simulation

def power_levels(flat_watts, climb_ratio=POWER_CLIMB_RATIO, descent_ratio=POWER_DESCENT_RATIO):
    """(descent, flat, climb) in watts. The table of standalone_power.py is hand-set; these are calculated."""
    flat = int(flat_watts + 0.5)
    return int(flat * descent_ratio + 0.5), flat, int(flat * climb_ratio + 0.5)


def power_at(poly, s, levels, threshold):
    descent, flat, climb = levels
    slope = poly.slope(s)
    if slope >= threshold:
        return climb
    if slope <= -threshold:
        return descent
    return flat


def simulate_speed(poly, levels, mass_kg, threshold, cda=CDA):
    """Integrates the pacer along the route. For a loop two laps are simulated and the second one is
    returned, so the speed at the start matches the speed at the end. Returns (T, [(s, v)...])
    sampled once per second."""
    laps = 2 if poly.closed else 1
    total = poly.length * laps
    s, v, t = 0.0, 8.0, 0.0
    ts, ss, vs = [0.0], [0.0], [v]
    while s < total:
        theta = math.atan(poly.grade(s))
        power = power_at(poly, s, levels, threshold)
        resistance = (poly.crr_at(s) * mass_kg * 9.81 * math.cos(theta) + mass_kg * 9.81 * math.sin(theta)
                      + 0.5 * AIR_DENSITY * cda * v * v)
        v = max(0.5, v + (power / max(v, 1.0) - resistance) / mass_kg * SIM_STEP_S)
        s += v * SIM_STEP_S
        t += SIM_STEP_S
        ts.append(t)
        ss.append(s)
        vs.append(v)

    def time_at(distance):
        k = clamp(bisect.bisect_left(ss, distance), 1, len(ss) - 1)
        return ts[k - 1] + (ts[k] - ts[k - 1]) * (distance - ss[k - 1]) / max(ss[k] - ss[k - 1], 1e-9)

    def lookup(tau, series):
        k = clamp(bisect.bisect_left(ts, tau), 1, len(ts) - 1)
        f = (tau - ts[k - 1]) / SIM_STEP_S
        return series[k - 1] + (series[k] - series[k - 1]) * f

    start_s = poly.length if poly.closed else 0.0
    t_start, t_end = time_at(start_s), time_at(start_s + poly.length)
    duration = t_end - t_start
    count = max(2, round(duration))
    step = duration / count
    samples = []
    for j in range(count):
        tau = t_start + j * step
        samples.append((lookup(tau, ss) - start_s, lookup(tau, vs)))
    return duration, samples


# ---------------------------------------------------------------- route.bin

def checkpoint_arcs(poly, checkpoints):
    """Distance along the lap of every <checkpoint> entry (they are listed in route order)."""
    arcs, hint = [], 0
    for cp in checkpoints:
        best = None
        for k in range(-5, 400):
            i = hint + k
            if poly.closed:
                i %= poly.segments
            elif not 0 <= i < poly.segments:
                continue
            a, b = poly.pts[i], poly.pts[(i + 1) % poly.n]
            abx, abz = b.x - a.x, b.z - a.z
            denom = abx * abx + abz * abz
            t = clamp(((cp.x - a.x) * abx + (cp.z - a.z) * abz) / denom, 0.0, 1.0) if denom else 0.0
            d2 = (a.x + abx * t - cp.x) ** 2 + (a.z + abz * t - cp.z) ** 2
            if a.road != cp.road or a.fwd != cp.fwd:
                d2 += 1e12                      # prefer the same road and direction
            if best is None or d2 < best[0]:
                best = (d2, i, poly.cum[i] + (poly.cum[i + 1] - poly.cum[i]) * t)
        arcs.append(best[2])
        hint = best[1]
    if poly.closed and arcs and arcs[0] > poly.length / 2:
        arcs[0] -= poly.length                  # the first entry is the start point, found at the end of the lap
    for i in range(1, len(arcs)):               # the closing entry is the start point again: end of the lap
        if arcs[i] < arcs[i - 1]:
            arcs[i] = poly.length if poly.closed else arcs[i - 1]
    return arcs


def progress_pointers(points, samples, route, zones, arcs):
    """ps_f36 and ps_f37 of every state, as the game writes them for a pacer:
    ps_f36 = index of the next <checkpoint> entry (1 .. N-1, back to 1 after the last one),
    ps_f37 = index in the XML <decision> list of the next decision: it moves to k + 1 when the pacer leaves the
    zone of decision k. A rider that follows the pacer uses them to know which turn to take."""
    count = len(points)
    f36 = [1] * count
    if len(arcs) > 2:
        ahead = arcs[1:]
        for j, (s, _) in enumerate(samples):
            passed = bisect.bisect_right(ahead, s)
            f36[j] = passed + 1 if passed < len(ahead) else 1
    f37 = [0] * count
    if zones and route.decisions:
        def inside(p):
            return {k for start, end, _, k in zones.get((p.road, p.fwd), ()) if start <= p.time <= end}
        states = [inside(p) for p in points]
        events, previous = [], states[-1] if len(states) else set()
        for j, now in enumerate(states):
            for k in previous - now:
                events.append((j, k))
            previous = now
        if events:
            pointer, by_state = events[0][1], collections.defaultdict(list)
            for j, k in events:
                by_state[j].append(k)
            for j in range(count):
                if j in by_state:
                    pointer = (max(by_state[j]) + 1) % len(route.decisions)
                f37[j] = pointer
    return f36, f37


def turn_signal(zones, p):
    """Nibble of aux3 for a state: the narrowest intersection zone of its road and direction that contains it."""
    if not zones:
        return 0
    hits = [(end - start, nibble) for start, end, nibble, _ in zones.get((p.road, p.fwd), ()) if start <= p.time <= end and nibble]
    return min(hits)[1] if hits else 0


def lane_offsets(points, count, args, course, left_traffic, road_data, wander, closed):
    """Signed distance from the centre line for every state (negative = the - side of the road) and the share of
    states whose road is in the limits table. The pacer rides LANE_POSITION of the way between the inner and the
    outer limit of its side of the road (outer scaled by the road width profile), plus a slow wander, and moves
    sideways smoothly."""
    sign = -1.0 if left_traffic else 1.0
    if args.lane is not None:                      # fixed distance, road limits ignored
        return [sign * args.lane] * count, 1.0
    limits, profile, _ = road_data
    inner, outer, known = [], [], 0
    for p in points:
        plus_side = p.fwd != left_traffic          # lane of the direction of travel: the + side of the centre line?
        lim = limits.get('%d:%d:%s' % (course, p.road, 'f' if plus_side else 'r'))
        if lim:
            known += 1
            low = lim[0]
            high = max(lim[1] * width_factor(profile, course, p.road, p.time), low + 1.0)
        else:
            low, high = FALLBACK_LIMITS
        inner.append(low)
        outer.append(high)

    def window(j):                                  # look ahead: be inside the next limits in time
        if closed:
            return [(j + k) % count for k in range(-1, LANE_LOOKAHEAD + 1)]
        return [min(count - 1, max(0, j + k)) for k in range(-1, LANE_LOOKAHEAD + 1)]

    desired = []
    for j in range(count):
        ks = window(j)
        low, high = max(inner[k] for k in ks), min(outer[k] for k in ks)
        if high - low < 2 * LANE_MARGIN_M + 0.2:
            desired.append((low + high) / 2)
            continue
        target = low + args.lane_position * (high - low) + wander[j]
        desired.append(clamp(target, low + LANE_MARGIN_M, high - LANE_MARGIN_M))
    lanes, current = [0.0] * count, desired[-1]    # two passes: the loop starts where it ended
    for pass_number in (0, 1):
        for j in range(count):
            current += clamp(desired[j] - current, -LANE_MAX_SPEED_MPS, LANE_MAX_SPEED_MPS)
            if pass_number:
                lanes[j] = sign * current
    return lanes, known / len(points)


def build_ghost(route, poly, args, pacer_id, course, road_data=None, zones=None):
    """Returns (Ghost, lap duration in s, share of the route whose road limits are known). One PlayerState per second."""
    weight = args.weight
    flat = args.watts if args.watts else args.wkg * weight
    levels = power_levels(flat, args.climb_ratio, args.descent_ratio)
    tt = args.bike == 'tt'
    cda = args.cda or CDA * (CDA_TT_FACTOR if tt else 1.0)
    duration, samples = simulate_speed(poly, levels, weight + (EXTRA_MASS_TT_KG if tt else EXTRA_MASS_KG), args.slope_threshold, cda)
    count = len(samples)
    average_speed = poly.length / duration
    start_distance = args.start_distance if args.start_distance is not None else route.leadin_distance
    total_distance = (route.leadin_distance + route.distance) or (start_distance + poly.length)
    t0 = round(start_distance / average_speed)
    rng = random.Random(route.name_hash or 1)

    # slow lateral wander of the pacer inside its lane (smooth, periodic)
    wander = [0.0]
    phi = 0.97
    for _ in range(count):
        wander.append(phi * wander[-1] + rng.gauss(0, args.wander * math.sqrt(1 - phi * phi)))
    wander = [w - (wander[-1] - wander[0]) * k / count for k, w in enumerate(wander[:-1])]

    headings = [poly.tangent_heading(s) for s, _ in samples]
    points = [poly.at(s) for s, _ in samples]
    left_traffic = args.left_traffic
    lanes, known = lane_offsets(points, count, args, course, left_traffic, road_data, wander, poly.closed)
    f36, f37 = progress_pointers(points, samples, route, zones, checkpoint_arcs(poly, route.checkpoints) if route.checkpoints else [])
    calories = t0 * (CALORIES_PER_WATT_PER_S * levels[1] + CALORIES_BASE_PER_S)
    ghost = udp_node_msgs_pb2.Ghost()
    ghost.player_id = pacer_id
    for j, (s, v) in enumerate(samples):
        p = points[j]
        power = power_at(poly, s, levels, args.slope_threshold)
        heading = headings[j]
        rate = (headings[(j + 1) % count] - heading + math.pi) % (2 * math.pi) - math.pi   # rad per second
        lean = round(clamp(1000000 + LEAN_PER_HEADING_RATE_SPEED * rate * v, 960000, 1040000))
        # position: centre line + lane. Sign convention measured on the recording:
        # roadPosition grows to the same side of the road *orientation*; travelling against it flips it.
        lane = lanes[j]
        road_position = ROAD_POSITION_CENTER + (1 if p.fwd else -1) * round(lane * ROAD_POSITION_UNITS_PER_METER)
        tx, tz = poly.tangent_unit(s)
        distance = start_distance + s
        rpm = CADENCE_BASE_RPM + CADENCE_RPM_PER_MPS * v if power > 0 else 0

        st = ghost.states.add()
        st.id = pacer_id
        st.worldTime = j * 1000
        st.distance = int(distance)
        st.roadTime = round(p.time * 1e6) + ROAD_TIME_OFFSET
        st.laps = 0
        st.speed = round(v * MM_PER_HOUR_PER_M_PER_S)
        st.roadPosition = road_position
        st.cadenceUHz = round(rpm * MICRO_HZ_PER_RPM)
        st.ps_f10 = 0
        st.heartrate = 0
        st.power = power
        st.heading = round(heading * 1e6)
        st.lean = lean
        st.climbing = int(route.leadin_ascent + poly.ascent_at(s))
        st.time = t0 + j
        st.f19 = (course << 16) | 0x11 | (4 if p.fwd else 0)
        st.aux3 = 0x0F | (turn_signal(zones, p) << 4) | (p.road << 8) | (0x2000000 if p.fwd else 0x1000000)
        st.progress = min(255, int(255 * distance / total_distance)) << 8
        st.justWatching = False
        st.calories = round(calories)
        st.x = p.x + lane * 100 * (-tz)
        st.y_altitude = p.y + Y_RIDER_OFFSET_M * poly.y_units
        st.z = p.z + lane * 100 * tx
        st.watchingRiderId = pacer_id
        st.groupId = 0
        st.sport = 0
        st.dist_lat = distance * 100
        st.world = course
        st.ps_f36 = f36[j]
        st.ps_f37 = f37[j]
        st.canSteer = False
        st.route = to_int32(route.name_hash)   # PlayerState.route is an int32: hashes >= 2^31 are negative
        st.activeSteer = False
        st.portal = False
        calories += CALORIES_PER_WATT_PER_S * power + CALORIES_BASE_PER_S
    return ghost, duration, known


# ---------------------------------------------------------------- profile.bin

def category_letter(wkg):
    """A: > 4 W/kg, B: 3.3 - 4, C: 2.5 - 3.2, D: < 2.5."""
    if wkg > 4.0:
        return 'A'
    if wkg >= 3.3:
        return 'B'
    if wkg >= 2.5:
        return 'C'
    return 'D'


def load_profile(path):
    profile = profile_pb2.PlayerProfile()
    with open(path, 'rb') as f:
        profile.ParseFromString(f.read())
    return profile


def profile_letter(profile):
    for attr in profile.public_attributes:
        if attr.id == PACE_PARTNER_LETTER_ATTR and attr.string_value:
            return attr.string_value.strip().upper()[:1]
    return None


def find_template(template, letter):
    """--template (optional) may be a profile.bin or a directory holding one profile.bin per category
    (found recursively; the category is read from the profile's letter attribute). Without it the
    built-in profiles are used."""
    if not template:
        return None
    if os.path.isfile(template):
        return template
    candidates = {}
    for root, _, files in os.walk(template):
        for name in sorted(files):
            if not name.lower().endswith('.bin') or 'route' in name.lower():
                continue
            path = os.path.join(root, name)
            try:
                found = profile_letter(load_profile(path))
            except Exception:
                continue
            if found:
                candidates.setdefault(found, path)
    if letter in candidates:
        return candidates[letter]
    if candidates:
        nearest = sorted(candidates)[0]
        print('  warning: no template for category %s in %s (found: %s); using %s'
              % (letter, template, ', '.join(sorted(candidates)), nearest))
        return candidates[nearest]
    raise SystemExit('no profile.bin with a category letter found in %s' % template)


def builtin_profile(letter):
    profile = profile_pb2.PlayerProfile()
    profile.ParseFromString(base64.b64decode(''.join(BUILTIN_PROFILES[letter])))
    return profile


def build_profile(args, pacer_id, route, base, letter):
    profile = profile_pb2.PlayerProfile()
    profile.CopyFrom(base)
    profile.id = pacer_id
    profile.weight_in_grams = round(args.weight * 1000)
    if args.first_name:
        profile.first_name = args.first_name
    if args.last_name:
        profile.last_name = args.last_name
    if args.height:
        profile.height_in_millimeters = round(args.height * 10)

    def attribute(attr_id):
        for attr in profile.public_attributes:
            if attr.id == attr_id:       # found by id, wherever it sits in the list
                return attr
        attr = profile.public_attributes.add()
        attr.id = attr_id
        return attr

    attribute(PACE_PARTNER_ROUTE_ATTR).number_value = route.name_hash
    attribute(PACE_PARTNER_LETTER_ATTR).string_value = letter
    return profile


def existing_pacer_ids(robopacers_dir):
    ids = {}
    if os.path.isdir(robopacers_dir):
        for folder in os.listdir(robopacers_dir):
            path = os.path.join(robopacers_dir, folder, 'profile.bin')
            if os.path.isfile(path):
                try:
                    ids[load_profile(path).id] = folder
                except Exception:
                    pass
    return ids


def choose_pacer_id(folder, robopacers_dir, requested):
    taken = existing_pacer_ids(robopacers_dir)
    if requested:
        if requested in taken and taken[requested] != folder:
            raise SystemExit('id %d is already used by RoboPacer "%s"' % (requested, taken[requested]))
        return requested
    for existing_id, existing_folder in taken.items():
        if existing_folder == folder:
            return existing_id   # regenerating: keep the same id
    candidate = RIDER_ID_BASE + zlib.crc32(folder.encode('utf-8')) % RIDER_ID_RANGE
    while candidate in taken:
        candidate += 1
    return candidate


# ---------------------------------------------------------------- peloton.txt

def register_peloton(config_path, folder, bots):
    config = {'pelotons': []}
    if os.path.isfile(config_path):
        with open(config_path, encoding='utf-8') as f:
            config = json.load(f)
    entries = config.setdefault('pelotons', [])
    entry = next((e for e in entries if isinstance(e, dict) and e.get('pacer') == folder), None)
    if entry is None:
        entry = {'pacer': folder}
        entries.append(entry)
    entry['bots'] = bots
    with open(config_path, 'w', encoding='utf-8') as f:
        json.dump(config, f, indent=2, ensure_ascii=False)


# ---------------------------------------------------------------- comparison with a recorded pacer

def compare_with_recording(poly, ghost, duration, recorded_path):
    rec_ghost = udp_node_msgs_pb2.Ghost()
    with open(recorded_path, 'rb') as f:
        rec_ghost.ParseFromString(f.read())
    rec, states = list(rec_ghost.states), list(ghost.states)
    arcs, hint = [], None
    for st in rec:
        arc, hint = poly.nearest_arc(st.x, st.z, hint)
        arcs.append(arc)
    synth_arc = [(st.dist_lat - states[0].dist_lat) / 100 for st in states]   # metres along the route
    synth_v = [st.speed / MM_PER_HOUR_PER_M_PER_S for st in states]

    def index_at(arc):
        return clamp(bisect.bisect_left(synth_arc, arc), 1, len(synth_arc) - 1)

    def synth_speed(arc):
        k = index_at(arc)
        f = (arc - synth_arc[k - 1]) / max(synth_arc[k] - synth_arc[k - 1], 1e-9)
        return synth_v[k - 1] + (synth_v[k] - synth_v[k - 1]) * clamp(f, 0, 1)

    def level(power, flat):
        return 0 if power < flat * 0.9 else (2 if power > flat * 1.05 else 1)

    def mode(values):
        return max(set(values), key=values.count)

    synth_flat = mode([st.power for st in states])
    rec_flat = mode([st.power for st in rec])
    rmse = math.sqrt(sum((synth_speed(a) - st.speed / MM_PER_HOUR_PER_M_PER_S) ** 2
                         for a, st in zip(arcs, rec)) / len(rec))
    same_power = sum(1 for a, st in zip(arcs, rec)
                     if level(states[index_at(a)].power, synth_flat) == level(st.power, rec_flat)) / len(rec)
    head_err, pos_err = [], []
    for a, st in zip(arcs, rec):
        d = (poly.tangent_heading(a) - st.heading / 1e6 + math.pi) % (2 * math.pi) - math.pi
        head_err.append(abs(d))
        p = poly.at(a)
        tx, tz = poly.tangent_unit(a)
        lane = (st.roadPosition - ROAD_POSITION_CENTER) / ROAD_POSITION_UNITS_PER_METER * (1 if p.fwd else -1)
        pos_err.append(math.hypot(p.x + lane * 100 * (-tz) - st.x, p.z + lane * 100 * tx - st.z) / 100)
    pos_err.sort()
    print('--- comparison with %s' % recorded_path)
    print('states              synthetic %d | recorded %d' % (len(states), len(rec)))
    recorded_s = (rec[-1].worldTime - rec[0].worldTime) / 1000 * len(rec) / max(len(rec) - 1, 1)
    print('lap time            synthetic %.0f s | recorded %.0f s (from worldTime)' % (duration, recorded_s))
    print('speed RMSE          %.2f m/s (same point of the route)' % rmse)
    print('power level match   %.1f %% (descent/flat/climb, flat = %d W synthetic | %d W recorded)'
          % (100 * same_power, synth_flat, rec_flat))
    print('heading error       mean %.2f deg' % math.degrees(sum(head_err) / len(head_err)))
    print('x/z from roadPos.   median error %.2f m, 95th pct %.2f m (checks the lateral convention)'
          % (pos_err[len(pos_err) // 2], pos_err[int(len(pos_err) * 0.95)]))
    signalled = [(a, st) for a, st in zip(arcs, rec) if (st.aux3 >> 4) & 0xf]
    if signalled or any((st.aux3 >> 4) & 0xf for st in states):
        match = sum(1 for a, st in zip(arcs, rec) if (states[index_at(a)].aux3 >> 4) & 0xf == (st.aux3 >> 4) & 0xf) / len(rec)
        hit = sum(1 for a, st in signalled if (states[index_at(a)].aux3 >> 4) & 0xf == (st.aux3 >> 4) & 0xf) / max(len(signalled), 1)
        print('turn signals        %.1f %% of the states agree; %.1f %% of the %d recorded signalling states'
              % (100 * match, 100 * hit, len(signalled)))
    if any(st.ps_f37 or st.ps_f36 > 1 for st in rec):
        near36 = sum(1 for a, st in zip(arcs, rec) if abs(states[index_at(a)].ps_f36 - st.ps_f36) <= 1) / len(rec)
        same37 = sum(1 for a, st in zip(arcs, rec) if states[index_at(a)].ps_f37 == st.ps_f37) / len(rec)
        print('route pointers      ps_f36 (checkpoint) within 1: %.1f %% | ps_f37 (decision) equal: %.1f %%' % (100 * near36, 100 * same37))
    print('climbing            synthetic %d..%d | recorded %d..%d'
          % (states[0].climbing, states[-1].climbing, rec[0].climbing, rec[-1].climbing))


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description='Create a RoboPacer (and optionally a peloton) from a Zwift route')
    ap.add_argument('--route', help='route name (e.g. "wandering flats"), nameHash, or the path of a route XML')
    ap.add_argument('--world', help='world of the route (name or number, e.g. "makuri islands"); much faster than searching them all')
    ap.add_argument('--assets', help='Zwift assets directory (the one that holds Worlds/); default: the usual install locations, else the assets of the version of ../cdn/gameassets/Zwift_Updates_Root/Zwift_ver_cur.xml, downloaded from the Zwift CDN')
    ap.add_argument('--routes-dir', help='alternatively: folder with already extracted worldN/routes/routes*.xml')
    ap.add_argument('--list', action='store_true', help='list the routes of --world (or of all worlds) and exit')
    ap.add_argument('--wkg', type=float, nargs='+', default=[2.5], help='pacer power(s) in W/kg; one RoboPacer per value')
    ap.add_argument('--weight', type=float, default=None, help="pacer weight in kg (default: the profile's, else 65)")
    ap.add_argument('--watts', type=float, default=None, help='flat-road power in W (default: wkg * weight)')
    ap.add_argument('--climb-ratio', type=float, default=POWER_CLIMB_RATIO,
                    help='power on climbs (slope >= threshold) as a multiple of the flat power (default %(default)s)')
    ap.add_argument('--descent-ratio', type=float, default=POWER_DESCENT_RATIO,
                    help='power on descents (slope <= -threshold) as a multiple of the flat power (default %(default)s)')
    ap.add_argument('--slope-threshold', type=int, default=SLOPE_THRESHOLD,
                    help='real grade in percent (the HUD shows it rounded) from which the pacer climbs / descends harder (default 3)')
    ap.add_argument('--slope-raw', action='store_true',
                    help='apply --slope-threshold to round(rise*100/run) on the raw coordinates, as pacers recorded with standalone_power.py do; '
                         'the real grade of the switch then depends on the physicsSlopeScale of the world')
    ap.add_argument('--bike', choices=('road', 'tt'), default='road', help='bike of the pacer: road (default) or tt (time trial bike and aero position: CdA 17%% lower and 4 kg heavier)')
    ap.add_argument('--crr', type=float, default=None, help='rolling resistance coefficient for the whole route, ignoring the road surfaces '
                    '(Zwift Insider: 0.004 pavement or hard packed sand, 0.0055 brick, 0.0065 cobbles or wood, 0.012 gravel, 0.016 dirt, 0.025 grass)')
    ap.add_argument('--cda', type=float, default=None, help='CdA in m2 (overrides --bike)')
    ap.add_argument('--height', type=float, default=None, help='pacer height in cm (default: keep the profile)')
    ap.add_argument('--first-name', default=None, help="default: keep the profile's")
    ap.add_argument('--last-name', default=None, help="default: keep the profile's")
    ap.add_argument('--letter', choices='ABCD', help='category letter (default from W/kg: A>4, B 3.3-4, C 2.5-3.2, D<2.5)')
    ap.add_argument('--traffic', choices=('left', 'right'), default=None, help="side of the road traffic keeps to (default: rightTraffic of the world's road.xml)")
    ap.add_argument('--course', type=int, default=None, help='course id (default: from the world of the route)')
    ap.add_argument('--template', help='use your own profile.bin (or a directory with one per category A-D) instead of the built-in profiles')
    ap.add_argument('--out', default=os.path.join(STORAGE_DIR, 'robopacers'), help='robopacers directory (default ../storage/robopacers)')
    ap.add_argument('--folder', help='folder name (only with a single --wkg)')
    ap.add_argument('--id', type=int, help='player id of the pacer (only with a single --wkg)')
    ap.add_argument('--lane-position', type=float, default=LANE_POSITION,
                    help='where the pacer rides in the lane of its road: 0 = inner limit, 0.5 = centred, 1 = outer edge (default %(default)s)')
    ap.add_argument('--lane', type=float, default=None, help='fixed distance from the road centre line in metres; ignores the road limits')
    ap.add_argument("--wander", type=float, default=0.65, help='lateral wander in metres (0 = none, default %(default)s)')
    ap.add_argument('--start-distance', type=float, default=None, help='initial "distance" field (default: lead-in length)')
    ap.add_argument('--peloton', type=int, help='also add a peloton with N bots to peloton.txt')
    ap.add_argument('--storage', default=STORAGE_DIR, help='storage directory, for peloton.txt (default ../storage)')
    ap.add_argument('--compare', help='route.bin recorded by Zwift to compare the synthetic pacer against')
    ap.add_argument('--dry-run', action='store_true', help='do not write any file')
    args = ap.parse_args()
    if args.crr is not None and args.crr <= 0:
        ap.error('--crr must be positive')
    if args.climb_ratio <= 0 or args.descent_ratio <= 0:
        ap.error('--climb-ratio and --descent-ratio must be positive')
    if (args.folder or args.id) and len(args.wkg) > 1:
        ap.error('--folder/--id need a single --wkg')

    if not args.route and not args.list:
        ap.error('--route is required (or --list)')
    world = world_number(args.world) if args.world else None
    from_assets = not args.routes_dir and not (args.route and os.path.isfile(args.route))
    assets = find_assets(args.assets) if (from_assets or args.list) else None
    if args.list:
        for number in ([world] if world else list(WORLD_TO_COURSE)):
            for label, name, name_hash, (_, _, distance) in asset_candidates(assets, [number]):
                print('%-26s %-12s %8.0f m  %s' % (label, name_hash, float(distance or 0), name))
        return 0
    xml_path = None
    if os.path.isfile(args.route):
        xml_path = args.route
        route, world = load_route_xml(xml_path), world_of(xml_path)
    elif args.routes_dir:
        xml_path = find_route_xml(args.route, args.routes_dir)
        route, world = load_route_xml(xml_path), world_of(xml_path)
    else:
        _, _, _, (world, data, _) = pick_route(args.route, asset_candidates(assets, [world] if world else list(WORLD_TO_COURSE)))
        route = parse_route_xml(data.decode('utf-8-sig'))
    if args.course is not None:
        course, course_name = args.course, 'course %d' % args.course
    elif world in WORLD_TO_COURSE:
        course, course_name = WORLD_TO_COURSE[world]
    else:
        ap.error('cannot tell the world of this route XML: pass --course')
    if world is None and args.course is not None:
        world = next((n for n, (c, _) in WORLD_TO_COURSE.items() if c == args.course), None)
    closed_with = close_loop(route)
    road_xml_text = find_road_xml(world, xml_path, args.assets)
    style_xml_text = find_world_file('roadstyle.xml', world, xml_path, args.assets)
    zones = None
    if not route.decisions:
        print('  note: this route has no <decision> list in its XML: no turn signals can be made, a rider following the pacer '
              'may take the wrong turn at intersections')
    else:
        road_xml = road_xml_text
        if road_xml is None:
            print('  warning: road.xml of the world not found (next to the routes folder, or in the game assets: --assets DIR): '
                  'no turn signals, a rider following the pacer may take the wrong turn at intersections')
        else:
            zones = turn_zones(route, intersection_markers(road_xml))
            print('  turn signals: %d of %d decisions placed on the road' % (sum(len(v) for v in zones.values()), len(route.decisions)))
    road_data = load_road_data() if args.lane is None else None
    right_traffic, slope_scale = world_settings(road_xml_text) if road_xml_text else (None, None)
    if args.traffic:
        right_traffic = args.traffic == 'right'
    if right_traffic is None:
        sys.exit('cannot tell which side of the road traffic keeps to: no <rightTraffic> in the road.xml of the world (it is looked '
                 'for next to the routes folder and in the game assets: --assets DIR). Give --traffic left|right to set it by hand.')
    args.left_traffic = not right_traffic
    poly = Polyline(route.points, y_units_per_meter(route, slope_scale))
    poly.slope_raw = args.slope_raw
    print('  world: %s-hand traffic, y_altitude %.0f units/m' % ('left' if args.left_traffic else 'right', poly.y_units))
    if args.crr is not None:
        poly.crr_override = args.crr
        print('  rolling resistance: %.4f for the whole route (--crr)' % args.crr)
    elif road_xml_text and style_xml_text:
        poly.set_surfaces(road_surfaces(road_xml_text, style_xml_text))
        share = collections.Counter(poly.surface)
        print('  surfaces: %s' % ', '.join('%.0f%% %s' % (100 * n / len(poly.surface), k) for k, n in share.most_common()))
    else:
        print('  note: road.xml/roadstyle.xml of the world not found: assuming pavement everywhere (too fast on dirt and gravel; --crr sets the rolling resistance)')
    if closed_with:
        print('  the highrescheckpoint list stops short of the first checkpoint: loop closed with %d lead-in checkpoints' % closed_with)
    print('Route "%s" (nameHash %d, %s): %d checkpoints, %.1f m (XML says %.1f m), ascent %.1f m (XML %.1f m), %s'
          % (route.name, route.name_hash, course_name, poly.n, poly.length, route.distance, poly.ascent, route.ascent,
             'closed loop' if poly.closed else 'OPEN route (the pacer will jump back to the start)'))

    for wkg in args.wkg:
        run = argparse.Namespace(**vars(args))
        run.wkg = wkg
        letter = args.letter or category_letter(wkg)
        template_path = find_template(args.template, letter)
        base = load_profile(template_path) if template_path else builtin_profile(letter)
        run.weight = args.weight or base.weight_in_grams / 1000 or 65.0
        folder = args.folder or '%g WKG - %s' % (wkg, re.sub(r'[\\/:*?"<>|]', '', route.name))
        pacer_id = choose_pacer_id(folder, args.out, args.id)
        ghost, duration, known = build_ghost(route, poly, run, pacer_id, course, road_data, zones)
        profile = build_profile(run, pacer_id, route, base, letter)
        route_bin, profile_bin = ghost.SerializeToString(), profile.SerializeToString()
        levels = power_levels(run.watts or wkg * run.weight, args.climb_ratio, args.descent_ratio)
        speeds = [st.speed / MM_PER_HOUR_PER_M_PER_S for st in ghost.states]
        print('category %s, %.1f kg, %d/%d/%d W (descent/flat/climb), template: %s'
              % (letter, run.weight, levels[0], levels[1], levels[2], template_path or 'built-in profile'))
        if args.lane is None:
            print('lane: %.0f%% of the route has road limits (%s), position %.2f' % (known * 100, os.path.join(road_data[2], 'road_limits.txt'), args.lane_position))
        print('%s: id %d, %d states, lap %.0f s (%d:%02d), average %.1f km/h, %d kB'
              % (folder, pacer_id, len(ghost.states), duration, duration // 60, duration % 60,
                 sum(speeds) / len(speeds) * 3.6, len(route_bin) // 1024))
        if args.compare:
            compare_with_recording(poly, ghost, duration, args.compare)
        if args.dry_run:
            continue
        target = os.path.join(args.out, folder)
        os.makedirs(target, exist_ok=True)
        with open(os.path.join(target, 'route.bin'), 'wb') as f:
            f.write(route_bin)
        with open(os.path.join(target, 'profile.bin'), 'wb') as f:
            f.write(profile_bin)
        print('  written to %s' % target)
        if args.peloton is not None:
            os.makedirs(args.storage, exist_ok=True)
            config_path = os.path.join(args.storage, 'peloton.txt')
            register_peloton(config_path, folder, args.peloton)
            print('  peloton of %d bots registered in %s' % (args.peloton, config_path))
    if not args.dry_run:
        print('Restart the server so the new RoboPacers are loaded.')


if __name__ == '__main__':
    sys.exit(main())
