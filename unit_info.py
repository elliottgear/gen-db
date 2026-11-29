"""
What's known about each generator, and what's still missing (v0.12.0).

Imported units arrive with gaps (no serial, no kW, no photos...). The tech fills them at the next visit,
and the office sees what's left. A unit is *complete* when it has every required field and every
required photo slot, or a transfer switch marked "none" for the switch's fields and slots.

- Blank means unknown and is stored as NULL (never a placeholder). Install date is optional.
- A required item can be *excused* at a visit ("couldn't take it: locked"): it still counts as missing
  for the office and is asked for again next visit.
- A nameplate photo can stand in for the fields printed on it until someone types them: those fields are
  *on photo* (the office's "Needs typing" list).
- A value typed at a visit that clashes with what the office has (a duplicate serial, or a field the office
  changed in the meantime) is *disputed*: the visit is saved, the office's value is kept, and the tech's
  value waits on the office's list.

Imports core only (never server).
"""
import json

from core import ApiError, SHORT_TEXT, _timestamp, audit, number_field, require, text_field

FIELDS = [  # (column, JSON key, label)
    ('model', 'model', 'Model'),
    ('serial', 'serial', 'Serial'),
    ('kw', 'kw', 'kW'),
    ('fuel_type', 'fuelType', 'Fuel type'),
    ('ats_make', 'atsMake', 'Transfer switch make'),
    ('ats_model', 'atsModel', 'Transfer switch model'),
    ('ats_amps', 'atsAmps', 'Transfer switch amps'),
]
FIELD_LABELS = {col: label for col, _, label in FIELDS}
FIELD_KEYS = {key: col for col, key, _ in FIELDS}
FIELD_JSON = {col: key for col, key, _ in FIELDS}
ATS_FIELDS = ('ats_make', 'ats_model', 'ats_amps')
FUEL_TYPES = ('natural_gas', 'lp')

SLOTS = [  # (slot, label, required)
    ('gen_overview', 'Generator overview', True),
    ('gen_nameplate', 'Generator nameplate', True),
    ('ats_overview', 'Transfer switch overview', True),
    ('ats_nameplate', 'Transfer switch nameplate', True),
    ('controller', 'Controller screen', False),
    ('battery', 'Battery label', False),
    ('fuel', 'Fuel supply', False),
    ('access', 'How to get there', False),
]
SLOT_LABELS = {s: label for s, label, _ in SLOTS}
REQUIRED_SLOTS = tuple(s for s, _, required in SLOTS if required)
ATS_SLOTS = ('ats_overview', 'ats_nameplate')
NAMEPLATE_COVERS = {'gen_nameplate': ('model', 'serial', 'kw'), 'ats_nameplate': ('ats_make', 'ats_model', 'ats_amps')}
EXCUSE_REASONS = {'no_access': 'No access', 'locked': 'Locked', 'unreadable': 'Plate unreadable', 'other': 'Other'}
PIN_METHODS = ('gps', 'manual')
NOTE_MAX = 500


def blank(value):
    return value is None or (isinstance(value, str) and not value.strip())


# ------------------------------------------------------------ validation --

def field_value(col, raw):
    """A value for one unit field from a request (None = blank). Same rules as the generator form."""
    label = FIELD_LABELS[col]
    body = {'v': raw}
    if col == 'kw':
        return number_field(body, 'v', label, 1, 2000, decimals=1)
    if col == 'ats_amps':
        value = number_field(body, 'v', label, 30, 4000, decimals=0)
        return int(value) if value is not None else None
    if col == 'fuel_type':
        value = text_field(body, 'v', label)
        require(not value or value in FUEL_TYPES, 400, 'Fuel type must be natural gas or LP.')
        return value or None
    return text_field(body, 'v', label, SHORT_TEXT) or None


def excuse_value(raw, label):
    require(isinstance(raw, dict), 400, f'{label}: the reason is missing.')
    reason = text_field(raw, 'reason', 'Reason')
    require(reason in EXCUSE_REASONS, 400, f"{label}: choose why it couldn't be done.")
    note = text_field(raw, 'note', 'Note', NOTE_MAX)
    require(reason != 'other' or note, 400, f'{label}: add a note saying why.')
    return reason, note or None


def pin_value(raw):
    require(isinstance(raw, dict), 400, 'Pin must be an object.')
    lat = number_field(raw, 'lat', 'Latitude', -90, 90, decimals=7)
    lng = number_field(raw, 'lng', 'Longitude', -180, 180, decimals=7)
    require(lat is not None and lng is not None, 400, 'The pin needs a latitude and longitude.')
    accuracy = number_field(raw, 'accuracyM', 'Accuracy', 0, 100000, decimals=1)
    method = text_field(raw, 'method', 'Pin method')
    require(method in PIN_METHODS, 400, 'Pin method must be gps or manual.')
    return lat, lng, accuracy, method


