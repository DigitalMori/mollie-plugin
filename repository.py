"""Persistence of Mollie payments (the plugin owns its table)."""

from typing import Optional

from sqlalchemy.orm import Session

from app.plugins.mollie.models import MolliePaymentORM


class MolliePaymentRepository:
    def __init__(self, db: Session):
        self.db = db

    def get_by_reference(self, reference: str) -> Optional[MolliePaymentORM]:
        return self.db.query(MolliePaymentORM).filter(MolliePaymentORM.reference == reference).first()

    def get_by_payment_id(self, payment_id: str) -> Optional[MolliePaymentORM]:
        return self.db.query(MolliePaymentORM).filter(MolliePaymentORM.payment_id == payment_id).first()

    def get_by_order_id(self, order_id: int) -> Optional[MolliePaymentORM]:
        """The Mollie payment that paid ``order_id`` (None for an order paid another way)."""
        return (
            self.db.query(MolliePaymentORM)
            .filter(MolliePaymentORM.order_id == order_id)
            .order_by(MolliePaymentORM.id.desc())
            .first()
        )

    def awaiting_capture(self) -> list:
        """Payments whose money is only held: their order must still ship (capture) or be cancelled (release)."""
        return self.db.query(MolliePaymentORM).filter(MolliePaymentORM.status == "AUTHORIZED").all()

    def lock(self, tx: MolliePaymentORM) -> MolliePaymentORM:
        """Re-read the payment under a row lock (SELECT ... FOR UPDATE) until the next commit."""
        return (
            self.db.query(MolliePaymentORM)
            .filter(MolliePaymentORM.id == tx.id)
            .with_for_update()
            .populate_existing()
            .one()
        )

    def add(self, tx: MolliePaymentORM) -> MolliePaymentORM:
        self.db.add(tx)
        return tx

    def commit(self) -> None:
        self.db.commit()
