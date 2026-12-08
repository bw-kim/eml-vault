
# ---------------------------------------------------------------- 프로젝트(노드를 선으로 이은 자동화)
#
# n8n처럼 노드를 선으로 잇는다. 이전 노드가 낸 항목마다 다음 노드가 한 번씩 돈다.
#   request  요청       붙여 넣은 요청 원문 + 값 파라미터마다 넣을 값
#                       (그대로 / 값 넣기(이전 노드 값·직접 쓴 값) / 값마다 반복 / 페이지 번호 / 오프셋 / 시각 / 세션 값)
#   split    항목 추출 이전 요청의 응답에서 배열(JSON)이나 되풀이 값(정규식)을 항목들로
#   dedupe   중복 제거     키로 이미 받은 항목을 거른다(보관함의 기록과 견줌)
#   save     저장       이전 요청의 응답을 보관함에 저장하는다(메일 원문이면 eml로, 아니면 파일로)
#
# 이전 노드의 값은 {{노드id:경로}}로 가리킨다.
#   {{n2:mailKey}}             항목 추출이 낸 항목의 필드
#   {{n1:json:data.token}}     요청 응답 JSON의 값 (요청 노드는 json: 를 빼도 됨)
#   {{n1:header:X-Token}}      응답 헤더      {{n1:cookie:JSESSIONID}}  응답이 심은 쿠키
#   {{n1:status}} {{n1:url}} {{n1:body}}       {{n1:slot:파라미터}} {{n1:label:파라미터}}  그 요청에 넣은 값·이름
#   {{flow}} {{date}} {{now_ms}} {{now_s}}     프로젝트 이름, 오늘 날짜, 지금 시각
#   {{date-7d}} {{date:%Y%m%d}} {{date+1d:%Y.%m.%d}}   날짜 더하고 빼기(d 일·w 주·h 시간)·형식(%Y %y %m %d %H %M %S)
#   참조 안에는 짝이 맞는 {}를 쓸 수 있다: {{n1:body|re:(\d{4})}}

FLOW_TYPES = OrderedDict([('request', 'HTTP 요청'), ('split', '항목 추출'), ('dedupe', '중복 제거'), ('if', '조건 분기'),
                          ('save', '저장'), ('note', '메모')])
# 2026-12-08 이름 통일 전의 기본 이름. 노드 이름이 이것과 똑같으면(기본 이름 그대로 쓰던 것) 읽을 때 새 이름으로 옮긴다.
# 사용자가 고친 이름은 그대로 둔다
OLD_TYPE_NAMES = {'split': '목록 분할', 'dedupe': '신규 필터', 'save': '보관함 저장'}


def migrate_node_names(f):
    for n in (f.get('nodes') if isinstance(f, dict) else None) or []:
        if isinstance(n, dict) and n.get('name') and OLD_TYPE_NAMES.get(n.get('type')) == n.get('name'):
            n['name'] = FLOW_TYPES[n['type']]
    return f
IF_OPS = OrderedDict([('eq', '같음'), ('ne', '다름'), ('contains', '포함'), ('not_contains', '포함 안 함'),
                      ('regex', '정규식 일치'), ('empty', '비어 있음'), ('not_empty', '값 있음'),
                      ('gt', '보다 큼(숫자)'), ('lt', '보다 작음(숫자)')])
IF_PORTS = ('true', 'false')
SCHED_UNITS = OrderedDict([('min', 60), ('hour', 3600), ('day', 86400)])
SLOT_SRCS = ('keep', 'expr', 'list', 'page', 'offset', 'cursor', 'now_ms', 'now_s', 'session')
PAGE_SRCS = ('page', 'offset', 'cursor')
WAIT_MAX = 600      # 요청 전 대기 최대(초)


class _RefMatch(object):
    __slots__ = ('string', '_a', '_b', '_inner')

    def __init__(self, string, a, b, inner):
        self.string, self._a, self._b, self._inner = string, a, b, inner

    def group(self, i=0):
        return self.string[self._a:self._b] if i == 0 else self._inner

    def start(self):
        return self._a

    def end(self):
        return self._b


class _RefScanner(object):
    """{{…}} 참조 찾기(re 패턴과 같은 sub·search·finditer). 예전 패턴과 달리 안쪽에 짝이 맞는 중괄호를 둘 수 있다
    (정규식의 d{4} 같은 반복 횟수). 역슬래시로 막은 괄호는 짝을 세지 않는다. 단 맨 끝 }} 바로 앞의 역슬래시는 그냥 글자로 본다
    (replace:/:역슬래시 같은 것). {가 셋 이상 이어지면 마지막 둘부터 참조로 본다(JSON 본문 {"a":{{n1:x}}} 등)."""

    def finditer(self, s):
        s = s or ''
        n, i = len(s), 0
        while True:
            a = s.find('{{', i)
            if a < 0:
                return
            while a + 2 < n and s[a + 2] == '{':
                a += 1
            j, depth, end = a + 2, 0, -1
            while j < n:
                c = s[j]
                if c == '\\':
                    if not depth and s.startswith('}}', j + 1) and not s.startswith('}}}', j + 1):
                        j += 1
                    else:
                        j += 2
                    continue
                if c == '{':
                    depth += 1
                elif c == '}':
                    if depth:
                        depth -= 1
                    elif s.startswith('}}', j):
                        end = j
                        break
                    else:
                        break
                j += 1
            if end < 0:
                i = a + 2
                continue
            inner = s[a + 2:end].strip()
            if inner:
                yield _RefMatch(s, a, end + 2, inner)
            i = end + 2

    def search(self, s):
        for m in self.finditer(s):
            return m
        return None

    def sub(self, fn, s):
        s = s or ''
        out, k = [], 0
        for m in self.finditer(s):
            out.append(s[k:m.start()])
            out.append(fn(m) if callable(fn) else fn)
            k = m.end()
        out.append(s[k:])
        return ''.join(out)


_FREF_RE = _RefScanner()
_DATE_REF_RE = re.compile(r'^date\s*(?:([+-])\s*(\d{1,4})\s*([dwh]))?\s*(?::(.*))?$', re.S)
_DATE_UNIT = {'d': 86400, 'w': 604800, 'h': 3600}


def fmt_time(t, fmt):
    """%Y %y %m %d %H %M %S %% 만 바꾸는 strftime(윈도우 지역 설정·한글 형식 글자와 상관없이)."""
    codes = {'Y': '%04d' % t.year, 'y': '%02d' % (t.year % 100), 'm': '%02d' % t.month, 'd': '%02d' % t.day,
             'H': '%02d' % t.hour, 'M': '%02d' % t.minute, 'S': '%02d' % t.second, '%': '%'}
    return re.sub(r'%(.)', lambda m: codes.get(m.group(1), m.group(0)), fmt, flags=re.S)


def date_value(ref, now=None):
    """{{date}} {{date-7d}} {{date:%Y%m%d}} {{date+1w:%Y.%m.%d}} → 글자. 날짜 식이 아니면 None."""
    m = _DATE_REF_RE.match((ref or '').strip())
    if not m:
        return None
    t = now or datetime.datetime.now()
    if m.group(1):
        sec = int(m.group(2)) * _DATE_UNIT[m.group(3)]
        t = t + datetime.timedelta(seconds=sec if m.group(1) == '+' else -sec)
    fmt = m.group(4)
    return fmt_time(t, fmt if fmt and fmt.strip() else '%Y-%m-%d')


def node_wait(node):
    """HTTP 요청 노드의 '이 요청 전 대기(초)'. 0이면 기다리지 않음."""
    try:
        return min(WAIT_MAX, max(0.0, float(node.get('wait') or 0)))
    except (TypeError, ValueError):
        raise EVError('[%s] "이 요청 전 대기"는 초 단위 숫자여야 합니다.' % node_label(node))
_RESP_KINDS = ('json', 'header', 'cookie', 'slot', 'label', 'field')
_RESP_WHOLE = ('status', 'url', 'body', 'ctype', 'size')
_FLOW_ID_RE = re.compile(r'^f[0-9a-f]{6,16}$')
_NODE_ID_RE = re.compile(r'^n\d{1,4}$')
FLOW_HTTP_DEFAULT = OrderedDict([('delay', 0.3), ('timeout', 60), ('retries', 2), ('verify_tls', True),
                                 ('tls_legacy', False), ('proxy', '')])
LOGIN_MARKERS = ['(?i)type\\s*=\\s*["\']?password']


def login_markers_of(flow):
    """응답 본문이 로그인 화면인지 볼 정규식들. 프로젝트에 적은 것이 없으면 기본값, 빈 목록이면 본문 검사를 하지 않는다."""
    m = flow.get('login_markers')
    if m is None:
        return list(LOGIN_MARKERS)
    return [str(x) for x in m if str(x).strip()]
SAMPLE_ROWS = 300     # 테스트 결과에 담는 항목 행 수(왼쪽 표에서 행을 골라 테스트하려고 넉넉히)
TEST_BODY_MAX = 50 * 1024 * 1024     # 테스트 응답을 내려받을 수 있게 들고 있는 크기 상한
SAMPLE_TEXT = 60000     # 테스트 결과로 화면에 보내는 응답 글자 수


def prune_json_text(obj, limit=SAMPLE_TEXT):
    """큰 JSON을 화면에 보낼 수 있게, 배열은 앞 몇 개만·긴 글자는 앞부분만 남긴 '올바른' JSON 글자로.
    (잘라 낸 원문은 JSON으로 읽히지 않아 트리·배열 후보가 사라지므로) 돌려주는 것: (글자, 배열마다 남긴 개수)."""
    for keep, slen in ((50, 4000), (20, 1000), (8, 300), (3, 120), (1, 60)):
        def cut(o):
            if isinstance(o, dict):
                return OrderedDict((k, cut(v)) for k, v in o.items())
            if isinstance(o, list):
                return [cut(v) for v in o[:keep]]
            if isinstance(o, str) and len(o) > slen:
                return o[:slen] + '…'
            return o
        t = json.dumps(cut(obj), ensure_ascii=False)
        if len(t) <= limit:
            return t, keep
    return '', 0
SPLIT_MAX = 5000


class FlowStop(Exception):
    """이번에 받을 최대 개수에 닿아 프로젝트를 여기서 끝낼 때."""


class FlowItemError(EVError):
    """항목 하나만 실패(다음 항목은 계속). transient면 연결 끊김·서버 오류처럼 잠깐의 문제라
    실패 횟수(5번이면 제외)에 세지 않는다."""

    def __init__(self, msg, transient=False, forbidden=False, status=0):
        EVError.__init__(self, msg)
        self.transient = transient
        self.forbidden = forbidden      # 403: 세션 만료로 끝나지 않은 실행에서만 실패 횟수에 센다
        self.status = status


TRANSIENT_STOP = 5      # 연결·서버 오류가 연달아 이만큼 나면 실행을 멈춘다(장애 중에 항목을 줄줄이 실패로 만들지 않게)
FORBIDDEN_STOP = 3      # 403이 연달아 이만큼 나면 세션이 만료된 것으로 본다(한 건만 403이면 그 항목만 실패)


def parse_ref(ref):
    """'n2:mailKey' → ('n2', '', 'mailKey'), 'n1:header:X' → ('n1', 'header', 'X'), 'n1:status' → ('n1', 'status', '')."""
    nid, sep, rest = ref.strip().partition(':')
    if not sep:
        return '', '', nid
    if rest in _RESP_WHOLE:
        return nid, rest, ''
    kind, sep2, path = rest.partition(':')
    if sep2 and kind in _RESP_KINDS:
        return nid, kind, path
    return nid, '', rest


# ---- 값 꺼내기·가공 필터: {{n1:body|re:name="_csrf" value="([^"]+)"}}, {{n2:link|unurl|re:id=(\d+)}}
FILTERS = OrderedDict([
    ('re', 're:정규식 — 맞은 곳에서 괄호 안 첫 묶음(괄호가 없으면 맞은 곳 전체)'),
    ('replace', 'replace:옛글자:새글자 — 바꾸기(새글자를 비우면 지우기)'),
    ('unurl', 'URL 인코딩(%XX) 풀기'), ('url', 'URL 인코딩'),
    ('unb64', 'base64 풀기'), ('b64', 'base64로'),
    ('unhtml', 'HTML 글자(&amp; 등) 풀기'), ('xml', 'XML·HTML 본문에 넣을 글자로(& < > 따옴표)'),
    ('json', 'json:경로 — 값이 JSON 글자일 때 그 안의 값'),
    ('trim', '앞뒤 공백 떼기'), ('lower', '소문자로'), ('upper', '대문자로'),
    ('default', 'default:값 — 값이 없거나 비었으면 대신 쓸 값'),
])
_FILTER_SPLIT_RE = re.compile(r'\|(?=\s*(?:%s)\s*(?::|\||$))' % '|'.join(FILTERS))
_SLOT_CODE_RE = re.compile(r'^\s*n\d+\s*:\s*(?:slot|label)\s*:\s*(?:path\|\d+|(?:query|form)\|[^|]*\|\d+|json\|[^|]*)')


def split_filters(ref):
    """'n1:body|re:(\\d+)|trim' -> ('n1:body', ['re:(\\d+)', 'trim']).
    편지함 같은 파라미터 코드(n1:slot:query|folder|0)의 |와, 정규식 안의 |(뒤에 필터 이름이 오지 않으면)는 나누지 않는다."""
    head = ''
    m = _SLOT_CODE_RE.match(ref)
    if m:
        head, ref = m.group(0), ref[m.end():]
    parts = _FILTER_SPLIT_RE.split(ref)
    return (head + parts[0]).strip(), [x.lstrip() for x in parts[1:]]


def apply_filters(v, flts):
    """필터를 차례로 건다. 값을 꺼내지 못하면 None(그 참조는 '값을 찾지 못함')."""
    for f in flts or []:
        name, _, arg = f.partition(':')
        name = name.strip()
        if name == 'default':
            if v is None or v == '':
                v = arg
            continue
        if v is None:
            return None
        if name == 're':
            try:
                m = re.search(arg, v)
            except re.error as e:
                raise FlowItemError('re 필터의 정규식이 잘못됐습니다(%s): %s' % (e, arg))
            if not m:
                return None
            v = next((g for g in m.groups() if g is not None), None) if m.groups() else m.group(0)
            if v is None:
                return None
        elif name == 'replace':
            old, _, new = arg.partition(':')
            if old:
                v = v.replace(old, new)
        elif name == 'unurl':
            v = urllib.parse.unquote(v)
        elif name == 'url':
            v = urllib.parse.quote(v, safe='')
        elif name == 'unb64':
            t = re.sub(r'\s+', '', v).replace('-', '+').replace('_', '/')
            try:
                v = decode_bytes(base64.b64decode(t + '=' * (-len(t) % 4)))
            except (ValueError, TypeError):
                return None
        elif name == 'b64':
            v = base64.b64encode(v.encode('utf-8')).decode('ascii')
        elif name == 'unhtml':
            v = html.unescape(v)
        elif name == 'xml':
            v = html.escape(v, quote=True)
        elif name == 'json':
            obj = loads_lenient(v)
            got = jget(obj, arg.strip()) if obj is not None else None
            if got is None:
                return None
            v = json.dumps(got, ensure_ascii=False) if isinstance(got, (dict, list)) else to_scalar_str(got)
        elif name == 'trim':
            v = v.strip()
        elif name == 'lower':
            v = v.lower()
        elif name == 'upper':
            v = v.upper()
    return v


# ---- 요청 원문의 첫 줄·본문에 직접 적은 {{…}}: 원문을 읽는 동안은 글자 표지로 바꿔 두었다가 되돌린다
_RAWTOK = 'zzevref%dzz'
_RAWTOK_RE = re.compile(r'zzevref(\d+)zz')
_REQLINE_RE = re.compile(r'^(\s*[A-Za-z]+[ \t]+)(.*?)([ \t]+HTTP/\d(?:\.\d)?)?[ \t]*$')


def split_raw_refs(raw):
    """(표지로 바꾼 원문, [참조 글자…], 첫 줄 주소가 통째로 참조로 시작하면 그 주소 글자). 헤더 줄의 참조는 그대로 둔다."""
    text = (raw or '').strip()
    if '{{' not in text or re.match(r'^curl(\.exe)?\s', text):
        return text, [], ''
    head, sep, body = text.replace('\r\n', '\n').partition('\n\n')
    lines = head.split('\n')
    refs = []

    def tok(m):
        refs.append(m.group(0))
        return _RAWTOK % (len(refs) - 1)
    url_expr = ''
    m = _REQLINE_RE.match(lines[0])
    if m and '{{' in m.group(2):
        target = m.group(2).strip()
        ver = m.group(3) or ' HTTP/1.1'
        if target.startswith('{{'):
            url_expr = target       # GET {{n1:json:downloadUrl}} HTTP/1.1 — 주소 전체를 이전 노드 값으로
            lines[0] = m.group(1) + '/' + ver
        else:
            lines[0] = m.group(1) + _FREF_RE.sub(tok, target) + ver
    if sep:
        body = _FREF_RE.sub(tok, body)
    return '\n'.join(lines) + (sep + body if sep else ''), refs, url_expr


def join_raw_refs(text, refs):
    if not refs or not text:
        return text
    return _RAWTOK_RE.sub(lambda m: refs[int(m.group(1))] if int(m.group(1)) < len(refs) else m.group(0), text)


def raw_with_refs(ex, refs, url_expr, mask=True):
    raw = join_raw_refs(raw_of(ex, mask=mask), refs)
    if url_expr:
        _first, sep, rest = raw.partition('\r\n')
        raw = '%s %s HTTP/1.1' % (ex.method, url_expr) + sep + rest
    return raw


def eml_in_json(data, path=''):
    """JSON 응답 안에 든 메일 원문(글자 그대로 또는 base64)을 꺼낸다. path를 비우면 찾아본다.
    (eml 바이트, 경로, 'base64'|'글자') 또는 None."""
    head = (data or b'')[:64].lstrip(b'\xef\xbb\xbf \t\r\n')
    if head[:1] not in (b'{', b'['):
        return None
    obj = loads_lenient(decode_bytes(data))
    if obj is None:
        return None
    path = (path or '').strip()
    cands = [(path, jget(obj, path))] if path else [(q, v) for q, v in json_leaves(obj) if isinstance(v, str) and len(v) >= 40]
    best = None
    for q, v in cands:
        if not isinstance(v, str):
            continue
        b = v.encode('utf-8')
        if looks_like_eml(b):
            got = (b, q, '글자')
        else:
            t = re.sub(r'\s+', '', v)
            if len(t) < 40 or not re.match(r'^[A-Za-z0-9+/=_-]+$', t):
                continue
            try:
                b = base64.b64decode((t + '=' * (-len(t) % 4)).replace('-', '+').replace('_', '/'))
            except (ValueError, TypeError):
                continue
            if not looks_like_eml(b):
                continue
            got = (b, q, 'base64')
        if best is None or len(got[0]) > len(best[0]):
            best = got
    return best


_TEXT_CT_RE = re.compile(r'(text/|json|xml|javascript|ecmascript|x-www-form-urlencoded)', re.I)


def body_kind(resp):
    """응답 본문의 종류: 'eml'(메일 원문) 'json' 'html' 'text' 'file'(그 밖의 파일·내려받기)."""
    data = resp.body or b''
    ct = (resp.ctype or '').lower()
    cd = (hget(resp.headers, 'content-disposition') or '').lower()
    if data and looks_like_eml(data):
        return 'eml'
    if 'attachment' in cd or 'filename' in cd or b'\x00' in data[:4000]:
        return 'file'
    if ct and not _TEXT_CT_RE.search(ct):
        return 'file'           # image/ application/pdf application/zip octet-stream …
    head = data[:200].lstrip(b'\xef\xbb\xbf \t\r\n')
    if 'json' in ct or head[:1] in (b'{', b'['):
        return 'json'
    if 'html' in ct or re.search(br'(?i)<html|<!doctype html|<body', data[:4000]):
        return 'html'
    return 'text'


def resp_file_name(resp):
    """응답을 파일로 받을 때의 이름: 서버가 준 이름(Content-Disposition), 없으면 주소 끝 이름, 그것도 없으면 ''."""
    n = cd_filename(resp.headers).strip()
    if not n:
        tail = urllib.parse.unquote(urllib.parse.urlsplit(resp.url or '').path.rstrip('/').rsplit('/', 1)[-1])
        n = tail if '.' in tail else ''
    return n.replace('\\', '_').replace('/', '_').strip()


