
# ---------------------------------------------------------------- 조립(직접 만들기)
#
# 캡처를 통째로 분석하지 않고, 사용자가 블록을 하나씩 끼워 규칙을 만든다.
#   블록 1  목록 요청: Burp에서 복사한 요청 원문을 붙여 넣고, 쪽·편지함 자리를 정한다
#   블록 2  값 꺼내기: 목록 응답에서 메일마다 다른 값(키)을 고른다
#   블록 3  다운로드 요청: 요청 원문을 붙여 넣고, 키가 들어갈 자리를 정한다
#   블록 4  저장: 위 셋을 프로파일(profile.json)로 묶는다
# 화면은 '조립 명세'(spec)를 들고 있고, 서버는 그것으로 매번 프로파일을 새로 만든다.

LIST_ROLES = ('keep', 'page', 'offset', 'folder', 'now_ms', 'now_s', 'session')
DOWNLOAD_ROLES = ('keep', 'item', 'folder', 'now_ms', 'now_s', 'session')
SAVE_MODES = ('eml', 'file')    # 받은 것을 메일 원문으로 해석해 넣기 / 응답을 그대로 파일로 넣기
_SIZE_NAME_RE = re.compile(r'^(size|limit|rows|count|cnt|pagesize|page_size|perpage|per_page|listcount|list_count|num)$', re.I)


def guess_scheme(host, headers):
    """Burp 원문에는 http·https가 없다. 포트 80·8080이거나, 같은 호스트를 가리키는 Origin·Referer가 http://면 http로 본다.
    그 밖에는 https(대부분의 웹메일)."""
    h = (host or '').strip().lower()
    if h.endswith(':80') or h.endswith(':8080'):
        return 'http'
    if h.endswith(':443'):
        return 'https'
    for name in ('origin', 'referer'):
        v = (hget(headers, name) or '').strip().lower()
        m = re.match(r'^(https?)://([^/]+)', v)
        if m and m.group(2) == h:
            return m.group(1)
    return 'https'


def exch_from_text(text, base=''):
    """붙여 넣은 요청(Burp 요청 원문 또는 브라우저의 Copy as cURL)을 Exch로.

    base('https://호스트')를 주면 주소의 앞부분은 그것으로 정한다.
    """
    text = (text or '').strip()
    if not text:
        raise EVError('붙여 넣은 내용이 비어 있습니다.')
    if re.match(r'^curl(\.exe)?\s', text):
        return _exch_from_curl(text, base)
    first = text.split('\n', 1)[0].strip()
    if not _REQ_LINE.match(first):
        raise EVError('요청 원문이 아닙니다. Burp에서 요청 창(Request)의 내용을 첫 줄("GET /..." 또는 "POST /...")부터 '
                      '끝까지 복사해 넣어 주세요. 브라우저의 "Copy as cURL"도 됩니다.')
    rq = parse_raw_request(text.replace('\r\n', '\n').replace('\n', '\r\n'))
    target = rq['target']
    headers = rq['headers']
    body = rq['body'].rstrip(b'\r\n')
    if re.match(r'^https?://', target, re.I):
        u = urllib.parse.urlsplit(target)
        origin = '%s://%s' % (u.scheme, u.netloc)
        target = urllib.parse.urlunsplit(('', '', u.path or '/', u.query, ''))
    else:
        host = hget(headers, 'host')
        if not host and not base:
            raise EVError('요청에 Host 줄이 없습니다. 주소 칸에 https://호스트 를 적어 주세요.')
        origin = guess_scheme(host, headers) + '://' + host
    if base:
        origin = base.rstrip('/')
    if not re.match(r'^https?://[^/\s]+$', origin):
        raise EVError('주소는 https://호스트 꼴로 적어 주세요(뒤에 경로 없이): %s' % origin)
    return Exch(0, rq['method'], origin + target, headers, body, 0, [], b'')


