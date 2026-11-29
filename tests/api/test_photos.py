"""Visit photos (v0.11.0): a service record lists the photos that will follow it; the phone then sends each
one with its own id, so a retry never stores it twice. Every stored photo is cleaned on the server: no
EXIF/GPS, the right way up, HEIC turned into JPEG."""
import datetime
import hashlib
import io
import json
import os
import uuid

import pytest
from PIL import Image

import photos
import server
from tests import helpers
from tests.conftest import FROZEN_MAINE_DATE, FROZEN_UTC
from tests.helpers import answers, multipart_body


@pytest.fixture(autouse=True)
def _clock(frozen_clock):
    return frozen_clock


FLAGGED = answers(oil_leaks={'value': 'yes', 'note': 'drip under the block'})


def gps_exif(orientation=None):
    ex = Image.Exif()
    ex[0x010f], ex[0x0110] = 'Apple', 'iPhone 17 Pro'           # make, model
    ex[0x0132] = '2026:07:04 14:02:11'                          # date taken
    ex[0x8825] = {1: 'N', 2: (43.0, 29.0, 52.0), 3: 'W', 4: (70.0, 27.0, 1.0)}  # GPS
    if orientation:
        ex[0x0112] = orientation
    return ex


def log_visit(c, gen_id, photo_ids, ans=FLAGGED, item='oil_leaks', **extra):
    body = {'serviceDate': FROZEN_MAINE_DATE, 'nextServiceDate': '2027-07-01', 'checklistVersion': 1,
            'answers': ans, 'clientId': str(uuid.uuid4()),
            'photos': [{'clientId': p, 'checklistItem': item} for p in photo_ids], **extra}
    status, g = c.json('POST', f'/api/generators/{gen_id}/service-records', body)
    assert status == 200, g
    return g, g['serviceRecordId']


def send_photo(c, rec_id, client_id, data=None, filename='image.jpg', sha=True):
    data = helpers.JPEG if data is None else data
    body, ctype = multipart_body([('file', filename, 'image/jpeg', data)])
    headers = {'Content-Type': ctype}
    if sha:
        headers['X-Content-SHA256'] = hashlib.sha256(data).hexdigest() if sha is True else sha
    return c.json('POST', f'/api/service-records/{rec_id}/photos?clientId={client_id}', raw=body, headers=headers)


def record(g, rec_id):
    return next(h for h in g['history'] if h['id'] == rec_id)


def stored_files(uploads_dir):
    return sorted(n for n in os.listdir(uploads_dir) if not n.startswith('.'))


@pytest.fixture
def gen(make_generator):
    return make_generator()


# ---------------------------------------------------------------- the flow --

def test_record_then_photos_arrive_once_each(tech, gen, db, uploads_dir):
    ids = [str(uuid.uuid4()) for _ in range(4)]
    g, rec_id = log_visit(tech, gen['id'], ids)
    assert record(g, rec_id)['photos'] == {
        'expected': 4, 'arrived': 0, 'overdue': False,
        'missing': [{'clientId': i, 'checklistItem': 'oil_leaks'} for i in ids]}
    for n, pid in enumerate(ids, 1):
        status, out = send_photo(tech, rec_id, pid)
        assert status == 200 and out['replayed'] is False
        assert out['attachment']['serviceRecordId'] == rec_id and out['attachment']['checklistItem'] == 'oil_leaks'
        assert out['receivedSha256'] == hashlib.sha256(helpers.JPEG).hexdigest()
        assert record(out, rec_id)['photos']['arrived'] == n
    assert record(out, rec_id)['photos']['missing'] == []
    assert db.execute('SELECT COUNT(*) FROM generator_attachments WHERE service_record_id=?', (rec_id,)).fetchone()[0] == 4
    assert len(stored_files(uploads_dir)) == 4


def test_a_retried_photo_is_not_stored_twice(tech, gen, db, uploads_dir):
    """C3, server side: the answer to an upload was lost, so the phone sends the same photo again."""
    pid = str(uuid.uuid4())
    _, rec_id = log_visit(tech, gen['id'], [pid])
    first = send_photo(tech, rec_id, pid)[1]['attachment']
    status, again = send_photo(tech, rec_id, pid)
    assert status == 200 and again['replayed'] is True and again['attachment']['id'] == first['id']
    assert db.execute('SELECT COUNT(*) FROM generator_attachments').fetchone()[0] == 1
    assert len(stored_files(uploads_dir)) == 1


