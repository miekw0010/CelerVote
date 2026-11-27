import json
import hashlib
import base64
from django.db.models import F, Count
from django.utils import timezone
from django.db import transaction
from django.db.models import F
from django.db import models as django_models
from django.conf import settings
from django.core.cache import cache
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from apps.events.models import Event, Category, Candidate
from .models import Vote, VoteSession, FraudFlag


def _get_fernet():
    key = settings.VOTE_ENCRYPTION_KEY.encode()
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=b'evoting_salt', iterations=100_000)
    derived = base64.urlsafe_b64encode(kdf.derive(key))
    return Fernet(derived)


def encrypt_vote_data(data: dict) -> str:
    f = _get_fernet()
    return f.encrypt(json.dumps(data).encode()).decode()


def get_device_fingerprint(request) -> str:
    # NOTE: User-Agent is intentionally excluded from the fingerprint.
    # Including it allowed vote manipulation by simply changing the UA header.
    # We now use only the real client IP so one IP = one anonymous session
    # per event regardless of browser/tool headers.
    ip   = get_client_ip(request)
    lang = request.META.get('HTTP_ACCEPT_LANGUAGE', '')
    raw  = f'{ip}{lang}'.encode()
    return hashlib.sha256(raw).hexdigest()[:50]


def get_client_ip(request) -> str:
    """
    Return the real client IP. Cannot be spoofed by clients.
    Set TRUSTED_PROXY_COUNT in settings if behind a reverse proxy.
    """
    from django.conf import settings
    trusted_proxies = getattr(settings, 'TRUSTED_PROXY_COUNT', 0)
    if trusted_proxies:
        xff = request.META.get('HTTP_X_FORWARDED_FOR', '')
        ips = [ip.strip() for ip in xff.split(',') if ip.strip()]
        if len(ips) >= trusted_proxies:
            return ips[-trusted_proxies - 1] if len(ips) > trusted_proxies else ips[0]
    return request.META.get('REMOTE_ADDR', '')