def _exch_from_curl(text, base):
    t = text.replace('^"', '"').replace('^\r\n', ' ').replace('^\n', ' ').replace('\\\r\n', ' ').replace('\\\n', ' ')
    t = t.replace('^', '')
    m = re.search(r'''curl(?:\.exe)?\s+(?:--url\s+)?\$?(['"])(https?://.*?)\1''', t, re.S) or \
        re.search(r'''(?:^|\s)(['"]?)(https?://[^\s'"]+)\1''', t)
    if not m:
        raise EVError('curl 명령에서 주소를 찾지 못했습니다.')
    url = m.group(2)
    headers = []
    for mh in re.finditer(r'''(?:-H|--header)\s+\$?(['"])(.*?)\1''', t, re.S):
        name, sep, val = mh.group(2).partition(':')
        if sep:
            headers.append((name.strip(), val.strip()))
    mc = re.search(r'''(?:-b|--cookie)\s+\$?(['"])(.*?)\1''', t, re.S)
    if mc:
        headers.append(('Cookie', mc.group(2).strip()))
    body = b''
    md = re.search(r'''(?:--data-raw|--data-binary|--data-urlencode|--data|-d)\s+\$?(['"])(.*?)\1''', t, re.S)
    if md:
        body = md.group(2).encode('utf-8')
    mm = re.search(r'''(?:-X|--request)\s+['"]?([A-Za-z]+)''', t)
    method = mm.group(1).upper() if mm else ('POST' if body else 'GET')
    if base:
        u = urllib.parse.urlsplit(url)
        url = base.rstrip('/') + urllib.parse.urlunsplit(('', '', u.path or '/', u.query, ''))
    return Exch(0, method, url, headers, body, 0, [], b'')


def raw_of(ex, mask=True):
    """Exch를 요청 원문 글자로. mask면 쿠키 줄은 빼고 세션에 묶인 헤더 값은 가린다(파일에 남길 때)."""
    lines = ['%s %s HTTP/1.1' % (ex.method, ex.path + ('?' + ex.query if ex.query else '')), 'Host: %s' % ex.host]
    for k, v in ex.req_headers:
        lk = k.lower()
        if lk in ('host', 'content-length'):
            continue
        if mask and lk == 'cookie':
            continue
        if mask and SESSION_HEADER_RE.search(lk) and '{{' not in (v or ''):
            v = MASKED          # 사용자가 적은 참조({{…}})는 값이 아니므로 그대로 둔다
        lines.append('%s: %s' % (k, v))
    return '\r\n'.join(lines) + '\r\n\r\n' + ex.req_text()


def has_login(ex):
    """요청에 로그인 값(쿠키, Authorization·토큰 헤더)이 들어 있는지. 가려 둔 "(세션)"은 값으로 치지 않는다."""
    if cookies_of(ex.req_headers):
        return True
    return any(SESSION_HEADER_RE.search(k.lower()) and (v or '').strip() not in ('', MASKED) and '{{' not in v
               for k, v in ex.req_headers)


def _num_slot(slots, rx):
    for k, v in slots.items():
        if re.match(r'^\d{1,5}$', v or '') and rx.match(slot_name(k) or ''):
            return int(v)
    return None


def suggest_list_role(key, v, slots):
    name = slot_name(key)
    if re.match(r'^1\d{12}$', v):
        return {'role': 'now_ms'}
    if re.match(r'^1\d{9}$', v) and not ID_NAME_RE.search(name or ''):
        return {'role': 'now_s'}
    if name and PAGE_NAME_RE.match(name) and re.match(r'^\d{1,7}$', v):
        if OFFSET_NAME_RE.search(name):
            return {'role': 'offset', 'start': 0, 'step': _num_slot(slots, _SIZE_NAME_RE) or 20}
        return {'role': 'page', 'start': 0 if v == '0' else 1, 'step': 1}
    if name and SOLO_FOLDER_RE.search(name) and v != '' and len(v) <= 80:
        return {'role': 'folder'}
    if name and TOKEN_NAME_RE.search(name) and len(v) >= 8:
        return {'role': 'session'}
    return {'role': 'keep'}


