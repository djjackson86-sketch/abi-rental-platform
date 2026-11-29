"""Day-end cash up, cash used, end of day notes and the day report.

Ticket ABI-341952951. Five asks: an opening cash card taken from the previous
day's closing cash; an option for users to cash the drawer up; a cash used
section with a reason per line; end of day notes that show on the dashboard and
in the day report; and a downloadable day report.

The tests pin the *definitions* (opening = previous recorded closing for the same
depot, expected = opening + cash received - cash used, variance = counted -
expected) and the access rule (a branch-limited account sees and writes only its
own depot's drawer), because those are the parts that would quietly misreport
money if they drifted.

All fixtures use fixed dates so nothing depends on the wall clock.

The report downloads follow the dashboard's branch filter (ticket ABI-341953048),
so a report test that means one depot asks for that depot by name - no ``branch``
at all is the combined "All branches" report an unrestricted sign-in sees.
"""
import csv
import io
import os
import re
import tempfile

import pytest
from flask import session as flask_session

from app import create_app
from app.db import get_db
from app.services import cash, pdf_documents, spare_wheels
from app.services.access import create_additional_user

TODAY = cash.today_iso()
YESTERDAY = '2026-09-12'
FUTURE = '2030-01-01'

# Every text run the card report actually draws: (font, size, x, y, text).
# Parentheses inside a string are escaped in the PDF literal, so the pattern
# accepts an escaped pair rather than stopping at the first ")".
_TEXT_RUN = re.compile(r'/(F\d) ([\d.]+) Tf 1 0 0 1 ([\d.]+) ([\d.]+) Tm \(((?:[^()\\]|\\.)*)\) Tj')


def _unescape(value):
    return value.replace('\\(', '(').replace('\\)', ')').replace('\\\\', '\\')


def _runs(pdf_bytes):
    """(x, y, size, text) for every run drawn on the page, in draw order."""
    return [(float(x), float(y), float(size), _unescape(text))
            for _font, size, x, y, text in _TEXT_RUN.findall(pdf_bytes.decode('latin-1'))]


def _drawn_text(pdf_bytes):
    """The text actually drawn, so a card's label and value are read separately."""
    return [run[3] for run in _runs(pdf_bytes)]


def _runs_with_font(pdf_bytes):
    """(font, x, y, size, text) for every run.

    The report title block is measured with the same advance factors the
    renderer used, so the test needs the run's font as well as its x.
    """
    return [(font, float(x), float(y), float(size), _unescape(text))
            for font, size, x, y, text in _TEXT_RUN.findall(pdf_bytes.decode('latin-1'))]


def _card_values(pdf_bytes):
    """{label: value} as the cards draw them — a card's value sits 15pt below it.

    Positional on purpose: it reads what the renderer put on the page instead of
    assuming a label and its figure were concatenated into one string.
    """
    runs = _runs(pdf_bytes)
    values = {}
    for index, (x, y, _size, text) in enumerate(runs[:-1]):
        next_x, next_y, _next_size, next_text = runs[index + 1]
        if abs(next_x - x) < 0.01 and abs((y - next_y) - 15) < 0.01:
            values[text] = next_text
    return values


def _baselines(pdf_bytes):
    return [y for _x, y, _size, _text in _runs(pdf_bytes)]


@pytest.fixture()
def app():
    fd, path = tempfile.mkstemp(suffix='.db')
    os.close(fd)
    application = create_app({
        'TESTING': True,
        'DATABASE': path,
        'SECRET_KEY': 'test',
        'ADMIN_EMAIL': 'admin@abi.local',
        'ADMIN_PASSWORD': 'admin123',
    })
    yield application
    os.unlink(path)


@pytest.fixture()
def client(app):
    return app.test_client()


def login(client, name=None, password='admin123'):
    with client.application.app_context():
        if name is None:
            row = get_db().execute(
                "SELECT id FROM users WHERE role = 'owner' ORDER BY id LIMIT 1"
            ).fetchone()
        else:
            row = get_db().execute("SELECT id FROM users WHERE name = ?", (name,)).fetchone()
        user_id = row['id'] if row else None
    return client.post('/login', data={'user_id': str(user_id), 'password': password},
                       follow_redirects=True)


def _seed_payment(app, amount, method='cash', day=TODAY, branch_id=1, number='ORD-90001'):
    """One started order on ``branch_id`` with a single payment dated ``day``."""
    with app.app_context():
        db = get_db()
        db.execute(
            """INSERT INTO orders (order_number, booking_type, collect_branch_id, return_branch_id,
            status, payment_status, start_at, end_at, subtotal, tax_total, deposit_total, total,
            due_total, notes, created_at)
            VALUES (?, 'return', ?, ?, 'started', 'paid', ?, ?, 100, 15, 0, 115, 0, '', ?)""",
            (number, branch_id, branch_id, f'{day} 08:00', f'{day} 18:00', f'{day} 08:00'),
        )
        order_id = db.execute("SELECT id FROM orders WHERE order_number = ?", (number,)).fetchone()['id']
        db.execute(
            """INSERT INTO payments (order_id, amount, method, reference, status, payment_date,
            deleted_at, created_at) VALUES (?, ?, ?, '', 'paid', ?, '', ?)""",
            (order_id, amount, method, day, f'{day} 09:00'),
        )
        db.commit()
    return order_id




def _seed_deposit_refund(app, order_id, amount, method='card', day=TODAY):
    with app.app_context():
        db = get_db()
        db.execute(
            """UPDATE orders SET deposit_refund_amount = ?, deposit_process_method = ?,
            deposit_processed_at = ? WHERE id = ?""",
            (amount, method, f'{day}T14:30:00', order_id),
        )
        db.commit()


def _cash_rows(app):
    with app.app_context():
        return [dict(row) for row in get_db().execute('SELECT * FROM cash_ups').fetchall()]


def _used_rows(app):
    with app.app_context():
        return [dict(row) for row in get_db().execute('SELECT * FROM cash_used').fetchall()]


def _summary(app, day=TODAY, branch_id=1):
    with app.test_request_context('/dashboard'):
        flask_session['user_id'] = 1
        flask_session['user_role'] = 'owner'
        return cash.day_summary(day=day, branch_id=branch_id)


def test_day_report_shows_the_opening_cash_card_and_the_day_end_panel(client):
    login(client)
    body = client.get('/day-report').get_data(as_text=True)
    assert 'Opening cash' in body
    assert 'Cash up · All branches' in body
    # All-branch cash is a read-only total until a branch is selected, but the
    # combined day report is downloadable (ticket ABI-341953048).
    assert 'End of day notes' in body
    assert 'Select a branch in the top Branch filter to enter counted cash.' in body
    assert 'name="cash_branch"' not in body
    assert 'Submit day report' not in body
    assert 'Download day report (PDF)' in body
    assert 'branch=all' in body
    assert 'Not cashed up yet' in body


def test_day_report_places_cash_up_below_cash_drop_off(client):
    login(client)
    body = client.get('/day-report?branch=1').get_data(as_text=True)
    drop_panel_start = body.index('<h2>Cash drop off (to bank)</h2>')
    cash_up_panel_start = body.index('<h2>Cash up · Branch 1</h2>')
    assert drop_panel_start < cash_up_panel_start
    assert body.count('<h2>Cash up · Branch 1</h2>') == 1


def test_the_dashboard_no_longer_carries_the_day_end_panels(client):
    """Ticket ABI-341953339: the whole block moved to /day-report."""
    login(client)
    body = client.get('/dashboard?branch=1').get_data(as_text=True)
    for heading in ['<h2>Cash up', '<h2>POS Cashup', '<h2>Cash used</h2>',
                    '<h2>Cash drop off (to bank)</h2>', '<h2>New client interactions</h2>',
                    '<h2>Trailer service and maintenance</h2>', '<h2>Spare wheel count</h2>',
                    '<h2>End of day notes</h2>', '<h2>Day report actions</h2>']:
        assert heading not in body
    # ... but the link to the new page is right there, and the dashboard keeps its
    # own day metrics and Movement cards.
    assert 'href="/day-report"' in body
    assert 'Total orders' in body or 'Loading' in body
    assert 'Movement' in body

    day = client.get('/day-report?branch=1').get_data(as_text=True)
    for heading in ['<h2>Cash up', '<h2>POS Cashup', '<h2>Cash used</h2>',
                    '<h2>Cash drop off (to bank)</h2>', '<h2>New client interactions</h2>',
                    '<h2>Trailer service and maintenance</h2>', '<h2>Spare wheel count</h2>',
                    '<h2>End of day notes</h2>', '<h2>Day report actions</h2>']:
        assert heading in day


def test_day_report_removes_cash_up_explanation_for_all_users(client, app):
    login(client)
    body = client.get('/day-report').get_data(as_text=True)
    assert 'Cash up is tracked separately for each depot.' not in body
    assert 'Opening cash is the previous recorded closing cash for Branch 1.' not in body
    assert 'Expected cash = opening cash + cash received − cash used − cash dropped off at the bank.' not in body
    assert 'Variance = counted cash − expected cash.' not in body

    with app.app_context():
        create_additional_user('Depot Two Clerk', 'staff123', branch_id=2)
    login(client, name='Depot Two Clerk', password='staff123')
    staff_body = client.get('/day-report').get_data(as_text=True)
    assert 'Cash up is tracked separately for each depot.' not in staff_body
    assert 'Expected cash = opening cash + cash received − cash used − cash dropped off at the bank.' not in staff_body


def test_end_of_day_notes_have_their_own_panel(client):
    login(client)
    body = client.get('/day-report?branch=1').get_data(as_text=True)
    cash_up_start = body.index('<h2>Cash up · Branch 1</h2>')
    notes_start = body.index('<h2>End of day notes</h2>')
    next_section_after_cash_up = body.index('</section>', cash_up_start)
    assert cash_up_start < notes_start
    assert next_section_after_cash_up < notes_start
    notes_panel = body[notes_start:body.index('</section>', notes_start)]
    assert 'action="/cash-up/notes"' in notes_panel
    assert 'name="notes"' in notes_panel
    assert 'placeholder=' not in notes_panel
    assert '<textarea name="notes" rows="3">' in notes_panel
    assert '<button class="btn primary" type="submit">Save notes</button>' in notes_panel


def test_opening_cash_is_the_previous_days_closing_cash(client, app):
    login(client)
    client.post('/cash-up', data={'day': YESTERDAY, 'counted_cash': '1000.00'}, follow_redirects=True)
    summary = _summary(app, day=TODAY, branch_id=1)
    assert summary['opening'] == 1000.0
    assert summary['opening_from'] == YESTERDAY
    # A day before any closing still opens at zero, and another depot is separate.
    assert _summary(app, day=YESTERDAY, branch_id=1)['opening'] == 0.0
    assert _summary(app, day=TODAY, branch_id=2)['opening'] == 0.0
    # Yesterday's own count is stored, today's is still open.
    assert _summary(app, day=YESTERDAY, branch_id=1)['counted'] == 1000.0
    assert _summary(app, day=TODAY, branch_id=1)['cashed_up'] is False
    # The card itself follows the previous closing.
    body = client.get('/day-report?branch=1').get_data(as_text=True)
    assert 'Prev. closing 2026-09-12' in body
    assert 'R1 000.00' in body


def test_expected_cash_and_variance_arithmetic(client, app):
    _seed_payment(app, 500.0, method='cash', day=TODAY, branch_id=1)
    _seed_payment(app, 900.0, method='eft', day=TODAY, branch_id=1, number='ORD-90002')
    login(client)
    client.post('/cash-up/used', data={'day': '', 'amount': '150.50',
                                       'description': 'Diesel for the delivery bakkie'},
                follow_redirects=True)
    client.post('/cash-up', data={'day': '', 'counted_cash': '400.00'}, follow_redirects=True)
    summary = _summary(app)
    # opening 0 + cash 500 - used 150.50 = 349.50 expected; counted 400 -> +50.50
    assert summary['cash_received'] == 500.0, 'only cash payments count, not EFT'
    assert summary['used_total'] == 150.50
    assert summary['expected'] == 349.50
    assert summary['counted'] == 400.0
    assert summary['variance'] == 50.50
    assert summary['variance_display'] == '+R50.50'
    assert summary['variance_label'] == 'Over by R50.50'
    body = client.get('/day-report?branch=1').get_data(as_text=True)
    assert '+R50.50' in body and 'Over by R50.50' in body
    assert 'R349.50' in body and 'R500.00' in body and 'R150.50' in body


def test_card_cash_up_uses_card_payments_net_of_card_deposit_refunds(client, app):
    branch_one = _seed_payment(app, 500.0, method='card', day=TODAY, branch_id=1, number='ORD-CARD-1')
    branch_two = _seed_payment(app, 700.0, method='card', day=TODAY, branch_id=2, number='ORD-CARD-2')
    _seed_payment(app, 250.0, method='cash', day=TODAY, branch_id=1, number='ORD-CASH-1')
    _seed_payment(app, 900.0, method='eft', day=TODAY, branch_id=1, number='ORD-EFT-1')
    _seed_deposit_refund(app, branch_one, 125.0, method='card', day=TODAY)
    _seed_deposit_refund(app, branch_two, 50.0, method='card', day=TODAY)
    # Different method/day refunds must not reduce the card total.
    cash_refund = _seed_payment(app, 0.0, method='cash', day=TODAY, branch_id=1, number='ORD-CASH-REFUND')
    _seed_deposit_refund(app, cash_refund, 60.0, method='cash', day=TODAY)
    old_refund = _seed_payment(app, 10.0, method='card', day=YESTERDAY, branch_id=1, number='ORD-OLD-REFUND')
    _seed_deposit_refund(app, old_refund, 80.0, method='card', day=YESTERDAY)

    login(client)
    branch_one_summary = _summary(app, day=TODAY, branch_id=1)
    branch_two_summary = _summary(app, day=TODAY, branch_id=2)
    with app.test_request_context('/dashboard'):
        flask_session['user_id'] = 1
        flask_session['user_role'] = 'owner'
        all_summary = cash.aggregate_day_summary(day=TODAY, branch_ids=[1, 2])

    assert branch_one_summary['card_received'] == 375.0
    assert branch_one_summary['expected_card'] == 375.0
    assert branch_one_summary['cash_received'] == 250.0
    assert branch_one_summary['deposit_refund_total'] == 60.0
    assert branch_two_summary['card_received'] == 650.0
    assert branch_two_summary['expected_card'] == 650.0
    assert all_summary['card_received'] == 1025.0
    assert all_summary['expected_card'] == 1025.0
    assert all_summary['cash_received'] == 250.0


