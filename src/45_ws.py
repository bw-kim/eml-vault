# ---------------------------------------------------------------- 웹소켓에서 로그인 쿠키 받기(PC의 SSO 에이전트)
#
# 사내 SSO 에이전트처럼 PC에 떠 있는 웹소켓(ws://127.0.0.1:포트/…)에 질의하면 로그인 쿠키를 알려 주는 경우,
# 실행할 때마다 거기서 새 쿠키를 받아 세션에 넣는다. 쿠키 값을 파일에 남기지 않아도 된다.
# 표준 라이브러리만으로, 쿠키를 받는 데 필요한 만큼만 RFC 6455를 구현한다(압축 확장은 쓰지 않는다).

WS_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
WS_SKIP_HEADERS = set(['host', 'upgrade', 'connection', 'sec-websocket-key', 'sec-websocket-version',
                       'sec-websocket-extensions', 'sec-websocket-accept', 'content-length', 'accept-encoding',
                       'transfer-encoding', 'proxy-connection'])
WS_MAX_MSG = 8 * 1024 * 1024
WS_TIMEOUT = 10
WS_TEST_REUSE = 120         # 테스트를 누를 때마다 받지 않게, 이만큼(초) 안에 받은 쿠키는 다시 쓴다
_COOKIE_ATTRS = set(['path', 'domain', 'expires', 'max-age', 'secure', 'httponly', 'samesite', 'priority', 'partitioned'])


class WsError(EVError):
    pass


class _WsClosed(Exception):
    pass


def ws_target(text, wss=False):
    """웹소켓 주소(ws://…, wss://…) 또는 Burp의 웹소켓 접속 요청 원문 →
    (보안 연결?, 호스트, 포트, 경로, Host 줄 값, [(헤더, 값)]). 원문에는 ws/wss가 안 나오므로 wss 인자로 정한다."""
    t = (text or '').strip()
    if not t:
        raise WsError('웹소켓 주소를 적어 주세요. 예: ws://127.0.0.1:12345/sso')
    headers = []
    url_re = r'(?i)^(wss?|https?)://([^/\s?#]+)(\S*)$'
    m = re.match(url_re, t)
    if m:
        scheme, hostport, path = m.group(1).lower(), m.group(2), m.group(3) or '/'
    else:
        lines = t.replace('\r\n', '\n').split('\n')
        mr = re.match(r'(?i)^GET\s+(\S+)(?:\s+HTTP/[\d.]+)?$', lines[0].strip())
        if not mr:
            raise WsError('웹소켓 주소(ws://…)나 Burp의 웹소켓 접속 요청 원문(GET … 과 Upgrade: websocket 줄)을 붙여 넣어 주세요.')
        for line in lines[1:]:
            if not line.strip():
                break
            k, sep, v = line.partition(':')
            if sep and k.strip():
                headers.append((k.strip(), v.strip()))
        target = mr.group(1)
        mu = re.match(url_re, target)
        if mu:
            scheme, hostport, path = mu.group(1).lower(), mu.group(2), mu.group(3) or '/'
        else:
            hostport = hget(headers, 'host')
            if not hostport:
                raise WsError('접속 요청 원문에 Host 줄이 없습니다. ws://호스트:포트/경로 꼴로 적어 주세요.')
            scheme, path = ('wss' if wss else 'ws'), target
    secure = scheme in ('wss', 'https')
    host, port = hostport, 443 if secure else 80
    mp = re.match(r'^\[?([^\]]+?)\]?:(\d+)$', hostport)
    if mp:
        host, port = mp.group(1), int(mp.group(2))
    if not path.startswith('/'):
        path = '/' + path
    headers = [(k, v) for k, v in headers if k.lower() not in WS_SKIP_HEADERS]     # 웹소켓 머리(키 등)는 연결할 때 새로 만든다
    return secure, host, port, path, hostport, headers


