# -*- coding: utf-8 -*-
"""조립 화면: 요청을 붙여 넣고 자리만 정해 규칙을 만드는 흐름을 화면 서버 API로 끝까지 해 본다.

    python tests/test_builder.py
"""
import http.client
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
spec_ = importlib.util.spec_from_file_location('ev', os.path.join(HERE, '..', 'emlvault.py'))
ev = importlib.util.module_from_spec(spec_)
spec_.loader.exec_module(ev)

RESULTS = []


def check(name, cond, detail=''):
    RESULTS.append(bool(cond))
    print('[%s] %s%s' % ('통과' if cond else '실패', name, (' — ' + str(detail)) if detail != '' else ''))


class Screen(object):
    """화면 서버를 띄우고 브라우저처럼 API를 부른다."""

    def __init__(self, data_dir):
        self.app = ev.App(data_dir)
        handler = type('BoundHandler', (ev.Handler,), {'app': self.app, 'port': 0})
        self.httpd = ev._Server(('127.0.0.1', 0), handler)
        handler.port = self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=30)

    def call(self, path, body=None):
        hs = {'Host': '127.0.0.1:%d' % self.port, 'X-EV': '1', 'Content-Type': 'application/json'}
        if body is None:
            self.conn.request('GET', path, headers=hs)
        else:
            self.conn.request('POST', path, body=json.dumps(body).encode('utf-8'), headers=hs)
        r = self.conn.getresponse()
        data = json.loads(r.read().decode('utf-8'))
        if r.status != 200:
            raise RuntimeError('%s → HTTP %d %s' % (path, r.status, data.get('error')))
        return data

    def close(self):
        self.conn.close()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.app.store.close()


def raw(rec, i):
    return rec.pairs[i][2].decode('utf-8')


def roles_of(slots):
    out = {}
    for s in slots:
        r = {'role': s['role']}
        if s.get('field'):
            r['field'] = s['field']
        if s['role'] in ('page', 'offset'):
            r.update(start=s['start'], step=s['step'])
        out[s['code']] = r
    return out


def by_name(slots):
    return dict((s['name'] or s['label'], s) for s in slots)