class FResp(object):
    """요청 노드가 낸 값: 응답과, 이번에 파라미터마다 넣은 값."""

    def __init__(self, method, resp, used, labels, page):
        self.method = method
        self.resp = resp
        self.used = used
        self.labels = labels
        self.page = page
        self._json = False

    def text(self):
        return self.resp.text()

    def json(self):
        if self._json is False:
            self._json = None
            head = self.resp.body[:64].lstrip(b'\xef\xbb\xbf \t\r\n')
            ct = self.resp.ctype or ''
            # 헤더는 따로 두고 본문만 JSON으로 읽는다. Content-Type이 json이 아니어도(text/plain, javascript)
            # 본문 앞쪽에 { [ 가 있으면 읽어 본다: )]}', while(1); 같은 앞머리나 callback(...) 감싸기도 벗긴다.
            if 'json' in ct or head[:1] in (b'{', b'[') or (
                    'html' not in ct and re.search(br'[\[{]', head) is not None):
                self._json = loads_lenient(self.text())
        return self._json

    def get(self, kind, path):
        r = self.resp
        if kind == 'status':
            return str(r.status)
        if kind == 'url':
            return r.url
        if kind == 'body':
            return self.text()
        if kind == 'ctype':
            return r.ctype
        if kind == 'size':
            return str(len(r.body))
        if kind == 'header':
            return hget(r.headers, path, None)
        if kind == 'cookie':
            for k, v in r.headers:
                if k.lower() == 'set-cookie':
                    n, sep, val = v.split(';', 1)[0].partition('=')
                    if sep and n.strip() == path:
                        return val.strip()
            return None
        if kind == 'slot':
            return self.used.get(path)
        if kind == 'label':
            return self.labels.get(path)
        obj = self.json()
        if obj is None:
            return None
        v = jget(obj, path)
        if v is None:
            return None
        if isinstance(v, (dict, list)):
            return json.dumps(v, ensure_ascii=False)
        return to_scalar_str(v)

    def exch(self):
        return Exch(0, self.method, self.resp.url, [], b'', self.resp.status, self.resp.headers, self.resp.body)


class FItem(object):
    """노드 사이를 흐르는 항목: 이전 노드들이 낸 값(노드 id → 값)과, 중복 제거 노드가 걸어 둔 표."""
    __slots__ = ('vals', 'track', 'key', 'port')

    def __init__(self, vals=None, track=None, key=None):
        self.vals = vals or OrderedDict()
        self.track = track or []
        self.key = key
        self.port = None        # 조건 분기 노드가 내보낸 페이지('true'/'false')

    def derive(self, nid, out, key=None, tracker=None):
        v = OrderedDict(self.vals)
        v[nid] = out
        return FItem(v, self.track + [tracker] if tracker is not None else self.track,
                     key if key is not None else self.key)


def if_test(op, left, right):
    """조건 분기 판단. 판단할 수 없으면(숫자가 아님, 정규식 오류) None."""
    if op == 'eq':
        return left.strip() == right.strip()
    if op == 'ne':
        return left.strip() != right.strip()
    if op == 'contains':
        return right in left
    if op == 'not_contains':
        return right not in left
    if op == 'empty':
        return not left.strip()
    if op == 'not_empty':
        return bool(left.strip())
    if op == 'regex':
        try:
            return re.search(right, left) is not None
        except re.error:
            return None
    try:
        a, b = float(left.strip().replace(',', '')), float(right.strip().replace(',', ''))
    except ValueError:
        return None
    return a > b if op == 'gt' else a < b


def node_label(node):
    return '%s %s' % (node.get('id', ''), node.get('name') or FLOW_TYPES.get(node.get('type'), ''))


COMPARE_MAX = 20000         # 대조표에 남길 항목 수(중복 제거 노드마다)
VERSION_MAX = 30            # 프로젝트마다 남길 이전 버전 수
VERSION_GAP = 600           # 이전 버전을 남기는 간격(초). 자동 저장마다 남기면 금방 밀려나므로


class FlowConflict(EVError):
    """화면이 연 뒤에 다른 창·다른 곳에서 프로젝트를 저장했다."""

    def __init__(self, current):
        EVError.__init__(self, '다른 창(또는 다른 곳)에서 이 프로젝트를 먼저 저장했습니다. 덮어쓰지 않고 멈췄습니다.')
        self.current = current
_NODE_REF_RE = re.compile(r'\{\{\s*(n\d+)\s*:')

# ---- 목록 순서(최신순/오래된 순) 알아보기

_WHEN_KEY_RE = re.compile(r'(date|time|dt$|_dt|dttm|day|recv|sent|send|creat|receiv|arriv|wdate|regd|일시|날짜|일자|시각)', re.I)
_WHEN_SKIP_RE = re.compile(r'(read|open|expir|modif|updat|size|count|cnt|flag)', re.I)
_ID_KEY_RE = re.compile(r'(id|no|seq|sn|key|num|idx|uid)$', re.I)


def parse_when(v, today=None):
    """목록에 적힌 날짜·시각을 견줄 수 있는 (년, 월, 일, 시, 분, 초)로. 모르면 None.
    2026-11-20 02:47 · 2026.11.20 · 2026년 11월 20일 오후 2:47 · 20261120024700 · 1763600000000(ms) ·
    Thu, 20 Nov 2026 02:47:00 +0900 · 11/20/2026 · 오늘 것만 시각(14:32)으로 적는 목록 · 올해 것은 11-19."""
    s = (to_scalar_str(v) if v is not None else '').strip()
    if not s:
        return None
    today = today or datetime.datetime.now()
    if re.match(r'^\d{13}$', s) or re.match(r'^\d{10}$', s):
        t = int(s) / (1000.0 if len(s) == 13 else 1.0)
        if not 946684800 <= t <= 4102444800:     # 2000~2100년 밖이면 날짜가 아닌 번호
            return None
        return tuple(time.localtime(t)[:6])

    def hm(ampm, h, mi, se):
        h = int(h or 0)
        if ampm and ampm.lower() in ('오후', 'pm') and h < 12:
            h += 12
        elif ampm and ampm.lower() in ('오전', 'am') and h == 12:
            h = 0
        return h, int(mi or 0), int(se or 0)
    tm = r'(?:[ T,]*(오전|오후|AM|PM|am|pm)?\s*(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\s*(오전|오후|AM|PM|am|pm))?)?'
    m = re.match(r'^(\d{4})\s*[-./년]\s*(\d{1,2})\s*[-./월]\s*(\d{1,2})\s*일?' + tm, s)
    if m:
        h, mi, se = hm(m.group(4) or m.group(8), m.group(5), m.group(6), m.group(7))
        return (int(m.group(1)), int(m.group(2)), int(m.group(3)), h, mi, se)
    m = re.match(r'^(\d{4})(\d{2})(\d{2})(\d{2})?(\d{2})?(\d{2})?$', s)
    if m and 1 <= int(m.group(2)) <= 12:
        return tuple(int(x or 0) for x in m.groups())
    m = re.match(r'^(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})' + tm, s)
    if m:
        h, mi, se = hm(m.group(4) or m.group(8), m.group(5), m.group(6), m.group(7))
        return (int(m.group(3)), int(m.group(1)), int(m.group(2)), h, mi, se)
    m = re.match(r'^(\d{1,2})\s*[-./월]\s*(\d{1,2})\s*일?' + tm + '$', s)
    if m:       # 올해 것은 해를 빼고 적는 목록(11-19, 11.19 14:20)
        y = today.year if (int(m.group(1)), int(m.group(2))) <= (today.month, today.day) else today.year - 1
        h, mi, se = hm(m.group(3) or m.group(7), m.group(4), m.group(5), m.group(6))
        return (y, int(m.group(1)), int(m.group(2)), h, mi, se)
    m = re.match(r'^(오전|오후|AM|PM|am|pm)?\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(오전|오후|AM|PM|am|pm)?$', s)
    if m:       # 오늘 메일은 시각만 적는 목록
        h, mi, se = hm(m.group(1) or m.group(5), m.group(2), m.group(3), m.group(4))
        return (today.year, today.month, today.day, h, mi, se)
    try:
        t = email.utils.parsedate_tz(s)
    except (TypeError, ValueError, IndexError):
        t = None
    if t and t[0] > 1900:
        return tuple(time.localtime(email.utils.mktime_tz(t))[:6])
    return None


def _direction(vals):
    up = sum(1 for a, b in zip(vals, vals[1:]) if b > a)
    down = sum(1 for a, b in zip(vals, vals[1:]) if b < a)
    if up + down < 2:
        return ''
    if down >= 0.9 * (up + down):       # 맨 위에 고정한 메일 한두 통은 봐준다
        return 'newest'
    if up >= 0.9 * (up + down):
        return 'oldest'
    return 'mixed'


_PAGESIZE_RE = re.compile(r'^(page_?size|per_?page|page_?unit|page_?count|limit|rows|row_?count|list_?size|list_?count|list_?cnt|'
                          r'size|cnt|count|max_?results?|display_?count|num_?rows)$', re.I)
EDIT_QUIET = 60     # 예약 실행: 프로젝트를 저장한 지 이 초가 안 됐으면(고치는 중) 미룸
IF_MISS_STOP = 3    # 조건 분기: 처음 이만큼의 항목 모두에서 값을 못 찾은 참조가 있으면 실행을 멈춤


def list_order(rows):
    """목록 한 페이지의 항목들(필드 사전)이 최신 메일부터인지 오래된 메일부터인지.
    날짜처럼 생긴 필드를 먼저 보고, 없으면 번호 필드(mailId 등)가 늘어나는지 줄어드는지 본다.
    돌려주는 것: {'order': 'newest'|'oldest'|'mixed'|'', 'field': 필드, 'by': 'date'|'number'|''}"""
    rows = [r for r in rows if isinstance(r, dict)]
    out = OrderedDict([('order', ''), ('field', ''), ('by', '')])
    if len(rows) < 3:
        return out
    fields = []
    for r in rows:
        for k in r:
            if k != '_index' and k not in fields:
                fields.append(k)
    today = datetime.datetime.now()
    mixed = None
    for f in fields:
        last = f.split('.')[-1]
        if not _WHEN_KEY_RE.search(last) or _WHEN_SKIP_RE.search(last):
            continue
        vals = [parse_when(r.get(f), today) for r in rows]
        ok = [v for v in vals if v is not None]
        if len(ok) < max(3, len(rows) * 0.8):
            continue
        d = _direction(ok)
        if d in ('newest', 'oldest'):
            return OrderedDict([('order', d), ('field', f), ('by', 'date')])
        if d == 'mixed' and mixed is None:
            mixed = f
    for f in fields:
        if not _ID_KEY_RE.search(f.split('.')[-1]):
            continue
        vals = [r.get(f) for r in rows]
        if not all(re.match(r'^\d{1,18}$', str(v or '')) for v in vals):
            continue
        nums = [int(v) for v in vals]
        if len(set(nums)) < len(nums) * 0.9:
            continue
        d = _direction(nums)
        if d in ('newest', 'oldest'):
            return OrderedDict([('order', d), ('field', f), ('by', 'number')])
    if mixed:
        return OrderedDict([('order', 'mixed'), ('field', mixed), ('by', 'date')])
    return out


def order_text(o):
    if not o or not o.get('order'):
        return '목록 순서를 알아보지 못함(날짜·번호 필드 없음)'
    by = '%s %s' % (o['field'], '날짜' if o['by'] == 'date' else '번호')
    return {'newest': '최신 메일부터(%s 기준)', 'oldest': '오래된 메일부터(%s 기준)',
            'mixed': '순서가 섞여 있음(%s 기준)'}[o['order']] % by


def int_of_total(v):
    s = re.sub(r'[,\s]', '', to_scalar_str(v) if v is not None else '')
    return int(s) if re.match(r'^\d{1,12}$', s) else None


_TOTAL_STRONG_RE = re.compile(r'(total|tot_?cnt|totcnt|allcount|all_count|recordstotal)', re.I)
_TOTAL_WEAK_RE = re.compile(r'(count|cnt|num)$', re.I)
_TOTAL_SKIP_RE = re.compile(r'(unread|unseen|new|page|size|limit|offset|start|per|max|read|flag|attach|byte)', re.I)


def total_candidates(obj):
    """목록 응답 JSON에서 '전체 메일 수'처럼 생긴 값들(배열 안은 빼고). [{'path', 'value', 'strong'}]"""
    out = []
    for p, v in json_leaves(obj):
        if re.search(r'(^|\.)\d+(\.|$)', p):
            continue            # 목록 항목 안의 값
        last = p.split('.')[-1]
        if _TOTAL_SKIP_RE.search(last):
            continue
        t = int_of_total(v) if not isinstance(v, bool) else None
        if t is None:
            continue
        strong = bool(_TOTAL_STRONG_RE.search(last))
        if strong or _TOTAL_WEAK_RE.search(last):
            out.append(OrderedDict([('path', p), ('value', t), ('strong', strong)]))
    out.sort(key=lambda x: (not x['strong'], len(x['path'])))
    return out[:6]


def flow_node_refs(node):
    """노드 설정 어디엔가 적힌 {{nX:…}} 참조가 가리키는 노드 id들(항목 추출의 '대상 응답'·저장의 '대상 응답'도 포함)."""
    out = _NODE_REF_RE.findall(json.dumps(node, ensure_ascii=False))
    if node.get('type') in ('split', 'save') and node.get('source'):
        out.append(str(node['source']))
    return out


def write_unique(path, data):
    """path에 쓴다. 같은 이름이 있으면: 내용이 같으면 그대로 두고(None), 다르면 '이름 (2).확장자'처럼 새 이름으로."""
    d = os.path.dirname(path)
    if d and not os.path.isdir(d):
        os.makedirs(d)
    base, ext = os.path.splitext(path)
    p, i = path, 1
    while os.path.exists(p):
        try:
            with open(p, 'rb') as fp:
                if fp.read() == data:
                    return None
        except (IOError, OSError):
            pass
        i += 1
        p = '%s (%d)%s' % (base, i, ext)
    with open(p + '.part', 'wb') as fp:
        fp.write(data)
    os.replace(p + '.part', p)
    return p


