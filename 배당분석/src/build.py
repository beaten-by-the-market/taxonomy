# -*- coding: utf-8 -*-
"""
배당 분석 페이지 — 전처리
  입력: 배당결정/out/disclosures.json (37MB), 주주총회/out/agm_dividend.json,
        리츠배당/out/reit_dividend.json, 배당결정/out/datapoint_map.csv
  출력: 배당분석/data.js  (window.DIV = {...})

데이터 규칙(HANDOFF §3 + 실측 검증):
  ① 최종본여부 == True 만 집계
  ② 상장사 유니버스 = 자회사공시여부 != 'Y'  → 종목코드 키 (683사, 1:1)
     비상장 자회사   = 자회사공시여부 == 'Y'  → 귀속법인명 키, 단 상장사와
                       (정규화 후) 이름이 겹치는 법인은 이중계상이므로 제외
  ③ 배당구분은 배당구분_3값
  ④ 배당절차 개선 = 배당기준일 > 이사회결의일
  ⑤ 시가배당률은 % 단위(value)
  ⑥ 91444만 있고 후행 61500이 없으면 '배당 검토 후 미실시'
  ⑦ 리츠(91560)는 별도
  ⑧ 61500은 이사회 결의 시점 값 → 91482(주총결과)와 대사
"""
import json, io, os, csv, re, sys, collections
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, '..', '..'))   # taxonomy/
OUTD = os.path.abspath(os.path.join(HERE, '..'))         # 배당분석/

ASOF = date(2026, 8, 9)
# 관측 가능한 사업연도. 2021은 결산배당만 관측됨(중간·분기는 2021년 중 공시 → 데이터 밖).
FY_MIN_SETTLED = 2021   # 결산배당 기준 최초 관측 FY
FY_MIN_FULL    = 2022   # 연간 합계(중간+분기 포함)가 온전한 최초 FY
FY_LAST_DONE   = 2025   # 완결된 마지막 FY (2026은 진행 중)

CATS = ['결산배당', '중간배당', '분기배당']
CATIX = {c: i for i, c in enumerate(CATS)}


def rd_json(p):
    with io.open(p, encoding='utf-8') as f:
        return json.load(f)


def d2(s):
    """'YYYY-MM-DD' -> date"""
    if not s or len(s) < 10:
        return None
    try:
        return date(int(s[0:4]), int(s[5:7]), int(s[8:10]))
    except ValueError:
        return None


def norm_name(s):
    if not s:
        return ''
    s = re.sub(r'\(주\)|\(유\)|주식회사|㈜', '', s)
    return re.sub(r'\s+', '', s)


# ─────────────────────────────────────────────────────────── 1. 원천 적재
print('reading disclosures.json ...')
raw = rd_json(os.path.join(ROOT, '배당결정', 'out', 'disclosures.json'))
fin = [x for x in raw if x.get('최종본여부')]
print('  final rows:', len(fin))


def fact(r, dp, key='value'):
    v = r['facts'].get(dp)
    return v.get(key) if v else None


def is61(r):
    return r['docno'] == '61500'


def cat_of(r):
    v = r['facts'].get('61500-2' if is61(r) else '91444-2')
    return (v.get('배당구분_3값'), v.get('배당구분_출처')) if v else (None, None)


def rdate(r):
    return fact(r, '61500-11') if is61(r) else fact(r, '91444-5')


def bdate(r):
    return fact(r, '61500-15') if is61(r) else fact(r, '91444-7')


def gap_days(rd, bd):
    a, b = d2(rd), d2(bd)
    return (a - b).days if (a and b) else None


# ── 결의일 오기 보정 ────────────────────────────────────────────────
# 실측: 8건에서 이사회결의일의 '연도'가 1년 이르게 적혀 있다(공시일자보다 365일 이상
# 앞섬). 전부 rd > bd 가 되어 배당절차 개선으로 잘못 집계된다.
# bd 에 1년을 더하면 공시일자에 붙는 경우 보정하고 흔적을 남긴다.
def fix_bd(bd, pub):
    if not bd or not pub:
        return bd, 0
    b, p = d2(bd), d2(pub)
    if not b or not p or (p - b).days <= 180:
        return bd, 0
    try:
        b1 = b.replace(year=b.year + 1)
    except ValueError:                       # 2/29
        b1 = b.replace(year=b.year + 1, day=28)
    if abs((p - b1).days) <= 30:
        return b1.isoformat(), 1
    return bd, 0