def test_a_replayed_record_keeps_its_photo_list(tech, gen):
    pid, client_id = str(uuid.uuid4()), str(uuid.uuid4())
    body = {'serviceDate': FROZEN_MAINE_DATE, 'checklistVersion': 1, 'answers': FLAGGED, 'clientId': client_id,
            'photos': [{'clientId': pid, 'checklistItem': 'oil_leaks'}]}
    path = f"/api/generators/{gen['id']}/service-records"
    first = tech.json('POST', path, body)[1]
    status, again = tech.json('POST', path, body)
    assert status == 200 and again['replayed'] and again['serviceRecordId'] == first['serviceRecordId']
    assert record(again, again['serviceRecordId'])['photos']['expected'] == 1


def test_photos_arrive_after_the_record_was_invoiced(tech, admin, gen):
    """Pending photos never block invoicing, and invoicing never refuses them."""
    pid = str(uuid.uuid4())
    _, rec_id = log_visit(tech, gen['id'], [pid])
    assert admin.json('POST', f'/api/service-records/{rec_id}/invoice', {'invoiced': True})[0] == 200
    status, out = send_photo(tech, rec_id, pid)
    assert status == 200 and record(out, rec_id)['invoiced'] and record(out, rec_id)['photos']['arrived'] == 1


# ------------------------------------------------------------- refusals --

def test_only_listed_photos_are_accepted(tech, gen, uploads_dir):
    _, rec_id = log_visit(tech, gen['id'], [str(uuid.uuid4())])
    status, body = send_photo(tech, rec_id, str(uuid.uuid4()))
    assert status == 400 and 'waiting for' in body['error']
    assert send_photo(tech, rec_id, 'not-a-uuid')[0] == 400
    assert send_photo(tech, rec_id, '')[0] == 400
    assert stored_files(uploads_dir) == []


def test_a_damaged_upload_is_refused_and_nothing_is_kept(tech, gen, uploads_dir):
    pid = str(uuid.uuid4())
    _, rec_id = log_visit(tech, gen['id'], [pid])
    status, body = send_photo(tech, rec_id, pid, sha='0' * 64)
    assert (status, body.get('code')) == (400, 'damaged')
    assert send_photo(tech, rec_id, pid, sha='xyz')[0] == 400
    assert os.listdir(uploads_dir) == []
    assert send_photo(tech, rec_id, pid)[0] == 200  # the retry goes through


def test_a_fake_or_non_photo_file_is_refused(tech, gen, uploads_dir):
    pid = str(uuid.uuid4())
    _, rec_id = log_visit(tech, gen['id'], [pid])
    status, body = send_photo(tech, rec_id, pid, data=b'\xff\xd8\xff\xe0' + b'\0' * 64)
    assert status == 400 and "couldn't be read" in body['error']
    status, body = send_photo(tech, rec_id, pid, data=helpers.PDF, filename='a.pdf')
    assert status == 400 and 'Only photos' in body['error']
    assert os.listdir(uploads_dir) == []


def test_photo_size_limit(tech, gen, monkeypatch):
    pid = str(uuid.uuid4())
    _, rec_id = log_visit(tech, gen['id'], [pid])
    monkeypatch.setattr(server, 'MAX_PHOTO_BYTES', 100)
    assert send_photo(tech, rec_id, pid)[0] == 413


def test_photos_for_a_deleted_record_are_404(tech, gen):
    pid = str(uuid.uuid4())
    _, rec_id = log_visit(tech, gen['id'], [pid])
    assert tech.json('DELETE', f'/api/service-records/{rec_id}')[0] == 200
    status, body = send_photo(tech, rec_id, pid)
    assert status == 404 and 'deleted' in body['error']


def test_only_the_tech_who_logged_it_or_an_admin_can_add_its_photos(tech, admin, make_user, client, gen):
    ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    _, rec_id = log_visit(tech, gen['id'], ids)
    make_user('other', 'technician')
    assert send_photo(client('other'), rec_id, ids[0])[0] == 403
    assert send_photo(admin, rec_id, ids[1])[0] == 200  # service.edit_any


def test_a_photo_id_used_by_another_record_is_refused(tech, gen):
    pid = str(uuid.uuid4())
    _, rec_a = log_visit(tech, gen['id'], [pid])
    _, rec_b = log_visit(tech, gen['id'], [pid])
    assert send_photo(tech, rec_a, pid)[0] == 200
    assert send_photo(tech, rec_b, pid)[0] == 409


@pytest.mark.parametrize('photos_field, message', [
    ('nope', 'must be a list'),
    ([{'clientId': 'x', 'checklistItem': 'oil_leaks'}], 'UUID'),
    ([{'clientId': 'AAA', 'checklistItem': 'nope'}], 'UUID'),
    ([{'checklistItem': 'oil_leaks'}], 'own id'),
    ([{'clientId': '6f1c6ad2-6a43-4c55-9e64-2f3f4a8f9b10', 'checklistItem': 'no_such_item'}], 'checklist'),
    ([{'clientId': '6f1c6ad2-6a43-4c55-9e64-2f3f4a8f9b10', 'checklistItem': 'oil_leaks'}] * 2, 'own id'),
])
def test_the_photo_list_is_validated(tech, gen, photos_field, message):
    body = {'serviceDate': FROZEN_MAINE_DATE, 'checklistVersion': 1, 'answers': FLAGGED, 'photos': photos_field}
    status, out = tech.json('POST', f"/api/generators/{gen['id']}/service-records", body)
    assert status == 400 and message in out['error'], out


