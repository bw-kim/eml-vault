
# ---------------------------------------------------------------- 세션(로그인 상태)

# 브라우저가 늘 붙이는 헤더. 이것만 있으면 로그인 값이 든 것으로 보지 않는다
_PLAIN_HEADERS = frozenset(['user-agent', 'accept', 'accept-language', 'accept-encoding', 'referer', 'origin',
                            'connection', 'content-type', 'content-length', 'cache-control', 'pragma', 'priority',
                            'upgrade-insecure-requests', 'x-requested-with', 'dnt', 'te', 'if-modified-since',
                            'if-none-match', 'range', 'host', 'cookie'])


class Session(object):
    """브라우저에서 로그인한 상태를 빌려 온 것. 메모리에만 두고 파일로 저장하지 않는다."""

    def __init__(self):
        self.cookies = OrderedDict()
        self.headers = {}       # 소문자 이름 -> 값
        self.params = {}        # 파라미터 이름 -> 값 (토큰용)
        self.vars = {}          # prefetch로 받아 둔 값
        self.updated = ''
        self.dead = False       # 서버가 로그인 화면으로 돌려보낸 뒤 True, 새로 붙여 넣으면 False
        self.env_sig = None     # 마지막으로 살펴본 .env 판(바뀌었을 때만 다시 넣는다)
        self.env_names = []     # .env에서 넣은 쿠키·헤더 이름
        self.ws_names = []      # 웹소켓(SSO 에이전트)에서 받아 넣은 쿠키·헤더 이름
        self.lock = threading.Lock()

    def is_set(self):
        return bool(self.cookies or self.headers)

    def absorb(self, headers, query='', body_text='', body_kind=''):
        with self.lock:
            ck = cookies_of(headers)
            if ck:
                self.cookies = ck
            for k, v in headers:
                lk = k.lower()
                if (v or '').strip() == MASKED or '{{' in (v or ''):
                    continue        # 파일에 남길 때 가린 자리나 사용자가 적은 참조. 실제 세션 값을 덮어쓰면 안 된다
                if lk not in ('cookie', 'host', 'content-length'):
                    self.headers[lk] = v
            for name, _, val in split_pairs(query):
                self.params[name] = val
            if body_kind == 'form':
                for name, _, val in split_pairs(body_text.strip()):
                    self.params[name] = val
            elif body_kind == 'json':
                try:
                    for p, v in json_leaves(json.loads(body_text)):
                        self.params[p.split('.')[-1]] = to_scalar_str(v)
                except Exception:
                    pass
            self.updated = now_str()
            self.dead = False

    def load_exchange(self, ex):
        self.absorb(ex.req_headers, ex.query, ex.req_text() if ex.req_body else '', ex.body_kind())

    def load_text(self, text):
        """붙여 넣은 글에서 세션을 읽는다.

        받아 주는 꼴: Burp 요청 원문 / 헤더 줄들 / 'Cookie: ...' 한 줄 /
        'a=b; c=d' 쿠키 글자 / 브라우저의 "Copy as cURL".
        """
        text = (text or '').strip()
        if not text:
            raise EVError('붙여 넣은 내용이 비어 있습니다.')
        if re.match(r'^curl(\.exe)?\s', text):
            t = text.replace('^"', '"').replace('^\n', ' ').replace('\\\n', ' ').replace('^', '')
            headers = []
            for m in re.finditer(r'''(?:-H|--header)\s+(['"])(.*?)\1''', t, re.S):
                name, sep, val = m.group(2).partition(':')
                if sep:
                    headers.append((name.strip(), val.strip()))
            m = re.search(r'''(?:-b|--cookie)\s+(['"])(.*?)\1''', t, re.S)
            if m:
                headers.append(('Cookie', m.group(2).strip()))
            if not headers:
                raise EVError('curl 명령에서 헤더를 찾지 못했습니다.')
            # 주소의 쿼리와 폼 본문에 실린 값(토큰 등)도 함께 읽어 둔다
            query = body = kind = ''
            m = re.search(r'''curl(?:\.exe)?\s+(?:--url\s+)?(['"])(https?://.*?)\1''', t, re.S)
            if m:
                query = urllib.parse.urlsplit(m.group(2)).query
            m = re.search(r'''(?:--data-raw|--data-binary|--data|-d)\s+\$?(['"])(.*?)\1''', t, re.S)
            if m:
                body = m.group(2)
                ct = ctype_of(headers)
                if 'json' in ct:
                    kind = 'json'
                elif 'urlencoded' in ct or ('=' in body and not body.lstrip().startswith(('{', '[', '<'))):
                    kind = 'form'
            self.absorb(headers, query, body, kind)
        elif _REQ_LINE.match(text.split('\n', 1)[0].strip()):
            rq = parse_raw_request(text)
            target = rq['target']
            query = urllib.parse.urlsplit(target).query
            ct = ctype_of(rq['headers'])
            body = decode_bytes(rq['body'])
            kind = 'json' if 'json' in ct else ('form' if 'urlencoded' in ct else '')
            self.absorb(rq['headers'], query, body, kind)
        elif re.search(r'(?im)^[\w-]+\s*:', text):
            headers = parse_header_lines(text.replace('\r\n', '\n').split('\n'))
            if not headers:
                raise EVError('헤더 줄을 읽지 못했습니다.')
            self.absorb(headers)
        elif '=' in text:
            self.absorb([('Cookie', text.replace('\n', ' '))])
        else:
            raise EVError('무엇을 붙여 넣은 것인지 알 수 없습니다. Burp의 요청 원문 전체를 복사해 넣어 주세요.')
        if not self.cookies and not self.params and not any(
                SESSION_HEADER_RE.search(k) or (k not in _PLAIN_HEADERS and not k.startswith('sec-'))
                for k in self.headers):
            raise EVError('붙여 넣은 내용에 쿠키나 인증 헤더가 없습니다. 로그인한 뒤의 요청을 복사했는지 확인해 주세요.')
        return self.summary()

    def absorb_set_cookie(self, headers):
        with self.lock:
            for k, v in headers:
                if k.lower() != 'set-cookie':
                    continue
                first = v.split(';', 1)[0]
                name, sep, val = first.partition('=')
                name = name.strip()
                if not sep or not name:
                    continue
                attrs = v.lower()
                if val.strip() in ('', 'deleted', 'deleteMe') or re.search(r'max-age\s*=\s*0\b', attrs):
                    self.cookies.pop(name, None)
                else:
                    self.cookies[name] = val.strip()

    def cookie_header(self):
        with self.lock:
            return '; '.join('%s=%s' % (k, v) for k, v in self.cookies.items())

    def summary(self):
        return {'set': self.is_set(), 'cookies': list(self.cookies.keys()),
                'headers': len(self.headers), 'params': sorted(self.params.keys())[:40],
                'vars': sorted(self.vars.keys()), 'updated': self.updated,
                'dead': bool(self.dead and self.is_set()), 'env': list(self.env_names), 'ws': list(self.ws_names)}

    # ---- 저장해 두었다가 다시 쓰기(사용자가 켰을 때만)

    def export_state(self):
        with self.lock:
            skip = set(self.ws_names)       # 웹소켓에서 받은 값은 파일에 남기지 않는다(실행할 때마다 새로 받음)
            return {'cookies': [(k, v) for k, v in self.cookies.items() if k not in skip],
                    'headers': dict((k, v) for k, v in self.headers.items() if k not in skip),
                    'params': dict(self.params), 'updated': self.updated}

    def import_state(self, d):
        with self.lock:
            self.cookies = OrderedDict((str(k), str(v)) for k, v in (d.get('cookies') or []))
            self.headers = dict((str(k).lower(), str(v)) for k, v in (d.get('headers') or {}).items())
            self.params = dict((str(k), str(v)) for k, v in (d.get('params') or {}).items())
            self.vars = {}
            self.updated = str(d.get('updated') or '')
            self.dead = False


