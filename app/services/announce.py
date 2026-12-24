"""Turn order changes into live events (owner screen) and Telegram alerts."""

from typing import Any

from app.models import Order, OrderStatus, PaymentMethod
from app.services.events import publish
from app.services.notifier import notify_owner
from app.services.qr_generator import format_naira

METHOD_LABEL = {
    PaymentMethod.CASH: "Cash",
    PaymentMethod.POS_CARD: "Card (POS)",
    PaymentMethod.BANK_TRANSFER: "Transfer",
    PaymentMethod.PLATFORM: "Delivery app",
}
WAITING = (OrderStatus.PENDING_PAYMENT, OrderStatus.PENDING_SYNC_VERIFICATION)


def order_summary(order: Order, staff_name: str) -> dict[str, Any]:
    return {
        "order_id": str(order.id),
        "status": order.status.value,
        "payment_method": order.payment_method.value,
        "order_source": order.order_source.value,
        "total_amount_kobo": order.total_amount_kobo,
        "staff_id": str(order.staff_id),
        "staff_name": staff_name,
        "customer_name": order.customer_name,
        "offline_sender_name": order.offline_sender_name,
        "payment_reference": order.payment_reference,
        "external_order_ref": order.external_order_ref,
        "created_at": order.created_at.isoformat(),
    }


def announce_order_created(order: Order, staff_name: str) -> None:
    publish("order_created", order_summary(order, staff_name))
    if order.status in WAITING:
        who = order.offline_sender_name or order.customer_name or "customer"
        lines = [
            f"⏳ ₦{format_naira(order.total_amount_kobo)} {METHOD_LABEL[order.payment_method]} needs your confirmation",
            f"From: {who}",
            f"Cashier: {staff_name}",
            f"Source: {order.order_source.value}",
        ]
        ref = order.payment_reference or order.offline_transfer_session_id
        if ref:
            lines.append(f"Ref: {ref}")
        notify_owner("\n".join(lines))