# ── 사업연도 귀속 ──────────────────────────────────────────────────
# 회사의 결산기말(FYE)을 그 회사 데이터에서 추정한 뒤,
#   결산배당   → 그 배당이 대상으로 삼는, 기준일 이전에 끝난 사업연도
#   중간·분기 → 기준일이 속한 사업연도
# 로 귀속한다. "기준일 1~6월이면 전년"(HANDOFF §4)은 3·6월 결산법인과
# 12월 말 직전에 결의하는 개선 사례를 모두 틀린다.
QEND = [(3, 31), (6, 30), (9, 30), (12, 31)]


def snap_qend(m, d):
    """(월,일)을 가장 가까운 분기말로 스냅. 1/1 → 전년 12/31 등."""
    best, bestd = (12, 31), 10 ** 9
    for qm, qd in QEND:
        for off in (-365, 0, 365):
            dist = abs((date(2001, m, min(d, 28 if m == 2 else d)) - date(2001, qm, qd)).days + off)
            if dist < bestd:
                bestd, best = dist, (qm, qd)
    return best


def infer_fye(items):
    """items: [(catname, rd, bd)] — 전통 방식(rd <= bd) 결산배당의 기준일이 곧 결산기말."""
    c = collections.Counter()
    for cname, rd, bd in items:
        if cname != '결산배당' or not rd:
            continue
        if bd and rd > bd:                   # 개선 방식은 기준일이 기말이 아님
            continue
        dd = d2(rd)
        if dd:
            c[snap_qend(dd.month, dd.day)] += 1
    if c:
        return c.most_common(1)[0][0]
    # 전통 방식 이력이 없으면(개선 이후 신규 등) 12월 결산으로 본다
    return (12, 31)


def fiscal_year(catname, rd, fye):
    if not rd:
        return None
    dd = d2(rd)
    if not dd:
        return None
    md = (dd.month, dd.day)
    if catname == '결산배당':
        # 기준일 시점에 이미 끝나 있는 사업연도
        return dd.year if md >= fye else dd.year - 1
    # 중간·분기: 기준일이 속한 사업연도
    return dd.year if md <= fye else dd.year + 1


# ─────────────────────────────────────────────────────────── 2. 주총(91482) 색인
print('reading agm_dividend.json ...')
agm_raw = rd_json(os.path.join(ROOT, '주주총회', 'out', 'agm_dividend.json'))
# ※ agm_dividend 의 종목코드는 6자리 코드의 '앞 5자리'다(끝자리 절단).
#    실측: 회사명으로 이어붙였을 때 prefix5 일치 3,436건 / 불일치 0건.
agm_by_code = collections.defaultdict(list)
for a in agm_raw:
    if a.get('시장') != '유가증권':
        continue
    c = str(a.get('종목코드') or '').strip()
    if not c:
        continue
    agm_by_code[c].append(a)


def agm_match(code, bd, dps, name=None):
    """결의일 이후 150일 이내 가장 가까운 정기주총 결과와 대사 (§3⑧)."""
    rows = agm_by_code.get(code[:5])
    if rows and name:                       # prefix5 충돌 방지
        rows = [a for a in rows if a.get('회사명') == name] or None
    if not rows or not bd:
        return None
    b = d2(bd)
    best, bestdiff = None, 10 ** 9
    for a in rows:
        m = d2(a.get('주주총회일자') or '')
        if not m or m <= b:
            continue
        diff = (m - b).days
        if diff <= 150 and diff < bestdiff:
            best, bestdiff = a, diff
    if not best:
        return None
    conf = best.get('91482-25')          # 기말배당금(보통주) — 주총 확정치
    if conf is None:
        return None
    o = {'dt': best.get('주주총회일자'), 'v': conf,
         'v26': best.get('91482-26'),          # 중간·분기배당금(보통주)
         'yld': best.get('91482-30'),          # 시가배당률(중간배당 포함)
         'tot': best.get('91482-29'),          # 기말+중간분기 합산 연간 총액
         'ac': best.get('접수번호'), 'co': best.get('회사명')}
    if dps is not None and float(conf) != float(dps):
        o['x'] = 1                        # 이사회 결의치와 불일치
    return o