# ---------------------------------------------------------------- 세션 파일 보호(윈도우 DPAPI)

_DPAPI = {}


def dpapi(data, protect=True):
    """윈도우의 '지금 로그인한 계정'에 묶어 암호화(protect=True)하거나 푼다.

    같은 PC의 같은 윈도우 계정에서만 풀린다. 윈도우가 아니거나 실패하면 None.
    """
    if os.name != 'nt' or not data:
        return None
    try:
        import ctypes
        from ctypes import wintypes
        if not _DPAPI:
            class _Blob(ctypes.Structure):
                _fields_ = [('cbData', wintypes.DWORD), ('pbData', ctypes.POINTER(ctypes.c_char))]
            crypt32 = ctypes.windll.crypt32
            kernel32 = ctypes.windll.kernel32
            for fn in (crypt32.CryptProtectData, crypt32.CryptUnprotectData):
                fn.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                               ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob)]
                fn.restype = wintypes.BOOL
            kernel32.LocalFree.argtypes = [ctypes.c_void_p]
            kernel32.LocalFree.restype = ctypes.c_void_p
            _DPAPI.update(blob=_Blob, protect=crypt32.CryptProtectData,
                          unprotect=crypt32.CryptUnprotectData, free=kernel32.LocalFree)
        blob = _DPAPI['blob']
        buf = ctypes.create_string_buffer(data, len(data))
        src = blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        dst = blob()
        fn = _DPAPI['protect'] if protect else _DPAPI['unprotect']
        if not fn(ctypes.byref(src), None, None, None, None, 0x01, ctypes.byref(dst)):    # 0x01 = 창 띄우지 않기
            return None
        try:
            return ctypes.string_at(dst.pbData, dst.cbData)
        finally:
            _DPAPI['free'](ctypes.cast(dst.pbData, ctypes.c_void_p))
    except Exception:
        return None


