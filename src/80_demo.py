
# ---------------------------------------------------------------- 연습용 가짜 웹메일
#
# 실제 웹메일에 손대기 전에 "캡처 → 분석 → 수집 → 검색" 흐름을 연습하고,
# 이 PC의 파이썬에서 프로그램이 제대로 도는지 확인하는 데 쓴다.
# 두 가지 모양을 흉내 낸다.
#   json : POST /api/mail/list (JSON)        + GET /api/mail/download?folder=&mailId=
#   html : GET  /mail/list.do?mbox=&page=    + GET /mail/downloadEml.do?mbox=&uid=

_DEMO_PEOPLE = [('김민수', 'minsu.kim'), ('이서연', 'seoyeon.lee'), ('박지훈', 'jihoon.park'),
                ('최유진', 'yujin.choi'), ('정하늘', 'haneul.jung'), ('보안관제팀', 'soc'),
                ('인사팀', 'hr'), ('John Carter', 'john.carter')]
_DEMO_TOPICS = [
    ('주간 보안 동향 보고', '이번 주 탐지 현황과 조치 결과를 공유드립니다. 악성 메일 차단 건수는 지난주보다 줄었습니다.',
     '주간보고_%d주차.hwp'),
    ('방화벽 정책 변경 요청', '신규 서비스 오픈에 따라 방화벽 정책 변경을 요청드립니다. 출발지와 목적지는 첨부 파일을 참고해 주세요.',
     '방화벽정책_변경요청서.xlsx'),
    ('회의록 공유', '오늘 진행한 정례 회의의 회의록을 공유합니다. 결정 사항과 담당자를 확인해 주세요.', None),
    ('출장 정산 안내', '출장 정산 서류는 이번 달 말일까지 제출해 주시기 바랍니다.', '출장정산서.pdf'),
    ('서버 정기 점검 일정', '다음 주 토요일 새벽에 서버 정기 점검이 있습니다. 점검 중에는 서비스가 잠시 중단됩니다.', None),
    ('보안 교육 신청 안내', '하반기 정보보호 교육 신청을 받습니다. 신청서는 인사팀으로 보내 주세요.', '교육신청서.docx'),
    ('VPN 계정 신청', '재택 근무를 위한 VPN 계정 신청 절차를 안내드립니다.', None),
    ('월간 예산 집행 현황', '이번 달 예산 집행 현황을 정리했습니다. 초과 집행 항목은 사유서를 제출해 주세요.', '예산집행현황.xlsx'),
    ('Firewall log review', 'Please review the attached firewall log summary before the weekly meeting.',
     'firewall-summary.csv'),
]
_DEMO_PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==')
_DEMO_ME = ('홍길동', 'gildong.hong@corp.example')


def _demo_mail(i, when, sent=False):
    """여러 가지 인코딩·구조가 섞인 견본 메일 한 통을 만든다. (바이트, 요약 dict)"""
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText
    from email.mime.application import MIMEApplication
    from email.mime.image import MIMEImage
    from email.header import Header
    name, local = _DEMO_PEOPLE[i % len(_DEMO_PEOPLE)]
    topic, text, att = _DEMO_TOPICS[i % len(_DEMO_TOPICS)]
    subject = '[%s] %s (%d차)' % ('공유' if i % 3 else '요청', topic, i + 1)
    body = '%s\n\n문서 번호: SEC-%04d\n담당: %s\n감사합니다.\n' % (text, 2000 + i, name)
    other = (name, local + '@corp.example')
    frm, to = (_DEMO_ME, other) if sent else (other, _DEMO_ME)
    style = i % 4
    cs = 'euc-kr' if style == 0 else 'utf-8'
    html_body = ('<html><body><p>%s</p><table border="1"><tr><td>문서 번호</td><td>SEC-%04d</td></tr>'
                 '<tr><td>담당</td><td>%s</td></tr></table><p>감사합니다.</p></body></html>' % (text, 2000 + i, name))
    if style == 0:
        core = MIMEText(body, 'plain', 'euc-kr')
    elif style == 1:
        core = MIMEMultipart('alternative')
        core.attach(MIMEText('HTML 메일입니다.', 'plain', 'utf-8'))
        core.attach(MIMEText(html_body, 'html', 'utf-8'))
    elif style == 2:
        if i % 8 == 2:
            core = MIMEMultipart('related')
            core.attach(MIMEText(html_body.replace('</body>', '<img src="cid:logo%d@demo"></body>' % i), 'html', 'utf-8'))
            img = MIMEImage(_DEMO_PNG, 'png')
            img.add_header('Content-ID', '<logo%d@demo>' % i)
            img.add_header('Content-Disposition', 'inline', filename='logo.png')
            core.attach(img)
        else:
            core = MIMEText(html_body, 'html', 'utf-8')
    else:
        core = MIMEText(body, 'plain', 'utf-8')
    att_name = None
    if att and i % 2 == 0:
        att_name = att % (i + 1) if '%d' in att else att
        msg = MIMEMultipart('mixed')
        msg.attach(core)
        part = MIMEApplication(('견본 첨부 %d' % i).encode('utf-8') * 20)
        if i % 4 == 0:
            part.add_header('Content-Disposition', 'attachment', filename=('utf-8', '', att_name))
        else:
            part['Content-Disposition'] = 'attachment; filename="%s"' % Header(att_name, 'utf-8').encode()
        msg.attach(part)
    else:
        msg = core
    raw8 = (i % 11 == 5)        # 인코딩 표시 없이 날것의 한글이 든 옛날식 제목
    msg['Subject'] = 'RAW8BITSUBJECT' if raw8 else Header(subject, cs).encode()
    msg['From'] = email.utils.formataddr(frm, cs)
    msg['To'] = email.utils.formataddr(to, cs)
    if i % 5 == 0:
        cc = _DEMO_PEOPLE[(i + 3) % len(_DEMO_PEOPLE)]
        msg['Cc'] = email.utils.formataddr((cc[0], cc[1] + '@corp.example'), cs)
    msg['Date'] = email.utils.format_datetime(when)
    msg['Message-ID'] = '<demo-%s-%d@corp.example>' % ('s' if sent else 'i', i)
    raw = msg.as_bytes()
    if raw8:
        raw = raw.replace(b'RAW8BITSUBJECT', subject.encode('cp949'))
    return raw, {'subject': subject, 'from_name': frm[0], 'from_addr': frm[1],
                 'date': when.strftime('%Y-%m-%d %H:%M'), 'size': len(raw), 'attach': bool(att_name)}


