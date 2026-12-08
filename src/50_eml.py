
# ---------------------------------------------------------------- eml 해석

_EW = re.compile(r'=\?([^?\s]+)\?([bBqQ])\?([^?\s]*)\?=')
_QHEX = re.compile(br'=([0-9A-Fa-f]{2})')


def fix_8bit(s):
    """인코딩 표시 없이 날것의 한글 바이트가 든 헤더를 되살린다."""
    if not s:
        return ''
    if not isinstance(s, str):
        s = str(s)
    if any('\udc80' <= c <= '\udcff' for c in s):
        try:
            return decode_bytes(s.encode('utf-8', 'surrogateescape'))
        except Exception:
            return s.encode('utf-8', 'replace').decode('utf-8', 'replace')
    return s


def decode_mime_words(s):
    """=?charset?B?...?= 꼴(RFC 2047)을 풀어 사람이 읽는 글자로.

    한글 메일러는 한 글자를 두 토막에 걸쳐 자르는 일이 흔해서, 문자셋이 같은
    이웃 토막은 바이트를 이어 붙인 다음에 한꺼번에 푼다.
    """
    s = fix_8bit(s)
    if '=?' not in s:
        return s
    out = []
    pos = 0
    pend_cs, pend = None, b''
    prev_ew = False

    def flush():
        if pend_cs is not None:
            out.append(decode_bytes(pend, pend_cs))

    for m in _EW.finditer(s):
        gap = s[pos:m.start()]
        cs = m.group(1).split('*')[0].lower()
        enc = m.group(2).lower()
        txt = m.group(3)
        try:
            if enc == 'b':
                raw = base64.b64decode(txt + '=' * (-len(txt) % 4))
            else:
                raw = _QHEX.sub(lambda mm: bytes([int(mm.group(1), 16)]),
                                txt.replace('_', ' ').encode('latin-1', 'replace'))
        except Exception:
            raw = None
        if raw is None:
            flush()
            pend_cs, pend = None, b''
            out.append(gap + m.group(0))
            prev_ew = False
        else:
            joinable = prev_ew and gap.strip() == ''
            if joinable and pend_cs == cs:
                pend += raw
            else:
                flush()
                if not joinable:
                    out.append(gap)
                pend_cs, pend = cs, raw
            prev_ew = True
        pos = m.end()
    flush()
    out.append(s[pos:])
    return ''.join(out)


def _unfold(v):
    return re.sub(r'\r?\n[ \t]+', ' ', v or '').strip()


def raw_headers(msg, name):
    """헤더 값을 날것 그대로(인코딩 풀기 전) 모두 돌려준다."""
    name = name.lower()
    out = []
    for k, v in msg.raw_items():
        if k.lower() == name:
            out.append(v if isinstance(v, str) else str(v))
    return out


def header_text(msg, name):
    vals = raw_headers(msg, name)
    return nfc(decode_mime_words(_unfold(vals[0]))) if vals else ''


def parse_addrs(msg, name):
    """주소 헤더 -> [(이름, 주소)]."""
    vals = [fix_8bit(_unfold(v)) for v in raw_headers(msg, name)]
    if not vals:
        return []
    try:
        try:
            pairs = email.utils.getaddresses(vals, strict=False)
        except TypeError:
            pairs = email.utils.getaddresses(vals)
    except Exception:
        pairs = []
    out = []
    for n, a in pairs:
        n = nfc(decode_mime_words(n)).strip().strip('"\'')
        a = (a or '').strip()
        if '=?' in a:                   # 주소 자리에 이름이 통째로 들어간 깨진 헤더
            a = decode_mime_words(a)
        if n or a:
            out.append((n, a))
    if not out:
        txt = nfc(decode_mime_words(' '.join(vals))).strip()
        if txt:
            out.append((txt, ''))
    return out


def fmt_addrs(pairs):
    out = []
    for n, a in pairs:
        if n and a and n != a:
            out.append('%s <%s>' % (n, a))
        else:
            out.append(a or n)
    return ', '.join(out)


def parse_date(s):
    """Date 헤더 -> (UTC 'YYYY-MM-DD HH:MM:SS', 이 PC 시각 'YYYY-MM-DD HH:MM'). 실패하면 ('', '')."""
    s = _unfold(fix_8bit(s or ''))
    if not s:
        return '', ''
    dt = None
    try:
        dt = email.utils.parsedate_to_datetime(s)
    except Exception:
        dt = None
    if dt is None:
        m = re.search(r'(\d{4})[-./](\d{1,2})[-./](\d{1,2})[ T]+(\d{1,2}):(\d{2})(?::(\d{2}))?', s)
        if m:
            try:
                dt = datetime.datetime(*[int(x or 0) for x in m.groups()])
            except Exception:
                dt = None
    if dt is None:
        return '', ''
    try:
        if dt.tzinfo is None:
            dt = dt.astimezone()
        utc = dt.astimezone(datetime.timezone.utc)
        loc = dt.astimezone()
        return utc.strftime('%Y-%m-%d %H:%M:%S'), loc.strftime('%Y-%m-%d %H:%M')
    except Exception:
        try:
            return dt.strftime('%Y-%m-%d %H:%M:%S'), dt.strftime('%Y-%m-%d %H:%M')
        except Exception:
            return '', ''


