"""Refrigerated-container loading inspection with weighbridge reconciliation.

The module repairs the ``check-reefer-payload`` aggregation in three ways:

1. Weighbridge differences are part of the whole-container total.  Every ticket
   with a definite scale reading is counted at its weighed weight; the aggregate
   therefore includes the delta between the scale and the declared net weight.
2. Evidence under a hard suspension (an abbreviation record blocked through the
   withdrawal overlay) is never silently counted as zero and never defaulted to
   pass.  A suspended ticket with a clear weighbridge reading is ruled to
   substitute the scale weight (``adopt_weighbridge``) and the basis is read
   back; without a clear reading it is ruled ``await_written_confirmation`` and
   the inspection stays incomplete.
3. Weighbridge readings arrive in batches and are upserted per ticket, so a
   late batch only touches the tickets it names.  Issued loading conclusions are
   frozen snapshots keyed by their original number and are read back by that
   number; issuing or reviewing a conclusion is idempotent on the original
   number and never appends another conclusion.

All monetary weights are Decimal strings (kilograms), matching
:mod:`service.domain.semantics`.
"""
from decimal import Decimal, InvalidOperation
import json
import re
import unicodedata

from ..codec import payload_hash
from ..errors import ServiceError
from . import decisions, journal, postings, semantics, withdrawals

ADOPT_WEIGHBRIDGE = 'adopt_weighbridge'
AWAIT_WRITTEN = 'await_written_confirmation'

RULING_ALIASES = {
    ADOPT_WEIGHBRIDGE: ADOPT_WEIGHBRIDGE,
    'use_weighbridge': ADOPT_WEIGHBRIDGE,
    'weighbridge': ADOPT_WEIGHBRIDGE,
    'substitute_weighbridge': ADOPT_WEIGHBRIDGE,
    'scale_substitution': ADOPT_WEIGHBRIDGE,
    'adopt_scale': ADOPT_WEIGHBRIDGE,
    'adopt': ADOPT_WEIGHBRIDGE,
    'scale': ADOPT_WEIGHBRIDGE,
    AWAIT_WRITTEN: AWAIT_WRITTEN,
    'wait_written_confirmation': AWAIT_WRITTEN,
    'await_confirmation': AWAIT_WRITTEN,
    'wait_confirmation': AWAIT_WRITTEN,
    'written_confirmation': AWAIT_WRITTEN,
    'await_written': AWAIT_WRITTEN,
    'wait_written': AWAIT_WRITTEN,
    'hold': AWAIT_WRITTEN,
    'defer': AWAIT_WRITTEN,
    'shelve': AWAIT_WRITTEN,
}

VERDICTS = ('confirmed', 'approved', 'needs_revision', 'rejected',
            'hold_acknowledged', 'pending')

_TICKET_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}\Z')
_NUMBER_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:-]{0,95}\Z')
_KG_RE = re.compile(r'^[+-]?[0-9]{1,12}(?:\.[0-9]{1,8})?\Z')

SCALE_KEYS = (
    'weighbridge_kg', 'weighbridge_weight_kg', 'weighbridge_weight',
    'weighbridge_kg_value', 'scale_kg', 'scale_weight_kg', 'scale_weight',
    'weighing_kg', 'weighing_weight_kg', 'weighed_kg', 'bridge_kg',
    'actual_net_kg', 'measured_kg', 'weight_kg',
)
SCALE_OBJECT_KEYS = ('weighbridge', 'scale', 'weighing',
                     'weighbridge_record', 'scale_record', 'weighing_record')
TICKET_KEYS = ('ticket', 'ticket_no', 'ticket_number', 'ticket_id', 'number',
               'id', 'line_id', 'shipment', 'declaration_no', 'declaration_id',
               'bill_no', 'bol_no')
CONCLUSION_KEYS = ('conclusion_no', 'conclusion_id', 'conclusion', 'report_no',
                   'issued_no', 'issue_no', 'check_no', 'loading_no')
BATCH_KEYS = ('batch', 'batch_id', 'weighing_batch', 'scale_batch',
              'weighbridge_batch', 'lot', 'batch_no')
RECORD_LIST_KEYS = ('records', 'weighings', 'readings', 'weighbridge_records',
                    'weighbridge_readings', 'scale_records', 'items',
                    'tickets', 'entries')