# ─────────────────────────────────────────────────────────── 2-2. XBRL 팩트 메타
# 생성된 인스턴스(배당결정/out/instances/*.xml) 6,293개를 전수 분석해 확인한 규칙.
#   entity   : 자회사공시=N → 종목코드 / Y → 귀속법인명 문자열 (scheme krx.or.kr/CIK)
#   period   : duration 은 start==end (0건 예외). 사외이사·감사 항목만 이사회결의일,
#              나머지 전부 공시일자. TotalAmountOfDividends 만 instant.
#   dimension: CategoryOfDividendAxis + DisclosureStatusAxis 는 항상,
#              TypeOfDividendAxis 는 61500 만, SubsidiariesAxis 는 자회사공시,
#              ClassesOfShareCapitalAxis 는 보통주/종류주 스칼라,
#              NameOfDifferentClassesOfStocksAxis(typed) 는 종류주식 반복행.
CAT_AXIS = {
    '결산배당': 'krx-common:YearEndDividendMember',
    '중간배당': 'krx-md-fs:InterimDividendMember',
    '분기배당': 'krx-md-fs:QuarterlyDividendMember',
}
TYPE_AXIS = {
    '현금배당': 'krx-common:CashDividendsMember',
    '현물배당': 'krx-common:InKindDividendsMember',
    '현금ㆍ현물배당': 'krx-common:CashAndInKindDividendsMember',
}


def dec_of(raw, div=1):
    """XBRL @decimals — 값을 최소 표기했을 때의 소수 자릿수.
    시가배당률은 %/100 이 인스턴스 값이다 (raw 1.9 → 0.019 → decimals 3)."""
    if raw is None:
        return None
    try:
        d = Decimal(str(raw).replace(',', '').strip())
    except (InvalidOperation, ValueError):
        return None
    if div != 1:
        d = d / Decimal(div)
    d = d.normalize()
    e = d.as_tuple().exponent
    if not isinstance(e, int):
        return None
    return max(0, -e)


# ─────────────────────────────────────────────────────────── 3. 이벤트 구성
def build_event(r, fye, code=None, name=None):
    cname, csrc = cat_of(r)
    rd = rdate(r)
    bd, bfix = fix_bd(bdate(r), r.get('공시일자'))
    fy = fiscal_year(cname, rd, fye)
    g = gap_days(rd, bd)
    e = {
        'q': 0 if is61(r) else 1,                       # 0=61500 배당결정, 1=91444 기준일
        'k': CATIX.get(cname, -1),
        'ks': csrc,
        'rd': rd, 'bd': bd, 'fy': fy, 'g': g,
        'dt': r.get('공시일자'), 'ac': r.get('acptno'),
        'bfix': bfix or None,                           # 결의일 연도 오기 보정함
    }
    # ── XBRL 컨텍스트 (팩트 툴팁용)
    cf = r['facts'].get('61500-2' if is61(r) else '91444-2') or {}
    e['en'] = (r.get('귀속법인명') if r.get('자회사공시여부') == 'Y' else r.get('종목코드'))
    if r.get('자회사공시여부') == 'Y':
        e['sb'] = 1
    e['ca'] = cf.get('axis_member') or CAT_AXIS.get(cname)
    if cf.get('xbrl_code') is not None:
        e['kc'] = cf.get('xbrl_code')
    if is61(r):
        e['d'] = fact(r, '61500-5')                     # 1주당 배당금(보통주)
        e['t'] = fact(r, '61500-10')                    # 배당금총액
        e['y'] = fact(r, '61500-8')                     # 시가배당률(%)
        e['pay'] = fact(r, '61500-12')
        e['sm'] = fact(r, '61500-13')                   # 주주총회 개최여부
        e['smd'] = fact(r, '61500-14')
        e['kind3'] = fact(r, '61500-3')                 # 현금/현물
        e['ta'] = TYPE_AXIS.get(e['kind3'])             # TypeOfDividendAxis 멤버
        e['pd'] = dec_of(fact(r, '61500-5', 'raw'))              # @decimals 주당배당금
        e['yd'] = dec_of(fact(r, '61500-8', 'raw'), 100)         # @decimals 시가배당률(=%/100)
        # 종류주식 반복행의 각 항목도 {dp,label,kind,raw,value} 팩트 객체다
        pref = []
        for s in (r.get('종류주식') or []):
            g = lambda dp: (s.get(dp) or {}).get('value')
            gr = lambda dp: (s.get(dp) or {}).get('raw')
            pref.append([g('61500-21'), g('61500-22'), g('61500-23'),
                         g('61500-24'), g('61500-25'),
                         dec_of(gr('61500-23')), dec_of(gr('61500-24'), 100)])
        if pref:
            e['pf'] = pref
        if code and cname == '결산배당':
            am = agm_match(code, bd, e['d'], name)
            if am:
                e['agm'] = am
    if r.get('정정차수'):
        e['rev'] = r['정정차수']
        e['revn'] = r.get('체인_건수')
    return {k: v for k, v in e.items() if v is not None}