class WsConn(object):
    """열린 웹소켓 하나. 보내는 프레임은 가린다(mask), 받는 프레임은 조각(fragment)·ping을 처리한다."""

    def __init__(self, sock, buf=b''):
        self.sock = sock
        self.buf = buf

    def _read(self, n, deadline):
        while len(self.buf) < n:
            left = deadline - time.time()
            if left <= 0:
                raise socket.timeout('시간 초과')
            self.sock.settimeout(left)
            chunk = self.sock.recv(65536)
            if not chunk:
                raise _WsClosed()
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send(self, payload, opcode=1):
        if isinstance(payload, str):
            payload = payload.encode('utf-8')
        n = len(payload)
        head = bytearray([0x80 | opcode])
        if n < 126:
            head.append(0x80 | n)
        elif n < 65536:
            head.append(0x80 | 126)
            head += struct.pack('!H', n)
        else:
            head.append(0x80 | 127)
            head += struct.pack('!Q', n)
        mask = os.urandom(4)
        head += mask
        body = bytes(bytearray(c ^ mask[i % 4] for i, c in enumerate(bytearray(payload))))
        self.sock.sendall(bytes(head) + body)

    def recv(self, deadline):
        """메시지 하나(글자). 시간이 다 되면 None, 서버가 닫으면 _WsClosed."""
        parts, kind = [], None
        while True:
            try:
                b1, b2 = bytearray(self._read(2, deadline))
            except socket.timeout:
                return None
            fin, op, n = b1 & 0x80, b1 & 0x0f, b2 & 0x7f
            if n == 126:
                n = struct.unpack('!H', self._read(2, deadline))[0]
            elif n == 127:
                n = struct.unpack('!Q', self._read(8, deadline))[0]
            if n > WS_MAX_MSG:
                raise WsError('웹소켓 메시지가 너무 큽니다(%d바이트).' % n)
            mask = bytearray(self._read(4, deadline)) if b2 & 0x80 else None
            data = self._read(n, deadline) if n else b''
            if mask:
                data = bytes(bytearray(c ^ mask[i % 4] for i, c in enumerate(bytearray(data))))
            if op == 8:
                raise _WsClosed()
            if op == 9:
                self.send(data, 10)
                continue
            if op == 10:
                continue
            if op in (1, 2):
                parts, kind = [data], op
            elif op == 0 and kind is not None:
                parts.append(data)
            if fin and kind is not None:
                raw = b''.join(parts)
                return raw.decode('utf-8', 'replace') if kind == 1 else decode_bytes(raw)

    def close(self):
        try:
            self.send(struct.pack('!H', 1000), 8)
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


def ws_open(cfg, timeout=WS_TIMEOUT):
    """설정(cfg['target'] 등)대로 웹소켓에 연결한다(핸드셰이크까지)."""
    secure, host, port, path, hostport, headers = ws_target(cfg.get('target'), bool(cfg.get('wss')))
    try:
        sock = socket.create_connection((host, port), timeout=min(timeout, 10))
    except (OSError, socket.timeout) as e:
        raise WsError('웹소켓(%s:%d)에 연결하지 못했습니다: %s. SSO 에이전트가 떠 있는지(PC에 로그인했는지) 확인하세요.'
                      % (host, port, explain_net_error(e)))
    try:
        if secure:
            ctx = ssl.create_default_context()
            if not cfg.get('verify'):
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            sock = ctx.wrap_socket(sock, server_hostname=host)
        key = base64.b64encode(os.urandom(16)).decode('ascii')
        lines = ['GET %s HTTP/1.1' % path, 'Host: %s' % (hget(headers, 'host') or hostport), 'Upgrade: websocket',
                 'Connection: Upgrade', 'Sec-WebSocket-Key: %s' % key, 'Sec-WebSocket-Version: 13']
        for k, v in headers:
            if k.lower() not in WS_SKIP_HEADERS:
                lines.append('%s: %s' % (k, v))
        sock.settimeout(timeout)
        sock.sendall(('\r\n'.join(lines) + '\r\n\r\n').encode('utf-8'))
        buf = b''
        while b'\r\n\r\n' not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise WsError('웹소켓 서버가 접속 요청에 답하지 않고 끊었습니다.')
            buf += chunk
            if len(buf) > 65536:
                raise WsError('웹소켓 연결 응답이 너무 깁니다.')
        head, _, rest = buf.partition(b'\r\n\r\n')
        hl = decode_bytes(head).split('\r\n')
        ms = re.match(r'^HTTP/[\d.]+\s+(\d{3})', hl[0])
        code = int(ms.group(1)) if ms else 0
        if code != 101:
            raise WsError('웹소켓 서버가 연결을 받아 주지 않았습니다(%s). Burp에 기록된 접속 요청의 Origin·Cookie 같은 줄이 '
                          '필요할 수 있으니, 주소 대신 그 요청 원문 전체를 붙여 넣어 보세요.' % (hl[0][:80] or '응답 없음'))
        rh = parse_header_lines(hl[1:])
        want = base64.b64encode(hashlib.sha1((key + WS_GUID).encode('ascii')).digest()).decode('ascii')
        if hget(rh, 'sec-websocket-accept').strip() != want:
            raise WsError('웹소켓 연결 응답의 확인 값(Sec-WebSocket-Accept)이 맞지 않습니다.')
        return WsConn(sock, rest)
    except WsError:
        sock.close()
        raise
    except (OSError, socket.timeout, ssl.SSLError) as e:
        sock.close()
        raise WsError('웹소켓 연결 중 오류: %s' % explain_net_error(e))