def test_json(tmp):
    print('--- JSON 웹메일: 붙여 넣기로 조립')
    httpd, box = ev.start_demo_server(0)
    port = httpd.server_address[1]
    sc = Screen(os.path.join(tmp, 'json'))
    try:
        rec = ev.Recorder(port, 'DEMOSID=%s; lang=ko' % box.sid)
        body = json.dumps({'folder': 'INBOX', 'page': 1, 'size': 20, 'sort': 'date'}).encode('utf-8')
        _s, _h, b = rec.go('POST', '/api/mail/list', ['Content-Type: application/json', 'X-CSRF-TOKEN: %s' % box.csrf], body)
        ids = [m['mailId'] for m in json.loads(b.decode('utf-8'))['data']['list']]
        rec.go('GET', '/api/mail/download?folder=INBOX&mailId=%d' % ids[3])

        # 블록 1
        d = sc.call('/api/build/read', {'text': raw(rec, 0), 'kind': 'list'})
        s = by_name(d['slots'])
        check('블록1: 붙여 넣은 요청을 읽고 쿠키를 세션으로(주소는 같은 호스트 Origin·Referer를 보고 http로 어림잡음)', d['login'] and d['session_used']
              and sc.app.session.is_set() and d['method'] == 'POST' and d['base'] == 'http://127.0.0.1:%d' % port, d['base'])
        check('블록1: 쪽·편지함 자리를 어림잡음', s['page']['role'] == 'page' and s['folder']['role'] == 'folder'
              and s['size']['role'] == 'keep', [(k, v['role']) for k, v in s.items()])
        spec = {'base': 'http://127.0.0.1:%d' % port,
                'list': {'raw': raw(rec, 0), 'roles': roles_of(d['slots']), 'folders': '받은편지함=INBOX, 보낸편지함=Sent'}}
        r = sc.call('/api/build/list', {'spec': spec, 'folder': 'INBOX', 'page': 1})
        check('블록1: 보내 보기', r['status'] == 200 and r['json'] and not r['warn'], (r['status'], r['warn']))
        a = r['arrays'][0] if r['arrays'] else {}
        check('블록2: 메일 목록 배열과 키 후보', a.get('path') == 'data.list' and a.get('keys', [''])[0] == 'mailId',
              (a.get('path'), a.get('keys')))
        r = sc.call('/api/build/list', {'spec': spec, 'cached': True, 'folder': 'INBOX',
                                        'choice': {'type': 'json', 'items': 'data.list', 'id': 'mailId'}})
        check('블록2: 지정한 키의 값을 모두 모음', r['count'] == 20 and [it['id'] for it in r['items']] == [str(i) for i in ids]
              and r['known'] == 0 and r['dup'] == 0, (r['count'], r['known']))
        spec['parse'] = r['rule']
        r2 = sc.call('/api/build/list', {'spec': spec, 'folder': 'INBOX', 'page': 2})
        r2 = sc.call('/api/build/list', {'spec': spec, 'cached': True, 'folder': 'INBOX',
                                         'choice': {'type': 'json', 'items': 'data.list', 'id': 'mailId'}})
        check('블록2: 2쪽은 다른 키들', r2['count'] > 0 and not set(it['id'] for it in r2['items']) & set(str(i) for i in ids))
        sc.call('/api/build/list', {'spec': spec, 'folder': 'INBOX', 'page': 1})

        # 블록 3
        d3 = sc.call('/api/build/read', {'text': raw(rec, 1), 'kind': 'download', 'parse': spec['parse'], 'folder': 'INBOX'})
        s3 = by_name(d3['slots'])
        check('블록3: 키가 들어갈 자리를 값으로 찾아냄', s3['mailId']['role'] == 'item' and s3['mailId']['field'] == 'mailId'
              and s3['folder']['role'] == 'folder', [(k, v['role'], v.get('field')) for k, v in s3.items()])
        spec['download'] = {'raw': raw(rec, 1), 'roles': roles_of(d3['slots'])}
        dd = sc.call('/api/build/download', {'spec': spec, 'folder': 'INBOX', 'item': {'id': str(ids[0])}})
        check('블록3: 목록 첫 메일로 받아 보기', dd['size'] > 0 and bool(dd['subject']) and ('mailId=%d' % ids[0]) in dd['url'], dd['url'])

        # 블록 4
        pr = sc.call('/api/build/profile', {'spec': spec})
        check('블록4: 조립한 규칙에 빠진 것 없음', pr['complete'] and pr['errors'] == [], pr['errors'])
        check('블록4: 규칙 파일에 쿠키·세션 값이 남지 않음', box.sid not in pr['profile_text'] and box.csrf not in pr['profile_text'])
        sc.call('/api/profile', {'text': pr['profile_text']})
        p = sc.app.profile
        p['http']['delay'] = 0
        sc.app.save_profile_text(json.dumps(p, ensure_ascii=False))
        sc.app.job.run_sync(None, 'full')
        st = sc.app.store.stats()
        check('저장한 규칙으로 두 편지함 전부 받기', st['mails'] == box.total() and sc.app.job.stats['failed'] == 0,
              '%d/%d통' % (st['mails'], box.total()))
        r = sc.call('/api/build/list', {'spec': spec, 'cached': True, 'folder': 'INBOX',
                                        'choice': {'type': 'json', 'items': 'data.list', 'id': 'mailId'}})
        check('받은 뒤에는 모은 키가 "보관함에 있음"으로 나옴', r['known'] == r['count'] == 20, r['known'])
        box.add_new(2)
        sc.app.job.run_sync(None, 'quick')
        check('새 메일 2통만 더 받기', sc.app.job.stats['new'] == 2, sc.app.job.stats['new'])
        sp = sc.call('/api/build/spec')['spec']
        check('저장한 조립 명세를 다시 불러올 수 있음', sp and sp['list']['raw'].startswith('POST /api/mail/list')
              and 'Cookie' not in sp['list']['raw'] and sp['download']['roles'] == spec['download']['roles'])

        # 같은 목록을 브라우저의 Copy as cURL로
        curl = ("curl 'http://127.0.0.1:%d/api/mail/list' -H 'Content-Type: application/json' -H 'X-CSRF-TOKEN: %s' "
                "-b 'DEMOSID=%s; lang=ko' --data-raw '{\"folder\":\"INBOX\",\"page\":1,\"size\":20,\"sort\":\"date\"}'"
                % (port, box.csrf, box.sid))
        dc = sc.call('/api/build/read', {'text': curl, 'kind': 'list'})
        sc2 = dict(spec, list={'raw': curl, 'roles': roles_of(dc['slots']), 'folders': 'INBOX'})
        sc2['base'] = ''
        rc = sc.call('/api/build/list', {'spec': sc2, 'folder': 'INBOX', 'page': 1})
        check('Copy as cURL로 붙여 넣어도 됨', dc['method'] == 'POST' and dc['login'] and rc['status'] == 200
              and rc['arrays'] and rc['arrays'][0]['path'] == 'data.list', (dc['method'], rc['status']))
    finally:
        sc.close()
        httpd.shutdown()
        httpd.server_close()


