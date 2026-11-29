"""Filling the gaps at the visit (v0.12.0), in a real browser at 390px: the Missing info section, photo slots,
excuses, no transfer switch, the GPS pin, and the office's Missing info list. Offline throughout where it
matters: slot photos ride the same outbox as problem photos (see test_offline_photos.py)."""
import pytest
from playwright.sync_api import expect

from tests import helpers
from tests.e2e.conftest import COMPLETE_FIELDS, REQUIRED_SLOTS
from tests.e2e.test_service_form import (choose, fill_checklist, load_with_worker, open_app, open_form, reload, save,
                                         settle, toast, visits, wait_js)
from tests.helpers import multipart_body


@pytest.fixture
def photo(tmp_path):
    path = tmp_path / 'IMG_0001.JPG'
    path.write_bytes(helpers.image_bytes('JPEG', size=(1200, 900)))
    return str(path)


@pytest.fixture
def unit_missing(make_generator, admin):
    """A unit with every detail on file except the given ones, and every required photo except the given slots."""
    def make(fields=(), slots=()):
        values = {**COMPLETE_FIELDS, 'model': 'Guardian 22kW'}
        for f in fields:
            values[f] = None if f in ('kw', 'atsAmps') else ''
        g = make_generator(**values)
        body, ctype = multipart_body([('file', 'p.jpg', 'image/jpeg', helpers.JPEG)])
        for slot in REQUIRED_SLOTS:
            if slot not in slots:
                g = admin.json('POST', f"/api/generators/{g['id']}/slot-photos?slot={slot}", raw=body,
                               headers={'Content-Type': ctype})[1]
        return g
    return make


def slot_input(page, slot):
    return page.locator(f'#unit-s-{slot} input[capture]')


def take(page, slot, path):
    slot_input(page, slot).set_input_files(path)
    wait_js(page, f"!!document.querySelector('#unit-s-{slot} img[data-photo][src]')")


def blocked_text(page):
    return page.locator('#sr-blocked')


def gen_json(tech, gen_id):
    return tech.json('GET', f'/api/generators/{gen_id}')[1]


# ------------------------------------------------------------- B: the visit --

def test_b1_missing_info_comes_first_and_blocks_save_with_a_count(page, signed_in, base, unit_missing, db):
    g = unit_missing(slots=['ats_overview'])
    open_app(page, base)
    open_form(page, g['id'])
    section = page.locator('#sr-unit .unit-sec')
    expect(section).to_contain_text('Missing info for this unit')
    expect(section).to_contain_text('Transfer switch overview')
    # first: above the dates and the checklist
    assert page.evaluate("document.querySelector('#sr-unit').compareDocumentPosition(document.querySelector('#sr-serviceDate')) & 4")
    expect(blocked_text(page)).to_have_text('1 of 1 photo still needed')
    expect(page.locator('#sr-save')).to_have_attribute('aria-disabled', 'true')
    fill_checklist(page)
    page.locator('#sr-save').click(force=True)  # a tap still says why, and goes there
    expect(page.locator('#sr-error')).to_contain_text('1 of 1 photo still needed')
    expect(page.locator('#unit-s-ats_overview')).to_have_class(__import__('re').compile('missing'))
    assert visits(db) == 0


def test_b2_an_excuse_unblocks_save_shows_for_the_office_and_is_asked_again(page, signed_in, base, unit_missing, tech):
    g = unit_missing(slots=['ats_overview'])
    open_app(page, base)
    open_form(page, g['id'])
    page.locator('#unit-s-ats_overview').get_by_role('button', name='Couldn’t take it…').click()
    expect(blocked_text(page)).to_have_text('1 of 1 photo still needed')  # no reason chosen yet
    page.locator('#unit-s-ats_overview label:has(input[value=other])').click()
    expect(blocked_text(page)).to_have_text('1 of 1 photo still needed')  # "Other" needs a note
    page.locator('#unit-s-ats_overview label:has(input[value=locked])').click()
    page.locator('#unit-s-ats_overview input.ck-note').fill('gate code changed')
    expect(page.locator('#sr-save')).to_have_attribute('aria-disabled', 'false')
    fill_checklist(page)
    save(page)
    toast(page, 'Service record added')
    after = gen_json(tech, g['id'])
    assert [m for m in after['missing'] if m['item'] == 'ats_overview'][0]['state'] == 'excused'
    # the office sees it, excused
    page.evaluate("goTo('generators'); setGenView('missing')")
    settle(page)
    expect(page.locator(f".missing-row[data-gen='{g['id']}']")).to_contain_text('transfer switch overview photo (couldn’t: locked)')
    # and the next visit asks again
    open_form(page, g['id'])
    expect(page.locator('#unit-s-ats_overview')).to_contain_text('last time: couldn’t (locked)')
    expect(blocked_text(page)).to_have_text('1 of 1 photo still needed')


