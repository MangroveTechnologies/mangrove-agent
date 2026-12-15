"""Execute only a protected human return intent with the original refund ID."""
import logging

from src.custody import client


def progress(snapshot):
    from src.services import batch_payment_service as batch
    try:
        request = client.call('refund_work', {})
    except Exception:
        logging.getLogger(__name__).warning('Protected return status unavailable; other wallet work remains independent')
        return
    if not request:
        return
    if (request['wallet'] != snapshot['selected_wallet'] or request['chainId'] != snapshot['chain_id']
            or request['origin'] != snapshot['service_origin']):
        logging.getLogger(__name__).warning('Protected return wallet scope changed; no return submitted')
        return
    def report(phase, **fields):
        return client.call('refund_report', dict(identifier=request['id'], phase=phase, **fields))
    try:
        if request.get('cancel_requested'):
            result = batch.cancel_native_refund(request['id'], request['channel'])
            report('cancelled' if result['state'] == 'cancelled' else 'review')
            return
        identifier = request.get('refund_id')
        if not identifier:
            prepared = batch.prepare_refund(request['channel'], expected_amount=request['amount'],
                                            expected_charged=request['charged'], requested_refund_id=request['id'])
            if prepared.get('amount') != request['amount'] or prepared.get('charged') != request['charged']:
                report('review')
                return
            identifier = prepared['refundId']
            # Custody commits this exact identity before any signing/submission.
            report('prepared', refund_id=identifier, amount=prepared['amount'], charged=prepared['charged'])
        result = batch.submit_refund(identifier)
        if result['state'] == 'confirmed':
            # A replayed confirmed local row must retain its transaction evidence.
            report('confirmed', refund_id=identifier, transaction=result.get('transaction'))
        elif result['state'] == 'review':
            report('review')
        else:
            report('pending')
    except Exception:
        # Custody bounds attempts and preserves the approved original identity.
        # Provider exceptions may contain credentials; log only this fixed event.
        logging.getLogger(__name__).warning('Original escrow return awaits verification; identity and holds retained')
