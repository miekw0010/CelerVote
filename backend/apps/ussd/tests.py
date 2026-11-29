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
        return _Resp(200, {'success': True})
    return _Resp(200, {})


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
        ]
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
        return self.client.post('/api/v1/ussd/payment-callback/', data=json.dumps(body),
                                content_type='application/json')

    def start_paid_payment(self, qty='3'):
        out = self.run_steps('p', ['', '2', self.paid_cand.code, qty, '1'])
        self.assertIn('Payment request sent', out['MSG'])
        return Payment.objects.get()

    # tests -----------------------------------------------------------------
    def test_works_without_sessionid_and_users_do_not_share_state(self):
        a = '233200000001'; b = '233200000002'
        self.dial('', '920', a, initial=True)
        self.dial('', '2', a)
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

    def test_every_menu_fits_nalo_120_char_limit(self):
        long = 'Kwame Asante-Mensah the Third of Accra'
        for ev in (self.free, self.paid):
            ev.title = 'Miss Ghana Campus Awards Grand Finale 2026'
            ev.save()
        for i in range(4):
            Event.objects.create(slug=f'x{i}', title=f'Very Long Event Title Number {i}',
                                 organizer=self.free.organizer, status='active', is_paid=bool(i % 2))
        for c in (self.free_cand, self.paid_cand):
            Candidate.objects.filter(id=c.id).update(name=long)
        self.free_cat.name = self.paid_cat.name = 'Most Outstanding Performer of the Year'
        self.free_cat.save(); self.paid_cat.save()
        # browse screens, entered at the category level so the path is deterministic
        cache.set('nalo:233200000010', {'level': 'categories', 'is_paid': False, 'event_id': str(self.free.id),
                                        'cmap': {'1': str(self.free_cat.id)}, 'network': 'MTN'}, 300)
        self._assert_msgs_fit(['1', '1', '1'], '233200000010')
        out = self.dial('', '920', '233200000013', initial=True)
        out = self.dial('', '1', '233200000013')           # events list (5 long titles)
        self.assertLessEqual(len(out['MSG']), 120, out['MSG'])
        # quick vote, paid: code -> qty -> confirm -> payment sent
        self._assert_msgs_fit(['920', '2', self.paid_cand.code, '250', '1'], '233200000011')
        # quick vote, free
        self._assert_msgs_fit(['920', '2', self.free_cand.code, '1'], '233200000012')

    def test_candidate_paging_reaches_every_candidate(self):
        for i in range(8):
            Candidate.objects.create(category=self.free_cat, name=f'Cand {i}')   # 9 total
        seen = set()
        state = {'level': 'categories', 'cmap': {'1': str(self.free_cat.id)}, 'network': 'MTN'}
        cache.set('nalo:233200000021', state, 300)
        out = self.dial('', '1', '233200000021')
        pages = 0
        while True:
            pages += 1
            seen.update(l.split('. ', 1)[1] for l in out['MSG'].splitlines() if l[:1].isdigit() and l[:2] != '0.')
            self.assertLessEqual(len(out['MSG']), 120)
            if '0. More' not in out['MSG']:
                break
            out = self.dial('', '0', '233200000021')
        self.assertEqual(pages, 2)
        self.assertEqual(len(seen), 9)

    def test_new_candidate_code_is_six_chars(self):
        self.assertEqual(len(self.free_cand.code), 6)

    def test_quick_vote_with_generated_code(self):
        out = self.run_steps('s', ['', '2', self.free_cand.code, '1'])
        self.assertIn('Vote recorded', out['MSG'])
        self.assertEqual(Vote.objects.count(), 1)

    def test_quick_vote_with_legacy_four_char_code(self):
        Candidate.objects.filter(id=self.free_cand.id).update(code='AB3X')
        out = self.run_steps('s', ['', '2', 'ab3x', '1'])
        self.assertIn('Vote recorded', out['MSG'])

    def test_unknown_code_is_a_clean_message(self):
        out = self.run_steps('s', ['', '2', 'NOPE99'])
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
        out = self.run_steps('d', ['', '2', self.free_cand.code, '1'], '233200009999')
        self.assertIn('Vote recorded', out['MSG'])

    def test_local_format_phone_matches_existing_user(self):
        existing = User.objects.create(email='w@example.com', name='W', phone='0241234567')
        self.run_steps('d', ['', '2', self.free_cand.code, '1'], '233241234567')
        self.assertEqual(Vote.objects.get().session.voter_id, existing.id)

    def test_many_ussd_voters_do_not_get_duplicate_ip_flags(self):
        from apps.voting.models import FraudFlag
        with mock.patch('apps.voting.services.FraudDetector.DUPLICATE_IP_LIMIT', 1):
            for i in range(4):
                self.run_steps(f'v{i}', ['', '2', self.free_cand.code, '1'], f'23320000000{i}')
        self.assertEqual(FraudFlag.objects.count(), 0)
        self.assertEqual(Vote.objects.count(), 4)

    def test_paid_flow_creates_payment_and_callback_casts_votes(self):
        pay = self.start_paid_payment('3')
        self.assertEqual((pay.status, pay.votes_bought), (Payment.Status.PENDING, 3))
        resp = self.callback({'reference': pay.reference, 'status': 'COMPLETED', 'order_id': 'nalo-internal'})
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

    def test_momo_prompt_not_sent_if_payment_row_cannot_be_saved(self):
        with mock.patch('apps.payments.models.Payment.objects.create', side_effect=RuntimeError('db down')):
            out = self.run_steps('p', ['', '2', self.paid_cand.code, '3', '1'])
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
        for p in (mock.patch('apps.ussd.views._requests.post', side_effect=fake_post),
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
        return self.client.post('/api/v1/ussd/payment-callback/',
                                data=json.dumps({'reference': ref, 'status': status, **extra}),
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
        self.assertEqual(order.notifications_sent, {'source': 'ussd'})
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

    def test_amount_below_ticket_price_is_rejected(self):
        self.buy(qty='2')
        ref = Ticket.objects.get().paystack_ref
        self.callback(ref, 'COMPLETED', amount='1.00')
        self.assertEqual(Ticket.objects.filter(status='paid').count(), 0)
        self.callback(ref, 'COMPLETED', amount='103.00')         # 2 x 50 + 3% fee
        self.assertEqual(Ticket.objects.filter(status='paid').count(), 2)

    def test_net_of_fee_amount_still_accepted(self):
        self.buy(qty='2')
        self.callback(Ticket.objects.get().paystack_ref, 'COMPLETED', amount='100')
        self.assertEqual(Ticket.objects.filter(status='paid').count(), 2)

    def test_web_orders_cannot_be_settled_by_ussd_callback(self):
        web = Ticket.objects.create(tier=self.regular, buyer_name='Web', buyer_email='w@example.com',
                                    quantity=1, status='pending', paystack_ref='TKT-WEBORDER0001')
        self.assertEqual(self.callback('TKT-WEBORDER0001', 'COMPLETED').status_code, 200)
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