class _H2T(HTMLParser):
    BLOCK = set(['p', 'div', 'br', 'tr', 'li', 'table', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
                 'blockquote', 'pre', 'hr', 'ul', 'ol', 'dt', 'dd', 'section', 'article'])
    SKIP = set(['script', 'style', 'head', 'title'])

    def __init__(self):
        HTMLParser.__init__(self, convert_charrefs=True)
        self.out = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif tag in self.BLOCK:
            self.out.append('\n')
        elif tag == 'td' or tag == 'th':
            self.out.append(' ')

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            if self.skip:
                self.skip -= 1
        elif tag in self.BLOCK:
            self.out.append('\n')

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)


def html_to_text(h):
    if not h:
        return ''
    p = _H2T()
    try:
        p.feed(h)
        p.close()
        t = ''.join(p.out)
    except Exception:
        t = html.unescape(re.sub(r'(?s)<(script|style).*?</\1>|<[^>]+>', ' ', h))
    t = t.replace('\xa0', ' ').replace('​', '')
    t = re.sub(r'[ \t\r\f\v]+', ' ', t)
    t = re.sub(r' ?\n ?', '\n', t)
    t = re.sub(r'\n{3,}', '\n\n', t)
    return t.strip()


def _walk_leaves(msg):
    """multipart만 풀어 내려간다. 첨부된 메일(message/rfc822) 안으로는 들어가지 않는다."""
    if msg.get_content_maintype() == 'multipart' and msg.is_multipart():
        for part in msg.get_payload():
            for x in _walk_leaves(part):
                yield x
    else:
        yield msg


def part_filename(part):
    """첨부 파일 이름. RFC 2231, RFC 2047, 날것의 한글 바이트 모두 처리."""
    raws = raw_headers(part, 'content-disposition') + raw_headers(part, 'content-type')
    if any(any('\udc80' <= c <= '\udcff' for c in v) for v in raws):
        for v in raws:
            m = re.search(r'(?:file)?name\s*=\s*"([^"]*)"', fix_8bit(_unfold(v)), re.I) or \
                re.search(r'(?:file)?name\s*=\s*([^;]+)', fix_8bit(_unfold(v)), re.I)
            if m:
                return nfc(decode_mime_words(m.group(1).strip()))
    fn = None
    try:
        fn = part.get_filename()
    except Exception:
        fn = None
    if fn is None:
        return ''
    if not isinstance(fn, str):
        fn = str(fn)
    fn = decode_mime_words(fn.replace('\r', '').replace('\n', ''))
    return nfc(fn.strip())


def _part_bytes(part):
    try:
        b = part.get_payload(decode=True)
    except Exception:
        b = None
    if b is None:
        p = part.get_payload()
        if isinstance(p, str):
            b = p.encode('utf-8', 'surrogateescape')
        else:
            b = b''
    return b