def test_a_short_drawer_is_reported_as_short(client, app):
    _seed_payment(app, 100.0, method='cash', day=TODAY, branch_id=1)
    login(client)
    client.post('/cash-up', data={'day': '', 'counted_cash': '90.00'}, follow_redirects=True)
    summary = _summary(app)
    assert summary['expected'] == 100.0
    assert summary['variance'] == -10.0
    assert summary['variance_display'] == '-R10.00'
    assert summary['variance_label'] == 'Short by R10.00'
    assert 'Short by R10.00' in client.get('/day-report?branch=1').get_data(as_text=True)


def test_cash_up_is_one_row_per_depot_per_day(client, app):
    login(client)
    client.post('/cash-up', data={'day': '', 'counted_cash': '100.00'}, follow_redirects=True)
    client.post('/cash-up', data={'day': '', 'counted_cash': '125.50'}, follow_redirects=True)
    rows = _cash_rows(app)
    assert len(rows) == 1, 're-saving the same day must update, not duplicate'
    assert rows[0]['counted_cash'] == 125.5
    assert rows[0]['branch_id'] == 1


def test_cash_up_rejects_junk_and_negative_counts(client, app):
    login(client)
    body = client.post('/cash-up', data={'day': '', 'counted_cash': 'not money'},
                       follow_redirects=True).get_data(as_text=True)
    assert 'Enter the cash counted for the day' in body
    body = client.post('/cash-up', data={'day': '', 'counted_cash': '-5'},
                       follow_redirects=True).get_data(as_text=True)
    assert 'Counted cash cannot be negative' in body
    assert _cash_rows(app) == []


def test_a_future_day_cannot_be_cashed_up(client, app):
    login(client)
    body = client.post('/cash-up', data={'day': FUTURE, 'counted_cash': '10'},
                       follow_redirects=True).get_data(as_text=True)
    assert 'Cash up today or a past day only' in body
    assert _cash_rows(app) == []


def test_a_junk_day_falls_back_to_today_instead_of_erroring(client):
    login(client)
    page = client.get('/cash-up/report.pdf?day=abc')
    assert page.status_code == 200
    assert page.data.startswith(b'%PDF-')
    assert cash.parse_business_day('abc') == TODAY
    assert cash.parse_business_day('') == TODAY
    assert cash.parse_business_day(YESTERDAY) == YESTERDAY


def test_cash_used_needs_a_reason_and_a_positive_amount(client, app):
    login(client)
    body = client.post('/cash-up/used', data={'day': '', 'amount': '50', 'description': '  '},
                       follow_redirects=True).get_data(as_text=True)
    assert 'Describe what the cash was used for' in body
    body = client.post('/cash-up/used', data={'day': '', 'amount': '0', 'description': 'Diesel'},
                       follow_redirects=True).get_data(as_text=True)
    assert 'The amount of cash used must be more than zero' in body
    body = client.post('/cash-up/used', data={'day': '', 'amount': 'x', 'description': 'Diesel'},
                       follow_redirects=True).get_data(as_text=True)
    assert 'Enter the amount of cash used' in body
    assert _used_rows(app) == []


def test_cash_used_lines_can_be_added_and_removed(client, app):
    login(client)
    client.post('/cash-up/used', data={'day': '', 'amount': '150.50', 'description': 'Diesel'},
                follow_redirects=True)
    client.post('/cash-up/used', data={'day': '', 'amount': '49.50', 'description': 'Cleaning supplies'},
                follow_redirects=True)
    body = client.get('/day-report?branch=1').get_data(as_text=True)
    assert 'Diesel' in body and 'Cleaning supplies' in body
    assert 'R200.00' in body, 'the two lines total R200.00'
    entry_id = _used_rows(app)[0]['id']
    client.post(f'/cash-up/used/{entry_id}/delete', data={'day': ''}, follow_redirects=True)
    remaining = _used_rows(app)
    assert [row['description'] for row in remaining] == ['Cleaning supplies']
    body = client.get('/day-report?branch=1').get_data(as_text=True)
    assert '>Cleaning supplies<' in body
    assert '>Diesel<' not in body, 'the removed line is gone from the panel'


def test_new_client_interactions_render_defaults_save_and_reach_reports(client, app):
    login(client)
    body = client.get('/day-report?branch=1').get_data(as_text=True)
    assert 'New client interactions' in body
    assert body.count('<h2>New client interactions</h2>') == 1
    for expected in [
        'name="interaction_calls" value="" placeholder="0"',
        'name="interaction_whatsapp" value="" placeholder="0"',
        'name="interaction_emails" value="" placeholder="0"',
        'name="interaction_walk_in" value="" placeholder="0"',
        'Notes for new client interactions',
    ]:
        assert expected in body

    body = client.post('/cash-up/interactions', data={
        'day': '',
        'branch': '1',
        'next': '/day-report?branch=1',
        'interaction_calls': '4',
        'interaction_whatsapp': '3',
        'interaction_emails': '2',
        'interaction_walk_in': '1',
        'interaction_notes': 'Two quote follow-ups needed.',
    }, follow_redirects=True).get_data(as_text=True)
    assert 'New client interactions saved' in body
    assert 'name="interaction_calls" value="" placeholder="0"' in body
    assert 'name="interaction_whatsapp" value="" placeholder="0"' in body
    assert 'name="interaction_emails" value="" placeholder="0"' in body
    assert 'name="interaction_walk_in" value="" placeholder="0"' in body
    assert 'Two quote follow-ups needed.' in body

    summary = _summary(app)
    assert summary['interactions']['calls'] == 4
    assert summary['interactions']['whatsapp'] == 3
    assert summary['interactions']['emails'] == 2
    assert summary['interactions']['walk_in'] == 1
    assert summary['interactions']['notes'] == 'Two quote follow-ups needed.'
    assert summary['interactions']['saved'] is True
    assert summary['interactions']['saved_at']
    csv_body = client.get('/cash-up/export.csv?branch=1').get_data(as_text=True)
    for expected in [
        'New client interactions,Calls,4',
        'New client interactions,WhatsApp,3',
        'New client interactions,Emails,2',
        'New client interactions,Walk-in,1',
        'New client interactions,Notes,Two quote follow-ups needed.',
    ]:
        assert expected in csv_body
    drawn = _drawn_text(client.get('/cash-up/report.pdf?branch=1').data)
    # Ticket ABI-341953030: the free-text note no longer sits in a fixed-height
    # card, so the block now reads as the four count cards plus a wrapping panel.
    for expected in ['NEW CLIENT INTERACTIONS', 'Calls', '4', 'WhatsApp', '3',
                     'Emails', '2', 'Walk-in', '1', 'NEW CLIENT INTERACTION NOTES',
                     'Two quote follow-ups needed.']:
        assert expected in drawn


def _panel_lines(pdf_bytes, title):
    """The row text drawn under a list panel heading, as the reader sees it.

    Every 9pt run at the list row indent between ``title`` and the next heading,
    joined back with single spaces. Reading the drawn runs (rather than the
    section dict) is what makes a cut word detectable.
    """
    runs = _runs(pdf_bytes)
    matches = [index for index, run in enumerate(runs) if run[3] == title]
    assert matches, f'{title} is not drawn on the report'
    start = matches[0]
    row_x = pdf_documents.REPORT_LEFT + pdf_documents.REPORT_LIST_ROW_PAD
    lines = []
    for x, _y, size, text in runs[start + 1:]:
        if size == 9.0 and abs(x - row_x) < 0.01:
            lines.append(text)
            continue
        break
    return lines


# Ticket ABI-341953030: a real note, well past what a single card line can hold.
LONG_INTERACTION_NOTE = (
    'Spoke to the client about the 4x8 trailer availability for the long weekend and confirmed '
    'the deposit will be paid by EFT on Thursday morning before collection at 08:00. '
    'They also asked whether the spare wheel and the ratchet set can be included in the hire, '
    'which the branch manager approved at no extra cost because they are repeat customers. '
    'Follow-up needed: send the quote, confirm the tow bar size, and arrange delivery to their '
    'premises in Roodepoort if the paperwork is signed before Friday noon.'
)


def test_a_long_interaction_note_is_drawn_in_full_and_never_cut(client, app):
    """The notes card ellipsised the free text; the panel must print every word."""
    assert len(LONG_INTERACTION_NOTE) > 400
    login(client)
    body = client.post('/cash-up/interactions', data={
        'day': '', 'branch': '1',
        'interaction_calls': '4', 'interaction_whatsapp': '3',
        'interaction_emails': '2', 'interaction_walk_in': '1',
        'interaction_notes': LONG_INTERACTION_NOTE,
    }, follow_redirects=True).get_data(as_text=True)
    assert 'New client interactions saved' in body

    blob = client.get('/cash-up/report.pdf?branch=1').data
    text = blob.decode('latin-1')
    drawn = _drawn_text(blob)
    lines = _panel_lines(blob, 'NEW CLIENT INTERACTION NOTES')
    assert len(lines) > 1, lines
    assert ' '.join(lines) == LONG_INTERACTION_NOTE
    assert '...' not in text, 'nothing on the report may be ellipsised'
    # The panel belongs to the interaction block, above the cash panels.
    assert (drawn.index('NEW CLIENT INTERACTIONS')
            < drawn.index('NEW CLIENT INTERACTION NOTES')
            < drawn.index('CASH USED'))
    # Nothing is drawn outside the printable band, on either page.
    baselines = _baselines(blob)
    assert min(y for y in baselines if y != pdf_documents.REPORT_FOOTER_Y) >= pdf_documents.REPORT_BOTTOM
    # The CSV export was never the surface that cut the words, so it is unchanged
    # (read as CSV — a long note with a comma in it is quoted, not mangled).
    csv_body = client.get('/cash-up/export.csv?branch=1').get_data(as_text=True)
    assert ['New client interactions', 'Notes', LONG_INTERACTION_NOTE] in list(csv.reader(io.StringIO(csv_body)))


def test_a_notes_only_interaction_day_still_renders_its_panel(client, app):
    """No calls, WhatsApp, emails or walk-ins recorded — the note alone must print."""
    login(client)
    client.post('/cash-up/interactions', data={
        'day': '', 'branch': '1',
        'interaction_calls': '0', 'interaction_whatsapp': '0',
        'interaction_emails': '0', 'interaction_walk_in': '0',
        'interaction_notes': LONG_INTERACTION_NOTE,
    }, follow_redirects=True)
    blob = client.get('/cash-up/report.pdf?branch=1').data
    drawn = _drawn_text(blob)
    assert 'NEW CLIENT INTERACTIONS' in drawn
    assert 'NEW CLIENT INTERACTION NOTES' in drawn
    assert ' '.join(_panel_lines(blob, 'NEW CLIENT INTERACTION NOTES')) == LONG_INTERACTION_NOTE
    assert '...' not in blob.decode('latin-1')
    cards = _card_values(blob)
    assert [cards.get(key) for key in ('Calls', 'WhatsApp', 'Emails', 'Walk-in')] == ['0', '0', '0', '0']


def test_a_short_interaction_note_renders_its_panel_in_full(client, app):
    """A short note gains a one-row panel; nothing about it is cut or dropped.

    Ticket ABI-341953042 added the spare wheel count section to the day report,
    so a day that used to fill exactly one page now runs onto a second one - the
    report flows rather than clipping (ABI-341953024), and the interaction panel
    is still drawn whole, in position, with its counts card untouched.
    """
    login(client)
    client.post('/cash-up/interactions', data={
        'day': '', 'branch': '1',
        'interaction_calls': '4', 'interaction_whatsapp': '3',
        'interaction_emails': '2', 'interaction_walk_in': '1',
        'interaction_notes': 'Two quote follow-ups needed.',
    }, follow_redirects=True)
    blob = client.get('/cash-up/report.pdf?branch=1').data
    drawn = _drawn_text(blob)
    assert blob.decode('latin-1').count('/Type /Page ') == 2
    assert _panel_lines(blob, 'NEW CLIENT INTERACTION NOTES') == ['Two quote follow-ups needed.']
    # The panel sits inside the interaction block, above every later panel.
    assert drawn.index('NEW CLIENT INTERACTIONS') < drawn.index('NEW CLIENT INTERACTION NOTES')
    for expected in ['CASH USED', 'CASH DROP OFF (TO BANK)', 'SPARE WHEEL COUNT', 'END OF DAY NOTES']:
        assert expected in drawn, expected
        assert drawn.index('NEW CLIENT INTERACTION NOTES') < drawn.index(expected)


