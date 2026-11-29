"""Day-end cash reconciliation for the dashboard (ticket ABI-341952951).

Five client asks, one small model:

1. an **opening cash** card, taken from the previous day's closing cash;
2. an option to **cash up** the cash a depot is holding (counted vs expected);
3. a **cash used** section, every line saying what the cash was spent on;
4. **end of day notes** that show on the dashboard and in the day report;
5. a **downloadable day report** for the dashboard figures.

Ticket ABI-341952952 adds a **cash drop off (to bank)** section: money taken out
of the drawer and banked during the day. It is amount-only on purpose ("Just the
amount" per the client), and it reduces what is expected to be left in the drawer
exactly like cash used does.

Cash up is **per depot per business day** — the app is branch-scoped everywhere
and each drawer cashes up its own day. The depot is the one this sign-in is
acting as (``session_primary_branch_id``), which for a branch-limited account is
its own branch or the depot it chose at sign-in, and it is always validated
against what the session may already reach, so nothing here can widen access.

Arithmetic, documented on screen as well as here:

    opening   = the last recorded closing cash for this depot on an earlier day
                (0 on a first-ever day, or before the previous day was cashed up)
    expected  = opening + cash payments received for the day - cash used
                - dropped off at the bank
    variance  = counted (closing) - expected

Every function returns **plain scalars and dicts**. Production rows are libsql
tuples, so a raw row object must never leave this module (``row.count`` is the
tuple method there, which is how /reports once 500'd in production only).
"""

from app.services.currency import format_currency
from contextlib import nullcontext
from datetime import date
from math import isfinite

from app.db import get_db, now
from app.services.access import order_branch_clause, session_branch_scope_ids, session_primary_branch_id
from app.services.branches import branch_options
from app.services.legacy_balances import legacy_payment_totals
from app.services.timezone import display_local_datetime, local_now_iso


# The report is rendered on one PDF page, laid out in cards and panels
# (app/services/pdf_documents.py) — that layout budgets its own geometry exactly
# instead of counting lines. The only cap left here is how many end of day note
# lines the notes panel prints; the CSV export always carries every line, and the
# PDF states what it left out rather than dropping it silently.
MAX_NOTE_LINES_IN_PDF = 3


def money(value):
    """Round a stored amount to cents, as the reports module does."""
    return round(float(value or 0), 2)


def today_iso():
    """Today's business day (Africa/Johannesburg), as YYYY-MM-DD."""
    return local_now_iso(timespec='seconds')[:10]


def parse_business_day(value):
    """A YYYY-MM-DD business day; a blank or junk value falls back to today.

    Falling back (rather than raising) keeps a crafted ``?day=`` from ever
    turning a read-only report or a cash-up POST into a 500.
    """
    text = str(value or '').strip()
    if len(text) >= 10:
        try:
            return date.fromisoformat(text[:10]).isoformat()
        except ValueError:
            pass
    return today_iso()


def guard_writable_day(day):
    """Only today or an earlier day may be written to.

    Raises ``ValueError`` for a future day so a crafted hidden field cannot
    park a cash-up in a day that has not happened yet.
    """
    if str(day) > today_iso():
        raise ValueError('Cash up today or a past day only')
    return day


def _value(row, key, default=None):
    """Read one column off any of the three row shapes this app sees."""
    if row is None:
        return default
    try:
        return row[key]
    except (KeyError, IndexError, TypeError, ValueError):
        return default


def acting_branch_id():
    """The depot this sign-in cashes up, or None when it may reach none.

    The main profile and all-branch accounts act as their own primary branch
    (or the first depot when they have none), a multi-depot account acts as the
    depot it chose at sign-in, and a single-depot account is pinned to its own
    branch. The result is always inside what the session may already reach, so
    this can narrow a session but never widen one.
    """
    scope = session_branch_scope_ids()
    primary = session_primary_branch_id()
    if scope is None:
        if primary:
            return primary
        branches = branch_options()
        return branches[0]['id'] if branches else None
    if not scope:
        return None
    if primary in scope:
        return primary
    return scope[0]


def branch_name(branch_id):
    if not branch_id:
        return ''
    row = get_db().execute('SELECT name FROM branches WHERE id = ?', (branch_id,)).fetchone()
    return str(_value(row, 'name') or '')


def cash_branches():
    """Depots this session may cash up, as ``[{'id', 'name'}]``.

    Never widened by anything in the request: an all-branch viewer gets every
    active depot, an account with a branch grant gets exactly its own depots, and
    a depot-restricted account gets one (so its panel shows a fixed label rather
    than a chooser).
    """
    scope = session_branch_scope_ids()
    options = []
    for row in branch_options():
        branch_id = _value(row, 'id')
        try:
            branch_id = int(branch_id)
        except (TypeError, ValueError):
            continue
        if scope is not None and branch_id not in scope:
            continue
        options.append({'id': branch_id, 'name': str(_value(row, 'name') or '')})
    return options


def active_depot_ids():
    """Every **active** depot's id, straight from the branch table.

    Deliberately session-independent (ticket ABI-341953055). The combined
    "All branches" day report has to cover *every* active depot: a depot-scoped
    staff sign-in is what triggers the last submission of the day, so anything
    built off the session scope (``cash_branches()``) would produce a one-depot
    "All branches" report. Read-only; ids are ints and junk rows are skipped.
    """
    ids = []
    for row in branch_options():
        try:
            ids.append(int(_value(row, 'id')))
        except (TypeError, ValueError):
            continue
    return ids


def branch_for_request(requested=''):
    """The depot a cash-up action applies to.

    A requested id is honoured only when it is one of the depots this session may
    already reach, so a crafted posted ``branch`` can narrow a cash up but never
    widen one. Anything else falls back to the depot the
    sign-in is acting as, then to the first depot that is allowed.
    """
    allowed = [branch['id'] for branch in cash_branches()]
    if not allowed:
        return None
    text = str(requested or '').strip()
    if text.isdigit() and int(text) in allowed:
        return int(text)
    primary = acting_branch_id()
    if primary in allowed:
        return primary
    return allowed[0]


def panel_state(requested=''):
    """Everything the dashboard's cash panel needs to pick a depot.

    ``branches`` is the chooser's options (never more than the session may
    reach), ``branch_id``/``branch_name`` are the depot the panel is showing.
    """
    branch_id = branch_for_request(requested)
    return {
        'branches': cash_branches(),
        'branch_id': branch_id,
        'branch_name': branch_name(branch_id) or '',
    }


def _closing_before(day, branch_id):
    """(day, closing) of the last cashed-up day before ``day``, else (``''``, 0.0)."""
    if not branch_id:
        return '', 0.0
    row = get_db().execute(
        """SELECT business_day, counted_cash FROM cash_ups
        WHERE branch_id = ? AND business_day < ? AND counted_cash IS NOT NULL
        ORDER BY business_day DESC LIMIT 1""",
        (branch_id, day),
    ).fetchone()
    if row is None:
        return '', 0.0
    return str(_value(row, 'business_day') or ''), money(_value(row, 'counted_cash'))


def opening_cash(day, branch_id):
    """Opening cash for the day: the previous day's recorded closing cash."""
    return _closing_before(day, branch_id)[1]


