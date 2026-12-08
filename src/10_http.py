
# ---------------------------------------------------------------- HTTP 원문 다루기

def split_head_body(raw):
    """HTTP 원문을 머리말과 본문으로 가른다(줄바꿈이 \\n만 있어도 된다)."""
    a = raw.find(b'\r\n\r\n')
    b = raw.find(b'\n\n')
    if a >= 0 and (b < 0 or a <= b):
        return raw[:a], raw[a + 4:]
    if b >= 0:
        return raw[:b], raw[b + 2:]
    return raw, b''


def parse_header_lines(lines):
    headers = []
    for line in lines:
        if not line.strip():
            continue
        if line[:1] in (' ', '\t') and headers:
            k, v = headers[-1]
            headers[-1] = (k, v + ' ' + line.strip())
            continue
        if line.startswith(':'):          # HTTP/2 의사 헤더(:authority 등)는 버린다
            continue
        name, sep, val = line.partition(':')
        if not sep:
            continue
        headers.append((name.strip(), val.strip()))
    return headers


def hget(headers, name, default=''):
    name = name.lower()
    for k, v in headers or []:
        if k.lower() == name:
            return v
    return default


_REQ_LINE = re.compile(r'^([A-Z]{3,10})\s+(\S+)(?:\s+HTTP/[\d.]+)?\s*$')


def parse_raw_request(raw):
    """Burp에서 복사한 요청 원문을 읽는다. 요청이 아니면 ValueError."""
    if isinstance(raw, str):
        raw = raw.encode('utf-8')
    raw = raw.lstrip(b'\r\n \t')
    head, body = split_head_body(raw)
    lines = decode_bytes(head).replace('\r\n', '\n').split('\n')
    m = _REQ_LINE.match(lines[0].strip()) if lines else None
    if not m:
        raise ValueError('HTTP 요청 원문이 아닙니다')
    return {'method': m.group(1), 'target': m.group(2),
            'headers': parse_header_lines(lines[1:]), 'body': body}


def dechunk(body):
    """chunked 본문을 푼다. 형식이 아니면 그대로 돌려준다."""
    out = []
    pos = 0
    n = len(body)
    try:
        while pos < n:
            eol = body.find(b'\n', pos)
            if eol < 0:
                return body
            size_txt = body[pos:eol].split(b';')[0].strip()
            if not size_txt or len(size_txt) > 8:
                return body
            size = int(size_txt, 16)
            pos = eol + 1
            if size == 0:
                return b''.join(out)
            if pos + size > n:
                return body
            out.append(body[pos:pos + size])
            pos += size
            if body[pos:pos + 2] == b'\r\n':
                pos += 2
            elif body[pos:pos + 1] == b'\n':
                pos += 1
        return b''.join(out) if out else body
    except Exception:
        return body


def decode_body(headers, body):
    """Transfer-Encoding / Content-Encoding을 풀어 실제 본문을 돌려준다."""
    if not body:
        return body or b''
    if 'chunked' in hget(headers, 'transfer-encoding').lower():
        body = dechunk(body)
    enc = hget(headers, 'content-encoding').lower()
    if 'gzip' in enc or body[:2] == b'\x1f\x8b':
        try:
            return gzip.decompress(body)
        except Exception:
            try:
                return zlib.decompressobj(31).decompress(body)
            except Exception:
                return body
    if 'deflate' in enc:
        for wbits in (15, -15):
            try:
                return zlib.decompress(body, wbits)
            except Exception:
                pass
    return body


def parse_raw_response(raw):
    """응답 원문 -> (상태코드, 헤더, 풀린 본문)."""
    if not raw:
        return 0, [], b''
    head, body = split_head_body(raw)
    lines = decode_bytes(head).replace('\r\n', '\n').split('\n')
    status = 0
    m = re.match(r'^HTTP/[\d.]+\s+(\d{3})', lines[0]) if lines else None
    if m:
        status = int(m.group(1))
    headers = parse_header_lines(lines[1:])
    return status, headers, decode_body(headers, body)


def ctype_of(headers):
    return hget(headers, 'content-type').split(';')[0].strip().lower()


def charset_of(headers):
    m = re.search(r'charset\s*=\s*["\']?([\w.:-]+)', hget(headers, 'content-type'), re.I)
    return m.group(1) if m else ''