def test_a_day_without_interaction_notes_keeps_the_counts_only_report(client, app):
    """The old fifth "Notes" card is gone; the four counts and the page are not."""
    login(client)
    client.post('/cash-up/interactions', data={
        'day': '', 'branch': '1',
        'interaction_calls': '4', 'interaction_whatsapp': '3',
        'interaction_emails': '2', 'interaction_walk_in': '1',
        'interaction_notes': '',
    }, follow_redirects=True)
    blob = client.get('/cash-up/report.pdf?branch=1').data
    drawn = _drawn_text(blob)
    assert 'NEW CLIENT INTERACTIONS' in drawn
    assert 'NEW CLIENT INTERACTION NOTES' not in drawn
    assert 'No interaction notes recorded' not in drawn
    cards = _card_values(blob)
    assert 'Notes' not in cards
    assert [cards.get(key) for key in ('Calls', 'WhatsApp', 'Emails', 'Walk-in')] == ['4', '3', '2', '1']
    # Two pages since ABI-341953042 added the spare wheel count section; the
    # counts-only interaction cards themselves are unchanged and uncut.
    assert blob.decode('latin-1').count('/Type /Page ') == 2


def test_new_client_interactions_reject_junk_and_negative_counts(client, app):
    login(client)
    body = client.post('/cash-up/interactions', data={
        'day': '', 'interaction_calls': '-1', 'interaction_whatsapp': '0',
        'interaction_emails': '0', 'interaction_walk_in': '0',
    }, follow_redirects=True).get_data(as_text=True)
    assert 'Calls cannot be negative' in body
    body = client.post('/cash-up/interactions', data={
        'day': '', 'interaction_calls': '1', 'interaction_whatsapp': 'many',
        'interaction_emails': '0', 'interaction_walk_in': '0',
    }, follow_redirects=True).get_data(as_text=True)
    assert 'WhatsApp must be a whole number' in body
    assert _cash_rows(app) == [], 'a refused interaction form must not open the day row'


def test_new_client_interactions_are_scoped_to_the_acting_depot(client, app):
    login(client)
    client.post('/cash-up/interactions', data={
        'day': '', 'branch': '1', 'interaction_calls': '9',
        'interaction_whatsapp': '0', 'interaction_emails': '0', 'interaction_walk_in': '0',
    }, follow_redirects=True)
    with app.app_context():
        create_additional_user('Depot Two Clerk', 'staff123', branch_id=2)
    login(client, name='Depot Two Clerk', password='staff123')
    body = client.post('/cash-up/interactions', data={
        'day': '', 'branch': '1', 'next': '/day-report?branch=2', 'interaction_calls': '2',
        'interaction_whatsapp': '1', 'interaction_emails': '1', 'interaction_walk_in': '1',
        'interaction_notes': 'Depot two own walk-in.',
    }, follow_redirects=True).get_data(as_text=True)
    assert 'Cash up · Branch 2' in body
    rows = {row['branch_id']: row for row in _cash_rows(app)}
    assert rows[1]['interaction_calls'] == 9
    assert rows[2]['interaction_calls'] == 2
    assert rows[2]['interaction_whatsapp'] == 1
    assert rows[2]['interaction_emails'] == 1
    assert rows[2]['interaction_walk_in'] == 1
    assert rows[2]['interaction_notes'] == 'Depot two own walk-in.'


def test_end_of_day_notes_save_without_a_cash_up_and_reach_the_report(client, app):
    login(client)
    client.post('/cash-up/notes', data={'day': '', 'notes': 'Two tyres booked for Monday.'},
                follow_redirects=True)
    summary = _summary(app)
    assert summary['notes'] == 'Two tyres booked for Monday.'
    assert summary['cashed_up'] is False
    body = client.get('/day-report').get_data(as_text=True)
    assert 'Two tyres booked for Monday.' in body
    assert 'Two tyres booked for Monday.' in client.get('/cash-up/export.csv?branch=1').get_data(as_text=True)
    assert b'Two tyres booked for Monday.' in client.get('/cash-up/report.pdf?branch=1').data


def test_another_depots_cash_used_line_cannot_be_deleted(client, app):
    login(client)  # owner (all depots) adds a line against depot 1
    client.post('/cash-up/used', data={'day': '', 'amount': '20', 'description': 'Depot 1 line'},
                follow_redirects=True)
    entry_id = _used_rows(app)[0]['id']
    with app.app_context():
        create_additional_user('Depot Two Clerk', 'staff123', branch_id=2)
    login(client, name='Depot Two Clerk', password='staff123')
    body = client.post(f'/cash-up/used/{entry_id}/delete', data={'day': ''},
                       follow_redirects=True).get_data(as_text=True)
    assert 'Cash used line not found' in body
    assert len(_used_rows(app)) == 1, "another depot's line must survive a crafted delete"


def test_a_branch_limited_account_cashes_its_own_drawer_only(client, app):
    login(client)
    client.post('/cash-up', data={'day': YESTERDAY, 'counted_cash': '1000.00'}, follow_redirects=True)
    client.post('/cash-up/notes', data={'day': YESTERDAY, 'notes': 'Depot one overnight note.'},
                follow_redirects=True)
    _seed_payment(app, 500.0, method='cash', day=TODAY, branch_id=1)
    _seed_payment(app, 700.0, method='cash', day=TODAY, branch_id=2, number='ORD-90003')
    with app.app_context():
        create_additional_user('Depot Two Clerk', 'staff123', branch_id=2)

    login(client, name='Depot Two Clerk', password='staff123')
    body = client.get('/day-report').get_data(as_text=True)
    assert 'Cash up · Branch 2' in body
    # Depot 1's closing, notes and cash payments are invisible to depot 2.
    assert 'Depot one overnight note.' not in body
    assert 'Prev. closing 2026-09-12' not in body
    assert 'R500.00' not in body
    assert 'R700.00' in body, 'their own cash payment is the one counted'
    summary = _summary(app, branch_id=2)
    with app.test_request_context('/dashboard'):
        flask_session['user_id'] = 4
        flask_session['user_role'] = 'staff'
        flask_session['branch_id'] = 2
        flask_session['can_view_all_branches'] = 0
        flask_session['branch_ids'] = []
        assert cash.acting_branch_id() == 2

    # A staff cash up lands on their own depot and never on depot 1.
    client.post('/cash-up', data={'day': '', 'counted_cash': '699.00'}, follow_redirects=True)
    rows = {row['branch_id']: row for row in _cash_rows(app)}
    assert rows[2]['counted_cash'] == 699.0
    assert rows[1]['counted_cash'] == 1000.0, 'depot 1 keeps its own count'
    assert summary['branch_name'] == 'Branch 2'


def _drop_rows(app):
    with app.app_context():
        return [dict(row) for row in get_db().execute('SELECT * FROM cash_bank_drops').fetchall()]


def test_a_bank_drop_reduces_the_cash_expected_in_the_drawer(client, app):
    """Ticket ABI-341952952 item 1: cash going to the bank comes off the drawer."""
    _seed_payment(app, 500.0, method='cash', day=TODAY, branch_id=1)
    login(client)
    body = client.post('/cash-up/bank', data={'day': '', 'amount': '200', 'next': '/day-report'},
                       follow_redirects=True).get_data(as_text=True)
    assert 'Bank drop off added' in body
    summary = _summary(app)
    # opening 0 + cash 500 - used 0 - banked 200 = 300 expected.
    assert summary['drop_total'] == 200.0
    assert summary['drop_count'] == 1
    assert summary['expected'] == 300.0
    # The panel shows the section, the line and its total.
    assert 'Cash drop off (to bank)' in body
    assert 'Dropped off at the bank' in body
    assert 'Total dropped at the bank' in body

    # Cash the drawer up at the reduced figure: it balances, which is the point.
    client.post('/cash-up', data={'day': '', 'counted_cash': '300.00'}, follow_redirects=True)
    summary = _summary(app)
    assert summary['variance'] == 0.0
    assert summary['variance_label'] == 'Balanced'

    # Both downloads state what went to the bank, and the arithmetic on screen does too.
    csv_body = client.get('/cash-up/export.csv?branch=1').get_data(as_text=True)
    assert 'Total dropped at the bank,R200.00' in csv_body
    assert 'Expected cash in the drawer,R300.00' in csv_body
    assert 'Cash drop off (to bank),Dropped at the bank' in csv_body
    blob = client.get('/cash-up/report.pdf?branch=1').data
    assert 'CASH DROP OFF \\(TO BANK\\)' in blob.decode('latin-1')
    # The cards draw the label and its figure separately, so read them as drawn.
    cards = _card_values(blob)
    assert cards['Expected cash in the drawer'] == 'R300.00'
    assert cards['Total dropped at the bank'] == 'R200.00'


def test_a_bank_drop_needs_a_positive_amount(client, app):
    login(client)
    body = client.post('/cash-up/bank', data={'day': '', 'amount': 'x'},
                       follow_redirects=True).get_data(as_text=True)
    assert 'Enter the amount dropped off at the bank' in body
    for value in ('0', '-20'):
        body = client.post('/cash-up/bank', data={'day': '', 'amount': value},
                           follow_redirects=True).get_data(as_text=True)
        assert 'The amount dropped off at the bank must be more than zero' in body
    assert _drop_rows(app) == []
    assert _cash_rows(app) == [], 'a refused amount must not even open the day'


def test_bank_drop_lines_can_be_added_and_removed(client, app):
    login(client)
    client.post('/cash-up/bank', data={'day': '', 'amount': '300'}, follow_redirects=True)
    body = client.post('/cash-up/bank', data={'day': '', 'amount': '150.50', 'next': '/day-report'},
                       follow_redirects=True).get_data(as_text=True)
    assert '2 lines' in body
    assert 'R450.50' in body, 'the two lines total R450.50'
    assert _summary(app)['expected'] == -450.5, 'nothing received, so the drawer is short by what left it'

    entry_id = _drop_rows(app)[0]['id']
    client.post(f'/cash-up/bank/{entry_id}/delete', data={'day': ''}, follow_redirects=True)
    remaining = _drop_rows(app)
    assert [row['amount'] for row in remaining] == [150.5]
    body = client.get('/day-report').get_data(as_text=True)
    assert 'R150.50' in body
    assert '1 line' in body
    assert _summary(app)['drop_total'] == 150.5


def test_another_depots_bank_drop_line_cannot_be_deleted(client, app):
    login(client)  # owner (all depots) banks cash against depot 1
    client.post('/cash-up/bank', data={'day': '', 'amount': '20', 'branch': '1'}, follow_redirects=True)
    entry_id = _drop_rows(app)[0]['id']
    with app.app_context():
        create_additional_user('Depot Two Clerk', 'staff123', branch_id=2)
    login(client, name='Depot Two Clerk', password='staff123')
    body = client.post(f'/cash-up/bank/{entry_id}/delete', data={'day': ''},
                       follow_redirects=True).get_data(as_text=True)
    assert 'Bank drop off line not found' in body
    assert len(_drop_rows(app)) == 1, "another depot's line must survive a crafted delete"


def test_a_depot_can_only_bank_its_own_drawer(client, app):
    login(client)
    client.post('/cash-up/bank', data={'day': '', 'amount': '50', 'branch': '2'}, follow_redirects=True)
    with app.app_context():
        create_additional_user('Depot Two Clerk', 'staff123', branch_id=2)
    login(client, name='Depot Two Clerk', password='staff123')
    # A forged depot 1 post lands on their own drawer instead (never depot 1).
    client.post('/cash-up/bank', data={'day': '', 'amount': '10', 'branch': '1'}, follow_redirects=True)
    with app.app_context():
        rows = [dict(row) for row in get_db().execute(
            """SELECT d.amount AS amount, c.branch_id AS branch_id FROM cash_bank_drops d
            JOIN cash_ups c ON c.id = d.cash_up_id ORDER BY d.id""").fetchall()]
    assert [(row['branch_id'], row['amount']) for row in rows] == [(2, 50.0), (2, 10.0)]


def test_a_dozen_bank_drop_offs_keep_every_line(client, app):
    """A dozen drop offs are drawn in full - now over two pages, never cut.

    The day report gained the spare wheel count section in ABI-341953042, so a
    day that filled page 1 exactly continues on page 2 instead of losing a line.
    """
    login(client)
    for index in range(12):
        client.post('/cash-up/bank', data={'day': '', 'amount': '10'}, follow_redirects=True)
    blob = client.get('/cash-up/report.pdf?branch=1').data
    text = blob.decode('latin-1')
    drawn = _drawn_text(blob)
    assert 'CASH DROP OFF \\(TO BANK\\)' in text
    assert text.count('/Type /Page ') == 2, 'the report continues onto page 2'
    assert 'Page 1 of 2' in drawn and 'Page 2 of 2' in drawn
    # The card layout still has room for far more than the old 42-line page:
    # every one of the twelve fits, so nothing is declared as left out.
    assert text.count('Dropped at the bank') == 12, text.count('Dropped at the bank')
    assert 'see the CSV export' not in text
    # Nothing is drawn outside the printable band (the page footer is the only
    # run below the content floor, and it is a fixed part of the layout).
    baselines = _baselines(blob)
    assert baselines, 'the report must draw its lines'
    assert min(baselines) >= pdf_documents.REPORT_FOOTER_Y
    assert min(y for y in baselines if y != pdf_documents.REPORT_FOOTER_Y) >= pdf_documents.REPORT_BOTTOM
    # The CSV export is uncapped, so all twelve drop offs survive there too.
    csv_body = client.get('/cash-up/export.csv?branch=1').get_data(as_text=True)
    assert csv_body.count('Cash drop off (to bank),Dropped at the bank') == 12


