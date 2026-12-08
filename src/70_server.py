
# ---------------------------------------------------------------- 로컬 화면 서버 (127.0.0.1 전용)

def content_disposition(filename, inline=False):
    fallback = re.sub(r'[^A-Za-z0-9._-]', '_', filename) or 'file'
    return "%s; filename=\"%s\"; filename*=UTF-8''%s" % (
        'inline' if inline else 'attachment', fallback, urllib.parse.quote(filename, safe=''))


def mail_html_doc(info):
    """메일의 HTML 본문을 화면 안의 격리된 틀(iframe)에 넣을 문서로 만든다."""
    body = info.get('body_html') or ''
    cid_map = {}
    for a in info.get('attachments') or []:
        if a.get('cid') and a.get('data') is not None and a['size'] <= 4000000:
            cid_map[a['cid']] = a

    def rep(m):
        a = cid_map.get(urllib.parse.unquote(m.group(2)))
        if not a:
            return m.group(0)
        return '%sdata:%s;base64,%s' % (m.group(1), a['ctype'], base64.b64encode(a['data']).decode('ascii'))

    body = re.sub(r'''(src\s*=\s*["']?)cid:([^"'\s>]+)''', rep, body, flags=re.I)
    return ('<!doctype html><html><head><meta charset="utf-8"><base target="_blank">'
            '<style>body{font-family:"Malgun Gothic","맑은 고딕",sans-serif;font-size:14px;line-height:1.55;'
            'margin:14px;word-break:break-word;color:#1f2933;background:#fff}img{max-width:100%;height:auto}'
            'table{max-width:100%}pre{white-space:pre-wrap}</style></head><body>' + body + '</body></html>')


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = 'emlvault/' + VERSION
    protocol_version = 'HTTP/1.1'
    app = None
    port = 0
    _raw = None         # 이번 요청에서 읽어 둔 본문(없으면 None)

    def log_message(self, fmt, *args):
        pass

    # ---- 보내기

    def _send(self, code, body, ctype='application/json; charset=utf-8', extra=None):
        if isinstance(body, str):
            body = body.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _host_ok(self):
        host = (self.headers.get('Host') or '').lower()
        return host in ('127.0.0.1:%d' % self.port, 'localhost:%d' % self.port)

    def _content_length(self):
        try:
            return max(0, int(self.headers.get('Content-Length') or 0))
        except ValueError:
            return 0

    def _body(self):
        if self._raw is None:
            n = self._content_length()
            if n > 800 * 1024 * 1024:
                raise EVError('파일이 너무 큽니다(800MB 초과). 캡처를 나눠서 저장해 주세요.')
            self._raw = self.rfile.read(n) if n else b''
        return self._raw

    def _drain(self):
        """처리기가 읽지 않은 요청 본문을 치운다.

        연결을 계속 쓰는(keep-alive) 동안 본문이 남아 있으면 다음 요청의 첫 줄에 섞여 들어가
        그 요청이 깨진다. 작으면 읽어 버리고, 크면 연결을 끊는다.
        """
        if self._raw is not None:
            return
        n = self._content_length()
        if not n:
            return
        if n <= 1024 * 1024:
            try:
                self._raw = self.rfile.read(n)
                return
            except Exception:
                pass
        self.close_connection = True

    def _json_body(self):
        raw = self._body()
        if not raw:
            return {}
        try:
            return json.loads(raw.decode('utf-8'))
        except Exception:
            raise EVError('요청 본문이 JSON이 아닙니다.')

    def _dispatch(self, method):
        self._raw = None
        try:
            self._dispatch_inner(method)
        finally:
            self._drain()

    def _dispatch_inner(self, method):
        try:
            if not self._host_ok():
                return self._send(403, 'forbidden', 'text/plain')
            u = urllib.parse.urlsplit(self.path)
            q = urllib.parse.parse_qs(u.query, keep_blank_values=True)
            if method == 'POST' and self.headers.get('X-EV') != '1':
                return self._send(403, 'forbidden', 'text/plain')
            name = 'h_%s_%s' % (method, re.sub(r'[^a-z0-9]+', '_', u.path.strip('/').lower()) or 'root')
            fn = getattr(self, name, None)
            if fn is None:
                return self._send(404, 'not found', 'text/plain')
            out = fn(q)
            if out is not None:
                self._json(out)
        except SessionExpired as e:
            self.app.session.dead = True
            self._json({'error': str(e), 'expired': True}, 400)
        except EVError as e:
            self._json({'error': str(e)}, 400)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as e:
            try:
                self._json({'error': '프로그램 오류: %s' % e, 'trace': traceback.format_exc()}, 500)
            except Exception:
                pass

    def do_GET(self):
        self._dispatch('GET')

    def do_POST(self):
        self._dispatch('POST')

    @staticmethod
    def _q(q, name, default=''):
        v = q.get(name)
        return v[0] if v else default

    # ---- 화면

    def h_GET_root(self, q):
        self._send(200, UI_HTML, 'text/html; charset=utf-8', {
            'Content-Security-Policy': "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                       "script-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-src 'self'"})

    def h_GET_favicon_ico(self, q):
        self._send(204, b'', 'image/x-icon')

    def h_GET_api_state(self, q):
        app = self.app
        p = app.profile or {}
        return {'version': VERSION, 'data_dir': app.data_dir, 'fts': app.store.fts,
                'profile': bool(app.profile), 'profile_error': app.profile_error,
                'profile_name': p.get('name', ''), 'base_url': p.get('base_url', ''),
                'folders': p.get('folders') or [],
                'session_needed': bool((p.get('session') or {}).get('needed', True)) if app.profile else True,
                'session': app.session_summary(), 'stats': app.store.stats(),
                'capture': {'count': len(app.capture), 'name': app.capture_name},
                'job': {'state': app.job.state, 'running': app.job.running(), 'kind': app.job.kind},
                'last_sync': app.store.kv_get('last_sync'),
                'flows': [self._flow_summary(f) for f in app.flows.list()]}

    # ---- 캡처·분석

    def _capture_rows(self):
        out = []
        for ex in self.app.capture:
            if ex.is_static():
                continue
            d = ex.summary()
            d['eml'] = eml_kind(ex)
            d['json'] = ex.json() is not None
            out.append(d)
            if len(out) >= 3000:
                break
        return out

    def h_POST_api_capture_load(self, q):
        app = self.app
        if 'json' in (self.headers.get('Content-Type') or ''):
            path = (self._json_body().get('path') or '').strip().strip('"')
            if not os.path.isfile(path):
                raise EVError('파일이 없습니다: %s' % path)
            with open(path, 'rb') as f:
                data = f.read()
            name = os.path.basename(path)
        else:
            data = self._body()
            name = urllib.parse.unquote(self.headers.get('X-Name') or '')
        append = self._q(q, 'append', '') == '1' and bool(app.capture)
        app.load_capture_bytes(data, name, append=append)
        return {'count': len(app.capture), 'name': app.capture_name, 'rows': self._capture_rows(),
                'appended': append, 'added': app.capture_added}

    def h_GET_api_capture(self, q):
        return {'count': len(self.app.capture), 'name': self.app.capture_name, 'rows': self._capture_rows()}

    def h_POST_api_capture_clear(self, q):
        self.app.clear_capture()
        return {'count': 0, 'name': '', 'rows': []}

    def h_POST_api_capture_analyze(self, q):
        b = self._json_body()
        res = self.app.analyze(b.get('download_idx') or None, b.get('list_idx'),
                               b.get('id_field'), b.get('key_slot'))
        p = res['profile']
        return {'profile_text': json.dumps(p, ensure_ascii=False, indent=2) if p else '',
                'report': res['report'], 'stages': res['stages'], 'complete': res['complete'],
                'linked': res['linked'],
                'list_idx': res['list_idx'], 'download_idx': res['download_idx'],
                'session': self.app.session_summary()}

    # ---- 조립(직접 만들기)

    def _absorb_login(self, ex):
        """붙여 넣은 요청에 로그인 쿠키가 있으면 그것을 세션으로 쓴다."""
        if not has_login(ex):
            return False
        app = self.app
        app.session.load_exchange(ex)
        if app.session_saved():
            app.save_session()
        return True

    def h_POST_api_build_read(self, q):
        b = self._json_body()
        kind = 'download' if b.get('kind') == 'download' else 'list'
        ex = exch_from_text(b.get('text') or '', (b.get('base') or '').strip() if kind == 'list' else '')
        used = self._absorb_login(ex)
        d = describe_request(ex, kind, self.app.build_resp if kind == 'download' else None,
                             b.get('parse') or None, b.get('folder') or '')
        d['session_used'] = used
        d['session'] = self.app.session_summary()
        return d

    def h_POST_api_build_list(self, q):
        b = self._json_body()
        app = self.app
        folder = b.get('folder') or ''
        if not b.get('cached') or app.build_resp is None:
            spec = dict(b.get('spec') or {})
            spec['parse'] = spec['download'] = None
            p, L, _D = build_profile(spec)
            client = Client(p, app.session)
            client.delay = 0
            client.retries = 0
            pv = paging_values(p, max(0, int(b.get('page') or 1) - 1))
            vars_ = {'folder': folder}
            vars_.update(pv)
            resp = client.send(p['list']['request'], vars_)
            app.build_resp = resp_to_exch(L, resp)
            warn = client.diagnose(resp)
            if not warn and resp.status >= 400:
                warn = '서버가 HTTP %d로 답했습니다. 응답 보기에서 까닭을 확인하세요.' % resp.status
            app.build_info = {'warn': warn, 'page_vars': pv}
        ex = app.build_resp
        out = {'status': ex.status, 'ctype': ex.res_ctype, 'size': len(ex.res_body), 'url': ex.url,
               'text': ex.text()[:30000], 'warn': app.build_info.get('warn', ''),
               'page_vars': app.build_info.get('page_vars')}
        out.update(describe_list_response(ex))
        choice = b.get('choice')
        if choice and choice.get('type') == 'say':
            # 키를 글로 적은 것: 응답에 있는 필드 이름·값과 맞춰 본 뒤 평소처럼 고른 것으로 바꾼다
            said = choice_from_words(ex, choice.get('text') or '', out)
            choice = said.pop('choice')
            out['said'] = said
        if choice:
            rule = make_rule(ex, choice)
            out['note'] = rule.pop('_note', '')
            out['choice'] = (OrderedDict([('type', 'json'), ('items', rule.get('items') or ''), ('id', rule['fields']['id'])])
                             if rule['type'] == 'json' else OrderedDict([('type', 'regex'), ('id', rule['fields']['id'])]))
            items = parse_items(rule, ex.text(), {'folder': folder}, app.session)
            ids = [it.get('id') for it in items]
            # 모은 키를 보관함과 견줘, 어디까지 받았는지 보여 준다(수집할 때 쓰는 것과 같은 키)
            spec = dict(b.get('spec') or {})
            spec['parse'], spec['download'] = rule, None
            try:
                pk = build_profile(spec)[0]
            except EVError:
                pk = {'key': '{{id}}'}
            keys = [item_key(pk, it, folder) for it in items]
            known = app.store.known(keys)
            items = [dict(it, _have=(k in known)) for it, k in zip(items, keys)]
            out.update(rule=rule, items=items[:50], count=len(items), dup=len(ids) - len(set(ids)),
                       known=len(known))
        return out

    def h_POST_api_build_download(self, q):
        b = self._json_body()
        app = self.app
        p, _L, _D = build_profile(b.get('spec') or {}, need_download=True)
        folder = b.get('folder') or ''
        item = b.get('item') or {}
        if app.build_resp is not None:
            # 다운로드에 쓰려고 새로 더한 필드까지 담기도록 받아 둔 목록 응답에서 같은 메일을 다시 꺼낸다
            try:
                items = parse_items(p['list']['parse'], app.build_resp.text(), {'folder': folder}, app.session)
            except EVError:
                items = []
            same = [it for it in items if it.get('id') == item.get('id')]
            item = same[0] if same else (items[0] if items else item)
        vars_ = dict(item)
        vars_['folder'] = folder
        try:
            url = render_tpl(p['download']['steps'][-1]['request'].get('url') or '', vars_, app.session)
        except EVError:
            url = ''
        if url and not re.match(r'^https?://', url):
            url = p['base_url'].rstrip('/') + (url if url.startswith('/') else '/' + url)
        client = Client(p, app.session)
        client.delay = 0
        client.retries = 0
        save = p['download'].get('save') or 'eml'
        try:
            data, resp = client.download(item, folder)
        except EVError as e:
            if save == 'eml' and str(e).startswith('내려받은 것이 메일 원문이 아닙니다'):
                raise FetchError(str(e) + '\n메일이 아닌 응답(HTML·JSON·파일)을 그대로 모으려면 블록 3의 "받은 것 저장"을 '
                                 '"응답 그대로(파일)"로 바꾸고 다시 받아 보세요.')
            if save == 'eml' and '다른 서버(' in str(e):
                raise type(e)(str(e) + '\n로그인이 풀린 게 아니라 파일 서버·CDN으로 넘기는 사이트라면, 블록 3의 "받은 것 저장"을 '
                              '"응답 그대로(파일)"로 바꾸세요. 그때는 쿠키를 빼고 따라갑니다(로그인 주소처럼 보이면 따라가지 않음).')
            raise
        if save == 'file' and not looks_like_eml(data):
            info = file_info(data, resp.ctype, resp.url, item)
            return {'save': 'file', 'size': len(data), 'status': resp.status, 'url': url, 'final_url': resp.url,
                    'ctype': resp.ctype, 'ext': file_ext(resp.ctype, resp.url, data),
                    'subject': info['subject'], 'sender': info['sender'], 'date': info['date_local'],
                    'preview': re.sub(r'\s+', ' ', info['body_text'])[:300], 'attachments': []}
        info = parse_eml(data)
        return {'save': save, 'size': len(data), 'status': resp.status, 'url': url, 'final_url': resp.url,
                'ctype': resp.ctype, 'ext': '.eml', 'subject': info['subject'], 'sender': info['sender'], 'date': info['date_local'],
                'attachments': [a['filename'] for a in info['attachments'] if not a['inline']]}

    def h_POST_api_build_profile(self, q):
        p, _L, D = build_profile(self._json_body().get('spec') or {})
        return {'profile_text': json.dumps(p, ensure_ascii=False, indent=2), 'errors': validate_profile(p),
                'complete': D is not None}

    def h_GET_api_build_spec(self, q):
        return {'spec': (self.app.profile or {}).get('_build')}

    def h_GET_api_capture_view(self, q):
        i = int(self._q(q, 'i', '-1'))
        for ex in self.app.capture:
            if ex.idx == i:
                req = '%s %s\n%s\n\n%s' % (ex.method, ex.url,
                                           '\n'.join('%s: %s' % kv for kv in ex.req_headers), ex.req_text()[:6000])
                res = 'HTTP %s\n%s\n\n%s' % (ex.status, '\n'.join('%s: %s' % kv for kv in ex.res_headers),
                                             ex.text()[:12000])
                return {'request': req, 'response': res, 'size': len(ex.res_body)}
        raise EVError('그 번호의 요청이 없습니다.')

    def h_GET_api_structure(self, q):
        if not self.app.capture:
            raise EVError('먼저 캡처 파일을 불러오세요.')
        text = structure_report(self.app.capture, self.app.analysis)
        self._send(200, text, 'text/plain; charset=utf-8',
                   {'Content-Disposition': content_disposition('구조요약.txt')})

    # ---- 프로파일·세션·시험

    def h_GET_api_profile(self, q):
        return {'text': self.app.profile_text(), 'error': self.app.profile_error}

    def h_POST_api_profile(self, q):
        self.app.save_profile_text(self._json_body().get('text') or '')
        return {'ok': True}

    def h_POST_api_session(self, q):
        b = self._json_body()
        text = (b.get('text') or '').strip()
        app = self.app
        if text:
            app.session.load_text(text)
        elif not app.session.is_set():
            raise EVError('붙여 넣은 내용이 비어 있습니다.')
        # 글상자가 비어 있으면 지금 쓰는 세션은 그대로 두고 '저장'만 켜거나 끈다
        if b.get('remember'):
            app.save_session()
        else:
            app.forget_session()
        return app.session_summary()

    def h_POST_api_session_clear(self, q):
        self.app.session = Session()
        self.app.forget_session()
        return self.app.session_summary()

    def _profile_from(self, b, need_download=True):
        text = b.get('text')
        if text:
            try:
                p = json.loads(text, object_pairs_hook=OrderedDict)
            except Exception as e:
                raise EVError('프로파일 JSON 문법 오류: %s' % e)
        else:
            p = self.app.profile
        if not p:
            raise EVError('프로파일이 없습니다.')
        errs = validate_profile(p, need_download)
        if errs:
            raise EVError('프로파일에 문제가 있습니다: ' + ' / '.join(errs))
        return p

    def h_POST_api_test_list(self, q):
        b = self._json_body()       # 목록까지만 만들어진 프로파일로도 시험할 수 있다
        return self.app.test_list(self._profile_from(b, False), b.get('folder') or '', b.get('page') or 1)

    def h_POST_api_test_download(self, q):
        b = self._json_body()
        item = b.get('item') or {}
        item = dict((k, v) for k, v in item.items() if not k.startswith('_'))
        return self.app.test_download(self._profile_from(b), b.get('folder') or '', item)

    # ---- 작업

    def h_POST_api_job_sync(self, q):
        b = self._json_body()
        job = self.app.job
        job.start('sync', job.run_sync, b.get('folders') or None, b.get('mode') or 'quick',
                  bool(b.get('dry')), int(b.get('max_new') or 0))
        return {'ok': True}

    def h_POST_api_job_import(self, q):
        path = (self._json_body().get('path') or '').strip().strip('"')
        if not path:
            raise EVError('폴더 경로를 적어 주세요.')
        self.app.job.start('import', self.app.job.run_import, path)
        return {'ok': True}

    def h_POST_api_job_reindex(self, q):
        self.app.job.start('reindex', self.app.job.run_reindex)
        return {'ok': True}

    def h_POST_api_job_stop(self, q):
        self.app.job.stop.set()
        return {'ok': True}

    def h_GET_api_job(self, q):
        return self.app.job.status(int(self._q(q, 'since', '0') or 0))

    # ---- 프로젝트

    def _flow_summary(self, f):
        st = self.app.flows.state(f['id'])
        return OrderedDict([('id', f['id']), ('name', f['name']), ('nodes', len(f.get('nodes') or [])),
                            ('schedule', f.get('schedule')), ('state', st)])

    def h_GET_api_flows(self, q):
        fb = self.app.flows
        return {'flows': [self._flow_summary(f) for f in fb.list()],
                'job': {'state': self.app.job.state, 'running': self.app.job.running(), 'kind': self.app.job.kind}}

    def h_GET_api_flow(self, q):
        fb = self.app.flows
        f = fb.get(self._q(q, 'id'))
        return {'flow': f, 'state': fb.state(f['id']), 'samples': fb.samples.get(f['id']) or {},
                'session': fb.session_info(f['id']), 'task': schtasks_command(self.app, f),
                'types': FLOW_TYPES}

    def h_POST_api_flow_save(self, q):
        b = self._json_body()
        try:
            f = self.app.flows.save(b.get('flow') or {}, check=not b.get('force'), keep=bool(b.get('force')))
        except FlowConflict as e:
            cur = e.current
            return {'conflict': True, 'message': str(e), 'current': {'name': cur.get('name'), 'nodes': len(cur.get('nodes') or []),
                                                                     'rev': cur.get('rev')}}
        return {'flow': f, 'state': self.app.flows.state(f['id']), 'task': schtasks_command(self.app, f)}

    def h_GET_api_flow_versions(self, q):
        return {'versions': self.app.flows.versions(self._q(q, 'id'))}

    def h_POST_api_flow_restore(self, q):
        b = self._json_body()
        f = self.app.flows.restore(b.get('id') or '', b.get('t'))
        return {'flow': f}

    def h_POST_api_flow_new(self, q):
        b = self._json_body()
        fb = self.app.flows
        if b.get('copy'):
            src = fb.get(b['copy'])
            src = OrderedDict(src)
            src.pop('id', None)
            src.pop('key_prefix', None)
            src['name'] = (b.get('name') or src['name'] + ' 복제본')
            src['schedule'] = dict(src.get('schedule') or {}, on=False)
            f = fb.save(src)
            for host, s in list(fb.hosts(b['copy']).items()):     # 로그인 세션도 따라가야 바로 돌려 볼 수 있다
                if s.is_set():
                    fb.session(f['id'], host).import_state(s.export_state())
        else:
            f = fb.new((b.get('name') or '').strip() or '새 프로젝트')
        return {'flow': f}

    def h_POST_api_flow_delete(self, q):
        fid = self._json_body().get('id') or ''
        where = self.app.flows.delete(fid)
        return {'ok': True, 'moved_to': where}

    def h_POST_api_flow_read(self, q):
        b = self._json_body()
        return flow_read_request(self.app, b.get('flow') or {}, b.get('node') or '', b.get('raw') or '', b.get('base') or '')

    def h_POST_api_flow_test(self, q):
        b = self._json_body()
        return self.app.flows.test(b.get('flow') or {}, b.get('upto') or None, b.get('pick') or None)

    def h_GET_api_flow_body(self, q):
        data, name = self.app.flows.test_body(self._q(q, 'id'), self._q(q, 'node'))
        self._send(200, data, 'application/octet-stream',
                   {'Content-Disposition': content_disposition(safe_name(name, 150, 'response'))})

    def h_GET_api_flow_compare(self, q):
        return self.app.flows.compare(self._q(q, 'id'))

    def h_POST_api_flow_forget(self, q):
        b = self._json_body()
        n = self.app.flows.forget(b.get('id') or '', b.get('keys') or [])
        return {'reset': n}

    def h_POST_api_flow_derive(self, q):
        b = self._json_body()
        return flow_derive(self.app, b.get('flow') or {}, b.get('node') or '', b.get('values') or [], b.get('at'))

    def h_POST_api_flow_say(self, q):
        b = self._json_body()
        return flow_say(self.app, b.get('flow') or {}, b.get('node') or '', b.get('text') or '')

    def h_POST_api_flow_run(self, q):
        b = self._json_body()
        fb = self.app.flows
        f = fb.get(b.get('id') or '')
        mode = b.get('mode') or 'quick'
        self.app.job.start('flow', fb.run_job, f['id'], mode, int(b.get('max_new') or 0), '')
        return {'ok': True}

    def h_POST_api_flow_session(self, q):
        b = self._json_body()
        fb = self.app.flows
        fid = b.get('id') or ''
        fb.get(fid)
        host = ''
        if (b.get('text') or '').strip():
            host = fb.paste_session(fid, b['text'], b.get('host') or '')
        if 'remember' in b:
            if b['remember']:
                fb.save_sessions(fid)
            else:
                fb.forget_sessions(fid, keep_memory=True)
        out = fb.session_info(fid)
        out['host'] = host
        return out

    def h_POST_api_flow_session_env(self, q):
        fid = self._json_body().get('id') or ''
        fb = self.app.flows
        fb.get(fid)
        path, hosts = fb.env_write(fid)
        out = fb.session_info(fid)
        out.update(env_path=path, env_hosts=hosts)
        return out

    def h_POST_api_flow_session_ws(self, q):
        """'웹소켓에서 로그인 쿠키 받기' 설정을 저장하고(test면) 바로 받아 본다."""
        b = self._json_body()
        fb = self.app.flows
        fid = b.get('id') or ''
        flow = fb.get(fid)
        host = (b.get('host') or '').strip().lower()
        cfg = b.get('cfg') if isinstance(b.get('cfg'), dict) else None
        fb.ws.set(host, cfg if cfg and str(cfg.get('target') or '').strip() else None)
        if b.get('look') and cfg and str(cfg.get('target') or '').strip():
            # 접속 시험: 세션·마지막 결과는 건드리지 않고, 받은 메시지(가림)와 고를 값, 지금 추출 규칙 칸으로 되는지만
            look = OrderedDict([('at', now_str())])
            try:
                got = ws_look(cfg)
                look.update([('ok', True), ('msgs', [mask_text(x) for x in got[:10]]), ('fields', [ws_fields(x) for x in got[:10]]),
                             ('would', ws_try_make(cfg.get('make') or '', got))])
            except WsError as e:
                look.update([('ok', False), ('error', str(e)), ('msgs', []), ('fields', [])])
            out = fb.session_info(fid)
            out['ws_look'] = look
            return out
        res = None
        if b.get('test') and cfg and str(cfg.get('target') or '').strip():
            fb.ws_refresh(fid, flow=flow, hosts=[host], only_on=False)
            last = fb.ws.last.get(host) or {}
            res = dict((k, v) for k, v in last.items() if k != 't')
        out = fb.session_info(fid)
        out['ws_result'] = res
        return out

    def h_POST_api_flow_session_clear(self, q):
        fid = self._json_body().get('id') or ''
        self.app.flows.forget_sessions(fid)
        return self.app.flows.session_info(fid)

    def h_GET_api_errors(self, q):
        return {'rows': self.app.store.errors()}

    def h_POST_api_errors_retry(self, q):
        n, names = self.app.flows.allow_retry()
        return {'reset': n, 'flows': names}

    # ---- 검색·보기

    def h_GET_api_search(self, q):
        g = lambda k: self._q(q, k).strip()
        return self.app.store.search(
            q=g('q'), subject=g('subject'), frm=g('from'), to=g('to'), body=g('body'), attach=g('attach'),
            date_from=g('d1'), date_to=g('d2'), folder=g('folder'), has_attach=g('has') == '1',
            exact=g('exact') == '1', order='asc' if g('asc') == '1' else 'desc',
            limit=min(int(g('limit') or 50), 500), offset=int(g('offset') or 0))

    def _mail(self, q, payload=False):
        try:
            mid = int(self._q(q, 'id', '0'))
        except ValueError:
            mid = 0
        row = self.app.store.mail_row(mid)
        if not row:
            raise EVError('그 번호의 메일이 없습니다.')
        try:
            data = self.app.store.mail_bytes(row)
        except (IOError, OSError):
            raise EVError('eml 파일이 없습니다: %s' % row['path'])
        if not row['path'].lower().endswith('.eml'):
            # 응답 그대로 넣은 파일: 넣을 때 만든 색인 값으로 보여 준다
            return row, data, {'subject': row['subject'] or '', 'sender': row['sender'] or '', 'to': '', 'cc': '',
                               'bcc': '', 'message_id': '', 'body_text': row['body_text'] or '', 'body_html': '',
                               'attachments': []}
        return row, data, parse_eml(data, want_payload=payload)

    def h_GET_api_mail(self, q):
        row, data, info = self._mail(q)
        return {'id': row['id'], 'subject': info['subject'], 'sender': info['sender'], 'to': info['to'],
                'cc': info['cc'], 'bcc': info['bcc'], 'date': row['date_local'], 'folder': row['folder'],
                'size': row['size'], 'path': row['path'], 'message_id': info['message_id'],
                'has_html': bool(info['body_html']), 'body_text': info['body_text'][:500000],
                'is_eml': row['path'].lower().endswith('.eml'),
                'attachments': [dict(idx=a['idx'], filename=a['filename'], ctype=a['ctype'],
                                     size=a['size'], inline=a['inline']) for a in info['attachments']]}

    def h_GET_api_mail_html(self, q):
        row, data, info = self._mail(q, payload=True)
        img = "data: http: https:" if self._q(q, 'remote') == '1' else 'data:'
        self._send(200, mail_html_doc(info), 'text/html; charset=utf-8', {
            'Content-Security-Policy': "sandbox allow-popups allow-popups-to-escape-sandbox; default-src 'none'; "
                                       "img-src %s; style-src 'unsafe-inline'; font-src data:" % img})

    def h_GET_api_mail_att(self, q):
        row, data, info = self._mail(q, payload=True)
        idx = int(self._q(q, 'idx', '-1'))
        for a in info['attachments']:
            if a['idx'] == idx:
                return self._send(200, a['data'], 'application/octet-stream',
                                  {'Content-Disposition': content_disposition(safe_name(a['filename'], 150))})
        raise EVError('그 번호의 첨부가 없습니다.')

    def h_GET_api_mail_eml(self, q):
        row, data, info = self._mail(q)
        self._send(200, data, 'application/octet-stream',
                   {'Content-Disposition': content_disposition(os.path.basename(row['path']))})

    def h_POST_api_mail_open(self, q):
        b = self._json_body()
        row = self.app.store.mail_row(int(b.get('id') or 0))
        if not row:
            raise EVError('그 번호의 메일이 없습니다.')
        path = self.app.store.mail_path(row)
        if not os.path.isfile(path):
            raise EVError('eml 파일이 없습니다: %s' % row['path'])
        what = b.get('what')
        if what != 'folder' and os.path.splitext(path)[1].lower() not in SAFE_OPEN_EXTS:
            what = 'folder'     # 웹에서 받은 HTML·압축 파일 등은 바로 열지 않고 폴더에서 보여 준다
        try:
            if what == 'folder':
                if os.name == 'nt':
                    subprocess.Popen(['explorer', '/select,', path])
                else:
                    subprocess.Popen(['xdg-open', os.path.dirname(path)])
            elif os.name == 'nt':
                os.startfile(path)
            else:
                subprocess.Popen(['xdg-open', path])
        except Exception as e:
            raise EVError('열지 못했습니다: %s' % e)
        return {'ok': True, 'path': path}


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False


def serve_ui(app, port=8765, open_browser=True):
    last_err = None
    httpd = None
    for p in [port] + list(range(port + 1, port + 20)):
        try:
            handler = type('BoundHandler', (Handler,), {'app': app, 'port': p})
            httpd = _Server(('127.0.0.1', p), handler)
            port = p
            break
        except OSError as e:
            last_err = e
    if httpd is None:
        raise EVError('화면 서버를 열지 못했습니다: %s' % last_err)
    url = 'http://127.0.0.1:%d/' % port
    print('%s %s' % (APP_NAME, VERSION))
    print('  저장 위치: %s' % app.data_dir)
    print('  화면 주소: %s   (이 PC에서만 열립니다)' % url)
    print('  끝내려면 이 창에서 Ctrl+C')
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    app.flows.start_scheduler()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print('\n끝냅니다.')
    finally:
        app.job.stop.set()
        httpd.server_close()
        app.store.close()


UI_HTML = '__UI_HTML__'