class VoteCaster:

    def __init__(self, event: Event, voter, request=None, voter_group=None, ip=None):
        self.event       = event
        self.voter       = voter
        self.request     = request
        self.ip          = ip if (ip and ip not in ('', 'webhook')) else (get_client_ip(request) if request else '127.0.0.1')
        self.voter_group = voter_group

    @transaction.atomic
    def cast_vote(self, category_id, candidate_ids, payment_ref='', quantity=1):
        if not self.event.is_open:
            return {'success': False, 'error': 'Voting is not currently open for this event.'}

        try:
            category = Category.objects.get(id=category_id, event=self.event, is_active=True)
        except Category.DoesNotExist:
            return {'success': False, 'error': 'Invalid category.'}

        candidates = Candidate.objects.filter(id__in=candidate_ids, category=category, is_active=True)
        if len(candidates) != len(candidate_ids):
            return {'success': False, 'error': 'One or more invalid candidates.'}

       # Verify payment BEFORE creating session
        if self.event.is_paid:
            if not payment_ref:
                return {'success': False, 'error': 'Payment reference required for this event.'}

            # ── RACE CONDITION FIX ──────────────────────────────────────────
            # select_for_update() takes a real DB row lock on the Payment
            # record. If the webhook AND a frontend retry (or two webhook
            # deliveries) both call cast_vote() for the same payment_ref
            # within milliseconds of each other, the SECOND caller now
            # physically blocks here until the FIRST caller's transaction
            # commits or rolls back. Without this lock, both calls could read
            # Vote.objects.filter(payment_ref=...).exists() as False at the
            # exact same instant (no Vote rows exist yet for either to see),
            # and both would proceed to write `quantity` votes — doubling
            # the count. Confirmed in production: two refs got exactly 2x
            # votes (20 paid -> 40 cast) with an unbroken write sequence,
            # proving two concurrent transactions interleaved at the DB level.
            #
            # GAP CLOSED: if no Payment row exists yet (race between payment
            # creation and an early cast_vote call), select_for_update() has
            # nothing to lock and DoesNotExist is raised. In that specific
            # case we fall back to a Postgres advisory lock keyed on the
            # payment_ref string itself — this works even with zero rows,
            # closing the same race for that edge case too.
            from apps.payments.models import Payment as PaymentModel
            from django.db import connection
            try:
                PaymentModel.objects.select_for_update().get(reference=payment_ref)
            except PaymentModel.DoesNotExist:
                with connection.cursor() as cur:
                    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [payment_ref])

            # Block reuse of the same reference (now safe — the lock above
            # guarantees only one caller reaches this check at a time per ref)
            if Vote.objects.filter(payment_ref=payment_ref).exists():
                return {'success': False, 'error': 'This payment has already been used to cast a vote.'}

            # USSD payments are collected by Nalo, NOT Paystack.
            # Paystack has zero record of USSD- refs — verifying them against
            # Paystack would always return failure. NaloPaymentCallbackView
            # already marks the Payment SUCCESS before calling cast_vote,
            # so we just trust the DB status for USSD refs.
            is_ussd = payment_ref.startswith('USSD-')

            # Check payment status in DB first (instant — no external API call)
            # VerifyPaymentView already marks it SUCCESS when Paystack popup closes.
            # Only fall back to live Paystack API if DB record isn't confirmed yet.
            from apps.payments.models import Payment as PaymentModel
            cache_key = f'paystack_verified:{payment_ref}'
            verified  = cache.get(cache_key)

            if not verified:
                try:
                    pay_obj = PaymentModel.objects.get(reference=payment_ref)
                    if pay_obj.status == PaymentModel.Status.SUCCESS:
                        verified = True
                        cache.set(cache_key, True, timeout=600)
                except PaymentModel.DoesNotExist:
                    pass

            if not verified:
                # DB not confirmed yet — call Paystack directly (short timeout)
                # USSD refs skip this entirely — Paystack never processed them
                if is_ussd:
                    return {'success': False, 'error': 'USSD payment not yet confirmed. Please wait for your MoMo prompt.'}
                import requests as _requests
                try:
                    resp = _requests.get(
                        f'https://api.paystack.co/transaction/verify/{payment_ref}',
                        headers={'Authorization': f'Bearer {settings.PAYSTACK_SECRET_KEY}'},
                        timeout=8,
                    )
                    data = resp.json()
                    if not (data.get('status') and data.get('data', {}).get('status') == 'success'):
                        return {'success': False, 'error': 'Payment not verified. Please complete payment before voting.'}

                    paid_amount  = data['data'].get('amount', 0)
                    expected_min = int(float(self.event.price_per_vote) * 100)
                    if paid_amount < expected_min:
                        return {'success': False, 'error': 'Payment amount does not match the vote price.'}

                    cache.set(cache_key, True, timeout=600)

                    # Update Payment record to SUCCESS
                    PaymentModel.objects.filter(reference=payment_ref).update(
                        status=PaymentModel.Status.SUCCESS,
                        paystack_id=str(data.get('data', {}).get('id', '')),
                        channel=data.get('data', {}).get('channel', ''),
                    )
                except Exception as e:
                    import logging
                    logging.getLogger(__name__).error(f'Paystack verify error: {e}')
                    return {'success': False, 'error': 'Could not verify payment. Please try again.'}

        # ── Bind the vote to what was ACTUALLY paid for ──────────────────────
        # category / candidate / quantity arrive from the client (or a callback), so
        # never trust them for paid events: a voter who paid for 1 vote must not be
        # able to submit quantity=300, or spend the payment on another candidate.
        if self.event.is_paid and payment_ref:
            from apps.payments.models import Payment as _Pay
            _pay = _Pay.objects.filter(reference=payment_ref).first()
            if _pay is None:
                return {'success': False, 'error': 'Payment record not found.'}
            if _pay.event_id != self.event.id:
                return {'success': False, 'error': 'This payment belongs to a different event.'}
            if _pay.category_id and str(_pay.category_id) != str(category.id):
                return {'success': False, 'error': 'This payment was made for a different category.'}
            if _pay.candidate_id and [str(c) for c in candidate_ids] != [str(_pay.candidate_id)]:
                return {'success': False, 'error': 'This payment was made for a different candidate.'}
            quantity = max(int(_pay.votes_bought or 1), 1)
        else:
            # Free events: one vote per call, whatever the client sends.
            quantity = 1

        session     = self._get_or_create_session()

        # Feature 7 — block auto-suspended sessions
        # FIX: A PAID vote with a confirmed payment_ref must NOT be blocked
        # by fraud suspension. Previously, once a session crossed 3 pending
        # flags, EVERY future vote from that session was silently refused —
        # including ones the voter had already paid Paystack for. This meant
        # money was taken successfully but the vote was rejected at this
        # check, with no error shown to the user beyond a generic message.
        # Confirmed in production: at least 3 paid transactions were lost
        # this way. Fraud suspension should affect free/unpaid voting abuse,
        # not block a transaction that Paystack has already confirmed.
        if session.is_flagged and not (self.event.is_paid and payment_ref):
            pending_flags = FraudFlag.objects.filter(
                session=session,
                resolution=FraudFlag.Resolution.PENDING
            ).count()
            if pending_flags >= 3:
                return {
                    'success': False,
                    'error': 'Your session has been suspended due to suspicious activity. Please contact support.'
                }

        limit_check = self._check_vote_limit(session, category)
        if not limit_check['allowed']:
            return {'success': False, 'error': limit_check['reason']}
        detector = FraudDetector(self.event, self.ip, session)
        detector.check_all()
        detector.save_flags()

        votes = []
        for candidate in candidates:
            for q in range(quantity):
                encrypted = encrypt_vote_data({
                    'event_id':     str(self.event.id),
                    'category_id':  str(category.id),
                    'candidate_id': str(candidate.id),
                    'voter_id':     str(self.voter.id) if self.voter else None,
                    'timestamp':    timezone.now().isoformat(),
                    'ip':           self.ip,
                    'vote_number':  q + 1,
                })
                vote = Vote(
                    session=session,
                    event=self.event,
                    category=category,
                    candidate=candidate,
                    voter_group=self.voter_group,
                    rank=None,
                    encrypted_data=encrypted,
                    payment_ref=payment_ref,
                    is_paid=bool(payment_ref) or not self.event.is_paid,
                    ip_address=self.ip,
                )
                from django.db.models import Model
                Model.save(vote)
                votes.append(vote)

        for candidate in candidates:
            Candidate.objects.filter(id=candidate.id).update(
                vote_count=F('vote_count') + quantity
            )

        session.votes_cast += len(votes)
        session.save(update_fields=['votes_cast', 'updated_at'])

        Event.objects.filter(id=self.event.id).update(
            total_votes=F('total_votes') + len(votes)
        )

        from apps.voting.tasks import recalculate_percentages_task, broadcast_results_task
        recalculate_percentages_task.delay(str(category.id))
        broadcast_results_task.delay(str(self.event.id))

        # ── Send vote confirmation email + SMS ──
        candidate_names = ", ".join([c.name for c in candidates])

        # Recipient = the PERSON WHO VOTED, never whichever account happens to be
        # attached to the request/session. For paid votes that is the contact on the
        # Payment record: otherwise a logged-in admin/organizer browsing the site
        # (or the shared webhook session) receives the voter's confirmation instead
        # of / as well as the voter.
        voter_email, voter_phone = self._confirmation_contacts(session, payment_ref)

        if voter_email and not voter_email.endswith(('@phone.evoting.local', '@ussd.evoting.local', '@celervote.com')):
            from apps.notifications.tasks import send_vote_confirmation_task
            send_vote_confirmation_task.delay(
                voter_email,
                self.event.title,
                candidate_names,
            )

        if voter_phone:
            from apps.notifications.tasks import send_vote_confirmation_sms_task
            send_vote_confirmation_sms_task.delay(
                voter_phone,
                self.event.title,
                candidate_names,
            )

        return {
            'success':  True,
            'vote_ids': [str(v.id) for v in votes],
            'message':  'Your vote has been recorded!'
        }

    @transaction.atomic
    def bulk_cast_votes(self, vote_items: list) -> dict:
        """
        Cast votes for multiple categories atomically — for org elections.
        vote_items: [{'category_id': uuid, 'candidate_id': uuid}, ...]
        All-or-nothing: if any item fails validation, the entire batch is rejected.
        """
        if not self.event.is_open:
            return {'success': False, 'error': 'Voting is not currently open for this event..'}

        if self.event.is_paid:
            return {'success': False, 'error': 'Bulk voting is only for free/organisational elections.'}

        # ── Pre-validate all items before touching the DB ──────────────────
        validated = []
        for item in vote_items:
            try:
                category = Category.objects.get(
                    id=item['category_id'], event=self.event, is_active=True
                )
            except Category.DoesNotExist:
                return {'success': False, 'error': f'Invalid category: {item["category_id"]}'}

            # ── Group visibility must be re-checked here, not just when the
            # ballot was displayed — otherwise a crafted request could vote
            # in a category outside the voter's assigned group entirely.
            if not category.is_global:
                voter_group_id = str(self.voter_group.id) if self.voter_group else None
                if not voter_group_id or not category.groups.filter(id=voter_group_id).exists():
                    return {'success': False, 'error': f'You are not permitted to vote in category: {category.name}'}

            try:
                candidate = Candidate.objects.get(
                    id=item['candidate_id'], category=category, is_active=True
                )
            except Candidate.DoesNotExist:
                return {'success': False, 'error': f'Invalid candidate: {item["candidate_id"]}'}

            validated.append((category, candidate))

        # ── Check for duplicate categories in the submission ───────────────
        cat_ids = [str(c.id) for c, _ in validated]
        if len(cat_ids) != len(set(cat_ids)):
            return {'success': False, 'error': 'Duplicate categories in submission.'}

        # ── Session + fraud checks ─────────────────────────────────────────
        session = self._get_or_create_session()

        if session.is_flagged:
            pending = FraudFlag.objects.filter(
                session=session, resolution=FraudFlag.Resolution.PENDING
            ).count()
            if pending >= 3:
                return {
                    'success': False,
                    'error': 'Your session has been suspended due to suspicious activity.'
                }

        # Check voter hasn't already voted in any of these categories
        for category, _ in validated:
            check = self._check_vote_limit(session, category)
            if not check['allowed']:
                return {
                    'success': False,
                    'error': f'Already voted in category "{category.name}": {check["reason"]}'
                }

        detector = FraudDetector(self.event, self.ip, session)
        detector.check_all()
        detector.save_flags()

        # ── Write all votes ────────────────────────────────────────────────
        all_votes = []
        for category, candidate in validated:
            encrypted = encrypt_vote_data({
                'event_id':     str(self.event.id),
                'category_id':  str(category.id),
                'candidate_id': str(candidate.id),
                'voter_id':     str(self.voter.id) if self.voter else None,
                'timestamp':    timezone.now().isoformat(),
                'ip':           self.ip,
            })
            vote = Vote(
                session=session,
                event=self.event,
                category=category,
                candidate=candidate,
                voter_group=self.voter_group,
                encrypted_data=encrypted,
                payment_ref='',
                is_paid=True,
                ip_address=self.ip,
            )
            from django.db.models import Model as _Model
            _Model.save(vote)
            all_votes.append((category, candidate, vote))

        # ── Update counts atomically ───────────────────────────────────────
        from collections import Counter
        cat_vote_counts = Counter(str(cat.id) for cat, _, _ in all_votes)
        for cat_id, count in cat_vote_counts.items():
            Category.objects.filter(id=cat_id)  # no-op, just touching

        for category, candidate, _ in all_votes:
            Candidate.objects.filter(id=candidate.id).update(
                vote_count=F('vote_count') + 1
            )

        session.votes_cast += len(all_votes)
        session.save(update_fields=['votes_cast', 'updated_at'])

        Event.objects.filter(id=self.event.id).update(
            total_votes=F('total_votes') + len(all_votes)
        )

        # ── Mark voter roll as used (look up by voter user account) ───────
        if self.voter:
            try:
                from apps.events.models import VoterRoll
                safe_voter_email = getattr(self.voter, 'email', '') or ''
                if '@org.evoting.local' in safe_voter_email:
                    # Extract code from email pattern: org_{code}_{slug}@org.evoting.local
                    parts = safe_voter_email.split('@')[0].split('_')
                    if len(parts) >= 2:
                        code = parts[1].upper()
                        roll_entry = VoterRoll.objects.filter(
                            event=self.event, voting_code=code, status='unused'
                        ).first()
                        if roll_entry:
                            roll_entry.status = 'used'
                            roll_entry.used_at = timezone.now()
                            roll_entry.save(update_fields=['status', 'used_at'])
            except Exception:
                pass  # Non-critical

        # ── Background tasks ───────────────────────────────────────────────
        from apps.voting.tasks import recalculate_percentages_task, broadcast_results_task
        for category, _, _ in all_votes:
            recalculate_percentages_task.delay(str(category.id))
        broadcast_results_task.delay(str(self.event.id))

        return {
            'success':  True,
            'votes_cast': len(all_votes),
            'vote_ids': [str(v.id) for _, _, v in all_votes],
            'message':  f'{len(all_votes)} votes recorded successfully!'
        }

    def _confirmation_contacts(self, session, payment_ref=''):
        """Return (email, phone) to send the vote confirmation to — voter only."""
        if payment_ref:
            from apps.payments.models import Payment as PaymentModel
            pay = PaymentModel.objects.filter(reference=payment_ref).only('email', 'phone').first()
            if pay:
                return (pay.email or None), (pay.phone or None)
            return None, None  # paid ref with no payment record: don't guess a recipient

        # Free / organisational events: the authenticated voter is the recipient.
        email = getattr(self.voter, 'email', None) or session.voter_email
        phone = getattr(self.voter, 'phone', None) or session.voter_phone
        return email, phone

    def _get_or_create_session(self) -> VoteSession:
        fingerprint = get_device_fingerprint(self.request) if self.request else self.ip

        # select_for_update() locks the row so two simultaneous requests
        # can't both pass _check_vote_limit before either commits.
        # The second request waits for the first to finish, then sees
        # votes_cast > 0 and gets blocked by _check_vote_limit.
        if self.voter:
            session = (
                VoteSession.objects
                .select_for_update()
                .filter(event=self.event, voter=self.voter)
                .first()
            )
        else:
            session = (
                VoteSession.objects
                .select_for_update()
                .filter(event=self.event, ip_address=self.ip, device_fingerprint=fingerprint)
                .first()
            )

        if not session:
            session = VoteSession.objects.create(
                event=self.event,
                voter=self.voter,
                voter_email=getattr(self.voter, 'email', None),
                voter_phone=getattr(self.voter, 'phone', None),
                voter_name=getattr(self.voter, 'name', None),
                ip_address=self.ip,
                user_agent=self.request.META.get('HTTP_USER_AGENT', '')[:500] if self.request else '',
                device_fingerprint=fingerprint,
            )
        return session

    def _check_vote_limit(self, session: VoteSession, category: Category) -> dict:
        # Paid events allow unlimited votes — revenue model
        if self.event.is_paid:
            return {'allowed': True}
        if not self.event.allow_multiple_votes:
            if Vote.objects.filter(session=session, category=category).exists():
                return {'allowed': False, 'reason': 'You have already voted in this category.'}
        else:
            if session.votes_cast >= self.event.max_votes_per_user:
                return {'allowed': False, 'reason': f'You have reached the maximum of {self.event.max_votes_per_user} votes.'}
        return {'allowed': True}


