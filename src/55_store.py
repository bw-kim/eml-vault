
# ---------------------------------------------------------------- 보관함(파일 + 색인)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS mails(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  sha256 TEXT UNIQUE, path TEXT, size INTEGER,
  message_id TEXT, date_utc TEXT, date_local TEXT,
  from_name TEXT, from_addr TEXT, sender TEXT, rcpt TEXT, to_text TEXT, cc_text TEXT,
  subject TEXT, body_text TEXT, has_html INTEGER,
  attach_count INTEGER, attach_names TEXT, folder TEXT, fetched_at TEXT);
CREATE INDEX IF NOT EXISTS ix_mails_date ON mails(date_utc);
CREATE TABLE IF NOT EXISTS attachments(
  mail_id INTEGER, idx INTEGER, filename TEXT, ctype TEXT, size INTEGER, inline INTEGER);
CREATE INDEX IF NOT EXISTS ix_att_mail ON attachments(mail_id);
CREATE TABLE IF NOT EXISTS remote(
  rkey TEXT PRIMARY KEY, folder TEXT, rid TEXT, meta TEXT, status TEXT, mail_id INTEGER,
  error TEXT, tries INTEGER DEFAULT 0, first_seen TEXT, updated TEXT);
CREATE INDEX IF NOT EXISTS ix_remote_status ON remote(status);
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
"""

_FIELD_COLS = {'subject': ['subject'], 'from': ['sender'], 'to': ['rcpt'],
               'body': ['body_text'], 'attach': ['attach_names']}
_FTS_COL = {'subject': 'subject', 'from': 'sender', 'to': 'rcpt', 'body': 'body', 'attach': 'attach'}
_ALL_COLS = ['subject', 'sender', 'rcpt', 'body_text', 'attach_names']
GIVE_UP_TRIES = 5
SOFT_PER_TRY = 3        # 일시 오류(연결·5xx·429)는 이만큼 쌓여야 실패 1회
# 서버에서 받은 것이 아니라 파일로 들어온 메일에 붙이는 임시 편지함 이름.
# 나중에 서버 목록에서 같은 메일을 만나면 진짜 편지함 이름으로 바꾼다.
PLACEHOLDER_FOLDERS = ('직접 넣음', '가져오기')


def _like(term):
    return '%' + term.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'


def make_snippet(body, terms, width=150):
    body = body or ''
    low = body.lower()
    pos = -1
    for t in terms:
        p = low.find(t.lower())
        if p >= 0 and (pos < 0 or p < pos):
            pos = p
    start = max(0, pos - 40) if pos >= 0 else 0
    s = body[start:start + width]
    s = re.sub(r'\s+', ' ', s).strip()
    return ('… ' if start > 0 else '') + s + (' …' if start + width < len(body) else '')


# ---- 메일이 아닌 응답(HTML·JSON·파일)을 보관함에 넣을 때 ("응답 그대로" 저장 방식)

_EXT_OF_CTYPE = (('html', '.html'), ('json', '.json'), ('xml', '.xml'), ('pdf', '.pdf'), ('zip', '.zip'),
                 ('csv', '.csv'), ('png', '.png'), ('jpeg', '.jpg'), ('gif', '.gif'), ('text/', '.txt'))
# 웹에서 받은 파일에 붙여도 되는 확장자. 실행될 수 있는 것(.js .hta .exe .bat …)은 붙이지 않는다.
SAFE_FILE_EXTS = ('.html', '.htm', '.json', '.xml', '.txt', '.csv', '.tsv', '.md', '.log', '.patch', '.diff',
                  '.pdf', '.zip', '.7z', '.gz', '.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp',
                  '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx', '.hwp', '.hwpx', '.odt', '.rtf', '.mp3', '.mp4')
# "파일 열기"로 바로 열어도 되는 것(나머지는 폴더에서 보여 주기만 한다)
SAFE_OPEN_EXTS = ('.eml', '.json', '.txt', '.csv', '.tsv', '.md', '.log', '.patch', '.diff', '.pdf',
                  '.png', '.jpg', '.jpeg', '.gif', '.bmp')


def file_ext(ctype, url, data):
    """저장할 파일의 확장자: 주소 끝의 확장자, 없으면 Content-Type, 그것도 없으면 내용으로."""
    ext = os.path.splitext(urllib.parse.urlsplit(url or '').path)[1].lower()
    if ext in SAFE_FILE_EXTS:
        return ext
    ct = (ctype or '').lower()
    for k, e in _EXT_OF_CTYPE:
        if k in ct:
            return e
    head = (data or b'')[:200].lstrip()
    if head[:1] in (b'{', b'['):
        return '.json'
    if head[:1] == b'<':
        return '.html' if re.search(br'(?i)<html|<!doctype html|<body', data[:4000]) else '.xml'
    return '.bin'


def file_text(data, ctype=''):
    """저장한 응답을 검색·보기용 글자로. 글자가 아닌 파일이면 ''."""
    if not data or b'\x00' in data[:4000]:
        return ''
    m = re.search(r'charset=["\']?([\w.-]+)', ctype or '', re.I)
    cs = m.group(1) if m else None
    if not cs:
        mb = re.search(br'(?i)<meta[^>]+charset=["\']?([\w.-]+)', data[:4000])
        cs = mb.group(1).decode('ascii', 'ignore') if mb else None
    return decode_bytes(data, cs)


def _when(s):
    """목록 항목의 날짜 글자(ISO 8601·Date 헤더 꼴·유닉스 초) → (UTC, 이 PC 시각)."""
    s = (s or '').strip()
    if re.match(r'^1\d{9}(\.\d+)?$', s):
        dt = datetime.datetime.fromtimestamp(float(s), datetime.timezone.utc)
        return dt.strftime('%Y-%m-%d %H:%M:%S'), dt.astimezone().strftime('%Y-%m-%d %H:%M')
    m = re.match(r'^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}(?::\d{2})?)(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})$', s)
    if m:
        tz = m.group(3).replace('Z', '+00:00')
        if ':' not in tz:
            tz = tz[:3] + ':' + tz[3:]
        tm = m.group(2) if len(m.group(2)) == 8 else m.group(2) + ':00'
        try:
            dt = datetime.datetime.strptime(m.group(1) + ' ' + tm + tz.replace(':', ''), '%Y-%m-%d %H:%M:%S%z')
            return dt.astimezone(datetime.timezone.utc).strftime('%Y-%m-%d %H:%M:%S'), \
                dt.astimezone().strftime('%Y-%m-%d %H:%M')
        except ValueError:
            pass
    return parse_date(s)


def file_info(data, ctype, url, meta):
    """응답 하나를 색인에 넣을 정보로(메일의 parse_eml 결과와 같은 모양). 제목·작성자·날짜는 목록 항목에서."""
    meta = meta or {}
    text = file_text(data, ctype)
    is_html = 'html' in (ctype or '').lower() or bool(re.search(r'(?i)<html|<!doctype html', text[:3000]))
    title = ''
    if is_html:
        m = re.search(r'(?is)<title[^>]*>(.*?)</title>', text[:30000])
        title = html.unescape(re.sub(r'\s+', ' ', m.group(1))).strip() if m else ''
        body = html_to_text(text)
    else:
        body = text

    def pick(*names):
        for n in names:
            v = meta.get(n)
            if v not in (None, ''):
                return str(v)
        return ''

    u = urllib.parse.urlsplit(url or '')
    tail = urllib.parse.unquote(u.path.rstrip('/').rsplit('/', 1)[-1]) + ('?' + u.query if u.query else '')
    subject = pick('subject', 'title', 'name') or title or tail or '(제목 없음)'
    du, dl = _when(pick('date', 'created_at', 'updated_at', 'time'))
    who = pick('from', 'sender', 'author', 'user', 'by') or u.netloc
    return {'subject': subject[:300], 'from_name': who, 'from_addr': '', 'sender': who,
            'to': '', 'cc': '', 'bcc': '', 'rcpt': '', 'message_id': '',
            'date_utc': du, 'date_local': dl,
            'body_text': ('출처: %s\n\n' % url if url else '') + body, 'body_html': '', 'attachments': []}


class Store(object):
    """eml 파일과 검색 색인(SQLite)을 한 폴더에 보관한다."""

    def __init__(self, data_dir):
        self.dir = os.path.abspath(data_dir)
        self.eml_dir = os.path.join(self.dir, 'eml')
        if not os.path.isdir(self.eml_dir):
            os.makedirs(self.eml_dir)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(os.path.join(self.dir, 'mail.db'), check_same_thread=False, timeout=30)
        self.db.row_factory = sqlite3.Row
        try:
            self.db.execute('PRAGMA journal_mode=WAL')
            self.db.execute('PRAGMA synchronous=NORMAL')
        except sqlite3.Error:
            pass
        self.db.executescript(_SCHEMA)
        cols = [r[1] for r in self.db.execute('PRAGMA table_info(remote)')]
        if 'soft' not in cols:      # 예전 보관함: 일시 오류(연결·5xx) 횟수 칸을 더한다
            self.db.execute('ALTER TABLE remote ADD COLUMN soft INTEGER DEFAULT 0')
        self.fts = True
        try:
            self.db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS fts USING "
                            "fts5(subject, sender, rcpt, body, attach, tokenize='unicode61')")
        except sqlite3.Error:
            self.fts = False        # 이 파이썬의 SQLite에 FTS5가 없으면 LIKE 검색으로만 동작
        self.db.commit()

    def close(self):
        with self.lock:
            try:
                self.db.commit()
                self.db.close()
            except Exception:
                pass

    # ---- 받은 것 / 안 받은 것

    def _keys_where(self, keys, cond):
        out = set()
        keys = list(keys)
        with self.lock:
            for i in range(0, len(keys), 400):
                chunk = keys[i:i + 400]
                q = 'SELECT rkey FROM remote WHERE %s AND rkey IN (%s)' % (cond, ','.join('?' * len(chunk)))
                out.update(r[0] for r in self.db.execute(q, chunk))
        return out

    def known(self, keys):
        """이미 받은 것으로 기록된 열쇠들."""
        return self._keys_where(keys, "status='done'")

    def filtered(self, keys):
        """조건 분기 등으로 저장 노드까지 가지 않아 '제외됨'으로 기록된 열쇠들."""
        return self._keys_where(keys, "status='filtered'")

    def given_up(self, keys):
        """여러 번 실패해서 건너뛰는 열쇠들."""
        return self._keys_where(keys, "status='error' AND tries>=%d" % GIVE_UP_TRIES)

    def mark_error(self, rkey, folder, rid, meta, error, count=True, soft=False):
        """실패로 기록.

        count=False면 실패 횟수를 늘리지 않는다. soft=True(연결 끊김·서버 오류 같은 잠깐의 문제)면 따로 세어
        SOFT_PER_TRY번마다 실패 1회로 친다(늘 500을 주는 메일이 끝없이 재시도되지 않게).
        """
        now = now_str()
        inc = 1 if count else 0
        sinc = 1 if (soft and not count) else 0
        with self.lock:
            cur = self.db.execute('UPDATE remote SET status=?, error=?, tries=tries+?, soft=COALESCE(soft,0)+?, '
                                  'updated=? WHERE rkey=?', ('error', error[:500], inc, sinc, now, rkey))
            if cur.rowcount == 0:
                self.db.execute('INSERT INTO remote(rkey,folder,rid,meta,status,error,tries,soft,first_seen,updated) '
                                'VALUES(?,?,?,?,?,?,?,?,?,?)',
                                (rkey, folder, rid, json.dumps(meta or {}, ensure_ascii=False), 'error',
                                 error[:500], inc, sinc, now, now))
            if sinc:
                self.db.execute('UPDATE remote SET tries=tries+1, soft=0 WHERE rkey=? AND soft>=?', (rkey, SOFT_PER_TRY))
            self.db.commit()

    def bump_tries(self, keys):
        """미뤄 둔 실패(403 등)를 실패 횟수에 더한다. 실행이 세션 만료로 끝나지 않았을 때만 부른다."""
        with self.lock:
            for k in keys:
                self.db.execute("UPDATE remote SET tries=tries+1 WHERE rkey=? AND status='error'", (k,))
            self.db.commit()

    def retry_pending(self, prefix):
        """이 프로젝트에서 다시 시도할 실패 항목(포기 전)이 남아 있는지."""
        with self.lock:
            r = self.db.execute("SELECT 1 FROM remote WHERE status='error' AND tries<? AND substr(rkey,1,?)=? LIMIT 1",
                                (GIVE_UP_TRIES, len(prefix), prefix)).fetchone()
        return r is not None

    def mark_done(self, rkey, folder, rid, meta, status='done'):
        """저장하지 않고 '처리함'으로만 기록(프로젝트에 저장 노드가 없을 때 중복 제거 노드가 씀)."""
        now = now_str()
        with self.lock:
            cur = self.db.execute('UPDATE remote SET status=?, error=NULL, updated=? WHERE rkey=?', (status, now, rkey))
            if cur.rowcount == 0:
                self.db.execute('INSERT INTO remote(rkey,folder,rid,meta,status,tries,first_seen,updated) '
                                'VALUES(?,?,?,?,?,0,?,?)',
                                (rkey, folder, rid, json.dumps(meta or {}, ensure_ascii=False), status, now, now))
            self.db.commit()

    def mark_filtered(self, rkey, folder, rid, meta):
        """저장 노드까지 가지 않은 항목(조건 분기로 빠짐). '신규만 수집'은 건너뛰고 '전체 확인 후 수집'은 다시 판단한다."""
        self.mark_done(rkey, folder, rid, meta, status='filtered')

    def reset_keys(self, rkeys):
        """고른 키를 '미수집'(reset)으로 되돌린다. 행은 남겨 두고 상태만 바꾼다."""
        now, n = now_str(), 0
        rkeys = list(rkeys)
        with self.lock:
            for i in range(0, len(rkeys), 400):
                chunk = rkeys[i:i + 400]
                cur = self.db.execute("UPDATE remote SET status='reset', tries=0, soft=0, error=NULL, updated=? "
                                      'WHERE rkey IN (%s)' % ','.join('?' * len(chunk)), [now] + chunk)
                n += cur.rowcount
            self.db.commit()
        return n

    def count_prefix(self, prefix):
        """키가 prefix로 시작하는 수집 이력을 상태별로 센다({'done': 60, 'error': 2, …})."""
        with self.lock:
            rows = self.db.execute('SELECT status, COUNT(*) FROM remote WHERE substr(rkey, 1, ?) = ? GROUP BY status',
                                   (len(prefix), prefix)).fetchall()
        return dict((r[0], r[1]) for r in rows)

    def reset_errors(self):
        with self.lock:
            cur = self.db.execute("UPDATE remote SET tries=0, soft=0 WHERE status='error'")
            self.db.commit()
            return cur.rowcount

    def errors(self, limit=200):
        with self.lock:
            rows = self.db.execute("SELECT rkey,folder,rid,meta,error,tries,updated FROM remote "
                                   "WHERE status='error' ORDER BY updated DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    # ---- 저장

    def _save_file(self, data, info, sha, ext='.eml'):
        dl = info.get('date_local') or now_str()
        stamp = re.sub(r'[^0-9]', '', dl)[:12]
        name = '%s_%s_%s%s' % (stamp, safe_name(info.get('subject') or '제목없음', 50), sha[:8], ext)
        rel_dir = os.path.join(dl[:4] or '0000', dl[5:7] or '00')
        full_dir = os.path.join(self.eml_dir, rel_dir)
        if not os.path.isdir(full_dir):
            os.makedirs(full_dir)
        full = os.path.join(full_dir, name)
        tmp = full + '.part'
        with open(tmp, 'wb') as f:
            f.write(data)
        for i in range(4):          # 백신·DLP가 막 쓴 파일을 잠깐 붙잡고 있을 때가 있다
            try:
                os.replace(tmp, full)
                break
            except PermissionError:
                if i == 3:
                    raise
                time.sleep(0.2 * (i + 1))
        return (rel_dir + os.sep + name).replace('\\', '/')

    def _row_values(self, info):
        atts = [a for a in info['attachments'] if not a['inline']]
        return {
            'message_id': info['message_id'], 'date_utc': info['date_utc'], 'date_local': info['date_local'],
            'from_name': info['from_name'], 'from_addr': info['from_addr'], 'sender': info['sender'],
            'rcpt': info['rcpt'], 'to_text': info['to'], 'cc_text': info['cc'],
            'subject': info['subject'], 'body_text': info['body_text'][:2000000],
            'has_html': 1 if info['body_html'] else 0,
            'attach_count': len(atts), 'attach_names': '\n'.join(a['filename'] for a in atts),
        }

    def _index(self, mail_id, vals, info):
        self.db.execute('DELETE FROM attachments WHERE mail_id=?', (mail_id,))
        for a in info['attachments']:
            self.db.execute('INSERT INTO attachments(mail_id,idx,filename,ctype,size,inline) VALUES(?,?,?,?,?,?)',
                            (mail_id, a['idx'], a['filename'], a['ctype'], a['size'], a['inline']))
        if self.fts:
            self.db.execute('DELETE FROM fts WHERE rowid=?', (mail_id,))
            self.db.execute('INSERT INTO fts(rowid,subject,sender,rcpt,body,attach) VALUES(?,?,?,?,?,?)',
                            (mail_id, fts_text(vals['subject']), fts_text(vals['sender']), fts_text(vals['rcpt']),
                             fts_text(vals['body_text']), fts_text(vals['attach_names'])))

    def add_eml(self, data, folder='', rkey=None, rid=None, meta=None):
        """eml 하나를 보관함에 넣는다. 반환 (메일 번호, 새로 들어갔는지, 해석 정보)."""
        return self._add(data, folder, rkey, rid, meta, lambda: parse_eml(data), '.eml')

    def add_file(self, data, folder='', rkey=None, rid=None, meta=None, ctype='', url=''):
        """메일이 아닌 응답(HTML·JSON·파일)을 그대로 넣는다. 받은 것이 메일 원문이면 eml로 넣는다."""
        if looks_like_eml(data):
            return self.add_eml(data, folder, rkey, rid, meta)
        return self._add(data, folder, rkey, rid, meta, lambda: file_info(data, ctype, url, meta),
                         file_ext(ctype, url, data))

    def _add(self, data, folder, rkey, rid, meta, make_info, ext):
        sha = hashlib.sha256(data).hexdigest()
        now = now_str()
        info = None
        with self.lock:
            row = self.db.execute('SELECT id, folder FROM mails WHERE sha256=?', (sha,)).fetchone()
            if row:
                mail_id, is_new = row[0], False
                if rkey is not None and folder and (row[1] or '') in PLACEHOLDER_FOLDERS + ('',):
                    self.db.execute('UPDATE mails SET folder=? WHERE id=?', (folder, mail_id))
            else:
                info = make_info()
                if not info['date_utc']:
                    info['date_utc'] = datetime.datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
                    info['date_local'] = now[:16]
                path = self._save_file(data, info, sha, ext)
                vals = self._row_values(info)
                cols = ['sha256', 'path', 'size', 'folder', 'fetched_at'] + list(vals.keys())
                args = [sha, path, len(data), folder, now] + list(vals.values())
                cur = self.db.execute('INSERT INTO mails(%s) VALUES(%s)' % (','.join(cols), ','.join('?' * len(cols))),
                                      args)
                mail_id, is_new = cur.lastrowid, True
                self._index(mail_id, vals, info)
            if rkey is not None:
                cur = self.db.execute('UPDATE remote SET status=?, mail_id=?, error=NULL, updated=? WHERE rkey=?',
                                      ('done', mail_id, now, rkey))
                if cur.rowcount == 0:
                    self.db.execute('INSERT INTO remote(rkey,folder,rid,meta,status,mail_id,tries,first_seen,updated) '
                                    'VALUES(?,?,?,?,?,?,0,?,?)',
                                    (rkey, folder, rid, json.dumps(meta or {}, ensure_ascii=False), 'done',
                                     mail_id, now, now))
            self.db.commit()
        return mail_id, is_new, info

    # ---- 읽기

    def mail_row(self, mail_id):
        with self.lock:
            r = self.db.execute('SELECT * FROM mails WHERE id=?', (mail_id,)).fetchone()
        return dict(r) if r else None

    def mail_path(self, row):
        return os.path.join(self.eml_dir, row['path'].replace('/', os.sep))

    def mail_bytes(self, row):
        with open(self.mail_path(row), 'rb') as f:
            return f.read()

    def stats(self):
        with self.lock:
            c = self.db.execute('SELECT COUNT(*), COALESCE(SUM(size),0), MIN(date_local), MAX(date_local) '
                                'FROM mails').fetchone()
            folders = [dict(name=r[0] or '', count=r[1]) for r in self.db.execute(
                'SELECT folder, COUNT(*) FROM mails GROUP BY folder ORDER BY COUNT(*) DESC')]
            errs = self.db.execute("SELECT COUNT(*) FROM remote WHERE status='error'").fetchone()[0]
            done = self.db.execute("SELECT COUNT(*) FROM remote WHERE status='done'").fetchone()[0]
        return {'mails': c[0], 'bytes': c[1], 'first': (c[2] or '')[:10], 'last': (c[3] or '')[:10],
                'folders': folders, 'errors': errs, 'remote_done': done}

    def kv_get(self, k, default=''):
        with self.lock:
            r = self.db.execute('SELECT v FROM kv WHERE k=?', (k,)).fetchone()
        return r[0] if r else default

    def kv_set(self, k, v):
        with self.lock:
            self.db.execute('INSERT OR REPLACE INTO kv(k,v) VALUES(?,?)', (k, v))
            self.db.commit()

    # ---- 검색

    def search(self, q='', subject='', frm='', to='', body='', attach='', date_from='', date_to='',
               folder='', has_attach=False, exact=False, order='desc', limit=50, offset=0):
        where, args, pos_fts, hl = [], [], [], []

        def add(text, field):
            for term, neg in split_query(text):
                if not neg:
                    hl.append(term)
                phrase = None if (exact or not self.fts) else fts_phrase(term)
                if phrase is not None:
                    expr = '%s : %s' % (_FTS_COL[field], phrase) if field else phrase
                    if neg:
                        where.append('m.id NOT IN (SELECT rowid FROM fts WHERE fts MATCH ?)')
                        args.append(expr)
                    else:
                        pos_fts.append('(%s)' % expr)
                else:
                    cols = _FIELD_COLS[field] if field else _ALL_COLS
                    cond = '(' + ' OR '.join("m.%s LIKE ? ESCAPE '\\'" % c for c in cols) + ')'
                    where.append(('NOT ' if neg else '') + cond)
                    args.extend([_like(term)] * len(cols))

        add(q, None)
        add(subject, 'subject')
        add(frm, 'from')
        add(to, 'to')
        add(body, 'body')
        add(attach, 'attach')
        if pos_fts:
            where.append('m.id IN (SELECT rowid FROM fts WHERE fts MATCH ?)')
            args.append(' AND '.join(pos_fts))
        if date_from:
            where.append('substr(m.date_local,1,10) >= ?')
            args.append(date_from[:10])
        if date_to:
            where.append('substr(m.date_local,1,10) <= ?')
            args.append(date_to[:10])
        if folder:
            where.append('m.folder = ?')
            args.append(folder)
        if has_attach:
            where.append('m.attach_count > 0')
        wsql = (' WHERE ' + ' AND '.join(where)) if where else ''
        osql = ' ORDER BY m.date_utc %s, m.id %s' % (('ASC', 'ASC') if order == 'asc' else ('DESC', 'DESC'))
        with self.lock:
            total = self.db.execute('SELECT COUNT(*) FROM mails m' + wsql, args).fetchone()[0]
            rows = self.db.execute(
                'SELECT m.id, m.subject, m.from_name, m.from_addr, m.rcpt, m.date_local, m.attach_count, '
                'm.attach_names, m.folder, m.size, substr(m.body_text,1,100000) AS body '
                'FROM mails m' + wsql + osql + ' LIMIT ? OFFSET ?', args + [int(limit), int(offset)]).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d['snippet'] = make_snippet(d.pop('body'), hl)
            out.append(d)
        return {'total': total, 'rows': out, 'terms': hl, 'fts': self.fts}

    # ---- 관리

    def reindex(self, log=None, stop=None):
        """eml 파일을 다시 읽어 색인을 새로 만든다. 폴더에 직접 넣어 둔 eml도 거둬들인다."""
        log = log or (lambda m: None)
        with self.lock:
            rows = [dict(r) for r in self.db.execute('SELECT id, path FROM mails')]
        done = missing = 0
        seen_paths = set()
        for r in rows:
            if stop is not None and stop.is_set():
                break
            full = os.path.join(self.eml_dir, r['path'].replace('/', os.sep))
            seen_paths.add(os.path.normcase(os.path.abspath(full)))
            if not r['path'].lower().endswith('.eml'):
                continue        # 응답 그대로 넣은 파일: 넣을 때 만든 색인을 그대로 둔다
            try:
                with open(full, 'rb') as f:
                    data = f.read()
            except (IOError, OSError):
                missing += 1
                continue
            try:
                info = parse_eml(data)
            except Exception as e:
                log('  해석 실패: %s (%s)' % (r['path'], e))
                continue
            vals = self._row_values(info)
            if not vals['date_utc']:
                vals.pop('date_utc')
                vals.pop('date_local')
            with self.lock:
                self.db.execute('UPDATE mails SET %s WHERE id=?' % ','.join('%s=?' % k for k in vals),
                                list(vals.values()) + [r['id']])
                full_vals = self._row_values(info)
                self._index(r['id'], full_vals, info)
            done += 1
            if done % 200 == 0:
                with self.lock:
                    self.db.commit()
                log('  %d통 다시 색인함' % done)
        with self.lock:
            self.db.commit()
        added = 0
        for root, _dirs, files in os.walk(self.eml_dir):
            for fn in files:
                if not fn.lower().endswith('.eml'):
                    continue
                full = os.path.normcase(os.path.abspath(os.path.join(root, fn)))
                if full in seen_paths:
                    continue
                try:
                    with open(full, 'rb') as f:
                        data = f.read()
                    if looks_like_eml(data):
                        _id, is_new, _ = self.add_eml(data, folder=PLACEHOLDER_FOLDERS[0])
                        if is_new:
                            added += 1
                            # 보관함이 제 이름으로 다시 저장했으면 원래 파일은 지운다.
                            # 단, 같은 자리에 같은 이름으로 저장된 경우(색인만 잃었던 경우)는 그 파일이 곧 보관본이다.
                            saved = os.path.normcase(os.path.abspath(self.mail_path(self.mail_row(_id))))
                            if saved != full:
                                try:
                                    os.remove(full)
                                except OSError:
                                    pass
                except Exception as e:
                    log('  건너뜀: %s (%s)' % (fn, e))
        log('색인 다시 만들기 끝: %d통 갱신, 파일 없음 %d통, 새로 거둬들임 %d통' % (done, missing, added))
        return {'done': done, 'missing': missing, 'added': added}

    def import_dir(self, path, log=None, stop=None, folder=PLACEHOLDER_FOLDERS[1]):
        """다른 폴더에 있는 eml 파일들을 보관함으로 복사해 넣는다."""
        log = log or (lambda m: None)
        if not os.path.isdir(path):
            raise EVError('폴더가 없습니다: %s' % path)
        added = dup = bad = 0
        for root, _dirs, files in os.walk(path):
            for fn in files:
                if stop is not None and stop.is_set():
                    break
                if not fn.lower().endswith('.eml'):
                    continue
                try:
                    with open(os.path.join(root, fn), 'rb') as f:
                        data = f.read()
                    if not looks_like_eml(data):
                        bad += 1
                        continue
                    _id, is_new, _ = self.add_eml(data, folder=folder)
                    if is_new:
                        added += 1
                    else:
                        dup += 1
                    if (added + dup) % 200 == 0:
                        log('  %d통 처리함' % (added + dup))
                except Exception as e:
                    bad += 1
                    log('  건너뜀: %s (%s)' % (fn, e))
        log('가져오기 끝: 새로 %d통, 이미 있던 것 %d통, 메일이 아닌 파일 %d개' % (added, dup, bad))
        return {'added': added, 'dup': dup, 'bad': bad}