def ws_messages(text):
    """보낼 메시지 칸: '---'만 있는 줄로 여러 개를 나눈다. 빈 칸이면 보내지 않고 기다리기만 한다."""
    out = [m.strip('\r\n') for m in re.split(r'(?m)^\s*---\s*$', text or '')]
    return [m for m in out if m.strip()]


def _plain_cookies(s):
    """'a=b; c=d' 또는 Set-Cookie 꼴('a=b; Path=/; HttpOnly')에서 쿠키 이름·값만."""
    s = re.sub(r'(?i)^\s*(set-)?cookie\s*:\s*', '', s or '')
    out = OrderedDict()
    for part in s.split(';'):
        k, sep, v = part.strip().partition('=')
        k = k.strip()
        if sep and k and k.lower() not in _COOKIE_ATTRS and re.match(r'^[!#$%&\'*+\-.^_`|~\w]+$', k):
            out[k] = v.strip().strip('"')
    return out


def _cookie_pairs(v):
    if isinstance(v, str):
        return _plain_cookies(v) if '=' in v else OrderedDict()
    if isinstance(v, dict):
        if 'name' in v and 'value' in v and isinstance(v['name'], str):
            return OrderedDict([(v['name'], to_scalar_str(v['value']))])
        if v and all(isinstance(x, (str, int, float)) and not isinstance(x, bool) for x in v.values()) \
                and all(re.match(r'^[\w.\-]+$', str(k)) for k in v):
            return OrderedDict((str(k), to_scalar_str(x)) for k, x in v.items())
        return OrderedDict()
    if isinstance(v, list):
        out = OrderedDict()
        for x in v:
            out.update(_cookie_pairs(x))
        return out
    return OrderedDict()


def ws_auto(text, obj):
    """추출 규칙 칸을 비웠을 때: 응답에서 쿠키처럼 생긴 것(이름에 cookie가 든 값, 'a=b; c=d' 글자)을 찾는다."""
    def walk(o, path):
        if isinstance(o, dict):
            for k, v in o.items():
                p = '%s.%s' % (path, k) if path else str(k)
                if re.search(r'cookie', str(k), re.I) and not re.search(r'(domain|path|expir|age|time)', str(k), re.I):
                    got = _cookie_pairs(v)
                    if got:
                        return got, p
                r = walk(v, p)
                if r:
                    return r
        elif isinstance(o, list):
            for i, v in enumerate(o):
                r = walk(v, '%s.%d' % (path, i) if path else str(i))
                if r:
                    return r
        return None
    if obj is not None:
        r = walk(obj, '')
        if r:
            return r[0], OrderedDict(), '응답 JSON의 %s' % r[1]
        return None
    t = (text or '').strip()
    if re.match(r'(?i)^(set-)?cookie\s*:', t) or re.match(r'^[\w.\-]+=[^;\s]*(\s*;\s*[\w.\-]+=[^;\s]*)*\s*;?$', t):
        ck = _plain_cookies(t)
        if ck:
            return ck, OrderedDict(), '응답 글자 전체(이름=값; 이름=값)'
    return None


def login_lines(text):
    """'이름=값; 이름=값' 줄은 쿠키, '헤더이름: 값' 줄은 헤더(Cookie: 는 쿠키로)."""
    ck, hd = OrderedDict(), OrderedDict()
    for line in (text or '').replace('\r', '').split('\n'):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        m = re.match(r'^([A-Za-z][\w-]*)\s*:\s*(.*)$', line)
        if m and m.group(1).lower() not in ('cookie', 'set-cookie'):
            hd[m.group(1).lower()] = m.group(2).strip()
        else:
            ck.update(_plain_cookies(line))
    return ck, hd