def test_too_many_photos(tech, gen):
    many = [{'clientId': str(uuid.uuid4()), 'checklistItem': 'oil_leaks'} for _ in range(server.MAX_RECORD_PHOTOS + 1)]
    body = {'serviceDate': FROZEN_MAINE_DATE, 'checklistVersion': 1, 'answers': FLAGGED, 'photos': many}
    assert tech.json('POST', f"/api/generators/{gen['id']}/service-records", body)[0] == 400


# -------------------------------------------------- photos that never came --

def test_missing_photos_become_overdue_after_three_days(tech, gen, frozen_clock):
    pid = str(uuid.uuid4())
    _, rec_id = log_visit(tech, gen['id'], [pid])
    frozen_clock.frozen = FROZEN_UTC + datetime.timedelta(days=2, hours=23)
    assert record(tech.json('GET', f"/api/generators/{gen['id']}")[1], rec_id)['photos']['overdue'] is False
    frozen_clock.frozen = FROZEN_UTC + datetime.timedelta(days=3)
    assert record(tech.json('GET', f"/api/generators/{gen['id']}")[1], rec_id)['photos']['overdue'] is True
    send_photo(tech, rec_id, pid)
    assert record(tech.json('GET', f"/api/generators/{gen['id']}")[1], rec_id)['photos']['overdue'] is False


def test_admin_marks_photos_lost(tech, admin, gen, db):
    ids = [str(uuid.uuid4()) for _ in range(3)]
    _, rec_id = log_visit(tech, gen['id'], ids)
    send_photo(tech, rec_id, ids[0])
    path = f'/api/service-records/{rec_id}/photos/lost'
    assert tech.json('POST', path, {'clientIds': ids[1:]})[0] == 403  # service.follow_up: admins
    status, body = admin.json('POST', path, {'clientIds': [ids[0]]})   # it arrived: nothing to give up on
    assert status == 400
    status, g = admin.json('POST', path, {'clientIds': [ids[1]]})
    assert status == 200 and record(g, rec_id)['photos'] == {
        'expected': 2, 'arrived': 1, 'overdue': False, 'missing': [{'clientId': ids[2], 'checklistItem': 'oil_leaks'}]}
    status, g = admin.json('POST', path, {'clientIds': [ids[2]]})
    assert record(g, rec_id)['photos'] == {'expected': 1, 'arrived': 1, 'overdue': False, 'missing': []}
    audit = db.execute("SELECT username, detail FROM audit_log WHERE action='photos_lost' ORDER BY id").fetchall()
    assert [a['username'] for a in audit] == ['boss', 'boss']
    assert [p['clientId'] for p in json.loads(audit[0]['detail'])] == [ids[1]]
    # A lost photo that turns up after all is no longer expected, so it's refused rather than half-linked.
    assert send_photo(tech, rec_id, ids[1])[0] == 400


@pytest.mark.parametrize('body', [{}, {'clientIds': []}, {'clientIds': 'x'}, {'clientIds': ['nope']}])
def test_mark_lost_validates(tech, admin, gen, body):
    _, rec_id = log_visit(tech, gen['id'], [str(uuid.uuid4())])
    assert admin.json('POST', f'/api/service-records/{rec_id}/photos/lost', body)[0] == 400


# --------------------------------------------------------- photo cleaning --

def stored_image(uploads_dir, db, att_id):
    name = db.execute('SELECT stored_filename FROM generator_attachments WHERE id=?', (att_id,)).fetchone()[0]
    with open(os.path.join(uploads_dir, name), 'rb') as f:
        data = f.read()
    return data, Image.open(io.BytesIO(data))


def test_stored_photo_has_no_metadata_and_is_upright(tech, gen, db, uploads_dir):
    """C7: GPS, camera and time are gone; an EXIF 'rotate 90°' portrait shot is stored portrait."""
    raw = helpers.image_bytes('JPEG', size=(400, 300), exif=gps_exif(orientation=6), comment=b'secret')
    assert b'iPhone' in raw
    pid = str(uuid.uuid4())
    _, rec_id = log_visit(tech, gen['id'], [pid])
    att = send_photo(tech, rec_id, pid, data=raw)[1]['attachment']
    data, img = stored_image(uploads_dir, db, att['id'])
    assert (img.format, img.size, (att['width'], att['height'])) == ('JPEG', (300, 400), (300, 400))
    assert dict(img.getexif()) == {} and b'iPhone' not in data and b'secret' not in data and b'Exif' not in data
    r, g, b = img.getpixel((img.width - 4, 4))[:3]  # the blue corner was top-left; rotated 90° it's top-right
    assert b > 200 and r < 60
    assert att['sha256'] == hashlib.sha256(data).hexdigest() and att['filename'] == 'oil_leaks.jpg'