class FlowRun(object):
    """프로젝트 한 번 돌리기. test=True면 시험(요청·저장 노드는 첫 항목만, 보관함에 저장하지 않음)."""

    def __init__(self, app, flow, mode='quick', test=False, upto=None, max_new=0, log=None, stop=None, pick=None):
        self.app = app
        self.store = app.store
        self.flow = flow
        self.nodes = OrderedDict((n['id'], n) for n in flow.get('nodes') or [] if n.get('type') != 'note')
        self.parent = {}
        self.kids = dict((k, []) for k in self.nodes)
        self.port = {}          # (앞, 뒤) → 조건 분기의 어느 페이지 출력에 이었는지
        for e in flow.get('edges') or []:
            a, b = e[0], e[1]
            if a in self.nodes and b in self.nodes and b not in self.parent and a != b:
                self.parent[b] = a
                self.kids[a].append(b)
                if self.nodes[a].get('type') == 'if':
                    self.port[(a, b)] = e[2] if len(e) > 2 and e[2] in IF_PORTS else 'true'
        for k in self.kids:     # 캔버스에서 위에 있는 노드부터
            self.kids[k].sort(key=lambda n: (int(self.nodes[n].get('y') or 0), int(self.nodes[n].get('x') or 0)))
        self._check_cycles()
        self.mode = mode if mode in ('quick', 'full', 'count') else 'quick'
        self.test = test
        self.upto = upto if upto in self.nodes else None
        self.need = None
        if self.upto:
            self.need = set([self.upto])
            cur = self.parent.get(self.upto)
            while cur:
                self.need.add(cur)
                cur = self.parent.get(cur)
        self.max_new = int(max_new or 0)
        self._log = log or (lambda m, level='info': None)
        self.stop = stop
        self.stats = OrderedDict([('requests', 0), ('items', 0), ('new', 0), ('known', 0), ('saved', 0),
                                  ('dup', 0), ('failed', 0), ('skipped', 0), ('filtered', 0), ('bytes', 0)])
        self.cnt = {'items': 0, 'new': 0, 'known': 0, 'dup': 0}
        self.warnings = []      # 실행은 끝났지만 사용자가 알아야 할 것
        self.incomplete = []    # 이번 실행에서 목록을 다 보지 못한 까닭(다음 '신규만 수집'은 전체 확인 후 수집으로)
        self._ntrans = {}       # 노드마다 연달아 난 일시 오류 수
        self._n403 = {}         # 노드마다 연달아 난 403 수
        self._probe = None      # 세션이 살아 있는지 다시 볼 때 보낼, 마지막으로 성공한 목록 요청
        self.limited = False    # '최대 N개'에 닿아 멈춤
        self.item_failed = 0    # 중복 제거를 지난 항목 중 실패한 수(다음 실행에서 다시 보려면 전체 확인 후 수집)
        self.forbidden_keys = []
        self.compare = OrderedDict()    # 중복 제거 노드마다 웹메일 목록을 수집 이력과 대조한 결과(화면의 대조표)
        self.totals = OrderedDict()     # (항목 추출 노드, 편지함 이름…) -> 목록 응답이 알려 준 전체 개수와 목록에서 본 항목 수
        self.orders = OrderedDict()     # (요청 노드, 편지함 이름…) -> 목록 순서(최신순/오래된 순)
        self._last_save = None          # (sha256, 키): 다른 키인데 같은 메일이 오는지 보려고
        self._same_run, self._same_keys = 0, []
        self._tvars = {}                # 테스트: 요청 노드마다 첫 항목으로 만든 요청(항목이 달라도 같은 요청인지 보려고)
        self.ncount =OrderedDict((k, {'in': 0, 'out': 0, 'fail': 0}) for k in self.nodes)
        self.samples = OrderedDict()
        self.bodies = {}                # 테스트: 요청 노드 id -> (응답 본문, 파일 이름, 형식) — 화면에서 내려받기
        # 테스트: 항목 추출 노드의 몇 번째 항목(0부터)만 다음 노드로 보낼지 (노드 id, 번호)
        self.pick = (str(pick.get('node') or ''), int(pick.get('index') or 0)) if test and isinstance(pick, dict) else None
        self._pickn = -1
        self.prefix = flow.get('key_prefix') if flow.get('key_prefix') is not None else flow.get('id', '') + '|'
        self.http = OrderedDict(FLOW_HTTP_DEFAULT)
        self.http.update(flow.get('http') or {})
        if test:
            self.http['delay'] = 0
            self.http['retries'] = 0
        self._prep = {}
        self._clients = {}
        self._once = set()
        self._seen = set()
        self._desc = {}
        self._fallback = OrderedDict()   # 테스트: 중복 제거 노드마다 이미 받은 첫 항목
        self._ws_tried = set()          # 세션이 만료돼 웹소켓에서 쿠키를 다시 받아 본 서버(실행마다 한 번)
        self._pagemax = {}              # 요청 노드마다 한 페이지에서 나온 가장 많은 항목 수(편지함을 넘어)
        self._ifref = OrderedDict()     # 조건 분기마다: 판단한 항목 수, 값을 찾은 참조, 못 찾은 참조
        self._seen_sig = {}             # 중복 제거 키 → 처음 본 항목의 (제목, 날짜)
        self._dupdiff = OrderedDict()   # 중복 제거마다: 키가 같은데 제목·날짜가 다른 항목

    # ---- 그래프

    def _check_cycles(self):
        for nid in self.nodes:
            cur, steps = self.parent.get(nid), 0
            while cur:
                if cur == nid or steps > len(self.nodes):
                    raise EVError('연결이 순환합니다(%s). 같은 노드로 되돌아오는 연결을 끊어 주세요.' % node_label(self.nodes[nid]))
                cur = self.parent.get(cur)
                steps += 1

    def _check_refs(self):
        """노드가 가리키는 {{nX:…}}가 지운 노드이거나 앞쪽에 연결되지 않은 노드면 돌리기 전에 멈춘다.
        (그대로 돌리면 항목마다 실패하거나, 조건 분기는 빈 값으로 판단해 조용히 한쪽으로만 보낸다)"""
        bad = []
        for nid, node in self.nodes.items():
            if self.need is not None and nid not in self.need:
                continue
            anc, cur = set(), self.parent.get(nid)
            while cur and cur not in anc:
                anc.add(cur)
                cur = self.parent.get(cur)
            src = node.get('source') if node.get('type') in ('split', 'save') else None
            what = ('대상 응답' if node.get('type') == 'split' else '대상 응답') if src else ''
            unv = node.get('unverified') or []      # 다른 프로젝트에서 붙여 와 이 프로젝트의 같은 번호 노드를 가리키게 된 참조
            for ref in sorted(set(flow_node_refs(node))):
                tail = (' · ' + what) if ref == src else ''
                if ref not in self.nodes:
                    bad.append('%s → %s(지운 노드%s)' % (node_label(node), ref, tail))
                elif ref not in anc:
                    bad.append('%s → %s(이 노드 앞쪽에 연결돼 있지 않음%s)' % (node_label(node), node_label(self.nodes[ref]), tail))
                elif ref in unv:
                    bad.append('%s → %s(다른 프로젝트에서 붙인 참조 — 편집 창에서 맞는지 확인)' % (node_label(node), node_label(self.nodes[ref])))
        if bad:
            raise EVError('연결이 끊긴 참조가 있어 실행하지 않습니다: %s%s. 그 노드 설정의 참조를 고치거나 선을 다시 이어 주세요.'
                          % (', '.join(bad[:4]), (' 외 %d곳' % (len(bad) - 4)) if len(bad) > 4 else ''))

    def _check_off(self):
        """꺼 둔 노드는 항목을 그대로 넘기므로 값을 내지 않는다. 켜진 노드가 그 값을 쓰면 돌리기 전에 멈춘다."""
        off = [nid for nid, n in self.nodes.items() if n.get('off') and (self.need is None or nid in self.need)]
        if not off:
            return
        bad = []
        for nid, node in self.nodes.items():
            if node.get('off') or (self.need is not None and nid not in self.need):
                continue
            for ref in sorted(set(flow_node_refs(node))):
                if ref in off:
                    bad.append('%s → %s' % (node_label(node), node_label(self.nodes[ref])))
            if node.get('type') in ('split', 'save') and not node.get('source'):
                cur = self.parent.get(nid)
                while cur and self.nodes[cur].get('type') != 'request':
                    cur = self.parent.get(cur)
                if cur in off:
                    bad.append('%s → %s(%s 응답)' % (node_label(node), node_label(self.nodes[cur]),
                                                     '나눌' if node.get('type') == 'split' else '저장할'))
        if bad:
            raise EVError('꺼 둔 노드의 값을 쓰는 노드가 있어 실행하지 않습니다: %s%s. 꺼 둔 노드를 켜거나, 그 값을 쓰는 노드도 꺼 주세요.'
                          % (', '.join(bad[:4]), (' 외 %d곳' % (len(bad) - 4)) if len(bad) > 4 else ''))
        self.log('꺼 둔 노드(항목을 그대로 넘김): ' + ', '.join(node_label(self.nodes[n]) for n in off), 'warn')

    def _check_save(self):
        """켜진 저장이 뒤에 없는 중복 제거는 신규 항목을 받지 않고 '수집됨'으로 기록해 버린다(만들다 만 프로젝트,
        저장 노드를 꺼 둔 채 실행, 예약 실행). 기록하는 실행(신규만 수집·전체 확인 후 수집)이면 돌리기 전에 멈춘다."""
        if self.test or self.mode == 'count':
            return
        bad = [nid for nid, n in self.nodes.items()
               if n.get('type') == 'dedupe' and not n.get('off') and not self.has_desc(nid, 'save')]
        if bad:
            raise EVError('%s 뒤에 켜진 저장 노드가 없어 실행하지 않습니다. 이대로 돌리면 받지도 않은 항목이 모두 '
                          '"수집됨"으로 기록되어 다음부터 다시 받지 않습니다. 저장 노드를 잇거나 켜 주세요. '
                          '(받지 않고 수집 이력과 견주기만 하려면 실행 모드 "미수집 대조(다운로드 안 함)")'
                          % ', '.join(node_label(self.nodes[n]) for n in bad))

    def _split_above(self, nid):
        cur = self.parent.get(nid)
        while cur:
            if self.nodes[cur].get('type') == 'split':
                return cur
            cur = self.parent.get(cur)
        return None

    def has_desc(self, nid, typ):
        key = (nid, typ)
        if key not in self._desc:
            found, todo = False, list(self.kids.get(nid, []))
            while todo and not found:
                k = todo.pop()
                found = self.nodes[k].get('type') == typ and not self.nodes[k].get('off')
                todo.extend(self.kids.get(k, []))
            self._desc[key] = found
        return self._desc[key]

    def log(self, msg, level='info'):
        if not self.test:
            self._log(msg, level)

    def _check_stop(self):
        if self.stop is not None and self.stop.is_set():
            raise _Stopped()

    # ---- 돌리기

    def run(self):
        self._check_refs()
        self._check_off()
        self._check_save()
        roots = [n for n in self.nodes if n not in self.parent and (self.need is None or n in self.need)]
        if not roots:
            raise EVError('실행할 노드가 없습니다. "노드 추가"에서 HTTP 요청 노드를 추가해 주세요.')
        try:
            for r in roots:
                self.feed(r, FItem())
            if self.test:
                self._push_previews()
        except FlowStop:
            self.limited = True
            self.log('이번에 받을 최대 개수(%d)에 닿아 멈춥니다.' % self.max_new, 'warn')
        if not self.test:
            self._check_if_refs()
            self._check_dups()
            self._check_totals()
        return self.stats

    def _check_if_refs(self):
        """조건 분기에서 이번 실행 내내 한 번도 값을 찾지 못한 참조: 오타일 수 있고, 거짓 쪽으로 간 항목은 '분기 제외'로
        기록돼 다음 '신규만 수집'이 다시 보지 않으므로 '다 보지 못함'으로 둔다(다음 실행은 전체 확인 후 수집으로 다시 판단)."""
        for nid, st in self._ifref.items():
            never = [r for r in st['miss'] if r not in st['found']]
            if never and st['n']:
                self._warn('[%s] 항목 %d개 모두에서 %s 값을 찾지 못해 빈 값으로 판단했습니다. 참조(필드 이름)가 맞는지 확인하세요. '
                           '항목에 따라 없을 수 있는 값이면 {{%s|default:}}처럼 default 필터를 붙이세요. 이번에 거짓 쪽으로 간 항목은 '
                           '다음 실행(전체 확인 후 수집)에서 다시 판단합니다.' % (node_label(self.nodes[nid]), st['n'],
                                                             ', '.join('{{%s}}' % r for r in never), never[0]), incomplete=True)

    def _check_dups(self):
        """중복 제거에서 키가 같은데 목록의 제목·날짜가 다른 항목: 서로 다른 메일이 한 키를 써서 하나만 받은 것."""
        for nid, d in self._dupdiff.items():
            self._warn('[%s] 키가 같은데 제목·날짜가 다른 항목 %d개는 한 번만 받았습니다(예: 키 %s — "%s" / "%s"). 서로 다른 메일이 같은 '
                       '키를 쓰면 하나만 받습니다. 편지함마다 번호가 따로 매겨지는 웹메일이면 키에 편지함 값을 넣으세요.'
                       % (node_label(self.nodes[nid]), d['n'], d['key'], d['a'][:40], d['b'][:40]))

    def _check_totals(self):
        """목록 응답이 알려 준 전체 개수와 목록에서 실제로 본 항목 수를 견준다(끝까지 본 실행일 때만 경고)."""
        ts = [t for t in self.totals.values() if t['total'] is not None]
        if not ts:
            return
        whole = self.mode in ('full', 'count') and not self.limited and not self.incomplete
        for t in ts:
            lab = (t['label'] + ' ') if t['label'] else ''
            if not whole:
                continue
            if t['seen'] < t['total']:
                self._warn('[%s] %s웹메일 전체 개수는 %d인데 목록에서 %d개만 봤습니다. 목록 요청의 페이지 넘기기(시작값·증가값·최대 페이지 수)을 '
                           '확인하세요.' % (node_label(self.nodes[t['node']]), lab, t['total'], t['seen']))
            elif t['seen'] > t['total'] + max(3, t['total'] // 20):
                self._warn('[%s] %s목록에서 본 항목(%d)이 웹메일 전체 개수(%d)보다 많습니다. "전체 개수"로 고른 값이 그 목록의 전체 메일 수가 맞는지 '
                           '확인하세요.' % (node_label(self.nodes[t['node']]), lab, t['seen'], t['total']))
        self.log('  웹메일 전체 개수: ' + ' · '.join('%s%d(목록에서 %d개 봄)' % ((t['label'] + ' ') if t['label'] else '', t['total'], t['seen'])
                                               for t in ts) + ((' — 합계 %d' % sum(t['total'] for t in ts)) if len(ts) > 1 else ''))

    def feed(self, nid, item):
        node = self.nodes[nid]
        if node.get('off'):
            # 꺼 둔 노드: 하는 일 없이 항목을 그대로 다음 노드로(꺼 둔 조건 분기는 모두 '참' 쪽으로)
            self.ncount[nid]['in'] += 1
            self.ncount[nid]['out'] += 1
            if self.test:
                sm = self._sm(nid)
                sm['in'] += 1
                sm['out'] += 1
                sm['off'] = True
            if nid == self.upto:
                return
            for k in self.kids[nid]:
                if node.get('type') == 'if' and self.port.get((nid, k), 'true') != 'true':
                    continue
                if self.need is None or k in self.need:
                    self.feed(k, item)
            return
        fn = getattr(self, '_n_' + str(node.get('type')), None)
        if fn is None:
            raise EVError('알 수 없는 노드 종류: %s' % node.get('type'))
        self.ncount[nid]['in'] += 1
        sm = self._sm(nid) if self.test else None
        if sm is not None:
            sm['in'] += 1
        try:
            for out in fn(node, item):
                self.ncount[nid]['out'] += 1
                if sm is not None:
                    self._record(sm, out.vals[nid], nid)
                if nid == self.upto:
                    continue
                if self.pick and nid == self.pick[0]:
                    self._pickn += 1
                    if self._pickn != self.pick[1]:
                        continue        # 테스트: 고른 행만 다음 노드로
                for k in self.kids[nid]:
                    if out.port is not None and self.port.get((nid, k), out.port) != out.port:
                        continue
                    if self.need is None or k in self.need:
                        self.feed(k, out)
        except FlowItemError as e:
            self._fail(item, node, str(e), e.transient, e.forbidden)

    def _push_previews(self):
        """테스트에서 중복 제거 노드가 하나도 내보내지 않았으면(다 받은 뒤), 다음 노드를 미리 볼 수 있게
        이미 받은 첫 항목을 흘려 보낸다. 테스트는 저장하지 않으니 수집 이력도 그대로다."""
        done = set()
        while True:
            todo = [nid for nid in self._fallback if nid not in done and self._sm(nid)['out'] == 0]
            if not todo:
                return
            nid = todo[0]
            done.add(nid)
            item, k, rkey = self._fallback[nid]
            sm = self._sm(nid)
            sm['preview'] = k
            out = item.derive(nid, OrderedDict([('key', k)]), key=rkey, tracker={'failed': '', 'saved': False})
            self._record(sm, out.vals[nid])
            if nid == self.upto:
                continue
            for c in self.kids[nid]:
                if self.need is None or c in self.need:
                    self.feed(c, out)

    def _warn(self, msg, incomplete=False):
        msg = msg.strip()
        (self.incomplete if incomplete else self.warnings).append(msg)
        self.log('  ⚠ ' + msg, 'warn')

    def _fail(self, item, node, msg, transient=False, forbidden=False):
        self.stats['failed'] += 1
        self.ncount[node['id']]['fail'] += 1
        for tr in item.track:
            tr['failed'] = tr['failed'] or ('%s: %s' % (node_label(node), msg))
            tr['transient'] = tr.get('transient', True) and transient
            tr['forbidden'] = tr.get('forbidden', True) and forbidden
        if self.test:
            sm = self._sm(node['id'])
            sm['error'] = sm['error'] or msg
        self.log('  ✗ [%s] %s' % (node_label(node), msg), 'warn')

    # ---- 시험 결과(화면에 보여 줄 것)

    def _sm(self, nid):
        sm = self.samples.get(nid)
        if sm is None:
            sm = self.samples[nid] = OrderedDict([('kind', ''), ('in', 0), ('out', 0), ('error', '')])
        return sm

    def _record(self, sm, out, nid=None):
        sm['out'] += 1
        if isinstance(out, FResp):
            if sm['kind'] == 'resp':
                return
            r = out.resp
            bk = body_kind(r)
            fname = resp_file_name(r)
            if nid and len(r.body) <= TEST_BODY_MAX:
                self.bodies[nid] = (r.body, fname, r.ctype or '')
            if bk == 'file':
                text, obj = '', None
            else:
                text = out.text()
                obj = out.json()
            jtext, jkeep = '', 0
            if obj is not None and len(text) > SAMPLE_TEXT:
                jtext, jkeep = prune_json_text(obj, SAMPLE_TEXT)
            sm.update(kind='resp', method=out.method, status=r.status, url=r.url, ctype=r.ctype,
                      size=len(r.body), page=out.page, used=out.used, labels=out.labels, text=text[:SAMPLE_TEXT],
                      cut=len(text) > SAMPLE_TEXT, json=obj is not None, jtext=jtext, jkeep=jkeep,
                      headers=[[k, v] for k, v in r.headers][:60], body=bk, fname=fname,
                      fext=os.path.splitext(fname)[1].lower() or file_ext(r.ctype, r.url, r.body), kept=bool(nid) and len(r.body) <= TEST_BODY_MAX)
            if bk == 'file':
                sm['arrays'], sm['guesses'], sm['totals'] = [], [], []
                return
            try:
                d = describe_list_response(out.exch())
                sm['arrays'] = d['arrays'][:12]
                sm['guesses'] = d['guesses'][:8]
            except Exception:
                sm['arrays'], sm['guesses'] = [], []
            sm['totals'] = total_candidates(obj) if obj is not None else []
            return
        if sm['kind'] != 'items':
            sm.update(kind='items', fields=[], rows=[])
        if len(sm['rows']) < SAMPLE_ROWS:
            row = OrderedDict((k, v) for k, v in out.items())
            sm['rows'].append(row)
            for k in row:
                if k not in sm['fields']:
                    sm['fields'].append(k)

    # ---- 값 풀기

    def render(self, expr, item, strict=True):
        def sub(m):
            v = self._ref(m.group(1), item)
            if v is None:
                if strict:
                    raise FlowItemError('{{%s}}에 넣을 값을 찾지 못했습니다' % m.group(1))
                return ''
            return v
        return _FREF_RE.sub(sub, expr or '')

    def _render_soft(self, expr, item, missing):
        """render(strict=False)와 같되, 항목에 아예 없는 참조를 missing에 모은다(조건 분기가 오타를 알아보게).
        필드는 있는데 값이 null이거나 필터(re 등)가 값을 꺼내지 못한 것은 오타가 아니므로 모으지 않는다."""
        def sub(m):
            v = self._ref(m.group(1), item)
            if v is None:
                if not self._ref_present(m.group(1), item):
                    missing.append(m.group(1).strip())
                return ''
            return v
        return _FREF_RE.sub(sub, expr or '')

    def _ref_present(self, ref, item):
        """참조한 필드가 항목에 있기는 한지(값이 null이어도)."""
        nid, kind, path = parse_ref(split_filters(ref)[0])
        out = item.vals.get(nid) if nid else None
        if out is None or isinstance(out, FResp):
            return False
        if kind in _RESP_WHOLE and not path:
            path = kind
        elif kind and kind != 'field':
            path = kind + ':' + path
        try:
            return path in out
        except TypeError:
            return False

    def _ref(self, ref, item):
        base, flts = split_filters(ref)
        v = self._ref_base(base, item)
        return apply_filters(v, flts) if flts else v

    def _ref_base(self, ref, item):
        dv = date_value(ref)
        if dv is not None:
            return dv
        nid, kind, path = parse_ref(ref)
        if not nid:
            if path == 'flow':
                return self.flow.get('name', '')
            if path == 'now_ms':
                return str(int(time.time() * 1000))
            if path == 'now_s':
                return str(int(time.time()))
            return None
        out = item.vals.get(nid)
        if out is None:
            return None
        if isinstance(out, FResp):
            return out.get(kind or 'json', path)
        if kind in _RESP_WHOLE and not path:      # 항목 필드 이름이 status·url 같은 것
            path = kind
        elif kind and kind != 'field':
            path = kind + ':' + path
        v = out.get(path)
        return None if v is None else str(v)

    def _meta(self, item, node=None):
        """저장할 때 색인에 쓸 값: 이전 노드들이 낸 항목의 필드(끝 이름으로) + 제목·작성자·날짜 짐작."""
        meta = OrderedDict()
        for out in item.vals.values():
            if isinstance(out, dict):
                for p, v in out.items():
                    if not p.startswith('_') and v not in (None, '') and len(meta) < 80:
                        meta[p.split('.')[-1]] = str(v)[:400]
        for role, rx in FIELD_HINTS[:3]:
            if not meta.get(role):
                for name, v in list(meta.items()):
                    if rx.search(name):
                        meta[role] = v
                        break
        for role in ('subject', 'from', 'date'):
            expr = (node or {}).get(role) or ''
            if expr.strip():
                meta[role] = self.render(expr, item, strict=False)
        return meta

    # ---- 요청

    def _prepare(self, node):
        p = self._prep.get(node['id'])
        if p is not None:
            return p
        raw = (node.get('raw') or '').strip()
        if not raw:
            raise EVError('[%s] 요청 원문이 비어 있습니다. Burp에서 요청을 복사해 붙여 넣어 주세요.' % node_label(node))
        raw, refs, url_expr = split_raw_refs(raw)
        try:
            ex = exch_from_text(raw, (node.get('base') or '').strip())
        except EVError as e:
            raise EVError('[%s] %s' % (node_label(node), e))
        slots = req_slots(ex)
        repl, plan = {}, []
        for code, cfg in (node.get('slots') or {}).items():
            cfg = cfg or {}
            src = cfg.get('src') or 'keep'
            if src == 'keep':
                continue
            if src not in SLOT_SRCS:
                raise EVError('[%s] 파라미터 %s의 쓰임 "%s"을(를) 알 수 없습니다.' % (node_label(node), code, src))
            key = slot_from_code(code, slots)
            if key is None:
                continue                # 원문을 바꿔 없어진 파라미터
            if src == 'session':
                if not slot_name(key):
                    raise EVError('[%s] %s은(는) 이름이 없는 파라미터라 "세션에서 가져오기"로 둘 수 없습니다.' % (node_label(node), slot_label(key)))
                repl[key] = [('var', 'session.param.%s' % slot_name(key))]
                continue
            var = 'v%d' % len(plan)
            repl[key] = [('var', var)]
            plan.append({'var': var, 'src': src, 'cfg': cfg, 'code': code, 'orig': slots.get(key)})
        if refs:
            # 원문의 주소·본문 파라미터 값에 직접 적은 {{…}}: 그 자리에 맞게(주소면 URL 인코딩, JSON이면 JSON 글자로) 채운다
            for key, val in slots.items():
                if key in repl or not _RAWTOK_RE.search(val or ''):
                    continue
                var = 'v%d' % len(plan)
                repl[key] = [('var', var)]
                plan.append({'var': var, 'src': 'expr', 'cfg': {'expr': join_raw_refs(val, refs)}, 'code': slot_code(key)})
        tpl = build_template(ex, repl, cookies_of(ex.req_headers))
        tpl['url'] = ex.base + tpl['url']
        if url_expr:
            var = 'v%d' % len(plan)
            plan.append({'var': var, 'src': 'expr', 'cfg': {'expr': url_expr}, 'code': 'url'})
            tpl['url'] = '{{%s}}' % var     # 상대 주소로 풀리면 이 노드의 기본 URL을 붙인다(Client.send)
        for fld in ('url', 'body'):
            if refs and tpl.get(fld) and _RAWTOK_RE.search(tpl[fld]):
                # 파라미터가 아닌 자리(XML·글 본문, 이름 없는 쿼리 등): 값을 그대로 넣는다(필요하면 |xml·|url 필터)
                def put(m, fld=fld):
                    i = int(m.group(1))
                    var = 'v%d' % len(plan)
                    plan.append({'var': var, 'src': 'expr', 'cfg': {'expr': refs[i] if i < len(refs) else ''},
                                 'code': '%s|%d' % (fld, i)})
                    return '{{%s}}' % var
                tpl[fld] = _RAWTOK_RE.sub(put, tpl[fld])
        for hk, hv in list(tpl['headers'].items()):
            if _FREF_RE.search(hv or '') and '{{session.' not in hv:
                # 헤더 줄에 직접 적은 참조(Authorization: Bearer {{n1:json:token}} 등): 항목마다 풀어서 넣는다
                var = 'v%d' % len(plan)
                tpl['headers'][hk] = '{{%s}}' % var
                plan.append({'var': var, 'src': 'expr', 'cfg': {'expr': hv}, 'code': 'header|' + hk})
        p = {'tpl': tpl, 'plan': plan, 'host': ex.host, 'base': ex.base, 'method': ex.method,
             'uses_session': '{{session.' in json.dumps(tpl, ensure_ascii=False), 'page_size': 0}
        for key, val in slots.items():
            # 한 페이지 건수 파라미터(size=20 등): 앞 페이지가 이보다 적게 왔으면 마지막 페이지였던 것
            if _PAGESIZE_RE.match(slot_name(key) or '') and re.match(r'^\d{1,4}$', str(val or '')) and 0 < int(val) <= 1000:
                p['page_size'] = int(val)
                break
        self._prep[node['id']] = p
        return p

    def _client(self, prep):
        c = self._clients.get(prep['host'])
        if c is None:
            s = self.app.flows.session(self.flow.get('id', ''), prep['host'])
            needed = s.is_set() or prep['uses_session']
            prof = {'base_url': prep['base'], 'http': self.http,
                    'session': {'needed': needed,
                                'expired_markers': login_markers_of(self.flow) if needed else []}}
            c = Client(prof, s, log=lambda m: self.log(m, 'warn'))
            c.follow_cross = True       # 파일 서버·CDN으로 넘기면 쿠키 빼고 따라간다(로그인처럼 생긴 주소는 안 따라감)
            self._clients[prep['host']] = c
        return c

    def _pause(self, sec):
        end = time.time() + sec
        while True:
            self._check_stop()
            left = end - time.time()
            if left <= 0:
                return
            time.sleep(min(0.2, left))

    def _send(self, node, prep, vars_):
        nid = node['id']
        w = node_wait(node)
        if w:
            self._pause(w)
        c = self._client(prep)
        try:
            resp = c.send(prep['tpl'], vars_)
        except SessionExpired:
            raise
        except NetError as e:
            self._transient(node, str(e))
        except EVError as e:
            raise FlowItemError(str(e))
        self.stats['requests'] += 1
        self.stats['bytes'] += len(resp.body)
        reason = c.diagnose(resp, strict403=False)
        if reason:
            err = c._refused(reason)
            if isinstance(err, SessionExpired):
                if self._ws_retry(prep['host'], node):
                    return self._send(node, prep, vars_)
                c.s.dead = True
                raise SessionExpired('[%s] %s' % (node_label(node), err))
            if not node.get('accept_errors'):
                raise FlowItemError(str(err))
        if node.get('accept_errors'):
            self._ntrans[nid] = self._n403[nid] = 0
            return resp
        if resp.status == 403:
            # 메일 한 통만 막힌 403(권한·DLP)은 그 항목만 실패. 연달아 나오면, 마지막으로 성공한 목록 요청을
            # 한 번 더 보내 보고 그것도 막히면 세션이 만료된 것으로 본다
            n = self._n403[nid] = self._n403.get(nid, 0) + 1
            if n >= FORBIDDEN_STOP and (c.s.is_set() or prep['uses_session']):
                if self._session_alive():
                    self.log('  [%s] 403이 연달아 %d번 나왔지만 목록 요청은 정상이라 세션은 살아 있다고 봅니다'
                             '(그 항목들만 실패로 남깁니다).' % (node_label(node), n), 'warn')
                    self._n403[nid] = 0
                elif self._ws_retry(prep['host'], node):
                    self._n403[nid] = 0
                    return self._send(node, prep, vars_)
                else:
                    c.s.dead = True
                    raise SessionExpired('[%s] 403(권한 없음)이 연달아 %d번 나왔고 목록 요청도 막혔습니다. '
                                         '로그인 세션이 만료된 것으로 봅니다.' % (node_label(node), n))
            raise FlowItemError('HTTP 403(권한 없음) — %s' % Client._peek(resp, 120), forbidden=True, status=403)
        self._n403[nid] = 0
        if resp.status >= 500 or resp.status == 429:
            self._transient(node, 'HTTP %d — %s' % (resp.status, Client._peek(resp, 120)))
        if resp.status >= 400:
            raise FlowItemError('HTTP %d — %s' % (resp.status, Client._peek(resp, 120)), status=resp.status)
        self._ntrans[nid] = 0
        if self.has_desc(nid, 'split'):
            self._probe = (prep, dict(vars_))
        return resp

    def _ws_retry(self, host, node):
        """세션이 만료됐을 때, 그 서버에 '웹소켓에서 쿠키 받기'가 있으면 새 쿠키를 받아 본다(실행마다 서버당 한 번).
        쿠키가 바뀌었으면 True(같은 요청을 다시 보낸다)."""
        if host in self._ws_tried:
            return False
        self._ws_tried.add(host)
        fb = getattr(self.app, 'flows', None)
        if fb is None or not fb.ws.get(host):
            return False
        try:
            changed = fb.ws_refresh(self.flow.get('id', ''), hosts=[host], log=None if self.test else self._log)
        except Exception:
            return False
        if changed.get(host):
            self.log('  [%s] 로그인 세션이 만료돼 웹소켓에서 새 쿠키를 받아 다시 보냅니다.' % node_label(node), 'warn')
            return True
        return False

    def _session_alive(self):
        """마지막으로 성공한 목록 요청을 다시 보내 세션이 살아 있는지 본다. 볼 수 없으면 False."""
        if self._probe is None or self.test:
            return False
        prep, vars_ = self._probe
        c = self._client(prep)
        try:
            resp = c.send(prep['tpl'], vars_)
        except EVError:
            return False
        self.stats['requests'] += 1
        self.stats['bytes'] += len(resp.body)
        return resp.status < 400 and not c.diagnose(resp)

    def _transient(self, node, msg):
        """연결 끊김·5xx·429: 그 항목은 이번만 실패(횟수에 안 셈). 연달아 나면 서버 장애로 보고 실행을 멈춘다."""
        n = self._ntrans[node['id']] = self._ntrans.get(node['id'], 0) + 1
        if n >= TRANSIENT_STOP and not self.test:
            raise EVError('[%s] 서버 연결·서버 오류가 연달아 %d번 나서 실행을 멈춥니다(마지막: %s). '
                          '서버가 정상으로 돌아온 뒤 다시 실행하면 수집하지 못한 것부터 이어서 받습니다.'
                          % (node_label(node), n, msg))
        raise FlowItemError(msg, transient=True)

    def _n_request(self, node, item):
        nid = node['id']
        if self.test and nid in self._once:
            self._test_same_request(node, item)
            return
        prep = self._prepare(node)
        lists, page = [], None
        for st in prep['plan']:
            if st['src'] == 'list':
                vals = parse_folders(st['cfg'].get('values') or '', '')
                if not vals:
                    raise EVError('[%s] "값마다 반복"에 값을 적어 주세요.' % node_label(node))
                lists.append((st, vals))
            elif st['src'] in PAGE_SRCS and page is None:
                page = st
        combos = [[]]
        for st, vals in lists:
            combos = [c + [(st, v)] for c in combos for v in vals]
        if self.test:
            combos = combos[:1]
        pg = node.get('paging') or {}
        try:
            max_pages = 1 if page is None or self.test else max(1, int(pg.get('max') or 200))
            stop_known = max(1, int(pg.get('known_pages') or 2))
        except (TypeError, ValueError):
            raise EVError('[%s] 페이지 넘기기 설정은 숫자여야 합니다.' % node_label(node))
        # 여러 페이지·여러 값을 도는 목록 요청이면 한 번 실패해도 나머지 페이지·값(편지함)은 계속 본다
        isolate = (len(combos) > 1 or page is not None) and not self.test
        empty_first = 0
        for combo in combos:
            fixed, labels = {}, OrderedDict()
            for st, v in combo:
                fixed[st['var']] = v['value']
                labels[st['code']] = v['name']
            where = ''.join('%s ' % x for x in labels.values())
            prev_sig, prev_isig, known_run, bad_run, ok_pages = None, None, 0, 0, 0
            last_items = None       # 바로 앞 페이지의 항목 수
            order_set = pg.get('order') or 'auto'
            to_end = order_set == 'oldest'      # 오래된 순 목록: 새 메일이 뒤쪽에 있으니 '신규만 수집'도 끝까지 본다
            order_seen = False
            n = 0
            # 커서: 첫 페이지는 정해 둔 값(없으면 원문 값), 다음부터는 앞 페이지 응답에서 꺼낸 값
            cur = None
            if page is not None and page['src'] == 'cursor':
                first = page['cfg'].get('first')
                cur = str(first) if first not in (None, '') else to_scalar_str(page.get('orig') or '')
            while n < max_pages:
                self._check_stop()
                vars_ = dict(fixed)
                used = OrderedDict()
                for st in prep['plan']:
                    s, cfg, var = st['src'], st['cfg'], st['var']
                    if s == 'expr':
                        vars_[var] = self.render(cfg.get('expr') or '', item)
                    elif s in ('page', 'offset'):
                        try:
                            start = int(cfg.get('start', 1 if s == 'page' else 0))
                            step = max(1, int(cfg.get('step', 1)))
                        except (TypeError, ValueError):
                            raise EVError('[%s] 페이지 번호의 시작값·증가값은 숫자여야 합니다.' % node_label(node))
                        vars_[var] = start + n * step
                    elif s == 'cursor':
                        vars_[var] = cur if st is page else to_scalar_str(st.get('orig') or '')
                    elif s == 'now_ms':
                        vars_[var] = int(time.time() * 1000)
                    elif s == 'now_s':
                        vars_[var] = int(time.time())
                    if var in vars_:
                        used[st['code']] = to_scalar_str(vars_[var])
                if self.test and nid not in self._once and self._split_above(nid):
                    self._tvars[nid] = (self._expr_sig(prep, vars_), self._item_sig(nid, item))
                self._once.add(nid)
                pname = ('%d페이지' % (n + 1)) if page is not None else ''
                try:
                    resp = self._send(node, prep, vars_)
                except FlowItemError as e:
                    if not isolate:
                        raise
                    if (page is not None and ok_pages and 400 <= e.status < 500
                            and e.status not in (401, 403, 408, 429)):
                        # 끝 페이지 다음 페이지를 404 등으로 답하는 서버가 있다. 그렇다고 정해 두었거나, 앞 페이지가 덜 차서
                        # 마지막 페이지였던 것이 분명할 때만 목록 끝으로 본다. 앞 페이지가 꽉 찼으면 CSRF·파라미터 오류일 수 있다
                        full = max(self._pagemax.get(nid, 0), prep.get('page_size') or 0)
                        if pg.get('end_4xx') or (last_items is not None and last_items < full):
                            self.log('  [%s] %s%s가 HTTP %d라 목록 끝으로 봅니다.' % (node_label(node), where, pname, e.status))
                            break
                        self._warn('[%s] %s%s가 HTTP %d입니다. 앞 페이지가 꽉 차 있어 목록 끝인지 오류인지 알 수 없으므로 '
                                   '"목록을 다 보지 못함"으로 둡니다(다음 실행은 전체 확인 후 수집). 이 서버가 마지막 페이지 다음을 늘 오류로 답하면 '
                                   'HTTP 요청 노드의 페이지 넘기기에서 "마지막 페이지 다음은 4xx 오류"를 켜세요. 아니면 페이지 번호 설정이나 '
                                   '요청 원문(CSRF 값 등)을 확인하세요.' % (node_label(node), where, pname, e.status), incomplete=True)
                        break
                    self._fail(item, node, '%s%s 요청 실패 — %s' % (where, pname, e), e.transient, e.forbidden)
                    self.incomplete.append('[%s] %s%s 요청이 실패해 그 목록을 다 보지 못했습니다' % (node_label(node), where, pname))
                    n += 1
                    bad_run += 1
                    if page is None or bad_run >= 2 or cur is not None:
                        break           # 이 값(편지함)은 여기까지, 다음 값으로(커서는 다음 값을 모르므로 멈춤)
                    continue            # 다음 페이지는 계속 본다
                bad_run = 0
                ok_pages += 1
                if page is not None:
                    sig = hashlib.sha1(resp.body).hexdigest()
                    if sig == prev_sig:
                        self.log('  [%s] %d페이지가 앞 페이지와 똑같아 여기서 멈춥니다.' % (node_label(node), n + 1))
                        break
                    prev_sig = sig
                    self.log('  [%s] %s%d페이지' % (node_label(node), where, n + 1))
                b_items, b_new, b_known, b_dup = self.cnt['items'], self.cnt['new'], self.cnt['known'], self.cnt['dup']
                fr = FResp(prep['method'], resp, used, labels, n + 1)
                nxt = None
                if cur is not None:
                    nref = (page['cfg'].get('next') or '').strip().strip('{}').strip()
                    if not nref:
                        raise EVError('[%s] 커서 파라미터의 "다음 페이지 값"(응답에서 꺼낼 위치, 예: json:data.next)을 적어 주세요.' % node_label(node))
                    if not re.match(r'^n\d+\s*:', nref):
                        nref = nid + ':' + nref
                    try:
                        nxt = self._ref(nref, item.derive(nid, fr))
                    except FlowItemError:
                        nxt = None
                    if self.test:
                        self._sm(nid)['next_page'] = '' if nxt is None else nxt
                yield item.derive(nid, fr)
                n += 1
                got_items = self.cnt['items'] - b_items
                last_items = got_items
                self._pagemax[nid] = max(self._pagemax.get(nid, 0), got_items)
                if getattr(fr, 'split_failed', False) and not self.test:
                    # 200 응답인데 오류·점검 화면이라 목록으로 나누지 못함. 빈 페이지(목록 끝)로 보면 안 된다
                    self.incomplete.append('[%s] %s%s 응답을 목록으로 나누지 못해 그 목록을 다 보지 못했습니다'
                                           % (node_label(node), where, pname or '응답'))
                    bad_run += 1
                    if page is None or bad_run >= 2:
                        break
                    continue
                if n == 1 and got_items == 0 and self.has_desc(nid, 'split'):
                    empty_first += 1
                if page is None or self.test:
                    break
                got_new, got_known, got_dup = self.cnt['new'] - b_new, self.cnt['known'] - b_known, self.cnt['dup'] - b_dup
                if self.has_desc(nid, 'split'):
                    if got_items == 0:
                        self.log('  [%s] 항목이 없는 페이지이라 여기서 멈춥니다.' % node_label(node))
                        break
                    isig = getattr(fr, 'isig', None)
                    if isig is not None and isig == prev_isig:
                        # 끝 페이지를 넘기면 마지막 페이지를 (시각 등만 바꿔) 되풀이해 주는 서버
                        self.log('  [%s] %d페이지의 항목이 앞 페이지와 똑같아 여기서 멈춥니다.' % (node_label(node), n))
                        break
                    prev_isig = isig
                elif not resp.body.strip():
                    break
                if not order_seen and got_items:
                    order_seen = True
                    o = getattr(fr, 'order', None)
                    if o:
                        self.orders[(nid,) + tuple(labels.values())] = o
                    if order_set == 'auto' and self.mode == 'quick' and self.has_desc(nid, 'dedupe'):
                        if o and o.get('order') in ('oldest', 'mixed'):
                            to_end = True
                            self.log('  [%s] %s목록이 %s이라, "신규만 수집"이어도 이 목록은 끝까지 봅니다(새 메일이 앞쪽에 모여 있지 않음).'
                                     % (node_label(node), where, order_text(o)))
                        elif not (o and o.get('order') == 'newest'):
                            # 날짜·번호 필드가 없거나 항목이 너무 적어 순서를 모름: 최신순으로 짐작해 앞에서 멈추면 뒤쪽 새 메일을 놓친다
                            to_end = True
                            self.log('  [%s] %s목록 순서를 알아보지 못해(날짜·번호 필드 없음) "신규만 수집"이어도 이 목록은 끝까지 봅니다. '
                                     '최신 메일부터 나오는 목록이면 HTTP 요청 노드의 "목록 순서"를 "최신 메일부터"로 정하면 앞쪽에서 멈춥니다.'
                                     % (node_label(node), where))
                if self.mode == 'quick' and not to_end and self.has_desc(nid, 'dedupe'):
                    known_run = known_run + 1 if (got_new == 0 and got_known + got_dup > 0) else 0
                    if known_run >= stop_known:
                        self.log('  [%s] 수집된 항목만 %d페이지 연달아 나와 여기서 멈춥니다.' % (node_label(node), known_run))
                        break
                if cur is not None:
                    if nxt in (None, ''):
                        self.log('  [%s] %s다음 페이지 값이 없어 목록 끝으로 봅니다.' % (node_label(node), where))
                        break
                    if nxt == cur:
                        self.log('  [%s] %s다음 페이지 값이 이번과 같아 여기서 멈춥니다.' % (node_label(node), where))
                        break
                    cur = nxt
            else:
                full = max(self._pagemax.get(nid, 0), prep.get('page_size') or 0)
                if page is not None and not self.test and not (last_items is not None and last_items < full):
                    # 마지막으로 본 페이지가 꽉 차 있었으면 그 뒤에 메일이 더 있을 수 있으니 '다 봤음'으로 두지 않는다
                    # (다음 실행도 전체 확인 후 수집·확인 필요로 남아 늘리라고 알림). 덜 찬 페이지였으면 거기가 목록 끝이다
                    self._warn('[%s] %s최대 페이지 수(%d)에 닿아 그 뒤는 보지 못했습니다. 목록이 더 길면 HTTP 요청 노드의 페이지 넘기기 "최대"를 '
                               '늘리세요(늘리기 전까지는 실행마다 "확인 필요"로 남습니다).' % (node_label(node), where, max_pages),
                               incomplete=True)
        if combos and empty_first == len(combos) and not self.test:
            self._warn('[%s] 목록이 비어 있습니다. 정말 비었을 수도 있지만, 세션이 만료됐는데 서버가 로그인 화면 대신 '
                       '빈 목록으로 답한 것일 수도 있습니다. 웹메일에서 목록이 보이는지 확인하세요.' % node_label(node))

    @staticmethod
    def _expr_sig(prep, vars_):
        return tuple(to_scalar_str(vars_.get(st['var'])) for st in prep['plan'] if st['src'] == 'expr')

    def _item_sig(self, nid, item):
        sid = self._split_above(nid)
        v = item.vals.get(sid) if sid else None
        return json.dumps([[k, x] for k, x in (v or {}).items() if k != '_index'], ensure_ascii=False, default=str)

    def _test_same_request(self, node, item):
        """테스트: 항목 추출 뒤의 요청 노드에 두 번째 항목이 오면, 첫 항목과 똑같은 요청이 되는지 본다(보내지는 않음).
        같으면 메일 번호 등이 항목 값에 연결되지 않은 것 — 실행하면 모든 항목이 같은 것을 받고 '수집됨'으로 기록된다."""
        nid = node['id']
        first = self._tvars.pop(nid, None)      # 한 번만 본다
        if not first or self._item_sig(nid, item) == first[1]:
            return
        prep = self._prepare(node)
        vars_ = {}
        for st in prep['plan']:
            if st['src'] == 'expr':
                try:
                    vars_[st['var']] = self.render(st['cfg'].get('expr') or '', item)
                except FlowItemError:
                    return
        if self._expr_sig(prep, vars_) == first[0]:
            sid = self._split_above(nid)
            self._warn('[%s] 항목이 달라도 똑같은 요청을 보냅니다 — 메일 번호 같은 파라미터가 %s의 항목 값({{%s:필드}})에 '
                       '연결되지 않았습니다. 이대로 실행하면 모든 항목이 같은 것을 받습니다. 파라미터 표의 "항목 값"에서 고르세요.'
                       % (node_label(node), sid, sid))

    # ---- 항목 추출

    def _source(self, node, item):
        nid = node.get('source') or ''     # 비우면 가장 가까운 이전 요청 노드
        if not nid:
            cur = self.parent.get(node['id'])
            while cur and self.nodes[cur].get('type') != 'request':
                cur = self.parent.get(cur)
            nid = cur or ''
        out = item.vals.get(nid) if nid else None
        if not isinstance(out, FResp):
            raise FlowItemError('앞쪽에 연결된 HTTP 요청 노드가 없습니다')
        return out

    def _n_split(self, node, item):
        """항목을 나눠 내보내고, 이 응답이 낸 항목들의 지문을 응답에 붙여 둔다(요청 노드가 반복 페이지를 알아보게)."""
        src = self._source(node, item)
        h, n, rows = hashlib.sha1(), 0, []
        tkey = self._total_of(node, item, src)
        try:
            for out in self._split_items(node, item):
                vals = out.vals.get(node['id']) or {}
                h.update(json.dumps([[k, v] for k, v in vals.items() if k != '_index'], ensure_ascii=False).encode('utf-8'))
                n += 1
                if len(rows) < 200:
                    rows.append(vals)
                yield out
        except FlowItemError:
            src.split_failed = True
            raise
        src.isig = (n, h.hexdigest())
        src.order = list_order(rows)
        if tkey is not None:
            self.totals[tkey]['seen'] += n
        if self.test:
            self._sm(node['id'])['order'] = src.order
            self._sm(node['id'])['picked'] = self.pick[1] if self.pick and self.pick[0] == node['id'] else 0
        if n >= SPLIT_MAX and not self.test:
            self._warn('[%s] 한 응답의 항목이 %d개를 넘어 앞의 %d개만 처리했습니다. 한 페이지에 받는 건수를 줄여 주세요.'
                       % (node_label(node), SPLIT_MAX, SPLIT_MAX))

    def _total_of(self, node, item, src):
        """항목 추출 노드의 '전체 개수'(예: {{n1:json:totalCount}})를 편지함마다 첫 페이지에서 한 번 읽어 둔다."""
        expr = (node.get('total') or '').strip()
        if not expr:
            return None
        labels = getattr(src, 'labels', None) or {}
        key = (node['id'],) + tuple(labels.values())
        if key not in self.totals:
            v = self.render(expr, item, strict=False)
            t = int_of_total(v)
            self.totals[key] = OrderedDict([('node', node['id']), ('label', ' '.join(labels.values())), ('total', t), ('seen', 0)])
            if self.test:
                self._sm(node['id'])['total'] = t if t is not None else ''
            if t is None:
                self._warn('[%s] 전체 개수 %s을(를) 숫자로 읽지 못했습니다(값: "%s"). 목록 응답의 전체 메일 수 값을 골라 주세요.'
                           % (node_label(node), expr, to_scalar_str(v)[:40]))
        return key

    def _split_items(self, node, item):
        src = self._source(node, item)
        mode = node.get('mode') or 'json'
        if mode == 'json':
            obj = src.json()
            if obj is None:
                raise FlowItemError('응답이 JSON이 아닙니다(HTTP %d). 방식을 "정규식"으로 바꾸거나 이전 요청을 확인하세요'
                                    % src.resp.status)
            path = node.get('path') or ''
            arr = jget(obj, path)
            if arr is None:
                raise FlowItemError('응답에 "%s" 배열이 없습니다' % (path or '(맨 바깥)'))
            if isinstance(arr, dict) and not path:
                # 배열을 고르지 않아 응답 전체({…})를 나누려 함 — 값들을 뭉쳐 이상한 항목 하나가 되지 않게 알린다
                cands = sorted(((p, len(a)) for p, a in json_arrays(obj) if '.' not in p or not re.search(r'\.\d+(\.|$)', p)),
                               key=lambda x: -x[1])[:3]
                raise FlowItemError('나눌 배열을 고르지 않았습니다. 항목 추출 노드에서 메일 목록 배열의 "항목마다"를 누르세요%s'
                                    % ((' (후보: %s)' % ', '.join('%s %d개' % (p or '(맨 바깥)', c) for p, c in cands)) if cands else ''))
            if isinstance(arr, dict):
                arr = list(arr.values())
            if not isinstance(arr, list):
                raise FlowItemError('"%s"이(가) 배열이 아닙니다' % path)
            for i, el in enumerate(arr[:SPLIT_MAX]):
                out = OrderedDict()
                if isinstance(el, (dict, list)):
                    for p, v in json_leaves(el):
                        if len(out) >= 300:
                            break
                        out[p] = to_scalar_str(v)
                else:
                    out['value'] = to_scalar_str(el)
                out['_index'] = str(i)
                self.cnt['items'] += 1
                self.stats['items'] += 1
                yield item.derive(node['id'], out)
            return
        pat = node.get('pattern') or ''
        if not pat.strip():
            raise EVError('[%s] 정규식을 적어 주세요.' % node_label(node))
        try:
            rx = re.compile(pat, re.S)
        except re.error as e:
            raise EVError('[%s] 정규식 오류: %s' % (node_label(node), e))
        name = (node.get('name_field') or 'value').strip() or 'value'
        seen = set()
        n = 0
        for m in rx.finditer(src.text()):
            if m.groupdict():
                out = OrderedDict((k, v or '') for k, v in m.groupdict().items())
            elif m.groups():
                out = OrderedDict([(name, m.group(1) or '')])
                for gi in range(2, len(m.groups()) + 1):
                    out['%s%d' % (name, gi)] = m.group(gi) or ''
            else:
                out = OrderedDict([(name, m.group(0))])
            if node.get('unescape', True):
                out = OrderedDict((k, html.unescape(v)) for k, v in out.items())
            sig = tuple(out.values())
            if sig in seen:
                continue
            seen.add(sig)
            out['_index'] = str(n)
            n += 1
            self.cnt['items'] += 1
            self.stats['items'] += 1
            yield item.derive(node['id'], out)
            if n >= SPLIT_MAX:
                break

    # ---- 중복 제거

    def _n_dedupe(self, node, item):
        expr = node.get('key') or ''
        if not expr.strip():
            raise EVError('[%s] 무엇으로 같은 것을 가릴지(키)를 정해 주세요.' % node_label(node))
        k = self.render(expr, item)
        if k == '':
            raise FlowItemError('키 값이 비어 있습니다')
        rkey = self.prefix + k
        sm = self._sm(node['id']) if self.test else None
        state = ''
        if rkey in self._seen:
            self.stats['dup'] += 1
            self.cnt['dup'] += 1
            state = 'dup'
            if not self.test:
                a, m = self._seen_sig.get(rkey), self._meta(item)
                b = (m.get('subject') or '', m.get('date') or '')
                if a and a[0] and b[0] and a != b:
                    d = self._dupdiff.setdefault(node['id'], {'n': 0, 'key': k, 'a': a[0], 'b': b[0]})
                    d['n'] += 1
        elif self.store.known([rkey]) or (self.mode != 'full' and self.store.filtered([rkey])):
            # 조건 분기로 빠졌던 항목은 '신규만 수집'에서는 이미 본 것으로 치고, '전체 확인 후 수집'에서는 다시 판단한다
            self.stats['known'] += 1
            self.cnt['known'] += 1
            state = 'known'
        elif self.store.given_up([rkey]):
            self.stats['skipped'] += 1
            state = 'given_up'
        if rkey not in self._seen and not self.test:
            m = self._meta(item)
            self._seen_sig[rkey] = (m.get('subject') or '', m.get('date') or '')
        self._seen.add(rkey)
        row = self._cmp_add(node, item, k, state or 'new')
        if sm is not None:
            c = sm.setdefault('counts', OrderedDict([('new', 0), ('known', 0), ('dup', 0), ('given_up', 0)]))
            c[state or 'new'] += 1
            if state and len(sm.setdefault('passed_over', [])) < 20:
                sm['passed_over'].append([k, state])
            sm['compare'] = self.compare.get(node['id'], [])[:500]
            if state == 'dup' and not sm.get('dupwarn'):
                sm['dupwarn'] = 1
                self._warn('[%s] 서로 다른 항목인데 키가 같습니다(%s) — 키가 항목마다 다른 값(메일 번호 등)인지 확인하세요. '
                           '같은 키는 한 번만 받습니다.' % (node_label(node), k))
        if state:
            if self.test and state != 'dup' and node['id'] not in self._fallback:
                self._fallback[node['id']] = (item, k, rkey)
            return
        self.stats['new'] += 1
        self.cnt['new'] += 1
        if self.mode == 'count':
            return
        tr = {'failed': '', 'saved': False}
        yield item.derive(node['id'], OrderedDict([('key', k)]), key=rkey, tracker=tr)
        if self.test:
            return
        meta = self._meta(item)
        if tr['failed']:
            transient, forbidden = bool(tr.get('transient')), bool(tr.get('forbidden'))
            self.store.mark_error(rkey, self.flow.get('name', ''), k, meta, tr['failed'],
                                  count=not (transient or forbidden), soft=transient)
            if forbidden:
                self.forbidden_keys.append(rkey)
            self.item_failed += 1
            if row:
                row[1] = 'failed'
        elif not tr['saved']:
            if self.has_desc(node['id'], 'save'):
                # 뒤에 저장이 있는데 저장되지 않았다 = 조건 분기 등으로 빠졌다. '수집됨'과 따로 적어 둔다
                self.store.mark_filtered(rkey, self.flow.get('name', ''), k, meta)
                self.stats['filtered'] += 1
                if row:
                    row[1] = 'filtered'
            else:
                self.store.mark_done(rkey, self.flow.get('name', ''), k, meta)
                if row:
                    row[1] = 'saved'
        elif row:
            row[1] = 'saved'
        if self.max_new and self.stats['new'] >= self.max_new:
            raise FlowStop()

    def _guard_same_content(self, data, rkey, meta, is_eml):
        """다른 키인데 바로 앞 항목과 똑같은 내용이 오면, 다운로드 요청에 키가 연결되지 않은 것으로 본다.
        그대로 두면 받지도 않은 메일이 모두 '수집됨'으로 기록된다. 같은 메일이 두 편지함에 있는 경우처럼
        목록의 제목과 받은 메일의 제목이 같으면 정상으로 친다."""
        sha = hashlib.sha256(data).hexdigest()
        last = self._last_save
        if not (last and last[0] == sha and last[1] != rkey):
            self._same_run = 0
            self._last_save = (sha, rkey)
            return
        if is_eml and (meta.get('subject') or '').strip():
            try:
                got = (parse_eml(data).get('subject') or '').strip()
            except Exception:
                got = ''
            if got and ' '.join(got.split()) == ' '.join(meta['subject'].split()):
                self._last_save = (sha, rkey)
                return
        self._same_run += 1
        prev = last[1]
        if self._same_run == 1:
            self._same_keys = [prev]
        self._same_keys.append(rkey)
        if self._same_run == 1:
            # 바로 앞 항목도 사실 이 내용으로 잘못 기록됐을 수 있다 → 다음 실행에서 다시 받게
            self.store.mark_error(prev, self.flow.get('name', ''), prev[len(self.prefix):], {},
                                  '다음 항목과 똑같은 내용이 와서 다시 받습니다(키 연결 확인)', count=True)
            self.item_failed += 1
            pk = prev[len(self.prefix):]
            for rows in self.compare.values():
                hit = next((r for r in reversed(rows[-50:]) if r[0] == pk), None)
                if hit:
                    hit[1] = 'failed'
        if self._same_run >= 2:
            raise EVError('서로 다른 항목 세 개가 연달아 똑같은 내용을 받아 실행을 멈춥니다(%s). 다운로드 요청의 '
                          '메일 번호 같은 파라미터가 항목 추출의 항목 값({{n…:필드}})에 연결됐는지 확인하세요. '
                          '이 항목들은 "수집됨"으로 기록하지 않았습니다.' % ', '.join(k[len(self.prefix):] for k in self._same_keys))
        raise FlowItemError('바로 앞 항목(%s)과 똑같은 내용이 왔습니다 — 다운로드 요청에 이 항목의 키가 들어가는지 확인하세요'
                            % prev[len(self.prefix):])

    def _cmp_add(self, node, item, k, state):
        """대조표 한 줄: [키, 상태, 제목, 보낸사람, 날짜]. 상태는 처리 뒤 saved/failed/filtered로 바뀐다."""
        rows = self.compare.setdefault(node['id'], [])
        if len(rows) >= COMPARE_MAX:
            return None
        m = self._meta(item)
        row = [k, state, (m.get('subject') or '')[:200], (m.get('from') or '')[:120], (m.get('date') or '')[:40]]
        rows.append(row)
        return row

    # ---- 조건 분기

    def _n_if(self, node, item):
        op = node.get('op') or 'eq'
        if op not in IF_OPS:
            raise EVError('[%s] 알 수 없는 조건입니다: %s' % (node_label(node), op))
        miss = []
        left = self._render_soft(node.get('left') or '', item, miss)
        right = self._render_soft(node.get('right') or '', item, miss)
        st = self._ifref.setdefault(node['id'], {'n': 0, 'found': set(), 'miss': OrderedDict()})
        st['n'] += 1
        refs = set(m.group(1).strip() for m in _FREF_RE.finditer((node.get('left') or '') + '\n' + (node.get('right') or '')))
        st['found'].update(refs - set(miss))
        for r in miss:
            st['miss'][r] = st['miss'].get(r, 0) + 1
        never = [r for r in st['miss'] if r not in st['found']]
        if never and self.test and not st.get('warned'):
            st['warned'] = True
            self._warn('[%s] %s 값을 찾지 못해 빈 값으로 판단했습니다. 참조(필드 이름)가 맞는지 확인하세요. 항목에 따라 없을 수 있는 '
                       '값이면 {{%s|default:}}처럼 default 필터를 붙이세요.' % (node_label(node), ', '.join('{{%s}}' % r for r in never), never[0]))
        elif never and not self.test and st['n'] >= IF_MISS_STOP:
            # 오타 하나로 모든 항목이 거짓 쪽 → '분기 제외'로 기록되어 다음부터 안 보게 되기 전에 멈춘다
            raise EVError('[%s] 처음 %d개 항목 모두에서 %s 값을 찾지 못해 실행을 멈춥니다. 참조(필드 이름)가 틀렸으면 이대로는 모든 항목이 '
                          '거짓 쪽으로 가 "분기 제외"로 기록됩니다. 항목에 따라 없을 수 있는 값이면 {{%s|default:}}처럼 default 필터를 '
                          '붙이세요.' % (node_label(node), st['n'], ', '.join('{{%s}}' % r for r in never), never[0]))
        ok = if_test(op, left, right)
        if ok is None:
            raise FlowItemError('조건을 판단하지 못했습니다(%s %s %s)' % (left[:40], IF_OPS[op], right[:40]))
        port = 'true' if ok else 'false'
        if self.test:
            c = self._sm(node['id']).setdefault('branch', OrderedDict([('true', 0), ('false', 0)]))
            c[port] += 1
        out = item.derive(node['id'], OrderedDict([('result', port), ('left', left), ('right', right)]))
        out.port = port
        yield out

    # ---- 저장

    def _out_path(self, node, item, resp, data, is_eml, rid):
        """저장 노드의 '내보낼 폴더'에 쓸 전체 경로. 폴더를 비우면 ''(보관함에만 저장)."""
        d = self.render(node.get('out_dir') or '', item, strict=False).strip().strip('"')
        if not d:
            return ''
        d = os.path.expandvars(os.path.expanduser(d))
        if not os.path.isabs(d):
            d = os.path.join(self.app.data_dir, d)
        ext = '.eml' if is_eml else file_ext(resp.ctype, resp.url, data)
        name = self.render(node.get('out_name') or '', item, strict=False).strip()
        if not name:
            name = resp_file_name(resp) if not is_eml else ''
        if not name:
            name = rid or ('response_' + hashlib.sha1(data).hexdigest()[:10])
        name = safe_name(name, 150, 'response')
        if not os.path.splitext(name)[1]:
            name += ext
        return os.path.normpath(os.path.join(d, name))

    def _n_save(self, node, item):
        if self.test and node['id'] in self._once:
            return
        src = self._source(node, item)
        data = src.resp.body
        if not data:
            raise FlowItemError('응답이 비어 있어 저장할 것이 없습니다')
        if data[:4] == b'PK\x03\x04':
            u = unwrap_eml(data)
            if u and looks_like_eml(u):
                data = u
        as_ = node.get('as') or 'auto'
        inner = (node.get('inner') or '').strip()
        found = None
        if inner or (as_ != 'file' and not looks_like_eml(data)):
            # 메일 원문을 JSON 안에 담아 주는 웹메일({"data": {"content": "<base64>"}} 등)
            found = eml_in_json(data, inner)
            if found:
                data = found[0]
            elif inner:
                raise FlowItemError('응답 JSON의 "%s"에서 메일 원문을 꺼내지 못했습니다 — 응답 앞부분: %s'
                                    % (inner, Client._peek(src.resp, 120)))
        is_eml = looks_like_eml(data)
        if as_ == 'eml' and not is_eml:
            raise FlowItemError('받은 것이 메일 원문(eml)이 아닙니다 — 웹메일이 오류·로그인 화면을 준 것일 수 있습니다. '
                                '응답 앞부분: %s' % Client._peek(src.resp, 120))
        meta = self._meta(item, node)
        folder = self.render(node.get('folder') or '{{flow}}', item, strict=False).strip() or self.flow.get('name', '')
        rkey = item.key
        rid = rkey[len(self.prefix):] if rkey else None
        if rkey and not self.test:
            self._guard_same_content(data, rkey, meta, is_eml)
        ctype, url = src.resp.ctype, src.resp.url
        self._once.add(node['id'])
        out_path = self._out_path(node, item, src.resp, data, is_eml, rid)
        if self.test:
            info = parse_eml(data) if is_eml else file_info(data, ctype, url, meta)
            out = OrderedDict([('저장 형식', '메일(eml)' if is_eml else '파일'),
                               ('확장자', '.eml' if is_eml else file_ext(ctype, url, data)),
                               ('제목', info['subject']), ('보낸사람', info['sender'] or info['from_name']),
                               ('날짜', info['date_local'] or '(받은 시각)'), ('폴더', folder),
                               ('크기', human_size(len(data))), ('키', rid or '(없음 — 중복 제거 노드가 없음)')])
            if out_path:
                out['내보낼 파일'] = out_path + ('  (같은 이름이 있으면 뒤에 (2) 등을 붙임)' if os.path.exists(out_path) else '')
            if found:
                out['꺼낸 곳'] = 'JSON %s (%s)' % (found[1], found[2])
                self._sm(node['id'])['inner'] = found[1]
            yield item.derive(node['id'], out)
            return
        try:
            if is_eml:
                mid, is_new, info = self.store.add_eml(data, folder, rkey, rid, meta)
            else:
                mid, is_new, info = self.store.add_file(data, folder, rkey, rid, meta, ctype, url)
        except EVError:
            raise
        except Exception as e:      # 디스크·백신 잠금·경로 길이·깨진 메일 등: 이 항목만 실패로 남기고 계속
            raise FlowItemError('보관함에 저장하지 못했습니다: %s' % e)
        if out_path:
            try:
                written = write_unique(out_path, data)
            except (IOError, OSError) as e:
                raise FlowItemError('내보낼 폴더에 쓰지 못했습니다(%s): %s' % (out_path, e))
            if written:
                self.log('  → 파일: %s' % written)
        for tr in item.track:
            tr['saved'] = True
        if is_new:
            self.stats['saved'] += 1
            subj = (info or {}).get('subject') or ''
            self.log('  ✓ 저장: %s' % (subj[:80] or rid or url))
        else:
            self.stats['dup'] += 1
            self.log('  · 이미 보관함에 있는 내용입니다(같은 파일): %s' % (rid or url))
        yield item.derive(node['id'], OrderedDict([('mail_id', str(mid)), ('new', '1' if is_new else '0')]))


# ---------------------------------------------------------------- 요청 붙여 넣기 → 파라미터와 넣을 값 어림잡기

def _ancestors(flow, nid):
    parent = {}
    for e in flow.get('edges') or []:      # [앞, 뒤] 또는 조건 분기면 [앞, 뒤, 'true'|'false']
        parent.setdefault(e[1], e[0])
    out, cur, guard = [], parent.get(nid), 0
    while cur and guard < 200:
        out.append(cur)
        cur = parent.get(cur)
        guard += 1
    return out


def _item_ref_for_path(p, nid, splits):
    """목록 응답의 JSON 경로(data.list.3.mailId)를 그 배열을 나누는 항목 추출 노드의 항목 값({{n2:mailId}})으로.
    splits: [(분할 노드 id, 나누는 요청 노드 id, 배열 경로)]"""
    segs = p.split('.')
    for i, s in enumerate(segs):
        if s.isdigit():
            arr, field = '.'.join(segs[:i]), '.'.join(segs[i + 1:])
            for sid, req, path in splits or []:
                if req == nid and (path or '') == arr and field:
                    return sid, field
            return None
    return None


def _bind_from_samples(key, v, ups, splits=None):
    """파라미터 값 v가 이전 노드들의 시험 결과 어디에서 왔는지 찾아 넣을 값({{...}})을 어림잡는다."""
    if v in ('', None):
        return None
    # 이전 요청에 넣은 값과 같으면 그 파라미터를 따라가게(목록을 받은 편지함으로 내려받기 등).
    # 짧은 숫자(boxId=1)는 우연히 같을 수 있어 파라미터 이름까지 같을 때만
    name = slot_name(key) or ''
    for nid, sm in ups:
        if sm.get('kind') == 'resp':
            for code, uv in (sm.get('used') or {}).items():
                cp = code.split('|')
                same_name = bool(name) and len(cp) > 1 and cp[1].split('.')[-1] == name
                if uv == v and (len(v) >= 3 or not v.isdigit() or same_name):
                    return {'expr': '{{%s:slot:%s}}' % (nid, code),
                            'why': '%s 요청의 %s에 넣은 값과 같음(그 값을 따라감)' % (nid, code)}
    for nid, sm in ups:
        if sm.get('kind') == 'items' and sm.get('rows'):
            cols = [(f, [r.get(f, '') for r in sm['rows']]) for f in sm.get('fields') or [] if not f.startswith('_')]
            r = suggest_download_role(key, v, cols, {'type': 'json'}, '')
            if r.get('role') == 'item':
                return {'expr': (r.get('pre') or '') + '{{%s:%s}}' % (nid, r['field']) + (r.get('post') or ''),
                        'why': '%s의 "%s" 값과 같음' % (nid, r['field'])}
        elif sm.get('kind') == 'resp' and len(v) >= 6:
            if sm.get('json'):
                try:
                    obj = json.loads(sm.get('jtext') or sm.get('text') or '')
                except Exception:
                    obj = None
                for p, x in json_leaves(obj) if obj is not None else []:
                    if to_scalar_str(x) == v:
                        it = _item_ref_for_path(p, nid, splits)
                        if it:
                            # 목록의 한 자리(list.3.mailId)에 묶으면 모든 항목이 같은 메일을 받는다 → 분할 노드의 항목 값으로
                            return {'expr': '{{%s:%s}}' % it, 'why': '%s 목록의 "%s" 값과 같음(항목마다 바뀜)' % it}
                        return {'expr': '{{%s:json:%s}}' % (nid, p), 'why': '%s 응답의 %s 값과 같음' % (nid, p)
                                + (' — 목록의 한 항목에 고정됩니다. 항목마다 바꾸려면 사이에 항목 추출을 두세요'
                                   if re.search(r'(^|\.)\d+(\.|$)', p) else '')}
            for hk, hv in sm.get('headers') or []:
                if hk.lower() == 'set-cookie':
                    n, sep, val = hv.split(';', 1)[0].partition('=')
                    if sep and val.strip() == v:
                        return {'expr': '{{%s:cookie:%s}}' % (nid, n.strip()), 'why': '%s 응답이 심은 쿠키 %s' % (nid, n.strip())}
                elif hv == v:
                    return {'expr': '{{%s:header:%s}}' % (nid, hk), 'why': '%s 응답 헤더 %s' % (nid, hk)}
            text = sm.get('text') or ''
            if v in text and not sm.get('json'):
                got = derive_regex([(text, v)])
                if got:
                    return {'expr': '', 'why': '%s 응답 글 안에 있는 값입니다. 그 사이에 "항목 추출"(정규식)을 두고 이으세요' % nid}
    return None


def flow_read_request(app, flow, nid, raw, base=''):
    """요청 노드에 붙여 넣은 원문을 읽어 파라미터와 넣을 값을 어림잡는다. 로그인 쿠키는 이 프로젝트의 세션으로."""
    if not (base or '').strip():
        # Burp 원문에는 http/https가 없다. 같은 서버를 http로 적어 둔 다른 노드가 있으면 그것을 따른다
        mh = re.search(r'(?im)^host:\s*(\S+)', raw or '')
        for o in ((flow.get('nodes') or []) if mh else []):
            b = (o.get('base') or '').strip()
            if (o.get('id') != nid and o.get('type') == 'request' and b.lower().startswith('http://')
                    and urllib.parse.urlsplit(b).netloc.lower() == mh.group(1).lower()):
                base = b
                break
    raw2, refs, url_expr = split_raw_refs(raw)
    ex = exch_from_text(raw2, (base or '').strip())
    login = has_login(ex)
    fid = flow.get('id', '')
    if login:
        app.flows.session(fid, ex.host).load_exchange(ex)
    samples = app.flows.samples.get(fid) or {}
    anc = _ancestors(flow, nid)
    ups = [(a, samples[a]) for a in anc if a in samples]
    byid = dict((str(n.get('id')), n) for n in flow.get('nodes') or [])
    splits = []
    for a in anc:
        sn = byid.get(a) or {}
        if sn.get('type') == 'split' and (sn.get('mode') or 'json') == 'json':
            src = sn.get('source') or next((b for b in _ancestors(flow, a) if (byid.get(b) or {}).get('type') == 'request'), '')
            splits.append((a, src, sn.get('path') or ''))
    under_split = any((byid.get(a) or {}).get('type') == 'split' for a in anc)
    slots = req_slots(ex)
    rows, taken_page = [], False
    for key, v in slots.items():
        if key[0] == 'path' and v == '':
            continue
        if refs and _RAWTOK_RE.search(v or ''):
            vv = join_raw_refs(v, refs)
            rows.append(OrderedDict([('code', slot_code(key)), ('label', slot_label(key)), ('name', slot_name(key)),
                                     ('value', vv), ('cfg', OrderedDict([('src', 'expr'), ('expr', vv)])),
                                     ('why', '원문에 직접 적은 참조 — 보낼 때마다 채웁니다')]))
            continue
        sug = suggest_list_role(key, v, slots)
        role = sug['role']
        bind = _bind_from_samples(key, v, ups, splits) if role not in ('page', 'offset') else None
        cfg, why = OrderedDict([('src', 'keep')]), ''
        if bind and bind['expr']:
            cfg, why = OrderedDict([('src', 'expr'), ('expr', bind['expr'])]), bind['why']
        elif role in ('page', 'offset') and not taken_page:
            cfg = OrderedDict([('src', role), ('start', sug.get('start', 1)), ('step', sug.get('step', 1))])
            why, taken_page = '이름이 페이지 번호처럼 생김', True
        elif role == 'folder' and under_split:
            # 항목 추출 뒤(메일 다운로드 등)의 편지함 값은 목록을 받은 편지함을 따라가야 한다. 여기서 따로 돌리면 안 됨
            why = ('편지함 값처럼 생겼습니다. 항목 추출 뒤라 따로 돌리지 않고 그대로 둡니다 — 목록 요청의 편지함을 따라가게 하려면 '
                   '"항목 값"에서 목록 요청의 편지함 값을 고르세요')
        elif role == 'folder':
            cfg, why = OrderedDict([('src', 'list'), ('values', v)]), '이름이 편지함·폴더처럼 생김. 여러 값을 쉼표로 적으면 차례로 보냅니다'
        elif role in ('now_ms', 'now_s', 'session'):
            cfg = OrderedDict([('src', role)])
            why = '요청 시각처럼 생김' if role != 'session' else '로그인마다 바뀌는 토큰처럼 생김'
        elif bind:
            why = bind['why']
        rows.append(OrderedDict([('code', slot_code(key)), ('label', slot_label(key)), ('name', slot_name(key)),
                                 ('value', v), ('cfg', cfg), ('why', why)]))
    inline = [r for r in refs if not any(r in (x['value'] or '') for x in rows)]
    if url_expr:
        inline.insert(0, url_expr)
    return OrderedDict([('raw', raw_with_refs(ex, refs, url_expr, mask=True)), ('base', ex.base), ('host', ex.host),
                        ('method', ex.method), ('path', join_raw_refs(ex.path, refs)), ('login', login), ('slots', rows),
                        ('inline', inline),
                        ('session', app.flows.session(fid, ex.host).summary())])


def flow_derive(app, flow, nid, values, at=None):
    """요청 노드의 시험 응답에서 고른 값(1~2개)으로 그 값들을 잡는 정규식을 만든다."""
    sm = (app.flows.samples.get(flow.get('id', '')) or {}).get(nid) or {}
    text = sm.get('text') or ''
    values = [v for v in values or [] if v]
    if not text or not values:
        raise EVError('먼저 이전 요청 노드를 테스트해 보고, 그 응답에서 값을 골라 주세요.')
    miss = [v for v in values if v not in text]
    if miss:
        raise EVError('응답에 이 값이 없습니다: %s' % ', '.join(miss))
    at = at if isinstance(at, int) and len(values) == 1 else None
    got = derive_regex([(text, v) for v in values[:2]], at=at)
    if not got and at is not None:
        got = derive_regex([(text, v) for v in values[:2]])
    if not got:
        raise EVError('그 값을 잡아내는 규칙을 만들지 못했습니다. 다른 값을 골라 보거나 정규식을 직접 적어 주세요.')
    pat, n, q = got
    return {'pattern': pat, 'count': n, 'quality': q}


def flow_say(app, flow, nid, text):
    """'키를 글로 적기': 요청 노드의 시험 응답에서 적은 글과 맞는 배열·필드(또는 정규식)를 찾는다."""
    sm = (app.flows.samples.get(flow.get('id', '')) or {}).get(nid) or {}
    if sm.get('kind') != 'resp':
        raise EVError('먼저 이전 요청 노드를 테스트해 보세요.')
    body = ((sm.get('jtext') if sm.get('json') else '') or sm.get('text') or '').encode('utf-8')
    ct = ('application/json' if sm.get('json') else (sm.get('ctype') or 'text/html')) + '; charset=utf-8'
    ex = Exch(0, sm.get('method') or 'GET', sm.get('url') or '', [], b'', sm.get('status') or 200,
              [('Content-Type', ct)], body)
    said = choice_from_words(ex, text)
    ch = said['choice']
    if ch.get('type') == 'regex' and not ch.get('id') and ch.get('samples'):
        got = derive_regex([(ex.text(), s) for s in ch['samples'][:2]])
        if not got:
            raise EVError('그 값을 잡아내는 규칙을 만들지 못했습니다.')
        ch = {'type': 'regex', 'id': got[0]}
    return {'choice': ch, 'word': said['word'], 'how': said['how'], 'others': said['others']}


# ---------------------------------------------------------------- 프로젝트 보관(파일)·세션·예약 실행

def new_flow_id():
    return 'f' + hashlib.sha1(('%s-%s' % (time.time(), random.random())).encode('ascii')).hexdigest()[:10]


_SCHED_MAX = {'min': 1439, 'hour': 23, 'day': 365}       # 작업 스케줄러(/MO)가 받는 범위


def normalize_schedule(sc):
    """예약 실행: every 간격, unit 분(min)·시간(hour)·일(day), 일 단위면 at(HH:MM)에."""
    sc = sc if isinstance(sc, dict) else {}
    unit = sc.get('unit') if sc.get('unit') in SCHED_UNITS else 'min'
    try:
        every = max(1, min(_SCHED_MAX[unit], int(sc.get('every') or 60)))
    except (TypeError, ValueError):
        every = 60 if unit == 'min' else 1
    at = str(sc.get('at') or '09:00').strip()
    m = re.match(r'^(\d{1,2}):(\d{2})$', at)
    at = '%02d:%02d' % (int(m.group(1)), int(m.group(2))) if m and int(m.group(1)) < 24 and int(m.group(2)) < 60 else '09:00'
    return OrderedDict([('on', bool(sc.get('on'))), ('every', every), ('unit', unit), ('at', at)])


def schedule_sig(sc):
    return '%s%s%s' % (sc.get('every'), sc.get('unit', 'min'), '@' + sc.get('at', '') if sc.get('unit') == 'day' else '')


def schedule_next(sc, now=None):
    """지금(또는 방금 돌린 때) 다음에 돌 시각."""
    now = now or time.time()
    unit, every = sc.get('unit', 'min'), int(sc.get('every') or 1)
    if unit != 'day':
        return now + every * SCHED_UNITS.get(unit, 60)
    hh, mm = [int(x) for x in (sc.get('at') or '09:00').split(':')]
    base = now + (every - 1) * 86400
    lt = time.localtime(base)
    t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hh, mm, 0, 0, 0, -1))
    if t <= base:
        lt = time.localtime(t + 86400 + 3600)       # 다음 날(서머타임이 있어도 날짜가 넘어가게)
        t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hh, mm, 0, 0, 0, -1))
    return t


