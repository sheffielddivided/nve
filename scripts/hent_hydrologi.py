#!/usr/bin/env python3
"""Hent hydrologiske ukeserier per strømområde (NO1–NO5) fra NVEs seNorge-data.

NVE beregner daglige verdier for nedbør, temperatur, snø, avrenning og markvann
på et rutenett med 1 x 1 km celler over hele landet (seNorge / GridTimeSeries,
https://api.nve.no/doc/gridtimeseries-data-gts/). Seriene går tilbake til 1957.

Skriptet ber API-et om arealsnittet over landceller i hvert strømområde
(AggregationTimeSeries/ByCellIndexCsv) og lager ukeverdier etter ISO-uke.
Hvilke celler som hører til hvert område, står i scripts/senorge_celler.json
(laget av scripts/lag_senorge_celler.py fra NVEs kart over budområder). For å
holde belastningen på NVE nede er det hver andre celle i begge retninger, altså
et rutenett med 2 km avstand. Det endrer arealsnittene svært lite.

NVE oppgir døgnverdiene med dato for slutten av døgnet (kl. 06 UTC). Her flyttes
de til dagen før, slik at verdien for en dag gjelder fra kl. 06 den dagen.

Resultatet skrives til docs/hydrologi.json. Uten --full hentes bare de siste
ukene på nytt og flettes inn i eksisterende fil.

Bruk:
    python3 scripts/hent_hydrologi.py            # oppdater de siste 8 ukene
    python3 scripts/hent_hydrologi.py --full     # hent alt fra 1957 (tar lang tid)
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
CELL_FILE = os.path.join(HERE, 'senorge_celler.json')
OUT_FILE = os.path.join(HERE, '..', 'docs', 'hydrologi.json')

API = 'https://gts.nve.no/api/AggregationTimeSeries/ByCellIndexCsv'
OSLO = ZoneInfo('Europe/Oslo')
AREAS = ['NO1', 'NO2', 'NO3', 'NO4', 'NO5']

# Første hele ISO-uke med data (seriene starter 1. januar 1957, som er en tirsdag).
# Snømodellen (swe, qtt) starter 1. september 1957; de seriene begynner uka etter.
FIRST_DAY = date(1957, 1, 7)
FIRST_DAY_SNOW = date(1957, 9, 2)
NODATA = 65535

# Hvor mye som hentes per kall. API-et avviser forespørsler over ca. 90 kB (ca. 11 000 celler).
BATCH_CELLS = 8000
CHUNK_DAYS = 3653  # ti år

# (nøkkel, tema i API-et, ukeverdi, navn, enhet, desimaler)
VARIABLES = [
    ('nedbor',        'rr',         'sum',  'Nedbør',                     'mm',  1),
    ('temperatur',    'tm',         'mean', 'Temperatur',                 '°C',  2),
    ('sno',           'swe',        'last', 'Snømengde (vannekvivalent)', 'mm',  1),
    ('vanntilforsel', 'qtt',        'sum',  'Regn og snøsmelting',        'mm',  1),
    ('avrenning',     'gwb_q',      'sum',  'Avrenning',                  'mm',  1),
    ('markvann',      'gwb_sssrel', 'mean', 'Vannmetning i jord',         '%',   1),
]
THEME_START = {'swe': FIRST_DAY_SNOW, 'qtt': FIRST_DAY_SNOW}

# Rimelige grenser for arealsnitt per døgn. NVE har enkelte døgn med ødelagte felt
# (f.eks. vannmetning på over 20 000 % 4.–5. januar 2024); slike døgn regnes som manglende.
VALID = {
    'rr': (0, 300), 'tm': (-50, 40), 'swe': (0, 5000), 'qtt': (0, 300),
    'gwb_q': (0, 300), 'gwb_sssrel': (0, 100),
}

UKEVERDI = {
    'sum':  'sum av døgnverdiene i uka',
    'mean': 'snitt av døgnverdiene i uka',
    'last': 'verdi siste dag i uka',
}


# ── Celler ──────────────────────────────────────────────────────────────
def load_cells():
    with open(CELL_FILE, encoding='utf-8') as f:
        data = json.load(f)
    cells = {}
    for area, runs in data['omrader'].items():
        step = data.get('steg', 1)
        cells[area] = [start + i * step for start, n in runs for i in range(n)]
    return cells, data


# ── API ─────────────────────────────────────────────────────────────────
class NoData(Exception):
    """NVE mangler data for minst én dag i tidsrommet."""


def post(body, attempts=6):
    data = json.dumps(body).encode()
    req = urllib.request.Request(API, data, {'Content-Type': 'application/json'})
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=300) as res:
                return json.load(res)
        except urllib.error.HTTPError as e:
            msg = e.read()[:300].decode('utf-8', 'replace')
            # En ugyldig celle eller en dato uten data er ikke noe nytt forsøk retter opp.
            if 'no elements' in msg:
                raise NoData(msg) from None
            if 'key was not present' in msg:
                raise RuntimeError(f'NVE avviste forespørselen: {msg}') from None
            err = f'HTTP {e.code}: {msg}'
        except Exception as e:  # nettverksfeil, tidsavbrudd, ugyldig JSON
            err = str(e)
        if attempt + 1 < attempts:
            time.sleep(min(60, 5 * 2 ** attempt))
    raise RuntimeError(f'Ga opp etter {attempts} forsøk: {err}')


def area_daily(theme, cells, start, end):
    """Arealsnitt per døgn fra start til og med end, som liste (None = mangler)."""
    days = (end - start).days + 1
    total = [0.0] * days
    weight = [0] * days
    # Døgnet som starter kl. 06 dag D har dato D+1 i API-et.
    api_start, api_end = start + timedelta(days=1), end + timedelta(days=1)
    for i in range(0, len(cells), BATCH_CELLS):
        batch = cells[i:i + BATCH_CELLS]
        try:
            res = post({
                'Theme': theme, 'StartDate': api_start.isoformat(), 'EndDate': api_end.isoformat(),
                'Format': 'json', 'Method': 'avg', 'CellIndexCsv': ','.join(map(str, batch)),
            })
        except NoData:
            # NVE mangler enkeltdager (f.eks. 8. oktober 2026). Del opp til dagen er funnet.
            if days == 1:
                print(f'  {theme}: ingen data for {start}', flush=True)
                return [None]
            mid = start + timedelta(days=days // 2 - 1)
            return area_daily(theme, cells, start, mid) + area_daily(theme, cells, mid + timedelta(days=1), end)
        values = res.get('Data') or []
        if values and isinstance(values[0], list):
            values = values[0]
        if len(values) != days:
            raise RuntimeError(f'{theme} {start}–{end}: fikk {len(values)} verdier, ventet {days}')
        lo, hi = VALID.get(theme, (-NODATA, NODATA))
        for d, v in enumerate(values):
            if v is None or v != v or not lo <= v <= hi:
                continue
            total[d] += v * len(batch)
            weight[d] += len(batch)
    # Et døgn regnes bare med hvis alle bolkene hadde gyldig verdi.
    return [t / w if w == len(cells) else None for t, w in zip(total, weight)]


def fetch_daily(theme, cells, start, end):
    out = []
    s = start
    while s <= end:
        e = min(end, s + timedelta(days=CHUNK_DAYS - 1))
        out += area_daily(theme, cells, s, e)
        s = e + timedelta(days=1)
    return out


# ── Ukeverdier ──────────────────────────────────────────────────────────
def weekly(daily, start, how, digits):
    """Gjør døgnverdier fra mandag `start` om til {(iso_aar, iso_uke): (verdi, dager)}.

    `dager` er antall dager i uka som er hentet (under 7 bare for inneværende uke).
    Enkeltdager NVE mangler hoppes over i verdien; uker uten noen gyldig dag får None.
    """
    weeks = {}
    for i, v in enumerate(daily):
        y, w, _ = (start + timedelta(days=i)).isocalendar()
        weeks.setdefault((y, w), []).append(v)
    out = {}
    for k, vals in weeks.items():
        ok = [v for v in vals if v is not None]
        if not ok:
            v = None
        elif how == 'sum':
            # Skaler opp hvis enkeltdager mangler, så ukesummen blir sammenlignbar.
            v = round(sum(ok) * len(vals) / len(ok), digits)
        elif how == 'mean':
            v = round(sum(ok) / len(ok), digits)
        else:
            v = round(ok[-1], digits)
        out[k] = (v, len(vals))
    return out


def monday(d):
    return d - timedelta(days=d.weekday())


def week_key(y, w):
    return f'{y}-{w}'


def load_existing():
    try:
        with open(OUT_FILE, encoding='utf-8') as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--full', action='store_true', help=f'hent alt fra {FIRST_DAY.year}')
    ap.add_argument('--uker', type=int, default=8, help='antall uker som hentes på nytt (standard 8)')
    ap.add_argument('--omrader', default=','.join(AREAS), help='kommaseparert liste, f.eks. NO1,NO5')
    ap.add_argument('--variabler', default=','.join(v[0] for v in VARIABLES),
                    help='kommaseparert liste, f.eks. sno,avrenning')
    args = ap.parse_args()

    cells, cell_meta = load_cells()
    areas = [a for a in args.omrader.split(',') if a in cells]
    # Eksisterende fil leses også ved --full, slik at områder som ikke hentes nå beholdes.
    existing = load_existing()

    # Siste hele døgn med observasjoner er det som sluttet kl. 06 i dag. API-et har også
    # prognoser noen dager fram, men de tas ikke med.
    end = datetime.now(OSLO).date() - timedelta(days=1)
    start = FIRST_DAY if args.full or existing is None else max(FIRST_DAY, monday(end) - timedelta(weeks=args.uker))

    # Eksisterende ukeverdier, slik at bare uker fra `start` erstattes.
    series = {a: {} for a in AREAS}
    if existing:
        for a, cols in existing.get('serier', {}).items():
            for i, k in enumerate(existing['uker']):
                row = {v[0]: cols[v[0]][i] for v in VARIABLES if v[0] in cols}
                row['dager'] = existing.get('dager', {}).get(a, [7] * len(existing['uker']))[i]
                series.setdefault(a, {})[k] = row
    first_new = start.isocalendar()
    first_new = (first_new[0], first_new[1])

    wanted = set(args.variabler.split(','))
    for a in areas:
        for key, theme, how, _name, _unit, digits in VARIABLES:
            if key not in wanted:
                continue
            t0 = time.time()
            first = max(start, THEME_START.get(theme, FIRST_DAY))
            daily = fetch_daily(theme, cells[a], first, end)
            weeks = weekly(daily, first, how, digits)
            for (y, w), (v, n) in weeks.items():
                row = series[a].setdefault(week_key(y, w), {})
                row[key] = v
                row['dager'] = n
            print(f'{a} {key}: {len(weeks)} uker ({time.time() - t0:.0f} s)', flush=True)
        # Uker fra og med `start` som ikke kom med nå (f.eks. framtidige), fjernes.
        for k in list(series[a]):
            y, w = map(int, k.split('-'))
            if (y, w) >= first_new and all(series[a][k].get(v[0]) is None for v in VARIABLES):
                del series[a][k]
        # Skriv etter hvert område, så en lang kjøring ikke mister alt hvis den avbrytes.
        write(series, cells, cell_meta, end)


def write(series, cells, cell_meta, end):
    all_weeks = sorted({k for a in series for k in series[a]}, key=lambda k: tuple(map(int, k.split('-'))))
    if not all_weeks:
        sys.exit('Fikk ingen data; beholder eksisterende fil.')

    out = {
        'kilde': 'NVE seNorge (GridTimeSeries, gts.nve.no), arealsnitt over landceller per strømområde',
        'oppdatert': end.isoformat(),
        'variabler': {
            key: {'tema': theme, 'navn': name, 'enhet': unit, 'ukeverdi': UKEVERDI[how]}
            for key, theme, how, name, unit, _ in VARIABLES
        },
        'omrader': {a: {'celler': len(cells[a]), 'km2': len(cells[a]) * cell_meta.get('km2_per_celle', 1)}
                    for a in AREAS if a in cells},
        'celler': cell_meta.get('beskrivelse', ''),
        'uker': all_weeks,
        'dager': {a: [series[a].get(k, {}).get('dager') for k in all_weeks] for a in AREAS},
        'serier': {
            a: {key: [series[a].get(k, {}).get(key) for k in all_weeks] for key, *_ in VARIABLES}
            for a in AREAS
        },
    }
    tmp = OUT_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(out, f, ensure_ascii=False, separators=(',', ':'))
        f.write('\n')
    os.replace(tmp, OUT_FILE)
    print(f'Skrev {len(all_weeks)} uker for {len(AREAS)} områder til {os.path.normpath(OUT_FILE)}')


if __name__ == '__main__':
    main()