SESSION_FILE_MAGIC = b'EVSESSION1 '


def pack_session(state):
    """세션 상태를 파일에 쓸 바이트로. 반환 (바이트, 암호화했는지)."""
    raw = json.dumps(state, ensure_ascii=False).encode('utf-8')
    enc = dpapi(raw, True)
    if enc is not None:
        return SESSION_FILE_MAGIC + b'dpapi\n' + enc, True
    return SESSION_FILE_MAGIC + b'plain\n' + raw, False


def unpack_session(data):
    """pack_session의 반대. 풀지 못하면 EVError."""
    if not data.startswith(SESSION_FILE_MAGIC):
        raise EVError('세션 파일이 아닙니다.')
    head, _, body = data.partition(b'\n')
    mode = head[len(SESSION_FILE_MAGIC):].strip()
    if mode == b'dpapi':
        raw = dpapi(body, False)
        if raw is None:
            raise EVError('저장된 세션을 풀지 못했습니다. 다른 PC나 다른 윈도우 계정에서 저장한 파일은 쓸 수 없습니다.')
    elif mode == b'plain':
        raw = body
    else:
        raise EVError('알 수 없는 세션 파일 형식입니다.')
    try:
        return json.loads(raw.decode('utf-8'))
    except Exception:
        raise EVError('저장된 세션 파일이 깨졌습니다.')


# ---------------------------------------------------------------- 서버와 주고받기

# 리다이렉트 주소가 로그인 화면처럼 생겼는지: 주소 전체가 아니라 경로 조각 하나하나로 본다
# (…/author/…, /lessons, ?session=, ;jsessionid= 같은 것에 걸리지 않게)
_LOGIN_SEG_RE = re.compile(r'(?i)^(?:log_?in\w*|logon\w*|sign_?in\w*|sso\w*|saml\d?|oauth\d?|auth|authorize|'
                           r'authenticate|cas|adfs|idp|session_?(?:expired?|timeout|out))$')
_LOGIN_HOST_RE = re.compile(r'(?i)^(?:sso|login|logon|signin|auth|idp|cas|adfs|accounts?)\d*$')


