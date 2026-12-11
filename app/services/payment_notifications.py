"""Rules for a payer who paid for another subscriber. No network or DB access."""
from __future__ import annotations


def payer_notice(
    payer_id: int | None, owner_id: int, payment_id: int, approved: bool
) -> tuple[int, str] | None:
    """The owner gets a separate notice. Never disclose their details to the payer."""
    recipient = int(payer_id or 0)
    if recipient <= 0 or recipient == int(owner_id):
        return None
    if approved:
        return recipient, f"✅ Ваш платёж №{payment_id} подтверждён."
    return recipient, f"❌ Чек №{payment_id} отклонён. Если перевод прошёл, обратитесь в поддержку."