class DemoMailbox(object):

    def __init__(self, inbox=47, sent=9):
        self.lock = threading.Lock()
        self.sid = ''
        self.csrf = ''
        self.new_session()
        self.serial = 0
        self.folders = {'INBOX': [], 'Sent': []}
        kst = datetime.timezone(datetime.timedelta(hours=9))
        self.clock = datetime.datetime(2026, 11, 2, 9, 0, tzinfo=kst)
        self.uid = {'INBOX': 30000, 'Sent': 1200}
        for _ in range(inbox):
            self._add('INBOX')
        for _ in range(sent):
            self._add('Sent')

    def new_session(self):
        self.sid = 'D' + hashlib.sha1(os.urandom(16)).hexdigest()[:26]
        self.csrf = hashlib.sha1(os.urandom(16)).hexdigest()[:32]

    def _add(self, folder):
        self.clock += datetime.timedelta(hours=7, minutes=13)
        self.uid[folder] += 1
        raw, meta = _demo_mail(self.serial, self.clock, sent=(folder == 'Sent'))
        self.serial += 1
        meta['uid'] = self.uid[folder]
        meta['raw'] = raw
        self.folders[folder].insert(0, meta)        # 새 메일이 맨 위

    def add_new(self, n=3):
        with self.lock:
            for _ in range(n):
                self._add('INBOX')

    def page(self, folder, page, size):
        with self.lock:
            rows = list(self.folders.get(folder) or [])
        start = max(0, (page - 1) * size)
        return rows[start:start + size], len(rows)

    def find(self, folder, uid):
        with self.lock:
            for m in self.folders.get(folder) or []:
                if str(m['uid']) == str(uid):
                    return m
        return None

    def total(self):
        with self.lock:
            return sum(len(v) for v in self.folders.values())


