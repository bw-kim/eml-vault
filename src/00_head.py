#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
EML 보관함 (emlvault)

웹메일의 "eml 저장" 기능을 자동으로 돌려서 아직 받지 않은 메일만 내려받고,
받은 메일을 제목·본문·보낸사람·받는사람·첨부파일명으로 검색하는 도구.

- 파이썬 표준 라이브러리만 사용한다(pip 설치 없음). 파이썬 3.7 이상.
- Burp Suite에서 저장한 항목(XML)이나 브라우저 HAR을 읽어 목록 요청과
  eml 다운로드 요청의 규칙을 자동으로 찾아 "프로파일"을 만든다.
- 모든 화면은 이 PC 안(127.0.0.1)에서만 열린다. 외부로 보내는 것은 없다.

실행:  python emlvault.py            (화면 열기)
       python emlvault.py --help     (명령 목록)

이 파일은 src/ 조각을 build.py로 이어 붙여 만든 것이다.
"""
from __future__ import print_function

import argparse
import base64
import collections
import datetime
import difflib
import email
import email.utils
import gzip
import hashlib
import html
import http.client
import http.server
import io
import json
import mimetypes
import os
import random
import re
import shutil
import socket
import sqlite3
import struct
import ssl
import subprocess
import sys
import threading
import time
import traceback
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections import OrderedDict
from html.parser import HTMLParser

VERSION = '1.0'
APP_NAME = 'EML 보관함'


class EVError(Exception):
    """사용자에게 그대로 보여 줄 수 있는 오류."""


class SessionExpired(EVError):
    """로그인 세션이 만료된 것으로 보일 때."""


class ProfileError(EVError):
    """프로파일(수집 규칙)에 문제가 있을 때."""


class RunBusy(EVError):
    """다른 곳(작업 스케줄러·다른 창)에서 이 보관함의 프로젝트가 실행 중일 때."""


class FetchError(EVError):
    """요청은 갔지만 기대한 응답이 아닐 때."""


class NetError(FetchError):
    """연결 끊김·시간 초과처럼 잠깐의 연결 문제(다시 하면 될 수 있음)."""


# ---------------------------------------------------------------- 공통 유틸

def nfc(s):
    return unicodedata.normalize('NFC', s) if s else ''


def now_str():
    return datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')


_KR_CHARSETS = set([
    'euc-kr', 'euckr', 'euc_kr', 'ks_c_5601-1987', 'ks_c_5601', 'ksc5601',
    'ks_c_5601_1987', 'ksc_5601', 'korean', 'x-windows-949', 'windows-949',
    'ms949', 'cp949', 'uhc', 'ksx1001', 'ks_x_1001', '5601', 'x-euc-kr',
])
_NO_CHARSETS = set(['', 'us-ascii', 'ascii', 'unknown-8bit', 'default',
                    'x-unknown', 'unknown', 'none', 'x-user-defined', '8bit'])


def norm_charset(cs):
    """메일·웹에서 흔한 문자셋 이름을 파이썬 코덱 이름으로. 모르면 ''."""
    cs = (cs or '').strip().strip('"\'').lower()
    if cs in _NO_CHARSETS:
        return ''
    if cs in _KR_CHARSETS:
        return 'cp949'      # euc-kr의 상위 집합. 확장 완성형 글자가 깨지지 않게.
    if cs in ('utf8', 'utf-8', 'unicode-1-1-utf-8'):
        return 'utf-8'
    try:
        import codecs
        return codecs.lookup(cs).name
    except Exception:
        return ''


def decode_bytes(b, charset=None):
    """바이트를 글자로. 선언된 문자셋이 틀렸어도 최대한 살린다."""
    if b is None:
        return ''
    if isinstance(b, str):
        return b
    if b[:3] == b'\xef\xbb\xbf':
        b = b[3:]
        charset = 'utf-8'
    cs = norm_charset(charset)
    if cs:
        try:
            return b.decode(cs)
        except Exception:
            pass
    for guess in ('utf-8', 'cp949'):
        if guess == cs:
            continue
        try:
            return b.decode(guess)
        except Exception:
            pass
    if cs:
        try:
            return b.decode(cs, 'replace')
        except Exception:
            pass
    return b.decode('utf-8', 'replace')


def human_size(n):
    try:
        n = float(n or 0)
    except Exception:
        return ''
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1024 or unit == 'GB':
            if unit == 'B':
                return '%d B' % n
            return '%.1f %s' % (n, unit)
        n /= 1024.0
    return ''


_BAD_FN = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_RESERVED_FN = set(['con', 'prn', 'aux', 'nul'] +
                   ['com%d' % i for i in range(1, 10)] +
                   ['lpt%d' % i for i in range(1, 10)])


def safe_name(s, maxlen=60, default='noname'):
    """윈도우 파일 이름으로 쓸 수 있게 다듬는다."""
    s = nfc(s or '')
    s = _BAD_FN.sub('_', s)
    s = re.sub(r'\s+', ' ', s).strip(' .')
    if len(s) > maxlen:
        s = s[:maxlen].rstrip(' .')
    if not s or s.lower().split('.')[0] in _RESERVED_FN:
        s = default if not s else '_' + s
    return s


def to_scalar_str(v):
    """JSON 값과 요청 파라미터 값을 같은 모양의 글자로 맞춘다."""
    if v is None:
        return ''
    if v is True:
        return 'true'
    if v is False:
        return 'false'
    if isinstance(v, float) and v == int(v):
        return str(int(v))
    return str(v)


def jpath_join(prefix, key):
    key = str(key)
    return prefix + '.' + key if prefix else key


def jget(obj, path):
    """'data.list.0.id' 같은 점 경로로 JSON 값을 꺼낸다. 없으면 None."""
    if path is None or path == '':
        return obj
    cur = obj
    for part in str(path).split('.'):
        if isinstance(cur, dict):
            if part in cur:
                cur = cur[part]
            else:
                return None
        elif isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except Exception:
                return None
        else:
            return None
    return cur


def json_leaves(obj, prefix=''):
    """(점 경로, 값) — 더 내려갈 수 없는 값만."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            for x in json_leaves(v, jpath_join(prefix, k)):
                yield x
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            for x in json_leaves(v, jpath_join(prefix, i)):
                yield x
    else:
        yield prefix, obj


