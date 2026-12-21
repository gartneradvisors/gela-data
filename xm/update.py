"""Datos del mercado eléctrico colombiano desde la API pública de XM (2026-12-20).

XM (filial de ISA) opera el Sistema Interconectado Nacional y administra el
Mercado de Energía Mayorista. Su API (servapibi.xm.com.co, sin clave) expone unas
240 métricas: precio de bolsa, embalses, aportes hídricos, generación por recurso,
demanda, intercambios con Ecuador, etc.

Este script baja TODO el catálogo, sin escoger variables a mano:

  1. xm/catalog.json: ListadoMetricas tal cual lo da XM (métrica, entidad, unidad,
     granularidad, descripción).
  2. xm/lists/<Metrica>__<Entidad>.json: listados de referencia (recursos, agentes,
     embalses, ríos...) para poner nombre a los códigos.
  3. xm/series/<Metrica>/<Entidad>/<AAAA>.json: cada serie, una por año, con todos
     sus códigos. Las horarias se guardan agregadas por día (suma, promedio, mín.,
     máx.) para que el repo no explote; diarias, mensuales y anuales van tal cual.
  4. xm/sistema.json: todas las métricas a nivel Sistema en un solo archivo, desde
     el inicio. Es lo que más conviene leer primero (Explorer y Whispers).
  5. xm/index.json: qué hay, desde cuándo, hasta cuándo, cuántos códigos y en qué
     archivos. Incluye `whispers_since`: fecha en que XM entró como fuente de
     Whispers (a mitad del experimento de 8 semanas).

Incremental: cada corrida vuelve a pedir los últimos REFRESH_DAYS días (XM
reliquida: TX1, TX2, TXR) y sigue el histórico hacia atrás hasta START con un
presupuesto de tiempo; lo que falte lo retoma la corrida siguiente (xm/state.json).

Solo estadística pública del sector eléctrico: sin datos personales ni de clientes.

Uso:
  python xm/update.py                       (corrida normal)
  python xm/update.py --start 2015-01-01    (histórico más largo)
  python xm/update.py --only PrecBolsNaci,VoluUtilDiarEner
  python xm/update.py --budget 30           (minutos de histórico en esta corrida)
"""
import argparse
import json
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
BASE = 'https://servapibi.xm.com.co'
STATE = ROOT / 'state.json'
TODAY = datetime.now(timezone.utc).date()
UA = {'User-Agent': 'gela-data (datos abiertos XM; +https://github.com/gartneradvisors/gela-data)',
      'Connection': 'close'}
WHISPERS_SINCE = '2026-12-20'   # XM entra a Whispers a mitad del experimento: anotarlo siempre
REFRESH_DAYS = 45
MAX_FILE = 20 * 1024 * 1024     # tools/guard.py frena a partir de 25 MB
WORKERS = 4

# Granularidad de XM -> (endpoint, días máximos por consulta, clave de la lista en la respuesta)
PERIODS = {
    'HourlyEntities': ('hourly', 30, 'HourlyEntities'),
    'DailyEntities': ('daily', 30, 'DailyEntities'),
    'MonthlyEntities': ('monthly', 731, 'MonthlyEntities'),
    'AnnualEntities': ('annual', 366, 'AnnualEntities'),
}
HOURS = [f'Hour{h:02d}' for h in range(1, 25)]
LOG = []


def log(*a):
    s = ' '.join(str(x) for x in a)
    print(s, flush=True)
    LOG.append(s)


def slug(s):
    return ''.join(c if c.isalnum() or c in '-_' else '_' for c in str(s))


def post(endpoint, body, tries=4):
    """POST a la API de XM con reintentos. Devuelve el JSON o None."""
    url = f'{BASE}/{endpoint}'
    for i in range(tries):
        try:
            r = requests.post(url, json=body, headers=UA, timeout=90)
            if r.status_code == 200:
                return r.json()
            if r.status_code in (400, 404):
                return None
        except (requests.RequestException, ValueError) as e:
            if i == tries - 1:
                log(f'  ! {endpoint} {body.get("MetricId")}/{body.get("Entity")}: {e}')
        time.sleep(2 * (i + 1))
    return None