def payment_received(day, branch_id, method):
    """Paid, non-deleted payments for one method/day/depot."""
    scope_sql, scope_params = order_branch_clause('o', branch_id=branch_id)
    row = get_db().execute(
        f"""SELECT COALESCE(SUM(pay.amount), 0) AS s
        FROM payments pay JOIN orders o ON o.id = pay.order_id
        WHERE pay.status = 'paid' AND COALESCE(pay.deleted_at, '') = ''
          AND LOWER(pay.method) = ?
          AND substr(COALESCE(NULLIF(pay.payment_date, ''), pay.created_at), 1, 10) = ?{scope_sql}""",
        [str(method or '').lower(), day, *scope_params],
    ).fetchone()
    from app.services.financial_receipts import receipt_totals
    held = receipt_totals('prepaid_fundings',branch_id,day,day).get(str(method or '').lower(),0)
    return money(held + float(_value(row, 's') or 0) +
                 legacy_payment_totals(day, branch_id).get(str(method or '').lower(), 0))


def cash_received(day, branch_id):
    """Cash payments received for the day, mirroring the dashboard cash card."""
    return payment_received(day, branch_id, 'cash')


def card_payment_received(day, branch_id):
    """Gross POS/card payments received for the day, before card refunds."""
    return payment_received(day, branch_id, 'card')


def card_received(day, branch_id):
    """Net POS/card takings for the day after card deposit refunds."""
    return money(card_payment_received(day, branch_id) - card_deposit_refunds(day, branch_id))


def deposit_refunds(day, branch_id, method):
    """Security-deposit refunds paid out by one method on this business day.

    Refunds are recorded on the order, not as negative payment rows. The date is
    the recorded payout timestamp, because that is when money left the till/POS.
    """
    scope_sql, scope_params = order_branch_clause('o', branch_id=branch_id)
    row = get_db().execute(
        f"""SELECT COALESCE(SUM(o.deposit_refund_amount), 0) AS s
        FROM orders o
        WHERE LOWER(COALESCE(o.deposit_process_method, '')) = ?
          AND COALESCE(o.deposit_refund_amount, 0) > 0
          AND substr(o.deposit_processed_at, 1, 10) = ?{scope_sql}""",
        [str(method or '').lower(), day, *scope_params],
    ).fetchone()
    return money(_value(row, 's'))


def card_deposit_refunds(day, branch_id):
    """Card security-deposit refunds paid out on this business day."""
    return deposit_refunds(day, branch_id, 'card')


def cash_deposit_refunds(day, branch_id):
    """Cash security-deposit refunds paid out on this business day.

    A cash refund physically leaves the drawer, so the expected closing cash must
    subtract it just like cash used and bank drops. The date follows the recorded
    deposit_processed_at timestamp because that is when the payout happened.
    """
    return deposit_refunds(day, branch_id, 'cash')


def _day_row(day, branch_id):
    if not branch_id:
        return None
    return get_db().execute(
        """SELECT id, opening_cash, counted_cash, counted_card, cash_up_notes,
        pos_cash_up_notes, notes, interaction_calls, interaction_whatsapp,
        interaction_emails, interaction_walk_in, interaction_notes, interaction_saved_at
        FROM cash_ups WHERE branch_id = ? AND business_day = ?""",
        (branch_id, day),
    ).fetchone()


def _used_lines(cash_up_id):
    if not cash_up_id:
        return []
    lines = []
    for row in get_db().execute(
        'SELECT id, amount, description, created_at FROM cash_used WHERE cash_up_id = ? ORDER BY id',
        (cash_up_id,),
    ).fetchall():
        lines.append({
            'id': int(_value(row, 'id') or 0),
            'amount': money(_value(row, 'amount')),
            'description': str(_value(row, 'description') or ''),
            'created_at': str(_value(row, 'created_at') or ''),
        })
    return lines


def _drop_lines(cash_up_id):
    """The cash dropped off at the bank for this day, as plain dicts.

    Amount-only by design: the client asked for "just the amount", so there is
    deliberately no description column to fill in.
    """
    if not cash_up_id:
        return []
    lines = []
    for row in get_db().execute(
        'SELECT id, amount, created_at FROM cash_bank_drops WHERE cash_up_id = ? ORDER BY id',
        (cash_up_id,),
    ).fetchall():
        lines.append({
            'id': int(_value(row, 'id') or 0),
            'amount': money(_value(row, 'amount')),
            'created_at': str(_value(row, 'created_at') or ''),
        })
    return lines


def _variance_text(variance, cashed_up, formatter=format_currency):
    if not cashed_up:
        return '—'
    if variance > 0.005:
        return f'+{formatter(abs(variance))}'
    if variance < -0.005:
        return f'-{formatter(abs(variance))}'
    return formatter(0)


def _variance_label(variance, cashed_up, formatter=format_currency):
    if not cashed_up:
        return 'Cash up to see the difference'
    if variance > 0.005:
        return f'Over by {formatter(abs(variance))}'
    if variance < -0.005:
        return f'Short by {formatter(abs(variance))}'
    return 'Balanced'


# Ticket ABI-341953249: a day report may not be submitted while a Cash up or POS
# Cashup is over or short and that panel's own Notes box is still empty. The
# client asked for one exact message per side and direction; the submit route
# flashes every applicable one and the dashboard shows them as a pop-up.
VARIANCE_NOTE_ERROR_POS_OVER = 'POS Cashup is over - write reason on notes'
VARIANCE_NOTE_ERROR_POS_SHORT = 'POS Cashup is short - write reason on notes'
VARIANCE_NOTE_ERROR_CASH_OVER = 'Cash up is over - write reason on notes'
VARIANCE_NOTE_ERROR_CASH_SHORT = 'Cash up is short - write reason on notes'

# The order the client listed the four messages in: POS over, POS short,
# Cash up over, Cash up short.
VARIANCE_NOTE_ERRORS = {
    ('pos', 'over'): VARIANCE_NOTE_ERROR_POS_OVER,
    ('pos', 'short'): VARIANCE_NOTE_ERROR_POS_SHORT,
    ('cash', 'over'): VARIANCE_NOTE_ERROR_CASH_OVER,
    ('cash', 'short'): VARIANCE_NOTE_ERROR_CASH_SHORT,
}
VARIANCE_NOTE_ERROR_ORDER = (
    ('pos', 'over'), ('pos', 'short'), ('cash', 'over'), ('cash', 'short'),
)

# Internal marker for the submit gate. It is never shown to a user (the route
# renders ``variance_note_errors()`` instead) and is filtered out of the human
# "complete these sections" list, so the existing section wording and ordering
# stay exactly as they were.
VARIANCE_NOTE_GATE = 'Cash up and POS Cashup reason notes'

# Same ±R0.005 tolerance the variance labels and ``_variance_text`` use, so a
# one-cent float rounding artefact still counts as balanced.
VARIANCE_TOLERANCE = 0.005


def _variance_note_required(cashed_up, variance, notes):
    """The over/short reason that is still missing for one side, as plain text.

    ``''`` when the side is not cashed up, is balanced within
    ``VARIANCE_TOLERANCE``, or already carries a note for its own panel. A
    whitespace-only note counts as no note. Otherwise ``'Short by R12.00'`` /
    ``'Over by R5.00'`` — the same wording as the variance label.
    """
    if not cashed_up or variance is None:
        return ''
    try:
        amount = float(variance)
    except (TypeError, ValueError):
        return ''
    if abs(amount) <= VARIANCE_TOLERANCE:
        return ''
    if str(notes or '').strip():
        return ''
    side = 'over' if amount > 0 else 'short'
    return f'{side} by {format_currency(abs(amount))}'


def _variance_note_gaps(summary):
    """Every side of one summary that is over/short with no note, labelled."""
    gaps = []
    for label, note_required in (
        ('Cash up', summary.get('cash_note_required') or ''),
        ('POS Cashup', summary.get('pos_note_required') or ''),
    ):
        if note_required:
            gaps.append(f'{label} ({note_required[0].upper()}{note_required[1:]})')
    return gaps



