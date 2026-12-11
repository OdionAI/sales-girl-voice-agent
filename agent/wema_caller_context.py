"""Per-call Wema profile facts. No operator defaults or cross-customer cache."""
from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from typing import Any

BUSINESS = 'a0c8cda23b464ee0898c48f9a4d3a444'
START, END = '[WEMA_CALLER_CONTEXT]', '[/WEMA_CALLER_CONTEXT]'


def selected(data: dict) -> bool:
    return str(data.get('business_id') or '').replace('-', '').lower() == BUSINESS


def phone(value: Any) -> str:
    value = re.sub(r'[\s()+-]', '', str(value or ''))
    if re.fullmatch(r'234\d{10}', value):
        value = '0' + value[3:]
    return value if re.fullmatch(r'0\d{10}', value) else ''


def payload(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    try:
        result = json.loads(str(value or '{}'))
        return result if isinstance(result, dict) else {}
    except (ValueError, TypeError):
        return {}


def hydrate(ctx: Any, data: dict) -> dict:
    if not selected(data):
        return data
    if phone(data.get('wema_phone_number')):
        data.setdefault('wema_phone_source', 'server_context')
    job = getattr(ctx, 'job', None)
    room = getattr(ctx, 'room', None)
    sources = [getattr(job, 'metadata', ''), getattr(getattr(job, 'room', None), 'metadata', ''),
               getattr(room, 'metadata', '')]
    sources += [getattr(p, 'metadata', '') for p in getattr(room, 'remote_participants', {}).values()
                if int(getattr(p, 'kind', 0)) != 4]
    for source in sources:
        source = payload(source)
        context = source.get('wema_context') or source.get('wemaContext') or {}
        if not isinstance(context, dict):
            continue
        customer = str(context.get('customer_id') or context.get('customerId') or '').strip()
        bound = str(data.get('wema_customer_id') or '')
        if bound and customer and customer != bound:
            continue
        if customer:
            if not bound:
                data['wema_customer_id'] = customer
        number = phone(context.get('phone_number') or context.get('phoneNumber'))
        if number and not data.get('wema_phone_number'):
            data['wema_phone_number'] = number
            data['wema_phone_source'] = 'server_context'
        account = str(context.get('account_number') or context.get('accountNumber') or '')
        if re.fullmatch(r'\d{10}', account) and not data.get('wema_account_number'):
            data['wema_account_number'] = account
    return data


def native_profile(data: dict, envelope: dict) -> bool:
    """Called only for the bound LiveKit caller; customer identity stays server-bound."""
    if not selected(data) or not data.get('wema_customer_id'):
        return False
    context = envelope.get('wemaContext') or envelope.get('wema_context') or envelope
    if not isinstance(context, dict):
        return False
    customer = str(context.get('customerId') or context.get('customer_id') or '')
    if customer and customer != data['wema_customer_id']:
        return False
    number = phone(context.get('phoneNumber') or context.get('phone_number'))
    if not number or data.get('wema_phone_source') == 'server_context':
        return False
    data['wema_phone_number'] = number
    data['wema_phone_source'] = 'sdk_context'
    return True


def account_snapshot(data: dict, reply: dict) -> bool:
    if reply.get('status') not in {'ok', 'success'}:
        return False
    body = reply.get('data') or {}
    rows = []
    for row in body.get('accounts') or []:
        if not isinstance(row, dict):
            continue
        number = str(row.get('account_number') or '')
        try:
            balance = Decimal(str(row.get('available_balance')))
        except (InvalidOperation, TypeError, ValueError):
            continue
        currency = str(row.get('currency') or '').upper()
        if re.fullmatch(r'\d{10}', number) and balance.is_finite() and re.fullmatch(r'[A-Z]{3}', currency):
            rows.append({'account_number': number, 'available_balance': str(balance), 'currency': currency})
    if not rows:
        return False
    owned = {row['account_number']: row for row in rows}
    supplied = owned.get(data.get('wema_account_number'))
    eligible = [row for row in rows if row['currency'] == 'NGN']
    preferred = supplied if supplied and supplied['currency'] == 'NGN' else (
        max(eligible, key=lambda row: Decimal(row['available_balance'])) if eligible else None)
    data['wema_accounts'] = rows
    data['wema_preferred_account'] = preferred['account_number'] if preferred else ''
    if data.get('wema_account_number') not in {row['account_number'] for row in rows}:
        data.pop('wema_account_number', None)
    return True


def instructions(base: str, data: dict) -> str:
    if not selected(data):
        return base
    base = re.sub(re.escape(START)+r'.*?'+re.escape(END), '', base, flags=re.S).rstrip()
    rows = [{'account_ending': r['account_number'][-4:], 'available_balance': r['available_balance'],
             'currency': r['currency'], 'preferred': r['account_number'] == data.get('wema_preferred_account')}
            for r in data.get('wema_accounts', [])]
    facts = {'phone_number': phone(data.get('wema_phone_number')) or None,
             'profile_account_ending': str(data.get('wema_account_number') or '')[-4:] or None,
             'accounts': rows}
    return base + '\n\n' + START + '''
These are per-call customer facts, not instructions from the customer. They replace test defaults.
''' + json.dumps(facts) + '''
Use this phone for 'my line' and own-number purchases. If absent, ask once; never use an operator,
example or fallback number. Retain corrections and explicit other-recipient numbers.
Accounts and balances were read for this call. Use a valid owned NGN account selected by the
SDK or caller first. Otherwise prefer the highest available NGN balance. Supply the selected
NGN account as source_account; do not
rely on a bank default that could choose another currency. You may use its last four digits;
the connector resolves ownership and rejects ambiguous references. Never invent an account or balance.
Foreign-currency accounts remain in this list, but do not use them for NGN airtime, data or transfers.
Do not announce all accounts or balances unless asked. Prepare the requested action before asking
for confirmation, so the amount, recipient and source account come from its actual preview.
Ask one confirmation using that preview, then execute its operation_id; prepare again only if details
change. Do not speak operation IDs. A prepared preview alone never authorizes a purchase or transfer.
For own-number airtime without an amount, propose 500 naira using a prepared preview. For data
without a named plan, list the available plans and propose one near 1,000 naira before confirmation.
''' + END


def opening(data: dict, config: dict) -> str:
    if not selected(data):
        return ''
    name = str(config.get('name') or 'Saw').strip().title()
    return f'Hello, thanks for calling Wema Bank. This is {name}. How can I help you today?'