def parse_eml(data, want_payload=False):
    """eml 바이트를 검색·표시에 쓸 정보로 바꾼다.

    돌려주는 dict: subject, from_name, from_addr, sender, rcpt(to+cc+bcc 글자),
    to, cc, bcc, date_utc, date_local, message_id, body_text, body_html,
    attachments [{idx, filename, ctype, size, inline, cid, (data)}]
    """
    msg = email.message_from_bytes(data)
    info = {}
    info['subject'] = header_text(msg, 'subject')
    frm = parse_addrs(msg, 'from')
    info['from_name'] = frm[0][0] if frm else ''
    info['from_addr'] = frm[0][1] if frm else ''
    info['sender'] = fmt_addrs(frm)
    info['to'] = fmt_addrs(parse_addrs(msg, 'to'))
    info['cc'] = fmt_addrs(parse_addrs(msg, 'cc'))
    info['bcc'] = fmt_addrs(parse_addrs(msg, 'bcc'))
    info['rcpt'] = ', '.join(x for x in (info['to'], info['cc'], info['bcc']) if x)
    info['message_id'] = header_text(msg, 'message-id').strip('<> ')
    du, dl = parse_date((raw_headers(msg, 'date') or [''])[0])
    if not du:
        for rv in raw_headers(msg, 'received'):
            du, dl = parse_date(rv.rsplit(';', 1)[-1])
            if du:
                break
    info['date_utc'], info['date_local'] = du, dl

    plains, htmls, atts = [], [], []
    for part in _walk_leaves(msg):
        try:
            ctype = (part.get_content_type() or '').lower()
        except Exception:
            ctype = 'application/octet-stream'
        disp = ' '.join(raw_headers(part, 'content-disposition')).strip().lower()
        fn = part_filename(part)
        cid = ' '.join(raw_headers(part, 'content-id')).strip().strip('<>')
        is_att = disp.startswith('attachment') or bool(fn) or ctype == 'message/rfc822'
        if ctype == 'message/rfc822':
            try:
                inner = part.get_payload(0)
                payload = inner.as_bytes()
                if not fn:
                    fn = safe_name(header_text(inner, 'subject') or '첨부된 메일', 80) + '.eml'
            except Exception:
                payload = b''
                fn = fn or '첨부된 메일.eml'
        elif not is_att and ctype in ('text/plain', 'text/html'):
            raw = _part_bytes(part)
            try:
                cs = part.get_content_charset()
            except Exception:
                cs = None
            if not cs and ctype == 'text/html':
                m = re.search(br'<meta[^>]+charset\s*=\s*["\']?([\w-]+)', raw[:4096], re.I)
                if m:
                    cs = m.group(1).decode('ascii', 'replace')
            (plains if ctype == 'text/plain' else htmls).append(decode_bytes(raw, cs))
            continue
        else:
            payload = _part_bytes(part)
            if not is_att and not payload:
                continue
        if not fn:
            ext = mimetypes.guess_extension(ctype) or '.bin'
            fn = '이름없음%d%s' % (len(atts) + 1, ext)
        inline = bool(cid) and not disp.startswith('attachment') and ctype.startswith('image/')
        a = {'idx': len(atts), 'filename': fn, 'ctype': ctype, 'size': len(payload),
             'inline': 1 if inline else 0, 'cid': cid}
        if want_payload:
            a['data'] = payload
        atts.append(a)

    plain = nfc('\n'.join(p for p in plains if p).strip())
    body_html = '\n<hr>\n'.join(h for h in htmls if h)
    htext = nfc(html_to_text(body_html)) if body_html else ''
    if htext and len(plain) < len(htext) * 0.5:
        body_text = htext            # 평문이 비었거나 "HTML로 보세요"뿐인 메일
    else:
        body_text = plain or htext
    info['body_text'] = body_text
    info['body_html'] = body_html
    info['attachments'] = atts
    return info


# ---------------------------------------------------------------- 검색용 토큰
#
# 한글은 조사가 붙고 띄어쓰기가 들쭉날쭉해서 낱말 단위 색인으로는 "보고서"가
# "보고서를"에 걸리지 않는다. 그래서 한글·한자 덩어리는 두 글자씩 겹쳐 잘라(바이그램)
# 색인하고, 검색어도 똑같이 잘라 "이어진 구"로 찾는다.

_TOK = re.compile(r'[0-9a-zÀ-ɏЀ-ӿ]+|[぀-ヿㄱ-ㆎ㐀-䶿一-鿿가-힣]+')


def _is_cjk(ch):
    return ch >= '぀'


def fts_tokens(s):
    out = []
    for m in _TOK.finditer(nfc(s or '').lower()):
        t = m.group()
        if not _is_cjk(t[0]) or len(t) == 1:
            out.append(t)
        else:
            out.extend(t[i:i + 2] for i in range(len(t) - 1))
    return out


def fts_text(s):
    return ' '.join(fts_tokens(s))


def split_query(q):
    """검색어를 (낱말, 제외여부) 목록으로. "따옴표로 묶으면" 한 덩어리, -앞에 붙이면 제외."""
    out = []
    for m in re.finditer(r'(-?)"([^"]+)"|(\S+)', nfc(q or '')):
        if m.group(2) is not None:
            out.append((m.group(2).strip(), m.group(1) == '-'))
        else:
            w = m.group(3)
            neg = w.startswith('-') and len(w) > 1
            out.append((w[1:] if neg else w, neg))
    return [(t, n) for t, n in out if t]


def fts_phrase(term):
    """낱말 하나를 FTS 구(phrase)로. 색인으로 찾을 수 없는 낱말이면 None(LIKE로 찾아야 함)."""
    low = nfc(term).lower()
    runs = _TOK.findall(low)
    if not runs:
        return None
    if any(_is_cjk(r[0]) and len(r) == 1 for r in runs):
        return None                 # 한 글자짜리 한글은 바이그램 색인에 없다
    toks = fts_tokens(low)
    expr = '"' + ' '.join(toks) + '"'
    if not _is_cjk(runs[-1][0]):
        expr += ' *'                # 영문·숫자는 앞부분만 쳐도 걸리게
    return expr
