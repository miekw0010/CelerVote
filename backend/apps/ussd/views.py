"""
USSD Handler — Nalo Solutions
────────────────────────────────────────────────────────────────
Free events:  dial → select/enter code → confirm → vote cast instantly
Paid events:  dial → enter code → enter quantity → Nalo triggers MoMo
              prompt on phone → user approves → Nalo callback → vote cast

Nalo POST fields:  USERID, MSISDN, USERDATA, MSGTYPE, SESSIONID, NETWORK
Response fields:   USERID, MSISDN, MSG, MSGTYPE (true=continue, false=end)
────────────────────────────────────────────────────────────────
"""
import json
import logging
import uuid
import hmac
import hashlib

import requests as _requests
from django.conf import settings
from django.core.cache import cache
from django.http import JsonResponse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

logger = logging.getLogger(__name__)

SESSION_TTL = 300   # 5 minutes USSD session state
PAYMENT_TTL = 1800  # 30 minutes pending payment state

NALO_TOKEN_URL   = 'https://api.nalopay.com/clientapi/generate-payment-token/'
NALO_COLLECT_URL = 'https://api.nalopay.com/clientapi/collection/'


# ── Session helpers ───────────────────────────────────────────────────────────
def gs(sid):       return cache.get(f'nalo:{sid}', {})
def ss(sid, data): cache.set(f'nalo:{sid}', data, timeout=SESSION_TTL)
def cs(sid):       cache.delete(f'nalo:{sid}')


def cont(uid, msisdn, msg):
    return JsonResponse({"USERID": uid, "MSISDN": msisdn, "MSG": msg, "MSGTYPE": True})


def end(uid, msisdn, msg):
    return JsonResponse({"USERID": uid, "MSISDN": msisdn, "MSG": msg, "MSGTYPE": False})


def _get_nalo_token():
    """Get a fresh Nalo API token (no caching to avoid expiration)."""
    auth_key = getattr(settings, 'NALO_CLIENT_ID', '')
    merchant_id = getattr(settings, 'NALOPAY_MERCHANT_ID', '')
    
    logger.info(f'Nalo token: auth_key={bool(auth_key)}, merchant_id={bool(merchant_id)}')
    
    if not auth_key:
        logger.error('NALO_CLIENT_ID missing from environment')
        return None
    
    try:
        payload = {'merchant_id': merchant_id}
        
        resp = _requests.post(
            NALO_TOKEN_URL,
            headers={
                'Authorization': auth_key,
                'Content-Type': 'application/json',
            },
            json=payload,
            timeout=10,
        )
        logger.info(f'Nalo token response status: {resp.status_code}')
        
        if resp.status_code != 200:
            logger.warning(f'Nalo token HTTP error: {resp.status_code} - {resp.text[:200]}')
            return None
        
        data = resp.json()
        logger.info(f'Nalo token response: success={data.get("success")}')
        
        # Extract token from response
        token = None
        if data.get('success') and data.get('data', {}).get('token'):
            token = data['data']['token']
        elif data.get('token'):
            token = data['token']
        
        if token:
            logger.info(f'Fresh Nalo token obtained')
            return token
        
        logger.error(f'Nalo: could not extract token from response')
        return None
        
    except Exception as e:
        logger.error(f'Nalo token error: {e}')
        return None


def _generate_trans_hash(merchant_id, account_number, amount, reference):
    """
    Generate HMAC SHA256 hash for NALOPAY verification.
    Order of fields: merchant_id, account_number, amount, reference
    Amount must have exactly 2 decimal places (e.g., "1.00", "0.50")
    """
    client_secret = getattr(settings, 'NALO_CLIENT_SECRET', '')
    if not client_secret:
        logger.error('NALO_CLIENT_SECRET missing for trans_hash generation')
        return ''
    
    # Format amount with EXACTLY TWO decimal places
    amount_str = f"{float(amount):.2f}"
    
    # Concatenate fields in the required order (NO separators)
    message = f"{merchant_id}{account_number}{amount_str}{reference}"
    
    logger.info(f"trans_hash message: {message}")
    
    # Generate HMAC SHA256
    trans_hash = hmac.new(
        client_secret.encode(),
        message.encode(),
        hashlib.sha256
    ).hexdigest()
    
    logger.info(f'Generated trans_hash for {reference}: {trans_hash[:32]}...')
    return trans_hash