def _variance_direction(note_required):
    """``'over'`` / ``'short'`` for a ``_variance_note_required`` value, else ``''``."""
    text = str(note_required or '').strip().lower()
    if text.startswith('over'):
        return 'over'
    if text.startswith('short'):
        return 'short'
    return ''


def variance_note_errors(summary):
    """Every over/short reason still owed by one summary, in the client's order.

    Ticket ABI-341953249: one exact sentence per offending side, e.g.
    ``'POS Cashup is short - write reason on notes'``. ``[]`` when both sides are
    balanced, not cashed up, or already carry the reason in their own notes box.
    """
    summary = summary or {}
    errors = []
    for side, direction in VARIANCE_NOTE_ERROR_ORDER:
        if _variance_direction(summary.get(f'{side}_note_required')) != direction:
            continue
        errors.append(VARIANCE_NOTE_ERRORS[(side, direction)])
    return errors


def day_summary(day=None, branch_id=None):
    """Everything the dashboard's cash panel and the day report need.

    Plain values only — see the module docstring.
    """
    day = parse_business_day(day)
    if branch_id is None:
        branch_id = acting_branch_id()
    if branch_id is not None:
        try:
            branch_id = int(branch_id)
        except (TypeError, ValueError):
            branch_id = None

    day_row = _day_row(day, branch_id)
    cash_up_id = int(_value(day_row, 'id') or 0) if day_row is not None else 0
    counted = _value(day_row, 'counted_cash') if day_row is not None else None
    counted_card = _value(day_row, 'counted_card') if day_row is not None else None
    cashed_up = day_row is not None and counted is not None
    pos_cashed_up = day_row is not None and counted_card is not None
    counted_value = money(counted) if cashed_up else None
    counted_card_value = money(counted_card) if pos_cashed_up else None
    used_lines = _used_lines(cash_up_id)
    used_total = money(sum(line['amount'] for line in used_lines))
    drop_lines = _drop_lines(cash_up_id)
    drop_total = money(sum(line['amount'] for line in drop_lines))
    opening_from, opening = _closing_before(day, branch_id)
    received = cash_received(day, branch_id) if branch_id else 0.0
    card_total = card_received(day, branch_id) if branch_id else 0.0
    deposit_refund_total = cash_deposit_refunds(day, branch_id) if branch_id else 0.0
    # Cash banked, spent, or paid back as a deposit refund is no longer in the
    # drawer, so all three come off the expected figure.
    expected = money(opening + received - used_total - drop_total - deposit_refund_total)
    variance = None
    if cashed_up:
        variance = money(float(counted_value or 0) - expected)
    pos_variance = None
    if pos_cashed_up:
        pos_variance = money(float(counted_card_value or 0) - card_total)
    cash_up_notes = str(_value(day_row, 'cash_up_notes') or '') if day_row is not None else ''
    pos_cash_up_notes = str(_value(day_row, 'pos_cash_up_notes') or '') if day_row is not None else ''
    cash_note_required = _variance_note_required(cashed_up, variance, cash_up_notes)
    pos_note_required = _variance_note_required(pos_cashed_up, pos_variance, pos_cash_up_notes)
    summary = {
        'day': day,
        'branch_id': branch_id,
        'branch_name': branch_name(branch_id) or 'this depot',
        'opening': opening,
        'opening_from': opening_from,
        'cash_received': received,
        'card_received': card_total,
        'used_lines': used_lines,
        'used_count': len(used_lines),
        'used_total': used_total,
        'drop_lines': drop_lines,
        'drop_count': len(drop_lines),
        'drop_total': drop_total,
        'deposit_refund_total': deposit_refund_total,
        'counted': counted_value,
        'cashed_up': cashed_up,
        'expected': expected,
        'variance': variance,
        'variance_display': _variance_text(variance, cashed_up),
        'variance_label': _variance_label(variance, cashed_up),
        'counted_card': counted_card_value,
        'pos_cashed_up': pos_cashed_up,
        'expected_card': card_total,
        'pos_variance': pos_variance,
        'pos_variance_display': _variance_text(pos_variance, pos_cashed_up),
        'pos_variance_label': _variance_label(pos_variance, pos_cashed_up),
        'cash_up_notes': cash_up_notes,
        'pos_cash_up_notes': pos_cash_up_notes,
        # Ticket ABI-341953248: the over/short reason still owed on each side,
        # '' when that side is balanced or already explained in its own notes.
        'cash_note_required': cash_note_required,
        'pos_note_required': pos_note_required,
        'notes': str(_value(day_row, 'notes') or '') if day_row is not None else '',
        'interactions': {
            'calls': int(_value(day_row, 'interaction_calls', 0) or 0) if day_row is not None else 0,
            'whatsapp': int(_value(day_row, 'interaction_whatsapp', 0) or 0) if day_row is not None else 0,
            'emails': int(_value(day_row, 'interaction_emails', 0) or 0) if day_row is not None else 0,
            'walk_in': int(_value(day_row, 'interaction_walk_in', 0) or 0) if day_row is not None else 0,
            'notes': str(_value(day_row, 'interaction_notes') or '') if day_row is not None else '',
            'saved': bool(str(_value(day_row, 'interaction_saved_at') or '').strip()) if day_row is not None else False,
            'saved_at': str(_value(day_row, 'interaction_saved_at') or '') if day_row is not None else '',
        },
        'has_day_row': day_row is not None,
    }
    # Ticket ABI-341953248/249: the labels the day report submit gate flashes.
    summary['variance_note_gaps'] = _variance_note_gaps(summary)
    summary['variance_note_errors'] = variance_note_errors(summary)
    return summary