def test_a_busy_day_flows_onto_page_two_without_losing_a_line(client, app):
    """Ticket ABI-341953024: a day too big for one page continues on page 2.

    24 list rows plus the notes no longer fit the card layout, so the report used
    to truncate them. It must now flow onto a second page and keep every line.
    """
    login(client)
    for index in range(12):
        client.post('/cash-up/used', data={'day': '', 'amount': '10', 'description': f'Line {index + 1}'},
                    follow_redirects=True)
        client.post('/cash-up/bank', data={'day': '', 'amount': '10'}, follow_redirects=True)
    # Notes are submitted after the cash up: the cash-up save owns the same row.
    client.post('/cash-up', data={'day': '', 'counted_cash': '100.00'}, follow_redirects=True)
    client.post('/cash-up/notes', data={'day': '', 'notes': 'One.\nTwo.\nThree.'},
                follow_redirects=True)
    blob = client.get('/cash-up/report.pdf?branch=1').data
    text = blob.decode('latin-1')
    drawn = _drawn_text(blob)
    assert text.count('/Type /Page ') == 2, 'the report continues onto page 2'
    assert 'Page 1 of 2' in drawn and 'Page 2 of 2' in drawn
    # Every cash-used line and every bank drop off is drawn, not summarised away.
    for index in range(1, 13):
        assert f'Line {index}' in drawn, f'Line {index}'
    assert text.count('Dropped at the bank') == 12, text.count('Dropped at the bank')
    assert 'One.' in drawn and 'Two.' in drawn and 'Three.' in drawn
    # Nothing is left out any more, so the report never has to say it was.
    assert 'more cash used line' not in text
    assert 'more bank drop off line' not in text
    assert 'more notes in the CSV export' not in text
    # Page 2 repeats the depot/day context so a filed page stands on its own.
    assert 'Daily dashboard report (continued)' in drawn
    assert f'Business day: {TODAY}' in drawn
    # Nothing is drawn outside the printable band on either page.
    baselines = _baselines(blob)
    assert min(y for y in baselines if y != pdf_documents.REPORT_FOOTER_Y) >= pdf_documents.REPORT_BOTTOM
    # The CSV export still carries every one of the 24 lines.
    csv_body = client.get('/cash-up/export.csv?branch=1').get_data(as_text=True)
    assert csv_body.count('Cash drop off (to bank),Dropped at the bank') == 12
    assert csv_body.count('Cash used,Line ') == 12


def test_deleting_a_depot_takes_its_bank_drop_lines_with_it(client, app):
    login(client)
    client.post('/cash-up/bank', data={'day': '', 'amount': '40', 'branch': '1'}, follow_redirects=True)
    client.post('/cash-up/bank', data={'day': '', 'amount': '60', 'branch': '2'}, follow_redirects=True)
    assert len(_drop_rows(app)) == 2
    client.post('/branches/2/delete', data={}, follow_redirects=True)
    with app.app_context():
        remaining = [dict(row) for row in get_db().execute(
            """SELECT d.amount AS amount, c.branch_id AS branch_id FROM cash_bank_drops d
            JOIN cash_ups c ON c.id = d.cash_up_id""").fetchall()]
    assert [(row['branch_id'], row['amount']) for row in remaining] == [(1, 40.0)]


def test_the_csv_report_carries_the_dashboard_and_the_cash_figures(client, app):
    _seed_payment(app, 500.0, method='cash', day=TODAY, branch_id=1)
    login(client)
    client.post('/cash-up/used', data={'day': '', 'amount': '150.50', 'description': 'Diesel'},
                follow_redirects=True)
    client.post('/cash-up', data={'day': '', 'counted_cash': '349.50', 'notes': 'All receipts filed.'},
                follow_redirects=True)
    res = client.get('/cash-up/export.csv?branch=1')
    assert res.status_code == 200
    assert 'text/csv' in res.headers['Content-Type']
    assert f'dashboard-report-{TODAY}.csv' in res.headers['Content-Disposition']
    lines = res.get_data(as_text=True).splitlines()
    joined = '\n'.join(lines)
    for expected in ['Total cash payments,R500.00', 'Total EFT payments,R0.00',
                     'Opening cash (previous day closing),R0.00',
                     'Expected cash in the drawer,R349.50',
                     'Closing cash (counted),R349.50',
                     'Variance (counted - expected),R0.00 (Balanced)',
                     'Diesel,R150.50', 'All receipts filed.']:
        assert expected in joined, expected


def test_the_pdf_report_renders_the_day_figures(client, app):
    _seed_payment(app, 500.0, method='cash', day=TODAY, branch_id=1)
    login(client)
    client.post('/cash-up/used', data={'day': '', 'amount': '150.50', 'description': 'Diesel'},
                follow_redirects=True)
    client.post('/cash-up', data={'day': '', 'counted_cash': '400.00', 'notes': 'Drawer counted twice.'},
                follow_redirects=True)
    res = client.get('/cash-up/report.pdf?branch=1')
    assert res.status_code == 200
    assert res.data.startswith(b'%PDF-')
    assert res.data.rstrip().endswith(b'%%EOF')
    expected_name = f'Branch 1_Dashboard Report_{TODAY}.pdf'
    assert res.headers['Content-Disposition'] == (
        f'attachment; filename="{expected_name}"; '
        f"filename*=UTF-8''{expected_name.replace(' ', '%20')}"
    )
    drawn = _drawn_text(res.data)
    for expected in ['Daily dashboard report', 'DASHBOARD', 'CASH UP', 'CASH USED',
                     'CASH DROP OFF (TO BANK)', 'END OF DAY NOTES', 'Diesel', 'R150.50',
                     'Drawer counted twice.']:
        assert expected in drawn, expected
    cards = _card_values(res.data)
    assert cards['Total cash payments'] == 'R500.00'
    assert cards['Expected cash in the drawer'] == 'R349.50'
    assert cards['Closing cash (counted)'] == 'R400.00'
    # Em dashes and other non-ASCII characters from the notes must not arrive as "?".
    notes_index = drawn.index('END OF DAY NOTES')
    assert '?' not in ''.join(drawn[notes_index:])


def test_a_long_cash_used_list_continues_instead_of_being_cut_off(client, app):
    """Ticket ABI-341953024: no list row is dropped just because page 1 filled up."""
    login(client)
    for index in range(16):
        client.post('/cash-up/used', data={'day': '', 'amount': '10', 'description': f'Line {index + 1}'},
                    follow_redirects=True)
    blob = client.get('/cash-up/report.pdf?branch=1').data
    text = blob.decode('latin-1')
    drawn = _drawn_text(blob)
    for index in range(1, 17):
        assert f'Line {index}' in drawn, f'Line {index}'
    # The whole list is still drawn in full - it now continues onto page 2
    # because the day report carries one more section since ABI-341953042 (the
    # spare wheel count), not because a line was dropped.
    assert text.count('/Type /Page ') == 2
    assert 'Page 1 of 2' in drawn and 'Page 2 of 2' in drawn
    assert 'more cash used line' not in text
    # The CSV export is uncapped, so nothing is actually lost.
    csv_body = client.get('/cash-up/export.csv?branch=1').get_data(as_text=True)
    assert 'Line 16,R10.00' in csv_body


def test_the_pdf_report_is_branded_and_names_the_user_who_ran_it(client, app):
    """Ticket ABI-341952956: the day report carries the logo, cards and the user."""
    login(client)
    client.post('/cash-up', data={'day': '', 'counted_cash': '100.00'}, follow_redirects=True)
    blob = client.get('/cash-up/report.pdf?branch=1').data
    text = blob.decode('latin-1')
    # The SANO wordmark is embedded as a JPEG XObject and actually drawn.
    assert '/Subtype /Image' in text and '/Filter /DCTDecode' in text
    assert '/XObject << /Im1 7 0 R >>' in text
    assert 'cm /Im1 Do Q' in text
    drawn = _drawn_text(blob)
    assert 'Sano Trailers' in drawn
    assert 'Daily dashboard report' in drawn
    assert f'Business day: {TODAY}' in drawn
    assert 'Prepared by: Head office admin (Main profile)' in drawn
    # The figures are cards with their own panel, not a plain list of lines.
    assert text.count(' re B Q') >= 12, 'the report draws card panels'
    cards = _card_values(blob)
    assert cards['New orders for the day'] == '0'
    assert cards['Closing cash (counted)'] == 'R100.00'
    # A depot user's own name is what prints, not a fixed label.
    with app.app_context():
        create_additional_user('Depot Two Clerk', 'staff123', branch_id=2)
    login(client, name='Depot Two Clerk', password='staff123')
    text = client.get('/cash-up/report.pdf').data.decode('latin-1')
    assert 'Prepared by: Depot Two Clerk \\(Staff\\)' in text


def test_the_day_report_title_block_is_centred(client, app):
    """Ticket ABI-341953027: the title block sits on the page's midline.

    "Sano Trailers" and "Daily dashboard report" used to start at a fixed x of
    150, which reads off-centre on A4 portrait (true centre 297.5). Only those
    two lines move: the logo (36-128) and the Depot/Generated context rows keep
    their own left/right positions.

    The expected x values are pinned from the Helvetica AFM metrics, so a change
    to either the width table or the centring helper fails here.
    """
    login(client)
    client.post('/cash-up', data={'day': '', 'counted_cash': '100.00'}, follow_redirects=True)
    blob = client.get('/cash-up/report.pdf?branch=1').data
    page_centre = pdf_documents.A4_PORTRAIT_WIDTH / 2
    logo_right = pdf_documents.REPORT_LEFT + pdf_documents.REPORT_LOGO_WIDTH
    runs = _runs_with_font(blob)
    expected_x = {'Sano Trailers': 249.98, 'Daily dashboard report': 244.40}
    for title, pinned_x in expected_x.items():
        font, x, _y, size, _text = next(run for run in runs if run[4] == title)
        width = pdf_documents._pdf_exact_text_width(title, size, bold=font == 'F2')
        centre = x + width / 2
        assert abs(centre - page_centre) < 1.5, f'{title} centres at {centre}, not {page_centre}'
        assert abs(x - pinned_x) < 0.05, f'{title} starts at {x}, expected {pinned_x}'
        assert x >= logo_right, f'{title} runs into the logo band'
        assert x + width <= pdf_documents.REPORT_RIGHT, f'{title} runs past the right margin'
        # The old fixed left offset is gone.
        assert abs(x - 150) > 0.01, f'{title} still starts at the old x=150'
    # The context rows keep their own columns: context, not part of the title.
    assert any(abs(run[1] - pdf_documents.REPORT_LEFT) < 0.01 and run[4].startswith('Depot:')
               for run in runs)
    assert any(abs(run[1] - 380) < 0.01 and run[4].startswith('Generated:') for run in runs)
    # The logo itself never moved.
    assert f'q {pdf_documents.REPORT_LOGO_WIDTH:.2f} 0 0 ' in blob.decode('latin-1')


def test_the_helvetica_metric_table_matches_a_real_render():
    """The width table is the ground truth the centring depends on.

    These advance widths were measured off a Ghostscript render of the report:
    "Sano Trailers" at 15pt bold inks 93.57pt wide and "Daily dashboard report"
    at 10.5pt inks 105.08pt, each ~1pt narrower than its advance width because
    of glyph side bearings.
    """
    assert pdf_documents._pdf_exact_text_width('Sano Trailers', 15, bold=True) == pytest.approx(95.04, abs=0.01)
    assert pdf_documents._pdf_exact_text_width('Daily dashboard report', 10.5) == pytest.approx(106.21, abs=0.01)
    # The flat factors are still what wrapping/right-alignment use, and are wider.
    assert pdf_documents._pdf_text_width('Sano Trailers', 15, bold=True) == pytest.approx(109.20, abs=0.01)


def test_a_continued_report_page_centres_its_subtitle_too(app):
    """Ticket ABI-341953027: page 2 inherits the centred title block.

    ``_report_new_page`` renders every continuation page through the same
    ``_report_header``, so the "(continued)" subtitle must be centred as well.
    """
    header = pdf_documents._report_header({'company': 'Sano Trailers', 'depot': 'Midrand',
                                           'day': TODAY, 'prepared_by': 'Head office admin'},
                                          page_number=2)
    subtitle = 'Daily dashboard report (continued)'
    # Parentheses are escaped inside the PDF string literal, so match on the tail.
    command = next(line for line in header[1] if 'continued' in line)
    match = re.search(r'1 0 0 1 ([\d.]+) [\d.]+ Tm', command)
    assert match, command
    x = float(match.group(1))
    assert x == pytest.approx(216.68, abs=0.05)
    centre = x + pdf_documents._pdf_exact_text_width(subtitle, 10.5) / 2
    assert abs(centre - pdf_documents.A4_PORTRAIT_WIDTH / 2) < 1.5


def test_a_long_end_of_day_note_flows_onto_page_two(client, app):
    """Ticket ABI-341953024: a long note must print in full, not wrap-and-clip.

    The old report capped the notes panel at three lines and ellipsised whatever
    it could not fit, so the end of a long end-of-day note never reached paper.
    """
    login(client)
    note_lines = [
        f'Note line {index}: the depot reconciled the day takings with the bank slip and filed the receipt.'
        for index in range(1, 29)
    ]
    client.post('/cash-up', data={'day': '', 'counted_cash': '100.00'}, follow_redirects=True)
    client.post('/cash-up/notes', data={'day': '', 'notes': '\n'.join(note_lines)}, follow_redirects=True)
    blob = client.get('/cash-up/report.pdf?branch=1').data
    text = blob.decode('latin-1')
    drawn = _drawn_text(blob)
    # First and last line of the note both reach the page, whole.
    assert 'Note line 1: the depot reconciled the day takings with the bank slip and filed the receipt.' in drawn
    assert 'Note line 28: the depot reconciled the day takings with the bank slip and filed the receipt.' in drawn
    assert text.count('/Type /Page ') >= 2
    assert 'more notes in the CSV export' not in text
    # A wrapped row is never ellipsised now that the report can continue.
    notes_index = drawn.index('END OF DAY NOTES')
    assert '...' not in ''.join(drawn[notes_index:])
    baselines = _baselines(blob)
    assert min(y for y in baselines if y != pdf_documents.REPORT_FOOTER_Y) >= pdf_documents.REPORT_BOTTOM