def describe_request(ex, kind='list', list_resp=None, rule=None, folder_value=''):
    """화면에 보여 줄 요청의 값 자리들과, 자리마다 어림잡은 쓰임."""
    slots = req_slots(ex)
    rows = []
    taken_page = False
    cols = _item_columns(list_resp, rule) if kind == 'download' else None
    for key, v in slots.items():
        if key[0] == 'path' and v == '':
            continue
        if kind == 'list':
            role = suggest_list_role(key, v, slots)
            if role['role'] in ('page', 'offset'):
                if taken_page:
                    role = {'role': 'keep'}
                taken_page = True
        else:
            role = suggest_download_role(key, v, cols, rule, folder_value)
        row = {'code': slot_code(key), 'label': slot_label(key), 'name': slot_name(key), 'value': v}
        row.update(role)
        rows.append(row)
    return {'method': ex.method, 'url': ex.url, 'base': ex.base, 'path': ex.path, 'slots': rows,
            'login': has_login(ex), 'body_kind': ex.body_kind()}


def _item_columns(resp_ex, rule):
    """목록 응답의 항목들을 열로: [(열 경로 또는 필드 이름, [값...])]."""
    if resp_ex is None or not rule:
        return []
    if rule.get('type') == 'json':
        arr = jget(resp_ex.json(), rule.get('items', ''))
        if isinstance(arr, dict):
            arr = list(arr.values())
        if not isinstance(arr, list):
            return []
        order = OrderedDict()
        for it in arr[:500]:
            for p, val in json_leaves(it):
                if re.search(r'(^|\.)\d+(\.|$)', p) or isinstance(val, bool) or val is None:
                    continue
                order.setdefault(p, []).append(to_scalar_str(val))
        idp = (rule.get('fields') or {}).get('id')
        out = list(order.items())
        out.sort(key=lambda t: t[0] != idp)          # 키 열을 맨 앞에
        return out
    try:
        items = parse_items(rule, resp_ex.text(), {'folder': ''}, None)
    except Exception:
        return []
    names = OrderedDict()
    for it in items:
        for k, val in it.items():
            names.setdefault(k, []).append(val)
    return list(names.items())


def suggest_download_role(key, v, cols, rule, folder_value):
    name = slot_name(key)
    if folder_value and v == folder_value and (SOLO_FOLDER_RE.search(name or '') or not v.isdigit()):
        return {'role': 'folder', 'why': '지금 편지함 값과 같음'}
    if v != '':
        # 값으로 맞춰 보기(가장 믿을 만함). 메일마다 값이 다른 열을 먼저 본다.
        # 항목이 둘 이상인데 모든 항목에서 값이 같은 열은 건너뛴다 — 그런 값은 "그대로" 둬도 똑같다.
        many = max([len(vals) for _c, vals in cols or []] or [0]) >= 2
        varying = [(col, vals) for col, vals in cols or [] if len(set(vals)) >= 2 or not many]
        for col, vals in varying:
            if v in vals:
                return {'role': 'item', 'field': col, 'why': '목록 응답의 "%s" 값과 같음' % col}
        # 자리 값 안에 목록 값이 들어 있는 경우(예: 163247.patch, mail_123.eml, MSG-123)
        best = None
        for col, vals in varying:
            for x in set(vals):
                if len(x) < 3 or len(x) >= len(v):
                    continue
                for m in re.finditer(re.escape(x), v):
                    a, b = m.start(), m.end()
                    if (a and v[a - 1].isalnum()) or (b < len(v) and v[b].isalnum()):
                        continue
                    if best is None or len(x) > len(best[1]):
                        best = (col, x, v[:a], v[b:])
                    break
        if best:
            col, x, pre, post = best
            return {'role': 'item', 'field': col, 'pre': pre, 'post': post,
                    'why': '"%s"의 %s 자리에 목록의 "%s" 값이 들어 있음(앞뒤 글자는 그대로)' % (v, x, col)}
        if rule and rule.get('type') == 'json':  # 이름으로 맞춰 보기
            for col, _vals in cols or []:
                if name and col.split('.')[-1].lower() == name.lower():
                    return {'role': 'item', 'field': col, 'why': '목록 응답의 "%s"와 이름이 같음' % col}
    if re.match(r'^1\d{12}$', v):
        return {'role': 'now_ms'}
    if name and TOKEN_NAME_RE.search(name) and len(v) >= 8:
        return {'role': 'session'}
    return {'role': 'keep'}


