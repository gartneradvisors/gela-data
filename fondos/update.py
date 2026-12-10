"""Radar de fondos y convocatorias (2026-12-02).

Deja en fondos/calls.json, para GELA Tracker (Explorer > Fondos y convocatorias)
y para la página de fondos del portal:

  1. Convocatorias de la UE abiertas o por abrir, desde la API pública de búsqueda
     del Funding & Tenders Portal (SEDIA): subvenciones (Horizon Europe, LIFE,
     Digital Europe, EIC, Innovation Fund, ESF+...) y licitaciones y convocatorias
     de acción exterior (EuropeAid).
  2. Licitaciones de servicios de consultoría, estudios, medio ambiente e I+D en
     TED (API v3, pública): sirven sobre todo a consultoras.
  3. Consultorías individuales y expresiones de interés para firmas en América Latina:
     UNGM (ONU), Banco Mundial (API de avisos), SECOP II (Colombia, datos abiertos) y
     ReliefWeb (si hay appname). Cada aviso trae `who` (individual, empresa, ambos) y
     `req`, los requisitos que el texto dice explícitamente (profesión, años, idiomas…).
  4. Páginas oficiales vigiladas (IKI, develoPPP, DEG, Global Gateway, fundaciones):
     huella del texto para saber cuándo cambian y las fechas futuras que mencionan.

Solo información pública. Nunca nombres de clientes ni perfiles: el cruce con
proyectos se hace en la app y en el portal, no aquí.

Uso: python fondos/update.py [--only sedia,ted,ungm,worldbank,secop,reliefweb,watch]
"""
import argparse
import os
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


EMAIL = re.compile(r'[\w.+-]+@[\w-]+(?:\.[\w-]+)+')
PHONE = re.compile(r'(?<![\w/.-])\+\d[\d ()./-]{7,}\d')


def safe(text):
    """El repo es público: fuera correos y teléfonos de los avisos (siguen en la fuente oficial)."""
    return PHONE.sub('[ver fuente]', EMAIL.sub('[correo en la fuente]', text))


def dump(name, obj, limit):
    """Muestra cruda para revisar cambios de formato, sin campos de contacto."""
    def clean(x):
        if isinstance(x, dict):
            return {k: clean(v) for k, v in x.items() if not re.search(r'contact|email|phone', k, re.I)}
        if isinstance(x, list):
            return [clean(v) for v in x]
        return x
    DEBUG.mkdir(exist_ok=True)
    (DEBUG / name).write_text(safe(json.dumps(clean(obj), ensure_ascii=False, indent=1)[:limit]))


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
                dump(f'sedia-{kind}.json', res[:3], 60000)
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
                    'id': f'eu:{ident}', 'src': 'sedia', 'kind': kind, 'who': 'empresa',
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
# + servicios jurídicos (2026-12-10): 79100000 servicios jurídicos, 79110000 asesoría y
#   representación jurídica, 79111000 asesoría jurídica, 79140000 asesoría e información jurídica
CPV = ['79400000', '79411000', '79419000', '73000000', '73200000', '90700000', '90711000', '71313000', '79311000', '66171000', '72221000',
       '79100000', '79110000', '79111000', '79140000']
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
            dump('ted.json', notices[:3], 40000)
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
                'id': f'ted:{pub}', 'src': 'ted', 'kind': 'licitacion', 'who': 'empresa', 'title': plain(tval(n.get('notice-title')), 300) or pub, 'ident': pub,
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



# ------------------------------------------------------------------ consultorías (individuales y firmas)
LATAM_ISO = {'Argentina': 'AR', 'Bolivia': 'BO', 'Brazil': 'BR', 'Chile': 'CL', 'Colombia': 'CO', 'Costa Rica': 'CR', 'Cuba': 'CU',
             'Dominican Republic': 'DO', 'Ecuador': 'EC', 'El Salvador': 'SV', 'Guatemala': 'GT', 'Honduras': 'HN', 'Mexico': 'MX',
             'Nicaragua': 'NI', 'Panama': 'PA', 'Paraguay': 'PY', 'Peru': 'PE', 'Uruguay': 'UY', 'Venezuela': 'VE', 'Haiti': 'HT',
             'Jamaica': 'JM', 'Guyana': 'GY', 'Suriname': 'SR', 'Belize': 'BZ', 'Germany': 'DE', 'Spain': 'ES'}
