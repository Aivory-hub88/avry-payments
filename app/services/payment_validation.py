"""
Payment validation service using database payment records.
"""

from typing import Optional
from datetime import datetime

from app.models.validation import ValidationResult
from app.database.db_service import db
from app.services import pricing


class PaymentValidationService:
    """
    Validates payment status for product access by checking database payment records.
    
    All users (including super admin) validated identically - super admin has seeded payment records.
    """
    
    # Prices are NOT restated here. This class used to carry its own copy of
    # the catalogue, which drifted: it priced Enterprise at $1000 while the
    # gateway charged $499, and it kept the pre-rebrand `foundation`/`pro` ids
    # after the pricing page had moved to `operational`/`business`. Everything
    # now reads `app.services.pricing`, the same module that prices the actual
    # Midtrans transaction, so the two can no longer disagree.
    
    async def validate_blueprint_access(
        self,
        user_id: str
    ) -> ValidationResult:
        """
        Check if user can access Blueprint generation by checking payment records.
        
        Args:
            user_id: User identifier
            
        Returns:
            ValidationResult with access decision
        """
        # Check for paid blueprint record in database (either ai_blueprint or ai_bundle)
        payments = db.load_all_json("payments")
        user_blueprint_payment = next(
            (p for p in payments 
             if p.get("user_id") == user_id 
             and p.get("product") in ["ai_blueprint", "ai_bundle"] 
             and p.get("status") == "paid"),
            None
        )
        
        if user_blueprint_payment:
            return ValidationResult(
                allowed=True,
                bypass=False,
                message="Blueprint access granted - payment verified",
                payment_required=False
            )
        
        # Payment required
        return ValidationResult(
            allowed=False,
            bypass=False,
            message=f"Payment required: ${self._get_price('ai_blueprint')} for AI Blueprint",
            payment_required=True
        )
    
    async def validate_snapshot_access(
        self,
        user_id: str
    ) -> ValidationResult:
        """
        Check if user can access Snapshot generation by checking payment records.
        
        Args:
            user_id: User identifier
            
        Returns:
            ValidationResult with access decision
        """
        # Check for paid snapshot record in database (either ai_snapshot or ai_bundle)
        payments = db.load_all_json("payments")
        user_snapshot_payment = next(
            (p for p in payments 
             if p.get("user_id") == user_id 
             and p.get("product") in ["ai_snapshot", "ai_bundle"] 
             and p.get("status") == "paid"),
            None
        )
        
        if user_snapshot_payment:
            return ValidationResult(
                allowed=True,
                bypass=False,
                message="Snapshot access granted - payment verified",
                payment_required=False
            )
        
        # Payment required
        return ValidationResult(
            allowed=False,
            bypass=False,
            message=f"Payment required: ${self._get_price('ai_snapshot')} for AI Snapshot",
            payment_required=True
        )
    
    async def record_payment(
        self,
        user_id: str,
        amount: float,
        payment_method: str = "stripe",
        product: str = "ai_blueprint",
        order_id: Optional[str] = None,
    ) -> bool:
        """
        Record successful payment.
        
        Args:
            user_id: User identifier
            amount: Payment amount
            payment_method: Payment method used
            product: Product purchased (ai_snapshot, ai_blueprint, ai_bundle, step3_subscription)
            order_id: Optional Midtrans order ID
            
        Returns:
            True if recorded successfully
        """
        try:
            from app.utils.id_generator import generate_id
            
            from app.database import payment_repo
            from app.services import fx

            payment_id = generate_id("payment")
            # A manual record has no Midtrans order, so synthesise a stable id:
            # the ledger is keyed on order_id and it must stay unique.
            resolved_order_id = order_id or f"manual_{payment_id}"

            rate = fx.current_rate()
            payment_repo.create({
                "payment_id": payment_id,
                "order_id": resolved_order_id,
                "user_id": user_id,
                "product": product,
                "amount": amount,
                "amount_idr": int(round(amount * rate)),
                "usd_idr_rate": rate,
                # Recorded as already settled: an admin only books a payment that
                # actually happened outside the gateway (bank transfer, cash).
                "status": "paid",
                "payment_method": payment_method,
            })
            return True
            
        except Exception as e:
            print(f"Error recording payment: {e}")
            return False
    
    async def check_payment_status(
        self,
        user_id: str,
        product: str = "ai_blueprint"
    ) -> bool:
        """
        Check if user has paid for product.
        
        Args:
            user_id: User identifier
            product: Product to check (ai_snapshot, ai_blueprint, ai_bundle, step3_subscription)
            
        Returns:
            True if payment completed
        """
        from app.database import payment_repo

        rows, _ = payment_repo.query(user_id=user_id, status="paid", limit=500)
        return any(
            p.get("product") == product
            or (product in ["ai_snapshot", "ai_blueprint"] and p.get("product") == "ai_bundle")
            for p in rows
        )
    
    async def validate_access(
        self,
        user_id: str,
        product: str
    ) -> ValidationResult:
        """
        Generic access validation for any product.
        
        Args:
            user_id: User identifier
            product: Product to validate (ai_snapshot, ai_blueprint, operational, business, credits_*)
            
        Returns:
            ValidationResult with access decision
        """
        payments = db.load_all_json("payments")
        
        # Check for subscription products
        # Canonical 2026 tier ids; the pre-rebrand ids are normalised onto
        # them by `pricing.canonical_product` so an older stored product row
        # still matches.
        subscription_products = ["operational", "business"]
        product = pricing.canonical_product(product)
        if product in subscription_products:
            user_subscription = next(
                (p for p in payments 
                 if p.get("user_id") == user_id 
                 and p.get("product") == product 
                 and p.get("status") == "paid"),
                None
            )
            if user_subscription:
                return ValidationResult(
                    allowed=True,
                    bypass=False,
                    message=f"{product.capitalize()} access granted - payment verified",
                    payment_required=False
                )
            price = self._get_price(product)
            return ValidationResult(
                allowed=False,
                bypass=False,
                message=f"Payment required: ${price} for {product.capitalize()} plan",
                payment_required=True
            )
        
        # Aivory Mail and Suite SKUs: access means a settled order for that exact SKU.
        # Quota and expiry live in avry-backend and the app itself, not here; this only
        # answers "has this user paid for it".
        if pricing.is_mail_product(product) or pricing.is_suite_product(product) or pricing.is_compass_product(product) or pricing.is_drive_storage_product(product):
            user_mail = next(
                (p for p in payments
                 if p.get("user_id") == user_id
                 and p.get("product") == product
                 and p.get("status") == "paid"),
                None,
            )
            if user_mail:
                return ValidationResult(
                    allowed=True,
                    bypass=False,
                    message=f"{product} access granted - payment verified",
                    payment_required=False,
                )
            return ValidationResult(
                allowed=False,
                bypass=False,
                message=f"Payment required: ${self._get_price(product):g} for {pricing.product_name(product)}",
                payment_required=True,
            )

        # Check for one-time products
        if product in ["ai_snapshot", "ai_blueprint", "ai_fullstack", "ai_starter"]:
            return await self._validate_one_time_product(user_id, product)
        
        # Check for credits
        if product.startswith("credits_"):
            return await self._validate_credits(user_id, product)
        
        return ValidationResult(
            allowed=False,
            bypass=False,
            message="Product not found",
            payment_required=True
        )
    
    async def _validate_one_time_product(self, user_id: str, product: str) -> ValidationResult:
        """Validate one-time purchase products."""
        payments = db.load_all_json("payments")
        user_payment = next(
            (p for p in payments 
             if p.get("user_id") == user_id 
             and p.get("product") == product 
             and p.get("status") == "paid"),
            None
        )
        
        if user_payment:
            return ValidationResult(
                allowed=True,
                bypass=False,
                message=f"{product} access granted - payment verified",
                payment_required=False
            )
        
        price = self._get_price(product)
        return ValidationResult(
            allowed=False,
            bypass=False,
            message=f"Payment required: ${price} for {product}",
            payment_required=True
        )
    
    async def _validate_credits(self, user_id: str, product: str) -> ValidationResult:
        """Validate credit top-up products."""
        payments = db.load_all_json("payments")
        credit_amount = int(product.split("_")[1])
        
        user_credits = sum(
            p.get("amount", 0) for p in payments 
            if p.get("user_id") == user_id 
            and p.get("product") == product 
            and p.get("status") == "paid"
        )
        
        if user_credits >= credit_amount:
            return ValidationResult(
                allowed=True,
                bypass=False,
                message=f"{credit_amount} credits verified",
                payment_required=False
            )
        
        price = pricing.CREDIT_PACKS_USD.get(credit_amount, 0)
        return ValidationResult(
            allowed=False,
            bypass=False,
            message=f"Payment required: ${price} for {credit_amount} credits",
            payment_required=True
        )
    
    def _get_price(self, product: str) -> float:
        """
        Get the price for any product, from the authoritative catalogue.

        Returns 0 for anything not sellable, preserving the previous
        dict-lookup behaviour for unknown ids.
        """
        try:
            # Not int(): a fractional price must not be truncated.
            price = pricing.resolve_price_usd(product)
            return int(price) if float(price).is_integer() else price
        except pricing.UnknownProduct:
            return 0