def cd_filename(headers):
    """Content-Disposition의 파일 이름."""
    cd = hget(headers, 'content-disposition')
    if not cd:
        return ''
    m = re.search(r"filename\*\s*=\s*([\w-]*)'[^']*'([^;]+)", cd, re.I)
    if m:
        try:
            return urllib.parse.unquote(m.group(2).strip(), encoding=norm_charset(m.group(1)) or 'utf-8')
        except Exception:
            pass
    m = re.search(r'filename\s*=\s*"([^"]*)"', cd, re.I) or re.search(r'filename\s*=\s*([^;]+)', cd, re.I)
    if not m:
        return ''
    fn = m.group(1).strip()
    if '%' in fn:
        try:
            fn = urllib.parse.unquote(fn)
        except Exception:
            pass
    try:
        fn = fn.encode('latin-1').decode('utf-8')
    except Exception:
        try:
            fn = fn.encode('latin-1').decode('cp949')
        except Exception:
            pass
    return fn


def split_pairs(qs, charset=''):
    """a=1&b=2 를 (이름, 같은 이름 중 몇 번째, 풀린 값)으로. charset: %XX를 풀 글자 집합(기본 UTF-8)."""
    cnt = {}
    out = []
    cs = charset or 'utf-8'
    for part in (qs or '').split('&'):
        if not part:
            continue
        name, _, val = part.partition('=')
        name_d = urllib.parse.unquote_plus(name, encoding=cs, errors='replace')
        n = cnt.get(name_d, 0)
        cnt[name_d] = n + 1
        out.append((name_d, n, urllib.parse.unquote_plus(val, encoding=cs, errors='replace')))
    return out


# ---------------------------------------------------------------- 캡처(주고받은 기록)

_STATIC_EXT = re.compile(r'\.(js|mjs|css|png|jpe?g|gif|svg|ico|woff2?|ttf|eot|map|bmp|webp|mp4|swf)$', re.I)
_STATIC_CT = ('image/', 'font/', 'text/css', 'video/', 'audio/')


class Exch(object):
    """요청 하나와 그 응답."""

    def __init__(self, idx, method, url, req_headers, req_body, status, res_headers, res_body):
        self.idx = idx
        self.method = (method or 'GET').upper()
        self.url = url
        u = urllib.parse.urlsplit(url)
        self.scheme = u.scheme or 'https'
        self.host = u.netloc
        self.path = u.path or '/'
        self.query = u.query
        self.req_headers = req_headers or []
        self.req_body = req_body or b''
        self.status = status or 0
        self.res_headers = res_headers or []
        self.res_body = res_body or b''
        self._text = None
        self._json = False
        self._rjson = False

    @property
    def base(self):
        return self.scheme + '://' + self.host

    @property
    def res_ctype(self):
        return ctype_of(self.res_headers)

    @property
    def req_ctype(self):
        return ctype_of(self.req_headers)

    def is_static(self):
        if _STATIC_EXT.search(self.path):
            return True
        ct = self.res_ctype
        if ct.startswith(_STATIC_CT) or 'javascript' in ct:
            return True
        return False

    def text(self):
        """응답 본문 글자."""
        if self._text is None:
            cs = charset_of(self.res_headers)
            if not cs:
                m = re.search(br'<meta[^>]+charset\s*=\s*["\']?([\w-]+)', self.res_body[:4096], re.I)
                if m:
                    cs = m.group(1).decode('ascii', 'replace')
            self._text = decode_bytes(self.res_body, cs)
        return self._text

    def json(self):
        """응답이 JSON이면 파싱한 값, 아니면 None."""
        if self._json is False:
            self._json = None
            head = self.res_body[:64].lstrip(b'\xef\xbb\xbf \t\r\n')
            if 'json' in self.res_ctype or head[:1] in (b'{', b'['):
                self._json = loads_lenient(self.text())
        return self._json

    def req_text(self):
        return decode_bytes(self.req_body, charset_of(self.req_headers))

    def body_kind(self):
        """요청 본문 종류: '', 'form', 'json', 'raw'."""
        if not self.req_body:
            return ''
        ct = self.req_ctype
        txt = self.req_text().strip()
        if 'json' in ct or (txt[:1] in ('{', '[') and self.req_json() is not None):
            return 'json' if self.req_json() is not None else 'raw'
        if 'x-www-form-urlencoded' in ct:
            return 'form'
        if not ct and re.match(r'^[^=&\s]+=[^&\s]*(&[^=&\s]+=[^&\s]*)*$', txt):
            return 'form'
        return 'raw'

    def req_json(self):
        if self._rjson is False:
            self._rjson = None
            try:
                self._rjson = json.loads(self.req_text(), object_pairs_hook=OrderedDict)
            except Exception:
                self._rjson = None
        return self._rjson

    def family(self):
        return (self.method, self.host, self.path)

    def summary(self):
        return {'idx': self.idx, 'method': self.method, 'url': self.url,
                'host': self.host, 'path': self.path, 'status': self.status,
                'ctype': self.res_ctype, 'size': len(self.res_body),
                'static': self.is_static()}


