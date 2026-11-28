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
        self.assertIn('Confirm your vote', out['MSG'])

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