def dedupe(evs):
    """같은 회사가 동일 내용(구분·기준일·결의일·주당·총액)을 두 번 제출한 건 제거.
    실측 1건(경농 FY2025, 같은 날 접수번호 2개)."""
    seen, out, n = set(), [], 0
    for e in evs:
        k = (e['q'], e['k'], e.get('rd'), e.get('bd'), e.get('d'), e.get('t'))
        if k in seen:
            n += 1
            continue
        seen.add(k)
        out.append(e)
    return out, n


own = [x for x in fin if x.get('자회사공시여부') != 'Y']
sub = [x for x in fin if x.get('자회사공시여부') == 'Y']
print('  own %d / sub %d' % (len(own), len(sub)))

# ── 상장사 (1차: 원천행 모으기 → FYE 추정 → 2차: 이벤트 생성)
comp = {}
for r in own:
    c = r['종목코드']
    o = comp.setdefault(c, {'c': c, 'n': r['회사명'], 'mkt': r.get('상장여부'), '_r': []})
    if r.get('상장여부') == '상장':
        o['mkt'] = '상장'
    o['_r'].append(r)

n_dedupe = 0
for c, o in comp.items():
    items = [(cat_of(r)[0], rdate(r), fix_bd(bdate(r), r.get('공시일자'))[0]) for r in o['_r']]
    fye = infer_fye(items)
    o['fye'] = '%02d-%02d' % fye
    o['ev'], nd = dedupe([build_event(r, fye, c, o['n']) for r in o['_r']])
    n_dedupe += nd
    del o['_r']
print('  중복 제출 제거: %d건' % n_dedupe)

# ⑥ 무배당 판정: 91444 중 대응 61500 이 없는 건
PENDING_CUT = (ASOF - timedelta(days=120)).isoformat()
n_orphan = n_pending = 0
for o in comp.values():
    have = {(e['k'], e.get('rd')) for e in o['ev'] if e['q'] == 0}
    havefy = {(e['k'], e.get('fy')) for e in o['ev'] if e['q'] == 0}
    for e in o['ev']:
        if e['q'] != 1:
            continue
        if (e['k'], e.get('rd')) in have or (e['k'], e.get('fy')) in havefy:
            continue
        if (e.get('rd') or '') >= PENDING_CUT:
            e['o'] = 2      # 아직 결정 전일 수 있음
            n_pending += 1
        else:
            e['o'] = 1      # 배당 검토 후 미실시
            n_orphan += 1
print('  무배당 확정 %d / 결정대기 %d' % (n_orphan, n_pending))

# ── 비상장 자회사 (상장사와 이름이 겹치면 이중계상 → 제외)
listed_norm = {norm_name(o['n']) for o in comp.values()}
subs, dropped_names, dropped_rows = {}, set(), 0
for r in sub:
    nm = r.get('귀속법인명') or '(미상)'
    if norm_name(nm) in listed_norm:
        dropped_names.add(nm)
        dropped_rows += 1
        continue
    s = subs.setdefault(nm, {'n': nm, 'p': r.get('회사명'), 'pc': r.get('종목코드'), '_r': []})
    s['_r'].append(r)

for s in subs.values():
    items = [(cat_of(r)[0], rdate(r), fix_bd(bdate(r), r.get('공시일자'))[0]) for r in s['_r']]
    fye = infer_fye(items)
    s['fye'] = '%02d-%02d' % fye
    s['ev'], _ = dedupe([build_event(r, fye) for r in s['_r']])
    del s['_r']
print('  비상장 자회사 %d사 / 상장사 중복 제외 %d명 %d행'
      % (len(subs), len(dropped_names), dropped_rows))


# ─────────────────────────────────────────────────────────── 4. 회사별 지표
def fy_table(evs):
    """사업연도별 집계. 61500(실제 배당결정)만."""
    t = {}
    for e in evs:
        if e['q'] != 0 or e.get('fy') is None:
            continue
        y = e['fy']
        row = t.setdefault(y, {'y': y, 'dps': [0, 0, 0], 'tot': [0, 0, 0],
                               'n': [0, 0, 0], 'imp': 0, 'yld': 0.0})
        k = e['k']
        if k < 0:
            continue
        if e.get('d') is not None:
            row['dps'][k] += e['d']
        if e.get('t') is not None:
            row['tot'][k] += e['t']
        row['n'][k] += 1
        if e.get('y'):
            row['yld'] += e['y']
        if e.get('g') is not None and e['g'] > 0:
            row['imp'] = 1
    out = []
    for y in sorted(t):
        r = t[y]
        r['dpsT'] = round(sum(r['dps']), 4)
        r['totT'] = sum(r['tot'])
        r['yld'] = round(r['yld'], 4)
        out.append(r)
    return out


