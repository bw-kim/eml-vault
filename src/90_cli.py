
# ---------------------------------------------------------------- 명령줄

def _default_data_dir():
    return os.path.join(os.path.dirname(os.path.abspath(sys.argv[0] or '.')), 'emlvault_data')


def _read_file(path):
    with open(path, 'rb') as f:
        return f.read()


def cmd_analyze(app, args):
    app.load_capture_bytes(_read_file(args.capture), os.path.basename(args.capture))
    res = app.analyze()
    for r in res['report']:
        print('[%s] %s' % ({'ok': '확인', 'warn': '주의', 'info': '참고', 'err': '오류'}.get(r['level'], r['level']), r['text']))
    if not res['complete']:
        print('')
        print('아직 다 갖춰지지 않았습니다. 지금까지:')
        names = (('list', '1. 목록 요청'), ('key', '2. 메일 키'), ('download', '3. 다운로드 요청'), ('link', '4. 키가 들어갈 파라미터'))
        for k, title in names:
            st = res['stages'].get(k) or {}
            print('  [%s] %s: %s' % ('됨' if st.get('ok') else '아직', title, st.get('text', '')))
        if res['profile']:
            print('')
            print(json.dumps(res['profile'], ensure_ascii=False, indent=2))
            print('\n(목록까지만 만들어진 규칙이라 저장하지 않았습니다. 빠진 요청을 한 캡처 파일에 함께 담아 다시 분석하세요.)')
        return 1
    text = json.dumps(res['profile'], ensure_ascii=False, indent=2)
    if args.save:
        app.save_profile_text(text)
        print('프로파일을 저장했습니다: %s' % app.profile_path)
    else:
        print(text)
        print('\n(저장하려면 --save 를 붙이세요)')
    return 0


def cmd_sync(app, args):
    if args.session:
        app.session.load_text(decode_bytes(_read_file(args.session)))
        if args.remember:
            app.save_session()
            print('세션을 저장해 두었습니다%s: %s' % ('' if app.session_encrypted else '(암호화 안 됨)', app.session_path))
    elif app.session.is_set():
        print('저장해 둔 세션을 씁니다.')
    elif not ((app.profile or {}).get('session') or {}).get('needed', True):
        print('이 규칙은 세션 없이 보냅니다.')
    else:
        raise EVError((app.session_note + ' ' if app.session_note else '') +
                      '세션이 없습니다. --session 파일을 주세요(--remember 를 붙이면 저장해 두고 다음부터는 생략할 수 있습니다).')
    app.job.echo = True
    try:
        app.job.run_sync(args.folder or None, 'full' if args.full else 'quick', dry=args.dry)
    except SessionExpired as e:
        print('세션 문제: %s' % e)
        return 2
    return 0


def cmd_run(app, args):
    f = app.flows.find(args.flow)
    app.job.echo = True
    mode = 'count' if args.count else ('full' if args.full else 'quick')
    waited = 0
    while not args.force and app.flows.edit_age(f['id']) < EDIT_QUIET and waited < 300:
        # 작업 스케줄러가 부른 때 화면에서 고치는 중이면 반쯤 고친 모양으로 돌지 않게 잠깐 기다린다(최대 5분)
        if not waited:
            print('방금 고친 프로젝트라 고치기를 멈추고 %d초가 지날 때까지 기다립니다…' % EDIT_QUIET)
        time.sleep(5)
        waited += 5
    try:
        app.flows.run_job(f['id'], mode, args.max, '명령줄', skip_dead=not args.force)
    except RunBusy as e:
        print(str(e))
        return 4
    except SessionExpired as e:
        print('세션이 만료됐습니다: %s' % e)
        print('화면의 프로젝트 탭 아래 "세션"에 새 요청을 붙여 넣고 "이 PC에 저장"을 켜 두면 다음부터 연결됩니다.')
        return 2
    st = app.flows.state(f['id'])
    return 0 if st.get('state') == 'done' else 3