def items(js, key):
    """Aplana Items[].<key>[] en filas (date, values)."""
    out = []
    for it in (js or {}).get('Items') or []:
        d = (it.get('Date') or '')[:10]
        for e in it.get(key) or []:
            v = e.get('Values') if isinstance(e.get('Values'), dict) else e
            out.append((d, v))
    return out


def num(x):
    try:
        if x in (None, ''):
            return None
        return float(x)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- catálogo

def catalog():
    js = post('lists', {'MetricId': 'ListadoMetricas'}) or post('Lists', {'MetricId': 'ListadoMetricas'})
    rows = [v for _, v in items(js, 'ListEntities')]
    if not rows:
        log('No llegó el ListadoMetricas de XM; uso el catálogo guardado.')
        old = ROOT / 'catalog.json'
        return json.loads(old.read_text())['metrics'] if old.exists() else []
    keep = ['MetricId', 'MetricName', 'Entity', 'MaxDays', 'Type', 'Url', 'Filter', 'MetricUnits', 'MetricDescription']
    metrics = [{k: r.get(k) for k in keep if k in r} for r in rows]
    metrics.sort(key=lambda m: (m.get('MetricId') or '', m.get('Entity') or ''))
    write(ROOT / 'catalog.json', {'updated': TODAY.isoformat(), 'source': f'{BASE}/lists ListadoMetricas',
                                  'count': len(metrics), 'metrics': metrics})
    log(f'Catálogo: {len(metrics)} combinaciones métrica/entidad')
    return metrics


def fetch_list(m):
    js = post('lists', {'MetricId': m['MetricId'], 'Entity': m['Entity']})
    rows = [v for _, v in items(js, 'ListEntities')]
    if rows:
        write(ROOT / 'lists' / f"{slug(m['MetricId'])}__{slug(m['Entity'])}.json",
              {'metric': m['MetricId'], 'entity': m['Entity'], 'updated': TODAY.isoformat(), 'rows': rows})
    return len(rows)


# ---------------------------------------------------------------- series

def windows(start, end, days):
    """Ventanas [a, b] de como mucho `days` días, sin cruzar de año (un archivo por año)."""
    a = start
    while a <= end:
        b = min(a + timedelta(days=days - 1), end, date(a.year, 12, 31))
        yield a, b
        a = b + timedelta(days=1)


CODE_NAMES = {}   # nombres que XM manda dentro de la propia serie (p. ej. la actividad CIIU)
CODE_KEYS = ('code', 'Code', 'codigo', 'Codigo', 'Name', 'name', 'Nombre', 'nombre')


def xm_code(v, entity):
    """Código de la fila: XM lo llama distinto según la entidad (code, Name...). Si no hay ninguno
    conocido, el primer texto que no sea número. Antes caía en el nombre de la entidad y los ríos,
    embalses y áreas quedaban todos bajo un solo código (corregido 2026-12-20)."""
    for k in CODE_KEYS:
        if v.get(k) not in (None, ''):
            return str(v[k])
    for k, x in v.items():
        if isinstance(x, str) and x.strip() and num(x) is None and not k.lower().startswith('hour'):
            return x.strip()
    return entity


def save_debug(m, js, key):
    """Una muestra cruda por granularidad y entidad (xm/debug/) para revisar el formato de XM."""
    p = ROOT / 'debug' / f"{m['Type']}__{slug(m['Entity'])}.json"
    if p.exists():
        return
    try:
        it = (js.get('Items') or [])[0]
        sample = {'metric': m['MetricId'], 'date': it.get('Date'), 'rows': (it.get(key) or [])[:3]}
        write(p, sample)
    except Exception:  # noqa: BLE001
        pass


