# Architecture in one page

## The problem

A typhoon makes landfall on Osaka Bay. Tens of thousands of households need money within
days, several donors want to help under their own conditions, and the same storm brings
people who try to be paid twice. Today that aid moves slowly and donors lose sight of it:
money passes through intermediaries, nobody outside can check who was paid, and unspent
money rarely returns. Then the flood follows the wind, a second disaster on the same streets
while the first aid is still running.

## Why this approach works

The aid is locked on the XRP Ledger as conditional escrows of a dollar stablecoin (RLUSD;
a self-issued test token here). One escrow per household and per donor. Each escrow has a
fixed destination, a secret condition and an expiry date. So it can end in only two ways:
paid to the verified household, or returned to the donor that funded it. Validators enforce
both. The operator cannot redirect the money, and neither can we.

Everything else exists to decide three things safely: that the typhoon really hit a ward,
who gets how much, and that the person claiming is the right one and is paid once.

## The flow

```
3 oracle agents ──2 of 3 sign──▶ attestation on the ledger
                                        │
      rules.yaml (public) ──────────────┤  who gets how much
                                        ▼
donor vault ──▶ one escrow per household per donor ──┬──▶ paid, after an identity credential
                                                     └──▶ returned to the donor at expiry
```

1. **Typhoon attested.** Three software agents each read one source and turn it into a 0 to
   100 score per ward. A typhoon needs two signals at the same moment. The first agent reads
   the official bulletin of the country's meteorological agency (Japan: JMA): is a typhoon
   active, and is the ward inside its storm area, 25 m/s or more (where that area is not round,
   the mean of its two radii). The second reads the wind a
   weather data provider (wellbian) measures now: the consensus for the city, held down to the
   record of its airport station, Kansai International for the wards on Osaka Bay. Each signs
   only where its own source reaches the trigger, so a bulletin without wind pays nothing and
   wind without a bulletin pays nothing. A watch reads both at a fixed interval and sets aside
   a source that is too old: the question is whether there is a typhoon now, not three hours
   ago. The third agent reads ground reports, later. They exchange signed messages: each publishes its
   reading, a coordinator proposes one fused score, each agent accepts or refuses with a
   reason. Before signing, an agent recomputes the fusion and rebuilds the exact
   transaction. The committee account needs two of three signatures, and its master key is
   disabled, so the ledger itself enforces the quorum. This tolerates one faulty or
   dishonest agent. It is threshold agreement, not Byzantine consensus.
   When a later reading finds the typhoon stronger on wards it already pays, the watch asks
   for one review ahead of the fixed rhythm: from the two instruments only, one tier at most,
   once per typhoon, signed by two agents like any other.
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
   windows. The amount is a pure function of the household, the attested score, the rules
   and what the household already holds, so anyone can recompute it. Two disasters that
   overlap are not two payments: when the flood reaches a household whose typhoon aid is
   still running, it receives what the flood gives, with a 20 % top-up for being hit twice,
   less what it already holds, and never more than the donor's cap.
   How much a household needs help is a score too, and it follows from published
   conditions, with no judgement in between. The registry records, for each household, which
   conditions of a public list apply to it (bedridden, no lift, lives alone with no family
   nearby, and so on). `rules.yaml` gives each condition a fixed number of points. The score is
   a baseline from the registry's variables plus the points of the recorded conditions: plain
   arithmetic, so two households with the same record have the same score, and anyone can redo
   the sum. The score multiplies the grant by a published step and opens the NGO layer from a
   published floor. Agents do not set or move the score. They check the record: the registry
   also holds a paragraph on the household's situation, and one agent on health, one on
   isolation and one on access each say, for every condition of their subject, whether the
   paragraph shows it, quoting its words; a contradictor looks for words that take a condition
   back. Plain code strikes any quote that is not in the paragraph and lists the mismatches: a
   recorded condition the paragraph does not show, or one it shows that is not recorded. A
   mismatch is a flag for the registry's keeper and changes no amount. The paragraph and the
   check are personal data and stay in the database. The ledger carries the conditions the
   amount was computed with, in the memo of every escrow, and the hash of the check.
   The pool is also open to private people, at any time. A gift is a payment of RLUSD to the
   community account; its memo may name a disaster and a ward. A gift for a disaster is
   shared at once among the households that disaster paid, days or months later, in
   proportion to household size and damage tier and under a cap per household; an open gift
   waits for the next disaster. What nobody claims returns to the community layer.
