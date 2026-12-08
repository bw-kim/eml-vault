# -*- coding: utf-8 -*-
"""README 6장에 적은 '손으로 쓰는 프로파일' 기능이 설명대로 도는지 본다.

    python tests/test_manual_profile.py

자동 분석기가 만들어 주지 않는 것들이라 selftest·test_variants 로는 지나가지 않는 길이다.
  - session.prefetch 로 토큰 미리 받기, {{session.var.이름}}
  - http.headers (모든 요청에 붙는 헤더)
  - list.paging.next (다음 쪽 표지 방식), {{now_ms}}
  - download.unwrap = json_b64:길 / json:길
  - list.parse 정규식의 이름 붙은 그룹, unescape, {{folder|re}}
  - paging 이 빈 경우(한 쪽뿐), body_charset
"""
import base64
import http.server
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import threading
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('ev', os.path.join(HERE, '..', 'emlvault.py'))
ev = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ev)

RESULTS = []


def check(name, cond, detail=''):
    RESULTS.append(bool(cond))
    print('[%s] %s%s' % ('통과' if cond else '실패', name, (' — ' + str(detail)) if detail != '' else ''))


def make_eml(n):
    return ('From: sender%d@corp.example\r\nTo: me@corp.example\r\nSubject: manual %d\r\n'
            'Date: Mon, 16 Nov 2026 12:%02d:00 +0900\r\nMessage-ID: <m%d@corp.example>\r\n'
            'Content-Type: text/plain; charset=utf-8\r\n\r\nbody %d\r\n' % (n, n, n, n, n)).encode('utf-8')


MAILS = [('m%d' % i, make_eml(i)) for i in range(1, 6)]      # 5통, 한 쪽에 2통씩
SEEN = {'euc_body': None, 'cache_busters': set()}


class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype='application/json'):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        if isinstance(body, str):
            body = body.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _ok(self, need_token=True):
        if 'SID=abc' not in (self.headers.get('Cookie') or ''):
            return False
        if self.headers.get('X-Requested-With') != 'XMLHttpRequest':
            return False
        return not need_token or self.headers.get('X-Token') == 'T123'

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        q = dict(urllib.parse.parse_qsl(u.query, keep_blank_values=True))
        if u.path == '/token':
            return self._send(200, {'csrf': 'T123'}) if self._ok(False) else self._send(401, {})
        if not self._ok():
            return self._send(401, {'error': 'no'})
        if u.path == '/list':                       # 다음 쪽 표지 방식
            SEEN['cache_busters'].add(q.get('_', ''))
            start = int(q.get('cursor') or 0)
            rows = MAILS[start:start + 2]
            nxt = str(start + 2) if start + 2 < len(MAILS) else ''
            return self._send(200, {'items': [{'uid': k, 'title': 'manual ' + k} for k, _ in rows], 'next': nxt})
        if u.path == '/dl':                         # base64 로 싸인 eml
            raw = dict(MAILS)[q['uid']]
            return self._send(200, {'data': {'content': base64.b64encode(raw).decode('ascii')}})
        if u.path == '/dltext':                     # JSON 글자로 든 eml
            raw = dict(MAILS)[q['uid']]
            return self._send(200, {'data': {'content': raw.decode('utf-8')}})
        if u.path == '/html':                       # 한 쪽뿐인 HTML 목록
            rows = ''.join('<tr><td><a href="view.do?f=%s&amp;no=%s">제목 &amp; %s</a></td></tr>'
                           % (q.get('f'), k, k) for k, _ in MAILS[:3])
            return self._send(200, '<table>%s</table><a href="view.do?f=9&amp;no=zz">다른 편지함</a>' % rows,
                              'text/html; charset=utf-8')
        self._send(404, {})

    def do_POST(self):
        n = int(self.headers.get('Content-Length') or 0)
        SEEN['euc_body'] = self.rfile.read(n)
        self._send(200, {'items': []})


