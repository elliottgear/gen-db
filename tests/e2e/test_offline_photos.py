"""Problem photos on flagged checklist items, in a real browser at 390px (v0.11.0).

Photos are kept on the phone (IndexedDB) before they count as taken, sent after their record from the
"not sent yet" outbox with their own ids (no duplicates on retries), and only leave the phone once the
server confirms them. Nothing is lost without the user seeing it."""
import io
import os

import pytest
from PIL import Image, ImageDraw, ImageFont
from playwright.sync_api import expect

from tests import helpers
from tests.e2e.test_service_form import (choose, fill_checklist, load_with_worker, open_app, open_form, reload, save,
                                         settle, toast, visits, wait_js)

PHOTO_INPUT = '#ck-oil_leaks-photos input[capture]'


@pytest.fixture
def gen(make_complete_generator):
    return make_complete_generator()


@pytest.fixture
def photo(tmp_path):
    """A camera-sized JPEG with GPS and a 'rotate 90°' EXIF tag, like an iPhone shot held upright."""
    ex = Image.Exif()
    ex[0x010f], ex[0x0110], ex[0x0112] = 'Apple', 'iPhone 17 Pro', 6
    ex[0x8825] = {1: 'N', 2: (43.0, 29.0, 52.0), 3: 'W', 4: (70.0, 27.0, 1.0)}
    path = tmp_path / 'IMG_0001.JPG'
    path.write_bytes(helpers.image_bytes('JPEG', size=(1200, 900), exif=ex))
    return str(path)


def attachments(db):
    """Photos taken at a visit (the unit's own slot photos from the fixture don't count)."""
    return db.execute('SELECT * FROM generator_attachments WHERE service_record_id IS NOT NULL ORDER BY id').fetchall()


def phone_photos(page):
    return page.evaluate('photoStore.mine().then(x => x.length)')


def take_photos(page, path, n):
    for i in range(n):
        page.locator(PHOTO_INPUT).set_input_files(path)
        wait_js(page, f"document.querySelectorAll('#ck-oil_leaks-photos img[src]').length === {i + 1}")


def flagged_form(page, gen_id):
    open_form(page, gen_id)
    fill_checklist(page, oil_leaks='yes')
    expect(page.locator('#ck-oil_leaks-photos')).to_contain_text('Take a photo')


def outbox_empty(page):
    expect(page.locator('#outbox-slot')).not_to_contain_text('not sent yet', timeout=15000)


# ------------------------------------------------------------- the flow --

def test_offline_photos_survive_a_reload_and_arrive_once(page, switchable, gen, db, photo):
    """C1 + C2: no signal, 4 photos + the checklist, Save, reload (still offline): all kept. Signal back:
    1 record and exactly 4 attachments, and nothing left on the phone."""
    load_with_worker(page, switchable.base)
    switchable.stop()
    reload(page)
    flagged_form(page, gen['id'])
    take_photos(page, photo, 4)
    save(page)
    toast(page, 'not sent yet')
    reload(page)  # still no signal: the page comes from the offline shell
    expect(page.locator('#outbox-slot')).to_contain_text('1 service record not sent yet')
    assert phone_photos(page) == 4
    assert visits(db) == 0
    switchable.start()
    page.evaluate("window.dispatchEvent(new Event('online'))")
    outbox_empty(page)
    wait_js(page, 'photoStore.mine().then(x => x.length === 0)')
    assert visits(db) == 1 and len(attachments(db)) == 4
    rec = db.execute("SELECT id FROM generator_history WHERE event='Serviced'").fetchone()[0]
    assert {a['service_record_id'] for a in attachments(db)} == {rec}
    assert {a['checklist_item'] for a in attachments(db)} == {'oil_leaks'}


def test_a_lost_photo_answer_is_retried_without_a_duplicate(page, signed_in, base, gen, db, photo):
    """C3: the server stores a photo but the phone never hears back. The retry stores nothing new."""
    calls = []

    def first_answer_lost(route):
        calls.append(route.request.url)
        if len(calls) == 1:
            route.fetch()
            route.abort()
        else:
            route.continue_()
    page.route('**/photos?clientId=*', first_answer_lost)
    open_app(page, base)
    flagged_form(page, gen['id'])
    take_photos(page, photo, 4)
    save(page)
    toast(page, 'Its photos are kept on this phone')
    assert visits(db) == 1 and len(attachments(db)) == 1
    expect(page.locator('#outbox-slot')).to_contain_text('Photos for 1 record not sent yet')
    settle(page)
    page.get_by_role('button', name='Send now').first.click()
    outbox_empty(page)
    assert len(attachments(db)) == 4 and len({a['client_id'] for a in attachments(db)}) == 4
    assert len(calls) == 5 and calls[0] == calls[1]
    assert phone_photos(page) == 0


