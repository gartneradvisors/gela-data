"""Radar de fondos y convocatorias (2026-12-02).

Deja en fondos/calls.json, para GELA Tracker (Explorer > Fondos y convocatorias)
y para la página de fondos del portal:

  1. Convocatorias de la UE abiertas o por abrir, desde la API pública de búsqueda
     del Funding & Tenders Portal (SEDIA): subvenciones (Horizon Europe, LIFE,
     Digital Europe, EIC, Innovation Fund, ESF+...) y licitaciones y convocatorias
     de acción exterior (EuropeAid).
  2. Licitaciones de servicios de consultoría, estudios, medio ambiente e I+D en
     TED (API v3, pública): sirven sobre todo a consultoras.
  3. Páginas oficiales vigiladas (IKI, develoPPP, DEG, Global Gateway, fundaciones):
     huella del texto para saber cuándo cambian y las fechas futuras que mencionan.

Solo información pública. Nunca nombres de clientes ni perfiles: el cruce con
proyectos se hace en la app y en el portal, no aquí.

Uso: python fondos/update.py [--only sedia,ted,watch]
"""
import argparse
import hashlib
import json
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
OUT = ROOT / 'calls.json'
STATE = ROOT / 'state.json'
DEBUG = ROOT / 'debug'
TODAY = datetime.now(timezone.utc).date()
UA = {'User-Agent': 'Mozilla/5.0 (gela-data; radar de fondos; +https://github.com/gartneradvisors/gela-data)'}
LOG = []


def log(*a):
    s = ' '.join(str(x) for x in a)
    print(s, flush=True)
    LOG.append(s)


def plain(html, n=None):
    if not html:
        return ''
    t = BeautifulSoup(str(html), 'lxml').get_text(' ', strip=True)
    t = re.sub(r'\s+', ' ', t).strip()
    return t[:n] if n else t


def first(v):
    if isinstance(v, list):
        return v[0] if v else None
    return v


def iso(v):
    """'2027-01-20T17:00:00.000+0000' o '20270120' -> '2027-01-20'."""
    v = first(v)
    if not v:
        return None
    s = str(v)
    m = re.match(r'(\d{4})-(\d{2})-(\d{2})', s)
    if m:
        return '-'.join(m.groups())
    m = re.match(r'(\d{4})(\d{2})(\d{2})', s)
    if m:
        return '-'.join(m.groups())
    return None


# ------------------------------------------------------------------ SEDIA
SEDIA = 'https://api.tech.ec.europa.eu/search-api/prod/rest/search'
FORTHCOMING, OPEN, CLOSED = '31094501', '31094502', '31094503'
STATUS = {FORTHCOMING: 'por abrir', OPEN: 'abierta', CLOSED: 'cerrada'}
TOPIC_URL = 'https://ec.europa.eu/info/funding-tenders/opportunities/portal/screen/opportunities/topic-details/{}'
TENDER_URL = 'https://ec.europa.eu/info/funding-tenders/opportunities/portal/screen/opportunities/tender-details/{}'
# Programa por el prefijo del identificador (estable en el portal)
PROG = [
    (r'^HORIZON-EIC', 'EIC'), (r'^HORIZON-MISS', 'Horizon Europe: Misiones'), (r'^HORIZON-CL5', 'Horizon Europe: Clima, energía y movilidad'),
    (r'^HORIZON-CL6', 'Horizon Europe: Alimentos, bioeconomía y medio ambiente'), (r'^HORIZON-CL4', 'Horizon Europe: Digital e industria'),
    (r'^HORIZON-CL3', 'Horizon Europe: Seguridad'), (r'^HORIZON-CL2', 'Horizon Europe: Cultura y sociedad'), (r'^HORIZON-CL1', 'Horizon Europe: Salud'),
    (r'^HORIZON-WIDERA', 'Horizon Europe: Ampliación'), (r'^HORIZON-MSCA', 'Horizon Europe: Marie Curie'), (r'^HORIZON-ERC', 'Horizon Europe: ERC'),
    (r'^HORIZON-INFRA', 'Horizon Europe: Infraestructuras'), (r'^HORIZON-JU|^HORIZON-.*-JU-', 'Horizon Europe: Empresas comunes'), (r'^HORIZON', 'Horizon Europe'),
    (r'^LIFE', 'LIFE'), (r'^DIGITAL', 'Digital Europe'), (r'^INNOVFUND', 'Innovation Fund'), (r'^ESF', 'ESF+'), (r'^SMP', 'Mercado Único (SMP)'),
    (r'^CEF', 'Mecanismo Conectar Europa'), (r'^ERASMUS', 'Erasmus+'), (r'^CREA', 'Europa Creativa'), (r'^EU4H', 'EU4Health'), (r'^EMFAF', 'Pesca y acuicultura'),
    (r'^AGRIP', 'Promoción agroalimentaria'), (r'^CERV', 'Ciudadanía y valores'), (r'^I3', 'Inversiones Interregionales en Innovación'), (r'^EDF', 'Fondo Europeo de Defensa'),
    (r'^RFCS', 'Carbón y Acero'), (r'^SOCPL', 'Política social'), (r'^EUAF', 'Antifraude'), (r'^JUST', 'Justicia'), (r'^UCPM', 'Protección civil'),
    (r'^EuropeAid|^EUROPEAID', 'Acción exterior de la UE (EuropeAid)'),
]


