
# ---------------------------------------------------------------- 자리표시자와 목록 해석 규칙
#
# 프로파일의 요청 틀에는 {{이름}} 또는 {{이름|거르개}} 꼴의 자리표시자를 쓴다.
#   이름   : id 같은 목록 항목의 필드, folder, page, now_ms, now_s, rand,
#            session.cookie.쿠키이름, session.header.헤더이름,
#            session.param.파라미터이름, session.var.변수이름
#   거르개 : url(퍼센트 인코딩), urlp(공백을 +로), json(JSON 문자열 안에 넣기),
#            re(정규식 안에 넣기), unurl(퍼센트 인코딩 풀기),
#            jsonv(JSON 값 자리: 숫자·true·false·null이면 그대로, 아니면 따옴표로 묶음)

_PH = re.compile(r'\{\{\s*([^{}|\s]+)\s*(?:\|\s*(\w+)\s*)?\}\}')
_JSON_LIT_RE = re.compile(r'^(-?(0|[1-9]\d*)(\.\d+)?([eE][+-]?\d+)?|true|false|null)$')


def _lookup_var(name, vars_, session):
    if name in vars_:
        return vars_[name]
    if name == 'now_ms':
        return int(time.time() * 1000)
    if name == 'now_s':
        return int(time.time())
    if name == 'rand':
        return random.randint(100000, 999999)
    if name.startswith('session.'):
        if session is None:
            raise ProfileError('세션 값이 필요한데 세션이 없습니다: %s' % name)
        kind, _, key = name[len('session.'):].partition('.')
        if kind == 'cookie':
            val = session.cookies.get(key)
        elif kind == 'header':
            val = session.headers.get(key.lower())
        elif kind == 'param':
            val = session.params.get(key)
        elif kind == 'var':
            val = session.vars.get(key)
        else:
            val = None
        if val is None:
            raise SessionExpired(
                '세션 값 "%s"이(가) 없습니다. 이 값이 들어 있는 요청(보통 목록 요청)을 Burp에서 복사해 '
                '"세션 붙여넣기"에 넣어 주세요.' % name)
        return val
    raise ProfileError('자리표시자 {{%s}}에 넣을 값이 없습니다.' % name)


def render_tpl(tpl, vars_, session=None):
    """틀 안의 {{...}}를 실제 값으로 바꾼다."""
    if tpl is None:
        return None

    def sub(m):
        name, flt = m.group(1), (m.group(2) or '')
        val = to_scalar_str(_lookup_var(name, vars_, session))
        if flt == 'url':
            return urllib.parse.quote(val, safe='')
        if flt == 'urlk':
            return urllib.parse.quote(val, safe='', encoding='cp949', errors='replace')
        if flt == 'urlp':
            return urllib.parse.quote_plus(val)
        if flt == 'json':
            return json.dumps(val, ensure_ascii=False)[1:-1]
        if flt == 'jsonv':
            # JSON 본문에서 원래 숫자·true·null이던 자리: 그런 값이면 그대로, 글자면 따옴표로 묶어 JSON이 깨지지 않게
            return val if _JSON_LIT_RE.match(val) else json.dumps(val, ensure_ascii=False)
        if flt == 're':
            return re.escape(val)
        if flt == 'unurl':
            return urllib.parse.unquote(val)
        return val

    return _PH.sub(sub, tpl)