def pull(m, a, b):
    """Una ventana de una serie -> {fecha: {código: valores}}."""
    ep, _, key = PERIODS[m['Type']]
    js = post(ep, {'MetricId': m['MetricId'], 'Entity': m['Entity'],
                   'StartDate': a.isoformat(), 'EndDate': b.isoformat(), 'Filter': []})
    if js is None:
        return None
    save_debug(m, js, key)
    out = defaultdict(dict)
    for d, v in items(js, key):
        code = xm_code(v, m['Entity'])
        if v.get('Subactivity') and code not in CODE_NAMES:
            CODE_NAMES[code] = str(v['Subactivity']).strip()
        if m['Type'] == 'HourlyEntities':
            hs = [num(v.get(h)) for h in HOURS]
            hs = [x for x in hs if x is not None]
            if not hs:
                continue
            out[d][code] = [round(sum(hs), 6), round(sum(hs) / len(hs), 6), min(hs), max(hs), len(hs)]
        else:
            val = num(v.get('Value'))
            if val is None:
                # Algunas métricas traen varios campos numéricos: se guardan todos
                extra = {k: num(x) for k, x in v.items() if k not in ('code', 'Code', 'Id') and num(x) is not None}
                if not extra:
                    continue
                out[d][code] = extra
            else:
                out[d][code] = val
    return out


def series_dir(m):
    return ROOT / 'series' / slug(m['MetricId']) / slug(m['Entity'])


def load_year(m, y):
    p = series_dir(m) / f'{y}.json'
    if not p.exists():
        return {}
    js = json.loads(p.read_text())
    return {d: dict(zip(js['codes'], row)) for d, row in zip(js['dates'], js['rows'])}


def save_year(m, y, data):
    """Formato compacto: códigos una vez, una fila por fecha (null si falta)."""
    data = {d: v for d, v in data.items() if v}
    if not data:
        return None
    dates = sorted(data)
    codes = sorted({c for v in data.values() for c in v})
    rows = [[data[d].get(c) for c in codes] for d in dates]
    hourly = m['Type'] == 'HourlyEntities'
    doc = {'metric': m['MetricId'], 'entity': m['Entity'], 'unit': m.get('MetricUnits'),
           'granularity': m['Type'], 'year': y,
           'cell': ['sum', 'mean', 'min', 'max', 'hours'] if hourly else 'value',
           'codes': codes, 'dates': dates, 'rows': rows}
    p = series_dir(m) / f'{y}.json'
    txt = json.dumps(doc, ensure_ascii=False, separators=(',', ':'))
    if len(txt.encode()) > MAX_FILE and hourly:
        # Demasiados códigos: se deja solo el promedio diario por código
        doc['cell'] = 'mean'
        doc['rows'] = [[(x[1] if isinstance(x, list) else x) for x in r] for r in rows]
        txt = json.dumps(doc, ensure_ascii=False, separators=(',', ':'))
    if len(txt.encode()) > MAX_FILE:
        log(f'  ! {m["MetricId"]}/{m["Entity"]} {y}: {len(txt) // 1048576} MB, no se guarda (supera el límite)')
        return None
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(txt)
    return {'year': y, 'dates': len(dates), 'codes': len(codes), 'first': dates[0], 'last': dates[-1]}


def update_series(m, start, end):
    """Baja [start, end] de una serie y fusiona con lo guardado. Devuelve nº de ventanas sin respuesta."""
    _, days, _ = PERIODS[m['Type']]
    fails = 0
    by_year = defaultdict(dict)
    for a, b in windows(start, end, days):
        got = pull(m, a, b)
        if got is None:
            fails += 1
            continue
        by_year[a.year].update(got)
    for y, new in by_year.items():
        if not new:
            continue
        old = load_year(m, y)
        old.update(new)
        save_year(m, y, old)
    return fails


# ---------------------------------------------------------------- resumen

