"""Card numbers and CVVs must never reach this service."""

from app.routes.wallet import router


def test_wallet_router_exposes_no_card_endpoint():
    paths = [route.path for route in router.routes]
    assert paths, "router lost all its routes"
    assert not [p for p in paths if "/cards" in p]