def loginish_url(url, host_too=False):
    """주소가 로그인(통합 로그인) 화면으로 보이면 True. host_too면 sso.회사.com 같은 호스트 이름도 본다."""
    sp = urllib.parse.urlsplit(url)
    for seg in sp.path.split('/'):
        seg = urllib.parse.unquote(seg.split(';', 1)[0])     # ;jsessionid=… 같은 경로 매개변수는 뺀다
        if '.' in seg:
            seg = seg.rsplit('.', 1)[0]                     # login.do, Login.aspx
        if seg and _LOGIN_SEG_RE.match(seg):
            return True
    if host_too:
        first = (sp.hostname or '').split('.', 1)[0]
        if first and _LOGIN_HOST_RE.match(first):
            return True
    return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Resp(object):
    def __init__(self, status, headers, body, url, history, cross=''):
        self.status = status
        self.headers = headers
        self.body = body
        self.url = url
        self.history = history
        self.cross = cross          # 다른 호스트로 넘기려 한 주소
        self._text = None

    @property
    def ctype(self):
        return ctype_of(self.headers)

    def text(self):
        if self._text is None:
            cs = charset_of(self.headers)
            if not cs:
                m = re.search(br'<meta[^>]+charset\s*=\s*["\']?([\w-]+)', self.body[:4096], re.I)
                if m:
                    cs = m.group(1).decode('ascii', 'replace')
            self._text = decode_bytes(self.body, cs)
        return self._text


def make_ssl_context(verify=True, legacy=False):
    ctx = ssl.create_default_context()
    if legacy:
        for ciphers in ('DEFAULT:@SECLEVEL=0', 'ALL:@SECLEVEL=0', 'ALL'):
            try:
                ctx.set_ciphers(ciphers)
                break
            except Exception:
                pass
        try:
            ctx.minimum_version = ssl.TLSVersion.TLSv1
        except Exception:
            pass
        ctx.options |= getattr(ssl, 'OP_LEGACY_SERVER_CONNECT', 0x4)
    if not verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def explain_net_error(e):
    s = str(getattr(e, 'reason', e))
    low = s.lower()
    if 'certificate_verify_failed' in low or 'certificate verify failed' in low:
        return ('서버 인증서를 검증하지 못했습니다. 사내 인증서라면 프로젝트 탭 아래 "HTTP 설정"에서 "인증서 검증"을 끄세요'
                '(예전 규칙은 http.verify_tls를 false로). (%s)' % s)
    if any(x in low for x in ('unsafe_legacy_renegotiation', 'handshake_failure', 'unsupported_protocol',
                              'dh_key_too_small', 'wrong_version_number', 'no protocols available',
                              'sslv3_alert', 'tlsv1_alert')):
        return ('TLS 연결에 실패했습니다. http 서버인데 https로 보냈는지(요청 노드의 "기본 URL") 먼저 확인하세요. '
                '오래된 서버라면 프로젝트 탭 아래 "HTTP 설정"에서 "구형 TLS 서버 허용"을 켜세요(예전 규칙은 http.tls_legacy를 true로). (%s)' % s)
    if 'getaddrinfo' in low or 'name or service not known' in low or '11001' in low:
        return '호스트 이름을 찾지 못했습니다. 주소(요청의 Host·주소 앞부분)를 확인하세요. (%s)' % s
    if 'refused' in low or '10061' in low:
        return '연결이 거부됐습니다. 주소·포트, 또는 프록시 설정을 확인하세요. (%s)' % s
    if 'timed out' in low or 'timeout' in low:
        return '응답이 없어 시간 초과됐습니다. (%s)' % s
    return '연결 오류: %s' % s


def _ascii_url(url):
    try:
        url.encode('ascii')
        return url
    except Exception:
        return urllib.parse.quote(url, safe="%/:=&?~#+!$,;'@()*[]")


def _latin1(v):
    try:
        v.encode('latin-1')
        return v
    except Exception:
        return v.encode('utf-8').decode('latin-1')


