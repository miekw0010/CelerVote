"""
USSD regression tests.

Run with:  python manage.py test apps.ussd
Network calls (Nalo) and Celery tasks are mocked; the cache is an in-memory
one so no Redis is needed.
"""
import json
from unittest import mock

from django.core.cache import cache
from django.test import TestCase, Client, override_settings

from apps.accounts.models import User
from apps.events.models import Event, Category, Candidate
from apps.payments.models import Payment
from apps.voting.models import Vote

LOCMEM = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}


class _Resp:
    def __init__(self, code, payload):
        self.status_code, self._p, self.text = code, payload, json.dumps(payload)

    def json(self):
        return self._p


def _fake_nalo_post(url, **kwargs):
    if 'generate-payment-token' in url:
        return _Resp(200, {'success': True, 'data': {'token': 'T'}})
    if 'collection' in url:
        ref = (kwargs.get('json') or {}).get('reference', 'X')
        return _Resp(201, {'success': True, 'code': 'PAY-CRTD-0055',
                           'data': {'order_id': f'NALO-{ref}', 'status': 'PENDING'}})
    return _Resp(200, {})


def nalo_callback(ref, status='COMPLETED', **extra):
    """Shaped like Nalo's real collection callback: order_id/status/amount/... and NO reference."""
    body = {'order_id': f'NALO-{ref}', 'status': status, 'amount': '1.00',
            'charges': '0.00', 'transaction_fee': '0.00'}
    body.update(extra)
    return body


COMPLETED = {'success': True, 'status': 'COMPLETED', 'amount': 9999}


@override_settings(CACHES=LOCMEM, NALO_CLIENT_ID='Basic x', NALO_CLIENT_SECRET='s',
                   NALOPAY_MERCHANT_ID='M1', SECURE_SSL_REDIRECT=False)