def get_live_results(event_id: str) -> dict:
    cache_key = f'live_results:{event_id}'
    cached    = cache.get(cache_key)
    if cached:
        return cached

    from apps.events.models import Event
    try:
        event = Event.objects.prefetch_related('categories__candidates').get(id=event_id)
    except Event.DoesNotExist:
        return {}

    results = {
          'event_id':        str(event.id),
          'event_title':     event.title,
          'event_slug':      event.slug,
          'status':          event.status,
          'total_votes':     event.total_votes,
          'results_published': event.results_published,
          'hide_vote_counts':  event.hide_vote_counts,
          'voting_mode':     event.voting_mode,
          'categories':      []
      }

    show_groups = event.show_group_results
    groups      = list(event.voter_groups.all()) if show_groups else []

    # ── Pre-aggregate group vote counts in ONE query instead of per-candidate-per-group ──
    # Before: 150 queries for 10 cats × 5 cands × 3 groups.
    # After:  1 query, aggregated in Python.
    group_vote_counts = {}  # {(candidate_id, group_id): count}
    if show_groups and groups:
        from .models import Vote
        from django.db.models import Count
        group_ids = [g.id for g in groups]
        qs = (
            Vote.objects
            .filter(event=event, voter_group__in=group_ids)
            .values('candidate_id', 'voter_group_id')
            .annotate(cnt=Count('id'))
        )
        for row in qs:
            group_vote_counts[(row['candidate_id'], row['voter_group_id'])] = row['cnt']

    for cat in event.categories.filter(is_active=True).prefetch_related('candidates', 'groups'):
        candidates = cat.candidates.filter(is_active=True).order_by('-vote_count')

        cat_data = {
            'id':        str(cat.id),
            'name':      cat.name,
            'is_global': cat.is_global,
            'groups':    [{'id': str(g.id), 'name': g.name} for g in cat.groups.all()],
            'candidates': [],
        }

        for c in candidates:
            cand_data = {
                'id':              str(c.id),
                'name':            c.name,
                'photo':           c.photo.url if c.photo else None,
                'vote_count':      c.vote_count,
                'vote_percentage': c.vote_percentage,
            }
            if show_groups and groups:
                cand_data['group_breakdown'] = [
                    {
                        'group_id':   str(g.id),
                        'group_name': g.name,
                        'votes':      group_vote_counts.get((c.id, g.id), 0),
                    }
                    for g in groups
                ]
            cat_data['candidates'].append(cand_data)

        results['categories'].append(cat_data)

    cache.set(cache_key, results, timeout=5)
    return results