def _trigger_momo_payment(msisdn, amount, reference, description, account_name, network="MTN"):
    """
    Trigger a MoMo collection prompt on the user's phone via Nalo.
    Returns True if the request was accepted (payment is pending).
    """
    token = _get_nalo_token()
    if not token:
        logger.error('Nalo: could not get API token')
        return False
    
    try:
        clean_phone = msisdn.replace('+', '').replace(' ', '')
        
        if clean_phone.startswith('233'):
            account_number = '0' + clean_phone[3:]
        elif clean_phone.startswith('0'):
            account_number = clean_phone
        else:
            account_number = clean_phone
        
        network_map = {
            'MTN': 'MTN',
            'VODAFONE': 'TELECEL',
            'VODA': 'TELECEL',
            'AIRTELTIGO': 'AT',
            'TIGO': 'AT',
            'AIRTEL': 'AT',
        }
        
        network_value = network_map.get(network.upper(), 'MTN')
        amount_decimal = round(float(amount), 2)
        merchant_id = getattr(settings, 'NALOPAY_MERCHANT_ID', '')
        trans_hash = _generate_trans_hash(merchant_id, account_number, amount_decimal, reference)
        
        payload = {
            'merchant_id': merchant_id,
            'service_name': 'MOMO_TRANSACTION',
            'trans_hash': trans_hash,
            'account_number': account_number,
            'account_name': account_name,
            'network': network_value,
            'amount': amount_decimal,
            'reference': reference,
            'callback': getattr(settings, 'BACKEND_URL', 'https://celervote.up.railway.app').rstrip('/') + '/api/v1/ussd/payment-callback/',
            'description': description,
            'extra_data': {
                'source': 'ussd',
                'vote_reference': reference,
                'platform': 'celervote'
            }
        }
        
        headers = {
            'Content-Type': 'application/json',
            'token': token
        }
        
        logger.info(f'Nalo collection payload: {payload}')
        
        resp = _requests.post(
            NALO_COLLECT_URL,
            json=payload,
            headers=headers,
            timeout=15,
        )
        
        logger.info(f'Nalo collection response: {resp.status_code} - {resp.text[:500]}')
        
        if resp.status_code in (200, 201, 202):
            data = resp.json()
            if data.get('success'):
                logger.info(f'Nalo payment initiated: {reference}')
                return True
            else:
                logger.warning(f'Nalo collection failed: {data.get("code")} - {data.get("error")}')
                return False
        
        logger.warning(f'Nalo collection HTTP error: {resp.status_code}')
        return False
        
    except Exception as e:
        logger.error(f'Nalo collection error: {e}')
        return False


def _clean_phone(phone):
    return str(phone or '').strip().replace(' ', '').replace('+', '')


def _get_ussd_user(phone, name=None):
    """
    Find or create the User behind a USSD phone number.

    User.phone is NOT unique, so get_or_create(phone=...) raises
    MultipleObjectsReturned as soon as two accounts share a number (e.g. a web
    account plus a USSD one). That used to surface as a 500 to Nalo. We take the
    oldest match instead, and also match the 0XXXXXXXXX / 233XXXXXXXXX variants.
    """
    from django.db import IntegrityError
    from apps.accounts.models import User

    clean = _clean_phone(phone)
    variants = {clean}
    if clean.startswith('233') and len(clean) > 3:
        variants.add('0' + clean[3:])
    elif clean.startswith('0') and len(clean) > 1:
        variants.add('233' + clean[1:])

    user = User.objects.filter(phone__in=variants).order_by('created_at').first()
    if user:
        return user

    try:
        return User.objects.create(
            phone=clean,
            email=f'{clean}@ussd.evoting.local',
            name=name or clean,
            is_verified=True,
        )
    except IntegrityError:
        # Email is unique: a concurrent request (or an earlier USSD user whose
        # phone was edited) already owns it.
        return User.objects.get(email=f'{clean}@ussd.evoting.local')


