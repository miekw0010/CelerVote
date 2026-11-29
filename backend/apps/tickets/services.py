import uuid
import requests
import logging
from django.conf import settings
from django.utils import timezone
from django.db import transaction
from .models import TicketEvent, TicketTier, Ticket
from decimal import Decimal
from apps.payments.models import calculate_fee, total_with_fee, NaloCheckoutService

logger = logging.getLogger(__name__)

nalo_checkout = NaloCheckoutService()


def _assert_purchasable(tier, quantity):
    """Raise ValueError unless `quantity` tickets of `tier` can be bought right now."""
    event = tier.event

    # Reject if event is no longer active or published
    if not event.is_active or not event.is_published:
        raise ValueError('This event is not available for ticket purchases.')

    # Reject if the event date has already passed
    if event.event_date < timezone.now():
        raise ValueError('This event has already taken place. Ticket purchases are closed.')

    # Reject if end_date is set and has passed
    if event.end_date and event.end_date < timezone.now():
        raise ValueError('Ticket sales for this event have ended.')

    # Reject if tier is inactive
    if not tier.is_active:
        raise ValueError('This ticket tier is no longer available.')

    if tier.tickets_remaining < quantity:
        raise ValueError(f'Only {tier.tickets_remaining} tickets remaining.')


def create_ussd_ticket_order(tier_id, quantity, buyer_name, buyer_phone, user):
    """
    Create a pending ticket order for a USSD purchase.

    No hosted checkout is opened: the caller sends a direct MoMo prompt using the
    returned reference. The order is tagged source=ussd so only the USSD payment
    callback may fulfil it. Customer is billed base + service fee, exactly like web.
    """
    tier = TicketTier.objects.select_related('event').get(id=tier_id)
    _assert_purchasable(tier, quantity)

    base_amount   = tier.price * quantity
    service_fee   = calculate_fee(base_amount)
    total_charged = total_with_fee(base_amount)

    reference = f"TKT-{uuid.uuid4().hex[:12].upper()}"
    ticket = Ticket.objects.create(
        tier         = tier,
        buyer        = user,
        buyer_name   = buyer_name,
        buyer_email  = '',            # phone-only buyer: no email is sent
        buyer_phone  = buyer_phone,
        quantity     = quantity,
        total_amount = base_amount,
        status       = 'pending',
        paystack_ref = reference,
        notifications_sent = {'source': 'ussd'},
    )
    return {
        'ticket':        ticket,
        'reference':     reference,
        'base_amount':   base_amount,
        'service_fee':   service_fee,
        'total_charged': total_charged,
    }


def initiate_ticket_payment(tier_id, quantity, buyer_name, buyer_email, buyer_phone, user,
                            callback_url='', referral_url=''):
    """Create a pending ticket order and open a Nalo hosted-checkout session."""
    tier  = TicketTier.objects.select_related('event').get(id=tier_id)
    event = tier.event

    _assert_purchasable(tier, quantity)

    # Create ONE pending order ticket — will be split into individual tickets on payment success.
    # If no email provided, generate a dummy from phone.
    if not buyer_email:
        phone_clean = (buyer_phone or '').replace('+', '').replace(' ', '')
        buyer_email = f'{phone_clean}@celervote.com'

    ticket = Ticket.objects.create(
        tier         = tier,
        buyer        = user,
        buyer_name   = buyer_name,
        buyer_email  = buyer_email,
        buyer_phone  = buyer_phone or '',
        quantity     = quantity,
        total_amount = tier.price * quantity,
        status       = 'pending',
    )

    reference           = f"TKT-{uuid.uuid4().hex[:12].upper()}"
    ticket.paystack_ref = reference          # column is reused for any provider's reference
    ticket.save(update_fields=['paystack_ref'])

    # Customer is billed base + service fee. Ticket.total_amount stays the base
    # price so organizer revenue is unaffected.
    base_amount   = tier.price * quantity
    service_fee   = calculate_fee(base_amount)
    total_charged = total_with_fee(base_amount)

    result = nalo_checkout.create_checkout_session(
        order_id      = reference,
        reference     = reference,
        amount_ghs    = total_charged,
        customer_name = buyer_name or 'Customer',
        referral_url  = referral_url,
        callback_url  = callback_url,
        products      = [{
            'name':  f'{quantity} x {tier.name} ticket(s) - {event.title}'[:120],
            'count': 1,
            'price': f'{float(total_charged):.2f}',
        }],
    )

    if not result.get('success'):
        ticket.delete()
        raise ValueError(result.get('error') or 'Payment initialization failed.')

    return {
        'ticket_id':     str(ticket.id),
        'ticket_code':   ticket.ticket_code,
        'reference':     reference,
        'checkout_url':  result['checkout_url'],
        'amount':        float(tier.price) * quantity,
        'service_fee':   float(service_fee),
        'total_charged': float(total_charged),
    }


