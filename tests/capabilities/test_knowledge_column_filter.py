"""P69: internal columns of a CSV never reach knowledge (the pure column filter; the ingest path is in
tests/kernel/gateway/test_knowledge_internal_columns.py).

Evidence: ~/agentogami-temp/e2e-golden/08-synthetic/S6/run-1/README.md (GAP 1): a catalog CSV with `cost_price` and
`Supplier` columns was ingested raw, so its cost figures and supplier names sat in the served agent's chunks and
embeddings, guarded only by instructions. The filter runs on the extracted text, before chunking and before the content hash.
"""
from __future__ import annotations

import pytest

from agentogami.capabilities.knowledge.ingest import InternalColumnsRefused, drop_internal_columns

CATALOG = (
    "SKU,Name,Price,cost_price,Supplier,Notes\n"
    "PE-1001,Single-pole switch,185000,121000,Tehran Supply Co,\n"
    'PE-1002,"Socket, earthed",212000,140000,"Tehran Supply, Co",ok\n'
    'PE-1003,"Cable\n2.5 mm",950000,"1,230,000","Delta\nCable",new\n'
)


def test_the_internal_columns_are_removed_and_the_rest_is_re_emitted_deterministically():
    kept = drop_internal_columns(CATALOG, ["cost_price", "supplier"])
    assert kept == (
        "SKU,Name,Price,Notes\n"
        "PE-1001,Single-pole switch,185000,\n"
        'PE-1002,"Socket, earthed",212000,ok\n'
        'PE-1003,"Cable\n2.5 mm",950000,new\n'
    )
    assert drop_internal_columns(CATALOG, ["cost_price", "supplier"]) == kept   # the same bytes every time
    for private in ("cost_price", "Supplier", "121000", "140000", "1,230,000", "Tehran", "Delta"):
        assert private not in kept


@pytest.mark.parametrize("spelling", ["COST_PRICE", "  Cost_Price ", "cost_price\t", "Cost_price"])
def test_a_name_matches_the_header_without_case_or_surrounding_space(spelling):
    kept = drop_internal_columns("SKU, Cost_Price ,Name\nA,99,Alpha\n", [spelling])
    assert kept == "SKU,Name\nA,Alpha\n"


def test_a_name_with_inner_whitespace_runs_matches_one_header_with_single_spaces():
    kept = drop_internal_columns("SKU,cost  price,Name\nA,99,Alpha\n", ["Cost price"])
    assert kept == "SKU,Name\nA,Alpha\n"


def test_persian_headers_and_values_and_a_byte_order_mark():
    text = "﻿کد,نام کالا,قیمت تمام‌شده,تامین‌کننده\nPE-1,کلید تک پل,۱۲۱۰۰۰,تهران سوپلای\n"
    kept = drop_internal_columns(text, ["قیمت تمام شده", "تامین‌کننده"])
    assert kept == "کد,نام کالا\nPE-1,کلید تک پل\n"
    assert "۱۲۱۰۰۰" not in kept and "تهران" not in kept and "﻿" not in kept


def test_a_semicolon_or_tab_separated_export_keeps_its_separator():
    assert drop_internal_columns("a;cost;b\n1;9;2\n", ["cost"]) == "a;b\n1;2\n"
    assert drop_internal_columns("a\tcost\tb\n1\t9\t2\n", ["cost"]) == "a\tb\n1\t2\n"


def test_a_column_that_is_not_in_the_file_is_reported_by_the_name_the_client_typed():
    with pytest.raises(InternalColumnsRefused) as caught:
        drop_internal_columns(CATALOG, ["cost_price", "suplier"])
    assert caught.value.reason == "internal-column-not-found"
    assert caught.value.missing == ("suplier",)   # the client's own word; nothing of the file's content


@pytest.mark.parametrize("text", [
    "",                                              # nothing to read
    "just a sentence, with a comma\nand another line\n",   # not a table with that header
    'SKU,cost_price\nA,"121000\nB,5\n',              # an unterminated quote would swallow the next rows into one cell
    'SKU,cost_price\nA,"121000"x\n',                 # a quote closed and then more text
])
def test_a_file_that_is_not_a_csv_with_that_header_fails_closed(text):
    with pytest.raises(InternalColumnsRefused) as caught:
        drop_internal_columns(text, ["cost_price"])
    assert caught.value.reason in ("internal-column-not-found", "internal-columns-need-csv")


def test_a_row_wider_than_the_header_with_content_fails_closed_but_empty_trailing_cells_are_fine():
    with pytest.raises(InternalColumnsRefused) as caught:
        drop_internal_columns("SKU,cost_price\nA,9,leftover\n", ["cost_price"])
    assert caught.value.reason == "internal-columns-misaligned"
    assert drop_internal_columns("SKU,cost_price\nA,9,,\n", ["cost_price"]) == "SKU\nA\n"


def test_a_header_that_repeats_a_name_drops_every_column_with_it():
    assert drop_internal_columns("a,Cost,b,cost\n1,2,3,4\n", ["cost"]) == "a,b\n1,3\n"


def test_a_blank_row_is_left_out_and_a_short_row_keeps_what_it_has():
    assert drop_internal_columns("a,cost,b\n,,\n1,2\n", ["cost"]) == "a,b\n1\n"


def test_no_internal_columns_leaves_the_text_untouched():
    assert drop_internal_columns(CATALOG, []) is CATALOG
