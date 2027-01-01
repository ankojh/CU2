"""Loopback catalog fixture shops, typed money/answer logic, and bench reader for CU-29."""

from .money import (
    CatalogOffer,
    ComparisonAnswer,
    Money,
    OfferLimits,
    ShippingFee,
    ShippingRule,
    ShopQuote,
    clean_display_name,
    compare_offers,
    format_minor,
    parse_price_minor,
    parse_shipping_fee,
    quote_offer,
)
from .profile import build_catalog_policy_profile, build_catalog_site_profile
from .reader import CatalogReader, CatalogReadRecord
from .shop import CatalogItemSpec, CatalogShop, build_default_shops

__all__ = [
    "CatalogItemSpec",
    "CatalogOffer",
    "CatalogReadRecord",
    "CatalogReader",
    "CatalogShop",
    "ComparisonAnswer",
    "Money",
    "OfferLimits",
    "ShippingFee",
    "ShippingRule",
    "ShopQuote",
    "build_catalog_policy_profile",
    "build_catalog_site_profile",
    "build_default_shops",
    "clean_display_name",
    "compare_offers",
    "format_minor",
    "parse_price_minor",
    "parse_shipping_fee",
    "quote_offer",
]