def test_b3_a_complete_unit_has_no_missing_info_section(page, signed_in, base, make_complete_generator, db):
    g = make_complete_generator()
    open_app(page, base)
    open_form(page, g['id'])
    expect(page.locator('#sr-unit .unit-sec')).to_have_count(0)
    expect(blocked_text(page)).to_have_text('')
    fill_checklist(page)
    save(page)
    toast(page, 'Service record added')
    assert visits(db) == 1


def test_b4_optional_photos_never_block_save(page, signed_in, base, make_complete_generator, photo, db):
    g = make_complete_generator()
    open_app(page, base)
    open_form(page, g['id'])
    page.locator('.unit-more summary').click()
    expect(page.locator('#unit-s-battery')).to_contain_text('optional')
    take(page, 'battery', photo)
    expect(blocked_text(page)).to_have_text('')
    fill_checklist(page)
    save(page)
    toast(page, 'Service record added')
    wait_js(page, "photoStore.mine().then(x => x.length === 0)")
    assert db.execute("SELECT COUNT(*) FROM generator_attachments WHERE slot='battery'").fetchone()[0] == 1


def test_b5_a_nameplate_photo_stands_in_for_the_serial_until_the_office_types_it(page, signed_in, base, unit_missing, photo, tech):
    g = unit_missing(fields=['serial'], slots=['gen_nameplate'])
    open_app(page, base)
    open_form(page, g['id'])
    expect(blocked_text(page)).to_have_text('1 of 1 photo still needed · 1 of 1 detail still needed')
    take(page, 'gen_nameplate', photo)
    expect(page.locator('#unit-f-serial')).to_contain_text('On the nameplate photo')
    expect(blocked_text(page)).to_have_text('')
    fill_checklist(page)
    save(page)
    toast(page, 'Service record added')
    wait_js(page, "photoStore.mine().then(x => x.length === 0)")
    assert gen_json(tech, g['id'])['fieldStatus']['serial']['status'] == 'on_photo'
    # the office types it from the photo
    reload(page)
    page.evaluate("goTo('generators'); setGenView('missing'); setMissingFilter('on_photo')")
    settle(page)
    row = page.locator('.missing-row', has_text='serial (on photo, needs typing)')
    expect(row.locator('.typing-photos img')).to_have_count(1)
    row.locator('input[name=serial]').fill('3012345678')
    row.get_by_role('button', name='Save').click()
    toast(page, 'Saved.')
    after = gen_json(tech, g['id'])
    assert after['serial'] == '3012345678' and 'serial' not in after['fieldStatus'] and after['complete']


def test_b6_retake_keeps_the_old_photo_in_history(page, signed_in, base, make_complete_generator, photo, tech):
    g = make_complete_generator()
    old = g['slots']['gen_overview']['attachmentId']
    open_app(page, base)
    open_form(page, g['id'])
    page.locator('.unit-more summary').click()
    expect(page.locator('#unit-s-gen_overview')).to_contain_text('Retake')
    take(page, 'gen_overview', photo)
    fill_checklist(page)
    save(page)
    toast(page, 'Service record added')
    wait_js(page, "photoStore.mine().then(x => x.length === 0)")
    after = gen_json(tech, g['id'])
    assert after['slots']['gen_overview']['attachmentId'] != old and after['slots']['gen_overview']['earlier'] == 1
    assert next(a for a in after['attachments'] if a['id'] == old)['replacedAt']


