"""Several Batches in flight at once (BATCH_WAVE) and the donor layers in parallel.

No ledger: a small stand-in keeps one account's sequence, applies a Batch only when its
sequence is the account's next one, and lets a Batch with an impossible escrow consume its own
sequence and nothing else, as an all-or-nothing Batch that does not apply.
"""
import threading
from decimal import Decimal
from types import SimpleNamespace

import pytest
from xrpl.wallet import Wallet

from app import conditions
from app.disburse import batch, engine, escrow as esc

ISSUER = Wallet.create().address
BAD = Wallet.create().address  # a destination the stand-in refuses


class Ledger:
    def __init__(self, refuse_send_at=None):
        self.sequence = 100
        self.escrows = {}            # sequence -> destination
        self.sent = []               # Batches in flight, in the order they were sent
        self.withdrawn, self.deposited = [], []
        self.refuse_send_at = refuse_send_at
        self.sends = 0

    def install(self, monkeypatch):
        monkeypatch.setattr(batch.xc, "submit", self.submit)
        monkeypatch.setattr(batch.xc, "next_sequence", lambda address: self.sequence)
        monkeypatch.setattr(batch.xc, "send_filled", self.send_filled)
        monkeypatch.setattr(batch.xc, "settle", self.settle)
        monkeypatch.setattr(batch.xc, "ledger_time", lambda: 1000)
        monkeypatch.setattr(batch.xc, "client", lambda: None)
        monkeypatch.setattr(batch, "autofill", self.autofill)
        monkeypatch.setattr(batch.esc, "lookup", lambda owner, seq: self.escrows.get(seq))
        monkeypatch.setattr(batch.pool, "withdraw_tx", lambda a, v, i, amount: ("withdraw", Decimal(amount)))
        monkeypatch.setattr(batch.pool, "deposit", lambda w, v, i, amount: self.deposited.append(Decimal(amount)))

    def submit(self, tx, wallet):          # the awaited withdrawal
        assert tx[0] == "withdraw"
        self.withdrawn.append(tx[1])
        self.sequence += 1
        return {"hash": "W"}

    def autofill(self, tx, client):
        inner = [SimpleNamespace(sequence=tx.sequence + 1 + i, destination=raw.destination)
                 for i, raw in enumerate(tx.raw_transactions)]
        return SimpleNamespace(sequence=tx.sequence, raw_transactions=inner, last_ledger_sequence=50)

    def send_filled(self, filled, wallet):
        self.sends += 1
        item = {"hash": f"B{self.sends}", "last_ledger_sequence": 50, "engine_result": "tesSUCCESS"}
        if self.refuse_send_at == self.sends:
            return {**item, "engine_result": "telCAN_NOT_QUEUE"}  # refused and never relayed
        self.sent.append((item["hash"], filled))
        return item

    def settle(self, sent):
        final = {item["hash"]: None for item in sent}
        for tx_hash, filled in self.sent:
            if filled.sequence != self.sequence:
                continue             # a gap before it: held until its LastLedgerSequence, then gone
            final[tx_hash] = "tesSUCCESS"
            self.sequence += 1
            if any(raw.destination == BAD for raw in filled.raw_transactions):
                continue             # all or nothing: no escrow, no inner sequence used
            for raw in filled.raw_transactions:
                self.escrows[raw.sequence] = raw.destination
                self.sequence += 1
        self.sent = []
        return final


def specs(n, bad=()):
    return [esc.EscrowSpec(BAD if i in bad else Wallet.create().address, Decimal(10 + i),
                           conditions.condition_hex(conditions.new_preimage()), 0, {"d": "T"}, window=300)
            for i in range(n)]


@pytest.fixture
def layer():
    return Wallet.create()


def test_groups_are_never_of_one():
    assert [len(g) for g in batch._groups(specs(20))] == [8, 8, 4]
    assert [len(g) for g in batch._groups(specs(9))] == [7, 2]
    assert [len(g) for g in batch._groups(specs(17))] == [8, 7, 2]
    assert sorted(i for g in batch._groups(specs(17)) for i in g) == list(range(17))


