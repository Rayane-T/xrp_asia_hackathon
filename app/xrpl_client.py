"""Thin layer over xrpl-py: one place that submits, checks results and funds accounts.

Security-relevant behaviour:
- every transaction is awaited to validation and its result code checked; a
  transaction that did not end in tesSUCCESS raises, so callers can never record
  something the ledger refused;
- the network is restricted to Devnet or a local standalone node (see config).
"""
from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from typing import Any, Dict, List, Optional

import httpx

from xrpl.clients import JsonRpcClient
from xrpl.models.amounts import IssuedCurrencyAmount
from xrpl.models.requests import AccountInfo, GenericRequest, Ledger, Tx
from xrpl.models.transactions import Memo, Payment
from xrpl.models.transactions.transaction import Transaction
from xrpl.account import get_next_valid_seq_number
from xrpl.transaction import XRPLReliableSubmissionException, autofill, multisign, sign, submit_and_wait
from xrpl.transaction import submit as _submit_only
from xrpl.utils import xrp_to_drops
from xrpl.wallet import Wallet, generate_faucet_wallet

from app.config import get_settings

MEMO_TYPE = "relief/v1"
# Well-known genesis account of a standalone node. Public knowledge, local only.
_LOCAL_GENESIS_SEED = "snoPBrXtMeMyMHUVTgbuqAfg1SUTb"

_client: Optional[JsonRpcClient] = None


def _wait(*args: Any, **kwargs: Any):
    """submit_and_wait, with the library's failure turned into our TxFailed.

    xrpl-py raises its own exception for a transaction that reached a ledger with a
    tec code, or was rejected outright. Callers here handle one type only.
    """
    try:
        return submit_and_wait(*args, **kwargs)
    except XRPLReliableSubmissionException as exc:
        match = re.search(r"\b(te[cfmlr][A-Z_0-9]+)\b", str(exc))
        if match is None:
            raise
        raise TxFailed(match.group(1), "?", "transaction") from exc


class TxFailed(RuntimeError):
    def __init__(self, code: str, tx_hash: str, tx_type: str) -> None:
        super().__init__(f"{tx_type} failed with {code} (hash {tx_hash})")
        self.code = code
        self.tx_hash = tx_hash


CONNECT_RETRIES = 5  # then the error is raised: 0.5 + 1 + 2 + 4 s of waiting in all


class _PatientClient(JsonRpcClient):
    """A node that does not take the connection is asked again, a little later each time.

    Only a connection that was never made is retried (a public node does this to a client that
    opens many at once): the request did not leave, so asking again cannot send anything twice.
    A request that left and got no answer is not retried here; its caller decides.
    """

    async def _request_impl(self, request: Any, **kwargs: Any) -> Any:
        for attempt in range(CONNECT_RETRIES):
            try:
                return await super()._request_impl(request, **kwargs)
            except (httpx.ConnectTimeout, httpx.ConnectError):
                if attempt == CONNECT_RETRIES - 1:
                    raise
                await asyncio.sleep(0.5 * 2 ** attempt)


def client() -> JsonRpcClient:
    global _client
    if _client is None:
        _client = _PatientClient(get_settings().rpc_url)
    return _client


def currency_hex(code: str) -> str:
    """XRPL currency code: 3 characters as is, longer codes as 40 hex characters."""
    if len(code) == 3:
        return code
    return code.encode("ascii").hex().upper().ljust(40, "0")


def rlusd(issuer: str, value: str | int | float) -> IssuedCurrencyAmount:
    return IssuedCurrencyAmount(currency=currency_hex("RLUSD"), issuer=issuer, value=str(value))


_account_locks: Dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()
_SEQUENCE_ERRORS = ("tefPAST_SEQ", "terPRE_SEQ", "tefMAX_LEDGER", "telCAN_NOT_QUEUE")


def account_lock(address: str) -> threading.Lock:
    """One transaction at a time per signing account, so two threads never pick the same sequence."""
    with _locks_guard:
        return _account_locks.setdefault(address, threading.RLock())  # type: ignore[arg-type]


def submit(tx: Transaction, wallet: Wallet) -> Dict[str, Any]:
    """Autofill, sign, submit, wait for validation. Raises TxFailed unless tesSUCCESS.

    Retries only on sequence races (another process used the account at the same
    moment); the transaction is rebuilt with a fresh sequence, so it can never apply twice.
    """
    with account_lock(wallet.address):
        for attempt in range(4):
            try:
                response = _wait(tx, client(), wallet)
                break
            except Exception as exc:
                if attempt < 3 and any(code in str(exc) for code in _SEQUENCE_ERRORS):  # incl. TxFailed
                    time.sleep(1 + attempt)
                    continue
                raise
    result = response.result
    code = result["meta"]["TransactionResult"]
    if code != "tesSUCCESS":
        raise TxFailed(code, result.get("hash", "?"), tx.transaction_type.value)
    return result