class DemoHandler(http.server.BaseHTTPRequestHandler):
    box = None

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype='text/html; charset=utf-8', extra=None):
        if isinstance(body, str):
            body = body.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _authed(self):
        return cookies_of(list(self.headers.items())).get('DEMOSID') == self.box.sid

    def _to_login(self):
        self._send(302, '', extra={'Location': '/login.do'})

    def _eml(self, m, ctype):
        fn = safe_name(m['subject'], 60) + '.eml'
        self._send(200, m['raw'], ctype, {'Content-Disposition': content_disposition(fn)})

    def do_GET(self):
        box = self.box
        u = urllib.parse.urlsplit(self.path)
        q = dict((k, v[0]) for k, v in urllib.parse.parse_qs(u.query).items())
        if u.path == '/':
            return self._send(200, (
                '<html><head><meta charset="utf-8"><title>연습용 웹메일</title><script src="/static/app.js"></script></head><body>'
                '<h2>연습용 가짜 웹메일</h2><p>메일 %d통이 들어 있습니다.</p>'
                '<p>지금 유효한 세션(이 줄들을 "세션 붙여넣기"에 넣으면 됩니다):</p>'
                '<pre>Cookie: DEMOSID=%s\nX-CSRF-TOKEN: %s</pre>'
                '<ul><li><a href="/demo/login">브라우저로 로그인해서 목록 보기(html 모양)</a></li>'
                '<li><a href="/demo/add?n=3">새 메일 3통 도착시키기</a></li>'
                '<li><a href="/demo/expire">세션 끊기(로그아웃 흉내)</a></li></ul>'
                '<p>연습용 SSO 에이전트(웹소켓): <code>ws://%s/sso/agent</code> — 연결하면 인사 메시지가 오고, '
                '<code>{"cmd":"getCookie"}</code>를 보내면 지금 유효한 쿠키(<code>data.cookie</code>)와 CSRF 토큰(<code>data.csrf</code>)을 알려 줍니다.</p>'
                '<p>메일 원문을 JSON(base64)으로 주는 다운로드: <code>GET /api/mail/downloadJson?folder=INBOX&amp;mailId=번호</code> '
                '→ <code>{"code":0,"data":{"fileName":…,"content":"base64"}}</code></p></body></html>'
                % (box.total(), box.sid, box.csrf, html.escape(self.headers.get('Host') or '127.0.0.1'))))
        if u.path == '/static/app.js':
            return self._send(200, 'function readMail(mbox, uid){ location.href = "/mail/downloadEml.do?mbox=" + mbox + "&uid=" + uid; }',
                              'application/javascript')
        if u.path == '/login.do':
            return self._send(200, '<html><head><meta charset="utf-8"><title>로그인</title></head><body>'
                                   '<form method="post" action="/login.do" id="loginForm">아이디 <input name="userId"> '
                                   '비밀번호 <input type="password" name="userPw"><button>로그인</button></form></body></html>')
        if u.path == '/demo/login':
            return self._send(302, '', extra={'Set-Cookie': 'DEMOSID=%s; Path=/' % box.sid,
                                              'Location': '/mail/list.do?mbox=INBOX&page=1'})
        if u.path == '/demo/add':
            n = int(q.get('n') or 3)
            box.add_new(n)
            return self._send(200, '새 메일 %d통이 도착했습니다. <a href="/">돌아가기</a>' % n)
        if u.path == '/demo/expire':
            box.new_session()
            return self._send(200, '세션을 끊었습니다. 이전 쿠키는 이제 통하지 않습니다. <a href="/">돌아가기</a>')
        if u.path == '/sso/agent' and 'websocket' in (self.headers.get('Upgrade') or '').lower():
            return self._sso_agent()
        if u.path in ('/mail/list.do', '/mail/downloadEml.do', '/api/mail/download', '/api/mail/downloadJson') and not self._authed():
            return self._to_login()
        if u.path == '/mail/list.do':
            mbox = q.get('mbox') or 'INBOX'
            page = int(q.get('page') or 1)
            rows, total = box.page(mbox, page, 15)
            trs = []
            for k, m in enumerate(rows):
                trs.append(
                    '<tr class="%s">\n  <td><input type="checkbox" name="chk" value="%d"></td>\n'
                    '  <td class="from">%s</td>\n  <td class="subj"><a href="javascript:readMail(\'%s\',\'%d\')">%s</a>%s</td>\n'
                    '  <td class="date">%s</td>\n  <td class="size">%d</td>\n</tr>'
                    % ('unread' if k % 3 == 0 else 'read', m['uid'], html.escape(m['from_name']), mbox, m['uid'],
                       html.escape(m['subject']), ' <img src="/static/clip.png" alt="첨부">' if m['attach'] else '',
                       m['date'], m['size']))
            pages = (total + 14) // 15
            nav = ' '.join('<a href="/mail/list.do?mbox=%s&page=%d">%d</a>' % (mbox, p, p) for p in range(1, pages + 1))
            return self._send(200, (
                '<html><head><meta charset="utf-8"><title>%s</title><script src="/static/app.js"></script></head><body>\n'
                '<div class="folders"><a href="/mail/list.do?mbox=INBOX&page=1">받은편지함</a> '
                '<a href="/mail/list.do?mbox=Sent&page=1">보낸편지함</a></div>\n'
                '<form name="listForm"><input type="hidden" name="mbox" value="%s"><input type="hidden" name="page" value="%d">\n'
                '<table class="maillist">\n<tr><th></th><th>보낸사람</th><th>제목</th><th>날짜</th><th>크기</th></tr>\n%s\n</table></form>\n'
                '<div class="paging">전체 %d통 · %s</div></body></html>'
                % (mbox, mbox, page, '\n'.join(trs), total, nav)))
        if u.path == '/mail/downloadEml.do':
            m = box.find(q.get('mbox') or '', q.get('uid') or '')
            if not m:
                return self._send(404, '<html><body>메일이 없습니다.</body></html>')
            return self._eml(m, 'application/octet-stream')
        if u.path == '/api/mail/download':
            m = box.find(q.get('folder') or '', q.get('mailId') or '')
            if not m:
                return self._send(404, json.dumps({'code': 404, 'message': 'not found'}), 'application/json')
            return self._eml(m, 'message/rfc822')
        if u.path == '/api/mail/downloadJson':
            m = box.find(q.get('folder') or '', q.get('mailId') or '')
            if not m:
                return self._send(404, json.dumps({'code': 404, 'message': 'not found'}), 'application/json')
            return self._send(200, json.dumps({'code': 0, 'data': {
                'fileName': safe_name(m['subject'], 60) + '.eml', 'size': len(m['raw']),
                'content': base64.b64encode(m['raw']).decode('ascii')}}, ensure_ascii=False), 'application/json; charset=utf-8')
        self._send(404, 'not found', 'text/plain')

    def _sso_agent(self):
        """연습용 SSO 에이전트: 웹소켓으로 {"cmd":"getCookie"}를 받으면 지금 유효한 세션 쿠키를 알려 준다."""
        key = self.headers.get('Sec-WebSocket-Key') or ''
        acc = base64.b64encode(hashlib.sha1((key + WS_GUID).encode('ascii')).digest()).decode('ascii')
        self.send_response(101, 'Switching Protocols')
        self.send_header('Upgrade', 'websocket')
        self.send_header('Connection', 'Upgrade')
        self.send_header('Sec-WebSocket-Accept', acc)
        self.end_headers()
        self.wfile.flush()
        self.close_connection = True

        def send(obj):
            data = json.dumps(obj, ensure_ascii=False).encode('utf-8')
            n = len(data)
            head = bytes(bytearray([0x81, n])) if n < 126 else bytes(bytearray([0x81, 126])) + struct.pack('!H', n)
            self.wfile.write(head + data)
            self.wfile.flush()
        try:
            self.connection.settimeout(30)
            send({'type': 'hello', 'agent': 'demo-sso', 'version': '1.0'})
            while True:
                h2 = bytearray(self.rfile.read(2))
                if len(h2) < 2:
                    return
                op, n = h2[0] & 0x0f, h2[1] & 0x7f
                if n == 126:
                    n = struct.unpack('!H', self.rfile.read(2))[0]
                elif n == 127:
                    n = struct.unpack('!Q', self.rfile.read(8))[0]
                mask = bytearray(self.rfile.read(4)) if h2[1] & 0x80 else bytearray(4)
                data = bytes(bytearray(c ^ mask[i % 4] for i, c in enumerate(bytearray(self.rfile.read(n)))))
                if op == 8:
                    self.wfile.write(b'\x88\x00')
                    return
                if op != 1:
                    continue
                try:
                    req = json.loads(data.decode('utf-8'))
                except ValueError:
                    req = {}
                if isinstance(req, dict) and req.get('cmd') == 'getCookie':
                    send({'type': 'result', 'result': 'ok',
                          'data': {'cookie': 'DEMOSID=%s; lang=ko' % self.box.sid, 'csrf': self.box.csrf, 'user': 'demo'}})
                else:
                    send({'type': 'error', 'message': 'unknown cmd'})
        except (OSError, socket.timeout, ValueError):
            return

    def do_POST(self):
        box = self.box
        u = urllib.parse.urlsplit(self.path)
        n = int(self.headers.get('Content-Length') or 0)
        raw = self.rfile.read(n) if n else b''
        if u.path == '/api/mail/list':
            if not self._authed():
                return self._to_login()
            if self.headers.get('X-CSRF-TOKEN') != box.csrf:
                return self._send(403, json.dumps({'code': 403, 'message': 'bad csrf token'}), 'application/json')
            try:
                b = json.loads(raw.decode('utf-8'))
            except Exception:
                b = {}
            folder = b.get('folder') or 'INBOX'
            page = int(b.get('page') or 1)
            size = int(b.get('size') or 20)
            rows, total = box.page(folder, page, size)
            data = {'code': 0, 'message': 'OK', 'data': {
                'folder': folder, 'page': page, 'pageSize': size, 'total': total,
                'list': [{'mailId': m['uid'], 'folderName': folder, 'subject': m['subject'],
                          'fromName': m['from_name'], 'fromAddr': m['from_addr'], 'recvDate': m['date'],
                          'size': m['size'], 'hasAttach': m['attach'], 'read': k % 3 != 0}
                         for k, m in enumerate(rows)]}}
            return self._send(200, json.dumps(data, ensure_ascii=False), 'application/json; charset=utf-8')
        if u.path == '/login.do':
            return self._send(200, '<html><body>연습용이라 로그인 폼은 동작하지 않습니다. <a href="/demo/login">여기</a>를 누르세요.</body></html>')
        self._send(404, 'not found', 'text/plain')