class Client(object):
    """프로파일대로 목록을 받고 eml을 내려받는다."""

    def __init__(self, profile, session, log=None):
        self.p = profile
        self.s = session
        self.log = log or (lambda msg: None)
        h = profile.get('http') or {}
        self.base = (profile.get('base_url') or '').rstrip('/')
        if not re.match(r'^https?://', self.base):
            raise ProfileError('base_url이 http:// 또는 https:// 로 시작해야 합니다.')
        self.home = urllib.parse.urlsplit(self.base).netloc
        self.timeout = float(h.get('timeout') or 60)
        self.delay = float(h.get('delay') if h.get('delay') is not None else 0.5)
        self.retries = int(h.get('retries') if h.get('retries') is not None else 2)
        proxy = (h.get('proxy') or '').strip()
        if proxy == 'system':
            ph = urllib.request.ProxyHandler()
        elif proxy:
            ph = urllib.request.ProxyHandler({'http': proxy, 'https': proxy})
        else:
            ph = urllib.request.ProxyHandler({})
        ctx = make_ssl_context(h.get('verify_tls', True) is not False, bool(h.get('tls_legacy')))
        self.opener = urllib.request.build_opener(ph, urllib.request.HTTPSHandler(context=ctx), _NoRedirect())
        self.last_at = 0.0
        self.count = 0
        self.follow_cross = False   # 다른 호스트로 넘기는 리다이렉트를 따라갈지(응답 그대로 저장할 때만)

    # ---- 낮은 수준

    def _throttle(self):
        wait = self.delay - (time.time() - self.last_at)
        if wait > 0:
            time.sleep(wait)
        self.last_at = time.time()

    def _once(self, method, url, headers, data):
        self._throttle()
        self.count += 1
        req = urllib.request.Request(_ascii_url(url), data=data, method=method)
        for k, v in headers.items():
            req.add_header(k, _latin1(v))
        try:
            r = self.opener.open(req, timeout=self.timeout)
            status = r.getcode()
        except urllib.error.HTTPError as e:
            r = e
            status = e.code
        try:
            raw = r.read()
            hdrs = list(r.headers.items())
        finally:
            try:
                r.close()
            except Exception:
                pass
        enc = hget(hdrs, 'content-encoding').lower()
        if enc or raw[:2] == b'\x1f\x8b':
            raw = decode_body([(k, v) for k, v in hdrs if k.lower() != 'transfer-encoding'], raw)
        return status, hdrs, raw

    def fetch(self, method, url, headers, data=None):
        history = []
        for _hop in range(6):
            host = urllib.parse.urlsplit(url).netloc
            h = OrderedDict(headers)
            h['Accept-Encoding'] = 'gzip, deflate'
            if not any(k.lower() == 'user-agent' for k in h):
                h['User-Agent'] = 'Mozilla/5.0'
            if host == self.home:
                ck = self.s.cookie_header()
                if ck:
                    h['Cookie'] = ck
            attempt = 0
            while True:
                try:
                    status, hdrs, body = self._once(method, url, h, data)
                    if status in (502, 503, 504) and attempt < self.retries:
                        raise IOError('HTTP %d' % status)
                    break
                except urllib.error.URLError as e:
                    err = e
                except (socket.timeout, ssl.SSLError, http.client.HTTPException, IOError, OSError) as e:
                    err = e
                attempt += 1
                if attempt > self.retries:
                    raise NetError(explain_net_error(err))
                self.log('  연결 문제로 다시 시도합니다(%d/%d): %s' % (attempt, self.retries, err))
                time.sleep(2 * attempt)
            if host == self.home:
                self.s.absorb_set_cookie(hdrs)
            loc = hget(hdrs, 'location')
            if status in (301, 302, 303, 307, 308) and loc:
                new = urllib.parse.urljoin(url, loc)
                history.append((status, new))
                if urllib.parse.urlsplit(new).netloc != self.home:
                    if not self.follow_cross or loginish_url(new, host_too=True):
                        return Resp(status, hdrs, body, url, history, cross=new)
                    # 파일 서버·CDN으로 넘기는 경우: 쿠키와 인증·세션 헤더는 빼고 따라간다
                    headers = OrderedDict((k, v) for k, v in headers.items()
                                          if k.lower() not in ('cookie', 'content-type')
                                          and not SESSION_HEADER_RE.search(k.lower()))
                    method, data, url = 'GET', None, new
                    continue
                if status in (301, 302, 303):
                    method, data = 'GET', None
                    headers = OrderedDict((k, v) for k, v in headers.items() if k.lower() != 'content-type')
                url = new
                continue
            return Resp(status, hdrs, body, url, history)
        raise FetchError('주소가 계속 다른 곳으로 넘어갑니다(리다이렉트 6회 초과).')

    def send(self, tpl, vars_):
        method = (tpl.get('method') or 'GET').upper()
        url = render_tpl(tpl.get('url') or '', vars_, self.s)
        if not re.match(r'^https?://', url):
            url = self.base + (url if url.startswith('/') else '/' + url)
        data = None
        body = tpl.get('body')
        if body not in (None, ''):
            data = render_tpl(body, vars_, self.s).encode(tpl.get('body_charset') or 'utf-8')
        headers = OrderedDict()
        for src in ((self.p.get('http') or {}).get('headers') or {}, tpl.get('headers') or {}):
            for k, v in src.items():
                headers[k] = render_tpl(v, vars_, self.s)
        # .env·웹소켓에서 받아 넣은 헤더는 요청 원문에 그 줄이 없어도 붙인다(사용자가 이 서버에 쓰라고 정해 둔 값)
        have = set(k.lower() for k in headers)
        for k in list(self.s.ws_names) + list(self.s.env_names):
            if k in self.s.headers and k not in have and k not in self.s.cookies:
                headers[k] = self.s.headers[k]
                have.add(k)
        return self.fetch(method, url, headers, data)

    # ---- 진단

    def diagnose(self, resp, strict403=True):
        """응답이 '로그인이 풀린 상태'로 보이면 그 까닭을, 아니면 ''.
        strict403=False면 403 한 번은 세션 탓으로 보지 않는다(프로젝트 실행은 연달아 날 때만 세션 만료로 본다)."""
        if resp.cross:
            return '다른 서버(%s)로 넘겨졌습니다. 통합 로그인 화면으로 보입니다.' % urllib.parse.urlsplit(resp.cross).netloc
        if resp.status == 401 or (resp.status == 403 and strict403):
            return '서버가 %d(권한 없음)을 돌려줬습니다.' % resp.status
        for _st, loc in resp.history:
            if loginish_url(loc):
                return '로그인 주소로 넘겨졌습니다: %s' % urllib.parse.urlsplit(loc).path
        if resp.body and not looks_like_eml(resp.body):
            head = resp.text()[:40000]
            for pat in ((self.p.get('session') or {}).get('expired_markers') or []):
                try:
                    if re.search(pat, head):
                        return '응답이 로그인 화면으로 보입니다(표지: %s).' % pat
                except re.error:
                    pass
        return ''

    def _refused(self, reason):
        """diagnose가 찾은 까닭으로 낼 오류. 세션을 쓰지 않는 규칙(공개 사이트)이면 세션 탓으로 돌리지 않는다."""
        if (self.p.get('session') or {}).get('needed', True):
            return SessionExpired('로그인 세션이 만료된 것 같습니다 — ' + reason)
        return FetchError('서버가 요청을 받아 주지 않았습니다 — ' + reason)

    @staticmethod
    def _peek(resp, n=160):
        t = resp.text()[:n].replace('\r', ' ').replace('\n', ' ')
        return t

    # ---- 높은 수준

    def prefetch(self):
        for step in ((self.p.get('session') or {}).get('prefetch') or []):
            resp = self.send(step.get('request') or {}, {})
            for name, rule in (step.get('extract') or {}).items():
                val = extract_value(rule, resp.text(), resp.headers)
                if val is None:
                    reason = self.diagnose(resp)
                    if reason:
                        raise self._refused(reason)
                    raise FetchError('미리 받기(prefetch) 응답에서 "%s" 값을 꺼내지 못했습니다(HTTP %d).'
                                     % (name, resp.status))
                self.s.vars[name] = val

    def fetch_list(self, folder_value, page_vars):
        vars_ = {'folder': folder_value}
        vars_.update(page_vars or {})
        resp = self.send(self.p['list']['request'], vars_)
        text = resp.text()
        items, why = None, ''
        try:
            items = parse_items(self.p['list'].get('parse'), text, vars_, self.s)
        except FetchError as e:
            why = str(e)
        if not items:
            reason = self.diagnose(resp)
            if reason:
                raise self._refused(reason)
            if items is None:
                raise FetchError('%s (HTTP %d, %s) 응답 앞부분: %s' % (
                    why, resp.status, resp.ctype or '형식 없음', self._peek(resp)))
            if resp.status >= 400:
                raise FetchError('목록 요청이 HTTP %d로 실패했습니다. 응답 앞부분: %s' % (resp.status, self._peek(resp)))
        return items, resp

    def download(self, item, folder_value):
        vars_ = dict(item)
        vars_['folder'] = folder_value
        dl = self.p.get('download') or {}
        steps = dl.get('steps') or []
        if not steps:
            raise ProfileError('download.steps가 비어 있습니다.')
        as_file = dl.get('save') == 'file'
        resp = None
        for i, step in enumerate(steps):
            self.follow_cross = as_file
            try:
                resp = self.send(step.get('request') or {}, vars_)
            finally:
                self.follow_cross = False
            for name, rule in (step.get('extract') or {}).items():
                val = extract_value(rule, resp.text(), resp.headers)
                if val is None:
                    reason = self.diagnose(resp)
                    if reason:
                        raise self._refused(reason)
                    raise FetchError('다운로드 %d단계 응답에서 "%s" 값을 꺼내지 못했습니다(HTTP %d). 응답 앞부분: %s'
                                     % (i + 1, name, resp.status, self._peek(resp)))
                vars_[name] = val
        if as_file:
            # 메일이 아닌 응답(HTML·JSON·파일)을 그대로 넣는 규칙: 실패 응답과 로그인 화면만 걸러 낸다
            reason = self.diagnose(resp)
            if reason:
                raise self._refused(reason)
            if resp.status >= 400:
                raise FetchError('다운로드 요청이 HTTP %d로 실패했습니다. 응답 앞부분: %s' % (resp.status, self._peek(resp)))
            if not resp.body:
                raise FetchError('다운로드 응답이 비어 있습니다(HTTP %d).' % resp.status)
            return resp.body, resp
        data = unwrap_eml(resp.body, dl.get('unwrap') or '')
        if not looks_like_eml(data):
            reason = self.diagnose(resp)
            if reason:
                raise self._refused(reason)
            raise FetchError('내려받은 것이 메일 원문이 아닙니다(HTTP %d, %s, %s). 응답 앞부분: %s' % (
                resp.status, resp.ctype or '형식 없음', human_size(len(resp.body)), self._peek(resp)))
        return data, resp