# -------------------------------------------------------- what's missing --

def current_slots(attachments):
    """{slot: attachment row} for each slot's current photo (the one not replaced)."""
    out = {}
    for a in attachments:
        if a['slot'] and not a['replaced_at'] and (a['slot'] not in out or a['id'] > out[a['slot']]['id']):
            out[a['slot']] = a
    return out


def gaps(row, attachments, excuses, statuses):
    """What a unit still needs: [{item, kind: field|slot, label, state, ...}] where state is
    missing / excused / on_photo / disputed. Empty = complete. `excuses`: unresolved excuse rows;
    `statuses`: field-status rows."""
    no_ats = bool(row['no_transfer_switch'])
    status_by_field = {s['field']: s for s in statuses}
    out = []
    for col, key, label in FIELDS:
        if no_ats and col in ATS_FIELDS:
            continue
        st = status_by_field.get(col)
        if st and st['status'] == 'disputed':
            out.append({'item': key, 'kind': 'field', 'label': label, 'state': 'disputed',
                        'proposed': st['proposed_value'] or '', 'by': st['created_by'] or ''})
        elif blank(row[col]):
            state = st['status'] if st else 'missing'
            entry = {'item': key, 'kind': 'field', 'label': label, 'state': state}
            if st and st['status'] == 'excused':
                entry['reason'] = EXCUSE_REASONS.get(st['reason'], st['reason'] or '')
                entry['note'] = st['note'] or ''
            out.append(entry)
    current = current_slots(attachments)
    excused = {e['slot']: e for e in excuses}
    for slot in REQUIRED_SLOTS:
        if (no_ats and slot in ATS_SLOTS) or slot in current:
            continue
        e = excused.get(slot)
        entry = {'item': slot, 'kind': 'slot', 'label': SLOT_LABELS[slot] + ' photo', 'state': 'excused' if e else 'missing'}
        if e:
            entry['reason'] = EXCUSE_REASONS.get(e['reason'], e['reason'])
            entry['note'] = e['note'] or ''
        out.append(entry)
    return out


def load(conn, gen_id=None):
    """({generator_id: [excuse rows]}, {generator_id: [status rows]}), unresolved excuses only."""
    where, args = ('AND generator_id=?', (gen_id,)) if gen_id else ('', ())
    excuses, statuses = {}, {}
    for r in conn.execute(f'SELECT * FROM generator_slot_excuses WHERE resolved_at IS NULL {where} ORDER BY id', args):
        excuses.setdefault(r['generator_id'], []).append(r)
    for r in conn.execute(f'SELECT * FROM generator_field_status WHERE 1=1 {where}', args):
        statuses.setdefault(r['generator_id'], []).append(r)
    return excuses, statuses


def summary(conn):
    """Counts for the weekly digest: the same rules as the office's Missing info list."""
    excuses, statuses = load(conn)
    attachments = {}
    for a in conn.execute('SELECT * FROM generator_attachments WHERE slot IS NOT NULL'):
        attachments.setdefault(a['generator_id'], []).append(a)
    out = {'units': 0, 'incomplete': 0, 'needs_typing': 0, 'disputed': 0, 'excused': 0}
    for row in conn.execute('SELECT * FROM generators'):
        out['units'] += 1
        g = gaps(row, attachments.get(row['id'], []), excuses.get(row['id'], []), statuses.get(row['id'], []))
        if not g:
            continue
        out['incomplete'] += 1
        states = {x['state'] for x in g}
        out['needs_typing'] += 'on_photo' in states
        out['disputed'] += 'disputed' in states
        out['excused'] += 'excused' in states
    return out


# ----------------------------------------------------------------- changes --

def set_status(conn, gen_id, col, status, user, record_id=None, reason=None, note=None, proposed=None, attachment_id=None):
    conn.execute('''INSERT INTO generator_field_status
                    (generator_id, field, status, reason, note, proposed_value, attachment_id, service_record_id, created_by, created_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT (generator_id, field) DO UPDATE SET status=excluded.status, reason=excluded.reason,
                      note=excluded.note, proposed_value=excluded.proposed_value, attachment_id=excluded.attachment_id,
                      service_record_id=excluded.service_record_id, created_by=excluded.created_by, created_at=excluded.created_at''',
                 (gen_id, col, status, reason, note, proposed, attachment_id, record_id, user['username'], _timestamp()))