def reserve_capacity(address: str) -> int:
    """How many more ledger objects (escrows, trust lines) this account can own with its XRP."""
    data = client().request(AccountInfo(account=address, ledger_index="validated")).result["account_data"]
    info = request("server_info")["info"]["validated_ledger"]
    base, inc = info["reserve_base_xrp"] * 1_000_000, info["reserve_inc_xrp"] * 1_000_000
    spare = int(data["Balance"]) - base - data.get("OwnerCount", 0) * inc - 1_000_000  # keep 1 XRP for fees
    return max(int(spare // inc), 0)


def top_up(wallet: Wallet, objects: int) -> None:
    """Make sure `wallet` holds enough XRP to own `objects` more ledger objects."""
    while reserve_capacity(wallet.address) < objects:
        if get_settings().network == "devnet":
            generate_faucet_wallet(client(), wallet)  # the faucet adds to an existing account
        else:
            genesis = Wallet.from_seed(_LOCAL_GENESIS_SEED, algorithm="secp256k1")
            submit(Payment(account=genesis.address, destination=wallet.address, amount=xrp_to_drops(1000)),
                   genesis)


def submit_filled(filled: Transaction, wallet: Wallet) -> Dict[str, Any]:
    """Sign and submit a transaction that was already autofilled (used for Batch,
    where the inner sequence numbers must be known before submission)."""
    response = _wait(filled, client(), wallet, autofill=False)
    result = response.result
    code = result["meta"]["TransactionResult"]
    if code != "tesSUCCESS":
        raise TxFailed(code, result.get("hash", "?"), filled.transaction_type.value)
    return result


def next_sequence(address: str) -> int:
    """The next sequence number this account can use, counting what it already has in flight."""
    return get_next_valid_seq_number(address, client())


def send_filled(filled: Transaction, wallet: Wallet) -> Dict[str, Any]:
    """Sign and send an autofilled transaction without waiting for its ledger.

    Returns {'hash', 'engine_result', 'last_ledger_sequence'}. The engine result is the node's
    first opinion only, and is empty when the node did not answer: the caller must settle every transaction it sent with `settle`, and
    must hold `account_lock` from the first sequence it picked until then.
    """
    signed = sign(filled, wallet)
    try:
        code = _submit_only(signed, client()).result.get("engine_result", "")
    except Exception:
        code = ""  # the node may have it all the same: the caller settles it by its hash like the others
    return {"hash": signed.get_hash(), "engine_result": code,
            "last_ledger_sequence": filled.last_ledger_sequence}


def settle(sent: List[Dict[str, Any]], timeout: int = 600) -> Dict[str, Optional[str]]:
    """Wait until each sent transaction is final: hash -> its result code in a validated ledger,
    or None when the validated ledger passed its LastLedgerSequence without it. A transaction
    that is None here can never apply, so what it would have done can safely be tried again."""
    final: Dict[str, Optional[str]] = {}
    waiting = {item["hash"]: int(item["last_ledger_sequence"]) for item in sent}
    deadline = time.time() + timeout
    while waiting:
        # Read the validated ledger first: a transaction absent from a ledger that is already
        # past its LastLedgerSequence is absent for good.
        try:
            validated = int(request("ledger", ledger_index="validated")["ledger_index"])
            for tx_hash, last in list(waiting.items()):
                found = tx_lookup(tx_hash)
                if found.get("validated"):
                    final[tx_hash] = found["meta"]["TransactionResult"]
                    del waiting[tx_hash]
                elif validated > last:
                    final[tx_hash] = None
                    del waiting[tx_hash]
        except (httpx.HTTPError, RuntimeError):
            pass  # the node did not answer this time: nothing is concluded, ask again until the deadline
        if waiting:
            if time.time() > deadline:
                raise TimeoutError(f"{len(waiting)} transaction(s) neither validated nor expired in {timeout} s")
            time.sleep(1)
    return final


def submit_signed(signed: Transaction) -> Dict[str, Any]:
    """Submit a transaction that already carries its signatures (multisigned)."""
    response = _wait(signed, client(), autofill=False)
    result = response.result
    code = result["meta"]["TransactionResult"]
    if code != "tesSUCCESS":
        raise TxFailed(code, result.get("hash", "?"), signed.transaction_type.value)
    return result


def submit_blob(tx_blob: str, timeout: int = 90) -> str:
    """Submit a transaction signed elsewhere (an offline device) and wait for validation.

    Such a transaction has no LastLedgerSequence, so the library's reliable submission
    cannot be used; this polls for the validated result instead. Returns the hash.
    """
    result = request("submit", tx_blob=tx_blob)
    code = result.get("engine_result", "")
    tx_hash = result.get("tx_json", {}).get("hash", "?")
    if not (code == "tesSUCCESS" or code.startswith("ter")):
        raise TxFailed(code, tx_hash, "offline transaction")
    deadline = time.time() + timeout
    while time.time() < deadline:
        found = client().request(Tx(transaction=tx_hash)).result
        if found.get("validated"):
            final = found["meta"]["TransactionResult"]
            if final != "tesSUCCESS":
                raise TxFailed(final, tx_hash, "offline transaction")
            return tx_hash
        time.sleep(1)
    raise TimeoutError(f"offline transaction {tx_hash} was not validated in {timeout} s")


def submit_multisigned(tx: Transaction, signers: List[Wallet]) -> Dict[str, Any]:
    """Each signer signs the same autofilled transaction; the combined blob is submitted."""
    filled = autofill(tx, client(), len(signers))
    blobs = [sign(filled, w, multisign=True) for w in signers]
    combined = multisign(filled, blobs)
    response = _wait(combined, client(), autofill=False)
    result = response.result
    code = result["meta"]["TransactionResult"]
    if code != "tesSUCCESS":
        raise TxFailed(code, result.get("hash", "?"), tx.transaction_type.value)
    return result


def fund_new_wallet(xrp: int = 100) -> Wallet:
    """Devnet: faucet. Local: payment from the standalone node's genesis account."""
    settings = get_settings()
    if settings.network == "devnet":
        return generate_faucet_wallet(client())
    wallet = Wallet.create()
    genesis = Wallet.from_seed(_LOCAL_GENESIS_SEED, algorithm="secp256k1")
    submit(
        Payment(account=genesis.address, destination=wallet.address, amount=xrp_to_drops(xrp)),
        genesis,
    )
    return wallet


def ledger_time() -> int:
    """Close time of the latest validated ledger, in Ripple epoch seconds.

    Escrow expiry is decided by this clock, not by wall-clock time.
    """
    result = client().request(Ledger(ledger_index="validated")).result
    return int(result["ledger"]["close_time"])


def wait_until_ledger_time(target: int, timeout: int = 600) -> None:
    deadline = time.time() + timeout
    while ledger_time() <= target:
        if time.time() > deadline:
            raise TimeoutError("ledger close time did not reach target")
        time.sleep(1)


def account_exists(address: str) -> bool:
    return client().request(AccountInfo(account=address, ledger_index="validated")).is_successful()


def request(method: str, **params: Any) -> Dict[str, Any]:
    response = client().request(GenericRequest(method=method, **params))
    if not response.is_successful():
        raise RuntimeError(f"{method} failed: {response.result.get('error')}")
    return response.result


def tx_lookup(tx_hash: str) -> Dict[str, Any]:
    return client().request(Tx(transaction=tx_hash)).result


def memo(payload: Dict[str, Any]) -> Memo:
    """Compact JSON memo. Callers must pass hashes and codes only, never personal data."""
    data = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    return Memo(memo_type=MEMO_TYPE.encode().hex().upper(), memo_data=data.encode().hex().upper())


def decode_memos(tx: Dict[str, Any]) -> List[Dict[str, Any]]:
    out = []
    for wrapper in tx.get("Memos", []):
        m = wrapper.get("Memo", {})
        try:
            if bytes.fromhex(m.get("MemoType", "")).decode() == MEMO_TYPE:
                out.append(json.loads(bytes.fromhex(m["MemoData"]).decode()))
        except (ValueError, KeyError):
            continue
    return out


def created_node(meta: Dict[str, Any], entry_type: str) -> Optional[Dict[str, Any]]:
    for node in meta.get("AffectedNodes", []):
        created = node.get("CreatedNode")
        if created and created.get("LedgerEntryType") == entry_type:
            return created
    return None


def explorer_tx(tx_hash: str) -> str:
    return f"{get_settings().explorer}/transactions/{tx_hash}"