def _send_sms_confirmation(msisdn, cand_name, qty, reference):
    """Send SMS to voter after successful MoMo payment and vote cast."""
    if not msisdn:
        return
    
    try:
        msg = f"CelerVote: Your {qty} vote(s) for {cand_name} have been recorded! Ref: {reference[-8:]}. Thank you."
        
        token = _get_nalo_token()
        if not token:
            logger.info(f'SMS not sent (no token): {msg}')
            return
        
        headers = {
            'Content-Type': 'application/json',
            'token': token
        }
        
        clean_phone = msisdn.replace('+', '').replace(' ', '')
        
        _requests.post(
            'https://api.nalopay.com/clientapi/sms/',
            json={'msisdn': clean_phone, 'message': msg},
            headers=headers,
            timeout=8,
        )
        logger.info(f'SMS sent to {msisdn}')
    except Exception as e:
        logger.warning(f'SMS confirmation failed: {e}')


# ── Main USSD view ────────────────────────────────────────────────────────────
@method_decorator(csrf_exempt, name='dispatch')
class USSDView(View):

    def get(self, request):
        # Health check for browsers / uptime monitors. Nalo itself POSTs.
        return JsonResponse({'status': 'ok', 'service': 'ussd', 'method': 'POST required for sessions'})

    def post(self, request):
        # ── DEBUG: log the raw payload exactly as Nalo/MTN sent it ──
        # This tells us whether the "Invalid/Unknown Account" error happens
        # before the request reaches us (no log line) or after we respond.
        try:
            logger.info(f'RAW NALO BODY: {request.body!r}')
        except Exception:
            logger.info('RAW NALO BODY: <could not read body>')

        try:
            body = json.loads(request.body)
            if not isinstance(body, dict):
                raise ValueError('body is not an object')
        except Exception:
            body = request.POST.dict()

        uid        = body.get('USERID', '')
        msisdn     = body.get('MSISDN', '')
        # Nalo's documented request is only USERID/MSISDN/USERDATA/MSGTYPE and says
        # "the only unique parameter is the msisdn", so there may be no SESSIONID.
        # Without this fallback every subscriber shared one session key ('').
        session_id = str(body.get('SESSIONID') or msisdn or '')

        # Never let an unhandled exception become an HTTP 500: Nalo shows the
        # subscriber a generic failure and the real error is only in the logs.
        try:
            resp = self._handle(body, uid, msisdn, session_id)
            # Nalo's sample response echoes USERDATA back; include it.
            data = json.loads(resp.content)
            data['USERDATA'] = str(body.get('USERDATA') or '')
            return JsonResponse(data)
        except Exception:
            logger.exception(f'USSD unhandled error | sid={session_id} | msisdn={msisdn}')
            try:
                cs(session_id)
            except Exception:
                pass
            return end(uid, msisdn, "Service temporarily unavailable.\nPlease try again shortly.")

    def _handle(self, body, uid, msisdn, session_id):
        userdata   = str(body.get('USERDATA') or '').strip()
        network    = body.get('NETWORK') or 'MTN'

        logger.info(f'NALO | sid={session_id} | msisdn={msisdn} | data={userdata!r} | net={network}')

        state = gs(session_id)

        # MSGTYPE true = a brand-new dial (USERDATA is then the dial string, e.g.
        # "920"), false = a reply inside a session. Trusting it means a redial
        # within the 5-min state TTL starts fresh instead of reading the dial
        # string as a menu choice ("Invalid choice").
        raw_type = body.get('MSGTYPE')
        is_initial = str(raw_type).strip().lower() in ('true', '1') if raw_type is not None else False

        if is_initial or not userdata or not state:
            cs(session_id)
            ss(session_id, {'level': 'home', 'network': network})
            return cont(uid, msisdn,
                "Welcome to CelerVote\n"
                "1. Browse & Vote\n"
                "2. Quick Vote (enter code)"
            )

        level = state.get('level')

        if level == 'home':
            if userdata == '1':
                return self._show_events(uid, msisdn, session_id, state)
            elif userdata == '2':
                ss(session_id, {'level': 'quick_code', 'network': network})
                return cont(uid, msisdn, "Enter the 6-character\ncandidate code:")
            return end(uid, msisdn, "Invalid choice. Dial again.")

        if level == 'quick_code':
            return self._handle_quick_code(uid, msisdn, session_id, state, userdata, network)
        if level == 'quick_qty':
            return self._handle_quick_qty(uid, msisdn, session_id, state, userdata, network)
        if level == 'quick_confirm':
            return self._handle_quick_confirm(uid, msisdn, session_id, state, userdata, msisdn, network)

        if level == 'events':
            return self._handle_event_choice(uid, msisdn, session_id, state, userdata, network)
        if level == 'categories':
            return self._handle_category_choice(uid, msisdn, session_id, state, userdata, network)
        if level == 'candidates':
            return self._handle_candidate_choice(uid, msisdn, session_id, state, userdata, network)
        if level == 'browse_qty':
            return self._handle_browse_qty(uid, msisdn, session_id, state, userdata, network)
        if level == 'confirm':
            return self._handle_confirmation(uid, msisdn, session_id, state, userdata, msisdn, network)

        return end(uid, msisdn, "Session expired. Dial again.")

    def _handle_quick_code(self, uid, msisdn, session_id, state, userdata, network):
        code = userdata.upper().strip().lstrip('#')
        # Codes are 6 chars, but candidates created before the generator was
        # fixed have 4-char codes, so accept 4-6 and let the lookup decide.
        if not code.isalnum() or not (4 <= len(code) <= 6):
            return end(uid, msisdn, "Invalid code.\nCodes are 4-6 letters/numbers.\nDial again.")

        from apps.events.models import Candidate
        try:
            candidate = Candidate.objects.select_related(
                'category__event'
            ).get(code=code, is_active=True)
        except Candidate.DoesNotExist:
            return end(uid, msisdn, f"Code {code} not found.\nCheck the code and dial again.")
        except Candidate.MultipleObjectsReturned:
            return end(uid, msisdn, "Code conflict. Vote via:\ncelervote.com")

        event    = candidate.category.event
        category = candidate.category

        if event.status != 'active':
            return end(uid, msisdn, f"{event.title}\nVoting is not currently active.")

        state.update({
            'event_id':   str(event.id),
            'cat_id':     str(category.id),
            'cand_id':    str(candidate.id),
            'cand_name':  candidate.name,
            'cand_code':  candidate.code,
            'event_name': event.title,
            'cat_name':   category.name,
            'is_paid':    event.is_paid,
            'price':      str(event.price_per_vote) if event.is_paid else '0',
            'network':    network,
        })

        if event.is_paid:
            state['level'] = 'quick_qty'
            ss(session_id, state)
            return cont(uid, msisdn,
                f"Candidate: {candidate.name}\n"
                f"Event: {event.title}\n"
                f"Price: GHS {event.price_per_vote}/vote\n\n"
                f"Enter number of votes:"
            )
        else:
            state['level'] = 'quick_confirm'
            ss(session_id, state)
            return cont(uid, msisdn,
                f"Confirm your vote:\n"
                f"Event: {event.title}\n"
                f"Category: {category.name}\n"
                f"Candidate: {candidate.name}\n\n"
                f"1. Confirm\n"
                f"2. Cancel"
            )

    def _handle_quick_qty(self, uid, msisdn, session_id, state, userdata, network):
        return self._handle_qty_input(uid, msisdn, session_id, state, userdata, network, next_level='quick_confirm')

    def _handle_quick_confirm(self, uid, msisdn, session_id, state, userdata, phone, network):
        if userdata == '2':
            cs(session_id)
            return end(uid, msisdn, "Vote cancelled.\nThank you.")
        if userdata != '1':
            return end(uid, msisdn, "Invalid input. Dial again.")
        return self._cast_or_pay(uid, msisdn, session_id, state, phone, network)

    def _show_events(self, uid, msisdn, session_id, state):
        from apps.events.models import Event
        events = list(Event.objects.filter(status='active').order_by('-created_at')[:5])
        if not events:
            return end(uid, msisdn, "No active events right now.\nTry again later.")

        msg  = "Select an event:\n"
        emap = {}
        for i, e in enumerate(events, 1):
            paid_tag = " [Paid]" if e.is_paid else ""
            msg += f"{i}. {e.title}{paid_tag}\n"
            emap[str(i)] = str(e.id)

        state.update({'level': 'events', 'emap': emap})
        ss(session_id, state)
        return cont(uid, msisdn, msg.strip())

    def _handle_event_choice(self, uid, msisdn, session_id, state, userdata, network):
        emap = state.get('emap', {})
        if userdata not in emap:
            return end(uid, msisdn, "Invalid choice. Dial again.")

        from apps.events.models import Event, Category
        try:
            event = Event.objects.get(id=emap[userdata])
        except Event.DoesNotExist:
            return end(uid, msisdn, "Event not found.")

        cats = list(Category.objects.filter(event=event, is_active=True)[:5])
        if not cats:
            return end(uid, msisdn, "No categories available.")

        msg  = f"{event.title}\nSelect category:\n"
        cmap = {}
        for i, c in enumerate(cats, 1):
            msg += f"{i}. {c.name}\n"
            cmap[str(i)] = str(c.id)

        state.update({
            'level':      'categories',
            'event_id':   str(event.id),
            'event_name': event.title,
            'is_paid':    event.is_paid,
            'price':      str(event.price_per_vote) if event.is_paid else '0',
            'cmap':       cmap,
            'network':    network,
        })
        ss(session_id, state)
        return cont(uid, msisdn, msg.strip())

    def _handle_category_choice(self, uid, msisdn, session_id, state, userdata, network):
        cmap = state.get('cmap', {})
        if userdata not in cmap:
            return end(uid, msisdn, "Invalid choice. Dial again.")

        from apps.events.models import Category, Candidate
        try:
            cat = Category.objects.get(id=cmap[userdata])
        except Category.DoesNotExist:
            return end(uid, msisdn, "Category not found.")

        cands = list(Candidate.objects.filter(category=cat, is_active=True)[:8])
        if not cands:
            return end(uid, msisdn, "No candidates available.")

        msg     = f"{cat.name}\nSelect candidate:\n"
        candmap = {}
        for i, cand in enumerate(cands, 1):
            code = f" [{cand.code}]" if cand.code else ""
            msg += f"{i}. {cand.name}{code}\n"
            candmap[str(i)] = str(cand.id)

        state.update({
            'level':    'candidates',
            'cat_id':   str(cat.id),
            'cat_name': cat.name,
            'candmap':  candmap,
            'network':  network,
        })
        ss(session_id, state)
        return cont(uid, msisdn, msg.strip())

    def _handle_candidate_choice(self, uid, msisdn, session_id, state, userdata, network):
        candmap = state.get('candmap', {})
        if userdata not in candmap:
            return end(uid, msisdn, "Invalid choice. Dial again.")

        from apps.events.models import Candidate
        try:
            cand = Candidate.objects.get(id=candmap[userdata])
        except Candidate.DoesNotExist:
            return end(uid, msisdn, "Candidate not found.")

        state.update({
            'cand_id':   str(cand.id),
            'cand_name': cand.name,
            'cand_code': cand.code or '',
            'network':   network,
        })

        if state.get('is_paid'):
            state['level'] = 'browse_qty'
            ss(session_id, state)
            price = state.get('price', '0')
            return cont(uid, msisdn,
                f"Candidate: {cand.name}\n"
                f"Price: GHS {price}/vote\n\n"
                f"Enter number of votes:"
            )
        else:
            state['level'] = 'confirm'
            ss(session_id, state)
            return cont(uid, msisdn,
                f"Confirm vote:\n{cand.name}\n"
                f"Code: #{cand.code}\n\n"
                f"1. Confirm\n2. Cancel"
            )

    def _handle_browse_qty(self, uid, msisdn, session_id, state, userdata, network):
        return self._handle_qty_input(uid, msisdn, session_id, state, userdata, network, next_level='confirm')

    def _handle_confirmation(self, uid, msisdn, session_id, state, userdata, phone, network):
        if userdata == '2':
            cs(session_id)
            return end(uid, msisdn, "Vote cancelled.\nThank you.")
        if userdata != '1':
            return end(uid, msisdn, "Invalid input. Dial again.")
        return self._cast_or_pay(uid, msisdn, session_id, state, phone, network)

    def _handle_qty_input(self, uid, msisdn, session_id, state, userdata, network, next_level):
        try:
            qty = int(userdata.strip())
            if qty < 1 or qty > 300:
                raise ValueError
        except ValueError:
            return cont(uid, msisdn, "Invalid number.\nEnter number of votes (1-300):")

        price = float(state.get('price', 0))
        total = price * qty
        cand_name = state.get('cand_name', 'Candidate')

        state.update({
            'level':    next_level,
            'quantity': qty,
            'total':    total,
            'network':  network,
        })
        ss(session_id, state)

        return cont(uid, msisdn,
            f"Candidate: {cand_name}\n"
            f"Votes: {qty}\n"
            f"Total: GHS {total:.2f}\n\n"
            f"Payment will be charged\nto your MoMo wallet.\n\n"
            f"1. Confirm & Pay\n"
            f"2. Cancel"
        )

    def _cast_or_pay(self, uid, msisdn, session_id, state, phone, network):
        if state.get('is_paid'):
            return self._initiate_payment(uid, msisdn, session_id, state, phone, network)
        return self._cast_vote(uid, msisdn, session_id, state, phone)

    def _initiate_payment(self, uid, msisdn, session_id, state, phone, network):
        qty   = state.get('quantity', 1)
        total = state.get('total', 0)
        ref   = f'USSD-{uuid.uuid4().hex[:12].upper()}'
        cand_name = state.get('cand_name', 'Voter')

        clean = _clean_phone(phone)
        user = _get_ussd_user(phone)

        account_name = user.name or 'CelerVote User'

        pending = {
            'reference':  ref,
            'msisdn':     phone,
            'event_id':   state.get('event_id'),
            'cat_id':     state.get('cat_id'),
            'cand_id':    state.get('cand_id'),
            'cand_name':  cand_name,
            'quantity':   qty,
            'total':      total,
            'network':    network,
        }
        # The Payment row MUST exist before we charge anyone: cast_vote() for a
        # paid event refuses to run without it, so a charge with no row = money
        # taken and no vote. If we can't record it, don't send the MoMo prompt.
        try:
            from apps.events.models import Event
            from apps.payments.models import Payment

            event = Event.objects.get(id=state['event_id'])
            Payment.objects.create(
                user=user,
                event=event,
                reference=ref,
                amount=total,
                currency=event.currency,
                votes_bought=qty,
                email=user.email,
                phone=clean,
                category_id=state.get('cat_id'),
                candidate_id=state.get('cand_id'),
            )
        except Exception:
            logger.exception('USSD payment DB record failed; not charging')
            cs(session_id)
            return end(uid, msisdn, "Could not start payment.\nPlease try again later\nor vote via: celervote.com")

        cache.set(f'ussd_payment:{ref}', pending, timeout=PAYMENT_TTL)

        ok = _trigger_momo_payment(
            msisdn=phone,
            amount=total,
            reference=ref,
            description=f'CelerVote: {qty} vote(s) for {cand_name}',
            account_name=account_name,
            network=network,
        )

        cs(session_id)

        if ok:
            return end(uid, msisdn,
                f"Payment request sent!\n"
                f"Amount: GHS {total:.2f}\n\n"
                f"Approve the MoMo prompt\non your phone to cast\nyour {qty} vote(s).\n\n"
                f"Ref: {ref[-8:]}"
            )
        else:
            cache.delete(f'ussd_payment:{ref}')
            return end(uid, msisdn,
                "Payment initiation failed.\n"
                "Please try again or\nvote via: celervote.com"
            )

    def _cast_vote(self, uid, msisdn, session_id, state, phone):
        from apps.events.models import Event, Category, Candidate

        try:
            event     = Event.objects.get(id=state.get('event_id'))
            category  = Category.objects.get(id=state.get('cat_id'))
            candidate = Candidate.objects.get(id=state.get('cand_id'))
        except Exception as e:
            logger.error(f'USSD cast_vote lookup: {e}')
            cs(session_id)
            return end(uid, msisdn, "Error processing vote.\nPlease try again.")

        user = _get_ussd_user(phone)

        from apps.voting.services import VoteCaster
        try:
            result = VoteCaster(event, user, request=None, ip='127.0.0.1').cast_vote(
                category_id=str(category.id),
                candidate_ids=[str(candidate.id)],
            )
        except Exception as e:
            logger.error(f'USSD VoteCaster: {e}')
            cs(session_id)
            return end(uid, msisdn, "Error recording vote.\nPlease try again.")

        cs(session_id)
        cand_name = state.get('cand_name', 'Candidate')

        if result.get('success'):
            return end(uid, msisdn, f"Vote recorded! ✓\n{cand_name}\nThank you for voting\non CelerVote!")
        else:
            err = result.get('error', '')
            if 'already' in err.lower():
                return end(uid, msisdn, "You already voted\nin this category.")
            return end(uid, msisdn, f"Vote failed.\n{err}\nTry again.")