MON = {m: i + 1 for i, m in enumerate(['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'])}


def dmy_en(s):
    """'03-Dec-2026 04:30 (GMT -4.00)' -> '2026-12-03'."""
    m = re.search(r'(\d{1,2})-([A-Za-z]{3})-(\d{4})', s or '')
    if not m:
        return None
    try:
        return date(int(m[3]), MON[m[2].lower()], int(m[1])).isoformat()
    except Exception:
        return None


def requirements(text):
    """Requisitos explícitos de un aviso de consultoría (español e inglés). Solo lo que el texto dice."""
    t = text or ''
    low = t.lower()
    r = {}
    prof = []
    for k, rx in (('abogado', r'abogad|\blawyer|law degree|degree in law|licenciatura en derecho|ciencias jur[ií]dicas|jurist'), ('economista', r'economista|economist|degree in economics|en econom[ií]a|economics'),
                  ('administrador', r'administraci[oó]n de empresas|business administration|\bmba\b'),
                  ('ingeniero', r'ingenier|engineer'), ('finanzas', r'finanz|financ'), ('ambiental', r'ambiental|environment'),
                  ('ciencias sociales', r'ciencias sociales|social sciences|sociolog|antropolog'), ('comunicaciones', r'comunicaci|communication|periodis'),
                  ('psicología', r'psicolog|psycholog'), ('salud', r'medicin|enfermer|salud p[uú]blica|public health'), ('diseño', r'dise[nñ]o gr[aá]fico|graphic design|audiovisual')):
        if re.search(rx, low):
            prof.append(k)
    if prof:
        r['professions'] = prof[:5]
    m = re.search(r'(?:m[ií]nimo|at least|minimum of|al menos)?\s*(\d{1,2})\s*(?:\(\w+\)\s*)?(?:años|years)\s*(?:de|of)?\s*(?:experiencia|(?:relevant |professional |progressive )*experience)', low)
    if m:
        r['years'] = int(m[1])
    lv = re.search(r'\b(maestr[ií]a|master|posgrado|postgrad|doctorado|ph\.?d)', low)
    if lv:
        r['degree'] = {'m': 'maestría', 'p': 'posgrado', 'd': 'doctorado'}.get(lv[1][0], 'maestría')
    langs = [k for k, rx in (('es', r'espa[nñ]ol|spanish'), ('en', r'ingl[eé]s|english'), ('fr', r'franc[eé]s|french'), ('pt', r'portugu[eé]s|portuguese'), ('de', r'alem[aá]n|german')) if re.search(rx, low)]
    if langs:
        r['languages'] = langs
    if re.search(r'home[- ]based|remot|teletrabajo|virtual', low):
        r['remote'] = True
    if re.search(r'presencial|on[- ]site|in[- ]person|duty station|lugar de (trabajo|ejecuci)', low):
        r['onsite'] = True
    m = re.search(r'(?:duraci[oó]n|duration|per[ií]odo|period|plazo de ejecuci[oó]n)[^.\d]{0,40}?(\d{1,3})\s*(meses|months|d[ií]as|days|semanas|weeks)', low)
    if m:
        r['duration'] = f"{m[1]} {m[2]}"
    m = re.search(r'(nacionalidad \w+|nationals? of [A-Z][a-z]+|ciudadan[oa]s? \w+)', t)
    if m:
        r['nationality'] = m[1][:60]
    return r


UNGM = 'https://www.ungm.org'
# Ids de país de la búsqueda pública de UNGM (leídos del formulario el 02.12.2026)
UNGM_COUNTRIES = ['2301', '2317', '2320', '2333', '2336', '2340', '2343', '2350', '2352', '2354', '2377', '2382', '2425', '2441', '2449', '2451', '2452', '2509', '2512']

# Probado el 03.12.2026: con 15 por página responde; con 20 o más, 400
UNGM_PAGE = 15