def build_index(metrics, state):
    idx = []
    for m in metrics:
        if m.get('Type') not in PERIODS:
            continue
        d = series_dir(m)
        years = sorted(int(p.stem) for p in d.glob('*.json')) if d.exists() else []
        first = last = None
        codes = 0
        if years:
            a = json.loads((d / f'{years[0]}.json').read_text())
            z = json.loads((d / f'{years[-1]}.json').read_text())
            first, last, codes = a['dates'][0], z['dates'][-1], len(z['codes'])
        k = f"{m['MetricId']}|{m['Entity']}"
        idx.append({'metric': m['MetricId'], 'name': m.get('MetricName'), 'entity': m['Entity'],
                    'unit': m.get('MetricUnits'), 'granularity': m['Type'],
                    'description': m.get('MetricDescription'),
                    'path': f"xm/series/{slug(m['MetricId'])}/{slug(m['Entity'])}/<year>.json",
                    'years': years, 'first': first, 'last': last, 'codes': codes,
                    'backfilled_to': state['series'].get(k, {}).get('back')})
    return idx


def is_energy(m):
    """kWh, MWh, GWh sin '/': se suma por día. COP/kWh, %, m3/s...: se promedia."""
    u = str(m.get('MetricUnits') or '').lower().replace(' ', '')
    return '/' not in u and u.endswith('wh')


def build_sistema(metrics, by_src=()):
    """Todas las métricas a nivel Sistema, una columna por métrica, una fila por fecha."""
    cols, data = [], defaultdict(dict)
    for m in metrics:
        if m.get('Entity') != 'Sistema' or m.get('Type') not in PERIODS:
            continue
        d = series_dir(m)
        if not d.exists():
            continue
        col = f"{m['MetricId']}"
        meta = {'id': col, 'name': m.get('MetricName'), 'unit': m.get('MetricUnits'), 'granularity': m['Type']}
        any_val = False
        for p in sorted(d.glob('*.json')):
            js = json.loads(p.read_text())
            for dt, row in zip(js['dates'], js['rows']):
                x = row[0] if row else None
                if isinstance(x, list):          # horaria: suma si es energía (kWh), promedio si es precio, %, etc.
                    x = x[0] if is_energy(m) else x[1]
                    meta['daily'] = 'sum' if is_energy(m) else 'mean'
                if isinstance(x, (int, float)):
                    data[dt][col] = x
                    any_val = True
        if any_val:
            cols.append(meta)
    # Participación de cada fuente en la generación del día (%), para el Explorer y Whispers
    for fm in by_src:
        if fm['MetricId'] != 'Gene':
            continue
        d = series_dir(fm)
        groups = set()
        for p in sorted(d.glob('*.json')) if d.exists() else []:
            js = json.loads(p.read_text())
            for dt, row in zip(js['dates'], js['rows']):
                tot = sum(v for v in row if isinstance(v, (int, float)))
                if tot <= 0:
                    continue
                for g, v in zip(js['codes'], row):
                    if isinstance(v, (int, float)):
                        data[dt][f'GenePct_{g}'] = round(100 * v / tot, 2)
                        groups.add(g)
        for g in sorted(groups):
            cols.append({'id': f'GenePct_{g}', 'name': f'Participación {g} en la generación (%)', 'unit': '%',
                         'granularity': 'DailyEntities', 'derived': 'Gene por Recurso x EnerSource (GELA)'})
    dates = sorted(data)
    write(ROOT / 'sistema.json', {
        'updated': TODAY.isoformat(), 'whispers_since': WHISPERS_SINCE,
        'columns': cols, 'dates': dates,
        'rows': [[data[d].get(c['id']) for c in cols] for d in dates]})
    return len(cols), len(dates)


# Fuente de cada planta (EnerSource de ListadoRecursos) -> grupo. Agrupación de GELA, no de XM.
SOURCE_GROUP = {'AGUA': 'Hídrica', 'RAD SOLAR': 'Solar', 'VIENTO': 'Eólica', 'GAS': 'Gas', 'CARBON': 'Carbón',
                'ACPM': 'Líquidos', 'COMBUSTOLEO': 'Líquidos', 'JET-A1': 'Líquidos', 'GLP': 'Líquidos',
                'BAGAZO': 'Biomasa', 'BIOGAS': 'Biomasa', 'BIOMASA': 'Biomasa'}