class USSDTests(TestCase):

    def setUp(self):
        cache.clear()
        self.client = Client()
        patches = [
            mock.patch('apps.ussd.views._requests.post', side_effect=_fake_nalo_post),
            mock.patch('apps.voting.tasks.recalculate_percentages_task.delay'),
            mock.patch('apps.voting.tasks.broadcast_results_task.delay'),
            mock.patch('apps.notifications.tasks.send_vote_confirmation_task.delay'),
            mock.patch('apps.notifications.tasks.send_vote_confirmation_sms_task.delay'),
            mock.patch('apps.payments.models.NaloCheckoutService.check_status',
                       side_effect=lambda order_id: self.remote),
        ]
        self.remote = dict(COMPLETED)       # what Nalo's collection-status API answers
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        org = User.objects.create_user('org@example.com', 'Org')
        self.free = Event.objects.create(slug='free', title='Free', organizer=org, status='active')
        self.free_cat = Category.objects.create(event=self.free, name='Best')
        self.free_cand = Candidate.objects.create(category=self.free_cat, name='Alice')

        self.paid = Event.objects.create(slug='paid', title='Paid', organizer=org, status='active',
                                         is_paid=True, price_per_vote=1)
        self.paid_cat = Category.objects.create(event=self.paid, name='Best')
        self.paid_cand = Candidate.objects.create(category=self.paid_cat, name='Bob')

    # helpers ---------------------------------------------------------------
    def dial(self, sid, data, phone='233241234567', initial=False, with_sid=False):
        """Shaped like Nalo's documented request: no SESSIONID, MSGTYPE true on a new dial."""
        payload = {'USERID': 'u', 'MSISDN': phone, 'USERDATA': data, 'MSGTYPE': initial, 'NETWORK': 'MTN'}
        if with_sid:
            payload['SESSIONID'] = sid
        resp = self.client.post('/ussd/', data=json.dumps(payload), content_type='application/json')
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def run_steps(self, sid, steps, phone='233241234567'):
        last = None
        for i, s in enumerate(steps):
            last = self.dial(sid, s, phone, initial=(i == 0))
        return last

    def callback(self, body):
        """body: {'reference', 'status', ...extra} -> posted in Nalo's real shape."""
        body = dict(body)
        ref, status = body.pop('reference'), body.pop('status')
        return self.post_raw(nalo_callback(ref, status, **body))

    def post_raw(self, payload):
        return self.client.post('/api/v1/ussd/payment-callback/', data=json.dumps(payload),
                                content_type='application/json')

    def start_paid_payment(self, qty='3'):
        out = self.run_steps('p', ['', '1', self.paid_cand.code, qty, '1'])
        self.assertIn('Payment request sent', out['MSG'])
        return Payment.objects.get()

    # tests -----------------------------------------------------------------
    def test_works_without_sessionid_and_users_do_not_share_state(self):
        a = '233200000001'; b = '233200000002'
        self.dial('', '920', a, initial=True)
        self.dial('', '1', a)
        # b dials while a is mid-session: must get the welcome menu, not a's state
        out = self.dial('', '920', b, initial=True)
        self.assertIn('Welcome', out['MSG'])
        out = self.dial('', self.free_cand.code, a)
        self.assertIn('Confirm vote', out['MSG'])

    def test_redial_mid_session_starts_fresh(self):
        self.dial('', '920', initial=True)
        out = self.dial('', '920', initial=True)   # dial string as USERDATA, session still cached
        self.assertIn('Welcome', out['MSG'])

    def test_string_msgtype_and_userdata_echo(self):
        resp = self.client.post('/ussd/', data=json.dumps(
            {'USERID': 'u', 'MSISDN': '233200000009', 'USERDATA': '920', 'MSGTYPE': 'true'}),
            content_type='application/json')
        data = resp.json()
        self.assertIn('Welcome', data['MSG'])
        self.assertEqual(data['USERDATA'], '920')
        self.assertIs(data['MSGTYPE'], True)

    def _assert_msgs_fit(self, steps, phone):
        for i, step in enumerate(steps):
            out = self.dial('', step, phone, initial=(i == 0))
            msg = out['MSG']
            self.assertLessEqual(len(msg), 120, msg)
            self.assertTrue(msg.isascii(), f'non-GSM char in {msg!r}')

    # lists: full names, paged by what fits ------------------------------------
    def _nav_event(self, n_candidates=10, cand_name=lambda i: f'Candidate Number {i}', title='Nav Event'):
        """A newest-first free event, so the first entry of the events list is this one."""
        ev = Event.objects.create(slug='nav', title=title, organizer=self.free.organizer, status='active')
        cat = Category.objects.create(event=ev, name='Best Performer')
        cands = [Candidate.objects.create(category=cat, name=cand_name(i)) for i in range(n_candidates)]
        return ev, cat, cands

    def _walk_pages(self, first_msg, phone):
        """Follow '0. More' to the end; return every screen shown."""
        screens, msg = [first_msg], first_msg
        while '0. More' in msg:
            msg = self.dial('', '0', phone)['MSG']
            screens.append(msg)
            self.assertLessEqual(len(screens), 30, 'paging did not terminate')
        return screens

    def _items(self, screens):
        return [l.split('. ', 1)[1] for m in screens for l in m.splitlines() if l[:1].isdigit() and l[:2] != '0.']

    def test_event_list_shows_full_titles(self):
        for ev in (self.free, self.paid):
            ev.title = 'Miss Ghana Campus Awards Grand Finale 2026'      # 42 chars
            ev.save()
        out = self.run_steps('x', ['920', '2'], '233200000030')
        self.assertEqual(out['MSG'].count('Miss Ghana Campus Awards Grand Finale 2026'), 2)
        self.assertNotIn('.\n', out['MSG'].replace('2026*', '2026'))     # nothing cut with a trailing dot

    def test_candidate_list_shows_full_names_and_pages_through_all(self):
        self._nav_event(10)
        phone = '233200000031'
        out = self.run_steps('x', ['920', '2', '1', '1'], phone)       # newest event -> its category
        screens = self._walk_pages(out['MSG'], phone)
        self.assertGreater(len(screens), 1)
        for m in screens:
            self.assertLessEqual(len(m), 120, m)
        names = self._items(screens)
        self.assertEqual(names, [f'Candidate Number {i}' for i in range(10)])    # all, full, in order

    def test_pick_from_second_page_selects_the_right_candidate(self):
        _, _, cands = self._nav_event(10)
        phone = '233200000032'
        out = self.run_steps('x', ['920', '2', '1', '1'], phone)
        shown = len(self._items([out['MSG']]))
        out = self.dial('', '0', phone)                                 # page 2
        self.assertIn(f'1. {cands[shown].name}', out['MSG'])
        out = self.dial('', '1', phone)                                 # first item on page 2
        self.assertIn(cands[shown].name, out['MSG'])
        self.assertIn('Confirm vote', out['MSG'])

    def test_home_menu_order_and_contact(self):
        out = self.run_steps('h', ['920'], '233200000040')
        self.assertEqual(out['MSG'].split('\n')[1:], ['1. Quick Vote', '2. Browse and Vote', '3. Buy Tickets', '4. Contact CelerVote'])
        out = self.dial('', '4', '233200000040')
        self.assertFalse(out['MSGTYPE'])
        self.assertIn('celervote.com', out['MSG'])

    def test_bad_choices_on_a_list(self):
        self._nav_event(10)
        out = self.run_steps('x', ['920', '2', '1', '1'], '233200000033')
        shown = len(self._items([out['MSG']]))
        out = self.dial('', str(shown + 1), '233200000033')
        self.assertIn('Invalid choice', out['MSG'])
        out = self.run_steps('y', ['920', '2', '1', '1'], '233200000034')
        out = self.dial('', '0', '233200000034'); out = self.dial('', '0', '233200000034')
        out = self.dial('', '0', '233200000034')                       # past the last page
        self.assertTrue('More' in out['MSG'] or 'Invalid choice' in out['MSG'])

    def test_a_single_overlong_name_is_shortened_only_as_much_as_needed(self):
        self._nav_event(3, cand_name=lambda i: 'A' * 250 if i == 0 else f'Short {i}')
        out = self.run_steps('x', ['920', '2', '1', '1'], '233200000035')
        self.assertLessEqual(len(out['MSG']), 120)
        first = out['MSG'].splitlines()[1]
        self.assertTrue(first.startswith('1. AAA') and first.endswith('.'))

    def test_ussd_max_msg_setting_fits_more_per_page(self):
        self._nav_event(10)
        out = self.run_steps('x', ['920', '2', '1', '1'], '233200000036')
        default_count = len(self._items([out['MSG']]))
        with override_settings(USSD_MAX_MSG=160):
            out = self.run_steps('y', ['920', '2', '1', '1'], '233200000037')
            self.assertLessEqual(len(out['MSG']), 160)
            self.assertGreater(len(self._items([out['MSG']])), default_count)

    def test_every_screen_fits_limit_and_is_plain_gsm(self):
        long = 'Kwame Asante-Mensah the Third of Accra'
        for ev in (self.free, self.paid):
            ev.title = 'Miss Ghana Campus Awards Grand Finale 2026'
            ev.save()
        Candidate.objects.filter(id__in=[self.free_cand.id, self.paid_cand.id]).update(name=long)
        for c in (self.free_cat, self.paid_cat):
            c.name = 'Most Outstanding Performer of the Year'
            c.save()
        # browse: events -> (paid event is newest) category -> candidate -> qty -> confirm -> pay
        self._assert_msgs_fit(['920', '2', '1', '1', '1', '250', '1'], '233200000010')
        # browse: free event (second in the list)
        self._assert_msgs_fit(['920', '2', '2', '1', '1', '1'], '233200000014')
        # quick vote, paid and free
        self._assert_msgs_fit(['920', '1', self.paid_cand.code, '250', '1'], '233200000011')
        self._assert_msgs_fit(['920', '1', self.free_cand.code, '1'], '233200000012')

    def test_new_candidate_code_is_six_chars(self):
        self.assertEqual(len(self.free_cand.code), 6)

    def test_quick_vote_with_generated_code(self):
        out = self.run_steps('s', ['', '1', self.free_cand.code, '1'])
        self.assertIn('Vote recorded', out['MSG'])
        self.assertEqual(Vote.objects.count(), 1)

    def test_quick_vote_with_legacy_four_char_code(self):
        Candidate.objects.filter(id=self.free_cand.id).update(code='AB3X')
        out = self.run_steps('s', ['', '1', 'ab3x', '1'])
        self.assertIn('Vote recorded', out['MSG'])

    def test_unknown_code_is_a_clean_message(self):
        out = self.run_steps('s', ['', '1', 'NOPE99'])
        self.assertIn('not found', out['MSG'])

    def test_slashless_url_is_not_redirected(self):
        for url in ('/ussd', '/api/v1/ussd', '/ussd/', '/api/v1/ussd/'):
            resp = self.client.post(url, data=json.dumps({'SESSIONID': 'x', 'USERDATA': '', 'MSISDN': '1'}),
                                    content_type='application/json')
            self.assertEqual(resp.status_code, 200, url)

    def test_form_encoded_and_garbage_bodies_do_not_500(self):
        resp = self.client.post('/ussd/', data={'SESSIONID': 'f', 'USERDATA': '', 'MSISDN': '233200000000'})
        self.assertEqual(resp.status_code, 200)
        resp = self.client.post('/ussd/', data='not json', content_type='application/json')
        self.assertEqual(resp.status_code, 200)
        resp = self.client.post('/ussd/', data=json.dumps({'SESSIONID': 1, 'USERDATA': 1}),
                                content_type='application/json')
        self.assertEqual(resp.status_code, 200)

    def test_two_users_sharing_a_phone_do_not_crash(self):
        User.objects.create(email='a@example.com', name='A', phone='233200009999')
        User.objects.create(email='b@example.com', name='B', phone='233200009999')
        out = self.run_steps('d', ['', '1', self.free_cand.code, '1'], '233200009999')
        self.assertIn('Vote recorded', out['MSG'])

    def test_local_format_phone_matches_existing_user(self):
        existing = User.objects.create(email='w@example.com', name='W', phone='0241234567')
        self.run_steps('d', ['', '1', self.free_cand.code, '1'], '233241234567')
        self.assertEqual(Vote.objects.get().session.voter_id, existing.id)

    def test_many_ussd_voters_do_not_get_duplicate_ip_flags(self):
        from apps.voting.models import FraudFlag
        with mock.patch('apps.voting.services.FraudDetector.DUPLICATE_IP_LIMIT', 1):
            for i in range(4):
                self.run_steps(f'v{i}', ['', '1', self.free_cand.code, '1'], f'23320000000{i}')
        self.assertEqual(FraudFlag.objects.count(), 0)
        self.assertEqual(Vote.objects.count(), 4)

    def test_paid_flow_creates_payment_and_callback_casts_votes(self):
        pay = self.start_paid_payment('3')
        self.assertEqual((pay.status, pay.votes_bought), (Payment.Status.PENDING, 3))
        resp = self.callback({'reference': pay.reference, 'status': 'COMPLETED'})
        self.assertEqual(resp.status_code, 200)
        pay.refresh_from_db()
        self.assertEqual(pay.status, Payment.Status.SUCCESS)
        self.assertEqual(Vote.objects.filter(payment_ref=pay.reference).count(), 3)

    def test_pending_callback_is_not_a_failure(self):
        pay = self.start_paid_payment()
        self.callback({'reference': pay.reference, 'status': 'PENDING'})
        pay.refresh_from_db()
        self.assertEqual(pay.status, Payment.Status.PENDING)
        self.callback({'reference': pay.reference, 'status': 'COMPLETED'})
        self.assertEqual(Vote.objects.filter(payment_ref=pay.reference).count(), 3)

    def test_failed_callback_after_success_does_not_downgrade(self):
        pay = self.start_paid_payment()
        self.callback({'reference': pay.reference, 'status': 'COMPLETED'})
        self.callback({'reference': pay.reference, 'status': 'FAILED'})
        pay.refresh_from_db()
        self.assertEqual(pay.status, Payment.Status.SUCCESS)

    def test_failed_callback_marks_pending_payment_failed(self):
        pay = self.start_paid_payment()
        self.callback({'reference': pay.reference, 'status': 'FAILED'})
        pay.refresh_from_db()
        self.assertEqual(pay.status, Payment.Status.FAILED)
        self.assertEqual(Vote.objects.count(), 0)

    def test_duplicate_callbacks_cast_votes_once(self):
        pay = self.start_paid_payment('2')
        for _ in range(3):
            self.callback({'reference': pay.reference, 'status': 'COMPLETED'})
        self.assertEqual(Vote.objects.filter(payment_ref=pay.reference).count(), 2)

    def test_check_payment_post_cannot_confirm_an_unpaid_payment(self):
        pay = self.start_paid_payment()
        self.remote = {'success': True, 'status': 'PENDING', 'amount': 3}
        resp = self.client.post(f'/ussd/check-payment/{pay.reference}/')
        self.assertEqual(resp.status_code, 409)
        pay.refresh_from_db()
        self.assertEqual(pay.status, Payment.Status.PENDING)
        self.assertEqual(Vote.objects.count(), 0)

    def test_check_payment_post_recovers_votes_for_confirmed_payment(self):
        pay = self.start_paid_payment('2')
        Payment.objects.filter(id=pay.id).update(status=Payment.Status.SUCCESS)
        resp = self.client.post(f'/ussd/check-payment/{pay.reference}/')
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(Vote.objects.filter(payment_ref=pay.reference).count(), 2)

    def test_check_payment_post_recovers_when_nalo_confirms(self):
        pay = self.start_paid_payment('2')        # callback never arrived
        resp = self.client.post(f'/ussd/check-payment/{pay.reference}/')
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(Vote.objects.filter(payment_ref=pay.reference).count(), 2)
        pay.refresh_from_db()
        self.assertEqual(pay.status, Payment.Status.SUCCESS)

    def test_nalo_order_id_is_stored_and_callback_matches_on_it_without_reference(self):
        pay = self.start_paid_payment('2')
        self.assertEqual(pay.paystack_data['nalo_order_id'], f'NALO-{pay.reference}')
        # exactly what Nalo documents: no reference, no extra_data
        resp = self.post_raw({'order_id': f'NALO-{pay.reference}', 'status': 'COMPLETED',
                              'amount': '2.00', 'charges': '0.00', 'transaction_fee': '0.00'})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(Vote.objects.filter(payment_ref=pay.reference).count(), 2)

    def test_callback_found_via_extra_data_reference_when_order_id_unknown(self):
        pay = self.start_paid_payment('1')
        Payment.objects.filter(id=pay.id).update(paystack_data={})     # e.g. paid before this deploy
        resp = self.post_raw({'order_id': 'SOME-OTHER-ID', 'status': 'COMPLETED', 'amount': '1.00',
                              'extra_data': {'vote_reference': pay.reference}})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(Vote.objects.filter(payment_ref=pay.reference).count(), 1)

    def test_forged_completed_callback_is_ignored_when_nalo_says_pending(self):
        pay = self.start_paid_payment('3')
        self.remote = {'success': True, 'status': 'PENDING', 'amount': 3}
        self.callback({'reference': pay.reference, 'status': 'COMPLETED'})
        pay.refresh_from_db()
        self.assertEqual(pay.status, Payment.Status.PENDING)
        self.assertEqual(Vote.objects.count(), 0)

    def test_vote_charge_includes_3_percent_service_fee(self):
        sent = []

        def capture(url, **kwargs):
            sent.append(kwargs.get('json'))
            return _fake_nalo_post(url, **kwargs)

        screen = self.run_steps('f', ['', '1', self.paid_cand.code, '3'])
        self.assertIn('GHS 3.09', screen['MSG'])                        # 3 x 1.00 + 3%
        with mock.patch('apps.ussd.views._requests.post', side_effect=capture):
            out = self.dial('f', '1', '233241234567')
        self.assertIn('GHS 3.09', out['MSG'])
        coll = [p for p in sent if p and p.get('service_name') == 'MOMO_TRANSACTION'][-1]
        self.assertEqual(coll['amount'], 3.09)
        pay = Payment.objects.get(reference=coll['reference'])
        self.assertEqual(float(pay.amount), 3.0)                        # organiser revenue stays the base
        self.remote = {'success': True, 'status': 'COMPLETED', 'amount': 3.0}   # base only = underpaid
        self.callback({'reference': pay.reference, 'status': 'COMPLETED'})
        self.assertEqual(Vote.objects.count(), 0)
        self.remote = {'success': True, 'status': 'COMPLETED', 'amount': 3.09}
        self.callback({'reference': pay.reference, 'status': 'COMPLETED'})
        self.assertEqual(Vote.objects.count(), 3)

    def test_underpaid_collection_casts_nothing(self):
        pay = self.start_paid_payment('3')                              # charged GHS 3.00
        self.remote = {'success': True, 'status': 'COMPLETED', 'amount': 0.5}
        self.callback({'reference': pay.reference, 'status': 'COMPLETED'})
        self.assertEqual(Vote.objects.count(), 0)

    def test_if_nalo_status_is_unreachable_callback_gets_503_and_retry_works(self):
        pay = self.start_paid_payment('2')
        self.remote = {'success': False, 'status': 'unknown'}
        self.assertEqual(self.callback({'reference': pay.reference, 'status': 'COMPLETED'}).status_code, 503)
        self.assertEqual(Vote.objects.count(), 0)
        self.remote = dict(COMPLETED)                                   # Nalo retries later
        self.assertEqual(self.callback({'reference': pay.reference, 'status': 'COMPLETED'}).status_code, 200)
        self.assertEqual(Vote.objects.filter(payment_ref=pay.reference).count(), 2)

    def test_momo_prompt_not_sent_if_payment_row_cannot_be_saved(self):
        with mock.patch('apps.payments.models.Payment.objects.create', side_effect=RuntimeError('db down')):
            out = self.run_steps('p', ['', '1', self.paid_cand.code, '3', '1'])
        self.assertIn('Could not start payment', out['MSG'])
        self.assertFalse(out['MSGTYPE'])