def test_a_closed_tab_mid_upload_resumes_without_loss_or_duplicates(page, signed_in, base, gen, db, photo):
    """C4: the tab dies while the second photo is on its way; reopening the app finishes the job."""
    seen = []

    def hold_from_the_second(route):
        seen.append(route)
        if len(seen) == 1:
            route.continue_()  # the first photo arrives; the second never gets an answer
    page.route('**/photos?clientId=*', hold_from_the_second)
    open_app(page, base)
    flagged_form(page, gen['id'])
    take_photos(page, photo, 4)
    save(page)
    for _ in range(100):
        if len(seen) >= 2:
            break
        page.wait_for_timeout(100)
    assert len(seen) >= 2  # photo 2 is held "in flight"
    page.close()
    again = signed_in.new_page()
    open_app(again, base)
    outbox_empty(again)
    wait_js(again, 'photoStore.mine().then(x => x.length === 0)')
    assert visits(db) == 1 and len(attachments(db)) == 4 and len({a['client_id'] for a in attachments(db)}) == 4


# ------------------------------------------------------ on the phone itself --

def test_the_phone_strips_metadata_and_keeps_photos_upright(page, signed_in, base, gen, db, photo, uploads_dir):
    """C7 through the phone's path: GPS/camera gone, the 'rotate 90°' shot stored portrait."""
    open_app(page, base)
    flagged_form(page, gen['id'])
    take_photos(page, photo, 1)
    kept = page.evaluate("photoStore.mine().then(x => ({w: x[0].width, h: x[0].height, type: x[0].type}))")
    assert kept == {'w': 900, 'h': 1200, 'type': 'image/jpeg'}
    save(page)
    toast(page, 'Service record added')
    [att] = attachments(db)
    data = open(os.path.join(uploads_dir, att['stored_filename']), 'rb').read()
    img = Image.open(io.BytesIO(data))
    assert img.size == (900, 1200) and dict(img.getexif()) == {} and b'iPhone' not in data
    r, g, b = img.getpixel((img.width - 4, 4))[:3]
    assert b > 200 and r < 60


def test_a_camera_photo_is_made_smaller_and_stays_readable(page, signed_in, base, gen, tmp_path):
    """C6: a 12 MP nameplate shot is stored at 2048px and under 1 MB. The result is saved next to the test
    (nameplate-resized.jpg) for a look by eye: the small text must still be readable."""
    plate = Image.new('RGB', (4032, 3024), (178, 180, 176))
    plate = Image.blend(plate, Image.effect_noise((4032, 3024), 40).convert('RGB'), 0.25)  # sensor grain
    draw = ImageDraw.Draw(plate)
    draw.rectangle((1100, 900, 2900, 2100), fill=(225, 225, 220), outline=(20, 20, 20), width=8)
    font = ImageFont.load_default(size=44)  # ~22px tall after resizing: a 2mm character on a real plate
    lines = ['GENERAC POWER SYSTEMS', 'MODEL 7043  SERIAL 3012345678', '22 kW  120/240 V  1 PH  60 Hz',
             'NG 19.5 kW  LP 22 kW  91.7 A', 'MFG DATE 03/2021  ENGINE GT-999']
    for i, text in enumerate(lines):
        draw.text((1200, 980 + i * 200), text, fill=(15, 15, 15), font=font)
    src = tmp_path / 'nameplate.jpg'
    plate.save(src, quality=95)
    open_app(page, base)
    flagged_form(page, gen['id'])
    page.locator(PHOTO_INPUT).set_input_files(str(src))
    wait_js(page, "document.querySelectorAll('#ck-oil_leaks-photos img[src]').length === 1")
    info = page.evaluate("photoStore.mine().then(x => ({w: x[0].width, h: x[0].height, bytes: x[0].bytes}))")
    assert (info['w'], info['h']) == (2048, 1536) and info['bytes'] < 1024 * 1024, info
    out = os.environ.get('WW_C6_OUT') or str(tmp_path / 'nameplate-resized.jpg')
    data = page.evaluate("photoStore.mine().then(x => Array.from(new Uint8Array(x[0].data)))")
    with open(out, 'wb') as f:
        f.write(bytes(data))


# ------------------------------------------------ never lost without a word --

