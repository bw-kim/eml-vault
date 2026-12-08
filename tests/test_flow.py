# -*- coding: utf-8 -*-
"""흐름: 노드를 이어 메일함을 훑고 새 것만 받는 것을 화면 서버 API로 끝까지 해 본다.

    python tests/test_flow.py
"""
import contextlib
import http.client
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.parse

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
        self.conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=60)

    def call(self, path, body=None, ok=True):
        hs = {'Host': '127.0.0.1:%d' % self.port, 'X-EV': '1', 'Content-Type': 'application/json'}
        if body is None:
            self.conn.request('GET', path, headers=hs)
        else:
            self.conn.request('POST', path, body=json.dumps(body).encode('utf-8'), headers=hs)
        r = self.conn.getresponse()
        data = json.loads(r.read().decode('utf-8'))
        if ok and r.status != 200:
            raise RuntimeError('%s → HTTP %d %s' % (path, r.status, data.get('error')))
        if not ok:
            return r.status, data
        return data

    def wait_job(self, timeout=180):
        t0 = time.time()
        while time.time() - t0 < timeout:
            s = self.call('/api/job?since=0')
            if not s['running']:
                return s
            time.sleep(0.1)
        raise RuntimeError('작업이 끝나지 않습니다')

    def run(self, fid, mode='quick', max_new=0):
        self.call('/api/flow/run', {'id': fid, 'mode': mode, 'max_new': max_new})
        s = self.wait_job()
        return s, self.call('/api/flow?id=' + fid)['state']

    def close(self):
        self.conn.close()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.app.store.close()


def raw(rec, i):
    return rec.pairs[i][2].decode('utf-8')


def by_name(slots):
    return dict((s['name'] or s['label'], s) for s in slots)


def cfgs(slots):
    return dict((s['code'], s['cfg']) for s in slots if s['cfg']['src'] != 'keep')


def json_requests(port, box):
    rec = ev.Recorder(port, 'DEMOSID=%s; lang=ko' % box.sid)
    body = json.dumps({'folder': 'INBOX', 'page': 1, 'size': 20, 'sort': 'date'}).encode('utf-8')
    _s, _h, b = rec.go('POST', '/api/mail/list', ['Content-Type: application/json', 'X-CSRF-TOKEN: %s' % box.csrf], body)
    ids = [m['mailId'] for m in json.loads(b.decode('utf-8'))['data']['list']]
    rec.go('GET', '/api/mail/download?folder=INBOX&mailId=%d' % ids[3])
    return raw(rec, 0), raw(rec, 1), ids


def test_json(tmp):
    print('--- JSON 웹메일: 목록 조회 → 항목 추출 → 중복 제거 → 메일 다운로드 → 저장')
    httpd, box = ev.start_demo_server(0)
    port = httpd.server_address[1]
    base = 'http://127.0.0.1:%d' % port
    data = os.path.join(tmp, 'json')
    sc = Screen(data)
    try:
        L, D, ids = json_requests(port, box)
        f = sc.call('/api/flow/new', {'name': '데모 메일'})['flow']
        check('새 흐름', f['id'].startswith('f') and f['nodes'] == [] and f['schedule']['on'] is False)
        fid = f['id']
        f['http'] = {'delay': 0}
        f['nodes'] = [{'id': 'n1', 'type': 'request', 'name': '목록', 'x': 40, 'y': 100, 'raw': '', 'base': base, 'slots': {}}]
        r = sc.call('/api/flow/read', {'flow': f, 'node': 'n1', 'raw': L, 'base': base})
        s = by_name(r['slots'])
        check('요청 읽기: 로그인 쿠키를 이 흐름의 세션으로', r['login'] and r['session']['set'] and r['base'] == base)
        check('요청 읽기: 원문에서 쿠키·토큰을 뺌', box.sid not in r['raw'] and box.csrf not in r['raw'])
        check('요청 읽기: 쪽 번호·편지함 자리를 어림잡음', s['page']['cfg']['src'] == 'page' and s['folder']['cfg']['src'] == 'list'
              and s['size']['cfg']['src'] == 'keep', [(k, v['cfg']['src']) for k, v in s.items()])
        fcode = s['folder']['code']
        n1 = f['nodes'][0]
        n1.update(raw=r['raw'], slots=cfgs(r['slots']))
        n1['slots'][fcode] = {'src': 'list', 'values': '받은편지함=INBOX, 보낸편지함=Sent'}
        f['nodes'] += [{'id': 'n2', 'type': 'split', 'name': '목록 항목', 'x': 300, 'y': 100, 'mode': 'json', 'path': 'data.list'},
                       {'id': 'n3', 'type': 'dedupe', 'name': '새 것만', 'x': 560, 'y': 100,
                        'key': '{{n1:slot:%s}}/{{n2:mailId}}' % fcode}]
        f['edges'] = [['n1', 'n2'], ['n2', 'n3']]
        f = sc.call('/api/flow/save', {'flow': f})['flow']
        with io.open(os.path.join(data, 'flows', fid + '.json'), encoding='utf-8') as fp:
            ftext = fp.read()
        check('흐름 파일에 쿠키·토큰이 남지 않음', box.sid not in ftext and box.csrf not in ftext)

        t = sc.call('/api/flow/test', {'flow': f, 'upto': 'n3'})
        sm = t['samples']
        check('실행해 보기: 요청은 첫 쪽 한 번만', t['error'] == '' and t['stats']['requests'] == 1, (t['error'], t['stats']))
        check('실행해 보기: 요청 응답과 배열 후보', sm['n1']['kind'] == 'resp' and sm['n1']['status'] == 200
              and any(a['path'] == 'data.list' and a['keys'][:1] == ['mailId'] for a in sm['n1']['arrays']))
        check('실행해 보기: 넣은 값과 그 이름', sm['n1']['used'].get(fcode) == 'INBOX' and sm['n1']['labels'].get(fcode) == '받은편지함')
        check('실행해 보기: 항목 20개', sm['n2']['out'] == 20 and 'mailId' in sm['n2']['fields']
              and [r_['mailId'] for r_ in sm['n2']['rows']] == [str(i) for i in ids])
        check('실행해 보기: 새 것 20', sm['n3']['counts']['new'] == 20)
        check('실행해 보기는 보관함에 넣지 않음', sc.app.store.stats()['mails'] == 0)

        f['nodes'].append({'id': 'n4', 'type': 'request', 'name': '내려받기', 'x': 820, 'y': 100, 'raw': '', 'base': base, 'slots': {}})
        f['edges'].append(['n3', 'n4'])
        r4 = sc.call('/api/flow/read', {'flow': f, 'node': 'n4', 'raw': D, 'base': base})
        s4 = by_name(r4['slots'])
        check('내려받기 읽기: 메일 번호 자리를 앞 항목에 이음', s4['mailId']['cfg'].get('expr') == '{{n2:mailId}}', s4['mailId'])
        check('내려받기 읽기: 편지함 자리를 목록 요청에 넣은 값에 이음',
              s4['folder']['cfg'].get('expr') == '{{n1:slot:%s}}' % fcode, s4['folder'])
        f['nodes'][-1].update(raw=r4['raw'], slots=cfgs(r4['slots']))
        f['nodes'].append({'id': 'n5', 'type': 'save', 'name': '저장', 'x': 1080, 'y': 100, 'as': 'auto',
                           'folder': '{{n1:label:%s}}' % fcode})
        f['edges'].append(['n4', 'n5'])
        f = sc.call('/api/flow/save', {'flow': f})['flow']
        t = sc.call('/api/flow/test', {'flow': f})
        row = (t['samples'].get('n5') or {}).get('rows', [{}])[0]
        check('실행해 보기: 저장 미리 보기(eml·제목·폴더·열쇠)', row.get('저장 형식') == '메일(eml)' and row.get('폴더') == '받은편지함'
              and bool(row.get('제목')) and row.get('키') == 'INBOX/%d' % ids[0], row)
        check('실행해 보기: 내려받기는 첫 항목만', t['stats']['requests'] == 2 and sc.app.store.stats()['mails'] == 0, t['stats'])

        # 실제로 돌리기
        j, st = sc.run(fid)
        check('실행: 두 편지함 전부 받음', st['state'] == 'done' and st['stats']['saved'] == box.total() and st['stats']['failed'] == 0,
              st.get('message'))
        check('실행: 노드마다 들어오고 나간 수', st['nodes']['n5']['out'] == box.total() and st['nodes']['n1']['in'] == 1)
        folders = dict((x['name'], x['count']) for x in sc.app.store.stats()['folders'])
        check('편지함 이름으로 보관(검색에서 고를 수 있음)', folders.get('받은편지함') == 47 and folders.get('보낸편지함') == 9, folders)
        hits = sc.call('/api/search?q=' + 'Firewall')
        check('받은 메일을 검색', hits['total'] > 0)
        t = sc.call('/api/flow/test', {'flow': f})
        sm = t['samples']
        check('다 받은 뒤 실행해 보기: 이미 받은 첫 항목으로 다음 노드를 미리 봄', sm['n3']['counts']['new'] == 0
              and sm['n3'].get('preview') == 'INBOX/%d' % ids[0] and sm['n5']['rows'][0]['키'] == 'INBOX/%d' % ids[0]
              and sc.app.store.stats()['mails'] == box.total(), (sm['n3'].get('preview'), sm.get('n5', {}).get('rows')))

        box.add_new(2)
        j, st = sc.run(fid)
        check('다시 실행: 새로 온 2통만', st['stats']['saved'] == 2 and st['stats']['new'] == 2 and st['stats']['requests'] <= 8,
              st['message'])
        box.add_new(1)
        j, st = sc.run(fid, 'count')
        check('세기만: 받지 않고 1통 셈', st['stats']['new'] == 1 and st['stats']['saved'] == 0
              and sc.app.store.stats()['mails'] == box.total() - 1, st['message'])
        box.add_new(2)
        j, st = sc.run(fid, 'quick', 2)
        check('최대 개수: 2통에서 멈춤', st['stats']['saved'] == 2, st['message'])
        j, st = sc.run(fid)
        check('최대 개수: 남은 1통은 다음에', st['stats']['saved'] == 1 and sc.app.store.stats()['mails'] == box.total(), st['message'])

        # 세션이 만료되면
        box.new_session()
        box.add_new(1)
        j, st = sc.run(fid)
        check('세션 만료를 알아챔', st['state'] == 'expired' and j['state'] == 'expired', st.get('message'))
        r = sc.call('/api/flow/session', {'id': fid, 'text': 'POST /api/mail/list HTTP/1.1\nHost: 127.0.0.1:%d\nCookie: DEMOSID=%s\n'
                                                           'X-CSRF-TOKEN: %s\n' % (port, box.sid, box.csrf)})
        check('세션 붙여 넣기: 그 서버의 세션으로', r['host'] == '127.0.0.1:%d' % port and any(h['set'] and not h['dead'] for h in r['hosts']))
        j, st = sc.run(fid)
        check('새 세션으로 이어 받기', st['state'] == 'done' and st['stats']['saved'] == 1, st['message'])

        r = sc.call('/api/flow/session', {'id': fid, 'remember': True})
        sp = os.path.join(data, 'flows', fid + '.session')
        check('세션을 이 PC에 저장', r['saved'] and os.path.isfile(sp))
        if os.name == 'nt':
            with open(sp, 'rb') as fp:
                check('저장한 세션은 암호화(윈도우)', box.sid.encode('ascii') not in fp.read())

        # 같은 이름의 필드(status 등)도 항목 값으로
        f2 = json.loads(json.dumps(f))
        f2['nodes'][1]['path'] = 'data.list'
        f2['nodes'][2]['key'] = '{{n2:size}}|{{n2:read}}|{{n2:mailId}}'
        t = sc.call('/api/flow/test', {'flow': f2, 'upto': 'n3'})
        check('항목 필드 이름이 size 같은 것이어도 값을 꺼냄', t['error'] == '' and t['samples']['n3']['counts']['known'] == 0
              and t['samples']['n3']['counts']['new'] == 20, (t['error'], t['samples'].get('n3', {}).get('error')))
    finally:
        sc.close()

    # 다시 켜도 저장한 세션으로 이어짐
    sc = Screen(data)
    try:
        info = sc.call('/api/flow?id=' + fid)['session']
        check('다시 켜면 저장한 세션을 읽음', info['saved'] and any(h['set'] for h in info['hosts']))
        box.add_new(1)
        j, st = sc.run(fid)
        check('다시 켠 뒤에도 붙여 넣지 않고 받음', st['stats']['saved'] == 1 and st['state'] == 'done', st['message'])

        # 주기 실행
        f = sc.call('/api/flow?id=' + fid)['flow']
        f['schedule'] = {'on': True, 'every': 5}
        r = sc.call('/api/flow/save', {'flow': f})
        f['rev'] = r['flow']['rev']     # 화면처럼 저장 판 번호를 따라간다(안 그러면 다른 창 저장으로 보고 막는다)
        nxt = ev._ts_parse(r['state'].get('next_at') or '')
        check('주기 실행을 켜면 다음 실행 시각', nxt and 4 * 60 < nxt - time.time() <= 5 * 60 + 2, r['state'].get('next_at'))
        check('작업 스케줄러 명령', 'schtasks /Create' in r['task'] and '/MO 5' in r['task'] and ('run %s' % fid) in r['task'])
        check('때가 안 되면 돌리지 않음', sc.app.flows.tick(time.time()) is None)
        box.add_new(1)
        got = sc.app.flows.tick(time.time() + 6 * 60)
        sc.wait_job()
        st = sc.call('/api/flow?id=' + fid)['state']
        check('때가 되면 저절로 돌림', got == fid and st['stats']['saved'] == 1 and ev._ts_parse(st['next_at']) > time.time() + 4 * 60,
              (got, st.get('message'), st.get('next_at')))
        f['schedule'] = {'on': False, 'every': 5}
        r = sc.call('/api/flow/save', {'flow': f})
        check('주기 실행을 끄면 다음 실행 없음', not r['state'].get('next_at'))

        # 사본·지우기
        c = sc.call('/api/flow/new', {'copy': fid})['flow']
        check('복제본은 수집 이력을 따로 셈', c['id'] != fid and c['name'].endswith('복제본') and 'key_prefix' not in c
              and c['schedule']['on'] is False)
        t = sc.call('/api/flow/test', {'flow': c, 'upto': 'n3'})
        check('사본에서는 모두 새 것', t['samples']['n3']['counts']['new'] == 20, t['samples']['n3'].get('counts'))
        d = sc.call('/api/flow/delete', {'id': c['id']})
        names = os.listdir(os.path.join(data, 'flows', '_deleted'))
        check('지운 흐름은 _deleted로 옮겨 둠', any(n.startswith(c['id']) for n in names)
              and c['id'] not in [x['id'] for x in sc.call('/api/flows')['flows']], d)

        # 잘못 이은 흐름
        bad = json.loads(json.dumps(f))
        bad['edges'] = [['n1', 'n2'], ['n2', 'n1']]
        code, err = sc.call('/api/flow/test', {'flow': bad}, ok=False)
        check('연결이 순환하면 알려 줌', code >= 400 and '순환' in err.get('error', ''), err)
        bad['edges'] = [['n1', 'n2'], ['n3', 'n2']]
        nb = sc.call('/api/flow/save', {'flow': bad, 'force': True})['flow']
        check('들어오는 선은 하나만 남김', nb['edges'] == [['n1', 'n2']], nb['edges'])
        sc.call('/api/flow/save', {'flow': f, 'force': True})
    finally:
        sc.close()

    # 명령줄
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = ev.main(['--data', data, 'flows'])
    check('명령줄: 흐름 목록', rc == 0 and '데모 메일' in out.getvalue(), out.getvalue().strip()[:120])
    box.add_new(1)
    old = time.time() - 120     # 방금 저장한 프로젝트는 명령줄 실행이 1분 기다리므로 고친 지 오래된 것처럼
    os.utime(os.path.join(data, 'flows', fid + '.json'), (old, old))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = ev.main(['--data', data, 'run', '데모 메일'])
    check('명령줄: 이름으로 흐름 돌리기', rc == 0 and '저장 1' in out.getvalue(), out.getvalue().strip().splitlines()[-1:])
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = ev.main(['--data', data, 'run', '없는 흐름'])
    check('명령줄: 없는 흐름이면 있는 것을 알려 줌', rc == 1 and '데모 메일' in out.getvalue())
    httpd.shutdown()
    httpd.server_close()


def test_html(tmp):
    print('--- HTML 웹메일: 원문에서 값을 선택해 정규식으로 분할')
    httpd, box = ev.start_demo_server(0)
    port = httpd.server_address[1]
    base = 'http://127.0.0.1:%d' % port
    sc = Screen(os.path.join(tmp, 'html'))
    try:
        rec = ev.Recorder(port, 'DEMOSID=%s' % box.sid)
        _s, _h, b = rec.go('GET', '/mail/list.do?mbox=INBOX&page=1')
        uids = __import__('re').findall(r'name="chk" value="(\d+)"', b.decode('utf-8'))
        rec.go('GET', '/mail/downloadEml.do?mbox=INBOX&uid=%s' % uids[2])
        f = sc.call('/api/flow/new', {'name': 'HTML 메일'})['flow']
        fid = f['id']
        f['http'] = {'delay': 0}
        f['nodes'] = [{'id': 'n1', 'type': 'request', 'name': '목록', 'x': 40, 'y': 100, 'raw': '', 'base': base, 'slots': {}}]
        r = sc.call('/api/flow/read', {'flow': f, 'node': 'n1', 'raw': raw(rec, 0), 'base': base})
        s = by_name(r['slots'])
        check('HTML 목록 읽기: 쪽·편지함 자리', s['page']['cfg']['src'] == 'page' and s['mbox']['cfg']['src'] == 'list',
              [(k, v['cfg']['src']) for k, v in s.items()])
        mcode = s['mbox']['code']
        f['nodes'][0].update(raw=r['raw'], slots=cfgs(r['slots']))
        f['nodes'][0]['slots'][mcode] = {'src': 'list', 'values': '받은편지함=INBOX, 보낸편지함=Sent'}
        t = sc.call('/api/flow/test', {'flow': f, 'upto': 'n1'})
        check('실행해 보기: HTML 응답', t['samples']['n1']['kind'] == 'resp' and not t['samples']['n1']['json'])
        dv = sc.call('/api/flow/derive', {'flow': f, 'node': 'n1', 'values': [uids[1]]})
        check('고른 글자로 정규식 만들기', dv['count'] == 15 and dv['pattern'], dv)
        said = sc.call('/api/flow/say', {'flow': f, 'node': 'n1', 'text': '메일 키는 chk 값'})
        check('글로 찾기도 정규식으로', said['choice']['type'] == 'regex' and bool(said['choice']['id']), said)
        f['nodes'] += [{'id': 'n2', 'type': 'split', 'name': '메일 번호', 'x': 300, 'y': 100, 'mode': 'regex',
                        'pattern': dv['pattern'], 'name_field': 'uid'},
                       {'id': 'n3', 'type': 'dedupe', 'name': '새 것만', 'x': 560, 'y': 100, 'key': '{{n1:slot:%s}}/{{n2:uid}}' % mcode},
                       {'id': 'n4', 'type': 'request', 'name': '내려받기', 'x': 820, 'y': 100, 'raw': '', 'base': base, 'slots': {}}]
        f['edges'] = [['n1', 'n2'], ['n2', 'n3'], ['n3', 'n4']]
        t = sc.call('/api/flow/test', {'flow': f, 'upto': 'n3'})
        check('정규식으로 나눈 항목', t['samples']['n2']['out'] == 15 and t['samples']['n2']['rows'][0]['uid'] == uids[0],
              t['samples']['n2'].get('rows', [])[:1])
        r4 = sc.call('/api/flow/read', {'flow': f, 'node': 'n4', 'raw': raw(rec, 1), 'base': base})
        s4 = by_name(r4['slots'])
        check('내려받기 읽기: uid·mbox 자리를 앞에 이음', s4['uid']['cfg'].get('expr') == '{{n2:uid}}'
              and s4['mbox']['cfg'].get('expr') == '{{n1:slot:%s}}' % mcode, [(k, v['cfg']) for k, v in s4.items()])
        f['nodes'][-1].update(raw=r4['raw'], slots=cfgs(r4['slots']))
        f['nodes'].append({'id': 'n5', 'type': 'save', 'name': '저장', 'x': 1080, 'y': 100, 'folder': '{{n1:label:%s}}' % mcode})
        f['edges'].append(['n4', 'n5'])
        f = sc.call('/api/flow/save', {'flow': f})['flow']
        j, st = sc.run(fid, 'full')
        check('HTML 흐름으로 전부 받기', st['stats']['saved'] == box.total() and st['stats']['failed'] == 0, st['message'])
    finally:
        sc.close()
        httpd.shutdown()
        httpd.server_close()