def ws_ref(ref, text, obj):
    """추출 규칙 칸의 {{…}}: {{json:경로}}, {{re:정규식}}, {{text}}, 뒤에 |필터."""
    base, flts = split_filters(ref)
    b = base.strip()
    if b == 'text':
        v = text
    elif b.startswith('json:'):
        got = jget(obj, b[5:].strip()) if obj is not None else None
        if isinstance(got, (dict, list)):
            # 쿠키 묶음({"SID": "…"}, [{"name":…, "value":…}])은 '이름=값; 이름=값'으로 — 추출 규칙 칸에 그 줄만 두면 쿠키가 된다
            ck = _cookie_pairs(got)
            v = '; '.join('%s=%s' % kv for kv in ck.items()) if ck else json.dumps(got, ensure_ascii=False)
        else:
            v = None if got is None else to_scalar_str(got)
    elif b.startswith('re:'):
        v = apply_filters(text, [b])
    else:
        raise WsError('추출 규칙 칸의 {{%s}}를 알 수 없습니다. {{json:경로}}, {{re:정규식}}, {{text}} 중 하나로 적어 주세요.' % ref)
    return apply_filters(v, flts)


def ws_make(make, text):
    """받은 메시지 하나로 쿠키·헤더를 만든다. 못 만들면 None. (쿠키, 헤더, 어떻게)"""
    obj = loads_lenient(text) if (text or '').strip()[:1] in ('{', '[') else None
    make = (make or '').strip()
    if not make:
        return ws_auto(text, obj)
    miss = []

    def sub(m):
        try:
            v = ws_ref(m.group(1), text, obj)
        except FlowItemError as e:
            raise WsError(str(e))
        if v is None or v == '':
            miss.append(m.group(1))
            return ''
        return v
    out = _FREF_RE.sub(sub, make)
    if miss:
        return None
    ck, hd = login_lines(out)
    if not ck and not hd:
        return None
    return ck, hd, '추출 규칙 칸대로'


def _mask_value(v):
    """화면에 보일 값: 짧은 값(8자 미만)은 그대로, 긴 값은 앞 3글자와 길이만."""
    v = v or ''
    return v if len(v) < 8 else '%s…(%d자)' % (v[:3], len(v))


def mask_text(text, limit=4000):
    """받은 메시지를 화면에 보여 줄 때: 키 이름은 두고 값만 가린다(쿠키 값이 화면·로그에 남지 않게)."""
    t = text or ''
    obj = loads_lenient(t) if t.strip()[:1] in ('{', '[') else None
    mv = _mask_value
    if obj is not None:
        def walk(o):
            if isinstance(o, dict):
                return OrderedDict((k, walk(v)) for k, v in o.items())
            if isinstance(o, list):
                return [walk(v) for v in o]
            if isinstance(o, str):
                return mv(o)
            return o
        out = json.dumps(walk(obj), ensure_ascii=False, indent=1)
    else:
        out = re.sub(r'(?<=[=:"\'])(\s*)([^\s;,&"\'<>]{8,})', lambda m: m.group(1) + mv(m.group(2)), t)
    return out[:limit] + ('\n…' if len(out) > limit else '')


_WS_PAIR_RE = re.compile(r'([A-Za-z_][\w.\-]*)\s*[=:]\s*"?([^\s;,&"<>]+)')


def _ws_field(expr, key, v, ck):
    v = v or ''
    shown = '; '.join('%s=%s' % (k, _mask_value(x)) for k, x in ck.items()) if ck else _mask_value(v)
    return OrderedDict([('expr', expr), ('key', key), ('value', shown), ('len', len(v)), ('cookies', list(ck.keys()))])