def json_arrays(obj, prefix=''):
    """(점 경로, 배열) — 원소가 객체나 배열인 배열만. 목록 후보를 찾을 때 쓴다."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            for x in json_arrays(v, jpath_join(prefix, k)):
                yield x
    elif isinstance(obj, list):
        if obj and all(isinstance(v, (dict, list)) for v in obj):
            yield prefix, obj
        for i, v in enumerate(obj[:300]):
            if isinstance(v, (dict, list)):
                for x in json_arrays(v, jpath_join(prefix, i)):
                    yield x


def loads_lenient(text):
    """앞뒤에 군더더기가 붙은 JSON도 읽어 본다. 실패하면 None."""
    if text is None:
        return None
    t = text.strip()
    if not t:
        return None
    if t[0] not in '{[':
        m = re.search(r'[\[{]', t[:64])
        if not m:
            return None
        t = t[m.start():]
    try:
        return json.loads(t)
    except Exception:
        pass
    end = max(t.rfind('}'), t.rfind(']'))
    if end > 0:
        try:
            return json.loads(t[:end + 1])
        except Exception:
            return None
    return None


_EML_KNOWN = set([b'from', b'to', b'subject', b'date', b'received',
                  b'message-id', b'mime-version', b'content-type',
                  b'return-path', b'delivered-to', b'x-mailer', b'cc'])


def looks_like_eml(data):
    """내려받은 것이 정말 메일 원문(RFC 822)인지 머리말로 확인한다."""
    if not data or len(data) < 20:
        return False
    head = data[:16384].lstrip(b'\xef\xbb\xbf\r\n \t')
    if head[:1] in (b'<', b'{', b'['):
        return False
    if head.startswith(b'From '):
        head = head.split(b'\n', 1)[-1]
    block = re.split(br'\r?\n\r?\n', head, 1)[0]
    names = re.findall(br'(?m)^([A-Za-z][A-Za-z0-9-]*):', block)
    if len(names) < 2:
        return False
    low = set(n.lower() for n in names)
    return len(low & _EML_KNOWN) >= 2


def unwrap_eml(data, rule=''):
    """다운로드 응답에서 eml 바이트를 꺼낸다.

    rule: '' 자동(그대로 또는 zip), 'json:경로' JSON 안의 글자,
          'json_b64:경로' JSON 안의 base64.
    """
    if not data:
        return data
    if rule and rule.startswith('json'):
        kind, _, path = rule.partition(':')
        obj = loads_lenient(decode_bytes(data))
        val = jget(obj, path) if obj is not None else None
        if not isinstance(val, str):
            return data
        if kind == 'json_b64':
            try:
                return base64.b64decode(val)
            except Exception:
                return data
        return val.encode('utf-8')
    if data[:4] == b'PK\x03\x04':
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
            names = zf.namelist()
            names.sort(key=lambda n: (not n.lower().endswith('.eml'), n))
            for n in names:
                inner = zf.read(n)
                if looks_like_eml(inner):
                    return inner
        except Exception:
            pass
    return data
