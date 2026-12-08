# -*- coding: utf-8 -*-
"""여러 모양의 웹메일을 흉내 내어 자동 분석기가 버티는지 본다.

    python tests/test_variants.py           (전부)
    python tests/test_variants.py chain -v  (이름에 chain이 든 것만, 프로파일도 출력)

emlvault.py 안의 자가 시험(selftest)은 가장 흔한 두 모양만 본다. 여기서는
오프셋 페이징, 경로에 박힌 식별자, 합성 키, 두 단계 다운로드, 리다이렉트,
zip 응답, 다운로드 1건뿐인 캡처, HAR 입력처럼 더 까다로운 경우를 본다.
"""
import base64
import http.server
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import urllib.parse
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('ev', os.path.join(HERE, '..', 'emlvault.py'))
ev = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ev)

VERBOSE = '-v' in sys.argv
ONLY = [a for a in sys.argv[1:] if not a.startswith('-')]


def uuid_of(uid):
    return '%08x-0000-4000-8000-%012x' % (uid, uid * 7919)


class Variant(object):
    """웹메일 한 가지 모양. handle()은 (코드, 본문, 형식, 추가헤더)를 돌려준다."""
    name = ''
    folders = ['INBOX', 'Sent']       # 프로파일에 잡혀야 하는 편지함 값
    downloads = 3                     # 캡처에 넣을 다운로드 수

    def __init__(self, box):
        self.box = box
        self.tickets = {}

    def authed(self, h):
        return ev.cookies_of(list(h.headers.items())).get('DEMOSID') == self.box.sid

    def eml(self, m, ctype='application/octet-stream'):
        return 200, m['raw'], ctype, {'Content-Disposition': ev.content_disposition('mail_%d.eml' % m['uid'])}

    def handle(self, h, method, path, q, body):
        raise NotImplementedError

    def record(self, rec):
        raise NotImplementedError