def test_html(tmp):
    print('--- HTML 웹메일: 붙여 넣기로 조립')
    httpd, box = ev.start_demo_server(0)
    port = httpd.server_address[1]
    sc = Screen(os.path.join(tmp, 'html'))
    try:
        rec = ev.Recorder(port, 'DEMOSID=%s; lang=ko' % box.sid)
        _s, _h, b = rec.go('GET', '/mail/list.do?mbox=INBOX&page=1')
        ids = re.findall(r'name="chk" value="(\d+)"', b.decode('utf-8'))
        rec.go('GET', '/mail/downloadEml.do?mbox=INBOX&uid=%s' % ids[2])
        d = sc.call('/api/build/read', {'text': raw(rec, 0), 'kind': 'list'})
        s = by_name(d['slots'])
        check('HTML 블록1: 쪽·편지함 자리', s['page']['role'] == 'page' and s['mbox']['role'] == 'folder')
        spec = {'base': 'http://127.0.0.1:%d' % port, 'list': {'raw': raw(rec, 0), 'roles': roles_of(d['slots']), 'folders': 'INBOX, Sent'}}
        r = sc.call('/api/build/list', {'spec': spec, 'folder': 'INBOX', 'page': 1})
        check('HTML 블록1: 보내 보기(JSON 아님)', r['status'] == 200 and not r['json'])
        r = sc.call('/api/build/list', {'spec': spec, 'cached': True, 'folder': 'INBOX',
                                        'choice': {'type': 'regex', 'samples': [ids[0], ids[5]]}})
        check('HTML 블록2: 응답에 보이는 키 값 두 개로 규칙 만들기', [it['id'] for it in r['items']] == ids,
              (r['rule']['fields']['id'], r['count']))
        spec['parse'] = r['rule']
        d3 = sc.call('/api/build/read', {'text': raw(rec, 1), 'kind': 'download', 'parse': spec['parse'], 'folder': 'INBOX'})
        s3 = by_name(d3['slots'])
        check('HTML 블록3: uid 자리를 찾아냄', s3['uid']['role'] == 'item' and s3['uid']['field'] == 'id' and s3['mbox']['role'] == 'folder',
              [(k, v['role']) for k, v in s3.items()])
        spec['download'] = {'raw': raw(rec, 1), 'roles': roles_of(d3['slots'])}
        dd = sc.call('/api/build/download', {'spec': spec, 'folder': 'INBOX', 'item': {'id': ids[0]}})
        check('HTML 블록3: 받아 보기', dd['size'] > 0 and bool(dd['subject']))
        pr = sc.call('/api/build/profile', {'spec': spec})
        p = json.loads(pr['profile_text'])
        p['http']['delay'] = 0
        sc.app.save_profile_text(json.dumps(p, ensure_ascii=False))
        sc.app.job.run_sync(None, 'full')
        st = sc.app.store.stats()
        check('HTML: 저장한 규칙으로 두 편지함 전부 받기', st['mails'] == box.total() and sc.app.job.stats['failed'] == 0,
              '%d/%d통' % (st['mails'], box.total()))
        # 직접 고른 자리 그대로 따르는지: 키 자리를 '그대로'로 두면 저장을 막는다
        bad = dict(spec, download={'raw': raw(rec, 1), 'roles': {}})
        try:
            sc.call('/api/build/profile', {'spec': bad})
            check('키 자리를 안 정하면 막아 줌', False, '통과돼 버림')
        except RuntimeError as e:
            check('키 자리를 안 정하면 막아 줌', '키를 넣을 자리' in str(e), str(e)[:60])
    finally:
        sc.close()
        httpd.shutdown()
        httpd.server_close()


