"""Test helpers: a small HTTP client and multipart/file builders."""
import http.client
import json
import uuid

import checklist

# A complete, unflagged checklist for version 1: readings in range, nothing failed, no leaks.
GOOD_ANSWERS = {
    'voltage_l1': {'value': 120}, 'voltage_l2': {'value': 121}, 'frequency': {'value': 60},
    'run_hours': {'value': 412.5}, 'battery_voltage': {'value': 13.2},
    'oil_changed': {'value': 'yes'}, 'oil_filter_changed': {'value': 'yes'}, 'air_filter_changed': {'value': 'no'},
    'spark_plugs_changed': {'value': 'no'}, 'battery_terminals': {'value': 'pass'}, 'oil_leaks': {'value': 'no'},
    'coolant_leaks': {'na': True}, 'transfer_switch': {'value': 'pass'}, 'exercise_schedule': {'value': 'pass'},
    'enclosure_clear': {'value': 'pass'}, 'fault_codes': {'value': 'no'},
}
assert set(GOOD_ANSWERS) == {i['key'] for i in checklist.VERSION_1}


def answers(**overrides):
    """GOOD_ANSWERS with some items replaced, e.g. answers(oil_leaks={'value': 'yes'}); None drops one."""
    out = {k: dict(v) for k, v in GOOD_ANSWERS.items()}
    for key, value in overrides.items():
        if value is None:
            out.pop(key, None)
        else:
            out[key] = value
    return out


class Client:
    """Talks to the test server over real HTTP and keeps the session cookie."""

    def __init__(self, port):
        self.port = port
        self.cookie = None

    def request(self, method, path, body=None, headers=None, raw=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        headers = dict(headers or {})
        if self.cookie:
            headers['Cookie'] = self.cookie
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        if data is not None and 'Content-Type' not in headers:
            headers['Content-Type'] = 'application/json'
        conn.request(method, path, body=data, headers=headers)
        res = conn.getresponse()
        payload = res.read()
        conn.close()
        set_cookie = res.getheader('Set-Cookie')
        if set_cookie:
            self.cookie = set_cookie.split(';', 1)[0]
            if self.cookie.endswith('='):
                self.cookie = None
        return res, payload

    def json(self, method, path, body=None, **kw):
        res, payload = self.request(method, path, body, **kw)
        return res.status, (json.loads(payload) if payload else None)

    def login(self, username, password):
        status, body = self.json('POST', '/api/login', {'username': username, 'password': password})
        assert status == 200, body
        return body

    def upload(self, gen_id, filename, data, content_type='application/octet-stream'):
        body, ctype = multipart_body([('file', filename, content_type, data)])
        return self.json('POST', f'/api/generators/{gen_id}/attachments', raw=body, headers={'Content-Type': ctype})


def multipart_body(parts, boundary=None, preamble=b''):
    """parts: list of (field_name, filename_or_None, content_type_or_None, bytes)."""
    boundary = boundary or uuid.uuid4().hex
    out = [preamble]
    for name, filename, content_type, data in parts:
        disposition = f'form-data; name="{name}"' + (f'; filename="{filename}"' if filename is not None else '')
        head = f'--{boundary}\r\nContent-Disposition: {disposition}\r\n'
        if content_type:
            head += f'Content-Type: {content_type}\r\n'
        out.append(head.encode('utf-8') + b'\r\n' + data + b'\r\n')
    out.append(f'--{boundary}--\r\n'.encode())
    return b''.join(out), f'multipart/form-data; boundary={boundary}'


def image_bytes(fmt, size=(64, 48), color=(200, 30, 30), exif=None, **save):
    """A real, decodable image (the server re-encodes every photo, so fakes are refused).
    The top-left 16x16 corner is blue, to check orientation after processing."""
    import io
    import photos  # noqa: F401  (registers the HEIC opener)
    from PIL import Image
    img = Image.new('RGB', size, color)
    img.paste((0, 0, 255), (0, 0, 16, 16))
    out = io.BytesIO()
    if exif is not None:
        save['exif'] = exif.tobytes()
    img.save(out, fmt, **save)
    return out.getvalue()


PNG = image_bytes('PNG')
JPEG = image_bytes('JPEG')
GIF = image_bytes('GIF')
WEBP = image_bytes('WEBP')
HEIC = image_bytes('HEIF')
PDF = b'%PDF-1.4\n' + b'x' * 64 + b'\n%%EOF\n'
MP4 = b'\x00\x00\x00\x18ftypisom' + b'\x00' * 32
MOV = b'\x00\x00\x00\x14ftypqt  ' + b'\x00' * 32
WEBM = b'\x1a\x45\xdf\xa3' + b'\x00' * 32
