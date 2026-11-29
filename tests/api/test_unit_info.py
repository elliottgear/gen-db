"""Units on file with gaps (v0.12.0): blanks are NULL, each unit says what's missing, the tech fills gaps at a
visit (fields, photo slots, excuses, "no transfer switch", a pin), and the office sees what's left."""
import hashlib
import json
import re
import uuid

import pytest

import notifications
import server
import unit_info
from tests import helpers
from tests.conftest import FROZEN_MAINE_DATE
from tests.helpers import answers, multipart_body


@pytest.fixture(autouse=True)
def _clock(frozen_clock):
    return frozen_clock


ALL_FIELDS = {'model': 'Guardian 22kW', 'serial': 'SN-1', 'kw': 22, 'fuelType': 'natural_gas',
              'atsMake': 'Generac', 'atsModel': 'RXSW200A3', 'atsAmps': 200}
REQUIRED_SLOTS = ['gen_overview', 'gen_nameplate', 'ats_overview', 'ats_nameplate']


def new_unit(c, cust_id, **fields):
    status, g = c.json('POST', '/api/generators', {'customerId': cust_id, 'make': 'Generac', **fields})
    assert status == 200, g
    return g


def missing_items(g):
    return [(m['item'], m['state']) for m in g['missing']]


def visit(c, gen_id, unit=None, photos=(), **extra):
    body = {'serviceDate': FROZEN_MAINE_DATE, 'checklistVersion': 1, 'answers': answers(), 'clientId': str(uuid.uuid4()),
            'photos': list(photos), **extra}
    if unit is not None:
        body['unit'] = unit
    status, g = c.json('POST', f'/api/generators/{gen_id}/service-records', body)
    assert status == 200, g
    return g, g['serviceRecordId']


def send(c, rec_id, client_id, data=None):
    data = data or helpers.JPEG
    body, ctype = multipart_body([('file', 'image.jpg', 'image/jpeg', data)])
    return c.json('POST', f'/api/service-records/{rec_id}/photos?clientId={client_id}', raw=body,
                  headers={'Content-Type': ctype, 'X-Content-SHA256': hashlib.sha256(data).hexdigest()})


def fill_all_slots(c, gen_id):
    ids = {slot: str(uuid.uuid4()) for slot in REQUIRED_SLOTS}
    _, rec = visit(c, gen_id, photos=[{'clientId': i, 'slot': s} for s, i in ids.items()])
    for i in ids.values():
        assert send(c, rec, i)[0] == 200
    return rec


@pytest.fixture
def cust(make_customer):
    return make_customer()['id']


# ------------------------------------------------------------ A: data --

def test_a1_blanks_are_stored_as_null_and_listed(tech, cust, db):
    g = new_unit(tech, cust, model='  ', serial='', kw=None)
    row = db.execute('SELECT model, serial, kw, fuel_type, ats_make, install_date FROM generators WHERE id=?', (g['id'],)).fetchone()
    assert tuple(row) == (None, None, None, None, None, None)
    assert missing_items(g) == [('model', 'missing'), ('serial', 'missing'), ('kw', 'missing'), ('fuelType', 'missing'),
                                ('atsMake', 'missing'), ('atsModel', 'missing'), ('atsAmps', 'missing'),
                                ('gen_overview', 'missing'), ('gen_nameplate', 'missing'), ('ats_overview', 'missing'),
                                ('ats_nameplate', 'missing')]
    assert g['complete'] is False and (g['model'], g['serial']) == ('', '')


@pytest.mark.parametrize('field, value, message', [
    ('kw', 22.55, 'decimal'), ('kw', 0.5, 'between'), ('kw', '22', 'number'),
    ('atsAmps', 200.5, 'decimal'), ('atsAmps', 10, 'between'), ('fuelType', 'diesel', 'natural gas or LP'),
])
def test_unit_fields_are_validated(tech, cust, field, value, message):
    status, body = tech.json('POST', '/api/generators', {'customerId': cust, 'make': 'Generac', field: value})
    assert status == 400 and message in body['error']


def test_kw_takes_one_decimal(tech, cust):
    assert new_unit(tech, cust, kw=7.5)['kw'] == 7.5


def test_a2_blank_serials_coexist_and_the_database_refuses_a_duplicate(tech, cust, db):
    new_unit(tech, cust)
    new_unit(tech, cust)
    new_unit(tech, cust, serial='ABC-1')
    status, body = tech.json('POST', '/api/generators', {'customerId': cust, 'make': 'GENERAC', 'serial': 'abc-1'})
    assert status == 409
    with pytest.raises(server.sqlite3.IntegrityError):
        db.execute("INSERT INTO generators (customer_id, make, serial) VALUES (?, 'generac', 'ABC-1')", (cust,))


