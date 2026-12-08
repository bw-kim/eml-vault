
# ---------------------------------------------------------------- 자동 분석
#
# 캡처(주고받은 기록)에서
#   1) eml이 내려온 응답을 찾고
#   2) 서로 다른 메일을 받은 요청끼리 비교해 "메일마다 달라지는 값 자리"를 찾고
#   3) 그 값이 어느 응답(목록)의 어느 필드에서 왔는지 거슬러 올라가고
#   4) 목록 요청끼리 비교해 페이지·편지함 파라미터를 가려내
# 수집 규칙(프로파일)을 만든다.

PAGE_NAME_RE = re.compile(
    r'^(page|pageno|page_no|pagenum|page_num|pageindex|page_index|pageidx|curpage|cur_page|'
    r'currentpage|current_page|cpage|pg|pn|p|nowpage|now_page|pagenumber|page_number|'
    r'offset|start|startindex|start_index|startrow|start_row|skip|from|first|firstindex|first_index)$',
    re.I)
OFFSET_NAME_RE = re.compile(r'(offset|start|skip|from|first)', re.I)
FOLDER_NAME_RE = re.compile(r'(folder|mbox|mailbox|box|fid|label|dir)', re.I)
TOKEN_NAME_RE = re.compile(r'(csrf|xsrf|token|nonce|ticket)', re.I)
ID_NAME_RE = re.compile(r'(id|uid|seq|no|key|num|idx|msg|mail)', re.I)
ID_TAIL_RE = re.compile(r'(id|sn|seq|no|key|idx|num|uid|guid|uuid)$', re.I)      # mailSN, msgId, seqNo ...
SOLO_FOLDER_RE = re.compile(r'(folder|mbox|mailbox|(^|_)box|^fid$)', re.I)
FIELD_HINTS = [
    ('subject', re.compile(r'(subject|title|subj|제목)', re.I)),
    ('from', re.compile(r'(from|sender|writer|author$|author_?name|username|login$|보낸|작성자)', re.I)),
    ('date', re.compile(r'(date|time|recv|receiv|sent|regdt|created|작성일)', re.I)),
    ('size', re.compile(r'(size|bytes)', re.I)),
]


def eml_kind(ex):
    """응답이 eml이면 'eml', eml이 든 zip이면 'zip', 아니면 ''.

    브라우저 HAR은 내려받은 파일의 내용을 담지 않는 일이 많다. 본문은 비었지만
    응답 헤더가 eml 내려받기라고 말해 주면 'hint'를 돌려준다.
    """
    cached = getattr(ex, '_emlkind', None)
    if cached is not None:
        return cached
    b = ex.res_body
    kind = ''
    if b:
        if looks_like_eml(b):
            kind = 'eml'
        elif b[:4] == b'PK\x03\x04' and looks_like_eml(unwrap_eml(b)):
            kind = 'zip'
    elif 200 <= ex.status < 300:
        fn = (cd_filename(ex.res_headers) or '').lower()
        if fn.endswith('.eml') or ctype_of(ex.res_headers).startswith('message/rfc822'):
            kind = 'hint'
    ex._emlkind = kind
    return kind


def _occurrences(text, v, limit=40):
    """text 안에서 v가 '따로 떨어진 값'으로 나오는 위치들."""
    out = []
    if not v:
        return out
    digits = v.isdigit()
    start = 0
    n = len(v)
    tl = len(text)
    while len(out) < limit:
        p = text.find(v, start)
        if p < 0:
            break
        b = text[p - 1] if p > 0 else ' '
        a = text[p + n] if p + n < tl else ' '
        if digits:
            ok = not b.isdigit() and not a.isdigit()
        else:
            ok = not b.isalnum() and not a.isalnum()
        if ok:
            out.append(p)
        start = p + 1
    return out


def _common_suffix(a, b):
    n = 0
    la, lb = len(a), len(b)
    while n < la and n < lb and a[la - 1 - n] == b[lb - 1 - n]:
        n += 1
    return a[la - n:] if n else ''


_BREAKS = set(' \t\r\n>;,{')


def _prefix_candidates(common):
    """값 바로 앞 글자들 중, 패턴의 앞머리로 쓸 만한 것들(짧은 것부터)."""
    out = []
    for i in range(len(common) - 1, -1, -1):
        if i == 0 or common[i - 1] in _BREAKS or common[i] == '<':
            suf = common[i:]
            if sum(1 for c in suf if c.isalnum()) >= 3 and suf not in out:
                out.append(suf)
    if common and common not in out and any(c.isalnum() for c in common):
        out.append(common)
    return out


def _value_class(vals, right):
    if all(v.isdigit() for v in vals):
        return r'\d+'
    if right and not right.isalnum() and not right.isspace():
        return '[^%s\\s]+' % re.escape(right)
    return r'[\w.\-=+/%@:]+'


def _shape_ok(v, samples):
    lens = [len(s) for s in samples]
    lo, hi = min(lens), max(lens)
    if all(s.isdigit() for s in samples):
        return v.isdigit() and lo - 1 <= len(v) <= hi + 1
    return lo * 0.5 <= len(v) <= hi * 2


def derive_regex(samples, at=None):
    """(글, 그 안에 들어 있는 값) 여러 쌍에서, 그 값들을 잡아내는 정규식을 만든다.
    at: 첫 글에서 사용자가 고른 자리(그 자리의 앞뒤 글로 규칙을 만든다. 맞지 않으면 무시).

    반환 (패턴, 잡힌 서로 다른 값의 수, 품질 0~1) 또는 None.
    """
    t1, v1 = samples[0]
    vals = [v for _, v in samples]
    best = None
    occ = _occurrences(t1, v1)
    if at is not None and t1[at:at + len(v1)] == v1:
        occ = [at]
    for p1 in occ:
        common = t1[max(0, p1 - 60):p1]
        right = t1[p1 + len(v1):p1 + len(v1) + 1]
        right_same = True
        ok = True
        for t2, v2 in samples[1:]:
            best_c, best_r = '', None
            for p2 in _occurrences(t2, v2):
                c = _common_suffix(common, t2[max(0, p2 - 60):p2])
                if len(c) > len(best_c):
                    best_c, best_r = c, t2[p2 + len(v2):p2 + len(v2) + 1]
            if len(best_c) < 2:
                ok = False
                break
            common = best_c
            if best_r != right:
                right_same = False
        if not ok:
            continue
        use_right = right if (right_same and right and not right.isspace()) else ''
        cls = _value_class(vals, use_right)
        chosen = None
        for pre in _prefix_candidates(common):
            pat = re.escape(pre) + '(' + cls + ')' + (re.escape(use_right) if use_right else '')
            try:
                rx = re.compile(pat, re.S)
            except re.error:
                continue
            miss = False
            for t, v in samples:
                if v not in rx.findall(t):
                    miss = True
                    break
            if miss:
                continue
            got = []
            for g in rx.findall(t1):
                if g not in got:
                    got.append(g)
            if not got:
                continue
            q = sum(1 for g in got if _shape_ok(g, vals)) / float(len(got))
            cand = (q, len(got), pat)
            if chosen is None or q > chosen[0]:
                chosen = cand
            if q >= 1.0:
                break
        if chosen is None or chosen[0] < 0.6:
            continue
        rank = (1 if chosen[0] >= 1.0 else 0, chosen[1], chosen[0], -len(chosen[2]))
        if best is None or rank > best[0]:
            best = (rank, chosen)
    if best is None:
        return None
    q, n, pat = best[1]
    return pat.replace('\\ ', ' '), n, q     # 빈칸은 풀어 써야 손으로 고치기 쉽다