def parse_items(rule, text, vars_=None, session=None):
    """목록 응답에서 항목들을 꺼낸다. 항목은 {'id': ..., 그 밖의 필드...}."""
    rule = rule or {}
    fields = rule.get('fields') or {}
    if 'id' not in fields:
        raise ProfileError('list.parse.fields 안에 "id"가 있어야 합니다.')
    kind = rule.get('type')
    items = []
    if kind == 'json':
        obj = loads_lenient(text)
        if obj is None:
            raise FetchError('목록 응답이 JSON이 아닙니다.')
        arr = jget(obj, rule.get('items', ''))
        if arr is None:
            raise FetchError('목록 응답에 "%s" 배열이 없습니다.' % rule.get('items', ''))
        if isinstance(arr, dict):
            arr = list(arr.values())
        if not isinstance(arr, list):
            raise FetchError('목록 응답의 "%s"이(가) 배열이 아닙니다.' % rule.get('items', ''))
        for it in arr:
            d = OrderedDict()
            for name, rel in fields.items():
                v = jget(it, rel)
                if v is not None and not isinstance(v, (dict, list)):
                    d[name] = to_scalar_str(v)
            if d.get('id', '') != '':
                items.append(d)
    elif kind == 'regex':
        unesc = rule.get('unescape') or ''

        def fix(v):
            if v is None:
                return ''
            if unesc == 'html':
                return html.unescape(v)
            if unesc == 'url':
                return urllib.parse.unquote(v)
            return v

        cols = OrderedDict()
        rows = None
        for name, pat in fields.items():
            try:
                rx = re.compile(render_tpl(pat, vars_ or {}, session), re.S)
            except re.error as e:
                raise ProfileError('정규식 오류(%s): %s' % (name, e))
            if rx.groupindex:                     # 이름 붙은 그룹 = 한 행을 통째로 잡는 패턴
                if 'id' not in rx.groupindex:
                    raise ProfileError('이름 붙은 그룹을 쓰는 패턴에는 (?P<id>...)가 있어야 합니다.')
                rows = [OrderedDict((k, fix(v)) for k, v in m.groupdict().items())
                        for m in rx.finditer(text)]
                break
            if rx.groups < 1:
                raise ProfileError('정규식 "%s"에 괄호 그룹이 없습니다.' % name)
            cols[name] = [fix(m.group(1)) for m in rx.finditer(text)]
        if rows is None:
            if len(cols) == 1:
                rows = [OrderedDict(id=v) for v in cols['id']]
            else:
                sizes = set(len(v) for v in cols.values())
                if len(sizes) > 1:
                    raise FetchError('필드별로 잡힌 개수가 다릅니다: ' +
                                     ', '.join('%s=%d' % (k, len(v)) for k, v in cols.items()))
                names = list(cols.keys())
                rows = [OrderedDict((n, cols[n][i]) for n in names) for i in range(len(cols['id']))]
        seen = set()
        for d in rows:
            if d.get('id', '') == '':
                continue
            sig = tuple(d.values())
            if sig in seen:
                continue
            seen.add(sig)
            items.append(d)
    else:
        raise ProfileError('list.parse.type은 "json" 또는 "regex"여야 합니다.')
    return items


def extract_value(rule, text, headers=None):
    """다운로드 앞 단계 응답에서 값 하나를 꺼낸다(연쇄 다운로드, 토큰 미리 받기)."""
    if 'json' in rule:
        obj = loads_lenient(text)
        v = jget(obj, rule['json']) if obj is not None else None
        return None if v is None or isinstance(v, (dict, list)) else to_scalar_str(v)
    if 'regex' in rule:
        m = re.search(rule['regex'], text, re.S)
        return m.group(1) if m and m.groups() else (m.group(0) if m else None)
    if 'header' in rule:
        v = hget(headers or [], rule['header'], None)
        return v
    return None


# ---------------------------------------------------------------- 요청의 "값 자리"

def req_slots(ex):
    """요청에서 값이 들어가는 자리를 모두 뽑는다. 자리 열쇠 -> 풀린 값."""
    cached = getattr(ex, '_slots', None)
    if cached is not None:
        return cached
    slots = OrderedDict()
    cs = url_charset_of(ex) or 'utf-8'
    for i, seg in enumerate(ex.path.split('/')[1:]):
        slots[('path', i)] = urllib.parse.unquote(seg, encoding=cs, errors='replace')
    for name, n, val in split_pairs(ex.query, cs):
        slots[('query', name, n)] = val
    kind = ex.body_kind()
    if kind == 'form':
        for name, n, val in split_pairs(ex.req_text().strip(), cs):
            slots[('form', name, n)] = val
    elif kind == 'json':
        for p, v in json_leaves(ex.req_json()):
            slots[('json', p)] = to_scalar_str(v)
    ex._slots = slots
    return slots


