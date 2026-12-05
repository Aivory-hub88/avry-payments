"""
Wallet Service - Manages user wallet and transaction operations
Implements secure transaction handling and audit trail.
"""

import logging
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from app.database import wallet_repo
from app.database.db_service import DatabaseService
from app.utils.id_generator import generate_id

# Initialize database service
db_service = DatabaseService()
from app.models.wallet import (
    Wallet, WalletTransaction, TransactionType, TransactionStatus,
    PaymentCard
)

logger = logging.getLogger(__name__)


class WalletService:
    """Service for managing user wallets and transactions"""

    # ======================================================================
    # Wallet Management
    # ======================================================================

    @staticmethod
    def get_or_create_wallet(user_id: str) -> Wallet:
        """
        Get existing wallet or create new one.
        
        Args:
            user_id: User identifier
            
        Returns:
            Wallet object
        """
        try:
            return wallet_repo.get_or_create(user_id)
        except Exception as e:
            logger.error(f"Error getting/creating wallet for user {user_id}: {str(e)}")
            raise

    @staticmethod
    def get_wallet(user_id: str) -> Optional[Wallet]:
        """Get wallet for user"""
        try:
            return wallet_repo.get(user_id)
        except Exception as e:
            logger.error(f"Error loading wallet for user {user_id}: {str(e)}")
            return None

    @staticmethod
    def get_wallet_balance(user_id: str) -> float:
        """Get current wallet balance"""
        wallet = WalletService.get_wallet(user_id)
        return wallet.balance if wallet else 0.0

    # ======================================================================
    # Transaction Management
    # ======================================================================

    @staticmethod
    def create_transaction(
        user_id: str,
        transaction_type: TransactionType,
        amount: float,
        description: str,
        reference_id: Optional[str] = None,
        metadata: Optional[dict] = None,
    ) -> Tuple[bool, Optional[WalletTransaction], str]:
        """
        Create a new transaction (internal use).
        
        Args:
            user_id: User identifier
            transaction_type: Type of transaction
            amount: Amount in USD
            description: Transaction description
            reference_id: Order/Purchase ID reference
            metadata: Additional metadata
            
        Returns:
            Tuple of (success, transaction, error_message)
        """
        try:
            transaction, error = wallet_repo.apply(
                user_id=user_id,
                transaction_type=transaction_type,
                amount=amount,
                description=description,
                reference_id=reference_id,
                metadata=metadata or {},
            )
            if transaction is None:
                return False, None, error

            logger.info(
                f"Transaction recorded - User: {user_id}, Type: {transaction_type}, "
                f"Amount: {transaction.amount}, New Balance: {transaction.balance_after}"
            )
            return True, transaction, ""

        except Exception as e:
            error_msg = f"Error creating transaction: {str(e)}"
            logger.error(error_msg)
            return False, None, error_msg

    @staticmethod
    def topup_wallet(user_id: str, amount: float, order_id: str) -> Tuple[bool, Dict, str]:
        """
        Add funds to wallet (called after successful Midtrans payment).
        
        Args:
            user_id: User identifier
            amount: Amount to add
            order_id: Midtrans order ID
            
        Returns:
            Tuple of (success, wallet_info, error_message)
        """
        success, transaction, error = WalletService.create_transaction(
            user_id=user_id,
            transaction_type=TransactionType.TOPUP,
            amount=amount,
            description=f"Wallet topup via Midtrans",
            reference_id=order_id,
            metadata={"order_id": order_id, "payment_method": "midtrans"},
        )

        if success:
            wallet = WalletService.get_wallet(user_id)
            return True, {
                "wallet_id": wallet.wallet_id,
                "balance": wallet.balance,
                "total_topup": wallet.total_topup,
                "transaction_id": transaction.transaction_id,
            }, ""
        else:
            return False, {}, error

    @staticmethod
    def deduct_for_purchase(
        user_id: str,
        amount: float,
        product: str,
        order_id: str,
    ) -> Tuple[bool, Dict, str]:
        """
        Deduct amount from wallet for purchase.
        
        Args:
            user_id: User identifier
            amount: Amount to deduct
            product: Product being purchased
            order_id: Purchase order ID
            
        Returns:
            Tuple of (success, transaction_info, error_message)
        """
        success, transaction, error = WalletService.create_transaction(
            user_id=user_id,
            transaction_type=TransactionType.PURCHASE,
            amount=amount,
            description=f"Purchase: {product}",
            reference_id=order_id,
            metadata={"product": product, "order_id": order_id},
        )

        if success:
            wallet = WalletService.get_wallet(user_id)
            return True, {
                "transaction_id": transaction.transaction_id,
                "balance_before": transaction.balance_before,
                "balance_after": transaction.balance_after,
                "wallet_balance": wallet.balance,
            }, ""
        else:
            return False, {}, error

    @staticmethod
    def refund_purchase(
        user_id: str,
        amount: float,
        order_id: str,
    ) -> Tuple[bool, Dict, str]:
        """
        Refund purchase amount back to wallet.
        
        Args:
            user_id: User identifier
            amount: Amount to refund
            order_id: Original purchase order ID
            
        Returns:
            Tuple of (success, transaction_info, error_message)
        """
        success, transaction, error = WalletService.create_transaction(
            user_id=user_id,
            transaction_type=TransactionType.REFUND,
            amount=amount,
            description=f"Refund for order: {order_id}",
            reference_id=order_id,
            metadata={"original_order_id": order_id},
        )

        if success:
            wallet = WalletService.get_wallet(user_id)
            return True, {
                "transaction_id": transaction.transaction_id,
                "balance_after": transaction.balance_after,
                "wallet_balance": wallet.balance,
            }, ""
        else:
            return False, {}, error

    @staticmethod
    def get_transaction_history(user_id: str, limit: int = 50) -> List[Dict]:
        """Get transaction history for user"""
        try:
            return wallet_repo.history(user_id, limit)
        except Exception as e:
            logger.error(f"Error loading transaction history for user {user_id}: {str(e)}")
            return []

    # ======================================================================
    # Payment Card Management
    # ======================================================================

    @staticmethod
    def save_payment_card(
        user_id: str,
        token: str,
        brand: str,
        last_four: str,
        holder_name: str,
        expiry_month: int,
        expiry_year: int,
        is_default: bool = False,
    ) -> Tuple[bool, Optional[PaymentCard], str]:
        """
        Save a new payment card for user.
        
        Args:
            user_id: User identifier
            token: Midtrans card token
            brand: Card brand (visa, mastercard, etc)
            last_four: Last 4 digits of card
            holder_name: Cardholder name
            expiry_month: Expiry month
            expiry_year: Expiry year
            is_default: Whether to set as default
            
        Returns:
            Tuple of (success, card, error_message)
        """
        try:
            card = PaymentCard(
                card_id=generate_id("card"),
                user_id=user_id,
                token=token,
                brand=brand.lower(),
                last_four=last_four,
                holder_name=holder_name,
                expiry_month=expiry_month,
                expiry_year=expiry_year,
                is_default=is_default,
                is_active=True,
                created_at=datetime.utcnow(),
                updated_at=datetime.utcnow(),
            )

            # If setting as default, unset others
            if is_default:
                cards = db_service.load_all_json("payment_cards")
                for c in cards:
                    if c.get("user_id") == user_id and c.get("is_default"):
                        c["is_default"] = False
                        db_service.save_json("payment_cards", c.get("card_id"), c)

            card_dict = card.model_dump(mode='json')
            db_service.save_json("payment_cards", card.card_id, card_dict)
            logger.info(f"Saved payment card for user {user_id}: {card.card_id}")
            
            return True, card, ""
        except Exception as e:
            error_msg = f"Error saving payment card: {str(e)}"
            logger.error(error_msg)
            return False, None, error_msg

    @staticmethod
    def get_payment_cards(user_id: str) -> List[PaymentCard]:
        """Get all payment cards for user"""
        try:
            cards = db_service.load_all_json("payment_cards")
            user_cards = [PaymentCard(**c) for c in cards if c.get("user_id") == user_id and c.get("is_active")]
            return user_cards
        except Exception as e:
            logger.error(f"Error loading payment cards for user {user_id}: {str(e)}")
            return []

    @staticmethod
    def get_default_card(user_id: str) -> Optional[PaymentCard]:
        """Get default payment card for user"""
        try:
            cards = db_service.load_all_json("payment_cards")
            card_data = next(
                (c for c in cards if c.get("user_id") == user_id and c.get("is_default") and c.get("is_active")),
                None
            )
            return PaymentCard(**card_data) if card_data else None
        except Exception as e:
            logger.error(f"Error loading default card for user {user_id}: {str(e)}")
            return None

    @staticmethod
    def delete_card(card_id: str) -> Tuple[bool, str]:
        """Soft delete a payment card"""
        try:
            cards = db_service.load_all_json("payment_cards")
            card = next((c for c in cards if c.get("card_id") == card_id), None)
            
            if not card:
                return False, "Card not found"
            
            card["is_active"] = False
            card["updated_at"] = datetime.utcnow().isoformat()
            db_service.save_json("payment_cards", card_id, card)
            
            logger.info(f"Deleted payment card: {card_id}")
            return True, ""
        except Exception as e:
            error_msg = f"Error deleting card: {str(e)}"
            logger.error(error_msg)
            return False, error_msg


# Create global wallet service instance
wallet_service = WalletService()