def metrics(evs, fyt):
    by = {r['y']: r for r in fyt}
    m = {}

    # 연속 배당 연수 — 결산배당 존재 연도 (관측 FY2021~2025)
    s, y, floor_hit = 0, FY_LAST_DONE, False
    while y >= FY_MIN_SETTLED and by.get(y) and by[y]['n'][0] > 0:
        s += 1
        y -= 1
    if y < FY_MIN_SETTLED:
        floor_hit = True
    m['ds'] = s
    m['dsF'] = 1 if (s > 0 and floor_hit) else 0     # 관측구간 시작에 닿음 = 실제론 더 길 수 있음

    # 연속 배당 증가 연수 — 연간 배당금총액 (FY2022~2025 만 비교 가능)
    inc, y = 0, FY_LAST_DONE
    while y > FY_MIN_FULL:
        a, b = by.get(y), by.get(y - 1)
        if not a or not b or not a['totT'] or not b['totT'] or a['totT'] <= b['totT']:
            break
        inc += 1
        y -= 1
    m['inc'] = inc
    m['incF'] = 1 if (inc > 0 and y == FY_MIN_FULL) else 0

    # 주당 기준 증가 연수 (참고)
    inc2, y = 0, FY_LAST_DONE
    while y > FY_MIN_FULL:
        a, b = by.get(y), by.get(y - 1)
        if not a or not b or not a['dpsT'] or not b['dpsT'] or a['dpsT'] <= b['dpsT']:
            break
        inc2 += 1
        y -= 1
    m['inc2'] = inc2

    # 중간·분기배당 시작
    iq = [e for e in evs if e['q'] == 0 and e['k'] in (1, 2) and e.get('rd')]
    if iq:
        first = min(iq, key=lambda e: e['rd'])
        m['iq'] = first['rd']
        m['iqfy'] = first.get('fy')
        m['iqk'] = first['k']
        m['iqF'] = 1 if (first.get('fy') or 9999) <= FY_MIN_FULL else 0   # 관측구간 시작에 닿음
        m['iqn'] = len([e for e in evs if e['q'] == 0 and e['k'] in (1, 2)])

    # 배당절차 개선 — 결산배당 기준
    st = sorted([e for e in evs if e['q'] == 0 and e['k'] == 0 and e.get('g') is not None],
                key=lambda e: e['rd'] or '')
    impr = [e for e in st if e['g'] > 0]
    if impr:
        m['sw'] = impr[0]['fy']            # 최초 전환 사업연도
        m['swrd'] = impr[0]['rd']
        m['swg'] = impr[0]['g']
    if st:
        m['cur'] = 1 if st[-1]['g'] > 0 else 0     # 최근 결산배당이 개선 방식인가
        m['curg'] = st[-1]['g']
        pre = [e['g'] for e in st if e['g'] <= 0]
        if pre:
            m['preg'] = round(sum(pre) / len(pre), 1)
        post = [e['g'] for e in st if e['g'] > 0]
        if post:
            m['postg'] = round(sum(post) / len(post), 1)

    # 최근 시가배당률 / 최근 배당
    last = [e for e in evs if e['q'] == 0 and e.get('rd')]
    if last:
        L = max(last, key=lambda e: e['rd'])
        m['ly'] = L.get('y')
        m['lrd'] = L.get('rd')
    # 주총 불일치
    m['agmx'] = sum(1 for e in evs if e.get('agm', {}).get('x'))
    m['nod'] = sum(1 for e in evs if e.get('o') == 1)
    return m


for o in list(comp.values()) + list(subs.values()):
    o['ev'].sort(key=lambda e: (e.get('rd') or '', e.get('dt') or ''))
    o['fy'] = fy_table(o['ev'])
    o['k'] = metrics(o['ev'], o['fy'])
    o['n61'] = sum(1 for e in o['ev'] if e['q'] == 0)

companies = sorted(comp.values(), key=lambda o: o['n'])
subl = sorted([s for s in subs.values() if s['ev']], key=lambda o: o['n'])

# ─────────────────────────────────────────────────────────── 5. 리츠
print('reading reit_dividend.json ...')
reit_raw = rd_json(os.path.join(ROOT, '리츠배당', 'out', 'reit_dividend.json'))
reits = {}
for r in reit_raw:
    c = str(r.get('종목코드') or '').strip().zfill(6)
    o = reits.setdefault(c, {'c': c, 'n': r.get('회사명'), 'ev': []})
    rd, bd = r.get('배당기준일'), r.get('이사회결의일')
    o['ev'].append({k: v for k, v in {
        'rd': rd, 'bd': bd, 'g': gap_days(rd, bd),
        'd': r.get('1주당배당금_보통주'), 't': r.get('배당금총액'),
        'y': r.get('시가배당률_보통주'), 'ac': r.get('접수번호'),
        'dt': (r.get('공시일시') or '')[:10],
    }.items() if v is not None})