def aggregate_day_summary(day=None, branch_ids=None):
    """Read-only cash dashboard totals for every depot the session may see.

    Cash-up writes remain per depot. When the dashboard's top Branch filter is
    "All branches", this helper adds the same per-depot figures together but
    marks the result as non-writable so templates/routes do not offer a fake
    multi-depot save.

    ``branch_ids`` (ticket ABI-341953055) overrides *which* depots are summed:
    the automatic combined day report passes the full list of active depots, so
    it never depends on the (possibly depot-scoped) session that triggered it.
    Left out, the session scope is used exactly as before, so every existing
    caller - the dashboard's All branches panel and the combined download - is
    unchanged.
    """
    day = parse_business_day(day)
    if branch_ids is None:
        branches = cash_branches()
    else:
        branches = [{'id': int(branch_id), 'name': branch_name(branch_id)} for branch_id in branch_ids]
    summaries = [day_summary(day=day, branch_id=branch['id']) for branch in branches]
    used_lines = []
    drop_lines = []
    interaction_notes = []
    notes = []
    cash_up_notes = []
    pos_cash_up_notes = []
    counted_total = 0.0
    counted_count = 0
    counted_card_total = 0.0
    counted_card_count = 0
    for summary in summaries:
        for line in summary['used_lines']:
            item = dict(line)
            item['description'] = f"{summary['branch_name']}: {item['description']}"
            used_lines.append(item)
        for line in summary['drop_lines']:
            item = dict(line)
            item['branch_name'] = summary['branch_name']
            drop_lines.append(item)
        if summary.get('cashed_up'):
            counted_total += float(summary.get('counted') or 0)
            counted_count += 1
        if summary.get('pos_cashed_up'):
            counted_card_total += float(summary.get('counted_card') or 0)
            counted_card_count += 1
        if summary.get('notes'):
            notes.append(f"{summary['branch_name']}: {summary['notes']}")
        if summary.get('cash_up_notes'):
            cash_up_notes.append(f"{summary['branch_name']}: {summary['cash_up_notes']}")
        if summary.get('pos_cash_up_notes'):
            pos_cash_up_notes.append(f"{summary['branch_name']}: {summary['pos_cash_up_notes']}")
        if summary.get('interactions', {}).get('notes'):
            interaction_notes.append(f"{summary['branch_name']}: {summary['interactions']['notes']}")

    # Ticket ABI-341953248: an All branches view still has to name the depot whose
    # over/short has no reason written yet, so each depot's own gap is kept with
    # its branch name. The side flags are 'the first depot that owes one'.
    variance_note_gaps = []
    for summary in summaries:
        for gap in summary.get('variance_note_gaps') or []:
            variance_note_gaps.append(f"{summary['branch_name']}: {gap}")
    # Ticket ABI-341953249: the same four client messages, named per depot, so an
    # All branches view can never hide whose cash up still owes a reason.
    variance_note_errors = []
    for summary in summaries:
        for error in summary.get('variance_note_errors') or []:
            variance_note_errors.append(f"{summary['branch_name']}: {error}")
    cash_note_required = next(
        (summary['cash_note_required'] for summary in summaries
         if summary.get('cash_note_required')), '')
    pos_note_required = next(
        (summary['pos_note_required'] for summary in summaries
         if summary.get('pos_note_required')), '')

    opening = money(sum(summary['opening'] for summary in summaries))
    received = money(sum(summary['cash_received'] for summary in summaries))
    card_total = money(sum(summary.get('card_received', 0) for summary in summaries))
    used_total = money(sum(summary['used_total'] for summary in summaries))
    drop_total = money(sum(summary['drop_total'] for summary in summaries))
    deposit_refund_total = money(sum(summary.get('deposit_refund_total', 0) for summary in summaries))
    expected = money(opening + received - used_total - drop_total - deposit_refund_total)
    cashed_up = counted_count > 0
    counted_value = money(counted_total) if cashed_up else None
    variance = money(counted_total - expected) if cashed_up else None
    all_cashed_up = bool(summaries) and counted_count == len(summaries)
    if cashed_up and not all_cashed_up:
        variance_label = f"Partial: {counted_count} of {len(summaries)} depots cashed up"
    else:
        variance_label = _variance_label(variance, cashed_up)
    pos_cashed_up = counted_card_count > 0
    counted_card_value = money(counted_card_total) if pos_cashed_up else None
    pos_variance = money(counted_card_total - card_total) if pos_cashed_up else None
    all_pos_cashed_up = bool(summaries) and counted_card_count == len(summaries)
    if pos_cashed_up and not all_pos_cashed_up:
        pos_variance_label = f"Partial: {counted_card_count} of {len(summaries)} depots POS cashed up"
    else:
        pos_variance_label = _variance_label(pos_variance, pos_cashed_up)
    return {
        'day': day,
        'branch_id': None,
        'branch_name': 'All branches',
        'branch_count': len(branches),
        'aggregate': True,
        'writable': False,
        'opening': opening,
        'opening_from': 'summed per depot' if branches else '',
        'cash_received': received,
        'card_received': card_total,
        'used_lines': used_lines,
        'used_count': sum(summary['used_count'] for summary in summaries),
        'used_total': used_total,
        'drop_lines': drop_lines,
        'drop_count': sum(summary['drop_count'] for summary in summaries),
        'drop_total': drop_total,
        'deposit_refund_total': deposit_refund_total,
        'counted': counted_value,
        'cashed_up': cashed_up,
        'expected': expected,
        'variance': variance,
        'variance_display': _variance_text(variance, cashed_up),
        'variance_label': variance_label,
        'counted_card': counted_card_value,
        'pos_cashed_up': pos_cashed_up,
        'expected_card': card_total,
        'pos_variance': pos_variance,
        'pos_variance_display': _variance_text(pos_variance, pos_cashed_up),
        'pos_variance_label': pos_variance_label,
        'cash_up_notes': '\n'.join(cash_up_notes),
        'pos_cash_up_notes': '\n'.join(pos_cash_up_notes),
        # Ticket ABI-341953248: one entry per depot/side still owed a reason.
        'cash_note_required': cash_note_required,
        'pos_note_required': pos_note_required,
        'variance_note_gaps': variance_note_gaps,
        'variance_note_errors': variance_note_errors,
        'notes': '\n'.join(notes),
        'interactions': {
            'calls': sum(summary['interactions']['calls'] for summary in summaries),
            'whatsapp': sum(summary['interactions']['whatsapp'] for summary in summaries),
            'emails': sum(summary['interactions']['emails'] for summary in summaries),
            'walk_in': sum(summary['interactions']['walk_in'] for summary in summaries),
            'notes': '\n'.join(interaction_notes),
            'saved': bool(summaries) and all(summary['interactions'].get('saved') for summary in summaries),
            'saved_at': '',
        },
        'has_day_row': any(summary.get('has_day_row') for summary in summaries),
    }


def _ensure_day(day, branch_id, user_id=None):
    """The (depot, day) row id, creating it with an opening snapshot if needed.

    Creating the row up front is what lets cash-used lines and notes be captured
    before the drawer is counted — ``counted_cash`` stays NULL until the cash up.
    """
    db = get_db()
    existing = _day_row(day, branch_id)
    if existing is not None:
        return int(_value(existing, 'id') or 0)
    opening = opening_cash(day, branch_id)
    ts = now()
    db.execute(
        """INSERT INTO cash_ups (branch_id, business_day, opening_cash, counted_cash,
        cash_up_notes, pos_cash_up_notes, notes, interaction_calls, interaction_whatsapp,
        interaction_emails, interaction_walk_in, interaction_notes, interaction_saved_at,
        created_by, created_at, updated_at)
        VALUES (?, ?, ?, NULL, '', '', '', 0, 0, 0, 0, '', '', ?, ?, ?)""",
        (branch_id, day, opening, user_id, ts, ts),
    )
    db.commit()
    row = _day_row(day, branch_id)
    return int(_value(row, 'id') or 0)


def _parse_amount(value, message):
    text = str(value or '').replace(',', '').strip()
    try:
        amount = round(float(text), 2)
    except (TypeError, ValueError):
        raise ValueError(message)
    return amount


def save_cash_up(day, counted_cash, notes=None, branch_id=None, user_id=None, cash_up_notes=''):
    """Record the counted (closing) cash for the day — the actual cash up.

    Re-saving the same day updates the count and refreshes the opening snapshot
    from the previous day's closing cash, so entering yesterday's count late
    still leaves today's opening honest.

    Ticket ABI-341953127: the panel's own Notes box is stored in
    ``cash_up_notes`` and is deliberately separate from the End of day notes
    panel (``notes``). ``notes`` is written only when a caller passes it
    explicitly, so a normal cash up (the dashboard form) can never blank the
    day's end of day notes.
    """
    if branch_id is None:
        branch_id = acting_branch_id()
    if not branch_id:
        raise ValueError('No depot is available to cash up')
    day = parse_business_day(day)
    counted = _parse_amount(counted_cash, 'Enter the cash counted for the day')
    if counted < 0:
        raise ValueError('Counted cash cannot be negative')
    db = get_db()
    cash_up_id = _ensure_day(day, branch_id, user_id)
    values = (counted, opening_cash(day, branch_id), str(cash_up_notes or '').strip())
    if notes is None:
        db.execute(
            'UPDATE cash_ups SET counted_cash = ?, opening_cash = ?, cash_up_notes = ?, '
            'updated_at = ? WHERE id = ?',
            (*values, now(), cash_up_id),
        )
    else:
        db.execute(
            'UPDATE cash_ups SET counted_cash = ?, opening_cash = ?, cash_up_notes = ?, '
            'notes = ?, updated_at = ? WHERE id = ?',
            (*values, str(notes or '').strip(), now(), cash_up_id),
        )
    db.commit()
    return cash_up_id


