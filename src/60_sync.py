
# ---------------------------------------------------------------- 수집 작업

class _Stopped(Exception):
    pass


class Job(object):
    """뒤에서 도는 작업 하나(수집, 가져오기, 색인 다시 만들기)와 그 기록."""

    def __init__(self, app):
        self.app = app
        self.lock = threading.Lock()
        self.thread = None
        self.stop = threading.Event()
        self.lines = collections.deque(maxlen=4000)
        self.seq = 0
        self.state = 'idle'         # idle | running | done | stopped | error | expired
        self.kind = ''
        self.message = ''
        self.stats = {}
        self.echo = False

    def log(self, msg, level='info'):
        with self.lock:
            self.seq += 1
            self.lines.append((self.seq, time.strftime('%H:%M:%S'), level, msg))
        if self.echo:
            try:
                print(msg)
                sys.stdout.flush()
            except Exception:
                pass

    def running(self):
        return self.thread is not None and self.thread.is_alive()

    def status(self, since=0):
        with self.lock:
            lines = [l for l in self.lines if l[0] > since]
            return {'state': self.state, 'kind': self.kind, 'message': self.message,
                    'stats': dict(self.stats), 'lines': lines, 'seq': self.seq,
                    'running': self.running()}

    def start(self, kind, fn, *args, **kw):
        if self.running():
            raise EVError('이미 다른 작업이 돌고 있습니다. 끝나거나 멈춘 뒤에 다시 하세요.')
        self.stop.clear()
        self.kind = kind
        self.state = 'running'
        self.message = ''
        self.stats = {}

        def runner():
            try:
                fn(*args, **kw)
                if self.state == 'running':
                    self.state = 'done'
            except _Stopped:
                self.state = 'stopped'
                self.message = '사용자가 멈췄습니다.'
                self.log('■ 멈춤', 'warn')
            except RunBusy as e:
                self.state = 'busy'         # 다른 곳에서 실행 중이라 건너뜀(로그는 이미 남김). 오류가 아니다
                self.message = str(e)
            except SessionExpired as e:
                self.app.session.dead = True
                self.state = 'expired'
                self.message = str(e)
                self.log('■ ' + str(e), 'err')
                self.log('  브라우저에서 다시 로그인한 뒤, Burp에서 그 서버로 가는 요청을 복사해 프로젝트 탭 아래 "세션"에 '
                         '붙여 넣고 다시 실행하면 이어서 받습니다.', 'warn')
            except EVError as e:
                self.state = 'error'
                self.message = str(e)
                self.log('■ ' + str(e), 'err')
            except Exception as e:
                self.state = 'error'
                self.message = '예상하지 못한 오류: %s' % e
                self.log('■ 예상하지 못한 오류: %s' % e, 'err')
                self.log(traceback.format_exc(), 'err')

        self.thread = threading.Thread(target=runner, name='ev-job')
        self.thread.daemon = True
        self.thread.start()

    # ---- 수집

    def run_sync(self, folder_values=None, mode='quick', dry=False, max_new=0):
        app = self.app
        p = app.profile
        if not p:
            raise EVError('수집 규칙(프로파일)이 없습니다. 먼저 "조립" 탭에서 규칙을 만들어 저장하세요.')
        errs = validate_profile(p)
        if errs:
            raise EVError('프로파일에 문제가 있습니다: ' + ' / '.join(errs))
        if (p.get('session') or {}).get('needed', True) and not app.session.is_set():
            raise SessionExpired('세션이 없습니다. Burp에서 로그인된 요청을 복사해 "세션 붙여넣기"에 넣어 주세요.')
        store = app.store
        st = self.stats = {'pages': 0, 'listed': 0, 'known': 0, 'new': 0, 'dup': 0, 'failed': 0,
                           'pending': 0, 'bytes': 0}
        client = Client(p, app.session, log=self.log)
        client.prefetch()
        folders = [f for f in p.get('folders') or []
                   if not folder_values or f.get('value', '') in folder_values]
        if not folders:
            raise EVError('받을 편지함이 선택되지 않았습니다.')
        lst = p['list']
        as_file = (p.get('download') or {}).get('save') == 'file'
        pg = lst.get('paging') or {}
        nxt = pg.get('next')
        max_pages = int(pg.get('max_pages') or 2000) if pg else 1
        self.log('수집 시작 — %s, 편지함 %d개' % (
            {'quick': '새 메일만(빠른 확인)', 'full': '전체 스캔'}.get(mode, mode) + (' · 받지 않고 세기만' if dry else ''),
            len(folders)))
        fails_in_row = 0
        for f in folders:
            fv = f.get('value', '')
            fname = f.get('name') or fv or '기본'
            self.log('▶ 편지함 "%s"' % fname)
            page_vars = paging_values(p, 0)
            prev_sig, known_pages = None, 0
            for n in range(max_pages):
                if self.stop.is_set():
                    raise _Stopped()
                if not nxt:
                    page_vars = paging_values(p, n)
                items, resp = client.fetch_list(fv, page_vars)
                st['pages'] += 1
                if not items:
                    if n == 0:
                        self.log('  목록이 0건입니다. 메일이 있는 편지함이라면 "목록 시험"으로 규칙을 확인하세요.', 'warn')
                    break
                keys = [item_key(p, it, fv) for it in items]
                sig = tuple(keys)
                if sig == prev_sig:
                    break               # 끝을 넘겨도 마지막 쪽을 되풀이해 주는 서버
                prev_sig = sig
                known = store.known(keys)
                skip = store.given_up(keys)
                todo = [(k, it) for k, it in zip(keys, items) if k not in known and k not in skip]
                st['listed'] += len(items)
                st['known'] += len(known)
                self.log('  %d쪽: %d건 중 새로 받을 것 %d건%s' % (
                    n + 1, len(items), len(todo), (' (실패 누적으로 건너뜀 %d건)' % len(skip)) if skip else ''))
                if dry:
                    st['pending'] += len(todo)
                    for k, it in todo[:5]:
                        self.log('     · %s %s' % (it.get('date', ''), it.get('subject') or ('id=' + it.get('id', ''))))
                else:
                    for k, it in todo:
                        if self.stop.is_set():
                            raise _Stopped()
                        try:
                            data, dresp = client.download(it, fv)
                            if as_file:
                                _mid, is_new, info = store.add_file(data, folder=fname, rkey=k, rid=it.get('id'), meta=it,
                                                                    ctype=dresp.ctype, url=dresp.url)
                            else:
                                _mid, is_new, info = store.add_eml(data, folder=fname, rkey=k, rid=it.get('id'), meta=it)
                            st['bytes'] += len(data)
                            fails_in_row = 0
                            if is_new:
                                st['new'] += 1
                                self.log('    ✓ %s  %s  (%s)' % (
                                    info['date_local'], (info['subject'] or '(제목 없음)')[:60], human_size(len(data))))
                            else:
                                st['dup'] += 1
                                self.log('    = 이미 같은 메일이 있음 (id=%s)' % it.get('id', ''))
                        except SessionExpired:
                            raise
                        except EVError as e:
                            st['failed'] += 1
                            fails_in_row += 1
                            store.mark_error(k, fname, it.get('id'), it, str(e))
                            self.log('    ✗ 실패 id=%s: %s' % (it.get('id', ''), e), 'err')
                            if fails_in_row >= 5:
                                raise EVError('연달아 5건이 실패해서 멈췄습니다. "다운로드 시험"으로 규칙을 확인하세요.')
                        if max_new and st['new'] >= max_new:
                            self.log('정해 둔 개수(%d통)만큼 받아서 멈춥니다.' % max_new)
                            self._finish(st, dry)
                            return
                known_pages = known_pages + 1 if not todo else 0
                if mode == 'quick' and known_pages >= 2:
                    self.log('  이미 받은 메일만 2쪽 연달아 나와서 이 편지함은 여기까지 봅니다.')
                    break
                if not pg:
                    break
                if nxt:
                    val = extract_value(nxt, resp.text(), resp.headers)
                    if not val:
                        break
                    page_vars = dict(page_vars)
                    page_vars[nxt.get('var', 'cursor')] = val
        self._finish(st, dry)

    def _finish(self, st, dry):
        self.app.store.kv_set('last_sync', now_str())
        if dry:
            self.message = '아직 안 받은 메일 %d통 (목록 %d건 확인)' % (st['pending'], st['listed'])
        else:
            self.message = '새로 받음 %d통 · 이미 있음 %d건 · 실패 %d건 (목록 %d건 확인, %s)' % (
                st['new'], st['known'] + st['dup'], st['failed'], st['listed'], human_size(st['bytes']))
        self.log('● 끝 — ' + self.message, 'ok')
        # 세션 저장을 켜 둔 경우, 받는 동안 서버가 바꿔 준 쿠키까지 담아 다시 저장해 둔다
        if self.app.session_saved() and self.app.session.is_set() and not self.app.session.dead:
            try:
                self.app.save_session()
            except (EVError, IOError, OSError):
                pass

    # ---- 그 밖의 작업

    def run_import(self, path):
        self.log('eml 가져오기: %s' % path)
        r = self.app.store.import_dir(path, log=self.log, stop=self.stop)
        self.message = '새로 %d통, 이미 있던 것 %d통' % (r['added'], r['dup'])

    def run_reindex(self):
        self.log('색인 다시 만들기 시작')
        r = self.app.store.reindex(log=self.log, stop=self.stop)
        self.message = '%d통 갱신' % r['done']