def clear_filled_statuses(conn, gen_id):
    """A field that has a value no longer needs typing or an excuse (a dispute stays until the office decides)."""
    row = conn.execute('SELECT * FROM generators WHERE id=?', (gen_id,)).fetchone()
    filled = [col for col, _, _ in FIELDS if not blank(row[col])]
    if filled:
        conn.execute(f"DELETE FROM generator_field_status WHERE generator_id=? AND status IN ('on_photo','excused') "
                     f"AND field IN ({','.join('?' * len(filled))})", (gen_id, *filled))


def set_no_transfer_switch(conn, gen_id, none, reason, user, record_id=None):
    if none:
        require(reason, 400, 'Say why there is no transfer switch.')
        conn.execute('UPDATE generators SET no_transfer_switch=1, no_transfer_switch_reason=? WHERE id=?', (reason, gen_id))
        conn.execute(f"UPDATE generator_slot_excuses SET resolved_at=? WHERE generator_id=? AND resolved_at IS NULL "
                     f"AND slot IN ({','.join('?' * len(ATS_SLOTS))})", (_timestamp(), gen_id, *ATS_SLOTS))
        conn.execute(f"DELETE FROM generator_field_status WHERE generator_id=? AND field IN ({','.join('?' * len(ATS_FIELDS))})",
                     (gen_id, *ATS_FIELDS))
    else:
        conn.execute('UPDATE generators SET no_transfer_switch=0, no_transfer_switch_reason=NULL WHERE id=?', (gen_id,))
    audit(conn, user, 'no_transfer_switch' if none else 'has_transfer_switch', 'generator', gen_id,
          json.dumps({'reason': reason, 'serviceRecordId': record_id}))


def set_pin(conn, gen_id, pin, user):
    lat, lng, accuracy, method = pin
    conn.execute('UPDATE generators SET pin_lat=?, pin_lng=?, pin_accuracy_m=?, pin_method=?, pin_set_by=?, pin_set_at=? '
                 'WHERE id=?', (lat, lng, accuracy, method, user['username'], _timestamp(), gen_id))


def photo_arrived(conn, gen_id, slot, att_id, user):
    """A photo is now the current one in `slot`: the previous one is kept, marked replaced; the slot's
    excuse is resolved; a nameplate's 'on photo' fields point at it."""
    if not slot:
        return
    now = _timestamp()
    conn.execute('UPDATE generator_attachments SET replaced_at=?, replaced_by=? WHERE generator_id=? AND slot=? '
                 'AND replaced_at IS NULL AND id != ?', (now, att_id, gen_id, slot, att_id))
    conn.execute('UPDATE generator_attachments SET replaced_at=NULL, replaced_by=NULL WHERE id=?', (att_id,))
    conn.execute('UPDATE generator_slot_excuses SET resolved_at=? WHERE generator_id=? AND slot=? AND resolved_at IS NULL',
                 (now, gen_id, slot))
    covers = NAMEPLATE_COVERS.get(slot)
    if covers:
        conn.execute(f"UPDATE generator_field_status SET attachment_id=? WHERE generator_id=? AND status='on_photo' "
                     f"AND field IN ({','.join('?' * len(covers))})", (att_id, gen_id, *covers))


def validate_visit(raw, expected_slots):
    """Checks a visit's `unit` payload and returns it cleaned. `expected_slots`: slots that have a photo
    in the record's `photos` list (so 'on photo' makes sense)."""
    if raw is None:
        return None
    require(isinstance(raw, dict), 400, 'unit must be an object.')
    out = {'fields': {}, 'excuses': {}, 'on_photo': set(), 'slot_excuses': {}, 'no_ats': None, 'pin': None}
    fields = raw.get('fields') or {}
    require(isinstance(fields, dict), 400, 'unit.fields must be an object.')
    for key, v in fields.items():
        col = FIELD_KEYS.get(key)
        require(col, 400, f'Unknown unit field: {key}.')
        require(isinstance(v, dict), 400, f'{FIELD_LABELS[col]}: bad value.')
        if 'excuse' in v:
            out['excuses'][col] = excuse_value(v['excuse'], FIELD_LABELS[col])
        elif v.get('onPhoto') is True:
            out['on_photo'].add(col)
        else:
            value = field_value(col, v.get('value'))
            require(value is not None, 400, f'{FIELD_LABELS[col]}: enter a value, or say why you couldn’t.')
            was = v.get('was')
            out['fields'][col] = (value, None if blank(was) else field_value(col, was))
    slots = raw.get('slots') or {}
    require(isinstance(slots, dict), 400, 'unit.slots must be an object.')
    for slot, v in slots.items():
        require(slot in SLOT_LABELS, 400, f'Unknown photo slot: {slot}.')
        require(isinstance(v, dict) and 'excuse' in v, 400, f'{SLOT_LABELS[slot]}: bad value.')
        out['slot_excuses'][slot] = excuse_value(v['excuse'], SLOT_LABELS[slot])
    for col in out['on_photo']:
        slot = next(s for s, covered in NAMEPLATE_COVERS.items() if col in covered)
        require(slot in expected_slots, 400, f'{FIELD_LABELS[col]} can only be "on the photo" with a {SLOT_LABELS[slot].lower()} photo.')
    nts = raw.get('noTransferSwitch')
    if nts is not None:
        require(isinstance(nts, dict), 400, 'noTransferSwitch must be an object.')
        reason = text_field(nts, 'reason', 'Reason', NOTE_MAX)
        require(reason, 400, 'Say why there is no transfer switch.')
        out['no_ats'] = reason
    if raw.get('pin') is not None:
        out['pin'] = pin_value(raw['pin'])
    return out


