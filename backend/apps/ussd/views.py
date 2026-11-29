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


MAX_MSG = 120   # Nalo: MSG is "STRING (120 max.)"
PAGE_SIZE = 5


def _t(text, n):
    """Truncate a dynamic name so menus stay inside Nalo's 120-char limit."""
    text = str(text or '').replace('\n', ' ').strip()
    return text if len(text) <= n else text[:n - 1].rstrip() + '.'


def _money(value):
    """50.00 -> '50', 52.5 -> '52.50' (short, USSD-friendly)."""
    from decimal import Decimal
    d = Decimal(str(value))
    return f'{int(d)}' if d == d.to_integral_value() else f'{d:.2f}'


def _clamp(msg):
    if len(msg) > MAX_MSG:
        logger.warning(f'USSD message over {MAX_MSG} chars ({len(msg)}); truncating: {msg!r}')
        return msg[:MAX_MSG]
    return msg


def cont(uid, msisdn, msg):
    return JsonResponse({"USERID": uid, "MSISDN": msisdn, "MSG": _clamp(msg), "MSGTYPE": True})


def end(uid, msisdn, msg):
    return JsonResponse({"USERID": uid, "MSISDN": msisdn, "MSG": _clamp(msg), "MSGTYPE": False})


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


def _trigger_momo_payment(msisdn, amount, reference, description, account_name, network="MTN", kind='vote'):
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
                'kind': kind,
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
                "2. Quick Vote (enter code)\n"
                "3. Buy Tickets"
            )

        level = state.get('level')

        if level == 'home':
            if userdata == '1':
                return self._show_events(uid, msisdn, session_id, state)
            elif userdata == '2':
                ss(session_id, {'level': 'quick_code', 'network': network})
                return cont(uid, msisdn, "Enter the 6-character\ncandidate code:")
            elif userdata == '3':
                return self._tk_show_events(uid, msisdn, session_id, {'network': network}, page=0)
            return end(uid, msisdn, "Invalid choice. Dial again.")

        if level and level.startswith('tk_'):
            return self._handle_ticket_level(level, uid, msisdn, session_id, state, userdata, network)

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
                f"{_t(candidate.name, 22)}\n"
                f"{_t(event.title, 22)}\n"
                f"GHS {event.price_per_vote}/vote\n"
                f"Enter number of votes:"
            )
        else:
            state['level'] = 'quick_confirm'
            ss(session_id, state)
            return cont(uid, msisdn,
                f"Confirm vote:\n"
                f"{_t(candidate.name, 24)}\n"
                f"{_t(category.name, 24)}\n"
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
        events = list(Event.objects.filter(status='active').order_by('-created_at')[:4])
        if not events:
            return end(uid, msisdn, "No active events right now.\nTry again later.")

        msg  = "Select event:\n"
        emap = {}
        for i, e in enumerate(events, 1):
            paid_tag = "*" if e.is_paid else ""     # * = paid
            msg += f"{i}. {_t(e.title, 22)}{paid_tag}\n"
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

        cats = list(Category.objects.filter(event=event, is_active=True)[:PAGE_SIZE])
        if not cats:
            return end(uid, msisdn, "No categories available.")

        msg  = "Select category:\n"
        cmap = {}
        for i, c in enumerate(cats, 1):
            msg += f"{i}. {_t(c.name, 20)}\n"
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

        state.update({'cat_id': str(cat.id), 'cat_name': cat.name, 'network': network})
        return self._show_candidates(uid, msisdn, session_id, state, cat, page=0)

    def _show_candidates(self, uid, msisdn, session_id, state, cat, page):
        """One page (PAGE_SIZE) of candidates; '0' = next page. Keeps MSG <= 120 chars."""
        from apps.events.models import Candidate
        qs = Candidate.objects.filter(category=cat, is_active=True)
        batch = list(qs[page * PAGE_SIZE: page * PAGE_SIZE + PAGE_SIZE + 1])
        cands, has_more = batch[:PAGE_SIZE], len(batch) > PAGE_SIZE
        if not cands:
            return end(uid, msisdn, "No candidates available.")

        msg, candmap = "Select candidate:\n", {}
        for i, cand in enumerate(cands, 1):
            msg += f"{i}. {_t(cand.name, 20)}\n"
            candmap[str(i)] = str(cand.id)
        if has_more:
            msg += "0. More"

        state.update({'level': 'candidates', 'candmap': candmap, 'cpage': page, 'cmore': has_more})
        ss(session_id, state)
        return cont(uid, msisdn, msg.strip())

    def _handle_candidate_choice(self, uid, msisdn, session_id, state, userdata, network):
        if userdata == '0' and state.get('cmore'):
            from apps.events.models import Category
            try:
                cat = Category.objects.get(id=state.get('cat_id'))
            except Category.DoesNotExist:
                return end(uid, msisdn, "Category not found.")
            return self._show_candidates(uid, msisdn, session_id, state, cat, state.get('cpage', 0) + 1)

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
                f"{_t(cand.name, 24)}\n"
                f"GHS {price}/vote\n"
                f"Enter number of votes:"
            )
        else:
            state['level'] = 'confirm'
            ss(session_id, state)
            return cont(uid, msisdn,
                f"Confirm vote:\n{_t(cand.name, 24)}\n"
                f"Code: #{cand.code}\n"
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
            f"{_t(cand_name, 22)}\n"
            f"{qty} vote(s): GHS {total:.2f}\n"
            f"Pay with MoMo\n"
            f"1. Confirm & Pay\n"
            f"2. Cancel"
        )

    # ── Ticket sales ──────────────────────────────────────────────────────────
    TK_EVENTS_PER_PAGE = 4
    TK_MAX_TIERS       = 4
    TK_MAX_QTY         = 10

    def _tk_available_events(self):
        """Published, upcoming ticket events that still have a tier on sale."""
        from django.utils import timezone
        from apps.tickets.models import TicketEvent
        now = timezone.now()
        out = []
        qs = TicketEvent.objects.filter(
            is_active=True, is_published=True, event_date__gte=now
        ).order_by('event_date').prefetch_related('tiers')
        for e in qs[:12]:
            if e.end_date and e.end_date < now:
                continue
            if any(t.is_active and not t.is_sold_out for t in e.tiers.all()):
                out.append(e)
        return out

    def _tk_available_tiers(self, event):
        return [t for t in event.tiers.filter(is_active=True) if not t.is_sold_out][:self.TK_MAX_TIERS]

    def _tk_show_events(self, uid, msisdn, session_id, state, page):
        events = self._tk_available_events()
        per = self.TK_EVENTS_PER_PAGE
        chunk, has_more = events[page * per: page * per + per], len(events) > page * per + per
        if not chunk:
            cs(session_id)
            return end(uid, msisdn, "No tickets on sale\nright now.")

        msg, emap = "Select event:\n", {}
        for i, e in enumerate(chunk, 1):
            msg += f"{i}. {_t(e.title, 14)} {e.event_date.strftime('%d%b')}\n"
            emap[str(i)] = str(e.id)
        if has_more:
            msg += "0. More"
        state.update({'level': 'tk_events', 'tk_emap': emap, 'tk_page': page, 'tk_more': has_more})
        ss(session_id, state)
        return cont(uid, msisdn, msg.strip())

    def _handle_ticket_level(self, level, uid, msisdn, session_id, state, userdata, network):
        from apps.tickets.models import TicketEvent, TicketTier
        state['network'] = network

        if level == 'tk_events':
            if userdata == '0' and state.get('tk_more'):
                return self._tk_show_events(uid, msisdn, session_id, state, state.get('tk_page', 0) + 1)
            event_id = state.get('tk_emap', {}).get(userdata)
            if not event_id:
                return end(uid, msisdn, "Invalid choice. Dial again.")
            try:
                event = TicketEvent.objects.get(id=event_id)
            except TicketEvent.DoesNotExist:
                return end(uid, msisdn, "Event not found.")
            tiers = self._tk_available_tiers(event)
            if not tiers:
                cs(session_id)
                return end(uid, msisdn, "Sold out.")
            msg, tmap = "Select ticket:\n", {}
            for i, t in enumerate(tiers, 1):
                msg += f"{i}. {_t(t.name, 10)} GHS {_money(t.price)}\n"
                tmap[str(i)] = str(t.id)
            state.update({'level': 'tk_tiers', 'tk_event_id': str(event.id), 'tk_tmap': tmap})
            ss(session_id, state)
            return cont(uid, msisdn, msg.strip())

        if level == 'tk_tiers':
            tier_id = state.get('tk_tmap', {}).get(userdata)
            if not tier_id:
                return end(uid, msisdn, "Invalid choice. Dial again.")
            try:
                tier = TicketTier.objects.select_related('event').get(id=tier_id)
            except TicketTier.DoesNotExist:
                return end(uid, msisdn, "Ticket not found.")
            remaining = tier.tickets_remaining
            if remaining < 1:
                cs(session_id)
                return end(uid, msisdn, "Sold out.")
            max_qty = min(self.TK_MAX_QTY, remaining)
            state.update({'level': 'tk_qty', 'tk_tier_id': str(tier.id), 'tk_max_qty': max_qty})
            ss(session_id, state)
            return cont(uid, msisdn,
                f"{_t(tier.name, 20)} GHS {_money(tier.price)}\n"
                f"{remaining} left\n"
                f"How many tickets?\n(1-{max_qty})"
            )

        if level == 'tk_qty':
            max_qty = int(state.get('tk_max_qty', 1))
            try:
                qty = int(userdata)
                if qty < 1 or qty > max_qty:
                    raise ValueError
            except ValueError:
                return cont(uid, msisdn, f"Invalid number.\nEnter tickets (1-{max_qty}):")
            state.update({'level': 'tk_name', 'tk_qty': qty})
            ss(session_id, state)
            return cont(uid, msisdn, "Enter your name\nfor the ticket:")

        if level == 'tk_name':
            name = ' '.join(userdata.split())
            if len(name) < 2 or len(name) > 40:
                return cont(uid, msisdn, "Enter your name\n(2-40 letters):")
            try:
                tier = TicketTier.objects.select_related('event').get(id=state.get('tk_tier_id'))
            except TicketTier.DoesNotExist:
                return end(uid, msisdn, "Ticket not found.")
            from apps.payments.models import calculate_fee, total_with_fee
            qty  = int(state['tk_qty'])
            base = tier.price * qty
            fee, total = calculate_fee(base), total_with_fee(base)
            state.update({'level': 'tk_confirm', 'tk_name': name})
            ss(session_id, state)
            return cont(uid, msisdn,
                f"{qty}x {_t(tier.name, 12)}\n"
                f"Price GHS {_money(base)}\n"
                f"Fee GHS {_money(fee)}\n"
                f"Total GHS {_money(total)}\n"
                f"1. Pay  2. Cancel"
            )

        if level == 'tk_confirm':
            if userdata == '2':
                cs(session_id)
                return end(uid, msisdn, "Cancelled.\nThank you.")
            if userdata != '1':
                return end(uid, msisdn, "Invalid input. Dial again.")
            return self._tk_initiate_payment(uid, msisdn, session_id, state, network)

        return end(uid, msisdn, "Session expired. Dial again.")

    def _tk_initiate_payment(self, uid, msisdn, session_id, state, network):
        from apps.tickets.services import create_ussd_ticket_order
        cs(session_id)

        try:
            user  = _get_ussd_user(msisdn, name=state.get('tk_name'))
            order = create_ussd_ticket_order(
                tier_id=state['tk_tier_id'], quantity=int(state['tk_qty']),
                buyer_name=state['tk_name'], buyer_phone=_clean_phone(msisdn), user=user,
            )
        except ValueError as e:              # sold out, event over, ...
            return end(uid, msisdn, _t(str(e), 100))
        except Exception:
            logger.exception('USSD ticket order creation failed; not charging')
            return end(uid, msisdn, "Could not start payment.\nPlease try again later.")

        ticket, ref, total = order['ticket'], order['reference'], order['total_charged']
        ok = _trigger_momo_payment(
            msisdn=msisdn,
            amount=total,
            reference=ref,
            description=f"CelerVote: {ticket.quantity} x {ticket.tier.name} ticket(s)"[:100],
            account_name=state.get('tk_name') or 'CelerVote User',
            network=network,
            kind='ticket',
        )
        if not ok:
            ticket.status = 'cancelled'
            ticket.save(update_fields=['status'])
            return end(uid, msisdn, "Payment initiation failed.\nPlease try again.")

        return end(uid, msisdn,
            f"Payment request sent.\n"
            f"GHS {_money(total)}\n"
            f"Approve the MoMo prompt.\n"
            f"Tickets arrive by SMS."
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
                f"Payment request sent.\n"
                f"GHS {total:.2f}\n"
                f"Approve the MoMo prompt\nto cast {qty} vote(s).\n"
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
            return end(uid, msisdn, f"Vote recorded!\n{_t(cand_name, 24)}\nThank you for voting\non CelerVote!")
        else:
            err = result.get('error', '')
            if 'already' in err.lower():
                return end(uid, msisdn, "You already voted\nin this category.")
            return end(uid, msisdn, f"Vote failed.\n{err}\nTry again.")


def _ussd_ticket_callback(reference, status, body, success_states, failed_states):
    """
    Nalo MoMo callback for a USSD *ticket* order (reference TKT-...).

    Only orders created by the USSD flow (notifications_sent.source == 'ussd') may be
    settled here, so this endpoint can never confirm a web-checkout order.
    """
    from decimal import Decimal, InvalidOperation
    from apps.tickets.models import Ticket
    from apps.tickets.services import verify_ticket_payment

    try:
        order = Ticket.objects.select_related('tier').get(paystack_ref=reference)
    except Ticket.DoesNotExist:
        logger.error(f'Nalo ticket callback: unknown ref={reference}')
        return JsonResponse({'status': 'error', 'message': 'reference not found'}, status=404)

    if (order.notifications_sent or {}).get('source') != 'ussd':
        logger.warning(f'Nalo ticket callback: ref={reference} is not a USSD order; ignoring')
        return JsonResponse({'status': 'noted'})

    if order.status == 'paid':
        return JsonResponse({'status': 'ok', 'message': 'already issued'})

    if status in failed_states:
        if order.status == 'pending':
            order.status = 'cancelled'
            order.save(update_fields=['status'])
        logger.warning(f'Nalo ticket callback: payment failed ref={reference} status={status}')
        return JsonResponse({'status': 'noted'})

    if status not in success_states:
        logger.info(f'Nalo ticket callback: interim status={status!r} ref={reference}; no action')
        return JsonResponse({'status': 'noted'})

    # If Nalo reports an amount, it must at least cover the ticket price.
    # (The service fee is excluded so a net-of-fee amount does not reject real payments.)
    if body.get('amount') not in (None, ''):
        try:
            paid, base = Decimal(str(body['amount'])), order.tier.price * order.quantity
            if paid < base:
                logger.error(f'Nalo ticket callback: amount mismatch ref={reference} paid={paid} base={base}')
                return JsonResponse({'status': 'noted', 'message': 'amount mismatch'})
        except (InvalidOperation, ValueError):
            logger.warning(f'Nalo ticket callback: unreadable amount {body.get("amount")!r} ref={reference}')

    if order.status == 'cancelled':
        # e.g. an earlier FAILED notification followed by a COMPLETED one
        order.status = 'pending'
        order.save(update_fields=['status'])

    try:
        tickets, result = verify_ticket_payment(reference, webhook_payload=body, confirmed=True)
    except Exception:
        logger.exception(f'Nalo ticket callback: fulfilment crashed ref={reference}')
        return JsonResponse({'status': 'error'}, status=500)   # let Nalo retry

    if tickets:
        logger.info(f'Nalo ticket callback: {len(tickets)} ticket(s) issued ref={reference} ({result})')
    else:
        logger.error(f'Nalo ticket callback: not issued ref={reference}: {result}')
    return JsonResponse({'status': 'ok'})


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

        if str(reference).startswith('TKT-'):
            return _ussd_ticket_callback(reference, status, body, success_states, failed_states)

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