# ── Nalo MoMo Payment Callback ────────────────────────────────────────────────
@method_decorator(csrf_exempt, name='dispatch')
class NaloPaymentCallbackView(View):

    def post(self, request):
        try:
            body = json.loads(request.body)
        except Exception:
            body = request.POST.dict()

        logger.info(f'Nalo callback received: {body}')

        reference = body.get('reference') or body.get('ref') or body.get('externalRef') or body.get('order_id', '')
        status = str(body.get('status', '')).lower()

        # Nalo sends COMPLETED / PENDING / FAILED (see NaloCheckoutWebhookView).
        # PENDING is an interim notification, NOT a failure: previously anything
        # that wasn't a success word was written to the DB as a permanent FAILED.
        success_states = {'success', 'successful', 'completed', 'paid', 'approved', 'true', '1'}
        failed_states  = {'failed', 'failure', 'cancelled', 'canceled', 'declined',
                          'rejected', 'expired', 'error', 'false', '0'}

        if status not in success_states:
            if status in failed_states:
                logger.warning(f'Nalo callback: payment failed for ref={reference}, status={status}')
                try:
                    from apps.payments.models import Payment
                    # Only a still-pending payment may be marked failed; never
                    # downgrade a payment that already succeeded.
                    Payment.objects.filter(
                        reference=reference, status=Payment.Status.PENDING
                    ).update(status=Payment.Status.FAILED, paystack_data=body)
                except Exception:
                    logger.exception('Nalo callback: could not mark payment failed')
            else:
                logger.info(f'Nalo callback: interim status={status!r} for ref={reference}; no action')
            return JsonResponse({'status': 'noted'})

        pending = cache.get(f'ussd_payment:{reference}')
        if not pending:
            try:
                from apps.payments.models import Payment as PaymentModel
                pay_obj = PaymentModel.objects.get(reference=reference)
                pending = {
                    'reference': reference,
                    'event_id':  str(pay_obj.event_id),
                    'cat_id':    str(pay_obj.category_id),
                    'cand_id':   str(pay_obj.candidate_id),
                    'quantity':  pay_obj.votes_bought or 1,
                    'msisdn':    pay_obj.phone or '',
                    'cand_name': '',
                    'network':   'MTN',
                }
            except Exception as e:
                logger.error(f'Nalo callback: no pending payment found for ref={reference}: {e}')
                return JsonResponse({'status': 'error', 'message': 'reference not found'}, status=404)

        try:
            from apps.payments.models import Payment as PaymentModel
            PaymentModel.objects.filter(reference=reference).update(
                status=PaymentModel.Status.SUCCESS,
                paystack_data=body,
            )
        except Exception as e:
            logger.warning(f'Nalo callback: payment status update failed: {e}')

        from apps.voting.models import Vote

        # ── RACE CONDITION FIX ────────────────────────────────────────────
        # Nalo sometimes fires the callback twice within milliseconds.
        # Without a mutex, both calls read Vote.exists()=False simultaneously,
        # both proceed to cast_vote(qty=N), and you get 2×N votes.
        # We use a cache lock: first caller sets it and proceeds,
        # second caller finds it set and exits immediately.
        lock_key = f'nalo_cast_lock:{reference}'
        lock_acquired = cache.add(lock_key, '1', timeout=60)  # atomic set-if-not-exists
        if not lock_acquired:
            logger.warning(f'Nalo callback: duplicate callback blocked by lock for ref={reference}')
            return JsonResponse({'status': 'ok', 'message': 'duplicate blocked'})

        if Vote.objects.filter(payment_ref=reference).exists():
            logger.info(f'Nalo callback: vote already cast for ref={reference}')
            cache.delete(f'ussd_payment:{reference}')
            cache.delete(lock_key)
            return JsonResponse({'status': 'ok', 'message': 'already cast'})

        try:
            from apps.events.models import Event
            from apps.voting.services import VoteCaster

            event = Event.objects.get(id=pending['event_id'])
            msisdn = pending.get('msisdn', '')

            user = _get_ussd_user(msisdn) if _clean_phone(msisdn) else None

            caster = VoteCaster(event=event, voter=user, request=None, ip='127.0.0.1')
            result = caster.cast_vote(
                category_id=str(pending['cat_id']),
                candidate_ids=[str(pending['cand_id'])],
                payment_ref=reference,
                quantity=int(pending.get('quantity', 1)),
            )

            if result.get('success'):
                logger.info(f'Nalo callback: vote cast successfully for ref={reference}')
                cache.delete(f'ussd_payment:{reference}')
                cand_name = pending.get('cand_name', 'your candidate')
                _send_sms_confirmation(msisdn, cand_name, pending.get('quantity', 1), reference)
            else:
                logger.error(f'Nalo callback: vote cast failed for ref={reference}: {result.get("error")}')

        except Exception as e:
            logger.error(f'Nalo callback: exception casting vote for ref={reference}: {e}')
        finally:
            # Always release the lock so future legitimate retries can proceed
            # (e.g. if cast_vote failed due to a transient error)
            if not Vote.objects.filter(payment_ref=reference).exists():
                cache.delete(lock_key)

        return JsonResponse({'status': 'ok'})

    def get(self, request):
        return JsonResponse({'status': 'ok'})


