"""Compass plans and Drive storage add-ons: priced, named and counted as monthly."""

from app.services import commission, pricing

PRICES = {
    "compass_starter": 19.0, "compass_growth": 39.0, "compass_team": 69.0,
    "drive_storage_200": 3.0, "drive_storage_500": 6.0, "drive_storage_1000": 10.0, "drive_storage_2000": 18.0,
}


def test_each_product_has_its_price_and_kind():
    for product, price in PRICES.items():
        assert pricing.FIXED_PRICES_USD[product] == price
        assert pricing.is_compass_product(product) == product.startswith("compass")
        assert pricing.is_drive_storage_product(product) == product.startswith("drive")
        assert not pricing.is_suite_product(product)


def test_commission_counts_them_as_one_month():
    for product in PRICES:
        assert commission.plan_months(product) == 1