for o in reits.values():
    o['ev'].sort(key=lambda e: e.get('rd') or '')
    yr = collections.defaultdict(lambda: {'t': 0, 'd': 0.0, 'n': 0})
    for e in o['ev']:
        if not e.get('rd'):
            continue
        y = yr[int(e['rd'][:4])]
        y['t'] += e.get('t') or 0
        y['d'] += e.get('d') or 0
        y['n'] += 1
    o['fy'] = [{'y': y, 'totT': v['t'], 'dpsT': round(v['d'], 2), 'n': v['n']}
               for y, v in sorted(yr.items())]
reitl = sorted(reits.values(), key=lambda o: o['n'])
print('  리츠 %d사 / %d건' % (len(reitl), len(reit_raw)))

# ─────────────────────────────────────────────────────────── 6. datapoint 출처
USE = {
    '61500-2':  '배당구분 — 결산/중간/분기 구성비, 필터',
    '61500-3':  '현금·현물 구분',
    '61500-5':  '주당배당금(보통주) — 연도별 추이, 주총 확정치 대사',
    '61500-6':  '주당배당금(종류주)',
    '61500-8':  '시가배당률(보통주) — KPI',
    '61500-10': '배당금총액 — 연도별 추이, 연속 증가 연수',
    '61500-11': '배당기준일 — 사업연도 귀속, 배당절차 개선 판정',
    '61500-12': '배당금 지급예정일 — 일정 타임라인',
    '61500-13': '주주총회 개최여부',
    '61500-14': '주주총회 예정일자',
    '61500-15': '이사회결의일 — 배당절차 개선 판정(기준일 − 결의일)',
    '61500-21': '종류주식명 — 우선주 배당 표',
    '61500-22': '종류주식 구분',
    '61500-23': '종류주식 주당배당금',
    '61500-24': '종류주식 시가배당률',
    '61500-25': '종류주식 배당금총액',
    '91444-2':  '배당구분(구서식 2분류) — 3분류 정규화 대상',
    '91444-5':  '기준일 — 무배당 추적, 개선 판정',
    '91444-7':  '이사회결의일 — 무배당 추적, 개선 판정',
}
# 기간 기준이 이사회결의일인 datapoint (나머지는 전부 공시일자) — 인스턴스 전수 확인
BD_PERIOD = {'61500-16', '61500-17', '61500-18', '91444-8', '91444-9', '91444-10'}
# ClassesOfShareCapitalAxis 가 붙는 스칼라 항목
CLS_AXIS = {'61500-5': 'ifrs-full:OrdinarySharesMember',
            '61500-6': 'krx-common:DifferentClassOfSharesMember',
            '61500-8': 'ifrs-full:OrdinarySharesMember',
            '61500-9': 'krx-common:DifferentClassOfSharesMember'}
# NameOfDifferentClassesOfStocksAxis(typed) 가 붙는 반복행 항목
TYPED_AXIS = {'61500-21', '61500-22', '61500-23', '61500-24', '61500-25'}

dpmap = []
with io.open(os.path.join(ROOT, '배당결정', 'out', 'datapoint_map.csv'),
             encoding='utf-8-sig', newline='') as f:
    for row in csv.DictReader(f):
        dp = row['dp']
        d = {'dp': dp, 'doc': row['docno'], 'lbl': row['서식항목'],
             'q': row['element_QName'], 't': row['type'],
             'pt': row['periodType'], 'u': row['unit'],
             'cv': row['값변환'], 'cs': row['코드체계'],
             'col': row['엑셀필드']}
        if dp in USE:
            d['use'] = USE[dp]           # 집계 지표를 만드는 datapoint 표시
        if dp in BD_PERIOD:
            d['bp'] = 1                       # 기간 = 이사회결의일
        if dp in CLS_AXIS:
            d['cls'] = CLS_AXIS[dp]
        if dp in TYPED_AXIS:
            d['typed'] = 1
        dpmap.append(d)
dpmap.sort(key=lambda r: (r['doc'], int(r['dp'].split('-')[1])))

