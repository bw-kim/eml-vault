#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""src/ 의 조각들을 이어 붙여 반입용 단일 파일 emlvault.py 를 만든다.

    python build.py

만든 뒤 파이썬 3.7 문법으로 읽히는지, 화면(HTML)이 그대로 들어갔는지 확인한다.
"""
import ast
import glob
import io
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, 'src')
OUT = os.path.join(HERE, 'emlvault.py')


def main():
    parts = sorted(glob.glob(os.path.join(SRC, '[0-9][0-9]_*.py')))
    with io.open(os.path.join(SRC, 'ui.html'), 'r', encoding='utf-8', newline='') as f:
        ui = f.read().replace('\r\n', '\n')
    if "'''" in ui or ui.rstrip().endswith('\\'):
        sys.exit("ui.html 안에 ''' 가 있거나 역슬래시로 끝납니다. 고쳐 주세요.")
    chunks = []
    for p in parts:
        with io.open(p, 'r', encoding='utf-8', newline='') as f:
            chunks.append(f.read().replace('\r\n', '\n').rstrip('\n') + '\n')
    code = '\n'.join(chunks)
    marker = "UI_HTML = '__UI_HTML__'"
    if code.count(marker) != 1:
        sys.exit('UI_HTML 자리표시를 찾지 못했습니다.')
    code = code.replace(marker, "UI_HTML = r'''" + ui + "'''")
    # 3.7 문법으로 읽히는지
    try:
        ast.parse(code, filename='emlvault.py', feature_version=(3, 7))
    except SyntaxError as e:
        sys.exit('파이썬 3.7 문법 오류: %s (줄 %s)' % (e.msg, e.lineno))
    with io.open(OUT, 'w', encoding='utf-8', newline='\n') as f:
        f.write(code)
    # 화면이 그대로 들어갔는지
    ns = {'__name__': 'emlvault_build_check'}
    exec(compile(code, OUT, 'exec'), ns)
    if ns['UI_HTML'] != ui:
        sys.exit('화면(HTML)이 원본과 다르게 들어갔습니다.')
    print('만들었습니다: %s (%d줄, %.0f KB)' % (OUT, code.count('\n') + 1, len(code.encode('utf-8')) / 1024.0))


if __name__ == '__main__':
    main()