def test_portal_shape():
    print('--- 큰 포털 모양의 목록 요청(네트워크 없이)')
    text = ('POST /json/list?folderSN=0&page=1&viewMode=time&previewMode=1&sortField=1&sortType=0&u=tester HTTP/2\n'
            'Host: mail.example.test\nAccept: application/json\nCookie: SES=abc123def456; AUT=zzz999\n'
            'Content-Type: application/x-www-form-urlencoded\n\n')
    ex = ev.exch_from_text(text)
    d = ev.describe_request(ex, 'list')
    s = by_name(d['slots'])
    check('포털: https 주소와 쪽·편지함 자리', d['base'] == 'https://mail.example.test' and s['page']['role'] == 'page'
          and s['folderSN']['role'] == 'folder' and s['sortType']['role'] == 'keep' and s['u']['role'] == 'keep',
          [(k, v['role']) for k, v in s.items()])
    rows = [{'mailSN': str(41000 + i), 'folderSN': '0', 'subject': '제목 %d' % i, 'from': {'name': 'n', 'email': 'e@x.test'},
             'receivedTime': str(1765000000 + i), 'mimeSN': '%d.%d' % (1765000000 + i, i), 'threadId': 't%d' % (i // 2)}
            for i in range(30)]
    resp = ev.Exch(0, 'POST', ex.url, ex.req_headers, b'', 200, [('Content-Type', 'application/json')],
                   json.dumps({'lastPage': 3, 'mailData': rows, 'totalCount': '90'}).encode('utf-8'))
    dl = ev.describe_list_response(resp)
    a = dl['arrays'][0]
    check('포털: 목록 배열과 키 후보', a['path'] == 'mailData' and a['keys'][0] == 'mailSN' and 'threadId' not in a['keys'], a['keys'])
    rule = ev.make_rule(resp, {'type': 'json', 'items': 'mailData', 'id': 'mailSN'})
    items = ev.parse_items(rule, resp.text(), {}, None)
    check('포털: 키 값 30개를 모음', [it['id'] for it in items] == [r['mailSN'] for r in rows])
    dtext = ('GET /mail/download?mimeSN=1765000004.4&u=tester HTTP/2\nHost: mail.example.test\nCookie: SES=abc123def456\n\n')
    d3 = ev.describe_request(ev.exch_from_text(dtext), 'download', resp, rule, '0')
    s3 = by_name(d3['slots'])
    check('포털: 다운로드가 키가 아닌 다른 값(mimeSN)을 써도 값으로 찾아냄',
          s3['mimeSN']['role'] == 'item' and s3['mimeSN']['field'] == 'mimeSN', s3['mimeSN'])
    spec = {'list': {'raw': text, 'roles': roles_of(d['slots']), 'folders': '받은메일함=0, 보낸메일함=1'}, 'parse': rule,
            'download': {'raw': dtext, 'roles': roles_of(d3['slots'])}}
    p = ev.build_profile(spec, need_download=True)[0]
    url = p['download']['steps'][0]['request']['url']
    check('포털: 다운로드 틀에 그 값이 들어가고 목록 규칙에도 더해짐', 'mimeSN={{mimeSN|url}}' in url
          and p['list']['parse']['fields'].get('mimeSN') == 'mimeSN' and [f['value'] for f in p['folders']] == ['0', '1'], url)
    check('포털: 목록 틀에 쪽·편지함 자리표시', 'page={{page|url}}' in p['list']['request']['url']
          and 'folderSN={{folder|url}}' in p['list']['request']['url'] and ev.validate_profile(p) == [])


class _Site(object):
    """로그인 없는 공개 사이트 흉내: JSON 목록(쪽 번호) → 글 HTML. 글 주소는 다른 호스트(파일 서버)로 넘긴다."""

    def __init__(self):
        import http.server
        site = self
        self.hits = []

        class Cdn(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                site.hits.append(('cdn', self.path, self.headers.get('Cookie')))
                m = re.match(r'^/raw/(\d+)\.html$', self.path)
                if self.path.startswith('/login'):
                    body = b'<html><body><form><input type="password" name="pw"></form></body></html>'
                elif m:
                    body = ('<html><head><title>글 %s</title></head><body><h1>글 %s</h1><p>본문 바나나%s</p></body></html>'
                            % (m.group(1), m.group(1), m.group(1))).encode('utf-8')
                else:
                    self.send_response(404)
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        class Main(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                site.hits.append(('main', self.path, self.headers.get('Cookie')))
                m = re.match(r'^/api/items\?page=(\d+)$', self.path)
                if m:
                    n = int(m.group(1))
                    rows = [] if n > 3 else [
                        {'no': 1000 + (n - 1) * 4 + i, 'title': '글 제목 %d' % (1000 + (n - 1) * 4 + i), 'owner': 'acme',
                         'repo': 'tool', 'author': 'kim', 'created': '2026-12-0%dT10:00:00Z' % n} for i in range(1, 5)]
                    body = json.dumps({'items': rows, 'page': n}).encode('utf-8')
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                m = re.match(r'^/acme/tool/(item|secret)/(\d+)\.html$', self.path)
                if m:
                    to = '/raw/%s.html' % m.group(2) if m.group(1) == 'item' else '/login?return=/x'
                    self.send_response(302)
                    self.send_header('Location', 'http://127.0.0.1:%d%s' % (site.cdn_port, to))
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return
                self.send_response(404)
                self.send_header('Content-Length', '0')
                self.end_headers()

        self.cdn = http.server.HTTPServer(('127.0.0.1', 0), Cdn)
        self.cdn_port = self.cdn.server_address[1]
        self.main = http.server.HTTPServer(('127.0.0.1', 0), Main)
        self.port = self.main.server_address[1]
        for s in (self.cdn, self.main):
            threading.Thread(target=s.serve_forever, daemon=True).start()

    def close(self):
        for s in (self.cdn, self.main):
            s.shutdown()
            s.server_close()


def test_public_web(tmp):
    print('--- 공개 사이트(로그인 없음): 응답을 그대로 파일로 모으기')
    site = _Site()
    sc = Screen(os.path.join(tmp, 'web'))
    try:
        base = 'http://127.0.0.1:%d' % site.port
        L = 'GET /api/items?page=1 HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nAccept: application/json\r\n\r\n' % site.port
        d = sc.call('/api/build/read', {'text': L, 'kind': 'list', 'base': base})
        roles = roles_of(d['slots'])
        s = by_name(d['slots'])
        check('웹 블록1: 쿠키 없는 요청, 쪽 번호 자리', not d['login'] and s['page']['role'] == 'page' and s['page']['start'] == 1)
        spec = {'base': base, 'list': {'raw': L, 'roles': roles, 'folders': ''}}
        r = sc.call('/api/build/list', {'spec': spec, 'folder': '', 'page': 1})
        r = sc.call('/api/build/list', {'spec': spec, 'cached': True, 'folder': '',
                                        'choice': {'type': 'json', 'items': 'items', 'id': 'no'}})
        check('웹 블록2: 키(no) 4개', [it['id'] for it in r['items']] == ['1001', '1002', '1003', '1004'], r['count'])
        spec['parse'] = r['rule']
        D = 'GET /acme/tool/item/1002.html HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nAccept: text/html\r\n\r\n' % site.port
        dd = sc.call('/api/build/read', {'text': D, 'kind': 'download', 'parse': r['rule'], 'folder': ''})
        sl = dict((x['label'], x) for x in dd['slots'])
        last = sl['경로 4번째 칸']
        check('웹 블록3: 1002.html 안의 키를 찾고 앞뒤 글자는 남김', last['role'] == 'item' and last['field'] == 'no'
              and last.get('pre', '') == '' and last.get('post') == '.html', last)
        check('웹 블록3: 모든 항목에서 같은 값(acme, tool)은 키 자리로 잡지 않음',
              sl['경로 1번째 칸']['role'] == 'keep' and sl['경로 2번째 칸']['role'] == 'keep',
              (sl['경로 1번째 칸']['role'], sl['경로 2번째 칸']['role']))
        droles = {}
        for x in dd['slots']:
            droles[x['code']] = {'role': x['role']}
            if x['role'] == 'item':
                droles[x['code']].update(field=x['field'], pre=x.get('pre', ''), post=x.get('post', ''))
        spec['download'] = {'raw': D, 'roles': droles, 'save': 'eml'}
        try:
            sc.call('/api/build/download', {'spec': spec, 'folder': '', 'item': r['items'][0]})
            check('웹: 메일 방식으로 받으면 "응답 그대로"를 알려 줌', False, '통과돼 버림')
        except RuntimeError as e:
            check('웹: 메일 방식으로 받으면 "응답 그대로"를 알려 줌', '응답 그대로' in str(e), str(e)[:80])
        spec['download']['save'] = 'file'
        t = sc.call('/api/build/download', {'spec': spec, 'folder': '', 'item': r['items'][0]})
        check('웹: 응답 그대로 받아 보기(파일 서버로 넘김을 따라감)', t['save'] == 'file' and t['ext'] == '.html'
              and t['subject'] == '글 제목 1001' and ':%d/raw/1001.html' % site.cdn_port in t['final_url'], t)
        pr = sc.call('/api/build/profile', {'spec': spec})
        p = json.loads(pr['profile_text'])
        check('웹 블록4: 세션 없이 도는 규칙, 저장 방식 file', pr['errors'] == [] and p['session']['needed'] is False
              and p['download']['save'] == 'file' and '/item/{{id|url}}.html' in p['download']['steps'][0]['request']['url'],
              p['download']['steps'][0]['request']['url'])
        sc.call('/api/profile', {'text': pr['profile_text']})
        check('웹: 세션 없어도 "세션 필요 없음"', sc.call('/api/state')['session_needed'] is False)
        sc.app.job.run_sync(None, 'quick')
        st = sc.app.store.stats()
        files = []
        for root, _d, fs in os.walk(sc.app.store.eml_dir):
            files += [f for f in fs if f.endswith('.html')]
        check('웹: 세 쪽 12개를 모두 .html 파일로 저장', st['mails'] == 12 and len(files) == 12
              and sc.app.job.stats['failed'] == 0, (st['mails'], len(files), sc.app.job.stats))
        check('웹: 파일 서버로는 쿠키 없이', all(c is None for kind, _p, c in site.hits if kind == 'cdn'))
        found = sc.call('/api/search?q=' + urllib_quote('바나나1007'))
        hit = found['rows'][0] if found.get('rows') else {}
        check('웹: 받은 HTML 본문으로 검색, 목록의 제목·작성자·날짜로 색인', found.get('total') == 1
              and hit.get('subject') == '글 제목 1007' and hit.get('from_name') == 'kim'
              and hit.get('date_local', '').startswith('2026-12-02'), hit)
        mv = sc.call('/api/mail?id=%d' % hit.get('id', 0))
        check('웹: 보기는 글자로(파일임을 알려 줌)', mv['is_eml'] is False and '바나나1007' in mv['body_text']
              and mv['body_text'].startswith('출처: http://127.0.0.1:%d/raw/1007.html' % site.cdn_port), mv['body_text'][:80])
        sc.app.job.run_sync(None, 'quick')
        check('웹: 다시 돌리면 새로 받을 것 없음', sc.app.job.stats['new'] == 0 and sc.app.job.stats['known'] >= 8,
              sc.app.job.stats)
        # 로그인 주소처럼 생긴 다른 호스트로 넘기면 따라가지 않는다
        p2 = json.loads(pr['profile_text'])
        p2['download']['steps'][0]['request']['url'] = p2['download']['steps'][0]['request']['url'].replace('/item/', '/secret/')
        cl = ev.Client(p2, sc.app.session)
        cl.delay = 0
        try:
            cl.download({'id': '1001', 'no': '1001'}, '')
            check('웹: 로그인 주소로 넘기면 따라가지 않음', False, '받아져 버림')
        except ev.SessionExpired as e:
            check('웹: 로그인 주소로 넘기면 따라가지 않음(세션 없는 규칙이라 세션 탓은 안 함)', False, e)
        except ev.FetchError as e:
            check('웹: 로그인 주소로 넘기면 따라가지 않음(세션 없는 규칙이라 세션 탓은 안 함)', '다른 서버' in str(e), str(e)[:60])
        check('웹: 실행될 수 있는 확장자는 붙이지 않음', ev.file_ext('application/javascript', 'http://x/a.js', b'alert(1)') == '.bin'
              and ev.file_ext('text/html', 'http://x/a.hta', b'<html>') == '.html' and '.html' not in ev.SAFE_OPEN_EXTS)
    finally:
        sc.close()
        site.close()


def _jex(obj):
    body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
    return ev.Exch(0, 'GET', 'https://x.test/list', [], b'', 200, [('Content-Type', 'application/json; charset=utf-8')], body)


def test_say(tmp):
    print('--- 키를 글로 적기')
    rows = [{'mailKey': 'K%03dz' % i, 'mailSN': 100 + i, 'folderName': 'INBOX', 'subject': '제목 %d' % i,
             'meta': {'docNo': 'D-%d' % (500 + i)}} for i in range(6)]
    ex = _jex({'code': 0, 'data': {'list': rows}, 'folders': [{'id': 1, 'name': 'a'}, {'id': 2, 'name': 'b'}]})

    def say(t, e=ex):
        return ev.choice_from_words(e, t)
    s = say('아마 메일키값은 : mailkey 입니다')
    check('글: "mailkey 입니다" → mailKey(대소문자 무시)', s['choice'] == {'type': 'json', 'items': 'data.list', 'id': 'mailKey'}, s)
    s = say('mail_key')
    check('글: mail_key → mailKey(밑줄 무시)', s['choice']['id'] == 'mailKey', s['how'])
    s = say('id 말고 mailSN이 키')
    check('글: "id 말고 mailSN" → mailSN', s['choice']['id'] == 'mailSN', s)
    s = say('키 값은 103 같은 숫자예요')
    check('글: 값 103 → 그 값이 든 필드 mailSN', s['choice']['id'] == 'mailSN' and '103' in s['how'], s['how'])
    s = say('data.list[].meta.docNo')
    check('글: 경로로 적기', s['choice']['id'] == 'meta.docNo', s)
    s = say('“K002z” 이런 거')
    check('글: 따옴표 안의 값', s['choice']['id'] == 'mailKey', s)
    try:
        say('mailno 일걸요')
        check('글: 없는 이름이면 비슷한 이름을 알려 줌', False, '통과돼 버림')
    except ev.EVError as e:
        check('글: 없는 이름이면 비슷한 이름을 알려 줌', 'mailSN' in str(e) and '키 후보' in str(e), str(e))
    ex2 = _jex({'목록': [{'번호': 11 + i, '제목': 'x%d' % i, '구분': '메일'} for i in range(4)]})
    s = say('번호가 키입니다', ex2)
    check('글: 한글 필드 이름 + 토씨', s['choice'] == {'type': 'json', 'items': '목록', 'id': '번호'}, s)

    # 화면 API로: JSON 웹메일과 HTML 웹메일
    httpd, box = ev.start_demo_server(0)
    port = httpd.server_address[1]
    sc = Screen(os.path.join(tmp, 'say'))
    try:
        rec = ev.Recorder(port, 'DEMOSID=%s; lang=ko' % box.sid)
        body = json.dumps({'folder': 'INBOX', 'page': 1, 'size': 20, 'sort': 'date'}).encode('utf-8')
        rec.go('POST', '/api/mail/list', ['Content-Type: application/json', 'X-CSRF-TOKEN: %s' % box.csrf], body)
        _s, _h, b = rec.go('GET', '/mail/list.do?mbox=INBOX&page=1')
        ids = re.findall(r'name="chk" value="(\d+)"', b.decode('utf-8'))
        d = sc.call('/api/build/read', {'text': raw(rec, 0), 'kind': 'list'})
        spec = {'base': 'http://127.0.0.1:%d' % port, 'list': {'raw': raw(rec, 0), 'roles': roles_of(d['slots']), 'folders': 'INBOX'}}
        sc.call('/api/build/list', {'spec': spec, 'folder': 'INBOX', 'page': 1})
        r = sc.call('/api/build/list', {'spec': spec, 'cached': True, 'folder': 'INBOX',
                                        'choice': {'type': 'say', 'text': '메일 키는 아마 mailid 일 거예요'}})
        check('화면: JSON 응답에서 글로 적은 키로 모으기', r['choice'] == {'type': 'json', 'items': 'data.list', 'id': 'mailId'}
              and r['count'] == 20 and r['said']['word'] == 'mailid', (r.get('choice'), r.get('said')))
        d = sc.call('/api/build/read', {'text': raw(rec, 1), 'kind': 'list'})
        spec = {'base': 'http://127.0.0.1:%d' % port, 'list': {'raw': raw(rec, 1), 'roles': roles_of(d['slots']), 'folders': 'INBOX'}}
        sc.call('/api/build/list', {'spec': spec, 'folder': 'INBOX', 'page': 1})
        r = sc.call('/api/build/list', {'spec': spec, 'cached': True, 'folder': 'INBOX',
                                        'choice': {'type': 'say', 'text': '키 값은 %s 같은 숫자' % ids[3]}})
        check('화면: HTML 응답에서 적은 값 하나로 정규식 만들기', r['choice']['type'] == 'regex'
              and [it['id'] for it in r['items']] == ids, (r['choice'], r['count']))
        r = sc.call('/api/build/list', {'spec': spec, 'cached': True, 'folder': 'INBOX',
                                        'choice': {'type': 'say', 'text': 'chk 칸의 값이 키'}})
        check('화면: HTML 응답에서 이름(name="chk")으로 찾기', [it['id'] for it in r['items']] == ids, (r['said'], r['count']))
        hx = ev.Exch(0, 'GET', 'https://x.test/l', [], b'', 200, [('Content-Type', 'text/html')],
                     ''.join('<tr><td><input type="hidden" name="docKey" value="DK%d"></td><td>%d</td></tr>' % (7000 + i, i)
                             for i in range(5)).encode('utf-8'))
        s = ev.choice_from_words(hx, 'docKey 값 모아 줘')
        rule = ev.make_rule(hx, s['choice'])
        got = [it['id'] for it in ev.parse_items(rule, hx.text(), {'folder': ''}, None)]
        check('글: HTML의 <input name=… value=…> 이름으로 찾기', got == ['DK%d' % (7000 + i) for i in range(5)], (s, got))
    finally:
        sc.close()
        httpd.shutdown()
        httpd.server_close()


def urllib_quote(s):
    import urllib.parse
    return urllib.parse.quote(s)


def main():
    tmp = tempfile.mkdtemp(prefix='emlvault_builder_')
    try:
        test_portal_shape()
        test_json(tmp)
        test_html(tmp)
        test_public_web(tmp)
        test_say(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    ok = all(RESULTS) and bool(RESULTS)
    print('=== %d개 중 %d개 통과' % (len(RESULTS), sum(RESULTS)))
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
