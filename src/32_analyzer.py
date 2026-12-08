

class Analyzer(object):

    def __init__(self, exs):
        self.exs = list(exs)
        self.by_idx = dict((e.idx, e) for e in self.exs)
        self.report = []
        self._jidx = None

    def note(self, level, text):
        if not any(r['text'] == text for r in self.report):
            self.report.append({'level': level, 'text': text})

    # ---- 값의 출처 찾기 ------------------------------------------------

    def jindex(self):
        if self._jidx is None:
            idx = []
            for ex in self.exs:
                if ex.is_static() or not ex.res_body or len(ex.res_body) > 8000000:
                    continue
                obj = ex.json()
                if obj is None:
                    continue
                for apath, arr in json_arrays(obj):
                    rows = []
                    for it in arr[:1000]:
                        rows.append(dict((p, to_scalar_str(v)) for p, v in json_leaves(it)))
                    idx.append((ex, apath, rows))
            self._jidx = idx
        return self._jidx

    @staticmethod
    def _better(ex, prev, d):
        """요청 d보다 앞선 것 중 가장 늦은 응답을 고른다."""
        a_before, b_before = ex.idx < d.idx, prev.idx < d.idx
        if a_before != b_before:
            return a_before
        return ex.idx > prev.idx if a_before else ex.idx < prev.idx

    def find_json(self, vals, D, restrict=None, need_distinct=False):
        groups = {}
        for ex, apath, rows in self.jindex():
            if any(ex is d for d in D):
                continue
            key0 = (ex.family(), apath)
            if restrict:
                # restrict는 (가족, 배열 경로) 또는 가족만(사용자가 목록 요청을 직접 고른 경우)
                if (key0 if len(restrict) == 2 else ex.family()) != restrict:
                    continue
            for k, v in enumerate(vals):
                for row in rows:
                    for rel, rv in row.items():
                        if rv == v:
                            g = groups.setdefault(key0 + (rel,), {})
                            prev = g.get(k)
                            if prev is None or self._better(ex, prev[0], D[min(k, len(D) - 1)]):
                                g[k] = (ex, rows)
        best = None
        for (fam, apath, rel), g in groups.items():
            if len(g) < len(vals):
                continue
            ex0, rows0 = g[0]
            col = [r.get(rel) for r in rows0 if rel in r]
            distinct = len(col) >= 2 and len(set(col)) == len(col)
            if need_distinct and not distinct:
                continue
            score = ((50 if distinct else 0) + min(len(rows0), 50)
                     + (20 if ex0.idx < D[0].idx else 0)
                     + (0 if re.search(r'(^|\.)\d+(\.|$)', apath) else 10)
                     - rel.count('.') * 2 - len(rel) * 0.01)
            if best is None or score > best['score']:
                best = {'kind': 'json', 'score': score, 'family': fam, 'apath': apath, 'rel': rel,
                        'exs': [g[k][0] for k in range(len(vals))], 'distinct': distinct}
        return best

    def text_families(self, D):
        fams = OrderedDict()
        for ex in self.exs:
            if ex.is_static() or not ex.res_body or any(ex is d for d in D):
                continue
            if eml_kind(ex) or len(ex.res_body) > 5000000:
                continue
            fams.setdefault(ex.family(), []).append(ex)
        return fams

    def find_text(self, vals, D, restrict=None):
        best = None
        for fam, members in self.text_families(D).items():
            if restrict and fam != restrict:
                continue
            cover = []
            for k, v in enumerate(vals):
                hit = None
                for ex in members:
                    if _occurrences(ex.text(), v, 1):
                        if hit is None or self._better(ex, hit, D[min(k, len(D) - 1)]):
                            hit = ex
                if hit is None:
                    break
                cover.append(hit)
            if len(cover) < len(vals):
                continue
            got = derive_regex([(c.text(), v) for c, v in zip(cover, vals)])
            if not got:
                continue
            pat, n, q = got
            # 목록이라면 한 응답 안에 식별자가 여럿 있어야 한다.
            # 응답마다 값이 하나뿐이면 목록이 아니라 '앞 단계 요청'(토큰 발급 등)이다.
            if n < 2 and len(set(c.idx for c in cover)) == len(vals):
                continue
            score = q * 100 + min(n, 50) + (20 if cover[0].idx < D[0].idx else 0)
            if best is None or score > best['score']:
                best = {'kind': 'text', 'score': score, 'family': fam, 'pattern': pat,
                        'count': n, 'quality': q, 'exs': cover}
        return best

    def find_source(self, vals, D, multi, restrict_json=None, restrict_text=None, text_ok=True):
        """값들이 어느 응답(목록)에서 왔는지. 못 찾으면 None."""
        if any(v == '' for v in vals):
            return None
        variants = [(vals, '')]
        esc = [html.escape(v, quote=True) for v in vals]
        if esc != vals:
            variants.append((esc, 'html'))
        quo = [urllib.parse.quote(v, safe='') for v in vals]
        if quo != vals:
            variants.append((quo, 'url'))
        if restrict_text is None:
            src = self.find_json(vals, D, restrict=restrict_json, need_distinct=not multi)
            if src:
                return src
        if restrict_json is None and text_ok:
            for vv, tag in variants:
                src = self.find_text(vv, D, restrict=restrict_text)
                if src:
                    src['unescape'] = tag
                    return src
        return None

    def _find_for_slot(self, k, vals, D, multi, restrict_json, restrict_text):
        name = slot_name(k)
        text_ok = multi or (len(vals[0]) >= 3 and (vals[0].isdigit() or len(vals[0]) >= 8
                                                   or bool(ID_NAME_RE.search(name))))
        src = self.find_source(vals, D, multi, restrict_json, restrict_text, text_ok)
        if src:
            return src
        if multi:
            # 값의 일부만 달라지는 경우(예: INBOX|1234) — 달라지는 가운데 토막만 가지고 다시 찾는다
            pre = vals[0]
            for v in vals[1:]:
                n = 0
                while n < len(pre) and n < len(v) and pre[n] == v[n]:
                    n += 1
                pre = pre[:n]
            suf = vals[0][len(pre):]
            for v in vals[1:]:
                suf = _common_suffix(suf, v[len(pre):])
            while pre and pre[-1].isalnum():
                pre = pre[:-1]
            while suf and suf[0].isalnum():
                suf = suf[1:]
            if pre or suf:
                mids = [v[len(pre):len(v) - len(suf)] for v in vals]
                if all(mids) and len(set(mids)) == len(mids):
                    src = self.find_source(mids, D, multi, restrict_json, restrict_text, True)
                    if src:
                        parts = []
                        if pre:
                            parts.append(('const', pre))
                        parts.append(('var', ''))
                        if suf:
                            parts.append(('const', suf))
                        src['parts'] = parts
                        src['mids'] = mids
                        return src
        return None

    def _resolve_slots(self, R, multi, restrict_json, restrict_text):
        """요청 묶음 R에서 달라지는 자리와, 그 자리의 값이 온 곳."""
        s0 = req_slots(R[0])
        if multi:
            var_keys = [k for k in s0 if any(req_slots(d).get(k) != s0[k] for d in R[1:])]
        else:
            var_keys = [k for k in s0 if s0[k] != '']
        found = OrderedDict()
        for k in var_keys:
            vals = [req_slots(d).get(k, '') for d in R]
            src = self._find_for_slot(k, vals, R, multi, restrict_json, restrict_text)
            if src:
                found[k] = src
        return var_keys, found

    def _pick_primary(self, found):
        best_k, best_s = None, None
        for k, src in found.items():
            s = src['score'] + (100 if src['kind'] == 'json' and src.get('distinct') else 0)
            if src['kind'] == 'text':
                s += 30
            if ID_NAME_RE.search(slot_name(k) or ''):
                s += 5
            if best_s is None or s > best_s:
                best_k, best_s = k, s
        return best_k

    # ---- 앞 단계 요청(연쇄) --------------------------------------------

    def _extract_rule(self, cover, vals):
        """응답 cover[i] 안에서 vals[i]를 꺼내는 규칙."""
        if all(c.json() is not None for c in cover):
            for p, v in json_leaves(cover[0].json()):
                if to_scalar_str(v) == vals[0] and all(
                        to_scalar_str(jget(c.json(), p)) == vv for c, vv in zip(cover[1:], vals[1:])):
                    return OrderedDict([('json', p)])
        got = derive_regex([(c.text(), v) for c, v in zip(cover, vals)])
        if got:
            return OrderedDict([('regex', got[0])])
        return None

    def _prior_families(self, D):
        fams = OrderedDict()
        for ex in self.exs:
            if ex.is_static() or any(ex is d for d in D) or eml_kind(ex):
                continue
            fams.setdefault(ex.family(), []).append(ex)
        return fams

    @staticmethod
    def _cover(members, vals, D, test):
        """샘플마다, 그 값을 담고 있으면서 해당 요청보다 앞선 가장 늦은 응답."""
        cover = []
        for i, v in enumerate(vals):
            hit = None
            for ex in members:
                if ex.idx < D[i].idx and v and test(ex, v):
                    hit = ex
            if hit is None:
                return None
            cover.append(hit)
        if len(set(c.idx for c in cover)) < len(vals):
            return None             # 한 응답에 값이 다 들어 있으면 목록이지 앞 단계가 아니다
        return cover

    def _find_link(self, D, var_keys):
        """다운로드 요청의 달라지는 값이 목록이 아니라 '앞선 다른 요청'의 응답에서 온 경우."""
        best = None
        for fam, members in self._prior_families(D).items():
            # (1) 앞 요청이 다운로드 주소로 넘겨 주는(302) 경우: 앞 요청만 보내면 된다
            paths = [d.path for d in D]
            cover = self._cover(members, paths, D, lambda ex, v: v in hget(ex.res_headers, 'location'))
            if cover:
                return {'cover': cover, 'redirect': True, 'extract': OrderedDict(), 'repl': {}}
            # (2) 앞 요청의 응답 본문에 값이 들어 있는 경우
            extract, repl, cover_all = OrderedDict(), {}, None
            for k in var_keys:
                vals = [req_slots(d).get(k, '') for d in D]
                cover = self._cover(members, vals, D,
                                    lambda ex, v: bool(ex.res_body) and bool(_occurrences(ex.text(), v, 1)))
                if not cover:
                    continue
                if cover_all is not None and [c.idx for c in cover] != [c.idx for c in cover_all]:
                    continue
                rule = self._extract_rule(cover, vals)
                if not rule:
                    continue
                cover_all = cover
                name = 'x%d' % (len(extract) + 1)
                extract[name] = rule
                repl[k] = [('var', name)]
            if extract and (best is None or len(extract) > len(best['extract'])):
                best = {'cover': cover_all, 'redirect': False, 'extract': extract, 'repl': repl}
        return best

    # ---- 본 분석 --------------------------------------------------------

    def pick_downloads(self, dl_idx=None):
        if dl_idx:
            dls = [self.by_idx[i] for i in dl_idx if i in self.by_idx]
        else:
            dls = [e for e in self.exs if eml_kind(e) in ('eml', 'zip')]
            if not dls:
                dls = [e for e in self.exs if eml_kind(e) == 'hint']
                if dls:
                    self.note('info', '캡처에 내려받은 파일의 내용은 없지만(브라우저 HAR에서 흔한 일), 응답 헤더로 보아 '
                                      'eml 내려받기인 요청을 골랐습니다. "다운로드 시험"으로 꼭 확인하세요.')
        if not dls:
            return []               # 아직 없는 것이지 잘못이 아니다. 목록까지만 먼저 만든다.
        groups = OrderedDict()
        for e in dls:
            shape = (e.method, e.host, len(e.path.split('/')), tuple(req_slots(e).keys()))
            groups.setdefault(shape, []).append(e)
        best = max(groups.values(), key=lambda g: (len(g), g[-1].idx))
        uniq, seen = [], set()
        for e in best:
            sig = tuple(req_slots(e).values())
            if sig not in seen:
                seen.add(sig)
                uniq.append(e)
        return uniq[:4]

    def run(self, dl_idx=None, list_idx=None, id_field=None, key_slot=None):
        """캡처에서 수집 규칙을 만든다. 한 번에 다 갖춰져 있지 않아도 된다.

        일은 네 단계다: ① 목록 요청 ② 메일 키(목록 항목의 어느 값인가) ③ 다운로드 요청
        ④ 다운로드 요청에서 키가 들어갈 자리. 캡처에 있는 데까지만 만들고, 어디까지 됐고
        무엇이 빠졌는지를 결과의 'stages'로 돌려준다. 다 갖춰졌으면 'complete'가 참이다.

        id_field: 사용자가 고른 키(목록 JSON의 필드 경로, 또는 정규식).
        key_slot: 사용자가 고른 '키가 들어갈 자리'(slot_code 글자).
        """
        self._why = ''
        D = self.pick_downloads(dl_idx)
        if D:
            self.note('ok', 'eml 다운로드 요청 %d개를 찾았습니다: %s' % (
                len(D), ', '.join('#%d' % d.idx for d in D)))
            if len(D) < 2:
                self.note('warn', '서로 다른 메일을 받은 다운로드가 1개뿐이라 추정에 의존합니다. '
                                  '메일 2통 이상을 받아 캡처하면 훨씬 정확합니다.')
        res = None
        if D and not key_slot:
            res = self._run_linked(D, list_idx, id_field)       # 값을 따라가 저절로 잇기
        if res is None:
            res = self._run_staged(D, list_idx, id_field, key_slot)
        return res

    def _run_linked(self, D, list_idx, id_field):
        """다운로드 요청의 값이 어느 목록 응답에서 왔는지 따라가서 규칙을 만든다. 못 이으면 None."""
        multi = len(D) >= 2
        restrict_json = restrict_text = None
        if list_idx is not None and list_idx in self.by_idx:
            lx = self.by_idx[list_idx]
            if lx.json() is not None:
                restrict_json = lx.family()
            else:
                restrict_text = lx.family()

        # 1) 달라지는 자리마다 출처 찾기. 목록에서 바로 못 찾으면 앞 단계 요청을 거쳐 본다.
        R = D                       # 목록 항목과 직접 이어지는 요청 묶음
        d_var_keys, found = self._resolve_slots(R, multi, restrict_json, restrict_text)
        var_keys = d_var_keys
        if not var_keys:
            self._why = '다운로드 요청들 사이에 달라지는 값이 없습니다(같은 메일을 여러 번 받은 듯합니다).'
            return None
        primary = self._pick_primary(found)
        link = None
        if primary is None and multi:
            link = self._find_link(D, d_var_keys)
            if link:
                R = link['cover']
                var_keys, found = self._resolve_slots(R, multi, restrict_json, restrict_text)
                primary = self._pick_primary(found)
        if primary is None:
            if multi:
                self._why = ('다운로드 요청에서 메일마다 달라지는 값(%s)이 캡처에 든 어느 응답에서 왔는지 저절로 찾지는 '
                             '못했습니다. 받은 메일이 캡처한 목록 쪽에 보이던 메일이 아니면 그럴 수 있습니다.' % ', '.join(
                                 slot_label(k) for k in d_var_keys[:6]))
            else:
                self._why = ('다운로드 요청에 실린 값 가운데 캡처한 목록 응답에서 온 것을 저절로 찾지는 못했습니다. '
                             '받은 메일이 캡처한 목록 쪽에 보이던 메일이 아니면 그럴 수 있습니다.')
            return None
        psrc = found[primary]
        L0 = psrc['exs'][0]
        self.note('ok', '목록 요청: #%d %s %s' % (L0.idx, L0.method, L0.path))

        # 2) 목록 해석 규칙과 필드 이름
        fields = OrderedDict()
        var_of = {}
        unresolved = []
        if psrc['kind'] == 'json':
            rule = OrderedDict([('type', 'json'), ('items', psrc['apath']), ('fields', fields)])
            fields['id'] = psrc['rel']
            var_of[primary] = 'id'
            lkey = (psrc['family'], psrc['apath'])
            for k in var_keys:
                if k == primary:
                    continue
                src = found.get(k)
                vals = (src or {}).get('mids') or [req_slots(d).get(k, '') for d in R]
                if not multi and (src is None or len(vals[0]) < 4):
                    continue        # 샘플이 하나뿐일 때는 짧은 값을 변수로 넘겨짚지 않는다
                if not src or src['kind'] != 'json' or (src['family'], src['apath']) != lkey:
                    src2 = self.find_json(vals, R, restrict=lkey) if multi else None
                    if src2:
                        src2['parts'] = (src or {}).get('parts')
                        src = found[k] = src2
                    else:
                        if multi:
                            unresolved.append(k)
                        continue
                if src['rel'] == psrc['rel']:
                    var_of[k] = 'id'
                    continue
                name = self._field_name(src['rel'], fields)
                fields[name] = src['rel']
                var_of[k] = name
            if id_field and id_field != psrc['rel'] and self._has_column(L0, psrc['apath'], id_field):
                # 사용자가 고른 키를 식별자로 삼고, 다운로드에 실려 가는 값은 따로 이름을 붙인다
                alt = self._field_name(psrc['rel'], fields)
                old = list(fields.items())
                fields.clear()
                fields['id'] = id_field
                for name, rel in old:
                    fields[alt if name == 'id' else name] = rel
                for k in list(var_of.keys()):
                    if var_of[k] == 'id':
                        var_of[k] = alt
                self.note('info', '메일 키는 고르신 "%s"(으)로 삼고, 다운로드 요청에는 "%s" 값을 넣습니다.' % (
                    id_field, psrc['rel']))
            self._add_display_fields(L0, psrc['apath'], fields)
            self.note('ok', '목록은 JSON이고 항목 배열은 "%s", 메일 식별자는 "%s" 필드입니다.' % (
                psrc['apath'] or '(최상위)', fields['id']))
        else:
            rule = OrderedDict([('type', 'regex'), ('fields', fields)])
            if psrc.get('unescape'):
                rule['unescape'] = psrc['unescape']
            fields['id'] = psrc['pattern']
            var_of[primary] = 'id'
            for k in var_keys:
                if k == primary:
                    continue
                src = found.get(k)
                if src and src['kind'] == 'text' and src['family'] == psrc['family']:
                    if src['pattern'] == psrc['pattern']:
                        var_of[k] = 'id'
                    elif src['count'] == psrc['count']:
                        name = self._field_name(slot_name(k) or 'f', fields)
                        fields[name] = src['pattern']
                        var_of[k] = name
                    elif multi:
                        unresolved.append(k)
                elif multi:
                    unresolved.append(k)
            self.note('ok', '목록은 글자(HTML 등)라서 정규식으로 식별자를 뽑습니다. 이 쪽에서 %d개가 잡혔습니다.'
                      % psrc['count'])
            if psrc.get('quality', 1) < 1.0:
                self.note('warn', '정규식에 군더더기 값이 섞였을 수 있습니다. "목록 시험"으로 확인하고 '
                                  'list.parse.fields.id 패턴을 다듬어 주세요.')

        # 3) 목록 요청끼리 비교: 페이지·편지함
        cls, lrepl, paging, folders, folder_val = self._list_shape(L0, rule, R[0])

        # 4) 요청 틀 만들기
        base = D[0].base
        cookies = cookies_of(D[-1].req_headers) or cookies_of(L0.req_headers)

        def tpl_for(ex, repl):
            t = build_template(ex, repl, cookies)
            if ex.base != base:
                t['url'] = ex.base + t['url']
            return t

        rrepl = {}
        for k, name in var_of.items():
            parts = (found.get(k) or {}).get('parts')
            rrepl[k] = [(a, name if a == 'var' else b) for a, b in parts] if parts else [('var', name)]
        steps = []
        self._epoch_slots(R, unresolved, rrepl)
        for k in list(unresolved):
            vals = [req_slots(d).get(k, '') for d in R]
            chain = self._find_chain(vals, R, rule, psrc, fields, folder_val, cls, cookies, len(steps) + 1)
            if chain:
                steps.append(OrderedDict([('request', chain['request']), ('extract', chain['extract'])]))
                rrepl[k] = [('var', chain['name'])]
                unresolved.remove(k)
                self.note('ok', '%s 값은 앞선 요청(#%d %s)의 응답에서 받아 옵니다.' % (
                    slot_label(k), chain['ex'].idx, chain['ex'].path))
        for k in unresolved:
            self.note('warn', '%s 값이 메일마다 달랐지만 출처를 찾지 못해 캡처한 값을 그대로 두었습니다 '
                              '(예: %s). 다운로드 시험이 실패하면 이 값을 확인하세요.' % (
                                  slot_label(k), req_slots(R[0]).get(k, '')[:40]))
        self._split_folder_consts(rrepl, folder_val)
        self._folder_and_tokens(R[0], rrepl, cls, folder_val, set(var_of.keys()))
        self._folder_and_tokens(L0, lrepl, cls, None, set())
        first = OrderedDict([('request', tpl_for(R[0], rrepl))])
        link_text = []
        for k, name in var_of.items():
            link_text.append('%s ← 목록 항목의 %s' % (slot_label(k), name))
            self.note('ok', '%s의 %s ← 목록 항목의 %s' % ('앞 단계 요청' if link else '다운로드', slot_label(k), name))
        if link and link['redirect']:
            steps.append(first)
            self.note('ok', '#%d %s 요청이 eml 주소로 넘겨 주므로(리다이렉트) 이 요청 하나만 보냅니다.' % (
                R[0].idx, R[0].path))
        elif link:
            first['extract'] = link['extract']
            steps.append(first)
            drepl = dict(link['repl'])
            left = [k for k in d_var_keys if k not in drepl]
            self._epoch_slots(D, left, drepl)
            for k in left:
                self.note('warn', '다운로드 요청의 %s 값은 출처를 찾지 못해 캡처한 값을 그대로 두었습니다.' % slot_label(k))
            self._folder_and_tokens(D[0], drepl, cls, folder_val, set())
            steps.append(OrderedDict([('request', tpl_for(D[0], drepl))]))
            self.note('ok', '두 단계 다운로드입니다: #%d %s 의 응답에서 값을 받아 #%d %s 로 내려받습니다.' % (
                R[0].idx, R[0].path, D[0].idx, D[0].path))
        else:
            steps.append(first)
        ltpl = tpl_for(L0, lrepl)
        self._folder_in_patterns(rule, folder_val, cls)
        profile = self._make_profile(L0, base, folders, ltpl, paging, rule, steps, bool(cls['folder']))
        if any(eml_kind(d) == 'zip' for d in D):
            self.note('info', '다운로드 응답이 zip입니다. 안에 든 eml을 자동으로 꺼냅니다.')
        stages = self._stage_info(L0, rule, D)
        stages['link'] = {'ok': True, 'slot': '' if link else slot_code(primary),
                          'text': ('앞 단계 요청(#%d)의 ' % R[0].idx if link else '') + ', '.join(link_text),
                          'choices': self._slot_choices(D)}
        return {'profile': profile, 'report': self.report, 'stages': stages, 'complete': True, 'linked': True,
                'list_idx': L0.idx, 'download_idx': [d.idx for d in D],
                'session_exs': self._seeds(L0, [R[0], D[-1]])}

    # ---- 단계별 분석: 캡처에 있는 데까지만 만든다 ------------------------

    def _run_staged(self, D, list_idx, id_field, key_slot):
        """값을 따라가 잇지 못했거나 아직 다 갖춰지지 않은 캡처에서, 되는 데까지 규칙을 만든다."""
        didx = [d.idx for d in D]
        stages = OrderedDict()
        stages['list'] = {'ok': False, 'text': ''}
        stages['key'] = {'ok': False, 'text': '목록 요청이 정해지면 고를 수 있습니다.', 'choices': []}
        stages['download'] = self._download_stage(D)
        stages['link'] = {'ok': False, 'text': '', 'slot': '', 'choices': self._slot_choices(D)}
        out = {'profile': None, 'report': self.report, 'stages': stages, 'complete': False, 'linked': False,
               'list_idx': None, 'download_idx': didx, 'session_exs': []}

        # ① 목록 요청과 ② 키
        only = self.by_idx.get(list_idx) if list_idx is not None else None
        cands = self._list_candidates(only)
        if id_field:
            hit = [c for c in cands if any(col[1] == id_field for col in c.get('columns') or [])
                   or c.get('field') == id_field]
            if not hit and only is not None and only.json() is None and only.res_body:
                try:                # 손으로 넣은(또는 앞선 분석이 만든) 정규식
                    rx = re.compile(id_field, re.S)
                    got = set(m.group(1) for m in rx.finditer(only.text())) if rx.groups >= 1 else set()
                except (re.error, IndexError):
                    got = set()
                if got:
                    hit = [{'kind': 'text', 'ex': only, 'field': id_field, 'count': len(got), 'quality': 1.0,
                            'sample': sorted(got)[0], 'name': '지금 쓰는 정규식', 'score': 999}]
                    cands = cands + hit
            cands = hit or cands
        elif D:
            # 다운로드 요청의 파라미터와 이름이 같은 열이 있는 목록을 먼저 본다
            names = set(slot_name(k).lower() for k in req_slots(D[0]) if slot_name(k))
            for c in cands:
                if any(col[1].split('.')[-1].lower() in names for col in c.get('columns') or []):
                    c['score'] += 25
        if not cands:
            if only is not None:
                stages['list']['text'] = ('고르신 #%d 응답에서는 메일 목록으로 볼 만한 것(항목이 되풀이되는 JSON 배열이나 '
                                          '되풀이되는 식별자)을 찾지 못했습니다. 표에서 다른 요청의 "목록"을 골라 보세요.'
                                          % only.idx)
            elif D:
                stages['list']['text'] = ('목록 요청이 아직 없습니다. 웹메일에서 편지함을 눌러 메일 목록이 뜰 때의 요청을 '
                                          '캡처해 "이어 붙이기"로 더해 주세요.')
            else:
                stages['list']['text'] = ('메일 목록으로 볼 만한 응답을 찾지 못했습니다. 편지함을 눌러 목록이 뜰 때의 요청이 '
                                          '캡처에 들어 있는지 보고, 있다면 표에서 그 줄의 "목록"을 직접 골라 주세요.')
            stages['link']['text'] = '목록 요청이 정해지면 이어집니다.'
            self.note('warn', stages['list']['text'])
            return out
        if self._why:
            self.note('warn', self._why)
        cands.sort(key=lambda c: (-c['score'], c['ex'].idx))
        cand = cands[0]
        L0 = cand['ex']
        out['list_idx'] = L0.idx
        fields = OrderedDict()
        if cand['kind'] == 'json':
            cols = cand['columns']
            field = cols[0][1]
            if id_field and self._has_column(L0, cand['apath'], id_field):
                field = id_field
            elif D and not id_field:
                names = set(slot_name(k).lower() for k in req_slots(D[0]) if slot_name(k))
                same = [c[1] for c in cols if c[1].split('.')[-1].lower() in names]
                if same:
                    field = same[0]
            rule = OrderedDict([('type', 'json'), ('items', cand['apath']), ('fields', fields)])
            fields['id'] = field
            self._add_display_fields(L0, cand['apath'], fields)
            self.note('ok', '목록 요청: #%d %s %s' % (L0.idx, L0.method, L0.path))
            self.note('ok', '목록은 JSON이고 항목 배열은 "%s", 메일 키는 "%s" 필드로 잡았습니다%s.' % (
                cand['apath'] or '(최상위)', field,
                '' if id_field == field else ' (이름과 값 모양으로 고른 것 — 아니면 ②에서 바꾸세요)'))
        else:
            field = cand['field']
            if id_field:
                for c in cands:
                    if c['ex'] is L0 and c.get('field') == id_field:
                        cand, field = c, id_field
            rule = OrderedDict([('type', 'regex'), ('fields', fields)])
            fields['id'] = field
            self.note('ok', '목록 요청: #%d %s %s' % (L0.idx, L0.method, L0.path))
            self.note('warn', '목록이 글자(HTML 등)라서 되풀이되는 값 가운데 메일 키로 보이는 것을 정규식으로 잡았습니다'
                              '(%d개). 어림잡은 것이니 "목록 시험"으로 확인하세요. eml 저장 요청을 더하면 정확히 잡힙니다.'
                      % cand['count'])
        r0 = D[0] if D else None
        cls, lrepl, paging, folders, folder_val = self._list_shape(L0, rule, r0)
        base = D[0].base if D else L0.base
        cookies = cookies_of((D[-1] if D else L0).req_headers) or cookies_of(L0.req_headers)

        def tpl_for(ex, repl):
            t = build_template(ex, repl, cookies)
            if ex.base != base:
                t['url'] = ex.base + t['url']
            return t

        # ③ 다운로드 요청과 ④ 키가 들어갈 자리
        steps = []
        if D:
            s0 = req_slots(D[0])
            multi = len(D) >= 2
            varying = [k for k in s0 if any(req_slots(d).get(k) != s0[k] for d in D[1:])]
            slot, how = None, ''
            if key_slot:
                slot = slot_from_code(key_slot, s0)
                how = '고르신 자리'
                if slot is None:
                    self.note('warn', '고르신 자리가 이 다운로드 요청에는 없습니다. ④에서 다시 골라 주세요.')
            if slot is None and not key_slot:
                id_name = fields['id'].split('.')[-1].lower() if rule['type'] == 'json' else ''
                pool = varying if multi else [k for k in s0 if s0[k] != '']
                same = [k for k in pool if id_name and slot_name(k).lower() == id_name]
                if len(same) == 1:
                    slot, how = same[0], '키와 이름이 같은 자리'
                elif multi and len(varying) == 1:
                    slot, how = varying[0], '요청마다 달라지는 자리가 하나뿐'
            if slot is not None:
                rrepl = {slot: [('var', 'id')]}
                left = [k for k in varying if k != slot]
                self._epoch_slots(D, left, rrepl)
                for k in left:
                    self.note('warn', '다운로드 요청의 %s 값도 메일마다 달랐지만 어디서 오는 값인지 몰라 캡처한 값을 '
                                      '그대로 두었습니다. 다운로드 시험이 실패하면 이 값을 확인하세요.' % slot_label(k))
                self._folder_and_tokens(D[0], rrepl, cls, folder_val, set([slot]))
                steps.append(OrderedDict([('request', tpl_for(D[0], rrepl))]))
                stages['link'].update(ok=True, slot=slot_code(slot),
                                      text='%s ← 목록 항목의 id (%s)' % (slot_label(slot), how))
                self.note('ok' if key_slot else 'warn',
                          '다운로드의 %s ← 목록 항목의 id (%s). 값으로 맞춰 본 것은 아니니 "다운로드 시험"으로 꼭 확인하세요.'
                          % (slot_label(slot), how))
            else:
                stages['link']['text'] = ('다운로드 요청의 어느 자리에 키를 넣을지 정하지 못했습니다. '
                                          '아래에서 직접 골라 주세요.')
                self.note('warn', stages['link']['text'])
            if any(eml_kind(d) == 'zip' for d in D):
                self.note('info', '다운로드 응답이 zip입니다. 안에 든 eml을 자동으로 꺼냅니다.')
        else:
            stages['link']['text'] = '다운로드 요청이 생기면 정해집니다.'
            self.note('info', '다운로드 요청은 아직 없습니다. 지금은 "목록 시험"까지 해 볼 수 있습니다. 웹메일에서 메일 '
                              '2~3통의 "eml 저장(원문 내려받기)"을 눌러 캡처한 뒤 "이어 붙이기"로 더하면 이어서 분석합니다.')
        self._folder_and_tokens(L0, lrepl, cls, None, set())
        ltpl = tpl_for(L0, lrepl)
        self._folder_in_patterns(rule, folder_val, cls)
        out['profile'] = self._make_profile(L0, base, folders, ltpl, paging, rule, steps, bool(cls['folder']))
        info = self._stage_info(L0, rule, D, cands)
        stages['list'], stages['key'] = info['list'], info['key']
        out['complete'] = bool(steps)
        out['session_exs'] = self._seeds(L0, [D[0], D[-1]] if D else [])
        return out

    def _download_stage(self, D):
        if not D:
            return {'ok': False, 'text': '아직 없습니다. 웹메일에서 메일 2~3통의 "eml 저장(원문 내려받기)"을 눌러 캡처한 뒤 '
                                         '"이어 붙이기"로 더해 주세요. 이미 캡처에 있는데 못 알아본 것이면 표에서 그 줄의 '
                                         '"받기"를 체크하고 "표에서 고른 요청으로 분석"을 누르세요.'}
        return {'ok': True, 'text': '%s — %s %s (%d개)' % (
            ', '.join('#%d' % d.idx for d in D), D[0].method, D[0].path, len(D))}

    @staticmethod
    def _slot_choices(D):
        """다운로드 요청에서 키를 넣을 수 있는 자리들. 요청마다 달라지는 자리를 앞에 둔다."""
        if not D:
            return []
        s0 = req_slots(D[0])
        rows = []
        for k, v in s0.items():
            if v == '':
                continue
            varies = any(req_slots(d).get(k) != v for d in D[1:])
            rows.append((not varies, {'value': slot_code(k), 'varies': varies,
                                      'label': '%s — 예: %s%s' % (slot_label(k), v[:40], ' (요청마다 다름)' if varies else '')}))
        rows.sort(key=lambda t: t[0])
        return [r for _, r in rows][:40]

    def _rows_of(self, ex, apath):
        for e, ap, rows in self.jindex():
            if e is ex and ap == apath:
                return rows
        return []

    def _has_column(self, ex, apath, rel):
        rows = self._rows_of(ex, apath)
        return bool(rows) and any(r.get(rel, '') != '' for r in rows)

    @staticmethod
    def _id_columns(rows):
        """항목 배열의 열 가운데 메일 키로 쓸 만한 것. [(점수, 열 경로, 견본 값)] 점수 높은 순.

        키라면 모든 항목에 있고 항목마다 달라야 한다.
        """
        n = len(rows)
        order = OrderedDict()
        for r in rows:
            for p in r:
                order.setdefault(p, len(order))
        out = []
        for p, pos in order.items():
            if re.search(r'(^|\.)\d+(\.|$)', p):
                continue
            col = [r.get(p, '') for r in rows]
            if any(v == '' for v in col) or len(set(col)) < n:
                continue
            if any(len(v) > 200 or ' ' in v.strip() for v in col[:60]) or all(v in ('true', 'false') for v in col):
                continue
            name = p.split('.')[-1]
            s = 0.0
            if ID_TAIL_RE.search(name):
                s += 40
            if re.search(r'(mail|msg|message|^mid$)', name, re.I):
                s += 20
            if any(rx.search(name) for _n, rx in FIELD_HINTS):
                s -= 30
            if re.search(r'(thread|conv|folder|box|name|addr|email|preview|body|count|cnt)', name, re.I):
                s -= 20
            if all(v.isdigit() for v in col):
                s += 10
            s -= p.count('.') * 5 + pos * 0.1
            out.append((s, p, col[0]))
        out.sort(key=lambda t: -t[0])
        return out

    def _list_candidates(self, only=None):
        """메일 목록으로 보이는 응답들. only를 주면 그 응답 안에서만 찾는다."""
        out = []
        seen_ex = set()
        for ex, apath, rows in self.jindex():
            if (only is not None and ex is not only) or eml_kind(ex) or not rows:
                continue
            seen_ex.add(ex.idx)
            if any(re.match(r'^\d+(\.|$)', p) for p in rows[0]) or not rows[0]:
                continue            # 항목이 객체가 아닌 배열
            cols = self._id_columns(rows)
            if not cols:
                continue
            names = set(p.split('.')[-1] for r in rows[:5] for p in r)
            hints = sum(1 for _n, rx in FIELD_HINTS[:3] if any(rx.search(nm) for nm in names))
            if only is None and cols[0][0] < 30 and hints < 2:
                continue            # 저절로 고를 때는 그럴듯한 것만
            score = cols[0][0] + min(len(rows), 50) + hints * 15
            if re.search(r'(^|\.)\d+(\.|$)', apath):
                score -= 30
            out.append({'kind': 'json', 'ex': ex, 'apath': apath, 'columns': cols, 'score': score,
                        'count': len(rows)})
        if out:
            return out
        for ex in self.exs:
            if (only is not None and ex is not only) or ex.is_static() or eml_kind(ex) or not ex.res_body:
                continue
            if ex.json() is not None or len(ex.res_body) > 3000000:
                continue
            out.extend(self._text_guesses(ex))
        return out

    def _text_guesses(self, ex):
        """글자(HTML 등) 응답에서 되풀이되는 '메일 키처럼 생긴 값'을 찾아 정규식으로 만든다."""
        text = ex.text()
        groups = OrderedDict()

        def add(tag, name, v, bonus):
            if v.isdigit():
                shape = 'N'
            elif len(v) >= 16:
                shape = 'T'
            else:
                shape = re.sub(r'\d+', '0', v)
            g = groups.setdefault((tag, name, shape), {'vals': OrderedDict(), 'bonus': bonus})
            g['vals'][v] = 1

        val = r'''([0-9A-Za-z_\-.:|%@+]{1,80})'''
        for m in re.finditer(r'''(?<![\w\-])([A-Za-z_][\w\-]{0,40})\s*=\s*["']?''' + val, text):
            if ID_NAME_RE.search(m.group(1)) and not re.search(r'(width|valid|video|hidden)', m.group(1), re.I):
                add('attr', m.group(1), m.group(2), 40 if ID_TAIL_RE.search(m.group(1)) else 15)
        for m in re.finditer(r'<input\b[^>]{0,400}>', text, re.I):
            tag = m.group(0)
            if re.search(r'''type\s*=\s*["']?checkbox''', tag, re.I):
                mv = re.search(r'''\bvalue\s*=\s*["']?''' + val, tag, re.I)
                mn = re.search(r'''\bname\s*=\s*["']?([\w\-\[\]]+)''', tag, re.I)
                if mv:
                    add('check', mn.group(1) if mn else '', mv.group(1), 45)
        for m in re.finditer(r'''(?<![\w.])([A-Za-z_]\w{2,40})\(\s*["']?''' + val + r'''["']?\s*[,)]''', text):
            if re.search(r'(read|view|open|show|detail|mail|msg|down|eml)', m.group(1), re.I):
                add('call', m.group(1), m.group(2), 30)
        ranked = []
        for (tag, name, shape), g in groups.items():
            vals = list(g['vals'].keys())
            if len(vals) < 2 or (shape != 'N' and shape != 'T' and '0' not in shape):
                continue
            pre = g['bonus'] + min(len(vals), 50) + (10 if shape == 'N' else 0)
            if re.search(r'(mail|msg|message)', name, re.I):
                pre += 20
            ranked.append((pre, name, vals))
        ranked.sort(key=lambda t: -t[0])
        out, seen = [], set()
        for pre, name, vals in ranked[:8]:
            got = derive_regex([(text, vals[0]), (text, vals[1])])
            if not got or got[0] in seen:
                continue
            pat, n, q = got
            seen.add(pat)
            score = pre + q * 20 - (25 if n > len(vals) * 2 else 0)
            out.append({'kind': 'text', 'ex': ex, 'field': pat, 'count': n, 'quality': q,
                        'sample': vals[0], 'name': name, 'score': score})
        return out

    def _stage_info(self, L0, rule, D, cands=None):
        """화면에 보여 줄 단계별 상태(①목록 ②키 ③다운로드). 견본 값은 여기에만 넣는다."""
        st = OrderedDict()
        n = len(self._items_of(L0, rule))
        st['list'] = {'ok': True, 'text': '#%d %s %s — 이 응답에서 메일 %d건을 읽었습니다' % (
            L0.idx, L0.method, L0.path, n)}
        field = rule['fields']['id']
        key = {'ok': n > 0, 'kind': rule['type'], 'field': field, 'choices': []}
        if rule['type'] == 'json':
            rows = self._rows_of(L0, rule.get('items', ''))
            sample = ''
            for r in rows:
                if r.get(field, '') != '':
                    sample = r[field]
                    break
            key['text'] = '목록 항목의 "%s" 값 (예: %s)' % (field, sample[:40])
            for _s, p, v in self._id_columns(rows)[:15]:
                key['choices'].append({'value': p, 'label': '%s — 예: %s' % (p, v[:40])})
            if not any(c['value'] == field for c in key['choices']):
                key['choices'].insert(0, {'value': field, 'label': '%s — 예: %s' % (field, sample[:40])})
        else:
            key['text'] = '정규식으로 뽑습니다: %s' % field[:120]
            for c in cands or []:
                if c.get('kind') == 'text' and c['ex'] is L0:
                    key['choices'].append({'value': c['field'], 'label': '%s — 예: %s (%d개)' % (
                        c.get('name') or '값', c.get('sample', '')[:40], c['count'])})
            if not any(c['value'] == field for c in key['choices']):
                key['choices'].insert(0, {'value': field, 'label': '지금 쓰는 정규식'})
        st['key'] = key
        st['download'] = self._download_stage(D)
        return st

    def _seeds(self, L0, last):
        """세션으로 빌려 쓸 요청들. 같은 호스트의 요청을 차례로 흡수해 가장 최근 로그인 상태를 만든다."""
        seeds = []
        for e in self.exs:
            if e.host == L0.host and not e.is_static() and hget(e.req_headers, 'cookie'):
                seeds.append(e.idx)
        seeds = seeds[-30:]
        for e in [L0] + list(last):     # 목록·다운로드 요청의 헤더와 토큰이 마지막에 남게
            if e.idx in seeds:
                seeds.remove(e.idx)
            seeds.append(e.idx)
        return seeds

    @staticmethod
    def _make_profile(L0, base, folders, ltpl, paging, rule, steps, has_folder):
        profile = OrderedDict()
        profile['version'] = 1
        profile['name'] = L0.host
        profile['base_url'] = base
        profile['http'] = OrderedDict([('verify_tls', True), ('tls_legacy', False), ('proxy', ''),
                                       ('timeout', 60), ('delay', 0.5), ('retries', 2)])
        profile['session'] = OrderedDict([
            ('expired_markers', ['(?i)type\\s*=\\s*["\']?password']), ('prefetch', [])])
        profile['folders'] = folders
        lst = OrderedDict([('request', ltpl)])
        if paging:
            lst['paging'] = paging
        lst['parse'] = rule
        profile['list'] = lst
        profile['download'] = OrderedDict([('steps', steps), ('unwrap', '')])
        profile['key'] = '{{folder}}/{{id}}' if has_folder else '{{id}}'
        return profile

    @staticmethod
    def _folder_in_patterns(rule, folder_val, cls):
        """정규식 목록에서 패턴 앞머리에 박힌 편지함 값은 편지함마다 달라져야 한다."""
        if not folder_val or rule['type'] != 'regex':
            return
        fields = rule['fields']
        lit = re.escape(folder_val).replace('\\ ', ' ')
        fname = slot_name(cls['folder'][0])
        for name in list(fields.keys()):
            if len(folder_val) >= 2 and lit in fields[name]:
                fields[name] = fields[name].replace(lit, '{{folder|re}}')
            elif fname:
                fields[name] = re.sub(r'(?<![0-9A-Za-z_])(%s=)%s(?![0-9A-Za-z])' % (re.escape(re.escape(fname)), re.escape(lit)),
                                      lambda m: m.group(1) + '{{folder|re}}', fields[name])

    def _list_shape(self, L0, rule, r0):
        """목록 요청끼리 비교해 쪽·편지함·시각 자리를 가린다. (cls, 바꿀 자리, paging, folders, 편지함 값)"""
        fam = self._list_family(L0, rule)
        cls = self._classify_list(L0, fam, rule, r0)
        lrepl = {}
        paging = None
        if cls['paging']:
            pv = OrderedDict()
            for n, (key, info) in enumerate(cls['paging'].items()):
                name = 'page' if n == 0 else 'page%d' % (n + 1)
                pv[name] = OrderedDict([('start', info['start']), ('step', info['step'])])
                lrepl[key] = [('var', name)]
                self.note('warn' if info.get('guess') else 'ok', '쪽 넘김: %s = %d부터 %d씩 %s' % (
                    slot_label(key), info['start'], info['step'],
                    '(이름으로 추정 — "목록 시험"에서 2쪽이 맞게 나오는지 확인)' if info.get('guess') else
                    '(캡처에서 본 값: %s)' % ', '.join(str(x) for x in info['seen'])))
            paging = OrderedDict([('vars', pv), ('max_pages', 2000)])
        else:
            self.note('warn', '쪽을 넘기는 파라미터를 찾지 못했습니다. 목록 2쪽으로 넘어가는 요청까지 캡처하면 '
                              '자동으로 잡힙니다. 지금은 첫 화면에 보이는 메일만 받습니다.')
        folder_val = None
        folders = [OrderedDict([('name', '기본'), ('value', '')])]
        if cls['folder']:
            fkey, fvals = cls['folder']
            lrepl[fkey] = [('var', 'folder')]
            folder_val = req_slots(L0).get(fkey)
            folders = [OrderedDict([('name', v), ('value', v)]) for v in fvals]
            if cls.get('folder_guess'):
                self.note('info', '편지함 구분: %s (이름으로 추정, 본 값: %s). 다른 편지함도 받으려면 그 편지함의 목록을 '
                                  '열어 캡처에 더하거나, 프로파일의 folders에 값을 직접 추가하세요.' % (
                                      slot_label(fkey), ', '.join(fvals)))
            else:
                self.note('ok', '편지함 구분: %s (본 값: %s) — 이름은 프로파일의 folders에서 바꿀 수 있습니다.' % (
                    slot_label(fkey), ', '.join(fvals)))
        else:
            self.note('info', '편지함을 가르는 파라미터는 못 찾았습니다(캡처에 편지함이 하나뿐). 다른 편지함의 목록도 '
                              '열어서 캡처하면 여러 편지함을 받을 수 있습니다.')
        for key, name in cls['epoch']:
            lrepl[key] = [('var', name)]
        for key in cls['other']:
            self.note('warn', '목록 요청에서 %s 값이 요청마다 달랐지만 뜻을 알 수 없어 그대로 두었습니다.' % slot_label(key))

        return cls, lrepl, paging, folders, folder_val

    # ---- 보조 ----------------------------------------------------------

    @staticmethod
    def _epoch_slots(R, keys, repl):
        """요청 시각(밀리초·초)으로 보이는 자리를 자리표시자로."""
        for k in list(keys):
            vals = [req_slots(d).get(k, '') for d in R]
            if all(re.match(r'^1\d{12}$', v) for v in vals):
                repl[k] = [('var', 'now_ms')]
                keys.remove(k)
            elif all(re.match(r'^1\d{9}$', v) for v in vals):
                repl[k] = [('var', 'now_s')]
                keys.remove(k)

    @staticmethod
    def _split_folder_consts(repl, folder_val):
        """'INBOX:{{id}}' 처럼 고정 글자 안에 박힌 편지함 값을 {{folder}}로 떼어 낸다."""
        if not folder_val or len(folder_val) < 2:
            return
        for k, parts in list(repl.items()):
            new = []
            for kind, val in parts:
                if kind == 'const' and folder_val in val:
                    a, _, b = val.partition(folder_val)
                    if (not a or not a[-1].isalnum()) and (not b or not b[0].isalnum()):
                        if a:
                            new.append(('const', a))
                        new.append(('var', 'folder'))
                        if b:
                            new.append(('const', b))
                        continue
                new.append((kind, val))
            repl[k] = new

    @staticmethod
    def _field_name(rel, fields):
        base = re.sub(r'[^0-9A-Za-z_]', '_', str(rel).split('.')[-1]) or 'f'
        if base in ('id', 'folder', 'page') or base in fields or re.match(r'^(k|x)\d+$', base):
            n = 2
            while '%s%d' % (base, n) in fields:
                n += 1
            base = '%s%d' % (base, n)
        return base

    def _add_display_fields(self, L0, apath, fields):
        arr = jget(L0.json(), apath)
        if not isinstance(arr, list) or not arr or not isinstance(arr[0], dict):
            return
        leaves = [(p, v) for p, v in json_leaves(arr[0]) if not re.search(r'(^|\.)\d+(\.|$)', p)]
        used = set(fields.values())
        for name, rx in FIELD_HINTS:
            if name in fields:
                continue
            cands = [p for p, v in leaves if rx.search(p) and p not in used
                     and v not in (None, '') and not isinstance(v, bool)]
            if cands:
                # 끝 이름이 맞는 것 먼저, 그다음 얕은 것. sender.name 처럼 묶인 값은 이름 쪽을 먼저.
                cands.sort(key=lambda p: (not rx.search(p.split('.')[-1]) and not p.endswith('.name'),
                                          p.count('.'), len(p)))
                fields[name] = cands[0]
                used.add(cands[0])

    def _items_of(self, ex, rule):
        try:
            return parse_items(rule, ex.text(), {'folder': ''}, None)
        except Exception:
            return []

    def _list_family(self, L0, rule):
        """목록 요청 L0와 같은 종류의 요청들(쪽·편지함만 다른 것)."""
        keys = tuple(req_slots(L0).keys())
        segs = L0.path.split('/')
        fam = []
        probe = rule
        if rule['type'] == 'regex':
            # 편지함 이름이 패턴에 박혀 있을 수 있으므로 가족 판정은 식별자 패턴만으로
            probe = OrderedDict([('type', 'regex'), ('fields', OrderedDict([('id', rule['fields']['id'])]))])
        for ex in self.exs:
            if ex.method != L0.method or ex.host != L0.host or ex.is_static() or eml_kind(ex):
                continue
            if ex is not L0:
                if tuple(req_slots(ex).keys()) != keys:
                    continue
                s2 = ex.path.split('/')
                if len(s2) != len(segs) or sum(1 for a, b in zip(segs, s2) if a != b) > 1:
                    continue
                if ex.path == L0.path:
                    if rule['type'] == 'json' and jget(ex.json(), rule.get('items', '')) is None:
                        continue
                elif not self._items_of(ex, probe):
                    continue
            fam.append(ex)
        return fam

    def _which_is_folder(self, L0, fam, rule, keys, r0):
        """쪽 후보들 가운데 사실은 편지함 번호인 것을 고른다. 못 가리면 []."""
        s0 = req_slots(L0)
        # (1) 다운로드 쪽 요청에 같은 이름·같은 값으로 실려 가는 것은 편지함이다
        if r0 is not None:
            hit = []
            for key in keys:
                name = slot_name(key)
                if name and any(slot_name(k2) == name and v2 == s0[key] for k2, v2 in req_slots(r0).items()):
                    hit.append(key)
            if hit and len(hit) < len(keys):
                return hit
        # (2) 쪽을 넘기면 식별자가 바로 이어지고, 편지함을 바꾸면 동떨어진 값이 나온다
        def nums(ex):
            out = []
            for it in self._items_of(ex, rule):
                if not it.get('id', '').isdigit():
                    return []
                out.append(int(it['id']))
            return out

        a = nums(L0)
        if len(a) < 2:
            return []
        span = max(a) - min(a)
        tight = {}
        for key in keys:
            for m in fam:
                sm = req_slots(m)
                if m is L0 or sm.get(key) == s0[key]:
                    continue
                if any(sm.get(k) != s0[k] for k in keys if k != key):
                    continue
                b = nums(m)
                if b:
                    gap = min(a) - max(b) if max(b) < min(a) else (min(b) - max(a) if min(b) > max(a) else -1)
                    tight[key] = 0 < gap <= max(span, 1)
                break
        if len(tight) == len(keys) and any(tight.values()) and not all(tight.values()):
            return [k for k in keys if not tight[k]]
        return []

    def _classify_list(self, L0, fam, rule, r0=None):
        s0 = req_slots(L0)
        res = {'paging': OrderedDict(), 'folder': None, 'epoch': [], 'other': []}

        def take_folder(key, vals):
            name = slot_name(key)
            if res['folder'] is None:
                res['folder'] = (key, vals)
            elif FOLDER_NAME_RE.search(name) and not FOLDER_NAME_RE.search(slot_name(res['folder'][0])):
                res['other'].append(res['folder'][0])
                res['folder'] = (key, vals)
            else:
                res['other'].append(key)

        seen_vals = {}
        for key in s0:
            vals = []
            for m in fam:
                v = req_slots(m).get(key)
                if v is not None and v not in vals:
                    vals.append(v)
            if len(vals) < 2:
                continue
            seen_vals[key] = vals
            name = slot_name(key)
            if all(re.match(r'^\d{1,9}$', v) for v in vals):
                nums = sorted(int(v) for v in vals)
                diffs = [b - a for a, b in zip(nums, nums[1:])]
                step = min(diffs)
                prog = all(d % step == 0 for d in diffs)
                looks_page = bool(PAGE_NAME_RE.match(name))
                looks_folder = bool(FOLDER_NAME_RE.search(name)) and not looks_page
                if looks_page or (prog and not looks_folder and
                                  (nums[0] in (0, 1) or step in (1, 10, 15, 20, 25, 30, 40, 50, 100))):
                    start = nums[0]
                    if start not in (0, 1):
                        start = 1 if step == 1 else nums[0] % step
                    res['paging'][key] = {'start': start, 'step': step, 'seen': nums, 'named': looks_page}
                    continue
            if all(re.match(r'^1\d{12}$', v) for v in vals):
                res['epoch'].append((key, 'now_ms'))
                continue
            if all(re.match(r'^1\d{9}$', v) for v in vals):
                res['epoch'].append((key, 'now_s'))
                continue
            take_folder(key, vals)
        # 숫자로 된 편지함 번호는 쪽 번호와 헷갈린다. 쪽 후보가 여럿이면 가려낸다.
        if len(res['paging']) > 1:
            if any(i['named'] for i in res['paging'].values()):
                demote = [k for k, i in res['paging'].items() if not i['named']]
            else:
                demote = self._which_is_folder(L0, fam, rule, list(res['paging'].keys()), r0)
                if not demote:
                    self.note('warn', '목록 요청에서 숫자 파라미터 %s 이(가) 함께 바뀌었는데 어느 것이 쪽이고 어느 것이 '
                                      '편지함 번호인지 가리지 못해 모두 쪽으로 두었습니다. README의 "쪽과 편지함이 '
                                      '뒤바뀌었을 때"를 보고 고쳐 주세요.' % ', '.join(
                                          slot_label(k) for k in res['paging']))
            for key in demote:
                del res['paging'][key]
                take_folder(key, seen_vals[key])
        if not res['paging']:
            n_items = len(self._items_of(L0, rule))
            for key, v in s0.items():
                name = slot_name(key)
                if key not in seen_vals and PAGE_NAME_RE.match(name) and re.match(r'^\d{1,7}$', v):
                    if OFFSET_NAME_RE.search(name):
                        info = {'start': 0, 'step': max(n_items, 1), 'seen': [int(v)], 'guess': True}
                    else:
                        info = {'start': int(v) if v in ('0', '1') else 1, 'step': 1,
                                'seen': [int(v)], 'guess': True}
                    res['paging'][key] = info
                    break
        if res['folder'] is None:
            # 편지함을 하나만 캡처했어도 이름이 분명하면 편지함 자리로 본다(값만 바꿔 다른 편지함을 받을 수 있게)
            for key, v in s0.items():
                name = slot_name(key)
                if key in seen_vals or key in res['paging'] or not name or v == '' or len(v) > 80:
                    continue
                if SOLO_FOLDER_RE.search(name):
                    res['folder'] = (key, [v])
                    res['folder_guess'] = True
                    break
        return res

    def _folder_and_tokens(self, ex, repl, cls, folder_val, taken):
        """안 바뀌는 자리 중 편지함 값과 세션 토큰을 자리표시자로 바꾼다."""
        fkey = cls['folder'][0] if cls['folder'] else None
        fname = slot_name(fkey) if fkey else None
        for key, v in req_slots(ex).items():
            if key in repl or key in taken:
                continue
            name = slot_name(key)
            if folder_val is not None and v == folder_val and v != '':
                same_name = bool(fname) and name == fname
                same_seg = fkey is not None and fkey[0] == 'path' and key[0] == 'path' and key[1] == fkey[1]
                if same_name or same_seg or (len(v) >= 3 and not v.isdigit()):
                    repl[key] = [('var', 'folder')]
                    continue
            if name and TOKEN_NAME_RE.search(name) and len(v) >= 8:
                repl[key] = [('var', 'session.param.%s' % name)]
                self.note('info', '%s 은(는) 세션 토큰으로 보고, 붙여 넣은 세션에서 같은 이름의 값을 따라 쓰게 했습니다.'
                          % slot_label(key))

    def _find_chain(self, vals, R, rule, psrc, fields, folder_val, cls, cookies, n):
        """목록에서 이어지는 요청의 일부 값이 '또 다른 앞 단계 요청'의 응답에서 온 경우."""
        for fam, members in self._prior_families(R).items():
            cover = self._cover(members, vals, R,
                                lambda ex, v: bool(ex.res_body) and bool(_occurrences(ex.text(), v, 1)))
            if not cover:
                continue
            rule_x = self._extract_rule(cover, vals)
            if not rule_x:
                continue
            # 앞 단계 요청의 달라지는 자리를 목록 항목 필드로 연결
            repl = {}
            for key in req_slots(cover[0]):
                cv = [req_slots(c).get(key, '') for c in cover]
                if len(set(cv)) < 2:
                    continue
                if psrc['kind'] == 'json':
                    src = self.find_json(cv, cover, restrict=(psrc['family'], psrc['apath']))
                    if src:
                        name = None
                        for fn, rel in fields.items():
                            if rel == src['rel']:
                                name = fn
                        if name is None:
                            name = self._field_name(src['rel'], fields)
                            fields[name] = src['rel']
                        repl[key] = [('var', name)]
                else:
                    ids = [self._items_of(e, rule) for e in psrc['exs']]
                    if all(any(it.get('id') == v for it in lst) for v, lst in zip(cv, ids)):
                        repl[key] = [('var', 'id')]
            if not repl:
                continue
            self._folder_and_tokens(cover[0], repl, cls, folder_val, set())
            name = 'k%d' % n
            return {'ex': cover[0], 'name': name, 'request': build_template(cover[0], repl, cookies),
                    'extract': OrderedDict([(name, rule_x)])}
        return None