def start_demo_server(port=0, box=None):
    box = box or DemoMailbox()
    handler = type('BoundDemo', (DemoHandler,), {'box': box})
    httpd = http.server.ThreadingHTTPServer(('127.0.0.1', port), handler)
    httpd.daemon_threads = True
    t = threading.Thread(target=httpd.serve_forever, name='ev-demo')
    t.daemon = True
    t.start()
    return httpd, box


def _raw_exchange(port, raw_req):
    s = socket.create_connection(('127.0.0.1', port), timeout=15)
    try:
        s.sendall(raw_req)
        chunks = []
        while True:
            b = s.recv(65536)
            if not b:
                break
            chunks.append(b)
    finally:
        s.close()
    return b''.join(chunks)


class Recorder(object):
    """브라우저+Burp 흉내: 요청을 보내고 주고받은 원문을 모아 Burp 'Save items' 꼴의 XML로 내놓는다."""

    def __init__(self, port, cookie):
        self.port = port
        self.cookie = cookie
        self.pairs = []

    def go(self, method, path, extra=None, body=b''):
        lines = ['%s %s HTTP/1.1' % (method, path), 'Host: 127.0.0.1:%d' % self.port,
                 'User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36',
                 'Accept: */*', 'Accept-Language: ko-KR,ko;q=0.9',
                 'Referer: http://127.0.0.1:%d/' % self.port,
                 'Cookie: %s' % self.cookie, 'Connection: close']
        lines += extra or []
        if body:
            lines.append('Content-Length: %d' % len(body))
        raw_req = ('\r\n'.join(lines) + '\r\n\r\n').encode('utf-8') + body
        raw_res = _raw_exchange(self.port, raw_req)
        self.pairs.append((method, path, raw_req, raw_res))
        return parse_raw_response(raw_res)

    def xml(self):
        b64 = lambda b: base64.b64encode(b).decode('ascii')
        stamp = time.strftime('%a %b %d %H:%M:%S KST %Y')
        out = ['<?xml version="1.0"?>', '<!DOCTYPE items [', '<!ELEMENT items (item*)>',
               '<!ATTLIST items burpVersion CDATA "">', '<!ATTLIST items exportTime CDATA "">',
               '<!ELEMENT item (time, url, host, port, protocol, method, path, extension, request, status, '
               'responselength, mimetype, response, comment)>',
               '<!ELEMENT time (#PCDATA)>', '<!ELEMENT url (#PCDATA)>', '<!ELEMENT host (#PCDATA)>',
               '<!ATTLIST host ip CDATA "">', '<!ELEMENT port (#PCDATA)>', '<!ELEMENT protocol (#PCDATA)>',
               '<!ELEMENT method (#PCDATA)>', '<!ELEMENT path (#PCDATA)>', '<!ELEMENT extension (#PCDATA)>',
               '<!ELEMENT request (#PCDATA)>', '<!ATTLIST request base64 (true|false) "false">',
               '<!ELEMENT status (#PCDATA)>', '<!ELEMENT responselength (#PCDATA)>', '<!ELEMENT mimetype (#PCDATA)>',
               '<!ELEMENT response (#PCDATA)>', '<!ATTLIST response base64 (true|false) "false">',
               '<!ELEMENT comment (#PCDATA)>', ']>',
               '<items burpVersion="2024.5.5" exportTime="%s">' % stamp]
        for method, path, raw_req, raw_res in self.pairs:
            st, _h, _b = parse_raw_response(raw_res)
            out += ['  <item>', '    <time>%s</time>' % stamp,
                    '    <url><![CDATA[http://127.0.0.1:%d%s]]></url>' % (self.port, path),
                    '    <host ip="127.0.0.1">127.0.0.1</host>', '    <port>%d</port>' % self.port,
                    '    <protocol>http</protocol>', '    <method><![CDATA[%s]]></method>' % method,
                    '    <path><![CDATA[%s]]></path>' % path, '    <extension>null</extension>',
                    '    <request base64="true"><![CDATA[%s]]></request>' % b64(raw_req),
                    '    <status>%d</status>' % st, '    <responselength>%d</responselength>' % len(raw_res),
                    '    <mimetype></mimetype>',
                    '    <response base64="true"><![CDATA[%s]]></response>' % b64(raw_res),
                    '    <comment></comment>', '  </item>']
        out.append('</items>')
        return '\n'.join(out).encode('utf-8')