def test_the_cash_panel_renders_with_libsql_shaped_rows(client, app, monkeypatch):
    """Production rows are libsql tuples, where ``row.count`` is a method.

    Nothing in the cash service may hand a raw row to a template: the panel has
    to render finished scalars, exactly like the day-metric cards do.
    """
    class Row(tuple):
        def __new__(cls, names, items):
            row = super().__new__(cls, items)
            row._fields = tuple(names)
            row._values = tuple(items)
            return row

        def asdict(self):
            return dict(zip(self._fields, self._values))

        def keys(self):
            return list(self._fields)

        def __getitem__(self, key):
            if isinstance(key, str):
                return self._values[self._fields.index(key)]
            return tuple.__getitem__(self, key)

    class Cursor:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return list(self._rows)

        def fetchone(self):
            return self._rows[0] if self._rows else None

    class FakeDB:
        def execute(self, sql, params=None):
            statement = ' '.join(sql.split()).lower()
            if 'from branches' in statement:
                return Cursor([Row(('name',), ('Midrand',))])
            if 'business_day <' in statement:
                return Cursor([Row(('business_day', 'counted_cash'), ('2026-09-12', 1000.0))])
            if 'from cash_ups' in statement:
                return Cursor([Row(('id', 'opening_cash', 'counted_cash', 'notes'),
                                   (7, 1000.0, 349.5, 'All good'))])
            if 'from cash_used' in statement:
                return Cursor([
                    Row(('id', 'amount', 'description', 'created_at'),
                        (1, 150.5, 'Diesel', '2026-09-13T09:00:00')),
                ])
            if 'from cash_bank_drops' in statement:
                return Cursor([
                    Row(('id', 'amount', 'created_at'), (1, 200.0, '2026-09-13T14:30:00')),
                ])
            if 'sum(pay.amount)' in statement:
                return Cursor([Row(('s',), (500.0,))])
            return Cursor([Row(('c',), (0,))])

    login(client)
    monkeypatch.setattr(cash, 'get_db', lambda: FakeDB())
    with app.test_request_context('/dashboard'):
        flask_session['user_id'] = 1
        flask_session['user_role'] = 'owner'
        summary = cash.day_summary(day=TODAY, branch_id=1)
    assert summary['branch_name'] == 'Midrand'
    assert summary['expected'] == 1149.5  # 1000 opening + 500 cash - 150.50 used - 200 banked
    assert summary['variance'] == -800.0  # counted 349.50 - expected 1149.50
    assert summary['used_lines'] == [{'id': 1, 'amount': 150.5, 'description': 'Diesel',
                                      'created_at': '2026-09-13T09:00:00'}]
    assert summary['drop_lines'] == [{'id': 1, 'amount': 200.0,
                                      'created_at': '2026-09-13T14:30:00'}]
    assert summary['drop_total'] == 200.0 and summary['drop_count'] == 1
    for value in (summary['opening'], summary['expected'], summary['counted'], summary['variance']):
        assert isinstance(value, float), value
    assert isinstance(summary['used_count'], int)
    body = client.get('/dashboard').get_data(as_text=True)
    assert 'built-in method' not in body


def test_top_branch_filter_is_the_only_day_report_cash_branch_selector(client, app):
    login(client)
    body = client.get('/day-report').get_data(as_text=True)
    assert 'name="cash_branch"' not in body
    assert body.count('name="branch"') == 1, 'the top Branch filter is the only visible branch selector'
    assert 'Cash up · All branches' in body
    assert 'Select a branch in the top Branch filter to enter counted cash.' in body
    assert 'action="/cash-up"' not in body, 'all-branch cash totals must stay read-only'

    body = client.get('/day-report?branch=1').get_data(as_text=True)
    assert 'name="cash_branch"' not in body
    assert 'Cash up · Branch 1' in body
    assert 'name="branch" value="1"' in body, 'branch-specific write forms carry the selected branch'

    with app.app_context():
        create_additional_user('Depot Two Clerk', 'staff123', branch_id=2)
    login(client, name='Depot Two Clerk', password='staff123')
    body = client.get('/day-report').get_data(as_text=True)
    assert 'name="cash_branch"' not in body, 'a single-depot account gets a fixed label, not a chooser'
    assert 'Cash up · Branch 2' in body


def test_a_chosen_depot_is_the_one_cashed_up(client, app):
    _seed_payment(app, 500.0, method='cash', day=TODAY, branch_id=1, number='ORD-90001')
    _seed_payment(app, 700.0, method='cash', day=TODAY, branch_id=2, number='ORD-90002')
    login(client)
    body = client.get('/day-report?branch=2').get_data(as_text=True)
    assert 'Cash up · Branch 2' in body
    assert re.search(r'Cash received</small>\s*<b>R700\.00</b>', body), 'depot 2 cash only'
    # The chosen depot is what the form writes to, and the reply keeps showing it.
    res = client.post('/cash-up', data={'day': '', 'branch': '2', 'counted_cash': '700.00'})
    assert res.status_code == 302
    assert 'branch=2' in res.headers['Location'], res.headers['Location']
    rows = {row['branch_id']: row for row in _cash_rows(app)}
    assert rows[2]['counted_cash'] == 700.0
    assert 1 not in rows, 'nothing was written for depot 1'
    # Downloads follow the chosen depot, and the CSV figures match the panel.
    csv_body = client.get('/cash-up/export.csv?branch=2').get_data(as_text=True)
    assert 'Depot,Branch 2' in csv_body
    assert 'Cash received for the day,R700.00' in csv_body


def test_all_branch_day_report_cash_totals_are_aggregated_and_read_only(client, app):
    _seed_payment(app, 500.0, method='cash', day=TODAY, branch_id=1, number='ORD-90001')
    _seed_payment(app, 700.0, method='cash', day=TODAY, branch_id=2, number='ORD-90002')
    login(client)
    client.post('/cash-up/used', data={'day': TODAY, 'branch': '1', 'amount': '50', 'description': 'Depot one fuel'}, follow_redirects=True)
    client.post('/cash-up/used', data={'day': TODAY, 'branch': '2', 'amount': '25', 'description': 'Depot two toll'}, follow_redirects=True)

    body = client.get('/day-report').get_data(as_text=True)
    assert 'Cash up · All branches' in body
    assert 'name="cash_branch"' not in body
    assert 'action="/cash-up"' not in body
    assert 'Submit day report' not in body
    # The combined report is downloadable, and only as a download (ticket
    # ABI-341953048) - no write or submit action appears on this view.
    assert 'Download day report (PDF)' in body
    actions_block = body[body.index('Day report actions'):]
    actions_block = actions_block[:actions_block.index('</section>')]
    assert '<form' not in actions_block
    assert re.search(r'Cash received</small>\s*<b>R1 200\.00</b>', body), 'all branch cash is summed'
    assert re.search(r'Cash used</small>\s*<b>R75\.00</b>', body), 'all branch cash-used lines are summed'
    assert 'Branch 1: Depot one fuel' in body
    assert 'Branch 2: Depot two toll' in body
    assert 'Select a branch in the top Branch filter to enter counted cash.' in body

    branch_body = client.get('/day-report?branch=2').get_data(as_text=True)
    assert 'Cash up · Branch 2' in branch_body
    assert re.search(r'Cash received</small>\s*<b>R700\.00</b>', branch_body)
    assert 'action="/cash-up"' in branch_body


def test_day_report_branch_filter_defaults_the_cash_panel_to_the_same_depot(client, app):
    _seed_payment(app, 500.0, method='cash', day=TODAY, branch_id=1, number='ORD-90001')
    _seed_payment(app, 700.0, method='cash', day=TODAY, branch_id=2, number='ORD-90002')
    login(client)
    body = client.get('/day-report?branch=2').get_data(as_text=True)
    assert 'Cash up · Branch 2' in body
    assert re.search(r'Cash received</small>\s*<b>R700\.00</b>', body), 'top branch 2 drives cash panel'
    assert 'name="branch" value="2"' in body, 'cash write forms carry the same depot'


def test_legacy_cash_branch_query_no_longer_overrides_the_top_branch_filter(client, app):
    _seed_payment(app, 500.0, method='cash', day=TODAY, branch_id=1, number='ORD-90001')
    _seed_payment(app, 700.0, method='cash', day=TODAY, branch_id=2, number='ORD-90002')
    login(client)
    body = client.get('/day-report?branch=2&cash_branch=1').get_data(as_text=True)
    assert 'Cash up · Branch 2' in body
    assert re.search(r'Cash received</small>\s*<b>R700\.00</b>', body), 'top branch drives cash panel'
    assert 'name="branch" value="2"' in body, 'cash write forms carry the top-filter depot'


def test_a_crafted_depot_can_never_widen_a_cash_up(client, app):
    login(client)
    client.post('/cash-up', data={'day': '', 'branch': '2', 'counted_cash': '300.00'},
                follow_redirects=True)
    with app.app_context():
        create_additional_user('Depot Two Clerk', 'staff123', branch_id=2)
    login(client, name='Depot Two Clerk', password='staff123')
    # Their own depot renders even when the query string asks for another one,
    # and a forged depot 1 post is ignored rather than honoured.
    body = client.get('/day-report?branch=1').get_data(as_text=True)
    assert 'Cash up · Branch 2' in body
    assert 'name="cash_branch"' not in body, 'no depot chooser for a pinned account'
    client.post('/cash-up', data={'day': '', 'branch': '1', 'counted_cash': '999.00'},
                follow_redirects=True)
    client.post('/cash-up', data={'day': '', 'branch': '999', 'counted_cash': '888.00'},
                follow_redirects=True)
    rows = {row['branch_id']: row for row in _cash_rows(app)}
    assert 1 not in rows, 'depot 1 must be untouched by another depot'
    assert rows[2]['counted_cash'] == 888.0, 'a junk id falls back to their own depot'
    assert 999 not in rows


def test_branch_for_request_resolves_inside_the_session_scope(app):
    with app.test_request_context('/dashboard'):
        flask_session['user_id'] = 1
        flask_session['user_role'] = 'staff'
        flask_session['branch_id'] = 2
        flask_session['can_view_all_branches'] = 0
        flask_session['branch_ids'] = []
        assert [row['id'] for row in cash.cash_branches()] == [2]
        assert cash.branch_for_request('1') == 2, 'another depot is refused, not honoured'
        assert cash.branch_for_request('2') == 2
        assert cash.branch_for_request('junk') == 2
        assert cash.panel_state('1')['branch_name'] == 'Branch 2'
    with app.test_request_context('/dashboard'):
        flask_session['user_id'] = 1
        flask_session['user_role'] = 'owner'
        assert len(cash.cash_branches()) == 3
        assert cash.branch_for_request('3') == 3
        assert cash.branch_for_request('999') == 1, 'junk falls back to the acting depot'


def test_day_report_has_submit_day_report_button(client):
    login(client)
    body = client.get('/day-report?branch=1').get_data(as_text=True)
    assert 'Submit day report' in body
    assert 'id="submit-day-report-form" method="post" action="/cash-up/report/telegram"' in body
    assert '<button class="btn warning dashboard-report-action" type="submit">Submit day report</button>' in body
    assert body.index('Day report actions') > body.index('Cash drop off (to bank)')


def test_day_report_download_report_buttons_are_main_profile_only(client, app):
    login(client)
    body = client.get('/day-report?branch=1').get_data(as_text=True)
    assert 'Download day report (PDF)' in body
    assert 'Download CSV' in body
    assert 'Submit day report' in body
    assert '<button class="btn warning dashboard-report-action" type="submit">Submit day report</button>' in body

    with app.app_context():
        create_additional_user('Depot Two Clerk', 'staff123', branch_id=2)
    login(client, name='Depot Two Clerk', password='staff123')
    body = client.get('/day-report').get_data(as_text=True)
    assert 'Submit day report' in body
    assert '<button class="btn warning dashboard-report-action" type="submit">Submit day report</button>' in body
    assert 'Download day report (PDF)' not in body
    assert 'Download CSV' not in body


def test_submit_day_report_requires_cash_up_amount_before_sending(client, app, monkeypatch):
    sent = {'called': False}

    def fake_send(*_args, **_kwargs):
        sent['called'] = True
        return {'ok': True, 'sent': True, 'status': 200}

    from app.routes import cash as cash_routes
    monkeypatch.setattr(cash_routes, '_send_document', fake_send)
    login(client)
    body = client.post('/cash-up/report/telegram', data={'day': TODAY, 'branch': '1'}, follow_redirects=True).get_data(as_text=True)
    assert 'Complete these sections before submitting the day report: New client interactions, Cash up, POS Cashup, Spare wheel count' in body
    assert sent['called'] is False