def ws_fields(text, limit=80):
    """받은 메시지에서 고를 수 있는 값(화면의 '받은 메시지에서 고르기'). 값은 가려서 돌려준다.
    [{expr: 추출 규칙 칸에 넣을 {{…}}, key: 경로·이름, value: 가린 값, len, cookies: 쿠키 묶음이면 쿠키 이름들}]"""
    t = text or ''
    obj = loads_lenient(t) if t.strip()[:1] in ('{', '[') else None
    out = []
    if obj is not None:
        def walk(o, path, key):
            if len(out) >= limit:
                return
            if isinstance(o, (dict, list)):
                # 묶음으로 내놓는 것은 이름에 cookie가 든 칸이나 [{name, value}] 목록뿐(data 같은 일반 칸을 쿠키로 오인하지 않게)
                named = isinstance(o, list) and o and all(isinstance(x, dict) and 'name' in x and 'value' in x for x in o)
                if path and (named or re.search(r'cookie', str(key), re.I)):
                    ck = _cookie_pairs(o)
                    if ck:
                        out.append(_ws_field('{{json:%s}}' % path, path, '', ck))
                items = list(o.items()) if isinstance(o, dict) else list(enumerate(o[:30]))
                for k, v in items:
                    walk(v, '%s.%s' % (path, k) if path else str(k), k)
                return
            s = '' if o is None else to_scalar_str(o)
            ck = _plain_cookies(s) if isinstance(o, str) and '=' in s else OrderedDict()
            if ck and not re.match(r'^\s*(?:(?:set-)?cookie\s*:\s*)?[\w.\-]+=[^;]*(?:;\s*[\w.\-]+(?:=[^;]*)?)*\s*;?\s*$', s, re.I):
                ck = OrderedDict()      # 주소 같은 글자는 쿠키 묶음으로 보지 않는다
            out.append(_ws_field('{{json:%s}}' % path, path, s, ck))
        walk(obj, '', '')
        return out
    whole = t.strip()
    if re.match(r'(?i)^(set-)?cookie\s*:', whole) or re.match(r'^[\w.\-]+=[^;\s]*(\s*;\s*[\w.\-]+=[^;\s]*)*\s*;?$', whole):
        ck = _plain_cookies(whole)
        if ck:
            out.append(_ws_field('{{text}}', '(메시지 전체)', whole, ck))
    seen = set()
    for m in _WS_PAIR_RE.finditer(t):
        k = m.group(1)
        if k.lower() in seen or k.lower() in ('http', 'https', 'ws', 'wss') or k.lower() in _COOKIE_ATTRS or len(out) >= limit:
            continue
        seen.add(k.lower())
        out.append(_ws_field('{{re:%s\\s*[=:]\\s*"?([^\\s;,&"<>]+)}}' % re.escape(k).replace('{', '').replace('}', ''),
                             k, m.group(2), OrderedDict()))
    if not out and whole:
        out.append(_ws_field('{{text}}', '(메시지 전체)', whole, OrderedDict()))
    return out


def ws_try_make(make, got):
    """받은 메시지들에 지금 추출 규칙 칸(비면 알아서 찾기)을 대 본다. 값은 돌려주지 않는다."""
    try:
        for x in got or []:
            r = ws_make(make, x)
            if r:
                return OrderedDict([('ok', True), ('cookies', list(r[0].keys())), ('headers', list(r[1].keys())), ('how', r[2])])
    except WsError as e:
        return OrderedDict([('ok', False), ('error', str(e))])
    if not got:
        return OrderedDict([('ok', False), ('error', '받은 메시지가 없습니다.')])
    return OrderedDict([('ok', False), ('error', '추출 규칙 칸의 값이 받은 메시지에 없습니다(빈 값).' if (make or '').strip()
                                          else '받은 메시지에서 쿠키처럼 생긴 값을 찾지 못했습니다. 아래에서 값을 골라 쿠키·헤더로 넣으세요.')])


def ws_look(cfg, quiet=1.5, most=20):
    """설정대로 보내고 오는 메시지를 모은다(쿠키는 만들지 않는다). 받은 뒤 quiet초 조용하면 끝, 전체는 기다릴 시간까지."""
    try:
        timeout = max(1.0, min(120.0, float(cfg.get('timeout') or WS_TIMEOUT)))
    except (TypeError, ValueError):
        timeout = float(WS_TIMEOUT)
    msgs = ws_messages(cfg.get('send'))
    conn = ws_open(cfg, timeout)
    got = []
    deadline = time.time() + timeout
    try:
        for i, m in enumerate(msgs):
            conn.send(m)
            if i < len(msgs) - 1:
                x = conn.recv(min(deadline, time.time() + 3))
                if x is not None:
                    got.append(x)
        while len(got) < most and time.time() < deadline:
            x = conn.recv(min(deadline, time.time() + quiet) if got else deadline)
            if x is None:
                break
            got.append(x)
    except _WsClosed:
        pass
    except (OSError, socket.timeout, ssl.SSLError) as e:
        if not got:
            raise WsError('웹소켓에서 받는 중 오류: %s' % explain_net_error(e))
    finally:
        conn.close()
    return got