3. **Money locked.** Donor funds sit in a shared vault. The engine re-reads the attestation
   from the ledger, then creates the escrows in all-or-nothing batches.
4. **Person verified.** After an ID check, the household's wallet accepts an identity
   credential on the ledger. Only then does the keeper service reveal the secret that
   opens the escrow. With no network, the phone signs the claim offline and encrypts it for the
   gateway. Phones pass it on over Bluetooth. A few fixed relay boxes (an ESP32 board with a
   LoRa long-range radio), in shelters or on roofs, carry it across kilometres to a gateway
   that submits it unchanged. Relays cannot read it. A signed receipt comes back the same
   way. Victims need only their phone, and a lost phone is revoked on the ledger.
5. **Money returns.** Every escrow carries an expiry. After it, the escrow can no longer be
   paid out, and anyone can submit the `EscrowCancel` that closes it; here the keeper does,
   within seconds. The ledger sends the refund to the donor that funded it and to nobody
   else, and the keeper deposits it back into the vault.

Around this: a fraud pre-check on the registry before any payout (one identity registered
twice, in the same ward or in two disaster areas, a wallet shared by several households,
too many households at one address), a scan of ledger payments after payout (freeze and
clawback only after a human confirms), and an audit script that re-checks every escrow from
a public node with no database and no key, the rule on overlapping disasters included.

## Where things live

| Part | Code |
| --- | --- |
| Oracle agents, fusion, attestation | `app/oracle/` |
| The two signals, the official source per country, the watch | `app/oracle/sources.py`, `official.py`, `watch.py` |
| Rules and allocation | `rules.yaml`, `app/rules/engine.py` |
| Need score from published conditions; agents check the record against the paragraph; hash on the ledger | `rules.yaml` (`needs`), `app/rules/engine.py`, `app/needs/`, `scripts/assess.py` |
| Vault, escrows, batches, keeper | `app/disburse/` |
| Gifts from private people, funds added at any time | `app/disburse/gifts.py`, page `/give` |
| Identity credential and release gate | `app/identity/` |
| Offline claim, two-tier mesh, encryption, receipt, revocation | `app/offline/` |
| Fraud checks | `app/fraud/` |
| Dashboard (FastAPI, Postgres) | `app/api/main.py`, `app/web/` |
| Ledger-only audit | `scripts/audit.py` |
| Interactive walkthrough (browser simulation) | `demo/index.html` |

## What is real, what is simulated

Real: signatures, the two-of-three multisig, the attestation, vault, escrows, credentials,
freeze and clawback, all against an XRPL node. Both signals can be read for real, but there
is no typhoon over Japan in December: the provider gave a calm wind and the agency's list of
active typhoons was empty. So the typhoon of the demo is played: answers in the shape of the
agency's and the provider's are given to the real parsers, and the attestation is marked
simulated on the ledger. The shape of the agency's bulletin for an active typhoon is assumed,
since none could be read. The flood is simulated too and has no instrument yet. Also simulated: the ID check and both
radios (Bluetooth and LoRa). Nothing has run on a phone or a relay box.

Status: the full flow passes on a local standalone node, with more than 240 automated tests
including the attacks that must fail, and the demo was played there through the dashboard on
10 December 2026: typhoon, claim, a flood overlapping it, live expiry, clean audit. **On public
Devnet, the 13 vault, batch and escrow checks pass** (`scripts/devnet_check.sh`): escrows funded
from the vault through an all-or-nothing Batch, payout only to the survivor, refund only to the
donor, wrong secret and early cancel rejected. Devnet refuses a vault withdrawal inside the same
Batch as the escrows, so the code withdraws first, then batches the escrows. One full run of
the command-line demo (attestation, credential, release, expiry, audit) also passed on Devnet
on 7 December, with the scenario of that day. The typhoon scenario, the rule on overlapping
disasters, the review cycle, the hold council, the offline claim, the fraud response and the
dashboard have not been run on Devnet yet. Known limits
of this prototype: the backend holds every key, the ID check is off-chain, and the
dashboard has no login. Details and the threat model are in [NOTE.md](NOTE.md).