def _fill_day_report_required_sections(client, day=TODAY, branch='1', skip=()):
    skip = set(skip)
    if 'New client interactions' not in skip:
        client.post('/cash-up/interactions', data={
            'day': day, 'branch': branch,
            'interaction_calls': '0', 'interaction_whatsapp': '0',
            'interaction_emails': '0', 'interaction_walk_in': '0',
            'interaction_notes': '',
        }, follow_redirects=True)
    if 'Cash up' not in skip:
        client.post('/cash-up', data={'day': day, 'branch': branch, 'counted_cash': '0'}, follow_redirects=True)
    if 'POS Cashup' not in skip:
        client.post('/cash-up/pos', data={'day': day, 'branch': branch, 'counted_card': '0'}, follow_redirects=True)
    if 'Spare wheel count' not in skip:
        data = {'day': day, 'branch': branch}
        data.update({f'actual_{index}': '0' for index in range(5)})
        client.post('/dashboard/spare-wheels', data=data, follow_redirects=True)


@pytest.mark.parametrize('missing_section', [
    'New client interactions',
    'Cash up',
    'POS Cashup',
    'Spare wheel count',
])
def test_submit_day_report_blocks_when_any_required_section_is_missing(client, app, monkeypatch, missing_section):
    sent = {'called': False}

    def fake_send(*_args, **_kwargs):
        sent['called'] = True
        return {'ok': True, 'sent': True, 'status': 200}

    from app.routes import cash as cash_routes
    monkeypatch.setattr(cash_routes, '_send_document', fake_send)
    login(client)
    _fill_day_report_required_sections(client, skip={missing_section})

    body = client.post('/cash-up/report/telegram', data={'day': TODAY, 'branch': '1'}, follow_redirects=True).get_data(as_text=True)

    assert f'Complete these sections before submitting the day report: {missing_section}' in body
    assert sent['called'] is False
    with app.app_context():
        recorded = get_db().execute('SELECT COUNT(*) AS n FROM day_report_submissions').fetchone()['n']
    assert recorded == 0


def test_zero_values_count_as_filled_when_required_sections_are_saved(client, app, monkeypatch):
    sent = {'called': False}

    def fake_send(*_args, **_kwargs):
        sent['called'] = True
        return {'ok': True, 'sent': True, 'status': 200}

    from app.routes import cash as cash_routes
    monkeypatch.setattr(cash_routes, '_send_document', fake_send)
    login(client)
    _fill_day_report_required_sections(client)

    body = client.post('/cash-up/report/telegram', data={'day': TODAY, 'branch': '1'}, follow_redirects=True).get_data(as_text=True)

    assert 'Day report sent on Telegram for Branch 1' in body
    assert sent['called'] is True


# --------------------------------------------------------------------------- #
# Ticket ABI-341953248: an over/short Cash up or POS Cashup may not be submitted
# until the reason is written in that panel's own Notes box.
# --------------------------------------------------------------------------- #

# Ticket ABI-341953249: the client's own four messages, verbatim. One per side
# (POS Cashup / Cash up) and direction (over / short), in the order asked for.
POS_OVER = 'POS Cashup is over - write reason on notes'
POS_SHORT = 'POS Cashup is short - write reason on notes'
CASH_OVER = 'Cash up is over - write reason on notes'
CASH_SHORT = 'Cash up is short - write reason on notes'
ALL_VARIANCE_MESSAGES = (POS_OVER, POS_SHORT, CASH_OVER, CASH_SHORT)


def _popup_messages(body):
    """The lines inside the over/short pop-up, in document order (``[]`` = none)."""
    marker = 'class="cash-variance-list"'
    if marker not in body:
        return []
    inside = body.split(marker, 1)[1].split('</ul>', 1)[0]
    return [re.sub(r'\s+', ' ', line).strip() for line in re.findall(r'<li>(.*?)</li>', inside, re.S)]


def _assert_no_inline_variance_banner(body):
    """The reasons must be a pop-up, never the inline flash strip."""
    assert 'flash cash-variance' not in body
    assert 'class="flash cash-variance"' not in body


def _fill_sections(client, day=TODAY, branch='1', counted_cash='0', counted_card='0',
                   cash_up_notes=None, pos_cash_up_notes=None):
    """Every required dashboard section, with the counted figures a test needs."""
    client.post('/cash-up/interactions', data={
        'day': day, 'branch': branch,
        'interaction_calls': '0', 'interaction_whatsapp': '0',
        'interaction_emails': '0', 'interaction_walk_in': '0',
        'interaction_notes': '',
    }, follow_redirects=True)
    data = {'day': day, 'branch': branch, 'counted_cash': counted_cash}
    if cash_up_notes is not None:
        data['cash_up_notes'] = cash_up_notes
    client.post('/cash-up', data=data, follow_redirects=True)
    data = {'day': day, 'branch': branch, 'counted_card': counted_card}
    if pos_cash_up_notes is not None:
        data['pos_cash_up_notes'] = pos_cash_up_notes
    client.post('/cash-up/pos', data=data, follow_redirects=True)
    spare = {'day': day, 'branch': branch}
    spare.update({f'actual_{index}': '0' for index in range(len(spare_wheels.WHEEL_SIZES))})
    client.post('/dashboard/spare-wheels', data=spare, follow_redirects=True)


def _submit_day_report(client, day=TODAY, branch='1'):
    # The panel's own form carries a ``next`` field naming the page it is on, so a
    # submit from the Day report keeps staff there (ticket ABI-341953339).
    return client.post('/cash-up/report/telegram',
                       data={'day': day, 'branch': branch, 'next': f'/day-report?branch={branch}'},
                       follow_redirects=True)


def _recorded_submissions(app):
    with app.app_context():
        return get_db().execute('SELECT COUNT(*) AS n FROM day_report_submissions').fetchone()['n']


def test_a_short_cash_up_without_a_note_blocks_the_day_report(client, app, monkeypatch):
    sent = {'called': False}

    def fake_send(*_args, **_kwargs):
        sent['called'] = True
        return {'ok': True, 'sent': True, 'status': 200}

    from app.routes import cash as cash_routes
    monkeypatch.setattr(cash_routes, '_send_document', fake_send)
    login(client)
    _seed_payment(app, 500.0, method='cash', day=TODAY, branch_id=1)
    # R500 expected, R480 counted -> R20 short, note box left empty.
    _fill_sections(client, counted_cash='480')

    body = _submit_day_report(client).get_data(as_text=True)

    assert _popup_messages(body) == [CASH_SHORT], 'the client wording, on its own'
    _assert_no_inline_variance_banner(body)
    assert 'Note required: short by R20.00' in body, 'the panel names the drift'
    assert sent['called'] is False, 'nothing may be sent'
    assert _recorded_submissions(app) == 0, 'a blocked submit is never recorded'


def test_writing_the_cash_up_note_releases_the_block(client, app, monkeypatch):
    sent = {'called': False}

    def fake_send(*_args, **_kwargs):
        sent['called'] = True
        return {'ok': True, 'sent': True, 'status': 200}

    from app.routes import cash as cash_routes
    monkeypatch.setattr(cash_routes, '_send_document', fake_send)
    login(client)
    _seed_payment(app, 500.0, method='cash', day=TODAY, branch_id=1)
    _fill_sections(client, counted_cash='480')
    assert sent['called'] is False

    client.post('/cash-up', data={
        'day': TODAY, 'branch': '1', 'counted_cash': '480',
        'cash_up_notes': 'R20 went on diesel for the generator.',
    }, follow_redirects=True)
    body = _submit_day_report(client).get_data(as_text=True)

    assert 'Day report sent on Telegram for Branch 1' in body
    assert sent['called'] is True
    assert _recorded_submissions(app) == 1
    assert _popup_messages(body) == [], 'no pop-up once the reason is written'


@pytest.mark.parametrize(('refund', 'counted', 'message', 'variance'), [
    (0, '510', POS_OVER, 'over by R10.00'),
    (600, '-90', POS_OVER, 'over by R10.00'),
    (600, '-110', POS_SHORT, 'short by R10.00'),
])
def test_a_pos_cashup_mismatch_without_a_note_blocks_the_day_report(client, app, monkeypatch, refund, counted, message, variance):
    sent = {'called': False}

    def fake_send(*_args, **_kwargs):
        sent['called'] = True
        return {'ok': True, 'sent': True, 'status': 200}

    from app.routes import cash as cash_routes
    monkeypatch.setattr(cash_routes, '_send_document', fake_send)
    login(client)
    order_id = _seed_payment(app, 500.0, method='card', day=TODAY, branch_id=1)
    if refund:
        _seed_deposit_refund(app, order_id, refund)
    _fill_sections(client, counted_cash='0', counted_card=counted)

    body = _submit_day_report(client).get_data(as_text=True)
    assert _popup_messages(body) == [message]
    _assert_no_inline_variance_banner(body)
    assert f'Note required: {variance}' in body
    assert sent['called'] is False
    assert _recorded_submissions(app) == 0

    # The POS panel's own note is what releases it.
    client.post('/cash-up/pos', data={
        'day': TODAY, 'branch': '1', 'counted_card': counted,
        'pos_cash_up_notes': 'Terminal reconciliation checked.',
    }, follow_redirects=True)
    body = _submit_day_report(client).get_data(as_text=True)

    assert 'Day report sent on Telegram for Branch 1' in body
    assert sent['called'] is True


def test_an_end_of_day_note_does_not_excuse_a_short_cash_up(client, app, monkeypatch):
    """The reason belongs under that particular cash up, not in End of day notes."""
    sent = {'called': False}

    def fake_send(*_args, **_kwargs):
        sent['called'] = True
        return {'ok': True, 'sent': True, 'status': 200}

    from app.routes import cash as cash_routes
    monkeypatch.setattr(cash_routes, '_send_document', fake_send)
    login(client)
    _seed_payment(app, 500.0, method='cash', day=TODAY, branch_id=1)
    _fill_sections(client, counted_cash='480')
    client.post('/cash-up/notes', data={
        'day': TODAY, 'branch': '1', 'notes': 'Drawer was R20 short today.',
    }, follow_redirects=True)

    body = _submit_day_report(client).get_data(as_text=True)

    assert _popup_messages(body) == [CASH_SHORT]
    assert sent['called'] is False
    assert _recorded_submissions(app) == 0


def test_a_whitespace_only_note_still_counts_as_no_note(client, app, monkeypatch):
    sent = {'called': False}

    def fake_send(*_args, **_kwargs):
        sent['called'] = True
        return {'ok': True, 'sent': True, 'status': 200}

    from app.routes import cash as cash_routes
    monkeypatch.setattr(cash_routes, '_send_document', fake_send)
    login(client)
    _seed_payment(app, 500.0, method='cash', day=TODAY, branch_id=1)
    _fill_sections(client, counted_cash='480', cash_up_notes='   \n  ')

    body = _submit_day_report(client).get_data(as_text=True)

    assert _popup_messages(body) == [CASH_SHORT]
    assert sent['called'] is False
    assert _recorded_submissions(app) == 0


@pytest.mark.parametrize(('refund', 'counted'), [(0, '300'), (300, '0'), (425.75, '-125.75')])
def test_a_balanced_cash_up_and_pos_needs_no_note(client, app, monkeypatch, refund, counted):
    sent = {'called': False}

    def fake_send(*_args, **_kwargs):
        sent['called'] = True
        return {'ok': True, 'sent': True, 'status': 200}

    from app.routes import cash as cash_routes
    monkeypatch.setattr(cash_routes, '_send_document', fake_send)
    login(client)
    _seed_payment(app, 500.0, method='cash', day=TODAY, branch_id=1)
    order_id = _seed_payment(app, 300.0, method='card', day=TODAY, branch_id=1, number='ORD-90002')
    if refund:
        _seed_deposit_refund(app, order_id, refund)
    _fill_sections(client, counted_cash='500', counted_card=counted)

    page = client.get('/day-report?branch=1').get_data(as_text=True)
    panel = page.split('pos-cashup-panel', 1)[1].split('</section>', 1)[0]
    assert f'name="counted_card" value="{float(counted):.2f}"' in panel
    assert 'Balanced' in panel
    assert 'Note required:' not in panel

    body = _submit_day_report(client).get_data(as_text=True)

    assert _popup_messages(body) == []
    for message in ALL_VARIANCE_MESSAGES:
        assert message not in body, 'nothing is owed, so nothing is shown'
    assert 'Day report sent on Telegram for Branch 1' in body
    assert sent['called'] is True
    assert _recorded_submissions(app) == 1


def test_negative_pos_cashup_reaches_branch_and_combined_exports(client, app):
    login(client)
    order_id = _seed_payment(app, 100, method='card')
    _seed_deposit_refund(app, order_id, 250.75)
    _seed_payment(app, 40, method='card', branch_id=2, number='ORD-90002')
    for branch, count in [('1', '-150.75'), ('2', '40'), ('3', '0')]:
        response = client.post('/cash-up/pos', data={'day': TODAY, 'branch': branch, 'counted_card': count},
                               follow_redirects=True)
        assert b'POS cashup saved' in response.data

    page = client.get('/day-report').get_data(as_text=True)
    panel = page.split('pos-cashup-panel', 1)[1].split('</section>', 1)[0]
    assert panel.count('-R110.75') == 2  # expected and counted
    assert 'Balanced' in panel

    for scope, amount in [('branch=1&', '-R150.75'), ('', '-R110.75')]:
        csv_body = client.get(f'/cash-up/export.csv?{scope}day={TODAY}').get_data(as_text=True)
        csv_amount = f'R-{amount[2:]}'  # preserve the legacy CSV sign position
        assert f'POS Cashup,Expected card total,{csv_amount}' in csv_body
        assert f'POS Cashup,POS/card counted,{csv_amount}' in csv_body
        assert 'POS Cashup,Variance (counted - expected),R0.00 (Balanced)' in csv_body
        cards = _card_values(client.get(f'/cash-up/report.pdf?{scope}day={TODAY}').data)
        assert cards['Expected card total'] == amount
        assert cards['POS/card counted'] == amount