def save_pos_cash_up(day, counted_card, branch_id=None, user_id=None, pos_cash_up_notes=''):
    """Record the net POS/card total, which can be negative after refunds.

    Ticket ABI-341953127: the POS panel's Notes box is stored in
    ``pos_cash_up_notes``, its own column, so it never overwrites the cash-up
    notes or the day's end of day notes.
    """
    if branch_id is None:
        branch_id = acting_branch_id()
    if not branch_id:
        raise ValueError('No depot is available to cash up POS')
    day = parse_business_day(day)
    message = 'Enter the POS card total counted for the day'
    counted = _parse_amount(counted_card, message)
    if not isfinite(counted):
        raise ValueError(message)
    db = get_db()
    cash_up_id = _ensure_day(day, branch_id, user_id)
    db.execute(
        'UPDATE cash_ups SET counted_card = ?, opening_cash = ?, pos_cash_up_notes = ?, '
        'updated_at = ? WHERE id = ?',
        (counted, opening_cash(day, branch_id), str(pos_cash_up_notes or '').strip(), now(), cash_up_id),
    )
    db.commit()
    return cash_up_id


def save_notes(day, notes, branch_id=None, user_id=None):
    """Save the end of day notes without touching the counted cash."""
    if branch_id is None:
        branch_id = acting_branch_id()
    if not branch_id:
        raise ValueError('No depot is available for end of day notes')
    day = parse_business_day(day)
    db = get_db()
    cash_up_id = _ensure_day(day, branch_id, user_id)
    db.execute(
        'UPDATE cash_ups SET notes = ?, opening_cash = ?, updated_at = ? WHERE id = ?',
        (str(notes or '').strip(), opening_cash(day, branch_id), now(), cash_up_id),
    )
    db.commit()
    return cash_up_id


def _parse_interaction_count(value, label):
    text = str(value or '0').strip()
    if text == '':
        return 0
    try:
        number = int(text)
    except (TypeError, ValueError):
        raise ValueError(f'{label} must be a whole number')
    if number < 0:
        raise ValueError(f'{label} cannot be negative')
    return number


def save_interactions(day, calls, whatsapp, emails, walk_in, notes='', branch_id=None, user_id=None):
    """Save the new-client interaction counts for one depot business day."""
    if branch_id is None:
        branch_id = acting_branch_id()
    if not branch_id:
        raise ValueError('No depot is available for client interactions')
    day = parse_business_day(day)
    values = {
        'calls': _parse_interaction_count(calls, 'Calls'),
        'whatsapp': _parse_interaction_count(whatsapp, 'WhatsApp'),
        'emails': _parse_interaction_count(emails, 'Emails'),
        'walk_in': _parse_interaction_count(walk_in, 'Walk-in'),
    }
    db = get_db()
    cash_up_id = _ensure_day(day, branch_id, user_id)
    timestamp = now()
    db.execute(
        """UPDATE cash_ups SET interaction_calls = ?, interaction_whatsapp = ?,
        interaction_emails = ?, interaction_walk_in = ?, interaction_notes = ?,
        interaction_saved_at = ?, opening_cash = ?, updated_at = ? WHERE id = ?""",
        (values['calls'], values['whatsapp'], values['emails'], values['walk_in'],
         str(notes or '').strip(), timestamp, opening_cash(day, branch_id), timestamp, cash_up_id),
    )
    db.commit()
    return cash_up_id


def add_cash_used(day, amount, description, branch_id=None, user_id=None):
    """Add one 'cash used' line, with the description of what it was for."""
    if branch_id is None:
        branch_id = acting_branch_id()
    if not branch_id:
        raise ValueError('No depot is available to record cash used')
    day = parse_business_day(day)
    value = _parse_amount(amount, 'Enter the amount of cash used')
    if value <= 0:
        raise ValueError('The amount of cash used must be more than zero')
    text = str(description or '').strip()
    if not text:
        raise ValueError('Describe what the cash was used for')
    db = get_db()
    cash_up_id = _ensure_day(day, branch_id, user_id)
    db.execute(
        'INSERT INTO cash_used (cash_up_id, amount, description, created_at) VALUES (?, ?, ?, ?)',
        (cash_up_id, value, text[:200], now()),
    )
    db.commit()
    return cash_up_id


def delete_cash_used(entry_id, branch_id=None):
    """Delete one cash-used line, refusing a line that belongs to another depot."""
    db = get_db()
    row = db.execute(
        """SELECT cu.id AS id, c.branch_id AS branch_id FROM cash_used cu
        JOIN cash_ups c ON c.id = cu.cash_up_id WHERE cu.id = ?""",
        (entry_id,),
    ).fetchone()
    if row is None:
        raise ValueError('Cash used line not found')
    owner = int(_value(row, 'branch_id') or 0)
    if branch_id is not None and owner != int(branch_id):
        # Same wording as "not found": never confirm another depot's records.
        raise ValueError('Cash used line not found')
    db.execute('DELETE FROM cash_used WHERE id = ?', (entry_id,))
    db.commit()
    return owner


def add_bank_drop(day, amount, branch_id=None, user_id=None):
    """Add one 'cash dropped off at the bank' line for the day.

    Amount only — the client asked for just the amount, so there is no
    description to capture. The line reduces the cash expected in the drawer.
    """
    if branch_id is None:
        branch_id = acting_branch_id()
    if not branch_id:
        raise ValueError('No depot is available to record a bank drop off')
    day = parse_business_day(day)
    value = _parse_amount(amount, 'Enter the amount dropped off at the bank')
    if value <= 0:
        raise ValueError('The amount dropped off at the bank must be more than zero')
    db = get_db()
    cash_up_id = _ensure_day(day, branch_id, user_id)
    db.execute(
        'INSERT INTO cash_bank_drops (cash_up_id, amount, created_at) VALUES (?, ?, ?)',
        (cash_up_id, value, now()),
    )
    db.commit()
    return cash_up_id


def delete_bank_drop(entry_id, branch_id=None):
    """Delete one bank drop-off line, refusing a line from another depot."""
    db = get_db()
    row = db.execute(
        """SELECT d.id AS id, c.branch_id AS branch_id FROM cash_bank_drops d
        JOIN cash_ups c ON c.id = d.cash_up_id WHERE d.id = ?""",
        (entry_id,),
    ).fetchone()
    if row is None:
        raise ValueError('Bank drop off line not found')
    owner = int(_value(row, 'branch_id') or 0)
    if branch_id is not None and owner != int(branch_id):
        # Same wording as "not found": never confirm another depot's records.
        raise ValueError('Bank drop off line not found')
    db.execute('DELETE FROM cash_bank_drops WHERE id = ?', (entry_id,))
    db.commit()
    return owner


