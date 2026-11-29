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


def _max_msg():
    """Nalo documents MSG as 'STRING (120 max.)'. Raise USSD_MAX_MSG in settings only if Nalo confirms more."""
    try:
        return int(getattr(settings, 'USSD_MAX_MSG', 120))
    except (TypeError, ValueError):
        return 120


MAX_LIST_ITEMS = 8      # menu keys 1-8 (0 = More)
MAX_LIST_SOURCE = 40    # how many rows a list loads (paged through with 0. More)


def _t(text, n):
    """Truncate a dynamic name so menus stay inside Nalo's 120-char limit."""
    text = str(text or '').replace('\n', ' ').strip()
    return text if len(text) <= n else text[:n - 1].rstrip() + '.'


def _plain(text, n):
    """Letters, digits and basic punctuation only: free-typed names/titles can break the provider's request."""
    import re
    text = re.sub(r"[^A-Za-z0-9 .,'\\-]", ' ', str(text or ''))
    return re.sub(r'\s+', ' ', text).strip()[:n]


def _money(value):
    """50.00 -> '50', 52.5 -> '52.50' (short, USSD-friendly)."""
    from decimal import Decimal
    d = Decimal(str(value))
    return f'{int(d)}' if d == d.to_integral_value() else f'{d:.2f}'


def _clamp(msg):
    limit = _max_msg()
    if len(msg) > limit:
        logger.warning(f'USSD message over {limit} chars ({len(msg)}); truncating: {msg!r}')
        return msg[:limit]
    return msg


def _shorten(text, n):
    text = str(text or '').replace('\n', ' ').strip()
    return text if len(text) <= n else text[:max(n - 1, 1)].rstrip() + '.'


def _fmt(template, **values):
    """
    Fill {placeholders} with the FULL names. Only if the screen would exceed the
    message limit is the longest name shortened, and only by as much as needed.
    """
    limit = _max_msg()
    vals = {k: str(v if v is not None else '').replace('\n', ' ').strip() for k, v in values.items()}
    msg = template.format(**vals)
    while len(msg) > limit:
        key = max(vals, key=lambda k: len(vals[k]))
        cur = vals[key]
        shorter = _shorten(cur, max(len(cur) - (len(msg) - limit), 6))
        if len(shorter) >= len(cur):
            break
        vals[key] = shorter
        msg = template.format(**vals)
    return msg