def cmd_search(app, args):
    r = app.store.search(q=args.query or '', subject=args.subject or '', frm=getattr(args, 'from') or '',
                         to=args.to or '', body=args.body or '', attach=args.attach or '',
                         date_from=args.since or '', date_to=args.until or '', limit=args.limit)
    print('%d통 찾음%s' % (r['total'], '' if r['total'] <= args.limit else ' (앞의 %d통만 표시)' % args.limit))
    for m in r['rows']:
        print('%s  %s  %s%s' % (m['date_local'], (m['from_name'] or m['from_addr'] or '')[:16],
                               m['subject'] or '(제목 없음)', '  [첨부 %d]' % m['attach_count'] if m['attach_count'] else ''))
        if args.paths:
            row = app.store.mail_row(m['id'])
            print('    ' + app.store.mail_path(row))
    return 0


def cmd_structure(app, args):
    app.load_capture_bytes(_read_file(args.capture), os.path.basename(args.capture))
    try:
        app.analyze()
    except EVError as e:
        print('(자동 분석은 실패했습니다: %s)' % str(e).split('\n')[0])
    text = structure_report(app.capture, app.analysis)
    out = args.out or 'structure.txt'
    with open(out, 'w', encoding='utf-8') as f:
        f.write(text)
    print('값을 가린 구조 요약을 저장했습니다: %s (%d줄)' % (os.path.abspath(out), text.count('\n') + 1))
    return 0