def test_one_wave_one_withdrawal_and_every_escrow_in_order(monkeypatch, layer):
    ledger = Ledger()
    ledger.install(monkeypatch)
    wanted = specs(20)
    results = batch.fund_and_create(layer, ISSUER, wanted, "VAULT", mode="escrows", wave=8)
    assert all(r["ok"] for r in results) and len(results) == 20
    assert ledger.withdrawn == [sum(s.amount for s in wanted)] and ledger.deposited == []
    # Each result is the escrow of its own spec, with the expiry stamped from the ledger clock.
    assert [ledger.escrows[r["sequence"]] for r in results] == [s.destination for s in wanted]
    assert {r["cancel_after"] for r in results} == {1300}
    assert len({r["batch_hash"] for r in results}) == 3


def test_a_wave_holds_at_most_its_size(monkeypatch, layer):
    ledger = Ledger()
    ledger.install(monkeypatch)
    results = batch.fund_and_create(layer, ISSUER, specs(40), "VAULT", mode="escrows", wave=2)
    assert all(r["ok"] for r in results)
    assert len(ledger.withdrawn) == 3  # 5 Batches, two at a time


def test_a_refused_batch_fails_alone_and_those_behind_it_are_tried_again(monkeypatch, layer):
    ledger = Ledger()
    ledger.install(monkeypatch)
    wanted = specs(24, bad={9})    # the second of three Batches cannot apply
    results = batch.fund_and_create(layer, ISSUER, wanted, "VAULT", mode="escrows", wave=8)
    assert [r["ok"] for r in results] == [True] * 8 + [False] * 8 + [True] * 8
    locked = sum(s.amount for s, r in zip(wanted, results) if r["ok"])
    assert sum(ledger.withdrawn) - sum(ledger.deposited) == locked   # nothing left loose
    assert len(ledger.withdrawn) == 2                                # the third Batch went in a second wave
    assert len(ledger.escrows) == 16                                 # and no escrow exists twice


def test_a_batch_the_node_will_not_take_is_tried_once_more_then_given_up(monkeypatch, layer):
    ledger = Ledger(refuse_send_at=2)
    ledger.install(monkeypatch)
    wanted = specs(16)
    results = batch.fund_and_create(layer, ISSUER, wanted, "VAULT", mode="escrows", wave=8)
    assert all(r["ok"] for r in results)     # refused once, sent again in the next wave
    assert sum(ledger.withdrawn) - sum(ledger.deposited) == sum(s.amount for s in wanted)

    class Never(Ledger):
        def send_filled(self, filled, wallet):
            self.sends += 1
            return {"hash": f"B{self.sends}", "last_ledger_sequence": 50, "engine_result": "telCAN_NOT_QUEUE"}

    ledger = Never()
    ledger.install(monkeypatch)
    results = batch.fund_and_create(layer, ISSUER, specs(16), "VAULT", mode="escrows", wave=8)
    assert not any(r["ok"] for r in results) and ledger.escrows == {}
    assert sum(ledger.withdrawn) == sum(ledger.deposited)   # everything back in the pool
    assert len(ledger.withdrawn) == 2                        # two attempts, no more


def test_a_refused_withdrawal_creates_nothing(monkeypatch, layer):
    ledger = Ledger()
    ledger.install(monkeypatch)

    def refuse(tx, wallet):
        raise batch.xc.TxFailed("tecINSUFFICIENT_FUNDS", "W", "VaultWithdraw")

    monkeypatch.setattr(batch.xc, "submit", refuse)
    results = batch.fund_and_create(layer, ISSUER, specs(10), "VAULT", mode="escrows", wave=8)
    assert not any(r["ok"] for r in results) and ledger.sends == 0 and ledger.deposited == []