def test_a3_missing_info_count_matches_and_drops_when_a_unit_is_completed(tech, cust, db, frozen_clock):
    before = unit_info.summary(db)['incomplete']
    g = new_unit(tech, cust, **ALL_FIELDS)
    assert unit_info.summary(db)['incomplete'] == before + 1
    fill_all_slots(tech, g['id'])
    done = tech.json('GET', f"/api/generators/{g['id']}")[1]
    assert done['complete'] is True and done['missing'] == []
    after = unit_info.summary(db)
    assert after['incomplete'] == before
    everything = tech.json('GET', '/api/generators')[1]
    assert after['incomplete'] == sum(1 for x in everything if not x['complete'])
    # the weekly digest says the same number
    activity = notifications.weekly_activity(db, '2026-01-01', '2027-01-01')
    _, text, _ = notifications.weekly_digest_email(activity, server.datetime.date(2026, 6, 27), server.datetime.date(2026, 7, 4))
    assert f"Units missing info: {after['incomplete']} of {after['units']}" in text


def test_a4_no_transfer_switch_drops_its_fields_and_slots(tech, admin, cust):
    g = new_unit(tech, cust, model='M', serial='S', kw=22, fuelType='lp')
    assert tech.json('PUT', f"/api/generators/{g['id']}/transfer-switch", {'none': True, 'reason': 'Manual interlock'})[0] == 403
    assert admin.json('PUT', f"/api/generators/{g['id']}/transfer-switch", {'none': True})[0] == 400  # needs a reason
    status, g = admin.json('PUT', f"/api/generators/{g['id']}/transfer-switch", {'none': True, 'reason': 'Manual interlock'})
    assert status == 200 and g['noTransferSwitch'] and g['noTransferSwitchReason'] == 'Manual interlock'
    assert missing_items(g) == [('gen_overview', 'missing'), ('gen_nameplate', 'missing')]
    g = admin.json('PUT', f"/api/generators/{g['id']}/transfer-switch", {'none': False})[1]
    assert ('ats_overview', 'missing') in missing_items(g)


# ---------------------------------------------------------- B: at the visit --

def test_visit_fills_fields_and_writes_one_history_line(tech, cust, db):
    g = new_unit(tech, cust, model='M')
    unit = {'fields': {'serial': {'value': 'NEW-9', 'was': None}, 'kw': {'value': 22, 'was': None},
                       'fuelType': {'value': 'lp', 'was': None}}}
    g, rec = visit(tech, g['id'], unit)
    assert (g['serial'], g['kw'], g['fuelType']) == ('NEW-9', 22, 'lp')
    entry = [h for h in g['history'] if h['event'] == 'Details filled in']
    assert len(entry) == 1 and 'Serial: NEW-9.' in entry[0]['detail'] and '22 kW' in entry[0]['detail']


def test_b2_an_excused_slot_shows_for_the_office_and_is_asked_again(tech, cust):
    g = new_unit(tech, cust, **ALL_FIELDS)
    unit = {'slots': {'ats_overview': {'excuse': {'reason': 'locked', 'note': 'gate code changed'}}}}
    g, _ = visit(tech, g['id'], unit)
    excused = [m for m in g['missing'] if m['item'] == 'ats_overview']
    assert excused == [{'item': 'ats_overview', 'kind': 'slot', 'label': 'Transfer switch overview photo',
                        'state': 'excused', 'reason': 'Locked', 'note': 'gate code changed'}]
    assert g['complete'] is False  # still missing: the next visit asks again
    # a photo at a later visit resolves it
    pid = str(uuid.uuid4())
    _, rec = visit(tech, g['id'], photos=[{'clientId': pid, 'slot': 'ats_overview'}])
    g = send(tech, rec, pid)[1]
    assert 'ats_overview' not in [m['item'] for m in g['missing']]


@pytest.mark.parametrize('excuse, message', [({'reason': 'bored'}, 'choose why'), ({'reason': 'other'}, 'add a note'), ('x', 'reason')])
def test_excuses_need_a_reason(tech, cust, excuse, message):
    g = new_unit(tech, cust)
    body = {'serviceDate': FROZEN_MAINE_DATE, 'checklistVersion': 1, 'answers': answers(),
            'unit': {'slots': {'gen_overview': {'excuse': excuse}}}}
    status, out = tech.json('POST', f"/api/generators/{g['id']}/service-records", body)
    assert status == 400 and message in out['error']