def demo_capture(port, box, style='json'):
    """가짜 웹메일을 브라우저처럼 돌아다니며 Burp의 'Save items'와 같은 꼴의 XML을 만든다."""
    rec = Recorder(port, 'DEMOSID=%s; lang=ko' % box.sid)
    go = rec.go
    go('GET', '/')
    go('GET', '/static/app.js')
    if style == 'json':
        hdr = ['Content-Type: application/json', 'X-Requested-With: XMLHttpRequest', 'X-CSRF-TOKEN: %s' % box.csrf]

        def lst(folder, page):
            b = json.dumps(OrderedDict([('folder', folder), ('page', page), ('size', 20), ('sort', 'date')])).encode('utf-8')
            _st, _h, body = go('POST', '/api/mail/list', hdr, b)
            return [m['mailId'] for m in json.loads(body.decode('utf-8'))['data']['list']]

        p1 = lst('INBOX', 1)
        go('GET', '/api/mail/download?folder=INBOX&mailId=%d' % p1[1])
        go('GET', '/api/mail/download?folder=INBOX&mailId=%d' % p1[4])
        p2 = lst('INBOX', 2)
        go('GET', '/api/mail/download?folder=INBOX&mailId=%d' % p2[0])
        lst('Sent', 1)
    else:
        def lst(mbox, page):
            _st, _h, body = go('GET', '/mail/list.do?mbox=%s&page=%d' % (mbox, page))
            return re.findall(r'name="chk" value="(\d+)"', body.decode('utf-8'))

        p1 = lst('INBOX', 1)
        go('GET', '/mail/downloadEml.do?mbox=INBOX&uid=%s' % p1[1])
        go('GET', '/mail/downloadEml.do?mbox=INBOX&uid=%s' % p1[4])
        p2 = lst('INBOX', 2)
        go('GET', '/mail/downloadEml.do?mbox=INBOX&uid=%s' % p2[0])
        lst('Sent', 1)

    return rec.xml()