BY_SOURCE = ('Gene', 'GeneIdea', 'GeneProgDesp')


def source_map():
    p = ROOT / 'lists' / 'ListadoRecursos__Sistema.json'
    if not p.exists():
        return {}
    out = {}
    for r in json.loads(p.read_text()).get('rows') or []:
        if isinstance(r, dict) and r.get('Code'):
            src = str(r.get('EnerSource') or '').strip().upper()
            out[str(r['Code'])] = SOURCE_GROUP.get(src, src.title() or 'Sin clasificar')
    return out


def build_by_source(metrics):
    """Generación por fuente: suma diaria de cada planta (entidad Recurso) según su fuente de energía.
    Deja xm/series/<Métrica>/Fuente/<año>.json (kWh por día) y la entrada en el catálogo."""
    smap = source_map()
    if not smap:
        return []
    extra = []
    for mid in BY_SOURCE:
        m = next((x for x in metrics if x.get('MetricId') == mid and x.get('Entity') == 'Recurso'), None)
        d = series_dir(m) if m else None
        if not d or not d.exists():
            continue
        fm = {'MetricId': mid, 'MetricName': f"{m.get('MetricName', mid).replace(' por Recurso', '')} por Fuente (suma de plantas, GELA)",
              'Entity': 'Fuente', 'Type': 'DailyEntities', 'MetricUnits': m.get('MetricUnits'),
              'MetricDescription': 'Suma diaria de la generación de cada planta según su fuente en ListadoRecursos de XM '
                                   '(AGUA=Hídrica, RAD SOLAR=Solar, VIENTO=Eólica, GAS, CARBON, líquidos, biomasa).'}
        for p in sorted(d.glob('*.json')):
            js = json.loads(p.read_text())
            agg = defaultdict(lambda: defaultdict(float))
            for dt, row in zip(js['dates'], js['rows']):
                for code, x in zip(js['codes'], row):
                    v = x[0] if isinstance(x, list) else x
                    if isinstance(v, (int, float)):
                        agg[dt][smap.get(code, 'Sin clasificar')] += v
            save_year(fm, int(p.stem), {dt: {k: round(v, 3) for k, v in g.items()} for dt, g in agg.items()})
        extra.append(fm)
    return extra


def build_names():
    """Código -> nombre desde los listados (recursos, agentes, embalses, ríos...), para los desplegables."""
    names = {}
    for p in sorted((ROOT / 'lists').glob('*.json')):
        try:
            rows = json.loads(p.read_text()).get('rows') or []
        except Exception:  # noqa: BLE001
            continue
        for r in rows:
            if not isinstance(r, dict):
                continue
            ck = next((k for k in r if k.lower() in ('code', 'codigo', 'código') or k.lower().endswith('code')), None)
            nk = next((k for k in r if 'name' in k.lower() or 'nombre' in k.lower()), None)
            if ck and nk and r.get(ck) and r.get(nk):
                names.setdefault(str(r[ck]), str(r[nk]).strip())
    old = ROOT / 'names.json'
    if old.exists():   # los nombres de series (CIIU) solo llegan cuando se baja esa ventana: no se pierden
        try:
            for k, v in json.loads(old.read_text()).items():
                names.setdefault(k, v)
        except Exception:  # noqa: BLE001
            pass
    for k, v in CODE_NAMES.items():
        names.setdefault(k, v)
    write(ROOT / 'names.json', names)
    return len(names)