# ── Check Payment Status View ────────────────────────────────────────────────
@method_decorator(csrf_exempt, name='dispatch')
class CheckPaymentStatusView(View):
    """Check if a payment was completed and cast vote manually"""
    
    def get(self, request, reference):
        from apps.payments.models import Payment
        from apps.voting.models import Vote
        
        try:
            payment = Payment.objects.get(reference=reference)
            votes_cast = Vote.objects.filter(payment_ref=reference).count()
            
            return JsonResponse({
                'reference': reference,
                'payment_status': payment.status,
                'votes_cast': votes_cast,
                'amount': str(payment.amount),
                'currency': payment.currency,
                'created_at': payment.created_at,
            })
        except Payment.DoesNotExist:
            return JsonResponse({'error': 'Payment not found'}, status=404)
    
    def post(self, request, reference):
        """Manually cast vote for a payment"""
        from apps.payments.models import Payment
        from apps.voting.models import Vote
        from apps.events.models import Event
        from apps.accounts.models import User
        from apps.voting.services import VoteCaster
        
        try:
            payment = Payment.objects.get(reference=reference)
        except Payment.DoesNotExist:
            return JsonResponse({'error': 'Payment not found'}, status=404)
        
        if Vote.objects.filter(payment_ref=reference).exists():
            return JsonResponse({'message': 'Vote already cast'})
        
        # This endpoint is unauthenticated, so it must never be able to *confirm*
        # a payment. It only recovers votes for payments the Nalo callback has
        # already marked SUCCESS (e.g. when vote casting failed after the callback).
        if payment.status != Payment.Status.SUCCESS:
            return JsonResponse({'error': 'Payment not confirmed'}, status=409)

        user = _get_ussd_user(payment.phone)

        event = payment.event
        caster = VoteCaster(event=event, voter=user, request=None, ip='127.0.0.1')
        result = caster.cast_vote(
            category_id=str(payment.category_id),
            candidate_ids=[str(payment.candidate_id)],
            payment_ref=reference,
            quantity=payment.votes_bought or 1,
        )
        
        if result.get('success'):
            # Send SMS confirmation
            cand_name = payment.candidate_name if hasattr(payment, 'candidate_name') else 'your candidate'
            _send_sms_confirmation(payment.phone, cand_name, payment.votes_bought or 1, reference)
            return JsonResponse({'message': 'Vote cast successfully'})
        else:
            return JsonResponse({'error': result.get('error')}, status=400)