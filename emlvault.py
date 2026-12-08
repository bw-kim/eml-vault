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


# ---------------------------------------------------------------- HTTP 원문 다루기

def split_head_body(raw):
    """HTTP 원문을 머리말과 본문으로 가른다(줄바꿈이 \\n만 있어도 된다)."""
    a = raw.find(b'\r\n\r\n')
    b = raw.find(b'\n\n')
    if a >= 0 and (b < 0 or a <= b):
        return raw[:a], raw[a + 4:]
    if b >= 0:
        return raw[:b], raw[b + 2:]
    return raw, b''


def parse_header_lines(lines):
    headers = []
    for line in lines:
        if not line.strip():
            continue
        if line[:1] in (' ', '\t') and headers:
            k, v = headers[-1]
            headers[-1] = (k, v + ' ' + line.strip())
            continue
        if line.startswith(':'):          # HTTP/2 의사 헤더(:authority 등)는 버린다
            continue
        name, sep, val = line.partition(':')
        if not sep:
            continue
        headers.append((name.strip(), val.strip()))
    return headers


def hget(headers, name, default=''):
    name = name.lower()
    for k, v in headers or []:
        if k.lower() == name:
            return v
    return default


_REQ_LINE = re.compile(r'^([A-Z]{3,10})\s+(\S+)(?:\s+HTTP/[\d.]+)?\s*$')


def parse_raw_request(raw):
    """Burp에서 복사한 요청 원문을 읽는다. 요청이 아니면 ValueError."""
    if isinstance(raw, str):
        raw = raw.encode('utf-8')
    raw = raw.lstrip(b'\r\n \t')
    head, body = split_head_body(raw)
    lines = decode_bytes(head).replace('\r\n', '\n').split('\n')
    m = _REQ_LINE.match(lines[0].strip()) if lines else None
    if not m:
        raise ValueError('HTTP 요청 원문이 아닙니다')
    return {'method': m.group(1), 'target': m.group(2),
            'headers': parse_header_lines(lines[1:]), 'body': body}


def dechunk(body):
    """chunked 본문을 푼다. 형식이 아니면 그대로 돌려준다."""
    out = []
    pos = 0
    n = len(body)
    try:
        while pos < n:
            eol = body.find(b'\n', pos)
            if eol < 0:
                return body
            size_txt = body[pos:eol].split(b';')[0].strip()
            if not size_txt or len(size_txt) > 8:
                return body
            size = int(size_txt, 16)
            pos = eol + 1
            if size == 0:
                return b''.join(out)
            if pos + size > n:
                return body
            out.append(body[pos:pos + size])
            pos += size
            if body[pos:pos + 2] == b'\r\n':
                pos += 2
            elif body[pos:pos + 1] == b'\n':
                pos += 1
        return b''.join(out) if out else body
    except Exception:
        return body


def decode_body(headers, body):
    """Transfer-Encoding / Content-Encoding을 풀어 실제 본문을 돌려준다."""
    if not body:
        return body or b''
    if 'chunked' in hget(headers, 'transfer-encoding').lower():
        body = dechunk(body)
    enc = hget(headers, 'content-encoding').lower()
    if 'gzip' in enc or body[:2] == b'\x1f\x8b':
        try:
            return gzip.decompress(body)
        except Exception:
            try:
                return zlib.decompressobj(31).decompress(body)
            except Exception:
                return body
    if 'deflate' in enc:
        for wbits in (15, -15):
            try:
                return zlib.decompress(body, wbits)
            except Exception:
                pass
    return body


def parse_raw_response(raw):
    """응답 원문 -> (상태코드, 헤더, 풀린 본문)."""
    if not raw:
        return 0, [], b''
    head, body = split_head_body(raw)
    lines = decode_bytes(head).replace('\r\n', '\n').split('\n')
    status = 0
    m = re.match(r'^HTTP/[\d.]+\s+(\d{3})', lines[0]) if lines else None
    if m:
        status = int(m.group(1))
    headers = parse_header_lines(lines[1:])
    return status, headers, decode_body(headers, body)


def ctype_of(headers):
    return hget(headers, 'content-type').split(';')[0].strip().lower()


def charset_of(headers):
    m = re.search(r'charset\s*=\s*["\']?([\w.:-]+)', hget(headers, 'content-type'), re.I)
    return m.group(1) if m else ''


def cd_filename(headers):
    """Content-Disposition의 파일 이름."""
    cd = hget(headers, 'content-disposition')
    if not cd:
        return ''
    m = re.search(r"filename\*\s*=\s*([\w-]*)'[^']*'([^;]+)", cd, re.I)
    if m:
        try:
            return urllib.parse.unquote(m.group(2).strip(), encoding=norm_charset(m.group(1)) or 'utf-8')
        except Exception:
            pass
    m = re.search(r'filename\s*=\s*"([^"]*)"', cd, re.I) or re.search(r'filename\s*=\s*([^;]+)', cd, re.I)
    if not m:
        return ''
    fn = m.group(1).strip()
    if '%' in fn:
        try:
            fn = urllib.parse.unquote(fn)
        except Exception:
            pass
    try:
        fn = fn.encode('latin-1').decode('utf-8')
    except Exception:
        try:
            fn = fn.encode('latin-1').decode('cp949')
        except Exception:
            pass
    return fn


def split_pairs(qs, charset=''):
    """a=1&b=2 를 (이름, 같은 이름 중 몇 번째, 풀린 값)으로. charset: %XX를 풀 글자 집합(기본 UTF-8)."""
    cnt = {}
    out = []
    cs = charset or 'utf-8'
    for part in (qs or '').split('&'):
        if not part:
            continue
        name, _, val = part.partition('=')
        name_d = urllib.parse.unquote_plus(name, encoding=cs, errors='replace')
        n = cnt.get(name_d, 0)
        cnt[name_d] = n + 1
        out.append((name_d, n, urllib.parse.unquote_plus(val, encoding=cs, errors='replace')))
    return out


# ---------------------------------------------------------------- 캡처(주고받은 기록)

_STATIC_EXT = re.compile(r'\.(js|mjs|css|png|jpe?g|gif|svg|ico|woff2?|ttf|eot|map|bmp|webp|mp4|swf)$', re.I)
_STATIC_CT = ('image/', 'font/', 'text/css', 'video/', 'audio/')


class Exch(object):
    """요청 하나와 그 응답."""

    def __init__(self, idx, method, url, req_headers, req_body, status, res_headers, res_body):
        self.idx = idx
        self.method = (method or 'GET').upper()
        self.url = url
        u = urllib.parse.urlsplit(url)
        self.scheme = u.scheme or 'https'
        self.host = u.netloc
        self.path = u.path or '/'
        self.query = u.query
        self.req_headers = req_headers or []
        self.req_body = req_body or b''
        self.status = status or 0
        self.res_headers = res_headers or []
        self.res_body = res_body or b''
        self._text = None
        self._json = False
        self._rjson = False

    @property
    def base(self):
        return self.scheme + '://' + self.host

    @property
    def res_ctype(self):
        return ctype_of(self.res_headers)

    @property
    def req_ctype(self):
        return ctype_of(self.req_headers)

    def is_static(self):
        if _STATIC_EXT.search(self.path):
            return True
        ct = self.res_ctype
        if ct.startswith(_STATIC_CT) or 'javascript' in ct:
            return True
        return False

    def text(self):
        """응답 본문 글자."""
        if self._text is None:
            cs = charset_of(self.res_headers)
            if not cs:
                m = re.search(br'<meta[^>]+charset\s*=\s*["\']?([\w-]+)', self.res_body[:4096], re.I)
                if m:
                    cs = m.group(1).decode('ascii', 'replace')
            self._text = decode_bytes(self.res_body, cs)
        return self._text

    def json(self):
        """응답이 JSON이면 파싱한 값, 아니면 None."""
        if self._json is False:
            self._json = None
            head = self.res_body[:64].lstrip(b'\xef\xbb\xbf \t\r\n')
            if 'json' in self.res_ctype or head[:1] in (b'{', b'['):
                self._json = loads_lenient(self.text())
        return self._json

    def req_text(self):
        return decode_bytes(self.req_body, charset_of(self.req_headers))

    def body_kind(self):
        """요청 본문 종류: '', 'form', 'json', 'raw'."""
        if not self.req_body:
            return ''
        ct = self.req_ctype
        txt = self.req_text().strip()
        if 'json' in ct or (txt[:1] in ('{', '[') and self.req_json() is not None):
            return 'json' if self.req_json() is not None else 'raw'
        if 'x-www-form-urlencoded' in ct:
            return 'form'
        if not ct and re.match(r'^[^=&\s]+=[^&\s]*(&[^=&\s]+=[^&\s]*)*$', txt):
            return 'form'
        return 'raw'

    def req_json(self):
        if self._rjson is False:
            self._rjson = None
            try:
                self._rjson = json.loads(self.req_text(), object_pairs_hook=OrderedDict)
            except Exception:
                self._rjson = None
        return self._rjson

    def family(self):
        return (self.method, self.host, self.path)

    def summary(self):
        return {'idx': self.idx, 'method': self.method, 'url': self.url,
                'host': self.host, 'path': self.path, 'status': self.status,
                'ctype': self.res_ctype, 'size': len(self.res_body),
                'static': self.is_static()}


def _burp_bytes(el):
    if el is None or el.text is None:
        return b''
    txt = el.text
    if (el.get('base64') or '').lower() == 'true':
        try:
            return base64.b64decode(txt)
        except Exception:
            return b''
    return txt.encode('utf-8', 'replace')


def load_burp_xml(data):
    """Burp의 'Save items'로 저장한 XML."""
    out = []
    try:
        it = ET.iterparse(io.BytesIO(data), events=('end',))
        for _, el in it:
            if el.tag != 'item':
                continue
            url = (el.findtext('url') or '').strip()
            if not url:
                proto = (el.findtext('protocol') or 'https').strip()
                host = (el.findtext('host') or '').strip()
                port = (el.findtext('port') or '').strip()
                path = (el.findtext('path') or '/').strip()
                default = {'https': '443', 'http': '80'}.get(proto, '')
                url = '%s://%s%s%s' % (proto, host, '' if port in ('', default) else ':' + port, path)
            raw_req = _burp_bytes(el.find('request'))
            raw_res = _burp_bytes(el.find('response'))
            el.clear()
            if not raw_req:
                continue
            try:
                rq = parse_raw_request(raw_req)
            except ValueError:
                continue
            status, rh, rb = parse_raw_response(raw_res)
            out.append(Exch(len(out), rq['method'], url, rq['headers'], rq['body'], status, rh, rb))
    except ET.ParseError as e:
        raise EVError('Burp XML을 읽지 못했습니다(%s). 저장할 때 "Base64-encode requests and responses"를 '
                      '켠 채로 다시 저장해 보세요.' % e)
    return out


def load_har(data):
    """브라우저 개발자 도구의 HAR(Save all as HAR with content)."""
    try:
        doc = json.loads(decode_bytes(data))
    except Exception as e:
        raise EVError('HAR(JSON)을 읽지 못했습니다: %s' % e)
    out = []
    for ent in (doc.get('log') or {}).get('entries') or []:
        rq = ent.get('request') or {}
        rs = ent.get('response') or {}
        rqh = [(h.get('name', ''), h.get('value', '')) for h in rq.get('headers') or []
               if not h.get('name', '').startswith(':')]
        rsh = [(h.get('name', ''), h.get('value', '')) for h in rs.get('headers') or []]
        body = ((rq.get('postData') or {}).get('text') or '').encode('utf-8')
        content = rs.get('content') or {}
        txt = content.get('text') or ''
        if content.get('encoding') == 'base64':
            try:
                rb = base64.b64decode(txt)
            except Exception:
                rb = b''
        else:
            rb = txt.encode('utf-8')
        # HAR의 본문은 이미 풀려 있으므로 인코딩 헤더는 지운다
        rsh = [(k, v) for k, v in rsh if k.lower() not in ('content-encoding', 'transfer-encoding')]
        url = rq.get('url') or ''
        if not url.lower().startswith('http'):
            continue
        out.append(Exch(len(out), rq.get('method'), url, rqh, body, rs.get('status') or 0, rsh, rb))
    return out


def load_capture(data):
    """파일 내용을 보고 Burp XML인지 HAR인지 알아서 읽는다."""
    head = data[:2048].lstrip(b'\xef\xbb\xbf \t\r\n')
    if head[:1] == b'<':
        exs = load_burp_xml(data)
    elif head[:1] == b'{':
        exs = load_har(data)
    else:
        raise EVError('알 수 없는 형식입니다. Burp의 "Save items" XML이나 브라우저 HAR 파일을 넣어 주세요.')
    if not exs:
        raise EVError('파일에서 요청을 하나도 찾지 못했습니다.')
    return exs


# ---------------------------------------------------------------- 자리표시자와 목록 해석 규칙
#
# 프로파일의 요청 틀에는 {{이름}} 또는 {{이름|거르개}} 꼴의 자리표시자를 쓴다.
#   이름   : id 같은 목록 항목의 필드, folder, page, now_ms, now_s, rand,
#            session.cookie.쿠키이름, session.header.헤더이름,
#            session.param.파라미터이름, session.var.변수이름
#   거르개 : url(퍼센트 인코딩), urlp(공백을 +로), json(JSON 문자열 안에 넣기),
#            re(정규식 안에 넣기), unurl(퍼센트 인코딩 풀기),
#            jsonv(JSON 값 자리: 숫자·true·false·null이면 그대로, 아니면 따옴표로 묶음)

_PH = re.compile(r'\{\{\s*([^{}|\s]+)\s*(?:\|\s*(\w+)\s*)?\}\}')
_JSON_LIT_RE = re.compile(r'^(-?(0|[1-9]\d*)(\.\d+)?([eE][+-]?\d+)?|true|false|null)$')


def _lookup_var(name, vars_, session):
    if name in vars_:
        return vars_[name]
    if name == 'now_ms':
        return int(time.time() * 1000)
    if name == 'now_s':
        return int(time.time())
    if name == 'rand':
        return random.randint(100000, 999999)
    if name.startswith('session.'):
        if session is None:
            raise ProfileError('세션 값이 필요한데 세션이 없습니다: %s' % name)
        kind, _, key = name[len('session.'):].partition('.')
        if kind == 'cookie':
            val = session.cookies.get(key)
        elif kind == 'header':
            val = session.headers.get(key.lower())
        elif kind == 'param':
            val = session.params.get(key)
        elif kind == 'var':
            val = session.vars.get(key)
        else:
            val = None
        if val is None:
            raise SessionExpired(
                '세션 값 "%s"이(가) 없습니다. 이 값이 들어 있는 요청(보통 목록 요청)을 Burp에서 복사해 '
                '"세션 붙여넣기"에 넣어 주세요.' % name)
        return val
    raise ProfileError('자리표시자 {{%s}}에 넣을 값이 없습니다.' % name)


def render_tpl(tpl, vars_, session=None):
    """틀 안의 {{...}}를 실제 값으로 바꾼다."""
    if tpl is None:
        return None

    def sub(m):
        name, flt = m.group(1), (m.group(2) or '')
        val = to_scalar_str(_lookup_var(name, vars_, session))
        if flt == 'url':
            return urllib.parse.quote(val, safe='')
        if flt == 'urlk':
            return urllib.parse.quote(val, safe='', encoding='cp949', errors='replace')
        if flt == 'urlp':
            return urllib.parse.quote_plus(val)
        if flt == 'json':
            return json.dumps(val, ensure_ascii=False)[1:-1]
        if flt == 'jsonv':
            # JSON 본문에서 원래 숫자·true·null이던 자리: 그런 값이면 그대로, 글자면 따옴표로 묶어 JSON이 깨지지 않게
            return val if _JSON_LIT_RE.match(val) else json.dumps(val, ensure_ascii=False)
        if flt == 're':
            return re.escape(val)
        if flt == 'unurl':
            return urllib.parse.unquote(val)
        return val

    return _PH.sub(sub, tpl)


def parse_items(rule, text, vars_=None, session=None):
    """목록 응답에서 항목들을 꺼낸다. 항목은 {'id': ..., 그 밖의 필드...}."""
    rule = rule or {}
    fields = rule.get('fields') or {}
    if 'id' not in fields:
        raise ProfileError('list.parse.fields 안에 "id"가 있어야 합니다.')
    kind = rule.get('type')
    items = []
    if kind == 'json':
        obj = loads_lenient(text)
        if obj is None:
            raise FetchError('목록 응답이 JSON이 아닙니다.')
        arr = jget(obj, rule.get('items', ''))
        if arr is None:
            raise FetchError('목록 응답에 "%s" 배열이 없습니다.' % rule.get('items', ''))
        if isinstance(arr, dict):
            arr = list(arr.values())
        if not isinstance(arr, list):
            raise FetchError('목록 응답의 "%s"이(가) 배열이 아닙니다.' % rule.get('items', ''))
        for it in arr:
            d = OrderedDict()
            for name, rel in fields.items():
                v = jget(it, rel)
                if v is not None and not isinstance(v, (dict, list)):
                    d[name] = to_scalar_str(v)
            if d.get('id', '') != '':
                items.append(d)
    elif kind == 'regex':
        unesc = rule.get('unescape') or ''

        def fix(v):
            if v is None:
                return ''
            if unesc == 'html':
                return html.unescape(v)
            if unesc == 'url':
                return urllib.parse.unquote(v)
            return v

        cols = OrderedDict()
        rows = None
        for name, pat in fields.items():
            try:
                rx = re.compile(render_tpl(pat, vars_ or {}, session), re.S)
            except re.error as e:
                raise ProfileError('정규식 오류(%s): %s' % (name, e))
            if rx.groupindex:                     # 이름 붙은 그룹 = 한 행을 통째로 잡는 패턴
                if 'id' not in rx.groupindex:
                    raise ProfileError('이름 붙은 그룹을 쓰는 패턴에는 (?P<id>...)가 있어야 합니다.')
                rows = [OrderedDict((k, fix(v)) for k, v in m.groupdict().items())
                        for m in rx.finditer(text)]
                break
            if rx.groups < 1:
                raise ProfileError('정규식 "%s"에 괄호 그룹이 없습니다.' % name)
            cols[name] = [fix(m.group(1)) for m in rx.finditer(text)]
        if rows is None:
            if len(cols) == 1:
                rows = [OrderedDict(id=v) for v in cols['id']]
            else:
                sizes = set(len(v) for v in cols.values())
                if len(sizes) > 1:
                    raise FetchError('필드별로 잡힌 개수가 다릅니다: ' +
                                     ', '.join('%s=%d' % (k, len(v)) for k, v in cols.items()))
                names = list(cols.keys())
                rows = [OrderedDict((n, cols[n][i]) for n in names) for i in range(len(cols['id']))]
        seen = set()
        for d in rows:
            if d.get('id', '') == '':
                continue
            sig = tuple(d.values())
            if sig in seen:
                continue
            seen.add(sig)
            items.append(d)
    else:
        raise ProfileError('list.parse.type은 "json" 또는 "regex"여야 합니다.')
    return items


def extract_value(rule, text, headers=None):
    """다운로드 앞 단계 응답에서 값 하나를 꺼낸다(연쇄 다운로드, 토큰 미리 받기)."""
    if 'json' in rule:
        obj = loads_lenient(text)
        v = jget(obj, rule['json']) if obj is not None else None
        return None if v is None or isinstance(v, (dict, list)) else to_scalar_str(v)
    if 'regex' in rule:
        m = re.search(rule['regex'], text, re.S)
        return m.group(1) if m and m.groups() else (m.group(0) if m else None)
    if 'header' in rule:
        v = hget(headers or [], rule['header'], None)
        return v
    return None


# ---------------------------------------------------------------- 요청의 "값 자리"

def req_slots(ex):
    """요청에서 값이 들어가는 자리를 모두 뽑는다. 자리 열쇠 -> 풀린 값."""
    cached = getattr(ex, '_slots', None)
    if cached is not None:
        return cached
    slots = OrderedDict()
    cs = url_charset_of(ex) or 'utf-8'
    for i, seg in enumerate(ex.path.split('/')[1:]):
        slots[('path', i)] = urllib.parse.unquote(seg, encoding=cs, errors='replace')
    for name, n, val in split_pairs(ex.query, cs):
        slots[('query', name, n)] = val
    kind = ex.body_kind()
    if kind == 'form':
        for name, n, val in split_pairs(ex.req_text().strip(), cs):
            slots[('form', name, n)] = val
    elif kind == 'json':
        for p, v in json_leaves(ex.req_json()):
            slots[('json', p)] = to_scalar_str(v)
    ex._slots = slots
    return slots


def slot_label(key):
    if key[0] == 'path':
        return '경로 %d번째 칸' % (key[1] + 1)
    if key[0] == 'query':
        return '쿼리 %s' % key[1]
    if key[0] == 'form':
        return '본문 %s' % key[1]
    if key[0] == 'json':
        return '본문(JSON) %s' % key[1]
    return str(key)


def slot_name(key):
    if key[0] == 'path':
        return ''
    if key[0] == 'json':
        return key[1].split('.')[-1]
    return key[1]


def slot_code(key):
    """자리 열쇠를 화면과 주고받는 글자로."""
    return '|'.join(str(x) for x in key)


def slot_from_code(code, slots):
    for k in slots:
        if slot_code(k) == code:
            return k
    return None


def enc_parts(parts, mode, charset=''):
    """[('const', 글자) | ('var', 변수이름)] 를 그 자리에 맞게 인코딩한 틀 조각으로.
    charset='cp949'면 주소 인코딩(%XX)을 EUC-KR 계열로 한다(옛 웹메일)."""
    out = []
    for kind, val in parts:
        if kind == 'const':
            if mode == 'url':
                out.append(urllib.parse.quote(val, safe='', encoding=charset or 'utf-8', errors='replace'))
            elif mode == 'json':
                out.append(json.dumps(val, ensure_ascii=False)[1:-1])
            else:
                out.append(val)
        elif mode == 'url' and charset == 'cp949':
            out.append('{{%s|urlk}}' % val)
        elif mode in ('url', 'json'):
            out.append('{{%s|%s}}' % (val, mode))
        else:
            out.append('{{%s}}' % val)
    return ''.join(out)


def rebuild_pairs(qs, loc, repl, charset=''):
    cnt = {}
    out = []
    for part in (qs or '').split('&'):
        if not part:
            continue
        name, _, _val = part.partition('=')
        name_d = urllib.parse.unquote_plus(name, encoding=charset or 'utf-8', errors='replace')
        n = cnt.get(name_d, 0)
        cnt[name_d] = n + 1
        k = (loc, name_d, n)
        out.append(name + '=' + enc_parts(repl[k], 'url', charset) if k in repl else part)
    return '&'.join(out)


def rebuild_json(obj, repl):
    marks = OrderedDict()

    def walk(o, prefix):
        if isinstance(o, dict):
            return OrderedDict((k, walk(v, jpath_join(prefix, k))) for k, v in o.items())
        if isinstance(o, list):
            return [walk(v, jpath_join(prefix, i)) for i, v in enumerate(o)]
        k = ('json', prefix)
        if k in repl:
            tag = '@@EVSLOT%d@@' % len(marks)
            marks[tag] = (repl[k], isinstance(o, str))
            return tag
        return o

    s = json.dumps(walk(obj, ''), ensure_ascii=False)
    for tag, (parts, is_str) in marks.items():
        if is_str:
            s = s.replace('"%s"' % tag, '"%s"' % enc_parts(parts, 'json'))
        elif len(parts) == 1 and parts[0][0] == 'var':
            s = s.replace('"%s"' % tag, '{{%s|jsonv}}' % parts[0][1])
        else:
            s = s.replace('"%s"' % tag, enc_parts(parts, 'raw'))
    return s


SKIP_HEADERS = set(['host', 'content-length', 'connection', 'cookie', 'accept-encoding',
                    'proxy-connection', 'if-modified-since', 'if-none-match', 'te',
                    'transfer-encoding', 'keep-alive', 'upgrade', 'if-range', 'range'])
SESSION_HEADER_RE = re.compile(r'(^authorization$|csrf|xsrf|token|ticket)', re.I)
MASKED = '(세션)'      # 프로젝트 파일에 남길 때 세션 헤더 값 대신 적는 글자(값이 아님)


def template_headers(ex, cookies):
    """캡처한 요청 헤더를 틀로. 세션에 묶인 헤더는 자리표시자로 바꾼다."""
    out = OrderedDict()
    for k, v in ex.req_headers:
        lk = k.lower()
        if lk in SKIP_HEADERS or lk.startswith('proxy-'):
            continue
        if '{{' in (v or ''):
            out[k] = v          # 사용자가 헤더 줄에 직접 적은 참조({{n1:json:token}} 등). 실행할 때 채운다
        elif (v or '').strip() == MASKED:
            out[k] = '{{session.header.%s}}' % k    # 값 자리에 "(세션)"이라고 적으면 이름과 상관없이 세션에서 채운다
        elif SESSION_HEADER_RE.search(lk):
            ref = None
            for cn, cv in (cookies or {}).items():
                if cv and len(cv) >= 6 and (cv == v or urllib.parse.unquote(cv) == v):
                    ref = '{{session.cookie.%s%s}}' % (cn, '' if cv == v else '|unurl')
                    break
            out[k] = ref or '{{session.header.%s}}' % k
        else:
            out[k] = v
    return out


def build_template(ex, repl, cookies=None):
    """캡처한 요청 하나를, 일부 값 자리를 자리표시자로 바꾼 요청 틀로 만든다."""
    cs = url_charset_of(ex)
    segs = ex.path.split('/')
    for i in range(1, len(segs)):
        k = ('path', i - 1)
        if k in repl:
            segs[i] = enc_parts(repl[k], 'url', cs)
    url = '/'.join(segs)
    q = rebuild_pairs(ex.query, 'query', repl, cs)
    if q:
        url += '?' + q
    tpl = OrderedDict()
    tpl['method'] = ex.method
    tpl['url'] = url
    tpl['headers'] = template_headers(ex, cookies)
    kind = ex.body_kind()
    if kind == 'form':
        tpl['body'] = rebuild_pairs(ex.req_text().strip(), 'form', repl, cs)
    elif kind == 'json':
        tpl['body'] = rebuild_json(ex.req_json(), repl)
    elif ex.req_body:
        tpl['body'] = ex.req_text()
    bcs = charset_of(ex.req_headers)
    if 'body' in tpl and bcs and bcs.lower().replace('_', '-') not in ('utf-8', 'utf8'):
        try:
            ''.encode(bcs)
            tpl['body_charset'] = bcs       # EUC-KR 등으로 보내던 본문은 그 글자 집합 그대로 보낸다
        except LookupError:
            pass
    return tpl


def url_charset_of(ex):
    """쿼리·폼 본문의 %XX가 UTF-8이 아니라 EUC-KR(CP949)로 인코딩돼 있으면 'cp949', 아니면 ''."""
    cached = getattr(ex, '_url_cs', None)
    if cached is not None:
        return cached
    parts = [ex.path or '', ex.query or '']
    if ex.body_kind() == 'form':
        parts.append(ex.req_text())
    raw = b''.join(urllib.parse.unquote_to_bytes(p.replace('+', ' ')) for p in parts)
    cs = ''
    if re.search(b'[\\x80-\\xff]', raw):
        try:
            raw.decode('utf-8')
        except UnicodeDecodeError:
            try:
                raw.decode('cp949')
                cs = 'cp949'
            except UnicodeDecodeError:
                pass
    try:
        ex._url_cs = cs
    except AttributeError:
        pass
    return cs


def cookies_of(headers):
    out = OrderedDict()
    for part in hget(headers, 'cookie').split(';'):
        name, sep, val = part.strip().partition('=')
        if sep and name:
            out[name.strip()] = val.strip()
    return out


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


# ---------------------------------------------------------------- 세션(로그인 상태)

# 브라우저가 늘 붙이는 헤더. 이것만 있으면 로그인 값이 든 것으로 보지 않는다
_PLAIN_HEADERS = frozenset(['user-agent', 'accept', 'accept-language', 'accept-encoding', 'referer', 'origin',
                            'connection', 'content-type', 'content-length', 'cache-control', 'pragma', 'priority',
                            'upgrade-insecure-requests', 'x-requested-with', 'dnt', 'te', 'if-modified-since',
                            'if-none-match', 'range', 'host', 'cookie'])


class Session(object):
    """브라우저에서 로그인한 상태를 빌려 온 것. 메모리에만 두고 파일로 저장하지 않는다."""

    def __init__(self):
        self.cookies = OrderedDict()
        self.headers = {}       # 소문자 이름 -> 값
        self.params = {}        # 파라미터 이름 -> 값 (토큰용)
        self.vars = {}          # prefetch로 받아 둔 값
        self.updated = ''
        self.dead = False       # 서버가 로그인 화면으로 돌려보낸 뒤 True, 새로 붙여 넣으면 False
        self.env_sig = None     # 마지막으로 살펴본 .env 판(바뀌었을 때만 다시 넣는다)
        self.env_names = []     # .env에서 넣은 쿠키·헤더 이름
        self.ws_names = []      # 웹소켓(SSO 에이전트)에서 받아 넣은 쿠키·헤더 이름
        self.lock = threading.Lock()

    def is_set(self):
        return bool(self.cookies or self.headers)

    def absorb(self, headers, query='', body_text='', body_kind=''):
        with self.lock:
            ck = cookies_of(headers)
            if ck:
                self.cookies = ck
            for k, v in headers:
                lk = k.lower()
                if (v or '').strip() == MASKED or '{{' in (v or ''):
                    continue        # 파일에 남길 때 가린 자리나 사용자가 적은 참조. 실제 세션 값을 덮어쓰면 안 된다
                if lk not in ('cookie', 'host', 'content-length'):
                    self.headers[lk] = v
            for name, _, val in split_pairs(query):
                self.params[name] = val
            if body_kind == 'form':
                for name, _, val in split_pairs(body_text.strip()):
                    self.params[name] = val
            elif body_kind == 'json':
                try:
                    for p, v in json_leaves(json.loads(body_text)):
                        self.params[p.split('.')[-1]] = to_scalar_str(v)
                except Exception:
                    pass
            self.updated = now_str()
            self.dead = False

    def load_exchange(self, ex):
        self.absorb(ex.req_headers, ex.query, ex.req_text() if ex.req_body else '', ex.body_kind())

    def load_text(self, text):
        """붙여 넣은 글에서 세션을 읽는다.

        받아 주는 꼴: Burp 요청 원문 / 헤더 줄들 / 'Cookie: ...' 한 줄 /
        'a=b; c=d' 쿠키 글자 / 브라우저의 "Copy as cURL".
        """
        text = (text or '').strip()
        if not text:
            raise EVError('붙여 넣은 내용이 비어 있습니다.')
        if re.match(r'^curl(\.exe)?\s', text):
            t = text.replace('^"', '"').replace('^\n', ' ').replace('\\\n', ' ').replace('^', '')
            headers = []
            for m in re.finditer(r'''(?:-H|--header)\s+(['"])(.*?)\1''', t, re.S):
                name, sep, val = m.group(2).partition(':')
                if sep:
                    headers.append((name.strip(), val.strip()))
            m = re.search(r'''(?:-b|--cookie)\s+(['"])(.*?)\1''', t, re.S)
            if m:
                headers.append(('Cookie', m.group(2).strip()))
            if not headers:
                raise EVError('curl 명령에서 헤더를 찾지 못했습니다.')
            # 주소의 쿼리와 폼 본문에 실린 값(토큰 등)도 함께 읽어 둔다
            query = body = kind = ''
            m = re.search(r'''curl(?:\.exe)?\s+(?:--url\s+)?(['"])(https?://.*?)\1''', t, re.S)
            if m:
                query = urllib.parse.urlsplit(m.group(2)).query
            m = re.search(r'''(?:--data-raw|--data-binary|--data|-d)\s+\$?(['"])(.*?)\1''', t, re.S)
            if m:
                body = m.group(2)
                ct = ctype_of(headers)
                if 'json' in ct:
                    kind = 'json'
                elif 'urlencoded' in ct or ('=' in body and not body.lstrip().startswith(('{', '[', '<'))):
                    kind = 'form'
            self.absorb(headers, query, body, kind)
        elif _REQ_LINE.match(text.split('\n', 1)[0].strip()):
            rq = parse_raw_request(text)
            target = rq['target']
            query = urllib.parse.urlsplit(target).query
            ct = ctype_of(rq['headers'])
            body = decode_bytes(rq['body'])
            kind = 'json' if 'json' in ct else ('form' if 'urlencoded' in ct else '')
            self.absorb(rq['headers'], query, body, kind)
        elif re.search(r'(?im)^[\w-]+\s*:', text):
            headers = parse_header_lines(text.replace('\r\n', '\n').split('\n'))
            if not headers:
                raise EVError('헤더 줄을 읽지 못했습니다.')
            self.absorb(headers)
        elif '=' in text:
            self.absorb([('Cookie', text.replace('\n', ' '))])
        else:
            raise EVError('무엇을 붙여 넣은 것인지 알 수 없습니다. Burp의 요청 원문 전체를 복사해 넣어 주세요.')
        if not self.cookies and not self.params and not any(
                SESSION_HEADER_RE.search(k) or (k not in _PLAIN_HEADERS and not k.startswith('sec-'))
                for k in self.headers):
            raise EVError('붙여 넣은 내용에 쿠키나 인증 헤더가 없습니다. 로그인한 뒤의 요청을 복사했는지 확인해 주세요.')
        return self.summary()

    def absorb_set_cookie(self, headers):
        with self.lock:
            for k, v in headers:
                if k.lower() != 'set-cookie':
                    continue
                first = v.split(';', 1)[0]
                name, sep, val = first.partition('=')
                name = name.strip()
                if not sep or not name:
                    continue
                attrs = v.lower()
                if val.strip() in ('', 'deleted', 'deleteMe') or re.search(r'max-age\s*=\s*0\b', attrs):
                    self.cookies.pop(name, None)
                else:
                    self.cookies[name] = val.strip()

    def cookie_header(self):
        with self.lock:
            return '; '.join('%s=%s' % (k, v) for k, v in self.cookies.items())

    def summary(self):
        return {'set': self.is_set(), 'cookies': list(self.cookies.keys()),
                'headers': len(self.headers), 'params': sorted(self.params.keys())[:40],
                'vars': sorted(self.vars.keys()), 'updated': self.updated,
                'dead': bool(self.dead and self.is_set()), 'env': list(self.env_names), 'ws': list(self.ws_names)}

    # ---- 저장해 두었다가 다시 쓰기(사용자가 켰을 때만)

    def export_state(self):
        with self.lock:
            skip = set(self.ws_names)       # 웹소켓에서 받은 값은 파일에 남기지 않는다(실행할 때마다 새로 받음)
            return {'cookies': [(k, v) for k, v in self.cookies.items() if k not in skip],
                    'headers': dict((k, v) for k, v in self.headers.items() if k not in skip),
                    'params': dict(self.params), 'updated': self.updated}

    def import_state(self, d):
        with self.lock:
            self.cookies = OrderedDict((str(k), str(v)) for k, v in (d.get('cookies') or []))
            self.headers = dict((str(k).lower(), str(v)) for k, v in (d.get('headers') or {}).items())
            self.params = dict((str(k), str(v)) for k, v in (d.get('params') or {}).items())
            self.vars = {}
            self.updated = str(d.get('updated') or '')
            self.dead = False


# ---------------------------------------------------------------- 세션 파일 보호(윈도우 DPAPI)

_DPAPI = {}


def dpapi(data, protect=True):
    """윈도우의 '지금 로그인한 계정'에 묶어 암호화(protect=True)하거나 푼다.

    같은 PC의 같은 윈도우 계정에서만 풀린다. 윈도우가 아니거나 실패하면 None.
    """
    if os.name != 'nt' or not data:
        return None
    try:
        import ctypes
        from ctypes import wintypes
        if not _DPAPI:
            class _Blob(ctypes.Structure):
                _fields_ = [('cbData', wintypes.DWORD), ('pbData', ctypes.POINTER(ctypes.c_char))]
            crypt32 = ctypes.windll.crypt32
            kernel32 = ctypes.windll.kernel32
            for fn in (crypt32.CryptProtectData, crypt32.CryptUnprotectData):
                fn.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                               ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob)]
                fn.restype = wintypes.BOOL
            kernel32.LocalFree.argtypes = [ctypes.c_void_p]
            kernel32.LocalFree.restype = ctypes.c_void_p
            _DPAPI.update(blob=_Blob, protect=crypt32.CryptProtectData,
                          unprotect=crypt32.CryptUnprotectData, free=kernel32.LocalFree)
        blob = _DPAPI['blob']
        buf = ctypes.create_string_buffer(data, len(data))
        src = blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        dst = blob()
        fn = _DPAPI['protect'] if protect else _DPAPI['unprotect']
        if not fn(ctypes.byref(src), None, None, None, None, 0x01, ctypes.byref(dst)):    # 0x01 = 창 띄우지 않기
            return None
        try:
            return ctypes.string_at(dst.pbData, dst.cbData)
        finally:
            _DPAPI['free'](ctypes.cast(dst.pbData, ctypes.c_void_p))
    except Exception:
        return None


SESSION_FILE_MAGIC = b'EVSESSION1 '


def pack_session(state):
    """세션 상태를 파일에 쓸 바이트로. 반환 (바이트, 암호화했는지)."""
    raw = json.dumps(state, ensure_ascii=False).encode('utf-8')
    enc = dpapi(raw, True)
    if enc is not None:
        return SESSION_FILE_MAGIC + b'dpapi\n' + enc, True
    return SESSION_FILE_MAGIC + b'plain\n' + raw, False


def unpack_session(data):
    """pack_session의 반대. 풀지 못하면 EVError."""
    if not data.startswith(SESSION_FILE_MAGIC):
        raise EVError('세션 파일이 아닙니다.')
    head, _, body = data.partition(b'\n')
    mode = head[len(SESSION_FILE_MAGIC):].strip()
    if mode == b'dpapi':
        raw = dpapi(body, False)
        if raw is None:
            raise EVError('저장된 세션을 풀지 못했습니다. 다른 PC나 다른 윈도우 계정에서 저장한 파일은 쓸 수 없습니다.')
    elif mode == b'plain':
        raw = body
    else:
        raise EVError('알 수 없는 세션 파일 형식입니다.')
    try:
        return json.loads(raw.decode('utf-8'))
    except Exception:
        raise EVError('저장된 세션 파일이 깨졌습니다.')


# ---------------------------------------------------------------- 서버와 주고받기

# 리다이렉트 주소가 로그인 화면처럼 생겼는지: 주소 전체가 아니라 경로 조각 하나하나로 본다
# (…/author/…, /lessons, ?session=, ;jsessionid= 같은 것에 걸리지 않게)
_LOGIN_SEG_RE = re.compile(r'(?i)^(?:log_?in\w*|logon\w*|sign_?in\w*|sso\w*|saml\d?|oauth\d?|auth|authorize|'
                           r'authenticate|cas|adfs|idp|session_?(?:expired?|timeout|out))$')
_LOGIN_HOST_RE = re.compile(r'(?i)^(?:sso|login|logon|signin|auth|idp|cas|adfs|accounts?)\d*$')


def loginish_url(url, host_too=False):
    """주소가 로그인(통합 로그인) 화면으로 보이면 True. host_too면 sso.회사.com 같은 호스트 이름도 본다."""
    sp = urllib.parse.urlsplit(url)
    for seg in sp.path.split('/'):
        seg = urllib.parse.unquote(seg.split(';', 1)[0])     # ;jsessionid=… 같은 경로 매개변수는 뺀다
        if '.' in seg:
            seg = seg.rsplit('.', 1)[0]                     # login.do, Login.aspx
        if seg and _LOGIN_SEG_RE.match(seg):
            return True
    if host_too:
        first = (sp.hostname or '').split('.', 1)[0]
        if first and _LOGIN_HOST_RE.match(first):
            return True
    return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Resp(object):
    def __init__(self, status, headers, body, url, history, cross=''):
        self.status = status
        self.headers = headers
        self.body = body
        self.url = url
        self.history = history
        self.cross = cross          # 다른 호스트로 넘기려 한 주소
        self._text = None

    @property
    def ctype(self):
        return ctype_of(self.headers)

    def text(self):
        if self._text is None:
            cs = charset_of(self.headers)
            if not cs:
                m = re.search(br'<meta[^>]+charset\s*=\s*["\']?([\w-]+)', self.body[:4096], re.I)
                if m:
                    cs = m.group(1).decode('ascii', 'replace')
            self._text = decode_bytes(self.body, cs)
        return self._text


def make_ssl_context(verify=True, legacy=False):
    ctx = ssl.create_default_context()
    if legacy:
        for ciphers in ('DEFAULT:@SECLEVEL=0', 'ALL:@SECLEVEL=0', 'ALL'):
            try:
                ctx.set_ciphers(ciphers)
                break
            except Exception:
                pass
        try:
            ctx.minimum_version = ssl.TLSVersion.TLSv1
        except Exception:
            pass
        ctx.options |= getattr(ssl, 'OP_LEGACY_SERVER_CONNECT', 0x4)
    if not verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def explain_net_error(e):
    s = str(getattr(e, 'reason', e))
    low = s.lower()
    if 'certificate_verify_failed' in low or 'certificate verify failed' in low:
        return ('서버 인증서를 검증하지 못했습니다. 사내 인증서라면 프로젝트 탭 아래 "HTTP 설정"에서 "인증서 검증"을 끄세요'
                '(예전 규칙은 http.verify_tls를 false로). (%s)' % s)
    if any(x in low for x in ('unsafe_legacy_renegotiation', 'handshake_failure', 'unsupported_protocol',
                              'dh_key_too_small', 'wrong_version_number', 'no protocols available',
                              'sslv3_alert', 'tlsv1_alert')):
        return ('TLS 연결에 실패했습니다. http 서버인데 https로 보냈는지(요청 노드의 "기본 URL") 먼저 확인하세요. '
                '오래된 서버라면 프로젝트 탭 아래 "HTTP 설정"에서 "구형 TLS 서버 허용"을 켜세요(예전 규칙은 http.tls_legacy를 true로). (%s)' % s)
    if 'getaddrinfo' in low or 'name or service not known' in low or '11001' in low:
        return '호스트 이름을 찾지 못했습니다. 주소(요청의 Host·주소 앞부분)를 확인하세요. (%s)' % s
    if 'refused' in low or '10061' in low:
        return '연결이 거부됐습니다. 주소·포트, 또는 프록시 설정을 확인하세요. (%s)' % s
    if 'timed out' in low or 'timeout' in low:
        return '응답이 없어 시간 초과됐습니다. (%s)' % s
    return '연결 오류: %s' % s


def _ascii_url(url):
    try:
        url.encode('ascii')
        return url
    except Exception:
        return urllib.parse.quote(url, safe="%/:=&?~#+!$,;'@()*[]")


def _latin1(v):
    try:
        v.encode('latin-1')
        return v
    except Exception:
        return v.encode('utf-8').decode('latin-1')


class Client(object):
    """프로파일대로 목록을 받고 eml을 내려받는다."""

    def __init__(self, profile, session, log=None):
        self.p = profile
        self.s = session
        self.log = log or (lambda msg: None)
        h = profile.get('http') or {}
        self.base = (profile.get('base_url') or '').rstrip('/')
        if not re.match(r'^https?://', self.base):
            raise ProfileError('base_url이 http:// 또는 https:// 로 시작해야 합니다.')
        self.home = urllib.parse.urlsplit(self.base).netloc
        self.timeout = float(h.get('timeout') or 60)
        self.delay = float(h.get('delay') if h.get('delay') is not None else 0.5)
        self.retries = int(h.get('retries') if h.get('retries') is not None else 2)
        proxy = (h.get('proxy') or '').strip()
        if proxy == 'system':
            ph = urllib.request.ProxyHandler()
        elif proxy:
            ph = urllib.request.ProxyHandler({'http': proxy, 'https': proxy})
        else:
            ph = urllib.request.ProxyHandler({})
        ctx = make_ssl_context(h.get('verify_tls', True) is not False, bool(h.get('tls_legacy')))
        self.opener = urllib.request.build_opener(ph, urllib.request.HTTPSHandler(context=ctx), _NoRedirect())
        self.last_at = 0.0
        self.count = 0
        self.follow_cross = False   # 다른 호스트로 넘기는 리다이렉트를 따라갈지(응답 그대로 저장할 때만)

    # ---- 낮은 수준

    def _throttle(self):
        wait = self.delay - (time.time() - self.last_at)
        if wait > 0:
            time.sleep(wait)
        self.last_at = time.time()

    def _once(self, method, url, headers, data):
        self._throttle()
        self.count += 1
        req = urllib.request.Request(_ascii_url(url), data=data, method=method)
        for k, v in headers.items():
            req.add_header(k, _latin1(v))
        try:
            r = self.opener.open(req, timeout=self.timeout)
            status = r.getcode()
        except urllib.error.HTTPError as e:
            r = e
            status = e.code
        try:
            raw = r.read()
            hdrs = list(r.headers.items())
        finally:
            try:
                r.close()
            except Exception:
                pass
        enc = hget(hdrs, 'content-encoding').lower()
        if enc or raw[:2] == b'\x1f\x8b':
            raw = decode_body([(k, v) for k, v in hdrs if k.lower() != 'transfer-encoding'], raw)
        return status, hdrs, raw

    def fetch(self, method, url, headers, data=None):
        history = []
        for _hop in range(6):
            host = urllib.parse.urlsplit(url).netloc
            h = OrderedDict(headers)
            h['Accept-Encoding'] = 'gzip, deflate'
            if not any(k.lower() == 'user-agent' for k in h):
                h['User-Agent'] = 'Mozilla/5.0'
            if host == self.home:
                ck = self.s.cookie_header()
                if ck:
                    h['Cookie'] = ck
            attempt = 0
            while True:
                try:
                    status, hdrs, body = self._once(method, url, h, data)
                    if status in (502, 503, 504) and attempt < self.retries:
                        raise IOError('HTTP %d' % status)
                    break
                except urllib.error.URLError as e:
                    err = e
                except (socket.timeout, ssl.SSLError, http.client.HTTPException, IOError, OSError) as e:
                    err = e
                attempt += 1
                if attempt > self.retries:
                    raise NetError(explain_net_error(err))
                self.log('  연결 문제로 다시 시도합니다(%d/%d): %s' % (attempt, self.retries, err))
                time.sleep(2 * attempt)
            if host == self.home:
                self.s.absorb_set_cookie(hdrs)
            loc = hget(hdrs, 'location')
            if status in (301, 302, 303, 307, 308) and loc:
                new = urllib.parse.urljoin(url, loc)
                history.append((status, new))
                if urllib.parse.urlsplit(new).netloc != self.home:
                    if not self.follow_cross or loginish_url(new, host_too=True):
                        return Resp(status, hdrs, body, url, history, cross=new)
                    # 파일 서버·CDN으로 넘기는 경우: 쿠키와 인증·세션 헤더는 빼고 따라간다
                    headers = OrderedDict((k, v) for k, v in headers.items()
                                          if k.lower() not in ('cookie', 'content-type')
                                          and not SESSION_HEADER_RE.search(k.lower()))
                    method, data, url = 'GET', None, new
                    continue
                if status in (301, 302, 303):
                    method, data = 'GET', None
                    headers = OrderedDict((k, v) for k, v in headers.items() if k.lower() != 'content-type')
                url = new
                continue
            return Resp(status, hdrs, body, url, history)
        raise FetchError('주소가 계속 다른 곳으로 넘어갑니다(리다이렉트 6회 초과).')

    def send(self, tpl, vars_):
        method = (tpl.get('method') or 'GET').upper()
        url = render_tpl(tpl.get('url') or '', vars_, self.s)
        if not re.match(r'^https?://', url):
            url = self.base + (url if url.startswith('/') else '/' + url)
        data = None
        body = tpl.get('body')
        if body not in (None, ''):
            data = render_tpl(body, vars_, self.s).encode(tpl.get('body_charset') or 'utf-8')
        headers = OrderedDict()
        for src in ((self.p.get('http') or {}).get('headers') or {}, tpl.get('headers') or {}):
            for k, v in src.items():
                headers[k] = render_tpl(v, vars_, self.s)
        # .env·웹소켓에서 받아 넣은 헤더는 요청 원문에 그 줄이 없어도 붙인다(사용자가 이 서버에 쓰라고 정해 둔 값)
        have = set(k.lower() for k in headers)
        for k in list(self.s.ws_names) + list(self.s.env_names):
            if k in self.s.headers and k not in have and k not in self.s.cookies:
                headers[k] = self.s.headers[k]
                have.add(k)
        return self.fetch(method, url, headers, data)

    # ---- 진단

    def diagnose(self, resp, strict403=True):
        """응답이 '로그인이 풀린 상태'로 보이면 그 까닭을, 아니면 ''.
        strict403=False면 403 한 번은 세션 탓으로 보지 않는다(프로젝트 실행은 연달아 날 때만 세션 만료로 본다)."""
        if resp.cross:
            return '다른 서버(%s)로 넘겨졌습니다. 통합 로그인 화면으로 보입니다.' % urllib.parse.urlsplit(resp.cross).netloc
        if resp.status == 401 or (resp.status == 403 and strict403):
            return '서버가 %d(권한 없음)을 돌려줬습니다.' % resp.status
        for _st, loc in resp.history:
            if loginish_url(loc):
                return '로그인 주소로 넘겨졌습니다: %s' % urllib.parse.urlsplit(loc).path
        if resp.body and not looks_like_eml(resp.body):
            head = resp.text()[:40000]
            for pat in ((self.p.get('session') or {}).get('expired_markers') or []):
                try:
                    if re.search(pat, head):
                        return '응답이 로그인 화면으로 보입니다(표지: %s).' % pat
                except re.error:
                    pass
        return ''

    def _refused(self, reason):
        """diagnose가 찾은 까닭으로 낼 오류. 세션을 쓰지 않는 규칙(공개 사이트)이면 세션 탓으로 돌리지 않는다."""
        if (self.p.get('session') or {}).get('needed', True):
            return SessionExpired('로그인 세션이 만료된 것 같습니다 — ' + reason)
        return FetchError('서버가 요청을 받아 주지 않았습니다 — ' + reason)

    @staticmethod
    def _peek(resp, n=160):
        t = resp.text()[:n].replace('\r', ' ').replace('\n', ' ')
        return t

    # ---- 높은 수준

    def prefetch(self):
        for step in ((self.p.get('session') or {}).get('prefetch') or []):
            resp = self.send(step.get('request') or {}, {})
            for name, rule in (step.get('extract') or {}).items():
                val = extract_value(rule, resp.text(), resp.headers)
                if val is None:
                    reason = self.diagnose(resp)
                    if reason:
                        raise self._refused(reason)
                    raise FetchError('미리 받기(prefetch) 응답에서 "%s" 값을 꺼내지 못했습니다(HTTP %d).'
                                     % (name, resp.status))
                self.s.vars[name] = val

    def fetch_list(self, folder_value, page_vars):
        vars_ = {'folder': folder_value}
        vars_.update(page_vars or {})
        resp = self.send(self.p['list']['request'], vars_)
        text = resp.text()
        items, why = None, ''
        try:
            items = parse_items(self.p['list'].get('parse'), text, vars_, self.s)
        except FetchError as e:
            why = str(e)
        if not items:
            reason = self.diagnose(resp)
            if reason:
                raise self._refused(reason)
            if items is None:
                raise FetchError('%s (HTTP %d, %s) 응답 앞부분: %s' % (
                    why, resp.status, resp.ctype or '형식 없음', self._peek(resp)))
            if resp.status >= 400:
                raise FetchError('목록 요청이 HTTP %d로 실패했습니다. 응답 앞부분: %s' % (resp.status, self._peek(resp)))
        return items, resp

    def download(self, item, folder_value):
        vars_ = dict(item)
        vars_['folder'] = folder_value
        dl = self.p.get('download') or {}
        steps = dl.get('steps') or []
        if not steps:
            raise ProfileError('download.steps가 비어 있습니다.')
        as_file = dl.get('save') == 'file'
        resp = None
        for i, step in enumerate(steps):
            self.follow_cross = as_file
            try:
                resp = self.send(step.get('request') or {}, vars_)
            finally:
                self.follow_cross = False
            for name, rule in (step.get('extract') or {}).items():
                val = extract_value(rule, resp.text(), resp.headers)
                if val is None:
                    reason = self.diagnose(resp)
                    if reason:
                        raise self._refused(reason)
                    raise FetchError('다운로드 %d단계 응답에서 "%s" 값을 꺼내지 못했습니다(HTTP %d). 응답 앞부분: %s'
                                     % (i + 1, name, resp.status, self._peek(resp)))
                vars_[name] = val
        if as_file:
            # 메일이 아닌 응답(HTML·JSON·파일)을 그대로 넣는 규칙: 실패 응답과 로그인 화면만 걸러 낸다
            reason = self.diagnose(resp)
            if reason:
                raise self._refused(reason)
            if resp.status >= 400:
                raise FetchError('다운로드 요청이 HTTP %d로 실패했습니다. 응답 앞부분: %s' % (resp.status, self._peek(resp)))
            if not resp.body:
                raise FetchError('다운로드 응답이 비어 있습니다(HTTP %d).' % resp.status)
            return resp.body, resp
        data = unwrap_eml(resp.body, dl.get('unwrap') or '')
        if not looks_like_eml(data):
            reason = self.diagnose(resp)
            if reason:
                raise self._refused(reason)
            raise FetchError('내려받은 것이 메일 원문이 아닙니다(HTTP %d, %s, %s). 응답 앞부분: %s' % (
                resp.status, resp.ctype or '형식 없음', human_size(len(resp.body)), self._peek(resp)))
        return data, resp


def paging_values(profile, n):
    """n번째(0부터) 쪽에 넣을 페이지 변수들."""
    pg = (profile.get('list') or {}).get('paging') or {}
    out = {}
    for name, info in (pg.get('vars') or {}).items():
        start = info.get('start', 1)
        if isinstance(start, (int, float)):
            out[name] = int(start + n * info.get('step', 1))
        else:
            out[name] = start
    return out


def item_key(profile, item, folder_value):
    vars_ = dict(item)
    vars_['folder'] = folder_value
    try:
        return render_tpl(profile.get('key') or '{{id}}', vars_, None)
    except EVError:
        return '%s/%s' % (folder_value, item.get('id', ''))


def validate_profile(p, need_download=True):
    """프로파일에서 바로 드러나는 문제를 우리말로 돌려준다.

    need_download=False면 목록까지만 만들어진 프로파일도 받아 준다("목록 시험"용).
    """
    errs = []
    if not isinstance(p, dict):
        return ['프로파일이 JSON 객체가 아닙니다.']
    if not re.match(r'^https?://', str(p.get('base_url') or '')):
        errs.append('base_url이 없거나 http(s)://로 시작하지 않습니다.')
    lst = p.get('list') or {}
    if not (lst.get('request') or {}).get('url'):
        errs.append('list.request.url이 없습니다.')
    parse = lst.get('parse') or {}
    if parse.get('type') not in ('json', 'regex'):
        errs.append('list.parse.type은 "json" 또는 "regex"여야 합니다.')
    if 'id' not in (parse.get('fields') or {}):
        errs.append('list.parse.fields에 "id"가 없습니다.')
    steps = (p.get('download') or {}).get('steps') or []
    if need_download:
        if not steps:
            errs.append('다운로드 단계(download.steps)가 아직 없습니다 — 목록까지만 만들어진 규칙입니다. '
                        '"조립" 탭의 블록 3에 다운로드 요청을 넣거나, "자동 분석"에서 eml 저장 요청을 캡처에 더해 주세요("목록 시험"은 지금도 됩니다).')
        elif not (steps[-1].get('request') or {}).get('url'):
            errs.append('download.steps의 마지막 단계에 request.url이 없습니다.')
    if not p.get('folders'):
        errs.append('folders가 비어 있습니다. 편지함 구분이 없으면 [{"name": "기본", "value": ""}]로 두세요.')
    return errs

# ---------------------------------------------------------------- 웹소켓에서 로그인 쿠키 받기(PC의 SSO 에이전트)
#
# 사내 SSO 에이전트처럼 PC에 떠 있는 웹소켓(ws://127.0.0.1:포트/…)에 질의하면 로그인 쿠키를 알려 주는 경우,
# 실행할 때마다 거기서 새 쿠키를 받아 세션에 넣는다. 쿠키 값을 파일에 남기지 않아도 된다.
# 표준 라이브러리만으로, 쿠키를 받는 데 필요한 만큼만 RFC 6455를 구현한다(압축 확장은 쓰지 않는다).

WS_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
WS_SKIP_HEADERS = set(['host', 'upgrade', 'connection', 'sec-websocket-key', 'sec-websocket-version',
                       'sec-websocket-extensions', 'sec-websocket-accept', 'content-length', 'accept-encoding',
                       'transfer-encoding', 'proxy-connection'])
WS_MAX_MSG = 8 * 1024 * 1024
WS_TIMEOUT = 10
WS_TEST_REUSE = 120         # 테스트를 누를 때마다 받지 않게, 이만큼(초) 안에 받은 쿠키는 다시 쓴다
_COOKIE_ATTRS = set(['path', 'domain', 'expires', 'max-age', 'secure', 'httponly', 'samesite', 'priority', 'partitioned'])


class WsError(EVError):
    pass


class _WsClosed(Exception):
    pass


def ws_target(text, wss=False):
    """웹소켓 주소(ws://…, wss://…) 또는 Burp의 웹소켓 접속 요청 원문 →
    (보안 연결?, 호스트, 포트, 경로, Host 줄 값, [(헤더, 값)]). 원문에는 ws/wss가 안 나오므로 wss 인자로 정한다."""
    t = (text or '').strip()
    if not t:
        raise WsError('웹소켓 주소를 적어 주세요. 예: ws://127.0.0.1:12345/sso')
    headers = []
    url_re = r'(?i)^(wss?|https?)://([^/\s?#]+)(\S*)$'
    m = re.match(url_re, t)
    if m:
        scheme, hostport, path = m.group(1).lower(), m.group(2), m.group(3) or '/'
    else:
        lines = t.replace('\r\n', '\n').split('\n')
        mr = re.match(r'(?i)^GET\s+(\S+)(?:\s+HTTP/[\d.]+)?$', lines[0].strip())
        if not mr:
            raise WsError('웹소켓 주소(ws://…)나 Burp의 웹소켓 접속 요청 원문(GET … 과 Upgrade: websocket 줄)을 붙여 넣어 주세요.')
        for line in lines[1:]:
            if not line.strip():
                break
            k, sep, v = line.partition(':')
            if sep and k.strip():
                headers.append((k.strip(), v.strip()))
        target = mr.group(1)
        mu = re.match(url_re, target)
        if mu:
            scheme, hostport, path = mu.group(1).lower(), mu.group(2), mu.group(3) or '/'
        else:
            hostport = hget(headers, 'host')
            if not hostport:
                raise WsError('접속 요청 원문에 Host 줄이 없습니다. ws://호스트:포트/경로 꼴로 적어 주세요.')
            scheme, path = ('wss' if wss else 'ws'), target
    secure = scheme in ('wss', 'https')
    host, port = hostport, 443 if secure else 80
    mp = re.match(r'^\[?([^\]]+?)\]?:(\d+)$', hostport)
    if mp:
        host, port = mp.group(1), int(mp.group(2))
    if not path.startswith('/'):
        path = '/' + path
    headers = [(k, v) for k, v in headers if k.lower() not in WS_SKIP_HEADERS]     # 웹소켓 머리(키 등)는 연결할 때 새로 만든다
    return secure, host, port, path, hostport, headers


class WsConn(object):
    """열린 웹소켓 하나. 보내는 프레임은 가린다(mask), 받는 프레임은 조각(fragment)·ping을 처리한다."""

    def __init__(self, sock, buf=b''):
        self.sock = sock
        self.buf = buf

    def _read(self, n, deadline):
        while len(self.buf) < n:
            left = deadline - time.time()
            if left <= 0:
                raise socket.timeout('시간 초과')
            self.sock.settimeout(left)
            chunk = self.sock.recv(65536)
            if not chunk:
                raise _WsClosed()
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send(self, payload, opcode=1):
        if isinstance(payload, str):
            payload = payload.encode('utf-8')
        n = len(payload)
        head = bytearray([0x80 | opcode])
        if n < 126:
            head.append(0x80 | n)
        elif n < 65536:
            head.append(0x80 | 126)
            head += struct.pack('!H', n)
        else:
            head.append(0x80 | 127)
            head += struct.pack('!Q', n)
        mask = os.urandom(4)
        head += mask
        body = bytes(bytearray(c ^ mask[i % 4] for i, c in enumerate(bytearray(payload))))
        self.sock.sendall(bytes(head) + body)

    def recv(self, deadline):
        """메시지 하나(글자). 시간이 다 되면 None, 서버가 닫으면 _WsClosed."""
        parts, kind = [], None
        while True:
            try:
                b1, b2 = bytearray(self._read(2, deadline))
            except socket.timeout:
                return None
            fin, op, n = b1 & 0x80, b1 & 0x0f, b2 & 0x7f
            if n == 126:
                n = struct.unpack('!H', self._read(2, deadline))[0]
            elif n == 127:
                n = struct.unpack('!Q', self._read(8, deadline))[0]
            if n > WS_MAX_MSG:
                raise WsError('웹소켓 메시지가 너무 큽니다(%d바이트).' % n)
            mask = bytearray(self._read(4, deadline)) if b2 & 0x80 else None
            data = self._read(n, deadline) if n else b''
            if mask:
                data = bytes(bytearray(c ^ mask[i % 4] for i, c in enumerate(bytearray(data))))
            if op == 8:
                raise _WsClosed()
            if op == 9:
                self.send(data, 10)
                continue
            if op == 10:
                continue
            if op in (1, 2):
                parts, kind = [data], op
            elif op == 0 and kind is not None:
                parts.append(data)
            if fin and kind is not None:
                raw = b''.join(parts)
                return raw.decode('utf-8', 'replace') if kind == 1 else decode_bytes(raw)

    def close(self):
        try:
            self.send(struct.pack('!H', 1000), 8)
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


def ws_open(cfg, timeout=WS_TIMEOUT):
    """설정(cfg['target'] 등)대로 웹소켓에 연결한다(핸드셰이크까지)."""
    secure, host, port, path, hostport, headers = ws_target(cfg.get('target'), bool(cfg.get('wss')))
    try:
        sock = socket.create_connection((host, port), timeout=min(timeout, 10))
    except (OSError, socket.timeout) as e:
        raise WsError('웹소켓(%s:%d)에 연결하지 못했습니다: %s. SSO 에이전트가 떠 있는지(PC에 로그인했는지) 확인하세요.'
                      % (host, port, explain_net_error(e)))
    try:
        if secure:
            ctx = ssl.create_default_context()
            if not cfg.get('verify'):
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            sock = ctx.wrap_socket(sock, server_hostname=host)
        key = base64.b64encode(os.urandom(16)).decode('ascii')
        lines = ['GET %s HTTP/1.1' % path, 'Host: %s' % (hget(headers, 'host') or hostport), 'Upgrade: websocket',
                 'Connection: Upgrade', 'Sec-WebSocket-Key: %s' % key, 'Sec-WebSocket-Version: 13']
        for k, v in headers:
            if k.lower() not in WS_SKIP_HEADERS:
                lines.append('%s: %s' % (k, v))
        sock.settimeout(timeout)
        sock.sendall(('\r\n'.join(lines) + '\r\n\r\n').encode('utf-8'))
        buf = b''
        while b'\r\n\r\n' not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise WsError('웹소켓 서버가 접속 요청에 답하지 않고 끊었습니다.')
            buf += chunk
            if len(buf) > 65536:
                raise WsError('웹소켓 연결 응답이 너무 깁니다.')
        head, _, rest = buf.partition(b'\r\n\r\n')
        hl = decode_bytes(head).split('\r\n')
        ms = re.match(r'^HTTP/[\d.]+\s+(\d{3})', hl[0])
        code = int(ms.group(1)) if ms else 0
        if code != 101:
            raise WsError('웹소켓 서버가 연결을 받아 주지 않았습니다(%s). Burp에 기록된 접속 요청의 Origin·Cookie 같은 줄이 '
                          '필요할 수 있으니, 주소 대신 그 요청 원문 전체를 붙여 넣어 보세요.' % (hl[0][:80] or '응답 없음'))
        rh = parse_header_lines(hl[1:])
        want = base64.b64encode(hashlib.sha1((key + WS_GUID).encode('ascii')).digest()).decode('ascii')
        if hget(rh, 'sec-websocket-accept').strip() != want:
            raise WsError('웹소켓 연결 응답의 확인 값(Sec-WebSocket-Accept)이 맞지 않습니다.')
        return WsConn(sock, rest)
    except WsError:
        sock.close()
        raise
    except (OSError, socket.timeout, ssl.SSLError) as e:
        sock.close()
        raise WsError('웹소켓 연결 중 오류: %s' % explain_net_error(e))


def ws_messages(text):
    """보낼 메시지 칸: '---'만 있는 줄로 여러 개를 나눈다. 빈 칸이면 보내지 않고 기다리기만 한다."""
    out = [m.strip('\r\n') for m in re.split(r'(?m)^\s*---\s*$', text or '')]
    return [m for m in out if m.strip()]


def _plain_cookies(s):
    """'a=b; c=d' 또는 Set-Cookie 꼴('a=b; Path=/; HttpOnly')에서 쿠키 이름·값만."""
    s = re.sub(r'(?i)^\s*(set-)?cookie\s*:\s*', '', s or '')
    out = OrderedDict()
    for part in s.split(';'):
        k, sep, v = part.strip().partition('=')
        k = k.strip()
        if sep and k and k.lower() not in _COOKIE_ATTRS and re.match(r'^[!#$%&\'*+\-.^_`|~\w]+$', k):
            out[k] = v.strip().strip('"')
    return out


def _cookie_pairs(v):
    if isinstance(v, str):
        return _plain_cookies(v) if '=' in v else OrderedDict()
    if isinstance(v, dict):
        if 'name' in v and 'value' in v and isinstance(v['name'], str):
            return OrderedDict([(v['name'], to_scalar_str(v['value']))])
        if v and all(isinstance(x, (str, int, float)) and not isinstance(x, bool) for x in v.values()) \
                and all(re.match(r'^[\w.\-]+$', str(k)) for k in v):
            return OrderedDict((str(k), to_scalar_str(x)) for k, x in v.items())
        return OrderedDict()
    if isinstance(v, list):
        out = OrderedDict()
        for x in v:
            out.update(_cookie_pairs(x))
        return out
    return OrderedDict()


def ws_auto(text, obj):
    """추출 규칙 칸을 비웠을 때: 응답에서 쿠키처럼 생긴 것(이름에 cookie가 든 값, 'a=b; c=d' 글자)을 찾는다."""
    def walk(o, path):
        if isinstance(o, dict):
            for k, v in o.items():
                p = '%s.%s' % (path, k) if path else str(k)
                if re.search(r'cookie', str(k), re.I) and not re.search(r'(domain|path|expir|age|time)', str(k), re.I):
                    got = _cookie_pairs(v)
                    if got:
                        return got, p
                r = walk(v, p)
                if r:
                    return r
        elif isinstance(o, list):
            for i, v in enumerate(o):
                r = walk(v, '%s.%d' % (path, i) if path else str(i))
                if r:
                    return r
        return None
    if obj is not None:
        r = walk(obj, '')
        if r:
            return r[0], OrderedDict(), '응답 JSON의 %s' % r[1]
        return None
    t = (text or '').strip()
    if re.match(r'(?i)^(set-)?cookie\s*:', t) or re.match(r'^[\w.\-]+=[^;\s]*(\s*;\s*[\w.\-]+=[^;\s]*)*\s*;?$', t):
        ck = _plain_cookies(t)
        if ck:
            return ck, OrderedDict(), '응답 글자 전체(이름=값; 이름=값)'
    return None


def login_lines(text):
    """'이름=값; 이름=값' 줄은 쿠키, '헤더이름: 값' 줄은 헤더(Cookie: 는 쿠키로)."""
    ck, hd = OrderedDict(), OrderedDict()
    for line in (text or '').replace('\r', '').split('\n'):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        m = re.match(r'^([A-Za-z][\w-]*)\s*:\s*(.*)$', line)
        if m and m.group(1).lower() not in ('cookie', 'set-cookie'):
            hd[m.group(1).lower()] = m.group(2).strip()
        else:
            ck.update(_plain_cookies(line))
    return ck, hd


def ws_ref(ref, text, obj):
    """추출 규칙 칸의 {{…}}: {{json:경로}}, {{re:정규식}}, {{text}}, 뒤에 |필터."""
    base, flts = split_filters(ref)
    b = base.strip()
    if b == 'text':
        v = text
    elif b.startswith('json:'):
        got = jget(obj, b[5:].strip()) if obj is not None else None
        if isinstance(got, (dict, list)):
            # 쿠키 묶음({"SID": "…"}, [{"name":…, "value":…}])은 '이름=값; 이름=값'으로 — 추출 규칙 칸에 그 줄만 두면 쿠키가 된다
            ck = _cookie_pairs(got)
            v = '; '.join('%s=%s' % kv for kv in ck.items()) if ck else json.dumps(got, ensure_ascii=False)
        else:
            v = None if got is None else to_scalar_str(got)
    elif b.startswith('re:'):
        v = apply_filters(text, [b])
    else:
        raise WsError('추출 규칙 칸의 {{%s}}를 알 수 없습니다. {{json:경로}}, {{re:정규식}}, {{text}} 중 하나로 적어 주세요.' % ref)
    return apply_filters(v, flts)


def ws_make(make, text):
    """받은 메시지 하나로 쿠키·헤더를 만든다. 못 만들면 None. (쿠키, 헤더, 어떻게)"""
    obj = loads_lenient(text) if (text or '').strip()[:1] in ('{', '[') else None
    make = (make or '').strip()
    if not make:
        return ws_auto(text, obj)
    miss = []

    def sub(m):
        try:
            v = ws_ref(m.group(1), text, obj)
        except FlowItemError as e:
            raise WsError(str(e))
        if v is None or v == '':
            miss.append(m.group(1))
            return ''
        return v
    out = _FREF_RE.sub(sub, make)
    if miss:
        return None
    ck, hd = login_lines(out)
    if not ck and not hd:
        return None
    return ck, hd, '추출 규칙 칸대로'


def _mask_value(v):
    """화면에 보일 값: 짧은 값(8자 미만)은 그대로, 긴 값은 앞 3글자와 길이만."""
    v = v or ''
    return v if len(v) < 8 else '%s…(%d자)' % (v[:3], len(v))


def mask_text(text, limit=4000):
    """받은 메시지를 화면에 보여 줄 때: 키 이름은 두고 값만 가린다(쿠키 값이 화면·로그에 남지 않게)."""
    t = text or ''
    obj = loads_lenient(t) if t.strip()[:1] in ('{', '[') else None
    mv = _mask_value
    if obj is not None:
        def walk(o):
            if isinstance(o, dict):
                return OrderedDict((k, walk(v)) for k, v in o.items())
            if isinstance(o, list):
                return [walk(v) for v in o]
            if isinstance(o, str):
                return mv(o)
            return o
        out = json.dumps(walk(obj), ensure_ascii=False, indent=1)
    else:
        out = re.sub(r'(?<=[=:"\'])(\s*)([^\s;,&"\'<>]{8,})', lambda m: m.group(1) + mv(m.group(2)), t)
    return out[:limit] + ('\n…' if len(out) > limit else '')


_WS_PAIR_RE = re.compile(r'([A-Za-z_][\w.\-]*)\s*[=:]\s*"?([^\s;,&"<>]+)')


def _ws_field(expr, key, v, ck):
    v = v or ''
    shown = '; '.join('%s=%s' % (k, _mask_value(x)) for k, x in ck.items()) if ck else _mask_value(v)
    return OrderedDict([('expr', expr), ('key', key), ('value', shown), ('len', len(v)), ('cookies', list(ck.keys()))])


def ws_fields(text, limit=80):
    """받은 메시지에서 고를 수 있는 값(화면의 '받은 메시지에서 고르기'). 값은 가려서 돌려준다.
    [{expr: 추출 규칙 칸에 넣을 {{…}}, key: 경로·이름, value: 가린 값, len, cookies: 쿠키 묶음이면 쿠키 이름들}]"""
    t = text or ''
    obj = loads_lenient(t) if t.strip()[:1] in ('{', '[') else None
    out = []
    if obj is not None:
        def walk(o, path, key):
            if len(out) >= limit:
                return
            if isinstance(o, (dict, list)):
                # 묶음으로 내놓는 것은 이름에 cookie가 든 칸이나 [{name, value}] 목록뿐(data 같은 일반 칸을 쿠키로 오인하지 않게)
                named = isinstance(o, list) and o and all(isinstance(x, dict) and 'name' in x and 'value' in x for x in o)
                if path and (named or re.search(r'cookie', str(key), re.I)):
                    ck = _cookie_pairs(o)
                    if ck:
                        out.append(_ws_field('{{json:%s}}' % path, path, '', ck))
                items = list(o.items()) if isinstance(o, dict) else list(enumerate(o[:30]))
                for k, v in items:
                    walk(v, '%s.%s' % (path, k) if path else str(k), k)
                return
            s = '' if o is None else to_scalar_str(o)
            ck = _plain_cookies(s) if isinstance(o, str) and '=' in s else OrderedDict()
            if ck and not re.match(r'^\s*(?:(?:set-)?cookie\s*:\s*)?[\w.\-]+=[^;]*(?:;\s*[\w.\-]+(?:=[^;]*)?)*\s*;?\s*$', s, re.I):
                ck = OrderedDict()      # 주소 같은 글자는 쿠키 묶음으로 보지 않는다
            out.append(_ws_field('{{json:%s}}' % path, path, s, ck))
        walk(obj, '', '')
        return out
    whole = t.strip()
    if re.match(r'(?i)^(set-)?cookie\s*:', whole) or re.match(r'^[\w.\-]+=[^;\s]*(\s*;\s*[\w.\-]+=[^;\s]*)*\s*;?$', whole):
        ck = _plain_cookies(whole)
        if ck:
            out.append(_ws_field('{{text}}', '(메시지 전체)', whole, ck))
    seen = set()
    for m in _WS_PAIR_RE.finditer(t):
        k = m.group(1)
        if k.lower() in seen or k.lower() in ('http', 'https', 'ws', 'wss') or k.lower() in _COOKIE_ATTRS or len(out) >= limit:
            continue
        seen.add(k.lower())
        out.append(_ws_field('{{re:%s\\s*[=:]\\s*"?([^\\s;,&"<>]+)}}' % re.escape(k).replace('{', '').replace('}', ''),
                             k, m.group(2), OrderedDict()))
    if not out and whole:
        out.append(_ws_field('{{text}}', '(메시지 전체)', whole, OrderedDict()))
    return out


def ws_try_make(make, got):
    """받은 메시지들에 지금 추출 규칙 칸(비면 알아서 찾기)을 대 본다. 값은 돌려주지 않는다."""
    try:
        for x in got or []:
            r = ws_make(make, x)
            if r:
                return OrderedDict([('ok', True), ('cookies', list(r[0].keys())), ('headers', list(r[1].keys())), ('how', r[2])])
    except WsError as e:
        return OrderedDict([('ok', False), ('error', str(e))])
    if not got:
        return OrderedDict([('ok', False), ('error', '받은 메시지가 없습니다.')])
    return OrderedDict([('ok', False), ('error', '추출 규칙 칸의 값이 받은 메시지에 없습니다(빈 값).' if (make or '').strip()
                                          else '받은 메시지에서 쿠키처럼 생긴 값을 찾지 못했습니다. 아래에서 값을 골라 쿠키·헤더로 넣으세요.')])


def ws_look(cfg, quiet=1.5, most=20):
    """설정대로 보내고 오는 메시지를 모은다(쿠키는 만들지 않는다). 받은 뒤 quiet초 조용하면 끝, 전체는 기다릴 시간까지."""
    try:
        timeout = max(1.0, min(120.0, float(cfg.get('timeout') or WS_TIMEOUT)))
    except (TypeError, ValueError):
        timeout = float(WS_TIMEOUT)
    msgs = ws_messages(cfg.get('send'))
    conn = ws_open(cfg, timeout)
    got = []
    deadline = time.time() + timeout
    try:
        for i, m in enumerate(msgs):
            conn.send(m)
            if i < len(msgs) - 1:
                x = conn.recv(min(deadline, time.time() + 3))
                if x is not None:
                    got.append(x)
        while len(got) < most and time.time() < deadline:
            x = conn.recv(min(deadline, time.time() + quiet) if got else deadline)
            if x is None:
                break
            got.append(x)
    except _WsClosed:
        pass
    except (OSError, socket.timeout, ssl.SSLError) as e:
        if not got:
            raise WsError('웹소켓에서 받는 중 오류: %s' % explain_net_error(e))
    finally:
        conn.close()
    return got


def ws_login_fetch(cfg):
    """설정대로 웹소켓에 질의해 쿠키·헤더를 받는다. (쿠키, 헤더, 어떻게, 받은 메시지들)"""
    try:
        timeout = max(1.0, min(120.0, float(cfg.get('timeout') or WS_TIMEOUT)))
    except (TypeError, ValueError):
        timeout = float(WS_TIMEOUT)
    msgs = ws_messages(cfg.get('send'))
    make = cfg.get('make') or ''
    conn = ws_open(cfg, timeout)
    got, found = [], None
    deadline = time.time() + timeout
    try:
        for i, m in enumerate(msgs):
            conn.send(m)
            if i < len(msgs) - 1:       # 다음 것을 보내기 전에 답을 하나(3초까지) 기다린다
                x = conn.recv(min(deadline, time.time() + 3))
                if x is not None:
                    got.append(x)
                    found = found or ws_make(make, x)
        while found is None and time.time() < deadline:
            x = conn.recv(deadline)
            if x is None:
                break
            got.append(x)
            found = ws_make(make, x)
    except _WsClosed:
        pass
    except (OSError, socket.timeout, ssl.SSLError) as e:
        if found is None:
            raise WsError('웹소켓에서 받는 중 오류: %s' % explain_net_error(e))
    finally:
        conn.close()
    if found is None:
        e = WsError('웹소켓 응답에서 쿠키를 찾지 못했습니다(받은 메시지 %d개). %s'
                    % (len(got), '"만들기" 칸의 {{json:경로}}가 받은 메시지에 있는지 보세요.' if make.strip()
                       else '받은 메시지를 보고 "만들기" 칸에 쿠키 만드는 법을 적어 주세요.' if got
                       else '보낼 메시지가 맞는지, 기다릴 시간이 충분한지 보세요.'))
        e.got = got
        raise e
    return found[0], found[1], found[2], got


class WsLogin(object):
    """서버(호스트)마다 '웹소켓에서 로그인 쿠키 받기' 설정(보관함 폴더의 login_ws.json, 쿠키 값은 넣지 않는다)과
    마지막으로 받은 결과(메모리)."""
    KEYS = ('on', 'target', 'wss', 'verify', 'send', 'make', 'timeout')

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.last = {}          # 호스트 -> {'at', 't', 'ok', 'names', 'how', 'error', 'msgs'}

    def load(self):
        try:
            with io.open(self.path, 'r', encoding='utf-8') as fp:
                d = json.load(fp, object_pairs_hook=OrderedDict)
            return d if isinstance(d, dict) else OrderedDict()
        except (IOError, OSError, ValueError):
            return OrderedDict()

    def get(self, host):
        return self.load().get((host or '').lower())

    @classmethod
    def clean(cls, cfg):
        c = OrderedDict()
        c['on'] = bool(cfg.get('on', True))
        c['target'] = str(cfg.get('target') or '').strip()[:8000]
        c['wss'] = bool(cfg.get('wss'))
        c['verify'] = bool(cfg.get('verify'))
        c['send'] = str(cfg.get('send') or '')[:8000]
        c['make'] = str(cfg.get('make') or '')[:4000]
        try:
            c['timeout'] = max(1, min(120, int(float(cfg.get('timeout') or WS_TIMEOUT))))
        except (TypeError, ValueError):
            c['timeout'] = WS_TIMEOUT
        if c['target']:
            ws_target(c['target'], c['wss'])       # 형식이 틀리면 저장하기 전에 알린다
        return c

    def set(self, host, cfg):
        host = (host or '').strip().lower()
        if not host:
            raise EVError('어느 서버에 쓸 설정인지 골라 주세요.')
        with self.lock:
            d = self.load()
            if not cfg or not str(cfg.get('target') or '').strip():
                d.pop(host, None)
                self.last.pop(host, None)
            else:
                d[host] = self.clean(cfg)
            tmp = self.path + '.tmp'
            with io.open(tmp, 'w', encoding='utf-8') as fp:
                fp.write(json.dumps(d, ensure_ascii=False, indent=1))
            os.replace(tmp, self.path)
        return d.get(host)

    def info(self, hosts):
        d = self.load()
        out = OrderedDict()
        for h in hosts:
            c = d.get(h.lower())
            last = self.last.get(h.lower())
            if c or last:
                out[h] = OrderedDict([('cfg', c), ('last', dict((k, v) for k, v in (last or {}).items() if k != 't'))])
        return out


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


# ---------------------------------------------------------------- 조립(직접 만들기)
#
# 캡처를 통째로 분석하지 않고, 사용자가 블록을 하나씩 끼워 규칙을 만든다.
#   블록 1  목록 요청: Burp에서 복사한 요청 원문을 붙여 넣고, 쪽·편지함 자리를 정한다
#   블록 2  값 꺼내기: 목록 응답에서 메일마다 다른 값(키)을 고른다
#   블록 3  다운로드 요청: 요청 원문을 붙여 넣고, 키가 들어갈 자리를 정한다
#   블록 4  저장: 위 셋을 프로파일(profile.json)로 묶는다
# 화면은 '조립 명세'(spec)를 들고 있고, 서버는 그것으로 매번 프로파일을 새로 만든다.

LIST_ROLES = ('keep', 'page', 'offset', 'folder', 'now_ms', 'now_s', 'session')
DOWNLOAD_ROLES = ('keep', 'item', 'folder', 'now_ms', 'now_s', 'session')
SAVE_MODES = ('eml', 'file')    # 받은 것을 메일 원문으로 해석해 넣기 / 응답을 그대로 파일로 넣기
_SIZE_NAME_RE = re.compile(r'^(size|limit|rows|count|cnt|pagesize|page_size|perpage|per_page|listcount|list_count|num)$', re.I)


def guess_scheme(host, headers):
    """Burp 원문에는 http·https가 없다. 포트 80·8080이거나, 같은 호스트를 가리키는 Origin·Referer가 http://면 http로 본다.
    그 밖에는 https(대부분의 웹메일)."""
    h = (host or '').strip().lower()
    if h.endswith(':80') or h.endswith(':8080'):
        return 'http'
    if h.endswith(':443'):
        return 'https'
    for name in ('origin', 'referer'):
        v = (hget(headers, name) or '').strip().lower()
        m = re.match(r'^(https?)://([^/]+)', v)
        if m and m.group(2) == h:
            return m.group(1)
    return 'https'


def exch_from_text(text, base=''):
    """붙여 넣은 요청(Burp 요청 원문 또는 브라우저의 Copy as cURL)을 Exch로.

    base('https://호스트')를 주면 주소의 앞부분은 그것으로 정한다.
    """
    text = (text or '').strip()
    if not text:
        raise EVError('붙여 넣은 내용이 비어 있습니다.')
    if re.match(r'^curl(\.exe)?\s', text):
        return _exch_from_curl(text, base)
    first = text.split('\n', 1)[0].strip()
    if not _REQ_LINE.match(first):
        raise EVError('요청 원문이 아닙니다. Burp에서 요청 창(Request)의 내용을 첫 줄("GET /..." 또는 "POST /...")부터 '
                      '끝까지 복사해 넣어 주세요. 브라우저의 "Copy as cURL"도 됩니다.')
    rq = parse_raw_request(text.replace('\r\n', '\n').replace('\n', '\r\n'))
    target = rq['target']
    headers = rq['headers']
    body = rq['body'].rstrip(b'\r\n')
    if re.match(r'^https?://', target, re.I):
        u = urllib.parse.urlsplit(target)
        origin = '%s://%s' % (u.scheme, u.netloc)
        target = urllib.parse.urlunsplit(('', '', u.path or '/', u.query, ''))
    else:
        host = hget(headers, 'host')
        if not host and not base:
            raise EVError('요청에 Host 줄이 없습니다. 주소 칸에 https://호스트 를 적어 주세요.')
        origin = guess_scheme(host, headers) + '://' + host
    if base:
        origin = base.rstrip('/')
    if not re.match(r'^https?://[^/\s]+$', origin):
        raise EVError('주소는 https://호스트 꼴로 적어 주세요(뒤에 경로 없이): %s' % origin)
    return Exch(0, rq['method'], origin + target, headers, body, 0, [], b'')


def _exch_from_curl(text, base):
    t = text.replace('^"', '"').replace('^\r\n', ' ').replace('^\n', ' ').replace('\\\r\n', ' ').replace('\\\n', ' ')
    t = t.replace('^', '')
    m = re.search(r'''curl(?:\.exe)?\s+(?:--url\s+)?\$?(['"])(https?://.*?)\1''', t, re.S) or \
        re.search(r'''(?:^|\s)(['"]?)(https?://[^\s'"]+)\1''', t)
    if not m:
        raise EVError('curl 명령에서 주소를 찾지 못했습니다.')
    url = m.group(2)
    headers = []
    for mh in re.finditer(r'''(?:-H|--header)\s+\$?(['"])(.*?)\1''', t, re.S):
        name, sep, val = mh.group(2).partition(':')
        if sep:
            headers.append((name.strip(), val.strip()))
    mc = re.search(r'''(?:-b|--cookie)\s+\$?(['"])(.*?)\1''', t, re.S)
    if mc:
        headers.append(('Cookie', mc.group(2).strip()))
    body = b''
    md = re.search(r'''(?:--data-raw|--data-binary|--data-urlencode|--data|-d)\s+\$?(['"])(.*?)\1''', t, re.S)
    if md:
        body = md.group(2).encode('utf-8')
    mm = re.search(r'''(?:-X|--request)\s+['"]?([A-Za-z]+)''', t)
    method = mm.group(1).upper() if mm else ('POST' if body else 'GET')
    if base:
        u = urllib.parse.urlsplit(url)
        url = base.rstrip('/') + urllib.parse.urlunsplit(('', '', u.path or '/', u.query, ''))
    return Exch(0, method, url, headers, body, 0, [], b'')


def raw_of(ex, mask=True):
    """Exch를 요청 원문 글자로. mask면 쿠키 줄은 빼고 세션에 묶인 헤더 값은 가린다(파일에 남길 때)."""
    lines = ['%s %s HTTP/1.1' % (ex.method, ex.path + ('?' + ex.query if ex.query else '')), 'Host: %s' % ex.host]
    for k, v in ex.req_headers:
        lk = k.lower()
        if lk in ('host', 'content-length'):
            continue
        if mask and lk == 'cookie':
            continue
        if mask and SESSION_HEADER_RE.search(lk) and '{{' not in (v or ''):
            v = MASKED          # 사용자가 적은 참조({{…}})는 값이 아니므로 그대로 둔다
        lines.append('%s: %s' % (k, v))
    return '\r\n'.join(lines) + '\r\n\r\n' + ex.req_text()


def has_login(ex):
    """요청에 로그인 값(쿠키, Authorization·토큰 헤더)이 들어 있는지. 가려 둔 "(세션)"은 값으로 치지 않는다."""
    if cookies_of(ex.req_headers):
        return True
    return any(SESSION_HEADER_RE.search(k.lower()) and (v or '').strip() not in ('', MASKED) and '{{' not in v
               for k, v in ex.req_headers)


def _num_slot(slots, rx):
    for k, v in slots.items():
        if re.match(r'^\d{1,5}$', v or '') and rx.match(slot_name(k) or ''):
            return int(v)
    return None


def suggest_list_role(key, v, slots):
    name = slot_name(key)
    if re.match(r'^1\d{12}$', v):
        return {'role': 'now_ms'}
    if re.match(r'^1\d{9}$', v) and not ID_NAME_RE.search(name or ''):
        return {'role': 'now_s'}
    if name and PAGE_NAME_RE.match(name) and re.match(r'^\d{1,7}$', v):
        if OFFSET_NAME_RE.search(name):
            return {'role': 'offset', 'start': 0, 'step': _num_slot(slots, _SIZE_NAME_RE) or 20}
        return {'role': 'page', 'start': 0 if v == '0' else 1, 'step': 1}
    if name and SOLO_FOLDER_RE.search(name) and v != '' and len(v) <= 80:
        return {'role': 'folder'}
    if name and TOKEN_NAME_RE.search(name) and len(v) >= 8:
        return {'role': 'session'}
    return {'role': 'keep'}


def describe_request(ex, kind='list', list_resp=None, rule=None, folder_value=''):
    """화면에 보여 줄 요청의 값 자리들과, 자리마다 어림잡은 쓰임."""
    slots = req_slots(ex)
    rows = []
    taken_page = False
    cols = _item_columns(list_resp, rule) if kind == 'download' else None
    for key, v in slots.items():
        if key[0] == 'path' and v == '':
            continue
        if kind == 'list':
            role = suggest_list_role(key, v, slots)
            if role['role'] in ('page', 'offset'):
                if taken_page:
                    role = {'role': 'keep'}
                taken_page = True
        else:
            role = suggest_download_role(key, v, cols, rule, folder_value)
        row = {'code': slot_code(key), 'label': slot_label(key), 'name': slot_name(key), 'value': v}
        row.update(role)
        rows.append(row)
    return {'method': ex.method, 'url': ex.url, 'base': ex.base, 'path': ex.path, 'slots': rows,
            'login': has_login(ex), 'body_kind': ex.body_kind()}


def _item_columns(resp_ex, rule):
    """목록 응답의 항목들을 열로: [(열 경로 또는 필드 이름, [값...])]."""
    if resp_ex is None or not rule:
        return []
    if rule.get('type') == 'json':
        arr = jget(resp_ex.json(), rule.get('items', ''))
        if isinstance(arr, dict):
            arr = list(arr.values())
        if not isinstance(arr, list):
            return []
        order = OrderedDict()
        for it in arr[:500]:
            for p, val in json_leaves(it):
                if re.search(r'(^|\.)\d+(\.|$)', p) or isinstance(val, bool) or val is None:
                    continue
                order.setdefault(p, []).append(to_scalar_str(val))
        idp = (rule.get('fields') or {}).get('id')
        out = list(order.items())
        out.sort(key=lambda t: t[0] != idp)          # 키 열을 맨 앞에
        return out
    try:
        items = parse_items(rule, resp_ex.text(), {'folder': ''}, None)
    except Exception:
        return []
    names = OrderedDict()
    for it in items:
        for k, val in it.items():
            names.setdefault(k, []).append(val)
    return list(names.items())


def suggest_download_role(key, v, cols, rule, folder_value):
    name = slot_name(key)
    if folder_value and v == folder_value and (SOLO_FOLDER_RE.search(name or '') or not v.isdigit()):
        return {'role': 'folder', 'why': '지금 편지함 값과 같음'}
    if v != '':
        # 값으로 맞춰 보기(가장 믿을 만함). 메일마다 값이 다른 열을 먼저 본다.
        # 항목이 둘 이상인데 모든 항목에서 값이 같은 열은 건너뛴다 — 그런 값은 "그대로" 둬도 똑같다.
        many = max([len(vals) for _c, vals in cols or []] or [0]) >= 2
        varying = [(col, vals) for col, vals in cols or [] if len(set(vals)) >= 2 or not many]
        for col, vals in varying:
            if v in vals:
                return {'role': 'item', 'field': col, 'why': '목록 응답의 "%s" 값과 같음' % col}
        # 자리 값 안에 목록 값이 들어 있는 경우(예: 163247.patch, mail_123.eml, MSG-123)
        best = None
        for col, vals in varying:
            for x in set(vals):
                if len(x) < 3 or len(x) >= len(v):
                    continue
                for m in re.finditer(re.escape(x), v):
                    a, b = m.start(), m.end()
                    if (a and v[a - 1].isalnum()) or (b < len(v) and v[b].isalnum()):
                        continue
                    if best is None or len(x) > len(best[1]):
                        best = (col, x, v[:a], v[b:])
                    break
        if best:
            col, x, pre, post = best
            return {'role': 'item', 'field': col, 'pre': pre, 'post': post,
                    'why': '"%s"의 %s 자리에 목록의 "%s" 값이 들어 있음(앞뒤 글자는 그대로)' % (v, x, col)}
        if rule and rule.get('type') == 'json':  # 이름으로 맞춰 보기
            for col, _vals in cols or []:
                if name and col.split('.')[-1].lower() == name.lower():
                    return {'role': 'item', 'field': col, 'why': '목록 응답의 "%s"와 이름이 같음' % col}
    if re.match(r'^1\d{12}$', v):
        return {'role': 'now_ms'}
    if name and TOKEN_NAME_RE.search(name) and len(v) >= 8:
        return {'role': 'session'}
    return {'role': 'keep'}


def parse_folders(text, current=''):
    """'받은편지함=0, 보낸편지함=1' 또는 '0, 1' → [{'name', 'value'}]."""
    out = []
    for part in re.split(r'[,\n]', text or ''):
        part = part.strip()
        if not part:
            continue
        name, sep, val = part.partition('=')
        if sep:
            out.append(OrderedDict([('name', name.strip() or val.strip()), ('value', val.strip())]))
        else:
            out.append(OrderedDict([('name', part), ('value', part)]))
    if not out and current != '':
        out.append(OrderedDict([('name', current), ('value', current)]))
    return out


def _repl_for(ex, roles, kind, rule=None):
    """자리별 쓰임(roles: {자리 글자: {...}})을 build_template의 바꿀 자리로."""
    slots = req_slots(ex)
    repl, paging, folder_key = {}, OrderedDict(), None
    for code, r in (roles or {}).items():
        key = slot_from_code(code, slots)
        role = (r or {}).get('role') or 'keep'
        if key is None or role == 'keep':
            continue
        allowed = LIST_ROLES if kind == 'list' else DOWNLOAD_ROLES
        if role not in allowed:
            raise EVError('%s의 쓰임 "%s"을(를) 알 수 없습니다.' % (slot_label(key), role))
        if role in ('page', 'offset'):
            name = 'page' if not paging else 'page%d' % (len(paging) + 1)
            try:
                start, step = int(r.get('start', 1 if role == 'page' else 0)), int(r.get('step', 1))
            except (TypeError, ValueError):
                raise EVError('%s의 시작값·증가값은 숫자여야 합니다.' % slot_label(key))
            if step < 1:
                raise EVError('%s의 증가값은 1 이상이어야 합니다.' % slot_label(key))
            paging[name] = OrderedDict([('start', start), ('step', step)])
            repl[key] = [('var', name)]
        elif role == 'folder':
            repl[key] = [('var', 'folder')]
            folder_key = key
        elif role in ('now_ms', 'now_s'):
            repl[key] = [('var', role)]
        elif role == 'session':
            if not slot_name(key):
                raise EVError('%s은(는) 이름이 없는 자리라 세션 값으로 둘 수 없습니다.' % slot_label(key))
            repl[key] = [('var', 'session.param.%s' % slot_name(key))]
        elif role == 'item':
            parts = [('var', _field_for(r.get('field') or 'id', rule))]
            if r.get('pre'):
                parts.insert(0, ('const', str(r['pre'])))
            if r.get('post'):
                parts.append(('const', str(r['post'])))
            repl[key] = parts
    return repl, paging, folder_key


def _field_for(col, rule):
    """다운로드에 넣을 목록 값(JSON 경로 또는 필드 이름)을 프로파일의 필드 이름으로. JSON이면 없을 때 더한다."""
    if not rule:
        raise EVError('먼저 블록 2에서 목록 응답의 키를 정해 주세요.')
    fields = rule['fields']
    if rule.get('type') == 'json':
        for name, rel in fields.items():
            if rel == col:
                return name
        name = Analyzer._field_name(col, fields)
        fields[name] = col
        return name
    if col in fields:
        return col
    raise EVError('목록 규칙에 "%s" 값이 없습니다. 블록 2를 다시 확인해 주세요.' % col)


def build_profile(spec, need_download=False):
    """조립 명세로 프로파일을 만든다. 반환: (프로파일, 목록 요청 Exch, 다운로드 요청 Exch 또는 None)."""
    spec = spec or {}
    base = (spec.get('base') or '').strip()
    ls = spec.get('list') or {}
    if not (ls.get('raw') or '').strip():
        raise EVError('블록 1에 목록 요청을 붙여 넣어 주세요.')
    L = exch_from_text(ls['raw'], base)
    base = L.base
    lrepl, paging, fkey = _repl_for(L, ls.get('roles'), 'list')
    folder_val = req_slots(L).get(fkey) if fkey else None
    folders = parse_folders(ls.get('folders'), folder_val or '') if fkey else [
        OrderedDict([('name', '기본'), ('value', '')])]
    cookies = cookies_of(L.req_headers)
    ltpl = build_template(L, lrepl, cookies)
    rule = spec.get('parse') or None
    if rule:
        rule = json.loads(json.dumps(rule), object_pairs_hook=OrderedDict)
        if rule.get('type') not in ('json', 'regex') or not (rule.get('fields') or {}).get('id'):
            raise EVError('블록 2의 값 꺼내기 규칙이 비어 있습니다. 키를 다시 골라 주세요.')
        if fkey is not None:
            Analyzer._folder_in_patterns(rule, folder_val, {'folder': (fkey, [folder_val])})
    steps = []
    D = None
    ds = spec.get('download') or {}
    if (ds.get('raw') or '').strip():
        if not rule:
            raise EVError('다운로드 요청에 넣을 키가 아직 없습니다. 블록 2에서 목록 응답의 키를 먼저 정해 주세요.')
        D = exch_from_text(ds['raw'], base)
        if hget(D.req_headers, 'host') and hget(D.req_headers, 'host') != urllib.parse.urlsplit(base).netloc:
            D = exch_from_text(ds['raw'])           # 다운로드는 다른 호스트로 가는 경우
        drepl, _pg, _fk = _repl_for(D, ds.get('roles'), 'download', rule)
        if not any(p[0] == 'var' and p[1] not in ('folder', 'now_ms', 'now_s') and not p[1].startswith('session.')
                   for parts in drepl.values() for p in parts):
            raise EVError('블록 3에서 목록의 키를 넣을 자리를 하나 이상 정해 주세요. 그대로 두면 늘 같은 메일만 받습니다.')
        dtpl = build_template(D, drepl, cookies_of(D.req_headers) or cookies)
        if D.base != base:
            dtpl['url'] = D.base + dtpl['url']
        steps.append(OrderedDict([('request', dtpl)]))
    elif need_download:
        raise EVError('블록 3에 다운로드 요청을 붙여 넣어 주세요.')
    if rule is None:
        rule = OrderedDict([('type', 'json'), ('items', ''), ('fields', OrderedDict())])
    p = Analyzer._make_profile(L, base, folders, ltpl, OrderedDict([('vars', paging), ('max_pages', 2000)])
                               if paging else None, rule, steps, fkey is not None)
    if ds.get('unwrap'):
        p['download']['unwrap'] = ds['unwrap']
    save = ds.get('save') or 'eml'
    if save not in SAVE_MODES:
        raise EVError('저장 방식 "%s"을(를) 알 수 없습니다.' % save)
    p['download']['save'] = save
    # 로그인 쿠키·인증 헤더·세션 값을 쓰는 규칙만 수집 전에 세션을 요구한다(공개 사이트는 세션 없이 돈다)
    p['session']['needed'] = bool(has_login(L) or (D is not None and has_login(D))
                                  or '{{session.' in json.dumps(p, ensure_ascii=False))
    # 다시 고칠 수 있게 명세도 남긴다. 쿠키와 세션 값은 빼고.
    keep = OrderedDict([('base', base), ('list', OrderedDict([
        ('raw', raw_of(L)), ('roles', ls.get('roles') or {}), ('folders', ls.get('folders') or '')]))])
    if spec.get('parse'):
        keep['parse'] = spec['parse']
    if D is not None:
        keep['download'] = OrderedDict([('raw', raw_of(D)), ('roles', ds.get('roles') or {}), ('save', save)])
    p['_build'] = keep
    return p, L, D


def resp_to_exch(L, resp):
    """보낸 목록 요청과 받은 응답을 Exch 하나로(값 꺼내기에서 쓴다)."""
    return Exch(0, L.method, resp.url, L.req_headers, L.req_body, resp.status, resp.headers, resp.body)


def describe_list_response(ex):
    """목록 응답에서 고를 거리: JSON이면 항목 배열과 열, 글자면 메일 키처럼 생긴 되풀이 값."""
    an = Analyzer([ex])
    out = {'json': ex.json() is not None, 'arrays': [], 'guesses': []}
    for c in sorted(an._list_candidates(ex), key=lambda c: -c['score']):
        if c['kind'] == 'json':
            rows = an._rows_of(ex, c['apath'])
            fields = OrderedDict()
            for r in rows[:50]:
                for p, v in r.items():
                    if re.search(r'(^|\.)\d+(\.|$)', p):
                        continue
                    if p not in fields or (fields[p] == '' and v != ''):
                        fields[p] = v
            keys = [col[1] for col in c['columns']]
            out['arrays'].append({'path': c['apath'], 'count': c['count'], 'keys': keys,
                                  'fields': [{'path': p, 'sample': v[:60], 'key': p in keys} for p, v in fields.items()]})
        else:
            out['guesses'].append({'pattern': c['field'], 'count': c['count'], 'sample': c.get('sample', '')[:60],
                                   'name': c.get('name', '')})
    if out['json'] and not out['arrays']:
        for apath, arr in json_arrays(ex.json()):
            if arr and isinstance(arr[0], dict):
                out['arrays'].append({'path': apath, 'count': len(arr), 'keys': [], 'fields': [
                    {'path': p, 'sample': to_scalar_str(v)[:60], 'key': False}
                    for p, v in json_leaves(arr[0]) if not re.search(r'(^|\.)\d+(\.|$)', p)]})
    return out


def make_rule(ex, choice):
    """화면에서 고른 것(choice)으로 목록 해석 규칙을 만든다.

    choice: {'type': 'json', 'items': 배열 경로, 'id': 키 경로}
            {'type': 'regex', 'id': 정규식} 또는 {'type': 'regex', 'samples': [응답에 보이는 키 값 1~2개]}
    """
    choice = choice or {}
    if choice.get('type') == 'json':
        if not choice.get('id'):
            raise EVError('키로 쓸 필드를 골라 주세요.')
        fields = OrderedDict([('id', choice['id'])])
        rule = OrderedDict([('type', 'json'), ('items', choice.get('items') or ''), ('fields', fields)])
        if ex is not None and ex.json() is not None:
            Analyzer([ex])._add_display_fields(ex, rule['items'], fields)
        for name, rel in (choice.get('extra') or {}).items():
            if name not in fields and rel:
                fields[name] = rel
        return rule
    if choice.get('type') != 'regex':
        raise EVError('값 꺼내는 방식을 골라 주세요.')
    pat = (choice.get('id') or '').strip()
    note = ''
    samples = [s.strip() for s in choice.get('samples') or [] if s and s.strip()]
    if not pat and samples:
        if ex is None:
            raise EVError('먼저 블록 1에서 "보내 보기"로 목록 응답을 받아 주세요.')
        text = ex.text()
        miss = [s for s in samples if s not in text]
        if miss:
            raise EVError('응답에 이 값이 없습니다: %s — 응답 보기에서 보이는 그대로 적어 주세요.' % ', '.join(miss))
        got = derive_regex([(text, s) for s in samples])
        if not got:
            raise EVError('그 값들을 잡아내는 규칙을 만들지 못했습니다. 다른 메일의 키 값으로 해 보거나, 정규식을 직접 적어 주세요.')
        pat, _n, q = got
        if q < 1.0:
            note = '모양이 다른 값도 섞여 잡혔습니다. 아래 목록을 보고 정규식을 다듬어 주세요.'
    if not pat:
        raise EVError('정규식을 적거나, 응답에 보이는 키 값을 1~2개 적어 주세요.')
    try:
        rx = re.compile(render_tpl(pat, {'folder': ''}, None) if '{{' in pat else pat)
    except (re.error, EVError) as e:
        raise EVError('정규식 오류: %s' % e)
    if rx.groups < 1 and not rx.groupindex:
        raise EVError('정규식에 키를 담을 괄호 ( ) 가 있어야 합니다.')
    rule = OrderedDict([('type', 'regex'), ('fields', OrderedDict([('id', pat)]))])
    if choice.get('unescape'):
        rule['unescape'] = choice['unescape']
    if note:
        rule['_note'] = note
    return rule


# ---------------------------------------------------------------- 키를 글로 적기
#
# 사내에는 AI가 없으니 문장을 알아듣는 것이 아니다. 적은 글을 낱말로 나눠, 응답에 실제로 있는
# 필드 이름(대소문자·밑줄·점 무시)이나 값과 맞는 것을 찾는다. "id 말고 mailSN"처럼 뺄 것도 적을 수 있다.

_SAY_Q = u'"\'`“”‘’「」『』'
_SAY_QUOTE_RE = re.compile(u'[%s]([^%s]{1,80})[%s]' % (_SAY_Q, _SAY_Q, _SAY_Q))
_SAY_ASCII_RE = re.compile(r'[A-Za-z0-9_$@][A-Za-z0-9_$@.\-\[\]]*')
_SAY_NEG_RE = re.compile(u'^\\s*(은|는|이|가|값은|값이|값|도)?\\s*(말고|아니고|아니라|아님|아니에요|아닙니다|빼고|제외)')
_HANGUL_RE = re.compile(u'[가-힣]')


def say_words(text):
    """글에서 맞춰 볼 낱말들: [(낱말, 빼라는 말인지)]. 따옴표 안, 영문·숫자 덩어리, 한글이 든 덩어리."""
    out = OrderedDict()

    def add(w, end):
        w = w.strip().strip(u'.,:;!?()<>{}-')
        if not w:
            return
        neg = bool(_SAY_NEG_RE.match(text[end:end + 12]))
        out[w] = out.get(w, False) or neg

    for m in _SAY_QUOTE_RE.finditer(text):
        add(m.group(1), m.end())
    for m in _SAY_ASCII_RE.finditer(text):
        add(m.group(0), m.end())
    for m in re.finditer(r'\S+', text):
        if _HANGUL_RE.search(m.group(0)):
            add(m.group(0), m.end())        # 한글 필드 이름(번호·제목 …)도 맞춰 본다
    return list(out.items())


def _say_norm(s):
    return re.sub(u'[^0-9a-z가-힣]', '', re.sub(r'\[\d*\]', '', s).lower())


def _say_name(w, names):
    """낱말 w가 이름들(경로, 끝 이름 …) 가운데 하나를 가리키면 (점수, 까닭)."""
    w2 = re.sub(r'\[\d*\]', '', w)
    if w2 in names:
        return 100, '이름이 같음'
    if w2.lower() in [n.lower() for n in names]:
        return 90, '대소문자만 다름'
    nw = _say_norm(w)
    if len(nw) >= 2 and nw in [_say_norm(n) for n in names]:
        return 80, '밑줄·점 같은 기호만 다름'
    for n in names:            # 한글 이름 뒤에 토씨가 붙은 것: "번호가", "제목은"
        if _HANGUL_RE.search(n) and w.startswith(n) and 0 < len(w) - len(n) <= 3 and \
                not re.search(u'[^가-힣]', w[len(n):]):
            return 70, '이름 뒤에 토씨'
    return 0, ''


def _say_rows(ex, apath):
    data = ex.json()
    for ap, arr in json_arrays(data) if data is not None else []:
        if ap == apath:
            return [OrderedDict((p, to_scalar_str(v)) for p, v in json_leaves(it))
                    for it in arr[:500] if isinstance(it, dict)]
    return []


def choice_from_words(ex, text, desc=None):
    """적은 글에서 키를 찾아 choice로. {'choice', 'word', 'how', 'others'}. 못 찾으면 EVError(비슷한 이름을 알려 줌)."""
    text = (text or '').strip()
    if not text:
        raise EVError('키 이름이나 응답에 보이는 키 값을 적어 주세요.')
    if ex is None:
        raise EVError('먼저 블록 1에서 "보내 보기"로 목록 응답을 받아 주세요.')
    desc = desc or describe_list_response(ex)
    words = say_words(text)
    if not words:
        raise EVError('적은 글에서 맞춰 볼 낱말을 찾지 못했습니다. 필드 이름(예: mailId)이나 키 값(예: 12345)을 적어 주세요.')
    pos = [w for w, neg in words if not neg]
    negs = [w for w, neg in words if neg]
    cands = []          # (점수, 차례, choice, 낱말, 까닭)
    banned = set()
    order = 0
    names_all = []

    for a in desc.get('arrays') or []:
        rows = _say_rows(ex, a['path'])
        for f in a['fields']:
            order += 1
            p = f['path']
            names = [p, p.split('.')[-1], (a['path'] + '.' + p) if a['path'] else p]
            names_all.append(p)
            key = (a['path'], p)
            vals = [r.get(p, '') for r in rows]
            distinct = len(set(vals)) == len(vals) and len(vals) > 1
            bonus = (5 if f.get('key') else 0) + (3 if distinct else 0) + (2 if ID_TAIL_RE.search(p) else 0)
            choice = {'type': 'json', 'items': a['path'], 'id': p}
            for w in negs:
                if _say_name(w, names)[0] >= 70 or (len(w) >= 2 and w in vals):
                    banned.add(key)
            for w in pos:
                sc, why = _say_name(w, names)
                if sc:
                    cands.append((sc + bonus, order, choice, w, '필드 %s (%s)' % (p, why), key))
                elif len(w) >= 2 and w in vals and not (w.isdigit() and len(w) < 3):
                    cands.append((60 + bonus, order, choice, w, '값 "%s"이(가) 든 필드 %s' % (w, p), key))

    if not desc.get('arrays'):
        body = ex.text()
        for g in desc.get('guesses') or []:
            order += 1
            if not g.get('name'):
                continue
            names_all.append(g['name'])
            for w in pos:
                sc, why = _say_name(w, [g['name']])
                if sc:
                    cands.append((sc, order, {'type': 'regex', 'id': g['pattern']}, w,
                                  '%s 자리 (%s, 예: %s)' % (g['name'], why, g['sample']), ('g', g['pattern'])))
        named = set(c[3] for c in cands)
        for w in pos:
            if w in named or not re.match(r'^[A-Za-z_][\w\-]*$', w):
                continue
            # 응답 글 안의 "이름=값", "이름: 값", <input name="이름" value="값">
            vals = []
            v_re = r'''([0-9A-Za-z_\-.:|%@+]{1,80})'''
            for rx in (r'(?<![\w\-])' + re.escape(w) + r'''\s*["']?\s*[=:]\s*["']?''' + v_re,
                       r'''\bname\s*=\s*["']?''' + re.escape(w) + r'''["'\s][^>]{0,200}?\bvalue\s*=\s*["']?''' + v_re):
                for m in re.finditer(rx, body, re.I):
                    if m.group(1) not in vals and m.group(1).lower() != w.lower():
                        vals.append(m.group(1))
            if vals:
                got = derive_regex([(body, v) for v in vals[:2]])
                if got:
                    cands.append((75, order, {'type': 'regex', 'id': got[0]}, w,
                                  '응답 글의 %s=… 자리 (예: %s, %d개)' % (w, vals[0], len(vals)), ('r', got[0])))
        seen = [w for w in pos if len(w) >= 2 and not (w.isdigit() and len(w) < 3) and _occurrences(body, w, 1)
                and w not in named]
        if seen and not cands:
            cands.append((60, order, {'type': 'regex', 'samples': seen[:2]}, seen[0],
                          '응답에 보이는 값 %s' % ', '.join('"%s"' % s for s in seen[:2]), ('s', tuple(seen[:2]))))

    cands = [c for c in cands if c[5] not in banned]
    cands.sort(key=lambda c: (-c[0], c[1]))
    picked, seen_keys = [], set()
    for c in cands:
        if c[5] not in seen_keys:
            seen_keys.add(c[5])
            picked.append(c)
    if not picked:
        lines = ['적은 글에서 응답에 있는 필드 이름이나 값을 찾지 못했습니다.']
        lowers = OrderedDict((n.split('.')[-1].lower(), n) for n in names_all)
        near = []
        for w in pos:
            for m in difflib.get_close_matches(w.lower(), list(lowers.keys()), 3, 0.6):
                if lowers[m] not in near:
                    near.append(lowers[m])
        if near:
            lines.append('비슷한 이름: ' + ', '.join(near) + ' — 이 가운데 하나면 그 이름을 적어 주세요.')
        keys = [f['path'] for a in desc.get('arrays') or [] for f in a['fields'] if f.get('key')]
        if keys:
            lines.append('항목마다 값이 다른 필드(키 후보): ' + ', '.join(keys[:12]))
        elif names_all:
            lines.append('응답에 있는 이름: ' + ', '.join(names_all[:12]))
        raise EVError('\n'.join(lines))
    best = picked[0]
    others = [c[4] for c in picked[1:5]]
    return {'choice': best[2], 'word': best[3], 'how': best[4], 'others': others}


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


# ---------------------------------------------------------------- 프로젝트(노드를 선으로 이은 자동화)
#
# n8n처럼 노드를 선으로 잇는다. 이전 노드가 낸 항목마다 다음 노드가 한 번씩 돈다.
#   request  요청       붙여 넣은 요청 원문 + 값 파라미터마다 넣을 값
#                       (그대로 / 값 넣기(이전 노드 값·직접 쓴 값) / 값마다 반복 / 페이지 번호 / 오프셋 / 시각 / 세션 값)
#   split    항목 추출 이전 요청의 응답에서 배열(JSON)이나 되풀이 값(정규식)을 항목들로
#   dedupe   중복 제거     키로 이미 받은 항목을 거른다(보관함의 기록과 견줌)
#   save     저장       이전 요청의 응답을 보관함에 저장하는다(메일 원문이면 eml로, 아니면 파일로)
#
# 이전 노드의 값은 {{노드id:경로}}로 가리킨다.
#   {{n2:mailKey}}             항목 추출이 낸 항목의 필드
#   {{n1:json:data.token}}     요청 응답 JSON의 값 (요청 노드는 json: 를 빼도 됨)
#   {{n1:header:X-Token}}      응답 헤더      {{n1:cookie:JSESSIONID}}  응답이 심은 쿠키
#   {{n1:status}} {{n1:url}} {{n1:body}}       {{n1:slot:파라미터}} {{n1:label:파라미터}}  그 요청에 넣은 값·이름
#   {{flow}} {{date}} {{now_ms}} {{now_s}}     프로젝트 이름, 오늘 날짜, 지금 시각
#   {{date-7d}} {{date:%Y%m%d}} {{date+1d:%Y.%m.%d}}   날짜 더하고 빼기(d 일·w 주·h 시간)·형식(%Y %y %m %d %H %M %S)
#   참조 안에는 짝이 맞는 {}를 쓸 수 있다: {{n1:body|re:(\d{4})}}

FLOW_TYPES = OrderedDict([('request', 'HTTP 요청'), ('split', '항목 추출'), ('dedupe', '중복 제거'), ('if', '조건 분기'),
                          ('save', '저장'), ('note', '메모')])
# 2026-12-08 이름 통일 전의 기본 이름. 노드 이름이 이것과 똑같으면(기본 이름 그대로 쓰던 것) 읽을 때 새 이름으로 옮긴다.
# 사용자가 고친 이름은 그대로 둔다
OLD_TYPE_NAMES = {'split': '목록 분할', 'dedupe': '신규 필터', 'save': '보관함 저장'}


def migrate_node_names(f):
    for n in (f.get('nodes') if isinstance(f, dict) else None) or []:
        if isinstance(n, dict) and n.get('name') and OLD_TYPE_NAMES.get(n.get('type')) == n.get('name'):
            n['name'] = FLOW_TYPES[n['type']]
    return f
IF_OPS = OrderedDict([('eq', '같음'), ('ne', '다름'), ('contains', '포함'), ('not_contains', '포함 안 함'),
                      ('regex', '정규식 일치'), ('empty', '비어 있음'), ('not_empty', '값 있음'),
                      ('gt', '보다 큼(숫자)'), ('lt', '보다 작음(숫자)')])
IF_PORTS = ('true', 'false')
SCHED_UNITS = OrderedDict([('min', 60), ('hour', 3600), ('day', 86400)])
SLOT_SRCS = ('keep', 'expr', 'list', 'page', 'offset', 'cursor', 'now_ms', 'now_s', 'session')
PAGE_SRCS = ('page', 'offset', 'cursor')
WAIT_MAX = 600      # 요청 전 대기 최대(초)


class _RefMatch(object):
    __slots__ = ('string', '_a', '_b', '_inner')

    def __init__(self, string, a, b, inner):
        self.string, self._a, self._b, self._inner = string, a, b, inner

    def group(self, i=0):
        return self.string[self._a:self._b] if i == 0 else self._inner

    def start(self):
        return self._a

    def end(self):
        return self._b


class _RefScanner(object):
    """{{…}} 참조 찾기(re 패턴과 같은 sub·search·finditer). 예전 패턴과 달리 안쪽에 짝이 맞는 중괄호를 둘 수 있다
    (정규식의 d{4} 같은 반복 횟수). 역슬래시로 막은 괄호는 짝을 세지 않는다. 단 맨 끝 }} 바로 앞의 역슬래시는 그냥 글자로 본다
    (replace:/:역슬래시 같은 것). {가 셋 이상 이어지면 마지막 둘부터 참조로 본다(JSON 본문 {"a":{{n1:x}}} 등)."""

    def finditer(self, s):
        s = s or ''
        n, i = len(s), 0
        while True:
            a = s.find('{{', i)
            if a < 0:
                return
            while a + 2 < n and s[a + 2] == '{':
                a += 1
            j, depth, end = a + 2, 0, -1
            while j < n:
                c = s[j]
                if c == '\\':
                    if not depth and s.startswith('}}', j + 1) and not s.startswith('}}}', j + 1):
                        j += 1
                    else:
                        j += 2
                    continue
                if c == '{':
                    depth += 1
                elif c == '}':
                    if depth:
                        depth -= 1
                    elif s.startswith('}}', j):
                        end = j
                        break
                    else:
                        break
                j += 1
            if end < 0:
                i = a + 2
                continue
            inner = s[a + 2:end].strip()
            if inner:
                yield _RefMatch(s, a, end + 2, inner)
            i = end + 2

    def search(self, s):
        for m in self.finditer(s):
            return m
        return None

    def sub(self, fn, s):
        s = s or ''
        out, k = [], 0
        for m in self.finditer(s):
            out.append(s[k:m.start()])
            out.append(fn(m) if callable(fn) else fn)
            k = m.end()
        out.append(s[k:])
        return ''.join(out)


_FREF_RE = _RefScanner()
_DATE_REF_RE = re.compile(r'^date\s*(?:([+-])\s*(\d{1,4})\s*([dwh]))?\s*(?::(.*))?$', re.S)
_DATE_UNIT = {'d': 86400, 'w': 604800, 'h': 3600}


def fmt_time(t, fmt):
    """%Y %y %m %d %H %M %S %% 만 바꾸는 strftime(윈도우 지역 설정·한글 형식 글자와 상관없이)."""
    codes = {'Y': '%04d' % t.year, 'y': '%02d' % (t.year % 100), 'm': '%02d' % t.month, 'd': '%02d' % t.day,
             'H': '%02d' % t.hour, 'M': '%02d' % t.minute, 'S': '%02d' % t.second, '%': '%'}
    return re.sub(r'%(.)', lambda m: codes.get(m.group(1), m.group(0)), fmt, flags=re.S)


def date_value(ref, now=None):
    """{{date}} {{date-7d}} {{date:%Y%m%d}} {{date+1w:%Y.%m.%d}} → 글자. 날짜 식이 아니면 None."""
    m = _DATE_REF_RE.match((ref or '').strip())
    if not m:
        return None
    t = now or datetime.datetime.now()
    if m.group(1):
        sec = int(m.group(2)) * _DATE_UNIT[m.group(3)]
        t = t + datetime.timedelta(seconds=sec if m.group(1) == '+' else -sec)
    fmt = m.group(4)
    return fmt_time(t, fmt if fmt and fmt.strip() else '%Y-%m-%d')


def node_wait(node):
    """HTTP 요청 노드의 '이 요청 전 대기(초)'. 0이면 기다리지 않음."""
    try:
        return min(WAIT_MAX, max(0.0, float(node.get('wait') or 0)))
    except (TypeError, ValueError):
        raise EVError('[%s] "이 요청 전 대기"는 초 단위 숫자여야 합니다.' % node_label(node))
_RESP_KINDS = ('json', 'header', 'cookie', 'slot', 'label', 'field')
_RESP_WHOLE = ('status', 'url', 'body', 'ctype', 'size')
_FLOW_ID_RE = re.compile(r'^f[0-9a-f]{6,16}$')
_NODE_ID_RE = re.compile(r'^n\d{1,4}$')
FLOW_HTTP_DEFAULT = OrderedDict([('delay', 0.3), ('timeout', 60), ('retries', 2), ('verify_tls', True),
                                 ('tls_legacy', False), ('proxy', '')])
LOGIN_MARKERS = ['(?i)type\\s*=\\s*["\']?password']


def login_markers_of(flow):
    """응답 본문이 로그인 화면인지 볼 정규식들. 프로젝트에 적은 것이 없으면 기본값, 빈 목록이면 본문 검사를 하지 않는다."""
    m = flow.get('login_markers')
    if m is None:
        return list(LOGIN_MARKERS)
    return [str(x) for x in m if str(x).strip()]
SAMPLE_ROWS = 300     # 테스트 결과에 담는 항목 행 수(왼쪽 표에서 행을 골라 테스트하려고 넉넉히)
TEST_BODY_MAX = 50 * 1024 * 1024     # 테스트 응답을 내려받을 수 있게 들고 있는 크기 상한
SAMPLE_TEXT = 60000     # 테스트 결과로 화면에 보내는 응답 글자 수


def prune_json_text(obj, limit=SAMPLE_TEXT):
    """큰 JSON을 화면에 보낼 수 있게, 배열은 앞 몇 개만·긴 글자는 앞부분만 남긴 '올바른' JSON 글자로.
    (잘라 낸 원문은 JSON으로 읽히지 않아 트리·배열 후보가 사라지므로) 돌려주는 것: (글자, 배열마다 남긴 개수)."""
    for keep, slen in ((50, 4000), (20, 1000), (8, 300), (3, 120), (1, 60)):
        def cut(o):
            if isinstance(o, dict):
                return OrderedDict((k, cut(v)) for k, v in o.items())
            if isinstance(o, list):
                return [cut(v) for v in o[:keep]]
            if isinstance(o, str) and len(o) > slen:
                return o[:slen] + '…'
            return o
        t = json.dumps(cut(obj), ensure_ascii=False)
        if len(t) <= limit:
            return t, keep
    return '', 0
SPLIT_MAX = 5000


class FlowStop(Exception):
    """이번에 받을 최대 개수에 닿아 프로젝트를 여기서 끝낼 때."""


class FlowItemError(EVError):
    """항목 하나만 실패(다음 항목은 계속). transient면 연결 끊김·서버 오류처럼 잠깐의 문제라
    실패 횟수(5번이면 제외)에 세지 않는다."""

    def __init__(self, msg, transient=False, forbidden=False, status=0):
        EVError.__init__(self, msg)
        self.transient = transient
        self.forbidden = forbidden      # 403: 세션 만료로 끝나지 않은 실행에서만 실패 횟수에 센다
        self.status = status


TRANSIENT_STOP = 5      # 연결·서버 오류가 연달아 이만큼 나면 실행을 멈춘다(장애 중에 항목을 줄줄이 실패로 만들지 않게)
FORBIDDEN_STOP = 3      # 403이 연달아 이만큼 나면 세션이 만료된 것으로 본다(한 건만 403이면 그 항목만 실패)


def parse_ref(ref):
    """'n2:mailKey' → ('n2', '', 'mailKey'), 'n1:header:X' → ('n1', 'header', 'X'), 'n1:status' → ('n1', 'status', '')."""
    nid, sep, rest = ref.strip().partition(':')
    if not sep:
        return '', '', nid
    if rest in _RESP_WHOLE:
        return nid, rest, ''
    kind, sep2, path = rest.partition(':')
    if sep2 and kind in _RESP_KINDS:
        return nid, kind, path
    return nid, '', rest


# ---- 값 꺼내기·가공 필터: {{n1:body|re:name="_csrf" value="([^"]+)"}}, {{n2:link|unurl|re:id=(\d+)}}
FILTERS = OrderedDict([
    ('re', 're:정규식 — 맞은 곳에서 괄호 안 첫 묶음(괄호가 없으면 맞은 곳 전체)'),
    ('replace', 'replace:옛글자:새글자 — 바꾸기(새글자를 비우면 지우기)'),
    ('unurl', 'URL 인코딩(%XX) 풀기'), ('url', 'URL 인코딩'),
    ('unb64', 'base64 풀기'), ('b64', 'base64로'),
    ('unhtml', 'HTML 글자(&amp; 등) 풀기'), ('xml', 'XML·HTML 본문에 넣을 글자로(& < > 따옴표)'),
    ('json', 'json:경로 — 값이 JSON 글자일 때 그 안의 값'),
    ('trim', '앞뒤 공백 떼기'), ('lower', '소문자로'), ('upper', '대문자로'),
    ('default', 'default:값 — 값이 없거나 비었으면 대신 쓸 값'),
])
_FILTER_SPLIT_RE = re.compile(r'\|(?=\s*(?:%s)\s*(?::|\||$))' % '|'.join(FILTERS))
_SLOT_CODE_RE = re.compile(r'^\s*n\d+\s*:\s*(?:slot|label)\s*:\s*(?:path\|\d+|(?:query|form)\|[^|]*\|\d+|json\|[^|]*)')


def split_filters(ref):
    """'n1:body|re:(\\d+)|trim' -> ('n1:body', ['re:(\\d+)', 'trim']).
    편지함 같은 파라미터 코드(n1:slot:query|folder|0)의 |와, 정규식 안의 |(뒤에 필터 이름이 오지 않으면)는 나누지 않는다."""
    head = ''
    m = _SLOT_CODE_RE.match(ref)
    if m:
        head, ref = m.group(0), ref[m.end():]
    parts = _FILTER_SPLIT_RE.split(ref)
    return (head + parts[0]).strip(), [x.lstrip() for x in parts[1:]]


def apply_filters(v, flts):
    """필터를 차례로 건다. 값을 꺼내지 못하면 None(그 참조는 '값을 찾지 못함')."""
    for f in flts or []:
        name, _, arg = f.partition(':')
        name = name.strip()
        if name == 'default':
            if v is None or v == '':
                v = arg
            continue
        if v is None:
            return None
        if name == 're':
            try:
                m = re.search(arg, v)
            except re.error as e:
                raise FlowItemError('re 필터의 정규식이 잘못됐습니다(%s): %s' % (e, arg))
            if not m:
                return None
            v = next((g for g in m.groups() if g is not None), None) if m.groups() else m.group(0)
            if v is None:
                return None
        elif name == 'replace':
            old, _, new = arg.partition(':')
            if old:
                v = v.replace(old, new)
        elif name == 'unurl':
            v = urllib.parse.unquote(v)
        elif name == 'url':
            v = urllib.parse.quote(v, safe='')
        elif name == 'unb64':
            t = re.sub(r'\s+', '', v).replace('-', '+').replace('_', '/')
            try:
                v = decode_bytes(base64.b64decode(t + '=' * (-len(t) % 4)))
            except (ValueError, TypeError):
                return None
        elif name == 'b64':
            v = base64.b64encode(v.encode('utf-8')).decode('ascii')
        elif name == 'unhtml':
            v = html.unescape(v)
        elif name == 'xml':
            v = html.escape(v, quote=True)
        elif name == 'json':
            obj = loads_lenient(v)
            got = jget(obj, arg.strip()) if obj is not None else None
            if got is None:
                return None
            v = json.dumps(got, ensure_ascii=False) if isinstance(got, (dict, list)) else to_scalar_str(got)
        elif name == 'trim':
            v = v.strip()
        elif name == 'lower':
            v = v.lower()
        elif name == 'upper':
            v = v.upper()
    return v


# ---- 요청 원문의 첫 줄·본문에 직접 적은 {{…}}: 원문을 읽는 동안은 글자 표지로 바꿔 두었다가 되돌린다
_RAWTOK = 'zzevref%dzz'
_RAWTOK_RE = re.compile(r'zzevref(\d+)zz')
_REQLINE_RE = re.compile(r'^(\s*[A-Za-z]+[ \t]+)(.*?)([ \t]+HTTP/\d(?:\.\d)?)?[ \t]*$')


def split_raw_refs(raw):
    """(표지로 바꾼 원문, [참조 글자…], 첫 줄 주소가 통째로 참조로 시작하면 그 주소 글자). 헤더 줄의 참조는 그대로 둔다."""
    text = (raw or '').strip()
    if '{{' not in text or re.match(r'^curl(\.exe)?\s', text):
        return text, [], ''
    head, sep, body = text.replace('\r\n', '\n').partition('\n\n')
    lines = head.split('\n')
    refs = []

    def tok(m):
        refs.append(m.group(0))
        return _RAWTOK % (len(refs) - 1)
    url_expr = ''
    m = _REQLINE_RE.match(lines[0])
    if m and '{{' in m.group(2):
        target = m.group(2).strip()
        ver = m.group(3) or ' HTTP/1.1'
        if target.startswith('{{'):
            url_expr = target       # GET {{n1:json:downloadUrl}} HTTP/1.1 — 주소 전체를 이전 노드 값으로
            lines[0] = m.group(1) + '/' + ver
        else:
            lines[0] = m.group(1) + _FREF_RE.sub(tok, target) + ver
    if sep:
        body = _FREF_RE.sub(tok, body)
    return '\n'.join(lines) + (sep + body if sep else ''), refs, url_expr


def join_raw_refs(text, refs):
    if not refs or not text:
        return text
    return _RAWTOK_RE.sub(lambda m: refs[int(m.group(1))] if int(m.group(1)) < len(refs) else m.group(0), text)


def raw_with_refs(ex, refs, url_expr, mask=True):
    raw = join_raw_refs(raw_of(ex, mask=mask), refs)
    if url_expr:
        _first, sep, rest = raw.partition('\r\n')
        raw = '%s %s HTTP/1.1' % (ex.method, url_expr) + sep + rest
    return raw


def eml_in_json(data, path=''):
    """JSON 응답 안에 든 메일 원문(글자 그대로 또는 base64)을 꺼낸다. path를 비우면 찾아본다.
    (eml 바이트, 경로, 'base64'|'글자') 또는 None."""
    head = (data or b'')[:64].lstrip(b'\xef\xbb\xbf \t\r\n')
    if head[:1] not in (b'{', b'['):
        return None
    obj = loads_lenient(decode_bytes(data))
    if obj is None:
        return None
    path = (path or '').strip()
    cands = [(path, jget(obj, path))] if path else [(q, v) for q, v in json_leaves(obj) if isinstance(v, str) and len(v) >= 40]
    best = None
    for q, v in cands:
        if not isinstance(v, str):
            continue
        b = v.encode('utf-8')
        if looks_like_eml(b):
            got = (b, q, '글자')
        else:
            t = re.sub(r'\s+', '', v)
            if len(t) < 40 or not re.match(r'^[A-Za-z0-9+/=_-]+$', t):
                continue
            try:
                b = base64.b64decode((t + '=' * (-len(t) % 4)).replace('-', '+').replace('_', '/'))
            except (ValueError, TypeError):
                continue
            if not looks_like_eml(b):
                continue
            got = (b, q, 'base64')
        if best is None or len(got[0]) > len(best[0]):
            best = got
    return best


_TEXT_CT_RE = re.compile(r'(text/|json|xml|javascript|ecmascript|x-www-form-urlencoded)', re.I)


def body_kind(resp):
    """응답 본문의 종류: 'eml'(메일 원문) 'json' 'html' 'text' 'file'(그 밖의 파일·내려받기)."""
    data = resp.body or b''
    ct = (resp.ctype or '').lower()
    cd = (hget(resp.headers, 'content-disposition') or '').lower()
    if data and looks_like_eml(data):
        return 'eml'
    if 'attachment' in cd or 'filename' in cd or b'\x00' in data[:4000]:
        return 'file'
    if ct and not _TEXT_CT_RE.search(ct):
        return 'file'           # image/ application/pdf application/zip octet-stream …
    head = data[:200].lstrip(b'\xef\xbb\xbf \t\r\n')
    if 'json' in ct or head[:1] in (b'{', b'['):
        return 'json'
    if 'html' in ct or re.search(br'(?i)<html|<!doctype html|<body', data[:4000]):
        return 'html'
    return 'text'


def resp_file_name(resp):
    """응답을 파일로 받을 때의 이름: 서버가 준 이름(Content-Disposition), 없으면 주소 끝 이름, 그것도 없으면 ''."""
    n = cd_filename(resp.headers).strip()
    if not n:
        tail = urllib.parse.unquote(urllib.parse.urlsplit(resp.url or '').path.rstrip('/').rsplit('/', 1)[-1])
        n = tail if '.' in tail else ''
    return n.replace('\\', '_').replace('/', '_').strip()


class FResp(object):
    """요청 노드가 낸 값: 응답과, 이번에 파라미터마다 넣은 값."""

    def __init__(self, method, resp, used, labels, page):
        self.method = method
        self.resp = resp
        self.used = used
        self.labels = labels
        self.page = page
        self._json = False

    def text(self):
        return self.resp.text()

    def json(self):
        if self._json is False:
            self._json = None
            head = self.resp.body[:64].lstrip(b'\xef\xbb\xbf \t\r\n')
            ct = self.resp.ctype or ''
            # 헤더는 따로 두고 본문만 JSON으로 읽는다. Content-Type이 json이 아니어도(text/plain, javascript)
            # 본문 앞쪽에 { [ 가 있으면 읽어 본다: )]}', while(1); 같은 앞머리나 callback(...) 감싸기도 벗긴다.
            if 'json' in ct or head[:1] in (b'{', b'[') or (
                    'html' not in ct and re.search(br'[\[{]', head) is not None):
                self._json = loads_lenient(self.text())
        return self._json

    def get(self, kind, path):
        r = self.resp
        if kind == 'status':
            return str(r.status)
        if kind == 'url':
            return r.url
        if kind == 'body':
            return self.text()
        if kind == 'ctype':
            return r.ctype
        if kind == 'size':
            return str(len(r.body))
        if kind == 'header':
            return hget(r.headers, path, None)
        if kind == 'cookie':
            for k, v in r.headers:
                if k.lower() == 'set-cookie':
                    n, sep, val = v.split(';', 1)[0].partition('=')
                    if sep and n.strip() == path:
                        return val.strip()
            return None
        if kind == 'slot':
            return self.used.get(path)
        if kind == 'label':
            return self.labels.get(path)
        obj = self.json()
        if obj is None:
            return None
        v = jget(obj, path)
        if v is None:
            return None
        if isinstance(v, (dict, list)):
            return json.dumps(v, ensure_ascii=False)
        return to_scalar_str(v)

    def exch(self):
        return Exch(0, self.method, self.resp.url, [], b'', self.resp.status, self.resp.headers, self.resp.body)


class FItem(object):
    """노드 사이를 흐르는 항목: 이전 노드들이 낸 값(노드 id → 값)과, 중복 제거 노드가 걸어 둔 표."""
    __slots__ = ('vals', 'track', 'key', 'port')

    def __init__(self, vals=None, track=None, key=None):
        self.vals = vals or OrderedDict()
        self.track = track or []
        self.key = key
        self.port = None        # 조건 분기 노드가 내보낸 페이지('true'/'false')

    def derive(self, nid, out, key=None, tracker=None):
        v = OrderedDict(self.vals)
        v[nid] = out
        return FItem(v, self.track + [tracker] if tracker is not None else self.track,
                     key if key is not None else self.key)


def if_test(op, left, right):
    """조건 분기 판단. 판단할 수 없으면(숫자가 아님, 정규식 오류) None."""
    if op == 'eq':
        return left.strip() == right.strip()
    if op == 'ne':
        return left.strip() != right.strip()
    if op == 'contains':
        return right in left
    if op == 'not_contains':
        return right not in left
    if op == 'empty':
        return not left.strip()
    if op == 'not_empty':
        return bool(left.strip())
    if op == 'regex':
        try:
            return re.search(right, left) is not None
        except re.error:
            return None
    try:
        a, b = float(left.strip().replace(',', '')), float(right.strip().replace(',', ''))
    except ValueError:
        return None
    return a > b if op == 'gt' else a < b


def node_label(node):
    return '%s %s' % (node.get('id', ''), node.get('name') or FLOW_TYPES.get(node.get('type'), ''))


COMPARE_MAX = 20000         # 대조표에 남길 항목 수(중복 제거 노드마다)
VERSION_MAX = 30            # 프로젝트마다 남길 이전 버전 수
VERSION_GAP = 600           # 이전 버전을 남기는 간격(초). 자동 저장마다 남기면 금방 밀려나므로


class FlowConflict(EVError):
    """화면이 연 뒤에 다른 창·다른 곳에서 프로젝트를 저장했다."""

    def __init__(self, current):
        EVError.__init__(self, '다른 창(또는 다른 곳)에서 이 프로젝트를 먼저 저장했습니다. 덮어쓰지 않고 멈췄습니다.')
        self.current = current
_NODE_REF_RE = re.compile(r'\{\{\s*(n\d+)\s*:')

# ---- 목록 순서(최신순/오래된 순) 알아보기

_WHEN_KEY_RE = re.compile(r'(date|time|dt$|_dt|dttm|day|recv|sent|send|creat|receiv|arriv|wdate|regd|일시|날짜|일자|시각)', re.I)
_WHEN_SKIP_RE = re.compile(r'(read|open|expir|modif|updat|size|count|cnt|flag)', re.I)
_ID_KEY_RE = re.compile(r'(id|no|seq|sn|key|num|idx|uid)$', re.I)


def parse_when(v, today=None):
    """목록에 적힌 날짜·시각을 견줄 수 있는 (년, 월, 일, 시, 분, 초)로. 모르면 None.
    2026-11-20 02:47 · 2026.11.20 · 2026년 11월 20일 오후 2:47 · 20261120024700 · 1763600000000(ms) ·
    Thu, 20 Nov 2026 02:47:00 +0900 · 11/20/2026 · 오늘 것만 시각(14:32)으로 적는 목록 · 올해 것은 11-19."""
    s = (to_scalar_str(v) if v is not None else '').strip()
    if not s:
        return None
    today = today or datetime.datetime.now()
    if re.match(r'^\d{13}$', s) or re.match(r'^\d{10}$', s):
        t = int(s) / (1000.0 if len(s) == 13 else 1.0)
        if not 946684800 <= t <= 4102444800:     # 2000~2100년 밖이면 날짜가 아닌 번호
            return None
        return tuple(time.localtime(t)[:6])

    def hm(ampm, h, mi, se):
        h = int(h or 0)
        if ampm and ampm.lower() in ('오후', 'pm') and h < 12:
            h += 12
        elif ampm and ampm.lower() in ('오전', 'am') and h == 12:
            h = 0
        return h, int(mi or 0), int(se or 0)
    tm = r'(?:[ T,]*(오전|오후|AM|PM|am|pm)?\s*(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\s*(오전|오후|AM|PM|am|pm))?)?'
    m = re.match(r'^(\d{4})\s*[-./년]\s*(\d{1,2})\s*[-./월]\s*(\d{1,2})\s*일?' + tm, s)
    if m:
        h, mi, se = hm(m.group(4) or m.group(8), m.group(5), m.group(6), m.group(7))
        return (int(m.group(1)), int(m.group(2)), int(m.group(3)), h, mi, se)
    m = re.match(r'^(\d{4})(\d{2})(\d{2})(\d{2})?(\d{2})?(\d{2})?$', s)
    if m and 1 <= int(m.group(2)) <= 12:
        return tuple(int(x or 0) for x in m.groups())
    m = re.match(r'^(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})' + tm, s)
    if m:
        h, mi, se = hm(m.group(4) or m.group(8), m.group(5), m.group(6), m.group(7))
        return (int(m.group(3)), int(m.group(1)), int(m.group(2)), h, mi, se)
    m = re.match(r'^(\d{1,2})\s*[-./월]\s*(\d{1,2})\s*일?' + tm + '$', s)
    if m:       # 올해 것은 해를 빼고 적는 목록(11-19, 11.19 14:20)
        y = today.year if (int(m.group(1)), int(m.group(2))) <= (today.month, today.day) else today.year - 1
        h, mi, se = hm(m.group(3) or m.group(7), m.group(4), m.group(5), m.group(6))
        return (y, int(m.group(1)), int(m.group(2)), h, mi, se)
    m = re.match(r'^(오전|오후|AM|PM|am|pm)?\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(오전|오후|AM|PM|am|pm)?$', s)
    if m:       # 오늘 메일은 시각만 적는 목록
        h, mi, se = hm(m.group(1) or m.group(5), m.group(2), m.group(3), m.group(4))
        return (today.year, today.month, today.day, h, mi, se)
    try:
        t = email.utils.parsedate_tz(s)
    except (TypeError, ValueError, IndexError):
        t = None
    if t and t[0] > 1900:
        return tuple(time.localtime(email.utils.mktime_tz(t))[:6])
    return None


def _direction(vals):
    up = sum(1 for a, b in zip(vals, vals[1:]) if b > a)
    down = sum(1 for a, b in zip(vals, vals[1:]) if b < a)
    if up + down < 2:
        return ''
    if down >= 0.9 * (up + down):       # 맨 위에 고정한 메일 한두 통은 봐준다
        return 'newest'
    if up >= 0.9 * (up + down):
        return 'oldest'
    return 'mixed'


_PAGESIZE_RE = re.compile(r'^(page_?size|per_?page|page_?unit|page_?count|limit|rows|row_?count|list_?size|list_?count|list_?cnt|'
                          r'size|cnt|count|max_?results?|display_?count|num_?rows)$', re.I)
EDIT_QUIET = 60     # 예약 실행: 프로젝트를 저장한 지 이 초가 안 됐으면(고치는 중) 미룸
IF_MISS_STOP = 3    # 조건 분기: 처음 이만큼의 항목 모두에서 값을 못 찾은 참조가 있으면 실행을 멈춤


def list_order(rows):
    """목록 한 페이지의 항목들(필드 사전)이 최신 메일부터인지 오래된 메일부터인지.
    날짜처럼 생긴 필드를 먼저 보고, 없으면 번호 필드(mailId 등)가 늘어나는지 줄어드는지 본다.
    돌려주는 것: {'order': 'newest'|'oldest'|'mixed'|'', 'field': 필드, 'by': 'date'|'number'|''}"""
    rows = [r for r in rows if isinstance(r, dict)]
    out = OrderedDict([('order', ''), ('field', ''), ('by', '')])
    if len(rows) < 3:
        return out
    fields = []
    for r in rows:
        for k in r:
            if k != '_index' and k not in fields:
                fields.append(k)
    today = datetime.datetime.now()
    mixed = None
    for f in fields:
        last = f.split('.')[-1]
        if not _WHEN_KEY_RE.search(last) or _WHEN_SKIP_RE.search(last):
            continue
        vals = [parse_when(r.get(f), today) for r in rows]
        ok = [v for v in vals if v is not None]
        if len(ok) < max(3, len(rows) * 0.8):
            continue
        d = _direction(ok)
        if d in ('newest', 'oldest'):
            return OrderedDict([('order', d), ('field', f), ('by', 'date')])
        if d == 'mixed' and mixed is None:
            mixed = f
    for f in fields:
        if not _ID_KEY_RE.search(f.split('.')[-1]):
            continue
        vals = [r.get(f) for r in rows]
        if not all(re.match(r'^\d{1,18}$', str(v or '')) for v in vals):
            continue
        nums = [int(v) for v in vals]
        if len(set(nums)) < len(nums) * 0.9:
            continue
        d = _direction(nums)
        if d in ('newest', 'oldest'):
            return OrderedDict([('order', d), ('field', f), ('by', 'number')])
    if mixed:
        return OrderedDict([('order', 'mixed'), ('field', mixed), ('by', 'date')])
    return out


def order_text(o):
    if not o or not o.get('order'):
        return '목록 순서를 알아보지 못함(날짜·번호 필드 없음)'
    by = '%s %s' % (o['field'], '날짜' if o['by'] == 'date' else '번호')
    return {'newest': '최신 메일부터(%s 기준)', 'oldest': '오래된 메일부터(%s 기준)',
            'mixed': '순서가 섞여 있음(%s 기준)'}[o['order']] % by


def int_of_total(v):
    s = re.sub(r'[,\s]', '', to_scalar_str(v) if v is not None else '')
    return int(s) if re.match(r'^\d{1,12}$', s) else None


_TOTAL_STRONG_RE = re.compile(r'(total|tot_?cnt|totcnt|allcount|all_count|recordstotal)', re.I)
_TOTAL_WEAK_RE = re.compile(r'(count|cnt|num)$', re.I)
_TOTAL_SKIP_RE = re.compile(r'(unread|unseen|new|page|size|limit|offset|start|per|max|read|flag|attach|byte)', re.I)


def total_candidates(obj):
    """목록 응답 JSON에서 '전체 메일 수'처럼 생긴 값들(배열 안은 빼고). [{'path', 'value', 'strong'}]"""
    out = []
    for p, v in json_leaves(obj):
        if re.search(r'(^|\.)\d+(\.|$)', p):
            continue            # 목록 항목 안의 값
        last = p.split('.')[-1]
        if _TOTAL_SKIP_RE.search(last):
            continue
        t = int_of_total(v) if not isinstance(v, bool) else None
        if t is None:
            continue
        strong = bool(_TOTAL_STRONG_RE.search(last))
        if strong or _TOTAL_WEAK_RE.search(last):
            out.append(OrderedDict([('path', p), ('value', t), ('strong', strong)]))
    out.sort(key=lambda x: (not x['strong'], len(x['path'])))
    return out[:6]


def flow_node_refs(node):
    """노드 설정 어디엔가 적힌 {{nX:…}} 참조가 가리키는 노드 id들(항목 추출의 '대상 응답'·저장의 '대상 응답'도 포함)."""
    out = _NODE_REF_RE.findall(json.dumps(node, ensure_ascii=False))
    if node.get('type') in ('split', 'save') and node.get('source'):
        out.append(str(node['source']))
    return out


def write_unique(path, data):
    """path에 쓴다. 같은 이름이 있으면: 내용이 같으면 그대로 두고(None), 다르면 '이름 (2).확장자'처럼 새 이름으로."""
    d = os.path.dirname(path)
    if d and not os.path.isdir(d):
        os.makedirs(d)
    base, ext = os.path.splitext(path)
    p, i = path, 1
    while os.path.exists(p):
        try:
            with open(p, 'rb') as fp:
                if fp.read() == data:
                    return None
        except (IOError, OSError):
            pass
        i += 1
        p = '%s (%d)%s' % (base, i, ext)
    with open(p + '.part', 'wb') as fp:
        fp.write(data)
    os.replace(p + '.part', p)
    return p


class FlowRun(object):
    """프로젝트 한 번 돌리기. test=True면 시험(요청·저장 노드는 첫 항목만, 보관함에 저장하지 않음)."""

    def __init__(self, app, flow, mode='quick', test=False, upto=None, max_new=0, log=None, stop=None, pick=None):
        self.app = app
        self.store = app.store
        self.flow = flow
        self.nodes = OrderedDict((n['id'], n) for n in flow.get('nodes') or [] if n.get('type') != 'note')
        self.parent = {}
        self.kids = dict((k, []) for k in self.nodes)
        self.port = {}          # (앞, 뒤) → 조건 분기의 어느 페이지 출력에 이었는지
        for e in flow.get('edges') or []:
            a, b = e[0], e[1]
            if a in self.nodes and b in self.nodes and b not in self.parent and a != b:
                self.parent[b] = a
                self.kids[a].append(b)
                if self.nodes[a].get('type') == 'if':
                    self.port[(a, b)] = e[2] if len(e) > 2 and e[2] in IF_PORTS else 'true'
        for k in self.kids:     # 캔버스에서 위에 있는 노드부터
            self.kids[k].sort(key=lambda n: (int(self.nodes[n].get('y') or 0), int(self.nodes[n].get('x') or 0)))
        self._check_cycles()
        self.mode = mode if mode in ('quick', 'full', 'count') else 'quick'
        self.test = test
        self.upto = upto if upto in self.nodes else None
        self.need = None
        if self.upto:
            self.need = set([self.upto])
            cur = self.parent.get(self.upto)
            while cur:
                self.need.add(cur)
                cur = self.parent.get(cur)
        self.max_new = int(max_new or 0)
        self._log = log or (lambda m, level='info': None)
        self.stop = stop
        self.stats = OrderedDict([('requests', 0), ('items', 0), ('new', 0), ('known', 0), ('saved', 0),
                                  ('dup', 0), ('failed', 0), ('skipped', 0), ('filtered', 0), ('bytes', 0)])
        self.cnt = {'items': 0, 'new': 0, 'known': 0, 'dup': 0}
        self.warnings = []      # 실행은 끝났지만 사용자가 알아야 할 것
        self.incomplete = []    # 이번 실행에서 목록을 다 보지 못한 까닭(다음 '신규만 수집'은 전체 확인 후 수집으로)
        self._ntrans = {}       # 노드마다 연달아 난 일시 오류 수
        self._n403 = {}         # 노드마다 연달아 난 403 수
        self._probe = None      # 세션이 살아 있는지 다시 볼 때 보낼, 마지막으로 성공한 목록 요청
        self.limited = False    # '최대 N개'에 닿아 멈춤
        self.item_failed = 0    # 중복 제거를 지난 항목 중 실패한 수(다음 실행에서 다시 보려면 전체 확인 후 수집)
        self.forbidden_keys = []
        self.compare = OrderedDict()    # 중복 제거 노드마다 웹메일 목록을 수집 이력과 대조한 결과(화면의 대조표)
        self.totals = OrderedDict()     # (항목 추출 노드, 편지함 이름…) -> 목록 응답이 알려 준 전체 개수와 목록에서 본 항목 수
        self.orders = OrderedDict()     # (요청 노드, 편지함 이름…) -> 목록 순서(최신순/오래된 순)
        self._last_save = None          # (sha256, 키): 다른 키인데 같은 메일이 오는지 보려고
        self._same_run, self._same_keys = 0, []
        self._tvars = {}                # 테스트: 요청 노드마다 첫 항목으로 만든 요청(항목이 달라도 같은 요청인지 보려고)
        self.ncount =OrderedDict((k, {'in': 0, 'out': 0, 'fail': 0}) for k in self.nodes)
        self.samples = OrderedDict()
        self.bodies = {}                # 테스트: 요청 노드 id -> (응답 본문, 파일 이름, 형식) — 화면에서 내려받기
        # 테스트: 항목 추출 노드의 몇 번째 항목(0부터)만 다음 노드로 보낼지 (노드 id, 번호)
        self.pick = (str(pick.get('node') or ''), int(pick.get('index') or 0)) if test and isinstance(pick, dict) else None
        self._pickn = -1
        self.prefix = flow.get('key_prefix') if flow.get('key_prefix') is not None else flow.get('id', '') + '|'
        self.http = OrderedDict(FLOW_HTTP_DEFAULT)
        self.http.update(flow.get('http') or {})
        if test:
            self.http['delay'] = 0
            self.http['retries'] = 0
        self._prep = {}
        self._clients = {}
        self._once = set()
        self._seen = set()
        self._desc = {}
        self._fallback = OrderedDict()   # 테스트: 중복 제거 노드마다 이미 받은 첫 항목
        self._ws_tried = set()          # 세션이 만료돼 웹소켓에서 쿠키를 다시 받아 본 서버(실행마다 한 번)
        self._pagemax = {}              # 요청 노드마다 한 페이지에서 나온 가장 많은 항목 수(편지함을 넘어)
        self._ifref = OrderedDict()     # 조건 분기마다: 판단한 항목 수, 값을 찾은 참조, 못 찾은 참조
        self._seen_sig = {}             # 중복 제거 키 → 처음 본 항목의 (제목, 날짜)
        self._dupdiff = OrderedDict()   # 중복 제거마다: 키가 같은데 제목·날짜가 다른 항목

    # ---- 그래프

    def _check_cycles(self):
        for nid in self.nodes:
            cur, steps = self.parent.get(nid), 0
            while cur:
                if cur == nid or steps > len(self.nodes):
                    raise EVError('연결이 순환합니다(%s). 같은 노드로 되돌아오는 연결을 끊어 주세요.' % node_label(self.nodes[nid]))
                cur = self.parent.get(cur)
                steps += 1

    def _check_refs(self):
        """노드가 가리키는 {{nX:…}}가 지운 노드이거나 앞쪽에 연결되지 않은 노드면 돌리기 전에 멈춘다.
        (그대로 돌리면 항목마다 실패하거나, 조건 분기는 빈 값으로 판단해 조용히 한쪽으로만 보낸다)"""
        bad = []
        for nid, node in self.nodes.items():
            if self.need is not None and nid not in self.need:
                continue
            anc, cur = set(), self.parent.get(nid)
            while cur and cur not in anc:
                anc.add(cur)
                cur = self.parent.get(cur)
            src = node.get('source') if node.get('type') in ('split', 'save') else None
            what = ('대상 응답' if node.get('type') == 'split' else '대상 응답') if src else ''
            unv = node.get('unverified') or []      # 다른 프로젝트에서 붙여 와 이 프로젝트의 같은 번호 노드를 가리키게 된 참조
            for ref in sorted(set(flow_node_refs(node))):
                tail = (' · ' + what) if ref == src else ''
                if ref not in self.nodes:
                    bad.append('%s → %s(지운 노드%s)' % (node_label(node), ref, tail))
                elif ref not in anc:
                    bad.append('%s → %s(이 노드 앞쪽에 연결돼 있지 않음%s)' % (node_label(node), node_label(self.nodes[ref]), tail))
                elif ref in unv:
                    bad.append('%s → %s(다른 프로젝트에서 붙인 참조 — 편집 창에서 맞는지 확인)' % (node_label(node), node_label(self.nodes[ref])))
        if bad:
            raise EVError('연결이 끊긴 참조가 있어 실행하지 않습니다: %s%s. 그 노드 설정의 참조를 고치거나 선을 다시 이어 주세요.'
                          % (', '.join(bad[:4]), (' 외 %d곳' % (len(bad) - 4)) if len(bad) > 4 else ''))

    def _check_off(self):
        """꺼 둔 노드는 항목을 그대로 넘기므로 값을 내지 않는다. 켜진 노드가 그 값을 쓰면 돌리기 전에 멈춘다."""
        off = [nid for nid, n in self.nodes.items() if n.get('off') and (self.need is None or nid in self.need)]
        if not off:
            return
        bad = []
        for nid, node in self.nodes.items():
            if node.get('off') or (self.need is not None and nid not in self.need):
                continue
            for ref in sorted(set(flow_node_refs(node))):
                if ref in off:
                    bad.append('%s → %s' % (node_label(node), node_label(self.nodes[ref])))
            if node.get('type') in ('split', 'save') and not node.get('source'):
                cur = self.parent.get(nid)
                while cur and self.nodes[cur].get('type') != 'request':
                    cur = self.parent.get(cur)
                if cur in off:
                    bad.append('%s → %s(%s 응답)' % (node_label(node), node_label(self.nodes[cur]),
                                                     '나눌' if node.get('type') == 'split' else '저장할'))
        if bad:
            raise EVError('꺼 둔 노드의 값을 쓰는 노드가 있어 실행하지 않습니다: %s%s. 꺼 둔 노드를 켜거나, 그 값을 쓰는 노드도 꺼 주세요.'
                          % (', '.join(bad[:4]), (' 외 %d곳' % (len(bad) - 4)) if len(bad) > 4 else ''))
        self.log('꺼 둔 노드(항목을 그대로 넘김): ' + ', '.join(node_label(self.nodes[n]) for n in off), 'warn')

    def _check_save(self):
        """켜진 저장이 뒤에 없는 중복 제거는 신규 항목을 받지 않고 '수집됨'으로 기록해 버린다(만들다 만 프로젝트,
        저장 노드를 꺼 둔 채 실행, 예약 실행). 기록하는 실행(신규만 수집·전체 확인 후 수집)이면 돌리기 전에 멈춘다."""
        if self.test or self.mode == 'count':
            return
        bad = [nid for nid, n in self.nodes.items()
               if n.get('type') == 'dedupe' and not n.get('off') and not self.has_desc(nid, 'save')]
        if bad:
            raise EVError('%s 뒤에 켜진 저장 노드가 없어 실행하지 않습니다. 이대로 돌리면 받지도 않은 항목이 모두 '
                          '"수집됨"으로 기록되어 다음부터 다시 받지 않습니다. 저장 노드를 잇거나 켜 주세요. '
                          '(받지 않고 수집 이력과 견주기만 하려면 실행 모드 "미수집 대조(다운로드 안 함)")'
                          % ', '.join(node_label(self.nodes[n]) for n in bad))

    def _split_above(self, nid):
        cur = self.parent.get(nid)
        while cur:
            if self.nodes[cur].get('type') == 'split':
                return cur
            cur = self.parent.get(cur)
        return None

    def has_desc(self, nid, typ):
        key = (nid, typ)
        if key not in self._desc:
            found, todo = False, list(self.kids.get(nid, []))
            while todo and not found:
                k = todo.pop()
                found = self.nodes[k].get('type') == typ and not self.nodes[k].get('off')
                todo.extend(self.kids.get(k, []))
            self._desc[key] = found
        return self._desc[key]

    def log(self, msg, level='info'):
        if not self.test:
            self._log(msg, level)

    def _check_stop(self):
        if self.stop is not None and self.stop.is_set():
            raise _Stopped()

    # ---- 돌리기

    def run(self):
        self._check_refs()
        self._check_off()
        self._check_save()
        roots = [n for n in self.nodes if n not in self.parent and (self.need is None or n in self.need)]
        if not roots:
            raise EVError('실행할 노드가 없습니다. "노드 추가"에서 HTTP 요청 노드를 추가해 주세요.')
        try:
            for r in roots:
                self.feed(r, FItem())
            if self.test:
                self._push_previews()
        except FlowStop:
            self.limited = True
            self.log('이번에 받을 최대 개수(%d)에 닿아 멈춥니다.' % self.max_new, 'warn')
        if not self.test:
            self._check_if_refs()
            self._check_dups()
            self._check_totals()
        return self.stats

    def _check_if_refs(self):
        """조건 분기에서 이번 실행 내내 한 번도 값을 찾지 못한 참조: 오타일 수 있고, 거짓 쪽으로 간 항목은 '분기 제외'로
        기록돼 다음 '신규만 수집'이 다시 보지 않으므로 '다 보지 못함'으로 둔다(다음 실행은 전체 확인 후 수집으로 다시 판단)."""
        for nid, st in self._ifref.items():
            never = [r for r in st['miss'] if r not in st['found']]
            if never and st['n']:
                self._warn('[%s] 항목 %d개 모두에서 %s 값을 찾지 못해 빈 값으로 판단했습니다. 참조(필드 이름)가 맞는지 확인하세요. '
                           '항목에 따라 없을 수 있는 값이면 {{%s|default:}}처럼 default 필터를 붙이세요. 이번에 거짓 쪽으로 간 항목은 '
                           '다음 실행(전체 확인 후 수집)에서 다시 판단합니다.' % (node_label(self.nodes[nid]), st['n'],
                                                             ', '.join('{{%s}}' % r for r in never), never[0]), incomplete=True)

    def _check_dups(self):
        """중복 제거에서 키가 같은데 목록의 제목·날짜가 다른 항목: 서로 다른 메일이 한 키를 써서 하나만 받은 것."""
        for nid, d in self._dupdiff.items():
            self._warn('[%s] 키가 같은데 제목·날짜가 다른 항목 %d개는 한 번만 받았습니다(예: 키 %s — "%s" / "%s"). 서로 다른 메일이 같은 '
                       '키를 쓰면 하나만 받습니다. 편지함마다 번호가 따로 매겨지는 웹메일이면 키에 편지함 값을 넣으세요.'
                       % (node_label(self.nodes[nid]), d['n'], d['key'], d['a'][:40], d['b'][:40]))

    def _check_totals(self):
        """목록 응답이 알려 준 전체 개수와 목록에서 실제로 본 항목 수를 견준다(끝까지 본 실행일 때만 경고)."""
        ts = [t for t in self.totals.values() if t['total'] is not None]
        if not ts:
            return
        whole = self.mode in ('full', 'count') and not self.limited and not self.incomplete
        for t in ts:
            lab = (t['label'] + ' ') if t['label'] else ''
            if not whole:
                continue
            if t['seen'] < t['total']:
                self._warn('[%s] %s웹메일 전체 개수는 %d인데 목록에서 %d개만 봤습니다. 목록 요청의 페이지 넘기기(시작값·증가값·최대 페이지 수)을 '
                           '확인하세요.' % (node_label(self.nodes[t['node']]), lab, t['total'], t['seen']))
            elif t['seen'] > t['total'] + max(3, t['total'] // 20):
                self._warn('[%s] %s목록에서 본 항목(%d)이 웹메일 전체 개수(%d)보다 많습니다. "전체 개수"로 고른 값이 그 목록의 전체 메일 수가 맞는지 '
                           '확인하세요.' % (node_label(self.nodes[t['node']]), lab, t['seen'], t['total']))
        self.log('  웹메일 전체 개수: ' + ' · '.join('%s%d(목록에서 %d개 봄)' % ((t['label'] + ' ') if t['label'] else '', t['total'], t['seen'])
                                               for t in ts) + ((' — 합계 %d' % sum(t['total'] for t in ts)) if len(ts) > 1 else ''))

    def feed(self, nid, item):
        node = self.nodes[nid]
        if node.get('off'):
            # 꺼 둔 노드: 하는 일 없이 항목을 그대로 다음 노드로(꺼 둔 조건 분기는 모두 '참' 쪽으로)
            self.ncount[nid]['in'] += 1
            self.ncount[nid]['out'] += 1
            if self.test:
                sm = self._sm(nid)
                sm['in'] += 1
                sm['out'] += 1
                sm['off'] = True
            if nid == self.upto:
                return
            for k in self.kids[nid]:
                if node.get('type') == 'if' and self.port.get((nid, k), 'true') != 'true':
                    continue
                if self.need is None or k in self.need:
                    self.feed(k, item)
            return
        fn = getattr(self, '_n_' + str(node.get('type')), None)
        if fn is None:
            raise EVError('알 수 없는 노드 종류: %s' % node.get('type'))
        self.ncount[nid]['in'] += 1
        sm = self._sm(nid) if self.test else None
        if sm is not None:
            sm['in'] += 1
        try:
            for out in fn(node, item):
                self.ncount[nid]['out'] += 1
                if sm is not None:
                    self._record(sm, out.vals[nid], nid)
                if nid == self.upto:
                    continue
                if self.pick and nid == self.pick[0]:
                    self._pickn += 1
                    if self._pickn != self.pick[1]:
                        continue        # 테스트: 고른 행만 다음 노드로
                for k in self.kids[nid]:
                    if out.port is not None and self.port.get((nid, k), out.port) != out.port:
                        continue
                    if self.need is None or k in self.need:
                        self.feed(k, out)
        except FlowItemError as e:
            self._fail(item, node, str(e), e.transient, e.forbidden)

    def _push_previews(self):
        """테스트에서 중복 제거 노드가 하나도 내보내지 않았으면(다 받은 뒤), 다음 노드를 미리 볼 수 있게
        이미 받은 첫 항목을 흘려 보낸다. 테스트는 저장하지 않으니 수집 이력도 그대로다."""
        done = set()
        while True:
            todo = [nid for nid in self._fallback if nid not in done and self._sm(nid)['out'] == 0]
            if not todo:
                return
            nid = todo[0]
            done.add(nid)
            item, k, rkey = self._fallback[nid]
            sm = self._sm(nid)
            sm['preview'] = k
            out = item.derive(nid, OrderedDict([('key', k)]), key=rkey, tracker={'failed': '', 'saved': False})
            self._record(sm, out.vals[nid])
            if nid == self.upto:
                continue
            for c in self.kids[nid]:
                if self.need is None or c in self.need:
                    self.feed(c, out)

    def _warn(self, msg, incomplete=False):
        msg = msg.strip()
        (self.incomplete if incomplete else self.warnings).append(msg)
        self.log('  ⚠ ' + msg, 'warn')

    def _fail(self, item, node, msg, transient=False, forbidden=False):
        self.stats['failed'] += 1
        self.ncount[node['id']]['fail'] += 1
        for tr in item.track:
            tr['failed'] = tr['failed'] or ('%s: %s' % (node_label(node), msg))
            tr['transient'] = tr.get('transient', True) and transient
            tr['forbidden'] = tr.get('forbidden', True) and forbidden
        if self.test:
            sm = self._sm(node['id'])
            sm['error'] = sm['error'] or msg
        self.log('  ✗ [%s] %s' % (node_label(node), msg), 'warn')

    # ---- 시험 결과(화면에 보여 줄 것)

    def _sm(self, nid):
        sm = self.samples.get(nid)
        if sm is None:
            sm = self.samples[nid] = OrderedDict([('kind', ''), ('in', 0), ('out', 0), ('error', '')])
        return sm

    def _record(self, sm, out, nid=None):
        sm['out'] += 1
        if isinstance(out, FResp):
            if sm['kind'] == 'resp':
                return
            r = out.resp
            bk = body_kind(r)
            fname = resp_file_name(r)
            if nid and len(r.body) <= TEST_BODY_MAX:
                self.bodies[nid] = (r.body, fname, r.ctype or '')
            if bk == 'file':
                text, obj = '', None
            else:
                text = out.text()
                obj = out.json()
            jtext, jkeep = '', 0
            if obj is not None and len(text) > SAMPLE_TEXT:
                jtext, jkeep = prune_json_text(obj, SAMPLE_TEXT)
            sm.update(kind='resp', method=out.method, status=r.status, url=r.url, ctype=r.ctype,
                      size=len(r.body), page=out.page, used=out.used, labels=out.labels, text=text[:SAMPLE_TEXT],
                      cut=len(text) > SAMPLE_TEXT, json=obj is not None, jtext=jtext, jkeep=jkeep,
                      headers=[[k, v] for k, v in r.headers][:60], body=bk, fname=fname,
                      fext=os.path.splitext(fname)[1].lower() or file_ext(r.ctype, r.url, r.body), kept=bool(nid) and len(r.body) <= TEST_BODY_MAX)
            if bk == 'file':
                sm['arrays'], sm['guesses'], sm['totals'] = [], [], []
                return
            try:
                d = describe_list_response(out.exch())
                sm['arrays'] = d['arrays'][:12]
                sm['guesses'] = d['guesses'][:8]
            except Exception:
                sm['arrays'], sm['guesses'] = [], []
            sm['totals'] = total_candidates(obj) if obj is not None else []
            return
        if sm['kind'] != 'items':
            sm.update(kind='items', fields=[], rows=[])
        if len(sm['rows']) < SAMPLE_ROWS:
            row = OrderedDict((k, v) for k, v in out.items())
            sm['rows'].append(row)
            for k in row:
                if k not in sm['fields']:
                    sm['fields'].append(k)

    # ---- 값 풀기

    def render(self, expr, item, strict=True):
        def sub(m):
            v = self._ref(m.group(1), item)
            if v is None:
                if strict:
                    raise FlowItemError('{{%s}}에 넣을 값을 찾지 못했습니다' % m.group(1))
                return ''
            return v
        return _FREF_RE.sub(sub, expr or '')

    def _render_soft(self, expr, item, missing):
        """render(strict=False)와 같되, 항목에 아예 없는 참조를 missing에 모은다(조건 분기가 오타를 알아보게).
        필드는 있는데 값이 null이거나 필터(re 등)가 값을 꺼내지 못한 것은 오타가 아니므로 모으지 않는다."""
        def sub(m):
            v = self._ref(m.group(1), item)
            if v is None:
                if not self._ref_present(m.group(1), item):
                    missing.append(m.group(1).strip())
                return ''
            return v
        return _FREF_RE.sub(sub, expr or '')

    def _ref_present(self, ref, item):
        """참조한 필드가 항목에 있기는 한지(값이 null이어도)."""
        nid, kind, path = parse_ref(split_filters(ref)[0])
        out = item.vals.get(nid) if nid else None
        if out is None or isinstance(out, FResp):
            return False
        if kind in _RESP_WHOLE and not path:
            path = kind
        elif kind and kind != 'field':
            path = kind + ':' + path
        try:
            return path in out
        except TypeError:
            return False

    def _ref(self, ref, item):
        base, flts = split_filters(ref)
        v = self._ref_base(base, item)
        return apply_filters(v, flts) if flts else v

    def _ref_base(self, ref, item):
        dv = date_value(ref)
        if dv is not None:
            return dv
        nid, kind, path = parse_ref(ref)
        if not nid:
            if path == 'flow':
                return self.flow.get('name', '')
            if path == 'now_ms':
                return str(int(time.time() * 1000))
            if path == 'now_s':
                return str(int(time.time()))
            return None
        out = item.vals.get(nid)
        if out is None:
            return None
        if isinstance(out, FResp):
            return out.get(kind or 'json', path)
        if kind in _RESP_WHOLE and not path:      # 항목 필드 이름이 status·url 같은 것
            path = kind
        elif kind and kind != 'field':
            path = kind + ':' + path
        v = out.get(path)
        return None if v is None else str(v)

    def _meta(self, item, node=None):
        """저장할 때 색인에 쓸 값: 이전 노드들이 낸 항목의 필드(끝 이름으로) + 제목·작성자·날짜 짐작."""
        meta = OrderedDict()
        for out in item.vals.values():
            if isinstance(out, dict):
                for p, v in out.items():
                    if not p.startswith('_') and v not in (None, '') and len(meta) < 80:
                        meta[p.split('.')[-1]] = str(v)[:400]
        for role, rx in FIELD_HINTS[:3]:
            if not meta.get(role):
                for name, v in list(meta.items()):
                    if rx.search(name):
                        meta[role] = v
                        break
        for role in ('subject', 'from', 'date'):
            expr = (node or {}).get(role) or ''
            if expr.strip():
                meta[role] = self.render(expr, item, strict=False)
        return meta

    # ---- 요청

    def _prepare(self, node):
        p = self._prep.get(node['id'])
        if p is not None:
            return p
        raw = (node.get('raw') or '').strip()
        if not raw:
            raise EVError('[%s] 요청 원문이 비어 있습니다. Burp에서 요청을 복사해 붙여 넣어 주세요.' % node_label(node))
        raw, refs, url_expr = split_raw_refs(raw)
        try:
            ex = exch_from_text(raw, (node.get('base') or '').strip())
        except EVError as e:
            raise EVError('[%s] %s' % (node_label(node), e))
        slots = req_slots(ex)
        repl, plan = {}, []
        for code, cfg in (node.get('slots') or {}).items():
            cfg = cfg or {}
            src = cfg.get('src') or 'keep'
            if src == 'keep':
                continue
            if src not in SLOT_SRCS:
                raise EVError('[%s] 파라미터 %s의 쓰임 "%s"을(를) 알 수 없습니다.' % (node_label(node), code, src))
            key = slot_from_code(code, slots)
            if key is None:
                continue                # 원문을 바꿔 없어진 파라미터
            if src == 'session':
                if not slot_name(key):
                    raise EVError('[%s] %s은(는) 이름이 없는 파라미터라 "세션에서 가져오기"로 둘 수 없습니다.' % (node_label(node), slot_label(key)))
                repl[key] = [('var', 'session.param.%s' % slot_name(key))]
                continue
            var = 'v%d' % len(plan)
            repl[key] = [('var', var)]
            plan.append({'var': var, 'src': src, 'cfg': cfg, 'code': code, 'orig': slots.get(key)})
        if refs:
            # 원문의 주소·본문 파라미터 값에 직접 적은 {{…}}: 그 자리에 맞게(주소면 URL 인코딩, JSON이면 JSON 글자로) 채운다
            for key, val in slots.items():
                if key in repl or not _RAWTOK_RE.search(val or ''):
                    continue
                var = 'v%d' % len(plan)
                repl[key] = [('var', var)]
                plan.append({'var': var, 'src': 'expr', 'cfg': {'expr': join_raw_refs(val, refs)}, 'code': slot_code(key)})
        tpl = build_template(ex, repl, cookies_of(ex.req_headers))
        tpl['url'] = ex.base + tpl['url']
        if url_expr:
            var = 'v%d' % len(plan)
            plan.append({'var': var, 'src': 'expr', 'cfg': {'expr': url_expr}, 'code': 'url'})
            tpl['url'] = '{{%s}}' % var     # 상대 주소로 풀리면 이 노드의 기본 URL을 붙인다(Client.send)
        for fld in ('url', 'body'):
            if refs and tpl.get(fld) and _RAWTOK_RE.search(tpl[fld]):
                # 파라미터가 아닌 자리(XML·글 본문, 이름 없는 쿼리 등): 값을 그대로 넣는다(필요하면 |xml·|url 필터)
                def put(m, fld=fld):
                    i = int(m.group(1))
                    var = 'v%d' % len(plan)
                    plan.append({'var': var, 'src': 'expr', 'cfg': {'expr': refs[i] if i < len(refs) else ''},
                                 'code': '%s|%d' % (fld, i)})
                    return '{{%s}}' % var
                tpl[fld] = _RAWTOK_RE.sub(put, tpl[fld])
        for hk, hv in list(tpl['headers'].items()):
            if _FREF_RE.search(hv or '') and '{{session.' not in hv:
                # 헤더 줄에 직접 적은 참조(Authorization: Bearer {{n1:json:token}} 등): 항목마다 풀어서 넣는다
                var = 'v%d' % len(plan)
                tpl['headers'][hk] = '{{%s}}' % var
                plan.append({'var': var, 'src': 'expr', 'cfg': {'expr': hv}, 'code': 'header|' + hk})
        p = {'tpl': tpl, 'plan': plan, 'host': ex.host, 'base': ex.base, 'method': ex.method,
             'uses_session': '{{session.' in json.dumps(tpl, ensure_ascii=False), 'page_size': 0}
        for key, val in slots.items():
            # 한 페이지 건수 파라미터(size=20 등): 앞 페이지가 이보다 적게 왔으면 마지막 페이지였던 것
            if _PAGESIZE_RE.match(slot_name(key) or '') and re.match(r'^\d{1,4}$', str(val or '')) and 0 < int(val) <= 1000:
                p['page_size'] = int(val)
                break
        self._prep[node['id']] = p
        return p

    def _client(self, prep):
        c = self._clients.get(prep['host'])
        if c is None:
            s = self.app.flows.session(self.flow.get('id', ''), prep['host'])
            needed = s.is_set() or prep['uses_session']
            prof = {'base_url': prep['base'], 'http': self.http,
                    'session': {'needed': needed,
                                'expired_markers': login_markers_of(self.flow) if needed else []}}
            c = Client(prof, s, log=lambda m: self.log(m, 'warn'))
            c.follow_cross = True       # 파일 서버·CDN으로 넘기면 쿠키 빼고 따라간다(로그인처럼 생긴 주소는 안 따라감)
            self._clients[prep['host']] = c
        return c

    def _pause(self, sec):
        end = time.time() + sec
        while True:
            self._check_stop()
            left = end - time.time()
            if left <= 0:
                return
            time.sleep(min(0.2, left))

    def _send(self, node, prep, vars_):
        nid = node['id']
        w = node_wait(node)
        if w:
            self._pause(w)
        c = self._client(prep)
        try:
            resp = c.send(prep['tpl'], vars_)
        except SessionExpired:
            raise
        except NetError as e:
            self._transient(node, str(e))
        except EVError as e:
            raise FlowItemError(str(e))
        self.stats['requests'] += 1
        self.stats['bytes'] += len(resp.body)
        reason = c.diagnose(resp, strict403=False)
        if reason:
            err = c._refused(reason)
            if isinstance(err, SessionExpired):
                if self._ws_retry(prep['host'], node):
                    return self._send(node, prep, vars_)
                c.s.dead = True
                raise SessionExpired('[%s] %s' % (node_label(node), err))
            if not node.get('accept_errors'):
                raise FlowItemError(str(err))
        if node.get('accept_errors'):
            self._ntrans[nid] = self._n403[nid] = 0
            return resp
        if resp.status == 403:
            # 메일 한 통만 막힌 403(권한·DLP)은 그 항목만 실패. 연달아 나오면, 마지막으로 성공한 목록 요청을
            # 한 번 더 보내 보고 그것도 막히면 세션이 만료된 것으로 본다
            n = self._n403[nid] = self._n403.get(nid, 0) + 1
            if n >= FORBIDDEN_STOP and (c.s.is_set() or prep['uses_session']):
                if self._session_alive():
                    self.log('  [%s] 403이 연달아 %d번 나왔지만 목록 요청은 정상이라 세션은 살아 있다고 봅니다'
                             '(그 항목들만 실패로 남깁니다).' % (node_label(node), n), 'warn')
                    self._n403[nid] = 0
                elif self._ws_retry(prep['host'], node):
                    self._n403[nid] = 0
                    return self._send(node, prep, vars_)
                else:
                    c.s.dead = True
                    raise SessionExpired('[%s] 403(권한 없음)이 연달아 %d번 나왔고 목록 요청도 막혔습니다. '
                                         '로그인 세션이 만료된 것으로 봅니다.' % (node_label(node), n))
            raise FlowItemError('HTTP 403(권한 없음) — %s' % Client._peek(resp, 120), forbidden=True, status=403)
        self._n403[nid] = 0
        if resp.status >= 500 or resp.status == 429:
            self._transient(node, 'HTTP %d — %s' % (resp.status, Client._peek(resp, 120)))
        if resp.status >= 400:
            raise FlowItemError('HTTP %d — %s' % (resp.status, Client._peek(resp, 120)), status=resp.status)
        self._ntrans[nid] = 0
        if self.has_desc(nid, 'split'):
            self._probe = (prep, dict(vars_))
        return resp

    def _ws_retry(self, host, node):
        """세션이 만료됐을 때, 그 서버에 '웹소켓에서 쿠키 받기'가 있으면 새 쿠키를 받아 본다(실행마다 서버당 한 번).
        쿠키가 바뀌었으면 True(같은 요청을 다시 보낸다)."""
        if host in self._ws_tried:
            return False
        self._ws_tried.add(host)
        fb = getattr(self.app, 'flows', None)
        if fb is None or not fb.ws.get(host):
            return False
        try:
            changed = fb.ws_refresh(self.flow.get('id', ''), hosts=[host], log=None if self.test else self._log)
        except Exception:
            return False
        if changed.get(host):
            self.log('  [%s] 로그인 세션이 만료돼 웹소켓에서 새 쿠키를 받아 다시 보냅니다.' % node_label(node), 'warn')
            return True
        return False

    def _session_alive(self):
        """마지막으로 성공한 목록 요청을 다시 보내 세션이 살아 있는지 본다. 볼 수 없으면 False."""
        if self._probe is None or self.test:
            return False
        prep, vars_ = self._probe
        c = self._client(prep)
        try:
            resp = c.send(prep['tpl'], vars_)
        except EVError:
            return False
        self.stats['requests'] += 1
        self.stats['bytes'] += len(resp.body)
        return resp.status < 400 and not c.diagnose(resp)

    def _transient(self, node, msg):
        """연결 끊김·5xx·429: 그 항목은 이번만 실패(횟수에 안 셈). 연달아 나면 서버 장애로 보고 실행을 멈춘다."""
        n = self._ntrans[node['id']] = self._ntrans.get(node['id'], 0) + 1
        if n >= TRANSIENT_STOP and not self.test:
            raise EVError('[%s] 서버 연결·서버 오류가 연달아 %d번 나서 실행을 멈춥니다(마지막: %s). '
                          '서버가 정상으로 돌아온 뒤 다시 실행하면 수집하지 못한 것부터 이어서 받습니다.'
                          % (node_label(node), n, msg))
        raise FlowItemError(msg, transient=True)

    def _n_request(self, node, item):
        nid = node['id']
        if self.test and nid in self._once:
            self._test_same_request(node, item)
            return
        prep = self._prepare(node)
        lists, page = [], None
        for st in prep['plan']:
            if st['src'] == 'list':
                vals = parse_folders(st['cfg'].get('values') or '', '')
                if not vals:
                    raise EVError('[%s] "값마다 반복"에 값을 적어 주세요.' % node_label(node))
                lists.append((st, vals))
            elif st['src'] in PAGE_SRCS and page is None:
                page = st
        combos = [[]]
        for st, vals in lists:
            combos = [c + [(st, v)] for c in combos for v in vals]
        if self.test:
            combos = combos[:1]
        pg = node.get('paging') or {}
        try:
            max_pages = 1 if page is None or self.test else max(1, int(pg.get('max') or 200))
            stop_known = max(1, int(pg.get('known_pages') or 2))
        except (TypeError, ValueError):
            raise EVError('[%s] 페이지 넘기기 설정은 숫자여야 합니다.' % node_label(node))
        # 여러 페이지·여러 값을 도는 목록 요청이면 한 번 실패해도 나머지 페이지·값(편지함)은 계속 본다
        isolate = (len(combos) > 1 or page is not None) and not self.test
        empty_first = 0
        for combo in combos:
            fixed, labels = {}, OrderedDict()
            for st, v in combo:
                fixed[st['var']] = v['value']
                labels[st['code']] = v['name']
            where = ''.join('%s ' % x for x in labels.values())
            prev_sig, prev_isig, known_run, bad_run, ok_pages = None, None, 0, 0, 0
            last_items = None       # 바로 앞 페이지의 항목 수
            order_set = pg.get('order') or 'auto'
            to_end = order_set == 'oldest'      # 오래된 순 목록: 새 메일이 뒤쪽에 있으니 '신규만 수집'도 끝까지 본다
            order_seen = False
            n = 0
            # 커서: 첫 페이지는 정해 둔 값(없으면 원문 값), 다음부터는 앞 페이지 응답에서 꺼낸 값
            cur = None
            if page is not None and page['src'] == 'cursor':
                first = page['cfg'].get('first')
                cur = str(first) if first not in (None, '') else to_scalar_str(page.get('orig') or '')
            while n < max_pages:
                self._check_stop()
                vars_ = dict(fixed)
                used = OrderedDict()
                for st in prep['plan']:
                    s, cfg, var = st['src'], st['cfg'], st['var']
                    if s == 'expr':
                        vars_[var] = self.render(cfg.get('expr') or '', item)
                    elif s in ('page', 'offset'):
                        try:
                            start = int(cfg.get('start', 1 if s == 'page' else 0))
                            step = max(1, int(cfg.get('step', 1)))
                        except (TypeError, ValueError):
                            raise EVError('[%s] 페이지 번호의 시작값·증가값은 숫자여야 합니다.' % node_label(node))
                        vars_[var] = start + n * step
                    elif s == 'cursor':
                        vars_[var] = cur if st is page else to_scalar_str(st.get('orig') or '')
                    elif s == 'now_ms':
                        vars_[var] = int(time.time() * 1000)
                    elif s == 'now_s':
                        vars_[var] = int(time.time())
                    if var in vars_:
                        used[st['code']] = to_scalar_str(vars_[var])
                if self.test and nid not in self._once and self._split_above(nid):
                    self._tvars[nid] = (self._expr_sig(prep, vars_), self._item_sig(nid, item))
                self._once.add(nid)
                pname = ('%d페이지' % (n + 1)) if page is not None else ''
                try:
                    resp = self._send(node, prep, vars_)
                except FlowItemError as e:
                    if not isolate:
                        raise
                    if (page is not None and ok_pages and 400 <= e.status < 500
                            and e.status not in (401, 403, 408, 429)):
                        # 끝 페이지 다음 페이지를 404 등으로 답하는 서버가 있다. 그렇다고 정해 두었거나, 앞 페이지가 덜 차서
                        # 마지막 페이지였던 것이 분명할 때만 목록 끝으로 본다. 앞 페이지가 꽉 찼으면 CSRF·파라미터 오류일 수 있다
                        full = max(self._pagemax.get(nid, 0), prep.get('page_size') or 0)
                        if pg.get('end_4xx') or (last_items is not None and last_items < full):
                            self.log('  [%s] %s%s가 HTTP %d라 목록 끝으로 봅니다.' % (node_label(node), where, pname, e.status))
                            break
                        self._warn('[%s] %s%s가 HTTP %d입니다. 앞 페이지가 꽉 차 있어 목록 끝인지 오류인지 알 수 없으므로 '
                                   '"목록을 다 보지 못함"으로 둡니다(다음 실행은 전체 확인 후 수집). 이 서버가 마지막 페이지 다음을 늘 오류로 답하면 '
                                   'HTTP 요청 노드의 페이지 넘기기에서 "마지막 페이지 다음은 4xx 오류"를 켜세요. 아니면 페이지 번호 설정이나 '
                                   '요청 원문(CSRF 값 등)을 확인하세요.' % (node_label(node), where, pname, e.status), incomplete=True)
                        break
                    self._fail(item, node, '%s%s 요청 실패 — %s' % (where, pname, e), e.transient, e.forbidden)
                    self.incomplete.append('[%s] %s%s 요청이 실패해 그 목록을 다 보지 못했습니다' % (node_label(node), where, pname))
                    n += 1
                    bad_run += 1
                    if page is None or bad_run >= 2 or cur is not None:
                        break           # 이 값(편지함)은 여기까지, 다음 값으로(커서는 다음 값을 모르므로 멈춤)
                    continue            # 다음 페이지는 계속 본다
                bad_run = 0
                ok_pages += 1
                if page is not None:
                    sig = hashlib.sha1(resp.body).hexdigest()
                    if sig == prev_sig:
                        self.log('  [%s] %d페이지가 앞 페이지와 똑같아 여기서 멈춥니다.' % (node_label(node), n + 1))
                        break
                    prev_sig = sig
                    self.log('  [%s] %s%d페이지' % (node_label(node), where, n + 1))
                b_items, b_new, b_known, b_dup = self.cnt['items'], self.cnt['new'], self.cnt['known'], self.cnt['dup']
                fr = FResp(prep['method'], resp, used, labels, n + 1)
                nxt = None
                if cur is not None:
                    nref = (page['cfg'].get('next') or '').strip().strip('{}').strip()
                    if not nref:
                        raise EVError('[%s] 커서 파라미터의 "다음 페이지 값"(응답에서 꺼낼 위치, 예: json:data.next)을 적어 주세요.' % node_label(node))
                    if not re.match(r'^n\d+\s*:', nref):
                        nref = nid + ':' + nref
                    try:
                        nxt = self._ref(nref, item.derive(nid, fr))
                    except FlowItemError:
                        nxt = None
                    if self.test:
                        self._sm(nid)['next_page'] = '' if nxt is None else nxt
                yield item.derive(nid, fr)
                n += 1
                got_items = self.cnt['items'] - b_items
                last_items = got_items
                self._pagemax[nid] = max(self._pagemax.get(nid, 0), got_items)
                if getattr(fr, 'split_failed', False) and not self.test:
                    # 200 응답인데 오류·점검 화면이라 목록으로 나누지 못함. 빈 페이지(목록 끝)로 보면 안 된다
                    self.incomplete.append('[%s] %s%s 응답을 목록으로 나누지 못해 그 목록을 다 보지 못했습니다'
                                           % (node_label(node), where, pname or '응답'))
                    bad_run += 1
                    if page is None or bad_run >= 2:
                        break
                    continue
                if n == 1 and got_items == 0 and self.has_desc(nid, 'split'):
                    empty_first += 1
                if page is None or self.test:
                    break
                got_new, got_known, got_dup = self.cnt['new'] - b_new, self.cnt['known'] - b_known, self.cnt['dup'] - b_dup
                if self.has_desc(nid, 'split'):
                    if got_items == 0:
                        self.log('  [%s] 항목이 없는 페이지이라 여기서 멈춥니다.' % node_label(node))
                        break
                    isig = getattr(fr, 'isig', None)
                    if isig is not None and isig == prev_isig:
                        # 끝 페이지를 넘기면 마지막 페이지를 (시각 등만 바꿔) 되풀이해 주는 서버
                        self.log('  [%s] %d페이지의 항목이 앞 페이지와 똑같아 여기서 멈춥니다.' % (node_label(node), n))
                        break
                    prev_isig = isig
                elif not resp.body.strip():
                    break
                if not order_seen and got_items:
                    order_seen = True
                    o = getattr(fr, 'order', None)
                    if o:
                        self.orders[(nid,) + tuple(labels.values())] = o
                    if order_set == 'auto' and self.mode == 'quick' and self.has_desc(nid, 'dedupe'):
                        if o and o.get('order') in ('oldest', 'mixed'):
                            to_end = True
                            self.log('  [%s] %s목록이 %s이라, "신규만 수집"이어도 이 목록은 끝까지 봅니다(새 메일이 앞쪽에 모여 있지 않음).'
                                     % (node_label(node), where, order_text(o)))
                        elif not (o and o.get('order') == 'newest'):
                            # 날짜·번호 필드가 없거나 항목이 너무 적어 순서를 모름: 최신순으로 짐작해 앞에서 멈추면 뒤쪽 새 메일을 놓친다
                            to_end = True
                            self.log('  [%s] %s목록 순서를 알아보지 못해(날짜·번호 필드 없음) "신규만 수집"이어도 이 목록은 끝까지 봅니다. '
                                     '최신 메일부터 나오는 목록이면 HTTP 요청 노드의 "목록 순서"를 "최신 메일부터"로 정하면 앞쪽에서 멈춥니다.'
                                     % (node_label(node), where))
                if self.mode == 'quick' and not to_end and self.has_desc(nid, 'dedupe'):
                    known_run = known_run + 1 if (got_new == 0 and got_known + got_dup > 0) else 0
                    if known_run >= stop_known:
                        self.log('  [%s] 수집된 항목만 %d페이지 연달아 나와 여기서 멈춥니다.' % (node_label(node), known_run))
                        break
                if cur is not None:
                    if nxt in (None, ''):
                        self.log('  [%s] %s다음 페이지 값이 없어 목록 끝으로 봅니다.' % (node_label(node), where))
                        break
                    if nxt == cur:
                        self.log('  [%s] %s다음 페이지 값이 이번과 같아 여기서 멈춥니다.' % (node_label(node), where))
                        break
                    cur = nxt
            else:
                full = max(self._pagemax.get(nid, 0), prep.get('page_size') or 0)
                if page is not None and not self.test and not (last_items is not None and last_items < full):
                    # 마지막으로 본 페이지가 꽉 차 있었으면 그 뒤에 메일이 더 있을 수 있으니 '다 봤음'으로 두지 않는다
                    # (다음 실행도 전체 확인 후 수집·확인 필요로 남아 늘리라고 알림). 덜 찬 페이지였으면 거기가 목록 끝이다
                    self._warn('[%s] %s최대 페이지 수(%d)에 닿아 그 뒤는 보지 못했습니다. 목록이 더 길면 HTTP 요청 노드의 페이지 넘기기 "최대"를 '
                               '늘리세요(늘리기 전까지는 실행마다 "확인 필요"로 남습니다).' % (node_label(node), where, max_pages),
                               incomplete=True)
        if combos and empty_first == len(combos) and not self.test:
            self._warn('[%s] 목록이 비어 있습니다. 정말 비었을 수도 있지만, 세션이 만료됐는데 서버가 로그인 화면 대신 '
                       '빈 목록으로 답한 것일 수도 있습니다. 웹메일에서 목록이 보이는지 확인하세요.' % node_label(node))

    @staticmethod
    def _expr_sig(prep, vars_):
        return tuple(to_scalar_str(vars_.get(st['var'])) for st in prep['plan'] if st['src'] == 'expr')

    def _item_sig(self, nid, item):
        sid = self._split_above(nid)
        v = item.vals.get(sid) if sid else None
        return json.dumps([[k, x] for k, x in (v or {}).items() if k != '_index'], ensure_ascii=False, default=str)

    def _test_same_request(self, node, item):
        """테스트: 항목 추출 뒤의 요청 노드에 두 번째 항목이 오면, 첫 항목과 똑같은 요청이 되는지 본다(보내지는 않음).
        같으면 메일 번호 등이 항목 값에 연결되지 않은 것 — 실행하면 모든 항목이 같은 것을 받고 '수집됨'으로 기록된다."""
        nid = node['id']
        first = self._tvars.pop(nid, None)      # 한 번만 본다
        if not first or self._item_sig(nid, item) == first[1]:
            return
        prep = self._prepare(node)
        vars_ = {}
        for st in prep['plan']:
            if st['src'] == 'expr':
                try:
                    vars_[st['var']] = self.render(st['cfg'].get('expr') or '', item)
                except FlowItemError:
                    return
        if self._expr_sig(prep, vars_) == first[0]:
            sid = self._split_above(nid)
            self._warn('[%s] 항목이 달라도 똑같은 요청을 보냅니다 — 메일 번호 같은 파라미터가 %s의 항목 값({{%s:필드}})에 '
                       '연결되지 않았습니다. 이대로 실행하면 모든 항목이 같은 것을 받습니다. 파라미터 표의 "항목 값"에서 고르세요.'
                       % (node_label(node), sid, sid))

    # ---- 항목 추출

    def _source(self, node, item):
        nid = node.get('source') or ''     # 비우면 가장 가까운 이전 요청 노드
        if not nid:
            cur = self.parent.get(node['id'])
            while cur and self.nodes[cur].get('type') != 'request':
                cur = self.parent.get(cur)
            nid = cur or ''
        out = item.vals.get(nid) if nid else None
        if not isinstance(out, FResp):
            raise FlowItemError('앞쪽에 연결된 HTTP 요청 노드가 없습니다')
        return out

    def _n_split(self, node, item):
        """항목을 나눠 내보내고, 이 응답이 낸 항목들의 지문을 응답에 붙여 둔다(요청 노드가 반복 페이지를 알아보게)."""
        src = self._source(node, item)
        h, n, rows = hashlib.sha1(), 0, []
        tkey = self._total_of(node, item, src)
        try:
            for out in self._split_items(node, item):
                vals = out.vals.get(node['id']) or {}
                h.update(json.dumps([[k, v] for k, v in vals.items() if k != '_index'], ensure_ascii=False).encode('utf-8'))
                n += 1
                if len(rows) < 200:
                    rows.append(vals)
                yield out
        except FlowItemError:
            src.split_failed = True
            raise
        src.isig = (n, h.hexdigest())
        src.order = list_order(rows)
        if tkey is not None:
            self.totals[tkey]['seen'] += n
        if self.test:
            self._sm(node['id'])['order'] = src.order
            self._sm(node['id'])['picked'] = self.pick[1] if self.pick and self.pick[0] == node['id'] else 0
        if n >= SPLIT_MAX and not self.test:
            self._warn('[%s] 한 응답의 항목이 %d개를 넘어 앞의 %d개만 처리했습니다. 한 페이지에 받는 건수를 줄여 주세요.'
                       % (node_label(node), SPLIT_MAX, SPLIT_MAX))

    def _total_of(self, node, item, src):
        """항목 추출 노드의 '전체 개수'(예: {{n1:json:totalCount}})를 편지함마다 첫 페이지에서 한 번 읽어 둔다."""
        expr = (node.get('total') or '').strip()
        if not expr:
            return None
        labels = getattr(src, 'labels', None) or {}
        key = (node['id'],) + tuple(labels.values())
        if key not in self.totals:
            v = self.render(expr, item, strict=False)
            t = int_of_total(v)
            self.totals[key] = OrderedDict([('node', node['id']), ('label', ' '.join(labels.values())), ('total', t), ('seen', 0)])
            if self.test:
                self._sm(node['id'])['total'] = t if t is not None else ''
            if t is None:
                self._warn('[%s] 전체 개수 %s을(를) 숫자로 읽지 못했습니다(값: "%s"). 목록 응답의 전체 메일 수 값을 골라 주세요.'
                           % (node_label(node), expr, to_scalar_str(v)[:40]))
        return key

    def _split_items(self, node, item):
        src = self._source(node, item)
        mode = node.get('mode') or 'json'
        if mode == 'json':
            obj = src.json()
            if obj is None:
                raise FlowItemError('응답이 JSON이 아닙니다(HTTP %d). 방식을 "정규식"으로 바꾸거나 이전 요청을 확인하세요'
                                    % src.resp.status)
            path = node.get('path') or ''
            arr = jget(obj, path)
            if arr is None:
                raise FlowItemError('응답에 "%s" 배열이 없습니다' % (path or '(맨 바깥)'))
            if isinstance(arr, dict) and not path:
                # 배열을 고르지 않아 응답 전체({…})를 나누려 함 — 값들을 뭉쳐 이상한 항목 하나가 되지 않게 알린다
                cands = sorted(((p, len(a)) for p, a in json_arrays(obj) if '.' not in p or not re.search(r'\.\d+(\.|$)', p)),
                               key=lambda x: -x[1])[:3]
                raise FlowItemError('나눌 배열을 고르지 않았습니다. 항목 추출 노드에서 메일 목록 배열의 "항목마다"를 누르세요%s'
                                    % ((' (후보: %s)' % ', '.join('%s %d개' % (p or '(맨 바깥)', c) for p, c in cands)) if cands else ''))
            if isinstance(arr, dict):
                arr = list(arr.values())
            if not isinstance(arr, list):
                raise FlowItemError('"%s"이(가) 배열이 아닙니다' % path)
            for i, el in enumerate(arr[:SPLIT_MAX]):
                out = OrderedDict()
                if isinstance(el, (dict, list)):
                    for p, v in json_leaves(el):
                        if len(out) >= 300:
                            break
                        out[p] = to_scalar_str(v)
                else:
                    out['value'] = to_scalar_str(el)
                out['_index'] = str(i)
                self.cnt['items'] += 1
                self.stats['items'] += 1
                yield item.derive(node['id'], out)
            return
        pat = node.get('pattern') or ''
        if not pat.strip():
            raise EVError('[%s] 정규식을 적어 주세요.' % node_label(node))
        try:
            rx = re.compile(pat, re.S)
        except re.error as e:
            raise EVError('[%s] 정규식 오류: %s' % (node_label(node), e))
        name = (node.get('name_field') or 'value').strip() or 'value'
        seen = set()
        n = 0
        for m in rx.finditer(src.text()):
            if m.groupdict():
                out = OrderedDict((k, v or '') for k, v in m.groupdict().items())
            elif m.groups():
                out = OrderedDict([(name, m.group(1) or '')])
                for gi in range(2, len(m.groups()) + 1):
                    out['%s%d' % (name, gi)] = m.group(gi) or ''
            else:
                out = OrderedDict([(name, m.group(0))])
            if node.get('unescape', True):
                out = OrderedDict((k, html.unescape(v)) for k, v in out.items())
            sig = tuple(out.values())
            if sig in seen:
                continue
            seen.add(sig)
            out['_index'] = str(n)
            n += 1
            self.cnt['items'] += 1
            self.stats['items'] += 1
            yield item.derive(node['id'], out)
            if n >= SPLIT_MAX:
                break

    # ---- 중복 제거

    def _n_dedupe(self, node, item):
        expr = node.get('key') or ''
        if not expr.strip():
            raise EVError('[%s] 무엇으로 같은 것을 가릴지(키)를 정해 주세요.' % node_label(node))
        k = self.render(expr, item)
        if k == '':
            raise FlowItemError('키 값이 비어 있습니다')
        rkey = self.prefix + k
        sm = self._sm(node['id']) if self.test else None
        state = ''
        if rkey in self._seen:
            self.stats['dup'] += 1
            self.cnt['dup'] += 1
            state = 'dup'
            if not self.test:
                a, m = self._seen_sig.get(rkey), self._meta(item)
                b = (m.get('subject') or '', m.get('date') or '')
                if a and a[0] and b[0] and a != b:
                    d = self._dupdiff.setdefault(node['id'], {'n': 0, 'key': k, 'a': a[0], 'b': b[0]})
                    d['n'] += 1
        elif self.store.known([rkey]) or (self.mode != 'full' and self.store.filtered([rkey])):
            # 조건 분기로 빠졌던 항목은 '신규만 수집'에서는 이미 본 것으로 치고, '전체 확인 후 수집'에서는 다시 판단한다
            self.stats['known'] += 1
            self.cnt['known'] += 1
            state = 'known'
        elif self.store.given_up([rkey]):
            self.stats['skipped'] += 1
            state = 'given_up'
        if rkey not in self._seen and not self.test:
            m = self._meta(item)
            self._seen_sig[rkey] = (m.get('subject') or '', m.get('date') or '')
        self._seen.add(rkey)
        row = self._cmp_add(node, item, k, state or 'new')
        if sm is not None:
            c = sm.setdefault('counts', OrderedDict([('new', 0), ('known', 0), ('dup', 0), ('given_up', 0)]))
            c[state or 'new'] += 1
            if state and len(sm.setdefault('passed_over', [])) < 20:
                sm['passed_over'].append([k, state])
            sm['compare'] = self.compare.get(node['id'], [])[:500]
            if state == 'dup' and not sm.get('dupwarn'):
                sm['dupwarn'] = 1
                self._warn('[%s] 서로 다른 항목인데 키가 같습니다(%s) — 키가 항목마다 다른 값(메일 번호 등)인지 확인하세요. '
                           '같은 키는 한 번만 받습니다.' % (node_label(node), k))
        if state:
            if self.test and state != 'dup' and node['id'] not in self._fallback:
                self._fallback[node['id']] = (item, k, rkey)
            return
        self.stats['new'] += 1
        self.cnt['new'] += 1
        if self.mode == 'count':
            return
        tr = {'failed': '', 'saved': False}
        yield item.derive(node['id'], OrderedDict([('key', k)]), key=rkey, tracker=tr)
        if self.test:
            return
        meta = self._meta(item)
        if tr['failed']:
            transient, forbidden = bool(tr.get('transient')), bool(tr.get('forbidden'))
            self.store.mark_error(rkey, self.flow.get('name', ''), k, meta, tr['failed'],
                                  count=not (transient or forbidden), soft=transient)
            if forbidden:
                self.forbidden_keys.append(rkey)
            self.item_failed += 1
            if row:
                row[1] = 'failed'
        elif not tr['saved']:
            if self.has_desc(node['id'], 'save'):
                # 뒤에 저장이 있는데 저장되지 않았다 = 조건 분기 등으로 빠졌다. '수집됨'과 따로 적어 둔다
                self.store.mark_filtered(rkey, self.flow.get('name', ''), k, meta)
                self.stats['filtered'] += 1
                if row:
                    row[1] = 'filtered'
            else:
                self.store.mark_done(rkey, self.flow.get('name', ''), k, meta)
                if row:
                    row[1] = 'saved'
        elif row:
            row[1] = 'saved'
        if self.max_new and self.stats['new'] >= self.max_new:
            raise FlowStop()

    def _guard_same_content(self, data, rkey, meta, is_eml):
        """다른 키인데 바로 앞 항목과 똑같은 내용이 오면, 다운로드 요청에 키가 연결되지 않은 것으로 본다.
        그대로 두면 받지도 않은 메일이 모두 '수집됨'으로 기록된다. 같은 메일이 두 편지함에 있는 경우처럼
        목록의 제목과 받은 메일의 제목이 같으면 정상으로 친다."""
        sha = hashlib.sha256(data).hexdigest()
        last = self._last_save
        if not (last and last[0] == sha and last[1] != rkey):
            self._same_run = 0
            self._last_save = (sha, rkey)
            return
        if is_eml and (meta.get('subject') or '').strip():
            try:
                got = (parse_eml(data).get('subject') or '').strip()
            except Exception:
                got = ''
            if got and ' '.join(got.split()) == ' '.join(meta['subject'].split()):
                self._last_save = (sha, rkey)
                return
        self._same_run += 1
        prev = last[1]
        if self._same_run == 1:
            self._same_keys = [prev]
        self._same_keys.append(rkey)
        if self._same_run == 1:
            # 바로 앞 항목도 사실 이 내용으로 잘못 기록됐을 수 있다 → 다음 실행에서 다시 받게
            self.store.mark_error(prev, self.flow.get('name', ''), prev[len(self.prefix):], {},
                                  '다음 항목과 똑같은 내용이 와서 다시 받습니다(키 연결 확인)', count=True)
            self.item_failed += 1
            pk = prev[len(self.prefix):]
            for rows in self.compare.values():
                hit = next((r for r in reversed(rows[-50:]) if r[0] == pk), None)
                if hit:
                    hit[1] = 'failed'
        if self._same_run >= 2:
            raise EVError('서로 다른 항목 세 개가 연달아 똑같은 내용을 받아 실행을 멈춥니다(%s). 다운로드 요청의 '
                          '메일 번호 같은 파라미터가 항목 추출의 항목 값({{n…:필드}})에 연결됐는지 확인하세요. '
                          '이 항목들은 "수집됨"으로 기록하지 않았습니다.' % ', '.join(k[len(self.prefix):] for k in self._same_keys))
        raise FlowItemError('바로 앞 항목(%s)과 똑같은 내용이 왔습니다 — 다운로드 요청에 이 항목의 키가 들어가는지 확인하세요'
                            % prev[len(self.prefix):])

    def _cmp_add(self, node, item, k, state):
        """대조표 한 줄: [키, 상태, 제목, 보낸사람, 날짜]. 상태는 처리 뒤 saved/failed/filtered로 바뀐다."""
        rows = self.compare.setdefault(node['id'], [])
        if len(rows) >= COMPARE_MAX:
            return None
        m = self._meta(item)
        row = [k, state, (m.get('subject') or '')[:200], (m.get('from') or '')[:120], (m.get('date') or '')[:40]]
        rows.append(row)
        return row

    # ---- 조건 분기

    def _n_if(self, node, item):
        op = node.get('op') or 'eq'
        if op not in IF_OPS:
            raise EVError('[%s] 알 수 없는 조건입니다: %s' % (node_label(node), op))
        miss = []
        left = self._render_soft(node.get('left') or '', item, miss)
        right = self._render_soft(node.get('right') or '', item, miss)
        st = self._ifref.setdefault(node['id'], {'n': 0, 'found': set(), 'miss': OrderedDict()})
        st['n'] += 1
        refs = set(m.group(1).strip() for m in _FREF_RE.finditer((node.get('left') or '') + '\n' + (node.get('right') or '')))
        st['found'].update(refs - set(miss))
        for r in miss:
            st['miss'][r] = st['miss'].get(r, 0) + 1
        never = [r for r in st['miss'] if r not in st['found']]
        if never and self.test and not st.get('warned'):
            st['warned'] = True
            self._warn('[%s] %s 값을 찾지 못해 빈 값으로 판단했습니다. 참조(필드 이름)가 맞는지 확인하세요. 항목에 따라 없을 수 있는 '
                       '값이면 {{%s|default:}}처럼 default 필터를 붙이세요.' % (node_label(node), ', '.join('{{%s}}' % r for r in never), never[0]))
        elif never and not self.test and st['n'] >= IF_MISS_STOP:
            # 오타 하나로 모든 항목이 거짓 쪽 → '분기 제외'로 기록되어 다음부터 안 보게 되기 전에 멈춘다
            raise EVError('[%s] 처음 %d개 항목 모두에서 %s 값을 찾지 못해 실행을 멈춥니다. 참조(필드 이름)가 틀렸으면 이대로는 모든 항목이 '
                          '거짓 쪽으로 가 "분기 제외"로 기록됩니다. 항목에 따라 없을 수 있는 값이면 {{%s|default:}}처럼 default 필터를 '
                          '붙이세요.' % (node_label(node), st['n'], ', '.join('{{%s}}' % r for r in never), never[0]))
        ok = if_test(op, left, right)
        if ok is None:
            raise FlowItemError('조건을 판단하지 못했습니다(%s %s %s)' % (left[:40], IF_OPS[op], right[:40]))
        port = 'true' if ok else 'false'
        if self.test:
            c = self._sm(node['id']).setdefault('branch', OrderedDict([('true', 0), ('false', 0)]))
            c[port] += 1
        out = item.derive(node['id'], OrderedDict([('result', port), ('left', left), ('right', right)]))
        out.port = port
        yield out

    # ---- 저장

    def _out_path(self, node, item, resp, data, is_eml, rid):
        """저장 노드의 '내보낼 폴더'에 쓸 전체 경로. 폴더를 비우면 ''(보관함에만 저장)."""
        d = self.render(node.get('out_dir') or '', item, strict=False).strip().strip('"')
        if not d:
            return ''
        d = os.path.expandvars(os.path.expanduser(d))
        if not os.path.isabs(d):
            d = os.path.join(self.app.data_dir, d)
        ext = '.eml' if is_eml else file_ext(resp.ctype, resp.url, data)
        name = self.render(node.get('out_name') or '', item, strict=False).strip()
        if not name:
            name = resp_file_name(resp) if not is_eml else ''
        if not name:
            name = rid or ('response_' + hashlib.sha1(data).hexdigest()[:10])
        name = safe_name(name, 150, 'response')
        if not os.path.splitext(name)[1]:
            name += ext
        return os.path.normpath(os.path.join(d, name))

    def _n_save(self, node, item):
        if self.test and node['id'] in self._once:
            return
        src = self._source(node, item)
        data = src.resp.body
        if not data:
            raise FlowItemError('응답이 비어 있어 저장할 것이 없습니다')
        if data[:4] == b'PK\x03\x04':
            u = unwrap_eml(data)
            if u and looks_like_eml(u):
                data = u
        as_ = node.get('as') or 'auto'
        inner = (node.get('inner') or '').strip()
        found = None
        if inner or (as_ != 'file' and not looks_like_eml(data)):
            # 메일 원문을 JSON 안에 담아 주는 웹메일({"data": {"content": "<base64>"}} 등)
            found = eml_in_json(data, inner)
            if found:
                data = found[0]
            elif inner:
                raise FlowItemError('응답 JSON의 "%s"에서 메일 원문을 꺼내지 못했습니다 — 응답 앞부분: %s'
                                    % (inner, Client._peek(src.resp, 120)))
        is_eml = looks_like_eml(data)
        if as_ == 'eml' and not is_eml:
            raise FlowItemError('받은 것이 메일 원문(eml)이 아닙니다 — 웹메일이 오류·로그인 화면을 준 것일 수 있습니다. '
                                '응답 앞부분: %s' % Client._peek(src.resp, 120))
        meta = self._meta(item, node)
        folder = self.render(node.get('folder') or '{{flow}}', item, strict=False).strip() or self.flow.get('name', '')
        rkey = item.key
        rid = rkey[len(self.prefix):] if rkey else None
        if rkey and not self.test:
            self._guard_same_content(data, rkey, meta, is_eml)
        ctype, url = src.resp.ctype, src.resp.url
        self._once.add(node['id'])
        out_path = self._out_path(node, item, src.resp, data, is_eml, rid)
        if self.test:
            info = parse_eml(data) if is_eml else file_info(data, ctype, url, meta)
            out = OrderedDict([('저장 형식', '메일(eml)' if is_eml else '파일'),
                               ('확장자', '.eml' if is_eml else file_ext(ctype, url, data)),
                               ('제목', info['subject']), ('보낸사람', info['sender'] or info['from_name']),
                               ('날짜', info['date_local'] or '(받은 시각)'), ('폴더', folder),
                               ('크기', human_size(len(data))), ('키', rid or '(없음 — 중복 제거 노드가 없음)')])
            if out_path:
                out['내보낼 파일'] = out_path + ('  (같은 이름이 있으면 뒤에 (2) 등을 붙임)' if os.path.exists(out_path) else '')
            if found:
                out['꺼낸 곳'] = 'JSON %s (%s)' % (found[1], found[2])
                self._sm(node['id'])['inner'] = found[1]
            yield item.derive(node['id'], out)
            return
        try:
            if is_eml:
                mid, is_new, info = self.store.add_eml(data, folder, rkey, rid, meta)
            else:
                mid, is_new, info = self.store.add_file(data, folder, rkey, rid, meta, ctype, url)
        except EVError:
            raise
        except Exception as e:      # 디스크·백신 잠금·경로 길이·깨진 메일 등: 이 항목만 실패로 남기고 계속
            raise FlowItemError('보관함에 저장하지 못했습니다: %s' % e)
        if out_path:
            try:
                written = write_unique(out_path, data)
            except (IOError, OSError) as e:
                raise FlowItemError('내보낼 폴더에 쓰지 못했습니다(%s): %s' % (out_path, e))
            if written:
                self.log('  → 파일: %s' % written)
        for tr in item.track:
            tr['saved'] = True
        if is_new:
            self.stats['saved'] += 1
            subj = (info or {}).get('subject') or ''
            self.log('  ✓ 저장: %s' % (subj[:80] or rid or url))
        else:
            self.stats['dup'] += 1
            self.log('  · 이미 보관함에 있는 내용입니다(같은 파일): %s' % (rid or url))
        yield item.derive(node['id'], OrderedDict([('mail_id', str(mid)), ('new', '1' if is_new else '0')]))


# ---------------------------------------------------------------- 요청 붙여 넣기 → 파라미터와 넣을 값 어림잡기

def _ancestors(flow, nid):
    parent = {}
    for e in flow.get('edges') or []:      # [앞, 뒤] 또는 조건 분기면 [앞, 뒤, 'true'|'false']
        parent.setdefault(e[1], e[0])
    out, cur, guard = [], parent.get(nid), 0
    while cur and guard < 200:
        out.append(cur)
        cur = parent.get(cur)
        guard += 1
    return out


def _item_ref_for_path(p, nid, splits):
    """목록 응답의 JSON 경로(data.list.3.mailId)를 그 배열을 나누는 항목 추출 노드의 항목 값({{n2:mailId}})으로.
    splits: [(분할 노드 id, 나누는 요청 노드 id, 배열 경로)]"""
    segs = p.split('.')
    for i, s in enumerate(segs):
        if s.isdigit():
            arr, field = '.'.join(segs[:i]), '.'.join(segs[i + 1:])
            for sid, req, path in splits or []:
                if req == nid and (path or '') == arr and field:
                    return sid, field
            return None
    return None


def _bind_from_samples(key, v, ups, splits=None):
    """파라미터 값 v가 이전 노드들의 시험 결과 어디에서 왔는지 찾아 넣을 값({{...}})을 어림잡는다."""
    if v in ('', None):
        return None
    # 이전 요청에 넣은 값과 같으면 그 파라미터를 따라가게(목록을 받은 편지함으로 내려받기 등).
    # 짧은 숫자(boxId=1)는 우연히 같을 수 있어 파라미터 이름까지 같을 때만
    name = slot_name(key) or ''
    for nid, sm in ups:
        if sm.get('kind') == 'resp':
            for code, uv in (sm.get('used') or {}).items():
                cp = code.split('|')
                same_name = bool(name) and len(cp) > 1 and cp[1].split('.')[-1] == name
                if uv == v and (len(v) >= 3 or not v.isdigit() or same_name):
                    return {'expr': '{{%s:slot:%s}}' % (nid, code),
                            'why': '%s 요청의 %s에 넣은 값과 같음(그 값을 따라감)' % (nid, code)}
    for nid, sm in ups:
        if sm.get('kind') == 'items' and sm.get('rows'):
            cols = [(f, [r.get(f, '') for r in sm['rows']]) for f in sm.get('fields') or [] if not f.startswith('_')]
            r = suggest_download_role(key, v, cols, {'type': 'json'}, '')
            if r.get('role') == 'item':
                return {'expr': (r.get('pre') or '') + '{{%s:%s}}' % (nid, r['field']) + (r.get('post') or ''),
                        'why': '%s의 "%s" 값과 같음' % (nid, r['field'])}
        elif sm.get('kind') == 'resp' and len(v) >= 6:
            if sm.get('json'):
                try:
                    obj = json.loads(sm.get('jtext') or sm.get('text') or '')
                except Exception:
                    obj = None
                for p, x in json_leaves(obj) if obj is not None else []:
                    if to_scalar_str(x) == v:
                        it = _item_ref_for_path(p, nid, splits)
                        if it:
                            # 목록의 한 자리(list.3.mailId)에 묶으면 모든 항목이 같은 메일을 받는다 → 분할 노드의 항목 값으로
                            return {'expr': '{{%s:%s}}' % it, 'why': '%s 목록의 "%s" 값과 같음(항목마다 바뀜)' % it}
                        return {'expr': '{{%s:json:%s}}' % (nid, p), 'why': '%s 응답의 %s 값과 같음' % (nid, p)
                                + (' — 목록의 한 항목에 고정됩니다. 항목마다 바꾸려면 사이에 항목 추출을 두세요'
                                   if re.search(r'(^|\.)\d+(\.|$)', p) else '')}
            for hk, hv in sm.get('headers') or []:
                if hk.lower() == 'set-cookie':
                    n, sep, val = hv.split(';', 1)[0].partition('=')
                    if sep and val.strip() == v:
                        return {'expr': '{{%s:cookie:%s}}' % (nid, n.strip()), 'why': '%s 응답이 심은 쿠키 %s' % (nid, n.strip())}
                elif hv == v:
                    return {'expr': '{{%s:header:%s}}' % (nid, hk), 'why': '%s 응답 헤더 %s' % (nid, hk)}
            text = sm.get('text') or ''
            if v in text and not sm.get('json'):
                got = derive_regex([(text, v)])
                if got:
                    return {'expr': '', 'why': '%s 응답 글 안에 있는 값입니다. 그 사이에 "항목 추출"(정규식)을 두고 이으세요' % nid}
    return None


def flow_read_request(app, flow, nid, raw, base=''):
    """요청 노드에 붙여 넣은 원문을 읽어 파라미터와 넣을 값을 어림잡는다. 로그인 쿠키는 이 프로젝트의 세션으로."""
    if not (base or '').strip():
        # Burp 원문에는 http/https가 없다. 같은 서버를 http로 적어 둔 다른 노드가 있으면 그것을 따른다
        mh = re.search(r'(?im)^host:\s*(\S+)', raw or '')
        for o in ((flow.get('nodes') or []) if mh else []):
            b = (o.get('base') or '').strip()
            if (o.get('id') != nid and o.get('type') == 'request' and b.lower().startswith('http://')
                    and urllib.parse.urlsplit(b).netloc.lower() == mh.group(1).lower()):
                base = b
                break
    raw2, refs, url_expr = split_raw_refs(raw)
    ex = exch_from_text(raw2, (base or '').strip())
    login = has_login(ex)
    fid = flow.get('id', '')
    if login:
        app.flows.session(fid, ex.host).load_exchange(ex)
    samples = app.flows.samples.get(fid) or {}
    anc = _ancestors(flow, nid)
    ups = [(a, samples[a]) for a in anc if a in samples]
    byid = dict((str(n.get('id')), n) for n in flow.get('nodes') or [])
    splits = []
    for a in anc:
        sn = byid.get(a) or {}
        if sn.get('type') == 'split' and (sn.get('mode') or 'json') == 'json':
            src = sn.get('source') or next((b for b in _ancestors(flow, a) if (byid.get(b) or {}).get('type') == 'request'), '')
            splits.append((a, src, sn.get('path') or ''))
    under_split = any((byid.get(a) or {}).get('type') == 'split' for a in anc)
    slots = req_slots(ex)
    rows, taken_page = [], False
    for key, v in slots.items():
        if key[0] == 'path' and v == '':
            continue
        if refs and _RAWTOK_RE.search(v or ''):
            vv = join_raw_refs(v, refs)
            rows.append(OrderedDict([('code', slot_code(key)), ('label', slot_label(key)), ('name', slot_name(key)),
                                     ('value', vv), ('cfg', OrderedDict([('src', 'expr'), ('expr', vv)])),
                                     ('why', '원문에 직접 적은 참조 — 보낼 때마다 채웁니다')]))
            continue
        sug = suggest_list_role(key, v, slots)
        role = sug['role']
        bind = _bind_from_samples(key, v, ups, splits) if role not in ('page', 'offset') else None
        cfg, why = OrderedDict([('src', 'keep')]), ''
        if bind and bind['expr']:
            cfg, why = OrderedDict([('src', 'expr'), ('expr', bind['expr'])]), bind['why']
        elif role in ('page', 'offset') and not taken_page:
            cfg = OrderedDict([('src', role), ('start', sug.get('start', 1)), ('step', sug.get('step', 1))])
            why, taken_page = '이름이 페이지 번호처럼 생김', True
        elif role == 'folder' and under_split:
            # 항목 추출 뒤(메일 다운로드 등)의 편지함 값은 목록을 받은 편지함을 따라가야 한다. 여기서 따로 돌리면 안 됨
            why = ('편지함 값처럼 생겼습니다. 항목 추출 뒤라 따로 돌리지 않고 그대로 둡니다 — 목록 요청의 편지함을 따라가게 하려면 '
                   '"항목 값"에서 목록 요청의 편지함 값을 고르세요')
        elif role == 'folder':
            cfg, why = OrderedDict([('src', 'list'), ('values', v)]), '이름이 편지함·폴더처럼 생김. 여러 값을 쉼표로 적으면 차례로 보냅니다'
        elif role in ('now_ms', 'now_s', 'session'):
            cfg = OrderedDict([('src', role)])
            why = '요청 시각처럼 생김' if role != 'session' else '로그인마다 바뀌는 토큰처럼 생김'
        elif bind:
            why = bind['why']
        rows.append(OrderedDict([('code', slot_code(key)), ('label', slot_label(key)), ('name', slot_name(key)),
                                 ('value', v), ('cfg', cfg), ('why', why)]))
    inline = [r for r in refs if not any(r in (x['value'] or '') for x in rows)]
    if url_expr:
        inline.insert(0, url_expr)
    return OrderedDict([('raw', raw_with_refs(ex, refs, url_expr, mask=True)), ('base', ex.base), ('host', ex.host),
                        ('method', ex.method), ('path', join_raw_refs(ex.path, refs)), ('login', login), ('slots', rows),
                        ('inline', inline),
                        ('session', app.flows.session(fid, ex.host).summary())])


def flow_derive(app, flow, nid, values, at=None):
    """요청 노드의 시험 응답에서 고른 값(1~2개)으로 그 값들을 잡는 정규식을 만든다."""
    sm = (app.flows.samples.get(flow.get('id', '')) or {}).get(nid) or {}
    text = sm.get('text') or ''
    values = [v for v in values or [] if v]
    if not text or not values:
        raise EVError('먼저 이전 요청 노드를 테스트해 보고, 그 응답에서 값을 골라 주세요.')
    miss = [v for v in values if v not in text]
    if miss:
        raise EVError('응답에 이 값이 없습니다: %s' % ', '.join(miss))
    at = at if isinstance(at, int) and len(values) == 1 else None
    got = derive_regex([(text, v) for v in values[:2]], at=at)
    if not got and at is not None:
        got = derive_regex([(text, v) for v in values[:2]])
    if not got:
        raise EVError('그 값을 잡아내는 규칙을 만들지 못했습니다. 다른 값을 골라 보거나 정규식을 직접 적어 주세요.')
    pat, n, q = got
    return {'pattern': pat, 'count': n, 'quality': q}


def flow_say(app, flow, nid, text):
    """'키를 글로 적기': 요청 노드의 시험 응답에서 적은 글과 맞는 배열·필드(또는 정규식)를 찾는다."""
    sm = (app.flows.samples.get(flow.get('id', '')) or {}).get(nid) or {}
    if sm.get('kind') != 'resp':
        raise EVError('먼저 이전 요청 노드를 테스트해 보세요.')
    body = ((sm.get('jtext') if sm.get('json') else '') or sm.get('text') or '').encode('utf-8')
    ct = ('application/json' if sm.get('json') else (sm.get('ctype') or 'text/html')) + '; charset=utf-8'
    ex = Exch(0, sm.get('method') or 'GET', sm.get('url') or '', [], b'', sm.get('status') or 200,
              [('Content-Type', ct)], body)
    said = choice_from_words(ex, text)
    ch = said['choice']
    if ch.get('type') == 'regex' and not ch.get('id') and ch.get('samples'):
        got = derive_regex([(ex.text(), s) for s in ch['samples'][:2]])
        if not got:
            raise EVError('그 값을 잡아내는 규칙을 만들지 못했습니다.')
        ch = {'type': 'regex', 'id': got[0]}
    return {'choice': ch, 'word': said['word'], 'how': said['how'], 'others': said['others']}


# ---------------------------------------------------------------- 프로젝트 보관(파일)·세션·예약 실행

def new_flow_id():
    return 'f' + hashlib.sha1(('%s-%s' % (time.time(), random.random())).encode('ascii')).hexdigest()[:10]


_SCHED_MAX = {'min': 1439, 'hour': 23, 'day': 365}       # 작업 스케줄러(/MO)가 받는 범위


def normalize_schedule(sc):
    """예약 실행: every 간격, unit 분(min)·시간(hour)·일(day), 일 단위면 at(HH:MM)에."""
    sc = sc if isinstance(sc, dict) else {}
    unit = sc.get('unit') if sc.get('unit') in SCHED_UNITS else 'min'
    try:
        every = max(1, min(_SCHED_MAX[unit], int(sc.get('every') or 60)))
    except (TypeError, ValueError):
        every = 60 if unit == 'min' else 1
    at = str(sc.get('at') or '09:00').strip()
    m = re.match(r'^(\d{1,2}):(\d{2})$', at)
    at = '%02d:%02d' % (int(m.group(1)), int(m.group(2))) if m and int(m.group(1)) < 24 and int(m.group(2)) < 60 else '09:00'
    return OrderedDict([('on', bool(sc.get('on'))), ('every', every), ('unit', unit), ('at', at)])


def schedule_sig(sc):
    return '%s%s%s' % (sc.get('every'), sc.get('unit', 'min'), '@' + sc.get('at', '') if sc.get('unit') == 'day' else '')


def schedule_next(sc, now=None):
    """지금(또는 방금 돌린 때) 다음에 돌 시각."""
    now = now or time.time()
    unit, every = sc.get('unit', 'min'), int(sc.get('every') or 1)
    if unit != 'day':
        return now + every * SCHED_UNITS.get(unit, 60)
    hh, mm = [int(x) for x in (sc.get('at') or '09:00').split(':')]
    base = now + (every - 1) * 86400
    lt = time.localtime(base)
    t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hh, mm, 0, 0, 0, -1))
    if t <= base:
        lt = time.localtime(t + 86400 + 3600)       # 다음 날(서머타임이 있어도 날짜가 넘어가게)
        t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hh, mm, 0, 0, 0, -1))
    return t


def schedule_text(sc):
    unit = sc.get('unit', 'min')
    if unit == 'day':
        return ('매일' if sc['every'] == 1 else '%d일마다' % sc['every']) + ' ' + sc.get('at', '09:00')
    return '%d%s마다' % (sc['every'], {'min': '분', 'hour': '시간'}[unit])


def normalize_flow(f):
    """화면에서 온 프로젝트를 검사하고 저장할 모양으로."""
    if not isinstance(f, dict):
        raise EVError('프로젝트 형식이 아닙니다.')
    out = OrderedDict()
    fid = f.get('id') or new_flow_id()
    if not _FLOW_ID_RE.match(fid):
        raise EVError('프로젝트 id가 잘못됐습니다: %s' % fid)
    out['id'] = fid
    out['name'] = (str(f.get('name') or '')).strip()[:80] or '새 프로젝트'
    nodes, ids = [], set()
    for n in f.get('nodes') or []:
        if not isinstance(n, dict):
            continue
        t, nid = n.get('type'), str(n.get('id') or '')
        if t not in FLOW_TYPES:
            raise EVError('알 수 없는 노드 종류: %s' % t)
        if not _NODE_ID_RE.match(nid) or nid in ids:
            raise EVError('노드 id가 잘못됐거나 겹칩니다: %s' % nid)
        ids.add(nid)
        m = OrderedDict([('id', nid), ('type', t), ('name', str(n.get('name') or FLOW_TYPES[t])[:60])])
        if OLD_TYPE_NAMES.get(t) == m['name']:
            m['name'] = FLOW_TYPES[t]       # 예전 기본 이름(붙여 넣은 옛 노드 등)
        try:
            m['x'], m['y'] = int(n.get('x') or 0), int(n.get('y') or 0)
        except (TypeError, ValueError):
            m['x'], m['y'] = 0, 0
        for k, v in n.items():
            if k not in m:
                m[k] = v
        if t == 'request' and m.get('raw'):
            # 요청 원문은 쿠키 줄을 빼고 세션에 묶인 헤더 값은 가려 둔다(쿠키는 세션에만)
            try:
                raw2, refs, url_expr = split_raw_refs(m['raw'])
                ex = exch_from_text(raw2, (m.get('base') or '').strip())
                if has_login(ex):
                    m['raw'] = raw_with_refs(ex, refs, url_expr, mask=True)
            except EVError:
                pass
        if 'off' in m:
            if m['off']:
                m['off'] = True
            else:
                m.pop('off')
        if t == 'note':
            m['text'] = str(m.get('text') or '')[:4000]
        nodes.append(m)
    out['nodes'] = nodes
    types = dict((n['id'], n['type']) for n in nodes)
    edges, has_parent = [], set()
    for e in f.get('edges') or []:
        if isinstance(e, (list, tuple)) and len(e) in (2, 3):
            a, b = str(e[0]), str(e[1])
            if a in ids and b in ids and a != b and b not in has_parent and 'note' not in (types[a], types[b]):
                if types[a] == 'if':
                    edges.append([a, b, e[2] if len(e) == 3 and e[2] in IF_PORTS else 'true'])
                else:
                    edges.append([a, b])
                has_parent.add(b)
    out['edges'] = edges
    http_ = OrderedDict(FLOW_HTTP_DEFAULT)
    http_.update((k, v) for k, v in (f.get('http') or {}).items() if k in FLOW_HTTP_DEFAULT)
    out['http'] = http_
    out['schedule'] = normalize_schedule(f.get('schedule'))
    if f.get('key_prefix') is not None:
        out['key_prefix'] = str(f['key_prefix'])
    if isinstance(f.get('login_markers'), list):
        out['login_markers'] = [str(x) for x in f['login_markers'] if str(x).strip()]
    out['next_id'] = max([int(n['id'][1:]) for n in nodes] + [int(f.get('next_id') or 0)])
    try:
        out['rev'] = max(0, int(f.get('rev') or 0))
    except (TypeError, ValueError):
        out['rev'] = 0
    return out


class RunLock(object):
    """보관함 하나에서 프로젝트 실행은 한 번에 하나만. 화면·작업 스케줄러·명령줄이 서로 다른 프로세스여도 막는다
    (같은 메일을 둘이 동시에 받거나 DB·임시 파일이 부딪치지 않게)."""

    def __init__(self, data_dir):
        self.path = os.path.join(data_dir, 'run.lock')
        self.fp = None

    def acquire(self, what):
        fp = open(self.path, 'a+b')
        try:
            if os.name == 'nt':
                import msvcrt
                fp.seek(0)
                msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (IOError, OSError):
            fp.close()
            info = ''
            try:
                with io.open(self.path + '.info', encoding='utf-8') as f:
                    info = f.read().strip()
            except (IOError, OSError):
                pass
            raise RunBusy('다른 곳(작업 스케줄러, 명령줄 또는 다른 창)에서 이 보관함의 프로젝트가 실행 중이라 이번 실행은 '
                          '건너뜁니다%s.' % ((' — ' + info) if info else ''))
        self.fp = fp
        try:
            with io.open(self.path + '.info', 'w', encoding='utf-8') as f:
                f.write('%s, %s 시작, pid %d' % (what, now_str(), os.getpid()))
        except (IOError, OSError):
            pass

    def free(self):
        """지금 아무도(이 프로세스의 다른 실행도) 잡고 있지 않으면 True. 잠깐 잡았다 바로 놓는다."""
        try:
            fp = open(self.path, 'a+b')
        except (IOError, OSError):
            return False
        try:
            if os.name == 'nt':
                import msvcrt
                fp.seek(0)
                msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
                fp.seek(0)
                msvcrt.locking(fp.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
            return True
        except (IOError, OSError):
            return False
        finally:
            fp.close()

    def release(self):
        if self.fp is None:
            return
        try:
            if os.name == 'nt':
                import msvcrt
                self.fp.seek(0)
                msvcrt.locking(self.fp.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fp.fileno(), fcntl.LOCK_UN)
        except (IOError, OSError):
            pass
        self.fp.close()
        self.fp = None


_ENV_LINE_RE = re.compile(r'^(?:export\s+)?(EMLVAULT_COOKIE|EMLVAULT_HEADER)(?:@([^\s=]*))?\s*=\s?(.*)$')


def flow_hosts(flow):
    """프로젝트의 HTTP 요청 노드들이 보내는 서버(호스트) 이름들."""
    out = []
    for n in (flow or {}).get('nodes') or []:
        if n.get('type') != 'request':
            continue
        raw, base = n.get('raw') or '', n.get('base') or ''
        m = (re.search(r'(?im)^host:\s*(\S+)', raw) or re.match(r'(?i)^https?://([^/\s]+)', base)
             or re.search(r'''(?i)https?://([^/\s'"]+)''', raw))
        if m and m.group(1).lower() not in out:
            out.append(m.group(1).lower())
    return out


class EnvLogin(object):
    """.env 파일에 적은 로그인 쿠키·헤더(암호화하지 않은 글 파일).

    프로그램 폴더와 보관함 폴더의 .env 를 읽는다(둘 다 있으면 보관함 폴더 것이 이긴다). 파일이 바뀌면 다시 읽는다.
        EMLVAULT_COOKIE@mail.company.com=SSOTOKEN=abc; JSESSIONID=def   그 서버에만
        EMLVAULT_COOKIE@.company.com=SSOTOKEN=abc                        company.com과 그 아래 서버 모두
        EMLVAULT_HEADER@mail.company.com=X-CSRF-TOKEN: abc               헤더 한 줄
    서버 이름 없이 적은 줄은 쓰지 않는다(다른 사이트로 회사 쿠키가 새지 않게).
    세션에 넣는 때: .env가 세션보다 나중에 바뀌었을 때(세션 탭에 더 새로 붙여 넣은 값이 있으면 그것이 이긴다)."""

    def __init__(self, paths, write_path):
        seen = []
        for p in paths:
            if p and os.path.abspath(p) not in seen:
                seen.append(os.path.abspath(p))
        self.paths = seen
        self.write_path = os.path.abspath(write_path)
        self._sig = None
        self.entries = []       # [{'host', 'cookies': OrderedDict, 'headers': OrderedDict, 'files': []}]
        self.problems = []
        self.files = []
        self.mtime = ''
        self.lock = threading.Lock()

    def _stat(self):
        out = []
        for p in self.paths:
            try:
                st = os.stat(p)
            except OSError:
                continue
            out.append((p, st.st_mtime, st.st_size))
        return tuple(out)

    def load(self):
        sig = self._stat()
        with self.lock:
            if sig == self._sig:
                return self
            byhost, problems, files, mtime = OrderedDict(), [], [], ''
            for p, mt, _ in sig:
                try:
                    with open(p, 'rb') as fp:
                        data = fp.read()
                except (IOError, OSError) as e:
                    problems.append('%s을(를) 읽지 못했습니다: %s' % (p, e))
                    continue
                try:
                    text = data.decode('utf-8-sig')
                except UnicodeDecodeError:
                    text = data.decode('cp949', 'replace')
                files.append(p)
                mtime = max(mtime, time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(mt)))
                for no, line in enumerate(text.splitlines(), 1):
                    m = _ENV_LINE_RE.match(line.strip())
                    if not m:
                        continue        # 주석, 빈 줄, 다른 프로그램의 값
                    kind, host, val = m.group(1), (m.group(2) or '').strip().lower(), m.group(3).strip()
                    if len(val) >= 2 and val[0] == val[-1] and val[0] in '"\'':
                        val = val[1:-1]
                    where = '%s %d번째 줄' % (os.path.basename(p), no)
                    if not host:
                        problems.append('%s: 서버 이름이 없어 쓰지 않습니다. %s@서버주소=… 처럼 적어 주세요'
                                        '(다른 사이트로 쿠키가 새지 않게 서버를 정해 둡니다).' % (where, kind))
                        continue
                    e = byhost.setdefault(host, OrderedDict([('host', host), ('cookies', OrderedDict()),
                                                             ('headers', OrderedDict()), ('files', [])]))
                    if kind == 'EMLVAULT_COOKIE':
                        ck = cookies_of([('Cookie', val)])
                        if not ck:
                            problems.append('%s: 쿠키를 읽지 못했습니다. 이름=값; 이름=값 꼴로 적어 주세요.' % where)
                            continue
                        e['cookies'].update(ck)
                    else:
                        name, sep, hv = val.partition(':')
                        if not sep or not name.strip() or not re.match(r'^[\w-]+$', name.strip()):
                            problems.append('%s: 헤더를 읽지 못했습니다. 이름: 값 꼴로 적어 주세요.' % where)
                            continue
                        e['headers'][name.strip().lower()] = hv.strip()
                    if p not in e['files']:
                        e['files'].append(p)
            self._sig, self.entries, self.problems, self.files, self.mtime = sig, list(byhost.values()), problems, files, mtime
        return self

    @staticmethod
    def matches(pat, host):
        h = (host or '').lower()
        bare = re.sub(r':\d+$', '', h)
        if pat.startswith('.'):
            return bare == pat[1:] or bare.endswith(pat)
        return h == pat if re.search(r':\d+$', pat) else bare == pat

    def for_host(self, host):
        self.load()
        cookies, headers = OrderedDict(), OrderedDict()
        # 넓게 적은 것(.company.com)을 먼저, 서버를 콕 집은 것이 나중에 덮어쓴다
        for e in sorted(self.entries, key=lambda e: (not e['host'].startswith('.'), len(e['host']))):
            if self.matches(e['host'], host):
                cookies.update(e['cookies'])
                headers.update(e['headers'])
        return cookies, headers

    def apply(self, s, host):
        """세션에 .env 값을 넣는다. .env가 바뀌지 않았거나, 세션 쪽이 더 새로 붙여 넣은 것이면 그대로 둔다."""
        self.load()
        if s.env_sig == self._sig:
            return False
        s.env_sig = self._sig
        ck, hd = self.for_host(host)
        if not ck and not hd:
            return False
        if s.is_set() and (s.updated or '') >= self.mtime:
            return False
        with s.lock:
            s.cookies.update(ck)
            s.headers.update(hd)
            s.updated = max(s.updated or '', self.mtime)
            s.dead = False
            s.env_names = list(ck.keys()) + list(hd.keys())
        return True

    def newer_for(self, hosts, since):
        """since 뒤에 고친 .env에 이 서버들의 값이 있는지(세션이 만료된 프로젝트를 다시 돌려도 되는지)."""
        self.load()
        return bool(self.mtime > (since or '') and any(self.for_host(h)[0] or self.for_host(h)[1] for h in hosts))

    def info(self, hosts):
        self.load()
        rows = []
        for e in self.entries:
            rows.append(OrderedDict([('host', e['host']), ('cookies', list(e['cookies'].keys())),
                                     ('headers', list(e['headers'].keys())),
                                     ('used', [h for h in hosts if self.matches(e['host'], h)]),
                                     ('files', e['files'])]))
        return OrderedDict([('files', list(self.files)), ('read', list(self.paths)), ('write_to', self.write_path),
                            ('mtime', self.mtime), ('entries', rows), ('problems', list(self.problems))])

    def write(self, values):
        """values: {호스트: (쿠키 OrderedDict, 헤더 OrderedDict)}. 그 서버의 줄만 새 값으로 바꾸고 다른 줄은 그대로 둔다."""
        p = self.write_path
        old = []
        if os.path.isfile(p):
            with open(p, 'rb') as fp:
                data = fp.read()
            try:
                old = data.decode('utf-8-sig').splitlines()
            except UnicodeDecodeError:
                old = data.decode('cp949', 'replace').splitlines()
        hosts = set(h.lower() for h in values)
        keep = []
        for line in old:
            m = _ENV_LINE_RE.match(line.strip())
            if m and (m.group(2) or '').strip().lower() in hosts:
                continue
            keep.append(line)
        if not keep:
            keep = ['# EML 보관함 로그인 값(암호화하지 않은 글 파일입니다. 남에게 주거나 공유 폴더에 두지 마세요).',
                    '# EMLVAULT_COOKIE@서버=이름=값; 이름=값   /   EMLVAULT_HEADER@서버=헤더이름: 값']
        while keep and not keep[-1].strip():
            keep.pop()
        for h in sorted(values):
            ck, hd = values[h]
            if ck:
                keep.append('EMLVAULT_COOKIE@%s=%s' % (h, '; '.join('%s=%s' % kv for kv in ck.items())))
            for k, v in hd.items():
                keep.append('EMLVAULT_HEADER@%s=%s: %s' % (h, k, v))
        d = os.path.dirname(p)
        if d and not os.path.isdir(d):
            os.makedirs(d)
        with io.open(p + '.tmp', 'w', encoding='utf-8') as fp:
            fp.write('\n'.join(keep) + '\n')
        try:
            os.chmod(p + '.tmp', 0o600)
        except OSError:
            pass
        os.replace(p + '.tmp', p)
        self._sig = None
        return p


class FlowBook(object):
    """프로젝트 파일들(보관함 폴더/flows), 프로젝트마다의 세션(호스트별), 시험 결과, 예약 실행."""

    def __init__(self, app):
        self.app = app
        self.dir = os.path.join(app.data_dir, 'flows')
        if not os.path.isdir(self.dir):
            os.makedirs(self.dir)
        self.lock = threading.RLock()
        self.sess = {}          # 프로젝트 id -> {호스트: Session}
        self.samples = {}       # 프로젝트 id -> {노드 id: 시험 결과}
        self.bodies = {}        # 프로젝트 id -> {요청 노드 id: (테스트 응답 본문, 파일 이름, 형식)}
        self.notes = {}         # 프로젝트 id -> 세션 파일을 못 읽은 까닭
        self._sched = None
        prog = os.path.dirname(os.path.abspath(sys.argv[0] or '.'))
        denv = os.path.join(app.data_dir, '.env')
        self.env = EnvLogin([os.path.join(prog, '.env'), denv], denv)
        self.ws = WsLogin(os.path.join(app.data_dir, 'login_ws.json'))
        self._postponed = set()     # 고치는 중이라 예약 실행을 미룬 프로젝트(알림은 한 번만)

    # ---- 파일

    def edit_age(self, fid, now=None):
        """프로젝트 파일을 마지막으로 저장한 뒤 지난 초(화면은 고치는 동안 0.7초마다 저장한다)."""
        try:
            return (now or time.time()) - os.path.getmtime(self._path(fid))
        except (OSError, ValueError):
            return float('inf')

    def _path(self, fid, ext='.json'):
        if not _FLOW_ID_RE.match(fid or ''):
            raise EVError('프로젝트 id가 잘못됐습니다: %s' % fid)
        return os.path.join(self.dir, fid + ext)

    def list(self):
        out = []
        for name in sorted(os.listdir(self.dir)):
            if name.endswith('.json') and _FLOW_ID_RE.match(name[:-5]):
                try:
                    out.append(self.get(name[:-5]))
                except EVError:
                    pass
        out.sort(key=lambda f: f.get('name', ''))
        return out

    def get(self, fid):
        p = self._path(fid)
        if not os.path.isfile(p):
            raise EVError('프로젝트가 없습니다: %s' % fid)
        try:
            with io.open(p, 'r', encoding='utf-8') as fp:
                f = json.load(fp, object_pairs_hook=OrderedDict)
        except ValueError as e:
            raise EVError('프로젝트 파일을 읽지 못했습니다(%s): %s' % (fid, e))
        f['schedule'] = normalize_schedule(f.get('schedule'))     # 예전 파일(분 단위만)도 같은 꼴로
        return migrate_node_names(f)

    def find(self, name_or_id):
        if _FLOW_ID_RE.match(name_or_id or '') and os.path.isfile(self._path(name_or_id)):
            return self.get(name_or_id)
        hits = [f for f in self.list() if f.get('name') == name_or_id]
        if not hits:
            raise EVError('"%s" 프로젝트가 없습니다. 있는 프로젝트: %s' % (
                name_or_id, ', '.join(f['name'] for f in self.list()) or '(없음)'))
        if len(hits) > 1:
            raise EVError('같은 이름의 프로젝트가 여럿입니다. id로 골라 주세요: %s' % ', '.join(f['id'] for f in hits))
        return hits[0]

    def _read_raw(self, fid):
        p = self._path(fid)
        if not os.path.isfile(p):
            return None
        try:
            with io.open(p, 'r', encoding='utf-8') as fp:
                return json.load(fp, object_pairs_hook=OrderedDict)
        except (ValueError, IOError, OSError):
            return None

    def save(self, flow, check=False, keep=False):
        """check: 화면에서 고친 것을 저장할 때. 그사이 다른 창(또는 다른 곳)에서 저장했으면 덮어쓰지 않고 FlowConflict.
        저장하기 전 모양은 이전 버전으로 남긴다(VERSION_GAP초에 한 번, keep이면 늘)."""
        f = normalize_flow(flow)
        with self.lock:
            p = self._path(f['id'])
            cur = self._read_raw(f['id'])
            cur_rev = int((cur or {}).get('rev') or 0) if cur is not None else 0
            if check and cur is not None and f['rev'] != cur_rev:
                raise FlowConflict(cur)
            if cur is not None:
                self._keep_version(f['id'], cur, always=keep)
                f['rev'] = cur_rev + 1
            else:
                f['rev'] = max(1, f['rev'])
            tmp = p + '.tmp'
            with io.open(tmp, 'w', encoding='utf-8') as fp:
                fp.write(json.dumps(f, ensure_ascii=False, indent=1))
            os.replace(tmp, p)
        st = self.state(f['id'])
        sc = f['schedule']
        if not sc['on'] and st.get('next_at'):
            st['next_at'] = ''
            self.set_state(f['id'], st)
        elif sc['on'] and (not st.get('next_at') or st.get('sched') != schedule_sig(sc)):
            st['next_at'] = _ts_str(schedule_next(sc))
            st['sched'] = schedule_sig(sc)
            st.pop('every', None)
            self.set_state(f['id'], st)
        return f

    def new(self, name='새 프로젝트'):
        return self.save({'name': name, 'nodes': [], 'edges': []})

    # ---- 이전 버전(저장하기 전 모양을 VERSION_MAX개까지)

    def _load_versions(self, fid):
        p = self._path(fid, '.versions')
        if not os.path.isfile(p):
            return []
        try:
            with io.open(p, 'r', encoding='utf-8') as fp:
                vs = json.load(fp, object_pairs_hook=OrderedDict)
            return vs if isinstance(vs, list) else []
        except (ValueError, IOError, OSError):
            return []

    def _keep_version(self, fid, cur, always=False):
        vs = self._load_versions(fid)
        now = time.time()
        if vs and not always and now - float(vs[-1].get('t') or 0) < VERSION_GAP:
            return
        body = json.dumps(cur, ensure_ascii=False, sort_keys=True)
        if vs and json.dumps(vs[-1].get('flow'), ensure_ascii=False, sort_keys=True) == body:
            return              # 바로 앞 버전과 똑같으면 또 남기지 않는다
        try:
            at = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(os.path.getmtime(self._path(fid))))
        except OSError:
            at = now_str()
        vs.append(OrderedDict([('t', now), ('at', at), ('rev', int(cur.get('rev') or 0)), ('name', cur.get('name') or ''),
                               ('nodes', len(cur.get('nodes') or [])), ('edges', len(cur.get('edges') or [])), ('flow', cur)]))
        vs = vs[-VERSION_MAX:]
        p = self._path(fid, '.versions')
        with io.open(p + '.tmp', 'w', encoding='utf-8') as fp:
            fp.write(json.dumps(vs, ensure_ascii=False))
        os.replace(p + '.tmp', p)

    def versions(self, fid):
        self.get(fid)
        out = []
        for v in reversed(self._load_versions(fid)):
            f = v.get('flow') or {}
            out.append(OrderedDict([('t', v.get('t')), ('at', v.get('at')), ('name', v.get('name')), ('nodes', v.get('nodes')),
                                    ('edges', v.get('edges')),
                                    ('types', [n.get('id', '') + ' ' + (n.get('name') or '') for n in (f.get('nodes') or [])][:12])]))
        return out

    def restore(self, fid, t):
        """이전 버전으로 되돌린다. 지금 모양도 이전 버전으로 남기므로 다시 되돌릴 수 있다."""
        with self.lock:
            cur = self._read_raw(fid)
            if cur is None:
                raise EVError('프로젝트가 없습니다: %s' % fid)
            hit = [v for v in self._load_versions(fid) if str(v.get('t')) == str(t)]
            if not hit:
                raise EVError('그 버전을 찾지 못했습니다. 이전 버전 목록을 새로 고쳐 주세요.')
            f = OrderedDict(hit[-1].get('flow') or {})
            f['id'] = fid
            f['rev'] = int(cur.get('rev') or 0)
            if cur.get('key_prefix') is not None:
                f['key_prefix'] = cur['key_prefix']     # 수집 이력은 늘 같은 키로 이어 간다
            return self.save(f, keep=True)

    def delete(self, fid):
        """지우지 않고 flows/_deleted 로 옮긴다."""
        p = self._path(fid)
        if not os.path.isfile(p):
            raise EVError('프로젝트가 없습니다: %s' % fid)
        dd = os.path.join(self.dir, '_deleted')
        if not os.path.isdir(dd):
            os.makedirs(dd)
        stamp = time.strftime('%Y%m%d-%H%M%S')
        for ext in ('.json', '.session', '.compare', '.versions'):
            src = self._path(fid, ext)
            if os.path.isfile(src):
                os.replace(src, os.path.join(dd, '%s-%s%s' % (fid, stamp, ext)))
        self.sess.pop(fid, None)
        self.samples.pop(fid, None)
        return dd

    # ---- 상태(마지막 실행·다음 실행)

    def state(self, fid):
        try:
            st = json.loads(self.app.store.kv_get('flowstate:' + fid) or '{}', object_pairs_hook=OrderedDict)
        except ValueError:
            return OrderedDict()
        if st.get('state') == 'running' and not self.app.job.running() and RunLock(self.app.store.dir).free():
            # '실행 중'인데 아무도 실행 잠금을 잡고 있지 않다 = 창을 닫았거나 PC가 꺼져 중간에 끊긴 실행
            st.update(state='error', need_full=True,
                      message='실행이 중간에 끊겼습니다(창을 닫았거나 PC가 꺼졌을 수 있습니다). '
                              '다음 실행은 전체 확인 후 수집으로 빠진 것을 채웁니다.')
            self.set_state(fid, st)
        return st

    def _fresh_session(self, fid, since, flow=None):
        """세션이 만료된 뒤(since) 새로 붙여 넣은 세션이나, 그 서버 값을 새로 적은 .env가 있는지."""
        if any(s.is_set() and (s.updated or '') > (since or '') for s in self.hosts(fid).values()):
            return True
        return self.env.newer_for(flow_hosts(flow) if flow else list(self.hosts(fid)), since)

    def set_state(self, fid, st):
        self.app.store.kv_set('flowstate:' + fid, json.dumps(st, ensure_ascii=False))

    # ---- 세션(프로젝트마다, 호스트마다)

    def hosts(self, fid):
        with self.lock:
            if fid not in self.sess:
                self.sess[fid] = OrderedDict()
                self._load_sessions(fid)
            hs = self.sess[fid]
        for h, s in list(hs.items()):
            self.env.apply(s, h)
        return hs

    def session(self, fid, host):
        host = (host or '').lower()     # 웹소켓·.env는 소문자 호스트로 찾으므로 원문의 Host 대소문자와 상관없이 같은 세션
        hs = self.hosts(fid)
        with self.lock:
            if host not in hs:
                hs[host] = Session()
            s = hs[host]
        self.env.apply(s, host)
        return s

    def sessions_saved(self, fid):
        return _FLOW_ID_RE.match(fid or '') is not None and os.path.isfile(self._path(fid, '.session'))

    def _load_sessions(self, fid):
        if not self.sessions_saved(fid):
            return
        try:
            with open(self._path(fid, '.session'), 'rb') as fp:
                state = unpack_session(fp.read())
            for host, st in (state.get('hosts') or {}).items():
                s = Session()
                s.import_state(st)
                self.sess[fid][host.lower()] = s
            self.notes.pop(fid, None)
        except (EVError, IOError, OSError, ValueError) as e:
            self.notes[fid] = str(e)

    def save_sessions(self, fid):
        hs = dict((h, s.export_state()) for h, s in self.hosts(fid).items() if s.is_set())
        if not hs:
            raise EVError('저장할 세션이 없습니다. 로그인 쿠키가 든 요청을 먼저 붙여 넣어 주세요.')
        data, enc = pack_session({'hosts': hs})
        p = self._path(fid, '.session')
        with open(p + '.tmp', 'wb') as fp:
            fp.write(data)
        try:
            os.chmod(p + '.tmp', 0o600)
        except OSError:
            pass
        os.replace(p + '.tmp', p)
        return enc

    def forget_sessions(self, fid, keep_memory=False):
        p = self._path(fid, '.session')
        if os.path.isfile(p):
            dd = os.path.join(self.dir, '_deleted')
            if not os.path.isdir(dd):
                os.makedirs(dd)
            os.replace(p, os.path.join(dd, '%s-%s.session' % (fid, time.strftime('%Y%m%d-%H%M%S'))))
        if not keep_memory:
            self.sess[fid] = OrderedDict()

    def ws_refresh(self, fid, flow=None, hosts=None, log=None, max_age=0, only_on=True):
        """'웹소켓에서 로그인 쿠키 받기'를 켜 둔 서버마다 새 쿠키를 받아 이 프로젝트의 세션에 넣는다.
        max_age(초) 안에 받아 둔 서버는 건너뛴다(테스트). 돌려줌: {서버: 쿠키·헤더가 바뀌었는지}."""
        if hosts is None:
            hosts = flow_hosts(flow if flow is not None else self.get(fid))
        out = OrderedDict()
        for h in hosts:
            cfg = self.ws.get(h)
            if not cfg or not cfg.get('target') or (only_on and not cfg.get('on')):
                continue
            s = self.session(fid, h)
            last = self.ws.last.get(h.lower()) or {}
            if max_age and last.get('ok') and time.time() - last.get('t', 0) < max_age and s.is_set() and not s.dead:
                continue
            try:
                ck, hd, how, got = ws_login_fetch(cfg)
            except WsError as e:
                bad = (getattr(e, 'got', None) or [])[:5]
                self.ws.last[h.lower()] = {'at': now_str(), 't': time.time(), 'ok': False, 'error': str(e),
                                           'msgs': [mask_text(x) for x in bad], 'fields': [ws_fields(x) for x in bad]}
                if log:
                    log('  ⚠ [%s] 웹소켓에서 로그인 쿠키를 받지 못했습니다: %s' % (h, e), 'warn')
                out[h] = False
                continue
            with s.lock:
                before = (OrderedDict(s.cookies), dict(s.headers))
                s.cookies.update(ck)
                s.headers.update(hd)
                s.ws_names = list(ck.keys()) + list(hd.keys())
                changed = before != (OrderedDict(s.cookies), dict(s.headers))
                if changed or not s.updated:
                    # 같은 값을 다시 받았으면 '새 세션'으로 치지 않는다(끊긴 세션으로 예약 실행이 헛돌지 않게)
                    s.updated = now_str()
                    s.dead = False
            self.ws.last[h.lower()] = {'at': now_str(), 't': time.time(), 'ok': True, 'how': how, 'names': s.ws_names,
                                       'msgs': [mask_text(x) for x in got[-3:]], 'fields': [ws_fields(x) for x in got[-3:]]}
            if log:
                log('  [%s] 웹소켓에서 로그인 쿠키를 받았습니다: %s%s' % (h, ', '.join(s.ws_names), '' if changed else ' (전과 같음)'))
            out[h] = changed
        return out

    def session_info(self, fid):
        try:
            used = flow_hosts(self.get(fid))
        except EVError:
            used = []
        for h in used:
            if self.env.for_host(h) != (OrderedDict(), OrderedDict()):
                self.session(fid, h)        # .env에 값이 있는 서버는 세션 칸에 바로 보이게
        out = []
        for h, s in self.hosts(fid).items():
            d = s.summary()
            d['host'] = h
            out.append(d)
        return {'hosts': out, 'saved': self.sessions_saved(fid), 'note': self.notes.get(fid, ''),
                'env': self.env.info(used), 'ws': self.ws.info(used), 'used': used}

    def env_write(self, fid):
        """이 프로젝트의 세션 쿠키(와 인증 헤더)를 보관함 폴더의 .env에 적는다. 그 서버의 줄만 바꾼다."""
        values = OrderedDict()
        for h, s in self.hosts(fid).items():
            if not s.is_set():
                continue
            with s.lock:
                ck = OrderedDict(s.cookies)
                hd = OrderedDict((k, v) for k, v in sorted(s.headers.items())
                                 if SESSION_HEADER_RE.search(k) and (v or '').strip() not in ('', MASKED) and '{{' not in v)
            if ck or hd:
                values[h] = (ck, hd)
        if not values:
            raise EVError('.env에 적을 세션이 없습니다. 로그인 쿠키가 든 요청을 먼저 붙여 넣어 주세요.')
        p = self.env.write(values)
        for h, s in self.hosts(fid).items():
            if h in values:
                s.env_sig = None
                s.env_names = list(values[h][0].keys()) + list(values[h][1].keys())
        return p, list(values.keys())

    def paste_session(self, fid, text, host=''):
        """세션 칸에 붙여 넣은 것(요청 원문·curl·Cookie 줄)을 그 호스트의 세션으로."""
        text = (text or '').strip()
        h = host
        m = re.search(r'(?im)^host:\s*([^\s]+)', text) or re.search(r'https?://([^/\s\'"]+)', text)
        if m:
            h = m.group(1)
        if not h:
            raise EVError('어느 서버의 세션인지 모르겠습니다. Host 줄이 있는 요청 원문 전체를 붙여 넣거나 서버를 골라 주세요.')
        s = Session()
        s.load_text(text)
        cur = self.session(fid, h)
        cur.import_state(s.export_state())
        if self.sessions_saved(fid):
            self.save_sessions(fid)
        return h

    # ---- 돌리기

    def run_job(self, fid, mode='quick', max_new=0, why='', skip_dead=False):
        """작업(Job) 안에서 프로젝트를 끝까지 돌린다. 다른 프로세스가 이 보관함에서 실행 중이면 RunBusy.
        skip_dead(예약·명령줄): 세션이 만료된 뒤 새 세션이 들어오지 않았으면 요청을 보내지 않고 SessionExpired."""
        flow = self.get(fid)
        lock = RunLock(self.app.store.dir)
        try:
            lock.acquire('프로젝트 "%s"' % flow['name'])
        except RunBusy as e:
            st = self.state(fid)
            st.update(last_end=now_str(), state='busy', message=str(e))
            if flow['schedule']['on']:
                st['next_at'] = _ts_str(schedule_next(flow['schedule']))
                st['sched'] = schedule_sig(flow['schedule'])
            self.set_state(fid, st)
            self.app.job.log('■ ' + str(e), 'warn')
            raise
        try:
            return self._run_job(fid, flow, mode, max_new, why, skip_dead)
        finally:
            lock.release()

    def _run_job(self, fid, flow, mode, max_new, why, skip_dead=False):
        job = self.app.job
        try:
            self.ws_refresh(fid, flow=flow, log=job.log)     # 쿠키를 파일에 두지 않고 실행할 때마다 새로 받는다
        except EVError as e:
            job.log('  ⚠ 웹소켓 설정을 읽지 못했습니다: %s' % e, 'warn')
        st = self.state(fid)
        if skip_dead and st.get('state') == 'expired' and not self._fresh_session(fid, st.get('expired_at') or st.get('last_end'), flow):
            # 끊긴 세션으로 예약 실행을 되풀이하면 서버에 헛요청만 쌓인다. 새 세션을 붙여 넣을 때까지 쉰다
            msg = ('세션이 만료된 상태라 이번 %s은 건너뜁니다. 프로젝트 탭 아래 "세션"에 새 요청을 붙여 넣거나 .env의 쿠키를 고치면 다시 실행합니다.'
                   % (why or '실행'))
            st['message'] = msg
            if flow['schedule']['on']:
                st['next_at'] = _ts_str(schedule_next(flow['schedule']))
                st['sched'] = schedule_sig(flow['schedule'])
            self.set_state(fid, st)
            job.log('■ ' + msg, 'warn')
            raise SessionExpired(msg)
        track = mode in ('quick', 'full')
        prev_need = bool(st.get('need_full'))
        if mode == 'quick' and prev_need:
            # 지난번에 목록을 다 보지 못했으면(페이지 실패·중지·세션 만료·최대 N·실패 항목) '신규만 수집'의 조기 종료가
            # 그 뒤쪽을 영영 안 볼 수 있으므로 이번에는 끝까지 본다
            mode = 'full'
            why = (why + ', ' if why else '') + {'reset': '미수집으로 되돌린 항목이 있어 전체 확인 후 수집으로',
                                                 'retry': '실패 항목 재시도를 허용해 전체 확인 후 수집으로'}.get(
                st.get('need_full'), '지난 실행에서 목록을 다 보지 못해 전체 확인 후 수집으로')
        st['last_start'] = now_str()
        st['state'] = 'running'
        if track:
            st['need_full'] = True      # 끝까지 제대로 끝났을 때만 지운다(창을 닫거나 프로세스가 죽어도 남게)
        if flow['schedule']['on']:
            st['next_at'] = _ts_str(schedule_next(flow['schedule']))
            st['sched'] = schedule_sig(flow['schedule'])
        self.set_state(fid, st)
        job.log('▶ 프로젝트 "%s" 실행 — %s%s' % (flow['name'], {'quick': '신규만 수집', 'full': '전체 확인 후 수집', 'count': '미수집 대조'}
                                            .get(mode, mode), (' (%s)' % why) if why else ''))
        run = FlowRun(self.app, flow, mode=mode, max_new=max_new, log=job.log, stop=job.stop)
        job.stats = run.stats
        state, message = 'error', ''
        try:
            run.run()
            s = run.stats
            if mode == 'count':
                message = '아직 미수집 항목 %d개 · 수집된 항목 %d개 (요청 %d번)' % (s['new'], s['known'], s['requests'])
            else:
                message = '신규 %d · 저장 %d · 수집됨 %d%s%s · 실패 %d (요청 %d회, %s)' % (
                    s['new'], s['saved'], s['known'],
                    (' · 키 겹침 %d' % s['dup']) if s['dup'] else '',
                    (' · 분기 제외 %d' % s['filtered']) if s['filtered'] else '', s['failed'], s['requests'],
                    human_size(s['bytes']))
            tot = [t['total'] for t in run.totals.values() if t['total'] is not None]
            if tot:
                message += ' · 웹메일 전체 %d통 / 이 프로젝트 수집 이력 %d' % (sum(tot), self.app.store.count_prefix(run.prefix).get('done', 0))
            if run.limited:
                message += ' · 최대 %d개에 닿아 멈춤(다음 실행에서 이어서)' % max_new
            if run.incomplete:
                message += ' · 목록 일부를 보지 못함(다음 실행은 전체 확인 후 수집)'
            if run.warnings:
                message += ' · 확인 필요: ' + run.warnings[0] + (' 외 %d건' % (len(run.warnings) - 1) if len(run.warnings) > 1 else '')
            job.message = message
            state = 'partial' if (s['failed'] or run.incomplete or run.warnings) else 'done'
            if state == 'partial':
                job.state = 'partial'       # 화면 아래 실행 로그 배너도 '확인 필요'로
            job.log('● 끝 — ' + message, 'ok' if state == 'done' else 'warn')
        except _Stopped:
            state, message = 'stopped', '사용자가 멈췄습니다.'
            raise
        except SessionExpired as e:
            state, message = 'expired', str(e)
            raise
        except EVError as e:
            state, message = 'error', str(e)
            raise
        except Exception as e:
            state, message = 'error', '예상하지 못한 오류: %s' % e
            raise
        finally:
            if run.forbidden_keys and state != 'expired':
                # 403은 세션 만료가 아닌 것으로 끝났을 때만 실패 횟수에 센다(만료 직전 403이 메일을 영구 제외하지 않게)
                try:
                    self.app.store.bump_tries(run.forbidden_keys)
                except Exception:
                    pass
            st = self.state(fid)
            st.update(last_end=now_str(), state=state, message=message, stats=dict(run.stats),
                      nodes=dict(run.ncount))
            if state == 'expired':
                st['expired_at'] = st['last_end']
            if track:
                complete = (state in ('done', 'partial') and not run.incomplete and not run.limited
                            and not run.item_failed)
                if complete:
                    st.pop('need_full', None)
                elif run.stats['requests'] or prev_need:
                    st['need_full'] = True
                else:
                    st.pop('need_full', None)       # 요청을 하나도 못 보냈으면(설정 오류 등) 본 것이 없으니 그대로
            self.set_state(fid, st)
            try:
                self._save_compare(fid, run, mode, state)
            except (IOError, OSError) as e:
                job.log('대조표를 저장하지 못했습니다: %s' % e, 'warn')
            if self.sessions_saved(fid) and state != 'expired':
                try:
                    self.save_sessions(fid)     # 받는 동안 서버가 바꿔 준 쿠키까지 담아 둔다
                except (EVError, IOError, OSError):
                    pass

    def test(self, flow, upto=None, pick=None):
        """화면의 '테스트': 저장하지 않은 프로젝트 그대로, 첫 항목만으로 돌려 노드마다 결과를 돌려준다.
        pick={'node': 항목 추출 노드, 'index': 번호}면 그 노드의 그 행만 다음 노드로 보낸다(왼쪽 표에서 행을 골라 테스트)."""
        f = normalize_flow(flow)
        lines = []
        wsw = []
        try:
            self.ws_refresh(f['id'], flow=f, max_age=WS_TEST_REUSE,
                            log=lambda m, level='info': wsw.append(m.strip(' ⚠')) if level == 'warn' else None)
        except EVError:
            pass
        run = FlowRun(self.app, f, test=True, upto=upto, pick=pick, log=lambda m, level='info': lines.append([level, m]))
        run.warnings.extend(wsw)
        error = ''
        try:
            run.run()
        except SessionExpired as e:
            error = str(e)
        except EVError as e:
            error = str(e)
        if not error and run.pick and run.pick[0] in run.samples and run.samples[run.pick[0]]['out'] <= run.pick[1]:
            error = '[%s] %d번째 행이 없습니다(항목 %d개).' % (node_label(run.nodes[run.pick[0]]), run.pick[1] + 1,
                                                       run.samples[run.pick[0]]['out'])
        keep = self.samples.setdefault(f['id'], {})
        bodies = self.bodies.setdefault(f['id'], {})
        for nid, sm in run.samples.items():
            keep[nid] = sm
            bodies.pop(nid, None)
        bodies.update(run.bodies)
        for nid in list(keep):
            if nid not in run.nodes:
                keep.pop(nid, None)
        return {'samples': run.samples, 'stats': run.stats, 'error': error, 'ran': list(run.samples.keys()),
                'warnings': run.warnings + run.incomplete}

    def test_body(self, fid, nid):
        """마지막 테스트에서 그 요청 노드가 받은 응답 본문 (데이터, 파일 이름)."""
        b = (self.bodies.get(fid) or {}).get(nid)
        if not b:
            raise EVError('그 노드의 테스트 응답이 없습니다. 먼저 테스트하세요.')
        data, name, ctype = b
        if not name:
            name = '%s_response%s' % (nid, file_ext(ctype, '', data))
        return data, name

    # ---- 대조표(수집 이력 대조)

    def _save_compare(self, fid, run, mode, state):
        if not run.compare:
            return
        doc = OrderedDict([('at', now_str()), ('mode', mode), ('state', state), ('nodes', OrderedDict())])
        for nid, rows in run.compare.items():
            doc['nodes'][nid] = OrderedDict([('name', node_label(run.nodes[nid])), ('cut', len(rows) >= COMPARE_MAX),
                                             ('rows', rows)])
        doc['totals'] = [dict(t) for t in run.totals.values() if t['total'] is not None]
        doc['orders'] = [OrderedDict([('node', k[0]), ('label', ' '.join(k[1:])), ('order', o.get('order')), ('text', order_text(o))])
                         for k, o in run.orders.items()]
        try:
            doc['kept'] = self.app.store.count_prefix(run.prefix).get('done', 0)
        except Exception:
            doc['kept'] = None
        p = self._path(fid, '.compare')
        with io.open(p + '.tmp', 'w', encoding='utf-8') as fp:
            fp.write(json.dumps(doc, ensure_ascii=False))
        os.replace(p + '.tmp', p)

    def compare(self, fid):
        """마지막 실행의 대조표. 없으면 빈 것."""
        self.get(fid)
        p = self._path(fid, '.compare')
        if not os.path.isfile(p):
            return {}
        try:
            with io.open(p, 'r', encoding='utf-8') as fp:
                return json.load(fp, object_pairs_hook=OrderedDict)
        except (ValueError, IOError, OSError):
            return {}

    def forget(self, fid, keys):
        """고른 키들을 '미수집'으로 되돌린다(잘못 '수집됨'으로 기록된 것을 다시 받게). 기록은 지우지 않고 상태만 바꾼다."""
        f = self.get(fid)
        prefix = f.get('key_prefix') if f.get('key_prefix') is not None else fid + '|'
        keys = [str(k) for k in keys or [] if str(k)]
        if not keys:
            raise EVError('되돌릴 항목을 골라 주세요.')
        n = self.app.store.reset_keys([prefix + k for k in keys])
        doc = self.compare(fid)
        if doc:
            want = set(keys)
            for nd in (doc.get('nodes') or {}).values():
                for r in nd.get('rows') or []:
                    if r[0] in want:
                        r[1] = 'reset'
            p = self._path(fid, '.compare')
            with io.open(p + '.tmp', 'w', encoding='utf-8') as fp:
                fp.write(json.dumps(doc, ensure_ascii=False))
            os.replace(p + '.tmp', p)
        st = self.state(fid)
        if not st.get('need_full'):
            st['need_full'] = 'reset'   # 되돌린 항목이 목록 뒤쪽에 있어도 다음 '신규만 수집'이 끝까지 보도록
        self.set_state(fid, st)
        return n

    def allow_retry(self):
        """'실패 항목 재시도 허용': 포기한 실패 항목까지 실패 횟수를 0으로 되돌린다. 포기한 항목은 이미 지난 실행들이
        '끝까지 봄'으로 마쳐 다음 '신규만 수집'이 앞쪽만 보고 멈추므로, 다시 시도할 항목이 있는 프로젝트는 한 번 끝까지 보게 한다."""
        n = self.app.store.reset_errors()
        names = []
        for f in self.list():
            prefix = f.get('key_prefix') if f.get('key_prefix') is not None else f['id'] + '|'
            if not self.app.store.retry_pending(prefix):
                continue
            st = self.state(f['id'])
            if not st.get('need_full'):
                st['need_full'] = 'retry'
                self.set_state(f['id'], st)
            names.append(f.get('name') or f['id'])
        return n, names

    # ---- 예약 실행

    def start_scheduler(self):
        if self._sched is not None:
            return

        def loop():
            while True:
                time.sleep(15)
                try:
                    self.tick()
                except Exception as e:      # 예약 검사가 죽지 않게 하되, 무슨 일인지는 실행 로그에 남긴다
                    try:
                        self.app.job.log('예약 실행 확인 중 오류: %s' % e, 'warn')
                    except Exception:
                        pass
        self._sched = threading.Thread(target=loop, name='ev-sched')
        self._sched.daemon = True
        self._sched.start()

    def tick(self, now=None):
        """때가 된 프로젝트를 하나 돌린다(다른 작업이 돌고 있으면 다음 차례로 미룸). 돌렸으면 프로젝트 id."""
        now = now or time.time()
        if self.app.job.running():
            return None
        for f in self.list():
            sc = f.get('schedule') or {}
            if not sc.get('on'):
                continue
            st = self.state(f['id'])
            if not st.get('next_at') or st.get('sched') != schedule_sig(sc):
                # 예약 시각이 비었다(mail.db를 새로 만듦·프로젝트 파일을 옮겨 옴·다른 곳에서 예약을 바꿈) → 저장할 때처럼 다시 정한다
                st['next_at'] = _ts_str(schedule_next(sc))
                st['sched'] = schedule_sig(sc)
                self.set_state(f['id'], st)
                continue
            due = _ts_parse(st.get('next_at') or '') or 0
            if due and now >= due:
                if self.edit_age(f['id'], now) < EDIT_QUIET:
                    # 화면에서 고치는 중: 반쯤 고친 모양으로 돌지 않게, 고치기를 멈추고 EDIT_QUIET초가 지난 뒤에 돌린다
                    if f['id'] not in self._postponed:
                        self._postponed.add(f['id'])
                        self.app.job.log('예약 실행 "%s": 방금 고친 프로젝트라 고치기를 멈추고 %d초가 지날 때까지 미룹니다.'
                                         % (f.get('name') or f['id'], EDIT_QUIET), 'warn')
                    continue
                self._postponed.discard(f['id'])
                self.app.job.start('flow', self.run_job, f['id'], 'quick', 0, '예약 실행', True)
                return f['id']
        return None

    # ---- 예전 규칙(profile.json)을 프로젝트로

    def migrate_profile(self):
        app = self.app
        p = app.profile or {}
        b = p.get('_build')
        if not b or app.store.kv_get('flow_migrated'):
            return None
        if any(os.path.isfile(os.path.join(self.dir, n)) for n in os.listdir(self.dir) if n.endswith('.json')):
            app.store.kv_set('flow_migrated', 'skip')
            return None
        try:
            f = flow_from_build(b, p)
        except EVError:
            app.store.kv_set('flow_migrated', 'fail')
            return None
        f = self.save(f)
        app.store.kv_set('flow_migrated', f['id'])
        if app.session.is_set():
            host = urllib.parse.urlsplit(p.get('base_url') or '').netloc
            if host:
                self.session(f['id'], host).import_state(app.session.export_state())
                if app.session_saved():
                    try:
                        self.save_sessions(f['id'])
                    except (EVError, IOError, OSError):
                        pass
        return f


def _ts_str(t):
    return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(t))


def _ts_parse(s):
    try:
        return time.mktime(time.strptime(s, '%Y-%m-%d %H:%M:%S'))
    except (ValueError, OverflowError):
        return None


def flow_from_build(b, profile=None):
    """조립 화면에서 만든 명세(profile._build)를 프로젝트로: 목록 요청 → 항목 추출 → 중복 제거 → 다운로드 요청 → 저장."""
    profile = profile or {}
    ls = b.get('list') or {}
    if not (ls.get('raw') or '').strip():
        raise EVError('옮길 목록 요청이 없습니다.')
    base = b.get('base') or ''
    L = exch_from_text(ls['raw'], base)
    slots = OrderedDict()
    folder_code = None
    for code, r in (ls.get('roles') or {}).items():
        role = (r or {}).get('role') or 'keep'
        if role in ('page', 'offset'):
            slots[code] = OrderedDict([('src', role), ('start', r.get('start', 1 if role == 'page' else 0)),
                                       ('step', r.get('step', 1))])
        elif role == 'folder':
            folder_code = code
            slots[code] = OrderedDict([('src', 'list'), ('values', ls.get('folders') or req_slots(L).get(
                slot_from_code(code, req_slots(L)), ''))])
        elif role in ('now_ms', 'now_s', 'session'):
            slots[code] = OrderedDict([('src', role)])
    nodes = [OrderedDict([('id', 'n1'), ('type', 'request'), ('name', '목록'), ('x', 60), ('y', 120),
                          ('raw', ls['raw']), ('base', L.base), ('slots', slots),
                          ('paging', OrderedDict([('max', 2000), ('known_pages', 2)]))])]
    rule = b.get('parse') or {}
    idf = (rule.get('fields') or {}).get('id') or ''
    if rule.get('type') == 'regex':
        split = OrderedDict([('id', 'n2'), ('type', 'split'), ('name', '항목 추출'), ('x', 320), ('y', 120),
                             ('mode', 'regex'), ('pattern', idf), ('name_field', 'id')])
        keyf = 'id'
    else:
        split = OrderedDict([('id', 'n2'), ('type', 'split'), ('name', '메일 목록'), ('x', 320), ('y', 120),
                             ('mode', 'json'), ('path', rule.get('items') or '')])
        keyf = idf
    nodes.append(split)
    has_folder = '{{folder}}' in (profile.get('key') or '')
    key = ('{{n1:slot:%s}}/' % folder_code if (folder_code and has_folder) else '') + '{{n2:%s}}' % keyf
    nodes.append(OrderedDict([('id', 'n3'), ('type', 'dedupe'), ('name', '중복 제거'), ('x', 580), ('y', 120), ('key', key)]))
    edges = [['n1', 'n2'], ['n2', 'n3']]
    ds = b.get('download') or {}
    if (ds.get('raw') or '').strip():
        D = exch_from_text(ds['raw'], base)
        if hget(D.req_headers, 'host') and hget(D.req_headers, 'host') != urllib.parse.urlsplit(L.base).netloc:
            D = exch_from_text(ds['raw'])
        dsl = OrderedDict()
        fields = rule.get('fields') or {}
        for code, r in (ds.get('roles') or {}).items():
            role = (r or {}).get('role') or 'keep'
            if role == 'item':
                col = r.get('field') or 'id'
                if rule.get('type') == 'regex':
                    col = 'id' if col in ('id', idf) else col
                else:
                    col = fields.get(col, col)
                dsl[code] = OrderedDict([('src', 'expr'), ('expr', (r.get('pre') or '') + '{{n2:%s}}' % col + (r.get('post') or ''))])
            elif role == 'folder' and folder_code:
                dsl[code] = OrderedDict([('src', 'expr'), ('expr', '{{n1:slot:%s}}' % folder_code)])
            elif role in ('now_ms', 'now_s', 'session'):
                dsl[code] = OrderedDict([('src', role)])
        nodes.append(OrderedDict([('id', 'n4'), ('type', 'request'), ('name', '내려받기'), ('x', 840), ('y', 120),
                                  ('raw', ds['raw']), ('base', D.base), ('slots', dsl)]))
        # 예전 규칙의 기본은 eml만(아니면 실패). 'auto'로 옮기면 오류 화면이 '수집됨'으로 저장된다
        save_as = 'file' if ds.get('save') == 'file' else 'eml'
        nodes.append(OrderedDict([('id', 'n5'), ('type', 'save'), ('name', '보관함에 저장'), ('x', 1100), ('y', 120),
                                  ('as', save_as),
                                  ('folder', '{{n1:label:%s}}' % folder_code if folder_code else '{{flow}}')]))
        edges += [['n3', 'n4'], ['n4', 'n5']]
    return OrderedDict([('name', profile.get('name') or '메일 수집'), ('nodes', nodes), ('edges', edges),
                        ('http', OrderedDict((k, v) for k, v in (profile.get('http') or {}).items() if k in FLOW_HTTP_DEFAULT)),
                        ('key_prefix', ''), ('schedule', normalize_schedule({}))])


def schtasks_command(app, flow, every=None):
    """윈도우 작업 스케줄러에 걸 명령(사용자가 복사해 cmd에 붙여 넣음)."""
    py = sys.executable or 'python'
    if os.path.basename(py).lower() == 'python.exe':
        pyw = os.path.join(os.path.dirname(py), 'pythonw.exe')
        if os.path.isfile(pyw):
            py = pyw
    me = os.path.abspath(sys.argv[0] if sys.argv and sys.argv[0].endswith('.py') else __file__)
    sc = normalize_schedule(flow.get('schedule'))
    if every:
        sc['every'] = int(every)
    task = 'EML보관함-' + safe_name(flow.get('name') or flow['id'], 30)
    tr = '\\"%s\\" \\"%s\\" --data \\"%s\\" run %s' % (py, me, app.data_dir, flow['id'])
    when = {'min': '/SC MINUTE /MO %d', 'hour': '/SC HOURLY /MO %d', 'day': '/SC DAILY /MO %d /ST ' + sc['at']}[sc['unit']] % sc['every']
    return 'schtasks /Create /F %s /TN "%s" /TR "%s"' % (when, task, tr)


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


UI_HTML = r'''<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<title>EML 보관함</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
:root{--bg:#f3f4f6;--card:#fff;--line:#dde1e6;--text:#1c2430;--muted:#667281;--accent:#1f4fd1;--accent-bg:#e7edfd;
--ok:#177245;--warn:#9a5700;--err:#c0352b;--mark:#ffe27a;--sel:#eaf0ff;--code:#f6f7f9;
--t-request:#2f6fde;--t-split:#8a4fd0;--t-dedupe:#c07a12;--t-save:#1f8a54;--t-if:#c0396f;--t-note:#a8901c;--note:#fff6c4}
@media (prefers-color-scheme:dark){:root{--bg:#14171b;--card:#1d2126;--line:#2f353c;--text:#e4e7ea;--muted:#96a0ab;
--accent:#86a8ff;--accent-bg:#22304f;--ok:#55c690;--warn:#e2a650;--err:#ff8273;--mark:#6f5d10;--sel:#232c40;--code:#171a1e;--note:#3b3519}}
*{box-sizing:border-box}
html,body{height:100%}
body{margin:0;background:var(--bg);color:var(--text);font:14px/1.5 "Malgun Gothic","맑은 고딕","Apple SD Gothic Neo",sans-serif;
display:flex;flex-direction:column}
header{display:flex;align-items:center;gap:18px;padding:0 16px;height:48px;background:var(--card);border-bottom:1px solid var(--line);flex:none}
header h1{font-size:16px;margin:0;white-space:nowrap}
nav{display:flex;gap:2px;height:100%}
nav button{border:0;background:none;color:var(--muted);font:inherit;padding:0 14px;cursor:pointer;border-bottom:2px solid transparent;height:100%;border-radius:0}
nav button.on{color:var(--accent);border-bottom-color:var(--accent);font-weight:600}
#chips{margin-left:auto;display:flex;gap:8px;font-size:12px;white-space:nowrap}
.chip{padding:2px 9px;border-radius:10px;border:1px solid var(--line);color:var(--muted)}
.chip.ok{color:var(--ok);border-color:var(--ok)}.chip.bad{color:var(--err);border-color:var(--err)}
main{flex:1;min-height:0;display:flex}
.tab{display:none;flex:1;min-width:0;min-height:0;padding:14px 16px;overflow:auto}
.tab.on{display:block}
#tab-search.on{display:flex;flex-direction:column;overflow:hidden}
button,input,select,textarea{font:inherit;color:inherit}
button{border:1px solid var(--line);background:var(--card);border-radius:6px;padding:5px 12px;cursor:pointer;white-space:nowrap}
button:hover{border-color:var(--accent)}
a.btn{display:inline-block;border:1px solid var(--accent);background:var(--accent-bg);border-radius:6px;padding:5px 12px;color:inherit;text-decoration:none;white-space:nowrap}
.badge{display:inline-block;font-size:11px;padding:0 6px;border-radius:9px;background:var(--accent-bg);color:var(--accent)}
button.pri{background:var(--accent);border-color:var(--accent);color:#fff}
@media (prefers-color-scheme:dark){button.pri{color:#10141a}}
button:disabled{opacity:.5;cursor:default}
input[type=text],input[type=search],input[type=date],input[type=number],input:not([type]),select,textarea{
border:1px solid var(--line);background:var(--card);border-radius:6px;padding:5px 8px;min-width:0}
input:focus,select:focus,textarea:focus,button:focus-visible{outline:2px solid var(--accent);outline-offset:-1px}
textarea{width:100%;font:12.5px/1.45 Consolas,"D2Coding",monospace;resize:vertical}
code,pre{font-family:Consolas,"D2Coding",monospace;font-size:12.5px}
code{background:var(--code);padding:1px 5px;border-radius:4px}
.muted{color:var(--muted)}.small{font-size:12px}.hide{display:none!important}.bad{color:var(--err)}#flast.warn{color:var(--warn)}.okc{color:var(--ok)}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:8px 0}
.card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:14px 16px;margin-bottom:14px}
.card h3{margin:0 0 8px;font-size:14.5px}
.card p{margin:6px 0}
.sep{width:1px;height:20px;background:var(--line);margin:0 4px}
label.chk{display:inline-flex;align-items:center;gap:4px}
/* 검색 */
.sbar{display:flex;gap:8px;flex:none}
.sbar input{flex:1;padding:8px 10px;font-size:15px}
.adv{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:8px 14px;margin-top:10px;padding:12px;
background:var(--card);border:1px solid var(--line);border-radius:8px;flex:none}
.adv label{display:flex;flex-direction:column;font-size:12px;color:var(--muted);gap:2px}
.adv label.chk{flex-direction:row;align-items:center;gap:6px;color:var(--text);font-size:13px}
.adv .row{margin:0;flex-wrap:nowrap}.adv .row input{flex:1}
.split{display:flex;gap:12px;flex:1;min-height:0;margin-top:12px}
.listpane{width:42%;min-width:300px;max-width:560px;display:flex;flex-direction:column;background:var(--card);
border:1px solid var(--line);border-radius:8px;overflow:hidden}
#rinfo{padding:7px 12px;border-bottom:1px solid var(--line);font-size:12px;flex:none}
#results{flex:1;overflow:auto}
.item{padding:8px 12px;border-bottom:1px solid var(--line);cursor:pointer}
.item:hover{background:var(--code)}.item.sel{background:var(--sel)}
.item .l1{display:flex;gap:8px;font-size:12px;color:var(--muted)}
.item .l1 .from{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--text)}
.item .subj{font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.item .snip{font-size:12px;color:var(--muted);overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical}
.item .att{font-size:12px;color:var(--accent);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
mark{background:var(--mark);color:inherit;border-radius:2px;padding:0 1px}
#more{padding:8px;text-align:center;flex:none;border-top:1px solid var(--line)}
.viewpane{flex:1;min-width:0;display:flex;flex-direction:column;background:var(--card);border:1px solid var(--line);
border-radius:8px;overflow:hidden}
.empty{margin:auto;color:var(--muted);padding:30px;text-align:center}
.mhead{padding:12px 16px;border-bottom:1px solid var(--line);flex:none;max-height:45%;overflow:auto}
.mhead h2{margin:0 0 6px;font-size:16px;word-break:break-all}
.meta{font-size:12.5px;display:flex;gap:8px}.meta b{flex:none;width:62px;color:var(--muted);font-weight:400}
.meta span{word-break:break-all}
.atts{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px}
.atts a{font-size:12.5px;border:1px solid var(--line);border-radius:6px;padding:2px 8px;text-decoration:none;color:var(--text);background:var(--code)}
.atts a:hover{border-color:var(--accent)}
.vbtn{display:flex;gap:6px;flex-wrap:wrap;margin-top:10px}.vbtn button{font-size:12.5px;padding:3px 9px}
.vbtn button.on{border-color:var(--accent);color:var(--accent)}
.mbody{flex:1;min-height:0;display:flex}
.mbody iframe{flex:1;border:0;background:#fff}
.mbody pre{flex:1;margin:0;padding:14px 16px;overflow:auto;white-space:pre-wrap;word-break:break-word;font:14px/1.6 "Malgun Gothic","맑은 고딕",sans-serif}
/* 공통 */
.log{background:var(--code);border:1px solid var(--line);border-radius:6px;padding:8px 10px;overflow:auto;margin:0;white-space:pre-wrap;word-break:break-all}
.log .err{color:var(--err)}.log .warn{color:var(--warn)}.log .ok{color:var(--ok);font-weight:600}
.stats{display:flex;gap:16px;flex-wrap:wrap;margin:4px 0;font-size:12.5px}
.stats b{font-size:17px;display:block;font-variant-numeric:tabular-nums}
.msg{padding:7px 10px;border-radius:6px;margin:6px 0;border:1px solid var(--line);white-space:pre-wrap}
.msg.ok{border-color:var(--ok);color:var(--ok)}.msg.err{border-color:var(--err);color:var(--err)}.msg.warn{border-color:var(--warn);color:var(--warn)}
.msg .row{margin:6px 0 0}
.tablewrap{max-height:320px;overflow:auto;border:1px solid var(--line);border-radius:6px;margin-top:6px}
table{border-collapse:collapse;width:100%;font-size:12.5px}
th,td{padding:4px 8px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}
th{position:sticky;top:0;background:var(--card);font-weight:600;z-index:1}
td.url{max-width:520px;overflow:hidden;text-overflow:ellipsis}
pre.resp{max-height:320px;overflow:auto;background:var(--code);border:1px solid var(--line);padding:8px 10px;border-radius:6px;white-space:pre-wrap;word-break:break-all;margin:6px 0}
.help h3{margin-top:18px}.help li{margin:4px 0}.help{max-width:940px}
/* 프로젝트 */
#tab-flow.on{display:flex;flex-direction:column;overflow:hidden;padding:0}
.ftool{display:flex;gap:8px;align-items:center;flex-wrap:wrap;padding:8px 14px;background:var(--card);border-bottom:1px solid var(--line);flex:none}
#fsel{max-width:240px}
.fpal{display:flex;gap:6px;align-items:center;flex-wrap:wrap;padding:7px 14px 0;flex:none}
.fpal button{padding:3px 10px;font-size:13px}
.fpal .nowrap{display:inline-flex;gap:6px;white-space:nowrap}
.dot{display:inline-block;width:9px;height:9px;border-radius:5px;margin-right:6px;vertical-align:0}
.ty-request{background:var(--t-request)}.ty-split{background:var(--t-split)}.ty-dedupe{background:var(--t-dedupe)}.ty-save{background:var(--t-save)}.ty-if{background:var(--t-if)}.ty-note{background:var(--t-note)}
.fnode.t-note{background:var(--note)}
.fnote{padding:6px 10px 8px;white-space:pre-wrap;word-break:break-word;max-height:170px;overflow:auto}
.fnoteed{display:block;width:calc(100% - 12px);margin:5px 6px 6px;min-height:84px;font-size:12.5px;box-sizing:border-box}
.fnode.off{opacity:.6;border-style:dashed}
.fnode.off .fsum{text-decoration:line-through}
.foff{cursor:pointer;color:var(--muted);padding:0 2px;flex:none}.foff:hover{color:var(--accent)}.fnode.off .foff{color:var(--err)}
#sessws{margin:4px 0}#sessws summary{cursor:pointer;font-weight:600}
#sesswsbox textarea{width:100%;box-sizing:border-box;font-family:Consolas,monospace;font-size:12px}
.pin.out.p-false{top:44px}
.plab{position:absolute;right:-40px;width:32px;font-size:10.5px;color:var(--muted);pointer-events:none}.plab.pt{top:13px}.plab.pf{top:43px}
.wire.w-true .wp{stroke:var(--ok)}.wire.w-false .wp{stroke:var(--err)}
.fren{cursor:pointer;color:var(--muted);padding:0 2px;flex:none}.fren:hover{color:var(--accent)}
.frename{flex:1;min-width:0;font-size:12.5px;padding:2px 4px}
#fnodemenu{position:absolute;z-index:5;background:var(--card);border:1px solid var(--line);border-radius:8px;
box-shadow:0 4px 16px rgba(0,0,0,.2);padding:4px;display:flex;flex-direction:column;min-width:190px}
#fnodemenu button{text-align:left;border:0;background:none;padding:6px 8px;border-radius:5px}
#fnodemenu button:hover{background:rgba(127,127,127,.15)}
#fctxmenu{position:absolute;z-index:6;background:var(--card);border:1px solid var(--line);border-radius:8px;
box-shadow:0 4px 16px rgba(0,0,0,.2);padding:4px;display:flex;flex-direction:column;min-width:210px}
#fctxmenu button{display:flex;align-items:center;gap:6px;text-align:left;border:0;background:none;padding:5px 8px;border-radius:5px;white-space:nowrap}
#fctxmenu button:hover:not(:disabled){background:rgba(127,127,127,.15)}
#fctxmenu button:disabled{opacity:.45;cursor:default}
#fctxmenu button.danger{color:var(--err)}
#fctxmenu .kbd{margin-left:auto;padding-left:18px;color:var(--muted);font-size:11px}
#fctxmenu hr{border:0;border-top:1px solid var(--line);margin:3px 2px}
#fctxmenu .mhead{padding:2px 8px 4px;max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#flast{margin-left:auto;max-width:48%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#flast.bad{color:var(--err)}
#fmsg{padding:0 14px;flex:none}
#fmsg .msg{margin:6px 0 0}
#fcwrap{flex:1;min-height:0;position:relative;display:flex;flex-direction:column;margin-top:7px}
#fcanvas{flex:1;min-height:0;overflow:auto;position:relative;border-top:1px solid var(--line);
background-color:var(--bg);background-image:radial-gradient(var(--line) 1px,transparent 1px);background-size:20px 20px}
#fworld{position:relative;min-width:100%;min-height:100%}
#fwires{position:absolute;left:0;top:0;width:100%;height:100%;overflow:visible;pointer-events:none}
.wp{fill:none;stroke:var(--muted);stroke-width:2}
.wp.draft{stroke:var(--accent);stroke-dasharray:6 4}
.whit{fill:none;stroke:transparent;stroke-width:16;pointer-events:stroke}
.wire:hover .wp{stroke:var(--accent)}
.wx{pointer-events:all;cursor:pointer;opacity:0}
.wire:hover .wx,.wx:hover{opacity:1}
.wx circle{fill:var(--card);stroke:var(--err);stroke-width:1.5}.wx text{fill:var(--err);font-size:14px;font-weight:700}
.wlabel{fill:var(--accent);font-size:11px;font-weight:600;paint-order:stroke;stroke:var(--bg);stroke-width:3px;stroke-linejoin:round}
.cmpbar{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin:6px 0}
.cmpbar button.on{background:var(--accent-bg);border-color:var(--accent);color:var(--accent)}
.cmp td.st{white-space:nowrap;font-weight:600}.cmp .s-new,.cmp .s-reset{color:var(--accent)}.cmp .s-known,.cmp .s-saved{color:var(--ok)}
.cmp .s-failed{color:var(--err)}.cmp .s-filtered,.cmp .s-dup,.cmp .s-given_up{color:var(--warn)}
select.itempick{max-width:190px}
.fnode{position:absolute;width:214px;background:var(--card);border:1px solid var(--line);border-radius:8px;
box-shadow:0 1px 4px rgba(0,0,0,.12);cursor:grab;user-select:none;font-size:12.5px;touch-action:none}
.fnode:active{cursor:grabbing}
.fnode.sel{outline:2px solid var(--accent);box-shadow:0 0 0 4px var(--accent-bg)}
.fdel{cursor:pointer;color:var(--muted);padding:0 3px;flex:none;font-size:16px;line-height:1}.fdel:hover{color:var(--err)}
#fselrect{position:absolute;border:1px dashed var(--accent);background:rgba(31,79,209,.07);pointer-events:none;z-index:6}
#fcanvas.spacepan,#fcanvas.spacepan .fnode{cursor:grab}#fcanvas.panning,#fcanvas.panning *{cursor:grabbing!important}
#fselinfo{color:var(--accent)}
.fnode .fh{display:flex;gap:6px;align-items:center;padding:0 10px;height:42px;border-bottom:1px solid var(--line)}
.fty{font-size:11px;padding:1px 7px;border-radius:8px;color:#fff;flex:none}
.fh b{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.fid{color:var(--muted);font-size:11px}
.fsum{padding:5px 10px 3px;color:var(--muted);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.fst{padding:0 10px 5px;font-size:11.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--muted)}
.fst.ok{color:var(--ok)}.fst.bad{color:var(--err)}
.pin{position:absolute;top:14px;width:14px;height:14px;border-radius:7px;background:var(--card);border:2px solid var(--muted)}
.pin.in{left:-8px}.pin.out{right:-8px;cursor:crosshair}
.pin.out:hover{border-color:var(--accent);background:var(--accent)}
#fempty{position:absolute;left:50%;top:36px;transform:translateX(-50%);width:min(560px,90%)}
/* 카드: ⏻·✎·×는 마우스를 올렸을 때만(꺼진 노드의 ⏻는 늘). 자리도 비워 제목이 덜 잘리게. 하나만 고르면 아래에 "두 번 눌러 편집" */
.fnode:not(:hover) .fren,.fnode:not(:hover) .fdel,.fnode:not(:hover):not(.off) .foff{display:none}
.fnode.sel::after{content:'두 번 눌러 편집';position:absolute;left:8px;bottom:-19px;font-size:11px;color:var(--accent);background:var(--bg);padding:0 4px;border-radius:4px;pointer-events:none;white-space:nowrap}
.fnode.t-note.sel::after{content:'두 번 눌러 메모 고치기'}
#fnodes.multi .fnode.sel::after{display:none}
.worder{pointer-events:all;cursor:help}.worder circle{fill:var(--card);stroke:var(--accent);stroke-width:1.5}.worder text{fill:var(--accent);font-size:10.5px;font-weight:700}
#fhint{position:absolute;left:10px;bottom:14px;font-size:11px;color:var(--muted);background:var(--bg);padding:1px 6px;border-radius:4px;pointer-events:none;opacity:.92}
#ftodo{position:absolute;right:18px;bottom:16px;max-width:min(400px,62%);background:var(--card);border:1px solid var(--line);border-radius:8px;box-shadow:0 2px 10px rgba(0,0,0,.15);padding:6px 10px;font-size:12px;z-index:4}
#ftodo ol{margin:4px 0 2px;padding-left:20px}#ftodo li{margin:2px 0}#ftodo li.soft{color:var(--muted)}
#ftodo a{cursor:pointer;color:var(--accent);text-decoration:underline}
#ftodo .x{float:right;cursor:pointer;color:var(--muted);margin-left:8px}
#ftodo:not(.open){white-space:nowrap;overflow:hidden;text-overflow:ellipsis}#ftodo .tg{cursor:pointer}
#fbottom{flex:none;height:250px;display:flex;flex-direction:column;border-top:1px solid var(--line);background:var(--card)}
#fbottom.min{height:auto}
#fbottom.min .fbp{display:none}
.fbtabs{display:flex;gap:2px;padding:0 10px;border-bottom:1px solid var(--line);align-items:center;flex:none}
.fbtabs button{border:0;border-bottom:2px solid transparent;border-radius:0;background:none;padding:6px 10px;color:var(--muted)}
.fbtabs button.on{color:var(--accent);border-bottom-color:var(--accent);font-weight:600}
.fbp{flex:1;min-height:0;overflow:auto;padding:6px 14px 10px}
#fb-log{display:flex;flex-direction:column}
#fb-log .log{flex:1;min-height:80px}
#jobmsg .msg{margin:2px 0 4px}
/* 노드 편집 */
#fedback{position:fixed;inset:0;background:rgba(0,0,0,.35);z-index:20}
#fed{position:fixed;inset:2.5% 1.6%;background:var(--card);border:1px solid var(--line);border-radius:10px;z-index:21;
display:flex;flex-direction:column;box-shadow:0 10px 40px rgba(0,0,0,.35)}
.edhead{display:flex;gap:8px;align-items:center;padding:8px 12px;border-bottom:1px solid var(--line);flex-wrap:wrap}
.edhead .fty{font-size:12px}
.edhead .nowrap{display:inline-flex;gap:4px;white-space:nowrap}
.edbar{display:flex;gap:8px;align-items:flex-start;padding:0 12px;flex:none}
.edbar #fedselbtn{margin-top:6px}
#fedflash{flex:1;min-width:0}
.panes{flex:1;min-height:0;display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.15fr) minmax(0,1fr)}
.pane{min-height:0;overflow:auto;padding:0 12px 12px;border-right:1px solid var(--line)}
.pane:last-child{border-right:0}
.phead{position:sticky;top:0;background:var(--card);display:flex;gap:8px;align-items:center;padding:8px 0 6px;z-index:3;flex-wrap:wrap;border-bottom:1px solid var(--line);margin-bottom:6px}
.phead select{max-width:100%}
.pane .lbl{font-size:12px;color:var(--muted);margin:12px 0 3px}
.rl{flex:0 0 70px;color:var(--muted);font-size:12.5px}
.pad{padding:10px 0}
table.slots td{vertical-align:top;white-space:normal}
table.slots td:first-child{max-width:130px;word-break:break-all}
table.slots td.val{max-width:130px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font:12px Consolas,"D2Coding",monospace}
table.slots tr.on td{background:var(--accent-bg)}
.cfg{display:flex;gap:6px;align-items:center;flex-wrap:wrap}
.cfg input{font:12.5px Consolas,"D2Coding",monospace}
.armed{outline:2px solid var(--warn)!important;outline-offset:-1px}
.pv{cursor:pointer;border-radius:3px}
.pv:hover{background:var(--mark)}
.jtree{font:12.5px/1.55 Consolas,"D2Coding",monospace}
.jtree details details,.jtree details .jl{margin-left:14px}
.jtree summary{cursor:pointer}
.jl{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.jk{color:var(--muted)}
.jv.string{color:var(--ok)}.jv.number{color:var(--accent)}.jv.boolean{color:var(--warn)}
.jsum{color:var(--muted)}
.jarr{font:11px "Malgun Gothic",sans-serif;border:1px solid var(--accent);color:var(--accent);border-radius:8px;padding:0 6px;cursor:pointer;margin-left:4px}
.jarr:hover{background:var(--accent);color:#fff}
pre.rawtext{white-space:pre-wrap;word-break:break-all;background:var(--code);border:1px solid var(--line);border-radius:6px;padding:8px;margin:6px 0;font-size:12px;max-height:none}
.vtabs{display:flex;gap:4px;margin:6px 0}
.vtabs button{font-size:12px;padding:2px 9px}
.vtabs button.on{border-color:var(--accent);color:var(--accent)}
.rtop{font-size:12.5px}
.rtop .url{color:var(--muted);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.cand{font-size:12px;padding:2px 8px;margin:2px 4px 2px 0}
.cand.on{border-color:var(--accent);color:var(--accent)}
.wspick{margin-top:6px}.wspick select{max-width:100%;margin:2px 0}.wspick td{vertical-align:middle}
.kb{display:flex;flex-wrap:wrap;align-items:center;gap:4px;padding:6px;border:1px solid var(--line);border-radius:6px;background:var(--code);margin:2px 0 6px}
.kbpart{display:inline-flex;align-items:center;border:1px solid var(--t-dedupe);border-radius:6px;background:var(--card)}
.kbpart select{border:0;max-width:220px;padding:3px 4px}
.kbx{border:0;padding:2px 7px;color:var(--muted);background:none}.kbx:hover{color:var(--err)}
input.kblit{padding:3px 4px;font-family:Consolas,monospace;text-align:center;width:auto}
.kbadd{max-width:220px;color:var(--accent)}
.kbprev td{font-family:Consolas,monospace}.kbprev td:first-child{width:46px}
.kbadv{margin-top:8px}.kbadv summary{cursor:pointer}
.itbl td,.itbl th{max-width:220px;overflow:hidden;text-overflow:ellipsis}
.itbl tr.picked td{background:var(--mark)}.itbl td.nowrap{white-space:nowrap}
button.rowtry{padding:0 5px;font-size:11px;line-height:16px}
.rownav{display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin:4px 0}
.filebox{border:1px solid var(--line);border-radius:6px;padding:10px;margin:6px 0;background:var(--code)}
.kv td:first-child{color:var(--muted);width:90px}
.kv td{white-space:normal;word-break:break-all}
@media (max-width:1100px){.panes{grid-template-columns:1fr;grid-auto-rows:max-content;overflow:auto}.pane{min-height:auto;overflow:visible;border-right:0;border-bottom:1px solid var(--line)}
.phead{position:static}#fed{inset:1%}}
</style>
</head>
<body>
<header>
  <h1>EML 보관함</h1>
  <nav id="tabs">
    <button data-tab="search" class="on">검색</button>
    <button data-tab="flow">프로젝트</button>
    <button data-tab="help">도움말</button>
  </nav>
  <div id="chips"></div>
</header>
<main>

<section id="tab-search" class="tab on">
  <form id="sform" class="sbar">
    <input id="q" type="search" placeholder="검색어 — 제목·본문·보낸사람·받는사람·첨부파일명 전체에서 찾습니다" autocomplete="off">
    <button class="pri" type="submit">검색</button>
    <button type="button" id="advbtn">상세 조건</button>
  </form>
  <div id="adv" class="adv hide">
    <label>제목 <input id="f_subject"></label>
    <label>본문 <input id="f_body"></label>
    <label>보낸사람 <input id="f_from" placeholder="이름 또는 주소"></label>
    <label>받는사람·참조 <input id="f_to" placeholder="이름 또는 주소"></label>
    <label>첨부파일명 <input id="f_attach" placeholder="예: 보고서 또는 xlsx"></label>
    <label>편지함 <select id="f_folder"><option value="">전체</option></select></label>
    <label>기간 <span class="row"><input id="f_d1" type="date"> ~ <input id="f_d2" type="date"></span></label>
    <label class="chk"><input id="f_has" type="checkbox"> 첨부 있는 메일만</label>
    <label class="chk"><input id="f_exact" type="checkbox"> 단어 중간도 검색(느림)</label>
    <label class="chk"><input id="f_asc" type="checkbox"> 오래된 순으로</label>
    <div class="row"><button type="button" id="resetbtn">조건 지우기</button></div>
  </div>
  <div class="split">
    <div class="listpane">
      <div id="rinfo" class="muted">&nbsp;</div>
      <div id="results"></div>
      <div id="more" class="hide"><button id="morebtn">더 보기</button></div>
    </div>
    <div class="viewpane" id="view"><div class="empty">왼쪽에서 메일을 고르면 여기에 내용이 보입니다.</div></div>
  </div>
</section>

<section id="tab-flow" class="tab">
  <div class="ftool">
    <select id="fsel" title="프로젝트 고르기"></select>
    <input id="fname" placeholder="이 프로젝트 이름" style="width:170px" title="지금 연 프로젝트의 이름입니다. 고치면 바로 바뀝니다(명령줄 run 뒤에 이 이름을 씁니다)">
    <button id="fnew">새 프로젝트</button>
    <button id="fcopy" title="이 프로젝트를 복제합니다. 복제본은 수집 이력을 따로 관리합니다">복제</button>
    <button id="fdel" title="프로젝트 파일을 flows\_deleted 폴더로 옮깁니다">프로젝트 삭제</button>
    <span class="sep"></span>
    <button id="frun" class="pri" title="프로젝트를 실행해 수집한 항목을 보관함에 저장합니다">▶ 실행</button>
    <select id="fmode" title="실행 방식 — 신규만 수집: 이미 수집한 것만 나오면 앞쪽 페이지에서 멈춤 · 전체 확인 후 수집: 목록을 끝까지 봄 · 미수집 대조: 다운로드하지 않고 미수집만 셈">
      <option value="quick">신규만 수집</option>
      <option value="full">전체 확인 후 수집</option>
      <option value="count">미수집 대조</option>
    </select>
    <label class="small" title="이번 실행에서 신규로 이만큼 수집하면 멈춤 (0 = 제한 없음)">최대 수집 건수 <input id="fmax" type="number" min="0" value="0" style="width:62px"></label>
    <button id="fstop" disabled>중지</button>
    <span id="frunning" class="chip ok hide">● 실행 중</span>
    <span class="sep"></span>
    <label class="chk" title="이 프로그램이 켜져 있는 동안 정해 둔 간격으로 '신규만 수집'을 실행합니다"><input type="checkbox" id="fsched"> 프로그램 실행 중 예약</label>
    <input id="fevery" type="number" min="1" value="60" style="width:56px" title="실행 간격"><select id="funit" title="간격 단위"><option value="min">분</option><option value="hour">시간</option><option value="day">일</option></select><span class="small">마다</span>
    <input id="fat" type="time" value="09:00" class="hide" title="일 단위일 때 실행 시각">
    <span id="fnext" class="small muted"></span>
    <span id="fsaved" class="small muted" style="margin-left:auto"></span>
  </div>
  <div class="fpal">
    <span class="small muted">노드 추가</span>
    <button data-add="request" title="Burp에서 복사한 요청 원문을 그대로 보냄"><span class="dot ty-request"></span>HTTP 요청</button>
    <button data-add="split" title="응답(JSON 배열·HTML)에서 항목을 하나씩 꺼내 다음 노드로 보냅니다 (n8n의 Split Out)"><span class="dot ty-split"></span>항목 추출</button>
    <button data-add="dedupe" title="키로 수집 이력과 대조해 이미 수집한 항목을 빼고 신규만 넘깁니다(저장되면 수집 이력에 남김)"><span class="dot ty-dedupe"></span>중복 제거</button>
    <button data-add="if" title="조건에 따라 항목을 참/거짓 두 갈래로 보내기"><span class="dot ty-if"></span>조건 분기</button>
    <button data-add="save" title="대상 응답을 보관함에 저장하고 색인합니다(메일 원문이면 eml, 아니면 파일)"><span class="dot ty-save"></span>저장</button>
    <button data-add="note" title="캔버스에 설명을 적어 두는 메모(선으로 잇지 않고 실행하지 않음)"><span class="dot ty-note"></span>메모</button>
    <span class="sep"></span>
    <span class="nowrap"><button id="fundo" title="실행 취소 (Ctrl+Z) — 노드·연결·설정 바꾼 것을 한 단계씩 되돌립니다" disabled>↶ 실행 취소</button>
    <button id="fredo" title="다시 실행 (Ctrl+Y)" disabled>↷</button></span>
    <span id="fselinfo" class="small hide"></span><button id="fseldel" class="hide" title="선택한 노드를 지웁니다 (Delete)">선택 삭제</button>
    <span class="sep"></span>
    <button id="ftestall" title="모든 노드를 테스트합니다. 실제 서버에 요청을 보내되 첫 페이지·첫 항목만, 보관함에는 저장하지 않습니다">모든 노드 테스트</button>
    <span id="flast" class="small muted"></span>
  </div>
  <div id="fmsg"></div>
  <div id="fcwrap"><div id="fcanvas">
    <div id="fworld">
      <svg id="fwires" xmlns="http://www.w3.org/2000/svg"></svg>
      <div id="fnodes"></div>
    </div>
    <div id="fempty" class="hide">
      <div class="card">
        <div id="femptystart">
          <h3>빈 프로젝트입니다</h3>
          <p>HTTP 요청 노드에 Burp에서 복사한 요청 원문을 붙여 넣고, 이전 노드의 응답에서 값을 골라 다음 요청에 연결합니다.</p>
          <div class="row"><button class="pri" id="fstartreq">+ HTTP 요청으로 시작</button><button id="ftpl">메일 수집 템플릿</button></div>
          <p class="small muted">메일 수집 템플릿: 목록 조회 → 항목 추출 → 중복 제거 → 메일 다운로드 → 저장. 만든 뒤 오른쪽 아래 "남은 할 일"(요청 원문 둘, 항목 배열, 키, 메일 번호 연결, 페이지 넘기기)을 위에서부터 채우세요.</p>
        </div>
        <div id="femptynew">
          <h3>프로젝트가 없습니다</h3>
          <p>프로젝트는 HTTP 요청과 값 추출을 노드로 연결한 작업입니다. 이름을 붙여 저장하고, 직접 실행하거나 예약 실행합니다.</p>
          <div class="row"><button class="pri" id="fnew2">새 프로젝트 만들기</button></div>
        </div>
      </div>
    </div>
  </div>
  <div id="fhint" class="hide">두 번 누르기: 편집 · 빈 곳 끌기: 여러 개 고르기 · Space+끌기: 화면 이동 · 우클릭: 메뉴</div>
  <div id="ftodo" class="hide"></div>
  </div>
  <div id="fbottom">
    <div class="fbtabs" id="fbtabs">
      <button data-b="log" class="on">실행 로그</button>
      <button data-b="sess">세션</button>
      <button data-b="http">HTTP 설정</button>
      <button data-b="task">윈도우 작업 스케줄러</button>
      <button data-b="err" title="모든 프로젝트의 실패 항목">실패 항목(전체)</button>
      <button data-b="ver">이전 버전</button>
      <button data-b="vault" title="모든 프로젝트가 함께 쓰는 보관함">보관함 관리(전체)</button>
      <span style="flex:1"></span>
      <button id="fbmin" title="하단 패널 접기/펼치기">접기</button>
    </div>
    <div class="fbp" id="fb-log"><div id="jobmsg"></div><div id="jobstats" class="stats"></div><pre id="synclog" class="log"></pre></div>
    <div class="fbp hide" id="fb-sess">
      <div id="sesslist"></div>
      <div class="row">
        <select id="sesshost" title="어느 서버의 세션인지"></select>
        <label class="chk" title="윈도우 계정으로 암호화해 보관함 폴더의 flows 안에 둡니다. 화면 없이 실행할 때(작업 스케줄러)도 사용합니다"><input type="checkbox" id="sessremember"> 이 PC에 저장(암호화)</label>
        <button id="sessclear">세션 삭제</button>
        <button id="sessenv" title="지금 세션의 쿠키(와 인증 헤더)를 보관함 폴더의 .env 파일에 글자 그대로 적습니다. 다음에 켤 때 그 값을 다시 씁니다">.env에 적기</button>
      </div>
      <div id="sessenvinfo" class="small"></div>
      <details id="sessws"><summary>웹소켓에서 로그인 쿠키 받기 (PC의 SSO 에이전트) <span id="sesswsstate" class="small muted"></span></summary><div id="sesswsbox"></div></details>
      <textarea id="sesstext" rows="3" placeholder="로그인이 풀렸으면 브라우저에서 다시 로그인한 뒤, Burp에서 그 서버로 간 요청 하나를 골라 Request 원문 전체를 붙여 넣으세요. Cookie 줄이나 Copy as cURL도 됩니다."></textarea>
      <div class="row"><button id="sessapply" class="pri">세션 적용</button>
        <span class="small muted">요청 노드에 쿠키가 포함된 원문을 붙여 넣으면 자동으로 이 세션으로 옮기고, 프로젝트 파일에는 쿠키를 남기지 않습니다.</span></div>
      <div id="sessmsg"></div>
    </div>
    <div class="fbp hide" id="fb-http"><div id="fhttp"></div></div>
    <div class="fbp hide" id="fb-task">
      <p style="margin:4px 0">프로그램을 꺼 둔 상태에서도 예약 실행되게 하려면 아래 명령을 명령 프롬프트(cmd)에 붙여 넣으세요. 간격은 위 "예약 실행" 설정을 따릅니다.</p>
      <pre id="ftask" class="resp"></pre>
      <div class="row"><button id="ftaskcopy">복사</button><span id="ftaskmsg"></span></div>
      <p class="small muted">로그인이 필요한 프로젝트는 "세션" 탭에서 "이 PC에 저장"을 켜 두어야 화면 없이도 실행됩니다. 화면의 "예약 실행"과 함께 켜면 두 번씩 돌 수 있으니 하나만 사용하세요(동시에 겹치지는 않고, 겹치는 쪽은 건너뜁니다).
        작업을 지우려면 <code>schtasks /Delete /TN "작업 이름" /F</code>.</p>
    </div>
    <div class="fbp hide" id="fb-ver"><div id="verlist" class="muted">프로젝트를 고르면 이전 버전이 보입니다.</div></div>
    <div class="fbp hide" id="fb-err">
      <div id="errlist" class="muted">없음</div>
      <div class="row"><button id="retryerr">모든 프로젝트의 실패 항목 재시도 허용</button>
        <span class="small muted">같은 항목이 5회 실패하면 제외합니다(연결 끊김·5xx·429는 3번에 1회로 셈). 이 버튼을 누르면 다음 실행 때 다시 시도합니다.</span></div>
    </div>
    <div class="fbp hide" id="fb-vault">
      <div>저장 위치 <code id="datadir"></code></div>
      <div class="row"><input id="importpath" style="flex:1" placeholder="이미 받아 둔 eml이 있는 폴더 경로 (예: D:\메일백업)"><button id="importbtn">eml 가져오기</button></div>
      <div class="row"><button id="reindexbtn">색인 재생성</button><span class="muted small">eml·파일을 다시 읽어 검색 색인을 새로 만듭니다.</span></div>
    </div>
  </div>
</section>

<section id="tab-help" class="tab">
 <div class="card help">
  <h3 style="margin-top:0">프로젝트: HTTP 요청을 노드로 연결해 자동 수집</h3>
  <p>프로젝트는 <b>노드</b>를 선으로 연결한 작업입니다. 이전 노드가 내보낸 항목마다 다음 노드가 한 번씩 실행됩니다.
  이름을 붙여 저장해 두고, 직접 실행하거나 예약 실행합니다. 메일이 아닌 일반 웹사이트(게시판 목록 → 게시글, 상품 목록 → 상품 JSON 등)에도 사용할 수 있습니다.</p>
  <ul>
    <li><b>HTTP 요청</b> — Burp에서 복사한 요청 원문을 그대로 보냅니다. 바뀌어야 하는 파라미터(페이지 번호, 메일 번호 등)만 설정합니다.</li>
    <li><b>항목 추출</b> — 이전 요청의 응답(JSON 배열, 또는 HTML 원문에서 정규식으로 추출한 값)을 항목 여러 개로 나눕니다.</li>
    <li><b>중복 제거</b> — 키(메일 번호 등)로 이미 수집한 항목을 제외하고 신규 항목만 통과시킵니다.</li>
    <li><b>조건 분기</b> — 값을 비교해 항목을 <b>참</b>/<b>거짓</b> 두 출력으로 나눕니다(예: 첨부가 있는 메일만 다운로드). 한쪽 출력만 연결해 두면 필터처럼 쓸 수 있습니다.</li>
    <li><b>저장</b> — 이전 요청의 응답을 보관함에 저장합니다. 메일 원문이면 eml로 저장하고 제목·보낸사람·받는사람·본문·첨부파일명을 색인하며, 아니면 파일로 저장합니다.
      메일을 모으는 프로젝트는 저장 형식을 <b>메일 원문(eml)만</b>으로 두세요(템플릿의 기본). "자동"이면 eml 대신 온 오류 화면도 수집한 것으로 기록됩니다.
      메일 원문을 JSON에 담아 주는 웹메일(<code>{"data":{"content":"base64…"}}</code>)이면 그 안에서 꺼내 eml로 저장합니다(테스트 출력의 "꺼낸 곳").</li>
    <li><b>메모</b> — 캔버스에 설명을 적어 둡니다. 선으로 잇지 않고 실행하지 않습니다.</li>
    <li class="muted">예전 이름: 항목 추출 = 목록 분할, 중복 제거 = 신규 필터, 저장 = 보관함 저장. 실행 방식은 전체 스캔 → 전체 확인 후 수집, 미수집 건수만 확인 → 미수집 대조.</li>
  </ul>
  <h3>메일함 전체를 수집하고 이후 신규 메일만 받기</h3>
  <ol>
    <li>Burp를 켠 채 웹메일에서 편지함 목록을 열고, 메일 하나의 "eml 저장(원문 다운로드)"을 누릅니다.</li>
    <li><b>프로젝트</b> 탭에서 <b>새 프로젝트</b>(이름을 묻습니다) → <b>메일 수집 템플릿</b>. 노드 다섯 개가 연결된 상태로 만들어집니다. 캔버스 오른쪽 아래 <b>남은 할 일</b>에 아직 채울 것이 나옵니다. 도구줄의 이름 칸은 지금 연 프로젝트의 이름이라, 거기서 고치면 그 프로젝트 이름이 바뀝니다.</li>
    <li><b>목록 조회</b> 노드를 두 번 눌러 목록 요청 원문(Burp Request 창에서 Ctrl+A, Ctrl+C)을 붙여 넣습니다. 파라미터마다 용도(페이지 번호, 편지함 등)를 자동 인식하고, 쿠키는 이 프로젝트의 세션으로 옮깁니다.</li>
    <li><b>항목 추출</b> 노드를 열고 <b>이전 노드까지 테스트</b>. 왼쪽에 목록 응답이 보이면 메일 배열의 <b>항목마다</b>를 누르거나, "필드 이름으로 찾기"에 <code>메일 키는 mailSN</code>처럼 적습니다. 정하면 그 자리에서 분할을 테스트하고, 중복 제거의 키를 채우고, 뒤쪽 다운로드 요청의 메일 번호를 항목 값에 연결합니다.
      목록 응답에 전체 메일 수(<code>totalCount</code> 등)로 보이는 값이 하나뿐이면 "전체 개수" 칸도 채우고, 목록이 최신 메일부터인지 오래된 메일부터인지도 알려 줍니다.</li>
    <li><b>중복 제거</b> 노드에서 키를 고릅니다. <b>추천</b> 버튼을 누르거나 <b>+ 값 고르기</b> 목록에서 이전 노드가 넘겨 준 값(예시와 "항목마다 다름"이 붙음)을 고르면 되고, <code>{{…}}</code>를 직접 적을 필요는 없습니다.
      이전 노드를 아직 테스트하지 않았으면 편집 창을 열 때 테스트해 값을 보여 줍니다. <b>미리 보기</b>에서 항목마다 키가 다른지 확인하세요.</li>
    <li><b>메일 다운로드</b> 노드에 eml 저장 요청 원문을 붙여 넣습니다. 항목 추출을 먼저 알아서 테스트한 뒤, 원문의 메일 번호가 항목의 값과 같은 것을 찾아 <code>{{n2:mailSN}}</code>처럼 연결합니다.
      연결되지 않은 칸은 파라미터 표의 <b>이전 노드 값 ▾</b>에서 고르거나 <b>넣기: {{…}}</b> 제안 버튼을 누릅니다. 캔버스의 선 위에 연결된 필드 이름이 보입니다.</li>
    <li><b>저장</b> 노드에서 <b>▶ 이 노드까지 테스트</b> — 제목·보낸사람이 맞게 보이면 됩니다(테스트는 보관함에 저장하지 않습니다).
      "항목이 달라도 똑같은 요청을 보냅니다"가 나오면 메일 번호가 항목 값에 연결되지 않은 것이고, "서로 다른 항목인데 키가 같습니다"가 나오면 중복 제거의 키를 고쳐야 합니다.</li>
    <li>위의 <b>▶ 실행</b>. 처음에는 "전체 확인 후 수집", 그다음부터는 "신규만 수집". 실행 중 서로 다른 메일 세 개가 연달아 똑같은 내용을 받으면 연결이 잘못된 것으로 보고 멈춥니다(그 항목은 수집됨으로 기록하지 않음).</li>
    <li><b>중복 제거</b> 노드를 열면 오른쪽에 <b>수집 이력 대조</b> 표가 나옵니다. <b>▶ 미수집 대조 (다운로드 안 함)</b>로 메일마다 수집됨/미수집을 보고,
      잘못 수집됨으로 기록된 메일은 체크해 <b>재수집 대상으로 표시</b> — 다음 실행이 전체 확인 후 수집으로 돌며 다시 받습니다(보관함의 파일은 그대로).
      항목 추출의 <b>전체 개수</b>를 정해 두면, 끝까지 본 실행(전체 확인 후 수집·미수집 대조)이 끝날 때 목록에서 본 수와 견줘 "전체 개수는 35인데 목록에서 30개만 봤습니다"처럼 빠진 페이지를 알려 줍니다(편지함마다).</li>
    <li>수집한 메일은 <b>검색</b> 탭에서 제목·본문·보낸사람·받는사람·첨부파일명으로 찾고 바로 열어 봅니다.</li>
  </ol>
  <h3>이전 노드의 값을 연결하는 법</h3>
  <ul>
    <li>노드를 <b>두 번 누르면</b>(또는 고른 채 Enter) 편집 창이 열립니다. 한 번 누르면 고르기만 합니다(고른 카드 아래 "두 번 눌러 편집"). 편집 창 맨 위 <b>← 이전</b>·<b>다음 →</b>으로 이웃 노드로 옮깁니다. 왼쪽 <b>입력</b>은 이전 노드를 테스트한 결과, 가운데는 <b>설정</b>, 오른쪽 <b>출력</b>은 이 노드의 결과입니다.</li>
    <li>가운데의 입력 칸을 한 번 누른 뒤(주황 테두리) 왼쪽에서 값을 누르면 <code>{{노드:경로}}</code>가 들어갑니다. 입력 칸을 고르지 않았으면 어느 파라미터에 넣을지 물어봅니다.</li>
    <li>배열 안의 값을 누르면 "항목마다"(사이에 항목 추출을 넣어 항목마다 요청) 또는 "이 값 하나만"을 고릅니다.</li>
    <li>응답은 <b>JSON</b>·<b>원문</b>·<b>헤더·요청값</b> 보기로 나뉩니다. JSON은 HTTP 헤더를 뺀 본문만 읽으며, <code>)]}'</code> 같은 앞머리나 JSONP 감싸기, Content-Type이 JSON이 아닌 응답도 자동으로 처리합니다.</li>
    <li>HTML처럼 JSON이 아닌 응답은 "원문" 보기에서 값을 마우스로 선택하고 위의 <b>선택한 텍스트 사용</b>을 누릅니다. 그 값을 추출하는 정규식을 만들어 줍니다.</li>
    <li>참조 형식: <code>{{n2:mailKey}}</code> 항목의 필드 · <code>{{n1:json:data.token}}</code> 응답 JSON 값 · <code>{{n1:header:X-Token}}</code> 응답 헤더 ·
      <code>{{n1:cookie:SID}}</code> 응답이 설정한 쿠키 · <code>{{n1:slot:파라미터}}</code> 그 요청에 넣은 값 · <code>{{n1:label:파라미터}}</code> "값마다 반복"에 적은 이름 ·
      <code>{{n1:status}}</code> 응답 코드 · <code>{{n1:body}}</code> 응답 원문 전체 · <code>{{flow}}</code> 프로젝트 이름 · <code>{{date}}</code> 오늘 · <code>{{date-7d}}</code> 7일 전(d 일·w 주·h 시간) · <code>{{date:%Y%m%d}}</code> 형식 지정(%Y %y %m %d %H %M %S) · <code>{{now_ms}}</code> 현재 시각.</li>
    <li><b>필터</b> — 참조 뒤에 <code>|필터</code>를 붙여 값을 가공합니다(왼쪽부터 차례로):
      <code>|re:정규식</code> 괄호 안을 꺼냄(예: <code>{{n1:body|re:name="_csrf" value="([^"]+)"}}</code> 페이지에 숨은 토큰) ·
      <code>|replace:옛:새</code> 바꾸기(새 글자를 비우면 지우기) · <code>|unurl</code> <code>|url</code> URL 인코딩 풀기/하기 · <code>|unb64</code> <code>|b64</code> base64 풀기/하기 ·
      <code>|unhtml</code> HTML 글자 풀기 · <code>|xml</code> XML 본문에 넣을 글자로 · <code>|json:경로</code> JSON 글자 안의 값 · <code>|trim</code> <code>|lower</code> <code>|upper</code> · <code>|default:값</code> 비었을 때 쓸 값.
      정규식 안에 짝이 맞는 <code>{</code> <code>}</code>는 써도 됩니다(<code>|re:(\d{4})</code>). 하나만 쓰려면 <code>\{</code>.</li>
    <li>"원문" 보기에서 값을 골라 <b>선택한 텍스트 사용</b>을 누르면 고른 자리의 앞뒤로 정규식을 만들고, <b>값 하나만</b>(<code>|re:</code> 필터로 꺼냄) 또는 <b>항목마다</b>(정규식 항목 추출을 사이에 넣음)를 고릅니다.</li>
    <li><b>다음 페이지 값(커서)</b> — 응답에 다음 페이지 값이 오는 목록이면 그 파라미터를 "다음 페이지 값 (커서·토큰)"으로 두고 <b>다음 값 위치</b>(예: <code>json:paging.next</code>)를 적습니다. 값이 비면 목록 끝입니다. <b>이 요청 전 대기</b>(요청 노드 설정 맨 아래)는 그 노드가 요청할 때마다 먼저 쉬는 초입니다.</li>
    <li><b>요청 원문에 직접 적기</b> — 요청 원문의 주소와 본문(XML 등)에 <code>{{n2:mailId}}</code>처럼 적어도 보낼 때마다 채웁니다.
      <code>GET {{n2:downloadUrl}} HTTP/1.1</code>처럼 주소 전체를 이전 노드의 값으로 할 수도 있습니다.</li>
  </ul>
  <h3>노드 다루기</h3>
  <ul>
    <li><b>노드 추가</b>: 위 팔레트의 버튼을 누르거나, 노드 오른쪽의 출력 핀(동그라미)을 <b>클릭</b>하거나 빈 곳으로 <b>끌어다 놓으면</b> 노드 종류 메뉴가 나오고, 고른 노드가 그 자리에 연결된 채 만들어집니다.</li>
    <li><b>연결</b>: 출력 핀을 끌어 다른 노드에 놓습니다. 노드마다 들어오는 선은 하나이고, 나가는 선은 여러 개여도 됩니다. 갈래가 여럿이면 위에 있는 노드부터(같은 높이면 왼쪽부터) 실행하고, 그 순번을 선 끝 동그라미에 적습니다.</li>
    <li><b>조건 분기</b> 노드는 출력 핀이 <b>참</b>(위, 초록 선)과 <b>거짓</b>(아래, 빨간 선) 두 개입니다. 편집 창에서 검사할 값·조건(같음, 포함, 정규식 일치, 비어 있음, 보다 큼 등)·비교 값을 정합니다.
      중복 제거 뒤에서 분기로 버려진 항목은 <b>분기 제외</b>로 기록돼 "신규만 수집"은 다시 보지 않고, "전체 확인 후 수집"은 조건을 다시 따집니다. 조건을 바꿨으면 전체 확인 후 수집을 한 번 돌리세요.
      참조한 필드가 항목에 아예 없으면(이름 오타 등) 테스트에서 알려 주고, 실행은 처음 3개 항목 모두에서 못 찾으면 멈춥니다(모두 거짓 쪽으로 가 분기 제외로 기록되지 않게). 항목에 따라 없을 수 있는 값이면 <code>{{n2:flag|default:}}</code>처럼 default 필터를 붙이세요.</li>
    <li><b>이름 바꾸기</b>: 노드 제목 옆 ✎를 누르거나, 노드를 고른 채 F2, 또는 편집 창 위의 이름 칸에서 바꿉니다. 이름을 바꿔도 <code>{{n2:…}}</code> 참조는 그대로 유지됩니다.</li>
    <li>선 가운데에 마우스를 올리면 나오는 ×로 연결을 끊습니다. 노드는 카드 오른쪽 위 <b>×</b>나 Delete 키로 삭제합니다. 다음 노드가 그 값을 참조하고 있으면 미리 알려 주고, 알림 줄의 <b>실행 취소</b>로 바로 되살립니다.</li>
    <li><b>실행 취소·다시 실행</b>: 도구줄의 <b>↶ 실행 취소</b>·<b>↷</b>, 또는 입력 칸 밖에서 Ctrl+Z / Ctrl+Y(Ctrl+Shift+Z). 노드·연결·설정 바꾼 것을 한 단계씩 되돌립니다(열어 둔 프로젝트에 대해서만, 메모리에만 기록).</li>
    <li>앞쪽에 없는 노드나 지운 노드를 참조하는 노드에는 빨간 <b>⚠ 참조 끊김</b>이 붙고, 고칠 때까지 그 노드가 들어가는 테스트·실행은 하지 않습니다.</li>
    <li><b>노드 끄기</b>: 노드 제목 옆 ⏻ 또는 편집 창의 <b>노드 끄기</b>. 꺼 둔 노드는 하는 일 없이 항목을 그대로 다음 노드로 넘깁니다(조건 분기는 모두 참 쪽으로). 켜진 노드가 꺼 둔 노드의 값을 쓰면 테스트·실행하지 않고 알려 줍니다.</li>
    <li><b>메모</b>: 팔레트의 <b>메모</b>로 설명을 적어 둡니다. 메모를 두 번 누르면 고치고, 바깥을 누르면 저장됩니다. 오른쪽 위 ×로 지웁니다.</li>
    <li><b>여러 개 고르기</b>: 빈 곳을 끌면 사각형에 걸친 노드를 고릅니다(Shift를 누른 채 끌면 더하기). Ctrl·Shift를 누른 채 누르면 하나씩 넣고 빼고, Ctrl+A는 모두 고릅니다.
      고른 노드를 끌면 함께 옮겨지고, Delete나 위의 <b>삭제</b>로 함께 지웁니다. Esc는 고른 것을 풉니다.
      <b>화면 이동</b>은 Space를 누른 채 끌거나 마우스 가운데 버튼으로 끕니다.</li>
    <li><b>우클릭 메뉴</b>: 노드·메모·여러 개 고른 것·선·빈 곳에서 오른쪽 버튼을 누르면 그 자리에서 쓸 일이 나옵니다.
      노드는 편집·테스트·다음에 추가·끄기·이름·복제·복사·삭제, 선은 사이에 노드 끼워 넣기·참↔거짓 바꾸기·연결 끊기, 빈 곳은 여기에 붙여넣기·여기에 노드 추가입니다.
      글 칸에서는 브라우저 기본 메뉴가 그대로 나옵니다.</li>
    <li><b>복사·붙여넣기·복제</b>: Ctrl+C·Ctrl+V·Ctrl+D. 다른 프로젝트에도 붙일 수 있습니다. 함께 복사한 노드끼리의 참조·선은 새 번호로 바뀌고,
      묶음 밖 노드를 가리키는 참조는 그대로 남아 빨간 표시로 알려 줍니다. 다른 프로젝트에서 붙였으면 같은 번호가 다른 노드일 수 있어 <b>⚠ 참조 확인 필요</b>로 실행을 막고, 편집 창의 "맞음"이나 참조를 고치면 풀립니다. 노드 복사는 이 화면 안에서만 하고 Windows 클립보드는 건드리지 않습니다(글자를 골라 둔 채 누른 Ctrl+C는 글자 복사).</li>
    <li><b>지울 때 다시 잇기</b>: 가운데 노드를 지우면 이전 노드와 다음 노드를 다시 이어 줍니다. 참·거짓이 모두 이어진 조건 분기나 서로 떨어진 노드를 함께 지울 때는 잇지 않고 알려 줍니다.
      저장·항목 추출이 쓰던 HTTP 요청을 지우면 다른 요청의 응답으로 바뀌지 않게 <b>⚠ 참조 끊김</b>으로 막습니다. 편집 창의 "대상 응답"에서 다시 고르세요.</li>
    <li>변경 사항은 자동 저장됩니다(위 오른쪽 "저장됨"). 프로젝트 파일은 보관함 폴더의 <code>flows</code>에 있고, 삭제한 프로젝트는 <code>flows\_deleted</code>로 옮겨 둡니다.</li>
    <li><b>이전 버전</b>: 아래 <b>이전 버전</b> 탭에 저장하기 전 모양이 10분에 한 번, 최근 30개까지 남습니다. <b>이 버전으로 복원</b>을 누르면 그 모양으로 돌아가고(지금 모양도 남김), 프로그램을 다시 켜도 남아 있습니다. 수집 이력은 그대로 이어 갑니다.</li>
    <li>같은 프로젝트를 창 두 개에서 고치면 나중 창은 덮어쓰지 않고 <b>저장 못 함 — 다른 창에서 바뀜</b>으로 멈춥니다. 알림 줄에서 "저장본 불러오기" 또는 "이 창 내용으로 덮어쓰기"(그쪽 모양은 이전 버전에 남음)를 고릅니다.
      저장이 안 된 동안(충돌·저장 실패)에는 실행·복제를 하지 않습니다. 도구줄의 빨간 "저장 못 함"을 누르면 해결 단추가 다시 나옵니다.</li>
  </ul>
  <h3>예약 실행</h3>
  <ul>
    <li><b>프로그램 실행 중 예약</b>을 켜고 간격과 단위(<b>분</b>·<b>시간</b>·<b>일</b>)를 정하면, 이 프로그램이 켜져 있는 동안 그 간격으로 "신규만 수집"을 실행합니다. 일 단위는 실행 시각(예: 매일 09:30)도 정합니다.
      그때 그 프로젝트를 고치는 중이면(저장한 지 1분 안) 고치기를 멈추고 1분이 지난 뒤에 돌립니다.</li>
    <li>프로그램을 꺼 둬도 실행되게 하려면 아래 <b>윈도우 작업 스케줄러</b> 탭의 명령을 cmd에 붙여 넣습니다(이때 화면의 예약 실행은 끄세요). 분·시간·일 단위가 그대로 반영됩니다.
      명령줄로 한 번 실행하려면 <code>python emlvault.py run 프로젝트이름</code> (<code>--full</code> 전체 확인 후 수집, <code>--count</code> 미수집 대조, <code>--max N</code>, <code>--force</code> 방금 고쳤어도 기다리지 않음).</li>
    <li>로그인이 필요한 사이트면 <b>세션</b> 탭에서 "이 PC에 저장(암호화)"을 켜 두거나 쿠키를 <code>.env</code>에 적어 두어야(아래 "자주 겪는 문제") 화면 없이도 실행됩니다. 수집하는 동안 서버가 갱신한 쿠키도 저장합니다.</li>
    <li>한 보관함에서는 실행이 한 번에 하나만 돕니다. 화면·작업 스케줄러·명령줄 어디서든 이미 돌고 있으면 나중 것은 <b>건너뜀</b>으로 끝납니다(명령줄 종료 값 4).</li>
    <li>실행이 끝까지 제대로 끝나지 않았으면(못 본 목록 페이지, 실패 항목, 최대 N에 닿음, 중지·세션 만료·오류, 창을 닫아 끊김) 다음 "신규만 수집"을 자동으로 <b>전체 확인 후 수집</b>으로 돌려 빠진 것을 채웁니다.</li>
    <li>"신규만 수집"은 목록이 최신 메일부터 나올 때만 앞쪽 페이지에서 멈춥니다. 목록 첫 페이지의 날짜·번호로 순서를 보고, <b>오래된 메일부터</b>이거나 섞여 있거나 순서를 알아보지 못하면(날짜·번호 필드 없음) "신규만 수집"이어도 그 목록은 끝까지 봅니다(실행 로그에 적힘).
      판단이 틀리거나 최신 메일부터인데 알아보지 못했으면 목록 요청 노드의 "페이지 넘기기 → 목록 순서"에서 정합니다.</li>
    <li>둘째 페이지부터 404 같은 4xx가 오면, 앞 페이지가 덜 찼을 때만 목록 끝으로 봅니다. 꽉 찬 페이지 다음의 4xx는 끝인지 오류인지 몰라 확인 필요로 둡니다. 마지막 페이지 다음을 늘 4xx로 답하는 서버면 "페이지 넘기기 → 마지막 페이지 다음은 4xx 오류"를 켜세요.</li>
    <li>최근 실행이 <b>확인 필요</b>로 나오면 끝까지 돌았지만 실패 항목, 보지 못한 목록 페이지, 경고(빈 목록, 최대 페이지 수 도달, 키가 같은데 제목이 다른 항목 등) 중 하나가 있다는 뜻입니다. 내용은 실행 로그에 있습니다.</li>
  </ul>
  <h3>검색어 쓰는 법</h3>
  <ul>
    <li>띄어 쓴 단어가 모두 들어 있는 메일을 찾습니다: <code>방화벽 정책</code></li>
    <li>따옴표로 묶으면 그 순서 그대로: <code>"정책 변경 요청"</code></li>
    <li>앞에 -를 붙이면 그 단어가 든 메일은 제외합니다: <code>점검 -정기</code></li>
    <li>영문·숫자는 단어의 앞부분만 입력해도 됩니다(<code>fire</code> → firewall). 단어 중간(<code>wall</code>)까지 찾으려면 "단어 중간도 검색"을 켭니다.</li>
    <li>한글은 두 글자 이상이면 어디에 있든 찾습니다(<code>보고</code> → "주간보고서를").</li>
    <li><b>상세 조건</b>에서 보낸사람·받는사람·첨부파일명·편지함·기간을 따로 지정하고, "첨부 있는 메일만"으로 거를 수 있습니다.</li>
  </ul>
  <h3>자주 겪는 문제</h3>
  <ul>
    <li><b>세션이 만료됐다고 나올 때</b> — 브라우저에서 다시 로그인하고, 요청 하나를 복사해 프로젝트 탭 아래 <b>세션</b> 탭에 붙여 넣은 뒤 <b>세션 적용</b>.
      만료로 보는 경우: 401, 로그인 주소(경로 마디가 login·sso 등)로 넘겨짐, 응답에 로그인 화면 표시(<b>HTTP 설정</b>의 "세션 만료 판정", 기본은 비밀번호 칸), 403이 3번 연달아 나고 목록 요청도 막힘.
      세션이 만료돼 멈춘 프로젝트는 새 세션을 붙여 넣기 전까지 예약 실행을 건너뜁니다(▶ 실행은 그대로 돌아감).</li>
    <li><b>쿠키를 파일에 적어 두려면</b> — 보관함 폴더(또는 emlvault.py 옆)의 <code>.env</code>에 서버를 붙여 적습니다:
      <code>EMLVAULT_COOKIE@mail.company.com=SSOTOKEN=abc; JSESSIONID=def</code>, <code>EMLVAULT_HEADER@mail.company.com=X-CSRF-TOKEN: 값</code>
      (<code>@.company.com</code>이면 그 아래 서버 모두). 서버 없이 적은 줄은 쓰지 않습니다(다른 사이트로 새지 않게). 세션 탭의 <b>.env에 적기</b>로 지금 세션을 적을 수도 있습니다.
      더 나중에 바뀐 쪽이 이깁니다(.env를 고치면 .env 값, 그 뒤 세션 탭에 붙여 넣으면 붙여 넣은 값). <b>.env는 암호화하지 않은 글 파일</b>이니 남에게 주거나 올리지 마세요.</li>
    <li><b>PC의 SSO 에이전트(웹소켓)에서 쿠키 받기</b> — 세션 탭 아래 <b>웹소켓에서 로그인 쿠키 받기</b>에 에이전트 주소(<code>ws://127.0.0.1:포트/…</code> 또는 Burp WebSockets history의 접속 요청 원문),
      보낼 메시지(Burp에서 브라우저가 보낸 것)를 적고 <b>접속 시험</b>(세션에는 넣지 않음). 아래 <b>받은 메시지에서 고르기</b> 표에서 쓸 값의 보낼 이름을 적고 <b>쿠키로</b>·<b>헤더로</b>(쿠키 여러 개가 든 값은 <b>쿠키 묶음 그대로</b>)를 누르면
      쿠키 추출 규칙 칸(<code>SSOTOKEN={{json:data.token}}</code>, <code>X-CSRF-TOKEN: {{json:data.csrf}}</code>, 비우면 알아서 찾음)이 채워집니다. 맞으면 <b>쿠키 받아 세션에 넣기</b>로 세션에 넣습니다.
      켜 두면 실행할 때마다(테스트는 2분마다) 새 쿠키를 받고, 실행 중 세션이 만료되면 한 번 더 받아 다시 보냅니다. 쿠키 값은 파일에 남기지 않습니다. 에이전트에게 쿠키를 받아 쓰는 것이 회사 규정에 맞는지 먼저 확인하세요.</li>
    <li><b>"전체 개수는 N인데 목록에서 M개만 봤습니다"</b> — 목록 뒤쪽 페이지를 못 본 것입니다. 목록 요청의 페이지 번호 시작값(0/1)·증가값, 한 페이지 건수, "페이지 넘기기" 최대 페이지 수를 확인하세요.
      "본 항목이 전체 개수보다 많습니다"면 항목 추출의 "전체 개수"에 고른 값이 그 편지함의 메일 수가 아닙니다.</li>
    <li><b>세션이 살아 있는데 만료됐다고 나올 때</b> — 받으려는 페이지에 비밀번호 칸이 늘 있다면 <b>HTTP 설정</b>의 "세션 만료 판정"을 로그인 화면에만 있는 글자로 바꾸거나 비웁니다.</li>
    <li><b>"목록이 비어 있습니다"</b> — 세션이 만료됐는데 서버가 빈 목록으로 답한 것일 수 있습니다. 그때 오는 응답(예: <code>"code":"expired"</code>)을 "세션 만료 판정"에 적어 두면 다음부터는 바로 세션 만료로 멈춥니다.</li>
    <li><b>헤더</b>는 파라미터 표에 나오지 않습니다. 붙여 넣은 그대로 보내고, 이름에 authorization·csrf·xsrf·token·ticket이 든 헤더는 세션에서 값을 채웁니다. 403이 계속되면 세션 탭에 토큰 헤더가 든 요청 원문 전체를 붙여 넣으세요.
      헤더 값을 이전 노드의 값으로 바꾸려면 원문의 헤더 줄에 직접 적습니다(<code>Authorization: Bearer {{n1:json:access_token}}</code>). 다른 이름의 로그인 헤더는 값 자리에 <code>(세션)</code>이라고 적으면 세션에서 채웁니다. 옛 웹메일처럼 쿼리·폼의 한글이 EUC-KR(<code>%B9%DE…</code>)이면 알아서 한글로 읽고 바꿔 넣는 값도 EUC-KR로 보냅니다.</li>
    <li><b>인증서 오류</b> — <b>HTTP 설정</b>에서 "인증서 검증"을 끕니다. <b>TLS 연결 실패(오래된 서버)</b> — "구형 TLS 서버 허용"을 켭니다.</li>
    <li><b>요청이 어떻게 나가는지 보고 싶을 때</b> — <b>HTTP 설정</b>의 프록시를 <code>http://127.0.0.1:8080</code>으로 두면 Burp에 기록됩니다.</li>
    <li><b>같은 항목이 계속 실패할 때</b> — 5회 실패하면 제외합니다. 원인을 고친 뒤 <b>실패 항목</b> 탭에서 재시도를 허용할 수 있습니다.
      연결 끊김·시간 초과·5xx·429는 서버 쪽 사정이라 3번 쌓일 때마다 1회로 세고, 5번 연달아 나면 실행을 멈춥니다(다시 실행하면 이어서 받음).</li>
    <li>예전 "조립" 화면에서 만든 규칙은 처음 켤 때 "메일 수집" 프로젝트로 옮겨 둡니다. 명령줄 <code>sync</code>·<code>analyze</code>는 예전처럼 사용합니다.</li>
  </ul>
  <p class="muted">자세한 내용은 함께 든 README.md에 있습니다.</p>
 </div>
</section>

</main>

<div id="fedback" class="hide"></div>
<div id="fed" class="hide" role="dialog" aria-label="노드 편집">
  <div class="edhead" id="fedhead"></div>
  <div class="edbar"><button id="fedselbtn" class="pri hide"></button><div id="fedflash"></div></div>
  <div class="panes">
    <div class="pane" id="fedin"></div>
    <div class="pane" id="fedset"></div>
    <div class="pane" id="fedout"></div>
  </div>
</div>

<script>
"use strict";
const $ = id => document.getElementById(id);
function h(tag, attrs){
  const el = document.createElement(tag);
  if (attrs) for (const k in attrs){
    const v = attrs[k];
    if (k === 'class') el.className = v;
    else if (k === 'text') el.textContent = v;
    else if (k.slice(0,2) === 'on') el.addEventListener(k.slice(2), v);
    else if (v === true) el.setAttribute(k, '');
    else if (v !== false && v != null) el.setAttribute(k, v);
  }
  for (let i = 2; i < arguments.length; i++){
    const c = arguments[i];
    if (c == null || c === false) continue;
    if (Array.isArray(c)) c.forEach(x => { if (x != null && x !== false) el.append(x); });
    else el.append(c);
  }
  return el;
}
function setKids(el){
  const kids = [];
  for (let i = 1; i < arguments.length; i++){
    const c = arguments[i];
    if (Array.isArray(c)) c.forEach(x => { if (x != null && x !== false) kids.push(x); });
    else if (c != null && c !== false) kids.push(c);
  }
  el.textContent = '';
  kids.forEach(k => el.append(k));
  return el;
}
async function api(path, opts){
  const o = Object.assign({}, opts || {});
  o.headers = Object.assign({'X-EV': '1'}, o.headers || {});
  const r = await fetch(path, o);
  const ct = r.headers.get('content-type') || '';
  const data = ct.indexOf('json') >= 0 ? await r.json() : await r.text();
  if (!r.ok){
    const e = new Error(data && data.error ? data.error : ('HTTP ' + r.status));
    e.expired = !!(data && data.expired);
    throw e;
  }
  return data;
}
const post = (path, obj) => api(path, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(obj || {})});
function msg(el, kind, text){ setKids(el, text ? h('div', {class: 'msg ' + kind, text: text}) : ''); }
function fsize(n){ n = +n || 0; if (n < 1024) return n + ' B'; if (n < 1048576) return (n/1024).toFixed(1) + ' KB'; return (n/1048576).toFixed(1) + ' MB'; }
function hl(text, terms){
  const frag = document.createDocumentFragment();
  text = text || '';
  const ts = (terms || []).filter(t => t);
  if (!ts.length){ frag.append(text); return frag; }
  const rx = new RegExp('(' + ts.map(t => t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|') + ')', 'gi');
  let last = 0, m;
  while ((m = rx.exec(text)) !== null){
    if (m[0] === ''){ rx.lastIndex++; continue; }
    frag.append(text.slice(last, m.index));
    frag.append(h('mark', {text: m[0]}));
    last = m.index + m[0].length;
  }
  frag.append(text.slice(last));
  return frag;
}
const cut = (s, n) => { s = s == null ? '' : String(s); return s.length > n ? s.slice(0, n) + '…' : s; };

/* ---------- 탭·상태 ---------- */
let STATE = null;
function showTab(name){
  document.querySelectorAll('#tabs button').forEach(b => b.classList.toggle('on', b.dataset.tab === name));
  document.querySelectorAll('.tab').forEach(s => s.classList.toggle('on', s.id === 'tab-' + name));
  if (name === 'flow'){ const b = $('synclog'); b.scrollTop = b.scrollHeight; }
}
$('tabs').addEventListener('click', e => { if (e.target.dataset.tab) showTab(e.target.dataset.tab); });

async function refreshState(){
  const s = STATE = await api('/api/state');
  const fl = s.flows || [], sch = fl.filter(f => f.schedule && f.schedule.on).length;
  setKids($('chips'),
    h('span', {class: 'chip', text: '메일 ' + s.stats.mails.toLocaleString() + '통' + (s.stats.bytes ? ' · ' + fsize(s.stats.bytes) : '')}),
    h('span', {class: 'chip' + (fl.length ? ' ok' : ''), text: '프로젝트 ' + fl.length + '개' + (sch ? ' · 예약 실행 ' + sch : '')}),
    s.fts ? null : h('span', {class: 'chip', title: '이 파이썬의 SQLite에 FTS5가 없어 느린 방식으로 검색합니다', text: '단순 검색'})
  );
  $('datadir').textContent = s.data_dir;
  const sel = $('f_folder'), cur = sel.value;
  setKids(sel, h('option', {value: '', text: '전체'}));
  s.stats.folders.forEach(f => sel.append(h('option', {value: f.name, text: (f.name || '(없음)') + ' (' + f.count + ')'})));
  sel.value = cur;
  return s;
}

/* ---------- 검색 ---------- */
const S = {offset: 0, total: 0, sel: null, terms: [], limit: 50};
const FIELDS = ['subject', 'body', 'from', 'to', 'attach'];
function searchQuery(){
  const p = new URLSearchParams();
  p.set('q', $('q').value);
  FIELDS.forEach(f => { const v = $('f_' + f).value.trim(); if (v) p.set(f, v); });
  if ($('f_folder').value) p.set('folder', $('f_folder').value);
  if ($('f_d1').value) p.set('d1', $('f_d1').value);
  if ($('f_d2').value) p.set('d2', $('f_d2').value);
  if ($('f_has').checked) p.set('has', '1');
  if ($('f_exact').checked) p.set('exact', '1');
  if ($('f_asc').checked) p.set('asc', '1');
  return p;
}
async function doSearch(append){
  if (!append){ S.offset = 0; setKids($('results')); }
  const p = searchQuery();
  p.set('offset', S.offset); p.set('limit', S.limit);
  let r;
  try { r = await api('/api/search?' + p.toString()); }
  catch (e){ $('rinfo').textContent = '검색 오류: ' + e.message; return; }
  S.total = r.total; S.terms = r.terms;
  const box = $('results');
  r.rows.forEach(m => {
    const el = h('div', {class: 'item' + (S.sel === m.id ? ' sel' : ''), 'data-id': m.id, tabindex: 0},
      h('div', {class: 'l1'},
        h('span', {class: 'from'}, hl(m.from_name || m.from_addr || '(보낸사람 없음)', S.terms)),
        m.attach_count ? h('span', {title: m.attach_names, text: '📎' + m.attach_count}) : null,
        h('span', {text: m.date_local || ''})),
      h('div', {class: 'subj'}, hl(m.subject || '(제목 없음)', S.terms)),
      h('div', {class: 'snip'}, hl(m.snippet, S.terms)),
      (m.attach_count && S.terms.some(t => (m.attach_names || '').toLowerCase().indexOf(t.toLowerCase()) >= 0))
        ? h('div', {class: 'att'}, '📎 ', hl(m.attach_names.split('\n').join(', '), S.terms)) : null
    );
    box.append(el);
  });
  S.offset += r.rows.length;
  $('rinfo').textContent = r.total ? (r.total.toLocaleString() + '통 찾음' + (S.offset < r.total ? ' · ' + S.offset + '통까지 표시' : ''))
    : (STATE && STATE.stats.mails ? '조건에 맞는 메일이 없습니다.' : '보관함이 비어 있습니다. "프로젝트" 탭에서 받아 오세요.');
  $('more').classList.toggle('hide', S.offset >= r.total);
}
$('sform').addEventListener('submit', e => { e.preventDefault(); doSearch(false); });
$('morebtn').addEventListener('click', () => doSearch(true));
$('advbtn').addEventListener('click', () => $('adv').classList.toggle('hide'));
$('adv').addEventListener('keydown', e => { if (e.key === 'Enter'){ e.preventDefault(); doSearch(false); } });
$('adv').addEventListener('change', e => { if (e.target.type === 'checkbox' || e.target.tagName === 'SELECT' || e.target.type === 'date') doSearch(false); });
$('resetbtn').addEventListener('click', () => {
  FIELDS.forEach(f => $('f_' + f).value = '');
  ['f_folder', 'f_d1', 'f_d2'].forEach(i => $(i).value = '');
  ['f_has', 'f_exact', 'f_asc'].forEach(i => $(i).checked = false);
  $('q').value = ''; doSearch(false);
});
function pickItem(el){
  if (!el) return;
  document.querySelectorAll('#results .item.sel').forEach(x => x.classList.remove('sel'));
  el.classList.add('sel');
  openMail(+el.dataset.id);
}
$('results').addEventListener('click', e => pickItem(e.target.closest('.item')));
$('results').addEventListener('keydown', e => {
  const it = e.target.closest('.item'); if (!it) return;
  if (e.key === 'Enter') pickItem(it);
  if (e.key === 'ArrowDown' && it.nextElementSibling){ e.preventDefault(); it.nextElementSibling.focus(); pickItem(it.nextElementSibling); }
  if (e.key === 'ArrowUp' && it.previousElementSibling){ e.preventDefault(); it.previousElementSibling.focus(); pickItem(it.previousElementSibling); }
});
async function openMail(id){
  S.sel = id;
  const view = $('view');
  let d;
  try { d = await api('/api/mail?id=' + id); }
  catch (e){ setKids(view, h('div', {class: 'empty', text: e.message})); return; }
  if (S.sel !== id) return;
  const atts = d.attachments.filter(a => !a.inline);
  const body = h('div', {class: 'mbody'});
  let mode = d.has_html ? 'html' : 'text', remote = false;
  const bHtml = h('button', {text: '서식 보기', onclick: () => { mode = 'html'; draw(); }});
  const bText = h('button', {text: '텍스트만', onclick: () => { mode = 'text'; draw(); }});
  const bImg = h('button', {text: '외부 이미지 보기', onclick: () => { remote = !remote; draw(); }});
  function draw(){
    bHtml.classList.toggle('on', mode === 'html'); bText.classList.toggle('on', mode === 'text'); bImg.classList.toggle('on', remote);
    bImg.classList.toggle('hide', mode !== 'html');
    if (mode === 'html')
      setKids(body, h('iframe', {sandbox: 'allow-popups allow-popups-to-escape-sandbox', src: '/api/mail/html?id=' + id + (remote ? '&remote=1' : ''), title: '메일 본문'}));
    else
      setKids(body, h('pre', null, hl(d.body_text || '(본문 없음)', S.terms)));
  }
  const opener = what => async () => { try { await post('/api/mail/open', {id: id, what: what}); } catch (e){ alert(e.message); } };
  setKids(view,
    h('div', {class: 'mhead'},
      h('h2', null, hl(d.subject || '(제목 없음)', S.terms)),
      h('div', {class: 'meta'}, h('b', {text: '보낸사람'}), h('span', null, hl(d.sender, S.terms))),
      h('div', {class: 'meta'}, h('b', {text: '받는사람'}), h('span', null, hl(d.to, S.terms))),
      d.cc ? h('div', {class: 'meta'}, h('b', {text: '참조'}), h('span', null, hl(d.cc, S.terms))) : null,
      d.bcc ? h('div', {class: 'meta'}, h('b', {text: '숨은참조'}), h('span', null, hl(d.bcc, S.terms))) : null,
      h('div', {class: 'meta'}, h('b', {text: '날짜'}), h('span', {text: d.date + (d.folder ? ' · ' + d.folder : '') + ' · ' + fsize(d.size)})),
      atts.length ? h('div', {class: 'atts'}, atts.map(a =>
        h('a', {href: '/api/mail/att?id=' + id + '&idx=' + a.idx, title: a.ctype + ' · 눌러서 저장'}, '📎 ', hl(a.filename, S.terms), ' (' + fsize(a.size) + ')'))) : null,
      h('div', {class: 'vbtn'},
        d.has_html ? bHtml : null, d.has_html ? bText : null, d.has_html ? bImg : null,
        h('button', {text: d.is_eml === false ? '파일 열기' : 'eml 열기', title: '이 PC에서 그 파일을 여는 프로그램으로 엽니다', onclick: opener('eml')}),
        h('button', {text: '폴더에서 보기', onclick: opener('folder')}),
        h('button', {text: d.is_eml === false ? '파일 저장' : 'eml 저장', onclick: () => { location.href = '/api/mail/eml?id=' + id; }}))),
    body);
  draw();
}

/* ---------- 작업(실행·가져오기·색인) ---------- */
let pollTimer = null, logSeq = 0, lastRunning = false;
const JOBNAME = {flow: '프로젝트', import: 'eml 가져오기', reindex: '색인 재생성', sync: '받기'};
function appendLog(lines){
  const box = $('synclog');
  const stick = box.scrollTop + box.clientHeight >= box.scrollHeight - 30;
  lines.forEach(l => box.append(h('span', {class: l[2], text: l[1] + '  ' + l[3] + '\n'})));
  while (box.childNodes.length > 3000) box.removeChild(box.firstChild);
  if (stick) box.scrollTop = box.scrollHeight;
}
function renderJob(s){
  $('fstop').disabled = !s.running;
  $('frun').disabled = s.running || !F.flow;
  ['importbtn', 'reindexbtn'].forEach(i => $(i).disabled = s.running);
  $('frunning').classList.toggle('hide', !s.running);
  const kind = {done: 'ok', error: 'err', expired: 'err', stopped: 'warn', partial: 'warn', busy: 'warn'}[s.state] || '';
  if (s.running) msg($('jobmsg'), '', '실행 중… (' + (JOBNAME[s.kind] || s.kind) + ')');
  else if (s.message) msg($('jobmsg'), kind, s.message);
  const st = s.stats || {}, box = $('jobstats');
  setKids(box);
  if (s.kind === 'flow' && st.requests != null)
    [['요청', st.requests], ['항목', st.items], ['새로 찾음', st.new], ['저장', st.saved], ['이미 있음', (st.known || 0) + (st.dup || 0)], ['실패', st.failed]]
      .forEach(x => box.append(h('div', null, h('b', {text: (x[1] || 0).toLocaleString()}), x[0])));
}
async function pollOnce(){
  let s;
  try { s = await api('/api/job?since=' + logSeq); } catch (e){ return; }
  appendLog(s.lines); logSeq = s.seq; renderJob(s);
  if (s.running && !pollTimer) pollTimer = setInterval(pollOnce, 1000);
  if (!s.running && pollTimer){ clearInterval(pollTimer); pollTimer = null; }
  if (lastRunning && !s.running) afterJob();
  lastRunning = s.running;
}
async function afterJob(){
  refreshState().catch(() => {}); loadErrors(); doSearch(false);
  if (!F.flow) return;
  try {
    const r = await api('/api/flow?id=' + encodeURIComponent(F.flow.id));
    F.state = r.state || {}; F.session = r.session;
    renderRunInfo(); renderSess();
    if (!DRAG) drawCanvas();
    if (ED.id && (fnode(ED.id) || {}).type === 'dedupe'){
      loadCompare(true);
      if (CMP.waiting){
        // 대조 버튼으로 시작한 실행이 끝남: 실패(세션 만료 등)면 표가 그대로라 이유를 여기에 보여 준다
        const st = F.state || {}, ok = st.state === 'done' || st.state === 'partial';
        fmsg(ok ? '대조를 마쳤습니다 — ' + (st.message || '') : '대조하지 못했습니다 — ' + (st.message || st.state || ''), ok ? 'ok' : 'err');
      }
    } else CMP.fid = null;
    CMP.waiting = false;
  } catch (e){}
}
async function startJob(path, body){
  try { await post(path, body); } catch (e){ showBottom('log'); msg($('jobmsg'), 'err', e.message); return; }
  showBottom('log'); pollOnce();
}
$('fstop').addEventListener('click', () => post('/api/job/stop'));
$('importbtn').addEventListener('click', () => startJob('/api/job/import', {path: $('importpath').value}));
$('reindexbtn').addEventListener('click', () => startJob('/api/job/reindex', {}));
async function loadErrors(){
  let r; try { r = await api('/api/errors'); } catch (e){ return; }
  const box = $('errlist');
  if (!r.rows.length){ box.textContent = '없음'; return; }
  setKids(box, h('div', {class: 'tablewrap', style: 'max-height:150px'}, h('table', null,
    h('tr', null, h('th', {text: '프로젝트·편지함'}), h('th', {text: '키'}), h('th', {text: '횟수'}), h('th', {text: '사유'})),
    r.rows.map(x => h('tr', null, h('td', {text: x.folder}), h('td', {text: x.rid}), h('td', {text: x.tries}), h('td', {class: 'url', title: x.error, text: x.error}))))));
}
$('retryerr').addEventListener('click', async () => {
  let r;
  try { r = await post('/api/errors/retry'); } catch (e){ msg($('errlist'), 'err', e.message); return; }
  const t = r.reset + '건을 다음 실행 때 다시 시도합니다.' + ((r.flows || []).length
    ? ' 다시 시도할 항목이 있는 프로젝트(' + r.flows.join(', ') + ')는 다음 "신규만 수집"을 전체 확인 후 수집으로 돌려 목록 뒤쪽 항목까지 봅니다.' : '');
  msg($('errlist'), 'ok', t);
  setTimeout(async () => { await loadErrors(); $('errlist').prepend(h('div', {class: 'msg ok', text: t})); }, 2500);
});

/* ---------- 프로젝트 ---------- */
const TYPES = {request: 'HTTP 요청', split: '항목 추출', dedupe: '중복 제거', if: '조건 분기', save: '저장', note: '메모'};
const FILTER_RE = /\|(?=\s*(?:re|replace|unurl|url|unb64|b64|unhtml|xml|json|trim|lower|upper|default)\s*(?::|\||$))/;
function refSpans(s){     // {{…}} 자리들 [시작, 끝, 안쪽]. 엔진(_RefScanner)과 같은 규칙: 안쪽의 짝 맞는 {}(정규식 d{4} 등)는 참조의 일부
  s = String(s == null ? '' : s);
  const out = [], n = s.length;
  let i = 0;
  for (;;){
    let a = s.indexOf('{{', i);
    if (a < 0) return out;
    while (a + 2 < n && s[a + 2] === '{') a++;
    let j = a + 2, d = 0, end = -1;
    while (j < n){
      const c = s[j];
      if (c === '\\'){ j += (!d && s.startsWith('}}', j + 1) && !s.startsWith('}}}', j + 1)) ? 1 : 2; continue; }
      if (c === '{') d++;
      else if (c === '}'){ if (d) d--; else if (s[j + 1] === '}'){ end = j; break; } else break; }
      j++;
    }
    if (end < 0){ i = a + 2; continue; }
    const inner = s.slice(a + 2, end).trim();
    if (inner) out.push([a, end + 2, inner]);
    i = end + 2;
  }
}
function refReplace(s, fn){     // s.replace(/{{(…)}}/g, (all, inner) => …)와 같되 refSpans 규칙으로
  s = String(s == null ? '' : s);
  let out = '', k = 0;
  refSpans(s).forEach(r => { out += s.slice(k, r[0]) + fn(s.slice(r[0], r[1]), r[2]); k = r[1]; });
  return out + s.slice(k);
}
function refBase(r){     // {{…}} 안에서 |필터를 뺀 앞부분(파라미터 코드 query|folder|0의 |는 그대로)
  const m = r.match(/^\s*n\d+\s*:\s*(?:slot|label)\s*:\s*(?:path\|\d+|(?:query|form)\|[^|]*\|\d+|json\|[^|]*)/), head = m ? m[0] : '';
  return head + r.slice(head.length).split(FILTER_RE)[0];
}
const IF_OPS = [['eq', '같음'], ['ne', '다름'], ['contains', '포함'], ['not_contains', '포함 안 함'], ['regex', '정규식 일치'],
  ['empty', '비어 있음'], ['not_empty', '값 있음'], ['gt', '보다 큼(숫자)'], ['lt', '보다 작음(숫자)']];
const PORTS = {true: '참', false: '거짓'};
const TYPE_HELP = {
  if: '조건을 검사해 맞으면 "참" 출력, 아니면 "거짓" 출력으로 항목을 보냅니다.',
  request: 'HTTP 요청을 보냅니다. 이전 노드의 항목마다 한 번씩(페이지 번호 파라미터가 있으면 페이지마다) 보냅니다.',
  split: '이전 요청의 응답(JSON 배열 또는 정규식 일치)을 항목별로 나눕니다. 다음 노드는 항목마다 한 번씩 실행됩니다.',
  dedupe: '키로 이미 수집한 항목을 제외하고, 신규 항목만 다음 노드로 넘깁니다.',
  save: '이전 요청의 응답을 보관함에 저장하고 검색할 수 있게 색인합니다.',
  note: '설명을 적어 두는 메모입니다. 선으로 잇지 않고 실행하지도 않습니다.'
};
const NW = 214, PIN_Y = 21, PIN_Y2 = 51;
const LOGIN_DEFAULT = ['(?i)type\\s*=\\s*["\']?password'];     // 62_flow.py의 LOGIN_MARKERS와 같게
const pinY = port => port === 'false' ? PIN_Y2 : PIN_Y;
const DEFAULTS = {
  if: () => ({left: '', op: 'eq', right: ''}),
  request: () => ({raw: '', base: '', slots: {}, paging: {max: 200, known_pages: 2}}),
  split: () => ({mode: 'json', path: ''}),
  dedupe: () => ({key: ''}),
  save: () => ({as: 'auto', folder: '{{flow}}'}),
  note: () => ({text: ''})
};
const SRCS = [['keep', '원문 그대로'], ['expr', '직접 입력·참조'], ['list', '값마다 반복 (편지함 등)'], ['page', '페이지 번호 (1, 2, 3…)'],
  ['offset', '오프셋 (0, 20, 40…)'], ['cursor', '다음 페이지 값 (커서·토큰)'], ['now_ms', '현재 시각 (유닉스 밀리초)'], ['now_s', '현재 시각 (유닉스 초)'], ['session', '세션에서 가져오기 (로그인마다 바뀜)']];
const F = {list: [], flow: null, state: {}, samples: {}, session: null, task: '', sel: null, sels: [], saveT: null, saving: false, again: false, draft: null};
const ED = {id: null, src: null, armed: null, rows: null, rawDirty: false, rawEl: null, baseEl: null, selText: '', selAt: null};
const VIEW = {};
const LASTREAD = {};    // 노드마다 마지막으로 읽은 원문의 서버와 파라미터(원문을 고칠 때 설정을 지키려고)
let DRAG = null, fmsgT = null;

const fnode = id => F.flow ? F.flow.nodes.find(n => n.id === id) || null : null;
function parentOf(id){ const e = F.flow.edges.find(x => x[1] === id); return e ? e[0] : null; }
function kidsOf(id){ return F.flow.edges.filter(x => x[0] === id).map(x => x[1]); }
function ancestors(id){ const out = []; let c = parentOf(id), g = 0; while (c && g++ < 200){ out.push(c); c = parentOf(c); } return out; }
function descendants(id){ const out = [], todo = kidsOf(id); while (todo.length){ const k = todo.shift(); if (out.indexOf(k) < 0){ out.push(k); todo.push.apply(todo, kidsOf(k)); } } return out; }
function nlabel(id){ const n = fnode(id); return n ? id + ' ' + (n.name || TYPES[n.type]) : id; }
function nextId(){ const f = F.flow; const n = Math.max(f.next_id || 0, 0, ...f.nodes.map(x => +x.id.slice(1) || 0)) + 1; f.next_id = n; return 'n' + n; }
function nearestReq(id){ return ancestors(id).find(a => (fnode(a) || {}).type === 'request') || null; }

function fmsg(text, kind, extra){
  const inEd = !!ED.id, box = inEd ? $('fedflash') : $('fmsg');
  clearTimeout(fmsgT);
  if (!text){ setKids(box); return; }
  setKids(box, h('div', {class: 'msg ' + (kind || '')}, text, extra ? h('div', {class: 'row'}, extra) : null));
  if (!inEd && !extra && kind !== 'err') fmsgT = setTimeout(() => setKids($('fmsg')), 9000);
}

/* 프로젝트 목록·열기·저장 */
async function loadFlows(want){
  let r;
  try { r = await api('/api/flows'); } catch (e){ fmsg(e.message, 'err'); return; }
  F.list = r.flows;
  setKids($('fsel'), r.flows.length ? r.flows.map(f => h('option', {value: f.id, text: f.name + (f.schedule && f.schedule.on ? '  ⏱' : '')}))
    : h('option', {value: '', text: '(프로젝트 없음)'}));
  let saved = ''; try { saved = localStorage.getItem('ev.flow') || ''; } catch (e){}
  want = want || (F.flow && F.flow.id) || saved;
  const id = r.flows.some(f => f.id === want) ? want : (r.flows[0] ? r.flows[0].id : '');
  if (id) await openFlow(id);
  else { F.flow = null; drawFlow(); }
}
async function openFlow(id){
  if (!(await leaveOk())){ if (F.flow) $('fsel').value = F.flow.id; return; }
  let r;
  try { r = await api('/api/flow?id=' + encodeURIComponent(id)); } catch (e){ fmsg(e.message, 'err'); return; }
  closeEditor(true);
  F.flow = r.flow; F.flow.nodes = F.flow.nodes || []; F.flow.edges = F.flow.edges || [];
  F.state = r.state || {}; F.samples = r.samples || {}; F.session = r.session; F.task = r.task; F.sel = null; F.sels = []; F.conflict = false; F.saveErr = '';
  savedTxt('');
  try { localStorage.setItem('ev.flow', id); } catch (e){}
  $('fsel').value = id;
  drawFlow();
  histReset();
}

/* 실행 취소·다시 실행: 저장할 때마다(입력이 멈춘 뒤) 프로젝트 모양을 한 장씩 남긴다 */
const HIST = {stack: [], pos: -1, fid: null};
function histSnap(){ return JSON.stringify(F.flow, (k, v) => k === 'next_id' || k === 'rev' || k === 'read' ? undefined : v); }
function histBtns(){ $('fundo').disabled = !F.flow || HIST.pos <= 0; $('fredo').disabled = !F.flow || HIST.pos >= HIST.stack.length - 1; }
function histReset(){ HIST.stack = F.flow ? [histSnap()] : []; HIST.pos = HIST.stack.length - 1; HIST.fid = F.flow ? F.flow.id : null; histBtns(); }
function histPush(){
  if (!F.flow || HIST.hold) return;
  if (HIST.fid !== F.flow.id) return histReset();
  const s = histSnap();
  if (s === HIST.stack[HIST.pos]) return;
  HIST.stack = HIST.stack.slice(0, HIST.pos + 1);
  HIST.stack.push(s);
  if (HIST.stack.length > 60) HIST.stack.shift();
  HIST.pos = HIST.stack.length - 1;
  histBtns();
}
function histGo(d){
  if (!F.flow) return;
  histPush();       // 방금 바꾼 것(아직 저장 전)도 한 장으로 남긴 뒤 움직인다
  const s = HIST.stack[HIST.pos + d];
  if (!s){ fmsg(d < 0 ? '더 되돌릴 것이 없습니다.' : '다시 할 것이 없습니다.', ''); return; }
  HIST.pos += d;
  const f = JSON.parse(s);
  f.next_id = Math.max(F.flow.next_id || 0, f.next_id || 0);     // 노드 번호는 되돌려도 다시 쓰지 않는다
  f.rev = F.flow.rev;                                             // 저장 판 번호는 지금 것(되돌려도 다른 창 저장으로 보지 않게)
  (f.nodes || []).forEach(m => { const c = fnode(m.id); if (c && c.read) m.read = c.read; });     // 마지막으로 읽은 파라미터 목록은 되돌리지 않는다
  closeEditor(true);
  F.flow = f; F.sel = null; F.sels = [];
  drawFlow(); dirty(); histBtns();
  fmsg(d < 0 ? '실행을 취소했습니다. (다시 실행: Ctrl+Y)' : '다시 실행했습니다.', 'ok');
}
$('fundo').addEventListener('click', () => histGo(-1));
$('fredo').addEventListener('click', () => histGo(1));
function undoBtn(){ return h('button', {text: '실행 취소', onclick: () => histGo(-1)}); }
function drawFlow(){
  const f = F.flow;
  ['fname', 'fcopy', 'fdel', 'fsched', 'fevery', 'funit', 'fat', 'ftestall', 'fmode', 'fmax'].forEach(i => $(i).disabled = !f);
  $('frun').disabled = !f || lastRunning;
  document.querySelectorAll('.fpal button[data-add]').forEach(b => b.disabled = !f);
  $('fname').value = f ? f.name : '';
  $('fsched').checked = !!(f && f.schedule && f.schedule.on);
  const sc = (f && f.schedule) || {every: 60, unit: 'min', at: '09:00'};
  $('fevery').value = sc.every; $('funit').value = sc.unit || 'min'; $('fat').value = sc.at || '09:00';
  $('fat').classList.toggle('hide', $('funit').value !== 'day');
  if (!f) $('fsaved').textContent = '';
  renderRunInfo(); drawCanvas(); renderSess(); renderTask(); renderHttp();
}
function renderRunInfo(){
  const f = F.flow, st = F.state || {};
  $('fnext').textContent = f && f.schedule && f.schedule.on ? '다음 실행 ' + (st.next_at || '(저장 후 계산)') : '';
  const pre = {error: '오류 — ', expired: '세션 만료 — ', stopped: '중지 — ', partial: '확인 필요 — ', busy: '건너뜀 — '}[st.state] || '';
  const last = !f ? '' : st.state === 'running' ? '실행 중 (' + (st.last_start || '') + ' 시작)'
    : st.last_end ? '최근 실행 ' + st.last_end + ' · ' + pre + (st.message || '') : '실행 이력 없음';
  const el = $('flast');
  el.textContent = last; el.title = last;
  el.className = 'small ' + (st.state === 'error' || st.state === 'expired' ? 'bad' : st.state === 'partial' || st.state === 'busy' ? 'warn' : 'muted');
}
function dirty(){
  if (!F.flow) return;
  $('fsaved').textContent = '저장 전…';
  clearTimeout(F.saveT);
  F.saveT = setTimeout(doSave, 700);
}
async function doSave(force){
  clearTimeout(F.saveT); F.saveT = null;
  if (!F.flow) return;
  if (F.conflict && force !== true){ savedTxt('저장 멈춤 — 눌러서 해결', true); return; }
  if (F.saving){ F.again = true; return; }
  F.saving = true;
  const f = F.flow;
  histPush();
  try {
    const r = await post('/api/flow/save', force === true ? {flow: f, force: true} : {flow: f});
    if (r.conflict){
      F.conflict = true; F.conflictN = r.current.nodes; F.saveErr = '';
      savedTxt('저장 못 함 — 다른 창에서 바뀜(눌러서 해결)', true);
      showConflict();
    } else if (F.flow && F.flow.id === f.id){
      F.flow.rev = r.flow.rev; F.conflict = false; F.saveErr = '';
      savedTxt('');
      if (F.flow === f){ f.next_id = r.flow.next_id; }
      F.state = r.state || F.state; F.task = r.task;
      $('fsaved').textContent = '저장됨 ' + new Date().toLocaleTimeString();
      renderRunInfo(); renderTask();
      const o = Array.from($('fsel').options).find(x => x.value === f.id);
      if (o) o.textContent = r.flow.name + (r.flow.schedule.on ? '  ⏱' : '');
      if (force === true) fmsg('이 창 내용으로 덮어썼습니다. 저장본(다른 곳에서 저장한 모양)은 아래 "이전 버전"에 남아 있습니다.', 'ok');
    }
  } catch (e){
    if (F.flow === f){ F.saveErr = e.message || '알 수 없는 오류'; savedTxt('저장 못 함(눌러서 다시 저장): ' + F.saveErr, true); }
  }
  F.saving = false;
  if (F.again){ F.again = false; await doSave(); }
}
function savedTxt(t, bad){
  const el = $('fsaved');
  if (t) el.textContent = t;
  el.className = 'small ' + (bad ? 'bad' : 'muted');
  el.style.cursor = bad ? 'pointer' : '';
  el.title = bad ? '눌러서 해결' : '';
}
function conflictBtns(){
  const fid = F.flow && F.flow.id;
  return [h('button', {text: '저장본 불러오기 (여기서 고친 것은 버림)', onclick: async () => {
      F.conflict = false; F.saveErr = ''; clearTimeout(F.saveT); F.saveT = null; await openFlow(fid); fmsg('다른 곳에서 저장한 것을 불러왔습니다.', 'ok'); }}),
    h('button', {text: '이 창 내용으로 덮어쓰기', onclick: () => doSave(true)})];
}
function showConflict(){
  fmsg('자동 저장을 멈췄습니다 — 다른 창(또는 다른 곳)에서 이 프로젝트를 먼저 저장했습니다' + (F.conflictN != null ? '(그쪽 노드 ' + F.conflictN + '개)' : '')
    + '. 어느 쪽을 남길지 고르세요.', 'err', conflictBtns());
}
$('fsaved').addEventListener('click', () => { if (F.conflict) showConflict(); else if (F.saveErr) doSave(); });
function saveWhy(){
  return F.conflict ? '다른 창(또는 다른 곳)에서 이 프로젝트를 먼저 저장해 자동 저장이 멈춰 있습니다.'
    : '프로젝트를 저장하지 못했습니다(' + F.saveErr + ').';
}
async function saveOk(what){     // 실행·복제 전에: 화면의 모양이 저장되지 않았으면 알리고 false(서버에 남은 옛 모양으로 돌지 않게)
  if (await flushSave()) return true;
  fmsg(saveWhy() + ' 서버에는 화면과 다른 옛 모양이 남아 있어 ' + what, 'err',
    F.conflict ? conflictBtns() : h('button', {text: '다시 저장', onclick: () => doSave()}));
  return false;
}
async function leaveOk(){       // 다른 프로젝트로 옮기기·버전 복원 전에: 저장 못 한 것이 있으면 물어본다
  if (await flushSave()) return true;
  if (!confirm(saveWhy() + '\n\n이대로 진행하면 이 창에서 고친 것은 사라집니다. 그래도 진행할까요?')) return false;
  F.conflict = false; F.saveErr = ''; clearTimeout(F.saveT); F.saveT = null;
  return true;
}
/* 이전 버전: 저장하기 전 모양(10분에 한 번, 덮어쓰기·복원 때는 그때마다)을 서버가 30개까지 남긴다 */
async function loadVersions(){
  const box = $('verlist');
  if (!F.flow){ setKids(box, h('div', {class: 'muted', text: '프로젝트를 고르면 이전 버전이 보입니다.'})); return; }
  await flushSave();
  let r;
  try { r = await api('/api/flow/versions?id=' + encodeURIComponent(F.flow.id)); }
  catch (e){ setKids(box, h('div', {class: 'msg err', text: e.message})); return; }
  const vs = r.versions || [];
  setKids(box, h('div', {class: 'small muted', text: '저장하기 전 모양을 10분에 한 번(덮어쓰기·복원 때는 그때마다) 최근 30개까지 남깁니다. '
      + '되돌리면 지금 모양도 여기에 남으므로 다시 돌아올 수 있습니다. 수집 이력과 세션은 바뀌지 않습니다.'}),
    vs.length ? h('div', {class: 'tablewrap', style: 'max-height:150px;margin-top:4px'}, h('table', null,
      h('tr', null, h('th', {text: '저장 시각'}), h('th', {text: '이름'}), h('th', {text: '노드'}), h('th', {text: ''})),
      vs.map(v => h('tr', null, h('td', {text: v.at}), h('td', {text: v.name}),
        h('td', {title: (v.types || []).join('\n'), text: v.nodes + '개 · 연결 ' + v.edges + '개'}),
        h('td', null, h('button', {text: '이 버전으로 복원', onclick: () => restoreVersion(v)}))))))
      : h('div', {class: 'muted', style: 'margin-top:4px', text: '아직 이전 버전이 없습니다. 프로젝트를 고쳐 저장하면 생깁니다.'}));
}
async function restoreVersion(v){
  if (!F.flow || !confirm(v.at + '에 저장한 모양(노드 ' + v.nodes + '개)으로 되돌릴까요?\n지금 모양은 이전 버전에 남겨 두므로 다시 돌아올 수 있습니다.')) return;
  if (!(await leaveOk())) return;
  try { await post('/api/flow/restore', {id: F.flow.id, t: v.t}); } catch (e){ fmsg(e.message, 'err'); return; }
  await openFlow(F.flow.id);
  fmsg(v.at + '에 저장한 모양으로 되돌렸습니다. 방금 전 모양은 "이전 버전"에 있습니다.', 'ok');
  loadVersions();
}
async function flushSave(){     // 밀린 저장을 마친다. 화면의 모양이 서버에 저장돼 있으면 true
  if (F.flow && (F.saveT || (F.saveErr && !F.conflict))) await doSave();
  while (F.saving) await new Promise(r => setTimeout(r, 40));
  return !F.flow || (!F.conflict && !F.saveErr);
}
window.addEventListener('beforeunload', e => { if (F.saveT || F.saving || F.conflict || F.saveErr){ e.preventDefault(); e.returnValue = ''; } });

/* 캔버스 */
function nodeSummary(n){
  if (n.type === 'request'){
    const raw = (n.raw || '').trim();
    if (!raw) return '요청 원문을 붙여 넣어 주세요';
    let line = raw.split('\n')[0];
    if (/^curl\b/i.test(line)){ const u = raw.match(/https?:\/\/[^\s'"]+/); line = 'curl ' + (u ? u[0] : ''); }
    line = line.replace(/\s+HTTP\/[\d.]+\s*$/i, '');
    const k = Object.keys(n.slots || {}).filter(c => ((n.slots[c] || {}).src || 'keep') !== 'keep').length;
    return line + (k ? '  · 파라미터 ' + k : '') + (+n.wait > 0 ? '  · 대기 ' + n.wait + '초' : '');
  }
  if (n.type === 'split') return (n.mode || 'json') === 'json' ? '배열 ' + (n.path || '(최상위)') + ' 항목별' : '정규식 ' + (n.pattern || '(비어 있음)');
  if (n.type === 'dedupe') return '키 ' + (n.key ? keyHuman(n.key) : '(미설정)');
  if (n.type === 'save') return ({auto: '자동', eml: '메일(eml)만', file: '파일로'}[n.as || 'auto'] || '') + (n.inner ? ' · JSON ' + n.inner : '') + ' · 폴더 ' + (n.folder || '{{flow}}') + (n.out_dir ? ' · 파일 → ' + n.out_dir : '');
  if (n.type === 'note') return (n.text || '').split('\n')[0];
  if (n.type === 'if'){
    const op = n.op || 'eq', name = (IF_OPS.find(x => x[0] === op) || [op, op])[1];
    return (n.left || '(값 없음)') + ' ' + name + (op === 'empty' || op === 'not_empty' ? '' : ' ' + (n.right === '' || n.right == null ? '""' : n.right));
  }
  return '';
}
function outPins(n){
  if (n.type !== 'if') return [h('span', {class: 'pin out', 'data-port': '', title: '끌어서 다른 노드에 놓으면 연결 · 빈 곳에 놓거나 클릭하면 다음 노드 추가'})];
  return [h('span', {class: 'pin out p-true', 'data-port': 'true', title: '조건이 참일 때 출력 · 끌어서 연결하거나 클릭해 다음 노드 추가'}), h('span', {class: 'plab pt', text: '참'}),
    h('span', {class: 'pin out p-false', 'data-port': 'false', title: '조건이 거짓일 때 출력 · 끌어서 연결하거나 클릭해 다음 노드 추가'}), h('span', {class: 'plab pf', text: '거짓'})];
}
function sampleLine(sm){
  if (sm.off) return '테스트: 꺼짐 · 그대로 통과 ' + sm.out + '개';
  if (sm.error) return '테스트 ✗ ' + sm.error;
  if (sm.kind === 'resp') return '테스트: HTTP ' + sm.status + ' · ' + fsize(sm.size) + (sm.json ? ' · JSON' : '');
  if (sm.counts) return '테스트: 신규 ' + sm.counts.new + ' · 수집됨 ' + sm.counts.known + (sm.counts.dup ? ' · 겹침 ' + sm.counts.dup : '') + (sm.preview ? ' · 미리보기 1건 전달' : '');
  if (sm.branch) return '테스트: 참 ' + sm.branch.true + ' · 거짓 ' + sm.branch.false;
  if (sm.kind === 'items') return '테스트: ' + sm.out + '개' + (sm.in > 1 ? ' (입력 ' + sm.in + ')' : '');
  return '테스트: 결과 없음';
}
function nodeCard(n){
  if (n.type === 'note') return h('div', {class: 'fnode t-note' + (isSel(n.id) ? ' sel' : ''), 'data-id': n.id, style: 'left:' + n.x + 'px;top:' + n.y + 'px'},
    h('div', {class: 'fh'}, h('span', {class: 'fty ty-note', text: '메모'}), h('b', {text: n.name && n.name !== '메모' ? n.name : '', title: n.name || '메모'}),
      h('span', {class: 'fren', title: '이름 바꾸기 (F2)', text: '✎'}), h('span', {class: 'fid', text: n.id}),
      h('span', {class: 'fdel', title: '메모 삭제 (Delete)', text: '×'})),
    h('div', {class: 'fnote', title: '두 번 눌러 고치기', text: n.text || '(두 번 눌러 메모를 적으세요)'}));
  const sm = F.samples[n.id], st = (F.state.nodes || {})[n.id], rb = (F.refbad || {})[n.id];
  return h('div', {class: 'fnode t-' + n.type + (isSel(n.id) ? ' sel' : '') + (n.off ? ' off' : ''), 'data-id': n.id, style: 'left:' + n.x + 'px;top:' + n.y + 'px'},
    h('div', {class: 'fh'}, h('span', {class: 'fty ty-' + n.type, text: TYPES[n.type]}),
      h('b', {text: n.name && n.name !== TYPES[n.type] ? n.name : '', title: n.name || TYPES[n.type]}),
      h('span', {class: 'foff', title: n.off ? '노드 켜기' : '노드 끄기 — 실행할 때 하는 일 없이 항목을 그대로 넘깁니다', text: '⏻'}),
      h('span', {class: 'fren', title: '노드 이름 바꾸기 (F2)', text: '✎'}), h('span', {class: 'fid', text: n.id}),
      h('span', {class: 'fdel', title: '노드 삭제 (Delete)', text: '×'})),
    h('div', {class: 'fsum', title: nodeSummary(n), text: nodeSummary(n)}),
    n.off ? h('div', {class: 'fst bad', text: n.type === 'if' ? '꺼짐 · 조건 없이 모두 참 쪽으로 통과' : '꺼짐 · 그대로 통과'}) : null,
    rb ? h('div', {class: 'fst bad', title: (rb.every(isUnv) ? '다른 프로젝트에서 붙여 넣어 맞는지 확인해야 하는 참조: '
        : '이 노드가 참조하는 값을 찾을 수 없습니다: ') + rb.join(', ') + '. 이대로는 실행되지 않습니다.',
      text: (rb.every(isUnv) ? '⚠ 참조 확인 필요: ' : '⚠ 참조 끊김: ') + rb.join(', ')}) : null,
    sm ? h('div', {class: 'fst ' + (sm.error ? 'bad' : 'ok'), title: sm.error || sampleLine(sm), text: sampleLine(sm)}) : null,
    st ? h('div', {class: 'fst' + (st.fail ? ' bad' : ''), text: '최근 실행: 입력 ' + st.in + ' · 출력 ' + st.out + (st.fail ? ' · 실패 ' + st.fail : '')}) : null,
    h('span', {class: 'pin in', title: '이전 노드의 출력 포트를 끌어 여기에 놓으면 연결됩니다'}),
    outPins(n));
}
function drawCanvas(){
  const box = $('fnodes'), f = F.flow;
  F.refbad = refProblems();
  F.sels = (F.sels || []).filter(x => fnode(x));
  F.sel = F.sels.length === 1 ? F.sels[0] : null;
  renderSelInfo();
  setKids(box);
  const empty = !f || !f.nodes.length;
  $('fempty').classList.toggle('hide', !empty);
  $('femptystart').classList.toggle('hide', !f);
  $('femptynew').classList.toggle('hide', !!f);
  $('fhint').classList.toggle('hide', empty);
  renderTodo();
  let W = 0, H = 0;
  (f ? f.nodes : []).forEach(n => { box.append(nodeCard(n)); W = Math.max(W, n.x + NW + 160); H = Math.max(H, n.y + 220); });
  $('fworld').style.width = W + 'px'; $('fworld').style.height = H + 'px';
  drawWires();
}
function refreshCard(id){
  const old = Array.from($('fnodes').children).find(x => x.dataset.id === id), n = fnode(id);
  F.refbad = refProblems();
  if (old && n) old.replaceWith(nodeCard(n));
  drawWires();
}
function refFields(n){      // 이 노드가 이전 노드에서 받아 쓰는 필드 이름들(선 위에 표시)
  const out = [];
  refSpans(JSON.stringify(n)).forEach(r => {
    const m = r[2].match(/^n\d+\s*:([\s\S]+)$/);
    if (!m) return;
    let p = refBase(m[1]).split(':').pop();
    if (p.indexOf('|') >= 0) p = p.split('|')[1] || p;
    p = p.split('.').pop();
    if (p && out.indexOf(p) < 0) out.push(p);
  });
  return out;
}
function svgEl(tag, attrs){
  const el = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const k in attrs){ if (k === 'text') el.textContent = attrs[k]; else el.setAttribute(k, attrs[k]); }
  return el;
}
function curve(x1, y1, x2, y2){
  const dx = Math.max(40, Math.abs(x2 - x1) / 2);
  return 'M' + x1 + ',' + y1 + ' C' + (x1 + dx) + ',' + y1 + ' ' + (x2 - dx) + ',' + y2 + ' ' + x2 + ',' + y2;
}
function drawWires(){
  const svg = $('fwires');
  svg.textContent = '';
  if (!F.flow) return;
  const above = {};     // 이름표를 카드 위에 이미 적은 노드(들어오는 선이 여럿이어도 한 번만)
  const order = {};     // 갈래 순번: 엔진이 도는 순서(캔버스에서 위, 같은 높이면 왼쪽부터)
  F.flow.nodes.forEach(m => {
    const ks = kidsOf(m.id).map(fnode).filter(Boolean);
    if (ks.length < 2) return;
    ks.sort((p, q) => ((p.y || 0) - (q.y || 0)) || ((p.x || 0) - (q.x || 0)));
    ks.forEach((k, i) => { order[m.id + '>' + k.id] = [i + 1, ks.length]; });
  });
  F.flow.edges.forEach(e => {
    const a = fnode(e[0]), b = fnode(e[1]);
    if (!a || !b) return;
    const port = a.type === 'if' ? (e[2] || 'true') : '';
    const x1 = a.x + NW, y1 = a.y + pinY(port), x2 = b.x, y2 = b.y + PIN_Y, d = curve(x1, y1, x2, y2);
    const g = svgEl('g', {class: 'wire' + (port ? ' w-' + port : '')});
    g.append(svgEl('path', {d: d, class: 'whit'}), svgEl('path', {d: d, class: 'wp'}));
    const x = svgEl('g', {class: 'wx', 'data-a': e[0], 'data-b': e[1], transform: 'translate(' + (x1 + x2) / 2 + ',' + (y1 + y2) / 2 + ')'});
    x.append(svgEl('title', {text: e[0] + ' → ' + e[1] + ' 연결 끊기'}), svgEl('circle', {r: 9}), svgEl('text', {y: 5, 'text-anchor': 'middle', text: '×'}));
    const fs = b.type === 'split' ? [] : refFields(b);
    if (fs.length){
      // 선 위(노드 사이)에 들어가면 거기에, 좁으면 그 값을 쓰는 카드(b) 바로 위에 적는다.
      // 두 카드 사이 위쪽에 적으면 옆으로 가는 다른 선의 이름표처럼 보여서다. 전체 목록은 선에 마우스를 올리면 보인다
      const wd = t => Array.from(t).reduce((w, c) => w + (c.charCodeAt(0) > 255 ? 11 : 6.6), 0);
      const mk = k => fs.slice(0, k).join(' · ') + (fs.length > k ? ' …' : '');
      const gap = x2 - x1 - 12;
      let k = Math.min(3, fs.length), txt = mk(k), lx = (x1 + x2) / 2, ly = (y1 + y2) / 2 - 13;
      if (wd(txt) > gap){
        lx = b.x + NW / 2; ly = b.y - 5;
        while (wd(txt) > NW && k > 1){ k--; txt = mk(k); }
        while (wd(txt) > NW && txt.length > 3) txt = txt.slice(0, -3) + '…';
        if (above[b.id]) txt = '';
        above[b.id] = 1;
      }
      g.append(svgEl('title', {text: b.id + '이(가) 앞에서 받아 쓰는 값: ' + fs.join(', ')}));
      if (txt) g.append(svgEl('text', {class: 'wlabel', x: lx, y: ly, 'text-anchor': 'middle', text: txt}));
    }
    const od = order[a.id + '>' + b.id];
    if (od){
      const t = 0.84, u = 1 - t, dx = Math.max(40, Math.abs(x2 - x1) / 2);
      const bx = u * u * u * x1 + 3 * u * u * t * (x1 + dx) + 3 * u * t * t * (x2 - dx) + t * t * t * x2;
      const by = u * u * u * y1 + 3 * u * u * t * y1 + 3 * u * t * t * y2 + t * t * t * y2;
      const o = svgEl('g', {class: 'worder', transform: 'translate(' + bx + ',' + by + ')'});
      o.append(svgEl('title', {text: '실행 순서 ' + od[0] + '/' + od[1] + ' — ' + a.id + '에서 갈래가 여럿이면 캔버스에서 위에 있는 노드부터'
        + '(같은 높이면 왼쪽부터) 차례로 실행합니다. 순서를 바꾸려면 카드를 위아래로 옮기세요.'}),
        svgEl('circle', {r: 8}), svgEl('text', {y: 4, 'text-anchor': 'middle', text: String(od[0])}));
      g.append(o);
    }
    g.append(x);
    svg.append(g);
  });
  if (F.draft){
    const a = fnode(F.draft.from);
    if (a) svg.append(svgEl('path', {d: curve(a.x + NW, a.y + pinY(F.draft.port), F.draft.x, F.draft.y), class: 'wp draft'}));
  }
}
function isSel(id){ return (F.sels || []).indexOf(id) >= 0; }
function setSel(ids){
  F.sels = (ids || []).filter((x, i, a) => x && fnode(x) && a.indexOf(x) === i);
  F.sel = F.sels.length === 1 ? F.sels[0] : null;
  Array.from($('fnodes').children).forEach(x => x.classList.toggle('sel', F.sels.indexOf(x.dataset.id) >= 0));
  renderSelInfo();
}
function selectNode(id){ setSel(id ? [id] : []); }
function renderSelInfo(){
  const ids = F.sels || [], info = $('fselinfo'), del = $('fseldel');
  $('fnodes').classList.toggle('multi', ids.length > 1);
  if (!info) return;
  info.classList.toggle('hide', !ids.length); del.classList.toggle('hide', !ids.length);
  info.textContent = ids.length === 1 ? nlabel(ids[0]) + ' 선택 — 두 번 눌러 열기 · Delete 삭제 · F2 이름'
    : ids.length + '개 선택됨 — 함께 끌어 옮기기 · Delete 삭제';
  del.textContent = ids.length > 1 ? ids.length + '개 선택 삭제' : '선택 삭제';
}
function worldXY(e){ const r = $('fworld').getBoundingClientRect(); return {x: e.clientX - r.left, y: e.clientY - r.top}; }
/* 캔버스 조작: 누르기=선택(두 번 누르기·Enter=열기), Ctrl·Shift+누르기=선택에 넣고 빼기, 빈 곳 끌기=사각형 선택,
   선택한 노드 끌기=함께 옮기기, Space+끌기·가운데 버튼 끌기=화면 이동 */
let SPACE = false, LASTCLICK = {id: null, t: 0};
function cardEl(id){ return Array.from($('fnodes').children).find(x => x.dataset.id === id) || null; }
function openNode(id){ const n = fnode(id); if (!n) return; selectNode(id); if (n.type === 'note') startNoteEdit(id); else openEditor(id); }
function grab(e){ try { $('fworld').setPointerCapture(e.pointerId); } catch (er){} }
$('fworld').addEventListener('mousedown', e => { if (e.button === 1) e.preventDefault(); });     // 가운데 버튼의 자동 스크롤 막기
$('fworld').addEventListener('pointerdown', e => {
  if (!F.flow || DRAG) return;
  if (e.target.closest('#fnodemenu') || e.target.closest('#fctxmenu') || e.target.closest('.frename') || e.target.closest('.fnoteed')) return;
  // 단추·입력칸에 남은 포커스를 풀어 Space·Enter·Delete가 캔버스에 가게 한다(누르기를 막아 포커스가 저절로 옮겨 가지 않음)
  const ae = document.activeElement;
  if (ae && ae !== document.body && ae.blur) ae.blur();
  if (e.button === 1 || (e.button === 0 && SPACE)){
    e.preventDefault();
    const c = $('fcanvas');
    DRAG = {kind: 'pan', sx: e.clientX, sy: e.clientY, sl: c.scrollLeft, st: c.scrollTop};
    c.classList.add('panning');
    grab(e);
    return;
  }
  if (e.button !== 0) return;
  closeNodeMenu();
  const card = e.target.closest('.fnode');
  if (!card){
    if (e.target.closest('.wx')) return;
    const p = worldXY(e);
    DRAG = {kind: 'box', x0: p.x, y0: p.y, add: e.shiftKey || e.ctrlKey || e.metaKey, base: (F.sels || []).slice(), moved: false};
    grab(e);
    return;
  }
  const id = card.dataset.id;
  e.preventDefault();
  if (e.target.closest('.fdel')){ delNodes([id]); return; }
  if (e.target.closest('.fren')){ selectNode(id); startRename(id); return; }
  if (e.target.closest('.foff')){ toggleOff(id); return; }
  const pin = e.target.closest('.pin.out');
  if (!pin && (e.ctrlKey || e.metaKey || e.shiftKey)){
    setSel(isSel(id) ? F.sels.filter(x => x !== id) : (F.sels || []).concat([id]));
    return;
  }
  const multi = isSel(id) && F.sels.length > 1 && !pin;
  if (!multi) selectNode(id);
  DRAG = pin ? {kind: 'wire', from: id, port: pin.dataset.port || '', sx: e.clientX, sy: e.clientY, moved: false}
    : {kind: 'move', id: id, sx: e.clientX, sy: e.clientY, moved: false, multi: multi,
       orig: (multi ? F.sels : [id]).filter(k => fnode(k)).map(k => [k, fnode(k).x, fnode(k).y])};
  grab(e);
});
$('fworld').addEventListener('pointermove', e => {
  if (!DRAG) return;
  if (DRAG.kind === 'pan'){
    const c = $('fcanvas');
    c.scrollLeft = DRAG.sl - (e.clientX - DRAG.sx); c.scrollTop = DRAG.st - (e.clientY - DRAG.sy);
    return;
  }
  if (DRAG.kind === 'box'){
    const p = worldXY(e);
    if (!DRAG.moved && Math.abs(p.x - DRAG.x0) + Math.abs(p.y - DRAG.y0) < 5) return;
    DRAG.moved = true;
    const x = Math.min(p.x, DRAG.x0), y = Math.min(p.y, DRAG.y0), w = Math.abs(p.x - DRAG.x0), hh = Math.abs(p.y - DRAG.y0);
    let r = $('fselrect');
    if (!r){ r = h('div', {id: 'fselrect'}); $('fworld').append(r); }
    r.style.left = x + 'px'; r.style.top = y + 'px'; r.style.width = w + 'px'; r.style.height = hh + 'px';
    // 사각형에 조금이라도 걸친 카드(메모 포함)
    const hit = Array.from($('fnodes').children).filter(cd => cd.offsetLeft < x + w && cd.offsetLeft + cd.offsetWidth > x
      && cd.offsetTop < y + hh && cd.offsetTop + cd.offsetHeight > y).map(cd => cd.dataset.id);
    setSel(DRAG.add ? DRAG.base.concat(hit.filter(k => DRAG.base.indexOf(k) < 0)) : hit);
    return;
  }
  if (DRAG.kind === 'move'){
    const dx = e.clientX - DRAG.sx, dy = e.clientY - DRAG.sy;
    if (!DRAG.moved && Math.abs(dx) + Math.abs(dy) < 5) return;
    if (!DRAG.moved){ DRAG.moved = true; histPush(); }     // 옮기기 전 모양을 한 장 남겨 Ctrl+Z 한 번에 돌아가게
    const one = DRAG.orig.length === 1;
    // 여럿이면 서로 간격을 그대로 두고 10px씩 옮긴다(맨 왼쪽·위 노드가 0에 닿으면 거기서 멈춤)
    const minX = Math.min.apply(null, DRAG.orig.map(o => o[1])), minY = Math.min.apply(null, DRAG.orig.map(o => o[2]));
    const sx = Math.max(-minX, Math.round(dx / 10) * 10), sy = Math.max(-minY, Math.round(dy / 10) * 10);
    DRAG.orig.forEach(o => {
      const m = fnode(o[0]);
      if (!m) return;
      m.x = one ? Math.max(0, Math.round((o[1] + dx) / 10) * 10) : o[1] + sx;
      m.y = one ? Math.max(0, Math.round((o[2] + dy) / 10) * 10) : o[2] + sy;
      const el = cardEl(o[0]);
      if (el){ el.style.left = m.x + 'px'; el.style.top = m.y + 'px'; }
    });
    drawWires();
    return;
  }
  if (!DRAG.moved && Math.abs(e.clientX - DRAG.sx) + Math.abs(e.clientY - DRAG.sy) < 5) return;
  DRAG.moved = true;
  const p = worldXY(e);
  F.draft = {from: DRAG.from, port: DRAG.port, x: p.x, y: p.y};
  drawWires();
});
$('fworld').addEventListener('pointerup', e => {
  const d = DRAG; DRAG = null;
  if (!d) return;
  if (d.kind === 'pan'){ $('fcanvas').classList.remove('panning'); return; }
  if (d.kind === 'box'){
    const r = $('fselrect'); if (r) r.remove();
    if (!d.moved && !d.add) selectNode(null);
    return;
  }
  if (d.kind === 'move'){
    if (d.moved){ dirty(); drawCanvas(); return; }
    const now = Date.now();
    if (LASTCLICK.id === d.id && now - LASTCLICK.t < 450){ LASTCLICK = {id: null, t: 0}; openNode(d.id); return; }
    LASTCLICK = {id: d.id, t: now};
    if (d.multi) selectNode(d.id);      // 여러 개를 고른 채 한 카드를 그냥 누르면 그것만 고름
    return;
  }
  F.draft = null;
  const t = document.elementFromPoint(e.clientX, e.clientY);
  const card = t && t.closest ? t.closest('.fnode') : null;
  if (card && card.dataset.id !== d.from) connect(d.from, card.dataset.id, d.port);
  else {
    // 빈 곳에 놓았거나 동그라미를 한 번 눌렀으면: 이어서 만들 노드를 고르게 한다
    const a = fnode(d.from);
    if (d.moved && !card) nodeMenu(d.from, d.port, worldXY(e), true);
    else nodeMenu(d.from, d.port, {x: a.x + NW + 46, y: a.y + pinY(d.port) - 18});
  }
  drawWires();
});
function cancelDrag(){
  const d = DRAG; DRAG = null; F.draft = null;
  const r = $('fselrect'); if (r) r.remove();
  $('fcanvas').classList.remove('panning');
  if (!d) return;
  if (d.kind === 'box') setSel(d.base);
  if (d.kind === 'move' && d.moved){ d.orig.forEach(o => { const m = fnode(o[0]); if (m){ m.x = o[1]; m.y = o[2]; } }); drawCanvas(); }
  else drawWires();
}
$('fworld').addEventListener('pointercancel', cancelDrag);
$('fworld').addEventListener('click', e => {
  const x = e.target.closest('.wx');
  if (!x || !F.flow) return;
  cutEdge(x.getAttribute('data-a'), x.getAttribute('data-b'));
});
function cutEdge(a, b){
  histPush();
  F.flow.edges = F.flow.edges.filter(ed => !(ed[0] === a && ed[1] === b));
  dirty(); drawCanvas();
  const users = refUsersBelow(b);
  fmsg(a + ' → ' + b + ' 연결을 끊었습니다.' + (users.length ? ' 이제 ' + users.join(', ') + '의 참조가 앞쪽 노드를 찾지 못합니다(빨간 표시).' : ''),
    users.length ? 'warn' : '', undoBtn());
}
function flipPort(a, b){     // 조건 분기 선을 참↔거짓 출력으로 옮긴다
  const e = F.flow.edges.find(x => x[0] === a && x[1] === b);
  if (!e || (fnode(a) || {}).type !== 'if') return;
  histPush();
  e[2] = (e[2] || 'true') === 'true' ? 'false' : 'true';
  dirty(); drawCanvas();
  fmsg(a + ' → ' + b + ' 연결을 ' + PORTS[e[2]] + ' 출력으로 옮겼습니다.', 'ok', undoBtn());
}
function edgeTo(a, b, port){
  return (fnode(a) || {}).type === 'if' ? [a, b, port || 'true'] : [a, b];
}
function connect(a, b, port){
  if (!a || !b || a === b) return;
  if ((fnode(a) || {}).type === 'note' || (fnode(b) || {}).type === 'note'){ fmsg('메모는 선으로 잇지 않습니다.', 'warn'); return; }
  if (ancestors(a).indexOf(b) >= 0){ fmsg('이렇게 연결하면 순환이 생깁니다. ' + b + '는 이미 ' + a + '의 앞쪽에 있습니다.', 'err'); return; }
  const had = parentOf(b), old = F.flow.edges.find(x => x[1] === b);
  if (had === a && (fnode(a).type !== 'if' || (old[2] || 'true') === (port || 'true'))) return;
  histPush();
  F.flow.edges = F.flow.edges.filter(x => x[1] !== b);
  F.flow.edges.push(edgeTo(a, b, port));
  dirty(); drawCanvas();
  fmsg(a + (fnode(a).type === 'if' ? '(' + PORTS[port || 'true'] + ')' : '') + ' → ' + b + ' 연결했습니다'
    + (had && had !== a ? ' (' + had + '에서 오던 연결은 끊었습니다. 노드마다 입력 연결은 하나입니다)' : '') + '.', 'ok');
}
function nodeMenu(from, port, p, drop){     // drop: 빈 곳에 끌어다 놓은 자리에 노드를 둠
  closeNodeMenu();
  const a = fnode(from);
  const head = a ? nlabel(from) + (a.type === 'if' ? ' (' + PORTS[port || 'true'] + ')' : '') + ' 다음에 추가' : '노드 추가';
  const m = h('div', {id: 'fnodemenu', style: 'left:' + Math.max(0, p.x) + 'px;top:' + Math.max(0, p.y) + 'px'},
    h('div', {class: 'small muted', style: 'padding:2px 8px 4px', text: head}),
    Object.keys(TYPES).filter(t => t !== 'note').map(t => h('button', {title: TYPE_HELP[t], onclick: () => {
      closeNodeMenu();
      const n = addNode(t, from || null, port, drop ? p : null);
      if (n){ showCard(n.id); openEditor(n.id); }
    }}, h('span', {class: 'dot ty-' + t}), TYPES[t])));
  $('fworld').append(m);
  // 노드가 캔버스 가장자리에 있으면 메뉴가 화면 밖에 열리므로 보이는 곳까지 캔버스를 스크롤
  m.scrollIntoView({block: 'nearest', inline: 'nearest'});
}
function showCard(id){     // 새로 만든 노드가 캔버스 밖에 있으면 보이도록 스크롤
  const card = Array.from($('fnodes').children).find(x => x.dataset.id === id);
  if (card) card.scrollIntoView({block: 'nearest', inline: 'nearest'});
}
function closeNodeMenu(){ const m = $('fnodemenu'); if (m) m.remove(); }
function toggleOff(id){
  const n = fnode(id);
  if (!n || n.type === 'note') return;
  histPush();
  if (n.off) delete n.off; else n.off = true;
  dirty(); refreshCard(id);
  if (ED.id === id) renderEdHead();
  const users = n.off ? offUsers(id) : [];
  fmsg(nlabel(id) + (n.off ? ' 노드를 껐습니다 — ' + (n.type === 'if' ? '조건 없이 모두 참 쪽으로 통과.' : '그대로 통과.')
    + (users.length ? ' ⚠ ' + users.join(', ') + '이(가) 이 노드의 값을 써서 실행이 막힙니다.' : '') : ' 노드를 다시 켰습니다.'),
    n.off && users.length ? 'warn' : 'ok', undoBtn());
}
function startNoteEdit(id){
  const card = Array.from($('fnodes').children).find(x => x.dataset.id === id), n = fnode(id);
  if (!card || !n) return;
  const box = card.querySelector('.fnote'), ta = h('textarea', {class: 'fnoteed', rows: 5, placeholder: '메모 — 이 프로젝트에 대해 남겨 둘 설명'});
  if (!box) return;
  ta.value = n.text || '';
  box.replaceWith(ta);
  ta.focus();
  let done = false;
  const fin = ok => { if (done) return; done = true; if (ok && ta.value !== (n.text || '')){ n.text = ta.value; dirty(); } refreshCard(id); };
  ta.addEventListener('keydown', e => { e.stopPropagation(); if (e.key === 'Escape') fin(false); });
  ta.addEventListener('blur', () => fin(true));
}
function startRename(id){
  const card = Array.from($('fnodes').children).find(x => x.dataset.id === id), n = fnode(id);
  if (!card || !n) return;
  const b = card.querySelector('.fh b'), inp = h('input', {class: 'frename', title: 'Enter: 확정 · Esc: 취소'});
  inp.value = n.name || '';
  b.replaceWith(inp);
  inp.focus(); inp.select();
  let done = false;
  const fin = ok => {
    if (done) return;
    done = true;
    if (ok && inp.value.trim() !== (n.name || '')){ n.name = inp.value.trim() || TYPES[n.type]; dirty(); }
    refreshCard(id);
  };
  inp.addEventListener('keydown', e => { e.stopPropagation(); if (e.key === 'Enter') fin(true); else if (e.key === 'Escape') fin(false); });
  inp.addEventListener('blur', () => fin(true));
}
function lastLeaf(){
  const leaves = F.flow.nodes.filter(n => n.type !== 'note' && !kidsOf(n.id).length);
  leaves.sort((p, q) => (q.x - p.x) || (q.y - p.y));
  return leaves.length ? leaves[0].id : null;
}
function addNode(type, from, port, pos){
  const f = F.flow;
  if (!f) return null;
  histPush();
  const id = nextId();
  const src = from !== undefined ? from : (F.sel && fnode(F.sel) && fnode(F.sel).type !== 'note' ? F.sel : lastLeaf());
  const a = src ? fnode(src) : null;
  if (a && a.type === 'if' && !port){     // 조건 분기 뒤: 참 출력이 이미 이어져 있으면 거짓 출력으로
    const used = f.edges.filter(x => x[0] === a.id).map(x => x[2] || 'true');
    port = used.indexOf('true') >= 0 && used.indexOf('false') < 0 ? 'false' : 'true';
  }
  const snap = v => Math.max(0, Math.round(v / 10) * 10);
  const n = Object.assign({id: id, type: type, name: TYPES[type],
    x: pos ? snap(pos.x) : (a ? a.x + NW + (a.type === 'if' ? 80 : 50) : 40), y: pos ? snap(pos.y) : (a ? a.y + (port === 'false' ? 110 : 0) : 60)}, DEFAULTS[type]());
  while (f.nodes.some(m => Math.abs(m.x - n.x) < 120 && Math.abs(m.y - n.y) < 80)) n.y += 110;
  f.nodes.push(n);
  if (a && type !== 'note') f.edges.push(edgeTo(a.id, id, port));
  if (type === 'dedupe'){ const s = keySuggestions(id); if (s.length) n.key = s[0].expr; }
  F.sel = id; F.sels = [id];
  dirty(); drawCanvas();
  return n;
}
function addTemplate(){
  if (!F.flow) return;
  histPush();       // 템플릿 전체를 Ctrl+Z 한 번에 걷어 내도록 노드마다 남기지 않는다
  HIST.hold = true;
  let a, e;
  try {
    a = addNode('request', null); a.name = '목록 조회';
    a.paging.max = 2000;
    const b = addNode('split', a.id); b.name = '항목 추출';
    const c = addNode('dedupe', b.id);
    const d = addNode('request', c.id); d.name = '메일 다운로드';
    e = addNode('save', d.id); e.name = '저장';
  } finally { HIST.hold = false; }
  e.as = 'eml';     // 메일 수집: eml이 아닌 응답(오류 JSON·안내 화면)을 저장하고 수집됨으로 기록하지 않도록
  F.sel = a.id; F.sels = [a.id];
  dirty(); drawCanvas();
  fmsg('메일 수집 템플릿을 추가했습니다. 오른쪽 아래 "남은 할 일"을 위에서부터 채우세요 — 먼저 목록 조회에 목록 요청 원문.', 'ok');
}
/* 남은 할 일: 요청 원문·항목 배열·키·메일 번호 연결·페이지 넘기기. 누르면 그 노드 편집 창. ×로 닫으면 새 할 일이 생길 때까지 숨김 */
function todoItems(){
  const f = F.flow, out = [];
  if (!f) return out;
  f.nodes.forEach(n => {
    if (n.off || n.type === 'note') return;
    const anc = ancestors(n.id), sp = anc.find(a => (fnode(a) || {}).type === 'split');
    if (n.type === 'request'){
      const slots = Object.keys(n.slots || {}).map(k => n.slots[k] || {});
      if (!(n.raw || '').trim()) out.push([n.id, 'raw', sp ? '요청 원문 붙여 넣기 → 메일 번호를 항목 값에 연결' : '요청 원문 붙여 넣기']);
      else if (sp && !nodeRefs(n).some(r => anc.indexOf(r) >= 0 && (fnode(r) || {}).type === 'split'))
        out.push([n.id, 'link', '메일 번호 칸을 항목 값(' + sp + ')에 연결(파라미터 표의 "이전 노드 값 ▾")']);
      else if (!sp && !anc.some(a => (fnode(a) || {}).type === 'request')
        && !slots.some(c => c.src === 'page' || c.src === 'offset' || c.src === 'cursor' || (c.src === 'expr' && String(c.expr || '').indexOf('{{' + n.id + ':') >= 0)))
        out.push([n.id, 'page', '페이지 넘기기 확인(여러 페이지면 페이지 번호 칸을 "페이지 번호"로, 한 페이지면 그대로)', true]);
    } else if (n.type === 'split' && (n.mode || 'json') === 'json' && !n.path && !splitReady(n.id)){
      out.push([n.id, 'arr', '응답에서 항목 배열 고르기(이전 요청을 테스트한 뒤 출력 표에서)']);
    } else if (n.type === 'dedupe' && !(n.key || '').trim()){
      out.push([n.id, 'key', '키 고르기(메일 번호처럼 항목마다 다른 값)']);
    }
  });
  return out.filter(t => !t[3]).concat(out.filter(t => t[3]));     // 확인만 하면 되는 것(페이지 넘기기)은 뒤로
}
const TODO = {open: false};
function renderTodo(){
  const box = $('ftodo'), f = F.flow, items = todoItems();
  let hid = [];
  try { hid = JSON.parse(localStorage.getItem('ev.todo.' + (f ? f.id : '')) || '[]'); } catch (e){}
  const sig = items.map(t => t[0] + ':' + t[1]);
  if (!f || !f.nodes.length || !items.length || sig.every(k => hid.indexOf(k) >= 0)){ box.classList.add('hide'); return; }
  box.classList.remove('hide');
  box.classList.toggle('open', !!TODO.open);
  const link = t => h('a', {text: nlabel(t[0]), title: '편집 창 열기', onclick: () => openEditor(t[0])});
  setKids(box, h('span', {class: 'x', title: '닫기 — 새 할 일이 생기면 다시 보입니다', text: '×', onclick: () => {
      try { localStorage.setItem('ev.todo.' + f.id, JSON.stringify(sig)); } catch (e){}
      box.classList.add('hide'); }}),
    h('b', {class: 'tg', title: TODO.open ? '접기' : '모두 보기', text: (TODO.open ? '▾' : '▸') + ' 남은 할 일 ' + items.length,
      onclick: () => { TODO.open = !TODO.open; renderTodo(); }}),
    TODO.open ? h('ol', null, items.map(t => h('li', {class: t[3] ? 'soft' : ''}, link(t), ' — ' + t[2])))
      : h('span', null, ' · ', link(items[0]), ' — ' + items[0][2]));
}
function nodeRefs(m){     // 이 노드가 가리키는 노드 id: 설정 안의 {{nX:…}}와 항목 추출·저장의 '대상 응답'
  const out = [], re = /\{\{\s*(n\d+)\s*:/g, s = JSON.stringify(m);
  let r;
  while ((r = re.exec(s))) if (out.indexOf(r[1]) < 0) out.push(r[1]);
  if ((m.type === 'split' || m.type === 'save') && m.source && out.indexOf(m.source) < 0) out.push(m.source);
  return out;
}
function refUsers(id){     // 이 노드의 값을 참조하는 노드들
  return F.flow.nodes.filter(m => m.id !== id && m.type !== 'note' && (nodeRefs(m).indexOf(id) >= 0)).map(m => nlabel(m.id));
}
function offUsers(id){     // 이 노드를 끄면 막히는 켜진 노드들: 값을 참조하거나, "대상 응답"을 비워 두어 이 요청을 쓰는 노드
  const n = fnode(id);
  return F.flow.nodes.filter(m => m.id !== id && !m.off && m.type !== 'note' && (nodeRefs(m).indexOf(id) >= 0
    || (n && n.type === 'request' && !m.source && (m.type === 'save' || m.type === 'split')
        && ancestors(m.id).find(a => (fnode(a) || {}).type === 'request') === id))).map(m => nlabel(m.id));
}
function refUsersBelow(id){     // 선을 끊었을 때: 끊긴 쪽(id와 그 뒤)에서 앞쪽 노드를 참조하던 노드들
  const below = [id].concat(descendants(id)), bad = refProblems();
  return below.filter(k => bad[k]).map(k => nlabel(k));
}
function refProblems(){
  // 노드마다: 지운 노드나 앞쪽에 연결되지 않은 노드를 가리키는 {{nX:…}} 참조
  const out = {};
  if (!F.flow) return out;
  F.flow.nodes.forEach(n => {
    if (n.type === 'note') return;
    const anc = ancestors(n.id), refs = nodeRefs(n), seen = {};
    refs.forEach(r => {
      if (seen[r]) return;
      seen[r] = 1;
      const why = !fnode(r) ? r + '(지운 노드)' : anc.indexOf(r) < 0 ? nlabel(r) + '(앞쪽에 연결 안 됨)'
        : fnode(r).off && !n.off ? nlabel(r) + '(꺼 둔 노드)'
        : (n.unverified || []).indexOf(r) >= 0 ? nlabel(r) + UNV_TXT : '';
      if (why) (out[n.id] = out[n.id] || []).push(why);
    });
  });
  return out;
}
const UNV_TXT = '(다른 프로젝트에서 붙임 — 맞는지 확인)';
const isUnv = why => why.slice(-UNV_TXT.length) === UNV_TXT;
function refBlock(ids){     // 실행·테스트 전에: 걸리는 노드가 있으면 알리고 true
  const bad = refProblems(), hit = Object.keys(bad).filter(k => !ids || ids.indexOf(k) >= 0);
  if (!hit.length) return false;
  const unv = hit.some(k => bad[k].some(isUnv));
  fmsg('끊겼거나 확인이 필요한 참조가 있어 실행하지 않습니다: ' + hit.map(k => nlabel(k) + ' → ' + bad[k].join(', ')).join(' · ')
    + '. 노드 설정의 참조를 고치거나 선을 다시 이으세요' + (unv ? '(다른 프로젝트에서 붙인 참조는 편집 창에서 "맞음"을 누르면 됩니다)' : '')
    + '.', 'err', undoBtn());
  return true;
}
function delNodes(ids){
  ids = (ids || []).filter((x, i, a) => fnode(x) && a.indexOf(x) === i);
  if (!ids.length) return;
  const gone = {};
  ids.forEach(i => { gone[i] = 1; });
  // 남는 항목 추출·저장 가운데 지울 요청의 응답을 쓰던 것(직접 고른 것, 비워 두어 가장 가까운 이전 요청을 쓰던 것).
  // 그대로 두면 다른 요청의 응답(예: 메일 대신 목록)을 조용히 쓰게 되므로, 지운 노드를 계속 가리키게 해 다시 고를 때까지 실행을 막는다
  const pin = F.flow.nodes.filter(m => !gone[m.id] && (m.type === 'split' || m.type === 'save') && gone[m.source || nearestReq(m.id)])
    .map(m => [m, m.source || nearestReq(m.id)]);
  // 남는 노드 가운데 지울 노드의 값을 쓰는 것(함께 지우는 노드끼리의 참조는 빼고)
  const users = F.flow.nodes.filter(m => !gone[m.id] && m.type !== 'note' && (nodeRefs(m).some(r => gone[r]) || pin.some(p => p[0] === m)))
    .map(m => nlabel(m.id));
  const runs = ids.filter(i => fnode(i).type !== 'note');
  const one = fnode(ids[0]);
  const what = ids.length === 1 ? nlabel(ids[0]) + (one.type !== 'note' ? ' 노드' : /메모/.test(one.name || '메모') ? '' : ' 메모')
    : '선택한 ' + ids.length + '개(' + ids.slice(0, 3).map(nlabel).join(', ') + (ids.length > 3 ? ' 외' : '') + ')';
  const re = reconnectPlan(gone);
  if ((users.length || runs.length > 1) && !confirm(what + '를 삭제할까요? ' + (re.ok ? '(이전·다음 노드는 다시 이어 줍니다)' : '(연결도 함께 끊습니다)')
    + (users.length ? '\n\n주의: 남는 ' + users.join(', ') + '이(가) 지울 노드의 값' + (pin.length ? '·응답' : '') + '을 씁니다. '
      + '삭제하면 그 노드의 참조' + (pin.length ? '나 "대상 응답"' : '') + '을 다시 골라야 실행됩니다.' : '')
    + '\n\n잘못 지웠으면 Ctrl+Z(실행 취소)로 되살릴 수 있습니다.')) return;
  histPush();
  F.flow.nodes = F.flow.nodes.filter(n => !gone[n.id]);
  F.flow.edges = F.flow.edges.filter(x => !gone[x[0]] && !gone[x[1]]);
  if (re.ok) re.kids.forEach(k => F.flow.edges.push(edgeTo(re.p, k, re.port)));
  pin.forEach(p => { p[0].source = p[1]; });
  ids.forEach(i => { delete F.samples[i]; });
  if (ED.id && gone[ED.id]) closeEditor(true);     // 알림이 캔버스 쪽에 뜨도록 편집 창을 먼저 닫는다
  F.sels = (F.sels || []).filter(x => !gone[x]);
  dirty(); drawCanvas();
  fmsg(what + '를 삭제했습니다.' + re.say + (users.length ? ' ' + users.join(', ') + '이(가) 지운 노드의 값' + (pin.length ? '·응답' : '')
    + '을 써서 고칠 때까지 실행하지 않습니다(빨간 ⚠). 편집 창에서 참조' + (pin.length ? '나 "대상 응답"' : '') + '을 다시 고르세요.' : ''),
    users.length ? 'warn' : '', undoBtn());
}
function delNode(id){ delNodes([id]); }
function reconnectPlan(gone){
  // 지울 묶음의 앞뒤를 다시 이을 수 있는지: 들어오는 선이 하나이고, 묶음이 한 줄기이고, 참·거짓 양쪽이 이어진 조건 분기가 없을 때만
  const E = F.flow.edges, ins = E.filter(x => !gone[x[0]] && gone[x[1]]);
  const kids = E.filter(x => gone[x[0]] && !gone[x[1]]).map(x => x[1]).filter((k, i, a) => a.indexOf(k) === i);
  const r = {ok: false, kids: kids, p: null, port: '', say: ''};
  if (!kids.length) return r;
  const names = kids.join(', ');
  if (!ins.length){ r.say = ' 뒤에 있던 ' + names + '은(는) 이제 앞에 이어진 노드가 없습니다.'; return r; }
  const both = i => { const ps = E.filter(x => x[0] === i).map(x => x[2] || 'true'); return ps.indexOf('true') >= 0 && ps.indexOf('false') >= 0; };
  const heads = Object.keys(gone).filter(i => fnode(i) && fnode(i).type !== 'note' && !gone[parentOf(i)]);
  const why = ins.length > 1 ? '들어오는 선이 여럿이라' : heads.length !== 1 ? '서로 떨어진 노드를 함께 지워'
    : Object.keys(gone).some(i => (fnode(i) || {}).type === 'if' && both(i)) ? '참·거짓 양쪽이 이어진 조건 분기를 지워' : '';
  if (why){ r.say = ' 뒤에 있던 ' + names + '은(는) 연결이 끊겼습니다(' + why + ' 자동으로 잇지 않았습니다).'; return r; }
  r.ok = true; r.p = ins[0][0]; r.port = ins[0][2] || '';
  r.say = ' ' + r.p + ((fnode(r.p) || {}).type === 'if' ? '(' + PORTS[r.port || 'true'] + ')' : '') + ' → ' + names + '로 다시 이었습니다.';
  return r;
}

/* 노드 복사·붙여넣기·복제 — OS 클립보드는 쓰지 않는다(Burp에서 복사해 둔 원문을 덮지 않게) */
function clipGet(){
  try { const t = localStorage.getItem('ev.clip'); if (t){ const c = JSON.parse(t); if (c && (c.nodes || []).length) return c; } } catch (e){}
  return F.clip || null;
}
function clipMake(ids){
  const set = {};
  ids.forEach(i => { set[i] = 1; });
  return {flowId: F.flow.id, nodes: F.flow.nodes.filter(n => set[n.id]).map(n => JSON.parse(JSON.stringify(n))),
    edges: F.flow.edges.filter(x => set[x[0]] && set[x[1]]).map(x => x.slice())};
}
function copyNodes(ids){
  ids = (ids || []).filter(fnode);
  if (!ids.length) return;
  const c = clipMake(ids);
  F.clip = c;
  try { localStorage.setItem('ev.clip', JSON.stringify(c)); } catch (e){}
  fmsg((ids.length === 1 ? nlabel(ids[0]) : ids.length + '개 노드') + ' 복사 — 빈 곳에서 Ctrl+V(또는 우클릭 → 여기에 붙여넣기). 다른 프로젝트에도 붙일 수 있습니다.', 'ok');
}
function dupNodes(ids){ ids = (ids || []).filter(fnode); if (ids.length) pasteNodes(clipMake(ids), null, true); }
function pasteNodes(c, at, dup){
  if (!F.flow || !c || !(c.nodes || []).length) return;
  histPush();
  const f = F.flow, map = {}, other = c.flowId !== f.id, outside = [], dropped = [];
  // 새 번호는 묶음 밖 참조가 가리키는 번호를 건너뛴다(다른 프로젝트에 붙일 때 {{n1:…}}이 붙여 넣은 노드를 잘못 가리키지 않게)
  const inClip = {}, avoid = {};
  c.nodes.forEach(n => { inClip[n.id] = 1; });
  c.nodes.forEach(n => { if (n.type !== 'note') nodeRefs(n).forEach(r => { if (!inClip[r]) avoid[r] = 1; }); });
  c.nodes.forEach(n => { let id = nextId(); while (avoid[id]) id = nextId(); map[n.id] = id; });
  // 묶음 안 참조를 한 번에 새 번호로 바꾼다(차례로 바꾸면 n2→n3, n3→n4가 겹쳐 꼬인다). 묶음 밖 참조는 그대로 둔다
  const re = /\{\{(\s*)(n\d+)(\s*:)/g;
  let hits = 0;     // 새 번호로 바꾼 참조·선 수(알림 글에 쓴다)
  const fix = v => typeof v === 'string' ? v.replace(re, (all, s1, id, s2) => {
      if (map[id]){ hits++; return '{{' + s1 + map[id] + s2; }
      if (outside.indexOf(id) < 0) outside.push(id);
      return all;
    })
    : Array.isArray(v) ? v.map(fix)
    : v && typeof v === 'object' ? Object.keys(v).reduce((o, k) => { o[k] = fix(v[k]); return o; }, {}) : v;
  const minX = Math.min.apply(null, c.nodes.map(n => n.x || 0)), minY = Math.min.apply(null, c.nodes.map(n => n.y || 0));
  let dx = 0, dy = 0;
  if (at){ dx = Math.round(at.x / 10) * 10 - minX; dy = Math.round(at.y / 10) * 10 - minY; }
  else {     // 원래 자리에서 다른 카드와 겹치지 않을 때까지 아래로 내린다(카드가 포개져 선이 헷갈리지 않게)
    const hit = () => c.nodes.some(n => f.nodes.some(m => Math.abs(m.x - ((n.x || 0) + dx)) < NW && Math.abs(m.y - ((n.y || 0) + dy)) < 90));
    for (let g = 0; g < 60 && hit(); g++) dy += 110;
  }
  const newIds = Object.keys(map).map(k => map[k]);
  const made = c.nodes.map(n => {
    const m = n.type === 'note' ? JSON.parse(JSON.stringify(n)) : fix(n);     // 메모 글은 바꾸지 않는다
    m.id = map[n.id];
    m.x = Math.max(0, (n.x || 0) + dx); m.y = Math.max(0, (n.y || 0) + dy);
    if (m.source){
      if (map[n.source]){ m.source = map[n.source]; hits++; }
      else if (other){ dropped.push(n.source); delete m.source; }
      else if (outside.indexOf(n.source) < 0) outside.push(n.source);
    }
    if (other && m.type !== 'note'){
      // 다른 프로젝트에서 온 묶음 밖 참조는 이 프로젝트의 같은 번호 노드에 엉뚱하게 이어질 수 있다 → 확인할 때까지 실행을 막는다
      const outs = nodeRefs(m).filter(r => newIds.indexOf(r) < 0);
      if (outs.length) m.unverified = outs; else delete m.unverified;
    }
    return m;
  });
  f.nodes.push.apply(f.nodes, made);
  (c.edges || []).forEach(x => { if (map[x[0]] && map[x[1]]) hits++, f.edges.push(x.length > 2 ? [map[x[0]], map[x[1]], x[2]] : [map[x[0]], map[x[1]]]); });
  setSel(made.map(m => m.id));
  dirty(); drawCanvas(); showCard(made[0].id);
  const pairs = c.nodes.map(n => n.id + '→' + map[n.id]);
  const warn = outside.length > 0 || dropped.length > 0;
  fmsg((dup ? '복제했습니다' : other ? '다른 프로젝트에서 붙여 넣었습니다' : '붙여 넣었습니다') + ' (' + pairs.slice(0, 4).join(', ')
    + (pairs.length > 4 ? ' 외 ' + (pairs.length - 4) + '개' : '') + ').'
    + (outside.length ? other
      ? ' ⚠ ' + outside.join(', ') + ' 참조는 원래 프로젝트 것입니다 — 고치거나 편집 창에서 "맞음"을 누르기 전에는 실행하지 않습니다.'
      : ' ' + outside.join(', ') + ' 참조는 그대로 — 새 노드를 그 노드 뒤에 이으면 실행됩니다.' : '')
    + (dropped.length ? ' 대상 응답(' + dropped.join(', ') + ')은 비웠으니 다시 고르세요.' : ''), warn ? 'warn' : 'ok', undoBtn());
}

/* 선 위에 노드 끼워 넣기: 앞 → 새 노드 → 뒤 */
function insertOnWire(a, b, type){
  const f = F.flow, A = fnode(a), B = fnode(b), e = f.edges.find(x => x[0] === a && x[1] === b);
  if (!A || !B || !e) return;
  histPush();
  const id = nextId(), gapA = A.type === 'if' ? 80 : 50, gapN = type === 'if' ? 80 : 50;
  const n = Object.assign({id: id, type: type, name: TYPES[type], x: Math.round((A.x + NW + gapA) / 10) * 10, y: B.y}, DEFAULTS[type]());
  const need = n.x + NW + gapN - B.x, push = need > 0 ? Math.ceil(need / 10) * 10 : 0;
  if (push) [b].concat(descendants(b)).forEach(k => { const m = fnode(k); if (m) m.x += push; });
  // 요청을 끼워 넣으면 뒤쪽 항목 추출·저장 가운데 "대상 응답"을 비워 둔 것이 쓰는 응답이 새 요청으로 바뀐다
  const moved = type !== 'request' ? [] : [b].concat(descendants(b)).map(fnode)
    .filter(m => m && (m.type === 'split' || m.type === 'save') && !m.source && nearestReq(m.id) && ancestors(b).indexOf(nearestReq(m.id)) >= 0)
    .map(m => [m, nearestReq(m.id)]);
  f.nodes.push(n);
  f.edges = f.edges.filter(x => x !== e);
  f.edges.push(edgeTo(a, id, e[2]), edgeTo(id, b, 'true'));
  if (type === 'dedupe'){ const s = keySuggestions(id); if (s.length) n.key = s[0].expr; }
  F.sel = id; F.sels = [id];
  dirty(); drawCanvas(); showCard(id);
  openEditor(id);       // 먼저 열어야 아래 안내가 편집 창 안에 보인다(캔버스 쪽 알림은 편집 창에 가려짐)
  const keep = moved.length ? h('button', {text: '전처럼 ' + moved.map(p => p[1]).filter((x, i, l) => l.indexOf(x) === i).join(', ') + ' 응답 쓰기', onclick: () => {
    histPush();
    moved.forEach(p => { if (fnode(p[0].id) && !p[0].source) p[0].source = p[1]; });
    dirty(); drawCanvas();
    fmsg('전처럼 ' + moved.map(p => nlabel(p[0].id) + ' ← ' + p[1] + ' 응답').join(', ') + '으로 고정했습니다(편집 창의 "대상 응답"에서 바꿀 수 있음).', 'ok', undoBtn());
  }}) : null;
  fmsg(a + ' → ' + id + ' → ' + b + ' 순서로 ' + TYPES[type] + ' 노드를 끼워 넣었습니다.' + (type === 'if' ? ' ' + b + '는 참 출력에 이었습니다.' : '')
    + (push ? ' 자리를 내려고 ' + b + '와 그 다음 노드를 오른쪽으로 옮겼습니다.' : '')
    + (moved.length ? ' ⚠ 이제 ' + moved.map(p => nlabel(p[0].id)).join(', ') + '이(가) 새 요청 ' + id + '의 응답을 씁니다(전에는 '
      + moved.map(p => p[1]).filter((x, i, l) => l.indexOf(x) === i).join(', ') + ').' : ''),
    moved.length ? 'warn' : 'ok', keep ? [keep, undoBtn()] : undoBtn());
}

/* 우클릭 메뉴 — 항목: {t 글, k 단축키, fn, dis, danger, tip, dot, sub(하위 항목을 돌려주는 함수), subHead}, '-'는 구분선 */
function closeCtx(){ const m = $('fctxmenu'); if (m) m.remove(); }
function ctxMenu(p, head, items){
  closeCtx(); closeNodeMenu();
  const m = h('div', {id: 'fctxmenu', role: 'menu'});
  const place = () => {     // 보이는 캔버스 안에 들어오게
    const c = $('fcanvas'), cr = c.getBoundingClientRect(), wr = $('fworld').getBoundingClientRect();
    const vx = cr.left - wr.left, vy = cr.top - wr.top;
    m.style.left = Math.max(vx + 4, Math.min(p.x, vx + c.clientWidth - m.offsetWidth - 4)) + 'px';
    m.style.top = Math.max(vy + 4, Math.min(p.y, vy + c.clientHeight - m.offsetHeight - 4)) + 'px';
  };
  const fill = (hd, list, back) => {
    setKids(m);
    if (hd) m.append(h('div', {class: 'small muted mhead', text: hd, title: hd}));
    if (back) m.append(h('button', {onclick: () => { fill(head, items); place(); }}, h('span', {text: '← 뒤로'})));
    list.forEach(it => {
      if (!it) return;
      if (it === '-'){ m.append(h('hr')); return; }
      m.append(h('button', {class: it.danger ? 'danger' : null, title: it.tip || null, disabled: !!it.dis, role: 'menuitem', onclick: () => {
        if (it.sub){ fill(it.subHead || it.t, it.sub(), true); place(); return; }
        closeCtx(); it.fn();
      }}, it.dot ? h('span', {class: 'dot ty-' + it.dot}) : null, h('span', {text: it.t + (it.sub ? ' ▸' : '')}), it.k ? h('span', {class: 'kbd', text: it.k}) : null));
    });
  };
  fill(head, items);
  $('fworld').append(m);
  place();
}
function ctxNode(id, p){
  const n = fnode(id);
  if (!n) return;
  const tail = ['-', {t: '복제', k: 'Ctrl+D', fn: () => dupNodes([id])}, {t: '복사', k: 'Ctrl+C', fn: () => copyNodes([id])},
    '-', {t: '삭제', k: 'Delete', danger: true, fn: () => delNodes([id])}];
  if (n.type === 'note'){
    ctxMenu(p, nlabel(id), [{t: '메모 편집', k: 'Enter', fn: () => startNoteEdit(id)}, {t: '이름 바꾸기', k: 'F2', fn: () => startRename(id)}].concat(tail));
    return;
  }
  const ports = n.type === 'if' ? ['true', 'false'] : [''];
  ctxMenu(p, nlabel(id), [{t: '편집', k: 'Enter', fn: () => openNode(id)}, {t: '이 노드까지 테스트', fn: () => runTest(id)}]
    .concat(ports.map(pt => ({t: pt ? PORTS[pt] + ' 출력에 노드 추가…' : '다음에 노드 추가…', fn: () => nodeMenu(id, pt, p)})),
      [{t: n.off ? '다시 켜기' : '끄기', tip: n.off ? '' : '실행할 때 하는 일 없이 항목을 그대로 다음 노드로 넘깁니다', fn: () => toggleOff(id)},
       {t: '이름 바꾸기', k: 'F2', fn: () => startRename(id)}], tail));
}
function setOffMany(ids, off){
  histPush();
  ids.forEach(i => { const n = fnode(i); if (n){ if (off) n.off = true; else delete n.off; } });
  dirty(); drawCanvas();
  const users = off ? [].concat.apply([], ids.map(offUsers)).filter((x, i, a) => a.indexOf(x) === i) : [];
  fmsg(ids.length + '개 노드를 ' + (off ? '껐습니다 — 그대로 통과.' : '다시 켰습니다.')
    + (users.length ? ' ⚠ ' + users.join(', ') + '이(가) 끈 노드의 값을 써서 실행이 막힙니다.' : ''), users.length ? 'warn' : 'ok', undoBtn());
}
function ctxMulti(p){
  const ids = (F.sels || []).filter(fnode), runs = ids.filter(i => fnode(i).type !== 'note'), anyOn = runs.some(i => !fnode(i).off);
  ctxMenu(p, ids.length + '개 선택됨', [
    runs.length ? {t: anyOn ? '모두 끄기' : '모두 켜기', fn: () => setOffMany(runs, anyOn)} : null, runs.length ? '-' : null,
    {t: '복제', k: 'Ctrl+D', fn: () => dupNodes(ids)}, {t: '복사', k: 'Ctrl+C', fn: () => copyNodes(ids)},
    '-', {t: ids.length + '개 삭제', k: 'Delete', danger: true, fn: () => delNodes(ids)}]);
}
function ctxBlank(p){
  const clip = clipGet();
  ctxMenu(p, '', [
    {t: '여기에 붙여넣기', k: 'Ctrl+V', dis: !clip, tip: clip ? '' : '복사한 노드가 없습니다', fn: () => pasteNodes(clip, p)},
    {t: '여기에 노드 추가', sub: () => Object.keys(TYPES).map(t => ({t: TYPES[t], dot: t, tip: TYPE_HELP[t], fn: () => {
      const n = addNode(t, null, '', p);
      if (n){ showCard(n.id); if (t === 'note') startNoteEdit(n.id); else openEditor(n.id); }
    }}))},
    {t: '모두 선택', k: 'Ctrl+A', dis: !F.flow.nodes.length, fn: () => setSel(F.flow.nodes.map(n => n.id))},
    '-', {t: '모든 노드 테스트', dis: !F.flow.nodes.some(n => n.type !== 'note'), fn: () => runTest(null)}]);
}
function ctxWire(a, b, p){
  const e = F.flow.edges.find(x => x[0] === a && x[1] === b);
  if (!e) return;
  const isIf = (fnode(a) || {}).type === 'if', port = isIf ? (e[2] || 'true') : '';
  ctxMenu(p, a + (isIf ? '(' + PORTS[port] + ')' : '') + ' → ' + b + ' 연결', [
    {t: '사이에 노드 끼워 넣기', subHead: a + ' → ' + b + ' 사이에 넣을 노드',
     sub: () => Object.keys(TYPES).filter(t => t !== 'note').map(t => ({t: TYPES[t], dot: t, tip: TYPE_HELP[t], fn: () => insertOnWire(a, b, t)}))},
    isIf ? {t: '참↔거짓 바꾸기 (' + PORTS[port === 'true' ? 'false' : 'true'] + ' 출력으로)', fn: () => flipPort(a, b)} : null,
    '-', {t: '연결 끊기', danger: true, fn: () => cutEdge(a, b)}]);
}
$('fworld').addEventListener('contextmenu', e => {
  if (!F.flow || ED.id) return;
  // 글 칸(이름·메모 고치기 등)에서는 브라우저 기본 메뉴(잘라내기·붙여넣기)를 그대로 쓴다
  if (e.target.closest('input, textarea, select, [contenteditable="true"], .fnoteed, .frename')) return;
  e.preventDefault();
  if (DRAG || e.target.closest('#fctxmenu') || e.target.closest('#fnodemenu')) return;
  const p = worldXY(e), card = e.target.closest('.fnode'), wire = e.target.closest('.wire');
  if (card){
    const id = card.dataset.id;
    if (!isSel(id)) selectNode(id);     // 고르지 않은 노드는 그것만 고르고, 여러 개 고른 것 안이면 그대로 둔다
    if ((F.sels || []).length > 1) ctxMulti(p); else ctxNode(id, p);
    return;
  }
  const x = wire && wire.querySelector('.wx');
  if (x){ ctxWire(x.getAttribute('data-a'), x.getAttribute('data-b'), p); return; }
  ctxBlank(p);
});
document.addEventListener('pointerdown', e => { if ($('fctxmenu') && !e.target.closest('#fctxmenu')) closeCtx(); }, true);
$('fseldel').addEventListener('click', () => delNodes((F.sels || []).slice()));
document.querySelectorAll('.fpal button[data-add]').forEach(b => b.addEventListener('click', () => {
  const n = addNode(b.dataset.add);
  if (n){ showCard(n.id); if (n.type === 'note') startNoteEdit(n.id); else openEditor(n.id); }
}));
$('fstartreq').addEventListener('click', () => { const n = addNode('request', null); if (n) openEditor(n.id); });
$('ftpl').addEventListener('click', addTemplate);
$('ftestall').addEventListener('click', () => runTest(null));
function isTyping(){ const a = document.activeElement || {}; return /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName || '') || !!a.isContentEditable; }
function onCanvas(){ return !!F.flow && $('tab-flow').classList.contains('on') && !ED.id; }
document.addEventListener('keydown', e => {
  const typing = isTyping(), onBtn = (document.activeElement || {}).tagName === 'BUTTON';
  if ((e.ctrlKey || e.metaKey) && !e.altKey && !typing && F.flow && $('tab-flow').classList.contains('on')){
    const k = (e.key || '').toLowerCase();
    closeCtx();
    if (k === 'z' && !e.shiftKey){ e.preventDefault(); histGo(-1); return; }
    if (k === 'y' || (k === 'z' && e.shiftKey)){ e.preventDefault(); histGo(1); return; }
    if (k === 'a' && !ED.id){ e.preventDefault(); setSel(F.flow.nodes.map(n => n.id)); return; }
    // 노드 복사: 화면 글자를 골라 둔 때(로그 등)는 브라우저 글자 복사에 맡긴다
    if (k === 'c' && !ED.id && (F.sels || []).length && !String(window.getSelection() || '')){ e.preventDefault(); copyNodes(F.sels.slice()); return; }
    if (k === 'v' && !ED.id && clipGet()){ e.preventDefault(); pasteNodes(clipGet(), null); return; }
    if (k === 'd' && !ED.id && (F.sels || []).length){ e.preventDefault(); dupNodes(F.sels.slice()); return; }
  }
  if (e.key === ' ' && !typing && !onBtn && onCanvas()){
    e.preventDefault();
    if (!SPACE){ SPACE = true; $('fcanvas').classList.add('spacepan'); }
    return;
  }
  if (e.key === 'Escape'){
    // 메뉴 → 편집 창 → 끌던 것 → 선택 순으로 하나씩 푼다(이름·메모 고치기 칸은 자기가 먼저 처리)
    if ($('fctxmenu')){ closeCtx(); return; }
    if ($('fnodemenu')){ closeNodeMenu(); return; }
    if (ED.id){ closeEditor(); return; }
    if (DRAG && (DRAG.kind === 'box' || DRAG.kind === 'move')){ cancelDrag(); return; }
    if (!typing && onCanvas() && (F.sels || []).length) selectNode(null);
    return;
  }
  if (typing || !onCanvas()) return;
  if (e.key === 'F2' && F.sel){ e.preventDefault(); startRename(F.sel); return; }
  if (e.key === 'Enter' && F.sel && !onBtn){ e.preventDefault(); openNode(F.sel); return; }
  if (e.key === 'Delete' && (F.sels || []).length){ e.preventDefault(); delNodes(F.sels.slice()); }
});
document.addEventListener('keyup', e => {
  if (e.key === ' ' && SPACE){ SPACE = false; $('fcanvas').classList.remove('spacepan'); e.preventDefault(); }
});
window.addEventListener('blur', () => { SPACE = false; $('fcanvas').classList.remove('spacepan'); });

/* 위 막대 */
$('fsel').addEventListener('change', e => { if (e.target.value) openFlow(e.target.value); });
$('fname').addEventListener('input', e => { if (!F.flow) return; F.flow.name = e.target.value; dirty(); });
async function newFlow(){
  const names = F.list.map(f => f.name);
  let name = '새 프로젝트', i = 1;
  while (names.indexOf(name) >= 0) name = '새 프로젝트 ' + (++i);
  const typed = FNAME.typed;
  FNAME.typed = null;
  const want = prompt('새 프로젝트 이름', typed || name);
  if (want === null) return;
  name = want.trim() || name;
  if (!(await leaveOk())) return;
  try {
    const r = await post('/api/flow/new', {name: name});
    await loadFlows(r.flow.id);
    refreshState().catch(() => {});
    fmsg('새 프로젝트 "' + name + '"을(를) 만들었습니다.' + (typed ? ' (이름 칸에 적은 글은 원래 프로젝트 이름을 바꾸지 않고 새 프로젝트 이름으로 썼습니다)' : ''), 'ok');
  } catch (e){ fmsg(e.message, 'err'); }
}
// 이름 칸은 "지금 프로젝트"의 이름이다. 거기에 새 이름을 적고 곧바로 "새 프로젝트"를 누르면 원래 프로젝트 이름이
// 바뀌어 버리므로, 그 경우엔 원래 이름을 되돌리고 적은 글을 새 프로젝트 이름으로 쓴다
const FNAME = {orig: null, typed: null};
$('fname').addEventListener('focus', () => { FNAME.orig = F.flow ? F.flow.name : null; });
$('fnew').addEventListener('mousedown', () => {
  if (document.activeElement === $('fname') && F.flow && FNAME.orig != null && F.flow.name !== FNAME.orig){
    FNAME.typed = F.flow.name;
    F.flow.name = FNAME.orig; $('fname').value = FNAME.orig; dirty();
  }
});
$('fnew').addEventListener('click', newFlow);
$('fnew2').addEventListener('click', newFlow);
$('fcopy').addEventListener('click', async () => {
  if (!F.flow) return;
  if (!(await saveOk('복제하지 않았습니다.'))) return;
  try {
    const r = await post('/api/flow/new', {copy: F.flow.id});
    await loadFlows(r.flow.id);
    fmsg('복제했습니다. 복제본은 수집 이력을 따로 관리합니다(예약 실행은 꺼 둠).', 'ok');
  } catch (e){ fmsg(e.message, 'err'); }
});
$('fdel').addEventListener('click', async () => {
  if (!F.flow) return;
  if (!confirm('프로젝트 "' + F.flow.name + '"을(를) 지울까요?\n프로젝트 파일은 지우지 않고 보관함 폴더의 flows\\_deleted로 옮겨 둡니다. 이미 받은 메일·파일은 그대로 남습니다.')) return;
  await flushSave();
  try {
    const r = await post('/api/flow/delete', {id: F.flow.id});
    F.flow = null;
    await loadFlows();
    refreshState().catch(() => {});
    fmsg('프로젝트를 옮겨 두었습니다: ' + r.moved_to, 'ok');
  } catch (e){ fmsg(e.message, 'err'); }
});
$('fsched').addEventListener('change', e => { if (!F.flow) return; F.flow.schedule.on = e.target.checked; renderRunInfo(); dirty(); });
$('fevery').addEventListener('input', e => { if (!F.flow) return; F.flow.schedule.every = Math.max(1, +e.target.value || 1); dirty(); });
$('funit').addEventListener('change', e => {
  if (!F.flow) return;
  const sc = F.flow.schedule, u = e.target.value;
  if (sc.unit !== u){ sc.every = {min: 60, hour: 1, day: 1}[u]; $('fevery').value = sc.every; }
  sc.unit = u;
  $('fat').classList.toggle('hide', u !== 'day');
  dirty();
});
$('fat').addEventListener('change', e => { if (!F.flow) return; F.flow.schedule.at = e.target.value || '09:00'; dirty(); });
$('frun').addEventListener('click', async () => {
  if (!F.flow) return;
  if (ED.id && ED.rawDirty) await doRead(fnode(ED.id), true);
  if (refBlock(null)) return;
  if (!(await saveOk('실행하지 않았습니다.'))) return;
  try { await post('/api/flow/run', {id: F.flow.id, mode: $('fmode').value, max_new: Math.max(0, +$('fmax').value || 0)}); }
  catch (e){ fmsg(e.message, 'err'); return; }
  closeEditor();
  showBottom('log'); pollOnce();
});

/* 아래 칸 */
function showBottom(name){
  $('fbottom').classList.remove('min'); $('fbmin').textContent = '접기';
  document.querySelectorAll('#fbtabs button[data-b]').forEach(b => b.classList.toggle('on', b.dataset.b === name));
  document.querySelectorAll('.fbp').forEach(p => p.classList.toggle('hide', p.id !== 'fb-' + name));
  if (name === 'err') loadErrors();
  if (name === 'ver') loadVersions();
  if (name === 'log'){ const b = $('synclog'); b.scrollTop = b.scrollHeight; }
}
$('fbtabs').addEventListener('click', e => { const b = e.target.closest('button[data-b]'); if (b) showBottom(b.dataset.b); });
$('fbmin').addEventListener('click', () => { const m = $('fbottom').classList.toggle('min'); $('fbmin').textContent = m ? '펼치기' : '접기'; });

function flowHosts(){
  const hs = [];
  (F.flow ? F.flow.nodes : []).forEach(n => {
    if (n.type !== 'request') return;
    let host = '';
    const m = (n.raw || '').match(/^host:\s*(\S+)/im) || (n.base || '').match(/^https?:\/\/([^\/\s]+)/i) || (n.raw || '').match(/https?:\/\/([^\/\s'"]+)/i);
    if (m) host = m[1];
    if (host && hs.indexOf(host) < 0) hs.push(host);
  });
  return hs;
}
function renderSess(){
  const box = $('sesslist'), ss = F.session;
  ['sessapply', 'sessclear', 'sessremember', 'sesshost', 'sessenv'].forEach(i => $(i).disabled = !F.flow);
  if (!F.flow){ setKids(box, h('div', {class: 'muted', text: '프로젝트를 고르면 그 프로젝트의 세션이 보입니다.'})); return; }
  const hosts = (ss && ss.hosts) || [], used = flowHosts(), live = hosts.filter(x => x.set);
  setKids(box,
    live.length ? h('div', {class: 'tablewrap', style: 'max-height:110px;margin:2px 0'}, h('table', null,
      h('tr', null, h('th', {text: '서버'}), h('th', {text: '쿠키'}), h('th', {text: '적용 시각'}), h('th', {text: '상태'})),
      live.map(x => h('tr', null, h('td', {text: x.host}),
        h('td', {class: 'url', title: x.cookies.join(', '), text: x.cookies.length + '개 (' + x.cookies.slice(0, 5).join(', ') + (x.cookies.length > 5 ? ' …' : '') + ')'}),
        h('td', {text: x.updated || ''}), h('td', {class: x.dead ? 'bad' : 'okc',
          text: x.dead ? '만료 — 새로 붙여 넣거나 .env·웹소켓 설정을 확인하세요' : '있음' + (x.env && x.env.length ? ' (.env: ' + x.env.join(', ') + ')' : '')
            + (x.ws && x.ws.length ? ' (웹소켓: ' + x.ws.join(', ') + ')' : '')})))))
      : h('div', {class: 'muted', text: '이 프로젝트에는 세션이 없습니다' + (used.length ? ' (요청 서버: ' + used.join(', ') + ')' : '') + '. 로그인이 필요 없는 사이트면 그대로 두세요.'}),
    ss && ss.note ? h('div', {class: 'msg warn', text: '저장해 둔 세션을 읽지 못했습니다: ' + ss.note}) : null);
  const sel = $('sesshost'), cur = sel.value, all = used.slice();
  hosts.forEach(x => { if (all.indexOf(x.host) < 0) all.push(x.host); });
  setKids(sel, h('option', {value: '', text: '서버: 붙여 넣은 내용의 Host 사용'}), all.map(x => h('option', {value: x, text: x})));
  sel.value = all.indexOf(cur) >= 0 ? cur : '';
  $('sessremember').checked = !!(ss && ss.saved);
  renderEnv(ss && ss.env, used);
  renderWs(ss);
}
/* 웹소켓(SSO 에이전트)에서 로그인 쿠키 받기 — 서버마다 설정 */
const WS = {host: '', key: '', dirty: false, look: null, lookKey: '', pickIdx: 0, pickSrc: null, makeEl: null};
function wsPickSrc(info, key){
  // 고를 값: "접속 시험"으로 받은 것(이 프로젝트·서버일 때)이 먼저, 없으면 마지막으로 받은 결과
  if (WS.look && WS.lookKey === key) return WS.look;
  const last = (info || {}).last;
  return last && (last.fields || []).length ? last : null;
}
function wsPickBox(src, makeEl){
  if (!src || !makeEl) return null;
  if (src.ok === false && !(src.fields || []).length)
    return src.msgs ? null : h('div', {class: 'small bad', text: '접속 시험 실패: ' + (src.error || '')});
  const msgs = src.msgs || [], fields = src.fields || [];
  if (!fields.length) return null;
  if (WS.pickSrc !== src){
    // 처음 보여 줄 메시지: 쿠키 묶음이나 csrf가 든 것, 없으면 고를 값이 가장 많은 것
    WS.pickSrc = src;
    let best = fields.findIndex(fs => fs.some(f => (f.cookies || []).length || /csrf|xsrf|token|cookie/i.test(f.key)));
    if (best < 0) best = fields.reduce((b, fs, j) => fs.length > fields[b].length ? j : b, 0);
    WS.pickIdx = best;
  }
  const i = Math.min(WS.pickIdx, fields.length - 1), used = makeEl.value || '';
  const redraw = () => { if ($('sesswspick')) setKids($('sesswspick'), wsPickBox(src, makeEl)); };
  const addLine = line => {
    const cur = makeEl.value.replace(/\s+$/, '');
    if (cur.split('\n').some(l => l.trim() === line)){ msg($('sessmsg'), 'warn', '이미 추출 규칙 칸에 있습니다: ' + line); return; }
    makeEl.value = (cur ? cur + '\n' : '') + line;
    WS.dirty = true;
    msg($('sessmsg'), 'ok', '추출 규칙 칸에 넣었습니다: ' + line + ' — "접속 시험"으로 확인하거나 "쿠키 받아 세션에 넣기"로 세션에 넣으세요.');
    redraw();
  };
  const named = (nm, kind) => {
    const n = nm.value.trim();
    if (kind === 'cookie' ? !/^[!#$%&'*+\-.^_`|~\w]+$/.test(n) : (!/^[A-Za-z][\w-]*$/.test(n) || /^(set-)?cookie$/i.test(n))){
      msg($('sessmsg'), 'err', (kind === 'cookie' ? '쿠키' : '헤더') + ' 이름을 적어 주세요(웹메일이 받는 실제 이름, 예: ' + (kind === 'cookie' ? 'SSOTOKEN' : 'X-CSRF-TOKEN') + ').');
      nm.focus(); return null;
    }
    return n;
  };
  const sel = msgs.length > 1 ? h('select', {onchange: e => { WS.pickIdx = +e.target.value; redraw(); }},
    msgs.map((m, j) => h('option', {value: j, text: '메시지 ' + (j + 1) + ' — ' + cut(String(m).replace(/\s+/g, ' '), 50) + ' (고를 값 ' + (fields[j] || []).length + ')'}))) : null;
  if (sel) sel.value = String(i);
  const rows = (fields[i] || []).map(f => {
    const on = used.indexOf(f.expr) >= 0;
    if ((f.cookies || []).length)
      return h('tr', {class: on ? 'on' : ''}, h('td', {text: f.key}), h('td', {class: 'url', title: f.value, text: f.value}),
        h('td', {colspan: 2}, h('button', {class: 'cand' + (on ? ' on' : ''), title: '추출 규칙 칸에 ' + f.expr + ' 한 줄을 넣습니다(이 안의 쿠키를 모두 씀)',
          text: '쿠키 묶음 그대로 (' + f.cookies.join(', ') + ')', onclick: () => addLine(f.expr)})));
    const nm = h('input', {style: 'width:120px', placeholder: '보낼 이름', title: '웹메일에 보낼 쿠키·헤더 이름(Burp에서 본 실제 이름)'});
    nm.value = /csrf|xsrf/i.test(f.key) ? 'X-CSRF-TOKEN' : String(f.key).split('.').pop().replace(/[^\w.\-]/g, '');
    return h('tr', {class: on ? 'on' : ''}, h('td', {text: f.key}), h('td', {class: 'url', title: f.value, text: f.value}), h('td', null, nm),
      h('td', null,
        h('button', {class: 'cand', text: '쿠키로', title: '이름=' + f.expr, onclick: () => { const n = named(nm, 'cookie'); if (n) addLine(n + '=' + f.expr); }}),
        h('button', {class: 'cand', text: '헤더로', title: '이름: ' + f.expr, onclick: () => { const n = named(nm, 'header'); if (n) addLine(n + ': ' + f.expr); }})));
  });
  const w = src.would, auto = w && w.ok && w.how !== '추출 규칙 칸대로';
  const names = w && w.ok ? [(w.cookies || []).length ? '쿠키 ' + w.cookies.join(', ') : '', (w.headers || []).length ? '헤더 ' + w.headers.join(', ') : ''].filter(Boolean).join(' · ') : '';
  const wouldEl = w ? h('div', {class: 'small ' + (w.ok ? 'okc' : 'bad'), text: (src === WS.look ? src.at + '에 받아 볼 때 ' : '')
    + (!w.ok ? '추출 규칙 칸으로는 못 만듭니다 — ' + w.error
      : auto ? '추출 규칙 칸이 비어 알아서 찾으면: ' + names + ' (' + w.how + '). 다른 값을 쓰려면 아래에서 고르세요.'
      : '추출 규칙 칸대로 하면: ' + names)}) : null;
  return h('div', {class: 'wspick'},
    h('div', {class: 'lbl', text: '받은 메시지에서 고르기' + (src === WS.look ? ' (' + src.at + ' 응답만 받아 봄)' : ' (마지막으로 받은 것)')}),
    h('div', {class: 'small muted', text: '쓸 값 옆의 버튼을 누르면 추출 규칙 칸에 한 줄씩 들어갑니다. 이름은 웹메일에 보낼 실제 쿠키·헤더 이름으로 고치세요. 값은 앞 3글자만 보입니다. 추출 규칙 칸에 적으면 알아서 찾기는 하지 않습니다.'}),
    sel, wouldEl,
    h('div', {class: 'tablewrap', style: 'max-height:220px;margin:2px 0'}, h('table', {class: 'slots'},
      h('tr', null, h('th', {text: '경로·이름'}), h('th', {text: '값(가림)'}), h('th', {text: '보낼 이름'}), h('th', {text: '넣기'})), rows)),
    msgs[i] ? h('details', null, h('summary', {class: 'small muted', text: '이 메시지 원문 보기(값은 가림)'}), h('pre', {class: 'resp', style: 'max-height:150px;margin:2px 0', text: msgs[i]})) : null);
}
function wsLastBox(last){
  if (!last) return null;
  return h('div', {class: 'small', style: 'margin-top:4px'},
    h('div', {class: last.ok ? 'okc' : 'bad', text: '마지막으로 받은 때: ' + last.at + ' — ' + (last.ok ? '받음: ' + (last.names || []).join(', ') + ' (' + last.how + ')' : '실패: ' + last.error)}),
    (last.msgs || []).length ? h('details', null, h('summary', {class: 'muted', text: '받은 메시지 ' + last.msgs.length + '개 보기 (값은 앞 3글자만 보임)'}),
      last.msgs.map(m => h('pre', {class: 'resp', style: 'max-height:150px;margin:2px 0', text: m}))) : null);
}
function renderWs(ss){
  const box = $('sesswsbox');
  if (!F.flow){ setKids(box); $('sesswsstate').textContent = ''; return; }
  const used = (ss && ss.used) || flowHosts(), all = (ss && ss.ws) || {};
  const on = used.filter(x => ((all[x] || {}).cfg || {}).on && ((all[x] || {}).cfg || {}).target);
  $('sesswsstate').textContent = on.length ? '— 켬: ' + on.join(', ') : '';
  if (!used.length){ setKids(box, h('div', {class: 'muted small', text: 'HTTP 요청 노드에 요청 원문을 넣으면 그 서버에 쓸 설정을 만들 수 있습니다.'})); return; }
  if (used.indexOf(WS.host) < 0) WS.host = used.find(x => (all[x] || {}).cfg) || used[0];
  const info = all[WS.host] || {}, cfg = info.cfg || {}, key = F.flow.id + '|' + WS.host;
  if (WS.dirty && WS.key === key && $('sesswslast')){
    setKids($('sesswslast'), wsLastBox(info.last));
    if ($('sesswspick') && WS.makeEl) setKids($('sesswspick'), wsPickBox(wsPickSrc(info, key), WS.makeEl));
    return;
  }
  WS.key = key; WS.dirty = false;
  const touch = () => { WS.dirty = true; };
  const ta = (rows, ph, v) => { const t = h('textarea', {rows: rows, spellcheck: 'false', placeholder: ph}); t.value = v || ''; t.addEventListener('input', touch); return t; };
  const cb = v => { const c = h('input', {type: 'checkbox'}); c.checked = !!v; c.addEventListener('change', touch); return c; };
  const hostSel = h('select', {onchange: e => { WS.host = e.target.value; WS.dirty = false; renderWs(F.session); }}, used.map(x => h('option', {value: x, text: x})));
  hostSel.value = WS.host;
  const onC = cb(cfg.target ? cfg.on !== false : true), wss = cb(cfg.wss), verify = cb(cfg.verify);
  const target = ta(3, 'ws://127.0.0.1:12345/agent\n또는 Burp → Proxy → WebSockets history에서 그 접속을 고른 뒤, 접속 요청(GET … Upgrade: websocket) 원문 전체', cfg.target);
  const send = ta(2, '보낼 메시지(예: {"cmd":"getCookie"}) — Burp의 WebSockets history에서 브라우저가 보낸(→) 메시지를 복사합니다. 여러 개면 --- 줄로 나눕니다. 비우면 보내지 않고 오는 메시지를 기다립니다.', cfg.send);
  const make = ta(3, '쿠키 추출 규칙 — 비우면 응답에서 쿠키를 알아서 찾습니다. "접속 시험" 뒤 아래 표에서 값을 골라 넣을 수 있습니다. 예:\nSSOTOKEN={{json:data.token}}; JSESSIONID={{json:data.jsid}}\nX-CSRF-TOKEN: {{json:data.csrf}}', cfg.make);
  WS.makeEl = make;
  const tmo = h('input', {type: 'number', min: 1, max: 120, style: 'width:56px'});
  tmo.value = cfg.timeout || 10; tmo.addEventListener('input', touch);
  const read = () => ({on: onC.checked, target: target.value, wss: wss.checked, verify: verify.checked, send: send.value, make: make.value, timeout: +tmo.value || 10});
  const go = async mode => {
    const c = read(), test = mode === true, look = mode === 'look';
    if (look && !c.target.trim()){ msg($('sessmsg'), 'err', '웹소켓 주소(또는 접속 요청 원문)를 먼저 적어 주세요.'); return; }
    try {
      if (look) msg($('sessmsg'), '', WS.host + ' — 웹소켓에 보내고 응답을 기다리는 중… (최대 ' + c.timeout + '초)');
      const r = await post('/api/flow/session/ws', {id: F.flow.id, host: WS.host, cfg: c, test: test, look: look});
      if (look){ WS.look = r.ws_look || {ok: false, error: '응답이 없습니다'}; WS.lookKey = F.flow.id + '|' + WS.host; WS.pickSrc = null; }
      WS.dirty = false; F.session = r; renderSess();
      const res = r.ws_result, L = WS.look;
      if (look){
        if (!L.ok) msg($('sessmsg'), 'err', WS.host + ' — 응답을 받지 못했습니다: ' + L.error);
        else msg($('sessmsg'), (L.msgs || []).length ? 'ok' : 'warn', WS.host + ' — 메시지 ' + (L.msgs || []).length + '개를 받았습니다(세션에는 넣지 않음). '
          + ((L.msgs || []).length ? '아래 "받은 메시지에서 고르기"에서 쓸 값을 골라 쿠키·헤더로 넣으세요.' : '보낼 메시지와 기다릴 시간을 확인하세요.'));
      } else if (test && res) msg($('sessmsg'), res.ok ? 'ok' : 'err', res.ok ? WS.host + ' — 웹소켓에서 쿠키를 받아 세션에 넣었습니다: ' + (res.names || []).join(', ') + ' (' + res.how + '). 노드를 "테스트"로 확인하세요.' : res.error);
      else msg($('sessmsg'), 'ok', c.target.trim() ? WS.host + '에 쓸 웹소켓 설정을 저장했습니다.' + (c.on ? ' 실행·테스트할 때마다 새 쿠키를 받습니다.' : ' (꺼 둠 — 받지 않음)') : WS.host + '의 웹소켓 설정을 지웠습니다.');
    } catch (e){ msg($('sessmsg'), 'err', e.message); }
  };
  setKids(box,
    h('div', {class: 'small muted', text: 'PC에 로그인하면 떠 있는 SSO 에이전트가 웹소켓으로 로그인 쿠키를 알려 주면, 실행·테스트할 때마다 거기서 새 쿠키를 받아 씁니다(쿠키 값은 파일에 남기지 않음). '
      + '세션이 만료되면 한 번 더 받아 다시 보냅니다. 설정(주소·메시지)은 보관함 폴더의 login_ws.json에 서버마다 둡니다.'}),
    h('div', {class: 'row'}, h('span', {class: 'small', text: '이 설정을 쓸 서버'}), hostSel,
      h('label', {class: 'chk'}, onC, ' 실행·테스트할 때마다 받기'),
      h('label', {class: 'chk', title: '주소 대신 접속 요청 원문을 붙였을 때, 그 연결이 wss://(보안 연결)이면 켭니다. 주소를 적었으면 주소의 ws/wss를 따릅니다'}, wss, ' wss(보안 연결)'),
      h('label', {class: 'chk', title: 'wss일 때 인증서를 검증합니다. 에이전트가 자체 서명 인증서를 쓰면 끈 채로 둡니다'}, verify, ' 인증서 검증'),
      h('span', {class: 'small', text: '기다릴 시간'}), tmo, h('span', {class: 'small', text: '초'})),
    h('div', {class: 'lbl', text: '웹소켓 주소 또는 접속 요청 원문'}), target,
    h('div', {class: 'lbl', text: '보낼 메시지'}), send,
    h('div', {class: 'lbl', text: '쿠키 추출 규칙 — 아래 "받은 메시지에서 고르기"로 채우거나 직접 적습니다. {{json:경로}} {{re:정규식}} {{text}}(메시지 전체), 뒤에 |필터. "이름=값; 이름=값" 줄은 쿠키, "헤더이름: 값" 줄은 헤더'}), make,
    h('div', {class: 'row'}, h('button', {text: '접속 시험', title: '설정을 저장하고 웹소켓에 보내 받은 메시지를 보여 줍니다. 세션에는 넣지 않습니다. 받은 메시지에서 값을 골라 쿠키·헤더로 지정하세요', onclick: () => go('look')}),
      h('button', {class: 'pri', text: '쿠키 받아 세션에 넣기', title: '설정을 저장하고 바로 웹소켓에 질의해 받은 쿠키를 이 프로젝트의 세션에 넣습니다', onclick: () => go(true)}),
      h('button', {text: '설정 저장', onclick: () => go(false)}),
      cfg.target ? h('button', {text: '설정 지우기', onclick: () => { if (confirm(WS.host + '의 웹소켓 설정을 지울까요? (세션에 이미 넣은 쿠키는 그대로 둡니다)')){ target.value = ''; go(false); } }}) : null),
    h('div', {id: 'sesswslast'}, wsLastBox(info.last)),
    h('div', {id: 'sesswspick'}, wsPickBox(wsPickSrc(info, key), make)));
}
function renderEnv(env, used){
  const box = $('sessenvinfo');
  if (!env){ setKids(box); return; }
  const tip = used.length ? used.map(x => 'EMLVAULT_COOKIE@' + x + '=이름=값; 이름=값').join('\n') : 'EMLVAULT_COOKIE@서버주소=이름=값; 이름=값';
  const kids = [];
  if (!env.files.length){
    kids.push(h('div', {class: 'muted', text: '.env 파일 없음 — 쿠키를 글 파일로 두려면 ' + env.write_to + '에 아래처럼 적거나 ".env에 적기"를 누르세요. '
      + '암호화하지 않은 파일이라, 그 파일을 읽을 수 있는 사람은 로그인 쿠키를 쓸 수 있습니다.'}),
      h('pre', {class: 'resp', style: 'margin:2px 0;max-height:60px', text: tip}));
  } else {
    kids.push(h('div', {class: 'muted', text: '.env 읽음: ' + env.files.join(', ') + ' (' + env.mtime + ' 고침)'}));
    env.entries.forEach(e => kids.push(h('div', {class: e.used.length ? 'okc' : 'muted',
      text: '· ' + e.host + ' — ' + [e.cookies.length ? '쿠키 ' + e.cookies.join(', ') : '', e.headers.length ? '헤더 ' + e.headers.join(', ') : ''].filter(Boolean).join(' · ')
        + (e.used.length ? '  ✓ 이 프로젝트(' + e.used.join(', ') + ')에 씀' : '  (이 프로젝트의 서버가 아님)')})));
    if (!env.entries.some(e => e.used.length) && used.length)
      kids.push(h('div', {class: 'muted', text: '이 프로젝트의 서버(' + used.join(', ') + ')에 맞는 줄이 없습니다. 예: ' + tip.split('\n')[0]}));
  }
  env.problems.forEach(p => kids.push(h('div', {class: 'warn', text: '⚠ ' + p})));
  setKids(box, kids);
}
$('sessenv').addEventListener('click', async () => {
  if (!F.flow) return;
  const env = F.session && F.session.env;
  if (!confirm('지금 세션의 쿠키를 ' + (env ? env.write_to : '.env') + ' 파일에 적을까요?\n\n'
    + '.env는 암호화하지 않은 글 파일입니다. 그 파일을 읽을 수 있는 사람(같은 PC의 다른 프로그램 포함)은 로그인 쿠키를 쓸 수 있으니, '
    + '남에게 주거나 공유 폴더에 두지 마세요. 그 서버의 줄만 새 값으로 바꾸고 다른 줄은 그대로 둡니다.')) return;
  try {
    const r = await post('/api/flow/session/env', {id: F.flow.id});
    F.session = r; renderSess();
    msg($('sessmsg'), 'ok', r.env_path + '에 ' + r.env_hosts.join(', ') + '의 쿠키를 적었습니다. 다음에 켤 때도 이 값을 씁니다.');
  } catch (e){ msg($('sessmsg'), 'err', e.message); }
});
async function refreshSess(){
  if (!F.flow) return;
  try { const r = await api('/api/flow?id=' + encodeURIComponent(F.flow.id)); F.session = r.session; renderSess(); } catch (e){}
}
$('sessapply').addEventListener('click', async () => {
  if (!F.flow) return;
  try {
    const r = await post('/api/flow/session', {id: F.flow.id, text: $('sesstext').value, host: $('sesshost').value});
    F.session = r; $('sesstext').value = ''; renderSess();
    msg($('sessmsg'), 'ok', (r.host ? r.host + ' 세션을 적용했습니다' : '적용했습니다') + (r.saved ? '(이 PC에 저장해 둠)' : '') + '. 노드를 "테스트"로 살아 있는지 확인하세요.');
  } catch (e){ msg($('sessmsg'), 'err', e.message); }
});
$('sessremember').addEventListener('change', async () => {
  if (!F.flow) return;
  const on = $('sessremember').checked;
  try {
    F.session = await post('/api/flow/session', {id: F.flow.id, remember: on});
    renderSess();
    msg($('sessmsg'), 'ok', on ? '이 프로젝트의 세션을 이 PC에 저장해 두었습니다(윈도우 계정으로 암호화). 화면 없이 실행할 때도 사용합니다.'
      : '저장해 둔 세션 파일을 flows\\_deleted로 옮겼습니다. 지금 세션은 프로그램을 끌 때까지만 씁니다.');
  } catch (e){ msg($('sessmsg'), 'err', e.message); $('sessremember').checked = !on; }
});
$('sessclear').addEventListener('click', async () => {
  if (!F.flow || !confirm('이 프로젝트의 세션을 지울까요? 저장해 둔 세션 파일은 flows\\_deleted 폴더로 옮겨 둡니다.'
    + (F.session && F.session.env && F.session.env.entries.some(e => e.used.length) ? '\n.env에 적은 쿠키는 다시 들어옵니다(.env 파일에서 그 줄을 지우세요).' : ''))) return;
  try { F.session = await post('/api/flow/session/clear', {id: F.flow.id}); renderSess(); msg($('sessmsg'), 'ok', '세션을 지웠습니다.'); }
  catch (e){ msg($('sessmsg'), 'err', e.message); }
});
function renderTask(){ $('ftask').textContent = F.flow ? (F.task || '') : '(프로젝트를 고르세요)'; $('ftaskcopy').disabled = !F.flow; }
$('ftaskcopy').addEventListener('click', async () => {
  const t = $('ftask').textContent;
  try { await navigator.clipboard.writeText(t); msg($('ftaskmsg'), 'ok', '복사했습니다. 명령 프롬프트(cmd)에 붙여 넣고 Enter.'); }
  catch (e){
    const r = document.createRange(); r.selectNodeContents($('ftask'));
    const s = getSelection(); s.removeAllRanges(); s.addRange(r);
    msg($('ftaskmsg'), '', '골라 두었습니다. Ctrl+C로 복사하세요.');
  }
});
function renderHttp(){
  const box = $('fhttp');
  if (!F.flow){ setKids(box, h('div', {class: 'muted', text: '프로젝트를 고르세요.'})); return; }
  const H = F.flow.http = F.flow.http || {};
  const num = (k, w) => {
    const el = h('input', {type: 'number', step: 'any', min: 0, style: 'width:' + (w || 70) + 'px'});
    el.value = H[k] == null ? '' : H[k];
    el.addEventListener('input', () => { H[k] = el.value === '' ? 0 : +el.value; dirty(); });
    return el;
  };
  const chk = (k, text) => h('label', {class: 'chk'}, h('input', {type: 'checkbox', checked: !!H[k], onchange: e => { H[k] = e.target.checked; dirty(); }}), ' ' + text);
  const px = h('input', {placeholder: 'http://127.0.0.1:8080', style: 'width:220px'});
  px.value = H.proxy || '';
  px.addEventListener('input', () => { H.proxy = px.value.trim(); dirty(); });
  const lm = h('textarea', {rows: 2, style: 'width:100%;font-family:Consolas,monospace;font-size:12px', placeholder: '비워 두면 응답 본문으로는 세션 만료를 판정하지 않습니다'});
  lm.value = (F.flow.login_markers == null ? LOGIN_DEFAULT : F.flow.login_markers).join('\n');
  lm.addEventListener('input', () => { F.flow.login_markers = lm.value.split('\n').map(x => x.trim()).filter(Boolean); dirty(); });
  setKids(box,
    h('div', {class: 'row'}, '요청 간격 ', num('delay'), '초 · 시간 제한 ', num('timeout'), '초 · 재시도 ', num('retries', 56), '회'),
    h('div', {class: 'row'}, chk('verify_tls', '인증서 검증'), chk('tls_legacy', '구형 TLS 서버 허용'), h('span', {class: 'sep'}), '프록시 ', px),
    h('div', {class: 'small muted', text: '프록시를 Burp(http://127.0.0.1:8080)로 두면 이 프로젝트가 보내는 요청이 Burp에 찍힙니다. 이때는 "인증서 검증"을 끄세요. 테스트할 때는 요청 간격·재시도를 적용하지 않습니다.'}),
    h('div', {class: 'lbl', style: 'margin-top:8px', text: '세션 만료 판정 (정규식, 한 줄에 하나)'}), lm,
    h('div', {class: 'small muted', text: '응답 본문(eml 제외)에 이 중 하나라도 보이면 세션이 만료된 것으로 보고 실행을 멈춥니다. 기본값은 비밀번호 입력칸입니다. '
      + '세션이 만료됐을 때 200 응답에 {"code":"expired"} 같은 JSON을 주는 웹메일이면 그 글자를 한 줄 더하세요(예: "code"\\s*:\\s*"expired"). '
      + '비밀번호 칸이 늘 있는 페이지를 받아야 하면 기본값 줄을 지우세요. 모두 지우면 본문으로는 판정하지 않습니다.'}));
}

/* 노드 편집 창 */
function defaultSrc(id){
  const n = fnode(id), anc = ancestors(id);
  if (n.type === 'split') return n.source || nearestReq(id) || anc[0] || null;
  return anc.find(a => F.samples[a] && (fnode(a) || {}).type !== 'dedupe')
    || anc.find(a => (fnode(a) || {}).type !== 'dedupe') || anc[0] || null;
}
function openEditor(id){
  const n = fnode(id);
  if (!n) return;
  if (n.type === 'note'){ startNoteEdit(id); return; }
  ED.id = id; ED.src = defaultSrc(id); ED.armed = null; ED.rows = null; ED.rawDirty = false; ED.rawEl = null; ED.baseEl = null; ED.selText = '';
  selectNode(id);
  $('fedback').classList.remove('hide'); $('fed').classList.remove('hide');
  $('fedselbtn').classList.add('hide');
  fmsg('', '');
  renderEdHead(); renderIn(); renderSet(); renderOut();
  if (n.type === 'request' && (n.raw || '').trim()) doRead(n, false);
  if (n.type === 'dedupe' || n.type === 'save'){ const i = $('fedset').querySelector('input.armable'); if (i) arm(i); }
  if (n.type === 'dedupe') autoTestForKey(id);
}
function autoTestForKey(id){
  const up = parentOf(id), sp = nearestSplit(id);
  if (!up || ED.autoTesting) return;
  if (sp ? (F.samples[sp] || {}).kind === 'items' : F.samples[up]) return;
  // 요청 원문이 빈 요청 노드가 앞에 있으면 테스트해도 값이 나오지 않는다
  if (ancestors(id).some(a => { const d = fnode(a) || {}; return d.type === 'request' && !(d.raw || '').trim(); })) return;
  const bad = refProblems();
  if ([up].concat(ancestors(up)).some(k => bad[k])) return;
  ED.autoTesting = true;
  runTest(up, '(키를 고를 수 있게 이전 노드까지) ').finally(() => { ED.autoTesting = false; });
}
function closeEditor(quiet){
  if (!ED.id) return;
  const n = fnode(ED.id);
  if (!quiet && n && ED.rawDirty) doRead(n, true);
  ED.id = null; ED.armed = null; ED.rawEl = null; ED.baseEl = null;
  $('fedback').classList.add('hide'); $('fed').classList.add('hide');
  if (!quiet) drawCanvas();
  if (F.conflict) showConflict();     // 편집 창 안의 안내가 다른 알림에 덮였을 수 있으므로 캔버스 쪽에 다시
}
$('fedback').addEventListener('click', () => closeEditor());
function renderEdHead(){
  const n = fnode(ED.id);
  const name = h('input', {placeholder: TYPES[n.type], style: 'width:200px', title: '노드 이름'});
  name.value = n.name || '';
  name.addEventListener('input', () => { n.name = name.value; dirty(); refreshCard(n.id); });
  // 이전·다음 노드로 옮기기. 갈래가 여럿이면 실행 순서(캔버스에서 위, 같은 높이면 왼쪽부터)로 고른다
  const up = parentOf(n.id), go = id => { closeEditor(); openEditor(id); };
  const ks = kidsOf(n.id).map(fnode).filter(Boolean).sort((p, q) => ((p.y || 0) - (q.y || 0)) || ((p.x || 0) - (q.x || 0)));
  const prevB = h('button', {text: '← 이전', title: up ? '이전 노드 ' + nlabel(up) + ' 편집' : '이전 노드가 없습니다', disabled: !up, onclick: () => go(up)});
  const nextB = ks.length > 1
    ? h('select', {title: '다음 노드 편집 — 갈래가 여럿이라 실행 순서대로 보입니다', onchange: e => { if (e.target.value) go(e.target.value); }},
        h('option', {value: '', text: '다음 →'}), ks.map((k, i) => h('option', {value: k.id, text: (i + 1) + '. ' + nlabel(k.id)})))
    : h('button', {text: '다음 →', title: ks.length ? '다음 노드 ' + nlabel(ks[0].id) + ' 편집' : '다음 노드가 없습니다', disabled: !ks.length,
        onclick: () => go(ks[0].id)});
  setKids($('fedhead'),
    h('span', {class: 'fty ty-' + n.type, text: TYPES[n.type]}), h('b', {text: n.id}), name,
    h('span', {class: 'nowrap'}, prevB, nextB),
    h('span', {class: 'small muted', style: 'flex:1;min-width:200px', text: TYPE_HELP[n.type]}),
    h('button', {class: 'pri', text: '▶ 이 노드까지 테스트', title: '이 노드까지 실행해 결과를 보여 줍니다', onclick: () => runTest(ED.id)}),
    h('span', {class: 'small muted', title: '테스트도 실제 서버에 요청을 보냅니다. 요청은 첫 항목·첫 페이지만 보내고, 보관함에는 저장하지 않으며 수집 이력도 바꾸지 않습니다.',
      text: '실제 서버로 요청 · 저장 안 함'}),
    h('button', {text: n.off ? '노드 켜기' : '노드 끄기', title: '끄면 실행할 때 하는 일 없이 항목을 그대로 다음 노드로 넘깁니다(조건 분기는 모두 참 쪽으로)',
      onclick: () => toggleOff(ED.id)}),
    h('button', {text: '노드 삭제', onclick: () => delNode(ED.id)}),
    h('button', {text: '닫기 (Esc)', onclick: () => closeEditor()}));
}
function row(label){
  const kids = Array.prototype.slice.call(arguments, 1);
  return h('div', {class: 'row'}, h('span', {class: 'rl', text: label}), kids);
}
function bindInput(obj, key, attrs, after){
  const el = h('input', Object.assign({}, attrs || {}));
  el.value = obj[key] == null ? '' : obj[key];
  el.addEventListener('input', () => { obj[key] = el.value; dirty(); if (ED.id) refreshCard(ED.id); if (after) after(el.value); });
  if (/\barmable\b/.test((attrs || {}).class || '')) el.addEventListener('focus', () => arm(el));
  return el;
}
function arm(el){
  document.querySelectorAll('#fedset .armed').forEach(x => x.classList.remove('armed'));
  ED.armed = el;
  el.classList.add('armed');
}

/* 입력·출력 칸: 테스트한 결과 보여 주기 */
function parseJson(t){
  try { return JSON.parse(t); } catch (e){}
  const i = t.search(/[\[{]/);
  if (i > 0){ try { return JSON.parse(t.slice(i)); } catch (e){} }
  return undefined;
}
function pickAttr(on, p){ return on ? JSON.stringify(p) : null; }
function jsonTree(nid, obj, pick){
  let count = 0;
  function node(key, v, path, depth){
    if (++count > 4000) return null;
    const keyEl = key !== null ? h('span', {class: 'jk', text: key + ': '}) : null;
    if (v !== null && typeof v === 'object'){
      const isArr = Array.isArray(v), ks = isArr ? v.map((_, i) => i) : Object.keys(v);
      const d = h('details');
      if (depth < 2 || (isArr && depth < 5) || ks.length < 4) d.open = true;
      const summ = h('summary', null, keyEl, h('span', {class: 'jsum', text: isArr ? '[' + v.length + '개]' : '{' + ks.length + '}'}));
      if (isArr && pick && v.length) summ.append(h('span', {class: 'jarr', 'data-pick': pickAttr(true, {nid: nid, kind: 'array', path: path}),
        title: '이 배열의 항목마다', text: '항목마다'}));
      d.append(summ);
      const lim = isArr ? 30 : 300;
      ks.slice(0, lim).forEach(k => { const c = node(String(k), v[k], path === '' ? String(k) : path + '.' + k, depth + 1); if (c) d.append(c); });
      if (ks.length > lim) d.append(h('div', {class: 'jl muted small', text: '… 외 ' + (ks.length - lim) + '개'}));
      return d;
    }
    const txt = v === null ? 'null' : typeof v === 'string' ? JSON.stringify(v) : String(v);
    return h('div', {class: 'jl'}, keyEl, h('span', {class: (pick ? 'pv ' : '') + 'jv ' + typeof v, title: pick ? path : null,
      'data-pick': pickAttr(pick, {nid: nid, kind: 'json', path: path, value: v == null ? '' : String(v)}), text: cut(txt, 200)}));
  }
  return h('div', {class: 'jtree'}, node(null, obj, '', 0));
}
const BODY_KIND = {eml: '메일 원문(eml)', json: 'JSON', html: 'HTML 본문', text: '글자 본문', file: '파일'};
function fileBox(nid, sm){
  const name = sm.fname || (nid + '_response' + (sm.fext || ''));
  return h('div', {class: 'filebox'},
    h('div', null, h('b', {text: '파일 응답'}), ' ', h('span', {text: name})),
    h('div', {class: 'small muted', text: (sm.ctype || '형식 모름') + ' · ' + fsize(sm.size) + ' · 확장자 ' + (sm.fext || '?')
      + (sm.fname ? ' · 이름은 서버가 준 것' : '')}),
    sm.kept ? h('div', {class: 'row'}, h('a', {class: 'btn', href: '/api/flow/body?id=' + encodeURIComponent(F.flow.id) + '&node=' + encodeURIComponent(nid),
      text: '이 응답 파일 내려받기'}), h('span', {class: 'small muted', text: '브라우저의 다운로드 폴더로 받습니다.'}))
      : h('div', {class: 'small muted', text: '파일이 커서 테스트에서는 내려받기를 할 수 없습니다.'}),
    h('div', {class: 'small muted', text: '실행할 때 정한 폴더에 파일로 받으려면 이 노드 뒤에 "저장" 노드를 두고 "내보낼 폴더"를 적으세요.'}));
}
function respView(nid, sm, pick){
  const obj = sm.json ? parseJson(sm.jtext || sm.text || '') : undefined;
  const views = [];
  if (sm.body === 'file') views.push(['file', '파일']);
  if (obj !== undefined) views.push(['tree', 'JSON']);
  if (sm.body !== 'file') views.push(['text', '원문']);
  views.push(['head', '헤더·요청값']);
  const v = views.some(x => x[0] === VIEW[nid]) ? VIEW[nid] : views[0][0];
  const me = fnode(ED.id) || {};
  const out = [
    h('div', {class: 'rtop'}, h('b', {text: (sm.method || '') + ' ' + sm.status}), ' ',
      sm.body ? h('span', {class: 'badge', text: BODY_KIND[sm.body] || sm.body}) : null, ' ',
      h('span', {class: 'muted', text: fsize(sm.size) + ' · ' + (sm.ctype || '형식 모름') + (sm.page ? ' · ' + sm.page + '페이지' : '')}),
      h('div', {class: 'small url', title: sm.url, text: sm.url})),
    h('div', {class: 'vtabs'}, views.map(x => h('button', {class: x[0] === v ? 'on' : '', text: x[1], onclick: () => { VIEW[nid] = x[0]; renderIn(); renderOut(); }})))];
  if (v === 'file'){
    out.push(fileBox(nid, sm));
  } else if (v === 'tree'){
    if (pick && me.type === 'split' && (sm.arrays || []).length)
      out.push(h('div', null, h('div', {class: 'small muted', text: '배열 후보'}),
        sm.arrays.map(a => h('button', {class: 'cand pv' + ((me.mode || 'json') === 'json' && (me.path || '') === a.path ? ' on' : ''),
          'data-pick': pickAttr(true, {nid: nid, kind: 'array', path: a.path}),
          text: (a.path || '(맨 바깥)') + ' · ' + a.count + '개' + (a.keys && a.keys.length ? ' · 키 ' + a.keys.slice(0, 2).join(', ') : '')}))));
    out.push(jsonTree(nid, obj, pick));
    if (sm.jtext) out.push(h('div', {class: 'small muted', text: '응답이 길어 배열은 앞 ' + sm.jkeep + '개, 긴 값은 앞부분만 보여 줍니다(실행할 때는 전부 씁니다).'}));
  } else if (v === 'text'){
    if (pick && me.type === 'split' && (sm.guesses || []).length)
      out.push(h('div', null, h('div', {class: 'small muted', text: '반복되는 값(정규식) 후보'}),
        sm.guesses.map(g => h('button', {class: 'cand pv', title: g.pattern, 'data-pick': pickAttr(true, {nid: nid, kind: 'regex', pattern: g.pattern, name: g.name}),
          text: (g.name || '값') + ' · ' + g.count + '개 · 예: ' + cut(g.sample, 24)}))));
    if (pick) out.push(h('div', {class: 'small muted', text: '값을 마우스로 선택한 뒤 위의 "선택한 텍스트 사용"을 누르세요.'}));
    out.push(h('pre', {class: 'rawtext', text: sm.text || ''}));
    if (sm.cut) out.push(h('div', {class: 'small muted', text: '응답이 길어 앞부분만 보여 줍니다.'}));
  } else {
    const rows = [['status', '상태', String(sm.status)], ['url', '주소', sm.url], ['ctype', '형식', sm.ctype]]
      .map(x => h('tr', null, h('td', {text: x[1]}), h('td', {class: pick ? 'pv' : '', 'data-pick': pickAttr(pick, {nid: nid, kind: 'whole', path: x[0], value: x[2]}), text: x[2]})));
    const used = Object.keys(sm.used || {});
    const tb = [h('table', {class: 'kv'}, rows)];
    const labels = sm.labels || {};
    if (used.length) tb.push(h('div', {class: 'lbl', text: '이 요청에 넣은 값 (이름은 "값마다 반복"에 적은 것)'}), h('table', {class: 'kv'}, used.map(k =>
      h('tr', null, h('td', {text: k}), h('td', null,
        h('span', {class: pick ? 'pv' : '', title: pick ? '{{' + nid + ':slot:' + k + '}}' : null,
          'data-pick': pickAttr(pick, {nid: nid, kind: 'slot', path: k, value: sm.used[k]}), text: sm.used[k]}),
        labels[k] != null && labels[k] !== sm.used[k] ? h('span', null, '  이름 ', h('span', {class: pick ? 'pv' : '', title: pick ? '{{' + nid + ':label:' + k + '}}' : null,
          'data-pick': pickAttr(pick, {nid: nid, kind: 'label', path: k, value: labels[k]}), text: labels[k]})) : null)))));
    tb.push(h('div', {class: 'lbl', text: '응답 헤더'}), h('table', {class: 'kv'}, (sm.headers || []).map(x => {
      let p = {nid: nid, kind: 'header', path: x[0], value: x[1]};
      if (x[0].toLowerCase() === 'set-cookie'){
        const c = x[1].split(';')[0], i = c.indexOf('=');
        if (i > 0) p = {nid: nid, kind: 'cookie', path: c.slice(0, i).trim(), value: c.slice(i + 1).trim()};
      }
      return h('tr', null, h('td', {text: x[0]}), h('td', {class: pick ? 'pv' : '', 'data-pick': pickAttr(pick, p), text: x[1]}));
    })));
    out.push(h('div', null, tb));
  }
  return h('div', null, out);
}
function itemsView(nid, sm, pick){
  const fs = (sm.fields || []).filter(f => f !== '_index');
  const rows = sm.rows || [];
  const canTry = pick && !!ED.id && (fnode(nid) || {}).type === 'split' && ancestors(ED.id).indexOf(nid) >= 0;
  const head = h('div', {class: 'small muted', text: (sm.out || rows.length) + '개' + (rows.length < sm.out ? ' 중 앞의 ' + rows.length + '개' : '')
    + (pick ? ' — 셀을 누르면 그 필드를 사용합니다' : '') + (canTry ? ' · ▶를 누르면 그 행 값으로 ' + ED.id + '을 테스트합니다(노란 행이 마지막에 쓴 행)' : '')});
  if (rows.length === 1){
    return h('div', null, head, h('table', {class: 'kv'}, fs.map(f => {
      const v = rows[0][f] == null ? '' : String(rows[0][f]);
      return h('tr', null, h('td', {text: f}), h('td', {class: pick ? 'pv' : '', title: pick ? '{{' + nid + ':' + f + '}}' : null,
        'data-pick': pickAttr(pick, {nid: nid, kind: 'field', path: f, value: v}), text: cut(v, 300)}));
    })));
  }
  return h('div', null, head, h('div', {class: 'tablewrap', style: 'max-height:none'}, h('table', {class: 'itbl'},
    h('tr', null, h('th', {text: '#'}), fs.map(f => h('th', {class: pick ? 'pv' : '', title: pick ? '{{' + nid + ':' + f + '}}' : null,
      'data-pick': pickAttr(pick, {nid: nid, kind: 'field', path: f}), text: f}))),
    rows.map((r, i) => h('tr', {class: pick && sm.picked === i ? 'picked' : null, 'data-row': i},
      h('td', {class: 'muted nowrap'}, canTry ? h('button', {class: 'rowtry', title: '이 행 값으로 ' + ED.id + ' 테스트',
        text: '▶', onclick: e => { e.stopPropagation(); testRow(nid, i); }}) : null, ' ' + (r._index != null ? r._index : i)), fs.map(f => {
      const v = r[f] == null ? '' : String(r[f]);
      return h('td', {class: pick ? 'pv' : '', title: v.length > 40 ? v : null, 'data-pick': pickAttr(pick, {nid: nid, kind: 'field', path: f, value: v}), text: cut(v, 60)});
    }))))));
}
function countsView(sm){
  const c = sm.counts, po = sm.passed_over || [];
  const NAME = {known: '수집됨', dup: '키 겹침', given_up: '포기(5회 실패)'};
  return h('div', null,
    h('div', {class: 'stats'}, [['신규', c.new], ['수집됨', c.known], ['키 겹침', c.dup], ['포기', c.given_up]]
      .map(x => h('div', null, h('b', {text: x[1] || 0}), x[0]))),
    sm.preview ? h('div', {class: 'msg', text: '신규 항목이 없어 다음 노드를 미리 볼 수 있도록 수집된 첫 항목(' + sm.preview + ')을 1건 전달했습니다. 테스트라 수집 이력은 바뀌지 않습니다.'}) : null,
    po.length ? h('div', {class: 'small muted', text: '제외된 항목: ' + po.map(p => p[0] + '(' + (NAME[p[1]] || p[1]) + ')').join(', ')}) : null);
}
function sampleView(nid, sm, pick){
  const out = [];
  if (sm.error) out.push(h('div', {class: 'msg err', text: sm.error}));
  if (sm.counts) out.push(countsView(sm));
  if (sm.branch) out.push(h('div', {class: 'stats'}, [['참', sm.branch.true], ['거짓', sm.branch.false]].map(x => h('div', null, h('b', {text: x[1] || 0}), x[0]))));
  if (sm.kind === 'resp') out.push(respView(nid, sm, pick));
  else if (sm.kind === 'items') out.push(itemsView(nid, sm, pick));
  else if (!sm.counts && !sm.error) out.push(h('div', {class: 'muted pad', text: '테스트했지만 나온 것이 없습니다(들어온 것 ' + sm.in + '개).'}));
  return h('div', null, out);
}
function renderIn(){
  const box = $('fedin'), n = fnode(ED.id), anc = ancestors(ED.id);
  if (!anc.length){
    setKids(box, h('div', {class: 'phead'}, h('b', {text: '입력'})),
      h('div', {class: 'muted pad', text: n.type === 'request' ? '첫 노드라 앞에서 받을 값이 없습니다. 가운데에 요청 원문을 붙여 넣으세요.'
        : '이전 노드가 없습니다. 캔버스에서 이전 노드의 오른쪽 동그라미를 끌어 이 노드에 놓아 이으세요.'}));
    return;
  }
  if (anc.indexOf(ED.src) < 0) ED.src = defaultSrc(ED.id);
  const sel = h('select', {title: '볼 이전 노드 선택', onchange: e => { ED.src = e.target.value; renderIn(); }},
    anc.map(a => h('option', {value: a, text: nlabel(a) + (F.samples[a] ? '' : ' (테스트 전)')})));
  sel.value = ED.src;
  const sm = F.samples[ED.src];
  setKids(box,
    h('div', {class: 'phead'}, h('b', {text: '입력'}), sel,
      h('button', {text: '이전 노드까지 테스트', title: '이 노드 직전까지 실행해 값을 확인합니다', onclick: () => runTest(parentOf(ED.id))})),
    (fnode(ED.src) || {}).type === 'split' ? rowNav(ED.src) : null,
    sm ? sampleView(ED.src, sm, true)
       : h('div', {class: 'muted pad', text: '아직 테스트하지 않았습니다. "이전 노드까지 테스트"를 누르면 이 노드 직전까지 실행해 값을 보여 줍니다.'}));
}
/* 중복 제거 노드: 수집 이력 대조표 */
const CMP = {fid: null, doc: null, filter: 'all', sel: {}};
const CST = {new: '미수집', known: '수집됨', saved: '이번에 저장', failed: '실패', filtered: '분기 제외', dup: '키 겹침',
  given_up: '포기(5회 실패)', reset: '재수집 대상'};
const CGROUP = {all: null, todo: ['new', 'failed', 'reset'], done: ['known', 'saved'], other: ['filtered', 'dup', 'given_up']};
async function loadCompare(force){
  if (!F.flow) return;
  if (!force && CMP.fid === F.flow.id && CMP.doc) return;
  const fid = F.flow.id;
  let doc = {};
  try { doc = await api('/api/flow/compare?id=' + encodeURIComponent(fid)); } catch (e){}
  if (!F.flow || F.flow.id !== fid) return;
  CMP.fid = fid; CMP.doc = doc || {}; CMP.sel = {};
  if (ED.id && (fnode(ED.id) || {}).type === 'dedupe') renderOut();
}
function compareView(nid){
  const sm = F.samples[nid];
  const fileNode = CMP.fid === F.flow.id && CMP.doc && CMP.doc.nodes ? CMP.doc.nodes[nid] : null;
  let rows = null, src = '';
  if (fileNode){
    rows = fileNode.rows || [];
    src = '마지막 실행 ' + CMP.doc.at + ' · ' + ({quick: '신규만 수집 — 앞쪽 페이지만 봤을 수 있음', full: '전체 확인 후 수집', count: '미수집 대조'}[CMP.doc.mode] || CMP.doc.mode)
      + (fileNode.cut ? ' · 앞의 ' + rows.length + '개만 기록' : '');
  } else if (sm && sm.compare){ rows = sm.compare; src = '테스트 결과(첫 페이지만)'; }
  const wrap = h('div', {class: 'cmp'});
  const runBtn = h('button', {class: 'pri', text: '▶ 미수집 대조 (다운로드 안 함)',
    title: '목록을 끝까지 보며 메일마다 수집됨/미수집을 확인합니다("미수집 대조(다운로드 안 함)" 실행과 같음)', onclick: async () => {
      if (refBlock(null)) return;
      if (!(await saveOk('대조하지 않았습니다.'))) return;
      try { await post('/api/flow/run', {id: F.flow.id, mode: 'count', max_new: 0}); } catch (e){ fmsg(e.message, 'err'); return; }
      CMP.waiting = true;
      fmsg('대조하는 중입니다. 끝나면 이 표가 바뀝니다(진행은 아래 실행 로그).', '');
      showBottom('log'); pollOnce();
    }});
  wrap.append(h('div', {class: 'phead'}, h('b', {text: '수집 이력 대조'})),
    h('div', {class: 'row'}, runBtn, h('button', {text: '새로 고침', onclick: () => loadCompare(true)})));
  if (!rows || !rows.length){
    wrap.append(h('div', {class: 'muted small', text: '아직 대조한 적이 없습니다. 위 버튼을 누르거나 프로젝트를 실행하면, 목록의 메일마다 수집됨/미수집이 여기에 나옵니다.'}));
    return wrap;
  }
  const cnt = {};
  rows.forEach(r => { cnt[r[1]] = (cnt[r[1]] || 0) + 1; });
  const sum = g => CGROUP[g].reduce((a, s) => a + (cnt[s] || 0), 0);
  const tots = (fileNode && CMP.doc.totals) || [], whole = CMP.doc && CMP.doc.mode !== 'quick';
  if (tots.length) wrap.append(h('div', {class: 'small ' + (whole && tots.some(t => t.seen < t.total) ? 'warn' : 'muted'),
    text: '웹메일 전체 개수: ' + tots.map(t => (t.label ? t.label + ' ' : '') + t.total.toLocaleString() + (whole ? '(목록에서 ' + t.seen.toLocaleString() + '개 봄)' : '')).join(' · ')
      + (tots.length > 1 ? ' — 합계 ' + tots.reduce((a, t) => a + t.total, 0).toLocaleString() : '')
      + (CMP.doc.kept != null ? ' / 이 프로젝트 수집 이력 ' + CMP.doc.kept.toLocaleString() + '통' : '')}));
  // '신규만 수집'에서도 끝까지 보는 목록: 순서를 직접 "오래된 메일부터"로 정했거나, 자동인데 최신순으로 알아보지 못한 것(섞임·모름)
  const oset = o => ((fnode(o.node) || {}).paging || {}).order || 'auto';
  const odd = ((fileNode && CMP.doc.orders) || []).filter(o => oset(o) === 'oldest' || (oset(o) === 'auto' && o.order !== 'newest'));
  if (odd.length) wrap.append(h('div', {class: 'small muted', text: '목록 순서: '
    + odd.map(o => (o.label ? o.label + ' ' : '') + (oset(o) === 'oldest' ? '오래된 메일부터(직접 정함)' : o.text)).join(' · ')
    + ' — "신규만 수집"도 이 목록은 끝까지 봅니다.'}));
  wrap.append(h('div', {class: 'small muted', text: src}),
    h('div', {class: 'stats'}, [['목록', rows.length], ['수집됨', sum('done')], ['미수집·실패', sum('todo')], ['제외·겹침·포기', sum('other')]]
      .map(x => h('div', null, h('b', {text: x[1].toLocaleString()}), x[0]))));
  const shown = rows.filter(r => !CGROUP[CMP.filter] || CGROUP[CMP.filter].indexOf(r[1]) >= 0);
  const canReset = r => ['known', 'saved', 'failed', 'filtered', 'given_up'].indexOf(r[1]) >= 0;
  const visible = shown.slice(0, 500);
  const selN = () => Object.keys(CMP.sel).length;
  const resetBtn = h('button', {text: '선택한 ' + selN() + '건을 재수집 대상으로 표시', disabled: !selN(),
    title: '잘못 "수집됨"으로 기록된 메일 등을 다음 실행에서 다시 받게 합니다. 보관함의 메일은 그대로 둡니다', onclick: async () => {
      const keys = Object.keys(CMP.sel);
      if (!confirm(keys.length + '건을 미수집으로 되돌릴까요?\n다음 실행(전체 확인 후 수집)에서 다시 받습니다. 보관함에 이미 있는 메일은 그대로입니다.')) return;
      let r;
      try { r = await post('/api/flow/forget', {id: F.flow.id, keys: keys}); } catch (e){ fmsg(e.message, 'err'); return; }
      fmsg(r.reset + '건을 미수집으로 되돌렸습니다. 다음 실행은 목록을 끝까지 보며 다시 받습니다.', 'ok');
      CMP.sel = {};
      await loadCompare(true);
    }});
  const allBox = h('input', {type: 'checkbox', title: '보이는 것 중 되돌릴 수 있는 것 모두', onchange: e => {
    visible.filter(canReset).forEach(r => { if (e.target.checked) CMP.sel[r[0]] = 1; else delete CMP.sel[r[0]]; });
    renderOut();
  }});
  wrap.append(h('div', {class: 'cmpbar'}, [['all', '전체'], ['todo', '미수집·실패'], ['done', '수집됨'], ['other', '제외·겹침·포기']].map(x =>
    h('button', {class: CMP.filter === x[0] ? 'on' : '', text: x[1] + ' ' + (x[0] === 'all' ? rows.length : sum(x[0])),
      onclick: () => { CMP.filter = x[0]; renderOut(); }})), resetBtn),
    h('div', {class: 'tablewrap', style: 'max-height:380px'}, h('table', {class: 'itbl'},
      h('tr', null, h('th', null, allBox), h('th', {text: '상태'}), h('th', {text: '키'}), h('th', {text: '제목'}), h('th', {text: '보낸사람'}), h('th', {text: '날짜'})),
      visible.map(r => h('tr', null,
        h('td', null, canReset(r) ? h('input', {type: 'checkbox', checked: !!CMP.sel[r[0]], onchange: e => {
          if (e.target.checked) CMP.sel[r[0]] = 1; else delete CMP.sel[r[0]];
          resetBtn.textContent = '선택한 ' + selN() + '건을 재수집 대상으로 표시'; resetBtn.disabled = !selN();
        }}) : null),
        h('td', {class: 'st s-' + r[1], text: CST[r[1]] || r[1]}), h('td', {text: r[0]}),
        h('td', {title: r[2], text: cut(r[2], 50)}), h('td', {title: r[3], text: cut(r[3], 24)}), h('td', {text: r[4]}))))),
    shown.length > visible.length ? h('div', {class: 'small muted', text: '앞의 500개만 보입니다(위 버튼으로 걸러 보세요).'}) : '');
  return wrap;
}
function renderOut(){
  const n = fnode(ED.id), sm = F.samples[ED.id];
  const how = {request: '다음 노드에서 {{' + n.id + ':json:경로}} · {{' + n.id + ':header:이름}} · {{' + n.id + ':cookie:이름}}',
    split: '다음 노드에서 {{' + n.id + ':필드}}', dedupe: '신규 항목만 다음 노드로 전달됩니다', save: '실행할 때 대상 응답을 보관함에 저장합니다'}[n.type];
  const sp = n.type !== 'split' ? splitAbove(ED.id) : null;
  setKids($('fedout'), h('div', {class: 'phead'}, h('b', {text: '출력'}), h('span', {class: 'small muted', text: how})),
    sp && sm ? rowNav(sp) : null,
    sm ? sampleView(ED.id, sm, false)
       : h('div', {class: 'muted pad', text: '아직 테스트하지 않았습니다. 위의 "▶ 이 노드까지 테스트"를 누르세요.'}),
    n.type === 'dedupe' ? compareView(ED.id) : null);
  if (n.type === 'dedupe' && CMP.fid !== F.flow.id) loadCompare(true);
}
$('fedin').addEventListener('click', e => {
  const t = e.target.closest('[data-pick]');
  if (!t) return;
  e.preventDefault();
  onPick(JSON.parse(t.getAttribute('data-pick')));
});

/* 값 고르기 → 이 노드에 잇기 */
function refText(p){
  if (p.kind === 'field') return '{{' + p.nid + ':' + p.path + '}}';
  if (p.kind === 'json') return '{{' + p.nid + ':json:' + p.path + '}}';
  if (p.kind === 'whole') return '{{' + p.nid + ':' + p.path + '}}';
  return '{{' + p.nid + ':' + p.kind + ':' + p.path + '}}';
}
function splitPath(path){
  const ps = String(path).split('.');
  for (let i = ps.length - 1; i >= 0; i--)
    if (/^\d+$/.test(ps[i])) return {arr: ps.slice(0, i).join('.'), rest: ps.slice(i + 1).join('.') || 'value'};
  return null;
}
function arrayKeys(reqId, path){
  const rs = F.samples[reqId];
  const a = rs && rs.arrays ? rs.arrays.find(x => x.path === (path || '')) : null;
  return a && a.keys ? a.keys : [];
}
async function linkAfterSplit(sid, head){
  // 나눌 것을 정하면: 분할을 바로 테스트해 항목을 만들고, 뒤의 요청 노드(메일 다운로드 등)를 다시 읽어 항목 값에 연결한다
  fmsg(head + ' 항목을 만들고 뒤의 요청을 연결하는 중…', '');
  ED.autoTesting = true;
  try { await runTest(sid); } finally { ED.autoTesting = false; }
  if (!splitReady(sid)){ fmsg(head + ' 테스트에서 항목이 나오지 않았습니다. 위 메시지와 왼쪽 입력을 확인하세요.', 'warn'); return; }
  const done = [], none = [];
  for (const k of descendants(sid)){
    const d = fnode(k);
    if (!d || d.type !== 'request' || !(d.raw || '').trim()) continue;
    const before = JSON.stringify(d.slots || {});
    await doRead(d, true);
    const links = Object.keys(d.slots || {}).filter(c => (d.slots[c] || {}).src === 'expr').map(c => c.split('|')[1] + ' ← ' + d.slots[c].expr);
    if (JSON.stringify(d.slots || {}) !== before && links.length) done.push(nlabel(k) + ': ' + links.join(', '));
    else if (!links.length) none.push(nlabel(k));
  }
  drawCanvas();
  if (ED.id === sid){ renderIn(); renderOut(); renderSet(); }
  const dk = descendants(sid).map(fnode).find(d => d && d.type === 'dedupe');
  const spn = fnode(sid), rid = spn.source || nearestReq(sid), rs = F.samples[rid];
  let totMsg = '';
  if (!spn.total && rs && rs.totals){
    const strong = rs.totals.filter(t => t.strong);
    if (strong.length === 1){
      spn.total = '{{' + rid + ':json:' + strong[0].path + '}}'; dirty();
      totMsg = '\n전체 개수: ' + strong[0].path + ' = ' + strong[0].value.toLocaleString() + ' (끝까지 본 뒤 목록에서 본 수와 견줍니다)';
      if (ED.id === sid) renderSet();
    }
  }
  fmsg(head + ' 항목 ' + (F.samples[sid].out || F.samples[sid].rows.length) + '개.'
    + (dk && dk.key ? '\n중복 제거 키: ' + dk.key : '') + totMsg
    + (F.samples[sid].order ? '\n목록 순서: ' + orderText(F.samples[sid].order) : '')
    + (done.length ? '\n연결함 — ' + done.join(' / ') : '')
    + (none.length ? '\n⚠ ' + none.join(', ') + '에 항목 값으로 연결된 파라미터가 없습니다. 그 노드를 열어 메일 번호 칸의 "항목 값"에서 고르세요.' : ''),
    none.length ? 'warn' : 'ok');
}
function fillDedupeKey(sid, field, force){
  if (!field) return;
  // 편지함처럼 "값마다 반복"으로 여러 목록을 도는 요청이면, 편지함마다 번호가 따로 매겨지는 웹메일에서
  // 다른 편지함 메일이 '키 겹침'으로 빠지지 않게 그 값을 키 앞에 붙인다
  const spn = fnode(sid) || {}, rid = spn.source || nearestReq(sid), req = rid ? fnode(rid) : null;
  const lc = req ? Object.keys(req.slots || {}).find(c => (req.slots[c] || {}).src === 'list') : null;
  const key = (lc ? '{{' + rid + ':slot:' + lc + '}}/' : '') + '{{' + sid + ':' + field + '}}';
  descendants(sid).forEach(k => {
    const d = fnode(k);
    if (d.type === 'dedupe' && (force || !(d.key || '').trim())){ d.key = key; dirty(); refreshCard(k); }
  });
}
function placeRef(t, note, value){
  const n = fnode(ED.id);
  const inp = ED.armed && document.body.contains(ED.armed) ? ED.armed : null;
  if (inp){
    const s = inp.selectionStart != null ? inp.selectionStart : inp.value.length;
    const e = inp.selectionEnd != null ? inp.selectionEnd : s;
    inp.value = inp.value.slice(0, s) + t + inp.value.slice(e);
    inp.dispatchEvent(new Event('input'));
    inp.focus();
    try { inp.setSelectionRange(s + t.length, s + t.length); } catch (er){}
    fmsg(t + ' 를 넣었습니다' + (note || '') + '.', 'ok');
    return;
  }
  if (n.type === 'request' && ED.rows && ED.rows.length){
    const rows = ED.rows.slice().sort((a, b) => (b.value === value) - (a.value === value));
    fmsg(t + ' — 어느 파라미터에 넣을까요?' + (note || ''), '', rows.slice(0, 24).map(r => h('button', {class: r.value === value ? 'pri' : '',
      text: r.label + (r.value === value ? ' (원문 값과 같음)' : r.value ? ' (' + cut(r.value, 14) + ')' : ''), onclick: () => {
        n.slots = n.slots || {};
        n.slots[r.code] = {src: 'expr', expr: t};
        dirty(); refreshCard(n.id); renderSlots(); renderPaging();
        fmsg(r.label + ' 파라미터에 ' + t + ' 를 넣었습니다.', 'ok');
      }})));
    return;
  }
  fmsg('먼저 가운데 설정에서 값을 넣을 입력 칸을 한 번 누른 뒤 다시 선택하세요: ' + t + (note || ''), 'warn');
}
function insertSplitBetween(srcNid, cfg){
  const me = ED.id, par = parentOf(me), pn = par ? fnode(par) : null;
  if (pn && pn.type === 'split' && (pn.mode || 'json') === cfg.mode
      && (cfg.mode === 'json' ? (pn.path || '') === (cfg.path || '') : pn.pattern === cfg.pattern)) return pn.id;
  if (par !== srcNid){
    fmsg(srcNid + '의 응답을 항목으로 나누려면 ' + srcNid + ' 바로 뒤에 "항목 추출"을 두고 그 뒤에 이 노드를 연결해야 합니다. 지금 이 노드는 '
      + (par ? par + '에 연결되어' : '어디에도 연결되어 있지 않') + (par ? ' 있습니다.' : '습니다.') + ' 이미 항목 추출 노드가 있으면 입력 위 선택에서 그 노드를 골라 값을 누르세요.', 'warn');
    return null;
  }
  const m = fnode(me), id = nextId();
  const s = Object.assign({id: id, type: 'split', name: '항목 추출', x: m.x, y: m.y}, cfg);
  [me].concat(descendants(me)).forEach(k => { fnode(k).x += NW + 50; });
  F.flow.nodes.push(s);
  const old = F.flow.edges.find(e => e[0] === srcNid && e[1] === me) || [];
  F.flow.edges = F.flow.edges.filter(e => !(e[0] === srcNid && e[1] === me));
  F.flow.edges.push(edgeTo(srcNid, id, old[2]), [id, me]);
  if (cfg.mode === 'json'){ const k = arrayKeys(srcNid, cfg.path); if (k.length) fillDedupeKey(id, k[0]); }
  dirty(); drawCanvas(); renderIn();
  return id;
}
function setSplitFrom(n, nid){ if (nid && nid !== nearestReq(n.id)) n.source = nid; else delete n.source; }
function onPick(p){
  const n = fnode(ED.id);
  if (!n) return;
  if (n.type === 'split'){
    if (p.kind === 'regex'){
      n.mode = 'regex'; n.pattern = p.pattern; n.name_field = p.name || n.name_field || 'value';
      setSplitFrom(n, p.nid);
      dirty(); refreshCard(n.id); renderSet(); renderIn();
      fillDedupeKey(n.id, n.name_field);
      linkAfterSplit(n.id, '정규식으로 나눕니다: ' + p.pattern + '.');
      return;
    }
    let path = null, field = '';
    if (p.kind === 'array') path = p.path;
    else if (p.kind === 'json'){ const sp = splitPath(p.path); if (sp){ path = sp.arr; field = sp.rest !== 'value' ? sp.rest : ''; } }
    if (path === null){ fmsg('배열 안의 값이나 "항목마다"를 눌러 주세요. JSON 배열이 아니면 분할 방식을 "정규식"으로 바꾸세요.', 'warn'); return; }
    n.mode = 'json'; n.path = path;
    setSplitFrom(n, p.nid);
    const k = arrayKeys(p.nid, path);
    dirty(); refreshCard(n.id); renderSet(); renderIn();
    // 배열 안의 값(mailId 등)을 눌렀으면 그것을 키로, "항목마다"만 눌렀으면 추천 키로(비어 있을 때만)
    if (field) fillDedupeKey(n.id, field, true);
    else if (k.length) fillDedupeKey(n.id, k[0]);
    linkAfterSplit(n.id, '배열 "' + (path || '(맨 바깥)') + '"의 항목마다 나눕니다'
      + (field ? ' — 키: ' + field : k.length ? ' (키 후보: ' + k.join(', ') + ')' : '') + '.');
    return;
  }
  if (n.type === 'dedupe'){
    if (p.kind === 'field'){
      const t = refText(p), ps = keyParts(n.key);
      const i = ps.findIndex(x => isRefPart(x) && new RegExp('^\\{\\{\\s*' + p.nid + '\\s*:(?!\\s*(slot|label|json|header|cookie)\\s*:)').test(x));
      if (i >= 0){ ps[i] = t; n.key = ps.join(''); } else n.key = t;
      dirty(); refreshCard(n.id); renderSet(); fmsg('키: ' + keyHuman(n.key) + '  (' + n.key + ')', 'ok');
    }
    else if (p.kind === 'slot'){ n.key = refText(p) + '/' + (n.key || ''); dirty(); refreshCard(n.id); renderSet(); fmsg('키 앞에 붙였습니다: ' + n.key, 'ok'); }
    else fmsg('"중복 제거" 노드는 항목 추출 결과 표의 셀을 눌러 키를 선택하세요(입력 위 선택에서 항목 추출 노드를 고릅니다).', 'warn');
    return;
  }
  if (p.kind === 'regex') return;
  if (p.kind === 'array'){
    if (n.type !== 'request'){ fmsg('배열을 나누려면 앞에 "항목 추출" 노드를 두세요.', 'warn'); return; }
    const sid = insertSplitBetween(p.nid, {mode: 'json', path: p.path});
    if (sid) fmsg('"' + (p.path || '(맨 바깥)') + '"의 항목마다 이 요청을 보내도록 항목 추출(' + sid + ')을 사이에 추가했습니다. 입력 위 선택에서 '
      + sid + '를 고르고 "이전 노드까지 테스트"를 누르면 항목의 값을 고를 수 있습니다.', 'ok');
    return;
  }
  if (p.kind === 'json' && n.type === 'request'){
    const sp = splitPath(p.path);
    if (sp){
      fmsg('"' + p.path + '"은(는) 배열 안의 값입니다. 어떻게 쓸까요?', '', [
        h('button', {class: 'pri', text: '항목마다 — 배열 "' + (sp.arr || '맨 바깥') + '"의 항목마다 이 요청을 보냄', onclick: () => {
          const sid = insertSplitBetween(p.nid, {mode: 'json', path: sp.arr});
          if (sid) placeRef('{{' + sid + ':' + sp.rest + '}}', ' — 항목 추출(' + sid + ')을 사이에 추가했습니다', p.value);
        }}),
        h('button', {text: '이 값 하나만', onclick: () => placeRef(refText(p), '', p.value)})]);
      return;
    }
  }
  placeRef(refText(p), '', p.value);
}
document.addEventListener('selectionchange', () => {
  if (!ED.id) return;
  const s = document.getSelection(), t = s ? s.toString() : '';
  const an = s && s.anchorNode ? (s.anchorNode.nodeType === 1 ? s.anchorNode : s.anchorNode.parentElement) : null;
  const ok = an && an.closest && an.closest('#fedin pre.rawtext') && t.trim() && t.length <= 300 && t.indexOf('\n') < 0;
  ED.selText = ok ? t : '';
  ED.selAt = null;
  if (ED.selText && s.rangeCount){     // 고른 자리(원문 처음부터 몇 번째 글자) — 같은 값이 여러 곳에 있어도 그 자리의 앞뒤로 규칙을 만든다
    try {
      const r0 = s.getRangeAt(0), rr = document.createRange();
      rr.setStart(an.closest('#fedin pre.rawtext'), 0); rr.setEnd(r0.startContainer, r0.startOffset);
      ED.selAt = rr.toString().length;
    } catch (e){ ED.selAt = null; }
  }
  const b = $('fedselbtn');
  b.classList.toggle('hide', !ED.selText);
  if (ED.selText) b.textContent = '선택한 텍스트 사용: "' + cut(t, 28) + '"';
});
$('fedselbtn').addEventListener('mousedown', e => e.preventDefault());
$('fedselbtn').addEventListener('click', () => useSelection(ED.selText));
async function useSelection(t){
  if (!t || !ED.id) return;
  const n = fnode(ED.id), src = ED.src, sm = F.samples[src];
  if (!sm || sm.kind !== 'resp'){ fmsg('텍스트는 요청 노드의 응답("원문" 보기)에서 골라 주세요.', 'warn'); return; }
  if (n.type === 'dedupe'){ fmsg('"중복 제거" 노드는 항목 추출 결과 표의 셀을 눌러 키를 선택하세요.', 'warn'); return; }
  let r;
  try { r = await post('/api/flow/derive', {flow: F.flow, node: src, values: [t], at: ED.selAt}); }
  catch (e){ fmsg(e.message, 'err'); return; }
  if (n.type === 'split'){
    n.mode = 'regex'; n.pattern = r.pattern; n.name_field = n.name_field || 'value';
    setSplitFrom(n, src);
    dirty(); refreshCard(n.id); renderSet();
    fillDedupeKey(n.id, n.name_field);
    fmsg('그런 값을 잡는 정규식을 만들었습니다(응답에서 ' + r.count + '개): ' + r.pattern + ' — "이 노드까지 테스트"로 확인하세요.', 'ok');
    return;
  }
  const doSplit = () => {
    const sid = insertSplitBetween(src, {mode: 'regex', pattern: r.pattern, name_field: 'value'});
    if (sid) placeRef('{{' + sid + ':value}}', ' — 응답 원문에서 그 값을 추출하는 항목 추출(' + sid + ', 정규식, ' + r.count + '개)을 사이에 추가했습니다', t);
  };
  const one = '{{' + src + ':body|re:' + r.pattern + '}}';
  if (/[{}]/.test(r.pattern)){ doSplit(); return; }
  fmsg('"' + cut(t, 30) + '" — 응답에 이런 꼴의 값이 ' + r.count + '개 있습니다. 어떻게 쓸까요?', '', [
    h('button', {class: r.count === 1 ? 'pri' : '', title: one, text: '값 하나만 — 보낼 때마다 응답에서 ' + (r.count > 1 ? '처음 나오는 것을 ' : '') + '꺼내 넣기',
      onclick: () => placeRef(one, ' — 응답 원문에서 정규식으로 꺼냅니다(re 필터)', t)}),
    h('button', {class: r.count > 1 ? 'pri' : '', text: '항목마다 — 값 ' + r.count + '개마다 이 요청을 보냄(항목 추출 추가)', onclick: doSplit})]);
}

/* 설정 칸 */
function renderSet(){
  const n = fnode(ED.id), box = $('fedset');
  const parts = [h('div', {class: 'phead'}, h('b', {text: '설정'}))];
  const unv = (n.unverified || []).filter(r => fnode(r) && nodeRefs(n).indexOf(r) >= 0);
  if (unv.length) parts.push(h('div', {class: 'msg warn'},
    '다른 프로젝트에서 붙인 노드입니다. ' + unv.map(r => '{{' + r + ':…}}').join(', ') + '이(가) 이 프로젝트의 ' + unv.map(nlabel).join(', ')
      + '을(를) 가리킵니다. 원래 프로젝트와 같은 노드가 맞으면 아래 단추를 누르고, 아니면 참조를 고치세요. 그 전에는 실행하지 않습니다. ',
    h('button', {text: '맞음 — ' + unv.join(', ') + ' 그대로 쓰기', onclick: () => {
      histPush(); delete n.unverified; dirty(); drawCanvas(); renderSet();
      fmsg(nlabel(n.id) + '의 참조 ' + unv.join(', ') + '을(를) 이 프로젝트의 노드로 확인했습니다.', 'ok');
    }})));
  if (n.type === 'request') parts.push(setRequest(n));
  else if (n.type === 'split') parts.push(setSplit(n));
  else if (n.type === 'dedupe') parts.push(setDedupe(n));
  else if (n.type === 'save') parts.push(setSave(n));
  else if (n.type === 'if') parts.push(setIf(n));
  setKids(box, parts);
  ED.armed = null;
  if (n.type === 'request'){ renderSlots(); renderPaging(); }
}
function sourceSelect(n, first){
  const reqs = ancestors(n.id).filter(a => (fnode(a) || {}).type === 'request');
  // 고른 요청을 지웠거나 선을 바꿔 앞쪽에 없으면: 그대로 보여 주고 다시 고르게 한다(첫 줄로 보이면 고칠 것이 없는 줄 안다)
  const stale = n.source && reqs.indexOf(n.source) < 0 ? n.source : '';
  const sel = h('select', {class: stale ? 'bad' : null, onchange: e => {
      if (e.target.value && e.target.value !== stale) n.source = e.target.value; else if (!e.target.value) delete n.source; else return;
      if (n.type === 'split') ED.src = n.source || nearestReq(n.id);
      dirty(); drawCanvas(); renderSet(); renderIn(); }},
    h('option', {value: '', text: first + (reqs[0] ? ' (' + nlabel(reqs[0]) + ')' : '')}), reqs.map(a => h('option', {value: a, text: nlabel(a)})),
    stale ? h('option', {value: stale, text: '⚠ ' + (fnode(stale) ? nlabel(stale) + ' — 앞쪽에 연결 안 됨' : stale + ' — 지운 노드') + ', 다시 고르세요'}) : null);
  sel.value = n.source || '';
  return sel;
}
function setRequest(n){
  const ta = h('textarea', {rows: 7, spellcheck: 'false',
    placeholder: 'Burp의 Request 창에서 Ctrl+A, Ctrl+C로 복사한 원문 전체(또는 Copy as cURL)를 붙여 넣으세요.\n쿠키가 들어 있으면 이 프로젝트의 세션으로 옮기고 원문에서는 뺍니다.'});
  ta.value = n.raw || '';
  ta.addEventListener('input', () => { n.raw = ta.value; ED.rawDirty = true; dirty(); refreshCard(n.id); });
  ta.addEventListener('blur', () => { if (ED.rawDirty) doRead(n, true); });
  ED.rawEl = ta;
  ED.baseEl = bindInput(n, 'base', {placeholder: 'https://호스트 (원문에 Host가 있으면 비워 둠)', style: 'flex:1;min-width:150px',
    title: 'Burp 원문에는 http·https가 안 나옵니다. 요청 분석 때 포트(80·8080)나 같은 호스트의 Origin·Referer 헤더로 짐작하고, 모르면 https로 둡니다. 틀리면 http://호스트 처럼 고치세요'});
  return h('div', null,
    h('div', {class: 'lbl', text: '요청 원문'}), ta,
    h('div', {class: 'row'},
      h('button', {class: 'pri', text: '요청 분석', title: '이전 노드를 테스트한 뒤 누르면 원문의 값이 이전 노드의 어느 값과 같은지 찾아 연결해 줍니다', onclick: () => doRead(n, true)}),
      h('span', {class: 'small muted', text: '기본 URL'}), ED.baseEl),
    h('div', {id: 'edhdr'}, hdrNote(n)),
    h('div', {id: 'edread'}),
    h('div', {id: 'edslots'}),
    h('div', {id: 'edpaging'}),
    h('label', {class: 'chk', style: 'margin-top:8px'}, h('input', {type: 'checkbox', checked: !!n.accept_errors, onchange: e => { n.accept_errors = e.target.checked; dirty(); }}),
      ' 오류 응답(4xx·5xx)도 다음 노드로 넘기기'),
    h('div', {class: 'row small', title: '이 노드가 요청을 보낼 때마다(페이지·항목마다) 먼저 이만큼 쉽니다. HTTP 설정의 "요청 간격"과 따로 더해집니다. 테스트 때도 기다립니다'},
      '이 요청 전 대기 ', waitInput(n), '초 (0 = 안 기다림, 최대 600)'));
}
function waitInput(n){
  const el = numInput(n, 'wait', 64);
  el.step = 'any'; el.min = '0'; el.max = '600';
  el.addEventListener('input', () => refreshCard(n.id));
  return el;
}
function rawHeaders(raw){     // 원문(HTTP 또는 Copy as cURL)의 헤더 [이름, 값]
  const s = raw || '', out = [];
  if (/^\s*curl\s/i.test(s)){
    const re = /(?:-H|--header)\s+(?:\$?'([^']*)'|"([^"]*)")/g;
    let m;
    while ((m = re.exec(s))){ const t = m[1] != null ? m[1] : m[2], i = t.indexOf(':'); if (i > 0) out.push([t.slice(0, i).trim(), t.slice(i + 1).trim()]); }
    return out;
  }
  const lines = s.replace(/\r/g, '').split('\n');
  let i = 0;
  while (i < lines.length && !lines[i].trim()) i++;
  for (i++; i < lines.length && lines[i].trim(); i++){ const j = lines[i].indexOf(':'); if (j > 0) out.push([lines[i].slice(0, j).trim(), lines[i].slice(j + 1).trim()]); }
  return out;
}
function hdrNote(n){     // 엔진(template_headers)과 같은 규칙: 이름에 authorization·csrf·xsrf·token·ticket, 또는 값이 "(세션)"이면 세션에서
  if (!(n.raw || '').trim()) return null;
  const sess = [], refs = [];
  rawHeaders(n.raw).forEach(p => {
    const lk = p[0].toLowerCase();
    if (lk === 'cookie' || lk === 'host' || lk.indexOf('proxy-') === 0) return;
    if (p[1].indexOf('{{') >= 0) refs.push(p[0]);
    else if (p[1] === '(세션)' || /(^authorization$|csrf|xsrf|token|ticket)/i.test(lk)) sess.push(p[0]);
  });
  return h('details', {class: 'small muted', style: 'margin:4px 0'},
    h('summary', {text: '헤더: ' + (sess.length ? '세션에서 채움 — ' + sess.join(', ') : '세션에서 채우는 것 없음')
      + (refs.length ? ' · 참조를 넣음 — ' + refs.join(', ') : '')}),
    h('div', null, '헤더는 파라미터 표에 나오지 않고 붙여 넣은 그대로 보냅니다. 이름에 authorization·csrf·xsrf·token·ticket이 든 헤더와 값 자리에 ',
      h('code', {text: '(세션)'}), '이라고 적은 헤더는 세션에서 채웁니다. 이전 노드의 값을 넣으려면 위 원문의 그 헤더 줄에 직접 적으세요(예: ',
      h('code', {text: 'Authorization: Bearer {{n1:json:access_token}}'}), ').'));
}
function splitReady(sid){ const ss = F.samples[sid]; return !!(ss && ss.kind === 'items' && (ss.rows || []).length); }
function splitRunnable(sid){     // 그 분할 노드까지 테스트할 수 있을 만큼 설정됐는지(요청 원문·나눌 배열·정규식)
  const sp = fnode(sid) || {}, rid = sp.source || nearestReq(sid), req = rid ? fnode(rid) : null;
  if (!req || !(req.raw || '').trim()) return false;
  if (sp.mode === 'regex') return !!(sp.pattern || '').trim();
  const rs = F.samples[rid];
  return !!sp.path || !(rs && rs.arrays && rs.arrays.length && !rs.arrays.some(a => a.path === ''));
}
async function doRead(n, apply){
  if (!F.flow || !n) return;
  const raw = (n.raw || '').trim();
  if (ED.id === n.id) ED.rawDirty = false;
  if (!raw){ if (ED.id === n.id){ ED.rows = []; renderSlots(); renderPaging(); } return; }
  // 항목 추출 뒤의 요청(메일 다운로드 등)이면, 분할 노드의 항목을 먼저 만들어 둬야 메일 번호를 항목 값에 연결할 수 있다
  const sid = apply ? ancestors(n.id).find(a => (fnode(a) || {}).type === 'split') : null;
  if (sid && !ED.autoTesting && !splitReady(sid) && splitRunnable(sid)){
    ED.autoTesting = true;
    fmsg('메일 번호 같은 값을 목록의 항목 값에 연결하려고 ' + nlabel(sid) + '까지 먼저 테스트합니다…', '');
    try { await runTest(parentOf(n.id)); } finally { ED.autoTesting = false; }
  }
  const sentRaw = n.raw, sentBase = n.base || '';
  let r;
  try { r = await post('/api/flow/read', {flow: F.flow, node: n.id, raw: sentRaw, base: sentBase}); }
  catch (e){ if (ED.id === n.id && $('edread')) msg($('edread'), 'err', e.message); return; }
  if (n.raw !== sentRaw || (n.base || '') !== sentBase){     // 그사이 고쳤으면 이번 결과는 버리고 고친 글로 다시 읽는다
    if (ED.id === n.id) return doRead(n, apply);
    return;
  }
  n.raw = r.raw; n.base = r.base;
  if (ED.baseEl && document.activeElement !== ED.baseEl) ED.baseEl.value = n.base;
  let folderSet = '', kept = 0;
  const linked = [];
  if (apply){
    // 원문을 조금 고친 것이면(파라미터가 대부분 그대로) 이미 정해 둔 설정은 두고 새로 생긴 파라미터만 자동 인식한다.
    // 다른 요청을 통째로 붙여 넣었으면 처음부터 다시 인식한다
    // 마지막으로 읽은 파라미터 목록은 노드에도 남겨 둔다(새로고침 뒤 처음 다시 읽을 때도 같은 요청인지 알아보게).
    // 그것도 없는 옛 노드는 정해 둔 칸만 아므로, 그 칸이 반 넘게 그대로 있으면 같은 요청으로 본다
    const old = n.slots || {}, known = LASTREAD[n.id] || (n.read && n.read.codes ? n.read : null);
    const prev = known || {host: r.host, codes: Object.keys(old)};
    const hit = r.slots.filter(x => prev.codes.indexOf(x.code) >= 0).length;
    const same = prev.host === r.host && (known ? hit * 2 >= r.slots.length : hit > 0 && hit * 2 >= prev.codes.length);
    const s = {};
    r.slots.forEach(x => {
      const isLink = x.cfg && x.cfg.src === 'expr';
      if (same && old[x.code]){ s[x.code] = old[x.code]; kept++; }
      else if (same && prev.codes.indexOf(x.code) >= 0){
        // 전에 "원문 그대로"로 둔 것: 이전 노드의 항목·요청 값과 같다고 찾았으면 연결한다(용도 추측은 그대로 둠)
        if (isLink){ s[x.code] = x.cfg; linked.push(x.label + ' ← ' + x.cfg.expr); }
      }
      else if (x.cfg && x.cfg.src !== 'keep'){ s[x.code] = x.cfg; if (isLink) linked.push(x.label + ' ← ' + x.cfg.expr); }
    });
    n.slots = s;
    // 편지함처럼 여러 값을 차례로 보내는 파라미터가 있으면, 뒤의 저장 노드 폴더를 그 이름으로(검색의 "편지함"으로 보임)
    const lists = Object.keys(s).filter(c => s[c].src === 'list');
    if (lists.length) descendants(n.id).forEach(k => {
      const d = fnode(k);
      if (d.type === 'save' && (!d.folder || d.folder === '{{flow}}')){ d.folder = '{{' + n.id + ':label:' + lists[0] + '}}'; refreshCard(k); folderSet = k; }
    });
  }
  LASTREAD[n.id] = n.read = {host: r.host, codes: r.slots.map(x => x.code)};
  dirty(); refreshCard(n.id);
  if (r.login) refreshSess();
  if (ED.id !== n.id) return;
  ED.rows = r.slots;
  if (ED.rawEl && document.activeElement !== ED.rawEl) ED.rawEl.value = n.raw;
  if ($('edhdr')) setKids($('edhdr'), hdrNote(n));
  const parts = [r.method + ' ' + r.base + r.path.split('?')[0]];
  if (r.login) parts.push('로그인 쿠키가 들어 있어 이 프로젝트의 세션으로 옮기고 원문에서는 뺐습니다.');
  if ((r.inline || []).length) parts.push('원문에 직접 적은 참조: ' + r.inline.join(', ') + ' — 보낼 때마다 채웁니다.');
  else if (r.session && r.session.set) parts.push('이 서버에는 프로젝트의 세션(쿠키 ' + r.session.cookies.length + '개)을 붙여 보냅니다.');
  if (apply && kept) parts.push('이미 정해 둔 파라미터 ' + kept + '곳의 설정은 그대로 두고, 나머지만 자동 인식했습니다.');
  else if (apply) parts.push('값이 들어가는 파라미터 ' + r.slots.length + '곳을 찾아 용도를 자동 인식했습니다. 틀린 것은 아래에서 고치세요.');
  if (folderSet) parts.push(folderSet + ' 저장 노드의 폴더를 "값마다 반복"에 적은 이름으로 맞췄습니다(검색 화면의 편지함으로 보임).');
  if (linked.length) parts.push('이전 노드 값에 연결: ' + linked.join(', ') + ' — 항목마다 이 값이 바뀌어 들어갑니다.');
  else if (sid && !(r.inline || []).length && !r.slots.some(x => ((n.slots || {})[x.code] || {}).src === 'expr'))
    parts.push('⚠ 항목 추출 뒤의 요청인데 항목 값에 연결된 파라미터가 없습니다. 이대로면 모든 항목이 같은 것을 받습니다. 메일 번호 칸의 "항목 값"에서 고르세요.');
  if ($('edread')) msg($('edread'), r.login ? 'ok' : '', parts.join('\n'));
  renderSlots(); renderPaging();
}
function renderSlots(){
  const n = fnode(ED.id), box = $('edslots');
  if (!box || !n) return;
  if (!ED.rows){ setKids(box, (n.raw || '').trim() ? h('div', {class: 'muted', text: '읽는 중…'}) : null); return; }
  if (!ED.rows.length){ setKids(box, (n.raw || '').trim() ? h('div', {class: 'muted', text: '바꿀 만한 파라미터가 없습니다. 원문 그대로 보냅니다.'}) : null); return; }
  n.slots = n.slots || {};
  const choices = itemChoices(n.id);
  const tb = h('table', {class: 'slots'}, h('tr', null, h('th', {text: '파라미터'}), h('th', {text: '원래 값'}), h('th', {text: '값 설정'})));
  ED.rows.forEach(r => {
    const cfg = n.slots[r.code] || {src: 'keep'};
    const sel = h('select', {onchange: e => setSrc(r, e.target.value)}, SRCS.map(s => h('option', {value: s[0], text: s[1]})));
    sel.value = cfg.src || 'keep';
    const setExpr = (expr, how) => {
      n.slots[r.code] = {src: 'expr', expr: expr};
      dirty(); refreshCard(n.id); renderSlots(); renderPaging();
      fmsg(r.label + ' ← ' + expr + (how || '') + ' — 항목마다 이 값이 바뀌어 들어갑니다.', 'ok');
    };
    // 이전 노드의 항목 값(항목 추출의 필드, 앞 요청에 넣은 값) 고르기: 칸을 누르고 왼쪽에서 고르는 대신 바로
    // 경로의 낱말 칸(api, mail, list.do)은 바뀔 일이 없어 고르개를 숨긴다. 숫자가 섞인 칸(/mail/30044)은 보여 준다
    const plainPath = /^path\|/.test(r.code) && (cfg.src || 'keep') === 'keep' && /^[A-Za-z_\-]+(\.[A-Za-z]+)?$/.test(r.value || '');
    const pick = choices.length && !plainPath && (cfg.src || 'keep') !== 'list' && cfg.src !== 'page' && cfg.src !== 'offset'
      ? h('select', {class: 'itempick', title: '이전 노드가 내보낸 항목의 값을 이 파라미터에 넣습니다',
          onchange: e => { if (e.target.value) setExpr(e.target.value); }},
          h('option', {value: '', text: '이전 노드 값 ▾'}),
          choices.map(c => h('option', {value: c.expr, text: c.text + (c.sample != null && String(c.sample) === r.value ? '  (원래 값과 같음)' : '')})))
      : null;
    if (pick && cfg.src === 'expr' && choices.some(c => c.expr === cfg.expr)) pick.value = cfg.expr;
    const sug = r.cfg && r.cfg.src === 'expr' && (cfg.src || 'keep') === 'keep'
      ? h('button', {class: 'pri', text: '넣기: ' + r.cfg.expr, title: r.why || '', onclick: () => setExpr(r.cfg.expr, ' (제안)')}) : null;
    tb.append(h('tr', {class: (cfg.src || 'keep') !== 'keep' ? 'on' : ''},
      h('td', {title: r.name || '', text: r.label}),
      h('td', {class: 'val', title: r.value, text: r.value}),
      h('td', null, h('div', {class: 'cfg'}, sel, cfgEditor(r, cfg), pick, sug), r.why ? h('div', {class: 'small muted', text: r.why}) : null)));
  });
  setKids(box, h('div', {class: 'lbl', text: '값이 들어가는 파라미터 — 바뀌어야 하는 파라미터만 "원문 그대로" 외의 것으로 고릅니다. "직접 입력·참조" 칸을 누른 뒤 왼쪽에서 값을 누르면 연결됩니다.'}),
    h('div', {class: 'tablewrap', style: 'max-height:none'}, tb),
    h('div', {class: 'small muted', style: 'margin-top:4px', text: '참조 뒤에 |필터를 붙여 값을 가공할 수 있습니다: |re:정규식(괄호 안을 꺼냄) · |replace:옛:새 · |unurl · |unb64 · |unhtml · |trim · |default:값 등(도움말 참고). '
      + '요청 원문의 주소나 본문(XML 등)에 {{n2:mailId}}처럼 직접 적어도 보낼 때마다 채웁니다.'}));
}
function itemChoices(nid){
  // 이 요청 노드에 넣을 수 있는 이전 노드의 값: 항목 추출의 필드({{n2:mailId}}), 앞 요청에 넣은 값({{n1:slot:…}})
  const out = [];
  ancestors(nid).forEach(a => {
    const an = fnode(a);
    if (!an) return;
    if (an.type === 'split'){
      const sm = F.samples[a], row = sm && sm.rows && sm.rows[0];
      let fs = sm && sm.kind === 'items' ? (sm.fields || []).filter(f => f[0] !== '_') : [];
      if (!fs.length && an.mode !== 'regex'){ const rid = an.source || nearestReq(a); fs = rid ? arrayKeys(rid, an.path || '') : []; }
      if (!fs.length && an.mode === 'regex') fs = [an.name_field || 'value'];
      fs.forEach(f => out.push({expr: '{{' + a + ':' + f + '}}', text: a + ' 항목의 ' + f + (row && row[f] != null ? ' (예: ' + cut(String(row[f]), 18) + ')' : ''),
        sample: row ? row[f] : null}));
    } else if (an.type === 'request'){
      const used = (F.samples[a] || {}).used || {};
      Object.keys(an.slots || {}).forEach(c => {
        const s = an.slots[c];
        if (s && s.src && s.src !== 'keep') out.push({expr: '{{' + a + ':slot:' + c + '}}', text: a + ' 요청에 넣은 ' + (c.split('|')[1] || c) + ' 값',
          sample: used[c] != null ? used[c] : null});
      });
    }
  });
  return out;
}
function numInput(obj, key, w){
  const el = h('input', {type: 'number', style: 'width:' + (w || 70) + 'px'});
  el.value = obj[key] == null ? '' : obj[key];
  el.addEventListener('input', () => { obj[key] = el.value === '' ? '' : +el.value; dirty(); });
  return el;
}
function cfgEditor(r, cfg){
  if (cfg.src === 'expr') return bindInput(cfg, 'expr', {class: 'armable', 'data-code': r.code, placeholder: '{{n2:mailKey}}', style: 'flex:1;min-width:170px'});
  if (cfg.src === 'list') return bindInput(cfg, 'values', {placeholder: '받은편지함=INBOX, 보낸편지함=Sent', style: 'flex:1;min-width:170px',
    title: '쉼표로 여러 값. 이름=값 으로 적으면 이름은 저장 폴더 이름 등에 씁니다({{노드:label:파라미터}})'});
  if (cfg.src === 'page' || cfg.src === 'offset') return h('span', {class: 'small'}, '시작값 ', numInput(cfg, 'start', 64), ' 증가값 ', numInput(cfg, 'step', 64));
  if (cfg.src === 'cursor') return h('span', {class: 'small', style: 'flex:1;display:flex;gap:6px;align-items:center;flex-wrap:wrap'}, '다음 값 위치 ',
    bindInput(cfg, 'next', {placeholder: 'json:data.nextCursor', style: 'flex:1;min-width:150px;font-family:Consolas,monospace',
      title: '이 요청의 응답에서 다음 페이지에 넣을 값을 꺼낼 곳. json:경로, header:이름, body|re:정규식 등. 값이 비면 목록 끝으로 봅니다'}),
    ' 첫 페이지 ', bindInput(cfg, 'first', {placeholder: '(원문 값)', style: 'width:90px', title: '첫 요청에 넣을 값. 비우면 원문 값을 그대로 씁니다'}));
  return null;
}
function setSrc(r, src){
  const n = fnode(ED.id);
  n.slots = n.slots || {};
  if (src === 'keep') delete n.slots[r.code];
  else {
    const cfg = {src: src};
    if (src === 'expr') cfg.expr = '';
    if (src === 'list') cfg.values = r.value;
    if (src === 'page'){ cfg.start = r.value === '0' ? 0 : 1; cfg.step = 1; }
    if (src === 'offset'){ cfg.start = 0; cfg.step = +r.value > 0 ? +r.value : 20; }
    if (src === 'cursor'){ cfg.next = cursorGuess(ED.id)[0] || ''; cfg.first = ''; }
    n.slots[r.code] = cfg;
  }
  dirty(); refreshCard(n.id); renderSlots(); renderPaging();
  if (src === 'expr'){
    const i = Array.from($('edslots').querySelectorAll('input.armable')).find(x => x.getAttribute('data-code') === r.code);
    if (i){ i.focus(); arm(i); }
  }
}
function renderPaging(){
  const n = fnode(ED.id), box = $('edpaging');
  if (!box || !n) return;
  const has = Object.keys(n.slots || {}).some(c => ['page', 'offset', 'cursor'].indexOf((n.slots[c] || {}).src) >= 0);
  const curCode = Object.keys(n.slots || {}).find(c => (n.slots[c] || {}).src === 'cursor'), sm0 = F.samples[n.id] || {};
  const guesses = curCode ? cursorGuess(n.id).filter(g => g !== n.slots[curCode].next) : [];
  if (!has){ setKids(box); return; }
  n.paging = n.paging || {max: 200, known_pages: 2};
  const ord = h('select', {title: '"신규만 수집"이 앞쪽 페이지에서 멈춰도 되는지 정합니다',
    onchange: e => { if (e.target.value === 'auto') delete n.paging.order; else n.paging.order = e.target.value; dirty(); }},
    [['auto', '자동 — 목록의 날짜·번호로 판단'], ['newest', '최신 메일부터 — 앞쪽 페이지에서 멈춤'], ['oldest', '오래된 메일부터 — 신규만 수집도 끝까지 봄']]
      .map(x => h('option', {value: x[0], text: x[1]})));
  ord.value = n.paging.order || 'auto';
  const sp = descendants(n.id).find(k => (fnode(k) || {}).type === 'split' && F.samples[k] && F.samples[k].order);
  setKids(box, h('div', {class: 'lbl', text: '페이지 넘기기'}),
    h('div', {class: 'row small'}, '최대 ', numInput(n.paging, 'max', 70), '페이지까지 · 수집된 항목만 있는 페이지가 ', numInput(n.paging, 'known_pages', 56), '회 연속이면 중단("신규만 수집" 실행일 때)'),
    curCode ? h('div', {class: 'row small'}, '커서: ',
      sm0.next_page !== undefined ? h('span', {class: sm0.next_page ? 'okc' : 'muted',
        text: sm0.next_page ? '테스트한 응답의 다음 페이지 값 ' + cut(String(sm0.next_page), 40) : '테스트한 응답에서 다음 페이지 값을 찾지 못했습니다(한 페이지뿐이거나 위치가 틀림)'})
        : h('span', {class: 'muted', text: '이 노드를 테스트하면 다음 페이지에 넣을 값이 보입니다'}),
      guesses.length ? h('span', {class: 'muted', text: ' · 후보 '}) : null,
      guesses.slice(0, 4).map(g => h('button', {class: 'cand', text: g, onclick: () => { n.slots[curCode].next = g; dirty(); renderSlots(); renderPaging(); }}))) : null,
    h('div', {class: 'row small'}, '목록 순서 ', ord,
      sp ? h('span', {class: 'muted', text: '테스트로 본 순서: ' + orderText(F.samples[sp].order)}) : null),
    h('label', {class: 'chk small', title: '켜지 않으면: 앞 페이지가 덜 찼을 때만 목록 끝으로 보고, 꽉 찼으면 "목록을 다 보지 못함"으로 둡니다(오류일 수도 있어서)'},
      h('input', {type: 'checkbox', checked: !!n.paging.end_4xx, onchange: e => { if (e.target.checked) n.paging.end_4xx = true; else delete n.paging.end_4xx; dirty(); }}),
      ' 마지막 페이지 다음은 4xx 오류(404 등)로 답하는 서버 — 목록 끝으로 봄'),
    h('div', {class: 'small muted', text: '빈 페이지, 앞 페이지와 똑같은 페이지, 항목이 하나도 없는 페이지가 나와도 멈춥니다. '
      + '오래된 메일부터 나오는 목록(또는 순서가 섞이거나 알아보지 못한 목록)은 새 메일이 뒤쪽에 있을 수 있으므로 "신규만 수집"도 끝까지 봅니다. '
      + '최대 페이지 수에 닿으면 그 뒤를 못 본 것으로 두고 "확인 필요"로 알립니다.'}));
}
function cursorGuess(id){     // 테스트한 응답 JSON에서 다음 페이지 값처럼 보이는 곳(next·cursor·token·after…)
  const sm = F.samples[id] || {}, out = [];
  if (!sm.json) return out;
  let obj;
  try { obj = JSON.parse(sm.cut ? sm.jtext : sm.text); } catch (e){ return out; }
  const walk = (o, path, depth) => {
    if (!o || typeof o !== 'object' || depth > 4 || out.length >= 6) return;
    if (Array.isArray(o)) return;
    Object.keys(o).forEach(k => {
      const v = o[k], p = path ? path + '.' + k : k;
      if (v && typeof v === 'object') walk(v, p, depth + 1);
      else if (/(next|cursor|continu|after|scroll|marker|page_?token|pagetoken)/i.test(k) && !/(has_?next|is_?last|next_?page_?(yn|flag))/i.test(k)) out.push('json:' + p);
    });
  };
  walk(obj, '', 0);
  return out;
}
function orderText(o){
  if (!o || !o.order) return '알아보지 못함(날짜·번호 필드 없음) — "신규만 수집"도 끝까지 봅니다. 최신 메일부터면 "최신 메일부터"로 정하세요';
  const by = o.field + (o.by === 'date' ? ' 날짜' : ' 번호') + ' 기준';
  return {newest: '최신 메일부터', oldest: '오래된 메일부터 — "신규만 수집"도 끝까지 봅니다',
    mixed: '순서가 섞여 있음 — "신규만 수집"도 끝까지 봅니다'}[o.order] + ' (' + by + ')';
}
function setSplit(n){
  const mode = h('select', {onchange: e => { n.mode = e.target.value; dirty(); refreshCard(n.id); renderSet(); }},
    h('option', {value: 'json', text: 'JSON 배열 항목별'}), h('option', {value: 'regex', text: '정규식 일치 항목별'}));
  mode.value = n.mode || 'json';
  const say = h('input', {placeholder: '예: 메일 키는 mailKey / 12345 같은 번호 / id 말고 mailSN', style: 'flex:1'});
  const sayGo = async () => {
    const src = n.source || nearestReq(n.id);
    if (!src){ fmsg('앞에 요청 노드가 없습니다.', 'err'); return; }
    if (!F.samples[src] || F.samples[src].kind !== 'resp') await runTest(src);
    let r;
    try { r = await post('/api/flow/say', {flow: F.flow, node: src, text: say.value}); }
    catch (e){ fmsg(e.message, 'err'); return; }
    const ch = r.choice;
    let field;
    if (ch.type === 'json'){ n.mode = 'json'; n.path = ch.items || ''; field = ch.id; }
    else { n.mode = 'regex'; n.pattern = ch.id; n.name_field = n.name_field || 'value'; field = n.name_field; }
    dirty(); refreshCard(n.id); renderSet();
    fillDedupeKey(n.id, field);
    fmsg('필드 이름으로 찾은 키: "' + r.word + '" → ' + r.how + (ch.type === 'json' ? ' · 배열 ' + (ch.items || '(맨 바깥)') + ', 키 필드 ' + ch.id
      : ' · 정규식 ' + ch.id) + '. "이 노드까지 테스트"로 확인하세요.', 'ok');
  };
  say.addEventListener('keydown', e => { if (e.key === 'Enter') sayGo(); });
  const parts = [row('대상 응답', sourceSelect(n, '가장 가까운 이전 요청')), row('분할 방식', mode)];
  if ((n.mode || 'json') === 'json'){
    parts.push(row('배열 경로', bindInput(n, 'path', {placeholder: '비우면 맨 바깥이 배열', style: 'flex:1;font-family:Consolas,monospace'})),
      h('div', {class: 'small muted', text: '왼쪽 입력의 "구조"에서 "항목마다"나 배열 안의 값을 누르면 경로가 들어갑니다. 항목의 값은 다음 노드에서 {{' + n.id + ':필드}}로 씁니다.'}));
  } else {
    parts.push(row('정규식', bindInput(n, 'pattern', {placeholder: 'mailSN=(\\d+)', style: 'flex:1;font-family:Consolas,monospace'})),
      row('필드 이름', bindInput(n, 'name_field', {placeholder: 'value', style: 'width:140px'}),
        h('span', {class: 'small muted', text: '캡처 그룹 이름 → {{' + n.id + ':' + (n.name_field || 'value') + '}}'})),
      h('label', {class: 'chk'}, h('input', {type: 'checkbox', checked: n.unescape !== false, onchange: e => { n.unescape = e.target.checked; dirty(); }}), ' HTML 엔티티(&amp; 등) 해제'),
      h('div', {class: 'small muted', text: '왼쪽 입력의 "원문"에서 값 하나를 마우스로 선택한 뒤 위의 "선택한 텍스트 사용"을 누르면, 같은 형태의 값을 모두 추출하는 정규식을 만들어 줍니다. (?P<이름>…)으로 여러 값을 추출해도 됩니다.'}));
  }
  parts.push(h('div', {class: 'lbl', text: '필드 이름으로 찾기'}), h('div', {class: 'row'}, say, h('button', {text: '찾기', onclick: sayGo})),
    h('div', {class: 'small muted', text: '문장을 알아듣는 것은 아니고, 적은 글에서 응답에 실제로 있는 필드 이름이나 값을 찾아 맞춥니다.'}));
  // 전체 개수: 목록 응답의 totalCount 같은 값. 끝까지 본 실행에서 목록에서 본 수와 견준다
  const src = n.source || nearestReq(n.id), rs = src ? F.samples[src] : null, sm = F.samples[n.id];
  const cands = ((rs && rs.totals) || []).filter(t => '{{' + src + ':json:' + t.path + '}}' !== n.total);
  parts.push(h('div', {class: 'lbl', text: '전체 개수 (선택, 다 받았는지 확인용)'}),
    row('전체 개수', bindInput(n, 'total', {class: 'armable', placeholder: '{{' + (src || 'n1') + ':json:totalCount}}', style: 'flex:1;font-family:Consolas,monospace'})),
    cands.length ? h('div', {class: 'row small'}, '후보: ', cands.map(t => h('button', {class: 'cand', text: t.path + ' = ' + t.value.toLocaleString() + (t.strong ? '' : ' ?'),
      title: t.strong ? '이름이 전체 개수처럼 생겼습니다' : '이름만으로는 전체 개수인지 확실하지 않습니다. 웹메일 화면의 메일 수와 같은지 보고 고르세요',
      onclick: () => { n.total = '{{' + src + ':json:' + t.path + '}}'; dirty(); renderSet(); }}))) : null,
    h('div', {class: 'small muted', text: '목록 응답에 그 편지함의 전체 메일 수가 있으면 골라 두세요(칸을 누르고 왼쪽에서 값을 눌러도 됩니다). '
      + '전체 확인 후 수집·대조가 끝나면 편지함마다 목록에서 본 수와 견줘, 덜 봤으면 "확인 필요"로 알려 줍니다. 페이지를 멈추는 데는 쓰지 않습니다.'}),
    sm && sm.total !== undefined && sm.total !== '' ? h('div', {class: 'small okc', text: '테스트: 전체 개수 ' + Number(sm.total).toLocaleString()}) : null,
    sm && sm.order ? h('div', {class: 'small muted', text: '목록 순서: ' + orderText(sm.order)}) : null);
  return h('div', null, parts);
}
function keySuggestions(id){
  const out = [], sp = ancestors(id).find(a => (fnode(a) || {}).type === 'split');
  if (!sp) return out;
  const spn = fnode(sp), sm = F.samples[sp], src = spn.source || nearestReq(sp);
  let keys = (spn.mode || 'json') === 'json' ? arrayKeys(src, spn.path) : [spn.name_field || 'value'];
  keys.forEach(k => out.push({expr: '{{' + sp + ':' + k + '}}', text: k + ' (추천)', why: '항목마다 다르고 비지 않은 값'}));
  ((sm && sm.fields) || []).filter(f => f !== '_index' && keys.indexOf(f) < 0).slice(0, 40)
    .forEach(f => out.push({expr: '{{' + sp + ':' + f + '}}', text: f, why: ''}));
  const req = src ? fnode(src) : null;
  if (req && keys.length) Object.keys(req.slots || {}).forEach(c => {
    if ((req.slots[c] || {}).src === 'list')
      out.push({expr: '{{' + src + ':slot:' + c + '}}/{{' + sp + ':' + keys[0] + '}}', text: '편지함 값/' + keys[0],
        why: src + ' 요청의 "값마다 반복" 파라미터 값을 앞에 붙입니다(편지함마다 번호가 따로 매겨질 때)'});
  });
  return out;
}
/* 중복 제거의 키 만들기: 이전 노드가 넘겨 준 값을 골라 붙이고, 테스트로 받아 둔 항목으로 키를 미리 만들어 본다 */
function keyParts(key){
  const s = String(key || ''), out = [];
  let k = 0;
  refSpans(s).forEach(r => { if (r[0] > k) out.push(s.slice(k, r[0])); out.push(s.slice(r[0], r[1])); k = r[1]; });
  if (k < s.length) out.push(s.slice(k));
  return out;
}
function isRefPart(p){ const r = refSpans(p); return r.length === 1 && r[0][0] === 0 && r[0][1] === String(p).length; }
function nearestSplit(id){ return ancestors(id).find(a => (fnode(a) || {}).type === 'split') || null; }
function keyChoices(id){
  // 고를 수 있는 값: 앞쪽 항목 추출의 항목 필드(예시 값, 항목마다 다른지), 목록을 받은 요청의 "값마다 반복" 파라미터(편지함 등)
  const out = [], seen = {};
  const add = c => { if (!seen[c.expr]){ seen[c.expr] = 1; out.push(c); } };
  ancestors(id).forEach(a => {
    const an = fnode(a) || {};
    if (an.type === 'split'){
      const sm = F.samples[a], rows = sm && sm.kind === 'items' ? (sm.rows || []) : [];
      const src = an.source || nearestReq(a);
      const rec = (an.mode || 'json') === 'json' ? arrayKeys(src, an.path) : [an.name_field || 'value'];
      const fields = ((sm && sm.fields) || []).filter(f => f !== '_index');
      rec.forEach(k => { if (fields.indexOf(k) < 0) fields.push(k); });
      fields.slice(0, 60).forEach(f => {
        const vals = rows.map(r => r[f] == null || typeof r[f] === 'object' ? '' : String(r[f]));
        const filled = vals.filter(v => v !== ''), uniq = new Set(filled).size;
        add({expr: '{{' + a + ':' + f + '}}', node: a, kind: 'field', name: f, ex: filled[0] || '', rows: rows.length,
          unique: rows.length > 1 && filled.length === rows.length && uniq === rows.length,
          dupe: uniq < filled.length, empty: filled.length < rows.length, rec: rec.indexOf(f) >= 0});
      });
    } else if (an.type === 'request'){
      const sm = F.samples[a] || {};
      Object.keys(an.slots || {}).forEach(c => {
        if ((an.slots[c] || {}).src !== 'list') return;
        add({expr: '{{' + a + ':slot:' + c + '}}', node: a, kind: 'slot', name: c.split('|')[1] || c, ex: (sm.used || {})[c] || ''});
      });
    }
  });
  return out;
}
function choiceText(c){
  // 고른 칸이 좁아도 이름이 먼저 보이게: 이름 — 예시 · 항목마다 다른지 (어느 노드 값인지는 묶음 제목에)
  if (c.kind === 'slot') return c.name + ' 값' + (c.ex ? ' — 예: ' + cut(c.ex, 18) : '');
  return c.name + (c.ex ? ' — 예: ' + cut(c.ex, 18) : '')
    + (c.unique ? ' · 항목마다 다름' : c.dupe ? ' · 겹치는 값 있음' : c.empty ? ' · 빈 값 있음' : '');
}
function choiceOpts(ch){
  const groups = [], at = {};
  ch.forEach(c => {
    const k = c.node + '|' + c.kind;
    if (!(k in at)){ at[k] = groups.length; groups.push([]); }
    groups[at[k]].push(c);
  });
  return groups.map(g => h('optgroup', {label: g[0].kind === 'slot' ? nlabel(g[0].node) + ' 요청 — 값마다 반복(편지함 등)으로 넣은 값'
    : nlabel(g[0].node) + ' — 항목마다 넘겨 준 값'}, g.map(c => h('option', {value: c.expr, text: choiceText(c)}))));
}
function keyHuman(key){
  // 카드에 보일 키: {{n2:mailKey}} → [mailKey], {{n1:slot:query|folder|0}} → [folder]
  return refReplace(key || '', (all, inner) => {
    const b = refBase(inner).trim(), m = b.match(/^n\d+\s*:\s*(?:(slot|label)\s*:\s*)?(.+)$/);
    if (!m || (!m[1] && /^(json|header|cookie|status|body|url|ctype)\b/.test(m[2])) || b.length < inner.trim().length) return all;
    return '[' + (m[1] ? (m[2].split('|')[1] || m[2]) + (m[1] === 'label' ? ' 이름' : '') : m[2]) + ']';
  });
}
function keyPreview(id, key){
  // 테스트로 받아 둔 항목(앞쪽 최대 50개)으로 키를 만들어 본다. 화면에서 다 풀지 못하는 값(필터 등)은 '…'로 두고 approx 표시
  const sp = nearestSplit(id), sm = sp ? F.samples[sp] : null;
  const rows = sm && sm.kind === 'items' ? (sm.rows || []) : [];
  if (!rows.length || !String(key || '').trim()) return null;
  let approx = false;
  const one = (inner, row) => {
    const base = refBase(inner), flts = inner.slice(base.length).split('|').map(x => x.trim()).filter(Boolean);
    const m = base.trim().match(/^(n\d+)\s*:\s*(.+)$/);
    let v = null;
    if (!m){
      if (base.trim() === 'flow') v = F.flow.name; else { approx = true; return '…'; }
    } else {
      const nid = m[1], rest = m[2].trim(), d = fnode(nid) || {}, s = F.samples[nid] || {};
      const mm = rest.match(/^(slot|label)\s*:\s*(.+)$/);
      if (nid === sp && !mm) v = row[rest] == null ? null : String(row[rest]);
      else if (d.type === 'split' && !mm){ const r0 = (s.rows || [])[0]; v = r0 && r0[rest] != null ? String(r0[rest]) : null; approx = true; }
      else if (d.type === 'request' && mm){
        const used = s.used || {}, labels = s.labels || {};
        v = mm[1] === 'label' && labels[mm[2]] != null ? String(labels[mm[2]]) : used[mm[2]] != null ? String(used[mm[2]]) : null;
        if (v == null){ approx = true; return '…'; }
      } else { approx = true; return '…'; }
    }
    if (v == null) return null;
    flts.forEach(f => { if (f === 'trim') v = v.trim(); else if (f === 'lower') v = v.toLowerCase(); else if (f === 'upper') v = v.toUpperCase(); else approx = true; });
    return v;
  };
  const out = rows.map((row, i) => {
    let miss = false;
    const k = refReplace(key, (all, inner) => { const v = one(inner, row); if (v == null){ miss = true; return ''; } return v; });
    return {i: row._index != null ? row._index : i, key: k, miss: miss, empty: !miss && k === ''};
  });
  const cnt = {};
  out.forEach(r => { if (!r.miss && !r.empty) cnt[r.key] = (cnt[r.key] || 0) + 1; });
  out.forEach(r => { r.dup = !r.miss && !r.empty && cnt[r.key] > 1; });
  return {rows: out, n: rows.length, total: sm.out || rows.length, distinct: Object.keys(cnt).length,
    dup: out.filter(r => r.dup).length, bad: out.filter(r => r.miss || r.empty).length, approx: approx, sp: sp};
}
function setDedupe(n){
  const ch = keyChoices(n.id), parts = keyParts(n.key), pv = keyPreview(n.id, n.key);
  const sp = nearestSplit(n.id), key = (n.key || '').trim();
  const setKey = k => { n.key = k; dirty(); refreshCard(n.id); renderSet(); };
  const opts = () => choiceOpts(ch);
  const removeAt = i => {
    // 값을 빼면 그 앞(맨 앞이면 뒤)의 구분 기호도 함께 뺀다
    const ps = parts.slice(), sep = x => x != null && !isRefPart(x) && /^[\s\/\-_:.,#@]*$/.test(x);
    let a = i, b = i;
    if (sep(ps[i - 1])) a = i - 1; else if (sep(ps[i + 1])) b = i + 1;
    ps.splice(a, b - a + 1);
    setKey(ps.join(''));
  };
  const chips = parts.map((p, i) => {
    if (!isRefPart(p)){
      const inp = h('input', {class: 'kblit', title: '그대로 붙는 글자(구분 기호). 고칠 수 있습니다.'});
      inp.value = p; inp.size = Math.max(1, p.length);
      inp.addEventListener('change', () => { const ps = parts.slice(); ps[i] = inp.value; setKey(ps.join('')); });
      return inp;
    }
    const known = ch.some(c => c.expr === p);
    const sel = h('select', {title: p, onchange: e => { const ps = parts.slice(); ps[i] = e.target.value; setKey(ps.join('')); }},
      known ? null : h('option', {value: p, text: '직접 적은 값 ' + p}), opts());
    sel.value = p;
    return h('span', {class: 'kbpart'}, sel, h('button', {class: 'kbx', text: '×', title: '이 값 빼기', onclick: () => removeAt(i)}));
  });
  const add = ch.length ? h('select', {class: 'kbadd', title: '이전 노드가 넘겨 준 값을 골라 키 뒤에 붙입니다(사이에 / 를 넣음)',
    onchange: e => { const v = e.target.value; if (v) setKey(key ? n.key + '/' + v : v); }},
    h('option', {value: '', text: parts.length ? '+ 값 더 붙이기…' : '+ 값 고르기…'}), opts()) : null;
  // 추천: 항목마다 다르고 비지 않은 값 하나, 편지함을 도는 요청이면 '편지함 값/그 값'
  const own = ch.filter(c => c.kind === 'field' && c.node === sp);
  const best = own.find(c => c.rec && c.unique) || own.find(c => c.unique && /(id|key|uid|seq|no|num)$/i.test(c.name))
    || own.find(c => c.rec) || own.find(c => c.unique);
  const recs = [];
  if (best){
    recs.push({expr: best.expr, text: best.name, why: '테스트한 ' + best.rows + '개 항목에서 모두 다르고 비지 않은 값'});
    ch.filter(c => c.kind === 'slot').forEach(l => recs.push({expr: l.expr + '/' + best.expr, text: l.name + ' 값/' + best.name,
      why: l.node + ' 요청이 ' + l.name + ' 값마다(편지함마다) 목록을 받습니다. 편지함마다 번호가 따로 매겨지는 웹메일이면 이것을 고르세요'}));
  }
  let prev;
  if (!pv){
    prev = h('div', {class: 'small muted'}, key ? '이전 노드를 테스트하면 항목마다 만들어질 키를 여기서 미리 봅니다. ' : '이전 노드를 테스트하면 고를 값과 예시가 나옵니다. ',
      h('button', {text: '이전 노드까지 테스트', title: '이 노드 직전까지 테스트합니다', onclick: () => runTest(parentOf(n.id))}));
  } else {
    const show = pv.rows.slice(0, 5);
    if (!show.some(r => r.dup || r.miss || r.empty))
      pv.rows.filter(r => r.dup || r.miss || r.empty).slice(0, 3).forEach(r => show.push(r));
    const lists = ch.filter(c => c.kind === 'slot'), hasList = lists.some(l => key.indexOf(l.expr) >= 0);
    const notes = [];
    if (pv.bad) notes.push(h('div', {class: 'bad', text: '⚠ ' + pv.bad + '개 항목은 키를 만들 값이 없습니다 — 그 항목은 오류로 건너뜁니다. 모든 항목에 있는 값을 고르세요.'}));
    if (pv.dup) notes.push(h('div', {class: 'bad', text: '⚠ 키가 겹치는 항목 ' + pv.dup + '개 — 서로 다른 메일이라도 키가 같으면 한 번만 받습니다. 항목마다 다른 값을 고르거나 값을 더 붙이세요.'}));
    if (!pv.bad && !pv.dup) notes.push(h('div', {class: 'okc', text: '✓ 테스트한 ' + pv.n + '개에서 키가 모두 다릅니다.'}));
    if (pv.approx) notes.push(h('div', {class: 'small muted', text: '필터 등 일부 값은 이 화면에서 풀지 못해 "…"로 보였습니다. 정확한 키는 테스트한 뒤 오른쪽 대조표에서 확인하세요.'}));
    if (lists.length && !hasList) notes.push(h('div', {class: 'small muted', text: lists.map(l => l.name).join(', ')
      + ' 값마다 목록을 받습니다. 편지함마다 번호가 따로 매겨지는 웹메일이면 "' + lists[0].name + ' 값/…" 추천을 고르세요(테스트는 첫 편지함만 봅니다).'}));
    prev = h('div', null,
      h('div', {class: 'small muted', text: '미리 보기 — 테스트한 ' + pv.n + '개 기준' + (pv.total > pv.n ? '(전체 ' + pv.total + '개 중 앞부분)' : '')}),
      h('table', {class: 'kv kbprev'}, show.map(r => h('tr', null, h('td', {text: '#' + r.i}),
        h('td', {class: r.dup || r.miss || r.empty ? 'bad' : '', text: r.miss ? '(값 없음 — 오류로 건너뜀)' : r.empty ? '(빈 키)' : r.key + (r.dup ? '  ← 겹침' : '')})))),
      notes);
  }
  const txt = bindInput(n, 'key', {class: 'armable', placeholder: '{{n2:mailKey}}', style: 'flex:1;font-family:Consolas,monospace'});
  txt.addEventListener('change', () => { ED.kbAdv = true; renderSet(); });
  const adv = h('details', {class: 'kbadv'}, h('summary', {class: 'small muted', text: '직접 입력' + (key ? ' — ' + key : '')}),
    row('키', txt),
    h('div', {class: 'small muted', text: '{{노드:필드}}가 이전 노드의 값입니다. |trim, |lower 같은 필터도 붙일 수 있습니다. 칸을 누른 채 왼쪽 표의 셀을 눌러도 됩니다.'}));
  adv.open = !!ED.kbAdv;
  adv.addEventListener('toggle', () => { ED.kbAdv = adv.open; });
  return h('div', null,
    h('div', {class: 'small muted', text: '같은 메일인지 가릴 값(키)을 이전 노드가 넘겨 준 값에서 고르세요. 보관함에 이 키로 수집 이력이 있으면 다시 받지 않습니다. 메일 번호처럼 항목마다 다른 값이어야 합니다.'}),
    recs.length ? h('div', null, h('span', {class: 'small muted', text: '추천' + (best && best.rows ? '(테스트한 ' + best.rows + '개 기준) ' : ' ')}), recs.map(r => h('button', {class: 'cand' + (key === r.expr ? ' on' : ''), text: r.text,
      title: r.why + ' — ' + r.expr, onclick: () => setKey(r.expr)}))) : null,
    h('div', {class: 'lbl', text: '키'}),
    h('div', {class: 'kb'}, chips.length ? chips : h('span', {class: 'small muted', text: ch.length ? '아직 고른 값이 없습니다 →' : '고를 값이 없습니다. 앞에 항목 추출 노드를 잇고 테스트하세요.'}), add),
    prev, adv);
}
function setSave(n){
  const as = h('select', {onchange: e => { n.as = e.target.value; dirty(); refreshCard(n.id); }},
    [['auto', '자동 — 메일 원문이면 eml, 아니면 파일'], ['eml', '메일 원문(eml)만 — 아니면 실패로'], ['file', '응답 원본을 파일로']].map(x => h('option', {value: x[0], text: x[1]})));
  as.value = n.as || 'auto';
  const fsug = [{expr: '{{flow}}', text: '프로젝트 이름'}];
  ancestors(n.id).forEach(a => {
    const r = fnode(a);
    if (r && r.type === 'request') Object.keys(r.slots || {}).forEach(c => {
      if ((r.slots[c] || {}).src === 'list') fsug.push({expr: '{{' + a + ':label:' + c + '}}', text: a + '의 "값마다 반복" 이름'});
    });
  });
  const folder = bindInput(n, 'folder', {class: 'armable', placeholder: '{{flow}}', style: 'flex:1'});
  const sm = F.samples[n.id];
  return h('div', null,
    row('대상 응답', sourceSelect(n, '가장 가까운 이전 요청')), row('저장 형식', as),
    row('eml 위치(JSON 경로)', bindInput(n, 'inner', {placeholder: '비우면 알아서 찾음 (예: data.content)', style: 'flex:1;font-family:Consolas,monospace'})),
    h('div', {class: 'small muted', text: '메일 원문을 JSON에 담아 주는 웹메일({"data":{"content":"base64…"}})이면 그 안에서 꺼내 eml로 저장합니다(글자 그대로든 base64든). '
      + '저장 형식이 "응답 원본을 파일로"면 꺼내지 않습니다.'}),
    sm && sm.inner && !n.inner ? h('div', {class: 'small okc'}, '테스트에서 찾은 곳: ' + sm.inner + ' ',
      h('button', {text: '이 경로로 정해 두기', onclick: () => { n.inner = sm.inner; dirty(); refreshCard(n.id); renderSet(); }})) : null,
    row('편지함', folder),
    h('div', null, fsug.map(s => h('button', {class: 'cand' + ((n.folder || '{{flow}}') === s.expr ? ' on' : ''), text: s.text, title: s.expr,
      onclick: () => { n.folder = s.expr; dirty(); refreshCard(n.id); renderSet(); }}))),
    h('div', {class: 'small muted', text: '검색 화면의 "편지함"으로 보입니다. {{flow}}는 프로젝트 이름, {{n1:label:파라미터}}는 "값마다 반복"에 적은 이름입니다.'}),
    h('div', {class: 'lbl', text: '파일로도 받기 — 비우면 보관함에만 저장합니다'}),
    row('내보낼 폴더', bindInput(n, 'out_dir', {class: 'armable', placeholder: '예: D:/메일받기/{{date}}', style: 'flex:1;font-family:Consolas,monospace'})),
    row('파일 이름', bindInput(n, 'out_name', {class: 'armable', placeholder: '비우면 서버가 준 이름, 없으면 키 (예: {{n2:subject}})', style: 'flex:1'})),
    h('div', {class: 'small muted', text: '응답 원본을 이 폴더에 파일로 씁니다. 확장자가 없으면 형식에 맞춰 붙이고, 같은 이름의 다른 파일이 있으면 "이름 (2)"로 씁니다. '
      + '폴더가 없으면 만듭니다. 상대 경로는 보관함 데이터 폴더 아래입니다. 테스트에서는 쓰지 않고 출력에 경로만 보여 줍니다. '
      + '경로에 {{…}}를 쓸 때는 구분자를 / 로 쓰세요(\\ 바로 뒤의 {{는 글자로 봅니다).'}),
    h('div', {class: 'lbl', text: '색인에 쓸 값 — 비우면 메일은 헤더에서, 파일은 앞 항목의 값에서 짐작합니다'}),
    row('제목', bindInput(n, 'subject', {class: 'armable', placeholder: '예: {{n2:title}}', style: 'flex:1'})),
    row('보낸사람', bindInput(n, 'from', {class: 'armable', placeholder: '예: {{n2:author}}', style: 'flex:1'})),
    row('날짜', bindInput(n, 'date', {class: 'armable', placeholder: '예: {{n2:date}}', style: 'flex:1'})));
}

function setIf(n){
  const op = h('select', {onchange: e => { n.op = e.target.value; dirty(); refreshCard(n.id); renderSet(); }},
    IF_OPS.map(x => h('option', {value: x[0], text: x[1]})));
  op.value = n.op || 'eq';
  const noRight = n.op === 'empty' || n.op === 'not_empty';
  return h('div', null,
    row('검사할 값', bindInput(n, 'left', {class: 'armable', placeholder: '예: {{n2:hasAttach}}', style: 'flex:1'})),
    row('조건', op),
    noRight ? null : row('비교 값', bindInput(n, 'right', {class: 'armable', placeholder: n.op === 'regex' ? '예: ^RE:' : '예: true', style: 'flex:1'})),
    h('div', {class: 'small muted', text: '조건이 맞으면 위쪽 "참" 출력으로, 안 맞으면 아래쪽 "거짓" 출력으로 항목을 보냅니다. '
      + '값 칸을 누른 뒤 왼쪽 입력에서 값을 누르면 {{…}}가 들어갑니다. 비교 값에도 {{…}}를 쓸 수 있습니다. 숫자 비교는 쉼표를 빼고 셉니다.'}),
    h('div', {class: 'row'}, ['true', 'false'].map(p => h('button', {text: '+ ' + PORTS[p] + ' 출력에 노드 추가', onclick: () => {
      const id = n.id;
      closeEditor();
      const a = fnode(id);
      if (a) nodeMenu(id, p, {x: a.x + NW + 46, y: a.y + pinY(p) - 18});
    }}))));
}

/* 테스트 */
function httpRetryBtn(nid, upto){     // TLS 실패: 그 요청 노드의 기본 URL을 http로 바꿔 다시 테스트(사용자가 눌러야 바꿈)
  const n = nid ? fnode(nid) : null;
  if (!n || n.type !== 'request' || /^http:/i.test(n.base || '')) return null;
  const host = (n.base || '').replace(/^https?:\/\//i, '') || ((n.raw || '').match(/^host:\s*(\S+)/im) || [])[1];
  if (!host) return null;
  return h('button', {text: n.id + ' 기본 URL을 http://' + host + ' 로 바꿔 다시 테스트', onclick: async () => {
    histPush(); n.base = 'http://' + host; dirty(); refreshCard(n.id);
    if (ED.id === n.id && ED.baseEl) ED.baseEl.value = n.base;
    await doRead(n, false); runTest(upto);
  }});
}
/* 행 골라 테스트: 항목 추출(sid)의 index번째 행 값으로 지금 열린 노드까지 테스트 */
function testRow(sid, index){
  if (!ED.id) return;
  const n = (F.samples[sid] || {}).out || 0;
  if (index < 0 || (n && index >= n)){ fmsg(index < 0 ? '첫 행입니다.' : '마지막 행입니다(항목 ' + n + '개).', 'warn'); return; }
  return runTest(ED.id, (index + 1) + '번째 행 — ', {node: sid, index: index});
}
function splitAbove(id){ return ancestors(id).find(a => (fnode(a) || {}).type === 'split') || null; }
function rowNav(sid){     // ◀ 이전 행 · n / N · 다음 행 ▶
  const sm = F.samples[sid];
  if (!sm || sm.kind !== 'items' || !ED.id || ancestors(ED.id).indexOf(sid) < 0) return null;
  const i = sm.picked || 0, n = sm.out || (sm.rows || []).length;
  return h('div', {class: 'rownav'},
    h('button', {text: '◀ 이전 행', disabled: i <= 0, onclick: () => testRow(sid, i - 1)}),
    h('span', {class: 'small', text: sid + ' ' + (i + 1) + ' / ' + n + '행'}),
    h('button', {class: 'pri', text: '다음 행 ▶', disabled: i >= n - 1, title: '다음 행 값을 넣어 ' + ED.id + '까지 다시 테스트합니다(앞의 목록 요청도 다시 보냅니다)',
      onclick: () => testRow(sid, i + 1)}));
}
async function runTest(upto, head, pick){
  if (!F.flow) return;
  if (ED.id && ED.rawDirty && !ED.autoTesting) await doRead(fnode(ED.id), true);
  if (refBlock(upto ? [upto].concat(ancestors(upto)) : null)) return;
  fmsg((head || '') + '테스트 중…', '');
  let r;
  try { r = await post('/api/flow/test', {flow: F.flow, upto: upto || null, pick: pick || null}); }
  catch (e){ fmsg(e.message, 'err'); return; }
  Object.assign(F.samples, r.samples);
  const s = r.stats, warns = r.warnings || [];
  if (r.error){
    fmsg(r.error, 'err', /세션|로그인/.test(r.error) ? h('button', {text: '세션 탭 열기', onclick: () => { closeEditor(); showTab('flow'); showBottom('sess'); }})
      : /TLS 연결에 실패/.test(r.error) ? httpRetryBtn((String(r.error).match(/\[(n\d+)/) || [])[1], upto) : null);
  } else {
    fmsg((head || '') + '테스트 완료 — 요청 ' + s.requests + '회 · 항목 ' + s.items + ' · 신규 ' + s.new + ' · 수집됨 ' + s.known
      + (s.failed ? ' · 실패 ' + s.failed + '(노드의 빨간 글씨)' : '') + '.'
      + (Object.values(r.samples || {}).some(x => x.preview) ? ' 신규가 없어 수집된 첫 항목으로 다음 노드를 미리 봤습니다.' : '')
      + (warns.length ? '\n\n⚠ 확인 필요:\n· ' + warns.join('\n· ') : ''), warns.length || s.failed ? 'warn' : 'ok',
      httpRetryBtn(Object.keys(r.samples || {}).find(k => /TLS 연결에 실패/.test((r.samples[k] || {}).error || '')), upto));
  }
  drawCanvas();
  if (ED.id){
    renderIn(); renderOut();
    const pr = $('fedin').querySelector('tr.picked');
    if (pr) pr.scrollIntoView({block: 'nearest'});
    const t = (fnode(ED.id) || {}).type;
    if (t === 'split' || t === 'dedupe') renderSet(); else if (t === 'request') renderPaging();
  }
}

/* ---------- 시작 ---------- */
(async function init(){
  let s = null;
  try { s = await refreshState(); } catch (e){}
  await loadFlows();
  if (s && !s.stats.mails) showTab('flow');
  doSearch(false);
  pollOnce();
  setInterval(() => { if (!pollTimer) pollOnce(); }, 5000);
  setInterval(() => { refreshState().catch(() => {}); }, 15000);
})();
</script>
</body>
</html>
'''


# ---------------------------------------------------------------- 연습용 가짜 웹메일
#
# 실제 웹메일에 손대기 전에 "캡처 → 분석 → 수집 → 검색" 흐름을 연습하고,
# 이 PC의 파이썬에서 프로그램이 제대로 도는지 확인하는 데 쓴다.
# 두 가지 모양을 흉내 낸다.
#   json : POST /api/mail/list (JSON)        + GET /api/mail/download?folder=&mailId=
#   html : GET  /mail/list.do?mbox=&page=    + GET /mail/downloadEml.do?mbox=&uid=

_DEMO_PEOPLE = [('김민수', 'minsu.kim'), ('이서연', 'seoyeon.lee'), ('박지훈', 'jihoon.park'),
                ('최유진', 'yujin.choi'), ('정하늘', 'haneul.jung'), ('보안관제팀', 'soc'),
                ('인사팀', 'hr'), ('John Carter', 'john.carter')]
_DEMO_TOPICS = [
    ('주간 보안 동향 보고', '이번 주 탐지 현황과 조치 결과를 공유드립니다. 악성 메일 차단 건수는 지난주보다 줄었습니다.',
     '주간보고_%d주차.hwp'),
    ('방화벽 정책 변경 요청', '신규 서비스 오픈에 따라 방화벽 정책 변경을 요청드립니다. 출발지와 목적지는 첨부 파일을 참고해 주세요.',
     '방화벽정책_변경요청서.xlsx'),
    ('회의록 공유', '오늘 진행한 정례 회의의 회의록을 공유합니다. 결정 사항과 담당자를 확인해 주세요.', None),
    ('출장 정산 안내', '출장 정산 서류는 이번 달 말일까지 제출해 주시기 바랍니다.', '출장정산서.pdf'),
    ('서버 정기 점검 일정', '다음 주 토요일 새벽에 서버 정기 점검이 있습니다. 점검 중에는 서비스가 잠시 중단됩니다.', None),
    ('보안 교육 신청 안내', '하반기 정보보호 교육 신청을 받습니다. 신청서는 인사팀으로 보내 주세요.', '교육신청서.docx'),
    ('VPN 계정 신청', '재택 근무를 위한 VPN 계정 신청 절차를 안내드립니다.', None),
    ('월간 예산 집행 현황', '이번 달 예산 집행 현황을 정리했습니다. 초과 집행 항목은 사유서를 제출해 주세요.', '예산집행현황.xlsx'),
    ('Firewall log review', 'Please review the attached firewall log summary before the weekly meeting.',
     'firewall-summary.csv'),
]
_DEMO_PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==')
_DEMO_ME = ('홍길동', 'gildong.hong@corp.example')


def _demo_mail(i, when, sent=False):
    """여러 가지 인코딩·구조가 섞인 견본 메일 한 통을 만든다. (바이트, 요약 dict)"""
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText
    from email.mime.application import MIMEApplication
    from email.mime.image import MIMEImage
    from email.header import Header
    name, local = _DEMO_PEOPLE[i % len(_DEMO_PEOPLE)]
    topic, text, att = _DEMO_TOPICS[i % len(_DEMO_TOPICS)]
    subject = '[%s] %s (%d차)' % ('공유' if i % 3 else '요청', topic, i + 1)
    body = '%s\n\n문서 번호: SEC-%04d\n담당: %s\n감사합니다.\n' % (text, 2000 + i, name)
    other = (name, local + '@corp.example')
    frm, to = (_DEMO_ME, other) if sent else (other, _DEMO_ME)
    style = i % 4
    cs = 'euc-kr' if style == 0 else 'utf-8'
    html_body = ('<html><body><p>%s</p><table border="1"><tr><td>문서 번호</td><td>SEC-%04d</td></tr>'
                 '<tr><td>담당</td><td>%s</td></tr></table><p>감사합니다.</p></body></html>' % (text, 2000 + i, name))
    if style == 0:
        core = MIMEText(body, 'plain', 'euc-kr')
    elif style == 1:
        core = MIMEMultipart('alternative')
        core.attach(MIMEText('HTML 메일입니다.', 'plain', 'utf-8'))
        core.attach(MIMEText(html_body, 'html', 'utf-8'))
    elif style == 2:
        if i % 8 == 2:
            core = MIMEMultipart('related')
            core.attach(MIMEText(html_body.replace('</body>', '<img src="cid:logo%d@demo"></body>' % i), 'html', 'utf-8'))
            img = MIMEImage(_DEMO_PNG, 'png')
            img.add_header('Content-ID', '<logo%d@demo>' % i)
            img.add_header('Content-Disposition', 'inline', filename='logo.png')
            core.attach(img)
        else:
            core = MIMEText(html_body, 'html', 'utf-8')
    else:
        core = MIMEText(body, 'plain', 'utf-8')
    att_name = None
    if att and i % 2 == 0:
        att_name = att % (i + 1) if '%d' in att else att
        msg = MIMEMultipart('mixed')
        msg.attach(core)
        part = MIMEApplication(('견본 첨부 %d' % i).encode('utf-8') * 20)
        if i % 4 == 0:
            part.add_header('Content-Disposition', 'attachment', filename=('utf-8', '', att_name))
        else:
            part['Content-Disposition'] = 'attachment; filename="%s"' % Header(att_name, 'utf-8').encode()
        msg.attach(part)
    else:
        msg = core
    raw8 = (i % 11 == 5)        # 인코딩 표시 없이 날것의 한글이 든 옛날식 제목
    msg['Subject'] = 'RAW8BITSUBJECT' if raw8 else Header(subject, cs).encode()
    msg['From'] = email.utils.formataddr(frm, cs)
    msg['To'] = email.utils.formataddr(to, cs)
    if i % 5 == 0:
        cc = _DEMO_PEOPLE[(i + 3) % len(_DEMO_PEOPLE)]
        msg['Cc'] = email.utils.formataddr((cc[0], cc[1] + '@corp.example'), cs)
    msg['Date'] = email.utils.format_datetime(when)
    msg['Message-ID'] = '<demo-%s-%d@corp.example>' % ('s' if sent else 'i', i)
    raw = msg.as_bytes()
    if raw8:
        raw = raw.replace(b'RAW8BITSUBJECT', subject.encode('cp949'))
    return raw, {'subject': subject, 'from_name': frm[0], 'from_addr': frm[1],
                 'date': when.strftime('%Y-%m-%d %H:%M'), 'size': len(raw), 'attach': bool(att_name)}


class DemoMailbox(object):

    def __init__(self, inbox=47, sent=9):
        self.lock = threading.Lock()
        self.sid = ''
        self.csrf = ''
        self.new_session()
        self.serial = 0
        self.folders = {'INBOX': [], 'Sent': []}
        kst = datetime.timezone(datetime.timedelta(hours=9))
        self.clock = datetime.datetime(2026, 11, 2, 9, 0, tzinfo=kst)
        self.uid = {'INBOX': 30000, 'Sent': 1200}
        for _ in range(inbox):
            self._add('INBOX')
        for _ in range(sent):
            self._add('Sent')

    def new_session(self):
        self.sid = 'D' + hashlib.sha1(os.urandom(16)).hexdigest()[:26]
        self.csrf = hashlib.sha1(os.urandom(16)).hexdigest()[:32]

    def _add(self, folder):
        self.clock += datetime.timedelta(hours=7, minutes=13)
        self.uid[folder] += 1
        raw, meta = _demo_mail(self.serial, self.clock, sent=(folder == 'Sent'))
        self.serial += 1
        meta['uid'] = self.uid[folder]
        meta['raw'] = raw
        self.folders[folder].insert(0, meta)        # 새 메일이 맨 위

    def add_new(self, n=3):
        with self.lock:
            for _ in range(n):
                self._add('INBOX')

    def page(self, folder, page, size):
        with self.lock:
            rows = list(self.folders.get(folder) or [])
        start = max(0, (page - 1) * size)
        return rows[start:start + size], len(rows)

    def find(self, folder, uid):
        with self.lock:
            for m in self.folders.get(folder) or []:
                if str(m['uid']) == str(uid):
                    return m
        return None

    def total(self):
        with self.lock:
            return sum(len(v) for v in self.folders.values())


class DemoHandler(http.server.BaseHTTPRequestHandler):
    box = None

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype='text/html; charset=utf-8', extra=None):
        if isinstance(body, str):
            body = body.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _authed(self):
        return cookies_of(list(self.headers.items())).get('DEMOSID') == self.box.sid

    def _to_login(self):
        self._send(302, '', extra={'Location': '/login.do'})

    def _eml(self, m, ctype):
        fn = safe_name(m['subject'], 60) + '.eml'
        self._send(200, m['raw'], ctype, {'Content-Disposition': content_disposition(fn)})

    def do_GET(self):
        box = self.box
        u = urllib.parse.urlsplit(self.path)
        q = dict((k, v[0]) for k, v in urllib.parse.parse_qs(u.query).items())
        if u.path == '/':
            return self._send(200, (
                '<html><head><meta charset="utf-8"><title>연습용 웹메일</title><script src="/static/app.js"></script></head><body>'
                '<h2>연습용 가짜 웹메일</h2><p>메일 %d통이 들어 있습니다.</p>'
                '<p>지금 유효한 세션(이 줄들을 "세션 붙여넣기"에 넣으면 됩니다):</p>'
                '<pre>Cookie: DEMOSID=%s\nX-CSRF-TOKEN: %s</pre>'
                '<ul><li><a href="/demo/login">브라우저로 로그인해서 목록 보기(html 모양)</a></li>'
                '<li><a href="/demo/add?n=3">새 메일 3통 도착시키기</a></li>'
                '<li><a href="/demo/expire">세션 끊기(로그아웃 흉내)</a></li></ul>'
                '<p>연습용 SSO 에이전트(웹소켓): <code>ws://%s/sso/agent</code> — 연결하면 인사 메시지가 오고, '
                '<code>{"cmd":"getCookie"}</code>를 보내면 지금 유효한 쿠키(<code>data.cookie</code>)와 CSRF 토큰(<code>data.csrf</code>)을 알려 줍니다.</p>'
                '<p>메일 원문을 JSON(base64)으로 주는 다운로드: <code>GET /api/mail/downloadJson?folder=INBOX&amp;mailId=번호</code> '
                '→ <code>{"code":0,"data":{"fileName":…,"content":"base64"}}</code></p></body></html>'
                % (box.total(), box.sid, box.csrf, html.escape(self.headers.get('Host') or '127.0.0.1'))))
        if u.path == '/static/app.js':
            return self._send(200, 'function readMail(mbox, uid){ location.href = "/mail/downloadEml.do?mbox=" + mbox + "&uid=" + uid; }',
                              'application/javascript')
        if u.path == '/login.do':
            return self._send(200, '<html><head><meta charset="utf-8"><title>로그인</title></head><body>'
                                   '<form method="post" action="/login.do" id="loginForm">아이디 <input name="userId"> '
                                   '비밀번호 <input type="password" name="userPw"><button>로그인</button></form></body></html>')
        if u.path == '/demo/login':
            return self._send(302, '', extra={'Set-Cookie': 'DEMOSID=%s; Path=/' % box.sid,
                                              'Location': '/mail/list.do?mbox=INBOX&page=1'})
        if u.path == '/demo/add':
            n = int(q.get('n') or 3)
            box.add_new(n)
            return self._send(200, '새 메일 %d통이 도착했습니다. <a href="/">돌아가기</a>' % n)
        if u.path == '/demo/expire':
            box.new_session()
            return self._send(200, '세션을 끊었습니다. 이전 쿠키는 이제 통하지 않습니다. <a href="/">돌아가기</a>')
        if u.path == '/sso/agent' and 'websocket' in (self.headers.get('Upgrade') or '').lower():
            return self._sso_agent()
        if u.path in ('/mail/list.do', '/mail/downloadEml.do', '/api/mail/download', '/api/mail/downloadJson') and not self._authed():
            return self._to_login()
        if u.path == '/mail/list.do':
            mbox = q.get('mbox') or 'INBOX'
            page = int(q.get('page') or 1)
            rows, total = box.page(mbox, page, 15)
            trs = []
            for k, m in enumerate(rows):
                trs.append(
                    '<tr class="%s">\n  <td><input type="checkbox" name="chk" value="%d"></td>\n'
                    '  <td class="from">%s</td>\n  <td class="subj"><a href="javascript:readMail(\'%s\',\'%d\')">%s</a>%s</td>\n'
                    '  <td class="date">%s</td>\n  <td class="size">%d</td>\n</tr>'
                    % ('unread' if k % 3 == 0 else 'read', m['uid'], html.escape(m['from_name']), mbox, m['uid'],
                       html.escape(m['subject']), ' <img src="/static/clip.png" alt="첨부">' if m['attach'] else '',
                       m['date'], m['size']))
            pages = (total + 14) // 15
            nav = ' '.join('<a href="/mail/list.do?mbox=%s&page=%d">%d</a>' % (mbox, p, p) for p in range(1, pages + 1))
            return self._send(200, (
                '<html><head><meta charset="utf-8"><title>%s</title><script src="/static/app.js"></script></head><body>\n'
                '<div class="folders"><a href="/mail/list.do?mbox=INBOX&page=1">받은편지함</a> '
                '<a href="/mail/list.do?mbox=Sent&page=1">보낸편지함</a></div>\n'
                '<form name="listForm"><input type="hidden" name="mbox" value="%s"><input type="hidden" name="page" value="%d">\n'
                '<table class="maillist">\n<tr><th></th><th>보낸사람</th><th>제목</th><th>날짜</th><th>크기</th></tr>\n%s\n</table></form>\n'
                '<div class="paging">전체 %d통 · %s</div></body></html>'
                % (mbox, mbox, page, '\n'.join(trs), total, nav)))
        if u.path == '/mail/downloadEml.do':
            m = box.find(q.get('mbox') or '', q.get('uid') or '')
            if not m:
                return self._send(404, '<html><body>메일이 없습니다.</body></html>')
            return self._eml(m, 'application/octet-stream')
        if u.path == '/api/mail/download':
            m = box.find(q.get('folder') or '', q.get('mailId') or '')
            if not m:
                return self._send(404, json.dumps({'code': 404, 'message': 'not found'}), 'application/json')
            return self._eml(m, 'message/rfc822')
        if u.path == '/api/mail/downloadJson':
            m = box.find(q.get('folder') or '', q.get('mailId') or '')
            if not m:
                return self._send(404, json.dumps({'code': 404, 'message': 'not found'}), 'application/json')
            return self._send(200, json.dumps({'code': 0, 'data': {
                'fileName': safe_name(m['subject'], 60) + '.eml', 'size': len(m['raw']),
                'content': base64.b64encode(m['raw']).decode('ascii')}}, ensure_ascii=False), 'application/json; charset=utf-8')
        self._send(404, 'not found', 'text/plain')

    def _sso_agent(self):
        """연습용 SSO 에이전트: 웹소켓으로 {"cmd":"getCookie"}를 받으면 지금 유효한 세션 쿠키를 알려 준다."""
        key = self.headers.get('Sec-WebSocket-Key') or ''
        acc = base64.b64encode(hashlib.sha1((key + WS_GUID).encode('ascii')).digest()).decode('ascii')
        self.send_response(101, 'Switching Protocols')
        self.send_header('Upgrade', 'websocket')
        self.send_header('Connection', 'Upgrade')
        self.send_header('Sec-WebSocket-Accept', acc)
        self.end_headers()
        self.wfile.flush()
        self.close_connection = True

        def send(obj):
            data = json.dumps(obj, ensure_ascii=False).encode('utf-8')
            n = len(data)
            head = bytes(bytearray([0x81, n])) if n < 126 else bytes(bytearray([0x81, 126])) + struct.pack('!H', n)
            self.wfile.write(head + data)
            self.wfile.flush()
        try:
            self.connection.settimeout(30)
            send({'type': 'hello', 'agent': 'demo-sso', 'version': '1.0'})
            while True:
                h2 = bytearray(self.rfile.read(2))
                if len(h2) < 2:
                    return
                op, n = h2[0] & 0x0f, h2[1] & 0x7f
                if n == 126:
                    n = struct.unpack('!H', self.rfile.read(2))[0]
                elif n == 127:
                    n = struct.unpack('!Q', self.rfile.read(8))[0]
                mask = bytearray(self.rfile.read(4)) if h2[1] & 0x80 else bytearray(4)
                data = bytes(bytearray(c ^ mask[i % 4] for i, c in enumerate(bytearray(self.rfile.read(n)))))
                if op == 8:
                    self.wfile.write(b'\x88\x00')
                    return
                if op != 1:
                    continue
                try:
                    req = json.loads(data.decode('utf-8'))
                except ValueError:
                    req = {}
                if isinstance(req, dict) and req.get('cmd') == 'getCookie':
                    send({'type': 'result', 'result': 'ok',
                          'data': {'cookie': 'DEMOSID=%s; lang=ko' % self.box.sid, 'csrf': self.box.csrf, 'user': 'demo'}})
                else:
                    send({'type': 'error', 'message': 'unknown cmd'})
        except (OSError, socket.timeout, ValueError):
            return

    def do_POST(self):
        box = self.box
        u = urllib.parse.urlsplit(self.path)
        n = int(self.headers.get('Content-Length') or 0)
        raw = self.rfile.read(n) if n else b''
        if u.path == '/api/mail/list':
            if not self._authed():
                return self._to_login()
            if self.headers.get('X-CSRF-TOKEN') != box.csrf:
                return self._send(403, json.dumps({'code': 403, 'message': 'bad csrf token'}), 'application/json')
            try:
                b = json.loads(raw.decode('utf-8'))
            except Exception:
                b = {}
            folder = b.get('folder') or 'INBOX'
            page = int(b.get('page') or 1)
            size = int(b.get('size') or 20)
            rows, total = box.page(folder, page, size)
            data = {'code': 0, 'message': 'OK', 'data': {
                'folder': folder, 'page': page, 'pageSize': size, 'total': total,
                'list': [{'mailId': m['uid'], 'folderName': folder, 'subject': m['subject'],
                          'fromName': m['from_name'], 'fromAddr': m['from_addr'], 'recvDate': m['date'],
                          'size': m['size'], 'hasAttach': m['attach'], 'read': k % 3 != 0}
                         for k, m in enumerate(rows)]}}
            return self._send(200, json.dumps(data, ensure_ascii=False), 'application/json; charset=utf-8')
        if u.path == '/login.do':
            return self._send(200, '<html><body>연습용이라 로그인 폼은 동작하지 않습니다. <a href="/demo/login">여기</a>를 누르세요.</body></html>')
        self._send(404, 'not found', 'text/plain')


def start_demo_server(port=0, box=None):
    box = box or DemoMailbox()
    handler = type('BoundDemo', (DemoHandler,), {'box': box})
    httpd = http.server.ThreadingHTTPServer(('127.0.0.1', port), handler)
    httpd.daemon_threads = True
    t = threading.Thread(target=httpd.serve_forever, name='ev-demo')
    t.daemon = True
    t.start()
    return httpd, box


def _raw_exchange(port, raw_req):
    s = socket.create_connection(('127.0.0.1', port), timeout=15)
    try:
        s.sendall(raw_req)
        chunks = []
        while True:
            b = s.recv(65536)
            if not b:
                break
            chunks.append(b)
    finally:
        s.close()
    return b''.join(chunks)


class Recorder(object):
    """브라우저+Burp 흉내: 요청을 보내고 주고받은 원문을 모아 Burp 'Save items' 꼴의 XML로 내놓는다."""

    def __init__(self, port, cookie):
        self.port = port
        self.cookie = cookie
        self.pairs = []

    def go(self, method, path, extra=None, body=b''):
        lines = ['%s %s HTTP/1.1' % (method, path), 'Host: 127.0.0.1:%d' % self.port,
                 'User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36',
                 'Accept: */*', 'Accept-Language: ko-KR,ko;q=0.9',
                 'Referer: http://127.0.0.1:%d/' % self.port,
                 'Cookie: %s' % self.cookie, 'Connection: close']
        lines += extra or []
        if body:
            lines.append('Content-Length: %d' % len(body))
        raw_req = ('\r\n'.join(lines) + '\r\n\r\n').encode('utf-8') + body
        raw_res = _raw_exchange(self.port, raw_req)
        self.pairs.append((method, path, raw_req, raw_res))
        return parse_raw_response(raw_res)

    def xml(self):
        b64 = lambda b: base64.b64encode(b).decode('ascii')
        stamp = time.strftime('%a %b %d %H:%M:%S KST %Y')
        out = ['<?xml version="1.0"?>', '<!DOCTYPE items [', '<!ELEMENT items (item*)>',
               '<!ATTLIST items burpVersion CDATA "">', '<!ATTLIST items exportTime CDATA "">',
               '<!ELEMENT item (time, url, host, port, protocol, method, path, extension, request, status, '
               'responselength, mimetype, response, comment)>',
               '<!ELEMENT time (#PCDATA)>', '<!ELEMENT url (#PCDATA)>', '<!ELEMENT host (#PCDATA)>',
               '<!ATTLIST host ip CDATA "">', '<!ELEMENT port (#PCDATA)>', '<!ELEMENT protocol (#PCDATA)>',
               '<!ELEMENT method (#PCDATA)>', '<!ELEMENT path (#PCDATA)>', '<!ELEMENT extension (#PCDATA)>',
               '<!ELEMENT request (#PCDATA)>', '<!ATTLIST request base64 (true|false) "false">',
               '<!ELEMENT status (#PCDATA)>', '<!ELEMENT responselength (#PCDATA)>', '<!ELEMENT mimetype (#PCDATA)>',
               '<!ELEMENT response (#PCDATA)>', '<!ATTLIST response base64 (true|false) "false">',
               '<!ELEMENT comment (#PCDATA)>', ']>',
               '<items burpVersion="2024.5.5" exportTime="%s">' % stamp]
        for method, path, raw_req, raw_res in self.pairs:
            st, _h, _b = parse_raw_response(raw_res)
            out += ['  <item>', '    <time>%s</time>' % stamp,
                    '    <url><![CDATA[http://127.0.0.1:%d%s]]></url>' % (self.port, path),
                    '    <host ip="127.0.0.1">127.0.0.1</host>', '    <port>%d</port>' % self.port,
                    '    <protocol>http</protocol>', '    <method><![CDATA[%s]]></method>' % method,
                    '    <path><![CDATA[%s]]></path>' % path, '    <extension>null</extension>',
                    '    <request base64="true"><![CDATA[%s]]></request>' % b64(raw_req),
                    '    <status>%d</status>' % st, '    <responselength>%d</responselength>' % len(raw_res),
                    '    <mimetype></mimetype>',
                    '    <response base64="true"><![CDATA[%s]]></response>' % b64(raw_res),
                    '    <comment></comment>', '  </item>']
        out.append('</items>')
        return '\n'.join(out).encode('utf-8')


def demo_capture(port, box, style='json'):
    """가짜 웹메일을 브라우저처럼 돌아다니며 Burp의 'Save items'와 같은 꼴의 XML을 만든다."""
    rec = Recorder(port, 'DEMOSID=%s; lang=ko' % box.sid)
    go = rec.go
    go('GET', '/')
    go('GET', '/static/app.js')
    if style == 'json':
        hdr = ['Content-Type: application/json', 'X-Requested-With: XMLHttpRequest', 'X-CSRF-TOKEN: %s' % box.csrf]

        def lst(folder, page):
            b = json.dumps(OrderedDict([('folder', folder), ('page', page), ('size', 20), ('sort', 'date')])).encode('utf-8')
            _st, _h, body = go('POST', '/api/mail/list', hdr, b)
            return [m['mailId'] for m in json.loads(body.decode('utf-8'))['data']['list']]

        p1 = lst('INBOX', 1)
        go('GET', '/api/mail/download?folder=INBOX&mailId=%d' % p1[1])
        go('GET', '/api/mail/download?folder=INBOX&mailId=%d' % p1[4])
        p2 = lst('INBOX', 2)
        go('GET', '/api/mail/download?folder=INBOX&mailId=%d' % p2[0])
        lst('Sent', 1)
    else:
        def lst(mbox, page):
            _st, _h, body = go('GET', '/mail/list.do?mbox=%s&page=%d' % (mbox, page))
            return re.findall(r'name="chk" value="(\d+)"', body.decode('utf-8'))

        p1 = lst('INBOX', 1)
        go('GET', '/mail/downloadEml.do?mbox=INBOX&uid=%s' % p1[1])
        go('GET', '/mail/downloadEml.do?mbox=INBOX&uid=%s' % p1[4])
        p2 = lst('INBOX', 2)
        go('GET', '/mail/downloadEml.do?mbox=INBOX&uid=%s' % p2[0])
        lst('Sent', 1)

    return rec.xml()


def _selftest_session(app, box, check):
    """세션을 저장해 두었다가 프로그램을 다시 켠 것처럼 불러와 그대로 쓸 수 있는지."""
    app.save_session()
    with open(app.session_path, 'rb') as f:
        raw = f.read()
    if os.name == 'nt':
        check('세션 저장: 파일에 쿠키 값이 그대로 보이지 않음(암호화)',
              app.session_encrypted and box.sid.encode('ascii') not in raw and box.csrf.encode('ascii') not in raw)
    else:
        check('세션 저장: 파일로 저장됨(윈도우가 아니라 암호화 없이)', box.sid.encode('ascii') in raw)
    app2 = App(app.data_dir)                # 프로그램을 다시 켠 것과 같다
    try:
        same = app2.session.cookies.get('DEMOSID') == box.sid and app2.session_summary()['saved']
        box.add_new(1)
        app2.job.run_sync(None, 'quick')
        check('세션 저장: 다시 켜도 붙여 넣지 않고 받기', same and app2.job.stats['new'] == 1,
              '새로 %d통' % app2.job.stats['new'])
    except EVError as e:
        check('세션 저장: 다시 켜도 붙여 넣지 않고 받기', False, e)
    finally:
        app2.store.close()
    with open(app.session_path, 'wb') as f:      # 다른 PC·다른 계정에서 가져온 파일인 셈
        f.write(SESSION_FILE_MAGIC + b'dpapi\n' + b'\x00' * 64)
    app3 = App(app.data_dir)
    try:
        check('세션 저장: 못 푸는 파일은 까닭을 알리고 세션 없음으로', not app3.session.is_set() and bool(app3.session_note),
              app3.session_note[:40])
    finally:
        app3.store.close()
    app.forget_session()
    check('세션 저장: 지우면 파일도 없어짐', not os.path.exists(app.session_path))


def _selftest_ui(app, check):
    """화면 서버를 잠깐 띄워, 브라우저처럼 연결 하나를 계속 쓰면서 요청을 이어 보내 본다."""
    import http.client
    handler = type('BoundHandler', (Handler,), {'app': app, 'port': 0})
    httpd = _Server(('127.0.0.1', 0), handler)
    handler.port = port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, name='ev-selftest-ui').start()
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=10)

    def call(method, path, body=None, headers=None):
        hs = {'Host': '127.0.0.1:%d' % port}
        hs.update(headers or {})
        conn.request(method, path, body=body, headers=hs)
        r = conn.getresponse()
        return r.status, r.read()

    try:
        st, body = call('GET', '/')
        check('화면 서버: 첫 화면', st == 200 and APP_NAME.encode('utf-8') in body, 'HTTP %d' % st)
        # 본문을 읽지 않는 처리기 뒤에도 같은 연결의 다음 요청이 멀쩡해야 한다
        seq = []
        for path in ('/api/errors/retry', '/api/job/reindex'):
            seq.append(call('POST', path, b'{}', {'X-EV': '1', 'Content-Type': 'application/json'})[0])
            seq.append(call('GET', '/api/job?since=0')[0])
        check('화면 서버: 요청을 이어 보내도 섞이지 않음', seq == [200, 200, 200, 200], seq)
        st1 = call('POST', '/api/job/stop', b'{}', {'Content-Type': 'application/json'})[0]    # 표식 헤더 없음
        st2 = call('GET', '/api/state')[0]
        check('화면 서버: 다른 사이트가 보낸 꼴의 요청은 거절', st1 == 403 and st2 == 200, [st1, st2])
        jh = {'X-EV': '1', 'Content-Type': 'application/json'}
        st, body = call('POST', '/api/session', json.dumps({'text': 'Cookie: SELFTEST=abcdef123456', 'remember': True}), jh)
        on = st == 200 and json.loads(body.decode('utf-8')).get('saved') and os.path.isfile(app.session_path)
        st, body = call('POST', '/api/session', json.dumps({'text': '', 'remember': False}), jh)
        off = st == 200 and json.loads(body.decode('utf-8')).get('set') and not os.path.exists(app.session_path)
        call('POST', '/api/session', json.dumps({'text': '', 'remember': True}), jh)
        st, body = call('POST', '/api/session/clear', b'{}', jh)
        gone = st == 200 and not json.loads(body.decode('utf-8')).get('set') and not os.path.exists(app.session_path)
        check('화면 서버: 세션 저장 켜기·끄기·지우기', on and off and gone, [bool(on), bool(off), bool(gone)])
        st3 = call('GET', '/api/state', headers={'Host': 'evil.example:%d' % port})[0]
        check('화면 서버: 다른 이름으로 들어온 요청은 거절', st3 == 403, st3)
        for _ in range(50):
            if not app.job.running():
                break
            time.sleep(0.1)
    except Exception as e:
        check('화면 서버', False, e)
    finally:
        conn.close()
        httpd.shutdown()
        httpd.server_close()


def run_selftest(keep=False):
    """가짜 웹메일로 분석→수집→검색을 끝까지 돌려 본다. 모두 통과하면 True."""
    import tempfile
    tmp = tempfile.mkdtemp(prefix='emlvault_selftest_')
    results = []

    def check(name, cond, detail=''):
        results.append(bool(cond))
        print('[%s] %s%s' % ('통과' if cond else '실패', name, (' — ' + str(detail)) if detail != '' else ''))

    print('%s %s 자가 시험 (파이썬 %s, SQLite %s)' % (APP_NAME, VERSION, sys.version.split()[0], sqlite3.sqlite_version))
    httpd = None
    apps = []
    try:
        for style in ('json', 'html'):
            print('--- %s 모양 웹메일' % style)
            if httpd is not None:
                httpd.shutdown()
                httpd.server_close()
            httpd, box = start_demo_server(0)
            port = httpd.server_address[1]
            app = App(os.path.join(tmp, style))
            apps.append(app)
            app.load_capture_bytes(demo_capture(port, box, style), style)
            try:
                res = app.analyze()
            except EVError as e:
                check('자동 분석', False, e)
                continue
            if not res['complete']:
                check('자동 분석', False, ' / '.join(st.get('text', '') for st in res['stages'].values() if not st.get('ok')))
                continue
            p = res['profile']
            p['http']['delay'] = 0
            p['http']['retries'] = 0
            app.save_profile_text(json.dumps(p, ensure_ascii=False))
            check('자동 분석', True, '목록 #%d, 다운로드 %s' % (res['list_idx'], res['download_idx']))
            pv = ((p['list'].get('paging') or {}).get('vars') or {}).get('page') or {}
            check('페이지 넘김 찾기', pv.get('start') == 1 and pv.get('step') == 1, pv)
            check('편지함 구분 찾기', [f['value'] for f in p['folders']] == ['INBOX', 'Sent'], [f['value'] for f in p['folders']])
            app.job.run_sync(None, 'full')
            st = app.store.stats()
            check('전체 받기', st['mails'] == box.total() and app.job.stats['failed'] == 0,
                  '%d/%d통, 실패 %d' % (st['mails'], box.total(), app.job.stats['failed']))
            app.job.run_sync(None, 'quick')
            check('다시 돌리면 새로 받는 것 없음', app.job.stats['new'] == 0, '새로 %d통' % app.job.stats['new'])
            box.add_new(3)
            app.job.run_sync(None, 'quick')
            check('새 메일 3통만 받기', app.job.stats['new'] == 3, '새로 %d통' % app.job.stats['new'])
            s = app.store.search
            n_all = app.store.stats()['mails']
            check('검색: 한글 두 글자(방화)', s(q='방화')['total'] > 0, s(q='방화')['total'])
            check('검색: 조사 붙은 낱말(정책 → "정책 변경을")', s(body='정책')['total'] > 0)
            check('검색: 이어진 구("정책 변경")', 0 < s(q='"정책 변경"')['total'] <= s(q='정책')['total'])
            check('검색: 보낸사람 이름', s(frm='김민수')['total'] > 0, s(frm='김민수')['total'])
            check('검색: 보낸사람 주소', s(frm='minsu.kim@corp.example')['total'] > 0)
            check('검색: 받는사람', s(to='홍길동')['total'] > 0)
            check('검색: 첨부파일명(xlsx)', s(attach='xlsx')['total'] > 0, s(attach='xlsx')['total'])
            check('검색: 첨부파일명(한글)', s(attach='주간보고')['total'] > 0)
            check('검색: 문서 번호(SEC-2003)', s(q='SEC-2003')['total'] == 1, s(q='SEC-2003')['total'])
            check('검색: 영문 앞부분(fire)', s(q='fire')['total'] > 0)
            check('검색: 제외(-방화벽)', s(q='-방화벽')['total'] == n_all - s(q='방화벽')['total'])
            check('검색: 낱말 중간(wall, 느린 방식)', s(q='wall', exact=True)['total'] > 0)
            check('검색: 한 글자(차)', s(subject='차')['total'] > 0)
            check('검색: 날것 한글 제목 복원', s(subject='점검')['total'] > 0 or s(subject='신청')['total'] > 0)
            box.new_session()
            try:
                box.add_new(1)
                app.job.run_sync(None, 'quick')
                check('세션 끊김 알아채기', False, '끊긴 줄 모르고 지나감')
            except SessionExpired as e:
                check('세션 끊김 알아채기', True, str(e)[:60])
            except EVError as e:
                check('세션 끊김 알아채기', False, e)
            app.session.load_text('Cookie: DEMOSID=%s\nX-CSRF-TOKEN: %s' % (box.sid, box.csrf))
            app.job.run_sync(None, 'quick')
            check('세션 다시 넣고 이어 받기', app.job.stats['new'] == 1, '새로 %d통' % app.job.stats['new'])
            # 색인(mail.db)을 통째로 잃어도 eml 파일에서 되살아나는지
            n_before = app.store.stats()['mails']
            data_dir = app.store.dir
            app.store.close()
            for suffix in ('', '-wal', '-shm'):
                try:
                    os.remove(os.path.join(data_dir, 'mail.db' + suffix))
                except OSError:
                    pass
            app.store = Store(data_dir)
            app.store.reindex()
            n_files = sum(1 for _r, _d, fs in os.walk(app.store.eml_dir) for f in fs if f.endswith('.eml'))
            n_now = app.store.stats()['mails']
            check('색인을 잃어도 eml 파일에서 되살리기', n_now == n_before and n_files == n_before,
                  '%d통 → %d통, 파일 %d개' % (n_before, n_now, n_files))
            app.job.run_sync(None, 'full')
            fnames = sorted(f['name'] for f in app.store.stats()['folders'])
            check('되살린 뒤 다시 받아도 겹쳐 쌓이지 않음',
                  app.job.stats['new'] == 0 and app.store.stats()['mails'] == n_before and fnames == ['INBOX', 'Sent'],
                  '새로 %d통, 편지함 %s' % (app.job.stats['new'], ', '.join(fnames)))
            rep = structure_report(app.capture, app.analysis)
            check('구조 요약에 세션 값이 새지 않음', box.sid not in rep and 'corp.example' not in rep)
        if apps:
            _selftest_session(apps[-1], box, check)
            _selftest_ui(apps[-1], check)
        check('전문 검색(FTS5) 사용 가능', apps and apps[0].store.fts,
              '' if apps and apps[0].store.fts else '없어도 동작하지만 검색이 느립니다')
    finally:
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        for a in apps:
            a.store.close()
        if not keep:
            shutil.rmtree(tmp, ignore_errors=True)
        else:
            print('시험 자료를 남겨 두었습니다: %s' % tmp)
    ok = all(results) and bool(results)
    print('=== %s (%d개 중 %d개 통과)' % ('모두 통과' if ok else '실패한 항목이 있습니다', len(results), sum(results)))
    return ok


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