def parse_folders(text, current=''):
    """'받은편지함=0, 보낸편지함=1' 또는 '0, 1' → [{'name', 'value'}]."""
    out = []
    for part in re.split(r'[,\n]', text or ''):
        part = part.strip()
        if not part:
            continue
        name, sep, val = part.partition('=')
        if sep:
            out.append(OrderedDict([('name', name.strip() or val.strip()), ('value', val.strip())]))
        else:
            out.append(OrderedDict([('name', part), ('value', part)]))
    if not out and current != '':
        out.append(OrderedDict([('name', current), ('value', current)]))
    return out


def _repl_for(ex, roles, kind, rule=None):
    """자리별 쓰임(roles: {자리 글자: {...}})을 build_template의 바꿀 자리로."""
    slots = req_slots(ex)
    repl, paging, folder_key = {}, OrderedDict(), None
    for code, r in (roles or {}).items():
        key = slot_from_code(code, slots)
        role = (r or {}).get('role') or 'keep'
        if key is None or role == 'keep':
            continue
        allowed = LIST_ROLES if kind == 'list' else DOWNLOAD_ROLES
        if role not in allowed:
            raise EVError('%s의 쓰임 "%s"을(를) 알 수 없습니다.' % (slot_label(key), role))
        if role in ('page', 'offset'):
            name = 'page' if not paging else 'page%d' % (len(paging) + 1)
            try:
                start, step = int(r.get('start', 1 if role == 'page' else 0)), int(r.get('step', 1))
            except (TypeError, ValueError):
                raise EVError('%s의 시작값·증가값은 숫자여야 합니다.' % slot_label(key))
            if step < 1:
                raise EVError('%s의 증가값은 1 이상이어야 합니다.' % slot_label(key))
            paging[name] = OrderedDict([('start', start), ('step', step)])
            repl[key] = [('var', name)]
        elif role == 'folder':
            repl[key] = [('var', 'folder')]
            folder_key = key
        elif role in ('now_ms', 'now_s'):
            repl[key] = [('var', role)]
        elif role == 'session':
            if not slot_name(key):
                raise EVError('%s은(는) 이름이 없는 자리라 세션 값으로 둘 수 없습니다.' % slot_label(key))
            repl[key] = [('var', 'session.param.%s' % slot_name(key))]
        elif role == 'item':
            parts = [('var', _field_for(r.get('field') or 'id', rule))]
            if r.get('pre'):
                parts.insert(0, ('const', str(r['pre'])))
            if r.get('post'):
                parts.append(('const', str(r['post'])))
            repl[key] = parts
    return repl, paging, folder_key


def _field_for(col, rule):
    """다운로드에 넣을 목록 값(JSON 경로 또는 필드 이름)을 프로파일의 필드 이름으로. JSON이면 없을 때 더한다."""
    if not rule:
        raise EVError('먼저 블록 2에서 목록 응답의 키를 정해 주세요.')
    fields = rule['fields']
    if rule.get('type') == 'json':
        for name, rel in fields.items():
            if rel == col:
                return name
        name = Analyzer._field_name(col, fields)
        fields[name] = col
        return name
    if col in fields:
        return col
    raise EVError('목록 규칙에 "%s" 값이 없습니다. 블록 2를 다시 확인해 주세요.' % col)


