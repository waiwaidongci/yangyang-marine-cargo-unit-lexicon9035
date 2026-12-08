"""Interpret cargo line quantities by equipment, dimensions and unit regulation."""
from decimal import Decimal, InvalidOperation, localcontext
import re
import unicodedata

CONFIRMED = 'declaration_unit_verified'
DIMENSIONS = ('weight', 'volume', 'count')
BASIS = ('net', 'gross', 'nominal')
ALIAS = re.compile(r'[a-z0-9.]{1,14}\Z')
QUANTITY = re.compile(r'^([0-9]{1,12}(?:[.,][0-9]{1,6})?)\s*([A-Z0-9.]{1,14})$', re.ASCII | re.I)
EQUIPMENT = ('gp20', 'gp40', 'hc40', 'reefer', 'breakbulk')
SCALE = {'weight': 'kg', 'volume': 'm3', 'count': 'pieces'}


def ascii_text(value):
    return unicodedata.normalize('NFKC', value).casefold().strip()


def one_of(value, choices, label):
    if value not in choices:
        raise ValueError(f'{label} must be one of {", ".join(choices)}')
    return value


def decimal(value, label):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]{1,12}(?:\.[0-9]{1,8})?', value):
        raise ValueError(f'{label} must be a bounded positive decimal string')
    try:
        number = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(f'invalid {label}') from exc
    if number <= 0:
        raise ValueError(f'{label} must be positive')
    return number


def choices(payload, field, options):
    values = payload.get(field)
    if not isinstance(values, list) or not 1 <= len(values) <= len(options):
        raise ValueError(f'{field} requires a list of supported values')
    return sorted({one_of(value, options, field) for value in values})


def clean(data):
    from .journal import text
    alias = ascii_text(text(data.get('alias'), 'alias', 14)).rstrip('.')
    if not ALIAS.fullmatch(alias):
        raise ValueError('cargo_alias_is_invalid')
    dimension = one_of(data.get('dimension'), DIMENSIONS, 'dimension')
    basis = one_of(data.get('basis'), BASIS, 'basis')
    if dimension == 'count' and basis != 'nominal':
        raise ValueError('piece_count_requires_nominal_basis')
    equipment = choices(data, 'equipment', EQUIPMENT)
    factor = decimal(data.get('factor'), 'factor')
    if dimension == 'count' and factor != factor.to_integral_value():
        raise ValueError('package_factor_cannot_be_fractional')
    upper = decimal(data.get('maximum'), 'maximum')
    line_kind = one_of(data.get('line_kind'), ('manifest', 'packing-list'), 'line_kind')
    return {'alias': alias, 'dimension': dimension, 'basis': basis, 'equipment': equipment,
            'factor': str(factor), 'maximum': str(upper), 'line_kind': line_kind,
            'citation': text(data.get('citation'), 'citation')}


def keys(item):
    return {f'{item["line_kind"]}/{item["alias"]}/{equip}' for equip in item['equipment']}


def query(data):
    from .journal import text
    raw = ascii_text(text(data.get('quantity'), 'quantity', 50))
    match = QUANTITY.fullmatch(raw)
    if match is None:
        raise ValueError('quantity must use the form 2.50 MT')
    notation = data.get('decimal_mark', '.')
    if notation not in ('.', ','):
        raise ValueError('decimal_mark must be . or ,')
    amount, alias = match.groups()
    if ('.' in amount and notation != '.') or (',' in amount and notation != ','):
        raise ValueError('quantity does not match the declared decimal convention')
    amount = decimal(amount.replace(',', '.'), 'quantity')
    dimension = one_of(data.get('dimension'), DIMENSIONS, 'dimension')
    basis = data.get('basis')
    if basis is not None:
        one_of(basis, BASIS, 'basis')
    equipment = one_of(data.get('equipment'), EQUIPMENT, 'equipment')
    line_kind = one_of(data.get('line_kind', 'manifest'), ('manifest', 'packing-list'), 'line_kind')
    return {'amount': amount, 'alias': alias.rstrip('.'), 'dimension': dimension,
            'basis': basis, 'equipment': equipment, 'line_kind': line_kind}


def terms(input_value):
    return [f'{input_value["line_kind"]}/{input_value["alias"]}/{input_value["equipment"]}']


def measurement(hit, restrictions, q):
    value = hit.content
    reason = None
    with localcontext() as context:
        context.prec = 50
        converted = q['amount'] * Decimal(value['factor'])
    quantity = format(converted.normalize(), 'f')
    if value['dimension'] != q['dimension']:
        reason = 'dimension_mismatch'
    elif q['basis'] and value['basis'] != q['basis']:
        reason = 'basis_mismatch'
    elif value['dimension'] == 'count' and converted != converted.to_integral_value():
        reason = 'fractional_pieces'
    elif converted > Decimal(value['maximum']):
        reason = 'equipment_limit_exceeded'
    base = hit.evidence()
    return dict(base, converted=quantity, unit=SCALE[value['dimension']], reason=reason, warnings=restrictions)


def evaluate(hits, input_value):
    visited = [measurement(hit, warnings, input_value) for hit, warnings in hits]
    candidates, rejected = [], []
    for item in visited:
        (candidates if item['reason'] is None else rejected).append(item)
    meanings = {(item['converted'], item['unit'], item['basis']) for item in candidates}
    if len(meanings) > 1:
        outcome = 'multiple_manifest_meanings'
    elif not candidates and rejected:
        outcome = 'measurement_inconsistent'
    elif not candidates:
        outcome = 'unit_unknown_for_cargo'
    elif any(item['warnings'] for item in candidates):
        outcome = 'declaration_review_required'
    else:
        outcome = CONFIRMED
    return {'outcome': outcome, 'matches': candidates, 'match_ids': [item['id'] for item in candidates],
            'rejected': rejected, 'normalized_alias': input_value['alias'], 'equipment': input_value['equipment']}


def compare_loads(db, data):
    from .decisions import live_search
    from .journal import integer
    entries = data.get('lines')
    if not isinstance(entries, list) or not 2 <= len(entries) <= 25:
        raise ValueError('provide 2–25 declaration lines')
    maximum = integer(data.get('reefer_payload_kg'), 1, 45000, 'reefer_payload_kg')
    verified = []
    exceptions = []
    total = Decimal(0)
    for position, line in enumerate(entries, 1):
        if not isinstance(line, dict):
            raise ValueError('each declaration line must be a JSON object')
        result = live_search(db, dict(line, dimension='weight', equipment='reefer', basis='net'))
        if result['outcome'] == CONFIRMED:
            load = Decimal(result['matches'][0]['converted'])
            total += load
            verified.append({'line': position, 'net_kg': str(load)})
        else:
            exceptions.append({'line': position, 'outcome': result['outcome']})
    return {'known_net_kg': str(total), 'payload_limit_kg': maximum, 'lines': verified, 'exceptions': exceptions,
            'loading_status': 'weight_incomplete' if exceptions else ('over_payload' if total > maximum else 'within_payload')}