def ungm(state):
    """Consultorías individuales y solicitudes de expresión de interés de la ONU en América Latina (búsqueda pública de UNGM).
    No hay API documentada: se usa el mismo pedido que hace la página, con su token antifalsificación."""
    s = requests.Session()
    s.headers.update(UA)
    page = s.get(f'{UNGM}/Public/Notice', timeout=45)
    page.raise_for_status()
    tok = BeautifulSoup(page.text, 'lxml').select_one('input[name=__RequestVerificationToken]')
    if not tok:
        raise RuntimeError('UNGM: no encontré el token del formulario')
    head = {'Content-Type': 'application/json', 'Accept': 'text/html, */*', 'X-Requested-With': 'XMLHttpRequest', 'RequestVerificationToken': tok['value'], 'Referer': f'{UNGM}/Public/Notice'}
    cache = state.setdefault('ungmText', {})
    rows = []
    for types, kind, who in ((['IndividualConsultant'], 'consultoria', 'individual'), (['RequestForEoi'], 'licitacion', 'empresa')):
        for pg in range(0, 70):
            body = {'PageIndex': pg, 'PageSize': UNGM_PAGE, 'Title': '', 'Description': '', 'Reference': '', 'PublishedFrom': '', 'PublishedTo': '',
                    'DeadlineFrom': TODAY.strftime('%d-%b-%Y'), 'DeadlineTo': '', 'Countries': UNGM_COUNTRIES, 'Agencies': [], 'UNSPSCs': [],
                    'NoticeTypes': types, 'SortField': 'Deadline', 'SortAscending': True, 'isPicker': False, 'IsSustainable': False,
                    'IsActive': True, 'NoticeDisplayType': None, 'TypeOfCompetitions': []}
            r = s.post(f'{UNGM}/Public/Notice/Search', json=body, headers=head, timeout=60)
            if r.status_code != 200:
                raise RuntimeError(f'UNGM {r.status_code}')
            if pg == 0:
                DEBUG.mkdir(exist_ok=True)
                (DEBUG / f'ungm-{kind}.html').write_text(safe(r.text[:30000]))
            soup = BeautifulSoup(r.text, 'lxml')
            found = 0
            for row in soup.select('.dataRow[data-noticeid]'):
                nid = row.get('data-noticeid')
                cells = row.select('.tableCell')
                txt = [re.sub(r'\s+', ' ', c.get_text(' ', strip=True)) for c in cells]
                tnode = row.select_one('.resultTitle') or (cells[1] if len(cells) > 1 else row)
                title = re.sub(r'\s+Open(\s+in a new window)?$', '', tnode.get_text(' ', strip=True))
                dl = row.select_one('.deadline')
                deadline = dmy_en(dl.get_text(' ', strip=True) if dl else ' '.join(txt))
                agency = (row.select_one('.resultAgency') or row).get_text(' ', strip=True)[:60]
                ref = txt[6] if len(txt) > 6 else ''
                country = txt[7] if len(txt) > 7 else ''
                found += 1
                if deadline and deadline < TODAY.isoformat():
                    continue
                isos = [LATAM_ISO[c.strip()] for c in country.split(',') if c.strip() in LATAM_ISO]
                if not any(x not in ('DE', 'ES') for x in isos):
                    continue  # el filtro de país de UNGM no siempre se aplica: solo América Latina
                text = cache.get(nid)
                if text is None and kind == 'consultoria' and len([k for k in cache if cache[k]]) < 4000:
                    try:  # el detalle trae la descripción y los requisitos
                        d = s.get(f'{UNGM}/Public/Notice/{nid}', timeout=30)
                        ds = BeautifulSoup(d.text, 'lxml')
                        box = ds.select_one('#noticeDescription, .noticeDescription, #description, .ungm-notice-description') or ds.select_one('main') or ds
                        text = re.sub(r'\s+', ' ', box.get_text(' ', strip=True))[:2500]
                        time.sleep(0.4)
                    except Exception:
                        text = ''
                    cache[nid] = text
                text = text or ''
                rows.append({
                    'id': f'ungm:{nid}', 'src': 'ungm', 'kind': kind, 'who': who, 'title': plain(title, 300), 'ident': ref or nid,
                    'buyer': agency, 'buyerCountry': country[:60], 'countries': [LATAM_ISO[c.strip()] for c in country.split(',') if c.strip() in LATAM_ISO],
                    'programme': f'{agency} (ONU)' if agency else 'Naciones Unidas', 'status': 'abierta',
                    'deadline': deadline, 'deadlines': [deadline] if deadline else [], 'budget': {}, 'keywords': [],
                    'text': text[:900], 'req': requirements(f'{title} {text}'), 'url': f'{UNGM}/Public/Notice/{nid}',
                })
            if found < UNGM_PAGE:
                break
            time.sleep(0.6)
    keep = {r['id'].split(':', 1)[1] for r in rows}
    state['ungmText'] = {k: v for k, v in cache.items() if k in keep}
    return rows