def test_b5_a_nameplate_photo_with_a_blank_serial_needs_typing_until_typed(tech, cust):
    g = new_unit(tech, cust, model='M', kw=22, fuelType='lp')
    pid = str(uuid.uuid4())
    g, rec = visit(tech, g['id'], {'fields': {'serial': {'onPhoto': True}}}, photos=[{'clientId': pid, 'slot': 'gen_nameplate'}])
    assert ('serial', 'on_photo') in missing_items(g)
    g = send(tech, rec, pid)[1]
    assert g['fieldStatus']['serial']['status'] == 'on_photo'
    body = {k: g[k] for k in ('make', 'model', 'kw', 'fuelType')} | {'serial': 'TYPED-1', 'expectedUpdatedAt': g['updatedAt']}
    g = tech.json('PUT', f"/api/generators/{g['id']}", body)[1]
    assert 'serial' not in [m['item'] for m in g['missing']] and 'serial' not in g['fieldStatus']


def test_on_photo_needs_the_nameplate_photo(tech, cust):
    g = new_unit(tech, cust)
    body = {'serviceDate': FROZEN_MAINE_DATE, 'checklistVersion': 1, 'answers': answers(),
            'unit': {'fields': {'serial': {'onPhoto': True}}}}
    status, out = tech.json('POST', f"/api/generators/{g['id']}/service-records", body)
    assert status == 400 and 'nameplate' in out['error']


def test_b6_retake_keeps_the_old_photo_in_history(tech, cust, db):
    g = new_unit(tech, cust)
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    _, rec = visit(tech, g['id'], photos=[{'clientId': first, 'slot': 'gen_overview'}])
    g = send(tech, rec, first)[1]
    old_id = g['slots']['gen_overview']['attachmentId']
    _, rec = visit(tech, g['id'], photos=[{'clientId': second, 'slot': 'gen_overview'}])
    g = send(tech, rec, second)[1]
    assert g['slots']['gen_overview']['attachmentId'] != old_id and g['slots']['gen_overview']['earlier'] == 1
    old = next(a for a in g['attachments'] if a['id'] == old_id)
    assert old['replacedAt'] and old['slot'] == 'gen_overview'
    # deleting the current one brings the previous back
    g = tech.json('DELETE', f"/api/attachments/{g['slots']['gen_overview']['attachmentId']}")[1]
    assert g['slots']['gen_overview']['attachmentId'] == old_id


def test_a_value_the_office_changed_meanwhile_is_disputed_not_overwritten(tech, admin, cust):
    g = new_unit(tech, cust, kw=20)
    admin.json('PUT', f"/api/generators/{g['id']}", {'make': 'Generac', 'kw': 24, 'expectedUpdatedAt': g['updatedAt']})
    g, _ = visit(tech, g['id'], {'fields': {'kw': {'value': 22, 'was': 20}}})
    assert g['kw'] == 24 and g['fieldStatus']['kw'] == {**g['fieldStatus']['kw'], 'status': 'disputed', 'proposed': '22'}
    assert ('kw', 'disputed') in missing_items(g)
    assert 'left for the office' in [h for h in g['history'] if h['event'] == 'Details filled in'][0]['detail']
    # the office decides (keeps 24)
    body = {'make': 'Generac', 'kw': 24, 'resolveDisputes': ['kw'], 'expectedUpdatedAt': g['updatedAt']}
    g = admin.json('PUT', f"/api/generators/{g['id']}", body)[1]
    assert 'kw' not in g['fieldStatus']


def test_a_duplicate_serial_at_a_visit_saves_the_visit_and_parks_the_serial(tech, cust, db):
    new_unit(tech, cust, serial='TAKEN-1')
    g = new_unit(tech, cust)
    g, rec = visit(tech, g['id'], {'fields': {'serial': {'value': 'taken-1', 'was': None}}})
    assert rec and g['serial'] == '' and g['fieldStatus']['serial']['status'] == 'disputed'
    assert g['fieldStatus']['serial']['proposed'] == 'taken-1'


def test_tech_marks_no_transfer_switch_at_a_visit(tech, cust, db):
    g = new_unit(tech, cust)
    g, _ = visit(tech, g['id'], {'noTransferSwitch': {'reason': 'Portable plug-in only'}})
    assert g['noTransferSwitch'] and 'ats_overview' not in [m['item'] for m in g['missing']]
    assert db.execute("SELECT COUNT(*) FROM audit_log WHERE action='no_transfer_switch'").fetchone()[0] == 1


# ---------------------------------------------------------------- D: pin --