def test_fields_and_no_transfer_switch_at_the_visit(page, signed_in, base, make_generator, photo, tech, db):
    """A unit with nothing on file: fill some details, say there's no transfer switch, excuse a field."""
    g = make_generator(model='', serial='')
    open_app(page, base)
    open_form(page, g['id'])
    expect(blocked_text(page)).to_have_text('4 of 4 photos still needed · 7 of 7 details still needed')
    page.fill('#unit-f-kw-v', '22.55')
    expect(page.locator('#unit-f-kw-hint')).to_contain_text('one decimal')
    page.fill('#unit-f-kw-v', '22.5')
    page.fill('#unit-f-model-v', 'Guardian 22kW')
    page.locator('#unit-f-fuelType label:has(input[value=lp])').click()
    page.locator('#unit-f-serial').get_by_role('button', name='Couldn’t get it…').click()
    page.locator('#unit-f-serial label:has(input[value=unreadable])').click()
    page.locator('label[for=unit-noats]').click()
    page.fill('#unit-noats-reason', 'Manual interlock')
    expect(blocked_text(page)).to_have_text('2 of 2 photos still needed')
    take(page, 'gen_overview', photo)
    take(page, 'gen_nameplate', photo)
    expect(blocked_text(page)).to_have_text('')
    fill_checklist(page)
    save(page)
    toast(page, 'Service record added')
    wait_js(page, "photoStore.mine().then(x => x.length === 0)")
    after = gen_json(tech, g['id'])
    assert (after['model'], after['kw'], after['fuelType'], after['noTransferSwitch']) == ('Guardian 22kW', 22.5, 'lp', True)
    assert after['fieldStatus']['serial']['status'] == 'excused' and after['missing'] == [
        {'item': 'serial', 'kind': 'field', 'label': 'Serial', 'state': 'excused', 'reason': 'Plate unreadable', 'note': ''}]


# --------------------------------------------- C + D: offline, with a pin --

def test_offline_slot_photos_fields_and_pin_arrive_once(page, switchable, unit_missing, photo, db, tech, context):
    """C1, C2, D2: no signal: 4 required photos, missing fields and a GPS pin. Reload (still no signal): all
    kept. Signal back: one record, exactly 4 slot photos, the fields and the pin, and the outbox is empty."""
    context.grant_permissions(['geolocation'])
    context.set_geolocation({'latitude': 43.4981234, 'longitude': -70.4432101, 'accuracy': 8})
    g = unit_missing(fields=['kw'], slots=REQUIRED_SLOTS)
    load_with_worker(page, switchable.base)
    switchable.stop()
    reload(page)
    open_form(page, g['id'])
    for slot in REQUIRED_SLOTS:
        take(page, slot, photo)
    page.fill('#unit-f-kw-v', '20')
    page.locator('.unit-more summary').click()
    page.locator('#sr-pin-btn').click()
    expect(page.locator('#sr-pin')).to_contain_text('Pinned here (±8 m)')
    fill_checklist(page)
    save(page)
    toast(page, 'not sent yet')
    reload(page)
    expect(page.locator('#outbox-slot')).to_contain_text('1 service record not sent yet')
    assert page.evaluate('photoStore.mine().then(x => x.length)') == 4 and visits(db) == 0
    switchable.start()
    page.evaluate("window.dispatchEvent(new Event('online'))")
    expect(page.locator('#outbox-slot')).not_to_contain_text('not sent yet', timeout=15000)
    wait_js(page, 'photoStore.mine().then(x => x.length === 0)')
    after = gen_json(tech, g['id'])
    assert visits(db) == 1 and after['complete'] and after['kw'] == 20
    assert db.execute('SELECT COUNT(*) FROM generator_attachments WHERE service_record_id IS NOT NULL').fetchone()[0] == 4
    assert (after['pin']['lat'], after['pin']['lng'], after['pin']['accuracyM'], after['pin']['method']) == (43.4981234, -70.4432101, 8.0, 'gps')