WB = 'https://search.worldbank.org/api/v2/procnotices'


def worldbank():
    """Avisos de proyectos del Banco Mundial en América Latina: consultor individual (INDV) y expresiones de interés de consultoría (CS)."""
    rows, seen = [], set()
    for os_ in range(0, 3000, 500):
        r = requests.get(WB, params={'format': 'json', 'rows': 500, 'os': os_, 'srt': 'noticedate', 'order': 'desc'}, headers=UA, timeout=60)
        r.raise_for_status()
        j = r.json()
        notes = j.get('procnotices') or []
        if os_ == 0:
            dump('worldbank.json', notes[:3], 30000)
        for n in notes:
            ctry = n.get('project_ctry_name') or ''
            iso2 = LATAM_ISO.get(ctry)
            if not iso2 or iso2 in ('DE', 'ES'):
                continue
            code = n.get('procurement_method_code') or ''
            indiv = code == 'INDV'
            eoi = n.get('procurement_group') == 'CS' and 'Expression of Interest' in (n.get('notice_type') or '')
            if not (indiv or eoi) or n['id'] in seen:
                continue
            dl = iso(n.get('submission_deadline_date'))
            if not dl or dl < TODAY.isoformat():
                continue
            seen.add(n['id'])
            text = plain(n.get('notice_text'), 2500)
            rows.append({
                'id': f'wb:{n["id"]}', 'src': 'worldbank', 'kind': 'consultoria' if indiv else 'licitacion', 'who': 'individual' if indiv else 'empresa',
                'title': plain(n.get('bid_description') or n.get('project_name'), 300), 'ident': n.get('bid_reference_no') or n['id'],
                'buyer': plain(n.get('contact_organization'), 160), 'buyerCountry': ctry, 'countries': [iso2],
                'programme': f'Banco Mundial · {plain(n.get("project_name"), 90)}', 'status': 'abierta', 'method': n.get('procurement_method_name'),
                'opens': iso(n.get('submission_date')), 'deadline': dl, 'deadlines': [dl], 'budget': {}, 'keywords': [],
                'text': text[:900], 'req': requirements(text) if indiv else {},
                'url': f'https://projects.worldbank.org/en/projects-operations/procurement-detail/{n["id"]}',
            })
        log(f'Banco Mundial: desde {os_}, {len(notes)} avisos')
        if len(notes) < 500 or (notes and (iso(notes[-1].get('submission_date')) or '9') < (TODAY - timedelta(days=60)).isoformat()):
            break
        time.sleep(0.5)
    return rows


SECOP = 'https://www.datos.gov.co/resource/p6dx-8zbt.json'