def programme(ident):
    for rx, name in PROG:
        if re.search(rx, ident or ''):
            return name
    return None


def sedia_page(types, statuses, page, size=100):
    q = {'bool': {'must': [{'terms': {'type': types}}, {'terms': {'status': statuses}}]}}
    files = {
        'query': ('blob', json.dumps(q), 'application/json'),
        'languages': ('blob', json.dumps(['en']), 'application/json'),
    }
    params = {'apiKey': 'SEDIA', 'text': '***', 'pageSize': size, 'pageNumber': page}
    last = None
    for attempt in range(3):
        try:
            r = requests.post(SEDIA, params=params, files=files, headers=UA, timeout=60)
            if r.status_code == 200:
                return r.json()
            last = f'{r.status_code} {r.text[:200]}'
            log('SEDIA', last)
        except Exception as e:  # red
            last = str(e)
            log('SEDIA error', e)
        time.sleep(3 * (attempt + 1))
    raise RuntimeError(f'SEDIA no respondió: {last}')


def budget_of(meta, ident):
    """Del JSON budgetOverview: total del tema y rango por proyecto (EUR)."""
    raw = first(meta.get('budgetOverview'))
    out = {}
    if not raw:
        return out
    try:
        b = json.loads(raw)
    except Exception:
        return out
    tot, mins, maxs = 0, [], []
    for actions in (b.get('budgetTopicActionMap') or {}).values():
        for a in actions or []:
            if ident and not str(a.get('action', '')).startswith(ident):
                continue
            for yv in (a.get('budgetYearMap') or {}).values():
                try:
                    tot += float(yv)
                except Exception:
                    pass
            for k, dest in (('minContribution', mins), ('maxContribution', maxs)):
                try:
                    if a.get(k) is not None:
                        dest.append(float(a[k]))
                except Exception:
                    pass
    if tot:
        out['total'] = round(tot)
    if mins:
        out['min'] = round(min(mins))
    if maxs:
        out['max'] = round(max(maxs))
    if out:
        out['currency'] = 'EUR'
    return out


def sedia():
    rows, seen = [], set()
    for types, kind in ((['1'], 'subvencion'), (['2'], 'licitacion'), (['8'], 'otra')):
        page, total = 1, None
        while True:
            j = sedia_page(types, [FORTHCOMING, OPEN], page)
            res = j.get('results') or []
            total = j.get('totalResults', total)
            if page == 1:
                DEBUG.mkdir(exist_ok=True)
                (DEBUG / f'sedia-{kind}.json').write_text(json.dumps(res[:3], ensure_ascii=False, indent=1)[:60000])
            for it in res:
                m = it.get('metadata') or {}
                ident = first(m.get('identifier')) or first(m.get('reference')) or it.get('reference')
                if not ident or ident in seen:
                    continue
                seen.add(ident)
                st = first(m.get('status'))
                dls = sorted({d for d in (iso(x) for x in (m.get('deadlineDate') or [])) if d})
                upcoming = [d for d in dls if d >= TODAY.isoformat()]
                if dls and not upcoming:
                    continue  # ya cerró aunque el índice siga diciendo abierta
                title = first(m.get('title')) or it.get('title') or it.get('summary') or ident
                is_tender = kind == 'licitacion'
                rows.append({
                    'id': f'eu:{ident}', 'src': 'sedia', 'kind': kind,
                    'title': plain(title, 300), 'ident': ident,
                    'call': first(m.get('callIdentifier')), 'callTitle': plain(first(m.get('callTitle')), 200) or None,
                    'programme': programme(ident) or ('Acción exterior de la UE' if is_tender else 'Programa de la UE'),
                    'status': STATUS.get(str(st), 'abierta'),
                    'opens': iso(m.get('startDate')), 'deadline': upcoming[0] if upcoming else None, 'deadlines': dls,
                    'actions': [plain(x, 80) for x in (m.get('typesOfAction') or [])][:4],
                    'budget': budget_of(m, ident),
                    'keywords': [plain(x, 60) for x in (m.get('keywords') or [])][:20],
                    'text': plain(first(m.get('descriptionByte')) or it.get('content') or it.get('summary'), 900),
                    'url': first(m.get('url')) or (TENDER_URL if is_tender else TOPIC_URL).format(ident),
                })
            log(f'SEDIA {kind}: página {page}, {len(res)} resultados (total {total})')
            if not res or page * 100 >= int(total or 0) or page >= 40:
                break
            page += 1
            time.sleep(0.5)
    return rows