def _selftest_session(app, box, check):
    """세션을 저장해 두었다가 프로그램을 다시 켠 것처럼 불러와 그대로 쓸 수 있는지."""
    app.save_session()
    with open(app.session_path, 'rb') as f:
        raw = f.read()
    if os.name == 'nt':
        check('세션 저장: 파일에 쿠키 값이 그대로 보이지 않음(암호화)',
              app.session_encrypted and box.sid.encode('ascii') not in raw and box.csrf.encode('ascii') not in raw)
    else:
        check('세션 저장: 파일로 저장됨(윈도우가 아니라 암호화 없이)', box.sid.encode('ascii') in raw)
    app2 = App(app.data_dir)                # 프로그램을 다시 켠 것과 같다
    try:
        same = app2.session.cookies.get('DEMOSID') == box.sid and app2.session_summary()['saved']
        box.add_new(1)
        app2.job.run_sync(None, 'quick')
        check('세션 저장: 다시 켜도 붙여 넣지 않고 받기', same and app2.job.stats['new'] == 1,
              '새로 %d통' % app2.job.stats['new'])
    except EVError as e:
        check('세션 저장: 다시 켜도 붙여 넣지 않고 받기', False, e)
    finally:
        app2.store.close()
    with open(app.session_path, 'wb') as f:      # 다른 PC·다른 계정에서 가져온 파일인 셈
        f.write(SESSION_FILE_MAGIC + b'dpapi\n' + b'\x00' * 64)
    app3 = App(app.data_dir)
    try:
        check('세션 저장: 못 푸는 파일은 까닭을 알리고 세션 없음으로', not app3.session.is_set() and bool(app3.session_note),
              app3.session_note[:40])
    finally:
        app3.store.close()
    app.forget_session()
    check('세션 저장: 지우면 파일도 없어짐', not os.path.exists(app.session_path))