def secop():
    """SECOP II (Colombia): concursos de méritos abiertos (la modalidad de consultoría) y procesos de mínima cuantía de
    consultoría, estudios o asesoría, en etapa de presentación de ofertas. Pueden ofertar personas naturales o firmas."""
    hoy = TODAY.isoformat()
    where = (f"estado_del_procedimiento='Publicado' AND fecha_de_recepcion_de >= '{hoy}' AND ("
             "starts_with(modalidad_de_contratacion, 'Concurso de méritos') OR (modalidad_de_contratacion='Mínima cuantía' AND "
             "(upper(descripci_n_del_procedimiento) like '%CONSULTOR%' OR upper(descripci_n_del_procedimiento) like '%ESTUDIO%' "
             "OR upper(descripci_n_del_procedimiento) like '%ASESOR%' OR upper(descripci_n_del_procedimiento) like '%INTERVENTOR%')))")
    params = {'$where': where, '$limit': 2000, '$order': 'fecha_de_recepcion_de ASC',
              '$select': 'id_del_proceso,referencia_del_proceso,entidad,departamento_entidad,ciudad_entidad,nombre_del_procedimiento,'
                         'descripci_n_del_procedimiento,modalidad_de_contratacion,precio_base,fecha_de_recepcion_de,fecha_de_publicacion_del,duracion,unidad_de_duracion,urlproceso'}
    r = requests.get(SECOP, params=params, headers=UA, timeout=90)
    if r.status_code != 200:
        raise RuntimeError(f'SECOP {r.status_code}: {r.text[:200]}')
    data = r.json()
    dump('secop.json', data[:3], 20000)
    rows = []
    for p in data:
        dl = iso(p.get('fecha_de_recepcion_de'))
        url = p.get('urlproceso')
        url = url.get('url') if isinstance(url, dict) else url
        desc = plain(p.get('descripci_n_del_procedimiento'), 900)
        try:
            val = round(float(p.get('precio_base') or 0))
        except Exception:
            val = 0
        name = plain(p.get('nombre_del_procedimiento'), 300)
        if not name or re.fullmatch(r'[A-Z0-9 .\-_/]+', name):
            name = (desc[:200] + ('…' if len(desc) > 200 else '')) if desc else name  # el nombre suele ser solo el código
        rows.append({
            'id': f'secop:{p.get("id_del_proceso")}', 'src': 'secop', 'kind': 'licitacion' if 'Concurso' in (p.get('modalidad_de_contratacion') or '') else 'consultoria',
            'who': 'ambos', 'title': name, 'ident': p.get('referencia_del_proceso') or p.get('id_del_proceso'),
            'buyer': plain(p.get('entidad'), 160), 'buyerCountry': 'Colombia', 'countries': ['CO'], 'place': ', '.join(x for x in (p.get('ciudad_entidad'), p.get('departamento_entidad')) if x),
            'programme': f'SECOP II · {p.get("modalidad_de_contratacion")}', 'status': 'abierta', 'opens': iso(p.get('fecha_de_publicacion_del')),
            'deadline': dl, 'deadlines': [dl] if dl else [], 'budget': ({'total': val, 'currency': 'COP'} if val else {}),
            'keywords': [], 'text': desc, 'req': requirements(desc),
            'url': url or 'https://community.secop.gov.co/Public/Tendering/ContractNoticeManagement/Index',
        })
    return rows


RW = 'https://api.reliefweb.int/v2/jobs'


def reliefweb():
    """ReliefWeb (ONU OCHA): consultorías abiertas en América Latina. Necesita un appname aprobado (secreto RELIEFWEB_APPNAME)."""
    app = os.environ.get('RELIEFWEB_APPNAME', '').strip()
    if not app:
        raise RuntimeError('falta el appname de ReliefWeb (secreto RELIEFWEB_APPNAME)')
    body = {'limit': 500, 'profile': 'list', 'preset': 'latest',
            'fields': {'include': ['title', 'date.closing', 'source.name', 'country.name', 'country.iso3', 'url_alias', 'url', 'body', 'experience.name', 'city.name']},
            'filter': {'operator': 'AND', 'conditions': [
                {'field': 'type.name', 'value': 'Consultancy'},
                {'field': 'date.closing', 'value': {'from': f'{TODAY.isoformat()}T00:00:00+00:00'}},
                {'field': 'country.iso3', 'value': ['ARG', 'BOL', 'BRA', 'CHL', 'COL', 'CRI', 'CUB', 'DOM', 'ECU', 'SLV', 'GTM', 'HND', 'MEX', 'NIC', 'PAN', 'PRY', 'PER', 'URY', 'VEN', 'HTI', 'WLD'], 'operator': 'OR'}]}}
    r = requests.post(RW, params={'appname': app}, json=body, headers=UA, timeout=60)
    if r.status_code != 200:
        raise RuntimeError(f'ReliefWeb {r.status_code}: {r.text[:200]}')
    rows = []
    for it in r.json().get('data') or []:
        f = it.get('fields') or {}
        text = plain(f.get('body'), 2500)
        dl = iso((f.get('date') or {}).get('closing'))
        rows.append({
            'id': f'rw:{it.get("id")}', 'src': 'reliefweb', 'kind': 'consultoria', 'who': 'individual', 'title': plain(f.get('title'), 300), 'ident': str(it.get('id')),
            'buyer': ', '.join(s.get('name', '') for s in (f.get('source') or []))[:160], 'buyerCountry': ', '.join(c.get('name', '') for c in (f.get('country') or []))[:80],
            'countries': [], 'programme': 'ReliefWeb · consultoría', 'status': 'abierta', 'deadline': dl, 'deadlines': [dl] if dl else [],
            'budget': {}, 'keywords': [], 'text': text[:900], 'req': {**requirements(text), **({'experienceBand': f['experience'][0]['name']} if f.get('experience') else {})},
            'url': f.get('url_alias') or f.get('url') or f'https://reliefweb.int/job/{it.get("id")}',
        })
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