def cmd_demo(args):
    httpd, box = start_demo_server(args.demo_port)
    port = httpd.server_address[1]
    out_dir = os.path.abspath(args.out or '.')
    if not os.path.isdir(out_dir):
        os.makedirs(out_dir)
    for style in ('json', 'html'):
        path = os.path.join(out_dir, 'demo_capture_%s.xml' % style)
        with open(path, 'wb') as f:
            f.write(demo_capture(port, box, style))
        print('캡처 견본을 만들었습니다: %s' % path)
    print('')
    print('연습용 가짜 웹메일이 떠 있습니다: http://127.0.0.1:%d/  (메일 %d통)' % (port, box.total()))
    print('다른 명령 창에서 이렇게 해 보세요.')
    print('  1) python %s --data demo_data' % os.path.basename(sys.argv[0]))
    print('  2) 화면의 "프로젝트" 탭 → 새 프로젝트 → "메일 수집 템플릿"')
    print('  3) Burp를 거쳐 위 주소의 "브라우저로 로그인해서 목록 보기"를 열고, 목록 요청과 eml 받기 요청을')
    print('     목록·내려받기 노드에 붙여 넣기 → 노드마다 "테스트" → ▶ 실행, 그다음 "검색"')
    print('  (캡처 견본 XML은 명령줄 analyze 로 예전 방식 규칙을 만들어 볼 때 씁니다)')
    print('  새 메일 도착 흉내: http://127.0.0.1:%d/demo/add?n=3' % port)
    print('  세션 만료 흉내:   http://127.0.0.1:%d/demo/expire  (새 세션 값은 첫 화면에 보입니다)' % port)
    print('끝내려면 Ctrl+C')
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print('\n끝냅니다.')
    finally:
        httpd.shutdown()
        httpd.server_close()
    return 0


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors='replace')
        except Exception:
            pass
    ap = argparse.ArgumentParser(
        prog='emlvault',
        description='%s %s — 웹메일의 eml을 미수집 항목만 내려받아 보관하고 검색합니다. '
                    '명령 없이 실행하면 화면이 열립니다.' % (APP_NAME, VERSION))
    ap.add_argument('--data', help='보관함 폴더 (기본: 이 파일 옆의 emlvault_data)')
    ap.add_argument('--port', type=int, default=8765, help='화면 포트 (기본 8765)')
    ap.add_argument('--no-browser', action='store_true', help='브라우저를 자동으로 열지 않음')
    sub = ap.add_subparsers(dest='cmd', metavar='명령')
    sub.add_parser('ui', help='화면 열기 (기본)')
    s = sub.add_parser('analyze', help='캡처(Burp XML/HAR)를 분석해 프로파일 만들기')
    s.add_argument('capture')
    s.add_argument('--save', action='store_true', help='보관함 폴더에 profile.json으로 저장')
    s = sub.add_parser('sync', help='화면 없이 받기')
    s.add_argument('--session', help='Burp에서 복사한 요청 원문(또는 Cookie 줄)을 저장한 글 파일. 저장해 둔 세션이 있으면 생략')
    s.add_argument('--remember', action='store_true', help='--session 으로 준 세션을 이 PC에 저장(윈도우 계정으로 암호화)')
    s.add_argument('--full', action='store_true', help='전체 확인 후 수집 (기본은 새 메일만)')
    s.add_argument('--folder', action='append', help='받을 편지함 값 (여러 번 줄 수 있음, 기본은 전부)')
    s.add_argument('--dry', action='store_true', help='받지 않고 안 받은 메일 수만 세기')
    sub.add_parser('flows', help='저장한 프로젝트 목록')
    s = sub.add_parser('run', help='프로젝트 하나를 화면 없이 돌리기 (작업 스케줄러에 걸 때)')
    s.add_argument('flow', help='프로젝트 이름 또는 id')
    s.add_argument('--full', action='store_true', help='전체 확인 후 수집 (기본은 신규만 수집)')
    s.add_argument('--count', action='store_true', help='받지 않고 미수집 항목만 세기')
    s.add_argument('--max', type=int, default=0, help='이번에 받을 최대 개수 (0이면 끝까지)')
    s.add_argument('--force', action='store_true', help='세션이 만료된 것으로 기록돼 있거나 방금 고친 프로젝트여도 바로 실행 (기본은 새 세션이 들어올 때까지 건너뛰고, 고친 지 1분이 안 됐으면 기다림)')
    s = sub.add_parser('search', help='명령줄에서 검색')
    s.add_argument('query', nargs='?', default='')
    s.add_argument('--subject')
    s.add_argument('--from')
    s.add_argument('--to')
    s.add_argument('--body')
    s.add_argument('--attach')
    s.add_argument('--since', help='YYYY-MM-DD 부터')
    s.add_argument('--until', help='YYYY-MM-DD 까지')
    s.add_argument('--limit', type=int, default=30)
    s.add_argument('--paths', action='store_true', help='eml 파일 경로도 표시')
    s = sub.add_parser('import', help='이미 받아 둔 eml 폴더를 보관함에 저장')
    s.add_argument('dir')
    sub.add_parser('reindex', help='검색 색인 재생성')
    s = sub.add_parser('structure', help='캡처에서 값을 가린 구조 요약 만들기')
    s.add_argument('capture')
    s.add_argument('-o', '--out')
    s = sub.add_parser('demo', help='연습용 가짜 웹메일 띄우기')
    s.add_argument('--demo-port', dest='demo_port', type=int, default=8766, help='가짜 웹메일 포트 (기본 8766)')
    s.add_argument('--out', help='캡처 견본을 둘 폴더 (기본: 현재 폴더)')
    s = sub.add_parser('selftest', help='이 PC에서 제대로 도는지 자가 시험')
    s.add_argument('--keep', action='store_true', help='시험 자료를 지우지 않음')
    args = ap.parse_args(argv)

    if args.cmd == 'selftest':
        return 0 if run_selftest(args.keep) else 1
    if args.cmd == 'demo':
        return cmd_demo(args)
    data_dir = args.data or _default_data_dir()
    app = None
    try:
        app = App(data_dir)
        if args.cmd in (None, 'ui'):
            if app.profile_error:
                print('주의: ' + app.profile_error)
            serve_ui(app, args.port, not args.no_browser)
            return 0
        if args.cmd == 'analyze':
            return cmd_analyze(app, args)
        if args.cmd == 'sync':
            return cmd_sync(app, args)
        if args.cmd == 'flows':
            for f in app.flows.list():
                st = app.flows.state(f['id'])
                sc = f.get('schedule') or {}
                print('%s  %s  (노드 %d개%s)  최근 실행: %s %s' % (
                    f['id'], f['name'], len(f.get('nodes') or []),
                    ', 예약 ' + schedule_text(sc) if sc.get('on') else '',
                    st.get('last_end') or '-', st.get('message') or ''))
            return 0
        if args.cmd == 'run':
            return cmd_run(app, args)
        if args.cmd == 'search':
            return cmd_search(app, args)
        if args.cmd == 'structure':
            return cmd_structure(app, args)
        if args.cmd == 'import':
            app.job.echo = True
            app.job.run_import(args.dir)
            return 0
        if args.cmd == 'reindex':
            app.job.echo = True
            app.job.run_reindex()
            return 0
        ap.print_help()
        return 1
    except EVError as e:
        print('오류: %s' % e)
        return 1
    finally:
        if app is not None and args.cmd not in (None, 'ui'):
            app.store.close()


if __name__ == '__main__':
    sys.exit(main())