# ------------------------------------------------------------------ TED
TED = 'https://api.ted.europa.eu/v3/notices/search'
# Servicios de consultoría, estudios, I+D y medio ambiente (CPV)
CPV = ['79400000', '79411000', '79419000', '73000000', '73200000', '90700000', '90711000', '71313000', '79311000', '66171000', '72221000']
TED_FIELDS = ['publication-number', 'notice-title', 'buyer-name', 'buyer-country', 'deadline-receipt-tender-date-lot', 'publication-date',
              'classification-cpv', 'notice-type', 'estimated-value-proc', 'estimated-value-cur-proc']


def tval(v, lang=('spa', 'eng', 'deu', 'fra')):
    """Los campos de TED vienen como lista o como {idioma: [texto]}."""
    if isinstance(v, dict):
        for l in lang:
            if v.get(l):
                return first(v[l])
        for x in v.values():
            return first(x)
        return None
    return first(v)


def ted():
    since = (TODAY - timedelta(days=45)).strftime('%Y%m%d')
    q = f"classification-cpv IN ({' '.join(CPV)}) AND publication-date >= {since}"
    rows, page = [], 1
    while page <= 10:
        body = {'query': q, 'fields': TED_FIELDS, 'page': page, 'limit': 250, 'scope': 'ACTIVE', 'paginationMode': 'PAGE_NUMBER'}
        r = requests.post(TED, json=body, headers={**UA, 'Accept': 'application/json'}, timeout=60)
        if r.status_code != 200:
            raise RuntimeError(f'TED {r.status_code}: {r.text[:300]}')
        j = r.json()
        notices = j.get('notices') or []
        if page == 1:
            DEBUG.mkdir(exist_ok=True)
            (DEBUG / 'ted.json').write_text(json.dumps(notices[:3], ensure_ascii=False, indent=1)[:40000])
        for n in notices:
            pub = n.get('publication-number')
            if not pub:
                continue
            dls = sorted({d for d in (iso(x) for x in (n.get('deadline-receipt-tender-date-lot') or [])) if d})
            up = [d for d in dls if d >= TODAY.isoformat()]
            if dls and not up:
                continue  # ya cerró
            val, cur = first(n.get('estimated-value-proc')), first(n.get('estimated-value-cur-proc'))
            try:
                budget = {'total': round(float(val)), 'currency': cur or 'EUR'} if val else {}
            except Exception:
                budget = {}
            rows.append({
                'id': f'ted:{pub}', 'src': 'ted', 'kind': 'licitacion', 'title': plain(tval(n.get('notice-title')), 300) or pub, 'ident': pub,
                'buyer': plain(tval(n.get('buyer-name')), 160), 'buyerCountry': first(n.get('buyer-country')),
                'programme': 'Contratación pública en Europa (TED)', 'status': 'abierta',
                'opens': iso(n.get('publication-date')), 'deadline': up[0] if up else None, 'deadlines': dls,
                'cpv': sorted({str(x) for x in (n.get('classification-cpv') or [])})[:8],
                'budget': budget, 'keywords': [], 'text': '', 'url': f'https://ted.europa.eu/es/notice/-/detail/{pub}',
            })
        log(f'TED: página {page}, {len(notices)} avisos')
        if len(notices) < 250:
            break
        page += 1
    return rows