def schedule_text(sc):
    unit = sc.get('unit', 'min')
    if unit == 'day':
        return ('매일' if sc['every'] == 1 else '%d일마다' % sc['every']) + ' ' + sc.get('at', '09:00')
    return '%d%s마다' % (sc['every'], {'min': '분', 'hour': '시간'}[unit])


def normalize_flow(f):
    """화면에서 온 프로젝트를 검사하고 저장할 모양으로."""
    if not isinstance(f, dict):
        raise EVError('프로젝트 형식이 아닙니다.')
    out = OrderedDict()
    fid = f.get('id') or new_flow_id()
    if not _FLOW_ID_RE.match(fid):
        raise EVError('프로젝트 id가 잘못됐습니다: %s' % fid)
    out['id'] = fid
    out['name'] = (str(f.get('name') or '')).strip()[:80] or '새 프로젝트'
    nodes, ids = [], set()
    for n in f.get('nodes') or []:
        if not isinstance(n, dict):
            continue
        t, nid = n.get('type'), str(n.get('id') or '')
        if t not in FLOW_TYPES:
            raise EVError('알 수 없는 노드 종류: %s' % t)
        if not _NODE_ID_RE.match(nid) or nid in ids:
            raise EVError('노드 id가 잘못됐거나 겹칩니다: %s' % nid)
        ids.add(nid)
        m = OrderedDict([('id', nid), ('type', t), ('name', str(n.get('name') or FLOW_TYPES[t])[:60])])
        if OLD_TYPE_NAMES.get(t) == m['name']:
            m['name'] = FLOW_TYPES[t]       # 예전 기본 이름(붙여 넣은 옛 노드 등)
        try:
            m['x'], m['y'] = int(n.get('x') or 0), int(n.get('y') or 0)
        except (TypeError, ValueError):
            m['x'], m['y'] = 0, 0
        for k, v in n.items():
            if k not in m:
                m[k] = v
        if t == 'request' and m.get('raw'):
            # 요청 원문은 쿠키 줄을 빼고 세션에 묶인 헤더 값은 가려 둔다(쿠키는 세션에만)
            try:
                raw2, refs, url_expr = split_raw_refs(m['raw'])
                ex = exch_from_text(raw2, (m.get('base') or '').strip())
                if has_login(ex):
                    m['raw'] = raw_with_refs(ex, refs, url_expr, mask=True)
            except EVError:
                pass
        if 'off' in m:
            if m['off']:
                m['off'] = True
            else:
                m.pop('off')
        if t == 'note':
            m['text'] = str(m.get('text') or '')[:4000]
        nodes.append(m)
    out['nodes'] = nodes
    types = dict((n['id'], n['type']) for n in nodes)
    edges, has_parent = [], set()
    for e in f.get('edges') or []:
        if isinstance(e, (list, tuple)) and len(e) in (2, 3):
            a, b = str(e[0]), str(e[1])
            if a in ids and b in ids and a != b and b not in has_parent and 'note' not in (types[a], types[b]):
                if types[a] == 'if':
                    edges.append([a, b, e[2] if len(e) == 3 and e[2] in IF_PORTS else 'true'])
                else:
                    edges.append([a, b])
                has_parent.add(b)
    out['edges'] = edges
    http_ = OrderedDict(FLOW_HTTP_DEFAULT)
    http_.update((k, v) for k, v in (f.get('http') or {}).items() if k in FLOW_HTTP_DEFAULT)
    out['http'] = http_
    out['schedule'] = normalize_schedule(f.get('schedule'))
    if f.get('key_prefix') is not None:
        out['key_prefix'] = str(f['key_prefix'])
    if isinstance(f.get('login_markers'), list):
        out['login_markers'] = [str(x) for x in f['login_markers'] if str(x).strip()]
    out['next_id'] = max([int(n['id'][1:]) for n in nodes] + [int(f.get('next_id') or 0)])
    try:
        out['rev'] = max(0, int(f.get('rev') or 0))
    except (TypeError, ValueError):
        out['rev'] = 0
    return out