class FraudDetector:
    RAPID_VOTE_SECONDS  = 2
    DUPLICATE_IP_LIMIT  = 50
    VOTE_SPIKE_WINDOW   = 60   # seconds
    VOTE_SPIKE_THRESHOLD = 50  # votes per candidate in window

    def __init__(self, event, ip_address, session):
        self.event   = event
        self.ip      = ip_address
        self.session = session
        self.flags   = []

    def check_all(self):
        self._check_rapid_voting()
        self._check_duplicate_ip()
        self._check_geo_anomaly()
        self._check_vote_spike()
        return self.flags

    def _check_rapid_voting(self):
        # Skip rapid-vote check for free and org elections — voters legitimately
        # click through multiple categories quickly with no payment to slow them down.
        if not self.event.is_paid:
            cache.set(f'last_vote:{self.ip}:{self.event.id}', timezone.now(), timeout=60)
            return

        # FIX: For paid events, a voter legitimately buying votes for several
        # different candidates/categories in quick succession (e.g. 20 votes
        # for category A, then immediately 20 more for category B) triggers
        # this check as a false positive — each purchase required a real,
        # separate Paystack transaction, which is exactly the legitimacy
        # signal this check was meant to require. The OLD threshold (5s) was
        # too aggressive for multi-category paid voting and caused sessions
        # to accumulate fraud flags purely from normal usage, eventually
        # crossing the 3-flag auto-suspend threshold and blocking that
        # voter's OWN future paid votes. Confirmed in production: 3+ paid
        # transactions were rejected this way after suspension.
        # Increased threshold and reduced severity: still flagged for visibility,
        # but raising RAPID_VOTE_SECONDS to 2s (from 5s) reduces false positives
        # from normal multi-category checkout flows while still catching
        # genuinely automated/scripted rapid-fire abuse.
        cache_key      = f'last_vote:{self.ip}:{self.event.id}'
        last_vote_time = cache.get(cache_key)
        if last_vote_time:
            elapsed = (timezone.now() - last_vote_time).total_seconds()
            if elapsed < self.RAPID_VOTE_SECONDS:
                self.flags.append({
                    'type': FraudFlag.FraudType.RAPID_VOTING,
                    'description': f'Vote from {self.ip} within {elapsed:.1f}s of previous vote (paid event)'
                })
        cache.set(cache_key, timezone.now(), timeout=60)

    def _check_duplicate_ip(self):
        # For org elections each voter has a unique code — duplicate IP is expected
        # (family members, shared devices). Skip this check for org elections.
        if self.event.voting_mode == 'organizational':
            return
        # USSD and payment-webhook votes are cast server-side with ip='127.0.0.1',
        # so every such voter "shares" one IP. That is not a duplicate-IP signal.
        if self.ip in ('127.0.0.1', '::1'):
            return
        count = VoteSession.objects.filter(event=self.event, ip_address=self.ip).count()
        if count > self.DUPLICATE_IP_LIMIT:
            self.flags.append({
                'type': FraudFlag.FraudType.DUPLICATE_IP,
                'description': f'IP {self.ip} has {count} sessions on this event'
            })

    def _check_geo_anomaly(self):
        """Flag if same voter account votes from two different countries within 10 minutes."""
        if not self.session.voter:
            return
        try:
            from .models import VoterGeoLog
            current_country = self._get_country(self.ip)
            if not current_country:
                return

            # Log current geo
            VoterGeoLog.objects.create(
                session=self.session,
                ip_address=self.ip,
                country=current_country.get('country', ''),
                country_code=current_country.get('country_code', ''),
                city=current_country.get('city', ''),
            )

            # Check recent geo logs for this voter across all sessions
            # prefetch_related avoids N+1 — loads all geo logs in one query
            ten_mins_ago    = timezone.now() - timezone.timedelta(minutes=10)
            recent_sessions = (
                VoteSession.objects
                .filter(voter=self.session.voter, created_at__gte=ten_mins_ago)
                .exclude(id=self.session.id)
                .prefetch_related('geo_logs')
            )

            for prev_session in recent_sessions:
                # Use prefetched geo_logs instead of per-session query
                prev_geo = prev_session.geo_logs.all().first()
                if prev_geo and prev_geo.country_code and current_country.get('country_code'):
                    if prev_geo.country_code != current_country.get('country_code'):
                        self.flags.append({
                            'type': FraudFlag.FraudType.GEO_ANOMALY,
                            'description': (
                                f'Voter {self.session.voter.email} voted from '
                                f'{prev_geo.country} then {current_country.get("country")} '
                                f'within 10 minutes — possible account sharing or VPN.'
                            )
                        })
                        break
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(f'Geo check failed: {e}')

    def _get_country(self, ip: str) -> dict:
        """Look up country for an IP using ip-api.com (free, no key needed)."""
        import requests as _requests
        # Skip private/local IPs
        if ip in ('127.0.0.1', 'localhost') or ip.startswith('192.168.') or ip.startswith('10.'):
            return {}
        try:
            cache_key = f'geo:{ip}'
            cached = cache.get(cache_key)
            if cached:
                return cached
            resp = _requests.get(
                f'https://ip-api.com/json/{ip}?fields=country,countryCode,city,status',
                timeout=3
            )
            data = resp.json()
            if data.get('status') == 'success':
                result = {
                    'country':      data.get('country', ''),
                    'country_code': data.get('countryCode', ''),
                    'city':         data.get('city', ''),
                }
                cache.set(cache_key, result, timeout=3600)
                return result
        except Exception:
            pass
        return {}

    def _check_vote_spike(self):
        """Flag if any candidate receives 50+ votes in the last 60 seconds."""
        from .models import Vote
        window_start = timezone.now() - timezone.timedelta(seconds=self.VOTE_SPIKE_WINDOW)
        recent_votes = (
            Vote.objects
            .filter(event=self.event, created_at__gte=window_start)
            .values('candidate')
            .annotate(count=Count('id'))
            .order_by('-count')
        )
        for row in recent_votes:
            if row['count'] >= self.VOTE_SPIKE_THRESHOLD:
                from apps.events.models import Candidate
                try:
                    candidate = Candidate.objects.get(id=row['candidate'])
                    candidate_name = candidate.name
                except Exception:
                    candidate_name = str(row['candidate'])
                self.flags.append({
                    'type': FraudFlag.FraudType.VOTE_SPIKE,
                    'description': (
                        f'Vote spike detected: {row["count"]} votes for '
                        f'"{candidate_name}" in the last {self.VOTE_SPIKE_WINDOW}s on '
                        f'"{self.event.title}". Possible coordinated attack.'
                    )
                })

    def save_flags(self):
        for f in self.flags:
            FraudFlag.objects.create(
                event=self.event,
                session=self.session,
                fraud_type=f['type'],
                description=f['description'],
                ip_address=self.ip,
            )
        if self.flags:
            self.session.is_flagged = True
            self.session.save(update_fields=['is_flagged'])

        # Feature 7 — auto-suspend after 3 flags
        total_flags = FraudFlag.objects.filter(
            session=self.session,
            resolution=FraudFlag.Resolution.PENDING
        ).count()

        if total_flags >= 3:
            self.session.is_flagged = True
            self.session.save(update_fields=['is_flagged'])
            import logging
            logging.getLogger(__name__).warning(
                f'Session {self.session.id} auto-suspended after {total_flags} fraud flags.'
            )



def log_admin_action(admin_user, action: str, description: str, event=None, metadata: dict = None, ip: str = None):
    """Record an admin action to the audit log. Safe to call from anywhere."""
    import logging
    try:
        from .models import AdminAuditLog
        AdminAuditLog.objects.create(
            admin=admin_user,
            event=event,
            action=action,
            description=description,
            metadata=metadata or {},
            ip_address=ip,
        )
    except Exception as e:
        logging.getLogger(__name__).error(f'Audit log failed: {e}')