def test_wave_of_one_is_the_path_of_before(monkeypatch, layer):
    called = []
    monkeypatch.setattr(batch, "_escrows_only", lambda *a: called.append("one") or [])
    monkeypatch.setattr(batch, "_escrows_waves", lambda *a: called.append("waves") or [])
    batch.fund_and_create(layer, ISSUER, specs(10), "VAULT", mode="escrows", wave=1)
    batch.fund_and_create(layer, ISSUER, specs(10), "VAULT", mode="escrows", wave=8)
    batch.fund_and_create(layer, ISSUER, specs(1), "VAULT", mode="escrows", wave=8)  # one escrow: no Batch
    assert called == ["one", "waves", "one"]


class Keys:
    def meta(self, name):
        return {"issuer": ISSUER, "vault_id": "VAULT"}[name]

    def wallet(self, account):
        return SimpleNamespace(address=account)


def settings(parallel):
    return SimpleNamespace(batch_mode="escrows", layers_parallel=parallel)


def test_layers_work_at_the_same_time_and_the_summary_adds_up(monkeypatch):
    together = threading.Barrier(3, timeout=5)   # passes only if the three layers are inside at once

    def layer(account, rows, wallet, issuer, vault_id, mode, now):
        together.wait()
        return {"created": len(rows), "failed": 1, "layer": {"escrows": len(rows), "unfunded": 1}}

    monkeypatch.setattr(engine, "KeyStore", Keys)
    monkeypatch.setattr(engine, "get_settings", lambda: settings(True))
    monkeypatch.setattr(engine, "_fund_layer", layer)
    summary = {"created": 0, "failed": 0, "layers": {}}
    engine.fund({"A": [1, 2], "B": [3], "C": [4, 5, 6]}, summary, 0)
    assert summary == {"created": 6, "failed": 3, "layers": {
        "A": {"escrows": 2, "unfunded": 1}, "B": {"escrows": 1, "unfunded": 1}, "C": {"escrows": 3, "unfunded": 1}}}


def test_layers_one_after_the_other_when_switched_off(monkeypatch):
    inside, most = [], []

    def layer(account, rows, wallet, issuer, vault_id, mode, now):
        inside.append(account)
        most.append(len(inside))
        inside.remove(account)
        return {"created": 1, "failed": 0, "layer": {"escrows": 1, "unfunded": 0}}

    monkeypatch.setattr(engine, "KeyStore", Keys)
    monkeypatch.setattr(engine, "get_settings", lambda: settings(False))
    monkeypatch.setattr(engine, "_fund_layer", layer)
    summary = engine.fund({"A": [1], "B": [2]}, {"created": 0, "failed": 0, "layers": {}}, 0)
    assert summary["created"] == 2 and max(most) == 1 and threading.active_count() >= 1


def test_an_error_in_one_layer_leaves_it_pending_and_the_others_go_on(monkeypatch):
    def layer(account, rows, wallet, issuer, vault_id, mode, now):
        if account == "A":
            raise RuntimeError("node out of reach")
        return {"created": 1, "failed": 0, "layer": {"escrows": 1, "unfunded": 0}}

    monkeypatch.setattr(engine, "KeyStore", Keys)
    monkeypatch.setattr(engine, "get_settings", lambda: settings(True))
    monkeypatch.setattr(engine, "_fund_layer", layer)
    summary = engine.fund({"A": [1, 2], "B": [2], "C": [3]}, {"created": 0, "failed": 0, "layers": {}}, 0)
    assert summary["created"] == 2 and summary["failed"] == 0
    assert summary["layers"]["A"] == {"escrows": 0, "unfunded": 0, "interrupted": 2}


def test_a_deposit_that_fails_does_not_lose_what_was_created(monkeypatch, layer):
    ledger = Ledger()
    ledger.install(monkeypatch)

    def no_deposit(wallet, vault_id, issuer, amount):
        raise OSError("node out of reach")

    monkeypatch.setattr(batch.pool, "deposit", no_deposit)

    wanted = specs(16, bad={9})
    # Second attempts are not the point here: one wave, its second Batch refused.
    results = batch.fund_and_create(layer, ISSUER, wanted, "VAULT", mode="escrows", wave=8)
    assert [r["ok"] for r in results] == [True] * 8 + [False] * 8