# ------------------------------------------------------------------ páginas vigiladas
WATCH = [
    dict(id='iki', name='IKI: convocatorias (Large, Medium y Small Grants)', url='https://www.international-climate-initiative.com/PAGE30-1', cat='iki'),
    dict(id='iki-mg', name='IKI Medium Grants', url='https://www.international-climate-initiative.com/en/find-funding/medium-grants/', cat='iki'),
    dict(id='iki-sg', name='IKI Small Grants', url='https://www.international-climate-initiative.com/en/find-funding/small-grants/small-grants-2025/', cat='iki'),
    dict(id='developpp', name='develoPPP Classic (Förderdatenbank)', url='https://www.foerderdatenbank.de/FDB/Content/DE/Foerderprogramm/Bund/BMZ/Entwicklungspartnerschaften-develoPPP-Classic.html', cat='developpp'),
    dict(id='deg-upscaling', name='DEG Up-Scaling', url='https://www.deginvest.de/Unsere-L%C3%B6sungen/Up-Scaling/index-2.html', cat='deg-upscaling'),
    dict(id='gg-esm', name='Global Gateway Early-Stage Investment Mechanism', url='https://enlargement.ec.europa.eu/funding-technical-assistance/enest-global-gateway-investment-hub/global-gateway-early-stage-investment-mechanism-new-call-proposals-designed-provide-financial_en', cat='gg-esm'),
    dict(id='gif', name='Global Innovation Fund: cómo aplicar', url='https://www.globalinnovation.fund/frequently-asked-questions', cat='gif'),
    dict(id='eic-acc', name='EIC Accelerator', url='https://eic.ec.europa.eu/eic-funding-opportunities/eic-accelerator_en', cat='eic-accelerator'),
    dict(id='if-sme', name='Innovation Fund: convocatoria pymes', url='https://climate.ec.europa.eu/areas-action/eu-funding-climate-action/innovation-fund/calls-proposals/if26-sme-call_en', cat='innovation-fund'),
    dict(id='eif-investeu', name='EIF InvestEU: convocatoria a gestores', url='https://www.eif.org/InvestEU/equity_products_calls/index.htm', cat='eif-investeu'),
    dict(id='roots-siinc', name='Roots of Impact: SIINC', url='https://roots-of-impact.org/siinc/', cat='roots'),
    dict(id='fase', name='FASE', url='https://fa-se.de/', cat='fase'),
    dict(id='bonventure', name='BONVENTURE: inversores', url='https://www.bonventure.de/investors/', cat='bonventure'),
]
MONTHS = {
    'january': 1, 'february': 2, 'march': 3, 'april': 4, 'may': 5, 'june': 6, 'july': 7, 'august': 8, 'september': 9, 'october': 10, 'november': 11, 'december': 12,
    'januar': 1, 'februar': 2, 'märz': 3, 'maerz': 3, 'mai': 5, 'juni': 6, 'juli': 7, 'oktober': 10, 'dezember': 12,
    'enero': 1, 'febrero': 2, 'marzo': 3, 'abril': 4, 'mayo': 5, 'junio': 6, 'julio': 7, 'agosto': 8, 'septiembre': 9, 'octubre': 10, 'noviembre': 11, 'diciembre': 12,
}


def dates_in(text, today=None):
    """Fechas futuras (hasta dos años) que menciona una página, con su contexto."""
    today = today or TODAY
    found = {}
    pats = [
        (r'\b(\d{1,2})\.\s?(\d{1,2})\.\s?(20\d{2})\b', lambda m: (int(m[3]), int(m[2]), int(m[1]))),
        (r'\b(\d{1,2})\.?\s+([A-Za-zäéáíóú]+)\s+(20\d{2})\b', lambda m: (int(m[3]), MONTHS.get(m[2].lower()), int(m[1]))),
        (r'\b([A-Za-zäéáíóú]+)\s+(\d{1,2}),?\s+(20\d{2})\b', lambda m: (int(m[3]), MONTHS.get(m[1].lower()), int(m[2]))),
        (r'\b(20\d{2})-(\d{2})-(\d{2})\b', lambda m: (int(m[1]), int(m[2]), int(m[3]))),
    ]
    for rx, fn in pats:
        for m in re.finditer(rx, text):
            try:
                y, mo, d = fn(m)
                if not mo:
                    continue
                dt = date(y, mo, d)
            except Exception:
                continue
            if dt < today or dt > today + timedelta(days=730):
                continue
            ctx = text[max(0, m.start() - 90): m.end() + 40]
            found.setdefault(dt.isoformat(), re.sub(r'\s+', ' ', ctx).strip())
    return [{'date': k, 'context': v} for k, v in sorted(found.items())][:12]