# ── Ticket sales over USSD ───────────────────────────────────────────────────
from datetime import timedelta           # noqa: E402
from decimal import Decimal              # noqa: E402
from django.utils import timezone        # noqa: E402
from apps.tickets.models import TicketEvent, TicketTier, Ticket   # noqa: E402


@override_settings(CACHES=LOCMEM, NALO_CLIENT_ID='Basic x', NALO_CLIENT_SECRET='s',
                   NALOPAY_MERCHANT_ID='M1', SECURE_SSL_REDIRECT=False,
                   BACKEND_URL='https://example.test')
class USSDTicketTests(TestCase):
    PHONE = '233241234567'

    def setUp(self):
        cache.clear()
        self.client = Client()
        self.calls = []

        def fake_post(url, **kwargs):
            self.calls.append((url, kwargs.get('json')))
            return _fake_nalo_post(url, **kwargs)

        self.sms_task = mock.patch('apps.tickets.tasks.send_ticket_order_confirmation_task.apply_async').start()
        self.remote = dict(COMPLETED)
        for p in (mock.patch('apps.ussd.views._requests.post', side_effect=fake_post),
                  mock.patch('apps.payments.models.NaloCheckoutService.check_status',
                             side_effect=lambda order_id: self.remote),
                  mock.patch('apps.tickets.models.Ticket.generate_qr_code')):
            p.start()
        self.addCleanup(mock.patch.stopall)

        org = User.objects.create_user('torg@example.com', 'Org')
        now = timezone.now()
        self.event = TicketEvent.objects.create(
            title='Accra Jazz Night 2026', slug='jazz', venue='Labadi', organizer=org,
            event_date=now + timedelta(days=10), is_active=True, is_published=True)
        self.regular = TicketTier.objects.create(event=self.event, name='Regular', price=Decimal('50'), quantity=100, order=1)
        self.vip = TicketTier.objects.create(event=self.event, name='VIP', price=Decimal('150'), quantity=2, order=2)

    # helpers
    def dial(self, data, initial=False, phone=None):
        resp = self.client.post('/ussd/', data=json.dumps({
            'USERID': 'CELEVOTE', 'MSISDN': phone or self.PHONE, 'USERDATA': data,
            'MSGTYPE': initial, 'NETWORK': 'MTN'}), content_type='application/json')
        self.assertEqual(resp.status_code, 200, resp.content)
        msg = resp.json()['MSG']
        self.assertLessEqual(len(msg), 120, msg)
        self.assertTrue(msg.isascii(), msg)
        return resp.json()

    def flow(self, steps, phone=None):
        out = None
        for i, s in enumerate(steps):
            out = self.dial(s, initial=(i == 0), phone=phone)
        return out

    def buy(self, tier_pos='1', qty='3', name='Kofi Mensah', confirm='1'):
        return self.flow(['920', '3', '1', tier_pos, qty, name, confirm])

    def callback(self, ref, status='COMPLETED', **extra):
        return self.post_raw(nalo_callback(ref, status, **extra))

    def post_raw(self, payload):
        return self.client.post('/api/v1/ussd/payment-callback/', data=json.dumps(payload),
                                content_type='application/json')

    # menu / browsing
    def test_home_menu_offers_tickets(self):
        self.assertIn('3. Buy Tickets', self.dial('920', initial=True)['MSG'])

    def test_full_flow_screens_fit_and_show_total_with_fee(self):
        self.event.title = 'The Extremely Long Named Music Festival of the Year'
        self.event.save()
        self.regular.name = 'Early Bird Super Saver'
        self.regular.save()
        out = self.flow(['920', '3', '1', '1', '3', 'Kofi Mensah'])
        # 3 x 50 = 150 + 3% fee (4.50) = 154.50
        self.assertIn('Total GHS 154.50', out['MSG'])
        self.assertTrue(out['MSGTYPE'])

    def test_only_upcoming_published_events_with_stock_are_listed(self):
        org = self.event.organizer
        now = timezone.now()
        past = TicketEvent.objects.create(title='Past', slug='past', venue='v', organizer=org,
                                          event_date=now - timedelta(days=1), is_published=True)
        draft = TicketEvent.objects.create(title='Draft', slug='draft', venue='v', organizer=org,
                                           event_date=now + timedelta(days=5), is_published=False)
        soldout = TicketEvent.objects.create(title='Soldout', slug='so', venue='v', organizer=org,
                                             event_date=now + timedelta(days=5), is_published=True)
        TicketTier.objects.create(event=soldout, name='GA', price=10, quantity=0)
        for e in (past, draft):
            TicketTier.objects.create(event=e, name='GA', price=10, quantity=5)
        out = self.flow(['920', '3'])
        self.assertIn('Accra Jazz', out['MSG'])
        for hidden in ('Past', 'Draft', 'Soldout'):
            self.assertNotIn(hidden, out['MSG'])

    def test_no_events_on_sale(self):
        TicketEvent.objects.all().delete()
        out = self.flow(['920', '3'])
        self.assertIn('No tickets', out['MSG'])
        self.assertFalse(out['MSGTYPE'])

    def test_quantity_validation_and_stock_cap(self):
        self.flow(['920', '3', '1', '2'])                   # VIP: 2 left
        self.assertIn('Invalid number', self.dial('5')['MSG'])
        self.assertIn('Invalid number', self.dial('0')['MSG'])
        self.assertIn('Invalid number', self.dial('abc')['MSG'])
        self.assertIn('your name', self.dial('2')['MSG'])

    def test_name_validation(self):
        self.flow(['920', '3', '1', '1', '1'])
        self.assertIn('Enter your name', self.dial('x')['MSG'])
        self.assertIn('Enter your name', self.dial('n' * 60)['MSG'])

    def test_tier_list_shows_full_names_and_pages(self):
        for i in range(3, 10):
            TicketTier.objects.create(event=self.event, name=f'Premium Gold Package {i}', price=Decimal('75'),
                                      quantity=10, order=i)
        out = self.flow(['920', '3', '1'])
        self.assertIn('Regular GHS 50', out['MSG'])
        screens = [out['MSG']]
        while '0. More' in screens[-1]:
            screens.append(self.dial('0')['MSG'])
        names = [l.split('. ', 1)[1] for m in screens for l in m.splitlines() if l[:1].isdigit() and l[:2] != '0.']
        self.assertEqual(len(names), 9)                                # 2 original + 7 new, none hidden
        self.assertIn('Premium Gold Package 9 GHS 75', names)           # full name + price, not cut
        out = self.dial('1')                                           # pick first tier on the last page
        self.assertIn('How many tickets', out['MSG'])

    def test_ticket_event_list_shows_full_title_with_date(self):
        self.event.title = 'Accra International Jazz and Soul Festival'
        self.event.save()
        out = self.flow(['920', '3'])
        self.assertIn('Accra International Jazz and Soul Festival ' + self.event.event_date.strftime('%d%b'), out['MSG'])

    def test_cancel_creates_nothing(self):
        out = self.buy(confirm='2')
        self.assertIn('Cancelled', out['MSG'])
        self.assertEqual(Ticket.objects.count(), 0)
        self.assertEqual(self.calls, [])

    # payment
    def test_payment_prompt_amount_reference_and_callback_url(self):
        out = self.buy(qty='3')
        self.assertIn('Payment request sent', out['MSG'])
        self.assertIn('GHS 154.50', out['MSG'])
        order = Ticket.objects.get()
        self.assertEqual((order.status, order.quantity, order.buyer_name), ('pending', 3, 'Kofi Mensah'))
        self.assertEqual(order.notifications_sent['source'], 'ussd')
        self.assertTrue(order.paystack_ref.startswith('TKT-'))
        payload = [p for u, p in self.calls if 'collection' in u][0]
        self.assertEqual(payload['amount'], 154.5)
        self.assertEqual(payload['reference'], order.paystack_ref)
        self.assertEqual(payload['account_number'], '0241234567')
        self.assertEqual(payload['callback'], 'https://example.test/api/v1/ussd/payment-callback/')

    def test_callback_issues_one_ticket_per_quantity(self):
        self.buy(qty='3')
        ref = Ticket.objects.get().paystack_ref
        self.assertEqual(self.callback(ref).status_code, 200)
        paid = Ticket.objects.filter(status='paid')
        self.assertEqual(paid.count(), 3)
        self.assertEqual(len({t.ticket_code for t in paid}), 3)
        self.assertTrue(all(t.buyer_phone == self.PHONE and t.quantity == 1 for t in paid))
        self.assertEqual(self.regular.tickets_sold, 3)
        self.sms_task.assert_called_once()          # one SMS/email task for the whole order
        self.assertEqual(len(self.sms_task.call_args.kwargs['args'][0]), 3)

    def test_duplicate_callbacks_issue_tickets_once(self):
        self.buy(qty='2')
        ref = Ticket.objects.get().paystack_ref
        for _ in range(3):
            self.assertEqual(self.callback(ref).status_code, 200)
        self.assertEqual(Ticket.objects.filter(status='paid').count(), 2)
        self.sms_task.assert_called_once()

    def test_pending_then_failed_then_completed(self):
        self.buy(qty='1')
        ref = Ticket.objects.get().paystack_ref
        self.callback(ref, 'PENDING')
        self.assertEqual(Ticket.objects.get().status, 'pending')
        self.callback(ref, 'FAILED')
        self.assertEqual(Ticket.objects.get().status, 'cancelled')
        self.assertEqual(Ticket.objects.filter(status='paid').count(), 0)
        self.callback(ref, 'COMPLETED')                          # customer approved late
        self.assertEqual(Ticket.objects.filter(status='paid').count(), 1)

    def test_failed_callback_never_downgrades_paid_tickets(self):
        self.buy(qty='1')
        ref = Ticket.objects.get().paystack_ref
        self.callback(ref, 'COMPLETED')
        self.callback(ref, 'FAILED')
        self.assertEqual(Ticket.objects.filter(status='paid').count(), 1)

    def test_nalo_order_id_is_stored_on_the_order(self):
        self.buy(qty='1')
        order = Ticket.objects.get()
        self.assertEqual(order.notifications_sent['nalo_order_id'], f'NALO-{order.paystack_ref}')
        self.assertEqual(order.notifications_sent['source'], 'ussd')

    def test_real_nalo_callback_shape_without_reference_issues_tickets(self):
        self.buy(qty='2')
        order = Ticket.objects.get()
        resp = self.post_raw({'order_id': f'NALO-{order.paystack_ref}', 'status': 'COMPLETED',
                              'amount': '103.00', 'charges': '0.00', 'transaction_fee': '0.00'})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(Ticket.objects.filter(status='paid').count(), 2)

    def test_underpaid_collection_is_rejected_by_nalo_check(self):
        self.buy(qty='2')                                           # charged 2 x 50 + 3% = 103.00
        ref = Ticket.objects.get().paystack_ref
        self.remote = {'success': True, 'status': 'COMPLETED', 'amount': 102.99}
        self.callback(ref, 'COMPLETED')
        self.assertEqual(Ticket.objects.filter(status='paid').count(), 0)
        self.remote = {'success': True, 'status': 'COMPLETED', 'amount': 103.0}
        self.callback(ref, 'COMPLETED')
        self.assertEqual(Ticket.objects.filter(status='paid').count(), 2)

    def test_forged_completed_callback_issues_nothing_when_nalo_says_pending(self):
        self.buy(qty='2')
        ref = Ticket.objects.get().paystack_ref
        self.remote = {'success': True, 'status': 'PENDING', 'amount': 103}
        self.assertEqual(self.callback(ref, 'COMPLETED').status_code, 200)
        self.assertEqual(Ticket.objects.filter(status='paid').count(), 0)
        self.sms_task.assert_not_called()

    def test_if_nalo_status_is_unreachable_callback_gets_503_then_retry_works(self):
        self.buy(qty='1')
        ref = Ticket.objects.get().paystack_ref
        self.remote = {'success': False, 'status': 'unknown'}
        self.assertEqual(self.callback(ref, 'COMPLETED').status_code, 503)
        self.assertEqual(Ticket.objects.filter(status='paid').count(), 0)
        self.remote = dict(COMPLETED)
        self.assertEqual(self.callback(ref, 'COMPLETED').status_code, 200)
        self.assertEqual(Ticket.objects.filter(status='paid').count(), 1)

    def test_recovery_endpoint_issues_tickets_only_if_nalo_confirms(self):
        self.buy(qty='2')
        ref = Ticket.objects.get().paystack_ref
        self.remote = {'success': True, 'status': 'PENDING', 'amount': 103}
        self.assertEqual(self.client.post(f'/ussd/check-payment/{ref}/').status_code, 409)
        self.assertEqual(Ticket.objects.filter(status='paid').count(), 0)
        self.remote = dict(COMPLETED)
        self.assertEqual(self.client.post(f'/ussd/check-payment/{ref}/').status_code, 200)
        self.assertEqual(Ticket.objects.filter(status='paid').count(), 2)
        info = self.client.get(f'/ussd/check-payment/{ref}/').json()
        self.assertEqual(info['tickets_issued'], 2)

    def test_web_orders_cannot_be_settled_by_ussd_callback(self):
        web = Ticket.objects.create(tier=self.regular, buyer_name='Web', buyer_email='w@example.com',
                                    quantity=1, status='pending', paystack_ref='TKT-WEBORDER0001')
        # unknown Nalo order id and no reference: not found
        self.assertEqual(self.callback('TKT-WEBORDER0001', 'COMPLETED').status_code, 404)
        # naming the web order's reference in extra_data finds it, but it is not a USSD order
        resp = self.callback('TKT-WEBORDER0001', 'COMPLETED', extra_data={'reference': 'TKT-WEBORDER0001'})
        self.assertEqual(resp.status_code, 200)
        web.refresh_from_db()
        self.assertEqual(web.status, 'pending')

    def test_unknown_ticket_reference_is_404(self):
        self.assertEqual(self.callback('TKT-DOESNOTEXIST', 'COMPLETED').status_code, 404)

    def test_collection_failure_cancels_order(self):
        with mock.patch('apps.ussd.views._trigger_momo_payment', return_value=False):
            out = self.buy(qty='1')
        self.assertIn('Payment initiation failed', out['MSG'])
        self.assertEqual(Ticket.objects.get().status, 'cancelled')

    def test_sold_out_between_listing_and_payment(self):
        self.flow(['920', '3', '1', '2', '2', 'Ama Serwaa'])      # 2 VIP in the cart
        Ticket.objects.create(tier=self.vip, buyer_name='Other', buyer_email='o@example.com',
                              quantity=2, status='paid')           # someone else buys both first
        out = self.dial('1')
        self.assertIn('remaining', out['MSG'])
        self.assertEqual(Ticket.objects.filter(status='pending').count(), 0)
        self.assertEqual([c for c in self.calls if 'collection' in c[0]], [])

    def test_vote_payments_still_use_vote_flow(self):
        # a USSD- reference must never be routed to the ticket handler
        resp = self.callback('USSD-NOSUCHVOTE01', 'COMPLETED')
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(Ticket.objects.count(), 0)