def previous_day_notes(day, branch_id):
    """The most recent earlier day that has notes recorded, for one depot.

    Ticket ABI-341953042 ask 2: on a new day the staff still need the last day's
    notes in front of them instead of an empty box.  This returns the latest
    business day BEFORE ``day`` that carries end of day notes or new-client
    interaction notes, scoped to the depot being looked at, so nothing from
    another drawer is ever shown.  ``None`` when this depot has nothing earlier.

    Read-only: no write path, no permission change.
    """
    if not branch_id:
        return None
    row = get_db().execute(
        """SELECT business_day, notes, interaction_notes FROM cash_ups
        WHERE branch_id = ? AND business_day < ?
          AND (TRIM(COALESCE(notes, '')) <> '' OR TRIM(COALESCE(interaction_notes, '')) <> '')
        ORDER BY business_day DESC LIMIT 1""",
        (int(branch_id), str(day)),
    ).fetchone()
    if row is None:
        return None
    return {
        'branch_id': int(branch_id),
        'day': str(_value(row, 'business_day') or ''),
        'notes': str(_value(row, 'notes') or '').strip(),
        'interaction_notes': str(_value(row, 'interaction_notes') or '').strip(),
    }


def day_report(day=None, branch_id=None, aggregate=False, branch_ids=None, all_depots=False):
    """The day's dashboard figures plus its cash reconciliation.

    The dashboard metrics keep the dashboard's own branch scope (the session),
    while the cash half follows the cashing-up depot — which for a scoped
    account is the same depot, so the two halves agree.

    Ticket ABI-341953042: the report also carries the day's **spare wheel count**
    and any **trailer service and maintenance** logged for that day, so the
    download matches the dashboard panels for the same business day.

    Ticket ABI-341953048: ``aggregate=True`` builds the very same report from
    ``aggregate_day_summary`` instead of one depot — the combined performance
    numbers the dashboard's "All branches" view shows. It stays read-only (the
    spare wheel counts come back non-editable) and it is still bounded by the
    session: ``aggregate_day_summary`` walks ``cash_branches()``, so an account
    that may reach one depot gets exactly that depot's figures.

    Ticket ABI-341953055: ``branch_ids`` is the explicit depot list the automatic
    combined report passes (every active depot), so that send is decided by the
    day's submissions and never by whose session happened to trigger it, and
    ``all_depots`` runs the whole build inside ``access.all_depots_scope()`` so the
    dashboard cards, the spare wheel counts and the service lines are the whole
    business's too — the main profile's report, whoever triggered it.
    """
    from app.services.access import all_depots_scope
    from app.services.reports import dashboard_day_metrics
    from app.services.settings import get_company_settings
    from app.services import spare_wheels
    from app.services import trailer_service

    report = {}
    # Everything the report is made of sits inside the scope, the per-depot cash
    # half included: passing an explicit depot list decides WHICH depots are
    # summed, but each depot's own figures are still gathered through the shared
    # branch clauses, so from a depot-scoped sign-in every depot would otherwise
    # answer with that one depot's numbers - a combined report reading three
    # times one depot's takings. Inside the scope each explicit depot answers for
    # itself again.
    with all_depots_scope() if all_depots else nullcontext():
        if aggregate:
            summary = aggregate_day_summary(day=day, branch_ids=branch_ids)
        else:
            summary = day_summary(day=day, branch_id=branch_id)
        settings = get_company_settings() or {}
        report.update({
            'company': str(_value(settings, 'company_name') or ''),
            'generated_at': now(),
            'cash': summary,
            'metrics': dashboard_day_metrics(summary['day']),
        })
        # One depot = that depot's own counted wheels; no depot resolved = the
        # read-only sum across the depots this sign-in may already see, exactly
        # like the dashboard panel (``spare_wheels.spare_wheel_rows``).
        report['spare_wheels'] = spare_wheels.spare_wheel_rows(
            summary['day'], branch_id=summary['branch_id'], editable=bool(summary['branch_id']),
        )
        report['trailer_service'] = trailer_service.services_for_day(
            summary['day'], branch_id=summary['branch_id'],
        )
    return report


def missing_day_report_required_sections(report):
    """Required dashboard sections still missing before a depot day report submit.

    A zero is valid when the relevant section was explicitly saved.  The cash and
    POS sections already carry nullable counted fields; new-client interactions
    use ``interaction_saved_at`` so a created cash-up row with default zeroes does
    not pass as filled.  Spare-wheel rows use their existing ``counted`` marker,
    so an explicit zero count is accepted while a blank/unsaved box is not.
    """
    cash_summary = report.get('cash') or {}
    missing = []
    if not (cash_summary.get('interactions') or {}).get('saved'):
        missing.append('New client interactions')
    if not cash_summary.get('cashed_up'):
        missing.append('Cash up')
    if not cash_summary.get('pos_cashed_up'):
        missing.append('POS Cashup')
    # Ticket ABI-341953248: an over or short Cash up / POS Cashup must carry the
    # reason in that panel's own Notes box before the day report may be submitted.
    # The route renders ``variance_note_errors()`` for this entry (ticket
    # ABI-341953249); it is appended here so the existing section ordering above
    # is untouched.
    if cash_summary.get('variance_note_gaps'):
        missing.append(VARIANCE_NOTE_GATE)
    spare_rows = report.get('spare_wheels') or []
    if not spare_rows or any(not row.get('counted') for row in spare_rows):
        missing.append('Spare wheel count')
    return missing


def day_report_prepared_by():
    """``(name, role)`` for the "Prepared by" line of the combined report.

    The combined "All branches" report is the main profile's report, so it is
    signed by the owner account — never by whichever staff member happened to
    press the last depot's Submit button (ticket ABI-341953055). Read-only, and
    ``('', '')`` when the app has no owner row at all.
    """
    row = get_db().execute(
        "SELECT name, role FROM users WHERE role = 'owner' ORDER BY active DESC, id LIMIT 1"
    ).fetchone()
    if row is None:
        return '', ''
    return str(_value(row, 'name') or ''), str(_value(row, 'role') or 'owner')


def record_day_report_submission(day, branch_id, user_id=None):
    """Remember that one depot submitted its day report for ``day``.

    One row per depot per business day (``UNIQUE(branch_id, business_day)``), so
    a depot that submits twice, or retries after a failed send, still counts once.
    Returns True only when this call is what recorded the submission.
    """
    day = parse_business_day(day)
    if branch_id is None:
        return False
    try:
        branch_id = int(branch_id)
    except (TypeError, ValueError):
        return False
    db = get_db()
    existing = db.execute(
        'SELECT id FROM day_report_submissions WHERE branch_id = ? AND business_day = ?',
        (branch_id, day),
    ).fetchone()
    if existing is not None:
        return False
    db.execute(
        'INSERT INTO day_report_submissions (branch_id, business_day, user_id, sent_at) VALUES (?, ?, ?, ?)',
        (branch_id, day, user_id, now()),
    )
    db.commit()
    return True


def submitted_depot_ids(day):
    """The depot ids that have submitted their day report for ``day``."""
    day = parse_business_day(day)
    ids = set()
    for row in get_db().execute(
        'SELECT branch_id FROM day_report_submissions WHERE business_day = ?', (day,)
    ).fetchall():
        try:
            ids.add(int(_value(row, 'branch_id')))
        except (TypeError, ValueError):
            continue
    return ids


def missing_day_report_depots(day):
    """Active depots that have not submitted yet, in branch order.

    "Submitted" means the depot pressed Submit day report (ticket
    ABI-341953055), and only **active** depots are required — a depot the client
    has switched off can never block the day's combined report.
    """
    submitted = submitted_depot_ids(day)
    return [branch_id for branch_id in active_depot_ids() if branch_id not in submitted]


def all_branches_submitted(day):
    """Whether every active depot has submitted its day report for ``day``."""
    return bool(active_depot_ids()) and not missing_day_report_depots(day)