FAIL_PUT = """
  const realPut = IDBObjectStore.prototype.put;
  IDBObjectStore.prototype.put = function(...args){
    if(window.__failPut) throw new DOMException('The quota has been exceeded.', 'QuotaExceededError');
    return realPut.apply(this, args);
  };
"""


def test_a_photo_the_phone_cant_keep_is_shown_and_blocks_save(page, signed_in, base, gen, db, photo):
    """C8: storage full. The tile says so, Save says why it can't go yet, and Try again keeps it."""
    page.add_init_script(FAIL_PUT)
    open_app(page, base)
    flagged_form(page, gen['id'])
    page.evaluate('window.__failPut = true')
    page.locator(PHOTO_INPUT).set_input_files(photo)
    expect(page.locator('#ck-oil_leaks-photos')).to_contain_text('out of storage space')
    save(page)
    expect(page.locator('#sr-error')).to_contain_text('couldn’t be kept on this phone')
    assert visits(db) == 0
    page.evaluate('window.__failPut = false')
    page.locator('#ck-oil_leaks-photos').get_by_role('button', name='Try again').click()
    wait_js(page, "document.querySelectorAll('#ck-oil_leaks-photos img[src]').length === 1")
    save(page)
    toast(page, 'Service record added')
    assert len(attachments(db)) == 1


def test_a_photo_the_server_refuses_stays_on_the_phone_and_is_shown(page, signed_in, base, gen, db, photo):
    """C8: a 400 on one photo isn't retried by itself; the user sees it, the phone keeps it, Try again works."""
    page.route('**/photos?clientId=*', lambda route: route.fulfill(
        status=400, content_type='application/json', body='{"error": "This photo couldn\'t be read."}'))
    open_app(page, base)
    flagged_form(page, gen['id'])
    take_photos(page, photo, 1)
    save(page)
    toast(page, 'couldn’t be sent')
    assert visits(db) == 1 and len(attachments(db)) == 0 and phone_photos(page) == 1
    expect(page.locator('#outbox-slot')).to_contain_text('1 needs attention')
    page.evaluate("goTo('service-records')")
    row = page.locator('.phone-row', has_text='Photo problem')
    expect(row).to_contain_text("This photo couldn't be read.")
    page.unroute('**/photos?clientId=*')
    settle(page)
    row.get_by_role('button', name='Try again').click()
    outbox_empty(page)
    assert len(attachments(db)) == 1 and phone_photos(page) == 0


def test_a_photo_cleared_from_the_phone_is_reported_not_skipped(page, signed_in, base, gen, db, photo):
    """C8: the browser evicted a kept photo before it was sent. The record still goes; the missing photo is
    named, and the office's record says it's waiting for it."""
    open_app(page, base)
    flagged_form(page, gen['id'])
    take_photos(page, photo, 2)
    signed_in.set_offline(True)
    save(page)
    toast(page, 'not sent yet')
    first = page.evaluate("store.get(srEntries()[0].key).payload.photos[0].clientId")
    page.evaluate(f"photoStore.remove('{first}')")
    signed_in.set_offline(False)
    page.evaluate('flushOutbox(true)')
    expect(page.locator('#outbox-slot')).to_contain_text('1 needs attention')
    assert visits(db) == 1 and len(attachments(db)) == 1
    page.evaluate("goTo('service-records')")
    row = page.locator('.phone-row', has_text='Photo problem')
    expect(row).to_contain_text('no longer on this phone')
    expect(row.get_by_role('button', name='Try again')).to_have_count(0)
    settle(page)
    row.get_by_role('button', name='Discard photo').click()
    choose(page, 'Discard photo')
    outbox_empty(page)
    expect(page.locator('.phone-row')).to_have_count(0)


def test_sign_out_counts_unsent_photos_and_never_deletes_them(page, signed_in, base, gen, photo, native_dialogs):
    """Addition 3: the warning names the photos; staying keeps them; signing out keeps them too."""
    open_app(page, base)
    flagged_form(page, gen['id'])
    take_photos(page, photo, 2)
    page.evaluate('srPersist(); closeModal()')
    page.evaluate('logout()')
    expect(page.locator('#dialog-slot')).to_contain_text('1 service record and 2 photos are kept on this phone')
    choose(page, 'Stay signed in')
    assert phone_photos(page) == 2
    page.evaluate('logout()')
    choose(page, 'Sign out')
    expect(page.get_by_role('button', name='Sign in')).to_be_visible()
    assert page.evaluate("photoStore.tx('readonly', s => s.count())") == 2
    assert native_dialogs == []