def _selftest_ui(app, check):
    """화면 서버를 잠깐 띄워, 브라우저처럼 연결 하나를 계속 쓰면서 요청을 이어 보내 본다."""
    import http.client
    handler = type('BoundHandler', (Handler,), {'app': app, 'port': 0})
    httpd = _Server(('127.0.0.1', 0), handler)
    handler.port = port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, name='ev-selftest-ui').start()
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=10)

    def call(method, path, body=None, headers=None):
        hs = {'Host': '127.0.0.1:%d' % port}
        hs.update(headers or {})
        conn.request(method, path, body=body, headers=hs)
        r = conn.getresponse()
        return r.status, r.read()

    try:
        st, body = call('GET', '/')
        check('화면 서버: 첫 화면', st == 200 and APP_NAME.encode('utf-8') in body, 'HTTP %d' % st)
        # 본문을 읽지 않는 처리기 뒤에도 같은 연결의 다음 요청이 멀쩡해야 한다
        seq = []
        for path in ('/api/errors/retry', '/api/job/reindex'):
            seq.append(call('POST', path, b'{}', {'X-EV': '1', 'Content-Type': 'application/json'})[0])
            seq.append(call('GET', '/api/job?since=0')[0])
        check('화면 서버: 요청을 이어 보내도 섞이지 않음', seq == [200, 200, 200, 200], seq)
        st1 = call('POST', '/api/job/stop', b'{}', {'Content-Type': 'application/json'})[0]    # 표식 헤더 없음
        st2 = call('GET', '/api/state')[0]
        check('화면 서버: 다른 사이트가 보낸 꼴의 요청은 거절', st1 == 403 and st2 == 200, [st1, st2])
        jh = {'X-EV': '1', 'Content-Type': 'application/json'}
        st, body = call('POST', '/api/session', json.dumps({'text': 'Cookie: SELFTEST=abcdef123456', 'remember': True}), jh)
        on = st == 200 and json.loads(body.decode('utf-8')).get('saved') and os.path.isfile(app.session_path)
        st, body = call('POST', '/api/session', json.dumps({'text': '', 'remember': False}), jh)
        off = st == 200 and json.loads(body.decode('utf-8')).get('set') and not os.path.exists(app.session_path)
        call('POST', '/api/session', json.dumps({'text': '', 'remember': True}), jh)
        st, body = call('POST', '/api/session/clear', b'{}', jh)
        gone = st == 200 and not json.loads(body.decode('utf-8')).get('set') and not os.path.exists(app.session_path)
        check('화면 서버: 세션 저장 켜기·끄기·지우기', on and off and gone, [bool(on), bool(off), bool(gone)])
        st3 = call('GET', '/api/state', headers={'Host': 'evil.example:%d' % port})[0]
        check('화면 서버: 다른 이름으로 들어온 요청은 거절', st3 == 403, st3)
        for _ in range(50):
            if not app.job.running():
                break
            time.sleep(0.1)
    except Exception as e:
        check('화면 서버', False, e)
    finally:
        conn.close()
        httpd.shutdown()
        httpd.server_close()