def test_sent_transaction_is_tracked_even_when_the_node_does_not_answer(monkeypatch):
    from app import xrpl_client as xc

    signed = SimpleNamespace(get_hash=lambda: "HASH")
    monkeypatch.setattr(xc, "sign", lambda filled, wallet: signed)
    monkeypatch.setattr(xc, "client", lambda: None)

    def silent(tx, client):
        raise OSError("connection reset")   # the node may have taken it all the same

    monkeypatch.setattr(xc, "_submit_only", silent)
    assert xc.send_filled(SimpleNamespace(last_ledger_sequence=50), None) == {
        "hash": "HASH", "engine_result": "", "last_ledger_sequence": 50}


def test_settle_waits_for_a_result_or_for_the_last_ledger_to_pass(monkeypatch):
    from app import xrpl_client as xc

    validated = iter(range(48, 60))
    monkeypatch.setattr(xc, "request", lambda method, **p: {"ledger_index": next(validated)})
    monkeypatch.setattr(xc, "tx_lookup", lambda h: (
        {"validated": True, "meta": {"TransactionResult": "tecNO_DST"}} if h == "IN" else {"error": "txnNotFound"}))
    monkeypatch.setattr(xc.time, "sleep", lambda s: None)
    final = xc.settle([{"hash": "IN", "last_ledger_sequence": 50}, {"hash": "OUT", "last_ledger_sequence": 50}])
    assert final == {"IN": "tecNO_DST", "OUT": None}
    assert next(validated) == 52   # it stopped at the first validated ledger past 50, not before


def test_settle_asks_again_when_the_node_does_not_answer(monkeypatch):
    import httpx

    from app import xrpl_client as xc

    answers = iter([httpx.ConnectTimeout("no connection"), RuntimeError("ledger failed: slowDown"), 60])

    def ledger(method, **p):
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return {"ledger_index": answer}

    monkeypatch.setattr(xc, "request", ledger)
    monkeypatch.setattr(xc, "tx_lookup", lambda h: {"validated": True, "meta": {"TransactionResult": "tesSUCCESS"}})
    monkeypatch.setattr(xc.time, "sleep", lambda s: None)
    assert xc.settle([{"hash": "IN", "last_ledger_sequence": 50}]) == {"IN": "tesSUCCESS"}


def test_a_refused_connection_is_asked_again_and_a_lost_answer_is_not(monkeypatch):
    import asyncio

    import httpx
    from xrpl.clients import JsonRpcClient
    from xrpl.models.requests import Ledger

    from app import xrpl_client as xc

    calls = []

    async def node(self, request, **kwargs):
        calls.append(request)
        if len(calls) < 3:
            raise httpx.ConnectTimeout("no connection")
        return "answer"

    async def no_wait(seconds):
        return None

    monkeypatch.setattr(JsonRpcClient, "_request_impl", node)
    monkeypatch.setattr(xc.asyncio, "sleep", no_wait)
    patient = xc._PatientClient("http://127.0.0.1:1")
    assert asyncio.run(patient._request_impl(Ledger())) == "answer" and len(calls) == 3

    async def never(self, request, **kwargs):
        calls.append(request)
        raise httpx.ConnectError("refused")

    calls.clear()
    monkeypatch.setattr(JsonRpcClient, "_request_impl", never)
    with pytest.raises(httpx.ConnectError):
        asyncio.run(patient._request_impl(Ledger()))
    assert len(calls) == xc.CONNECT_RETRIES

    async def lost(self, request, **kwargs):
        calls.append(request)
        raise httpx.ReadTimeout("sent, no answer")   # it may have arrived: not ours to repeat

    calls.clear()
    monkeypatch.setattr(JsonRpcClient, "_request_impl", lost)
    with pytest.raises(httpx.ReadTimeout):
        asyncio.run(patient._request_impl(Ledger()))
    assert len(calls) == 1