def ws_login_fetch(cfg):
    """설정대로 웹소켓에 질의해 쿠키·헤더를 받는다. (쿠키, 헤더, 어떻게, 받은 메시지들)"""
    try:
        timeout = max(1.0, min(120.0, float(cfg.get('timeout') or WS_TIMEOUT)))
    except (TypeError, ValueError):
        timeout = float(WS_TIMEOUT)
    msgs = ws_messages(cfg.get('send'))
    make = cfg.get('make') or ''
    conn = ws_open(cfg, timeout)
    got, found = [], None
    deadline = time.time() + timeout
    try:
        for i, m in enumerate(msgs):
            conn.send(m)
            if i < len(msgs) - 1:       # 다음 것을 보내기 전에 답을 하나(3초까지) 기다린다
                x = conn.recv(min(deadline, time.time() + 3))
                if x is not None:
                    got.append(x)
                    found = found or ws_make(make, x)
        while found is None and time.time() < deadline:
            x = conn.recv(deadline)
            if x is None:
                break
            got.append(x)
            found = ws_make(make, x)
    except _WsClosed:
        pass
    except (OSError, socket.timeout, ssl.SSLError) as e:
        if found is None:
            raise WsError('웹소켓에서 받는 중 오류: %s' % explain_net_error(e))
    finally:
        conn.close()
    if found is None:
        e = WsError('웹소켓 응답에서 쿠키를 찾지 못했습니다(받은 메시지 %d개). %s'
                    % (len(got), '"만들기" 칸의 {{json:경로}}가 받은 메시지에 있는지 보세요.' if make.strip()
                       else '받은 메시지를 보고 "만들기" 칸에 쿠키 만드는 법을 적어 주세요.' if got
                       else '보낼 메시지가 맞는지, 기다릴 시간이 충분한지 보세요.'))
        e.got = got
        raise e
    return found[0], found[1], found[2], got


class WsLogin(object):
    """서버(호스트)마다 '웹소켓에서 로그인 쿠키 받기' 설정(보관함 폴더의 login_ws.json, 쿠키 값은 넣지 않는다)과
    마지막으로 받은 결과(메모리)."""
    KEYS = ('on', 'target', 'wss', 'verify', 'send', 'make', 'timeout')

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.last = {}          # 호스트 -> {'at', 't', 'ok', 'names', 'how', 'error', 'msgs'}

    def load(self):
        try:
            with io.open(self.path, 'r', encoding='utf-8') as fp:
                d = json.load(fp, object_pairs_hook=OrderedDict)
            return d if isinstance(d, dict) else OrderedDict()
        except (IOError, OSError, ValueError):
            return OrderedDict()

    def get(self, host):
        return self.load().get((host or '').lower())

    @classmethod
    def clean(cls, cfg):
        c = OrderedDict()
        c['on'] = bool(cfg.get('on', True))
        c['target'] = str(cfg.get('target') or '').strip()[:8000]
        c['wss'] = bool(cfg.get('wss'))
        c['verify'] = bool(cfg.get('verify'))
        c['send'] = str(cfg.get('send') or '')[:8000]
        c['make'] = str(cfg.get('make') or '')[:4000]
        try:
            c['timeout'] = max(1, min(120, int(float(cfg.get('timeout') or WS_TIMEOUT))))
        except (TypeError, ValueError):
            c['timeout'] = WS_TIMEOUT
        if c['target']:
            ws_target(c['target'], c['wss'])       # 형식이 틀리면 저장하기 전에 알린다
        return c

    def set(self, host, cfg):
        host = (host or '').strip().lower()
        if not host:
            raise EVError('어느 서버에 쓸 설정인지 골라 주세요.')
        with self.lock:
            d = self.load()
            if not cfg or not str(cfg.get('target') or '').strip():
                d.pop(host, None)
                self.last.pop(host, None)
            else:
                d[host] = self.clean(cfg)
            tmp = self.path + '.tmp'
            with io.open(tmp, 'w', encoding='utf-8') as fp:
                fp.write(json.dumps(d, ensure_ascii=False, indent=1))
            os.replace(tmp, self.path)
        return d.get(host)

    def info(self, hosts):
        d = self.load()
        out = OrderedDict()
        for h in hosts:
            c = d.get(h.lower())
            last = self.last.get(h.lower())
            if c or last:
                out[h] = OrderedDict([('cfg', c), ('last', dict((k, v) for k, v in (last or {}).items() if k != 't'))])
        return out