def paging_values(profile, n):
    """n번째(0부터) 쪽에 넣을 페이지 변수들."""
    pg = (profile.get('list') or {}).get('paging') or {}
    out = {}
    for name, info in (pg.get('vars') or {}).items():
        start = info.get('start', 1)
        if isinstance(start, (int, float)):
            out[name] = int(start + n * info.get('step', 1))
        else:
            out[name] = start
    return out


def item_key(profile, item, folder_value):
    vars_ = dict(item)
    vars_['folder'] = folder_value
    try:
        return render_tpl(profile.get('key') or '{{id}}', vars_, None)
    except EVError:
        return '%s/%s' % (folder_value, item.get('id', ''))


def validate_profile(p, need_download=True):
    """프로파일에서 바로 드러나는 문제를 우리말로 돌려준다.

    need_download=False면 목록까지만 만들어진 프로파일도 받아 준다("목록 시험"용).
    """
    errs = []
    if not isinstance(p, dict):
        return ['프로파일이 JSON 객체가 아닙니다.']
    if not re.match(r'^https?://', str(p.get('base_url') or '')):
        errs.append('base_url이 없거나 http(s)://로 시작하지 않습니다.')
    lst = p.get('list') or {}
    if not (lst.get('request') or {}).get('url'):
        errs.append('list.request.url이 없습니다.')
    parse = lst.get('parse') or {}
    if parse.get('type') not in ('json', 'regex'):
        errs.append('list.parse.type은 "json" 또는 "regex"여야 합니다.')
    if 'id' not in (parse.get('fields') or {}):
        errs.append('list.parse.fields에 "id"가 없습니다.')
    steps = (p.get('download') or {}).get('steps') or []
    if need_download:
        if not steps:
            errs.append('다운로드 단계(download.steps)가 아직 없습니다 — 목록까지만 만들어진 규칙입니다. '
                        '"조립" 탭의 블록 3에 다운로드 요청을 넣거나, "자동 분석"에서 eml 저장 요청을 캡처에 더해 주세요("목록 시험"은 지금도 됩니다).')
        elif not (steps[-1].get('request') or {}).get('url'):
            errs.append('download.steps의 마지막 단계에 request.url이 없습니다.')
    if not p.get('folders'):
        errs.append('folders가 비어 있습니다. 편지함 구분이 없으면 [{"name": "기본", "value": ""}]로 두세요.')
    return errs