def run(profile, name):
    tmp = tempfile.mkdtemp(prefix='ev_manual_')
    app = ev.App(tmp)
    try:
        app.save_profile_text(json.dumps(profile, ensure_ascii=False))
        app.session.load_text('Cookie: SID=abc')
        app.job.run_sync(None, 'full')
        st = dict(app.job.stats)
        st['mails'] = app.store.stats()['mails']
        return st
    except ev.EVError as e:
        check(name, False, e)
        return None
    finally:
        app.store.close()
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), H)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = 'http://127.0.0.1:%d' % httpd.server_address[1]
    common = {
        'base_url': base,
        'http': {'delay': 0, 'retries': 0, 'headers': {'X-Requested-With': 'XMLHttpRequest'}},
        'session': {'prefetch': [{'request': {'method': 'GET', 'url': '/token'},
                                  'extract': {'csrf': {'json': 'csrf'}}}]},
        'folders': [{'name': '받은편지함', 'value': 'INBOX'}],
        'key': '{{folder}}/{{id}}',
    }
    tok = {'X-Token': '{{session.var.csrf}}'}
    try:
        # 1) 토큰 미리 받기 + 다음 쪽 표지 + base64 로 싸인 eml
        p = dict(common)
        p['list'] = {
            'request': {'method': 'GET', 'url': '/list?box={{folder|url}}&cursor={{cursor|url}}&_={{now_ms}}',
                        'headers': tok},
            'paging': {'vars': {'cursor': {'start': ''}}, 'next': {'json': 'next', 'var': 'cursor'}, 'max_pages': 50},
            'parse': {'type': 'json', 'items': 'items', 'fields': {'id': 'uid', 'subject': 'title'}},
        }
        p['download'] = {'steps': [{'request': {'method': 'GET', 'url': '/dl?uid={{id|url}}', 'headers': tok}}],
                         'unwrap': 'json_b64:data.content'}
        st = run(p, 'prefetch + cursor + json_b64')
        if st:
            check('토큰 미리 받기 + 다음 쪽 표지 + json_b64', st['mails'] == 5 and st['pages'] == 3 and st['failed'] == 0,
                  '%d통, %d쪽, 실패 %d' % (st['mails'], st['pages'], st['failed']))
            check('{{now_ms}} 가 숫자로 들어감', all(v.isdigit() and len(v) == 13 for v in SEEN['cache_busters']),
                  sorted(SEEN['cache_busters'])[:1])

        # 2) JSON 글자로 든 eml
        p2 = dict(p)
        p2['download'] = {'steps': [{'request': {'method': 'GET', 'url': '/dltext?uid={{id|url}}', 'headers': tok}}],
                          'unwrap': 'json:data.content'}
        st = run(p2, 'json unwrap')
        if st:
            check('unwrap = json:길', st['mails'] == 5 and st['failed'] == 0, '%d통' % st['mails'])

        # 3) 한 쪽뿐인 HTML 목록 + 이름 붙은 그룹 + unescape + {{folder|re}}
        p3 = dict(common)
        p3['folders'] = [{'name': '받은편지함', 'value': '1'}]
        p3['list'] = {
            'request': {'method': 'GET', 'url': '/html?f={{folder|url}}', 'headers': tok},
            'paging': {},
            'parse': {'type': 'regex', 'unescape': 'html',
                      'fields': {'id': 'view\\.do\\?f={{folder|re}}&amp;no=(?P<id>\\w+)">(?P<subject>[^<]*)</a>'}},
        }
        p3['download'] = {'steps': [{'request': {'method': 'GET', 'url': '/dl?uid={{id|url}}', 'headers': tok}}],
                          'unwrap': 'json_b64:data.content'}
        st = run(p3, 'regex named groups')
        if st:
            check('한 쪽뿐인 HTML 목록 + 이름 붙은 그룹 + {{folder|re}}',
                  st['mails'] == 3 and st['pages'] == 1 and st['listed'] == 3,
                  '%d통, %d쪽, 목록 %d건' % (st['mails'], st['pages'], st['listed']))
        items = ev.parse_items(p3['list']['parse'],
                               '<a href="view.do?f=1&amp;no=m1">제목 &amp; m1</a>', {'folder': '1'}, None)
        check('unescape = html', items and items[0].get('subject') == '제목 & m1', items)

        # 4) body_charset
        p4 = dict(p)
        p4['list'] = {
            'request': {'method': 'POST', 'url': '/post', 'body': 'box={{folder|urlp}}&word=한글',
                        'body_charset': 'euc-kr', 'headers': tok},
            'paging': {},
            'parse': {'type': 'json', 'items': 'items', 'fields': {'id': 'uid'}},
        }
        run(p4, 'body_charset')
        check('body_charset = euc-kr', SEEN['euc_body'] == 'box=INBOX&word=한글'.encode('euc-kr'), SEEN['euc_body'])
    finally:
        httpd.shutdown()
        httpd.server_close()
    ok = all(RESULTS) and bool(RESULTS)
    print('=== %d개 중 %d개 통과' % (len(RESULTS), sum(RESULTS)))
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