def test_d2_the_pin_is_saved_with_the_visit(tech, cust):
    g = new_unit(tech, cust)
    g, _ = visit(tech, g['id'], {'pin': {'lat': 43.4981234, 'lng': -70.4432101, 'accuracyM': 8.2, 'method': 'gps'}})
    assert g['pin'] == {'lat': 43.4981234, 'lng': -70.4432101, 'accuracyM': 8.2, 'method': 'gps', 'by': 'tech', 'at': g['pin']['at']}


def test_d3_a_manual_pin_moves_the_unit_on_the_map(tech, cust, db):
    g = new_unit(tech, cust)
    status, g = tech.json('PUT', f"/api/generators/{g['id']}/pin", {'lat': 43.5, 'lng': -70.4, 'method': 'manual'})
    assert status == 200 and g['pin']['method'] == 'manual'
    point = next(p for p in tech.json('GET', '/api/generator-map')[1]['points'] if p['generatorId'] == g['id'])
    assert (point['lat'], point['lng'], point['from']) == (43.5, -70.4, 'pin')
    assert tech.json('DELETE', f"/api/generators/{g['id']}/pin")[1]['pin'] is None


@pytest.mark.parametrize('pin', [{'lat': 91, 'lng': 0, 'method': 'gps'}, {'lat': 43, 'lng': -70, 'method': 'guess'},
                                 {'lat': 43}, {'lat': '43', 'lng': -70, 'method': 'gps'}])
def test_bad_pins_are_refused(tech, cust, pin):
    g = new_unit(tech, cust)
    assert tech.json('PUT', f"/api/generators/{g['id']}/pin", pin)[0] == 400


# ------------------------------------------------- E: office, permissions --

def test_e1_only_admins_set_slot_photos_outside_a_visit(tech, admin, cust):
    g = new_unit(tech, cust)
    body, ctype = multipart_body([('file', 'p.jpg', 'image/jpeg', helpers.JPEG)])
    path = f"/api/generators/{g['id']}/slot-photos?slot=gen_overview"
    assert tech.json('POST', path, raw=body, headers={'Content-Type': ctype})[0] == 403
    status, g = admin.json('POST', path, raw=body, headers={'Content-Type': ctype})
    assert status == 200 and 'gen_overview' in g['slots']
    assert admin.json('POST', f"/api/generators/{g['id']}/slot-photos?slot=nope", raw=body,
                      headers={'Content-Type': ctype})[0] == 400


def test_an_existing_photo_can_fill_a_slot(tech, admin, cust):
    g = new_unit(tech, cust)
    g = tech.upload(g['id'], 'IMG_0001.JPG', helpers.JPEG)[1]
    att = g['attachments'][-1]['id']
    assert tech.json('POST', f'/api/attachments/{att}/slot', {'slot': 'gen_nameplate'})[0] == 403
    g = admin.json('POST', f'/api/attachments/{att}/slot', {'slot': 'gen_nameplate'})[1]
    assert g['slots']['gen_nameplate']['attachmentId'] == att
    pdf = tech.upload(g['id'], 'a.pdf', helpers.PDF)[1]['attachments'][-1]['id']
    assert admin.json('POST', f'/api/attachments/{pdf}/slot', {'slot': 'gen_overview'})[0] == 400


def test_e3_slot_photos_download_with_a_readable_name_but_keep_random_names_on_disk(tech, admin, cust, db):
    g = new_unit(tech, cust, model='Guardian 22kW', serial='3012345678')
    body, ctype = multipart_body([('file', 'p.jpg', 'image/jpeg', helpers.JPEG)])
    g = admin.json('POST', f"/api/generators/{g['id']}/slot-photos?slot=gen_nameplate", raw=body, headers={'Content-Type': ctype})[1]
    att = g['slots']['gen_nameplate']['attachmentId']
    res, _ = tech.request('GET', f'/api/attachments/{att}/file?download=1')
    assert res.getheader('Content-Disposition').startswith(
        'attachment; filename="Generac-Guardian22kW-SN3012345678-gen_nameplate-2026-07-04.jpg"')
    assert tech.request('GET', f'/api/attachments/{att}/file')[0].getheader('Content-Disposition').startswith('inline')
    stored = db.execute('SELECT stored_filename FROM generator_attachments WHERE id=?', (att,)).fetchone()[0]
    assert re.fullmatch(r'[0-9a-f]{32}\.jpg', stored)


def test_new_write_routes_name_a_permission():
    for method, pattern, _fn, permission in server.ROUTES:
        if method != 'GET':
            assert permission in server.PERMISSIONS, pattern.pattern