def build_profile(spec, need_download=False):
    """조립 명세로 프로파일을 만든다. 반환: (프로파일, 목록 요청 Exch, 다운로드 요청 Exch 또는 None)."""
    spec = spec or {}
    base = (spec.get('base') or '').strip()
    ls = spec.get('list') or {}
    if not (ls.get('raw') or '').strip():
        raise EVError('블록 1에 목록 요청을 붙여 넣어 주세요.')
    L = exch_from_text(ls['raw'], base)
    base = L.base
    lrepl, paging, fkey = _repl_for(L, ls.get('roles'), 'list')
    folder_val = req_slots(L).get(fkey) if fkey else None
    folders = parse_folders(ls.get('folders'), folder_val or '') if fkey else [
        OrderedDict([('name', '기본'), ('value', '')])]
    cookies = cookies_of(L.req_headers)
    ltpl = build_template(L, lrepl, cookies)
    rule = spec.get('parse') or None
    if rule:
        rule = json.loads(json.dumps(rule), object_pairs_hook=OrderedDict)
        if rule.get('type') not in ('json', 'regex') or not (rule.get('fields') or {}).get('id'):
            raise EVError('블록 2의 값 꺼내기 규칙이 비어 있습니다. 키를 다시 골라 주세요.')
        if fkey is not None:
            Analyzer._folder_in_patterns(rule, folder_val, {'folder': (fkey, [folder_val])})
    steps = []
    D = None
    ds = spec.get('download') or {}
    if (ds.get('raw') or '').strip():
        if not rule:
            raise EVError('다운로드 요청에 넣을 키가 아직 없습니다. 블록 2에서 목록 응답의 키를 먼저 정해 주세요.')
        D = exch_from_text(ds['raw'], base)
        if hget(D.req_headers, 'host') and hget(D.req_headers, 'host') != urllib.parse.urlsplit(base).netloc:
            D = exch_from_text(ds['raw'])           # 다운로드는 다른 호스트로 가는 경우
        drepl, _pg, _fk = _repl_for(D, ds.get('roles'), 'download', rule)
        if not any(p[0] == 'var' and p[1] not in ('folder', 'now_ms', 'now_s') and not p[1].startswith('session.')
                   for parts in drepl.values() for p in parts):
            raise EVError('블록 3에서 목록의 키를 넣을 자리를 하나 이상 정해 주세요. 그대로 두면 늘 같은 메일만 받습니다.')
        dtpl = build_template(D, drepl, cookies_of(D.req_headers) or cookies)
        if D.base != base:
            dtpl['url'] = D.base + dtpl['url']
        steps.append(OrderedDict([('request', dtpl)]))
    elif need_download:
        raise EVError('블록 3에 다운로드 요청을 붙여 넣어 주세요.')
    if rule is None:
        rule = OrderedDict([('type', 'json'), ('items', ''), ('fields', OrderedDict())])
    p = Analyzer._make_profile(L, base, folders, ltpl, OrderedDict([('vars', paging), ('max_pages', 2000)])
                               if paging else None, rule, steps, fkey is not None)
    if ds.get('unwrap'):
        p['download']['unwrap'] = ds['unwrap']
    save = ds.get('save') or 'eml'
    if save not in SAVE_MODES:
        raise EVError('저장 방식 "%s"을(를) 알 수 없습니다.' % save)
    p['download']['save'] = save
    # 로그인 쿠키·인증 헤더·세션 값을 쓰는 규칙만 수집 전에 세션을 요구한다(공개 사이트는 세션 없이 돈다)
    p['session']['needed'] = bool(has_login(L) or (D is not None and has_login(D))
                                  or '{{session.' in json.dumps(p, ensure_ascii=False))
    # 다시 고칠 수 있게 명세도 남긴다. 쿠키와 세션 값은 빼고.
    keep = OrderedDict([('base', base), ('list', OrderedDict([
        ('raw', raw_of(L)), ('roles', ls.get('roles') or {}), ('folders', ls.get('folders') or '')]))])
    if spec.get('parse'):
        keep['parse'] = spec['parse']
    if D is not None:
        keep['download'] = OrderedDict([('raw', raw_of(D)), ('roles', ds.get('roles') or {}), ('save', save)])
    p['_build'] = keep
    return p, L, D


def resp_to_exch(L, resp):
    """보낸 목록 요청과 받은 응답을 Exch 하나로(값 꺼내기에서 쓴다)."""
    return Exch(0, L.method, resp.url, L.req_headers, L.req_body, resp.status, resp.headers, resp.body)