def day_report_sent(day):
    """``{'chat_id', 'sent_at'}`` when the combined report for ``day`` went out.

    ``None`` means it has not been delivered (yet), which is also what a *failed*
    send looks like — no marker is written on failure, so the retry sweep may try
    the same day again.
    """
    day = parse_business_day(day)
    row = get_db().execute(
        'SELECT chat_id, sent_at FROM day_report_sends WHERE business_day = ?', (day,)
    ).fetchone()
    if row is None:
        return None
    return {
        'chat_id': str(_value(row, 'chat_id') or ''),
        'sent_at': str(_value(row, 'sent_at') or ''),
    }


def record_day_report_send(day, chat_id=''):
    """Mark the day's combined report as delivered. Call only after a real send.

    Returns True when this call created the marker. The ``UNIQUE`` day column
    means a second call can never add a second row, and therefore a second send
    can never be triggered for the same business day.
    """
    day = parse_business_day(day)
    db = get_db()
    if db.execute('SELECT id FROM day_report_sends WHERE business_day = ?', (day,)).fetchone() is not None:
        return False
    db.execute(
        'INSERT INTO day_report_sends (business_day, sent_at, chat_id, ok) VALUES (?, ?, ?, 1)',
        (day, now(), str(chat_id or '')),
    )
    db.commit()
    return True


def day_report_rows(report, formatter=format_currency):
    """One source of truth for both the PDF and the CSV: (section, item, value)."""
    cash = report['cash']
    metrics = report['metrics']
    money_rows = [
        ('Dashboard', 'New orders for the day', str(metrics['orders'])),
        ('Dashboard', 'New customers for the day', str(metrics['customers'])),
        ('Dashboard', 'Revenue for the day', formatter(metrics['revenue'])),
        ('Dashboard', 'Total card payments', formatter(metrics['card_payments'])),
        ('Dashboard', 'Total cash payments', formatter(metrics['cash_payments'])),
        ('Dashboard', 'Total EFT payments', formatter(metrics['eft_payments'])),
        # Ticket ABI-341953066: "Other" money still has to appear in the day's
        # figures, or a payment recorded as Other would show in the revenue line
        # and in none of the method lines.
        ('Dashboard', 'Total other payments', formatter(metrics.get('other_payments', 0))),
        ('Dashboard', 'Reservations for the day', str(metrics['reservations'])),
        ('Dashboard', 'Reservation pick ups for the day', str(metrics['reservation_pickups'])),
        ('Dashboard', 'Total no. of trailers out', str(metrics['trailers_out'])),
        ('Dashboard', 'Total no. of trailers in', str(metrics['trailers_in'])),
    ]
    opening_item = 'Opening cash (previous day closing)'
    opening_value = formatter(cash['opening'])
    if cash['opening_from']:
        opening_value += f" (closed {cash['opening_from']})"
    cash_rows = [
        ('Cash up', opening_item, opening_value),
        ('Cash up', 'Cash received for the day', formatter(cash['cash_received'])),
        ('Cash up', 'Cash used for the day', formatter(cash['used_total'])),
        ('Cash up', 'Total dropped at the bank', formatter(cash['drop_total'])),
        ('Cash up', 'Cash deposit refunds paid out', formatter(cash.get('deposit_refund_total', 0))),
        ('Cash up', 'Expected cash in the drawer', formatter(cash['expected'])),
        (
            'Cash up',
            'Closing cash (counted)',
            formatter(cash['counted']) if cash['cashed_up'] else 'Not cashed up yet',
        ),
        (
            'Cash up',
            'Variance (counted - expected)',
            f"{cash['variance_display']} ({cash['variance_label']})" if cash['cashed_up'] else 'Not cashed up yet',
        ),
    ]
    pos_rows = [
        ('POS Cashup', 'Expected card total', formatter(cash.get('expected_card', 0))),
        (
            'POS Cashup',
            'POS/card counted',
            formatter(cash['counted_card']) if cash.get('pos_cashed_up') else 'Not POS cashed up yet',
        ),
        (
            'POS Cashup',
            'Variance (counted - expected)',
            f"{cash['pos_variance_display']} ({cash['pos_variance_label']})" if cash.get('pos_cashed_up') else 'Not POS cashed up yet',
        ),
    ]
    interactions = cash.get('interactions') or {}
    interaction_rows = [
        ('New client interactions', 'Calls', str(interactions.get('calls', 0) or 0)),
        ('New client interactions', 'WhatsApp', str(interactions.get('whatsapp', 0) or 0)),
        ('New client interactions', 'Emails', str(interactions.get('emails', 0) or 0)),
        ('New client interactions', 'Walk-in', str(interactions.get('walk_in', 0) or 0)),
        ('New client interactions', 'Notes', interactions.get('notes') or 'No interaction notes recorded'),
    ]
    rows = money_rows + cash_rows + pos_rows + interaction_rows
    for title, key in [('Cash up notes', 'cash_up_notes'),
                       ('POS Cashup notes', 'pos_cash_up_notes')]:
        if str(cash.get(key) or '').strip():
            rows.append((title, 'Notes', cash[key]))
    # Ticket ABI-341953042 ask 1/3: the spare wheel count and the day's trailer
    # service lines are part of the same day report, read from the same figures
    # the dashboard panels show for that business day.
    for entry in report.get('trailer_service') or []:
        item = str(entry.get('product_name') or 'Trailer')
        if entry.get('product_sku'):
            item = f"{item} · {entry['product_sku']}"
        rows.append(('Trailer service and maintenance', item, str(entry.get('label') or '')))
    for line in cash['used_lines']:
        rows.append(('Cash used', line['description'] or 'No description', formatter(line['amount'])))
    if not cash['used_lines']:
        rows.append(('Cash used', 'No cash used recorded', formatter(0)))
    # Amount-only lines: the timestamp is the only thing that tells two drop offs
    # on the same day apart, and it is what the dashboard panel shows too. It is
    # printed as the app prints every other date+time (YYYY-MM-DD  HH:MM) — the
    # stored ISO string's "T" has no place on a printed report or a CSV a depot
    # opens in Excel.
    for line in cash['drop_lines']:
        stamped = display_local_datetime(line['created_at']) if line['created_at'] else ''
        item = f'Dropped at the bank {stamped}'.strip()
        rows.append(('Cash drop off (to bank)', item, formatter(line['amount'])))
    if not cash['drop_lines']:
        rows.append(('Cash drop off (to bank)', 'No cash dropped at the bank', formatter(0)))
    for row in report.get('spare_wheels') or []:
        rows.append(('Spare wheel count', str(row.get('wheel_size') or ''), _spare_wheel_report_value(row)))
    notes = cash['notes'] or 'No end of day notes recorded'
    rows.append(('End of day notes', 'Notes', notes))
    return rows


def _spare_wheel_report_value(row):
    """One wheel size's report line: expected, counted and the difference.

    Reads ``spare_wheels.spare_wheel_rows()``' finished values, so the PDF, the
    CSV and the dashboard panel can never disagree about a count.
    """
    expected = int(row.get('expected') or 0)
    if not row.get('counted'):
        return f'Expected {expected} · Not counted yet'
    counted = int(row.get('actual') or 0)
    kind = str(row.get('kind') or 'none')
    if kind == 'ok':
        return f'Expected {expected} · Counted {counted} · matches'
    if kind == 'short':
        return f'Expected {expected} · Counted {counted} · {abs(int(row.get("variance") or 0))} short'
    return f'Expected {expected} · Counted {counted} · +{int(row.get("variance") or 0)} over'