class RunLock(object):
    """보관함 하나에서 프로젝트 실행은 한 번에 하나만. 화면·작업 스케줄러·명령줄이 서로 다른 프로세스여도 막는다
    (같은 메일을 둘이 동시에 받거나 DB·임시 파일이 부딪치지 않게)."""

    def __init__(self, data_dir):
        self.path = os.path.join(data_dir, 'run.lock')
        self.fp = None

    def acquire(self, what):
        fp = open(self.path, 'a+b')
        try:
            if os.name == 'nt':
                import msvcrt
                fp.seek(0)
                msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (IOError, OSError):
            fp.close()
            info = ''
            try:
                with io.open(self.path + '.info', encoding='utf-8') as f:
                    info = f.read().strip()
            except (IOError, OSError):
                pass
            raise RunBusy('다른 곳(작업 스케줄러, 명령줄 또는 다른 창)에서 이 보관함의 프로젝트가 실행 중이라 이번 실행은 '
                          '건너뜁니다%s.' % ((' — ' + info) if info else ''))
        self.fp = fp
        try:
            with io.open(self.path + '.info', 'w', encoding='utf-8') as f:
                f.write('%s, %s 시작, pid %d' % (what, now_str(), os.getpid()))
        except (IOError, OSError):
            pass

    def free(self):
        """지금 아무도(이 프로세스의 다른 실행도) 잡고 있지 않으면 True. 잠깐 잡았다 바로 놓는다."""
        try:
            fp = open(self.path, 'a+b')
        except (IOError, OSError):
            return False
        try:
            if os.name == 'nt':
                import msvcrt
                fp.seek(0)
                msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
                fp.seek(0)
                msvcrt.locking(fp.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
            return True
        except (IOError, OSError):
            return False
        finally:
            fp.close()

    def release(self):
        if self.fp is None:
            return
        try:
            if os.name == 'nt':
                import msvcrt
                self.fp.seek(0)
                msvcrt.locking(self.fp.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fp.fileno(), fcntl.LOCK_UN)
        except (IOError, OSError):
            pass
        self.fp.close()
        self.fp = None


_ENV_LINE_RE = re.compile(r'^(?:export\s+)?(EMLVAULT_COOKIE|EMLVAULT_HEADER)(?:@([^\s=]*))?\s*=\s?(.*)$')


def flow_hosts(flow):
    """프로젝트의 HTTP 요청 노드들이 보내는 서버(호스트) 이름들."""
    out = []
    for n in (flow or {}).get('nodes') or []:
        if n.get('type') != 'request':
            continue
        raw, base = n.get('raw') or '', n.get('base') or ''
        m = (re.search(r'(?im)^host:\s*(\S+)', raw) or re.match(r'(?i)^https?://([^/\s]+)', base)
             or re.search(r'''(?i)https?://([^/\s'"]+)''', raw))
        if m and m.group(1).lower() not in out:
            out.append(m.group(1).lower())
    return out


class EnvLogin(object):
    """.env 파일에 적은 로그인 쿠키·헤더(암호화하지 않은 글 파일).

    프로그램 폴더와 보관함 폴더의 .env 를 읽는다(둘 다 있으면 보관함 폴더 것이 이긴다). 파일이 바뀌면 다시 읽는다.
        EMLVAULT_COOKIE@mail.company.com=SSOTOKEN=abc; JSESSIONID=def   그 서버에만
        EMLVAULT_COOKIE@.company.com=SSOTOKEN=abc                        company.com과 그 아래 서버 모두
        EMLVAULT_HEADER@mail.company.com=X-CSRF-TOKEN: abc               헤더 한 줄
    서버 이름 없이 적은 줄은 쓰지 않는다(다른 사이트로 회사 쿠키가 새지 않게).
    세션에 넣는 때: .env가 세션보다 나중에 바뀌었을 때(세션 탭에 더 새로 붙여 넣은 값이 있으면 그것이 이긴다)."""

    def __init__(self, paths, write_path):
        seen = []
        for p in paths:
            if p and os.path.abspath(p) not in seen:
                seen.append(os.path.abspath(p))
        self.paths = seen
        self.write_path = os.path.abspath(write_path)
        self._sig = None
        self.entries = []       # [{'host', 'cookies': OrderedDict, 'headers': OrderedDict, 'files': []}]
        self.problems = []
        self.files = []
        self.mtime = ''
        self.lock = threading.Lock()

    def _stat(self):
        out = []
        for p in self.paths:
            try:
                st = os.stat(p)
            except OSError:
                continue
            out.append((p, st.st_mtime, st.st_size))
        return tuple(out)

    def load(self):
        sig = self._stat()
        with self.lock:
            if sig == self._sig:
                return self
            byhost, problems, files, mtime = OrderedDict(), [], [], ''
            for p, mt, _ in sig:
                try:
                    with open(p, 'rb') as fp:
                        data = fp.read()
                except (IOError, OSError) as e:
                    problems.append('%s을(를) 읽지 못했습니다: %s' % (p, e))
                    continue
                try:
                    text = data.decode('utf-8-sig')
                except UnicodeDecodeError:
                    text = data.decode('cp949', 'replace')
                files.append(p)
                mtime = max(mtime, time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(mt)))
                for no, line in enumerate(text.splitlines(), 1):
                    m = _ENV_LINE_RE.match(line.strip())
                    if not m:
                        continue        # 주석, 빈 줄, 다른 프로그램의 값
                    kind, host, val = m.group(1), (m.group(2) or '').strip().lower(), m.group(3).strip()
                    if len(val) >= 2 and val[0] == val[-1] and val[0] in '"\'':
                        val = val[1:-1]
                    where = '%s %d번째 줄' % (os.path.basename(p), no)
                    if not host:
                        problems.append('%s: 서버 이름이 없어 쓰지 않습니다. %s@서버주소=… 처럼 적어 주세요'
                                        '(다른 사이트로 쿠키가 새지 않게 서버를 정해 둡니다).' % (where, kind))
                        continue
                    e = byhost.setdefault(host, OrderedDict([('host', host), ('cookies', OrderedDict()),
                                                             ('headers', OrderedDict()), ('files', [])]))
                    if kind == 'EMLVAULT_COOKIE':
                        ck = cookies_of([('Cookie', val)])
                        if not ck:
                            problems.append('%s: 쿠키를 읽지 못했습니다. 이름=값; 이름=값 꼴로 적어 주세요.' % where)
                            continue
                        e['cookies'].update(ck)
                    else:
                        name, sep, hv = val.partition(':')
                        if not sep or not name.strip() or not re.match(r'^[\w-]+$', name.strip()):
                            problems.append('%s: 헤더를 읽지 못했습니다. 이름: 값 꼴로 적어 주세요.' % where)
                            continue
                        e['headers'][name.strip().lower()] = hv.strip()
                    if p not in e['files']:
                        e['files'].append(p)
            self._sig, self.entries, self.problems, self.files, self.mtime = sig, list(byhost.values()), problems, files, mtime
        return self

    @staticmethod
    def matches(pat, host):
        h = (host or '').lower()
        bare = re.sub(r':\d+$', '', h)
        if pat.startswith('.'):
            return bare == pat[1:] or bare.endswith(pat)
        return h == pat if re.search(r':\d+$', pat) else bare == pat

    def for_host(self, host):
        self.load()
        cookies, headers = OrderedDict(), OrderedDict()
        # 넓게 적은 것(.company.com)을 먼저, 서버를 콕 집은 것이 나중에 덮어쓴다
        for e in sorted(self.entries, key=lambda e: (not e['host'].startswith('.'), len(e['host']))):
            if self.matches(e['host'], host):
                cookies.update(e['cookies'])
                headers.update(e['headers'])
        return cookies, headers

    def apply(self, s, host):
        """세션에 .env 값을 넣는다. .env가 바뀌지 않았거나, 세션 쪽이 더 새로 붙여 넣은 것이면 그대로 둔다."""
        self.load()
        if s.env_sig == self._sig:
            return False
        s.env_sig = self._sig
        ck, hd = self.for_host(host)
        if not ck and not hd:
            return False
        if s.is_set() and (s.updated or '') >= self.mtime:
            return False
        with s.lock:
            s.cookies.update(ck)
            s.headers.update(hd)
            s.updated = max(s.updated or '', self.mtime)
            s.dead = False
            s.env_names = list(ck.keys()) + list(hd.keys())
        return True

    def newer_for(self, hosts, since):
        """since 뒤에 고친 .env에 이 서버들의 값이 있는지(세션이 만료된 프로젝트를 다시 돌려도 되는지)."""
        self.load()
        return bool(self.mtime > (since or '') and any(self.for_host(h)[0] or self.for_host(h)[1] for h in hosts))

    def info(self, hosts):
        self.load()
        rows = []
        for e in self.entries:
            rows.append(OrderedDict([('host', e['host']), ('cookies', list(e['cookies'].keys())),
                                     ('headers', list(e['headers'].keys())),
                                     ('used', [h for h in hosts if self.matches(e['host'], h)]),
                                     ('files', e['files'])]))
        return OrderedDict([('files', list(self.files)), ('read', list(self.paths)), ('write_to', self.write_path),
                            ('mtime', self.mtime), ('entries', rows), ('problems', list(self.problems))])

    def write(self, values):
        """values: {호스트: (쿠키 OrderedDict, 헤더 OrderedDict)}. 그 서버의 줄만 새 값으로 바꾸고 다른 줄은 그대로 둔다."""
        p = self.write_path
        old = []
        if os.path.isfile(p):
            with open(p, 'rb') as fp:
                data = fp.read()
            try:
                old = data.decode('utf-8-sig').splitlines()
            except UnicodeDecodeError:
                old = data.decode('cp949', 'replace').splitlines()
        hosts = set(h.lower() for h in values)
        keep = []
        for line in old:
            m = _ENV_LINE_RE.match(line.strip())
            if m and (m.group(2) or '').strip().lower() in hosts:
                continue
            keep.append(line)
        if not keep:
            keep = ['# EML 보관함 로그인 값(암호화하지 않은 글 파일입니다. 남에게 주거나 공유 폴더에 두지 마세요).',
                    '# EMLVAULT_COOKIE@서버=이름=값; 이름=값   /   EMLVAULT_HEADER@서버=헤더이름: 값']
        while keep and not keep[-1].strip():
            keep.pop()
        for h in sorted(values):
            ck, hd = values[h]
            if ck:
                keep.append('EMLVAULT_COOKIE@%s=%s' % (h, '; '.join('%s=%s' % kv for kv in ck.items())))
            for k, v in hd.items():
                keep.append('EMLVAULT_HEADER@%s=%s: %s' % (h, k, v))
        d = os.path.dirname(p)
        if d and not os.path.isdir(d):
            os.makedirs(d)
        with io.open(p + '.tmp', 'w', encoding='utf-8') as fp:
            fp.write('\n'.join(keep) + '\n')
        try:
            os.chmod(p + '.tmp', 0o600)
        except OSError:
            pass
        os.replace(p + '.tmp', p)
        self._sig = None
        return p