def run_selftest(keep=False):
    """가짜 웹메일로 분석→수집→검색을 끝까지 돌려 본다. 모두 통과하면 True."""
    import tempfile
    tmp = tempfile.mkdtemp(prefix='emlvault_selftest_')
    results = []

    def check(name, cond, detail=''):
        results.append(bool(cond))
        print('[%s] %s%s' % ('통과' if cond else '실패', name, (' — ' + str(detail)) if detail != '' else ''))

    print('%s %s 자가 시험 (파이썬 %s, SQLite %s)' % (APP_NAME, VERSION, sys.version.split()[0], sqlite3.sqlite_version))
    httpd = None
    apps = []
    try:
        for style in ('json', 'html'):
            print('--- %s 모양 웹메일' % style)
            if httpd is not None:
                httpd.shutdown()
                httpd.server_close()
            httpd, box = start_demo_server(0)
            port = httpd.server_address[1]
            app = App(os.path.join(tmp, style))
            apps.append(app)
            app.load_capture_bytes(demo_capture(port, box, style), style)
            try:
                res = app.analyze()
            except EVError as e:
                check('자동 분석', False, e)
                continue
            if not res['complete']:
                check('자동 분석', False, ' / '.join(st.get('text', '') for st in res['stages'].values() if not st.get('ok')))
                continue
            p = res['profile']
            p['http']['delay'] = 0
            p['http']['retries'] = 0
            app.save_profile_text(json.dumps(p, ensure_ascii=False))
            check('자동 분석', True, '목록 #%d, 다운로드 %s' % (res['list_idx'], res['download_idx']))
            pv = ((p['list'].get('paging') or {}).get('vars') or {}).get('page') or {}
            check('페이지 넘김 찾기', pv.get('start') == 1 and pv.get('step') == 1, pv)
            check('편지함 구분 찾기', [f['value'] for f in p['folders']] == ['INBOX', 'Sent'], [f['value'] for f in p['folders']])
            app.job.run_sync(None, 'full')
            st = app.store.stats()
            check('전체 받기', st['mails'] == box.total() and app.job.stats['failed'] == 0,
                  '%d/%d통, 실패 %d' % (st['mails'], box.total(), app.job.stats['failed']))
            app.job.run_sync(None, 'quick')
            check('다시 돌리면 새로 받는 것 없음', app.job.stats['new'] == 0, '새로 %d통' % app.job.stats['new'])
            box.add_new(3)
            app.job.run_sync(None, 'quick')
            check('새 메일 3통만 받기', app.job.stats['new'] == 3, '새로 %d통' % app.job.stats['new'])
            s = app.store.search
            n_all = app.store.stats()['mails']
            check('검색: 한글 두 글자(방화)', s(q='방화')['total'] > 0, s(q='방화')['total'])
            check('검색: 조사 붙은 낱말(정책 → "정책 변경을")', s(body='정책')['total'] > 0)
            check('검색: 이어진 구("정책 변경")', 0 < s(q='"정책 변경"')['total'] <= s(q='정책')['total'])
            check('검색: 보낸사람 이름', s(frm='김민수')['total'] > 0, s(frm='김민수')['total'])
            check('검색: 보낸사람 주소', s(frm='minsu.kim@corp.example')['total'] > 0)
            check('검색: 받는사람', s(to='홍길동')['total'] > 0)
            check('검색: 첨부파일명(xlsx)', s(attach='xlsx')['total'] > 0, s(attach='xlsx')['total'])
            check('검색: 첨부파일명(한글)', s(attach='주간보고')['total'] > 0)
            check('검색: 문서 번호(SEC-2003)', s(q='SEC-2003')['total'] == 1, s(q='SEC-2003')['total'])
            check('검색: 영문 앞부분(fire)', s(q='fire')['total'] > 0)
            check('검색: 제외(-방화벽)', s(q='-방화벽')['total'] == n_all - s(q='방화벽')['total'])
            check('검색: 낱말 중간(wall, 느린 방식)', s(q='wall', exact=True)['total'] > 0)
            check('검색: 한 글자(차)', s(subject='차')['total'] > 0)
            check('검색: 날것 한글 제목 복원', s(subject='점검')['total'] > 0 or s(subject='신청')['total'] > 0)
            box.new_session()
            try:
                box.add_new(1)
                app.job.run_sync(None, 'quick')
                check('세션 끊김 알아채기', False, '끊긴 줄 모르고 지나감')
            except SessionExpired as e:
                check('세션 끊김 알아채기', True, str(e)[:60])
            except EVError as e:
                check('세션 끊김 알아채기', False, e)
            app.session.load_text('Cookie: DEMOSID=%s\nX-CSRF-TOKEN: %s' % (box.sid, box.csrf))
            app.job.run_sync(None, 'quick')
            check('세션 다시 넣고 이어 받기', app.job.stats['new'] == 1, '새로 %d통' % app.job.stats['new'])
            # 색인(mail.db)을 통째로 잃어도 eml 파일에서 되살아나는지
            n_before = app.store.stats()['mails']
            data_dir = app.store.dir
            app.store.close()
            for suffix in ('', '-wal', '-shm'):
                try:
                    os.remove(os.path.join(data_dir, 'mail.db' + suffix))
                except OSError:
                    pass
            app.store = Store(data_dir)
            app.store.reindex()
            n_files = sum(1 for _r, _d, fs in os.walk(app.store.eml_dir) for f in fs if f.endswith('.eml'))
            n_now = app.store.stats()['mails']
            check('색인을 잃어도 eml 파일에서 되살리기', n_now == n_before and n_files == n_before,
                  '%d통 → %d통, 파일 %d개' % (n_before, n_now, n_files))
            app.job.run_sync(None, 'full')
            fnames = sorted(f['name'] for f in app.store.stats()['folders'])
            check('되살린 뒤 다시 받아도 겹쳐 쌓이지 않음',
                  app.job.stats['new'] == 0 and app.store.stats()['mails'] == n_before and fnames == ['INBOX', 'Sent'],
                  '새로 %d통, 편지함 %s' % (app.job.stats['new'], ', '.join(fnames)))
            rep = structure_report(app.capture, app.analysis)
            check('구조 요약에 세션 값이 새지 않음', box.sid not in rep and 'corp.example' not in rep)
        if apps:
            _selftest_session(apps[-1], box, check)
            _selftest_ui(apps[-1], check)
        check('전문 검색(FTS5) 사용 가능', apps and apps[0].store.fts,
              '' if apps and apps[0].store.fts else '없어도 동작하지만 검색이 느립니다')
    finally:
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        for a in apps:
            a.store.close()
        if not keep:
            shutil.rmtree(tmp, ignore_errors=True)
        else:
            print('시험 자료를 남겨 두었습니다: %s' % tmp)
    ok = all(results) and bool(results)
    print('=== %s (%d개 중 %d개 통과)' % ('모두 통과' if ok else '실패한 항목이 있습니다', len(results), sum(results)))
    return ok