def test_generic_uploads_are_cleaned_too(tech, gen, db, uploads_dir):
    raw = helpers.image_bytes('JPEG', exif=gps_exif())
    att = tech.upload(gen['id'], 'IMG_0042.JPG', raw)[1]['attachments'][-1]
    data, img = stored_image(uploads_dir, db, att['id'])
    assert dict(img.getexif()) == {} and b'iPhone' not in data


def test_heic_arrives_as_a_viewable_jpeg(tech, gen, db, uploads_dir):
    """C5."""
    raw = helpers.image_bytes('HEIF', size=(320, 240), exif=gps_exif())
    pid = str(uuid.uuid4())
    _, rec_id = log_visit(tech, gen['id'], [pid])
    att = send_photo(tech, rec_id, pid, data=raw, filename='IMG_0001.HEIC')[1]['attachment']
    assert att['contentType'] == 'image/jpeg'
    data, img = stored_image(uploads_dir, db, att['id'])
    assert img.format == 'JPEG' and img.size == (320, 240) and dict(img.getexif()) == {}
    res, payload = tech.request('GET', att['url'])
    assert res.getheader('Content-Type') == 'image/jpeg' and payload == data


def test_big_photos_are_shrunk_to_the_size_limit(tech, gen, db, uploads_dir):
    raw = helpers.image_bytes('JPEG', size=(4032, 3024))
    att = tech.upload(gen['id'], 'big.jpg', raw)[1]['attachments'][-1]
    assert (att['width'], att['height']) == (2048, 1536)


def test_png_stays_png_without_its_text_chunks(tmp_path):
    from PIL import PngImagePlugin
    info = PngImagePlugin.PngInfo()
    info.add_text('Author', 'Jane Customer')
    src, out = tmp_path / 'a.png', tmp_path / 'b.png'
    Image.new('RGBA', (20, 10), (1, 2, 3, 128)).save(src, pnginfo=info)
    result = photos.process_image(str(src), '.png', str(out))
    assert result['content_type'] == 'image/png' and b'Jane' not in out.read_bytes()
    assert Image.open(out).mode == 'RGBA'


def test_animated_gif_keeps_its_frames(tmp_path):
    frames = [Image.new('RGB', (10, 10), (i * 80, 0, 0)) for i in range(3)]
    src, out = tmp_path / 'a.gif', tmp_path / 'b.gif'
    frames[0].save(src, save_all=True, append_images=frames[1:], comment=b'hello')
    photos.process_image(str(src), '.gif', str(out))
    assert Image.open(out).n_frames == 3 and b'hello' not in out.read_bytes()


def test_decompression_bombs_are_refused(tmp_path, monkeypatch):
    src, out = tmp_path / 'a.png', tmp_path / 'b.jpg'
    Image.new('L', (3000, 3000)).save(src)
    monkeypatch.setattr(photos, 'MAX_PIXELS', 1_000_000)
    monkeypatch.setattr(Image, 'MAX_IMAGE_PIXELS', 1_000_000)
    with pytest.raises(server.ApiError, match='too large'):
        photos.process_image(str(src), '.png', str(out))
    assert not out.exists()


def test_a_refused_big_photo_gets_an_answer_not_a_dropped_connection(tech, gen):
    """The phone must see the 400/404 (and stop), not a reset connection it would retry forever."""
    import time
    big = helpers.image_bytes('JPEG', size=(2000, 1500)) + os.urandom(900_000)
    _, rec_id = log_visit(tech, gen['id'], [str(uuid.uuid4())])
    start = time.monotonic()
    status, body = send_photo(tech, rec_id, str(uuid.uuid4()), data=big, sha=False)
    assert status == 400 and 'waiting for' in body['error'] and time.monotonic() - start < 5
    tech.json('DELETE', f'/api/service-records/{rec_id}')
    assert send_photo(tech, rec_id, str(uuid.uuid4()), data=big, sha=False)[0] == 404


def test_a_repeated_damaged_check_after_reading_does_not_hang(tech, gen):
    import time
    pid = str(uuid.uuid4())
    _, rec_id = log_visit(tech, gen['id'], [pid])
    start = time.monotonic()
    assert send_photo(tech, rec_id, pid, data=helpers.JPEG + os.urandom(500_000), sha='1' * 64)[0] == 400
    assert time.monotonic() - start < 5