def _paged(header, labels, offset=0, max_items=MAX_LIST_ITEMS):
    """
    One menu screen: as many FULL labels as fit in the message limit, then '0. More'
    if there are further items. Returns (text, shown_count, has_more).
    A single label too long for the screen on its own is shortened to fit.
    """
    limit = _max_msg()
    more = "\n0. More"
    lines, i = [], offset
    while i < len(labels) and len(lines) < max_items:
        cand = lines + [f"{len(lines) + 1}. {labels[i]}"]
        text = header + "\n".join(cand) + (more if i + 1 < len(labels) else "")
        if len(text) > limit:
            if lines:
                break
            room = limit - len(header) - len("1. ") - (len(more) if i + 1 < len(labels) else 0)
            cand = [f"1. {_shorten(labels[i], max(room, 4))}"]
        lines = cand
        i += 1
    has_more = i < len(labels)
    return header + "\n".join(lines) + (more if has_more else ""), len(lines), has_more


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
    Returns Nalo's order_id (str) if the request was accepted and the payment is
    pending, True if accepted without an order_id, or False on failure.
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
                order_id = (data.get('data') or {}).get('order_id') or ''
                logger.info(f'Nalo payment initiated: {reference} order_id={order_id}')
                # Truthy either way; the string is Nalo's order_id (callbacks carry it, not our reference)
                return order_id or True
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
                "1. Quick Vote\n"
                "2. Browse and Vote\n"
                "3. Buy Tickets\n"
                "4. Contact CelerVote"
            )

        level = state.get('level')

        if level == 'home':
            if userdata == '1':
                ss(session_id, {'level': 'quick_code', 'network': network})
                return cont(uid, msisdn, "Enter the 6-character\ncandidate code:")
            elif userdata == '2':
                return self._show_events(uid, msisdn, session_id, state)
            elif userdata == '3':
                return self._tk_show_events(uid, msisdn, session_id, {'network': network})
            elif userdata == '4':
                cs(session_id)
                return end(uid, msisdn,
                    "CelerVote Support\n"
                    f"WhatsApp: {getattr(settings, 'USSD_CONTACT_PHONE', '+233501802950')}\n"
                    f"{getattr(settings, 'USSD_CONTACT_EMAIL', 'celervote@gmail.com')}\n"
                    "celervote.com")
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
            return cont(uid, msisdn, _fmt(
                "{c}\n{e}\nGHS {p}/vote\nEnter number of votes:",
                c=candidate.name, e=event.title, p=event.price_per_vote))
        else:
            state['level'] = 'quick_confirm'
            ss(session_id, state)
            return cont(uid, msisdn, _fmt(
                "Confirm vote:\n{c}\n{k}\n1. Confirm\n2. Cancel",
                c=candidate.name, k=category.name))

    def _handle_quick_qty(self, uid, msisdn, session_id, state, userdata, network):
        return self._handle_qty_input(uid, msisdn, session_id, state, userdata, network, next_level='quick_confirm')

    def _handle_quick_confirm(self, uid, msisdn, session_id, state, userdata, phone, network):
        if userdata == '2':
            cs(session_id)
            return end(uid, msisdn, "Vote cancelled.\nThank you.")
        if userdata != '1':
            return end(uid, msisdn, "Invalid input. Dial again.")
        return self._cast_or_pay(uid, msisdn, session_id, state, phone, network)

    def _show_page(self, uid, msisdn, session_id, state, level, header, ids, labels, offset):
        """Show one page of a list. The whole list lives in the session so '0. More' can continue it."""
        text, shown, _more = _paged(header, labels, offset)
        state.update({'level': level, 'pg': {
            'level': level, 'header': header, 'ids': ids, 'labels': labels,
            'offset': offset, 'shown': shown,
        }})
        ss(session_id, state)
        return cont(uid, msisdn, text)

    def _pg_choice(self, state, userdata):
        """-> ('more', None) | ('pick', id) | ('bad', None) for the list currently on screen."""
        pg = state.get('pg') or {}
        offset, shown = pg.get('offset', 0), pg.get('shown', 0)
        if userdata == '0':
            return ('more', None) if offset + shown < len(pg.get('ids', [])) else ('bad', None)
        if userdata.isdigit() and 1 <= int(userdata) <= shown:
            return 'pick', pg['ids'][offset + int(userdata) - 1]
        return 'bad', None

    def _pg_more(self, uid, msisdn, session_id, state):
        pg = state['pg']
        return self._show_page(uid, msisdn, session_id, state, pg['level'], pg['header'],
                               pg['ids'], pg['labels'], pg['offset'] + pg['shown'])

    def _show_events(self, uid, msisdn, session_id, state):
        from apps.events.models import Event
        events = list(Event.objects.filter(status='active').order_by('-created_at')[:MAX_LIST_SOURCE])
        if not events:
            return end(uid, msisdn, "No active events right now.\nTry again later.")
        ids    = [str(e.id) for e in events]
        labels = [f"{e.title}{'*' if e.is_paid else ''}" for e in events]      # * = paid
        return self._show_page(uid, msisdn, session_id, state, 'events', "Select event:\n", ids, labels, 0)

    def _handle_event_choice(self, uid, msisdn, session_id, state, userdata, network):
        action, event_id = self._pg_choice(state, userdata)
        if action == 'more':
            return self._pg_more(uid, msisdn, session_id, state)
        if action != 'pick':
            return end(uid, msisdn, "Invalid choice. Dial again.")

        from apps.events.models import Event, Category
        try:
            event = Event.objects.get(id=event_id)
        except Event.DoesNotExist:
            return end(uid, msisdn, "Event not found.")

        cats = list(Category.objects.filter(event=event, is_active=True)[:MAX_LIST_SOURCE])
        if not cats:
            return end(uid, msisdn, "No categories available.")

        state.update({
            'event_id':   str(event.id),
            'event_name': event.title,
            'is_paid':    event.is_paid,
            'price':      str(event.price_per_vote) if event.is_paid else '0',
            'network':    network,
        })
        return self._show_page(uid, msisdn, session_id, state, 'categories', "Select category:\n",
                               [str(c.id) for c in cats], [c.name for c in cats], 0)

    def _handle_category_choice(self, uid, msisdn, session_id, state, userdata, network):
        action, cat_id = self._pg_choice(state, userdata)
        if action == 'more':
            return self._pg_more(uid, msisdn, session_id, state)
        if action != 'pick':
            return end(uid, msisdn, "Invalid choice. Dial again.")

        from apps.events.models import Category, Candidate
        try:
            cat = Category.objects.get(id=cat_id)
        except Category.DoesNotExist:
            return end(uid, msisdn, "Category not found.")

        cands = list(Candidate.objects.filter(category=cat, is_active=True)[:MAX_LIST_SOURCE])
        if not cands:
            return end(uid, msisdn, "No candidates available.")

        state.update({'cat_id': str(cat.id), 'cat_name': cat.name, 'network': network})
        return self._show_page(uid, msisdn, session_id, state, 'candidates', "Select candidate:\n",
                               [str(c.id) for c in cands], [c.name for c in cands], 0)

    def _handle_candidate_choice(self, uid, msisdn, session_id, state, userdata, network):
        action, cand_id = self._pg_choice(state, userdata)
        if action == 'more':
            return self._pg_more(uid, msisdn, session_id, state)
        if action != 'pick':
            return end(uid, msisdn, "Invalid choice. Dial again.")

        from apps.events.models import Candidate
        try:
            cand = Candidate.objects.get(id=cand_id)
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
            return cont(uid, msisdn, _fmt(
                "{c}\nGHS {p}/vote\nEnter number of votes:", c=cand.name, p=price))
        else:
            state['level'] = 'confirm'
            ss(session_id, state)
            return cont(uid, msisdn, _fmt(
                "Confirm vote:\n{c}\nCode: #{code}\n1. Confirm\n2. Cancel", c=cand.name, code=cand.code))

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

        from decimal import Decimal
        from apps.payments.models import total_with_fee
        price = Decimal(str(state.get('price', 0)))
        base  = price * qty
        # Same rule as the website: the voter pays base + service fee; Payment.amount stays the base.
        total = float(base)
        charge = float(total_with_fee(base)) if total > 0 else 0.0
        cand_name = state.get('cand_name', 'Candidate')

        state.update({
            'level':    next_level,
            'quantity': qty,
            'total':    total,
            'charge':   charge,
            'network':  network,
        })
        ss(session_id, state)

        return cont(uid, msisdn, _fmt(
            "{c}\n{q} vote(s): GHS {t}\nPay with MoMo\n1. Confirm & Pay\n2. Cancel",
            c=cand_name, q=qty, t=f"{charge:.2f}"))

    # ── Ticket sales ──────────────────────────────────────────────────────────
    TK_MAX_QTY = 10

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
        return [t for t in event.tiers.filter(is_active=True) if not t.is_sold_out][:MAX_LIST_SOURCE]

    def _tk_show_events(self, uid, msisdn, session_id, state):
        events = self._tk_available_events()
        if not events:
            cs(session_id)
            return end(uid, msisdn, "No tickets on sale\nright now.")
        ids    = [str(e.id) for e in events]
        labels = [f"{e.title} {e.event_date.strftime('%d%b')}" for e in events]
        return self._show_page(uid, msisdn, session_id, state, 'tk_events', "Select event:\n", ids, labels, 0)

    def _handle_ticket_level(self, level, uid, msisdn, session_id, state, userdata, network):
        from apps.tickets.models import TicketEvent, TicketTier
        state['network'] = network

        if level == 'tk_events':
            action, event_id = self._pg_choice(state, userdata)
            if action == 'more':
                return self._pg_more(uid, msisdn, session_id, state)
            if action != 'pick':
                return end(uid, msisdn, "Invalid choice. Dial again.")
            try:
                event = TicketEvent.objects.get(id=event_id)
            except TicketEvent.DoesNotExist:
                return end(uid, msisdn, "Event not found.")
            tiers = self._tk_available_tiers(event)
            if not tiers:
                cs(session_id)
                return end(uid, msisdn, "Sold out.")
            state['tk_event_id'] = str(event.id)
            return self._show_page(uid, msisdn, session_id, state, 'tk_tiers', "Select ticket:\n",
                                   [str(t.id) for t in tiers],
                                   [f"{t.name} GHS {_money(t.price)}" for t in tiers], 0)

        if level == 'tk_tiers':
            action, tier_id = self._pg_choice(state, userdata)
            if action == 'more':
                return self._pg_more(uid, msisdn, session_id, state)
            if action != 'pick':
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
            return cont(uid, msisdn, _fmt(
                "{n} GHS {p}\n{r} left\nHow many tickets?\n(1-{m})",
                n=tier.name, p=_money(tier.price), r=remaining, m=max_qty))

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
            return cont(uid, msisdn, _fmt(
                "{q}x {n}\nPrice GHS {b}\nFee GHS {f}\nTotal GHS {t}\n1. Pay  2. Cancel",
                q=qty, n=tier.name, b=_money(base), f=_money(fee), t=_money(total)))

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
            description=_plain(f"CelerVote: {ticket.quantity} ticket(s) for {ticket.tier.event.title}", 100),
            account_name=_plain(state.get('tk_name'), 40) or 'CelerVote User',
            network=network,
            kind='ticket',
        )
        if not ok:
            ticket.status = 'cancelled'
            ticket.save(update_fields=['status'])
            return end(uid, msisdn, "Payment initiation failed.\nPlease try again.")
        if ok is not True:
            ticket.notifications_sent = {**(ticket.notifications_sent or {}), 'nalo_order_id': ok}
            ticket.save(update_fields=['notifications_sent'])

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
        total = state.get('total', 0)                      # base: stored on Payment.amount
        charge = state.get('charge') or total              # base + service fee: what the phone is billed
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
            amount=charge,
            reference=ref,
            description=f'CelerVote: {qty} vote(s) for {cand_name}',
            account_name=account_name,
            network=network,
        )

        cs(session_id)

        if ok and ok is not True:
            try:
                from apps.payments.models import Payment
                Payment.objects.filter(reference=ref).update(paystack_data={'nalo_order_id': ok})
            except Exception:
                logger.exception(f'Could not store Nalo order id for {ref}')

        if ok:
            return end(uid, msisdn,
                f"Payment request sent.\n"
                f"GHS {charge:.2f}\n"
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
            return end(uid, msisdn, _fmt("Vote recorded!\n{c}\nThank you for voting\non CelerVote!", c=cand_name))
        else:
            err = result.get('error', '')
            if 'already' in err.lower():
                return end(uid, msisdn, "You already voted\nin this category.")
            return end(uid, msisdn, f"Vote failed.\n{err}\nTry again.")


def _callback_fields(body):
    """
    Nalo's collection callback is {order_id, status, amount, charges, transaction_fee,
    extra_data?}. It does NOT carry our reference, so we find the payment by Nalo's
    order_id (stored when the prompt was sent) and fall back to the reference we put
    in extra_data.
    """
    extra = body.get('extra_data')
    extra = extra if isinstance(extra, dict) else {}
    ref = (body.get('reference') or extra.get('vote_reference') or extra.get('reference')
           or body.get('ref') or body.get('externalRef') or '')
    return str(body.get('order_id') or ''), str(ref)


def _find_ussd_record(nalo_order_id, ref_hint):
    """-> ('ticket', Ticket) | ('vote', Payment) | (None, None)"""
    from apps.tickets.models import Ticket
    from apps.payments.models import Payment

    if nalo_order_id:
        t = Ticket.objects.select_related('tier').filter(notifications_sent__nalo_order_id=nalo_order_id).first()
        if t:
            return 'ticket', t
        p = Payment.objects.filter(paystack_data__nalo_order_id=nalo_order_id).first()
        if p:
            return 'vote', p

    if ref_hint:
        if ref_hint.startswith('TKT-'):
            rec = Ticket.objects.select_related('tier').filter(paystack_ref=ref_hint).first()
            stored = ((rec.notifications_sent or {}).get('nalo_order_id') if rec else None)
            kind = 'ticket'
        else:
            rec = Payment.objects.filter(reference=ref_hint).first()
            stored = ((rec.paystack_data or {}).get('nalo_order_id') if rec else None)
            kind = 'vote'
        if rec and not (stored and nalo_order_id and stored != nalo_order_id):
            return kind, rec
    return None, None


def _vote_charge(base):
    from apps.payments.models import total_with_fee
    return total_with_fee(base)


def _nalo_confirm(order_id, min_amount):
    """
    Ask Nalo (collection-status API) what really happened, instead of trusting the
    callback body, which anyone could POST.
    Returns 'completed' | 'underpaid' | 'failed' | 'pending' | 'error'.
    """
    from decimal import Decimal, InvalidOperation
    from apps.payments.models import NaloCheckoutService

    if not order_id:
        return 'error'
    result = NaloCheckoutService().check_status(order_id)
    if not result.get('success'):
        return 'error'
    state = str(result.get('status') or '').upper()
    if state == 'COMPLETED':
        try:
            paid = Decimal(str(result.get('amount')))
        except (InvalidOperation, ValueError, TypeError):
            return 'error'
        return 'completed' if paid >= Decimal(str(min_amount)) else 'underpaid'
    if state in ('FAILED', 'CANCELLED', 'CANCELED', 'EXPIRED'):
        return 'failed'
    return 'pending'


def _verdict_response(verdict, ref):
    """HTTP answer for a non-'completed' verdict. 503 makes Nalo retry later."""
    if verdict == 'error':
        logger.error(f'Nalo callback: could not verify ref={ref} with Nalo; asking for retry')
        return JsonResponse({'status': 'error', 'message': 'could not verify'}, status=503)
    logger.warning(f'Nalo callback: Nalo says {verdict!r} for ref={ref}; nothing issued')
    return JsonResponse({'status': 'noted', 'message': verdict})


SUCCESS_STATES = {'success', 'successful', 'completed', 'paid', 'approved', 'true', '1'}
FAILED_STATES  = {'failed', 'failure', 'cancelled', 'canceled', 'declined',
                  'rejected', 'expired', 'error', 'false', '0'}


def _ussd_ticket_callback(order, nalo_order_id, status, body):
    """Settle a USSD *ticket* order (only orders tagged source=ussd can be settled here)."""
    from apps.payments.models import total_with_fee
    from apps.tickets.services import verify_ticket_payment

    reference = order.paystack_ref
    meta = order.notifications_sent or {}
    if meta.get('source') != 'ussd':
        logger.warning(f'Nalo ticket callback: ref={reference} is not a USSD order; ignoring')
        return JsonResponse({'status': 'noted'})

    if order.status == 'paid':
        return JsonResponse({'status': 'ok', 'message': 'already issued'})

    if status in FAILED_STATES:
        if order.status == 'pending':
            order.status = 'cancelled'
            order.save(update_fields=['status'])
        logger.warning(f'Nalo ticket callback: payment failed ref={reference} status={status}')
        return JsonResponse({'status': 'noted'})

    if status not in SUCCESS_STATES:
        logger.info(f'Nalo ticket callback: interim status={status!r} ref={reference}; no action')
        return JsonResponse({'status': 'noted'})

    expected = total_with_fee(order.tier.price * order.quantity)      # what we charged
    verdict = _nalo_confirm(meta.get('nalo_order_id') or nalo_order_id, expected)
    if verdict != 'completed':
        return _verdict_response(verdict, reference)

    if order.status == 'cancelled':        # an earlier FAILED, then the customer approved late
        order.status = 'pending'
        order.save(update_fields=['status'])

    try:
        tickets, result = verify_ticket_payment(reference, webhook_payload=body, confirmed=True)
    except Exception:
        logger.exception(f'Nalo ticket callback: fulfilment crashed ref={reference}')
        return JsonResponse({'status': 'error'}, status=500)

    if tickets:
        logger.info(f'Nalo ticket callback: {len(tickets)} ticket(s) issued ref={reference} ({result})')
    else:
        logger.error(f'Nalo ticket callback: not issued ref={reference}: {result}')
    return JsonResponse({'status': 'ok'})


def _ussd_vote_callback(payment, nalo_order_id, status, body):
    """Settle a USSD *vote* payment."""
    from apps.payments.models import Payment as PaymentModel
    from apps.voting.models import Vote

    reference = payment.reference
    data = dict(payment.paystack_data or {})

    if status in FAILED_STATES:
        logger.warning(f'Nalo callback: payment failed for ref={reference}, status={status}')
        # Only a still-pending payment may be marked failed; never downgrade a success.
        PaymentModel.objects.filter(pk=payment.pk, status=PaymentModel.Status.PENDING).update(
            status=PaymentModel.Status.FAILED, paystack_data={**data, 'callback': body})
        return JsonResponse({'status': 'noted'})

    if status not in SUCCESS_STATES:
        logger.info(f'Nalo callback: interim status={status!r} for ref={reference}; no action')
        return JsonResponse({'status': 'noted'})

    # Never trust the callback body: confirm with Nalo that this order was really paid.
    verdict = _nalo_confirm(data.get('nalo_order_id') or nalo_order_id, _vote_charge(payment.amount))
    if verdict != 'completed':
        return _verdict_response(verdict, reference)

    pending = cache.get(f'ussd_payment:{reference}') or {
        'reference': reference,
        'event_id':  str(payment.event_id),
        'cat_id':    str(payment.category_id),
        'cand_id':   str(payment.candidate_id),
        'quantity':  payment.votes_bought or 1,
        'msisdn':    payment.phone or '',
        'cand_name': '',
        'network':   'MTN',
    }

    PaymentModel.objects.filter(pk=payment.pk).update(
        status=PaymentModel.Status.SUCCESS, paystack_data={**data, 'callback': body})

    # Nalo sometimes fires the callback twice within milliseconds. Without a mutex both
    # calls see Vote.exists()=False and cast N votes each (2xN). First caller wins.
    lock_key = f'nalo_cast_lock:{reference}'
    if not cache.add(lock_key, '1', timeout=60):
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

        event  = Event.objects.get(id=pending['event_id'])
        msisdn = pending.get('msisdn', '')
        user   = _get_ussd_user(msisdn) if _clean_phone(msisdn) else None

        result = VoteCaster(event=event, voter=user, request=None, ip='127.0.0.1').cast_vote(
            category_id=str(pending['cat_id']),
            candidate_ids=[str(pending['cand_id'])],
            payment_ref=reference,
            quantity=int(pending.get('quantity', 1)),
        )
        if result.get('success'):
            logger.info(f'Nalo callback: vote cast successfully for ref={reference}')
            cache.delete(f'ussd_payment:{reference}')
            _send_sms_confirmation(msisdn, pending.get('cand_name', 'your candidate'),
                                   pending.get('quantity', 1), reference)
        else:
            logger.error(f'Nalo callback: vote cast failed for ref={reference}: {result.get("error")}')
    except Exception:
        logger.exception(f'Nalo callback: exception casting vote for ref={reference}')
    finally:
        # Release the lock if nothing was cast so a legitimate retry can proceed.
        if not Vote.objects.filter(payment_ref=reference).exists():
            cache.delete(lock_key)

    return JsonResponse({'status': 'ok'})


# ── Nalo MoMo Payment Callback ────────────────────────────────────────────────
@method_decorator(csrf_exempt, name='dispatch')
class NaloPaymentCallbackView(View):

    def post(self, request):
        try:
            body = json.loads(request.body)
            if not isinstance(body, dict):
                raise ValueError('not an object')
        except Exception:
            body = request.POST.dict()

        logger.info(f'Nalo callback received: {body}')

        nalo_order_id, ref_hint = _callback_fields(body)
        status = str(body.get('status', '')).lower()

        kind, record = _find_ussd_record(nalo_order_id, ref_hint)
        if not record:
            logger.error(f'Nalo callback: no payment found (order_id={nalo_order_id!r}, ref={ref_hint!r})')
            return JsonResponse({'status': 'error', 'message': 'reference not found'}, status=404)

        if kind == 'ticket':
            return _ussd_ticket_callback(record, nalo_order_id, status, body)
        return _ussd_vote_callback(record, nalo_order_id, status, body)

    def get(self, request):
        return JsonResponse({'status': 'ok'})


# ── Check / recover a USSD payment ───────────────────────────────────────────
@method_decorator(csrf_exempt, name='dispatch')
class CheckPaymentStatusView(View):
    """
    GET  -> status of a USSD payment.
    POST -> recovery: ask Nalo whether the payment really completed and, if so,
            issue the votes/tickets that the callback missed. It can never confirm
            a payment on its own say-so.
    """

    def get(self, request, reference):
        from apps.payments.models import Payment
        from apps.voting.models import Vote
        from apps.tickets.models import Ticket

        if reference.startswith('TKT-'):
            t = Ticket.objects.filter(paystack_ref=reference).first()
            if not t:
                return JsonResponse({'error': 'Payment not found'}, status=404)
            issued = Ticket.objects.filter(paystack_ref__startswith=reference, status='paid').count()
            return JsonResponse({'reference': reference, 'order_status': t.status, 'tickets_issued': issued})

        try:
            payment = Payment.objects.get(reference=reference)
        except Payment.DoesNotExist:
            return JsonResponse({'error': 'Payment not found'}, status=404)
        return JsonResponse({
            'reference': reference,
            'payment_status': payment.status,
            'votes_cast': Vote.objects.filter(payment_ref=reference).count(),
            'amount': str(payment.amount),
            'currency': payment.currency,
            'created_at': payment.created_at,
        })

    def post(self, request, reference):
        from apps.payments.models import Payment, total_with_fee
        from apps.tickets.models import Ticket
        from apps.tickets.services import verify_ticket_payment

        if reference.startswith('TKT-'):
            order = Ticket.objects.select_related('tier').filter(paystack_ref=reference).first()
            if not order:
                return JsonResponse({'error': 'Payment not found'}, status=404)
            meta = order.notifications_sent or {}
            if meta.get('source') != 'ussd':
                return JsonResponse({'error': 'Not a USSD order'}, status=400)
            if order.status == 'paid':
                return JsonResponse({'message': 'Tickets already issued'})
            verdict = _nalo_confirm(meta.get('nalo_order_id'), total_with_fee(order.tier.price * order.quantity))
            if verdict != 'completed':
                return JsonResponse({'error': f'Payment not confirmed ({verdict})'}, status=409)
            if order.status == 'cancelled':
                order.status = 'pending'
                order.save(update_fields=['status'])
            tickets, result = verify_ticket_payment(reference, confirmed=True)
            return JsonResponse({'message': f'{len(tickets or [])} ticket(s) issued', 'result': result})

        try:
            payment = Payment.objects.get(reference=reference)
        except Payment.DoesNotExist:
            return JsonResponse({'error': 'Payment not found'}, status=404)

        from apps.voting.models import Vote
        if Vote.objects.filter(payment_ref=reference).exists():
            return JsonResponse({'message': 'Vote already cast'})

        if payment.status != Payment.Status.SUCCESS:
            oid = (payment.paystack_data or {}).get('nalo_order_id')
            verdict = _nalo_confirm(oid, _vote_charge(payment.amount))
            if verdict != 'completed':
                return JsonResponse({'error': f'Payment not confirmed ({verdict})'}, status=409)
            Payment.objects.filter(pk=payment.pk).update(status=Payment.Status.SUCCESS)

        from apps.voting.services import VoteCaster
        user   = _get_ussd_user(payment.phone)
        result = VoteCaster(event=payment.event, voter=user, request=None, ip='127.0.0.1').cast_vote(
            category_id=str(payment.category_id),
            candidate_ids=[str(payment.candidate_id)],
            payment_ref=reference,
            quantity=payment.votes_bought or 1,
        )
        if result.get('success'):
            _send_sms_confirmation(payment.phone, 'your candidate', payment.votes_bought or 1, reference)
            return JsonResponse({'message': 'Vote cast successfully'})
        return JsonResponse({'error': result.get('error')}, status=400)