def describe_list_response(ex):
    """목록 응답에서 고를 거리: JSON이면 항목 배열과 열, 글자면 메일 키처럼 생긴 되풀이 값."""
    an = Analyzer([ex])
    out = {'json': ex.json() is not None, 'arrays': [], 'guesses': []}
    for c in sorted(an._list_candidates(ex), key=lambda c: -c['score']):
        if c['kind'] == 'json':
            rows = an._rows_of(ex, c['apath'])
            fields = OrderedDict()
            for r in rows[:50]:
                for p, v in r.items():
                    if re.search(r'(^|\.)\d+(\.|$)', p):
                        continue
                    if p not in fields or (fields[p] == '' and v != ''):
                        fields[p] = v
            keys = [col[1] for col in c['columns']]
            out['arrays'].append({'path': c['apath'], 'count': c['count'], 'keys': keys,
                                  'fields': [{'path': p, 'sample': v[:60], 'key': p in keys} for p, v in fields.items()]})
        else:
            out['guesses'].append({'pattern': c['field'], 'count': c['count'], 'sample': c.get('sample', '')[:60],
                                   'name': c.get('name', '')})
    if out['json'] and not out['arrays']:
        for apath, arr in json_arrays(ex.json()):
            if arr and isinstance(arr[0], dict):
                out['arrays'].append({'path': apath, 'count': len(arr), 'keys': [], 'fields': [
                    {'path': p, 'sample': to_scalar_str(v)[:60], 'key': False}
                    for p, v in json_leaves(arr[0]) if not re.search(r'(^|\.)\d+(\.|$)', p)]})
    return out


def make_rule(ex, choice):
    """화면에서 고른 것(choice)으로 목록 해석 규칙을 만든다.

    choice: {'type': 'json', 'items': 배열 경로, 'id': 키 경로}
            {'type': 'regex', 'id': 정규식} 또는 {'type': 'regex', 'samples': [응답에 보이는 키 값 1~2개]}
    """
    choice = choice or {}
    if choice.get('type') == 'json':
        if not choice.get('id'):
            raise EVError('키로 쓸 필드를 골라 주세요.')
        fields = OrderedDict([('id', choice['id'])])
        rule = OrderedDict([('type', 'json'), ('items', choice.get('items') or ''), ('fields', fields)])
        if ex is not None and ex.json() is not None:
            Analyzer([ex])._add_display_fields(ex, rule['items'], fields)
        for name, rel in (choice.get('extra') or {}).items():
            if name not in fields and rel:
                fields[name] = rel
        return rule
    if choice.get('type') != 'regex':
        raise EVError('값 꺼내는 방식을 골라 주세요.')
    pat = (choice.get('id') or '').strip()
    note = ''
    samples = [s.strip() for s in choice.get('samples') or [] if s and s.strip()]
    if not pat and samples:
        if ex is None:
            raise EVError('먼저 블록 1에서 "보내 보기"로 목록 응답을 받아 주세요.')
        text = ex.text()
        miss = [s for s in samples if s not in text]
        if miss:
            raise EVError('응답에 이 값이 없습니다: %s — 응답 보기에서 보이는 그대로 적어 주세요.' % ', '.join(miss))
        got = derive_regex([(text, s) for s in samples])
        if not got:
            raise EVError('그 값들을 잡아내는 규칙을 만들지 못했습니다. 다른 메일의 키 값으로 해 보거나, 정규식을 직접 적어 주세요.')
        pat, _n, q = got
        if q < 1.0:
            note = '모양이 다른 값도 섞여 잡혔습니다. 아래 목록을 보고 정규식을 다듬어 주세요.'
    if not pat:
        raise EVError('정규식을 적거나, 응답에 보이는 키 값을 1~2개 적어 주세요.')
    try:
        rx = re.compile(render_tpl(pat, {'folder': ''}, None) if '{{' in pat else pat)
    except (re.error, EVError) as e:
        raise EVError('정규식 오류: %s' % e)
    if rx.groups < 1 and not rx.groupindex:
        raise EVError('정규식에 키를 담을 괄호 ( ) 가 있어야 합니다.')
    rule = OrderedDict([('type', 'regex'), ('fields', OrderedDict([('id', pat)]))])
    if choice.get('unescape'):
        rule['unescape'] = choice['unescape']
    if note:
        rule['_note'] = note
    return rule


# ---------------------------------------------------------------- 키를 글로 적기
#
# 사내에는 AI가 없으니 문장을 알아듣는 것이 아니다. 적은 글을 낱말로 나눠, 응답에 실제로 있는
# 필드 이름(대소문자·밑줄·점 무시)이나 값과 맞는 것을 찾는다. "id 말고 mailSN"처럼 뺄 것도 적을 수 있다.

