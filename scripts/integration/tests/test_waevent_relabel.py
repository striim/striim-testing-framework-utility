"""`relabel_fields:` -- asserting which events share a non-deterministic value.

A change-stream reader stamps every event of one transaction (BEGIN, rows, COMMIT) with the
same transaction id, and a new id per transaction. The id itself differs on every run, so a
golden cannot hold it, and `ignore_fields` would drop exactly the property worth asserting.
`relabel_fields` replaces each distinct value of a named field with its first-seen ordinal
(`#1`, `#2`, ...) on both sides before comparing, so the golden asserts the grouping.
"""
import copy

import pytest

from inttest import waevent


def ev(op, txn, cid=None, server=None):
    meta = {"OperationName": op, "TxnID": txn}
    if server is not None:
        meta["ServerTransactionId"] = server
    return {"kind": "waevent", "metadata": meta,
            "data": {"values": [cid], "present": [cid is not None]}, "userdata": {}}


def two_txns(a, b, c=None):
    """BEGIN, row, COMMIT for txn a; then BEGIN, row, COMMIT for txn b (row 2's id is ``c``)."""
    return [ev("BEGIN", a), ev("INSERT", a, 1), ev("COMMIT", a),
            ev("BEGIN", b), ev("INSERT", b if c is None else c, 2), ev("COMMIT", b)]


GOLDEN = two_txns("#1", "#2")


def test_grouping_by_transaction_passes_whatever_the_ids_are():
    waevent.compare(two_txns("tx-9f3a", "tx-0b71"), GOLDEN, relabel_fields=["metadata.TxnID"])
    waevent.compare(two_txns("tx-0001", "tx-ffff"), GOLDEN, relabel_fields=["metadata.TxnID"])


def test_without_relabel_the_raw_ids_fail():
    with pytest.raises(waevent.WAEventMismatch):
        waevent.compare(two_txns("tx-9f3a", "tx-0b71"), GOLDEN)


def test_an_event_outside_its_transaction_fails():
    # the second transaction's row carries a third id
    with pytest.raises(waevent.WAEventMismatch, match=r"metadata\['TxnID'\]"):
        waevent.compare(two_txns("a", "b", c="z"), GOLDEN, relabel_fields=["metadata.TxnID"])


def test_two_transactions_sharing_an_id_fail():
    with pytest.raises(waevent.WAEventMismatch, match=r"metadata\['TxnID'\]"):
        waevent.compare(two_txns("same", "same"), GOLDEN, relabel_fields=["metadata.TxnID"])


def test_golden_labels_are_names_not_numbers():
    waevent.compare(two_txns("a", "b"), two_txns("first", "second"), relabel_fields=["metadata.TxnID"])


def test_each_path_is_numbered_on_its_own():
    emitted = [ev("BEGIN", "a", server="s1"), ev("COMMIT", "a", server="s1"),
               ev("BEGIN", "b", server="s1")]
    golden = [ev("BEGIN", "#1", server="#1"), ev("COMMIT", "#1", server="#1"),
              ev("BEGIN", "#2", server="#1")]
    waevent.compare(emitted, golden, relabel_fields=["metadata.TxnID", "metadata.ServerTransactionId"])


def test_a_data_column_can_be_relabelled():
    emitted = [ev("INSERT", "t", "u-77"), ev("INSERT", "t", "u-12"), ev("UPDATE", "t", "u-77")]
    golden = [ev("INSERT", "t", "#1"), ev("INSERT", "t", "#2"), ev("UPDATE", "t", "#1")]
    waevent.compare(emitted, golden, relabel_fields=["data[0]"])


def test_null_is_not_a_value_to_relabel():
    emitted = [ev("BEGIN", None), ev("INSERT", "a")]
    waevent.compare(emitted, [ev("BEGIN", None), ev("INSERT", "#1")], relabel_fields=["metadata.TxnID"])
    with pytest.raises(waevent.WAEventMismatch):
        waevent.compare(emitted, [ev("BEGIN", "#1"), ev("INSERT", "#2")], relabel_fields=["metadata.TxnID"])


def test_values_of_different_types_are_distinct():
    emitted = [ev("INSERT", "t", 1), ev("INSERT", "t", "1")]
    with pytest.raises(waevent.WAEventMismatch):
        waevent.compare(emitted, [ev("INSERT", "t", "#1"), ev("INSERT", "t", "#1")], relabel_fields=["data[0]"])


def test_ordinals_follow_the_sorted_order():
    emitted = [ev("INSERT", "b", 2), ev("INSERT", "a", 1)]
    golden = [ev("INSERT", "#1", 1), ev("INSERT", "#2", 2)]
    waevent.compare(emitted, golden, relabel_fields=["metadata.TxnID"], sort_by=["data[0]"])


def test_a_path_that_matches_no_emitted_event_fails():
    with pytest.raises(waevent.WAEventMismatch, match="relabel_fields"):
        waevent.compare(GOLDEN, GOLDEN, relabel_fields=["metadata.NoSuchKey"])


def test_the_callers_events_are_not_changed():
    emitted, golden = two_txns("a", "b"), copy.deepcopy(GOLDEN)
    before = copy.deepcopy(emitted)
    waevent.compare(emitted, golden, relabel_fields=["metadata.TxnID"])
    assert emitted == before and golden == GOLDEN