class FlowBook(object):
    """프로젝트 파일들(보관함 폴더/flows), 프로젝트마다의 세션(호스트별), 시험 결과, 예약 실행."""

    def __init__(self, app):
        self.app = app
        self.dir = os.path.join(app.data_dir, 'flows')
        if not os.path.isdir(self.dir):
            os.makedirs(self.dir)
        self.lock = threading.RLock()
        self.sess = {}          # 프로젝트 id -> {호스트: Session}
        self.samples = {}       # 프로젝트 id -> {노드 id: 시험 결과}
        self.bodies = {}        # 프로젝트 id -> {요청 노드 id: (테스트 응답 본문, 파일 이름, 형식)}
        self.notes = {}         # 프로젝트 id -> 세션 파일을 못 읽은 까닭
        self._sched = None
        prog = os.path.dirname(os.path.abspath(sys.argv[0] or '.'))
        denv = os.path.join(app.data_dir, '.env')
        self.env = EnvLogin([os.path.join(prog, '.env'), denv], denv)
        self.ws = WsLogin(os.path.join(app.data_dir, 'login_ws.json'))
        self._postponed = set()     # 고치는 중이라 예약 실행을 미룬 프로젝트(알림은 한 번만)

    # ---- 파일

    def edit_age(self, fid, now=None):
        """프로젝트 파일을 마지막으로 저장한 뒤 지난 초(화면은 고치는 동안 0.7초마다 저장한다)."""
        try:
            return (now or time.time()) - os.path.getmtime(self._path(fid))
        except (OSError, ValueError):
            return float('inf')

    def _path(self, fid, ext='.json'):
        if not _FLOW_ID_RE.match(fid or ''):
            raise EVError('프로젝트 id가 잘못됐습니다: %s' % fid)
        return os.path.join(self.dir, fid + ext)

    def list(self):
        out = []
        for name in sorted(os.listdir(self.dir)):
            if name.endswith('.json') and _FLOW_ID_RE.match(name[:-5]):
                try:
                    out.append(self.get(name[:-5]))
                except EVError:
                    pass
        out.sort(key=lambda f: f.get('name', ''))
        return out

    def get(self, fid):
        p = self._path(fid)
        if not os.path.isfile(p):
            raise EVError('프로젝트가 없습니다: %s' % fid)
        try:
            with io.open(p, 'r', encoding='utf-8') as fp:
                f = json.load(fp, object_pairs_hook=OrderedDict)
        except ValueError as e:
            raise EVError('프로젝트 파일을 읽지 못했습니다(%s): %s' % (fid, e))
        f['schedule'] = normalize_schedule(f.get('schedule'))     # 예전 파일(분 단위만)도 같은 꼴로
        return migrate_node_names(f)

    def find(self, name_or_id):
        if _FLOW_ID_RE.match(name_or_id or '') and os.path.isfile(self._path(name_or_id)):
            return self.get(name_or_id)
        hits = [f for f in self.list() if f.get('name') == name_or_id]
        if not hits:
            raise EVError('"%s" 프로젝트가 없습니다. 있는 프로젝트: %s' % (
                name_or_id, ', '.join(f['name'] for f in self.list()) or '(없음)'))
        if len(hits) > 1:
            raise EVError('같은 이름의 프로젝트가 여럿입니다. id로 골라 주세요: %s' % ', '.join(f['id'] for f in hits))
        return hits[0]

    def _read_raw(self, fid):
        p = self._path(fid)
        if not os.path.isfile(p):
            return None
        try:
            with io.open(p, 'r', encoding='utf-8') as fp:
                return json.load(fp, object_pairs_hook=OrderedDict)
        except (ValueError, IOError, OSError):
            return None

    def save(self, flow, check=False, keep=False):
        """check: 화면에서 고친 것을 저장할 때. 그사이 다른 창(또는 다른 곳)에서 저장했으면 덮어쓰지 않고 FlowConflict.
        저장하기 전 모양은 이전 버전으로 남긴다(VERSION_GAP초에 한 번, keep이면 늘)."""
        f = normalize_flow(flow)
        with self.lock:
            p = self._path(f['id'])
            cur = self._read_raw(f['id'])
            cur_rev = int((cur or {}).get('rev') or 0) if cur is not None else 0
            if check and cur is not None and f['rev'] != cur_rev:
                raise FlowConflict(cur)
            if cur is not None:
                self._keep_version(f['id'], cur, always=keep)
                f['rev'] = cur_rev + 1
            else:
                f['rev'] = max(1, f['rev'])
            tmp = p + '.tmp'
            with io.open(tmp, 'w', encoding='utf-8') as fp:
                fp.write(json.dumps(f, ensure_ascii=False, indent=1))
            os.replace(tmp, p)
        st = self.state(f['id'])
        sc = f['schedule']
        if not sc['on'] and st.get('next_at'):
            st['next_at'] = ''
            self.set_state(f['id'], st)
        elif sc['on'] and (not st.get('next_at') or st.get('sched') != schedule_sig(sc)):
            st['next_at'] = _ts_str(schedule_next(sc))
            st['sched'] = schedule_sig(sc)
            st.pop('every', None)
            self.set_state(f['id'], st)
        return f

    def new(self, name='새 프로젝트'):
        return self.save({'name': name, 'nodes': [], 'edges': []})

    # ---- 이전 버전(저장하기 전 모양을 VERSION_MAX개까지)

    def _load_versions(self, fid):
        p = self._path(fid, '.versions')
        if not os.path.isfile(p):
            return []
        try:
            with io.open(p, 'r', encoding='utf-8') as fp:
                vs = json.load(fp, object_pairs_hook=OrderedDict)
            return vs if isinstance(vs, list) else []
        except (ValueError, IOError, OSError):
            return []

    def _keep_version(self, fid, cur, always=False):
        vs = self._load_versions(fid)
        now = time.time()
        if vs and not always and now - float(vs[-1].get('t') or 0) < VERSION_GAP:
            return
        body = json.dumps(cur, ensure_ascii=False, sort_keys=True)
        if vs and json.dumps(vs[-1].get('flow'), ensure_ascii=False, sort_keys=True) == body:
            return              # 바로 앞 버전과 똑같으면 또 남기지 않는다
        try:
            at = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(os.path.getmtime(self._path(fid))))
        except OSError:
            at = now_str()
        vs.append(OrderedDict([('t', now), ('at', at), ('rev', int(cur.get('rev') or 0)), ('name', cur.get('name') or ''),
                               ('nodes', len(cur.get('nodes') or [])), ('edges', len(cur.get('edges') or [])), ('flow', cur)]))
        vs = vs[-VERSION_MAX:]
        p = self._path(fid, '.versions')
        with io.open(p + '.tmp', 'w', encoding='utf-8') as fp:
            fp.write(json.dumps(vs, ensure_ascii=False))
        os.replace(p + '.tmp', p)

    def versions(self, fid):
        self.get(fid)
        out = []
        for v in reversed(self._load_versions(fid)):
            f = v.get('flow') or {}
            out.append(OrderedDict([('t', v.get('t')), ('at', v.get('at')), ('name', v.get('name')), ('nodes', v.get('nodes')),
                                    ('edges', v.get('edges')),
                                    ('types', [n.get('id', '') + ' ' + (n.get('name') or '') for n in (f.get('nodes') or [])][:12])]))
        return out

    def restore(self, fid, t):
        """이전 버전으로 되돌린다. 지금 모양도 이전 버전으로 남기므로 다시 되돌릴 수 있다."""
        with self.lock:
            cur = self._read_raw(fid)
            if cur is None:
                raise EVError('프로젝트가 없습니다: %s' % fid)
            hit = [v for v in self._load_versions(fid) if str(v.get('t')) == str(t)]
            if not hit:
                raise EVError('그 버전을 찾지 못했습니다. 이전 버전 목록을 새로 고쳐 주세요.')
            f = OrderedDict(hit[-1].get('flow') or {})
            f['id'] = fid
            f['rev'] = int(cur.get('rev') or 0)
            if cur.get('key_prefix') is not None:
                f['key_prefix'] = cur['key_prefix']     # 수집 이력은 늘 같은 키로 이어 간다
            return self.save(f, keep=True)

    def delete(self, fid):
        """지우지 않고 flows/_deleted 로 옮긴다."""
        p = self._path(fid)
        if not os.path.isfile(p):
            raise EVError('프로젝트가 없습니다: %s' % fid)
        dd = os.path.join(self.dir, '_deleted')
        if not os.path.isdir(dd):
            os.makedirs(dd)
        stamp = time.strftime('%Y%m%d-%H%M%S')
        for ext in ('.json', '.session', '.compare', '.versions'):
            src = self._path(fid, ext)
            if os.path.isfile(src):
                os.replace(src, os.path.join(dd, '%s-%s%s' % (fid, stamp, ext)))
        self.sess.pop(fid, None)
        self.samples.pop(fid, None)
        return dd

    # ---- 상태(마지막 실행·다음 실행)

    def state(self, fid):
        try:
            st = json.loads(self.app.store.kv_get('flowstate:' + fid) or '{}', object_pairs_hook=OrderedDict)
        except ValueError:
            return OrderedDict()
        if st.get('state') == 'running' and not self.app.job.running() and RunLock(self.app.store.dir).free():
            # '실행 중'인데 아무도 실행 잠금을 잡고 있지 않다 = 창을 닫았거나 PC가 꺼져 중간에 끊긴 실행
            st.update(state='error', need_full=True,
                      message='실행이 중간에 끊겼습니다(창을 닫았거나 PC가 꺼졌을 수 있습니다). '
                              '다음 실행은 전체 확인 후 수집으로 빠진 것을 채웁니다.')
            self.set_state(fid, st)
        return st

    def _fresh_session(self, fid, since, flow=None):
        """세션이 만료된 뒤(since) 새로 붙여 넣은 세션이나, 그 서버 값을 새로 적은 .env가 있는지."""
        if any(s.is_set() and (s.updated or '') > (since or '') for s in self.hosts(fid).values()):
            return True
        return self.env.newer_for(flow_hosts(flow) if flow else list(self.hosts(fid)), since)

    def set_state(self, fid, st):
        self.app.store.kv_set('flowstate:' + fid, json.dumps(st, ensure_ascii=False))

    # ---- 세션(프로젝트마다, 호스트마다)

    def hosts(self, fid):
        with self.lock:
            if fid not in self.sess:
                self.sess[fid] = OrderedDict()
                self._load_sessions(fid)
            hs = self.sess[fid]
        for h, s in list(hs.items()):
            self.env.apply(s, h)
        return hs

    def session(self, fid, host):
        host = (host or '').lower()     # 웹소켓·.env는 소문자 호스트로 찾으므로 원문의 Host 대소문자와 상관없이 같은 세션
        hs = self.hosts(fid)
        with self.lock:
            if host not in hs:
                hs[host] = Session()
            s = hs[host]
        self.env.apply(s, host)
        return s

    def sessions_saved(self, fid):
        return _FLOW_ID_RE.match(fid or '') is not None and os.path.isfile(self._path(fid, '.session'))

    def _load_sessions(self, fid):
        if not self.sessions_saved(fid):
            return
        try:
            with open(self._path(fid, '.session'), 'rb') as fp:
                state = unpack_session(fp.read())
            for host, st in (state.get('hosts') or {}).items():
                s = Session()
                s.import_state(st)
                self.sess[fid][host.lower()] = s
            self.notes.pop(fid, None)
        except (EVError, IOError, OSError, ValueError) as e:
            self.notes[fid] = str(e)

    def save_sessions(self, fid):
        hs = dict((h, s.export_state()) for h, s in self.hosts(fid).items() if s.is_set())
        if not hs:
            raise EVError('저장할 세션이 없습니다. 로그인 쿠키가 든 요청을 먼저 붙여 넣어 주세요.')
        data, enc = pack_session({'hosts': hs})
        p = self._path(fid, '.session')
        with open(p + '.tmp', 'wb') as fp:
            fp.write(data)
        try:
            os.chmod(p + '.tmp', 0o600)
        except OSError:
            pass
        os.replace(p + '.tmp', p)
        return enc

    def forget_sessions(self, fid, keep_memory=False):
        p = self._path(fid, '.session')
        if os.path.isfile(p):
            dd = os.path.join(self.dir, '_deleted')
            if not os.path.isdir(dd):
                os.makedirs(dd)
            os.replace(p, os.path.join(dd, '%s-%s.session' % (fid, time.strftime('%Y%m%d-%H%M%S'))))
        if not keep_memory:
            self.sess[fid] = OrderedDict()

    def ws_refresh(self, fid, flow=None, hosts=None, log=None, max_age=0, only_on=True):
        """'웹소켓에서 로그인 쿠키 받기'를 켜 둔 서버마다 새 쿠키를 받아 이 프로젝트의 세션에 넣는다.
        max_age(초) 안에 받아 둔 서버는 건너뛴다(테스트). 돌려줌: {서버: 쿠키·헤더가 바뀌었는지}."""
        if hosts is None:
            hosts = flow_hosts(flow if flow is not None else self.get(fid))
        out = OrderedDict()
        for h in hosts:
            cfg = self.ws.get(h)
            if not cfg or not cfg.get('target') or (only_on and not cfg.get('on')):
                continue
            s = self.session(fid, h)
            last = self.ws.last.get(h.lower()) or {}
            if max_age and last.get('ok') and time.time() - last.get('t', 0) < max_age and s.is_set() and not s.dead:
                continue
            try:
                ck, hd, how, got = ws_login_fetch(cfg)
            except WsError as e:
                bad = (getattr(e, 'got', None) or [])[:5]
                self.ws.last[h.lower()] = {'at': now_str(), 't': time.time(), 'ok': False, 'error': str(e),
                                           'msgs': [mask_text(x) for x in bad], 'fields': [ws_fields(x) for x in bad]}
                if log:
                    log('  ⚠ [%s] 웹소켓에서 로그인 쿠키를 받지 못했습니다: %s' % (h, e), 'warn')
                out[h] = False
                continue
            with s.lock:
                before = (OrderedDict(s.cookies), dict(s.headers))
                s.cookies.update(ck)
                s.headers.update(hd)
                s.ws_names = list(ck.keys()) + list(hd.keys())
                changed = before != (OrderedDict(s.cookies), dict(s.headers))
                if changed or not s.updated:
                    # 같은 값을 다시 받았으면 '새 세션'으로 치지 않는다(끊긴 세션으로 예약 실행이 헛돌지 않게)
                    s.updated = now_str()
                    s.dead = False
            self.ws.last[h.lower()] = {'at': now_str(), 't': time.time(), 'ok': True, 'how': how, 'names': s.ws_names,
                                       'msgs': [mask_text(x) for x in got[-3:]], 'fields': [ws_fields(x) for x in got[-3:]]}
            if log:
                log('  [%s] 웹소켓에서 로그인 쿠키를 받았습니다: %s%s' % (h, ', '.join(s.ws_names), '' if changed else ' (전과 같음)'))
            out[h] = changed
        return out

    def session_info(self, fid):
        try:
            used = flow_hosts(self.get(fid))
        except EVError:
            used = []
        for h in used:
            if self.env.for_host(h) != (OrderedDict(), OrderedDict()):
                self.session(fid, h)        # .env에 값이 있는 서버는 세션 칸에 바로 보이게
        out = []
        for h, s in self.hosts(fid).items():
            d = s.summary()
            d['host'] = h
            out.append(d)
        return {'hosts': out, 'saved': self.sessions_saved(fid), 'note': self.notes.get(fid, ''),
                'env': self.env.info(used), 'ws': self.ws.info(used), 'used': used}

    def env_write(self, fid):
        """이 프로젝트의 세션 쿠키(와 인증 헤더)를 보관함 폴더의 .env에 적는다. 그 서버의 줄만 바꾼다."""
        values = OrderedDict()
        for h, s in self.hosts(fid).items():
            if not s.is_set():
                continue
            with s.lock:
                ck = OrderedDict(s.cookies)
                hd = OrderedDict((k, v) for k, v in sorted(s.headers.items())
                                 if SESSION_HEADER_RE.search(k) and (v or '').strip() not in ('', MASKED) and '{{' not in v)
            if ck or hd:
                values[h] = (ck, hd)
        if not values:
            raise EVError('.env에 적을 세션이 없습니다. 로그인 쿠키가 든 요청을 먼저 붙여 넣어 주세요.')
        p = self.env.write(values)
        for h, s in self.hosts(fid).items():
            if h in values:
                s.env_sig = None
                s.env_names = list(values[h][0].keys()) + list(values[h][1].keys())
        return p, list(values.keys())

    def paste_session(self, fid, text, host=''):
        """세션 칸에 붙여 넣은 것(요청 원문·curl·Cookie 줄)을 그 호스트의 세션으로."""
        text = (text or '').strip()
        h = host
        m = re.search(r'(?im)^host:\s*([^\s]+)', text) or re.search(r'https?://([^/\s\'"]+)', text)
        if m:
            h = m.group(1)
        if not h:
            raise EVError('어느 서버의 세션인지 모르겠습니다. Host 줄이 있는 요청 원문 전체를 붙여 넣거나 서버를 골라 주세요.')
        s = Session()
        s.load_text(text)
        cur = self.session(fid, h)
        cur.import_state(s.export_state())
        if self.sessions_saved(fid):
            self.save_sessions(fid)
        return h

    # ---- 돌리기

    def run_job(self, fid, mode='quick', max_new=0, why='', skip_dead=False):
        """작업(Job) 안에서 프로젝트를 끝까지 돌린다. 다른 프로세스가 이 보관함에서 실행 중이면 RunBusy.
        skip_dead(예약·명령줄): 세션이 만료된 뒤 새 세션이 들어오지 않았으면 요청을 보내지 않고 SessionExpired."""
        flow = self.get(fid)
        lock = RunLock(self.app.store.dir)
        try:
            lock.acquire('프로젝트 "%s"' % flow['name'])
        except RunBusy as e:
            st = self.state(fid)
            st.update(last_end=now_str(), state='busy', message=str(e))
            if flow['schedule']['on']:
                st['next_at'] = _ts_str(schedule_next(flow['schedule']))
                st['sched'] = schedule_sig(flow['schedule'])
            self.set_state(fid, st)
            self.app.job.log('■ ' + str(e), 'warn')
            raise
        try:
            return self._run_job(fid, flow, mode, max_new, why, skip_dead)
        finally:
            lock.release()

    def _run_job(self, fid, flow, mode, max_new, why, skip_dead=False):
        job = self.app.job
        try:
            self.ws_refresh(fid, flow=flow, log=job.log)     # 쿠키를 파일에 두지 않고 실행할 때마다 새로 받는다
        except EVError as e:
            job.log('  ⚠ 웹소켓 설정을 읽지 못했습니다: %s' % e, 'warn')
        st = self.state(fid)
        if skip_dead and st.get('state') == 'expired' and not self._fresh_session(fid, st.get('expired_at') or st.get('last_end'), flow):
            # 끊긴 세션으로 예약 실행을 되풀이하면 서버에 헛요청만 쌓인다. 새 세션을 붙여 넣을 때까지 쉰다
            msg = ('세션이 만료된 상태라 이번 %s은 건너뜁니다. 프로젝트 탭 아래 "세션"에 새 요청을 붙여 넣거나 .env의 쿠키를 고치면 다시 실행합니다.'
                   % (why or '실행'))
            st['message'] = msg
            if flow['schedule']['on']:
                st['next_at'] = _ts_str(schedule_next(flow['schedule']))
                st['sched'] = schedule_sig(flow['schedule'])
            self.set_state(fid, st)
            job.log('■ ' + msg, 'warn')
            raise SessionExpired(msg)
        track = mode in ('quick', 'full')
        prev_need = bool(st.get('need_full'))
        if mode == 'quick' and prev_need:
            # 지난번에 목록을 다 보지 못했으면(페이지 실패·중지·세션 만료·최대 N·실패 항목) '신규만 수집'의 조기 종료가
            # 그 뒤쪽을 영영 안 볼 수 있으므로 이번에는 끝까지 본다
            mode = 'full'
            why = (why + ', ' if why else '') + {'reset': '미수집으로 되돌린 항목이 있어 전체 확인 후 수집으로',
                                                 'retry': '실패 항목 재시도를 허용해 전체 확인 후 수집으로'}.get(
                st.get('need_full'), '지난 실행에서 목록을 다 보지 못해 전체 확인 후 수집으로')
        st['last_start'] = now_str()
        st['state'] = 'running'
        if track:
            st['need_full'] = True      # 끝까지 제대로 끝났을 때만 지운다(창을 닫거나 프로세스가 죽어도 남게)
        if flow['schedule']['on']:
            st['next_at'] = _ts_str(schedule_next(flow['schedule']))
            st['sched'] = schedule_sig(flow['schedule'])
        self.set_state(fid, st)
        job.log('▶ 프로젝트 "%s" 실행 — %s%s' % (flow['name'], {'quick': '신규만 수집', 'full': '전체 확인 후 수집', 'count': '미수집 대조'}
                                            .get(mode, mode), (' (%s)' % why) if why else ''))
        run = FlowRun(self.app, flow, mode=mode, max_new=max_new, log=job.log, stop=job.stop)
        job.stats = run.stats
        state, message = 'error', ''
        try:
            run.run()
            s = run.stats
            if mode == 'count':
                message = '아직 미수집 항목 %d개 · 수집된 항목 %d개 (요청 %d번)' % (s['new'], s['known'], s['requests'])
            else:
                message = '신규 %d · 저장 %d · 수집됨 %d%s%s · 실패 %d (요청 %d회, %s)' % (
                    s['new'], s['saved'], s['known'],
                    (' · 키 겹침 %d' % s['dup']) if s['dup'] else '',
                    (' · 분기 제외 %d' % s['filtered']) if s['filtered'] else '', s['failed'], s['requests'],
                    human_size(s['bytes']))
            tot = [t['total'] for t in run.totals.values() if t['total'] is not None]
            if tot:
                message += ' · 웹메일 전체 %d통 / 이 프로젝트 수집 이력 %d' % (sum(tot), self.app.store.count_prefix(run.prefix).get('done', 0))
            if run.limited:
                message += ' · 최대 %d개에 닿아 멈춤(다음 실행에서 이어서)' % max_new
            if run.incomplete:
                message += ' · 목록 일부를 보지 못함(다음 실행은 전체 확인 후 수집)'
            if run.warnings:
                message += ' · 확인 필요: ' + run.warnings[0] + (' 외 %d건' % (len(run.warnings) - 1) if len(run.warnings) > 1 else '')
            job.message = message
            state = 'partial' if (s['failed'] or run.incomplete or run.warnings) else 'done'
            if state == 'partial':
                job.state = 'partial'       # 화면 아래 실행 로그 배너도 '확인 필요'로
            job.log('● 끝 — ' + message, 'ok' if state == 'done' else 'warn')
        except _Stopped:
            state, message = 'stopped', '사용자가 멈췄습니다.'
            raise
        except SessionExpired as e:
            state, message = 'expired', str(e)
            raise
        except EVError as e:
            state, message = 'error', str(e)
            raise
        except Exception as e:
            state, message = 'error', '예상하지 못한 오류: %s' % e
            raise
        finally:
            if run.forbidden_keys and state != 'expired':
                # 403은 세션 만료가 아닌 것으로 끝났을 때만 실패 횟수에 센다(만료 직전 403이 메일을 영구 제외하지 않게)
                try:
                    self.app.store.bump_tries(run.forbidden_keys)
                except Exception:
                    pass
            st = self.state(fid)
            st.update(last_end=now_str(), state=state, message=message, stats=dict(run.stats),
                      nodes=dict(run.ncount))
            if state == 'expired':
                st['expired_at'] = st['last_end']
            if track:
                complete = (state in ('done', 'partial') and not run.incomplete and not run.limited
                            and not run.item_failed)
                if complete:
                    st.pop('need_full', None)
                elif run.stats['requests'] or prev_need:
                    st['need_full'] = True
                else:
                    st.pop('need_full', None)       # 요청을 하나도 못 보냈으면(설정 오류 등) 본 것이 없으니 그대로
            self.set_state(fid, st)
            try:
                self._save_compare(fid, run, mode, state)
            except (IOError, OSError) as e:
                job.log('대조표를 저장하지 못했습니다: %s' % e, 'warn')
            if self.sessions_saved(fid) and state != 'expired':
                try:
                    self.save_sessions(fid)     # 받는 동안 서버가 바꿔 준 쿠키까지 담아 둔다
                except (EVError, IOError, OSError):
                    pass

    def test(self, flow, upto=None, pick=None):
        """화면의 '테스트': 저장하지 않은 프로젝트 그대로, 첫 항목만으로 돌려 노드마다 결과를 돌려준다.
        pick={'node': 항목 추출 노드, 'index': 번호}면 그 노드의 그 행만 다음 노드로 보낸다(왼쪽 표에서 행을 골라 테스트)."""
        f = normalize_flow(flow)
        lines = []
        wsw = []
        try:
            self.ws_refresh(f['id'], flow=f, max_age=WS_TEST_REUSE,
                            log=lambda m, level='info': wsw.append(m.strip(' ⚠')) if level == 'warn' else None)
        except EVError:
            pass
        run = FlowRun(self.app, f, test=True, upto=upto, pick=pick, log=lambda m, level='info': lines.append([level, m]))
        run.warnings.extend(wsw)
        error = ''
        try:
            run.run()
        except SessionExpired as e:
            error = str(e)
        except EVError as e:
            error = str(e)
        if not error and run.pick and run.pick[0] in run.samples and run.samples[run.pick[0]]['out'] <= run.pick[1]:
            error = '[%s] %d번째 행이 없습니다(항목 %d개).' % (node_label(run.nodes[run.pick[0]]), run.pick[1] + 1,
                                                       run.samples[run.pick[0]]['out'])
        keep = self.samples.setdefault(f['id'], {})
        bodies = self.bodies.setdefault(f['id'], {})
        for nid, sm in run.samples.items():
            keep[nid] = sm
            bodies.pop(nid, None)
        bodies.update(run.bodies)
        for nid in list(keep):
            if nid not in run.nodes:
                keep.pop(nid, None)
        return {'samples': run.samples, 'stats': run.stats, 'error': error, 'ran': list(run.samples.keys()),
                'warnings': run.warnings + run.incomplete}

    def test_body(self, fid, nid):
        """마지막 테스트에서 그 요청 노드가 받은 응답 본문 (데이터, 파일 이름)."""
        b = (self.bodies.get(fid) or {}).get(nid)
        if not b:
            raise EVError('그 노드의 테스트 응답이 없습니다. 먼저 테스트하세요.')
        data, name, ctype = b
        if not name:
            name = '%s_response%s' % (nid, file_ext(ctype, '', data))
        return data, name

    # ---- 대조표(수집 이력 대조)

    def _save_compare(self, fid, run, mode, state):
        if not run.compare:
            return
        doc = OrderedDict([('at', now_str()), ('mode', mode), ('state', state), ('nodes', OrderedDict())])
        for nid, rows in run.compare.items():
            doc['nodes'][nid] = OrderedDict([('name', node_label(run.nodes[nid])), ('cut', len(rows) >= COMPARE_MAX),
                                             ('rows', rows)])
        doc['totals'] = [dict(t) for t in run.totals.values() if t['total'] is not None]
        doc['orders'] = [OrderedDict([('node', k[0]), ('label', ' '.join(k[1:])), ('order', o.get('order')), ('text', order_text(o))])
                         for k, o in run.orders.items()]
        try:
            doc['kept'] = self.app.store.count_prefix(run.prefix).get('done', 0)
        except Exception:
            doc['kept'] = None
        p = self._path(fid, '.compare')
        with io.open(p + '.tmp', 'w', encoding='utf-8') as fp:
            fp.write(json.dumps(doc, ensure_ascii=False))
        os.replace(p + '.tmp', p)

    def compare(self, fid):
        """마지막 실행의 대조표. 없으면 빈 것."""
        self.get(fid)
        p = self._path(fid, '.compare')
        if not os.path.isfile(p):
            return {}
        try:
            with io.open(p, 'r', encoding='utf-8') as fp:
                return json.load(fp, object_pairs_hook=OrderedDict)
        except (ValueError, IOError, OSError):
            return {}

    def forget(self, fid, keys):
        """고른 키들을 '미수집'으로 되돌린다(잘못 '수집됨'으로 기록된 것을 다시 받게). 기록은 지우지 않고 상태만 바꾼다."""
        f = self.get(fid)
        prefix = f.get('key_prefix') if f.get('key_prefix') is not None else fid + '|'
        keys = [str(k) for k in keys or [] if str(k)]
        if not keys:
            raise EVError('되돌릴 항목을 골라 주세요.')
        n = self.app.store.reset_keys([prefix + k for k in keys])
        doc = self.compare(fid)
        if doc:
            want = set(keys)
            for nd in (doc.get('nodes') or {}).values():
                for r in nd.get('rows') or []:
                    if r[0] in want:
                        r[1] = 'reset'
            p = self._path(fid, '.compare')
            with io.open(p + '.tmp', 'w', encoding='utf-8') as fp:
                fp.write(json.dumps(doc, ensure_ascii=False))
            os.replace(p + '.tmp', p)
        st = self.state(fid)
        if not st.get('need_full'):
            st['need_full'] = 'reset'   # 되돌린 항목이 목록 뒤쪽에 있어도 다음 '신규만 수집'이 끝까지 보도록
        self.set_state(fid, st)
        return n

    def allow_retry(self):
        """'실패 항목 재시도 허용': 포기한 실패 항목까지 실패 횟수를 0으로 되돌린다. 포기한 항목은 이미 지난 실행들이
        '끝까지 봄'으로 마쳐 다음 '신규만 수집'이 앞쪽만 보고 멈추므로, 다시 시도할 항목이 있는 프로젝트는 한 번 끝까지 보게 한다."""
        n = self.app.store.reset_errors()
        names = []
        for f in self.list():
            prefix = f.get('key_prefix') if f.get('key_prefix') is not None else f['id'] + '|'
            if not self.app.store.retry_pending(prefix):
                continue
            st = self.state(f['id'])
            if not st.get('need_full'):
                st['need_full'] = 'retry'
                self.set_state(f['id'], st)
            names.append(f.get('name') or f['id'])
        return n, names

    # ---- 예약 실행

    def start_scheduler(self):
        if self._sched is not None:
            return

        def loop():
            while True:
                time.sleep(15)
                try:
                    self.tick()
                except Exception as e:      # 예약 검사가 죽지 않게 하되, 무슨 일인지는 실행 로그에 남긴다
                    try:
                        self.app.job.log('예약 실행 확인 중 오류: %s' % e, 'warn')
                    except Exception:
                        pass
        self._sched = threading.Thread(target=loop, name='ev-sched')
        self._sched.daemon = True
        self._sched.start()

    def tick(self, now=None):
        """때가 된 프로젝트를 하나 돌린다(다른 작업이 돌고 있으면 다음 차례로 미룸). 돌렸으면 프로젝트 id."""
        now = now or time.time()
        if self.app.job.running():
            return None
        for f in self.list():
            sc = f.get('schedule') or {}
            if not sc.get('on'):
                continue
            st = self.state(f['id'])
            if not st.get('next_at') or st.get('sched') != schedule_sig(sc):
                # 예약 시각이 비었다(mail.db를 새로 만듦·프로젝트 파일을 옮겨 옴·다른 곳에서 예약을 바꿈) → 저장할 때처럼 다시 정한다
                st['next_at'] = _ts_str(schedule_next(sc))
                st['sched'] = schedule_sig(sc)
                self.set_state(f['id'], st)
                continue
            due = _ts_parse(st.get('next_at') or '') or 0
            if due and now >= due:
                if self.edit_age(f['id'], now) < EDIT_QUIET:
                    # 화면에서 고치는 중: 반쯤 고친 모양으로 돌지 않게, 고치기를 멈추고 EDIT_QUIET초가 지난 뒤에 돌린다
                    if f['id'] not in self._postponed:
                        self._postponed.add(f['id'])
                        self.app.job.log('예약 실행 "%s": 방금 고친 프로젝트라 고치기를 멈추고 %d초가 지날 때까지 미룹니다.'
                                         % (f.get('name') or f['id'], EDIT_QUIET), 'warn')
                    continue
                self._postponed.discard(f['id'])
                self.app.job.start('flow', self.run_job, f['id'], 'quick', 0, '예약 실행', True)
                return f['id']
        return None

    # ---- 예전 규칙(profile.json)을 프로젝트로

    def migrate_profile(self):
        app = self.app
        p = app.profile or {}
        b = p.get('_build')
        if not b or app.store.kv_get('flow_migrated'):
            return None
        if any(os.path.isfile(os.path.join(self.dir, n)) for n in os.listdir(self.dir) if n.endswith('.json')):
            app.store.kv_set('flow_migrated', 'skip')
            return None
        try:
            f = flow_from_build(b, p)
        except EVError:
            app.store.kv_set('flow_migrated', 'fail')
            return None
        f = self.save(f)
        app.store.kv_set('flow_migrated', f['id'])
        if app.session.is_set():
            host = urllib.parse.urlsplit(p.get('base_url') or '').netloc
            if host:
                self.session(f['id'], host).import_state(app.session.export_state())
                if app.session_saved():
                    try:
                        self.save_sessions(f['id'])
                    except (EVError, IOError, OSError):
                        pass
        return f


