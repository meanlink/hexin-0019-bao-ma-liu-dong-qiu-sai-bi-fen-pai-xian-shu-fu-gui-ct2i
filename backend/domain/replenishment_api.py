from fastapi import APIRouter, Depends

from core.access import allow
from core.db import transaction

from .replenishment import list_orders, receive_stock, sign_batch
from .replenishment_input import ReceiptInput, ReplenishmentSignInput

router = APIRouter(prefix="/supply", tags=["Harness replenishment sheets"])


@router.post("/replenishment/sign")
def sign(spec: ReplenishmentSignInput, actor=Depends(allow("admin", "operator"))):
    with transaction() as conn:
        return sign_batch(conn, spec.request_key, actor["username"])


@router.get("/replenishment/orders")
def orders(actor=Depends(allow("admin", "operator", "viewer"))):
    with transaction() as conn:
        return list_orders(conn)


@router.post("/replenishment/orders/{order_id}/receipt")
def receipt(
    order_id: int, spec: ReceiptInput, actor=Depends(allow("admin", "operator"))
):
    with transaction() as conn:
        return receive_stock(conn, order_id, spec.serials)