class RestOffsetUuid(Variant):
    """GET 목록, offset 페이징, 숫자 편지함 번호, 캐시 방지 값, 경로에 든 uuid."""
    name = 'rest_offset_uuid'
    folders = ['1', '5']
    FMAP = {'1': 'INBOX', '5': 'Sent'}

    def handle(self, h, method, path, q, body):
        if path == '/rest/messages':
            folder = self.FMAP.get(q.get('box', '1'), 'INBOX')
            off, lim = int(q.get('offset', 0)), int(q.get('limit', 25))
            rows, total = self.box.page(folder, off // lim + 1, lim)
            return 200, json.dumps({'result': {'total': total, 'items': [
                {'id': uuid_of(m['uid']), 'subject': m['subject'],
                 'sender': {'name': m['from_name'], 'address': m['from_addr']},
                 'received': m['date'], 'bytes': m['size'], 'flags': ['seen'] if i % 2 else []}
                for i, m in enumerate(rows)]}}, ensure_ascii=False), 'application/json', {}
        if path.startswith('/rest/messages/') and path.endswith('/raw'):
            want = path.split('/')[3]
            for folder in ('INBOX', 'Sent'):
                for m in self.box.folders[folder]:
                    if uuid_of(m['uid']) == want:
                        return self.eml(m, 'message/rfc822')
            return 404, '{}', 'application/json', {}

    def record(self, rec):
        t = 1765000000000

        def lst(box, off):
            _s, _h, b = rec.go('GET', '/rest/messages?box=%s&offset=%d&limit=25&_=%d' % (box, off, t + off + int(box)))
            return [m['id'] for m in json.loads(b.decode('utf-8'))['result']['items']]
        p1 = lst('1', 0)
        rec.go('GET', '/rest/messages/%s/raw' % p1[2])
        rec.go('GET', '/rest/messages/%s/raw' % p1[7])
        p2 = lst('1', 25)
        rec.go('GET', '/rest/messages/%s/raw' % p2[1])
        lst('5', 0)


class FormCompound(Variant):
    """POST 폼 목록, 다운로드 열쇠가 'INBOX:30046' 같은 합성 값, 파라미터로 가는 CSRF 토큰."""
    name = 'form_compound'

    def handle(self, h, method, path, q, body):
        f = dict((k, v[0]) for k, v in urllib.parse.parse_qs(body.decode('utf-8')).items())
        if path in ('/webmail/list.do', '/webmail/export.do') and f.get('_csrf') != self.box.csrf:
            return 403, '<html><body>잘못된 요청입니다.</body></html>', 'text/html; charset=utf-8', {}
        if path == '/webmail/list.do':
            rows, total = self.box.page(f.get('folder', 'INBOX'), int(f.get('pageNo', 1)), int(f.get('rows', 20)))
            return 200, json.dumps({'records': total, 'rows': [
                {'uid': m['uid'], 'title': m['subject'], 'from': m['from_name'], 'date': m['date'],
                 'size': m['size']} for m in rows]}, ensure_ascii=False), 'application/json', {}
        if path == '/webmail/export.do':
            folder, _, uid = f.get('msgKey', '').partition(':')
            m = self.box.find(folder, uid)
            return self.eml(m) if m else (404, 'not found', 'text/plain', {})

    def record(self, rec):
        hdr = ['Content-Type: application/x-www-form-urlencoded']

        def lst(folder, page):
            b = ('folder=%s&pageNo=%d&rows=20&_csrf=%s' % (folder, page, self.box.csrf)).encode()
            _s, _h, body = rec.go('POST', '/webmail/list.do', hdr, b)
            return [m['uid'] for m in json.loads(body.decode('utf-8'))['rows']]

        def dl(uid):
            rec.go('POST', '/webmail/export.do', hdr,
                   ('msgKey=INBOX%%3A%d&fmt=eml&_csrf=%s' % (uid, self.box.csrf)).encode())
        p1 = lst('INBOX', 1)
        dl(p1[0])
        dl(p1[3])
        p2 = lst('INBOX', 2)
        dl(p2[5])
        lst('Sent', 1)


class ChainTicket(Variant):
    """먼저 내보내기 표(ticket)를 받고, 그 표로 내려받는 두 단계."""
    name = 'chain_ticket'

    def handle(self, h, method, path, q, body):
        if path == '/api/v2/mails':
            rows, total = self.box.page(q.get('folder', 'INBOX'), int(q.get('page', 1)), 20)
            return 200, json.dumps({'total': total, 'items': [
                {'seq': m['uid'], 'subject': m['subject'], 'fromName': m['from_name'], 'sentAt': m['date']}
                for m in rows]}, ensure_ascii=False), 'application/json', {}
        if path == '/api/v2/export' and method == 'POST':
            b = json.loads(body.decode('utf-8'))
            folder = b.get('folder', 'INBOX')
            m = self.box.find(folder, b['seqs'][0])
            if not m:
                return 404, json.dumps({'ok': False}), 'application/json', {}
            ticket = base64.b16encode(os.urandom(12)).decode().lower()
            self.tickets[ticket] = m
            return 200, json.dumps({'ok': True, 'ticket': ticket, 'expires': 60}), 'application/json', {}
        if path.startswith('/api/v2/export/'):
            m = self.tickets.pop(path.rsplit('/', 1)[-1], None)        # 한 번만 쓸 수 있는 표
            return self.eml(m) if m else (410, json.dumps({'ok': False, 'message': 'expired'}), 'application/json', {})

    def record(self, rec):
        def lst(folder, page):
            _s, _h, b = rec.go('GET', '/api/v2/mails?folder=%s&page=%d' % (folder, page))
            return [m['seq'] for m in json.loads(b.decode('utf-8'))['items']]

        def dl(seq):
            _s, _h, b = rec.go('POST', '/api/v2/export', ['Content-Type: application/json'],
                               json.dumps({'folder': 'INBOX', 'seqs': [seq], 'format': 'eml'}).encode())
            rec.go('GET', '/api/v2/export/%s' % json.loads(b.decode('utf-8'))['ticket'])
        p1 = lst('INBOX', 1)
        dl(p1[1])
        dl(p1[6])
        p2 = lst('INBOX', 2)
        dl(p2[2])
        lst('Sent', 1)


class RedirectHtml(Variant):
    """HTML 목록(data-mid 속성), 다운로드 요청이 임시 파일 주소로 넘겨 준다(302)."""
    name = 'redirect_html'

    def handle(self, h, method, path, q, body):
        if path == '/m/list':
            folder = q.get('f', 'INBOX')
            rows, total = self.box.page(folder, int(q.get('p', 1)), 10)
            lis = ''.join('<li class="mail%s" data-mid="%d"><span class="fr">%s</span> <a href="/m/view?f=%s&amp;mid=%d">%s</a>'
                          ' <em>%s</em></li>\n' % (' new' if i % 2 else '', m['uid'], m['from_name'], folder, m['uid'],
                                                   m['subject'], m['date']) for i, m in enumerate(rows))
            return 200, ('<html><head><meta charset="utf-8"></head><body><ul id="list" data-total="%d" data-page="%s">\n%s</ul>'
                         '<input type="hidden" id="cur" value="%s"></body></html>' % (total, q.get('p', 1), lis, q.get('p', 1))), \
                'text/html; charset=utf-8', {}
        if path == '/m/eml':
            m = self.box.find(q.get('f', ''), q.get('mid', ''))
            if not m:
                return 404, 'not found', 'text/plain', {}
            name = base64.b16encode(os.urandom(8)).decode().lower()
            self.tickets[name] = m
            return 302, '', 'text/plain', {'Location': '/files/tmp/%s.eml' % name}
        if path.startswith('/files/tmp/'):
            m = self.tickets.pop(path.rsplit('/', 1)[-1][:-4], None)
            return self.eml(m) if m else (404, 'gone', 'text/plain', {})

    def record(self, rec):
        import re

        def lst(folder, page):
            _s, _h, b = rec.go('GET', '/m/list?f=%s&p=%d' % (folder, page))
            return re.findall(r'data-mid="(\d+)"', b.decode('utf-8'))

        def dl(mid):
            _s, h, _b = rec.go('GET', '/m/eml?f=INBOX&mid=%s' % mid)
            rec.go('GET', ev.hget(h, 'location'))
        p1 = lst('INBOX', 1)
        dl(p1[0])
        dl(p1[4])
        p2 = lst('INBOX', 2)
        dl(p2[3])
        lst('Sent', 1)


class ZipSinglePath(Variant):
    """편지함이 경로에 들어 있고, 다운로드는 zip, 캡처에 다운로드가 딱 1건."""
    name = 'zip_single_pathfolder'
    downloads = 1

    def handle(self, h, method, path, q, body):
        seg = path.strip('/').split('/')
        if len(seg) == 4 and seg[:2] == ['api', 'folders'] and seg[3] == 'messages':
            rows, total = self.box.page(seg[2], int(q.get('page', 1)), 20)
            return 200, json.dumps({'count': total, 'messages': [
                {'id': m['uid'], 'subject': m['subject'], 'from': m['from_addr'], 'date': m['date'], 'size': m['size'],
                 'pageSize': 20} for m in rows]}, ensure_ascii=False), 'application/json', {}
        if len(seg) == 6 and seg[:2] == ['api', 'folders'] and seg[5] == 'archive':
            m = self.box.find(seg[2], seg[4])
            if not m:
                return 404, '{}', 'application/json', {}
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
                zf.writestr('mail_%d.eml' % m['uid'], m['raw'])
            return 200, buf.getvalue(), 'application/zip', {'Content-Disposition': 'attachment; filename="mail.zip"'}

    def record(self, rec):
        def lst(folder, page):
            _s, _h, b = rec.go('GET', '/api/folders/%s/messages?page=%d' % (folder, page))
            return [m['id'] for m in json.loads(b.decode('utf-8'))['messages']]
        p1 = lst('INBOX', 1)
        rec.go('GET', '/api/folders/INBOX/messages/%d/archive' % p1[3])
        lst('INBOX', 2)
        lst('Sent', 1)


class ShortNames(Variant):
    """파라미터 이름이 한 글자라 이름만으로는 쪽과 편지함을 가릴 수 없는 경우."""
    name = 'short_param_names'
    folders = ['1', '2']
    FMAP = {'1': 'INBOX', '2': 'Sent'}

    def handle(self, h, method, path, q, body):
        if path == '/wm/l':
            rows, total = self.box.page(self.FMAP.get(q.get('f'), 'INBOX'), int(q.get('n', 1)), 20)
            trs = ''.join('<tr><td><a href="/wm/d?f=%s&m=%d" title="eml">%s</a></td><td>%s</td></tr>\n'
                          % (q.get('f'), m['uid'], m['subject'], m['date']) for m in rows)
            return 200, '<html><head><meta charset="utf-8"></head><body><table>\n%s</table></body></html>' % trs, \
                'text/html; charset=utf-8', {}
        if path == '/wm/d':
            m = self.box.find(self.FMAP.get(q.get('f'), ''), q.get('m', ''))
            return self.eml(m) if m else (404, 'not found', 'text/plain', {})

    def record(self, rec):
        import re

        def lst(f, n):
            _s, _h, b = rec.go('GET', '/wm/l?f=%s&n=%d' % (f, n))
            return re.findall(r'&m=(\d+)"', b.decode('utf-8'))
        p1 = lst('1', 1)
        rec.go('GET', '/wm/d?f=1&m=%s' % p1[2])
        rec.go('GET', '/wm/d?f=1&m=%s' % p1[9])
        lst('1', 2)
        lst('2', 1)


VARIANTS = [RestOffsetUuid, FormCompound, ChainTicket, RedirectHtml, ZipSinglePath, ShortNames]


class VHandler(http.server.BaseHTTPRequestHandler):
    variant = None

    def log_message(self, fmt, *args):
        pass

    def _run(self, method):
        u = urllib.parse.urlsplit(self.path)
        q = dict((k, v[0]) for k, v in urllib.parse.parse_qs(u.query).items())
        n = int(self.headers.get('Content-Length') or 0)
        body = self.rfile.read(n) if n else b''
        v = self.variant
        if u.path == '/login.do':
            out = (200, '<html><body><form id="login"><input type="password" name="pw"></form></body></html>',
                   'text/html; charset=utf-8', {})
        elif not v.authed(self):
            out = (302, '', 'text/plain', {'Location': '/login.do'})
        else:
            out = v.handle(self, method, u.path, q, body) or (404, 'not found', 'text/plain', {})
        code, data, ctype, extra = out
        if isinstance(data, str):
            data = data.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        for k, val in extra.items():
            self.send_header(k, val)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._run('GET')

    def do_POST(self):
        self._run('POST')


def to_har(rec):
    """Recorder가 모은 것을 브라우저 HAR 꼴로."""
    entries = []
    for method, path, raw_req, raw_res in rec.pairs:
        rq = ev.parse_raw_request(raw_req)
        st, rh, rb = ev.parse_raw_response(raw_res)
        ent = {'request': {'method': method, 'url': 'http://127.0.0.1:%d%s' % (rec.port, path),
                           'headers': [{'name': k, 'value': v} for k, v in rq['headers']]},
               'response': {'status': st, 'headers': [{'name': k, 'value': v} for k, v in rh],
                            'content': {'mimeType': ev.ctype_of(rh), 'encoding': 'base64',
                                        'text': base64.b64encode(rb).decode('ascii')}}}
        if rq['body']:
            ent['request']['postData'] = {'mimeType': ev.ctype_of(rq['headers']), 'text': rq['body'].decode('utf-8')}
        entries.append(ent)
    return json.dumps({'log': {'version': '1.2', 'entries': entries}}).encode('utf-8')


def run_variant(cls, tmp, as_har=False):
    box = ev.DemoMailbox()
    v = cls(box)
    handler = type('H', (VHandler,), {'variant': v})
    httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    label = v.name + (' (HAR)' if as_har else '')
    fails = []

    def check(name, cond, detail=''):
        if not cond:
            fails.append('%s%s' % (name, (' — %s' % (detail,)) if detail != '' else ''))

    app = None
    try:
        rec = ev.Recorder(port, 'DEMOSID=%s; lang=ko' % box.sid)
        rec.go('GET', '/login.do')
        v.record(rec)
        app = ev.App(os.path.join(tmp, v.name + ('_har' if as_har else '')))
        app.load_capture_bytes(to_har(rec) if as_har else rec.xml(), label)
        try:
            res = app.analyze()
        except ev.EVError as e:
            print('[실패] %s: 분석 실패 — %s' % (label, e))
            return False
        if not res['complete']:
            print('[실패] %s: 끝까지 분석하지 못함 — %s' % (label, ' / '.join(
                st.get('text', '') for st in res['stages'].values() if not st.get('ok'))))
            return False
        p = res['profile']
        if VERBOSE:
            for r in res['report']:
                print('     [%s] %s' % (r['level'], r['text']))
            print(json.dumps(p, ensure_ascii=False, indent=1))
        p['http']['delay'] = 0
        p['http']['retries'] = 0
        app.save_profile_text(json.dumps(p, ensure_ascii=False))
        check('편지함 값', [f['value'] for f in p['folders']] == v.folders, [f['value'] for f in p['folders']])
        check('쪽 넘김', bool((p['list'].get('paging') or {}).get('vars')), p['list'].get('paging'))
        try:
            app.job.run_sync(None, 'full')
        except ev.EVError as e:
            check('전체 받기', False, e)
        st = app.store.stats()
        check('전체 받기', st['mails'] == box.total() and app.job.stats.get('failed') == 0,
              '%d/%d통, 실패 %s' % (st['mails'], box.total(), app.job.stats.get('failed')))
        box.add_new(2)
        try:
            app.job.run_sync(None, 'quick')
            check('새 메일 2통만', app.job.stats['new'] == 2, app.job.stats['new'])
        except ev.EVError as e:
            check('새 메일 2통만', False, e)
        box.new_session()
        try:
            app.job.run_sync(None, 'quick')
            check('세션 끊김 알아채기', False, '모르고 지나감')
        except ev.SessionExpired:
            pass
        except ev.EVError as e:
            check('세션 끊김 알아채기', False, e)
        rep = ev.structure_report(app.capture, app.analysis)
        check('구조 요약에 값이 새지 않음', 'corp.example' not in rep and '방화벽' not in rep)
    finally:
        httpd.shutdown()
        httpd.server_close()
        if app is not None:
            app.store.close()
    print('[%s] %s%s' % ('통과' if not fails else '실패', label, ''.join('\n       - ' + f for f in fails)))
    return not fails


def main():
    tmp = tempfile.mkdtemp(prefix='emlvault_variants_')
    ok = []
    try:
        for cls in VARIANTS:
            if ONLY and not any(o in cls.name for o in ONLY):
                continue
            ok.append(run_variant(cls, tmp))
        if not ONLY or any(o in 'har' for o in ONLY):
            ok.append(run_variant(FormCompound, tmp, as_har=True))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print('=== %d개 중 %d개 통과' % (len(ok), sum(ok)))
    return 0 if all(ok) else 1


if __name__ == '__main__':
    sys.exit(main())
