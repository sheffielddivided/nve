#!/usr/bin/env python3
"""Lag lista over seNorge-celler (1 x 1 km) som hører til hvert strømområde.

Kjøres sjelden – bare hvis grensene for budområdene endres. Resultatet
(scripts/senorge_celler.json) brukes av hent_hydrologi.py.

Fremgangsmåte:
  1. Henter polygonene for budområdene NO1–NO5 fra NVEs kartjeneste (Nettomraader/Budomraade).
  2. Forenkler polygonene (Douglas–Peucker, 1 km toleranse) og ber NVEs geoprosesseringstjeneste
     SeNorgeCeller om celle-ID-ene innenfor hvert polygon.
  3. Bruker hver andre celle i begge retninger (et rutenett med 2 km avstand), som holder
     godt for arealsnitt og gir en firedel så mange celler å hente.
  4. Beholder bare celler som er helt på land ifølge seNorge2018 sin landandel (MET Norge), der
     alle celler innen 2 km er minst halvparten land og ingen er land i nabolandene.
     Polygonene dekker sjø, og NVE-API-et avviser celler det ikke har data for – særlig langs
     kysten og riksgrensen. Uten dette filteret måtte nesten hver forespørsel deles opp.
  5. Tester cellene mot GridTimeSeries-API-et (både snø- og vannbalansetemaene) og fjerner
     de få som likevel avvises.

Celle-ID = rad * 1195 + kolonne i seNorge-rutenettet (UTM 33, øvre venstre hjørne -75000, 8000000).

Bruk:
    python3 scripts/lag_senorge_celler.py
"""

import json
import os
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_FILE = os.path.join(HERE, 'senorge_celler.json')

BUDOMRADER = ('https://kart.nve.no/enterprise/rest/services/Nettomraader/MapServer/0/query'
              '?where=1%3D1&outFields=budomr&returnGeometry=true&outSR=25833&f=json')
GP = 'https://gis3.nve.no/arcgis/rest/services/geoprocessing/SeNorgeCeller/GPServer/SeNorgeCeller'
LAF = ('https://thredds.met.no/thredds/dodsC/senorge/geoinfo/seNorge2018_max_laf_UTM33.nc.dods'
       '?land_area_fraction%5B0:1:0%5D%5B0:1:1549%5D%5B0:1:1194%5D')
GTS = 'https://gts.nve.no/api/AggregationTimeSeries/ByCellIndexCsv'
NCOLS, NROWS = 1195, 1550
STEP = 2
AREAS = ['NO1', 'NO2', 'NO3', 'NO4', 'NO5']


def get_json(url, data=None, timeout=300):
    with urllib.request.urlopen(url, data, timeout=timeout) as res:
        return json.load(res)


def douglas_peucker(pts, tol):
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        a, b = stack.pop()
        (ax, ay), (bx, by) = pts[a], pts[b]
        dx, dy = bx - ax, by - ay
        length = (dx * dx + dy * dy) ** .5 or 1e-9
        dmax, imax = 0, None
        for i in range(a + 1, b):
            px, py = pts[i]
            d = abs(dy * (px - ax) - dx * (py - ay)) / length
            if d > dmax:
                dmax, imax = d, i
        if imax is not None and dmax > tol:
            keep[imax] = True
            stack += [(a, imax), (imax, b)]
    return [p for p, k in zip(pts, keep) if k]


def simplify_ring(ring, tol=1000):
    # En lukket ring deles i to ved punktet lengst fra startpunktet.
    x0, y0 = ring[0]
    m = max(range(len(ring)), key=lambda i: (ring[i][0] - x0) ** 2 + (ring[i][1] - y0) ** 2)
    pts = douglas_peucker(ring[:m + 1], tol) + douglas_peucker(ring[m:], tol)[1:]
    return [[round(x), round(y)] for x, y in pts]


def polygons():
    data = get_json(BUDOMRADER)
    out = {}
    for f in data['features']:
        name = f['attributes']['budomr'].replace(' ', '')
        out[name] = [simplify_ring(r) for r in f['geometry']['rings']]
    return out


def cells_in_polygon(rings):
    poly = json.dumps({'rings': rings, 'spatialReference': {'wkid': 25833}})
    job = get_json(GP + '/submitJob', urllib.parse.urlencode({'f': 'json', 'in_polygon': poly}).encode())
    jid = job['jobId']
    while True:
        time.sleep(5)
        status = get_json(f'{GP}/jobs/{jid}?f=json')['jobStatus']
        if status not in ('esriJobSubmitted', 'esriJobExecuting', 'esriJobWaiting'):
            break
    if status != 'esriJobSucceeded':
        raise RuntimeError(f'SeNorgeCeller feilet: {status}')
    value = get_json(f'{GP}/jobs/{jid}/results/resultat?f=json')['value']
    return (json.loads(value) if isinstance(value, str) else value)['SeNorgeCeller']