def _burp_bytes(el):
    if el is None or el.text is None:
        return b''
    txt = el.text
    if (el.get('base64') or '').lower() == 'true':
        try:
            return base64.b64decode(txt)
        except Exception:
            return b''
    return txt.encode('utf-8', 'replace')


def load_burp_xml(data):
    """Burp의 'Save items'로 저장한 XML."""
    out = []
    try:
        it = ET.iterparse(io.BytesIO(data), events=('end',))
        for _, el in it:
            if el.tag != 'item':
                continue
            url = (el.findtext('url') or '').strip()
            if not url:
                proto = (el.findtext('protocol') or 'https').strip()
                host = (el.findtext('host') or '').strip()
                port = (el.findtext('port') or '').strip()
                path = (el.findtext('path') or '/').strip()
                default = {'https': '443', 'http': '80'}.get(proto, '')
                url = '%s://%s%s%s' % (proto, host, '' if port in ('', default) else ':' + port, path)
            raw_req = _burp_bytes(el.find('request'))
            raw_res = _burp_bytes(el.find('response'))
            el.clear()
            if not raw_req:
                continue
            try:
                rq = parse_raw_request(raw_req)
            except ValueError:
                continue
            status, rh, rb = parse_raw_response(raw_res)
            out.append(Exch(len(out), rq['method'], url, rq['headers'], rq['body'], status, rh, rb))
    except ET.ParseError as e:
        raise EVError('Burp XML을 읽지 못했습니다(%s). 저장할 때 "Base64-encode requests and responses"를 '
                      '켠 채로 다시 저장해 보세요.' % e)
    return out


def load_har(data):
    """브라우저 개발자 도구의 HAR(Save all as HAR with content)."""
    try:
        doc = json.loads(decode_bytes(data))
    except Exception as e:
        raise EVError('HAR(JSON)을 읽지 못했습니다: %s' % e)
    out = []
    for ent in (doc.get('log') or {}).get('entries') or []:
        rq = ent.get('request') or {}
        rs = ent.get('response') or {}
        rqh = [(h.get('name', ''), h.get('value', '')) for h in rq.get('headers') or []
               if not h.get('name', '').startswith(':')]
        rsh = [(h.get('name', ''), h.get('value', '')) for h in rs.get('headers') or []]
        body = ((rq.get('postData') or {}).get('text') or '').encode('utf-8')
        content = rs.get('content') or {}
        txt = content.get('text') or ''
        if content.get('encoding') == 'base64':
            try:
                rb = base64.b64decode(txt)
            except Exception:
                rb = b''
        else:
            rb = txt.encode('utf-8')
        # HAR의 본문은 이미 풀려 있으므로 인코딩 헤더는 지운다
        rsh = [(k, v) for k, v in rsh if k.lower() not in ('content-encoding', 'transfer-encoding')]
        url = rq.get('url') or ''
        if not url.lower().startswith('http'):
            continue
        out.append(Exch(len(out), rq.get('method'), url, rqh, body, rs.get('status') or 0, rsh, rb))
    return out


def load_capture(data):
    """파일 내용을 보고 Burp XML인지 HAR인지 알아서 읽는다."""
    head = data[:2048].lstrip(b'\xef\xbb\xbf \t\r\n')
    if head[:1] == b'<':
        exs = load_burp_xml(data)
    elif head[:1] == b'{':
        exs = load_har(data)
    else:
        raise EVError('알 수 없는 형식입니다. Burp의 "Save items" XML이나 브라우저 HAR 파일을 넣어 주세요.')
    if not exs:
        raise EVError('파일에서 요청을 하나도 찾지 못했습니다.')
    return exs