def write(p, obj):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False, separators=(',', ':')))


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--start', default='2018-01-01', help='Hasta dónde llega el histórico')
    ap.add_argument('--only', default='', help='MetricId separados por coma')
    ap.add_argument('--budget', type=float, default=35, help='Minutos para histórico en esta corrida')
    args = ap.parse_args()
    t0 = time.time()
    start = date.fromisoformat(args.start)
    only = {x.strip() for x in args.only.split(',') if x.strip()}

    state = json.loads(STATE.read_text()) if STATE.exists() else {'series': {}}
    state.setdefault('series', {})
    metrics = catalog()
    if not metrics:
        log('Sin catálogo: nada que hacer.')
        sys.exit(1)
    todo = [m for m in metrics if not only or m['MetricId'] in only]

    # 1) Listados de referencia (nombres de recursos, agentes, embalses...)
    lists = [m for m in todo if m.get('Type') == 'ListsEntities' and m['MetricId'] != 'ListadoMetricas']
    with ThreadPoolExecutor(WORKERS) as ex:
        n = sum(ex.map(fetch_list, lists))
    log(f'Listados: {len(lists)} ({n} filas)')

    series = [m for m in todo if m.get('Type') in PERIODS]

    # 2) Lo reciente primero: últimos REFRESH_DAYS días de todo (XM reliquida)
    recent = max(start, TODAY - timedelta(days=REFRESH_DAYS))

    def refresh(m):
        k = f"{m['MetricId']}|{m['Entity']}"
        s = state['series'].setdefault(k, {})
        a = recent
        if m['Type'] in ('MonthlyEntities', 'AnnualEntities'):
            a = max(start, date(TODAY.year - 1, 1, 1))
        fails = update_series(m, a, TODAY)
        s['recent'] = TODAY.isoformat()
        s.setdefault('back', a.isoformat())
        s['fails'] = fails
        return fails

    with ThreadPoolExecutor(WORKERS) as ex:
        fails = sum(ex.map(refresh, series))
    log(f'Reciente: {len(series)} series ({fails} ventanas sin respuesta)')
    STATE.write_text(json.dumps(state, indent=1, ensure_ascii=False))

    # 3) Histórico hacia atrás, por bloques de un año, mientras quede presupuesto
    deadline = t0 + args.budget * 60
    pending = [m for m in series
               if date.fromisoformat(state['series'][f"{m['MetricId']}|{m['Entity']}"]['back']) > start]
    pending.sort(key=lambda m: (m['Entity'] != 'Sistema', m['MetricId']))   # Sistema primero

    def backfill(m):
        if time.time() > deadline:
            return 0
        k = f"{m['MetricId']}|{m['Entity']}"
        s = state['series'][k]
        back = date.fromisoformat(s['back'])
        b = back - timedelta(days=1)
        a = max(start, date(b.year, 1, 1))
        if a > b:
            return 0
        update_series(m, a, b)
        s['back'] = a.isoformat()
        return 1

    rounds = 0
    while pending and time.time() < deadline:
        with ThreadPoolExecutor(WORKERS) as ex:
            done = sum(ex.map(backfill, pending))
        rounds += 1
        STATE.write_text(json.dumps(state, indent=1, ensure_ascii=False))
        pending = [m for m in pending
                   if date.fromisoformat(state['series'][f"{m['MetricId']}|{m['Entity']}"]['back']) > start]
        if not done:
            break
    log(f'Histórico: {rounds} vuelta(s); quedan {len(pending)} series por completar hasta {start}')

    # 4) Resúmenes para la app
    by_src = build_by_source(metrics)
    log(f'Generación por fuente: {len(by_src)} métricas')
    idx = build_index(metrics + by_src, state)
    ncols, ndates = build_sistema(metrics, by_src)
    log(f'names.json: {build_names()} códigos con nombre')
    write(ROOT / 'index.json', {
        'updated': datetime.now(timezone.utc).isoformat(timespec='minutes'),
        'source': 'XM S.A. E.S.P., API pública servapibi.xm.com.co',
        'whispers_since': WHISPERS_SINCE,
        'whispers_note': 'Fuente añadida a Whispers el 2026-12-20, a mitad del experimento de 8 semanas: '
                         'los resultados antes y después de esa fecha no son comparables sin separarlos.',
        'start': args.start, 'pending_backfill': len(pending),
        'hourly_cell': ['sum', 'mean', 'min', 'max', 'hours'],
        'series': idx})
    log(f'sistema.json: {ncols} métricas x {ndates} días · index.json: {len(idx)} series')
    log(f'Listo en {(time.time() - t0) / 60:.1f} min')


if __name__ == '__main__':
    main()