def test_d1_a_poor_gps_fix_waits_for_the_user(page, signed_in, base, make_complete_generator, context, tech):
    context.grant_permissions(['geolocation'])
    context.set_geolocation({'latitude': 43.5, 'longitude': -70.44, 'accuracy': 60})
    g = make_complete_generator()
    open_app(page, base)
    open_form(page, g['id'])
    page.locator('.unit-more summary').click()
    page.locator('#sr-pin-btn').click()
    expect(page.locator('#sr-pin')).to_contain_text('Waiting for better accuracy (now ±60 m)')
    page.wait_for_timeout(500)
    assert page.evaluate('state.srForm.unit.pin') is None  # nothing taken yet
    page.get_by_role('button', name='Use anyway (±60 m)').click()
    expect(page.locator('#sr-pin')).to_contain_text('Pinned here (±60 m)')
    fill_checklist(page)
    save(page)
    toast(page, 'Service record added')
    assert gen_json(tech, g['id'])['pin']['accuracyM'] == 60


def test_d3_adjusting_the_pin_on_the_map_moves_the_unit(page, signed_in, base, make_complete_generator, tech):
    for host in ('https://basemap.nationalmap.gov/**', 'https://tile.openstreetmap.org/**'):  # no outside requests
        page.route(host, lambda route: route.fulfill(status=200, content_type='image/png', body=helpers.PNG))
    g = make_complete_generator()
    open_app(page, base)
    page.evaluate(f"openModal({{type: 'generator-detail', genId: {g['id']}}})")
    settle(page)
    page.get_by_role('button', name='Pin it on the map').click()
    wait_js(page, 'pinMap !== null')
    page.evaluate('pinMap.setView([43.51, -70.45], 18)')  # the user drags the map under the cross
    page.get_by_role('button', name='Save pin here').click()
    toast(page, 'Pin saved')
    after = gen_json(tech, g['id'])
    assert (after['pin']['lat'], after['pin']['lng'], after['pin']['method']) == (43.51, -70.45, 'manual')
    point = next(p for p in tech.json('GET', '/api/generator-map')[1]['points'] if p['generatorId'] == g['id'])
    assert (point['lat'], point['lng'], point['from']) == (43.51, -70.45, 'pin')


# ----------------------------------------------------- the office, safety --

def test_the_missing_info_tab_counts_what_is_missing(page, signed_in, base, unit_missing, make_complete_generator, tech):
    unit_missing(fields=['serial'])
    unit_missing(slots=['gen_nameplate'])
    make_complete_generator()
    open_app(page, base)
    page.evaluate("goTo('generators'); setGenView('missing')")
    settle(page)
    incomplete = sum(1 for x in tech.json('GET', '/api/generators')[1] if not x['complete'])
    expect(page.locator('.tab.active .tab-count')).to_have_text(str(incomplete))
    expect(page.locator('#missing-filter option').first).to_have_text(f'Everything missing ({incomplete})')
    page.select_option('#missing-filter', 'serial')
    expect(page.locator('.missing-row', has_text='No serial on file')).to_have_count(1)


def test_unit_text_is_shown_as_text(page, signed_in, base, make_generator, native_dialogs):
    g = make_generator(model='<img src=x onerror=alert(1)>', atsMake='<b>bold</b>')
    open_app(page, base)
    page.evaluate("goTo('generators'); setGenView('missing')")
    settle(page)
    expect(page.locator(f".missing-row[data-gen='{g['id']}']")).to_contain_text('<img src=x onerror=alert(1)>')
    page.evaluate(f"openModal({{type: 'generator-detail', genId: {g['id']}}})")
    settle(page)
    expect(page.locator('.unit-facts')).to_contain_text('<b>bold</b>')
    open_form(page, g['id'])
    assert page.locator('img[src="x"], .unit-facts b b').count() == 0 and native_dialogs == []


def test_the_visit_sheet_never_slides_sideways(page, signed_in, base, make_generator):
    g = make_generator(model='', serial='')
    open_app(page, base)
    open_form(page, g['id'])
    page.locator('.unit-more summary').click()
    r = page.evaluate("""() => { const m = document.querySelector('#modal-overlay .modal');
        return {client: m.clientWidth, scroll: m.scrollWidth}; }""")
    assert r['scroll'] <= r['client'], r