PUBLIC = ROOT / 'public.json'
FEAT_LAC = re.compile(r'latin america|\bLAC\b|colombia|caribbean|celac|mercosur', re.I)
FEAT_KW = re.compile(r'impact|evaluation|econom|climate|policy instrument|valoris|commerciali', re.I)


def public_summary(calls):
    """Resumen público para la web (gartneradvisors.de, página de Fondos): solo conteos
    por grupo y plazo, y 3 convocatorias de muestra. Sin textos completos ni perfiles."""
    t = TODAY.isoformat()
    live = [c for c in calls if not c.get('deadline') or c['deadline'] >= t]

    def group(c):
        if c.get('src') == 'ted':
            return 'tenders_eu'
        if c.get('src') in ('secop', 'ungm', 'worldbank', 'reliefweb'):
            return 'latam_dev'
        if c.get('kind') == 'subvencion':
            return 'grants_eu'
        return 'other_eu'

    def ring(c):
        d = c.get('deadline')
        if not d:
            return 2
        n = (date.fromisoformat(d[:10]) - TODAY).days
        return 0 if n <= 30 else 1 if n <= 90 else 2

    counts = {}
    for c in live:
        k = (group(c), ring(c))
        counts[k] = counts.get(k, 0) + 1
    cells = [{'g': g, 'r': r, 'n': n} for (g, r), n in sorted(counts.items())]
    min_d = (TODAY + timedelta(days=21)).isoformat()
    pool = [c for c in live if c.get('kind') == 'subvencion' and c.get('deadline') and c['deadline'] >= min_d and c.get('url')]
    def tier(c):
        head = f"{c.get('title', '')} {' '.join(c.get('keywords') or [])}"
        if FEAT_LAC.search(f"{head} {(c.get('text') or '')[:600]}"):
            return 0
        return 1 if FEAT_KW.search(head) else 2
    pool.sort(key=lambda c: (tier(c), c['deadline']))
    feat, progs = [], set()
    for c in pool:
        pg = (c.get('programme') or '').split(':')[0]
        if pg in progs:
            continue
        progs.add(pg)
        feat.append({'t': c['title'][:160], 'p': pg, 'd': c['deadline'][:10], 'u': c['url']})
        if len(feat) == 3:
            break
    return {'updated': now(), 'total': len(live), 'cells': cells, 'featured': feat}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--only', default='')
    a = ap.parse_args()
    only = {x.strip() for x in a.only.split(',') if x.strip()}
    prev = json.loads(OUT.read_text()) if OUT.exists() else {}
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    health, calls, watched = {}, [], prev.get('watch', [])
    old = {c['id']: c for c in prev.get('calls', [])}

    SOURCES = (('sedia', sedia), ('ted', ted), ('ungm', lambda: ungm(state)), ('worldbank', worldbank), ('secop', secop), ('reliefweb', reliefweb))
    for name, fn in SOURCES:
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
            health[name] = {'ok': False, 'error': str(e)[:300], 'at': now(), 'kept': len(kept), 'skipped': 'falta el appname' in str(e)}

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
           'note': 'Fuentes públicas: Funding & Tenders Portal de la UE (SEDIA), TED, UNGM (ONU), Banco Mundial, SECOP II (datos.gov.co), ReliefWeb y páginas oficiales vigiladas.'}
    OUT.write_text(safe(json.dumps(out, ensure_ascii=False, separators=(',', ':'))))
    STATE.write_text(safe(json.dumps(state, ensure_ascii=False, indent=1)))
    PUBLIC.write_text(safe(json.dumps(public_summary(calls), ensure_ascii=False, separators=(',', ':'))))
    log(f'Listo: {len(calls)} convocatorias, {len(watched)} páginas vigiladas')
    if not only and not any(health.get(k, {}).get('ok') for k in ('sedia', 'ted', 'ungm', 'worldbank', 'secop')):
        sys.exit(1)


if __name__ == '__main__':
    main()
