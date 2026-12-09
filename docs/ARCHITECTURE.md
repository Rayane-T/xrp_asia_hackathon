# Architecture in one page

## The problem

After a disaster, aid moves slowly and donors lose sight of it. Money passes through
intermediaries. Nobody outside can check who was paid, and unspent money rarely returns.

## Why this approach works

The aid is locked on the XRP Ledger as conditional escrows of a dollar stablecoin (RLUSD;
a self-issued test token here). One escrow per household and per donor. Each escrow has a
fixed destination, a secret condition and an expiry date. So it can end in only two ways:
paid to the verified household, or returned to the donor that funded it. Validators enforce
both. The operator cannot redirect the money, and neither can we.

Everything else exists to decide three things safely: that a disaster happened, who gets
how much, and that the person claiming is the right one.

## The flow

```
3 oracle agents ──2 of 3 sign──▶ attestation on the ledger
                                        │
      rules.yaml (public) ──────────────┤  who gets how much
                                        ▼
donor vault ──▶ one escrow per household per donor ──┬──▶ paid, after an identity credential
                                                     └──▶ returned to the donor at expiry
```

1. **Disaster declared.** Three software agents each read one independent source and turn
   it into a 0 to 100 score per zone. They exchange signed messages: each publishes its
   reading, a coordinator proposes one fused score, each agent accepts or refuses with a
   reason. Before signing, an agent recomputes the fusion and rebuilds the exact
   transaction. The committee account needs two of three signatures, and its master key is
   disabled, so the ledger itself enforces the quorum. This tolerates one faulty or
   dishonest agent. It is threshold agreement, not Byzantine consensus.
   Later reviews, as ground reports arrive, can add a top-up. A ground report is free text
   written by an accredited field agent and signed with the agent's key; a language model
   turns it into a damage estimate, and the reports agent signs the digest of the reports it
   counted with its reading. When the reports are far above
   the instruments the rules pay nothing and the question goes to a second multi-agent
   system, the hold council: one agent per party (three donors, the municipality, the
   coordinator) debates the evidence, a facilitator proposes the outcome enough parties
   accept, and three of the five parties must then sign it. That council is also a ledger
   account with a signer list, so the ledger enforces its quorum too. Agents advise; people
   sign.
2. **Amounts computed.** `rules.yaml` holds every threshold, amount and donor condition.
   Three donors (national, prefecture, NGO) fund different households for different
   windows. The amount is a pure function of the household, the attested score and the
   rules, so anyone can recompute it.
3. **Money locked.** Donor funds sit in a shared vault. The engine re-reads the attestation
   from the ledger, then creates the escrows in all-or-nothing batches.
4. **Person verified.** After an ID check, the household's wallet accepts an identity
   credential on the ledger. Only then does the keeper service reveal the secret that
   opens the escrow. With no network, the phone signs the claim offline and encrypts it for the
   gateway. Phones pass it on over Bluetooth. A few fixed relay boxes (an ESP32 board with a
   LoRa long-range radio), in shelters or on roofs, carry it across kilometres to a gateway
   that submits it unchanged. Relays cannot read it. A signed receipt comes back the same
   way. Victims need only their phone, and a lost phone is revoked on the ledger.
5. **Money returns.** At expiry anyone can cancel an unclaimed escrow. The refund goes to
   the donor and back into the vault.

Around this: a fraud pre-check on the registry before any payout, a scan of ledger payments
after payout (freeze and clawback only after a human confirms), and an audit script that
re-checks every escrow from a public node with no database and no key.

## Where things live

| Part | Code |
| --- | --- |
| Oracle agents, fusion, attestation | `app/oracle/` |
| Rules and allocation | `rules.yaml`, `app/rules/engine.py` |
| Vault, escrows, batches, keeper | `app/disburse/` |
| Identity credential and release gate | `app/identity/` |
| Offline claim, two-tier mesh, encryption, receipt, revocation | `app/offline/` |
| Fraud checks | `app/fraud/` |
| Dashboard (FastAPI, Postgres) | `app/api/main.py`, `app/web/` |
| Ledger-only audit | `scripts/audit.py` |
| Interactive walkthrough (browser simulation) | `demo/index.html` |

## What is real, what is simulated

Real: signatures, the two-of-three multisig, the attestation, vault, escrows, credentials,
freeze and clawback, all against an XRPL node. Simulated: the data sources, the ID check
and both radios (Bluetooth and LoRa). Nothing has run on a phone or a relay box.

Status: the full flow passes on a local standalone node, with more than 170 automated tests including
the attacks that must fail. **On public Devnet, the 13 vault, batch and escrow checks pass**
(`scripts/devnet_check.sh`): escrows funded from the vault through an all-or-nothing Batch,
payout only to the survivor, refund only to the donor, wrong secret and early cancel
rejected. Devnet refuses a vault withdrawal inside the same Batch as the escrows, so the
code withdraws first, then batches the escrows. The full demo run (attestation, credential,
release, expiry, audit) also passed on Devnet. The review cycle, the hold council, the
offline claim, the fraud response and the dashboard have not been run on Devnet yet. Known limits
of this prototype: the backend holds every key, the ID check is off-chain, and the
dashboard has no login. Details and the threat model are in [NOTE.md](NOTE.md).