def test_the_sub_cent_tolerance_is_the_one_the_variance_labels_use(app):
    """A float rounding artefact (<= R0.005) is balanced; a real cent is not."""
    with app.app_context():
        assert cash._variance_note_required(True, 0.004, '') == ''
        assert cash._variance_note_required(True, -0.005, '') == ''
        assert cash._variance_note_required(True, 0.01, '') == 'over by R0.01'
        assert cash._variance_note_required(True, -0.01, '') == 'short by R0.01'
        assert cash._variance_note_required(False, None, '') == ''
        assert cash._variance_note_required(True, -20.0, 'R20 diesel') == ''
        # ... and the four client messages follow the same tolerance exactly.
        assert cash.variance_note_errors({'cash_note_required': '', 'pos_note_required': ''}) == []
        assert cash.variance_note_errors({'cash_note_required': 'short by R0.01'}) == [CASH_SHORT]
        assert cash.variance_note_errors({'pos_note_required': 'over by R0.01'}) == [POS_OVER]


def test_each_of_the_four_messages_belongs_to_its_own_condition(app):
    """No condition may borrow the other side's or the other direction's wording."""
    with app.app_context():
        assert cash.variance_note_errors({'cash_note_required': 'over by R20.00'}) == [CASH_OVER]
        assert cash.variance_note_errors({'cash_note_required': 'short by R20.00'}) == [CASH_SHORT]
        assert cash.variance_note_errors({'pos_note_required': 'over by R10.00'}) == [POS_OVER]
        assert cash.variance_note_errors({'pos_note_required': 'short by R10.00'}) == [POS_SHORT]
        # Ticket order: POS over, POS short, Cash up over, Cash up short.
        assert cash.variance_note_errors({
            'pos_note_required': 'short by R10.00',
            'cash_note_required': 'over by R20.00',
        }) == [POS_SHORT, CASH_OVER]
        # Balanced, not cashed up and not-present all mean nothing is owed.
        assert cash.variance_note_errors({}) == []
        assert cash.variance_note_errors(None) == []


def test_both_sides_off_show_both_messages_in_the_popup(client, app, monkeypatch):
    """POS over + Cash up short, neither with a note: both lines, client's order."""
    sent = {'called': False}

    def fake_send(*_args, **_kwargs):
        sent['called'] = True
        return {'ok': True, 'sent': True, 'status': 200}

    from app.routes import cash as cash_routes
    monkeypatch.setattr(cash_routes, '_send_document', fake_send)
    login(client)
    _seed_payment(app, 500.0, method='cash', day=TODAY, branch_id=1)
    _seed_payment(app, 300.0, method='card', day=TODAY, branch_id=1, number='ORD-90002')
    # R500 expected in cash, R480 counted -> R20 short; R300 on card, R310 -> R10 over.
    _fill_sections(client, counted_cash='480', counted_card='310')

    body = _submit_day_report(client).get_data(as_text=True)

    assert _popup_messages(body) == [POS_OVER, CASH_SHORT]
    _assert_no_inline_variance_banner(body)
    assert sent['called'] is False
    assert _recorded_submissions(app) == 0

    # Filling only the POS note leaves the cash up's own reason owed.
    client.post('/cash-up/pos', data={
        'day': TODAY, 'branch': '1', 'counted_card': '310',
        'pos_cash_up_notes': 'Card slip reversed and re-rung.',
    }, follow_redirects=True)
    body = _submit_day_report(client).get_data(as_text=True)
    assert _popup_messages(body) == [CASH_SHORT]
    assert sent['called'] is False

    # Filling both releases the submit.
    client.post('/cash-up', data={
        'day': TODAY, 'branch': '1', 'counted_cash': '480',
        'cash_up_notes': 'R20 on diesel.',
    }, follow_redirects=True)
    body = _submit_day_report(client).get_data(as_text=True)
    assert _popup_messages(body) == []
    assert sent['called'] is True


def test_the_blocked_submit_renders_a_real_popup_not_a_banner(client, app, monkeypatch):
    """The reasons arrive in a <dialog> that auto-opens, with a Close button."""
    monkeypatch.setattr(
        __import__('app.routes.cash', fromlist=['cash']), '_send_document',
        lambda *_args, **_kwargs: {'ok': True, 'sent': True, 'status': 200},
    )
    login(client)
    _seed_payment(app, 500.0, method='cash', day=TODAY, branch_id=1)
    _fill_sections(client, counted_cash='480')

    body = _submit_day_report(client).get_data(as_text=True)

    assert 'id="cash-variance-dialog"' in body
    assert '<dialog class="cash-variance-dialog"' in body
    assert 'showModal()' in body, 'it opens itself on the page the submit lands on'
    assert '<button class="btn primary" type="submit">Close</button>' in body
    assert 'class="cash-variance-list"' in body
    # Only the four reasons live in the pop-up; nothing is duplicated into a banner.
    _assert_no_inline_variance_banner(body)


def test_the_day_report_hints_at_the_note_without_blocking_the_forms(client, app):
    login(client)
    _seed_payment(app, 500.0, method='cash', day=TODAY, branch_id=1)
    _seed_payment(app, 300.0, method='card', day=TODAY, branch_id=1, number='ORD-90002')
    _fill_sections(client, counted_cash='480', counted_card='310')

    body = client.get('/day-report?branch=1').get_data(as_text=True)

    assert 'Note required: short by R20.00' in body
    assert 'Note required: over by R10.00' in body
    # The hint is informative only: both save forms are still there.
    assert 'action="/cash-up"' in body
    assert 'action="/cash-up/pos"' in body


def test_the_all_branches_summary_names_the_depot_that_owes_a_reason(client, app):
    login(client)
    _seed_payment(app, 500.0, method='cash', day=TODAY, branch_id=1)
    _fill_sections(client, branch='1', counted_cash='480')  # R20 short, no note
    _fill_sections(client, branch='2', counted_cash='0')    # balanced, no note

    with app.app_context():
        summary = cash.aggregate_day_summary(day=TODAY, branch_ids=[1, 2])
        assert summary['variance_note_gaps'] == ['Branch 1: Cash up (Short by R20.00)']
        # Ticket ABI-341953249: the four client messages, named per depot.
        assert summary['variance_note_errors'] == ['Branch 1: ' + CASH_SHORT]
        # ... and the submit gate reads it, so a depot's gap cannot hide in the sum.
        report = {'cash': summary, 'spare_wheels': [{'counted': True}]}
        assert cash.missing_day_report_required_sections(report) == [cash.VARIANCE_NOTE_GATE]

        cash.save_cash_up(TODAY, '480', branch_id=1,
                          cash_up_notes='R20 was used for diesel.')
        satisfied = cash.aggregate_day_summary(day=TODAY, branch_ids=[1, 2])
        assert satisfied['variance_note_gaps'] == []
        assert satisfied['variance_note_errors'] == []
        assert cash.missing_day_report_required_sections(
            {'cash': satisfied, 'spare_wheels': [{'counted': True}]}) == []


def test_submit_day_report_sends_the_existing_pdf_to_telegram(client, app, monkeypatch):
    sent = {}

    def fake_send(document_bytes, filename, caption=''):
        sent['document_bytes'] = document_bytes
        sent['filename'] = filename
        sent['caption'] = caption
        return {'ok': True, 'sent': True, 'status': 200}

    from app.routes import cash as cash_routes
    monkeypatch.setattr(cash_routes, '_send_document', fake_send)
    login(client)
    _fill_day_report_required_sections(client)
    res = client.post('/cash-up/report/telegram', data={'day': TODAY, 'branch': '1'}, follow_redirects=True)
    body = res.get_data(as_text=True)
    assert res.status_code == 200
    assert 'Day report sent on Telegram for Branch 1' in body
    assert sent['filename'] == f'Branch 1_Dashboard Report_{TODAY}.pdf'
    assert sent['document_bytes'].startswith(b'%PDF-')
    assert sent['document_bytes'].rstrip().endswith(b'%%EOF')
    assert sent['caption'] == f'Day report — Branch 1 — {TODAY}'


def test_submit_day_report_cannot_widen_a_branch_limited_account(client, app, monkeypatch):
    sent = {}

    def fake_send(_document_bytes, _filename, caption=''):
        sent['caption'] = caption
        return {'ok': True, 'sent': True, 'status': 200}

    from app.routes import cash as cash_routes
    monkeypatch.setattr(cash_routes, '_send_document', fake_send)
    with app.app_context():
        create_additional_user('Depot Two Clerk', 'staff123', branch_id=2)
    login(client, name='Depot Two Clerk', password='staff123')
    _fill_day_report_required_sections(client, branch='2')
    res = client.post('/cash-up/report/telegram', data={'day': TODAY, 'branch': '1'}, follow_redirects=False)
    assert res.status_code == 302
    assert 'branch=2' in res.headers['Location']
    assert sent['caption'] == f'Day report — Branch 2 — {TODAY}'


def test_submit_day_report_flashes_when_telegram_is_disabled_or_not_configured(client, app):
    login(client)
    _fill_day_report_required_sections(client)
    app.config.update(TELEGRAM_NOTIFICATIONS_ENABLED='')
    body = client.post('/cash-up/report/telegram', data={'day': TODAY, 'branch': '1'}, follow_redirects=True).get_data(as_text=True)
    assert 'Telegram notifications are disabled; day report was not sent' in body

    app.config.update(TELEGRAM_NOTIFICATIONS_ENABLED='true', TELEGRAM_BOT_TOKEN='', TELEGRAM_CHAT_ID='')
    body = client.post('/cash-up/report/telegram', data={'day': TODAY, 'branch': '1'}, follow_redirects=True).get_data(as_text=True)
    assert 'Telegram is not configured; day report was not sent' in body


def test_submit_day_report_failure_does_not_crash_dashboard(client, app, monkeypatch):
    from app.routes import cash as cash_routes
    monkeypatch.setattr(cash_routes, '_send_document', lambda *_args, **_kwargs: {'ok': False, 'sent': False, 'error': 'boom'})
    login(client)
    _fill_day_report_required_sections(client)
    res = client.post('/cash-up/report/telegram',
                      data={'day': TODAY, 'branch': '1', 'next': '/day-report?branch=1'},
                      follow_redirects=True)
    body = res.get_data(as_text=True)
    assert res.status_code == 200
    assert 'Day report could not be sent on Telegram' in body
    assert 'Cash up · Branch 1' in body



def _seed_service_products(app):
    with app.app_context():
        db = get_db()
        ts = '2026-09-21 08:00'
        db.execute("INSERT INTO product_groups (name, active, sort_order, created_at, updated_at) VALUES ('Trailers', 1, 1, ?, ?)", (ts, ts))
        db.execute("INSERT INTO product_groups (name, active, sort_order, created_at, updated_at) VALUES ('Other rental products', 1, 2, ?, ?)", (ts, ts))
        trailers = db.execute("SELECT id FROM product_groups WHERE name = 'Trailers'").fetchone()['id']
        other = db.execute("SELECT id FROM product_groups WHERE name = 'Other rental products'").fetchone()['id']
        rows = [
            ('Road trailer', 'rental', trailers, 1, 1),
            ('Branch two trailer', 'rental', trailers, 1, 2),
            ('Hidden old trailer', 'rental', trailers, 0, 1),
            ('Generator rental', 'rental', other, 1, 1),
            ('Brake service', 'service', None, 1, 1),
            ('Ratchet sale', 'sale', None, 1, 1),
        ]
        ids = {}
        for name, product_type, group_id, active, branch_id in rows:
            db.execute(
                """INSERT INTO products (name, product_type, tracking_method, description, sku, active, public_visible,
                price_amount, price_unit, security_deposit, hourly_extra_rate, product_group_id, quantity, branch_id, created_at)
                VALUES (?, ?, 'bulk', '', ?, ?, 1, 100, 'day', 0, 0, ?, 1, ?, ?)""",
                (name, product_type, name.upper().replace(' ', '-'), active, group_id, branch_id, ts),
            )
            ids[name] = db.execute("SELECT id FROM products WHERE name = ?", (name,)).fetchone()['id']
        db.commit()
        return ids


def test_trailer_service_history_table_exists(app):
    with app.app_context():
        cols = {row['name'] for row in get_db().execute('PRAGMA table_info(trailer_service_history)').fetchall()}
    assert {'id', 'product_id', 'service_type', 'custom_description', 'service_date', 'branch_id', 'created_by_user_id', 'created_at'} <= cols


def test_day_report_trailer_service_panel_filters_eligible_products(client, app):
    ids = _seed_service_products(app)
    login(client)
    body = client.get('/day-report?branch=1').get_data(as_text=True)
    assert body.index('<h2>New client interactions</h2>') < body.index('<h2>Trailer service and maintenance</h2>') < body.index('<h2>Cash used</h2>')
    assert 'action="/cash-up/trailer-service"' in body
    assert 'Add trailer' in body
    assert 'Road trailer' in body
    assert 'Bearing service' in body and 'Custom' in body
    assert 'Generator rental' not in body
    assert 'Brake service' not in body
    assert 'Ratchet sale' not in body
    assert 'Hidden old trailer' not in body


def test_add_trailer_service_saves_and_shows_on_product(client, app):
    ids = _seed_service_products(app)
    login(client)
    body = client.post('/cash-up/trailer-service', data={
        'day': TODAY,
        'branch': '1',
        'product_id': str(ids['Road trailer']),
        'service_type': 'Bearing service',
    }, follow_redirects=True).get_data(as_text=True)
    assert 'Trailer service and maintenance saved' in body
    with app.app_context():
        row = get_db().execute('SELECT * FROM trailer_service_history WHERE product_id = ?', (ids['Road trailer'],)).fetchone()
        assert row['service_type'] == 'Bearing service'
        assert row['service_date'] == TODAY
        assert row['branch_id'] == 1
    product_page = client.get(f"/inventory/{ids['Road trailer']}/edit").get_data(as_text=True)
    assert 'Trailer service and maintenance history' in product_page
    assert 'Bearing service' in product_page
    assert TODAY in product_page


