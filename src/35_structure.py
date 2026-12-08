
# ---------------------------------------------------------------- 구조 요약(값 가림)

def shape_of(v, keep_short=False):
    """값의 내용은 가리고 모양만 남긴다. 예) hong@corp.co.kr -> a4@a4.a2.a2"""
    v = to_scalar_str(v)
    if v == '':
        return ''
    out = []
    for m in re.finditer(r'[0-9]+|[A-Za-z]+|[\uac00-\ud7a3\u3131-\u318e]+|[\u3040-\u30ff\u4e00-\u9fff]+|\s+|.', v, re.S):
        t = m.group()
        c = t[0]
        if c.isdigit():
            out.append('N%d' % len(t))
        elif c.isascii() and c.isalpha():
            out.append('a%d' % len(t))
        elif '\uac00' <= c <= '\ud7a3' or '\u3131' <= c <= '\u318e':
            out.append('가%d' % len(t))
        elif c.isspace():
            out.append(' ')
        elif ord(c) > 0x2e80:
            out.append('漢%d' % len(t))
        else:
            out.append(c)
    s = ''.join(out)
    return s if len(s) <= 60 else s[:57] + '...'


def _shape_json(o, depth=0):
    if isinstance(o, dict):
        return OrderedDict((k, _shape_json(v, depth + 1)) for k, v in list(o.items())[:60])
    if isinstance(o, list):
        if not o:
            return []
        head = [_shape_json(o[0], depth + 1)]
        if len(o) > 1:
            head.append('... 같은 꼴 x%d' % len(o))
        return head
    if o is None or isinstance(o, bool):
        return o
    return '(%s)' % shape_of(o)


class _SkeletonParser(HTMLParser):
    KEEP = set(['class', 'id', 'name', 'type', 'method'])

    def __init__(self):
        HTMLParser.__init__(self, convert_charrefs=True)
        self.lines = []
        self.depth = 0
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style'):
            self.skip += 1
        parts = []
        for k, v in attrs:
            v = v or ''
            if k in self.KEEP:
                parts.append('%s="%s"' % (k, v[:40]))
            elif k in ('href', 'onclick', 'action', 'src') or k.startswith('data-') or k == 'value':
                # 함수 이름·경로 모양은 남기고 값은 가린다
                masked = re.sub(r"[^\s()'\",;:=?&/.]+", lambda m: m.group() if re.match(
                    r'^[A-Za-z_][A-Za-z_]*$', m.group()) else shape_of(m.group()), v[:120])
                parts.append('%s="%s"' % (k, masked))
            else:
                parts.append(k)
        self.lines.append('%s<%s%s>' % ('  ' * min(self.depth, 12), tag, (' ' + ' '.join(parts)) if parts else ''))
        if tag not in ('br', 'img', 'input', 'meta', 'link', 'hr'):
            self.depth += 1

    def handle_endtag(self, tag):
        if tag in ('script', 'style') and self.skip:
            self.skip -= 1
        if self.depth:
            self.depth -= 1

    def handle_data(self, data):
        if self.skip:
            return
        t = data.strip()
        if t:
            self.lines.append('%s(%s)' % ('  ' * min(self.depth, 12), shape_of(t)))


def html_skeleton(text, max_lines=160):
    p = _SkeletonParser()
    try:
        p.feed(text[:400000])
    except Exception:
        pass
    out, last, rep = [], None, 0
    for ln in p.lines:
        key = ln.strip()
        if key == last:
            rep += 1
            continue
        if rep:
            out.append('    ... 같은 줄 x%d' % (rep + 1))
        rep = 0
        last = key
        out.append(ln)
    if rep:
        out.append('    ... 같은 줄 x%d' % (rep + 1))
    # 표의 행처럼 여러 줄짜리 묶음이 되풀이되면 뒤쪽은 줄인다
    if len(out) > max_lines:
        out = out[:max_lines] + ['... (이하 %d줄 생략)' % (len(out) - max_lines)]
    return out