def slot_label(key):
    if key[0] == 'path':
        return '경로 %d번째 칸' % (key[1] + 1)
    if key[0] == 'query':
        return '쿼리 %s' % key[1]
    if key[0] == 'form':
        return '본문 %s' % key[1]
    if key[0] == 'json':
        return '본문(JSON) %s' % key[1]
    return str(key)


def slot_name(key):
    if key[0] == 'path':
        return ''
    if key[0] == 'json':
        return key[1].split('.')[-1]
    return key[1]


def slot_code(key):
    """자리 열쇠를 화면과 주고받는 글자로."""
    return '|'.join(str(x) for x in key)


def slot_from_code(code, slots):
    for k in slots:
        if slot_code(k) == code:
            return k
    return None


def enc_parts(parts, mode, charset=''):
    """[('const', 글자) | ('var', 변수이름)] 를 그 자리에 맞게 인코딩한 틀 조각으로.
    charset='cp949'면 주소 인코딩(%XX)을 EUC-KR 계열로 한다(옛 웹메일)."""
    out = []
    for kind, val in parts:
        if kind == 'const':
            if mode == 'url':
                out.append(urllib.parse.quote(val, safe='', encoding=charset or 'utf-8', errors='replace'))
            elif mode == 'json':
                out.append(json.dumps(val, ensure_ascii=False)[1:-1])
            else:
                out.append(val)
        elif mode == 'url' and charset == 'cp949':
            out.append('{{%s|urlk}}' % val)
        elif mode in ('url', 'json'):
            out.append('{{%s|%s}}' % (val, mode))
        else:
            out.append('{{%s}}' % val)
    return ''.join(out)


def rebuild_pairs(qs, loc, repl, charset=''):
    cnt = {}
    out = []
    for part in (qs or '').split('&'):
        if not part:
            continue
        name, _, _val = part.partition('=')
        name_d = urllib.parse.unquote_plus(name, encoding=charset or 'utf-8', errors='replace')
        n = cnt.get(name_d, 0)
        cnt[name_d] = n + 1
        k = (loc, name_d, n)
        out.append(name + '=' + enc_parts(repl[k], 'url', charset) if k in repl else part)
    return '&'.join(out)


def rebuild_json(obj, repl):
    marks = OrderedDict()

    def walk(o, prefix):
        if isinstance(o, dict):
            return OrderedDict((k, walk(v, jpath_join(prefix, k))) for k, v in o.items())
        if isinstance(o, list):
            return [walk(v, jpath_join(prefix, i)) for i, v in enumerate(o)]
        k = ('json', prefix)
        if k in repl:
            tag = '@@EVSLOT%d@@' % len(marks)
            marks[tag] = (repl[k], isinstance(o, str))
            return tag
        return o

    s = json.dumps(walk(obj, ''), ensure_ascii=False)
    for tag, (parts, is_str) in marks.items():
        if is_str:
            s = s.replace('"%s"' % tag, '"%s"' % enc_parts(parts, 'json'))
        elif len(parts) == 1 and parts[0][0] == 'var':
            s = s.replace('"%s"' % tag, '{{%s|jsonv}}' % parts[0][1])
        else:
            s = s.replace('"%s"' % tag, enc_parts(parts, 'raw'))
    return s


SKIP_HEADERS = set(['host', 'content-length', 'connection', 'cookie', 'accept-encoding',
                    'proxy-connection', 'if-modified-since', 'if-none-match', 'te',
                    'transfer-encoding', 'keep-alive', 'upgrade', 'if-range', 'range'])