def _same(a, b):
    if blank(a) and blank(b):
        return True
    if isinstance(a, str) and isinstance(b, str):
        return a.strip().lower() == b.strip().lower()
    return a == b


def _shown(col, value):
    if col == 'fuel_type':
        return {'natural_gas': 'natural gas', 'lp': 'LP'}.get(value, value)
    if col == 'kw' and value is not None:
        return f'{value:g} kW'
    return str(value)


def apply_visit(conn, gen_id, unit, record_id, user, serial_taken):
    """Applies a visit's cleaned `unit` payload. Never refuses the visit: a value that clashes with the
    office's (changed since the phone loaded it, or a serial another unit has) is parked as disputed.
    `serial_taken(serial)` says whether another unit of this make already has that serial.
    Returns the lines for the history entry."""
    if not unit:
        return []
    row = conn.execute('SELECT * FROM generators WHERE id=?', (gen_id,)).fetchone()
    lines, updates = [], {}
    for col, (value, was) in unit['fields'].items():
        current = row[col]
        if _same(current, value):
            continue
        clash = None
        if not _same(current, was):
            clash = f"office has {_shown(col, current)}" if not blank(current) else 'office cleared it'
        elif col == 'serial' and serial_taken(value):
            clash = 'another unit of this make already has that serial'
        if clash:
            set_status(conn, gen_id, col, 'disputed', user, record_id, proposed=f'{value:g}' if isinstance(value, float) else str(value))
            lines.append(f'{FIELD_LABELS[col]}: tech entered {_shown(col, value)} ({clash}); left for the office.')
        else:
            updates[col] = value
            lines.append(f'{FIELD_LABELS[col]}: {_shown(col, value)}.')
    if updates:
        conn.execute(f"UPDATE generators SET {', '.join(f'{c}=?' for c in updates)}, updated_by=?, updated_at=? WHERE id=?",
                     (*updates.values(), user['username'], _timestamp(), gen_id))
        conn.execute(f"DELETE FROM generator_field_status WHERE generator_id=? AND field IN ({','.join('?' * len(updates))})",
                     (gen_id, *updates))
    row = conn.execute('SELECT * FROM generators WHERE id=?', (gen_id,)).fetchone()
    for col, (reason, note) in unit['excuses'].items():
        if blank(row[col]):
            set_status(conn, gen_id, col, 'excused', user, record_id, reason=reason, note=note)
            lines.append(f"{FIELD_LABELS[col]}: couldn't get it ({EXCUSE_REASONS[reason].lower()}{f': {note}' if note else ''}).")
    for col in unit['on_photo']:
        if blank(row[col]):
            set_status(conn, gen_id, col, 'on_photo', user, record_id)
            lines.append(f'{FIELD_LABELS[col]}: on the nameplate photo, needs typing.')
    for slot, (reason, note) in unit['slot_excuses'].items():
        conn.execute('INSERT INTO generator_slot_excuses (generator_id, slot, reason, note, service_record_id, created_by, created_at) '
                     'VALUES (?,?,?,?,?,?,?)', (gen_id, slot, reason, note, record_id, user['username'], _timestamp()))
        lines.append(f"{SLOT_LABELS[slot]} photo: couldn't take it ({EXCUSE_REASONS[reason].lower()}{f': {note}' if note else ''}).")
    if unit['no_ats'] is not None and not row['no_transfer_switch']:
        set_no_transfer_switch(conn, gen_id, True, unit['no_ats'], user, record_id)
        lines.append(f"No transfer switch: {unit['no_ats']}")
    if unit['pin']:
        set_pin(conn, gen_id, unit['pin'], user)
        lines.append(f"Location pinned ({unit['pin'][3]}, ±{unit['pin'][2] or '?'} m).")
    return lines


def require_known_slot(slot):
    if slot not in SLOT_LABELS:
        raise ApiError(400, 'Unknown photo slot.')
    return slot