# ─────────────────────────────────────────────────────────── 7. meta
src_cnt = collections.Counter(e.get('ks') for o in companies for e in o['ev'])
meta = {
    'asof': ASOF.isoformat(),
    'nRaw': len(raw), 'nFin': len(fin),
    'n61': sum(1 for x in own if is61(x)), 'n444': sum(1 for x in own if not is61(x)),
    'nCo': len(companies), 'nSub': len(subl), 'nReit': len(reitl),
    'subDropNames': len(dropped_names), 'subDropRows': dropped_rows,
    'nOrphan': n_orphan, 'nPending': n_pending, 'nDedupe': n_dedupe,
    'nBfix': sum(1 for o in companies for e in o['ev'] if e.get('bfix')),
    'fyMinSettled': FY_MIN_SETTLED, 'fyMinFull': FY_MIN_FULL, 'fyLast': FY_LAST_DONE,
    'catsrc': dict(src_cnt),
    'cats': CATS,
}

# ─────────────────────────────────────────────────────────── 7-2. 공시 원문 상세
# 차트에서 집계 숫자를 클릭했을 때 띄울 '서식 전체'. 텍스트블록(61500-19 등)이 커서
# 본 데이터와 분리해 두고 화면에서 필요할 때 <script> 로 지연 로드한다.
NUMERIC_DP = {'61500-5': 1, '61500-6': 1, '61500-8': 100, '61500-9': 100,
              '61500-10': 1, '61500-16': 1, '61500-17': 1,
              '91444-8': 1, '91444-9': 1}
detail = {}
for r in fin:
    is6 = is61(r)
    cname, _ = cat_of(r)
    bd, _bf = fix_bd(bdate(r), r.get('공시일자'))
    fv, fd = {}, {}
    for dp, f in r['facts'].items():
        v = f.get('value')
        if v is None or v == '':
            continue
        fv[dp] = v
        if dp in NUMERIC_DP:
            dd = dec_of(f.get('raw'), NUMERIC_DP[dp])
            if dd is not None:
                fd[dp] = dd
    if bd:                                   # 보정된 결의일을 반영
        fv['61500-15' if is6 else '91444-7'] = bd
    pf = []
    for s in (r.get('종류주식') or []):
        row = {}
        for dp in ('61500-21', '61500-22', '61500-23', '61500-24', '61500-25'):
            o_ = s.get(dp) or {}
            if o_.get('value') is not None:
                row[dp] = o_['value']
                if dp in ('61500-23', '61500-24', '61500-25'):
                    dd = dec_of(o_.get('raw'), 100 if dp == '61500-24' else 1)
                    if dd is not None:
                        row['d' + dp[-2:]] = dd
        if row:
            pf.append(row)
    cf = r['facts'].get('61500-2' if is6 else '91444-2') or {}
    rec = {
        'doc': r['docno'], 'ti': r.get('공시제목'), 'co': r.get('회사명'),
        'c': r.get('종목코드'), 'pub': r.get('공시일시'), 'ver': r.get('form_version'),
        'f': fv,
        # 팩트 카드가 컨텍스트를 만들 때 쓰는 값들 (이벤트와 동일 키)
        'en': (r.get('귀속법인명') if r.get('자회사공시여부') == 'Y' else r.get('종목코드')),
        'ca': cf.get('axis_member') or CAT_AXIS.get(cname),
        'dt': r.get('공시일자'), 'bd': bd,
    }
    if fd:
        rec['dc'] = fd
    if pf:
        rec['pf'] = pf
    if r.get('자회사공시여부') == 'Y':
        rec['sb'] = 1
        rec['sub'] = r.get('귀속법인명')
    if is6:
        rec['ta'] = TYPE_AXIS.get(fact(r, '61500-3'))
    if r.get('정정차수'):
        rec['rev'] = r['정정차수']
        rec['revn'] = r.get('체인_건수')
    detail[r['acptno']] = rec

# ── 관련 공시 연결
# 같은 배당(회사·배당구분·기준일)을 다루는 공시끼리 묶는다.
#   기준일공시(91444) → 배당결정(61500) → 정기주주총회결과(91482)
# ※ 같은 원소를 쓰더라도 컨텍스트가 완전히 같지는 않다(축 구성·기간이 다름). 아래 참조.
n_rel = 0
for o in list(comp.values()) + list(subs.values()):
    grp = collections.defaultdict(list)
    for e in o['ev']:
        grp[(e['k'], e.get('rd'))].append(e)
    for evs in grp.values():
        if len(evs) < 2:
            continue
        acs = [e['ac'] for e in evs]
        for e in evs:
            rec = detail.get(e['ac'])
            if rec is not None:
                rec['rel'] = [a for a in acs if a != e['ac']]
                n_rel += 1
    for e in o['ev']:
        if e.get('agm') and detail.get(e['ac']) is not None:
            detail[e['ac']]['agm'] = e['agm']