def _order_tickets(order, reference):
    """All paid tickets belonging to one order (order ticket + extras)."""
    all_order_tickets = list(Ticket.objects.filter(
        buyer_email=order.buyer_email,
        tier=order.tier,
        status='paid',
        paystack_ref__startswith=reference,
    ).order_by('created_at'))
    return all_order_tickets or [order]


def verify_ticket_payment(reference, webhook_payload=None, confirmed=False):
    """
    Confirm a ticket payment with Nalo and create one individual ticket per quantity purchased.

    `webhook_payload` is passed by the Nalo webhook. A COMPLETED webhook whose amount
    matches what we billed is accepted directly; anything else is confirmed by asking
    Nalo's status endpoint, so a bare/forged call can never mint tickets.
    `confirmed=True` means the caller has already authenticated the payment (the
    USSD MoMo callback, which has no Nalo status endpoint to ask) and skips the
    remote check. Never pass it for unauthenticated input.
    Returns (tickets, "success" | "already_paid") or (None, <message>).
    """
    try:
        order = Ticket.objects.select_related('tier__event', 'buyer').get(paystack_ref=reference)
    except Ticket.DoesNotExist:
        return None, "Ticket not found."

    if order.status != 'paid' and not confirmed:
        expected = total_with_fee(order.tier.price * order.quantity)
        confirmed = False

        if webhook_payload and str(webhook_payload.get('status', '')).upper() == 'COMPLETED':
            try:
                paid = Decimal(str(webhook_payload.get('amount', '0')))
                confirmed = paid >= expected
                if not confirmed:
                    logger.warning(f'Ticket webhook amount mismatch ref={reference} paid={paid} expected={expected}')
            except Exception:
                confirmed = False

        if not confirmed:
            result = nalo_checkout.check_status(order_id=reference)
            confirmed = bool(result.get('success') and str(result.get('status', '')).upper() == 'COMPLETED')

        if not confirmed:
            return None, "Payment not confirmed yet."

    if order.status == 'paid':
        return _order_tickets(order, reference), "already_paid"

    paid_at = timezone.now()

    with transaction.atomic():
        # The Nalo webhook and the browser's polling both land here at nearly the
        # same moment. Lock the order row and re-check its status so only ONE of
        # them fulfils it — otherwise tickets and SMS/emails get sent twice.
        order = Ticket.objects.select_for_update().get(pk=order.pk)
        if order.status == 'paid':
            return _order_tickets(order, reference), "already_paid"

        quantity = order.quantity  # save before we overwrite it

        # Convert the order ticket into individual ticket #1 (qty 1, not qty N)
        order.status       = 'paid'
        order.paid_at      = paid_at
        order.quantity     = 1
        order.total_amount = order.tier.price
        order.generate_qr_code()
        order.save()

        # Create individual tickets #2 through #N, each with a unique code & QR
        extra_tickets = []
        for i in range(1, quantity):
            extra = Ticket(
                tier         = order.tier,
                buyer        = order.buyer,
                buyer_name   = order.buyer_name,
                buyer_email  = order.buyer_email,
                buyer_phone  = order.buyer_phone,
                quantity     = 1,
                total_amount = order.tier.price,
                status       = 'paid',
                paid_at      = paid_at,
                paystack_ref = f"{reference}-{i}",
            )
            extra.save()  # triggers unique ticket_code generation via model.save()
            extra.generate_qr_code()
            extra.save(update_fields=['qr_code'])
            extra_tickets.append(extra)

    # Send ONE confirmation email listing all tickets
    try:
        from .tasks import send_ticket_order_confirmation_task
        all_ticket_ids = [str(order.id)] + [str(t.id) for t in extra_tickets]
        try:
            send_ticket_order_confirmation_task.apply_async(
                args=[all_ticket_ids],
                countdown=2,
            )
        except Exception:
            # Celery not running — call synchronously so email still goes out
            logger.warning("Celery unavailable — sending ticket email synchronously")
            send_ticket_order_confirmation_task(all_ticket_ids)
    except Exception as e:
        logger.warning(f"Could not send ticket notification: {e}")

    all_tickets = [order] + extra_tickets
    return all_tickets, "success"


def get_ticket_stats(event_id):
    """Get ticket sales stats for admin dashboard."""
    from django.db.models import Sum
    tiers = TicketTier.objects.filter(event_id=event_id)
    stats = []
    for tier in tiers:
        sold_count = Ticket.objects.filter(
            tier=tier,
            status__in=['paid', 'used']
        ).aggregate(total=Sum('quantity'))['total'] or 0

        stats.append({
            'tier_id':   str(tier.id),
            'tier_name': tier.name,
            'price':     float(tier.price),
            'quantity':  tier.quantity,
            'sold':      sold_count,
            'remaining': tier.quantity - sold_count,
            'revenue':   float(tier.price) * sold_count,
        })
    return stats