_SAY_Q = u'"\'`“”‘’「」『』'
_SAY_QUOTE_RE = re.compile(u'[%s]([^%s]{1,80})[%s]' % (_SAY_Q, _SAY_Q, _SAY_Q))
_SAY_ASCII_RE = re.compile(r'[A-Za-z0-9_$@][A-Za-z0-9_$@.\-\[\]]*')
_SAY_NEG_RE = re.compile(u'^\\s*(은|는|이|가|값은|값이|값|도)?\\s*(말고|아니고|아니라|아님|아니에요|아닙니다|빼고|제외)')
_HANGUL_RE = re.compile(u'[가-힣]')


def say_words(text):
    """글에서 맞춰 볼 낱말들: [(낱말, 빼라는 말인지)]. 따옴표 안, 영문·숫자 덩어리, 한글이 든 덩어리."""
    out = OrderedDict()

    def add(w, end):
        w = w.strip().strip(u'.,:;!?()<>{}-')
        if not w:
            return
        neg = bool(_SAY_NEG_RE.match(text[end:end + 12]))
        out[w] = out.get(w, False) or neg

    for m in _SAY_QUOTE_RE.finditer(text):
        add(m.group(1), m.end())
    for m in _SAY_ASCII_RE.finditer(text):
        add(m.group(0), m.end())
    for m in re.finditer(r'\S+', text):
        if _HANGUL_RE.search(m.group(0)):
            add(m.group(0), m.end())        # 한글 필드 이름(번호·제목 …)도 맞춰 본다
    return list(out.items())


def _say_norm(s):
    return re.sub(u'[^0-9a-z가-힣]', '', re.sub(r'\[\d*\]', '', s).lower())


def _say_name(w, names):
    """낱말 w가 이름들(경로, 끝 이름 …) 가운데 하나를 가리키면 (점수, 까닭)."""
    w2 = re.sub(r'\[\d*\]', '', w)
    if w2 in names:
        return 100, '이름이 같음'
    if w2.lower() in [n.lower() for n in names]:
        return 90, '대소문자만 다름'
    nw = _say_norm(w)
    if len(nw) >= 2 and nw in [_say_norm(n) for n in names]:
        return 80, '밑줄·점 같은 기호만 다름'
    for n in names:            # 한글 이름 뒤에 토씨가 붙은 것: "번호가", "제목은"
        if _HANGUL_RE.search(n) and w.startswith(n) and 0 < len(w) - len(n) <= 3 and \
                not re.search(u'[^가-힣]', w[len(n):]):
            return 70, '이름 뒤에 토씨'
    return 0, ''


def _say_rows(ex, apath):
    data = ex.json()
    for ap, arr in json_arrays(data) if data is not None else []:
        if ap == apath:
            return [OrderedDict((p, to_scalar_str(v)) for p, v in json_leaves(it))
                    for it in arr[:500] if isinstance(it, dict)]
    return []