OPERATOR_KEYS = ('operator', 'reviewer', 'reviewed_by', 'issued_by', 'user')
VOID_STATUSES = {'void', 'cancelled', 'canceled', 'invalid', 'ambiguous',
                 'rejected'}


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS reefer_weighing_batch(
        batch TEXT PRIMARY KEY, source TEXT NOT NULL DEFAULT '',
        digest TEXT NOT NULL DEFAULT '', record_count INTEGER NOT NULL DEFAULT 0,
        arrived_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS reefer_weighing(
        ticket TEXT PRIMARY KEY, batch TEXT NOT NULL, scale_kg TEXT NOT NULL,
        record_id TEXT NOT NULL DEFAULT '', measured_at TEXT NOT NULL DEFAULT '',
        evidence TEXT NOT NULL DEFAULT '{}',
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS reefer_adjudication(
        ticket TEXT PRIMARY KEY, decision TEXT NOT NULL, basis_code TEXT NOT NULL,
        basis TEXT NOT NULL, operator TEXT NOT NULL DEFAULT '',
        source TEXT NOT NULL DEFAULT 'operator',
        recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS reefer_conclusion(
        conclusion_no TEXT PRIMARY KEY, check_digest TEXT NOT NULL,
        payload_limit_kg INTEGER NOT NULL, container TEXT NOT NULL DEFAULT '',
        result TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'issued',
        operator TEXT NOT NULL DEFAULT '', ticket_count INTEGER NOT NULL,
        total_kg TEXT NOT NULL, issued_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS reefer_conclusion_review(
        conclusion_no TEXT NOT NULL REFERENCES reefer_conclusion(conclusion_no),
        ordinal INTEGER NOT NULL, operator TEXT NOT NULL, verdict TEXT NOT NULL,
        note TEXT NOT NULL DEFAULT '', review_key TEXT NOT NULL DEFAULT '',
        reviewed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(conclusion_no, ordinal)
    ) WITHOUT ROWID''')
    db.execute('''CREATE UNIQUE INDEX IF NOT EXISTS reefer_review_key_unique
        ON reefer_conclusion_review(review_key) WHERE review_key <> '' ''')
    db.execute('CREATE INDEX IF NOT EXISTS reefer_weighing_by_batch ON reefer_weighing(batch)')


# ---------------------------------------------------------------------------
# Small normalization helpers
# ---------------------------------------------------------------------------

def token(value, label, pattern=_NUMBER_RE):
    if isinstance(value, bool):
        raise ValueError(f'{label} must be a non-empty identifier')
    if isinstance(value, int):
        value = str(value)
    if not isinstance(value, str):
        raise ValueError(f'{label} must be a string identifier')
    value = unicodedata.normalize('NFKC', value).strip()
    if not pattern.fullmatch(value):
        raise ValueError(f'{label} must be 1–96 characters of letters, digits, . _ : -')
    return value


def ticket_key(value):
    return semantics.ascii_text(str(value))


def person(value, label='operator'):
    if value is None:
        return ''
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{label} must contain 1–60 characters')
    value = value.strip()
    if len(value) > 60 or any(not ch.isprintable() for ch in value):
        raise ValueError(f'{label} must contain 1–60 printable characters')
    return value


def parse_kg(value, label='weight'):
    """Parse a kilogram amount into an exact Decimal."""
    if isinstance(value, bool):
        raise ValueError(f'{label} must be a positive kilogram amount')
    if isinstance(value, Decimal):
        number = value
    elif isinstance(value, int):
        number = Decimal(value)
    elif isinstance(value, float):
        number = Decimal(str(value))
    elif isinstance(value, str):
        raw = unicodedata.normalize('NFKC', value).strip()
        raw = raw.replace(' ', '')
        if not _KG_RE.fullmatch(raw):
            raise ValueError(f'{label} must be a bounded positive decimal kilogram string')
        try:
            number = Decimal(raw)
        except InvalidOperation as exc:
            raise ValueError(f'invalid {label}') from exc
    else:
        raise ValueError(f'{label} must be a positive kilogram amount')
    if number <= 0:
        raise ValueError(f'{label} must be positive')
    return number


def kg_text(number):
    # Canonical exact string: integral values render without a trailing ".0",
    # matching semantics.measurement's normalized conversion output.
    return format(number.normalize(), 'f')


def first_present(obj, keys):
    for key in keys:
        if key in obj and obj[key] is not None:
            return obj[key]
    return None


def extract_scale(obj):
    """Return ``(Decimal kg, metadata dict)`` from a line/record object."""
    if not isinstance(obj, dict):
        return None, None
    for key in SCALE_KEYS:
        if key in obj and obj[key] is not None:
            amount = parse_kg(obj[key], key)
            return amount, {'source_field': key}
    for key in SCALE_OBJECT_KEYS:
        nested = obj.get(key)
        if isinstance(nested, dict):
            found = extract_scale(nested)
            if found[0] is not None:
                meta = dict(found[1] or {})
                meta.setdefault('source_field', key)
                return found[0], meta
        elif nested is not None:
            amount = parse_kg(nested, key)
            return amount, {'source_field': key}
    return None, None


def scale_reference(obj, amount, meta, source):
    ref = {'source': source, 'kg': kg_text(amount)}
    if not isinstance(obj, dict):
        return ref
    record_id = first_present(obj, ('record_id', 'weighbridge_id', 'scale_record_id',
                                     'weighing_id', 'ticket_scale_id', 'id'))
    if record_id is not None:
        ref['record_id'] = str(record_id)
    batch = first_present(obj, BATCH_KEYS)
    if batch is not None:
        ref['batch'] = str(batch)
    measured = first_present(obj, ('measured_at', 'weighed_at', 'timestamp',
                                   'recorded_at', 'scale_time'))
    if measured is not None:
        ref['measured_at'] = str(measured)
    certificate = first_present(obj, ('certificate', 'cert', 'scale_certificate',
                                     'verification', 'verified_by'))
    if certificate is not None:
        ref['certificate'] = str(certificate)
    status = first_present(obj, ('status', 'state', 'evidence_status'))
    if status is not None:
        ref['status'] = str(status).strip().lower()
    if meta:
        for key, value in meta.items():
            ref.setdefault(key, value)
    return ref


def scale_is_clear(ref):
    if not ref:
        return False
    if str(ref.get('status', '')).strip().lower() in VOID_STATUSES:
        return False
    return ref.get('kg') is not None


def canonical_ruling(value):
    if value is None:
        return None
    if isinstance(value, dict):
        value = first_present(value, ('decision', 'ruling', 'disposition', 'choice'))
    if value is None:
        return None
    key = unicodedata.normalize('NFKC', str(value)).casefold().strip().replace(' ', '_')
    try:
        return RULING_ALIASES[key]
    except KeyError as exc:
        raise ValueError(f'unknown hold ruling: {value}') from exc


# ---------------------------------------------------------------------------
# Weighbridge batch ingestion
# ---------------------------------------------------------------------------

def _unwrap_record_list(raw):
    """Find a list of weighing records inside common nested envelopes."""
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        found = first_present(raw, RECORD_LIST_KEYS)
        if isinstance(found, list):
            return found
        for key in SCALE_OBJECT_KEYS:
            nested = raw.get(key)
            if isinstance(nested, dict):
                found = first_present(nested, RECORD_LIST_KEYS)
                if isinstance(found, list):
                    return found
    return None


def _batch_records(data):
    raw = first_present(data, RECORD_LIST_KEYS)
    records = _unwrap_record_list(raw)
    if records is None:
        single = data.get('record') or data.get('weighing')
        if isinstance(single, dict):
            records = [single]
        elif isinstance(single, list):
            records = single
    if records is None and first_present(data, TICKET_KEYS) is not None:
        # A bare single weighing record at the top level of the request.
        amount, _ = extract_scale(data)
        if amount is not None:
            records = [data]
    if not isinstance(records, list) or not 1 <= len(records) <= 500:
        raise ValueError('weighbridge batch requires 1–500 weighing records')
    return records


def ingest_weighings(db, data):
    batch_raw = first_present(data, BATCH_KEYS)
    adhoc = batch_raw is None
    batch = token(batch_raw, 'batch') if not adhoc else 'adhoc'
    stored_batch = '' if adhoc else batch
    source = data.get('source', '')
    if source is not None and not isinstance(source, str):
        raise ValueError('source must be a string')
    source = (source or 'weighbridge batch').strip()[:120]
    records = _batch_records(data)

    normalized = []
    seen = set()
    for position, record in enumerate(records, 1):
        if not isinstance(record, dict):
            raise ValueError(f'weighing record {position} must be a JSON object')
        ticket_raw = first_present(record, TICKET_KEYS) or data.get('ticket')
        if ticket_raw is None:
            raise ValueError(f'weighing record {position} requires a ticket number')
        ticket_label = token(ticket_raw, 'ticket')
        key = ticket_key(ticket_label)
        if key in seen:
            raise ValueError(f'duplicate ticket in batch: {ticket_label}')
        seen.add(key)
        amount, meta = extract_scale(record)
        if amount is None:
            raise ValueError(f'weighing record for ticket {ticket_label} requires weighbridge_kg')
        ref = scale_reference(record, amount, meta, 'weighbridge-batch')
        record_id = ref.get('record_id', '')
        measured_at = ref.get('measured_at', '')
        evidence = json.dumps(ref, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        normalized.append({'key': key, 'label': ticket_label, 'kg': amount,
                           'scale_kg': kg_text(amount), 'record_id': record_id,
                           'measured_at': measured_at, 'evidence': evidence,
                           'ref': ref})

    digest = payload_hash({'batch': batch, 'records': [
        {'ticket': item['key'], 'scale_kg': item['scale_kg'],
         'record_id': item['record_id'], 'measured_at': item['measured_at'],
         'evidence': item['evidence']} for item in normalized]})
    old_batch = None if adhoc else db.execute(
        'SELECT digest,record_count FROM reefer_weighing_batch WHERE batch=?',
        (batch,)).fetchone()
    if old_batch is not None:
        if old_batch['digest'] != digest:
            raise ServiceError(409, 'batch_reused',
                               'Batch identifier is already bound to different weighings')
        affected = [row['ticket'] for row in db.execute(
            'SELECT ticket FROM reefer_weighing WHERE batch=? ORDER BY ticket', (batch,))]
        return {'batch': batch, 'batch_id': batch, 'source': source,
                'received': len(normalized), 'inserted': 0, 'updated': 0,
                'unchanged': len(normalized), 'affected_tickets': affected,
                'created': False, 'replayed': True,
                'tickets_with_weighbridge': db.execute(
                    'SELECT COUNT(*) AS n FROM reefer_weighing').fetchone()['n']}

    inserted = updated = unchanged = 0
    affected = []
    for item in normalized:
        existing = db.execute('SELECT scale_kg,record_id,evidence FROM reefer_weighing WHERE ticket=?',
                              (item['key'],)).fetchone()
        if existing is None:
            db.execute('''INSERT INTO reefer_weighing
                (ticket,batch,scale_kg,record_id,measured_at,evidence)
                VALUES(?,?,?,?,?,?)''',
                (item['key'], stored_batch, item['scale_kg'], item['record_id'],
                 item['measured_at'], item['evidence']))
            inserted += 1
        elif (existing['scale_kg'], existing['record_id'], existing['evidence']) == (
                item['scale_kg'], item['record_id'], item['evidence']):
            unchanged += 1
        else:
            db.execute('''UPDATE reefer_weighing
                SET batch=?,scale_kg=?,record_id=?,measured_at=?,evidence=?,
                    updated_at=CURRENT_TIMESTAMP WHERE ticket=?''',
                (stored_batch, item['scale_kg'], item['record_id'], item['measured_at'],
                 item['evidence'], item['key']))
            updated += 1
        affected.append(item['label'])

    if not adhoc:
        db.execute('''INSERT INTO reefer_weighing_batch(batch,source,digest,record_count)
            VALUES(?,?,?,?)''', (batch, source, digest, len(normalized)))
    total_tickets = db.execute('SELECT COUNT(*) AS n FROM reefer_weighing').fetchone()['n']
    return {'batch': None if adhoc else batch, 'batch_id': None if adhoc else batch,
            'adhoc': adhoc, 'source': source,
            'received': len(normalized), 'inserted': inserted, 'updated': updated,
            'unchanged': unchanged, 'affected_tickets': affected,
            'created': True, 'replayed': False,
            'tickets_with_weighbridge': total_tickets}


# ---------------------------------------------------------------------------
# Hold adjudication (operator decision record)
# ---------------------------------------------------------------------------

def adjudicate_hold(db, data):
    ticket_raw = first_present(data, TICKET_KEYS)
    if ticket_raw is None:
        raise ValueError('adjudication requires a ticket number')
    ticket_label = token(ticket_raw, 'ticket')
    key = ticket_key(ticket_label)
    decision = canonical_ruling(data.get('decision') or data.get('ruling') or data.get('verdict'))
    if decision is None:
        raise ValueError('decision must be adopt_weighbridge or await_written_confirmation')
    operator = person(first_present(data, OPERATOR_KEYS), 'operator')
    note = data.get('basis') or data.get('note') or data.get('rationale') or ''
    if not isinstance(note, str):
        raise ValueError('basis must be a string')
    note = note.strip()[:300]
    basis_code = data.get('basis_code')
    if basis_code is not None and (not isinstance(basis_code, str) or not basis_code.strip()):
        raise ValueError('basis_code must be a non-empty string')
    if not basis_code:
        basis_code = ('operator_adopted_weighbridge' if decision == ADOPT_WEIGHBRIDGE
                      else 'operator_awaits_written_confirmation')
    basis = note or (
        'Operator rules to substitute the clear weighbridge reading for the suspended '
        'abbreviation evidence.' if decision == ADOPT_WEIGHBRIDGE
        else 'Operator rules that the ticket waits for written confirmation; the suspended '
             'evidence is neither zeroed nor auto-passed.')
    old = db.execute('SELECT decision FROM reefer_adjudication WHERE ticket=?', (key,)).fetchone()
    db.execute('''INSERT INTO reefer_adjudication(ticket,decision,basis_code,basis,operator,source)
        VALUES(?,?,?,?,?,'operator')
        ON CONFLICT(ticket) DO UPDATE SET decision=excluded.decision,
            basis_code=excluded.basis_code, basis=excluded.basis,
            operator=excluded.operator, source='operator',
            recorded_at=CURRENT_TIMESTAMP''',
        (key, decision, basis_code, basis, operator))
    return {'ticket': ticket_label, 'ticket_no': ticket_label, 'ticket_key': key,
            'decision': decision, 'ruling': decision, 'basis_code': basis_code,
            'basis': basis, 'operator': operator, 'source': 'operator',
            'replaced': old is not None,
            'adjudication': {'ticket': ticket_label, 'decision': decision,
                            'basis_code': basis_code, 'basis': basis,
                            'operator': operator, 'source': 'operator'}}


# ---------------------------------------------------------------------------
# Inspection engine
# ---------------------------------------------------------------------------

def _requested_rulings(data):
    map_by_key = {}
    raw = data.get('adjudications')
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            ticket = first_present(item, TICKET_KEYS)
            decision = canonical_ruling(item)
            if ticket is not None and decision is not None:
                map_by_key[ticket_key(ticket)] = item
    elif isinstance(raw, dict):
        for ticket, item in raw.items():
            if isinstance(item, str):
                decision = canonical_ruling(item)
                item = {'decision': decision}
            if isinstance(item, dict):
                decision = canonical_ruling(item)
                if decision is not None:
                    map_by_key[ticket_key(ticket)] = item
    return map_by_key


def _ephemeral_scales(data):
    """Top-level weighbridge records supplied with a check call (not stored)."""
    out = {}
    raw = first_present(data, RECORD_LIST_KEYS)
    records = _unwrap_record_list(raw)
    if records is None:
        for key in SCALE_OBJECT_KEYS:
            if isinstance(data.get(key), (dict, list)):
                records = _unwrap_record_list(data[key])
                if records is not None:
                    break
    if isinstance(records, list):
        for record in records:
            if not isinstance(record, dict):
                continue
            ticket = first_present(record, TICKET_KEYS)
            amount, meta = extract_scale(record)
            if ticket is not None and amount is not None:
                out[ticket_key(ticket)] = scale_reference(
                    record, amount, meta, 'check-input')
    return out


def _unheld_declaration(db, query_data):
    """Evaluate the declaration against the published release without holds."""
    prepared = semantics.query(query_data)
    current = journal.current(db)
    hits = postings.retrieve(db, current, semantics.terms(prepared))
    return semantics.evaluate([(hit, []) for hit in hits], prepared), prepared, current


def _basis_for_ruling(decision, ticket_label, ref, hold_blocks):
    incidents = []
    for block in hold_blocks or []:
        for incident in block.get('incidents', []):
            incidents.append(f"{incident.get('incident')}#{incident.get('sequence')}")
    hold_text = ', '.join(incidents) or 'suspended abbreviation evidence'
    ref = ref or {}
    if decision == ADOPT_WEIGHBRIDGE:
        scale_id = ref.get('record_id')
        batch = ref.get('batch')
        kg = ref.get('kg')
        if scale_id:
            where = f'record {scale_id}' + (f' in batch {batch}' if batch else '')
        elif batch:
            where = f'reading in batch {batch}'
        else:
            where = 'reading'
        weight_clause = f' shows {kg} kg' if kg else ' with a definitive reading'
        return ('clear_weighbridge_substitution',
                f'Ticket {ticket_label}: abbreviation evidence is suspended ({hold_text}); '
                f'clear weighbridge {where}{weight_clause}, so the scale weight is '
                f'adopted as the operative weight in the container total.')
    return ('written_confirmation_required',
            f'Ticket {ticket_label}: abbreviation evidence is suspended ({hold_text}) and no '
            f'definitive weighbridge reading is available; the ticket is shelved pending written '
            f'confirmation and is not counted as zero or passed by default.')


def inspect(db, data):
    entries = data.get('lines')
    if entries is None and isinstance(data.get('tickets'), list):
        entries = data['tickets']
    if not isinstance(entries, list) or not 2 <= len(entries) <= 25:
        raise ValueError('provide 2–25 declaration lines')
    limit_value = first_present(data, ('reefer_payload_kg', 'payload_limit_kg',
                                       'limit_kg', 'max_payload_kg'))
    maximum = journal.integer(limit_value if limit_value is not None else data.get('reefer_payload_kg'),
                              1, 45000, 'reefer_payload_kg')
    container = data.get('container') or data.get('container_no') or data.get('box_no') or ''
    if container is not None and not isinstance(container, str):
        raise ValueError('container must be a string')
    container = str(container).strip()[:64]

    stored_scales = {row['ticket']: dict(row)
                     for row in db.execute('SELECT * FROM reefer_weighing')}
    stored_rulings = {row['ticket']: dict(row)
                      for row in db.execute('SELECT * FROM reefer_adjudication')}
    requested = _requested_rulings(data)
    ephemeral = _ephemeral_scales(data)

    tickets = []
    legacy_verified = []
    legacy_exceptions = []
    declared_total = Decimal(0)
    scale_total = Decimal(0)
    counted_total = Decimal(0)
    scale_delta_total = Decimal(0)
    scale_over_count = 0
    scale_ticket_count = 0
    held_count = 0
    adopted_count = 0
    waiting_count = 0
    unresolved_count = 0

    for position, line in enumerate(entries, 1):
        if not isinstance(line, dict):
            raise ValueError('each declaration line must be a JSON object')
        label_raw = first_present(line, TICKET_KEYS)
        label = token(label_raw, f'line {position} ticket') if label_raw is not None else f'line-{position:02d}'
        key = ticket_key(label)

        # --- declaration interpretation through the cargo circular lexicon ---
        has_quantity = line.get('quantity') is not None
        query_data = dict(line)
        query_data.update({'dimension': 'weight', 'equipment': 'reefer', 'basis': 'net'})
        live = None
        declared = None
        declared_evidence = None
        declaration_outcome = None
        warnings = []
        hold_blocks = []
        if has_quantity:
            live = decisions.live_search(db, query_data)
            declaration_outcome = live['outcome']
            warnings = [w for match in live.get('matches', []) for w in (match.get('warnings') or [])]
            if declaration_outcome == semantics.CONFIRMED and live['matches']:
                declared = Decimal(live['matches'][0]['converted'])
                declared_evidence = live['matches'][0].get('id')
            elif declaration_outcome == 'declaration_review_required' and live['matches']:
                declared = Decimal(live['matches'][0]['converted'])
                declared_evidence = live['matches'][0].get('id')
            elif declaration_outcome == 'evidence_withheld':
                hold_blocks = live.get('withheld', []) or []
                try:
                    reference, _, _ = _unheld_declaration(db, query_data)
                except (ValueError, ArithmeticError):
                    reference = {'outcome': declaration_outcome, 'matches': []}
                if reference.get('outcome') == semantics.CONFIRMED and reference.get('matches'):
                    declared = Decimal(reference['matches'][0]['converted'])
                    declared_evidence = reference['matches'][0].get('id')
            if declaration_outcome == semantics.CONFIRMED:
                legacy_verified.append({'line': position, 'ticket': label,
                                        'net_kg': kg_text(declared)})
            else:
                legacy_exceptions.append({'line': position, 'ticket': label,
                                         'outcome': declaration_outcome})
        else:
            direct = first_present(line, ('declared_kg', 'declared_net_kg',
                                          'declaration_kg', 'declared_weight_kg',
                                          'declared', 'net_kg', 'declared_net'))
            if direct is not None:
                declared = parse_kg(direct, 'declared_kg')
                declared_evidence = 'direct-declaration'
                declaration_outcome = semantics.CONFIRMED
                legacy_verified.append({'line': position, 'ticket': label,
                                        'net_kg': kg_text(declared)})
            else:
                declaration_outcome = 'declaration_missing'
                legacy_exceptions.append({'line': position, 'ticket': label,
                                          'outcome': 'declaration_missing'})

        if declared is not None:
            declared_total += declared

        # --- weighbridge reading: inline line > check-level > stored batch ---
        scale_amount, inline_meta = extract_scale(line)
        scale_ref = None
        if scale_amount is not None:
            scale_ref = scale_reference(line, scale_amount, inline_meta or {}, 'line-input')
        elif key in ephemeral:
            scale_ref = ephemeral[key]
            scale_amount = parse_kg(scale_ref['kg'], 'weighbridge_kg')
        stored = stored_scales.get(key)
        if scale_amount is None and stored is not None:
            scale_amount = Decimal(stored['scale_kg'])
            scale_ref = {'source': 'weighbridge-batch', 'kg': stored['scale_kg'],
                         'record_id': stored['record_id'], 'batch': stored['batch'],
                         'measured_at': stored['measured_at']}
            try:
                extra = json.loads(stored['evidence'] or '{}')
                if isinstance(extra, dict):
                    scale_ref.update({k: v for k, v in extra.items() if k != 'kg'})
            except ValueError:
                pass
        has_scale = scale_amount is not None
        clear_scale = scale_is_clear(scale_ref)
        if has_scale:
            scale_total += scale_amount
            scale_ticket_count += 1
        scale_diff = (scale_amount - declared) if (has_scale and declared is not None) else None
        scale_over = bool(scale_diff is not None and scale_diff > 0)
        if scale_over:
            scale_over_count += 1
        if scale_diff is not None:
            scale_delta_total += scale_diff

        # --- suspension and adjudication ---
        explicit_suspend = bool(line.get('suspended') or line.get('hold') or
                                line.get('evidence_suspended') or
                                str(line.get('evidence_status', '')).strip().lower()
                                in ('suspended', 'withheld', 'blocked'))
        suspended = declaration_outcome == 'evidence_withheld' or explicit_suspend
        if explicit_suspend and not hold_blocks:
            hold_info = line.get('hold') if isinstance(line.get('hold'), dict) else {}
            hold_blocks = [{'id': declared_evidence or line.get('record') or 'ticket-evidence',
                            'incidents': [{
                                'incident': hold_info.get('incident', 'ticket-hold'),
                                'sequence': hold_info.get('sequence', 0),
                                'effect': 'block',
                                'cause': hold_info.get('cause',
                                                        line.get('hold_reason', 'Evidence suspended'))}]}]
        ruling = None
        ruling_source = None
        basis_code = None
        basis_text = None
        if suspended:
            held_count += 1
            request_item = requested.get(key)
            inline_ruling = canonical_ruling(line)
            if inline_ruling is not None:
                ruling, ruling_source = inline_ruling, 'request'
                if isinstance(line.get('adjudication'), dict):
                    basis_code = line['adjudication'].get('basis_code')
                    basis_text = line['adjudication'].get('basis') or line['adjudication'].get('note')
            elif request_item is not None:
                ruling = canonical_ruling(request_item)
                ruling_source = 'request'
                basis_code = request_item.get('basis_code') if isinstance(request_item, dict) else None
                basis_text = request_item.get('basis') or request_item.get('note') if isinstance(request_item, dict) else None
            elif key in stored_rulings:
                saved = stored_rulings[key]
                ruling = saved['decision']
                ruling_source = 'operator_record'
                basis_code = saved['basis_code']
                basis_text = saved['basis']
            else:
                ruling = ADOPT_WEIGHBRIDGE if clear_scale else AWAIT_WRITTEN
                ruling_source = 'system'
            if basis_code is None or basis_text is None:
                auto_code, auto_text = _basis_for_ruling(ruling, label, scale_ref, hold_blocks)
                basis_code = basis_code or auto_code
                basis_text = basis_text or auto_text
            if ruling == ADOPT_WEIGHBRIDGE and not clear_scale:
                # An adoption cannot invent a weight: keep the ticket unresolved
                # and explain why the substitution cannot be applied.
                ruling = AWAIT_WRITTEN
                basis_code = 'weighbridge_not_definitive'
                basis_text = (f'Ticket {label}: adoption was requested but no definitive '
                              f'weighbridge reading is available; waiting for written '
                              f'confirmation instead of substituting an unsupported weight.')
                ruling_source = ruling_source or 'system'
            if ruling == ADOPT_WEIGHBRIDGE:
                adopted_count += 1
            else:
                waiting_count += 1

        # --- operative (counted) weight ---
        effective = None
        weight_source = None
        disposition = 'declaration_verified'
        ticket_status = 'counted'
        if suspended:
            if ruling == ADOPT_WEIGHBRIDGE and has_scale:
                effective = scale_amount
                weight_source = 'weighbridge'
                disposition = 'weighbridge_substitution_adopted'
            else:
                ticket_status = 'pending_confirmation'
                disposition = 'written_confirmation_pending'
                unresolved_count += 1
        elif has_scale:
            effective = scale_amount
            weight_source = 'weighbridge'
            disposition = 'weighbridge_counted' if scale_diff != 0 else 'weighbridge_matches_declaration'
        elif declared is not None:
            effective = declared
            weight_source = 'declaration'
            disposition = 'declaration_verified'
        else:
            ticket_status = 'unresolved'
            disposition = 'declaration_unresolved'
            unresolved_count += 1
        if effective is not None:
            counted_total += effective

        ticket = {
            'line': position,
            'ticket': label,
            'ticket_key': key,
            'declaration_outcome': declaration_outcome,
            'declared_kg': kg_text(declared) if declared is not None else None,
            'declared_evidence': declared_evidence,
            'weighbridge_kg': kg_text(scale_amount) if has_scale else None,
            'weighbridge_ref': scale_ref,
            'scale_difference_kg': kg_text(scale_diff) if scale_diff is not None else None,
            'difference_kg': kg_text(scale_diff) if scale_diff is not None else None,
            'scale_over_declaration': scale_over,
            'weight_source': weight_source,
            'effective_kg': kg_text(effective) if effective is not None else None,
            'operative_kg': kg_text(effective) if effective is not None else None,
            'net_kg': kg_text(effective) if effective is not None else None,
            'suspended': suspended,
            'hold': hold_blocks or None,
            'ruling': ruling,
            'decision': ruling,
            'ruling_source': ruling_source,
            'disposition': disposition,
            'adopted_weighbridge': ruling == ADOPT_WEIGHBRIDGE,
            'basis_code': basis_code,
            'basis': basis_text,
            'rationale': basis_text,
            'status': ticket_status,
            'warnings': warnings,
        }
        tickets.append(ticket)

    container_total = counted_total
    if unresolved_count:
        loading_status = 'weight_incomplete'
    elif container_total > maximum:
        loading_status = 'over_payload'
    else:
        loading_status = 'within_payload'
    inspection_status = ('pending_written_confirmation' if waiting_count
                         else ('unresolved_evidence' if unresolved_count
                               else loading_status))
    compliant = unresolved_count == 0 and container_total <= maximum
    adjudications = [
        {'line': t['line'], 'ticket': t['ticket'], 'ticket_key': t['ticket_key'],
         'decision': t['ruling'], 'ruling': t['ruling'],
         'ruling_source': t['ruling_source'], 'adopted': t['ruling'] == ADOPT_WEIGHBRIDGE,
         'basis_code': t['basis_code'], 'basis': t['basis'],
         'declared_kg': t['declared_kg'], 'weighbridge_kg': t['weighbridge_kg'],
         'effective_kg': t['effective_kg']}
        for t in tickets if t['suspended'] and t['ruling'] is not None
    ]

    result = {
        # Legacy-compatible aggregate/collection keys.
        'known_net_kg': kg_text(container_total),
        'payload_limit_kg': maximum,
        'lines': [{'line': t['line'], 'ticket': t['ticket'],
                   'net_kg': t['net_kg'], 'status': t['status'],
                   'disposition': t['disposition']} for t in tickets],
        'verified_lines': legacy_verified,
        'exceptions': legacy_exceptions,
        'loading_status': loading_status,
        # Reconciliation detail.
        'inspection_status': inspection_status,
        'status': loading_status,
        'container': container or None,
        'ticket_count': len(tickets),
        'declared_total_kg': kg_text(declared_total),
        'declared_weight_kg': kg_text(declared_total),
        'declared_net_kg': kg_text(declared_total),
        'weighbridge_total_kg': kg_text(scale_total),
        'scale_difference_kg': kg_text(scale_delta_total),
        'weighbridge_difference_kg': kg_text(scale_delta_total),
        'difference_kg': kg_text(scale_delta_total),
        'container_total_kg': kg_text(container_total),
        'container_weight_kg': kg_text(container_total),
        'adjusted_total_kg': kg_text(container_total),
        'effective_total_kg': kg_text(container_total),
        'total_kg': kg_text(container_total),
        'over_limit': bool(container_total > maximum and unresolved_count == 0),
        'payload_exceeded': bool(container_total > maximum and unresolved_count == 0),
        'within_limit': bool(container_total <= maximum and unresolved_count == 0),
        'compliant': compliant,
        'scale_ticket_count': scale_ticket_count,
        'scale_over_count': scale_over_count,
        'held_count': held_count,
        'adopted_count': adopted_count,
        'awaiting_confirmation_count': waiting_count,
        'unresolved_count': unresolved_count,
        'tickets': tickets,
        'adjudications': adjudications,
        'basis_readback': adjudications,
        'weighbridge': {
            'tickets_with_reading': scale_ticket_count,
            'tickets_over_declaration': scale_over_count,
            'difference_total_kg': kg_text(scale_delta_total),
        },
    }
    result['check_digest'] = payload_hash(result)
    return result


# Backwards-compatible name for callers importing the old implementation.
compare_loads = inspect


# ---------------------------------------------------------------------------
# Issued conclusions: original-number readback and idempotent retries
# ---------------------------------------------------------------------------

def _conclusion_no(data):
    raw = first_present(data, CONCLUSION_KEYS)
    if raw is None:
        raise ValueError('conclusion requires an original conclusion number '
                         '(conclusion_no/report_no)')
    return token(raw, 'conclusion_no')


def _conclusion_payload(data):
    payload = {key: value for key, value in data.items()
               if key not in set(CONCLUSION_KEYS) | {'operator', 'reviewer',
                                                      'reviewed_by', 'issued_by', 'user',
                                                      'note', 'verdict', 'review_key',
                                                      'review_id', 'review_no'}}
    return payload


def issue_conclusion(db, data):
    conclusion_no = _conclusion_no(data)
    operator = person(first_present(data, OPERATOR_KEYS), 'operator')
    snapshot = inspect(db, _conclusion_payload(data))
    digest = snapshot['check_digest']
    existing = db.execute('SELECT * FROM reefer_conclusion WHERE conclusion_no=?',
                          (conclusion_no,)).fetchone()
    if existing is not None:
        if existing['check_digest'] != digest:
            raise ServiceError(409, 'conclusion_reused',
                               'Conclusion number already binds a different inspection')
        stored = json.loads(existing['result'])
        return {**stored,
                'conclusion_no': conclusion_no, 'conclusion_id': conclusion_no,
                'report_no': conclusion_no, 'created': False, 'replayed': True,
                'status': existing['status'], 'issued_at': existing['issued_at'],
                'operator': existing['operator'], 'check_digest': existing['check_digest'],
                'conclusion': stored, 'result': stored}

    encoded = json.dumps(snapshot, ensure_ascii=False, allow_nan=False,
                         sort_keys=True, separators=(',', ':'))
    db.execute('''INSERT INTO reefer_conclusion
        (conclusion_no,check_digest,payload_limit_kg,container,result,status,operator,
         ticket_count,total_kg) VALUES(?,?,?,?,?,'issued',?,?,?)''',
               (conclusion_no, digest, snapshot['payload_limit_kg'],
                snapshot.get('container') or '', encoded, operator,
                snapshot['ticket_count'], snapshot['container_total_kg']))
    row = db.execute('SELECT issued_at FROM reefer_conclusion WHERE conclusion_no=?',
                      (conclusion_no,)).fetchone()
    return {**snapshot,
            'conclusion_no': conclusion_no, 'conclusion_id': conclusion_no,
            'report_no': conclusion_no, 'created': True, 'replayed': False,
            'status': 'issued', 'issued_at': row['issued_at'], 'operator': operator,
            'check_digest': digest, 'conclusion': snapshot, 'result': snapshot}


def read_conclusion(db, data):
    conclusion_no = _conclusion_no(data)
    row = db.execute('SELECT * FROM reefer_conclusion WHERE conclusion_no=?',
                     (conclusion_no,)).fetchone()
    if row is None:
        raise ServiceError(404, 'conclusion_unknown',
                           f'No issued conclusion with original number {conclusion_no}')
    snapshot = json.loads(row['result'])
    reviews = [dict(r) for r in db.execute(
        '''SELECT ordinal,operator,verdict,note,review_key,reviewed_at
           FROM reefer_conclusion_review WHERE conclusion_no=? ORDER BY ordinal''',
        (conclusion_no,)).fetchall()]
    return {**snapshot,
            'conclusion_no': conclusion_no, 'conclusion_id': conclusion_no,
            'report_no': conclusion_no, 'created': False,
            'status': row['status'], 'issued_at': row['issued_at'],
            'operator': row['operator'], 'check_digest': row['check_digest'],
            'reviews': reviews, 'review_count': len(reviews),
            'conclusion': snapshot, 'result': snapshot}


def review_conclusion(db, data):
    conclusion_no = _conclusion_no(data)
    row = db.execute('SELECT conclusion_no,status FROM reefer_conclusion WHERE conclusion_no=?',
                     (conclusion_no,)).fetchone()
    if row is None:
        raise ServiceError(404, 'conclusion_unknown',
                           f'No issued conclusion with original number {conclusion_no}')
    operator = person(first_present(data, OPERATOR_KEYS), 'operator')
    verdict = data.get('verdict') or data.get('review_verdict')
    if not isinstance(verdict, str):
        raise ValueError('verdict is required')
    verdict = unicodedata.normalize('NFKC', verdict).casefold().strip().replace(' ', '_')
    if verdict not in VERDICTS:
        raise ValueError(f'verdict must be one of {", ".join(VERDICTS)}')
    note = data.get('note') or data.get('comment') or ''
    if not isinstance(note, str):
        raise ValueError('note must be a string')
    note = note.strip()[:300]
    review_key = data.get('review_key') or data.get('review_id') or data.get('review_no') or ''
    if review_key is not None and not isinstance(review_key, str):
        raise ValueError('review_key must be a string')
    review_key = str(review_key).strip()[:96]

    if review_key:
        prior = db.execute('''SELECT ordinal,operator,verdict,note,review_key,reviewed_at
            FROM reefer_conclusion_review WHERE review_key=?''', (review_key,)).fetchone()
        if prior is not None:
            return {'conclusion_no': conclusion_no, 'conclusion_id': conclusion_no,
                    'ordinal': prior['ordinal'],
                    'operator': prior['operator'], 'verdict': prior['verdict'],
                    'note': prior['note'], 'review_key': review_key,
                    'reviewed_at': prior['reviewed_at'], 'created': False, 'replayed': True,
                    'conclusion_status': row['status'],
                    'conclusion_count': db.execute(
                        'SELECT COUNT(*) AS n FROM reefer_conclusion').fetchone()['n']}

    order = db.execute('''SELECT COALESCE(MAX(ordinal),0)+1 FROM reefer_conclusion_review
        WHERE conclusion_no=?''', (conclusion_no,)).fetchone()[0]
    db.execute('''INSERT INTO reefer_conclusion_review
        (conclusion_no,ordinal,operator,verdict,note,review_key)
        VALUES(?,?,?,?,?,?)''',
        (conclusion_no, order, operator, verdict, note, review_key))
    conclusion_count = db.execute('SELECT COUNT(*) AS n FROM reefer_conclusion').fetchone()['n']
    return {'conclusion_no': conclusion_no, 'conclusion_id': conclusion_no,
            'ordinal': order, 'operator': operator,
            'verdict': verdict, 'note': note, 'review_key': review_key,
            'created': True, 'replayed': False, 'conclusion_status': row['status'],
            'conclusion_count': conclusion_count}


def list_conclusions(db, data):
    limit = journal.integer(data.get('limit', 25), 1, 100, 'limit')
    before = data.get('before')
    if before is not None:
        token(before, 'before')
    rows = db.execute('''SELECT conclusion_no,status,operator,ticket_count,total_kg,
            payload_limit_kg,issued_at,check_digest
        FROM reefer_conclusion WHERE (? IS NULL OR conclusion_no<?)
        ORDER BY conclusion_no DESC LIMIT ?''', (before, before, limit + 1)).fetchall()
    items = [dict(r) for r in rows[:limit]]
    return {'conclusions': items, 'count': len(items),
            'next_before': items[-1]['conclusion_no'] if len(rows) > limit else None}


# Convenience aliases for direct domain callers and alternate naming.
check_payload = inspect
record_weighbridge = ingest_weighings
submit_weighbridge = ingest_weighings
add_weighbridge_records = ingest_weighings
adjudicate = adjudicate_hold
resolve_hold = adjudicate_hold
sign_conclusion = issue_conclusion
create_conclusion = issue_conclusion
get_conclusion = read_conclusion
fetch_conclusion = read_conclusion

__all__ = [
    'setup', 'inspect', 'compare_loads', 'check_payload',
    'ingest_weighings', 'record_weighbridge', 'submit_weighbridge',
    'add_weighbridge_records', 'adjudicate_hold', 'adjudicate', 'resolve_hold',
    'issue_conclusion', 'sign_conclusion', 'create_conclusion',
    'read_conclusion', 'get_conclusion', 'fetch_conclusion',
    'review_conclusion', 'list_conclusions',
    'ADOPT_WEIGHBRIDGE', 'AWAIT_WRITTEN',
]
