# -*- coding: utf-8 -*-
"""단계별 분석: 캡처가 한 번에 다 갖춰져 있지 않아도 되는지 본다.

    python tests/test_staged.py        (전부)
    python tests/test_staged.py -v     (분석 메모도 출력)

사용자가 하는 일은 "목록 조회 → 메일 키 → 다운로드 요청에 키 넣기"다. 캡처에 목록만 있어도
거절하지 않고 거기까지 만들어야 하고, 다운로드 요청은 나중에 이어 붙일 수 있어야 하며,
저절로 못 이으면 사용자가 키와 자리를 직접 골라 이을 수 있어야 한다.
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
spec = importlib.util.spec_from_file_location('ev', os.path.join(HERE, '..', 'emlvault.py'))
ev = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ev)

VERBOSE = '-v' in sys.argv
RESULTS = []


def check(name, cond, detail=''):
    RESULTS.append(bool(cond))
    print('[%s] %s%s' % ('통과' if cond else '실패', name, (' — ' + str(detail)) if detail != '' else ''))


def show(res):
    if VERBOSE:
        for r in res['report']:
            print('     [%s] %s' % (r['level'], r['text']))
        for k, st in res['stages'].items():
            print('     <%s> %s %s' % (k, 'O' if st.get('ok') else 'X', st.get('text', '')))


def fast(p):
    p['http']['delay'] = 0
    p['http']['retries'] = 0
    return p


JSON_HDR = ['Content-Type: application/json', 'X-Requested-With: XMLHttpRequest']


def json_list(rec, box, folder, page):
    body = json.dumps({'folder': folder, 'page': page, 'size': 20, 'sort': 'date'}).encode('utf-8')
    _st, _h, b = rec.go('POST', '/api/mail/list', JSON_HDR + ['X-CSRF-TOKEN: %s' % box.csrf], body)
    return [m['mailId'] for m in json.loads(b.decode('utf-8'))['data']['list']]


def html_list(rec, mbox, page):
    _st, _h, b = rec.go('GET', '/mail/list.do?mbox=%s&page=%d' % (mbox, page))
    return re.findall(r'name="chk" value="(\d+)"', b.decode('utf-8'))


def new_rec(port, box):
    return ev.Recorder(port, 'DEMOSID=%s; lang=ko' % box.sid)


def test_json(tmp):
    print('--- JSON 웹메일: 목록만 먼저, 다운로드는 나중에')
    httpd, box = ev.start_demo_server(0)
    port = httpd.server_address[1]
    app = ev.App(os.path.join(tmp, 'json'))
    try:
        # 1) 목록 요청 하나뿐인 캡처
        rec = new_rec(port, box)
        ids = json_list(rec, box, 'INBOX', 1)
        app.load_capture_bytes(rec.xml(), 'list.xml')
        try:
            res = app.analyze()
        except ev.EVError as e:
            check('목록만 있어도 거절하지 않음', False, e)
            return
        show(res)
        st, p = res['stages'], res['profile']
        check('목록만 있어도 거절하지 않음', p is not None and not res['complete'])
        check('① 목록 요청을 알아봄', st['list']['ok'] and res['list_idx'] == 0, st['list']['text'])
        check('② 메일 키를 고름(mailId)', st['key']['ok'] and st['key']['field'] == 'mailId', st['key'].get('field'))
        check('② 다른 키 후보도 내놓음', len(st['key']['choices']) >= 1 and st['key']['choices'][0]['value'] == 'mailId',
              [c['value'] for c in st['key']['choices']])
        check('③ 다운로드가 아직 없다고 알려 줌', not st['download']['ok'] and not st['link']['ok'])
        check('쪽 넘김을 이름으로 추정', ((p['list'].get('paging') or {}).get('vars') or {}).get('page', {}).get('start') == 1,
              p['list'].get('paging'))
        check('편지함 자리를 이름으로 추정', [f['value'] for f in p['folders']] == ['INBOX'] and '{{folder' in p['list']['request']['body'],
              p['folders'])
        check('목록까지만 된 규칙: 목록 시험용으로는 통과', ev.validate_profile(p, False) == [])
        check('목록까지만 된 규칙: 수집용으로는 아직', bool(ev.validate_profile(p)))
        try:
            app.save_profile_text(json.dumps(p, ensure_ascii=False))
            check('목록까지만 된 규칙은 저장하지 않음', False, '저장돼 버림')
        except ev.EVError as e:
            check('목록까지만 된 규칙은 저장하지 않음', '다운로드' in str(e), str(e)[:50])
        r1 = app.test_list(fast(p), 'INBOX', 1)
        r2 = app.test_list(p, 'INBOX', 2)
        check('목록 시험이 바로 됨(1쪽)', [it['id'] for it in r1['items']] == [str(i) for i in ids], r1['count'])
        check('목록 시험 2쪽은 다른 메일', r2['count'] > 0 and not set(it['id'] for it in r2['items']) & set(str(i) for i in ids))

        # 2) 사용자가 키를 다른 필드로 바꿈
        res = app.analyze(None, res['list_idx'], 'recvDate')
        check('② 키를 직접 고르면 그대로 따름', res['stages']['key']['field'] == 'recvDate'
              and res['profile']['list']['parse']['fields']['id'] == 'recvDate', res['stages']['key']['field'])

        # 3) 다운로드 요청을 나중에 이어 붙임
        rec2 = new_rec(port, box)
        rec2.go('GET', '/api/mail/download?folder=INBOX&mailId=%d' % ids[1])
        rec2.go('GET', '/api/mail/download?folder=INBOX&mailId=%d' % ids[4])
        app.load_capture_bytes(rec2.xml(), 'download.xml', append=True)
        idxs = [e.idx for e in app.capture]
        check('이어 붙이기: 요청이 뒤에 더해짐', len(app.capture) == 3 and idxs == [0, 1, 2] and app.capture_added == 2, idxs)
        app.load_capture_bytes(rec2.xml(), 'download.xml', append=True)
        check('이어 붙이기: 같은 것을 또 넣어도 겹치지 않음', len(app.capture) == 3 and app.capture_added == 0, len(app.capture))
        res = app.analyze()
        show(res)
        p = res['profile']
        check('이어 붙인 뒤에는 끝까지 분석됨', res['complete'] and res['stages']['link']['ok']
              and res['download_idx'] == [1, 2], res['stages']['link'].get('text'))
        check('다운로드 주소에 키가 들어감', 'mailId={{id|url}}' in p['download']['steps'][-1]['request']['url'],
              p['download']['steps'][-1]['request']['url'])
        app.save_profile_text(json.dumps(fast(p), ensure_ascii=False))
        app.job.run_sync(None, 'full')
        n_inbox = len(box.folders['INBOX'])
        check('그 규칙으로 받은편지함 전부 받기', app.store.stats()['mails'] == n_inbox and app.job.stats['failed'] == 0,
              '%d/%d통' % (app.store.stats()['mails'], n_inbox))

        # 4) 끝까지 된 캡처에서 키만 바꿔도 다운로드에는 원래 값이 들어감
        res = app.analyze(res['download_idx'], res['list_idx'])
        check('목록·다운로드를 표에서 직접 골라도 값으로 이어짐', res['complete'] and res['linked'], res['stages']['link'].get('text'))
        res = app.analyze(res['download_idx'], res['list_idx'], 'recvDate')
        f = res['profile']['list']['parse']['fields']
        url = res['profile']['download']['steps'][-1]['request']['url']
        check('화면에서 키를 바꿀 때(목록·다운로드 고정)도 같음', res['linked'] and f['id'] == 'recvDate'
              and 'mailId={{mailId|url}}' in url, url)
        res = app.analyze(None, None, 'recvDate')
        f = res['profile']['list']['parse']['fields']
        url = res['profile']['download']['steps'][-1]['request']['url']
        check('저절로 이은 뒤에도 키를 바꿀 수 있음', res['complete'] and f['id'] == 'recvDate' and 'mailId' in f.values()
              and '{{id' not in url and 'mailId={{' in url, url)

        # 5) 받은 메일이 캡처한 목록 쪽에 없던 것일 때: 값으로는 못 잇지만 이름으로 잇는다
        app2 = ev.App(os.path.join(tmp, 'json2'))
        try:
            rec3 = new_rec(port, box)
            json_list(rec3, box, 'INBOX', 1)
            far = box.folders['INBOX'][-1]['uid']         # 맨 끝 쪽의 메일
            rec3.go('GET', '/api/mail/download?folder=INBOX&mailId=%d' % far)
            app2.load_capture_bytes(rec3.xml(), 'far.xml')
            res = app2.analyze()
            show(res)
            check('값으로 못 이어도 이름이 같으면 이어 줌', res['complete'] and res['stages']['link']['slot'] == 'query|mailId|0',
                  res['stages']['link'])
            item = app2.test_list(fast(res['profile']), 'INBOX', 1)['items'][0]
            d = app2.test_download(res['profile'], 'INBOX', item)
            check('그렇게 이은 규칙으로 다운로드 시험', d['size'] > 0 and bool(d['subject']), d.get('subject'))
            # 사용자가 자리를 직접 고름(일부러 틀린 자리 → 그 자리에 키가 들어가야 한다)
            res = app2.analyze(res['download_idx'], res['list_idx'], 'mailId', 'query|folder|0')
            url = res['profile']['download']['steps'][-1]['request']['url']
            check('④ 키가 들어갈 자리를 직접 고르면 그대로 따름', res['complete'] and 'folder={{id|url}}' in url, url)
            ch = [c['value'] for c in res['stages']['link']['choices']]
            check('④ 고를 수 있는 자리를 내놓음', 'query|mailId|0' in ch and 'query|folder|0' in ch, ch)
        finally:
            app2.store.close()

        # 6) 다운로드 요청만 있는 캡처
        app3 = ev.App(os.path.join(tmp, 'json3'))
        try:
            app3.load_capture_bytes(rec2.xml(), 'download.xml')
            res = app3.analyze()
            show(res)
            check('다운로드만 있어도 거절하지 않고 빠진 것을 알려 줌', not res['complete'] and res['profile'] is None
                  and res['stages']['download']['ok'] and not res['stages']['list']['ok']
                  and '목록' in res['stages']['list']['text'], res['stages']['list']['text'][:40])
            rec4 = new_rec(port, box)
            json_list(rec4, box, 'INBOX', 1)
            app3.load_capture_bytes(rec4.xml(), 'list.xml', append=True)       # 순서가 거꾸로여도 된다
            res = app3.analyze()
            check('목록을 나중에 붙여도 끝까지 분석됨', res['complete'], res['stages']['link'].get('text'))
        finally:
            app3.store.close()

        # 7) 화면 서버로도 같은 흐름이 되는지
        test_api(tmp, rec, rec2, box)
    finally:
        app.store.close()
        httpd.shutdown()
        httpd.server_close()


def test_api(tmp, rec_list, rec_dl, box):
    app = ev.App(os.path.join(tmp, 'api'))
    handler = type('BoundHandler', (ev.Handler,), {'app': app, 'port': 0})
    httpd = ev._Server(('127.0.0.1', 0), handler)
    handler.port = port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=20)

    def call(method, path, body=None, ctype='application/json'):
        hs = {'Host': '127.0.0.1:%d' % port, 'X-EV': '1', 'Content-Type': ctype}
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode('utf-8')
        conn.request(method, path, body=body, headers=hs)
        r = conn.getresponse()
        data = r.read()
        try:
            return r.status, json.loads(data.decode('utf-8'))
        except ValueError:
            return r.status, data

    try:
        st, r = call('POST', '/api/capture/load', rec_list.xml(), 'application/octet-stream')
        ok1 = st == 200 and r['count'] == 1
        st, a = call('POST', '/api/capture/analyze', {})
        ok2 = st == 200 and not a['complete'] and a['stages']['list']['ok'] and bool(a['profile_text'])
        st, t = call('POST', '/api/test/list', {'text': a['profile_text'], 'folder': 'INBOX', 'page': 1})
        ok3 = st == 200 and t['count'] == 20
        st, d = call('POST', '/api/test/download', {'text': a['profile_text'], 'folder': 'INBOX', 'item': t['items'][0]})
        ok4 = st != 200 and '다운로드' in json.dumps(d, ensure_ascii=False)
        check('화면 서버: 목록만으로 분석·목록 시험, 다운로드 시험은 까닭을 알림', ok1 and ok2 and ok3 and ok4, [ok1, ok2, ok3, ok4])
        st, r = call('POST', '/api/capture/load?append=1', rec_dl.xml(), 'application/octet-stream')
        ok1 = st == 200 and r['count'] == 3 and r['appended'] and r['added'] == 2
        st, a = call('POST', '/api/capture/analyze', {})
        ok2 = st == 200 and a['complete']
        st, r = call('POST', '/api/capture/clear', {})
        ok3 = st == 200 and r['count'] == 0
        st, r = call('POST', '/api/capture/load?append=1', rec_dl.xml(), 'application/octet-stream')
        ok4 = st == 200 and r['count'] == 2 and not r['appended']     # 비어 있으면 그냥 새로 불러온 것
        check('화면 서버: 이어 붙이기·끝까지 분석·캡처 비우기', ok1 and ok2 and ok3 and ok4, [ok1, ok2, ok3, ok4])
    except Exception as e:
        check('화면 서버', False, repr(e))
    finally:
        conn.close()
        httpd.shutdown()
        httpd.server_close()
        app.store.close()


def test_html(tmp):
    print('--- HTML 웹메일: 목록만 먼저, 다운로드는 나중에')
    httpd, box = ev.start_demo_server(0)
    port = httpd.server_address[1]
    app = ev.App(os.path.join(tmp, 'html'))
    try:
        rec = new_rec(port, box)
        ids = html_list(rec, 'INBOX', 1)
        app.load_capture_bytes(rec.xml(), 'list.xml')
        res = app.analyze()
        show(res)
        p = res['profile']
        check('HTML 목록만 있어도 거절하지 않음', p is not None and not res['complete'] and res['stages']['list']['ok'],
              res['stages']['list']['text'])
        if p is None:
            return
        got = [it['id'] for it in ev.parse_items(p['list']['parse'], app.capture[0].text(), {'folder': 'INBOX'}, None)]
        check('HTML에서 메일 키를 어림잡음', got == ids, '%d개 중 %d개' % (len(ids), len(set(got) & set(ids))))
        r2 = app.test_list(fast(p), 'INBOX', 2)
        check('HTML 목록 시험 2쪽', r2['count'] > 0 and not set(it['id'] for it in r2['items']) & set(ids), r2['count'])
        rec2 = new_rec(port, box)
        rec2.go('GET', '/mail/downloadEml.do?mbox=INBOX&uid=%s' % ids[1])
        rec2.go('GET', '/mail/downloadEml.do?mbox=INBOX&uid=%s' % ids[4])
        app.load_capture_bytes(rec2.xml(), 'download.xml', append=True)
        res = app.analyze()
        show(res)
        check('HTML: 다운로드를 이어 붙이면 끝까지 분석됨', res['complete'] and res['linked'], res['stages']['link'].get('text'))
        # 저절로 이은 것을 두고, 자리만 직접 골라도 지금 쓰는 정규식 키가 그대로 유지된다
        pat = res['stages']['key']['field']
        res2 = app.analyze(res['download_idx'], res['list_idx'], pat, 'query|uid|0')
        u2 = res2['profile']['download']['steps'][-1]['request']['url'] if res2['complete'] else ''
        check('HTML: 자리를 직접 골라도 쓰던 키(정규식)가 유지됨', res2['complete'] and not res2['linked']
              and res2['profile']['list']['parse']['fields']['id'] == pat and 'uid={{id|url}}' in u2, u2)
        if res['complete']:
            app.save_profile_text(json.dumps(fast(res['profile']), ensure_ascii=False))
            app.job.run_sync(None, 'full')
            n_inbox = len(box.folders['INBOX'])
            check('HTML: 그 규칙으로 받은편지함 전부 받기', app.store.stats()['mails'] == n_inbox and app.job.stats['failed'] == 0,
                  '%d/%d통' % (app.store.stats()['mails'], n_inbox))
    finally:
        app.store.close()
        httpd.shutdown()
        httpd.server_close()


def test_portal_shape():
    """큰 포털 웹메일에서 흔한 모양: 쿼리로 가는 POST 목록, 항목마다 식별자 비슷한 값이 여럿."""
    print('--- 식별자 비슷한 값이 여럿인 JSON 목록(네트워크 없이)')
    rows = []
    for i in range(30):
        rows.append({'mailSN': str(41000 + i), 'folderSN': '0', 'folderName': None, 'status': '1048576',
                     'from': {'name': '보낸이%d' % (i % 4), 'email': 'user%d@example.test' % (i % 4)},
                     'subject': '시험 제목 %d' % i, 'receivedTime': str(1765000000 + i * 61), 'sentTime': str(1765000000 + i * 61),
                     'size': str(2000 + i * 7), 'attachCount': '0', 'priority': '3',
                     'mimeSN': '%d.%06d.%03d.%05d' % (1765000000 + i, 100000 + i, i, 20000 + i),
                     'toList': [{'name': '받는이', 'email': 'me@example.test'}], 'attachInfo': [],
                     'threadId': 't%07d' % (i // 2)})
    body = json.dumps({'currentTime': 1765001234, 'lastPage': 4, 'Message': 'OK', 'pageSize': 30, 'unreadCount': 3,
                       'mailData': rows, 'folderName': '받은메일함', 'totalCount': '112', 'listCount': '30',
                       'Result': 'OK'}, ensure_ascii=False).encode('utf-8')
    url = 'https://mail.example.test/json/list?folderSN=0&page=1&viewMode=time&previewMode=1&sortField=1&sortType=0&u=tester'
    hdr = [('Host', 'mail.example.test'), ('Accept', 'application/json'), ('Cookie', 'SES=abc123def456; AUT=zzz999')]
    ex = ev.Exch(0, 'POST', url, hdr, b'', 200, [('Content-Type', 'application/json; charset=UTF-8')], body)
    res = ev.Analyzer([ex]).run()
    show(res)
    p = res['profile']
    check('목록 요청 하나만으로 목록 규칙이 나옴', p is not None and not res['complete'] and p['list']['parse']['items'] == 'mailData')
    if p is None:
        return
    f = p['list']['parse']['fields']
    check('여러 후보 가운데 메일 키를 고름(mailSN)', f['id'] == 'mailSN', f['id'])
    ch = [c['value'] for c in res['stages']['key']['choices']]
    check('다른 후보(mimeSN)도 고를 수 있게 내놓음', 'mimeSN' in ch and 'folderSN' not in ch, ch)
    check('제목·보낸사람·날짜 필드도 잡음', f.get('subject') == 'subject' and f.get('from', '').startswith('from.') and 'date' in f, dict(f))
    lurl = p['list']['request']['url']
    check('쪽·편지함 자리를 잡음', 'page={{page' in lurl and 'folderSN={{folder' in lurl and [x['value'] for x in p['folders']] == ['0'], lurl)
    check('세션으로 쓸 요청을 알려 줌', res['session_exs'] == [0], res['session_exs'])
    res2 = ev.Analyzer([ex]).run(None, 0, 'mimeSN')
    check('키를 mimeSN으로 바꾸면 그대로 따름', res2['profile']['list']['parse']['fields']['id'] == 'mimeSN')
    # 다운로드 요청을 더하면 값으로 이어진다(키가 다른 이름의 파라미터로 가도)
    d1 = ev.Exch(1, 'GET', 'https://mail.example.test/read/down?mailSN=41003&u=tester', hdr, b'', 200,
                 [('Content-Type', 'message/rfc822'), ('Content-Disposition', 'attachment; filename="a.eml"')], b'')
    d2 = ev.Exch(2, 'GET', 'https://mail.example.test/read/down?mailSN=41007&u=tester', hdr, b'', 200,
                 [('Content-Type', 'message/rfc822'), ('Content-Disposition', 'attachment; filename="b.eml"')], b'')
    res3 = ev.Analyzer([ex, d1, d2]).run()
    show(res3)
    u3 = res3['profile']['download']['steps'][-1]['request']['url'] if res3['complete'] else ''
    check('본문 없는 다운로드 응답(HAR)도 헤더로 알아보고 이음', res3['complete'] and 'mailSN={{id|url}}' in u3, u3)
    rep = ev.structure_report([ex, d1, d2], res3)
    check('구조 요약에 메일 키 값이 새지 않음', '41003' not in rep and '41000' not in rep and 'example.test' not in rep)


def main():
    tmp = tempfile.mkdtemp(prefix='emlvault_staged_')
    try:
        test_portal_shape()
        test_json(tmp)
        test_html(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    ok = all(RESULTS) and bool(RESULTS)
    print('=== %d개 중 %d개 통과' % (len(RESULTS), sum(RESULTS)))
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