def test_file_save(tmp):
    print('--- 메일이 아닌 응답을 파일로 저장(제목·작성자는 노드에서 지정)')
    httpd, box = ev.start_demo_server(0)
    port = httpd.server_address[1]
    base = 'http://127.0.0.1:%d' % port
    sc = Screen(os.path.join(tmp, 'file'))
    try:
        L, _D, ids = json_requests(port, box)
        f = sc.call('/api/flow/new', {'name': '목록 보관'})['flow']
        f['http'] = {'delay': 0}
        f['nodes'] = [{'id': 'n1', 'type': 'request', 'name': '목록', 'x': 40, 'y': 100, 'raw': '', 'base': base, 'slots': {}}]
        r = sc.call('/api/flow/read', {'flow': f, 'node': 'n1', 'raw': L, 'base': base})
        f['nodes'][0].update(raw=r['raw'], slots={})
        f['nodes'] += [{'id': 'n2', 'type': 'save', 'name': '저장', 'x': 300, 'y': 100, 'as': 'file', 'folder': '목록',
                        'subject': '목록 {{n1:json:data.total}}통', 'from': '{{n1:json:data.folder}}'}]
        f['edges'] = [['n1', 'n2']]
        f = sc.call('/api/flow/save', {'flow': f})['flow']
        t = sc.call('/api/flow/test', {'flow': f})
        row = t['samples']['n2']['rows'][0]
        check('파일 저장 미리 보기: 지정한 제목·작성자', row['저장 형식'] == '파일' and row['제목'] == '목록 %d통' % 47
              and row['보낸사람'] == 'INBOX' and row['확장자'] == '.json', row)
        j, st = sc.run(f['id'])
        m = sc.call('/api/search?q=' + urllib.parse.quote('목록'))
        check('파일로 저장하고 지정한 제목으로 색인', st['stats']['saved'] == 1 and m['total'] >= 1
              and m['rows'][0]['subject'] == '목록 47통', (st['message'], [x['subject'] for x in m['rows']][:3]))
    finally:
        sc.close()
        httpd.shutdown()
        httpd.server_close()


def test_migrate(tmp):
    print('--- 예전 조립 규칙을 프로젝트로 옮기고 수집 이력을 이어 씀')
    httpd, box = ev.start_demo_server(0)
    port = httpd.server_address[1]
    data = os.path.join(tmp, 'old')
    sc = Screen(data)
    try:
        L, D, ids = json_requests(port, box)
        d = sc.call('/api/build/read', {'text': L, 'kind': 'list'})
        roles = {}
        for s in d['slots']:
            r = {'role': s['role']}
            if s['role'] in ('page', 'offset'):
                r.update(start=s['start'], step=s['step'])
            roles[s['code']] = r
        spec = {'base': 'http://127.0.0.1:%d' % port, 'list': {'raw': L, 'roles': roles, 'folders': '받은편지함=INBOX, 보낸편지함=Sent'}}
        sc.call('/api/build/list', {'spec': spec, 'folder': 'INBOX', 'page': 1})
        r = sc.call('/api/build/list', {'spec': spec, 'cached': True, 'folder': 'INBOX',
                                        'choice': {'type': 'json', 'items': 'data.list', 'id': 'mailId'}})
        spec['parse'] = r['rule']
        d3 = sc.call('/api/build/read', {'text': D, 'kind': 'download', 'parse': spec['parse'], 'folder': 'INBOX'})
        roles3 = {}
        for s in d3['slots']:
            roles3[s['code']] = dict((k, s[k]) for k in ('role', 'field', 'pre', 'post') if s.get(k) is not None)
        spec['download'] = {'raw': D, 'roles': roles3}
        pr = sc.call('/api/build/profile', {'spec': spec})
        sc.call('/api/profile', {'text': pr['profile_text']})
        p = sc.app.profile
        p['http']['delay'] = 0
        sc.app.save_profile_text(json.dumps(p, ensure_ascii=False))
        sc.app.job.run_sync(['INBOX'], 'full')
        before = sc.app.store.stats()['mails']
        check('예전 규칙으로 받은편지함을 받아 둠', before == 47, before)
    finally:
        sc.close()
    sc = Screen(data)
    try:
        fl = sc.call('/api/flows')['flows']
        check('다시 켜면 예전 규칙을 흐름 하나로 옮김', len(fl) == 1 and fl[0]['nodes'] == 5, [(x['name'], x['nodes']) for x in fl])
        fid = fl[0]['id']
        f = sc.call('/api/flow?id=' + fid)['flow']
        check('옮긴 흐름은 예전 수집 이력을 그대로 씀', f.get('key_prefix') == '' and [n['type'] for n in f['nodes']]
              == ['request', 'split', 'dedupe', 'request', 'save'], [n['type'] for n in f['nodes']])
        check('옮긴 흐름의 저장 형식은 eml만(오류 화면을 수집됨으로 남기지 않게)', f['nodes'][-1].get('as') == 'eml',
              f['nodes'][-1].get('as'))
        sc.call('/api/flow/session', {'id': fid, 'text': 'Host: 127.0.0.1:%d\nCookie: DEMOSID=%s\nX-CSRF-TOKEN: %s'
                                                         % (port, box.sid, box.csrf)})
        f['http']['delay'] = 0
        sc.call('/api/flow/save', {'flow': f})
        j, st = sc.run(fid)
        check('옮긴 흐름: 이미 받은 47통은 건너뛰고 보낸편지함 9통만', st['stats']['saved'] == 9 and st['stats']['failed'] == 0
              and sc.app.store.stats()['mails'] == box.total(), st['message'])
        sc.app.flows.migrate_profile()
        check('옮기기는 한 번만', len(sc.call('/api/flows')['flows']) == 1)
    finally:
        sc.close()
        httpd.shutdown()
        httpd.server_close()


def test_branch(tmp):
    print('--- 조건 분기: 첨부 있는 메일만 받기')
    httpd, box = ev.start_demo_server(0)
    port = httpd.server_address[1]
    base = 'http://127.0.0.1:%d' % port
    sc = Screen(os.path.join(tmp, 'branch'))
    try:
        L, D, ids = json_requests(port, box)
        f = sc.call('/api/flow/new', {'name': '첨부만'})['flow']
        fid = f['id']
        f['http'] = {'delay': 0}
        f['nodes'] = [{'id': 'n1', 'type': 'request', 'name': '목록', 'x': 40, 'y': 100, 'raw': '', 'base': base, 'slots': {}}]
        r = sc.call('/api/flow/read', {'flow': f, 'node': 'n1', 'raw': L, 'base': base})
        fcode = by_name(r['slots'])['folder']['code']
        f['nodes'][0].update(raw=r['raw'], slots=cfgs(r['slots']))
        f['nodes'][0]['slots'][fcode] = {'src': 'list', 'values': '받은편지함=INBOX, 보낸편지함=Sent'}
        f['nodes'] += [{'id': 'n2', 'type': 'split', 'name': '항목 추출', 'x': 300, 'y': 100, 'mode': 'json', 'path': 'data.list'},
                       {'id': 'n6', 'type': 'if', 'name': '첨부 있음?', 'x': 560, 'y': 100, 'left': '{{n2:hasAttach}}', 'op': 'eq', 'right': 'true'},
                       {'id': 'n3', 'type': 'dedupe', 'name': '중복 제거', 'x': 820, 'y': 100, 'key': '{{n1:slot:%s}}/{{n2:mailId}}' % fcode},
                       {'id': 'n7', 'type': 'dedupe', 'name': '첨부 없는 것', 'x': 820, 'y': 300, 'key': 'x/{{n2:mailId}}'}]
        f['edges'] = [['n1', 'n2'], ['n2', 'n6'], ['n6', 'n3', 'true'], ['n6', 'n7', 'false']]
        f = sc.call('/api/flow/save', {'flow': f})['flow']
        check('조건 분기의 선은 참/거짓 출력을 기억', ['n6', 'n3', 'true'] in f['edges'] and ['n6', 'n7', 'false'] in f['edges'], f['edges'])
        t = sc.call('/api/flow/test', {'flow': f})
        sm = t['samples']
        first = box.folders['INBOX'][:20]
        want = sum(1 for m in first if m['attach'])
        check('테스트: 참/거짓 갈래 수', sm['n6']['branch']['true'] == want and sm['n6']['branch']['false'] == 20 - want,
              (sm['n6'].get('branch'), want))
        check('테스트: 참 쪽 노드에는 참인 항목만', sm['n3']['in'] == want and sm['n7']['in'] == 20 - want, (sm['n3']['in'], sm['n7']['in']))
        sm6 = sm['n6']['rows'][0]
        check('조건 분기 결과를 값으로 씀({{n6:result}})', sm6['result'] in ('true', 'false') and sm6['left'] in ('true', 'false'), sm6)
        # 참 쪽에만 내려받기·저장을 잇고 실제로 돌리기
        f['edges'] = [['n1', 'n2'], ['n2', 'n6'], ['n6', 'n3', 'true']]
        f['nodes'] = [n for n in f['nodes'] if n['id'] != 'n7']
        f['nodes'].append({'id': 'n4', 'type': 'request', 'name': '메일 다운로드', 'x': 1080, 'y': 100, 'raw': '', 'base': base, 'slots': {}})
        f['edges'].append(['n3', 'n4'])
        r4 = sc.call('/api/flow/read', {'flow': f, 'node': 'n4', 'raw': D, 'base': base})
        f['nodes'][-1].update(raw=r4['raw'], slots=cfgs(r4['slots']))
        f['nodes'].append({'id': 'n5', 'type': 'save', 'name': '저장', 'x': 1340, 'y': 100, 'folder': '{{n1:label:%s}}' % fcode})
        f['edges'].append(['n4', 'n5'])
        f = sc.call('/api/flow/save', {'flow': f})['flow']
        j, st = sc.run(fid)
        total_att = sum(1 for v in box.folders.values() for m in v if m['attach'])
        check('실행: 첨부 있는 메일만 저장', st['stats']['saved'] == total_att and st['stats']['failed'] == 0
              and sc.app.store.stats()['mails'] == total_att, (st['message'], total_att))
        hit = sc.call('/api/search?has=1')
        check('검색: 받은 메일은 모두 첨부 있음', hit['total'] == total_att, hit['total'])
        bad = json.loads(json.dumps(f))
        bad['nodes'][2]['op'] = 'gt'
        bad['nodes'][2]['right'] = '10'
        t = sc.call('/api/flow/test', {'flow': bad, 'upto': 'n6'})
        check('숫자가 아닌 값을 크기로 비교하면 실패로 알려 줌', t['samples']['n6']['error'].startswith('조건을 판단하지 못했습니다'),
              t['samples']['n6'].get('error'))
    finally:
        sc.close()
        httpd.shutdown()
        httpd.server_close()


def test_units():
    print('--- 예약 실행 단위·JSON 읽기')
    s = ev.normalize_schedule({'on': 1, 'every': 3, 'unit': 'hour'})
    check('시간 단위', s == {'on': True, 'every': 3, 'unit': 'hour', 'at': '09:00'}, s)
    check('작업 스케줄러 범위로 줄임', ev.normalize_schedule({'every': 30, 'unit': 'hour'})['every'] == 23)
    check('예전 꼴(분만)은 분 단위로', ev.normalize_schedule({'on': True, 'every': 5})['unit'] == 'min')
    now = time.time()
    check('시간 단위 다음 실행', abs(ev.schedule_next(s, now) - (now + 3 * 3600)) < 1)
    d = ev.normalize_schedule({'on': 1, 'every': 1, 'unit': 'day', 'at': '9:30'})
    nx = ev.schedule_next(d, now)
    lt = time.localtime(nx)
    check('일 단위: 다음 09:30', d['at'] == '09:30' and (lt.tm_hour, lt.tm_min) == (9, 30) and now < nx <= now + 86400 + 3600,
          time.strftime('%Y-%m-%d %H:%M', lt))
    d2 = dict(d, every=2)
    check('이틀마다', ev.schedule_next(d2, now) >= now + 86400)
    check('잘못된 시각은 09:00', ev.normalize_schedule({'unit': 'day', 'at': '25:99'})['at'] == '09:00')

    class A(object):
        data_dir = 'D:\\mail'
    cmd = ev.schtasks_command(A(), {'id': 'f0123456789', 'name': 'x', 'schedule': s})
    check('작업 스케줄러: 시간마다', '/SC HOURLY /MO 3 ' in cmd, cmd[:80])
    cmd = ev.schtasks_command(A(), {'id': 'f0123456789', 'name': 'x', 'schedule': d})
    check('작업 스케줄러: 매일 그 시각', '/SC DAILY /MO 1 /ST 09:30 ' in cmd, cmd[:80])
    check('예약 설명', ev.schedule_text(d) == '매일 09:30' and ev.schedule_text(s) == '3시간마다')

    def fr(body, ctype):
        return ev.FResp('GET', ev.Resp(200, [('Content-Type', ctype)], body, 'http://x/', []), {}, {}, 1)
    check('JSON: 앞머리 )]}\' 를 벗김', fr(b")]}',\n{\"a\": 1}", 'text/plain').json() == {'a': 1})
    check('JSON: callback(...) 감싸기를 벗김', fr(b'cb({"a": [1, 2]});', 'application/javascript').json() == {'a': [1, 2]})
    check('JSON: 헤더는 따로, 본문만', fr(b'{"x": {"y": "z"}}', 'application/json').get('json', 'x.y') == 'z')
    check('HTML은 JSON으로 읽지 않음', fr(b'<html>{"a":1}</html>', 'text/html').json() is None)


def test_refs():
    print('--- 참조 문법·프로젝트 검사')
    check('{{n2:mailKey}}', ev.parse_ref('n2:mailKey') == ('n2', '', 'mailKey'))
    check('{{n1:header:X-Token}}', ev.parse_ref('n1:header:X-Token') == ('n1', 'header', 'X-Token'))
    check('{{n1:status}}', ev.parse_ref('n1:status') == ('n1', 'status', ''))
    check('{{n1:json:data.a:b}}', ev.parse_ref('n1:json:data.a:b') == ('n1', 'json', 'data.a:b'))
    f = ev.normalize_flow({'name': ' 이름 ', 'nodes': [{'id': 'n1', 'type': 'request'}, {'id': 'n7', 'type': 'save'}],
                           'edges': [['n1', 'n7'], ['n7', 'n7'], ['n1', 'nX']]})
    check('흐름 정리: 이름·다음 노드 번호·잘못된 선', f['name'] == '이름' and f['next_id'] == 7 and f['edges'] == [['n1', 'n7']]
          and f['http']['delay'] == 0.3 and f['schedule'] == {'on': False, 'every': 60, 'unit': 'min', 'at': '09:00'}, f)
    for bad, why in (({'nodes': [{'id': 'n1', 'type': 'nope'}]}, '종류'), ({'nodes': [{'id': 'x1', 'type': 'save'}]}, 'id'),
                     ({'nodes': [{'id': 'n1', 'type': 'save'}, {'id': 'n1', 'type': 'save'}]}, '겹')):
        try:
            ev.normalize_flow(bad)
            check('잘못된 흐름은 막음: ' + why, False)
        except ev.EVError as e:
            check('잘못된 흐름은 막음: ' + why, why in str(e), e)


# ---------------------------------------------------------------- 장애 흉내 서버(검토 지적 회귀 시험)

class FaultBox(object):
    """페이지마다 10건, 받은편지함 30건·보낸편지함 10건. CFG로 장애를 흉내 낸다."""

    def __init__(self):
        self.mails = {'INBOX': list(range(1, 31)), 'Sent': list(range(101, 111))}
        self.cfg = {}
        self.hits = []

    def reset(self, **cfg):
        self.cfg = cfg
        self.hits = []