class App(object):
    """프로그램 전체 상태."""

    def __init__(self, data_dir):
        self.data_dir = os.path.abspath(data_dir)
        if not os.path.isdir(self.data_dir):
            os.makedirs(self.data_dir)
        self.store = Store(self.data_dir)
        self.session = Session()
        self.profile = None
        self.profile_error = ''
        self.capture = []
        self.capture_name = ''
        self.capture_added = 0
        self.analysis = None
        self.build_resp = None      # 조립 화면에서 마지막으로 받은 목록 응답(Exch)
        self.build_info = {}
        self.job = Job(self)
        self.session_note = ''
        self.session_encrypted = False
        self.load_profile()
        self.load_saved_session()
        self.flows = FlowBook(self)
        self.flows.migrate_profile()

    @property
    def profile_path(self):
        return os.path.join(self.data_dir, 'profile.json')

    # ---- 세션 저장(사용자가 켰을 때만). 파일이 있으면 '저장 켬'이다.

    @property
    def session_path(self):
        return os.path.join(self.data_dir, 'session.dat')

    def session_saved(self):
        return os.path.isfile(self.session_path)

    def save_session(self):
        if not self.session.is_set():
            raise EVError('저장할 세션이 없습니다.')
        data, enc = pack_session(self.session.export_state())
        tmp = self.session_path + '.tmp'
        with open(tmp, 'wb') as f:
            f.write(data)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.session_path)
        self.session_encrypted = enc
        self.session_note = ''

    def load_saved_session(self):
        """저장해 둔 세션이 있으면 불러온다. 불러왔으면 True."""
        self.session_note = ''
        if not self.session_saved():
            return False
        try:
            with open(self.session_path, 'rb') as f:
                data = f.read()
            self.session.import_state(unpack_session(data))
            self.session_encrypted = data.startswith(SESSION_FILE_MAGIC + b'dpapi')
            return self.session.is_set()
        except (EVError, IOError, OSError) as e:
            self.session_note = str(e)
            return False

    def forget_session(self):
        try:
            os.remove(self.session_path)
        except OSError:
            pass
        self.session_note = ''

    def session_summary(self):
        s = self.session.summary()
        s['saved'] = self.session_saved()
        s['encrypted'] = bool(s['saved'] and self.session_encrypted)
        s['note'] = self.session_note
        return s

    def load_profile(self):
        self.profile = None
        self.profile_error = ''
        if os.path.isfile(self.profile_path):
            try:
                with open(self.profile_path, 'r', encoding='utf-8') as f:
                    self.profile = json.load(f, object_pairs_hook=OrderedDict)
            except Exception as e:
                self.profile_error = 'profile.json을 읽지 못했습니다: %s' % e

    def profile_text(self):
        if self.profile is None:
            return ''
        return json.dumps(self.profile, ensure_ascii=False, indent=2)

    def save_profile_text(self, text):
        try:
            p = json.loads(text, object_pairs_hook=OrderedDict)
        except Exception as e:
            raise EVError('JSON 문법 오류: %s' % e)
        errs = validate_profile(p)
        if errs:
            raise EVError('저장하지 않았습니다 — ' + ' / '.join(errs))
        tmp = self.profile_path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            f.write(json.dumps(p, ensure_ascii=False, indent=2))
        os.replace(tmp, self.profile_path)
        self.profile = p
        self.profile_error = ''
        return p

    def load_capture_bytes(self, data, name='', append=False):
        """캡처 파일을 읽는다. append면 지금 캡처 뒤에 이어 붙인다(목록 먼저, 다운로드는 나중에)."""
        exs = load_capture(data)
        if append and self.capture:
            def sig(e):
                return (e.method, e.url, e.req_body, e.status, len(e.res_body))
            have = set(sig(e) for e in self.capture)
            nxt = max(e.idx for e in self.capture) + 1
            added = 0
            for e in exs:
                if sig(e) in have:      # 같은 줄을 두 번 저장해 넣은 것은 건너뛴다
                    continue
                have.add(sig(e))
                e.idx = nxt + added
                added += 1
                self.capture.append(e)
            if name and name not in self.capture_name.split(' + '):
                self.capture_name = (self.capture_name + ' + ' + name) if self.capture_name else name
            self.capture_added = added
        else:
            self.capture = exs
            self.capture_name = name
            self.capture_added = len(exs)
        self.analysis = None
        return self.capture

    def clear_capture(self):
        self.capture = []
        self.capture_name = ''
        self.capture_added = 0
        self.analysis = None

    def analyze(self, dl_idx=None, list_idx=None, id_field=None, key_slot=None):
        """캡처를 분석한다. 다 갖춰지지 않았어도 되는 데까지 만들어 돌려준다(res['complete'], res['stages'])."""
        if not self.capture:
            raise EVError('먼저 캡처 파일을 불러오세요.')
        res = Analyzer(self.capture).run(dl_idx, list_idx, id_field or None, key_slot or None)
        self.analysis = res
        by_idx = dict((e.idx, e) for e in self.capture)
        for i in res.get('session_exs') or []:      # 캡처에 든 로그인 상태를 그대로 빌려 쓴다
            if i in by_idx:
                self.session.load_exchange(by_idx[i])
        return res

    def test_list(self, profile, folder_value, page_no):
        client = Client(profile, self.session)
        client.delay = 0
        client.prefetch()
        pv = paging_values(profile, max(0, int(page_no) - 1))
        items, resp = client.fetch_list(folder_value, pv)
        keys = [item_key(profile, it, folder_value) for it in items]
        known = self.store.known(keys)
        return {'count': len(items), 'status': resp.status, 'url': resp.url, 'page_vars': pv,
                'ctype': resp.ctype, 'known': len(known),
                'items': [dict(it, _key=k, _have=(k in known)) for it, k in list(zip(items, keys))[:200]]}

    def test_download(self, profile, folder_value, item):
        client = Client(profile, self.session)
        client.delay = 0
        client.prefetch()
        data, resp = client.download(item, folder_value)
        info = parse_eml(data)
        return {'size': len(data), 'status': resp.status, 'ctype': resp.ctype,
                'filename': cd_filename(resp.headers),
                'subject': info['subject'], 'sender': info['sender'], 'rcpt': info['rcpt'],
                'date': info['date_local'], 'body': info['body_text'][:300],
                'attachments': [a['filename'] for a in info['attachments'] if not a['inline']]}