def choice_from_words(ex, text, desc=None):
    """적은 글에서 키를 찾아 choice로. {'choice', 'word', 'how', 'others'}. 못 찾으면 EVError(비슷한 이름을 알려 줌)."""
    text = (text or '').strip()
    if not text:
        raise EVError('키 이름이나 응답에 보이는 키 값을 적어 주세요.')
    if ex is None:
        raise EVError('먼저 블록 1에서 "보내 보기"로 목록 응답을 받아 주세요.')
    desc = desc or describe_list_response(ex)
    words = say_words(text)
    if not words:
        raise EVError('적은 글에서 맞춰 볼 낱말을 찾지 못했습니다. 필드 이름(예: mailId)이나 키 값(예: 12345)을 적어 주세요.')
    pos = [w for w, neg in words if not neg]
    negs = [w for w, neg in words if neg]
    cands = []          # (점수, 차례, choice, 낱말, 까닭)
    banned = set()
    order = 0
    names_all = []

    for a in desc.get('arrays') or []:
        rows = _say_rows(ex, a['path'])
        for f in a['fields']:
            order += 1
            p = f['path']
            names = [p, p.split('.')[-1], (a['path'] + '.' + p) if a['path'] else p]
            names_all.append(p)
            key = (a['path'], p)
            vals = [r.get(p, '') for r in rows]
            distinct = len(set(vals)) == len(vals) and len(vals) > 1
            bonus = (5 if f.get('key') else 0) + (3 if distinct else 0) + (2 if ID_TAIL_RE.search(p) else 0)
            choice = {'type': 'json', 'items': a['path'], 'id': p}
            for w in negs:
                if _say_name(w, names)[0] >= 70 or (len(w) >= 2 and w in vals):
                    banned.add(key)
            for w in pos:
                sc, why = _say_name(w, names)
                if sc:
                    cands.append((sc + bonus, order, choice, w, '필드 %s (%s)' % (p, why), key))
                elif len(w) >= 2 and w in vals and not (w.isdigit() and len(w) < 3):
                    cands.append((60 + bonus, order, choice, w, '값 "%s"이(가) 든 필드 %s' % (w, p), key))

    if not desc.get('arrays'):
        body = ex.text()
        for g in desc.get('guesses') or []:
            order += 1
            if not g.get('name'):
                continue
            names_all.append(g['name'])
            for w in pos:
                sc, why = _say_name(w, [g['name']])
                if sc:
                    cands.append((sc, order, {'type': 'regex', 'id': g['pattern']}, w,
                                  '%s 자리 (%s, 예: %s)' % (g['name'], why, g['sample']), ('g', g['pattern'])))
        named = set(c[3] for c in cands)
        for w in pos:
            if w in named or not re.match(r'^[A-Za-z_][\w\-]*$', w):
                continue
            # 응답 글 안의 "이름=값", "이름: 값", <input name="이름" value="값">
            vals = []
            v_re = r'''([0-9A-Za-z_\-.:|%@+]{1,80})'''
            for rx in (r'(?<![\w\-])' + re.escape(w) + r'''\s*["']?\s*[=:]\s*["']?''' + v_re,
                       r'''\bname\s*=\s*["']?''' + re.escape(w) + r'''["'\s][^>]{0,200}?\bvalue\s*=\s*["']?''' + v_re):
                for m in re.finditer(rx, body, re.I):
                    if m.group(1) not in vals and m.group(1).lower() != w.lower():
                        vals.append(m.group(1))
            if vals:
                got = derive_regex([(body, v) for v in vals[:2]])
                if got:
                    cands.append((75, order, {'type': 'regex', 'id': got[0]}, w,
                                  '응답 글의 %s=… 자리 (예: %s, %d개)' % (w, vals[0], len(vals)), ('r', got[0])))
        seen = [w for w in pos if len(w) >= 2 and not (w.isdigit() and len(w) < 3) and _occurrences(body, w, 1)
                and w not in named]
        if seen and not cands:
            cands.append((60, order, {'type': 'regex', 'samples': seen[:2]}, seen[0],
                          '응답에 보이는 값 %s' % ', '.join('"%s"' % s for s in seen[:2]), ('s', tuple(seen[:2]))))

    cands = [c for c in cands if c[5] not in banned]
    cands.sort(key=lambda c: (-c[0], c[1]))
    picked, seen_keys = [], set()
    for c in cands:
        if c[5] not in seen_keys:
            seen_keys.add(c[5])
            picked.append(c)
    if not picked:
        lines = ['적은 글에서 응답에 있는 필드 이름이나 값을 찾지 못했습니다.']
        lowers = OrderedDict((n.split('.')[-1].lower(), n) for n in names_all)
        near = []
        for w in pos:
            for m in difflib.get_close_matches(w.lower(), list(lowers.keys()), 3, 0.6):
                if lowers[m] not in near:
                    near.append(lowers[m])
        if near:
            lines.append('비슷한 이름: ' + ', '.join(near) + ' — 이 가운데 하나면 그 이름을 적어 주세요.')
        keys = [f['path'] for a in desc.get('arrays') or [] for f in a['fields'] if f.get('key')]
        if keys:
            lines.append('항목마다 값이 다른 필드(키 후보): ' + ', '.join(keys[:12]))
        elif names_all:
            lines.append('응답에 있는 이름: ' + ', '.join(names_all[:12]))
        raise EVError('\n'.join(lines))
    best = picked[0]
    others = [c[4] for c in picked[1:5]]
    return {'choice': best[2], 'word': best[3], 'how': best[4], 'others': others}
