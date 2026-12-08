"""A key pasted into a chat is found at admission and never kept or sent in clear.

`find_pasted_keys` is the one detector: the platform's secret shapes (`redact._SECRET_PATTERNS`) plus the common key shapes
people paste (WooCommerce ck_/cs_, Stripe, GitHub fine-grained, JWT) and a long high-entropy token next to a word like key,
token, secret or password (English or Persian). Ordinary business text must pass unchanged: that set is pinned here too."""
import pytest

from agentogami.kernel.events.pasted_keys import DROPPED, find_pasted_keys, mask_pasted_keys

WOO_CK = "ck_" + "4f1a9c2e7b3d5f80a6c4e2b1d9f7a5c3e1b0d8f6"
WOO_CS = "cs_" + "9e8d7c6b5a4f3e2d1c0b9a8f7e6d5c4b3a2f1e0d"
ANTHROPIC = "sk-ant-api03-" + "Zq7Lm2Xv9Pw4Rt6Ny8Bk3Hd5Jf1Gs0Ac-QeWuIo_pAsDfGhJkL"
OPENAI = "sk-proj-" + "Q2w3E4r5T6y7U8i9O0pAsDfGhJkLzXcVbNm1234"
STRIPE = "sk_live_" + "51HqLyjWDarjtT1zdp7dcXkZmQ"
GITHUB = "ghp_" + "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3z5A"
GITHUB_PAT = "github_pat_" + "11ABCDEFG0123456789_abcdefghijklmnopqrstuvwxyzABCDEF"
AWS = "AKIA" + "IOSFODNN7EXAMPLE"
JWT = "eyJhbGciOiJIUzI1NiJ9." + "eyJzdWIiOiIxMjM0NTY3ODkwIn0." + "dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
GENERIC = "Xk9pQ2mL7vN4rT8wZ3yB6cD1"
AWS_SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCY" + "EXAMPLEKEY"


@pytest.mark.parametrize(("text", "value", "label"), [
    (f"here is our shop key: {WOO_CK}", WOO_CK, "WooCommerce consumer key"),
    (f"and the secret {WOO_CS}.", WOO_CS, "WooCommerce consumer secret"),
    (f"use {ANTHROPIC} for the model", ANTHROPIC, "Anthropic key"),
    (f"OPENAI_API_KEY={OPENAI}", OPENAI, "OpenAI key"),
    (f"stripe: {STRIPE}", STRIPE, "Stripe key"),
    (f"token {GITHUB}", GITHUB, "GitHub token"),
    (f"pat {GITHUB_PAT}", GITHUB_PAT, "GitHub token"),
    (f"aws id {AWS}", AWS, "AWS access key"),
    (f"bearer {JWT}", JWT, "access token"),
    (f"API key: {GENERIC}", GENERIC, "key"),
    (f"the password is {GENERIC} ok", GENERIC, "key"),
    (f"aws secret access key {AWS_SECRET}", AWS_SECRET, "key"),
    (f"{GENERIC} is the api token", GENERIC, "key"),
    (f"کلید فروشگاه ما این است: {WOO_CK} لطفا وصل کن", WOO_CK, "WooCommerce consumer key"),
    (f"رمز عبور: {GENERIC}", GENERIC, "key"),
])
def test_a_pasted_key_is_found_with_its_kind(text, value, label):
    [found] = find_pasted_keys(text)
    assert text[found.start:found.end] == value
    assert found.label == label


def test_a_woocommerce_pair_is_two_keys_and_persian_around_them_is_kept():
    text = f"سلام، کلید فروشگاه: {WOO_CK} و رمز: {WOO_CS} ممنون"
    masked = mask_pasted_keys(text, lambda found, index: f"[{index}:{found.label}]")
    assert masked == "سلام، کلید فروشگاه: [1:WooCommerce consumer key] و رمز: [2:WooCommerce consumer secret] ممنون"


def test_the_default_mask_drops_the_key_with_a_note():
    masked = mask_pasted_keys(f"my key {ANTHROPIC} thanks")
    assert ANTHROPIC not in masked and "sk-ant" not in masked
    assert masked == f"my key {DROPPED} thanks"


def test_a_key_split_by_an_invisible_character_is_still_found():
    hidden = WOO_CK[:10] + "​" + WOO_CK[10:]
    masked = mask_pasted_keys(f"key {hidden}")
    assert WOO_CK[10:] not in masked and WOO_CK[:10] not in masked


def test_a_private_key_block_is_removed_whole():
    block = "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA7\nabcDEF123\n-----END RSA PRIVATE KEY-----"
    masked = mask_pasted_keys(f"the deploy key:\n{block}\nthanks")
    assert "MIIEpAIBAAKCAQEA7" not in masked and "abcDEF123" not in masked and masked.endswith("\nthanks")


ORDINARY = [
    "Order #100234567 was paid on 2026-11-28 for $1,249.99 (tax 9%).",
    "سفارش شماره ۱۰۰۲۳۴ در تاریخ ۱۴۰۵/۰۹/۰۷ به مبلغ ۱٬۲۵۰٬۰۰۰ تومان ثبت شد.",
    "Our order key is ORD-2024-000123456789 and the invoice INV-99887766554433.",
    "The API docs: https://woocommerce.github.io/woocommerce-rest-api-docs/#authentication",
    "Token endpoint https://api.shop.example/v1/oauth/token?grant_type=client_credentials",
    "Key page: https://shop.example.com/products/very-long-product-slug-for-winter-2024",
    "Logo: data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==",
    "the key question is how many customers asked about refunds in 2025",
    "password reset emails go out from support@shop.example within 5 minutes",
    "The tracking number 1Z999AA10123456784 and customer id cus_12345 are fine.",
    "secret sauce: use the WooCommerce REST API version 3 with read permission",
    "token budget is 120000 per day, key metrics are revenue_per_customer_2025_q3",
    "SKU key: TSHIRT-RED-XL-2025-COTTON-ORGANIC",
    "the session id 550e8400-e29b-41d4-a716-446655440000 looked wrong",
    "تعداد سفارش‌های امروز ۴۵ عدد است و رمز موفقیت ما پاسخ سریع است.",
    "file key_figures_report_2025_final_v2.xlsx has the numbers",
]


@pytest.mark.parametrize("text", ORDINARY)
def test_ordinary_business_text_passes_unchanged(text):
    assert find_pasted_keys(text) == []
    assert mask_pasted_keys(text) == text