def watch(state):
    out = []
    prev = state.get('watch', {})
    for w in WATCH:
        rec = {**w, 'ok': False}
        p = prev.get(w['id'], {})
        try:
            r = requests.get(w['url'], headers=UA, timeout=45)
            r.raise_for_status()
            soup = BeautifulSoup(r.text, 'lxml')
            for t in soup(['script', 'style', 'nav', 'footer', 'header', 'noscript']):
                t.decompose()
            text = re.sub(r'\s+', ' ', soup.get_text(' ', strip=True))
            h = hashlib.sha256(text.encode()).hexdigest()[:16]
            changed = p.get('hash') and p.get('hash') != h
            rec.update(ok=True, hash=h, checkedAt=TODAY.isoformat(),
                       changedAt=(TODAY.isoformat() if changed else p.get('changedAt')),
                       firstSeen=p.get('firstSeen') or TODAY.isoformat(), dates=dates_in(text))
        except Exception as e:
            rec.update(error=str(e)[:200], hash=p.get('hash'), changedAt=p.get('changedAt'), dates=p.get('dates', []))
            log('vigilar', w['id'], 'error', e)
        out.append(rec)
        time.sleep(1)
    state['watch'] = {x['id']: {k: x.get(k) for k in ('hash', 'changedAt', 'firstSeen', 'dates')} for x in out}
    return out


# ------------------------------------------------------------------ main
def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--only', default='')
    a = ap.parse_args()
    only = {x.strip() for x in a.only.split(',') if x.strip()}
    prev = json.loads(OUT.read_text()) if OUT.exists() else {}
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    health, calls, watched = {}, [], prev.get('watch', [])
    old = {c['id']: c for c in prev.get('calls', [])}

    for name, fn in (('sedia', sedia), ('ted', ted)):
        if only and name not in only:
            calls += [c for c in prev.get('calls', []) if c.get('src') == name]
            health[name] = prev.get('health', {}).get(name, {})
            continue
        try:
            rows = fn()
            if name == 'sedia' and len(rows) < 50:
                raise RuntimeError(f'solo {len(rows)} convocatorias: posible cambio de la API')
            calls += rows
            health[name] = {'ok': True, 'n': len(rows), 'at': now()}
        except Exception as e:
            log(name, 'falló:', e)
            kept = [c for c in prev.get('calls', []) if c.get('src') == name]  # se conserva lo anterior
            calls += kept
            health[name] = {'ok': False, 'error': str(e)[:300], 'at': now(), 'kept': len(kept)}

    if not only or 'watch' in only:
        watched = watch(state)
        bad = [w['id'] for w in watched if not w.get('ok')]
        health['watch'] = {'ok': not bad, 'n': len(watched), 'failed': bad, 'at': now()}
    else:
        health['watch'] = prev.get('health', {}).get('watch', {})

    # Primera vez que se vio cada convocatoria (para marcar «nueva») y cambios de plazo
    seen = state.setdefault('firstSeen', {})
    for c in calls:
        seen.setdefault(c['id'], TODAY.isoformat())
        c['firstSeen'] = seen[c['id']]
        o = old.get(c['id'])
        if o and o.get('deadline') and o.get('deadline') != c.get('deadline'):
            c['deadlineChanged'] = {'from': o.get('deadline'), 'to': c.get('deadline')}
    keep = {c['id'] for c in calls}
    state['firstSeen'] = {k: v for k, v in seen.items() if k in keep or v >= (TODAY - timedelta(days=120)).isoformat()}

    calls.sort(key=lambda c: (c.get('deadline') or '9999', c['title']))
    out = {'updated': now(), 'health': health, 'calls': calls, 'watch': watched,
           'note': 'Fuentes públicas: API de búsqueda del Funding & Tenders Portal (SEDIA), API v3 de TED y páginas oficiales vigiladas.'}
    OUT.write_text(json.dumps(out, ensure_ascii=False, separators=(',', ':')))
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1))
    log(f'Listo: {len(calls)} convocatorias, {len(watched)} páginas vigiladas')
    if not only and not any(health.get(k, {}).get('ok') for k in ('sedia', 'ted')):
        sys.exit(1)


if __name__ == '__main__':
    main()