def day_report_pdf_cards(report, user_name='', user_role=''):
    """The day report as the card sections the PDF draws.

    ``day_report_rows`` stays the one source of truth for every figure — this
    only regroups those rows into cards (the dashboard figures and the cash up)
    and panels (cash used, bank drop offs, end of day notes), so the PDF and the
    CSV export can never disagree about a number.

    Each list section carries every one of its lines plus the wording of the row
    that stands in for the lines that did not fit. The renderer knows how much of
    the single page is actually left and fills in the count, so a busy day states
    what it left out instead of dropping it silently.

    ``user_name``/``user_role`` come from the signed-in session and print in the
    header as "Prepared by: <name>" — the client asked for the report to say who
    ran the day.
    """
    cash = report['cash']
    grouped = {}
    for section, item, value in day_report_rows(report):
        grouped.setdefault(section, []).append((item, value))

    def cards_for(section_name):
        return [{'label': item, 'value': value} for item, value in grouped.get(section_name, [])]

    dashboard_cards = cards_for('Dashboard')
    cash_cards = cards_for('Cash up')
    pos_cards = cards_for('POS Cashup')
    # The variance is the figure a manager scans for, so it is the one card that
    # is allowed to change colour (green over/balanced, red short).
    tone = _variance_tone(cash)
    if tone:
        for card in cash_cards:
            if card['label'].startswith('Variance'):
                card['tone'] = tone
    pos_tone = _pos_variance_tone(cash)
    if pos_tone:
        for card in pos_cards:
            if card['label'].startswith('Variance'):
                card['tone'] = pos_tone

    notes_value = grouped.get('End of day notes', [('Notes', '')])[0][1]
    note_rows = [{'label': line} for line in ([line.strip() for line in str(notes_value).splitlines()] or [''])]

    prepared_by = str(user_name or '').strip()
    role_label = {'owner': 'Main profile', 'staff': 'Staff'}.get(str(user_role or '').strip())
    if prepared_by and role_label:
        prepared_by = f'{prepared_by} ({role_label})'

    sections = [
        {'kind': 'cards', 'title': 'Dashboard', 'cards': dashboard_cards},
        {'kind': 'cards', 'title': 'Cash up', 'cards': cash_cards},
        {'kind': 'cards', 'title': 'POS Cashup', 'cards': pos_cards},
    ]
    for title in ('Cash up notes', 'POS Cashup notes'):
        for _item, value in grouped.get(title, []):
            sections.append({
                'kind': 'list', 'title': title,
                'rows': [{'label': line} for line in str(value).splitlines()],
                'overflow': '... more notes in the CSV export',
            })
    interaction_values = cash.get('interactions') or {}
    # Ticket ABI-341953030: the interaction notes are free text, so they cannot
    # live in a fixed-height card — a card draws one ellipsised line (10.5pt
    # down to 7.0pt, then "..."). They print as a wrapping panel instead, the
    # same shape as End of day notes, and that panel sits with the interaction
    # cards rather than at the end of the report because it belongs to the block
    # the reader is looking at.
    interaction_notes = str(interaction_values.get('notes') or '').strip()
    interaction_cards = [card for card in cards_for('New client interactions')
                         if card.get('label') != 'Notes']
    if any(int(interaction_values.get(key, 0) or 0) for key in ('calls', 'whatsapp', 'emails', 'walk_in')) or interaction_notes:
        sections.append({'kind': 'cards', 'title': 'New client interactions', 'cards': interaction_cards})
    if interaction_notes:
        sections.append({
            'kind': 'list',
            'title': 'New client interaction notes',
            'rows': [{'label': line} for line in
                     ([line.strip() for line in interaction_notes.splitlines()] or [''])],
            'overflow': '... more notes in the CSV export',
        })
    # Ticket ABI-341953042: the day's trailer service / maintenance lines print
    # with the block they were captured in. Emitted only when the day has a line
    # - an empty panel is not a report section.
    service_rows = _pdf_list_rows(grouped.get('Trailer service and maintenance', []),
                                  'No trailer service or maintenance recorded')
    if grouped.get('Trailer service and maintenance'):
        sections.append({
            'kind': 'list',
            'title': 'Trailer service and maintenance',
            'rows': service_rows,
            'overflow': '... and {remaining} more service line(s) - see the CSV export',
        })
    sections.extend([
        {
            'kind': 'list',
            'title': 'Cash used',
            'rows': _pdf_list_rows(grouped.get('Cash used', []), 'No cash used recorded'),
            'overflow': '... and {remaining} more cash used line(s) - see the CSV export',
        },
        {
            'kind': 'list',
            'title': 'Cash drop off (to bank)',
            'rows': _pdf_list_rows(grouped.get('Cash drop off (to bank)', []), 'No cash dropped at the bank'),
            'overflow': '... and {remaining} more bank drop off line(s) - see the CSV export',
        },
    ])
    # Spare wheel count (ticket ABI-341953042 ask 1). Same five wheel sizes, same
    # figures and same order as the dashboard panel, printed between the cash
    # panels and the end of day notes - the panel order the client asked for in
    # ABI-341953036.
    spare_rows = grouped.get('Spare wheel count') or []
    sections.append({
        'kind': 'list',
        'title': 'Spare wheel count',
        'rows': _pdf_list_rows(spare_rows, 'No spare wheel sizes are set on the rental trailers'),
        'overflow': '... and {remaining} more wheel size(s) - see the CSV export',
    })
    sections.append({
        'kind': 'list',
        'title': 'End of day notes',
        'rows': note_rows,
        'overflow': '... more notes in the CSV export',
    })
    return {
        'meta': {
            'company': report['company'],
            'depot': cash['branch_name'],
            'day': cash['day'],
            'generated_at': report['generated_at'],
            'prepared_by': prepared_by,
        },
        # Section titles match the CSV export's own section names on purpose: the
        # two downloads are the same report, so they should read the same.
        'sections': sections,
    }


def _pdf_list_rows(rows, empty_label):
    """A list section's lines, or the one row that says nothing was recorded."""
    entries = [{'label': item, 'value': value} for item, value in rows if item != empty_label]
    return entries or [{'label': empty_label, 'value': ''}]


def _pos_variance_tone(cash):
    if not cash.get('pos_cashed_up'):
        return ''
    if cash.get('pos_variance', 0) < -0.005:
        return 'short'
    if cash.get('pos_variance', 0) > 0.005:
        return 'over'
    return 'balanced'


def _variance_tone(cash):
    """``short`` / ``over`` / ``balanced`` for the variance card, '' if open."""
    if not cash['cashed_up']:
        return ''
    if cash['variance'] < -0.005:
        return 'short'
    if cash['variance'] > 0.005:
        return 'over'
    return 'balanced'


def day_report_csv_rows(report):
    """(section, item, value) rows for the CSV export, uncapped."""
    # Keep the legacy CSV representation, not the human display grouping.
    def legacy_money(value):
        return f'R{float(value or 0):.2f}'

    raw = dict(report, cash=dict(report['cash']))
    for prefix, flag in (('', 'cashed_up'), ('pos_', 'pos_cashed_up')):
        variance = raw['cash'].get(prefix + 'variance', 0)
        counted = raw['cash'].get(flag, False)
        raw['cash'][prefix + 'variance_display'] = _variance_text(variance, counted, formatter=legacy_money)
        raw['cash'][prefix + 'variance_label'] = _variance_label(variance, counted, formatter=legacy_money)
    return [list(row) for row in day_report_rows(raw, formatter=legacy_money)]