print('  관련 공시 연결: %d건' % n_rel)

dst2 = os.path.join(OUTD, 'detail.js')
with io.open(dst2, 'w', encoding='utf-8') as f:
    f.write('window.DIVD=')
    json.dump(detail, f, ensure_ascii=False, separators=(',', ':'))
    f.write(';\n')
print('wrote %s  (%.1f MB, %d건)' % (dst2, os.path.getsize(dst2) / 1e6, len(detail)))

payload = {'meta': meta, 'dp': dpmap, 'co': companies, 'sub': subl, 'reit': reitl}
os.makedirs(OUTD, exist_ok=True)
dst = os.path.join(OUTD, 'data.js')
with io.open(dst, 'w', encoding='utf-8') as f:
    f.write('window.DIV=')
    json.dump(payload, f, ensure_ascii=False, separators=(',', ':'))
    f.write(';\n')
print('wrote %s  (%.1f MB)' % (dst, os.path.getsize(dst) / 1e6))

# ─────────────────────────────────────────────────────────── 8. 검증 리포트
rep = []
rep.append('상장사 %d · 비상장자회사 %d · 리츠 %d' % (len(companies), len(subl), len(reitl)))
dupfy = [(o['n'], r['y']) for o in companies for r in o['fy'] if r['n'][0] > 1]
rep.append('한 사업연도에 결산배당 2건 이상인 (회사,FY): %d  %s' % (len(dupfy), dupfy[:8]))
fyec = collections.Counter(o['fye'] for o in companies)
rep.append('추정 결산기말 분포: %s' % dict(fyec.most_common()))
for o in companies:
    if o['fye'] != '12-31':
        rep.append('   비12월결산: %s (%s)' % (o['n'], o['fye']))
bfix = [(o['n'], e['rd'], e['bd']) for o in companies for e in o['ev'] if e.get('bfix')]
rep.append('결의일 연도오기 보정: %d건  %s' % (len(bfix), bfix))
agmn = sum(1 for o in companies for e in o['ev'] if e.get('agm'))
agmx = sum(1 for o in companies for e in o['ev'] if e.get('agm', {}).get('x'))
rep.append('주총 대사 성공 %d건 / 이사회 결의치와 불일치 %d건' % (agmn, agmx))
for o in companies:
    for e in o['ev']:
        if e.get('agm', {}).get('x'):
            rep.append('   ! %s FY%s  이사회 %s → 주총 %s (%s)'
                       % (o['n'], e.get('fy'), e.get('d'), e['agm']['v'], e['agm']['dt']))
imp_by_y = collections.Counter()
tot_by_y = collections.Counter()
for o in companies:
    for e in o['ev']:
        if e['q'] == 0 and e['k'] == 0 and e.get('g') is not None:
            y = e['dt'][:4]
            tot_by_y[y] += 1
            if e['g'] > 0:
                imp_by_y[y] += 1
rep.append('결산배당 개선 이행률(상장사, 공시연도): ' +
           ' '.join('%s %d/%d %.1f%%' % (y, imp_by_y[y], tot_by_y[y],
                                         100 * imp_by_y[y] / tot_by_y[y]) for y in sorted(tot_by_y)))
sw = collections.Counter(o['k']['sw'] for o in companies if o['k'].get('sw') is not None)
rep.append('최초 전환 사업연도 코호트: ' + str(dict(sorted(sw.items()))))
rep.append('현재 개선 방식 유지: %d사 / 결산배당 이력 보유 %d사'
           % (sum(1 for o in companies if o['k'].get('cur')),
              sum(1 for o in companies if 'cur' in o['k'])))
rep.append('연속배당 5년: %d사 · 4년: %d사'
           % (sum(1 for o in companies if o['k']['ds'] >= 5),
              sum(1 for o in companies if o['k']['ds'] == 4)))
rep.append('연속증가(총액) 3년: %d사' % sum(1 for o in companies if o['k']['inc'] >= 3))
rep.append('배당구분 출처: %s' % dict(src_cnt))
rep.append('종류주식 보유 건: %d' % sum(1 for o in companies for e in o['ev'] if e.get('pf')))
txt = '\n'.join(rep)
with io.open(os.path.join(HERE, '_build_report.txt'), 'w', encoding='utf-8') as f:
    f.write(txt + '\n')
print('--- report ---')
try:
    print(txt)
except UnicodeEncodeError:
    print('(see src/_build_report.txt)')