def structure_report(exs, analysis=None):
    """값을 가린 구조 요약. 자동 분석이 실패했을 때 밖에서 규칙을 잡는 데 쓴다."""
    marked = set()
    if analysis:
        marked.add(analysis.get('list_idx'))
        marked.update(analysis.get('download_idx') or [])
    hosts = {}
    lines = ['# EML 보관함 구조 요약 (값은 모양만 남김: N=숫자, a=영문, 가=한글, 뒤의 수는 글자 수)',
             '# 호스트 이름과 쿠키·토큰 값은 들어 있지 않습니다. 경로와 파라미터 "이름"은 그대로 들어 있습니다.', '']
    for ex in exs:
        if ex.is_static():
            continue
        h = hosts.setdefault(ex.host, 'HOST%d' % (len(hosts) + 1))
        kind = eml_kind(ex)
        tag = ' [eml 응답]' if kind else ''
        if ex.idx in marked and not kind:
            tag = ' [목록으로 판정]'
        path = '/'.join(seg if re.match(r'^[A-Za-z_.\-]*$', seg) else '(%s)' % shape_of(urllib.parse.unquote(seg))
                        for seg in ex.path.split('/'))
        lines.append('#%d %s %s://%s%s -> %s %s %s%s' % (
            ex.idx, ex.method, ex.scheme, h, path, ex.status, ex.res_ctype or '-', human_size(len(ex.res_body)), tag))
        hn = []
        for k, v in ex.req_headers:
            lk = k.lower()
            if lk == 'cookie':
                hn.append('Cookie: ' + '; '.join('%s=(%s)' % (n, shape_of(c)) for n, c in cookies_of(ex.req_headers).items()))
            elif lk in ('content-type', 'x-requested-with', 'accept'):
                hn.append('%s: %s' % (k, v[:80]))
            elif lk not in ('host', 'user-agent', 'referer', 'origin', 'accept-language', 'accept-encoding',
                            'connection', 'content-length') and not lk.startswith('sec-'):
                hn.append('%s: (%s)' % (k, shape_of(v)))
        if hn:
            lines.append('  요청 헤더: ' + ' | '.join(hn))
        q = split_pairs(ex.query)
        if q:
            lines.append('  쿼리: ' + '&'.join('%s=(%s)' % (n, shape_of(v)) for n, _, v in q))
        bk = ex.body_kind()
        if bk == 'form':
            lines.append('  본문(form): ' + '&'.join('%s=(%s)' % (n, shape_of(v))
                                                    for n, _, v in split_pairs(ex.req_text().strip())))
        elif bk == 'json':
            lines.append('  본문(json): ' + json.dumps(_shape_json(ex.req_json()), ensure_ascii=False)[:1500])
        elif bk:
            lines.append('  본문: %s (%d바이트)' % (ex.req_ctype or '형식 미상', len(ex.req_body)))
        cd = hget(ex.res_headers, 'content-disposition')
        if cd:
            lines.append('  응답 Content-Disposition: ' + re.sub(r'(filename\*?=)\S+', r'\1(가림)', cd))
        if kind:
            lines.append('  응답: 메일 원문(%s)' % kind)
        elif ex.json() is not None:
            lines.append('  응답(json): ' + json.dumps(_shape_json(ex.json()), ensure_ascii=False)[:3000])
        elif ex.res_body and ('html' in ex.res_ctype or 'xml' in ex.res_ctype or ex.res_body[:1] == b'<'):
            sk = html_skeleton(ex.text(), 160 if ex.idx in marked else 40)
            lines.append('  응답(html 뼈대):')
            lines.extend('    ' + s for s in sk)
        loc = hget(ex.res_headers, 'location')
        if loc:
            lines.append('  Location: ' + re.sub(r'//[^/]+', '//HOST', loc.split('?')[0]))
        lines.append('')
    if analysis:
        lines.append('# 자동 분석 메모')
        for r in analysis.get('report') or []:
            lines.append('- [%s] %s' % (r['level'], r['text']))
    return '\n'.join(lines)