def start_fault_server(box):
    import http.server

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, status, body, ctype='application/json'):
            if not isinstance(body, bytes):
                body = body.encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urllib.parse.urlsplit(self.path)
            q = dict(urllib.parse.parse_qsl(u.query))
            box.hits.append(self.path)
            cfg = box.cfg
            if 'SID=abc' not in (self.headers.get('Cookie') or ''):
                return self.send(200, '<form><input type="password" name="pw"></form>', 'text/html')
            n_dl = sum(1 for p in box.hits if p.startswith('/dl'))
            if cfg.get('all403') or (cfg.get('expire_after') is not None and n_dl > cfg['expire_after']):
                return self.send(403, 'forbidden', 'text/plain')     # 세션이 정말 끊긴 서버: 목록도 막힘
            if u.path == '/token':
                return self.send(200, '{"token": "T123"}')
            if u.path == '/echo':
                return self.send(200, json.dumps({'path': self.path, 'auth': self.headers.get('Authorization') or '',
                                                  'xsid': self.headers.get('X-Session-Id') or ''}))
            if u.path == '/list':
                folder, page = q.get('folder', 'INBOX'), int(q.get('page', '1'))
                if (folder, page) in cfg.get('fail', {}):
                    return self.send(cfg['fail'][(folder, page)], '{"code":"error"}')
                if cfg.get('expired'):
                    return self.send(200, '{"code":"expired","items":[]}')
                if (folder, page) in cfg.get('garbage', ()):
                    return self.send(200, '{"code":"maintenance"}')     # 200인데 목록이 아님(점검 화면 등)
                ids = box.mails[folder]
                if cfg.get('desc'):
                    ids = sorted(ids, reverse=True)     # 최신 메일(큰 번호)부터
                last = max(1, (len(ids) + 9) // 10)
                if page > last and cfg.get('past_end'):
                    return self.send(cfg['past_end'], '{"code":"no page"}')
                if page > last and cfg.get('repeat_last'):
                    page = last
                rows = [{'id': i, 'subject': ('m%d %s' % (i, folder)) if cfg.get('fsubj') else 'm%d' % i}
                        for i in ids[(page - 1) * 10: page * 10]]
                if cfg.get('scramble'):
                    rows.sort(key=lambda r: (r['id'] * 7) % 10)     # 날짜가 없고 번호도 뒤섞인 목록: 순서를 알 수 없음
                if cfg.get('dates'):
                    for r in rows:
                        r['sentDate'] = time.strftime('%Y-%m-%d %H:%M', time.localtime(1764500000 + (r['id'] % 100000) * 3600))
                doc = {'code': 'ok', 'ts': time.time(), 'items': rows}
                if cfg.get('total'):
                    doc.update(totalCount=len(ids) + cfg.get('total_extra', 0), unreadCount=3, totalPages=last)
                return self.send(200, json.dumps(doc))
            if u.path == '/clist':
                # 커서 페이지 넘기기: cursor=cN이면 N번째부터 10건, 다음 커서는 응답 paging.next(마지막이면 빈 값)
                ids = box.mails[q.get('folder', 'INBOX')]
                cur = q.get('cursor', '')
                k = int(cur[1:]) if cur[:1] == 'c' and cur[1:].isdigit() else 0
                nxt = 'c%d' % (k + 10) if k + 10 < len(ids) else ''
                return self.send(200, json.dumps({'items': [{'id': i, 'subject': 'm%d' % i} for i in ids[k:k + 10]],
                                                  'paging': {'next': nxt}}))
            if u.path == '/file':
                # 첨부 파일처럼: 한글 이름(filename*), 글자가 아닌 내용
                i = int(q.get('id', '0'))
                body = b'%PDF-1.4\n\x00\x01\x02 file ' + str(i).encode('ascii')
                self.send_response(200)
                self.send_header('Content-Type', 'application/octet-stream')
                self.send_header('Content-Disposition', "attachment; filename*=UTF-8''%s" % urllib.parse.quote('보고서_%d.pdf' % i))
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if u.path == '/dl':
                i = int(q.get('id', '0'))
                if cfg.get('down'):
                    return self.send(503, 'busy', 'text/plain')
                if i in cfg.get('forbid', ()):
                    return self.send(403, 'forbidden', 'text/plain')
                tag = cfg.get('tag', '')        # 시험마다 내용이 달라야 보관함이 '같은 메일'로 합치지 않는다
                eml = ('From: a@b.example\r\nTo: c@d.example\r\nSubject: m%d %s\r\nDate: Mon, 1 Dec 2026 09:00:00 +0900\r\n'
                       'Message-ID: <m%d%s@x>\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nbody %d %s\r\n'
                       % (i, tag, i, tag, i, tag))
                return self.send(200, eml, 'message/rfc822')
            return self.send(404, 'no')

    httpd = ev._Server(('127.0.0.1', 0), H)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def fault_flow(sc, base, name, branch=None):
    host = base.split('//', 1)[1]
    f = sc.call('/api/flow/new', {'name': name})['flow']
    f['http'] = {'delay': 0, 'retries': 0}
    L = 'GET /list?folder=INBOX&page=1 HTTP/1.1\r\nHost: %s\r\nCookie: SID=abc\r\n\r\n' % host
    D = 'GET /dl?id=5 HTTP/1.1\r\nHost: %s\r\nCookie: SID=abc\r\n\r\n' % host
    f['nodes'] = [{'id': 'n1', 'type': 'request', 'name': '목록', 'x': 40, 'y': 100, 'raw': '', 'base': base, 'slots': {}}]
    r = sc.call('/api/flow/read', {'flow': f, 'node': 'n1', 'raw': L, 'base': base})
    nm = by_name(r['slots'])
    fcode, pcode = nm['folder']['code'], nm['page']['code']
    f['nodes'][0].update(raw=r['raw'], slots={fcode: {'src': 'list', 'values': '받은=INBOX, 보낸=Sent'},
                                              pcode: {'src': 'page', 'start': 1, 'step': 1}},
                         paging={'max': 2000, 'known_pages': 2})
    f['nodes'].append({'id': 'n4', 'type': 'request', 'name': '다운로드', 'x': 800, 'y': 100, 'raw': '', 'base': base, 'slots': {}})
    r4 = sc.call('/api/flow/read', {'flow': f, 'node': 'n4', 'raw': D, 'base': base})
    icode = by_name(r4['slots'])['id']['code']
    f['nodes'][-1].update(raw=r4['raw'], slots={icode: {'src': 'expr', 'expr': '{{n2:id}}'}})
    f['nodes'] += [{'id': 'n2', 'type': 'split', 'name': '분할', 'x': 300, 'y': 100, 'mode': 'json', 'path': 'items'},
                   {'id': 'n3', 'type': 'dedupe', 'name': '신규', 'x': 560, 'y': 100, 'key': '{{n1:slot:%s}}/{{n2:id}}' % fcode},
                   {'id': 'n5', 'type': 'save', 'name': '저장', 'x': 1060, 'y': 100, 'as': 'eml', 'folder': '{{n1:label:%s}}' % fcode}]
    if branch:
        f['nodes'].append({'id': 'n6', 'type': 'if', 'name': '분기', 'x': 680, 'y': 100,
                           'left': '{{n2:id}}', 'op': branch[0], 'right': branch[1]})
        f['edges'] = [['n1', 'n2'], ['n2', 'n3'], ['n3', 'n6'], ['n6', 'n4', 'true'], ['n4', 'n5']]
    else:
        f['edges'] = [['n1', 'n2'], ['n2', 'n3'], ['n3', 'n4'], ['n4', 'n5']]
    return sc.call('/api/flow/save', {'flow': f})['flow']


def remote_rows(sc, fid):
    with sc.app.store.lock:
        rows = sc.app.store.db.execute('SELECT rkey,status,tries FROM remote WHERE rkey LIKE ?', (fid + '|%',)).fetchall()
    return dict((r[0], (r[1], r[2])) for r in rows)


def test_robust(tmp):
    print('--- 검토 지적 회귀: 세션 덮어쓰기·페이지 실패·일시 오류·403·반복 페이지·분기 제외·실행 잠금')
    # 1) 가린 원문을 다시 읽어도 세션 값이 그대로
    app = ev.App(os.path.join(tmp, 'auth'))
    try:
        fl = {'id': 'fa', 'name': 'a', 'nodes': [{'id': 'n1', 'type': 'request'}], 'edges': []}
        raw1 = 'GET /api/list HTTP/1.1\r\nHost: m.example\r\nAuthorization: Bearer REAL123\r\n\r\n'
        r1 = ev.flow_read_request(app, fl, 'n1', raw1, 'https://m.example')
        ev.flow_read_request(app, fl, 'n1', r1['raw'], 'https://m.example')
        s = app.flows.session('fa', 'm.example')
        check('편집 창을 다시 열어도(가린 원문 재분석) Authorization 세션 값 유지',
              s.headers.get('authorization') == 'Bearer REAL123' and '(세션)' in r1['raw'], s.headers.get('authorization'))
        raw2 = 'GET /api/list HTTP/1.1\r\nHost: t.example\r\nX-Auth-Token: TOK9\r\n\r\n'
        r2 = ev.flow_read_request(app, fl, 'n1', raw2, 'https://t.example')
        s2 = app.flows.session('fa', 't.example')
        check('쿠키 없이 토큰 헤더만 쓰는 요청도 세션으로 옮기고 파일에는 가림',
              s2.headers.get('x-auth-token') == 'TOK9' and 'TOK9' not in r2['raw'], (s2.headers, r2['raw'][:120]))
    finally:
        app.store.close()
    # 2) 로그인 주소 판정
    lu = ev.loginish_url
    yes = ['https://h/login.do;jsessionid=AB', 'https://h/member/loginForm.jsp', 'https://h/sso/auth', 'https://h/session_expired']
    no = ['https://h/author/12', 'https://h/mail/list.do;jsessionid=AB', 'https://h/lessons?session=1', 'https://h/board/view?login=1',
          'https://h/professor/x', 'https://h/association']
    check('로그인 주소 판정: 경로 조각 단위', all(lu(u) for u in yes) and not any(lu(u) for u in no),
          [u for u in yes if not lu(u)] + [u for u in no if lu(u)])
    check('다른 서버로 넘길 때는 sso.회사 같은 호스트도 로그인으로', lu('https://sso.corp.example/x', True) and not lu('https://cdn.corp.example/x', True))
    check('로그인 판정 문구: 없으면 기본값, 빈 목록이면 끔',
          ev.login_markers_of({}) == ev.LOGIN_MARKERS and ev.login_markers_of({'login_markers': []}) == [])

    box = FaultBox()
    httpd = start_fault_server(box)
    base = 'http://127.0.0.1:%d' % httpd.server_address[1]
    sc = Screen(os.path.join(tmp, 'robust'))
    try:
        # 3) 중간 페이지 하나가 실패해도 나머지 페이지·편지함은 받고, 다음 실행은 전체 확인 후 수집으로 빠진 것을 채움
        f = fault_flow(sc, base, '페이지 실패')
        box.reset(fail={('INBOX', 2): 500})
        j, st = sc.run(f['id'])
        check('페이지 하나 실패: 나머지 페이지와 다른 편지함은 받음', st['stats']['saved'] == 30 and st['state'] == 'partial'
              and st.get('need_full'), (st['state'], st['stats']['saved'], st['message']))
        box.reset()
        j, st = sc.run(f['id'])
        check('다음 신규만 수집은 전체 확인 후 수집으로 돌아 빠진 10건을 채우고 표시를 지움',
              st['stats']['saved'] == 10 and st['state'] == 'done' and not st.get('need_full')
              and any('전체 확인 후 수집으로' in l[3] for l in j['lines']), (st['stats'], st['message']))
        # 4) 끝 페이지를 되풀이하는 서버: 몇 페이지에서 멈춤
        box.reset(repeat_last=True)
        j, st = sc.run(f['id'], 'full')
        n_list = sum(1 for p in box.hits if p.startswith('/list'))
        check('끝 페이지를 되풀이해도(본문은 매번 다름) 곧 멈춤', n_list <= 8 and st['state'] == 'done', (n_list, st['message']))
        # 5) 한 통만 403이면 그 항목만 실패(세션 만료 아님), 횟수는 셈
        g = fault_flow(sc, base, '403 하나')
        box.reset(forbid={7}, tag='g')
        j, st = sc.run(g['id'])
        rows = remote_rows(sc, g['id'])
        bad = [v for k, v in rows.items() if k.endswith('/7')]
        check('403 한 통: 그 항목만 실패로 남고 나머지 39통 저장', st['stats']['saved'] == 39 and st['state'] == 'partial'
              and bad == [('error', 1)], (st['state'], st['stats']['saved'], bad))
        # 6) 403이 연달아 나도 목록 요청이 살아 있으면(보안 정책으로 막힌 메일들) 세션 만료가 아님
        h = fault_flow(sc, base, '403 연속')
        box.reset(forbid={1, 2, 3, 4}, tag='h')
        j, st = sc.run(h['id'])
        rows = remote_rows(sc, h['id'])
        bad = sorted(v for k, v in rows.items() if v[0] == 'error')
        check('403 네 통 연속이어도 목록이 정상이면 그 항목만 실패(세션 만료 아님)',
              st['state'] == 'partial' and st['stats']['saved'] == 36 and bad == [('error', 1)] * 4, (st['state'], st['message'], bad))
        # 7) 서버 장애(503): 실패 횟수에 세지 않고, 연달아 5번이면 실행을 멈춤
        k = fault_flow(sc, base, '장애')
        box.reset(down=True, tag='k')
        j, st = sc.run(k['id'])
        rows = remote_rows(sc, k['id'])
        check('서버 장애: 연달아 5번이면 멈추고, 실패 횟수는 0으로 남겨 영구 제외하지 않음',
              st['state'] == 'error' and '연달아' in st['message'] and rows and all(v == ('error', 0) for v in rows.values()),
              (st['state'], st['message'][:80], list(rows.values())[:3]))
        box.reset(tag='k')
        j, st = sc.run(k['id'])
        check('장애가 풀린 뒤 다시 실행하면 전부 받음', st['stats']['saved'] == 40 and st['state'] == 'done', st['message'])
        # 8) 조건 분기로 빠진 항목은 '수집됨'이 아니라 '분기 제외', 전체 확인 후 수집에서 다시 판단
        b = fault_flow(sc, base, '분기 제외', branch=('lt', '20'))
        box.reset(tag='b')
        j, st = sc.run(b['id'])
        rows = remote_rows(sc, b['id'])
        n_f = sum(1 for v in rows.values() if v[0] == 'filtered')
        check('분기로 빠진 항목은 분기 제외로 기록', st['stats']['saved'] == 19 and st['stats']['filtered'] == 21 and n_f == 21,
              (st['stats']['saved'], st['stats']['filtered'], n_f))
        j, st = sc.run(b['id'])
        check('신규만 수집: 분기 제외 항목은 다시 보지 않음', st['stats']['new'] == 0 and st['stats']['saved'] == 0, st['message'])
        b['nodes'] = [dict(n, right='1000') if n['id'] == 'n6' else n for n in b['nodes']]
        b = sc.call('/api/flow/save', {'flow': b})['flow']
        box.reset(tag='b')
        j, st = sc.run(b['id'], 'full')
        check('조건을 바꾸고 전체 확인 후 수집하면 빠졌던 21통을 받음', st['stats']['saved'] == 21, st['message'])
        # 9) 200 + 빈 목록(세션 만료를 빈 목록으로 답하는 서버): 경고, 판정 문구를 넣으면 세션 만료
        e = fault_flow(sc, base, '빈 목록')
        box.reset(expired=True)
        j, st = sc.run(e['id'])
        check('모든 목록이 비면 경고(확인 필요)', st['state'] == 'partial' and '비어' in st['message'], (st['state'], st['message']))
        e['login_markers'] = ['"code"\\s*:\\s*"expired"']
        e = sc.call('/api/flow/save', {'flow': e})['flow']
        j, st = sc.run(e['id'])
        check('JSON 판정 문구를 넣으면 세션 만료로 알아봄', st['state'] == 'expired', (st['state'], st['message']))
        # 10) 다른 프로세스가 실행 중이면 건너뜀
        lock = ev.RunLock(sc.app.store.dir)
        lock.acquire('시험')
        try:
            try:
                sc.app.flows.run_job(f['id'])
                busy = False
            except ev.RunBusy:
                busy = True
        finally:
            lock.release()
        st = sc.call('/api/flow?id=' + f['id'])['state']
        check('다른 곳에서 실행 중이면 이번 실행은 건너뜀', busy and st['state'] == 'busy', st.get('message'))
    finally:
        sc.close()
        httpd.shutdown()
        httpd.server_close()


def test_robust2(tmp):
    print('--- 재검토 지적 회귀: 못 본 목록 표시·403 만료·건너뛰기·저장 오류·헤더 참조·EUC-KR')
    box = FaultBox()
    httpd = start_fault_server(box)
    port = httpd.server_address[1]
    base = 'http://127.0.0.1:%d' % port
    host = '127.0.0.1:%d' % port
    sc = Screen(os.path.join(tmp, 'robust2'))
    try:
        # 1) 세션이 정말 끊김(목록도 403): 만료로 멈추고, 그 직전 403 항목들은 실패 횟수에 세지 않음
        a = fault_flow(sc, base, '만료 중간')
        box.reset(expire_after=5, tag='a')
        j, st = sc.run(a['id'])
        rows = remote_rows(sc, a['id'])
        errs = [v for v in rows.values() if v[0] == 'error']
        check('세션 만료(목록도 403): 만료로 멈추고 직전 403 항목은 횟수 0', st['state'] == 'expired' and errs
              and all(v == ('error', 0) for v in errs), (st['state'], st['message'][:80], errs))
        # 2) 예약·명령줄은 새 세션이 들어올 때까지 건너뜀(요청을 보내지 않음)
        box.reset(tag='a')
        try:
            sc.app.flows.run_job(a['id'], 'quick', 0, '예약 실행', True)
            skipped = False
        except ev.SessionExpired as e:
            skipped = '건너뜁니다' in str(e)
        check('세션 만료 뒤 예약 실행은 요청 없이 건너뜀', skipped and not box.hits, (skipped, box.hits[:3]))
        time.sleep(1.1)
        sc.app.flows.paste_session(a['id'], 'Host: %s\nCookie: SID=abc' % host)
        sc.app.flows.run_job(a['id'], 'quick', 0, '예약 실행', True)
        st = sc.call('/api/flow?id=' + a['id'])['state']
        check('새 세션을 붙여 넣으면 예약 실행이 다시 돌아 나머지를 받음', st['state'] == 'done' and not st.get('need_full')
              and sc.app.store.stats()['mails'] >= 40, (st['state'], st['message']))
        # 3) '최대 N'으로 멈추면 다음 실행이 전체 확인 후 수집으로 남은 것(앞 2페이지 뒤쪽 포함)을 받음
        c = fault_flow(sc, base, '최대 N')
        box.reset(tag='c')
        j, st = sc.run(c['id'], 'quick', 25)
        check('최대 25에 닿아 멈추면 다음 실행은 전체 확인 후 수집 표시', st['stats']['saved'] == 25 and st.get('need_full')
              and '최대' in st['message'], (st['stats']['saved'], st.get('need_full'), st['message']))
        j, st = sc.run(c['id'])
        check('다음 신규만 수집이 3페이지의 남은 5통까지 받음(15통)', st['stats']['saved'] == 15 and not st.get('need_full'),
              (st['stats']['saved'], st['message']))
        # 4) 200인데 목록이 아닌 페이지(점검 화면): 빈 페이지로 끝내지 않고 '못 본 페이지'로
        d = fault_flow(sc, base, '점검 화면')
        box.reset(garbage={('INBOX', 2)}, tag='d')
        j, st = sc.run(d['id'])
        check('목록이 아닌 페이지: 다음 페이지는 계속 보고 전체 확인 후 수집 표시', st['stats']['saved'] == 30 and st['state'] == 'partial'
              and st.get('need_full'), (st['stats']['saved'], st['state'], st['message']))
        box.reset(tag='d')
        j, st = sc.run(d['id'])
        check('점검이 끝난 뒤 빠진 10통을 채움', st['stats']['saved'] == 10 and not st.get('need_full'), st['message'])
        # 5) 끝 페이지 다음을 404로 답하는 서버. 마지막 페이지가 꽉 차 있으면(30통 = 10×3) 404가 목록 끝인지
        #    CSRF·파라미터 오류인지 알 수 없으므로 '확인 필요'로 두고, "마지막 페이지 다음은 4xx" 옵션을 켜면 목록 끝으로 본다
        e = fault_flow(sc, base, '끝 404')
        box.reset(past_end=404, tag='e')
        log, st = run_log(sc, e['id'], 'full')
        check('꽉 찬 페이지 다음 404는 확인 필요·다음 실행 전체 확인 후 수집(받을 것은 다 받음)', st['state'] == 'partial'
              and st['stats']['saved'] == 40 and st['stats']['failed'] == 0 and st.get('need_full')
              and '마지막 페이지 다음은 4xx 오류' in log, (st['state'], st['message'], log[-200:]))
        _save(sc, e, n1={'paging': {'max': 2000, 'known_pages': 2, 'end_4xx': True}})
        box.reset(past_end=404, tag='e')
        log, st = run_log(sc, e['id'], 'full')
        check('"마지막 페이지 다음은 4xx" 옵션을 켜면 목록 끝(실패·전체 확인 후 수집 표시 없음)', st['state'] == 'done'
              and st['stats']['failed'] == 0 and not st.get('need_full') and '목록 끝으로 봅니다' in log, (st['state'], st['message']))
        # 6) 저장 중 예외(디스크·백신 등)는 그 항목만 실패
        g = fault_flow(sc, base, '저장 오류')
        box.reset(tag='g2')
        orig, calls = sc.app.store.add_eml, []

        def flaky(*a, **kw):
            calls.append(1)
            if len(calls) == 3:
                raise OSError('디스크 흉내 오류')
            return orig(*a, **kw)
        sc.app.store.add_eml = flaky
        try:
            j, st = sc.run(g['id'])
        finally:
            sc.app.store.add_eml = orig
        check('저장 중 예외는 그 항목만 실패하고 나머지는 저장', st['stats']['saved'] == 39 and st['stats']['failed'] == 1
              and '보관함에 저장하지 못했습니다' in ' '.join(l[3] for l in j['lines']), (st['stats'], st['message']))
        # 7) 일시 오류는 3번 쌓이면 실패 1회
        sc.app.store.mark_error('zz|1', 'x', '1', {}, 'HTTP 500', count=False, soft=True)
        sc.app.store.mark_error('zz|1', 'x', '1', {}, 'HTTP 500', count=False, soft=True)
        r2 = remote_rows(sc, 'zz')
        sc.app.store.mark_error('zz|1', 'x', '1', {}, 'HTTP 500', count=False, soft=True)
        r3 = remote_rows(sc, 'zz')
        check('일시 오류는 3번마다 실패 1회(끝없이 재시도하지 않게)', r2['zz|1'] == ('error', 0) and r3['zz|1'] == ('error', 1),
              (r2, r3))
        # 8) 창을 닫아 '실행 중'으로 굳은 상태는 다음에 읽을 때 '끊김 + 전체 확인 후 수집'으로
        st0 = sc.app.flows.state(e['id'])
        st0['state'] = 'running'
        st0.pop('need_full', None)
        sc.app.flows.set_state(e['id'], st0)
        st = sc.app.flows.state(e['id'])
        check('중간에 끊긴 실행은 오류로 바꾸고 다음은 전체 확인 후 수집', st['state'] == 'error' and st.get('need_full')
              and '끊겼' in st['message'], (st['state'], st.get('message')))
        # 9) 헤더 참조·(세션) 헤더·EUC-KR 쿼리·http 기본 URL
        fl = sc.call('/api/flow/new', {'name': '헤더 참조'})['flow']
        fl['http'] = {'delay': 0, 'retries': 0}
        fl['nodes'] = [{'id': 'n1', 'type': 'request', 'name': '토큰', 'x': 40, 'y': 100, 'raw': '', 'base': base, 'slots': {}}]
        r = sc.call('/api/flow/read', {'flow': fl, 'node': 'n1', 'base': base,
                                       'raw': 'GET /token HTTP/1.1\r\nHost: %s\r\nCookie: SID=abc\r\n\r\n' % host})
        fl['nodes'][0]['raw'] = r['raw']
        q = urllib.parse.quote('받은편지함', encoding='cp949')
        D = ('GET /echo?box=%s HTTP/1.1\r\nHost: %s\r\nCookie: SID=abc\r\nAuthorization: Bearer {{n1:json:token}}\r\n'
             'X-Session-Id: (세션)\r\n\r\n' % (q, host))
        fl['nodes'].append({'id': 'n2', 'type': 'request', 'name': '에코', 'x': 300, 'y': 100, 'raw': '', 'base': '', 'slots': {}})
        fl['edges'] = [['n1', 'n2']]
        r = sc.call('/api/flow/read', {'flow': fl, 'node': 'n2', 'raw': D, 'base': ''})
        bx = by_name(r['slots']).get('box') or {}
        check('같은 서버를 http로 쓰는 노드가 있으면 기본 URL도 http', r['base'] == base, r['base'])
        check('헤더에 적은 참조·(세션)은 가리지 않고 그대로 둠', 'Bearer {{n1:json:token}}' in r['raw']
              and 'X-Session-Id: (세션)' in r['raw'], r['raw'][:200])
        check('EUC-KR로 인코딩된 쿼리 값을 한글로 읽음', bx.get('value') == '받은편지함', bx.get('value'))
        fl['nodes'][1].update(raw=r['raw'], base=r['base'], slots={bx['code']: {'src': 'list', 'values': '보낸편지함'}})
        sc.app.flows.paste_session(fl['id'], 'Host: %s\nCookie: SID=abc\nX-Session-Id: S9' % host)
        t = sc.call('/api/flow/test', {'flow': fl})
        echo = json.loads((t['samples'].get('n2') or {}).get('text') or '{}')
        check('헤더의 {{n1:json:token}}을 앞 응답 값으로 채움', echo.get('auth') == 'Bearer T123', (echo, t.get('error')))
        check('값이 (세션)인 헤더는 세션 값으로 채움', echo.get('xsid') == 'S9', echo)
        check('바꿔 넣은 한글 값도 EUC-KR로 인코딩해 보냄', urllib.parse.quote('보낸편지함', encoding='cp949') in echo.get('path', ''),
              echo.get('path'))
        # 10) 쿼리·본문 토큰만 있는 세션도 붙여 넣기 허용, 큰 JSON은 줄여서 트리로 보이게
        s = ev.Session()
        try:
            s.load_text('GET /api/list?token=abc123 HTTP/1.1\r\nHost: h.example\r\n\r\n')
            ok = s.params.get('token') == 'abc123'
        except ev.EVError:
            ok = False
        check('쿠키·인증 헤더 없이 쿼리 토큰만 있는 세션도 받음', ok)
        big = {'items': [{'id': i, 'subject': '제목' * 30} for i in range(3000)]}
        jt, keep = ev.prune_json_text(big)
        check('6만 자 넘는 JSON도 올바른 JSON으로 줄여 트리로 보여 줌', jt and len(jt) <= 60000 and keep >= 1
              and json.loads(jt)['items'][0]['id'] == 0, (len(jt), keep))
    finally:
        sc.close()
        httpd.shutdown()
        httpd.server_close()


def _node(f, nid):
    return next(n for n in f['nodes'] if n['id'] == nid)


def _copy(f, **changes):
    g = json.loads(json.dumps(f))
    for nid, kv in changes.items():
        _node(g, nid).update(kv)
    return g


def _save(sc, f, **changes):
    """지금 저장된 프로젝트에 바꿀 것을 얹어 저장한다(옛 사본으로 저장하면 충돌로 저장되지 않는다)."""
    g = _copy(sc.call('/api/flow?id=' + f['id'])['flow'], **changes)
    r = sc.call('/api/flow/save', {'flow': g})
    if r.get('conflict'):
        raise RuntimeError('저장 충돌: %s' % r.get('message'))
    return r['flow']


def test_stage1(tmp):
    print('--- 1단계: 키 연결·시험 경고·같은 내용 검사·대조표·미수집 되돌리기·참조 검사')
    box = FaultBox()
    httpd = start_fault_server(box)
    port = httpd.server_address[1]
    base = 'http://127.0.0.1:%d' % port
    host = '127.0.0.1:%d' % port
    sc = Screen(os.path.join(tmp, 'stage1'))
    try:
        # 1) 다운로드 원문의 값이 목록 응답 어디에서 왔는지 → 항목 추출의 항목 값으로 연결
        box.mails = {'INBOX': [700000 + i for i in range(1, 31)], 'Sent': [800000 + i for i in range(1, 11)]}
        box.reset()
        f = sc.call('/api/flow/new', {'name': '키 연결'})['flow']
        f['http'] = {'delay': 0, 'retries': 0}
        L = 'GET /list?folder=INBOX&page=1&box=1 HTTP/1.1\r\nHost: %s\r\nCookie: SID=abc\r\n\r\n' % host
        f['nodes'] = [{'id': 'n1', 'type': 'request', 'name': '목록', 'x': 40, 'y': 100, 'raw': '', 'base': base, 'slots': {}}]
        r = sc.call('/api/flow/read', {'flow': f, 'node': 'n1', 'raw': L, 'base': base})
        nm = by_name(r['slots'])
        fcode, pcode, bcode = nm['folder']['code'], nm['page']['code'], nm['box']['code']
        f['nodes'][0].update(raw=r['raw'], slots={fcode: {'src': 'list', 'values': 'INBOX'},
                                                  pcode: {'src': 'page', 'start': 1, 'step': 1},
                                                  bcode: {'src': 'list', 'values': '1'}},
                             paging={'max': 2000, 'known_pages': 2})
        f['nodes'] += [{'id': 'n2', 'type': 'split', 'name': '분할', 'x': 300, 'y': 100, 'mode': 'json', 'path': 'items'},
                       {'id': 'n4', 'type': 'request', 'name': '다운로드', 'x': 560, 'y': 100, 'raw': '', 'base': base, 'slots': {}}]
        f['edges'] = [['n1', 'n2'], ['n2', 'n4']]
        t = sc.call('/api/flow/test', {'flow': f, 'upto': 'n1'})     # 목록만 시험(분할은 아직 시험 안 함)
        D = 'GET /dl?id=700004&box=1&x=1&folder=Sent HTTP/1.1\r\nHost: %s\r\nCookie: SID=abc\r\n\r\n' % host
        r4 = sc.call('/api/flow/read', {'flow': f, 'node': 'n4', 'raw': D, 'base': base})
        nm4 = by_name(r4['slots'])
        check('목록의 한 자리(items.3.id)와 같은 값 → 항목 추출의 항목 값 {{n2:id}}로 연결',
              not t['error'] and nm4['id']['cfg'] == {'src': 'expr', 'expr': '{{n2:id}}'}, (t['error'], nm4['id']))
        check('짧은 숫자(box=1)는 목록 요청의 같은 이름 파라미터를 따라감',
              nm4['box']['cfg'].get('expr') == '{{n1:slot:%s}}' % bcode, nm4['box'])
        check('이름이 다른 짧은 숫자(x=1)는 우연히 같은 값으로 보고 그대로 둠', nm4['x']['cfg']['src'] == 'keep', nm4['x'])
        check('항목 추출 뒤의 편지함 값은 따로 돌리지 않고(목록 아님) 이유를 알림',
              nm4['folder']['cfg']['src'] == 'keep' and '항목 추출 뒤' in nm4['folder']['why'], nm4['folder'])
        g = _copy(f)
        g['nodes'] = [n for n in g['nodes'] if n['id'] != 'n2']
        g['edges'] = [['n1', 'n4']]
        r4 = sc.call('/api/flow/read', {'flow': g, 'node': 'n4', 'raw': D, 'base': base})
        c4 = by_name(r4['slots'])['id']
        check('사이에 항목 추출이 없으면 한 자리에 묶고 "고정됨"을 알림',
              c4['cfg'].get('expr') == '{{n1:json:items.3.id}}' and '항목 추출' in c4['why'], c4)

        # 2) 시험 경고: 항목이 달라도 같은 요청 / 항목마다 같은 키
        box.mails = FaultBox().mails
        a = fault_flow(sc, base, '고정 번호')
        _node(a, 'n4')['slots'] = {}            # README 순서대로 하다 메일 번호를 연결하지 못한 경우
        a = sc.call('/api/flow/save', {'flow': a})['flow']
        box.reset(tag='a')
        t = sc.call('/api/flow/test', {'flow': a})
        w = ' / '.join(t.get('warnings') or [])
        check('시험: 항목이 달라도 똑같은 요청이면 경고(요청은 더 보내지 않음)', '똑같은 요청' in w
              and len([h for h in box.hits if h.startswith('/dl')]) == 1, (w[:160], box.hits))
        b = fault_flow(sc, base, '정상 연결')
        box.reset(tag='b')
        t = sc.call('/api/flow/test', {'flow': b})
        w = ' / '.join(t.get('warnings') or [])
        check('메일 번호가 항목 값에 연결돼 있으면 그 경고 없음', not t['error'] and '똑같은 요청' not in w, (t['error'], w[:160]))
        c = _copy(b, n3={'key': _node(b, 'n3')['key'].split('/')[0]})     # 키에 편지함만: 항목마다 같은 키
        t = sc.call('/api/flow/test', {'flow': c})
        w = ' / '.join(t.get('warnings') or [])
        check('시험: 서로 다른 항목인데 키가 같으면 경고', '키가 같습니다' in w, w[:160])

        # 3) 같은 내용 검사: 메일 번호가 고정된 채 실행 → 세 번째에서 멈추고 "수집됨"을 남기지 않음
        box.reset(tag='a')
        j, st = sc.run(a['id'])
        rows = remote_rows(sc, a['id'])
        dl = [h for h in box.hits if h.startswith('/dl')]
        check('키가 연결 안 된 다운로드는 세 번째 항목에서 실행을 멈춤', st['state'] != 'done'
              and '연달아 똑같은 내용' in st['message'] and len(dl) == 3, (st['state'], st['message'][:100], dl))
        check('멈춘 실행은 어떤 항목도 "수집됨"으로 남기지 않음(앞 두 항목은 다시 받도록 실패)',
              sorted(v[0] for v in rows.values()) == ['error', 'error'], rows)
        # 같은 메일이 두 편지함에 있는 것(목록 제목 = 메일 제목)은 정상
        box.mails = {'INBOX': list(range(1, 31)), 'Sent': [30] + list(range(102, 111))}
        d = fault_flow(sc, base, '두 편지함에 같은 메일')
        box.reset(tag='')
        j, st = sc.run(d['id'])
        rows = remote_rows(sc, d['id'])
        p = d['id'] + '|'
        check('같은 메일이 두 편지함에 연달아 있어도(제목 같음) 둘 다 정상 수집', st['state'] == 'done'
              and rows.get(p + 'INBOX/30', ('',))[0] == 'done' and rows.get(p + 'Sent/30', ('',))[0] == 'done'
              and st['stats']['failed'] == 0, (st['state'], st['message'][:100]))

        # 4) 대조표: 전체 대조(다운로드 안 함) → 수집 → 재수집 대상으로 표시 → 다시 받기
        box.mails = FaultBox().mails
        e = fault_flow(sc, base, '대조')
        box.reset(tag='e')
        j, st = sc.run(e['id'], 'count')
        doc = sc.call('/api/flow/compare?id=' + e['id'])
        rows = ((doc.get('nodes') or {}).get('n3') or {}).get('rows') or []
        check('전체 대조: 웹메일 40통이 다운로드 없이 모두 "새 메일"로 대조표에', len(rows) == 40 and doc.get('mode') == 'count'
              and all(r[1] == 'new' for r in rows) and not [h for h in box.hits if h.startswith('/dl')],
              (len(rows), doc.get('mode'), rows[:2]))
        check('대조표 한 줄에 키와 목록의 제목', rows and rows[0][0] == 'INBOX/1' and rows[0][2] == 'm1', rows[:1])
        box.reset(tag='e')
        j, st = sc.run(e['id'])
        rows = sc.call('/api/flow/compare?id=' + e['id'])['nodes']['n3']['rows']
        check('수집 뒤 대조표는 40통 모두 "받음"', len(rows) == 40 and all(r[1] == 'saved' for r in rows),
              sorted(set(r[1] for r in rows)))
        r = sc.call('/api/flow/forget', {'id': e['id'], 'keys': ['INBOX/3', 'Sent/104']})
        rr = remote_rows(sc, e['id'])
        rows = sc.call('/api/flow/compare?id=' + e['id'])['nodes']['n3']['rows']
        st = sc.call('/api/flow?id=' + e['id'])['state']
        p = e['id'] + '|'
        check('재수집 대상으로 표시: 기록은 남기고 상태만 reset, 대조표 표시, 다음은 전체 확인 후 수집', r.get('reset') == 2
              and rr[p + 'INBOX/3'][0] == 'reset' and rr[p + 'Sent/104'][0] == 'reset'
              and sorted(x[0] for x in rows if x[1] == 'reset') == ['INBOX/3', 'Sent/104'] and st.get('need_full'),
              (r, rr.get(p + 'INBOX/3'), st.get('need_full')))
        box.reset(tag='e')
        j, st = sc.run(e['id'])
        rr = remote_rows(sc, e['id'])
        dl = sorted(h for h in box.hits if h.startswith('/dl'))
        check('다음 실행이 되돌린 2통만 다시 받아 "수집됨"으로(전체 확인 후 수집 이유도 그대로 알림)', dl == ['/dl?id=104', '/dl?id=3']
              and st['stats']['new'] == 2 and rr[p + 'INBOX/3'][0] == 'done' and rr[p + 'Sent/104'][0] == 'done'
              and '되돌린 항목이 있어 전체 확인 후 수집' in ' '.join(l[3] for l in j['lines']), (dl, st['stats']))
        code, err = sc.call('/api/flow/forget', {'id': e['id'], 'keys': []}, ok=False)
        check('되돌릴 항목을 고르지 않으면 거절', code != 200, (code, err))

        # 5) 참조 검사: 지운 노드·뒤쪽 노드를 가리키는 참조는 돌리기 전에 멈춤
        h = sc.call('/api/flow/save', {'flow': _copy(b, n5={'folder': '{{n9:label:x}}'})})['flow']
        box.reset(tag='h')
        j, st = sc.run(h['id'])
        check('지운 노드를 가리키는 참조가 있으면 요청을 하나도 보내지 않고 멈춤', '연결이 끊긴 참조' in st['message']
              and 'n9(지운 노드)' in st['message'] and not box.hits, (st['message'][:120], box.hits[:2]))
        t = sc.call('/api/flow/test', {'flow': _copy(b, n3={'key': '{{n4:status}}'})})
        check('뒤쪽 노드를 가리키는 참조도 시험 전에 알림', '앞쪽에 연결돼 있지 않음' in t['error'], t['error'][:120])
        t = sc.call('/api/flow/test', {'flow': _copy(b, n5={'source': 'n9'})})
        check('저장의 "대상 응답"이 지운 노드면 시험 전에 알림', 'n9(지운 노드 · 대상 응답)' in (t['error'] or ''), (t['error'] or '')[:120])
        check('참조 목록에 저장의 "대상 응답"도 들어감', ev.flow_node_refs({'type': 'save', 'source': 'n3', 'folder': '{{ n2:label:x }}'}) == ['n2', 'n3'],
              ev.flow_node_refs({'type': 'save', 'source': 'n3', 'folder': '{{ n2:label:x }}'}))
        t = sc.call('/api/flow/test', {'flow': _copy(b, n5={'folder': '{{n9:label:x}}'}), 'upto': 'n2'})
        check('시험 범위 밖 노드의 끊긴 참조는 그 앞까지 시험할 때 막지 않음', not t['error'], t['error'][:120])

        # 6) 항목 추출에서 배열을 고르지 않음 → 후보 배열과 함께 알림
        t = sc.call('/api/flow/test', {'flow': _copy(b, n2={'path': ''})})
        err = (t['samples'].get('n2') or {}).get('error') or ''
        check('나눌 배열을 고르지 않으면 후보 배열(items 10개)과 함께 알림', '나눌 배열을 고르지' in err and 'items 10개' in err, err)
    finally:
        sc.close()
        httpd.shutdown()
        httpd.server_close()


def _list_pages(box, folder):
    return sorted(int(urllib.parse.parse_qs(urllib.parse.urlsplit(h).query)['page'][0])
                  for h in box.hits if h.startswith('/list') and ('folder=%s&' % folder) in h)


def _write_env(path, lines):
    with io.open(path, 'w', encoding='utf-8') as fp:
        fp.write('\n'.join(lines) + '\n')


def test_stage2_units():
    print('--- 2단계 낱개: 날짜 읽기·목록 순서·전체 개수 후보·.env 서버 맞추기')
    today = ev.datetime.datetime(2026, 12, 8, 15, 0)
    cases = [('2026-11-20 02:47', (2026, 11, 20, 2, 47, 0)), ('2026.11.20', (2026, 11, 20, 0, 0, 0)),
             ('2026년 11월 20일 오후 2:47', (2026, 11, 20, 14, 47, 0)), ('20261120024700', (2026, 11, 20, 2, 47, 0)),
             ('2026-11-20T02:47:05+09:00', (2026, 11, 20, 2, 47, 5)), ('11/20/2026 2:47 PM', (2026, 11, 20, 14, 47, 0)),
             ('14:32', (2026, 12, 8, 14, 32, 0)), ('오전 9:05', (2026, 12, 8, 9, 5, 0)), ('11-19', (2026, 11, 19, 0, 0, 0)),
             ('12.25', (2025, 12, 25, 0, 0, 0))]
    bad = [(v, ev.parse_when(v, today)) for v, want in cases if ev.parse_when(v, today) != want]
    check('여러 꼴의 날짜·시각을 읽음(오늘은 시각만, 올해는 월-일만 적는 목록 포함)', not bad, bad)
    check('epoch 밀리초와 RFC 날짜', ev.parse_when('1763600000000') and ev.parse_when('Thu, 20 Nov 2026 02:47:00 +0900')
          and ev.parse_when('Thu, 20 Nov 2026 02:47:00 +0900')[:3] == (2026, 11, 20), ev.parse_when('1763600000000'))
    check('날짜가 아닌 것은 None', ev.parse_when('홍길동') is None and ev.parse_when('12345') is None and ev.parse_when('') is None)
    rows = [{'mailId': str(100 - i), 'regDate': '2026-11-%02d 10:00' % (28 - i), 'subject': 's'} for i in range(10)]
    o = ev.list_order(rows)
    check('날짜가 줄어들면 최신 메일부터(날짜 필드 기준)', o['order'] == 'newest' and o['field'] == 'regDate' and o['by'] == 'date', o)
    o = ev.list_order(list(reversed(rows)))
    check('날짜가 늘어나면 오래된 메일부터', o['order'] == 'oldest' and o['by'] == 'date', o)
    pinned = [dict(rows[5], subject='고정')] + rows       # 맨 위에 고정한 메일 하나
    check('맨 위 고정 메일 하나는 봐줌', ev.list_order(pinned)['order'] == 'newest', ev.list_order(pinned))
    o = ev.list_order([{'id': str(i), 'subject': 'x'} for i in (5, 6, 7, 8, 9)])
    check('날짜가 없으면 번호 필드로(늘어나면 오래된 순)', o['order'] == 'oldest' and o['by'] == 'number' and o['field'] == 'id', o)
    mixed = [{'sentDate': '2026-11-%02d' % d} for d in (3, 9, 1, 7, 2, 8, 4)]
    check('섞여 있으면 mixed', ev.list_order(mixed)['order'] == 'mixed', ev.list_order(mixed))
    check('항목이 둘 이하면 모름', ev.list_order(rows[:2])['order'] == '')
    tc = ev.total_candidates({'code': 'ok', 'data': {'totalCount': '1,234', 'unreadCount': 3, 'totalPages': 9, 'pageSize': 20,
                                                     'list': [{'count': 1}]}, 'cnt': 20})
    check('전체 개수 후보: totalCount(쉼표 숫자)를 먼저, 안 읽은 수·페이지 수·목록 안 값은 빼고 이름이 애매한 cnt는 약하게',
          tc and tc[0]['path'] == 'data.totalCount' and tc[0]['value'] == 1234 and tc[0]['strong']
          and [t['path'] for t in tc] == ['data.totalCount', 'cnt'] and not tc[1]['strong'], tc)
    m = ev.EnvLogin.matches
    check('.env 서버 맞추기: .company.com은 아래 서버까지, 포트 없이 적으면 포트 무관, 글자 일부만 같은 서버는 아님',
          m('.example.com', 'mail.example.com') and m('.example.com', 'example.com') and not m('.example.com', 'badexample.com')
          and m('mail.example.com', 'mail.example.com:8443') and not m('mail.example.com:8443', 'mail.example.com')
          and not m('127.0.0.1', 'localhost'))


def test_stage2(tmp):
    print('--- 2단계: 목록 순서·전체 개수 대조·저장 충돌·이전 버전·.env 쿠키')
    box = FaultBox()
    httpd = start_fault_server(box)
    port = httpd.server_address[1]
    base = 'http://127.0.0.1:%d' % port
    host = '127.0.0.1:%d' % port
    ddir = os.path.join(tmp, 'stage2')
    sc = Screen(ddir)
    try:
        # 1) 최신 메일부터 나오는 목록: 신규만 수집은 앞쪽에서 멈춤
        box.mails = {'INBOX': list(range(1, 61)), 'Sent': list(range(101, 111))}
        o1 = fault_flow(sc, base, '최신순')
        box.reset(desc=True, dates=True, tag='o1')
        j, st = sc.run(o1['id'], 'full')
        box.mails['INBOX'].append(61)
        box.reset(desc=True, dates=True, tag='o1')
        j, st = sc.run(o1['id'])
        log = ' '.join(l[3] for l in j['lines'])
        check('최신순 목록: 신규만 수집이 새 메일 1통을 받고 3페이지에서 멈춤', st['stats']['new'] == 1
              and _list_pages(box, 'INBOX') == [1, 2, 3] and '끝까지 봅니다' not in log, (_list_pages(box, 'INBOX'), st['message'][:120]))

        # 2) 오래된 메일부터 나오는 목록: 날짜로 알아보고 신규만 수집도 끝까지 봄
        box.mails = {'INBOX': list(range(1, 61)), 'Sent': list(range(101, 111))}
        o2 = fault_flow(sc, base, '오래된순')
        box.reset(dates=True, tag='o2')
        j, st = sc.run(o2['id'], 'full')
        box.mails['INBOX'].append(61)
        box.reset(dates=True, tag='o2')
        j, st = sc.run(o2['id'])
        log = ' '.join(l[3] for l in j['lines'])
        check('오래된 순 목록(날짜로 판단): 신규만 수집도 끝 페이지까지 보고 뒤에 붙은 새 메일을 받음', st['stats']['new'] == 1
              and _list_pages(box, 'INBOX') == [1, 2, 3, 4, 5, 6, 7, 8] and '/dl?id=61' in box.hits
              and '오래된 메일부터(sentDate 날짜 기준)' in log and '끝까지 봅니다' in log, (_list_pages(box, 'INBOX'), log[-300:]))
        doc = sc.call('/api/flow/compare?id=' + o2['id'])
        check('대조표에 편지함별 목록 순서', [(x['label'], x['order']) for x in doc.get('orders') or []] == [('받은', 'oldest'), ('보낸', 'oldest')],
              doc.get('orders'))
        g = sc.call('/api/flow?id=' + o2['id'])['flow']
        _node(g, 'n1')['paging']['order'] = 'newest'       # 사용자가 "최신 메일부터"로 못 박으면 그대로 따름
        sc.call('/api/flow/save', {'flow': g})
        box.mails['INBOX'].append(62)
        box.reset(dates=True, tag='o2')
        j, st = sc.run(o2['id'])
        check('목록 순서를 "최신 메일부터"로 정하면 판단하지 않고 앞쪽에서 멈춤(이 목록에선 새 메일을 놓침)', st['stats']['new'] == 0
              and _list_pages(box, 'INBOX') == [1, 2], (_list_pages(box, 'INBOX'), st['stats']))

        # 3) 전체 개수: 목록 응답의 totalCount와 목록에서 본 수를 견줌
        box.mails = FaultBox().mails
        t1 = fault_flow(sc, base, '전체 개수')
        box.reset(total=True, tag='t1')
        t = sc.call('/api/flow/test', {'flow': _copy(t1, n2={'total': '{{n1:json:totalCount}}'})})
        s1, s2 = t['samples'].get('n1') or {}, t['samples'].get('n2') or {}
        check('시험: 목록 응답에서 전체 개수 후보(totalCount, 안 읽은 수·페이지 수 제외)와 그 값',
              [c['path'] for c in s1.get('totals') or []] == ['totalCount'] and s2.get('total') == 30, (s1.get('totals'), s2.get('total')))
        check('시험: 목록 순서(번호가 늘어남 → 오래된 순)', (s2.get('order') or {}).get('order') == 'oldest', s2.get('order'))
        t1 = sc.call('/api/flow/save', {'flow': _copy(t1, n2={'total': '{{n1:json:totalCount}}'})})['flow']
        box.reset(total=True, tag='t1')
        j, st = sc.run(t1['id'], 'full')
        doc = sc.call('/api/flow/compare?id=' + t1['id'])
        tots = [(x['label'], x['total'], x['seen']) for x in doc.get('totals') or []]
        check('전체 확인 후 수집: 편지함마다 웹메일 전체 개수 = 목록에서 본 수, 경고 없음, 수집 이력 수도 함께',
              st['state'] == 'done' and tots == [('받은', 30, 30), ('보낸', 10, 10)] and doc.get('kept') == 40
              and '웹메일 전체 40통 / 이 프로젝트 수집 이력 40' in st['message'], (st['state'], tots, st['message'][:160]))
        box.reset(total=True, total_extra=5, tag='t1')
        j, st = sc.run(t1['id'], 'count')
        check('대조 실행에서 목록을 덜 보면(전체 35, 본 것 30) "확인 필요"로 알림', st['state'] == 'partial'
              and '전체 개수는 35인데 목록에서 30개만' in st['message'], st['message'][:200])
        box.reset(total=True, total_extra=5, tag='t1')
        j, st = sc.run(t1['id'])
        check('신규만 수집은 앞쪽만 볼 수 있으니 전체 개수로 경고하지 않음', '전체 개수는' not in st['message'], st['message'][:200])
        t = sc.call('/api/flow/test', {'flow': _copy(t1, n2={'total': '{{n1:json:code}}'})})
        check('전체 개수가 숫자가 아니면 알림', any('숫자로 읽지 못했습니다' in w for w in t.get('warnings') or []), t.get('warnings'))

        # 4) 저장 충돌: 다른 창이 먼저 저장했으면 덮어쓰지 않음 / 덮어쓰기는 그쪽 것을 이전 버전으로 남김
        a = sc.call('/api/flow?id=' + t1['id'])['flow']
        b = json.loads(json.dumps(a))
        a['name'] = '창 A에서 고침'
        ra = sc.call('/api/flow/save', {'flow': a})
        b['name'] = '창 B에서 고침'
        rb = sc.call('/api/flow/save', {'flow': b})
        cur = sc.call('/api/flow?id=' + t1['id'])['flow']
        check('다른 창이 먼저 저장했으면 덮어쓰지 않고 알림', rb.get('conflict') and cur['name'] == '창 A에서 고침'
              and ra['flow']['rev'] == a['rev'] + 1, (rb, cur['name']))
        n_before = len(sc.call('/api/flow/versions?id=' + t1['id'])['versions'])
        rf = sc.call('/api/flow/save', {'flow': b, 'force': True})
        vs = sc.call('/api/flow/versions?id=' + t1['id'])['versions']
        check('이 창 내용으로 덮어쓰기: 저장되고, 덮어쓴 그쪽 것은 이전 버전 맨 위에', rf['flow']['name'] == '창 B에서 고침'
              and len(vs) == n_before + 1 and vs[0]['name'] == '창 A에서 고침', [(v['at'], v['name']) for v in vs])
        c = rf['flow']
        c['name'] = '자주 저장 1'
        c = sc.call('/api/flow/save', {'flow': c})['flow']
        c['name'] = '자주 저장 2'
        c = sc.call('/api/flow/save', {'flow': c})['flow']
        check('자동 저장마다 버전을 남기지 않음(10분에 한 번)', len(sc.call('/api/flow/versions?id=' + t1['id'])['versions']) == len(vs))
        r = sc.call('/api/flow/restore', {'id': t1['id'], 't': vs[0]['t']})
        vs2 = sc.call('/api/flow/versions?id=' + t1['id'])['versions']
        check('이전 버전으로 되돌리기: 그 모양이 되고, 되돌리기 전 모양도 이전 버전에 남음', r['flow']['name'] == '창 A에서 고침'
              and vs2[0]['name'] == '자주 저장 2' and r['flow']['rev'] == c['rev'] + 1, (r['flow']['name'], [v['name'] for v in vs2]))
        code, err = sc.call('/api/flow/restore', {'id': t1['id'], 't': 1.5}, ok=False)
        check('없는 버전은 거절', code != 200 and '찾지 못했습니다' in err.get('error', ''), err)
        sc.call('/api/flow/delete', {'id': t1['id']})
        moved = os.listdir(os.path.join(ddir, 'flows', '_deleted'))
        check('프로젝트를 지우면 이전 버전 파일도 _deleted로', any(x.startswith(t1['id']) and x.endswith('.versions') for x in moved), moved)

        # 5) .env 쿠키: 서버를 적은 줄만, 세션 탭에 더 새로 붙인 것이 이김, 고치면 세션 끊긴 예약도 다시 돔
        box.mails = FaultBox().mails
        e1 = fault_flow(sc, base, '.env 쿠키')
        fid = e1['id']
        sc.call('/api/flow/session/clear', {'id': fid})
        envp = os.path.join(ddir, '.env')
        _write_env(envp, ['# 다른 프로그램 값과 섞여 있어도 됨', 'OTHER_APP=1', 'EMLVAULT_COOKIE=SID=abc'])
        info = sc.call('/api/flow?id=' + fid)['session']
        box.reset(tag='e1')
        j, st = sc.run(fid)
        check('서버 이름 없이 적은 줄은 쓰지 않고 이유를 알림(다른 사이트로 쿠키가 새지 않게)', st['state'] != 'done' and st['stats']['saved'] == 0
              and info['env']['problems'] and '서버 이름이 없어' in info['env']['problems'][0] and not info['env']['entries'],
              (st['state'], info['env']))
        time.sleep(1.1)
        _write_env(envp, ['OTHER_APP=1', 'EMLVAULT_COOKIE@127.0.0.1="SID=abc; lang=ko"'])
        info = sc.call('/api/flow?id=' + fid)['session']
        hs = dict((x['host'], x) for x in info['hosts'])
        check('.env의 쿠키(포트 없이 적은 서버)가 이 프로젝트 세션에 들어감', info['env']['entries'][0]['used'] == [host]
              and hs.get(host, {}).get('env') == ['SID', 'lang'] and not hs[host]['dead'], (info['env'], hs.get(host)))
        box.reset(tag='e1')
        j, st = sc.run(fid)
        check('.env 쿠키로 붙여 넣지 않고 수집', st['state'] == 'done' and st['stats']['saved'] == 40, (st['state'], st['message'][:120]))
        time.sleep(1.1)
        sc.call('/api/flow/session', {'id': fid, 'text': 'Host: %s\nCookie: SID=zzz' % host})
        box.mails['INBOX'].append(31)
        box.reset(tag='e1')
        j, st = sc.run(fid)
        check('세션 탭에 더 나중에 붙여 넣은 값이 .env보다 이김', st['state'] == 'expired', st['state'])
        try:
            sc.app.flows.run_job(fid, 'quick', 0, '예약 실행', skip_dead=True)
            skipped = False
        except ev.SessionExpired as e2:
            skipped = '건너뜁니다' in str(e2)
        check('세션이 만료된 뒤 .env를 고치지 않았으면 예약 실행은 건너뜀', skipped)
        time.sleep(1.1)
        _write_env(envp, ['OTHER_APP=1', 'EMLVAULT_COOKIE@127.0.0.1=SID=abc; lang=ko'])
        box.reset(tag='e1')
        sc.app.flows.run_job(fid, 'quick', 0, '예약 실행', skip_dead=True)
        st = sc.call('/api/flow?id=' + fid)['state']
        check('.env를 고치면(세션이 만료된 뒤) 예약 실행이 다시 돌아 새 메일을 받음', st['state'] == 'done' and st['stats']['saved'] == 1,
              (st['state'], st['message'][:120]))
        _write_env(envp, ['OTHER_APP=1', 'EMLVAULT_COOKIE@%s=SID=old' % host, 'EMLVAULT_COOKIE@127.0.0.1=SID=abc'])
        # .env를 고친 뒤 세션 탭에 붙여 넣은 값이 '지금 쿠키'다(초가 바뀌어야 .env보다 나중으로 친다 — 실행이 오래 걸리면 결과가 흔들렸음)
        time.sleep(1.1)
        sc.call('/api/flow/session', {'id': fid, 'text': 'Host: %s\nCookie: SID=abc; lang=ko' % host})
        r = sc.call('/api/flow/session/env', {'id': fid})
        with io.open(envp, encoding='utf-8') as fp:
            text = fp.read()
        mine = [x for x in text.splitlines() if x.startswith('EMLVAULT_COOKIE@%s=' % host)]
        check('".env에 적기": 그 서버 줄만 지금 쿠키로 바꾸고 다른 줄은 그대로', r['env_hosts'] == [host] and 'OTHER_APP=1' in text
              and 'EMLVAULT_COOKIE@127.0.0.1=SID=abc' in text and len(mine) == 1 and 'SID=abc' in mine[0] and 'SID=old' not in text, text)
        with io.open(os.path.join(ddir, 'flows', fid + '.json'), encoding='utf-8') as fp:
            ftext = fp.read()
        check('.env 쿠키는 프로젝트 파일에 남지 않음', 'SID=abc' not in ftext)
    finally:
        sc.close()
        httpd.shutdown()
        httpd.server_close()


def test_stage3_units():
    print('--- 3단계 단위: 필터·원문 안 참조·JSON 안 eml·웹소켓 쿠키 추출 규칙')
    sf, af = ev.split_filters, ev.apply_filters
    check('필터 나누기: 파라미터 코드의 |는 그대로', sf('n1:slot:query|folder|0|trim') == ('n1:slot:query|folder|0', ['trim']),
          sf('n1:slot:query|folder|0|trim'))
    check('필터 나누기: 정규식 안의 |는 그대로', sf('n1:body|re:(a|b)x|upper') == ('n1:body', ['re:(a|b)x', 'upper']),
          sf('n1:body|re:(a|b)x|upper'))
    check('re 필터: 페이지에 숨은 토큰을 꺼냄', af('<input type="hidden" name="_csrf" value="t0k3n">', ['re:name="_csrf" value="([^"]+)"']) == 't0k3n')
    check('re 필터: 맞는 곳이 없으면 값 없음', af('abc', [r're:(\d+)']) is None)
    check('unurl·unb64·b64·unhtml', af('a%2Fb%20c', ['unurl']) == 'a/b c' and af('aGVsbG8=', ['unb64']) == 'hello'
          and af('hello', ['b64']) == 'aGVsbG8=' and af('&amp;x', ['unhtml']) == '&x')
    check('replace로 글자 떼기, 이어서 lower', af('<A-1>', ['replace:<:', 'replace:>:', 'lower']) == 'a-1')
    check('json:경로·trim·upper·default', af('{"a":{"b":3}}', ['json:a.b']) == '3' and af('  x ', ['trim', 'upper']) == 'X'
          and af(None, ['default:INBOX']) == 'INBOX' and af('', ['default:INBOX']) == 'INBOX')
    try:
        af('x', ['re:(['])
        bad = False
    except ev.FlowItemError as e:
        bad = '정규식이 잘못됐습니다' in str(e)
    check('잘못된 정규식은 이유를 알림', bad)

    raw = 'POST /api/x?id={{n2:mailId}} HTTP/1.1\nHost: h\nX-A: {{keep}}\n\n<req><id>{{n2:mailId|xml}}</id></req>'
    t, refs, ue = ev.split_raw_refs(raw)
    check('원문 안 참조: 첫 줄·본문만 표지로 바꾸고 헤더 줄은 둠', refs == ['{{n2:mailId}}', '{{n2:mailId|xml}}'] and ue == ''
          and t.split('\n')[0] == 'POST /api/x?id=zzevref0zz HTTP/1.1' and 'X-A: {{keep}}' in t and '<id>zzevref1zz</id>' in t, (t, refs))
    check('원문 안 참조: 되돌리면 그대로', ev.join_raw_refs(t, refs) == raw)
    t, refs, ue = ev.split_raw_refs('GET {{n1:json:url}} HTTP/1.1\nHost: h')
    check('주소 전체가 참조면 따로 둠', ue == '{{n1:json:url}}' and t.split('\n')[0] == 'GET / HTTP/1.1' and refs == [], (t, ue))

    tx = '{"list": [{"subject": "변경 요청 (47차)", "id": 3}], "total": 47, "page": 1}'
    g0 = ev.derive_regex([(tx, '47')], at=tx.index('"total": 47') + 9)
    g1 = ev.derive_regex([(tx, '47')], at=5)
    check('선택한 자리로 정규식을 만듦(같은 값이 다른 곳에 먼저 나와도)', g0 and 'total' in g0[0] and g0[1] == 1
          and ev.apply_filters(tx, ['re:' + g0[0]]) == '47', g0)
    check('자리가 값과 안 맞으면 예전처럼 찾음', bool(g1), g1)

    eml = (b'From: a@example.com\r\nTo: b@example.com\r\nSubject: hi\r\nDate: Mon, 1 Jan 2024 00:00:00 +0900\r\n'
           b'Message-ID: <x@example.com>\r\n\r\nbody text line\r\n')
    d1 = json.dumps({'code': 0, 'data': {'fileName': 'a.eml', 'content': ev.base64.b64encode(eml).decode('ascii')}}).encode('utf-8')
    d2 = json.dumps({'mail': {'raw': eml.decode('ascii'), 'note': 'x' * 50}}).encode('utf-8')
    g1, g2 = ev.eml_in_json(d1), ev.eml_in_json(d2)
    check('JSON 안의 eml(base64)을 찾아 꺼냄', g1 == (eml, 'data.content', 'base64'), g1 and g1[1:])
    check('JSON 안의 eml(글자 그대로)', g2 == (eml, 'mail.raw', '글자'), g2 and g2[1:])
    check('경로를 정하면 그곳만 봄', ev.eml_in_json(d1, 'data.fileName') is None and ev.eml_in_json(d1, 'data.content')[1] == 'data.content')
    check('JSON이 아니면 꺼내지 않음', ev.eml_in_json(eml) is None)

    msg = '{"type":"result","data":{"cookie":"SID=abcdef123456; Path=/; HttpOnly","csrf":"tok987654321"}}'
    got = ev.ws_make('SID={{json:data.cookie|re:SID=([^;]+)}}\nX-CSRF-TOKEN: {{json:data.csrf}}', msg)
    check('쿠키 추출 규칙 칸: 쿠키 줄과 헤더 줄', got and dict(got[0]) == {'SID': 'abcdef123456'} and dict(got[1]) == {'x-csrf-token': 'tok987654321'}, got)
    got = ev.ws_make('', msg)
    check('비우면 응답에서 쿠키를 알아서 찾음(속성은 뺌)', got and dict(got[0]) == {'SID': 'abcdef123456'}, got)
    check('추출 규칙 칸의 값이 없는 메시지면 None', ev.ws_make('SID={{json:data.nothing}}', msg) is None
          and ev.ws_make('', '{"type":"hello"}') is None)
    mk = ev.mask_text(msg)
    check('받은 메시지를 보여 줄 때 값은 가림', 'abcdef123456' not in mk and 'tok987654321' not in mk and 'cookie' in mk, mk)
    tg = ev.ws_target('GET /agent HTTP/1.1\r\nHost: 127.0.0.1:9000\r\nOrigin: https://sso.example.com\r\nUpgrade: websocket\r\n'
                      'Sec-WebSocket-Key: abc\r\n\r\n', wss=True)
    check('Burp 연결 요청 원문: 주소·Origin은 쓰고 웹소켓 머리는 새로', tg[:5] == (True, '127.0.0.1', 9000, '/agent', '127.0.0.1:9000')
          and dict((k.lower(), v) for k, v in tg[5]).get('origin') == 'https://sso.example.com'
          and not any(k.lower() == 'sec-websocket-key' for k, v in tg[5]), tg)

    # 받은 메시지에서 고르기: 고를 값 목록(값은 가림), 쿠키 묶음, 글자 메시지
    fs = ev.ws_fields(msg)
    ex = dict((f['expr'], f) for f in fs)
    check('고를 값: JSON 끝값마다 {{json:경로}}, 값은 가림', '{{json:data.csrf}}' in ex and ex['{{json:data.csrf}}']['value'] == 'tok…(12자)'
          and 'abcdef123456' not in json.dumps(fs, ensure_ascii=False), fs)
    check('고를 값: "a=b; Path=/" 글자는 쿠키 묶음(이름만 보임)', ex.get('{{json:data.cookie}}', {}).get('cookies') == ['SID'], ex.get('{{json:data.cookie}}'))
    check('고를 값: data 같은 일반 칸은 쿠키 묶음으로 보지 않음', '{{json:data}}' not in ex, list(ex))
    m2 = json.dumps({'ok': 1, 'cookies': [{'name': 'SSO', 'value': 'v' * 20}, {'name': 'JS', 'value': 'w' * 9}],
                     'cookieMap': {'A': '1', 'B': '2'}, 'url': 'https://x.example/a?b=c'})
    ex2 = dict((f['expr'], f) for f in ev.ws_fields(m2))
    check('고를 값: [{name,value}] 목록·이름에 cookie가 든 칸은 묶음', ex2.get('{{json:cookies}}', {}).get('cookies') == ['SSO', 'JS']
          and ex2.get('{{json:cookieMap}}', {}).get('cookies') == ['A', 'B'] and not ex2['{{json:url}}']['cookies'], ex2)
    got = ev.ws_make('{{json:cookies}}\n{{json:cookieMap}}', m2)
    check('묶음 칸을 그대로 적으면 그 안의 쿠키를 모두 씀', got and dict(got[0]) == {'SSO': 'v' * 20, 'JS': 'w' * 9, 'A': '1', 'B': '2'}, got)
    t3 = 'OK token=abcdefghijklmn; Path=/\nX-CSRF: 12345678901'
    f3 = ev.ws_fields(t3)
    k3 = [f['key'] for f in f3]
    check('고를 값: 글자 메시지는 이름=값·이름: 값마다 정규식(쿠키 속성은 뺌)', k3 == ['token', 'X-CSRF'] and '12345678901' not in json.dumps(f3), f3)
    got = ev.ws_make('TK=' + f3[0]['expr'] + '\nX-CSRF-TOKEN: ' + f3[1]['expr'], t3)
    check('고른 정규식으로 쿠키·헤더를 만듦', got and dict(got[0]) == {'TK': 'abcdefghijklmn'} and dict(got[1]) == {'x-csrf-token': '12345678901'}, got)
    f4 = ev.ws_fields('SID=abcdefghij; lang=ko')
    check('고를 값: 메시지 전체가 쿠키 꼴이면 {{text}} 묶음', f4 and f4[0]['expr'] == '{{text}}' and f4[0]['cookies'] == ['SID', 'lang'], f4)
    w = ev.ws_try_make('', [msg])
    check('미리 만들기: 비운 칸은 알아서 찾은 이름(값은 안 줌)', w['ok'] and w['cookies'] == ['SID'] and 'abcdef' not in json.dumps(w, ensure_ascii=False), w)
    w = ev.ws_try_make('X={{json:nope}}', [msg])
    w2 = ev.ws_try_make('X={{zz}}', [msg])
    check('미리 만들기: 없는 값·틀린 참조는 이유와 함께 못 만듦', not w['ok'] and '빈 값' in w['error'] and not w2['ok'] and 'zz' in w2['error'], (w, w2))


def run_log(sc, fid, mode='quick', max_new=0):
    """이번 실행의 로그만(작업 로그는 실행을 넘어 이어 쌓인다)."""
    ls = sc.call('/api/job?since=0')['lines']
    s0 = ls[-1][0] if ls else 0
    j, st = sc.run(fid, mode, max_new)
    return ' '.join(l[3] for l in j['lines'] if l[0] > s0), st


def test_stage3(tmp):
    print('--- 3단계: 원문 안 참조·필터·JSON 안 eml·노드 끄기·메모·웹소켓 쿠키')
    httpd, box = ev.start_demo_server(0)
    port = httpd.server_address[1]
    base = 'http://127.0.0.1:%d' % port
    host = '127.0.0.1:%d' % port
    ddir = os.path.join(tmp, 'stage3')
    sc = Screen(ddir)
    fb = sc.app.flows
    try:
        L, _D, ids = json_requests(port, box)
        f = sc.call('/api/flow/new', {'name': '3단계'})['flow']
        fid = f['id']
        f['http'] = {'delay': 0}
        f['nodes'] = [{'id': 'n1', 'type': 'request', 'name': '목록', 'x': 40, 'y': 100, 'raw': '', 'base': base, 'slots': {}}]
        r = sc.call('/api/flow/read', {'flow': f, 'node': 'n1', 'raw': L, 'base': base})
        f['nodes'][0].update(raw=r['raw'], slots=dict((k, v) for k, v in cfgs(r['slots']).items() if v['src'] != 'page'))
        f['nodes'] += [{'id': 'n2', 'type': 'split', 'name': '항목', 'x': 300, 'y': 100, 'mode': 'json', 'path': 'data.list'},
                       {'id': 'n5', 'type': 'dedupe', 'name': '새 것만', 'x': 430, 'y': 100, 'key': 'INBOX/{{n2:mailId}}'},
                       {'id': 'n3', 'type': 'request', 'name': 'JSON으로 받기', 'x': 560, 'y': 100, 'raw': '', 'base': base, 'slots': {}},
                       {'id': 'n4', 'type': 'save', 'name': '저장', 'x': 820, 'y': 100, 'as': 'auto', 'folder': '{{n2:folderName|lower}}'},
                       {'id': 'n9', 'type': 'note', 'name': '메모', 'x': 40, 'y': 300, 'text': '이 프로젝트는 시험용입니다.\n둘째 줄'}]
        f['edges'] = [['n1', 'n2'], ['n2', 'n5'], ['n5', 'n3'], ['n3', 'n4'], ['n4', 'n9'], ['n9', 'n1']]
        D = ('GET /api/mail/downloadJson?folder={{n1:json:data.folder}}&mailId={{n2:mailId}} HTTP/1.1\r\nHost: %s\r\n'
             'Accept: application/json\r\n\r\n' % host)
        r3 = sc.call('/api/flow/read', {'flow': f, 'node': 'n3', 'raw': D, 'base': base})
        s3 = by_name(r3['slots'])
        check('주소에 직접 적은 참조: 원문에 남고, 그 파라미터는 "참조"로 잡힘',
              '{{n2:mailId}}' in r3['raw'] and '{{n1:json:data.folder}}' in r3['raw']
              and s3['mailId']['cfg'] == {'src': 'expr', 'expr': '{{n2:mailId}}'} and s3['folder']['cfg'].get('expr') == '{{n1:json:data.folder}}'
              and '직접 적은 참조' in s3['mailId']['why'], (r3['raw'][:120], s3.get('mailId')))
        X = ('POST /soap/mail HTTP/1.1\r\nHost: %s\r\nContent-Type: text/xml\r\n\r\n'
             '<Get><Id>{{n2:mailId|xml}}</Id><Box>INBOX</Box></Get>' % host)
        rx = sc.call('/api/flow/read', {'flow': f, 'node': 'n3', 'raw': X, 'base': base})
        check('XML 본문에 직접 적은 참조: 원문에 남고 보낼 때 채움', '<Id>{{n2:mailId|xml}}</Id>' in rx['raw']
              and ('{{n2:mailId|xml}}' in (rx.get('inline') or []) or any(x['cfg'].get('expr') == '{{n2:mailId|xml}}' for x in rx['slots'])),
              (rx['raw'][-80:], rx.get('inline'), [(x['code'], x['cfg']) for x in rx['slots']]))
        WU = r'GET {{n2:mailId|re:(\d+)}} HTTP/1.1' + '\r\nHost: %s\r\n\r\n' % host
        ru = sc.call('/api/flow/read', {'flow': f, 'node': 'n3', 'raw': WU, 'base': base})
        check('주소 전체를 참조로: 원문 첫 줄에 남고 inline 맨 앞', ru['raw'].startswith(r'GET {{n2:mailId|re:(\d+)}} HTTP/1.1')
              and (ru.get('inline') or [''])[0] == r'{{n2:mailId|re:(\d+)}}', (ru['raw'][:80], ru.get('inline')))
        n3 = _node(f, 'n3')
        n3.update(raw=r3['raw'], slots=cfgs(r3['slots']))
        f = sc.call('/api/flow/save', {'flow': f})['flow']
        check('메모: 저장되고 메모에 이은 선은 버림', _node(f, 'n9')['text'].startswith('이 프로젝트는')
              and f['edges'] == [['n1', 'n2'], ['n2', 'n5'], ['n5', 'n3'], ['n3', 'n4']],
              f['edges'])
        t = sc.call('/api/flow/test', {'flow': f})
        sm = t['samples']
        row4 = ((sm.get('n4') or {}).get('rows') or [{}])[0]
        check('시험: 원문 안 참조를 채워 보냄', not t['error'] and (sm.get('n3') or {}).get('status') == 200, (t['error'], sm.get('n3', {}).get('status')))
        check('시험: JSON 안의 eml을 찾아 저장 미리 보기(꺼낸 곳·필터 걸린 폴더)', row4.get('저장 형식') == '메일(eml)'
              and 'data.content' in row4.get('꺼낸 곳', '') and row4.get('폴더') == 'inbox' and sm['n4'].get('inner') == 'data.content', row4)
        check('시험: 메모 노드는 실행하지 않음', 'n9' not in sm, list(sm))

        j, st = sc.run(fid, 'quick', 3)
        st_ = sc.app.store.stats()
        folders = dict((x['name'], x['count']) for x in st_['folders'])
        check('실행: 원문 안 참조로 JSON 다운로드 → eml로 꺼내 3통 저장', st['state'] == 'done' and st['stats']['saved'] == 3
              and folders.get('inbox') == 3, (st['state'], st['message'][:160], folders))
        subj = box.find('INBOX', str(ids[0]))['subject']
        hits = sc.call('/api/search?q=' + urllib.parse.quote(subj.split()[0]))
        check('꺼낸 eml이 메일로 색인됨(제목 검색)', hits['total'] > 0, hits['total'])

        # 노드 끄기
        t = sc.call('/api/flow/test', {'flow': _copy(f, n4={'off': True})})
        check('저장 노드를 끄면 시험에서 "꺼짐"으로 그대로 넘김', (t['samples'].get('n4') or {}).get('off') is True and not t['error'], t['samples'].get('n4'))
        g = sc.call('/api/flow/save', {'flow': _copy(f, n2={'off': True})})['flow']
        check('끈 상태가 저장됨', _node(g, 'n2').get('off') is True and 'off' not in _node(g, 'n1'))
        log, st = run_log(sc, fid)
        check('끈 노드의 값을 다른 노드가 쓰면 실행하지 않고 알림', st['state'] != 'done' and '꺼 둔 노드의 값을 쓰는' in (st['message'] + log),
              st['message'][:200])
        g = sc.call('/api/flow/save', {'flow': _copy(g, n2={'off': False})})['flow']
        check('다시 켜면 off가 빠짐', 'off' not in _node(g, 'n2'))
        f = g

        # 웹소켓에서 로그인 쿠키 받기
        sc.call('/api/flow/session/clear', {'id': fid})
        box.new_session()
        cfg = {'on': True, 'target': 'ws://%s/sso/agent' % host, 'send': '{"cmd":"getCookie"}',
               'make': 'DEMOSID={{json:data.cookie|re:DEMOSID=([^;]+)}}\nX-CSRF-TOKEN: {{json:data.csrf}}', 'timeout': 5}
        r = sc.call('/api/flow/session/ws', {'id': fid, 'host': host, 'cfg': cfg, 'test': True})
        res = r.get('ws_result') or {}
        hs = dict((x['host'], x) for x in r['hosts'])
        check('"쿠키 받아 세션에 넣기": 웹소켓에서 쿠키·헤더를 받아 세션에 넣음', res.get('ok') and res.get('names') == ['DEMOSID', 'x-csrf-token']
              and hs.get(host, {}).get('ws') == ['DEMOSID', 'x-csrf-token'] and not hs[host]['dead'], (res, hs.get(host)))
        check('받은 메시지는 가려서 보여 줌', res.get('msgs') and not any(box.sid in m or box.csrf in m for m in res['msgs']), res.get('msgs'))
        CRLF = '\r\n'
        nohdr = _copy(f, n1={'raw': CRLF.join(x for x in _node(f, 'n1')['raw'].split(CRLF) if not x.lower().startswith('x-csrf-token'))})
        t = sc.call('/api/flow/test', {'flow': nohdr, 'upto': 'n1'})
        check('웹소켓에서 받은 헤더는 요청 원문에 그 줄이 없어도 붙여 보냄', 'x-csrf' not in _node(nohdr, 'n1')['raw'].lower()
              and (t['samples'].get('n1') or {}).get('status') == 200, (t['error'], (t['samples'].get('n1') or {}).get('status')))
        check('세션 정보에 서버별 웹소켓 설정', ((r.get('ws') or {}).get(host) or {}).get('cfg', {}).get('target') == cfg['target'], r.get('ws'))
        with io.open(os.path.join(ddir, 'login_ws.json'), encoding='utf-8') as fp:
            wtext = fp.read()
        check('설정 파일(login_ws.json)에 쿠키 값은 없음', box.sid not in wtext and box.csrf not in wtext and 'getCookie' in wtext)
        sc.call('/api/flow/session', {'id': fid, 'remember': True})
        sp = os.path.join(ddir, 'flows', fid + '.session')
        with open(sp, 'rb') as fp:
            st_saved = ev.unpack_session(fp.read())
        hstate = (st_saved.get('hosts') or {}).get(host) or {}
        check('세션을 기억해도 웹소켓에서 받은 값은 파일에 남지 않음', 'DEMOSID' not in dict(hstate.get('cookies') or [])
              and 'x-csrf-token' not in (hstate.get('headers') or {}), hstate)
        sc.call('/api/flow/session', {'id': fid, 'remember': False})

        box.new_session()
        box.add_new(2)
        log, st = run_log(sc, fid)
        check('실행할 때마다 웹소켓에서 새 쿠키를 받아 씀(세션이 바뀌어도 그대로 수집)', st['state'] == 'done' and st['stats']['saved'] >= 2
              and '웹소켓에서 로그인 쿠키를 받았습니다' in log, (st['state'], st['message'][:160]))

        # 실행 중에 세션이 만료되면 한 번 더 받아 같은 요청을 다시 보냄
        orig = fb.ws_refresh
        calls = []

        def no_start(fid_, flow=None, hosts=None, **kw):
            calls.append(hosts)
            if hosts is None:
                return {}
            return orig(fid_, flow=flow, hosts=hosts, **kw)
        fb.ws_refresh = no_start
        try:
            box.new_session()
            box.add_new(1)
            log, st = run_log(sc, fid)
        finally:
            fb.ws_refresh = orig
        check('실행 중 세션 만료 → 웹소켓에서 새 쿠키 → 같은 요청 다시 보내 이어 받음', st['state'] == 'done' and st['stats']['saved'] == 1
              and '웹소켓에서 새 쿠키를 받아 다시 보냅니다' in log and calls == [None, [host]], (st['state'], calls, st['message'][:160]))

        t0 = fb.ws.last[host]['t']
        sc.call('/api/flow/test', {'flow': f, 'upto': 'n1'})
        check('시험은 2분 안에 받아 둔 쿠키를 다시 씀(에이전트에 매번 묻지 않음)', fb.ws.last[host]['t'] == t0)

        # 접속 시험 → 받은 메시지에서 값을 골라 추출 규칙 칸 채우기
        h0 = dict((x['host'], x) for x in sc.call('/api/flow?id=' + fid)['session']['hosts']).get(host, {})
        t_last = fb.ws.last[host]['t']
        r = sc.call('/api/flow/session/ws', {'id': fid, 'host': host, 'cfg': dict(cfg, make=''), 'look': True})
        lk = r.get('ws_look') or {}
        flat = [x for fs_ in lk.get('fields') or [] for x in fs_]
        ck = [x for x in flat if x['expr'] == '{{json:data.cookie}}']
        check('"접속 시험": 받은 메시지와 고를 값(쿠키 묶음은 이름까지)', lk.get('ok') and len(lk.get('msgs') or []) >= 2 and ck
              and ck[0]['cookies'] == ['DEMOSID', 'lang'] and any(x['expr'] == '{{json:data.csrf}}' for x in flat), lk)
        lks = json.dumps(lk, ensure_ascii=False)
        check('접속 시험: 값은 가림', box.sid not in lks and box.csrf not in lks)
        check('접속 시험: 비운 추출 규칙 칸으로 되는지 알려 줌', (lk.get('would') or {}).get('ok') and lk['would']['cookies'] == ['DEMOSID', 'lang'], lk.get('would'))
        h1 = dict((x['host'], x) for x in r['hosts']).get(host, {})
        check('접속 시험은 세션·마지막 결과를 바꾸지 않음', h1.get('updated') == h0.get('updated') and h1.get('cookies') == h0.get('cookies')
              and fb.ws.last[host]['t'] == t_last, (h0, h1))
        picked = dict(cfg, make=ck[0]['expr'] + '\nX-CSRF-TOKEN: {{json:data.csrf}}')
        r = sc.call('/api/flow/session/ws', {'id': fid, 'host': host, 'cfg': picked, 'look': True})
        w = r['ws_look'].get('would') or {}
        check('고른 값으로 채운 추출 규칙 칸을 미리 확인', w.get('cookies') == ['DEMOSID', 'lang'] and w.get('headers') == ['x-csrf-token'], w)
        r = sc.call('/api/flow/session/ws', {'id': fid, 'host': host, 'cfg': picked, 'test': True})
        res = r.get('ws_result') or {}
        check('고른 대로 "쿠키 받아 세션에 넣기" → 세션에 넣고, 마지막 결과에도 고를 값', res.get('ok') and res.get('names') == ['DEMOSID', 'lang', 'x-csrf-token']
              and res.get('fields') and any(x['expr'] == '{{json:data.csrf}}' for fs_ in res['fields'] for x in fs_), res.get('names'))
        r = sc.call('/api/flow/session/ws', {'id': fid, 'host': host, 'cfg': dict(cfg, target='ws://127.0.0.1:1/none', timeout=2), 'look': True})
        check('접속 시험: 연결이 안 되면 이유를 알림', (r.get('ws_look') or {}).get('ok') is False and r['ws_look'].get('error'), r.get('ws_look'))
        r = sc.call('/api/flow/session/ws', {'id': fid, 'host': host, 'cfg': cfg})

        bad = dict(cfg, make='DEMOSID={{json:data.nothing}}')
        r = sc.call('/api/flow/session/ws', {'id': fid, 'host': host, 'cfg': bad, 'test': True})
        res = r.get('ws_result') or {}
        check('추출 규칙 칸이 안 맞으면 받은 메시지와 함께 실패를 알림', res.get('ok') is False and res.get('error') and res.get('msgs'), res)
        box.new_session()
        log, st = run_log(sc, fid)
        check('웹소켓에서 못 받으면 실행 로그에 알리고 세션 만료로 멈춤', st['state'] == 'expired' and '웹소켓에서 로그인 쿠키를 받지 못했습니다' in log,
              (st['state'], log[-200:]))
        try:
            fb.run_job(fid, 'quick', 0, '예약 실행', skip_dead=True)
            skipped = False
        except ev.SessionExpired as e2:
            skipped = '건너뜁니다' in str(e2)
        check('웹소켓에서 새 값을 받지 못한 채 세션이 만료됐으면 예약 실행은 건너뜀', skipped)
        r = sc.call('/api/flow/session/ws', {'id': fid, 'host': host, 'cfg': cfg, 'test': True})
        fb.run_job(fid, 'quick', 0, '예약 실행', skip_dead=True)
        st = sc.call('/api/flow?id=' + fid)['state']
        check('웹소켓에서 새 쿠키를 받으면 예약 실행이 다시 돎', st['state'] == 'done', (st['state'], st['message'][:120]))
        r = sc.call('/api/flow/session/ws', {'id': fid, 'host': host, 'cfg': dict(cfg, on=False)})
        log, st = run_log(sc, fid)
        check('설정을 꺼 두면 받지 않음', '웹소켓' not in log, log[-300:])
        r = sc.call('/api/flow/session/ws', {'id': fid, 'host': host, 'cfg': dict(cfg, target='')})
        check('주소를 비우고 저장하면 설정을 지움', host not in (r.get('ws') or {}) or not (r['ws'][host] or {}).get('cfg'), r.get('ws'))
    finally:
        sc.close()
        httpd.shutdown()
        httpd.server_close()


def test_review5(tmp):
    print('--- 5차 검토 결함: 저장 노드 없는 중복 제거·재시도 허용·예약 시각·호스트 대소문자')
    box = FaultBox()
    httpd = start_fault_server(box)
    base = 'http://127.0.0.1:%d' % httpd.server_address[1]
    sc = Screen(os.path.join(tmp, 'review5'))
    fb = sc.app.flows
    try:
        # S2) 뒤에 켜진 저장이 없는 중복 제거: 실행 전에 막고, 아무것도 '수집됨'으로 기록하지 않는다
        a = fault_flow(sc, base, '저장 꺼짐')
        sc.call('/api/flow/save', {'flow': _copy(a, n5={'off': True})})
        box.reset(tag='s2')
        j, st = sc.run(a['id'])
        check('저장 노드를 끄고 실행하면 막음(요청·기록 없음)', st['state'] == 'error' and '저장' in st['message']
              and not remote_rows(sc, a['id']) and not box.hits, (st['state'], st['message'][:100], len(box.hits)))
        f = sc.call('/api/flow?id=' + a['id'])['flow']
        f['nodes'] = [n for n in f['nodes'] if n['id'] != 'n5']
        f['edges'] = [e for e in f['edges'] if e[1] != 'n5']
        sc.call('/api/flow/save', {'flow': f})
        j, st = sc.run(a['id'], 'full')
        check('만들다 만 프로젝트(저장 노드 없음)도 전체 확인 후 수집 전에 막음', st['state'] == 'error' and not remote_rows(sc, a['id']),
              (st['state'], st['message'][:100]))
        j, st = sc.run(a['id'], 'count')
        check('미수집 대조(다운로드 안 함)은 저장 노드 없이도 돌고 기록하지 않음', st['state'] in ('done', 'partial')
              and st['stats']['new'] == 40 and not remote_rows(sc, a['id']), (st['state'], st['message'][:100]))
        t = sc.call('/api/flow/test', {'flow': f})
        check('테스트는 저장 노드 없이도 돎', not t.get('error'), (t.get('error') or '')[:100])

        # S10) 포기한 실패 항목에 '재시도 허용'을 누르면 다음 '신규만 수집'이 목록 뒤쪽(3페이지)까지 본다
        b = fault_flow(sc, base, '재시도 허용')
        box.reset(tag='r', desc=True)       # 최신순 목록: 5번 메일은 받은편지함 3페이지
        j, st = sc.run(b['id'])
        rk = b['id'] + '|INBOX/5'
        with sc.app.store.lock:
            sc.app.store.db.execute("UPDATE remote SET status='error', tries=5 WHERE rkey=?", (rk,))
            sc.app.store.db.commit()
        box.reset(tag='r2', desc=True)
        j, st = sc.run(b['id'])
        p3 = [x for x in box.hits if 'folder=INBOX' in x and 'page=3' in x]
        check('포기한 항목은 신규만 수집에서 다시 보지 않음(앞쪽 페이지만 보고 멈춤)', remote_rows(sc, b['id'])[rk] == ('error', 5)
              and not st.get('need_full') and not p3, (remote_rows(sc, b['id'])[rk], st.get('need_full'), p3, st['message'][:80]))
        r = sc.call('/api/errors/retry', {})
        st = sc.call('/api/flow?id=' + b['id'])['state']
        check('재시도 허용: 실패 항목이 있는 프로젝트만 다음 실행을 전체 확인 후 수집으로', r['reset'] >= 1 and r['flows'] == ['재시도 허용']
              and st.get('need_full') == 'retry', (r, st.get('need_full')))
        box.reset(tag='r3', desc=True)
        log, st = run_log(sc, b['id'])
        check('재시도 허용 뒤 신규만 수집이 3페이지의 그 항목을 다시 받음', remote_rows(sc, b['id'])[rk][0] == 'done'
              and st['stats']['saved'] == 1 and '재시도를 허용해 전체 확인 후 수집' in log and not st.get('need_full'),
              (remote_rows(sc, b['id'])[rk], st['stats']['saved'], st['message'][:80]))

        # S11) 예약 시각이 비면(mail.db를 새로 만듦·프로젝트 파일을 옮겨 옴) 예약이 영영 안 돌지 않고 다시 정한다
        f = sc.call('/api/flow?id=' + b['id'])['flow']
        f['schedule'] = {'on': True, 'every': 5}
        sc.call('/api/flow/save', {'flow': f})
        st = fb.state(b['id'])
        st.pop('next_at', None)
        st.pop('sched', None)
        fb.set_state(b['id'], st)
        got = fb.tick(time.time())
        nxt = ev._ts_parse(fb.state(b['id']).get('next_at') or '')
        check('예약 시각이 비면 바로 돌리지 않고 다음 시각을 다시 정함', got is None and nxt and 4 * 60 < nxt - time.time() <= 5 * 60 + 2,
              (got, fb.state(b['id']).get('next_at')))
        box.reset(tag='r4', desc=True)
        got = fb.tick(time.time() + 6 * 60)
        sc.wait_job()
        check('다시 정한 시각이 되면 예약 실행', got == b['id'] and fb.state(b['id']).get('state') in ('done', 'partial'),
              (got, fb.state(b['id']).get('message')))
        f = sc.call('/api/flow?id=' + b['id'])['flow']
        f['schedule'] = {'on': False, 'every': 5}
        sc.call('/api/flow/save', {'flow': f})

        # S14) 원문의 Host 대소문자가 달라도 같은 세션(웹소켓·.env는 소문자로 찾음)
        check('세션은 호스트 대소문자와 상관없이 하나', fb.session(b['id'], 'Mail.Example.COM') is fb.session(b['id'], 'mail.example.com'))
    finally:
        sc.close()
        httpd.shutdown()
        httpd.server_close()


def test_review6(tmp):
    print('--- 2단계 누락 방지: 순서 모름·4xx·최대 페이지·조건 참조·키 충돌·붙인 참조·JSON 값 자리·고치는 중 예약')
    # S13) JSON 본문의 숫자·true·null 자리: 값이 그런 모양이면 그대로, 글자·빈 값이면 따옴표로(JSON이 깨지지 않게)
    obj = json.loads('{"page": 1, "folder": "INBOX", "flag": null, "on": true}')
    t = ev.rebuild_json(obj, {('json', 'page'): [('var', 'p')], ('json', 'flag'): [('var', 'f')], ('json', 'folder'): [('var', 'd')]})
    check('JSON 본문: 숫자·null 자리는 jsonv, 글자 자리는 따옴표 안', '{{p|jsonv}}' in t and '{{f|jsonv}}' in t
          and '"{{d|json}}"' in t.replace(' ', ''), t)
    r = lambda v: json.loads(ev.render_tpl(t, {'p': v, 'f': v, 'd': 'A"B'}))
    check('jsonv: 숫자면 숫자, 글자·빈 값이면 문자열, null·true는 그대로',
          r(2)['page'] == 2 and r('2.5')['page'] == 2.5 and r('abc')['page'] == 'abc' and r('')['page'] == ''
          and r('null')['flag'] is None and r('true')['flag'] is True and r('007')['page'] == '007' and r(1)['folder'] == 'A"B',
          [r(x)['page'] for x in (2, '2.5', 'abc', '', '007')])

    box = FaultBox()
    httpd = start_fault_server(box)
    base = 'http://127.0.0.1:%d' % httpd.server_address[1]
    sc = Screen(os.path.join(tmp, 'review6'))
    fb = sc.app.flows
    mails0 = dict((k, list(v)) for k, v in box.mails.items())
    try:
        # S5) 날짜가 없고 번호도 뒤섞인 목록(순서를 모름): '신규만 수집'도 끝까지 봐 맨 뒤 페이지의 새 메일을 받는다
        a = fault_flow(sc, base, '순서 모름')
        box.reset(tag='o1', scramble=True)
        j, st = sc.run(a['id'])
        box.mails['INBOX'].append(31)       # 오래된 순 페이지 배치: 새 메일은 4페이지
        box.reset(tag='o2', scramble=True)
        log, st = run_log(sc, a['id'])
        p4 = [x for x in box.hits if 'folder=INBOX' in x and 'page=4' in x]
        check('목록 순서를 모르면 신규만 수집도 끝까지 봐 뒤쪽 새 메일을 받음', st['stats']['saved'] == 1 and p4
              and '순서를 알아보지 못해' in log, (st['stats']['saved'], p4, log[:200]))
        box.mails = dict((k, list(v)) for k, v in mails0.items())

        # S6) 덜 찬 마지막 페이지 다음의 404는 옵션 없이도 목록 끝
        box.mails = {'INBOX': list(range(1, 26)), 'Sent': list(range(101, 108))}
        b = fault_flow(sc, base, '짧은 끝 404')
        box.reset(past_end=404, tag='s6')
        log, st = run_log(sc, b['id'], 'full')
        check('덜 찬 마지막 페이지 다음 404는 목록 끝(확인 필요 아님)', st['state'] == 'done' and st['stats']['saved'] == 32
              and not st.get('need_full') and '목록 끝으로 봅니다' in log, (st['state'], st['message']))
        # S7) 최대 페이지 수에 닿았는데 마지막 페이지가 덜 찼으면 목록 끝(경고 없음)
        c = fault_flow(sc, base, '최대 3 짧음')
        _save(sc, c, n1={'paging': {'max': 3, 'known_pages': 2}})
        box.reset(tag='s7a')
        log, st = run_log(sc, c['id'], 'full')
        check('최대 페이지에 닿았어도 마지막 페이지가 덜 찼으면 끝까지 본 것', st['state'] == 'done' and not st.get('need_full')
              and '최대 페이지 수' not in log, (st['state'], st['message']))
        box.mails = dict((k, list(v)) for k, v in mails0.items())

        # S7) 최대 페이지 수에 닿았고 마지막 페이지가 꽉 찼으면: 확인 필요·다음 실행 전체 확인 후 수집, 늘리면 나머지를 받음
        d = fault_flow(sc, base, '최대 2')
        _save(sc, d, n1={'paging': {'max': 2, 'known_pages': 2}})
        box.reset(tag='s7')
        log, st = run_log(sc, d['id'], 'full')
        check('최대 페이지 수에 닿으면 확인 필요·다음 실행 전체 확인 후 수집', st['state'] == 'partial' and st.get('need_full')
              and st['stats']['saved'] == 30 and '최대 페이지 수(2)' in log, (st['state'], st['stats']['saved'], st['message']))
        _save(sc, d, n1={'paging': {'max': 10, 'known_pages': 2}})
        box.reset(tag='s7')
        log, st = run_log(sc, d['id'])
        check('최대를 늘리면 다음 실행(전체 확인 후 수집)이 나머지 10통을 받고 확인 필요가 풀림', st['state'] == 'done'
              and st['stats']['saved'] == 10 and not st.get('need_full'), (st['state'], st['stats']['saved'], st['message']))

        # S8) 조건 분기 참조 오타: 처음 몇 항목 모두에서 값을 못 찾으면 '분기 제외'로 다 빠지기 전에 멈춘다
        e = fault_flow(sc, base, '분기 오타', branch=('eq', '7'))
        _save(sc, e, n6={'left': '{{n2:idd}}'})
        t = sc.call('/api/flow/test', {'flow': sc.call('/api/flow?id=' + e['id'])['flow']})
        check('테스트: 조건 분기 참조를 못 찾으면 알려 줌', 'n2:idd' in json.dumps(t, ensure_ascii=False), str(t)[:200])
        box.reset(tag='s8')
        j, st = sc.run(e['id'])
        filt = [k for k, v in remote_rows(sc, e['id']).items() if v[0] == 'filtered']
        check('조건 분기 참조 오타는 3항목째에서 실행을 멈추고 다음 실행을 전체 확인 후 수집으로', st['state'] == 'error'
              and '실행을 멈춥니다' in st['message'] and st.get('need_full') and len(filt) <= 2,
              (st['state'], st['message'][:120], st.get('need_full'), filt))
        _save(sc, e, n6={'left': '{{n2:id}}'})
        box.reset(tag='s8')
        j, st = sc.run(e['id'])
        rows = remote_rows(sc, e['id'])
        check('오타를 고치면 다음 실행(전체 확인 후 수집)이 다시 판단해 7번을 받음', st['state'] == 'done'
              and rows.get(e['id'] + '|INBOX/7', ('',))[0] == 'done' and st['stats']['saved'] == 1, (st['state'], st['message'][:120]))
        g = fault_flow(sc, base, '분기 default', branch=('eq', 'x'))
        _save(sc, g, n6={'left': '{{n2:flag|default:x}}'})
        box.reset(tag='s8b')
        j, st = sc.run(g['id'])
        check('없을 수 있는 값은 default 필터로 멈추지 않음', st['state'] == 'done' and st['stats']['saved'] == 40,
              (st['state'], st['message'][:120]))

        # S9) 키가 같은데 제목이 다른 항목(편지함마다 번호를 따로 매기는 웹메일에서 키에 편지함을 빼먹음): 하나만 받았다고 알림
        box.mails = {'INBOX': list(range(1, 31)), 'Sent': list(range(1, 11))}
        h = fault_flow(sc, base, '키 충돌')
        _save(sc, h, n3={'key': '{{n2:id}}'})
        box.reset(tag='s9', fsubj=True)
        log, st = run_log(sc, h['id'], 'full')
        check('키가 같은데 제목이 다른 항목은 확인 필요로 알림', st['state'] == 'partial' and st['stats']['saved'] == 30
              and '제목·날짜가 다른 항목 10개' in log, (st['state'], st['message'][:120]))
        check('실행 결과 줄: 수집됨과 키 겹침을 따로', '수집됨 0 · 키 겹침 10' in st['message'] and '기존' not in st['message'], st['message'][:100])
        box.mails = dict((k, list(v)) for k, v in mails0.items())

        # S12) 다른 프로젝트에서 붙여 넣은 노드의 참조는 확인 전까지 실행하지 않음
        k = fault_flow(sc, base, '붙인 참조')
        _save(sc, k, n4={'unverified': ['n2']})
        box.reset(tag='s12')
        j, st = sc.run(k['id'])
        check('다른 프로젝트에서 붙인 참조는 확인 전까지 실행하지 않음(요청 없음)', st['state'] == 'error'
              and '다른 프로젝트에서 붙인 참조' in st['message'] and not box.hits, (st['state'], st['message'][:120]))
        f = sc.call('/api/flow?id=' + k['id'])['flow']
        for n in f['nodes']:
            n.pop('unverified', None)
        sc.call('/api/flow/save', {'flow': f})
        j, st = sc.run(k['id'])
        check('"맞음"으로 확인하면 실행', st['state'] == 'done' and st['stats']['saved'] == 40, (st['state'], st['message'][:120]))

        # S15) 화면에서 고치는 중(방금 저장)이면 예약 실행을 미루고, 고치기를 멈추고 1분이 지나면 돌린다
        m = fault_flow(sc, base, '고치는 중')
        f = sc.call('/api/flow?id=' + m['id'])['flow']
        f['schedule'] = {'on': True, 'every': 5}
        sc.call('/api/flow/save', {'flow': f})
        due = ev._ts_parse(fb.state(m['id'])['next_at'])
        os.utime(fb._path(m['id']), (due - 10, due - 10))       # 예약 시각 10초 전에 고침
        box.reset(tag='s15')
        got = fb.tick(due + 1)
        lines = ' '.join(l[3] for l in sc.call('/api/job?since=0')['lines'])
        check('고친 지 1분이 안 됐으면 예약 실행을 미룸(요청 없음)', got is None and not box.hits and '미룹니다' in lines, (got, len(box.hits)))
        got = fb.tick(due + 61)
        sc.wait_job()
        check('고치기를 멈추고 1분이 지나면 예약 실행', got == m['id'] and fb.state(m['id']).get('state') == 'done',
              (got, fb.state(m['id']).get('message')))
        f = sc.call('/api/flow?id=' + m['id'])['flow']
        f['schedule'] = {'on': False, 'every': 5}
        sc.call('/api/flow/save', {'flow': f})
    finally:
        box.mails = mails0
        sc.close()
        httpd.shutdown()
        httpd.server_close()


def test_rename3(tmp):
    print('--- 이름 통일: 옛 기본 이름 옮기기')
    sc = Screen(os.path.join(tmp, 'rename3'))
    fb = sc.app.flows
    try:
        f = sc.call('/api/flow/new', {'name': '옛 이름'})['flow']
        p = fb._path(f['id'])
        raw = json.load(io.open(p, encoding='utf-8'))
        raw['nodes'] = [{'id': 'n2', 'type': 'split', 'name': '목록 분할', 'x': 0, 'y': 0},
                        {'id': 'n3', 'type': 'dedupe', 'name': '신규 필터', 'x': 0, 'y': 0, 'key': '{{n2:id}}'},
                        {'id': 'n5', 'type': 'save', 'name': '보관함 저장', 'x': 0, 'y': 0},
                        {'id': 'n9', 'type': 'split', 'name': '첨부 목록', 'x': 0, 'y': 0},
                        {'id': 'n8', 'type': 'save', 'name': '목록 분할', 'x': 0, 'y': 0}]
        with io.open(p, 'w', encoding='utf-8') as fp:
            fp.write(json.dumps(raw, ensure_ascii=False))
        g = sc.call('/api/flow?id=' + f['id'])['flow']
        names = dict((n['id'], n['name']) for n in g['nodes'])
        check('옛 기본 이름은 새 이름(항목 추출·중복 제거·저장)으로, 고친 이름은 그대로',
              names == {'n2': '항목 추출', 'n3': '중복 제거', 'n5': '저장', 'n9': '첨부 목록', 'n8': '목록 분할'}, names)
        check('읽기만 해서는 파일을 바꾸지 않음', '신규 필터' in io.open(p, encoding='utf-8').read())
        n = ev.normalize_flow({'id': f['id'], 'name': 'x', 'nodes': [{'id': 'n3', 'type': 'dedupe', 'name': '신규 필터'}], 'edges': []})
        check('붙여 넣은 옛 노드도 저장할 때 새 이름으로', n['nodes'][0]['name'] == '중복 제거', n['nodes'][0]['name'])
        check('노드 종류 이름표', [ev.FLOW_TYPES[t] for t in ('split', 'dedupe', 'save')] == ['항목 추출', '중복 제거', '저장'])
    finally:
        sc.close()


def test_feat5(tmp):
    print('--- 기능 보강: 참조 안 {}·날짜 식·요청 전 대기·커서 페이지 넘기기')
    import datetime
    bs = chr(92)
    R = ev._FREF_RE
    got = [m.group(1) for m in R.finditer('{{n1:body|re:(' + bs + 'd{4})}} {"a":{{n2:x}}} {{n1:x} y}} {{{n3:z}}}')]
    check('참조 안의 짝 맞는 {}(정규식 반복 횟수)·JSON 본문 속 참조', got == ['n1:body|re:(' + bs + 'd{4})', 'n2:x', 'n3:z'], got)
    check('참조 바꾸기는 예전 꼴 그대로(앞뒤 공백 무시)', R.sub(lambda m: '<%s>' % m.group(1), 'a{{ n1:x }}b{{n2:y}}c') == 'a<n1:x>b<n2:y>c')
    check('맨 끝 }} 앞의 역슬래시는 글자로', [m.group(1) for m in R.finditer('{{n1:x|replace:/:' + bs + '}}')] == ['n1:x|replace:/:' + bs])
    H = lambda hs: [tuple(x.split(': ', 1)) for x in hs]
    gs = [ev.guess_scheme(h, H(hs)) for h, hs in [('m.x', []), ('m.x:80', []), ('m.x', ['Referer: http://m.x/mail/list']),
          ('m.x', ['Origin: https://m.x']), ('m.x', ['Referer: http://other.y/']), ('m.x:8443', [])]]
    check('Burp 원문의 http/https 짐작: 포트 80·같은 호스트 Referer가 http면 http, 그 밖엔 https',
          gs == ['https', 'http', 'http', 'https', 'https', 'https'], gs)
    now = datetime.datetime(2026, 12, 8, 9, 5, 7)
    dv = [ev.date_value(x, now) for x in ('date', 'date-7d', 'date:%Y%m%d', 'date+1w:%Y.%m.%d', 'date-3h:%H:%M', 'n1:date', 'dated')]
    check('날짜 식: 기본·빼기·형식·주·시간, 날짜 식이 아니면 None',
          dv == ['2026-12-08', '2026-12-01', '20261208', '2026.12.15', '06:05', None, None], dv)

    box = FaultBox()
    httpd = start_fault_server(box)
    base = 'http://127.0.0.1:%d' % httpd.server_address[1]
    host = base.split('//', 1)[1]
    sc = Screen(os.path.join(tmp, 'feat5'))
    try:
        # 정규식 {}·날짜 식이 실제 요청 값으로, 요청 전 대기는 테스트 때도
        f = sc.call('/api/flow/new', {'name': '식 시험'})['flow']
        f['http'] = {'delay': 0, 'retries': 0}
        E1 = 'GET /echo?q=abc1234def HTTP/1.1\r\nHost: %s\r\nCookie: SID=abc\r\n\r\n' % host
        E2 = 'GET /echo?x=1&d=0 HTTP/1.1\r\nHost: %s\r\nCookie: SID=abc\r\n\r\n' % host
        f['nodes'] = [{'id': 'n1', 'type': 'request', 'name': 'a', 'x': 0, 'y': 0, 'raw': '', 'base': base, 'slots': {}},
                      {'id': 'n2', 'type': 'request', 'name': 'b', 'x': 300, 'y': 0, 'raw': '', 'base': base, 'slots': {}}]
        f['edges'] = [['n1', 'n2']]
        r1 = sc.call('/api/flow/read', {'flow': f, 'node': 'n1', 'raw': E1, 'base': base})
        f['nodes'][0]['raw'] = r1['raw']
        r2 = sc.call('/api/flow/read', {'flow': f, 'node': 'n2', 'raw': E2, 'base': base})
        nm = by_name(r2['slots'])
        f['nodes'][1].update(raw=r2['raw'], wait=0.6,
                             slots={nm['x']['code']: {'src': 'expr', 'expr': '{{n1:json:path|re:(' + bs + 'd{4})}}'},
                                    nm['d']['code']: {'src': 'expr', 'expr': '{{date-1d:%Y%m%d}}'}})
        f = sc.call('/api/flow/save', {'flow': f})['flow']
        t0 = time.time()
        t = sc.call('/api/flow/test', {'flow': f, 'upto': 'n2'})
        dt = time.time() - t0
        sm = t['samples'].get('n2') or {}
        path = json.loads(sm.get('text') or '{}').get('path', '') if not t.get('error') else t['error']
        want = (datetime.datetime.now() - datetime.timedelta(days=1)).strftime('%Y%m%d')
        check('참조 안 정규식 (d{4})가 값을 꺼내 요청에 넣음', 'x=1234' in path, path)
        check('날짜 식 {{date-1d:%Y%m%d}}가 요청에 들어감', ('d=' + want) in path, path)
        check('요청 전 대기 0.6초를 기다림(테스트 때도)', dt >= 0.6, dt)
        f['nodes'][1]['wait'] = 'abc'
        t = sc.call('/api/flow/test', {'flow': f, 'upto': 'n2'})
        check('대기 칸이 숫자가 아니면 알림', '이 요청 전 대기' in (t.get('error') or ''), t.get('error'))

        # 커서 페이지 넘기기: 응답의 paging.next를 다음 요청의 cursor에. 빈 값이면 목록 끝(확인 필요 아님)
        c = sc.call('/api/flow/new', {'name': '커서'})['flow']
        c['http'] = {'delay': 0, 'retries': 0}
        L = 'GET /clist?folder=INBOX&cursor=c0 HTTP/1.1\r\nHost: %s\r\nCookie: SID=abc\r\n\r\n' % host
        D = 'GET /dl?id=5 HTTP/1.1\r\nHost: %s\r\nCookie: SID=abc\r\n\r\n' % host
        c['nodes'] = [{'id': 'n1', 'type': 'request', 'name': '목록', 'x': 0, 'y': 100, 'raw': '', 'base': base, 'slots': {}},
                      {'id': 'n4', 'type': 'request', 'name': '다운로드', 'x': 800, 'y': 100, 'raw': '', 'base': base, 'slots': {}}]
        rl = sc.call('/api/flow/read', {'flow': c, 'node': 'n1', 'raw': L, 'base': base})
        ccode = by_name(rl['slots'])['cursor']['code']
        c['nodes'][0].update(raw=rl['raw'], slots={ccode: {'src': 'cursor', 'next': 'json:paging.next', 'first': ''}},
                             paging={'max': 50, 'known_pages': 2})
        rd = sc.call('/api/flow/read', {'flow': c, 'node': 'n4', 'raw': D, 'base': base})
        c['nodes'][1].update(raw=rd['raw'], slots={by_name(rd['slots'])['id']['code']: {'src': 'expr', 'expr': '{{n2:id}}'}})
        c['nodes'] += [{'id': 'n2', 'type': 'split', 'name': '항목', 'x': 300, 'y': 100, 'mode': 'json', 'path': 'items'},
                       {'id': 'n3', 'type': 'dedupe', 'name': '중복', 'x': 560, 'y': 100, 'key': '{{n2:id}}'},
                       {'id': 'n5', 'type': 'save', 'name': '저장', 'x': 1060, 'y': 100, 'as': 'eml', 'folder': 'cur'}]
        c['edges'] = [['n1', 'n2'], ['n2', 'n3'], ['n3', 'n4'], ['n4', 'n5']]
        c = sc.call('/api/flow/save', {'flow': c})['flow']
        t = sc.call('/api/flow/test', {'flow': c, 'upto': 'n1'})
        check('테스트: 다음 페이지 값을 보여 줌', (t['samples'].get('n1') or {}).get('next_page') == 'c10', t['samples'].get('n1', {}).get('next_page'))
        box.reset(tag='cur')
        log, st = run_log(sc, c['id'], 'full')
        curs = [urllib.parse.parse_qs(urllib.parse.urlsplit(p).query).get('cursor', [''])[0] for p in box.hits if p.startswith('/clist')]
        check('커서: c0 → c10 → c20 차례로 세 페이지', curs == ['c0', 'c10', 'c20'], curs)
        check('커서: 30통 모두 받고 확인 필요 없음', st['stats']['saved'] == 30 and st['state'] == 'done' and not st.get('need_full'),
              (st['stats'], st['state'], st.get('need_full'), st.get('message')))
        check('커서: 다음 값이 비면 목록 끝으로 봄(로그)', '다음 페이지 값이 없어 목록 끝' in log, log[-300:])
        c['nodes'][0]['slots'][ccode]['next'] = ''
        t = sc.call('/api/flow/test', {'flow': c, 'upto': 'n1'})
        check('커서 위치를 비우면 알림', '다음 페이지 값' in (t.get('error') or ''), t.get('error'))
    finally:
        sc.close()
        httpd.shutdown()
        httpd.server_close()


def test_pick(tmp):
    print('--- 행 골라 테스트·응답 종류(파일/본문)·저장 노드의 내보낼 폴더')
    body_of = lambda ct, data, hs=(): ev.body_kind(type('R', (), {'body': data, 'ctype': ct, 'headers': list(hs)})())
    kinds = [body_of('application/json', b'{"a":1}'), body_of('text/html', b'<html><body>x'), body_of('text/plain', b'hello'),
             body_of('message/rfc822', b'From: a@b.example\r\nSubject: s\r\nDate: Mon, 1 Dec 2026 09:00:00 +0900\r\n\r\nx'),
             body_of('application/pdf', b'%PDF-1.4'), body_of('text/plain', b'abc', [('Content-Disposition', 'attachment; filename="a.txt"')]),
             body_of('', b'MZ\x00\x00'), body_of('', b'[1,2]')]
    check('응답 종류: json·html·text·eml·file(형식)·file(첨부 헤더)·file(이진)·json(형식 없음)',
          kinds == ['json', 'html', 'text', 'eml', 'file', 'file', 'file', 'json'], kinds)
    box = FaultBox()
    httpd = start_fault_server(box)
    base = 'http://127.0.0.1:%d' % httpd.server_address[1]
    host = base.split('//', 1)[1]
    sc = Screen(os.path.join(tmp, 'pick'))
    try:
        f = fault_flow(sc, base, '행 고르기')
        t = sc.call('/api/flow/test', {'flow': f, 'upto': 'n4', 'pick': {'node': 'n2', 'index': 3}})
        n4 = t['samples'].get('n4') or {}
        check('고른 행(4번째, id 4)으로 다운로드 요청', not t.get('error') and '4' in (n4.get('used') or {}).values()
              and 'id=4' in (n4.get('url') or ''), (t.get('error'), n4.get('used'), n4.get('url')))
        check('항목 추출 결과에 고른 행 번호', t['samples']['n2'].get('picked') == 3, t['samples']['n2'].get('picked'))
        check('다운로드 응답 종류는 메일 원문', n4.get('body') == 'eml', n4.get('body'))
        check('다른 행은 다음 노드로 안 보냄(다운로드 1번)', sum(1 for p in box.hits if p.startswith('/dl')) == 1,
              [p for p in box.hits if p.startswith('/dl')])
        t = sc.call('/api/flow/test', {'flow': f, 'upto': 'n4'})
        check('행을 고르지 않으면 첫 행(picked 0)', t['samples']['n2'].get('picked') == 0
              and 'id=1' in (t['samples']['n4'].get('url') or ''), (t['samples']['n2'].get('picked'), t['samples']['n4'].get('url')))
        t = sc.call('/api/flow/test', {'flow': f, 'upto': 'n4', 'pick': {'node': 'n2', 'index': 10}})
        check('없는 행이면 알림', '11번째 행이 없습니다' in (t.get('error') or ''), t.get('error'))

        # 파일 응답: 종류·이름·내려받기, 저장 노드의 내보낼 폴더
        g = sc.call('/api/flow/new', {'name': '파일 받기'})['flow']
        g['http'] = {'delay': 0, 'retries': 0}
        L = 'GET /list?folder=INBOX&page=1 HTTP/1.1\r\nHost: %s\r\nCookie: SID=abc\r\n\r\n' % host
        D = 'GET /file?id=5 HTTP/1.1\r\nHost: %s\r\nCookie: SID=abc\r\n\r\n' % host
        g['nodes'] = [{'id': 'n1', 'type': 'request', 'name': '목록', 'x': 0, 'y': 100, 'raw': '', 'base': base, 'slots': {}},
                      {'id': 'n3', 'type': 'request', 'name': '파일', 'x': 600, 'y': 100, 'raw': '', 'base': base, 'slots': {}}]
        rl = sc.call('/api/flow/read', {'flow': g, 'node': 'n1', 'raw': L, 'base': base})
        g['nodes'][0].update(raw=rl['raw'], slots={})
        rd = sc.call('/api/flow/read', {'flow': g, 'node': 'n3', 'raw': D, 'base': base})
        g['nodes'][1].update(raw=rd['raw'], slots={by_name(rd['slots'])['id']['code']: {'src': 'expr', 'expr': '{{n2:id}}'}})
        out_dir = os.path.join(tmp, 'pick_out')
        g['nodes'] += [{'id': 'n2', 'type': 'split', 'name': '항목', 'x': 300, 'y': 100, 'mode': 'json', 'path': 'items'},
                       {'id': 'n5', 'type': 'dedupe', 'name': '중복', 'x': 450, 'y': 100, 'key': '{{n2:id}}'},
                       {'id': 'n4', 'type': 'save', 'name': '저장', 'x': 900, 'y': 100, 'as': 'file', 'folder': 'f',
                        'out_dir': out_dir.replace(os.sep, '/') + '/{{n2:id}}'}]
        g['edges'] = [['n1', 'n2'], ['n2', 'n5'], ['n5', 'n3'], ['n3', 'n4']]
        g = sc.call('/api/flow/save', {'flow': g})['flow']
        t = sc.call('/api/flow/test', {'flow': g, 'pick': {'node': 'n2', 'index': 1}})
        s3 = t['samples'].get('n3') or {}
        check('파일 응답: 종류 file·서버가 준 한글 이름·본문 글자는 비움', s3.get('body') == 'file' and s3.get('fname') == '보고서_2.pdf'
              and s3.get('text') == '' and s3.get('kept'), (t.get('error'), s3.get('body'), s3.get('fname'), s3.get('kept')))
        sc.conn.request('GET', '/api/flow/body?id=%s&node=n3' % g['id'], headers={'Host': '127.0.0.1:%d' % sc.port})
        r = sc.conn.getresponse()
        data, cd = r.read(), r.getheader('Content-Disposition') or ''
        check('테스트 응답 파일 내려받기(원본 그대로, 이름 유지)', r.status == 200 and data.endswith(b'file 2')
              and urllib.parse.quote('보고서_2.pdf') in cd, (r.status, data[-10:], cd))
        row = (t['samples'].get('n4') or {}).get('rows', [{}])[0]
        want = os.path.join(out_dir, '2', '보고서_2.pdf')
        check('저장 테스트: 내보낼 경로만 보여 주고 쓰지 않음', os.path.normpath(row.get('내보낼 파일', '').split('  (')[0]) == os.path.normpath(want)
              and not os.path.exists(want), (row.get('내보낼 파일'), want))
        box.reset()
        st = sc.run(g['id'], 'full')[1]
        files = sorted(os.listdir(out_dir)) if os.path.isdir(out_dir) else []
        check('실행: 항목마다 폴더에 서버가 준 이름으로 파일을 씀', st['stats']['saved'] == 10 and len(files) == 10
              and os.path.isfile(want) and open(want, 'rb').read().endswith(b'file 2'), (st['stats'], files[:3]))
        w = ev.write_unique(want, b'other')
        check('같은 이름에 다른 내용이면 "이름 (2)"로', w and w.endswith('보고서_2 (2).pdf') and ev.write_unique(want, open(want, 'rb').read()) is None, w)
    finally:
        sc.close()
        httpd.shutdown()
        httpd.server_close()


def main():
    tmp = tempfile.mkdtemp(prefix='evflow_')
    try:
        test_refs()
        test_json(tmp)
        test_html(tmp)
        test_file_save(tmp)
        test_migrate(tmp)
        test_branch(tmp)
        test_units()
        test_robust(tmp)
        test_robust2(tmp)
        test_stage1(tmp)
        test_stage2_units()
        test_stage2(tmp)
        test_stage3_units()
        test_stage3(tmp)
        test_review5(tmp)
        test_review6(tmp)
        test_rename3(tmp)
        test_feat5(tmp)
        test_pick(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    ok = sum(RESULTS)
    print('\n=== %d개 중 %d개 통과' % (len(RESULTS), ok))
    return 0 if ok == len(RESULTS) else 1


if __name__ == '__main__':
    sys.exit(main())