def _ts_str(t):
    return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(t))


def _ts_parse(s):
    try:
        return time.mktime(time.strptime(s, '%Y-%m-%d %H:%M:%S'))
    except (ValueError, OverflowError):
        return None


def flow_from_build(b, profile=None):
    """조립 화면에서 만든 명세(profile._build)를 프로젝트로: 목록 요청 → 항목 추출 → 중복 제거 → 다운로드 요청 → 저장."""
    profile = profile or {}
    ls = b.get('list') or {}
    if not (ls.get('raw') or '').strip():
        raise EVError('옮길 목록 요청이 없습니다.')
    base = b.get('base') or ''
    L = exch_from_text(ls['raw'], base)
    slots = OrderedDict()
    folder_code = None
    for code, r in (ls.get('roles') or {}).items():
        role = (r or {}).get('role') or 'keep'
        if role in ('page', 'offset'):
            slots[code] = OrderedDict([('src', role), ('start', r.get('start', 1 if role == 'page' else 0)),
                                       ('step', r.get('step', 1))])
        elif role == 'folder':
            folder_code = code
            slots[code] = OrderedDict([('src', 'list'), ('values', ls.get('folders') or req_slots(L).get(
                slot_from_code(code, req_slots(L)), ''))])
        elif role in ('now_ms', 'now_s', 'session'):
            slots[code] = OrderedDict([('src', role)])
    nodes = [OrderedDict([('id', 'n1'), ('type', 'request'), ('name', '목록'), ('x', 60), ('y', 120),
                          ('raw', ls['raw']), ('base', L.base), ('slots', slots),
                          ('paging', OrderedDict([('max', 2000), ('known_pages', 2)]))])]
    rule = b.get('parse') or {}
    idf = (rule.get('fields') or {}).get('id') or ''
    if rule.get('type') == 'regex':
        split = OrderedDict([('id', 'n2'), ('type', 'split'), ('name', '항목 추출'), ('x', 320), ('y', 120),
                             ('mode', 'regex'), ('pattern', idf), ('name_field', 'id')])
        keyf = 'id'
    else:
        split = OrderedDict([('id', 'n2'), ('type', 'split'), ('name', '메일 목록'), ('x', 320), ('y', 120),
                             ('mode', 'json'), ('path', rule.get('items') or '')])
        keyf = idf
    nodes.append(split)
    has_folder = '{{folder}}' in (profile.get('key') or '')
    key = ('{{n1:slot:%s}}/' % folder_code if (folder_code and has_folder) else '') + '{{n2:%s}}' % keyf
    nodes.append(OrderedDict([('id', 'n3'), ('type', 'dedupe'), ('name', '중복 제거'), ('x', 580), ('y', 120), ('key', key)]))
    edges = [['n1', 'n2'], ['n2', 'n3']]
    ds = b.get('download') or {}
    if (ds.get('raw') or '').strip():
        D = exch_from_text(ds['raw'], base)
        if hget(D.req_headers, 'host') and hget(D.req_headers, 'host') != urllib.parse.urlsplit(L.base).netloc:
            D = exch_from_text(ds['raw'])
        dsl = OrderedDict()
        fields = rule.get('fields') or {}
        for code, r in (ds.get('roles') or {}).items():
            role = (r or {}).get('role') or 'keep'
            if role == 'item':
                col = r.get('field') or 'id'
                if rule.get('type') == 'regex':
                    col = 'id' if col in ('id', idf) else col
                else:
                    col = fields.get(col, col)
                dsl[code] = OrderedDict([('src', 'expr'), ('expr', (r.get('pre') or '') + '{{n2:%s}}' % col + (r.get('post') or ''))])
            elif role == 'folder' and folder_code:
                dsl[code] = OrderedDict([('src', 'expr'), ('expr', '{{n1:slot:%s}}' % folder_code)])
            elif role in ('now_ms', 'now_s', 'session'):
                dsl[code] = OrderedDict([('src', role)])
        nodes.append(OrderedDict([('id', 'n4'), ('type', 'request'), ('name', '내려받기'), ('x', 840), ('y', 120),
                                  ('raw', ds['raw']), ('base', D.base), ('slots', dsl)]))
        # 예전 규칙의 기본은 eml만(아니면 실패). 'auto'로 옮기면 오류 화면이 '수집됨'으로 저장된다
        save_as = 'file' if ds.get('save') == 'file' else 'eml'
        nodes.append(OrderedDict([('id', 'n5'), ('type', 'save'), ('name', '보관함에 저장'), ('x', 1100), ('y', 120),
                                  ('as', save_as),
                                  ('folder', '{{n1:label:%s}}' % folder_code if folder_code else '{{flow}}')]))
        edges += [['n3', 'n4'], ['n4', 'n5']]
    return OrderedDict([('name', profile.get('name') or '메일 수집'), ('nodes', nodes), ('edges', edges),
                        ('http', OrderedDict((k, v) for k, v in (profile.get('http') or {}).items() if k in FLOW_HTTP_DEFAULT)),
                        ('key_prefix', ''), ('schedule', normalize_schedule({}))])


def schtasks_command(app, flow, every=None):
    """윈도우 작업 스케줄러에 걸 명령(사용자가 복사해 cmd에 붙여 넣음)."""
    py = sys.executable or 'python'
    if os.path.basename(py).lower() == 'python.exe':
        pyw = os.path.join(os.path.dirname(py), 'pythonw.exe')
        if os.path.isfile(pyw):
            py = pyw
    me = os.path.abspath(sys.argv[0] if sys.argv and sys.argv[0].endswith('.py') else __file__)
    sc = normalize_schedule(flow.get('schedule'))
    if every:
        sc['every'] = int(every)
    task = 'EML보관함-' + safe_name(flow.get('name') or flow['id'], 30)
    tr = '\\"%s\\" \\"%s\\" --data \\"%s\\" run %s' % (py, me, app.data_dir, flow['id'])
    when = {'min': '/SC MINUTE /MO %d', 'hour': '/SC HOURLY /MO %d', 'day': '/SC DAILY /MO %d /ST ' + sc['at']}[sc['unit']] % sc['every']
    return 'schtasks /Create /F %s /TN "%s" /TR "%s"' % (when, task, tr)