def test_custom_trailer_service_requires_manual_description(client, app):
    ids = _seed_service_products(app)
    login(client)
    body = client.post('/cash-up/trailer-service', data={
        'day': TODAY, 'branch': '1', 'product_id': str(ids['Road trailer']), 'service_type': 'Custom', 'custom_description': '  '
    }, follow_redirects=True).get_data(as_text=True)
    assert 'Enter the custom service or maintenance done' in body
    body = client.post('/cash-up/trailer-service', data={
        'day': TODAY, 'branch': '1', 'product_id': str(ids['Road trailer']), 'service_type': 'Custom', 'custom_description': 'Welded jockey wheel bracket'
    }, follow_redirects=True).get_data(as_text=True)
    assert 'Trailer service and maintenance saved' in body
    product_page = client.get(f"/inventory/{ids['Road trailer']}/edit").get_data(as_text=True)
    assert 'Custom — Welded jockey wheel bracket' in product_page


def test_trailer_service_rejects_other_groups_and_branch_widening(client, app):
    ids = _seed_service_products(app)
    login(client)
    body = client.post('/cash-up/trailer-service', data={
        'day': TODAY, 'branch': '1', 'product_id': str(ids['Generator rental']), 'service_type': 'Tyre change'
    }, follow_redirects=True).get_data(as_text=True)
    assert 'Choose an active rental trailer from inventory' in body
    with app.app_context():
        create_additional_user('Depot Two Service', 'staff123', branch_id=2)
    login(client, name='Depot Two Service', password='staff123')
    body = client.post('/cash-up/trailer-service', data={
        'day': TODAY, 'branch': '1', 'product_id': str(ids['Road trailer']), 'service_type': 'Tyre change'
    }, follow_redirects=True).get_data(as_text=True)
    assert 'Choose an active rental trailer from inventory' in body
    body = client.post('/cash-up/trailer-service', data={
        'day': TODAY, 'branch': '1', 'product_id': str(ids['Branch two trailer']), 'service_type': 'Tyre change'
    }, follow_redirects=True).get_data(as_text=True)
    assert 'Trailer service and maintenance saved' in body
    with app.app_context():
        rows = get_db().execute('SELECT product_id, branch_id FROM trailer_service_history').fetchall()
        assert [(row['product_id'], row['branch_id']) for row in rows] == [(ids['Branch two trailer'], 2)]


# --- Ticket ABI-341953026: day report PDF naming + Previous Orders Balance spacing ---

def test_report_filename_uses_the_depot_name_and_the_business_day():
    """'"<Branch Name>"_Dashboard Report_"<Date>"', with a filename-safe depot token."""
    from app.routes import cash as cash_routes

    assert cash_routes._report_filename('Midrand', '2026-09-21', 1) == (
        'Midrand_Dashboard Report_2026-09-21.pdf')
    # Characters that are illegal in a filename (or would break the header) are dropped.
    assert cash_routes._report_filename('Midrand / Depot "A":*?<>|', '2026-09-21', 1) == (
        'Midrand Depot A_Dashboard Report_2026-09-21.pdf')
    # Repeated separators collapse instead of leaving a run of spaces.
    assert cash_routes._report_filename('  Midrand  Depot  ', '2026-09-21', 1) == (
        'Midrand Depot_Dashboard Report_2026-09-21.pdf')
    # Nothing usable is left, so the depot id names the file rather than a blank.
    assert cash_routes._report_filename('///', '2026-09-21', 7) == (
        'Depot 7_Dashboard Report_2026-09-21.pdf')
    assert cash_routes._report_filename('', '2026-09-21', None) == (
        'this depot_Dashboard Report_2026-09-21.pdf')
    # The day is the same ISO day the CSV export already uses.
    assert cash_routes._report_filename('Midrand', TODAY, 1) == (
        f'Midrand_Dashboard Report_{TODAY}.pdf')


def test_report_header_quotes_the_filename_and_keeps_an_ascii_fallback():
    """A space in the name must be inside a quoted value, plus an RFC 5987 fallback."""
    from app.routes import cash as cash_routes

    header = cash_routes._content_disposition('Branch 1_Dashboard Report_2026-09-21.pdf')
    assert header == (
        'attachment; filename="Branch 1_Dashboard Report_2026-09-21.pdf"; '
        "filename*=UTF-8''Branch%201_Dashboard%20Report_2026-09-21.pdf")
    # Non-ASCII depot names survive in filename*, with an ASCII-only filename value.
    header = cash_routes._content_disposition('Depot Café_Dashboard Report_2026-09-21.pdf')
    assert header == (
        'attachment; filename="Depot Caf?_Dashboard Report_2026-09-21.pdf"; '
        "filename*=UTF-8''Depot%20Caf%C3%A9_Dashboard%20Report_2026-09-21.pdf")
    assert header.count('"') == 2


def test_the_day_report_download_is_named_after_the_depot(client, app):
    with app.app_context():
        db = get_db()
        db.execute('UPDATE branches SET name = ? WHERE id = 1', ('Kwa-Zulu / Depot "A"',))
        db.commit()
    _seed_payment(app, 500.0, method='cash', day=TODAY, branch_id=1)
    login(client)
    res = client.get('/cash-up/report.pdf?branch=1')
    assert res.status_code == 200
    assert res.data.startswith(b'%PDF-')
    name = f'Kwa-Zulu Depot A_Dashboard Report_{TODAY}.pdf'
    assert res.headers['Content-Disposition'] == (
        f'attachment; filename="{name}"; '
        f"filename*=UTF-8''{name.replace(' ', '%20')}")
    # The depot name still prints inside the report itself, unchanged.
    assert 'Depot: Kwa-Zulu / Depot "A"' in ' '.join(_drawn_text(res.data))


def test_the_telegram_copy_uses_the_same_filename_and_caption(client, app, monkeypatch):
    sent = {}

    def fake_send(document_bytes, filename, caption=''):
        sent.update(document_bytes=document_bytes, filename=filename, caption=caption)
        return {'ok': True, 'sent': True, 'status': 200}

    from app.routes import cash as cash_routes
    monkeypatch.setattr(cash_routes, '_send_document', fake_send)
    with app.app_context():
        db = get_db()
        db.execute('UPDATE branches SET name = ? WHERE id = 1', ('Midrand / Depot',))
        db.commit()
    _seed_payment(app, 500.0, method='cash', day=TODAY, branch_id=1)
    login(client)
    download = client.get('/cash-up/report.pdf?branch=1')
    _fill_day_report_required_sections(client)
    client.post('/cash-up', data={'day': TODAY, 'branch': '1', 'counted_cash': '500'}, follow_redirects=True)
    body = client.post('/cash-up/report/telegram', data={'day': TODAY, 'branch': '1'},
                       follow_redirects=True).get_data(as_text=True)
    assert 'Day report sent on Telegram for Midrand / Depot' in body
    # The download and the Telegram copy carry the same depot/day name.
    name = f'Midrand Depot_Dashboard Report_{TODAY}.pdf'
    assert sent['filename'] == name
    assert f'filename="{name}"' in download.headers['Content-Disposition']
    assert sent['caption'] == f'Day report — Midrand / Depot — {TODAY}'
    assert sent['document_bytes'].startswith(b'%PDF-')
    assert sent['document_bytes'].rstrip().endswith(b'%%EOF')


def test_previous_balance_label_and_value_are_not_jammed_together(client):
    """The card renders as one flex row with a gap, so the text is never run together."""
    login(client)
    client.post('/customers/new', data={'customer_type': 'individual', 'name': 'Balance Test'},
                follow_redirects=True)
    body = client.get('/orders/new?customer_id=1').get_data(as_text=True)
    assert 'Previous Orders Balance' in body
    # A real space in the markup (so the text is separated even without CSS) ...
    assert re.search(
        r'<span>Previous Orders Balance</span>\s+<strong id="previous-balance-value"', body)
    # ... plus the layout rule that keeps the label and the value apart on screen.
    assert '.previous-balance-card{display:flex;align-items:baseline;gap:8px' in body


# --- legacy balance receipts in the drawer and on the POS card (ABI-341953134) -
# Money collected against an imported customer balance is real cash/card for the
# day but lives outside the ``payments`` table, so the cash-up figures must fold
# it in - scoped to the depot that earned it and counted once.

def _legacy_customer(app, name, branch_id=None):
    with app.app_context():
        db = get_db()
        db.execute('INSERT INTO customers (name, branch_id, created_at) VALUES (?, ?, ?)',
                   (name, branch_id, f'{TODAY}T07:00:00'))
        db.commit()
        return db.execute('SELECT id FROM customers WHERE name = ?', (name,)).fetchone()['id']


def _legacy_receipt(app, customer_id, amount, method='cash', day=TODAY, status='active',
                    deleted_at='', created_at=None, branch_id=None):
    with app.app_context():
        db = get_db()
        db.execute(
            """INSERT INTO legacy_balance_payments
            (customer_id, amount, method, reference, payment_date, note, status, deleted_at, created_at, branch_id)
            VALUES (?, ?, ?, '', ?, '', ?, ?, ?, ?)""",
            (customer_id, amount, method, day, status, deleted_at,
             created_at or f'{day}T10:00:00', branch_id))
        db.commit()


def test_legacy_balance_receipts_fill_the_drawer_and_the_card(app):
    """Ticket ABI-341953134: legacy receipts are cash/card received for the day."""
    _seed_payment(app, 100.0, 'cash', branch_id=1)
    _seed_payment(app, 200.0, 'card', branch_id=1, number='ORD-90002')
    customer = _legacy_customer(app, 'Legacy Drawer', branch_id=1)
    _legacy_receipt(app, customer, 40.0, 'cash', branch_id=1)
    _legacy_receipt(app, customer, 60.0, 'card', branch_id=1)

    summary = _summary(app, day=TODAY, branch_id=1)
    assert summary['cash_received'] == 140.0     # 100 regular + 40 legacy
    assert summary['card_received'] == 260.0     # 200 regular + 60 legacy
    assert summary['expected'] == 140.0          # opening 0, nothing used/dropped/banked


def test_legacy_receipts_are_scoped_to_their_branch(app):
    """A depot only cashes up the legacy receipts filed to it; an unassigned
    receipt belongs to no depot's drawer."""
    one = _legacy_customer(app, 'Legacy One', branch_id=1)
    two = _legacy_customer(app, 'Legacy Two', branch_id=2)
    nobody = _legacy_customer(app, 'Legacy Unassigned', branch_id=None)
    _legacy_receipt(app, one, 10.0, 'cash', branch_id=1)
    _legacy_receipt(app, two, 20.0, 'cash', branch_id=2)
    _legacy_receipt(app, nobody, 30.0, 'cash')

    assert _summary(app, day=TODAY, branch_id=1)['cash_received'] == 10.0
    assert _summary(app, day=TODAY, branch_id=2)['cash_received'] == 20.0


def test_legacy_receipts_only_count_on_their_day(app):
    """Active, not-deleted receipts dated the business day count; an earlier day
    and an archived/deleted row do not."""
    customer = _legacy_customer(app, 'Legacy Day', branch_id=1)
    _legacy_receipt(app, customer, 50.0, 'cash', day=TODAY, branch_id=1)
    _legacy_receipt(app, customer, 500.0, 'cash', day=YESTERDAY, branch_id=1)
    _legacy_receipt(app, customer, 500.0, 'cash', day=TODAY, status='archived', branch_id=1)
    _legacy_receipt(app, customer, 500.0, 'cash', day=TODAY,
                    deleted_at=f'{TODAY}T12:00:00', branch_id=1)

    assert _summary(app, day=TODAY, branch_id=1)['cash_received'] == 50.0


def test_legacy_card_receipt_does_not_double_count_a_card_refund(app):
    """A legacy card receipt adds to the net card figure once; the existing card
    deposit refund still comes off it."""
    order_id = _seed_payment(app, 300.0, 'card', branch_id=1)
    _seed_deposit_refund(app, order_id, 50.0, 'card', day=TODAY)
    customer = _legacy_customer(app, 'Legacy Card', branch_id=1)
    _legacy_receipt(app, customer, 100.0, 'card', branch_id=1)

    summary = _summary(app, day=TODAY, branch_id=1)
    assert summary['card_received'] == 350.0     # (300 + 100) - 50, legacy counted once


def test_a_regular_refund_still_nets_off_before_legacy_receipts(app):
    """A negative paid payment still reduces the day's takings; the legacy
    collection is added on top, exactly once."""
    _seed_payment(app, 100.0, 'cash', branch_id=1)
    with app.app_context():
        db = get_db()
        order_id = db.execute(
            "SELECT id FROM orders WHERE order_number = 'ORD-90001'").fetchone()['id']
        db.execute(
            """INSERT INTO payments (order_id, amount, method, reference, status, payment_date,
            deleted_at, created_at) VALUES (?, -20.0, 'cash', 'refund', 'paid', ?, '', ?)""",
            (order_id, TODAY, f'{TODAY}T10:00:00'))
        db.commit()
    customer = _legacy_customer(app, 'Legacy Refund', branch_id=1)
    _legacy_receipt(app, customer, 50.0, 'cash', branch_id=1)

    assert _summary(app, day=TODAY, branch_id=1)['cash_received'] == 130.0   # 100 - 20 + 50