def land_fraction():
    with urllib.request.urlopen(LAF, timeout=600) as res:
        b = res.read()
    i = b.index(b'\nData:\n') + 7
    n = struct.unpack('>I', b[i:i + 4])[0]
    assert n == NCOLS * NROWS, n
    return struct.unpack(f'>{n}f', b[i + 8:i + 8 + 4 * n])


# Temaene fra snømodellen (rr, tm, swe, qtt) og fra vannbalansemodellen (gwb_*) har litt ulike
# cellemasker. En celle brukes bare hvis den godtas av begge.
TEST_THEMES = ('tm', 'gwb_q')


def accepted(cells):
    return all(accepted_by(theme, cells) for theme in TEST_THEMES)


def accepted_by(theme, cells):
    body = json.dumps({'Theme': theme, 'StartDate': '2023-01-01', 'EndDate': '2023-01-01', 'Format': 'json',
                       'Method': 'avg', 'CellIndexCsv': ','.join(map(str, cells))}).encode()
    for attempt in range(6):
        try:
            get_json(urllib.request.Request(GTS, body, {'Content-Type': 'application/json'}), timeout=120)
            return True
        except urllib.error.HTTPError as e:
            if b'key was not present' in e.read():
                return False
        except Exception:
            pass
        time.sleep(5 * (attempt + 1))
    raise RuntimeError('NVE-API-et svarer ikke')


def rejected(cells):
    """Finn cellene API-et avviser ved å halvere lista til feilen er isolert."""
    if accepted(cells):
        return []
    if len(cells) == 1:
        return cells
    m = len(cells) // 2
    return rejected(cells[:m]) + rejected(cells[m:])


def runs(cells, step=STEP):
    """Pakk sorterte ID-er som [første, antall] der ID-ene i et løp øker med `step`."""
    out = []
    for c in sorted(cells):
        if out and out[-1][0] + out[-1][1] * step == c:
            out[-1][1] += 1
        else:
            out.append([c, 1])
    return out


def interior(cell, laf, norway, radius=2):
    """Helt på land, alt innen `radius` km minst halvt land, og ikke nær land utenfor Norge."""
    if laf[cell] < 99.5:
        return False
    r0, c0 = divmod(cell, NCOLS)
    for dr in range(-radius, radius + 1):
        for dc in range(-radius, radius + 1):
            r, c = r0 + dr, c0 + dc
            if not (0 <= r < NROWS and 0 <= c < NCOLS):
                return False
            q = r * NCOLS + c
            if laf[q] < 50:
                return False
            if q not in norway and laf[q] > 0:
                return False
    return True


def main():
    polys = polygons()
    laf = land_fraction()
    cand = {area: cells_in_polygon(polys[area]) for area in AREAS}
    norway = {c for cells in cand.values() for c in cells}
    seen = set()
    result = {}
    for area in AREAS:
        land = [c for c in sorted(cand[area])
                if (c // NCOLS) % STEP == 0 and (c % NCOLS) % STEP == 0
                and c not in seen and interior(c, laf, norway)]
        bad = set()
        for i in range(0, len(land), 500):
            bad.update(rejected(land[i:i + 500]))
        good = [c for c in land if c not in bad]
        seen.update(good)
        result[area] = runs(good)
        print(f'{area}: {len(cand[area])} celler i polygonet, {len(land)} på land, {len(bad)} avvist, '
              f'{len(good)} brukes', file=sys.stderr, flush=True)

    out = {
        'beskrivelse': (f'Hver {STEP}. seNorge-celle i begge retninger på land innenfor hvert budområde. '
                        'Celler nærmere enn 2 km fra kysten eller riksgrensen er utelatt.'),
        'km2_per_celle': STEP * STEP,
        'kilder': {
            'budomrader': 'NVE, Nettomraader/Budomraade (kart.nve.no)',
            'celler': 'NVE, geoprocessing/SeNorgeCeller (gis3.nve.no)',
            'landandel': 'MET Norge, seNorge2018_max_laf_UTM33.nc (thredds.met.no)',
        },
        'rutenett': {'ncols': NCOLS, 'nrows': NROWS, 'xmin': -75000, 'ymax': 8000000, 'celle_m': 1000, 'epsg': 25833},
        'steg': STEP,
        'format': 'omrader: liste med [første celle-ID, antall]; ID-ene i et løp øker med «steg»',
        'omrader': result,
    }
    with open(OUT_FILE, 'w', encoding='utf-8') as f:
        json.dump(out, f, ensure_ascii=False, separators=(',', ':'))
        f.write('\n')
    print(f'Skrev {os.path.normpath(OUT_FILE)}', file=sys.stderr)


if __name__ == '__main__':
    main()