SESSION_HEADER_RE = re.compile(r'(^authorization$|csrf|xsrf|token|ticket)', re.I)
MASKED = '(세션)'      # 프로젝트 파일에 남길 때 세션 헤더 값 대신 적는 글자(값이 아님)


def template_headers(ex, cookies):
    """캡처한 요청 헤더를 틀로. 세션에 묶인 헤더는 자리표시자로 바꾼다."""
    out = OrderedDict()
    for k, v in ex.req_headers:
        lk = k.lower()
        if lk in SKIP_HEADERS or lk.startswith('proxy-'):
            continue
        if '{{' in (v or ''):
            out[k] = v          # 사용자가 헤더 줄에 직접 적은 참조({{n1:json:token}} 등). 실행할 때 채운다
        elif (v or '').strip() == MASKED:
            out[k] = '{{session.header.%s}}' % k    # 값 자리에 "(세션)"이라고 적으면 이름과 상관없이 세션에서 채운다
        elif SESSION_HEADER_RE.search(lk):
            ref = None
            for cn, cv in (cookies or {}).items():
                if cv and len(cv) >= 6 and (cv == v or urllib.parse.unquote(cv) == v):
                    ref = '{{session.cookie.%s%s}}' % (cn, '' if cv == v else '|unurl')
                    break
            out[k] = ref or '{{session.header.%s}}' % k
        else:
            out[k] = v
    return out


def build_template(ex, repl, cookies=None):
    """캡처한 요청 하나를, 일부 값 자리를 자리표시자로 바꾼 요청 틀로 만든다."""
    cs = url_charset_of(ex)
    segs = ex.path.split('/')
    for i in range(1, len(segs)):
        k = ('path', i - 1)
        if k in repl:
            segs[i] = enc_parts(repl[k], 'url', cs)
    url = '/'.join(segs)
    q = rebuild_pairs(ex.query, 'query', repl, cs)
    if q:
        url += '?' + q
    tpl = OrderedDict()
    tpl['method'] = ex.method
    tpl['url'] = url
    tpl['headers'] = template_headers(ex, cookies)
    kind = ex.body_kind()
    if kind == 'form':
        tpl['body'] = rebuild_pairs(ex.req_text().strip(), 'form', repl, cs)
    elif kind == 'json':
        tpl['body'] = rebuild_json(ex.req_json(), repl)
    elif ex.req_body:
        tpl['body'] = ex.req_text()
    bcs = charset_of(ex.req_headers)
    if 'body' in tpl and bcs and bcs.lower().replace('_', '-') not in ('utf-8', 'utf8'):
        try:
            ''.encode(bcs)
            tpl['body_charset'] = bcs       # EUC-KR 등으로 보내던 본문은 그 글자 집합 그대로 보낸다
        except LookupError:
            pass
    return tpl


def url_charset_of(ex):
    """쿼리·폼 본문의 %XX가 UTF-8이 아니라 EUC-KR(CP949)로 인코딩돼 있으면 'cp949', 아니면 ''."""
    cached = getattr(ex, '_url_cs', None)
    if cached is not None:
        return cached
    parts = [ex.path or '', ex.query or '']
    if ex.body_kind() == 'form':
        parts.append(ex.req_text())
    raw = b''.join(urllib.parse.unquote_to_bytes(p.replace('+', ' ')) for p in parts)
    cs = ''
    if re.search(b'[\\x80-\\xff]', raw):
        try:
            raw.decode('utf-8')
        except UnicodeDecodeError:
            try:
                raw.decode('cp949')
                cs = 'cp949'
            except UnicodeDecodeError:
                pass
    try:
        ex._url_cs = cs
    except AttributeError:
        pass
    return cs


def cookies_of(headers):
    out = OrderedDict()
    for part in hget(headers, 'cookie').split(';'):
        name, sep, val = part.strip().partition('=')
        if sep and name:
            out[name.strip()] = val.strip()
    return out
