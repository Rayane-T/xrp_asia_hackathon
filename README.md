# Disaster relief on XRPL

Aid is pushed to every registered household in a disaster zone as one RLUSD escrow
per donor layer. Each escrow can only end in two ways, both enforced by validators:
paid to the verified survivor, or returned to the donor that funded it.

Devnet only. RLUSD here is a self-issued test token; production would use Ripple's
issuer, and only the issuer address changes.

## Hackathon deliverables

| Asked for | Where |
| --- | --- |
| Escrow and settlement logic on a test network | `app/disburse/`, `scripts/verify_vault.py`, `scripts/demo_flow.py` |
| Damage oracle and identity bridge, sources and fusion method | `app/oracle/`, `app/identity/`, [docs/NOTE.md](docs/NOTE.md) section 2 |
| Layered-donor rule engine, donors with different conditions | `rules.yaml` (three donors), `app/rules/engine.py` |
| Dashboard: allocation, release, expiry, reversion | `app/api/main.py`, coordinator, survivor and donor views |
| Note on assumptions, threat model, real deployment | [docs/NOTE.md](docs/NOTE.md), with the log of every design decision in section 7 |

Beyond the brief:

- **Aid that follows the evidence**: a first payment within minutes from the two instrument
  sources, then a review each time a batch of ground reports arrives. The three agents decide
  again: no change (signed, no money moves), top up (a zone crosses into a higher tier), or hold
  (reports far above the instruments). Reviews are chained on the ledger, bounded by
  a fixed rhythm, a closing date and the caps, and aid already granted is never taken back.
- **A field agent on the ground**: on the "Field agent" page (laid out for a phone) an accredited
  agent writes what they see, in any language. The report is signed, a language model (or a
  keyword scorer without a key) turns it into a damage estimate with a reason, and the next review
  uses it as the third source. The ledger commits to the reports each review counted. On a database
  created before this feature, run `python scripts/upgrade_db.py` once.
- **When the rules stop, the parties decide**: a held review goes to a council of five parties
  (the three donors, the municipality, the coordinator). Each party's agent debates the evidence,
  a facilitator proposes the outcome enough of them accept, and the hold is lifted only when three
  parties sign the same decision. The council is a ledger account with a 3 of 5 signer list, so the
  ledger enforces it. The debate is scripted by default and uses real Claude calls when an
  Anthropic credential is set (`ANTHROPIC_API_KEY` in `.env`).
- **Four hazards** (earthquake, flood, cyclone, heatwave), each defined in `rules.yaml` only.
- **Oracle as a multi-agent protocol**: signed INFORM / PROPOSE / ACCEPT / REJECT, every agent
  re-checks the fusion and the exact transaction before signing; faulty sensor, lone alarm,
  silent source and dishonest coordinator are test scenarios.
- **Claim with no network**: a claim signed offline and sealed for the gateway travels phone
  to phone over Bluetooth Low Energy, then between fixed relay boxes over LoRa, to a gateway
  that submits the survivor's own transaction. A signed receipt comes back the same way, and
  a lost phone can be revoked on the ledger. Both radios are simulated; nothing runs on
  hardware yet.
- **Audit from the ledger alone**: `scripts/audit.py` needs no database and no key.
- **Fraud after payout**: collector detection on the payment graph, then freeze and clawback
  behind a human confirmation.
- **Interactive walkthrough**: open `demo/index.html` in a browser. It is a simulation of the
  protocol (no node, no server) with a guided demo. See also the
  [two-minute demo script](docs/DEMO_SCRIPT.md) and the [one-page architecture](docs/ARCHITECTURE.md).

## Status

Everything below passes on a local standalone node: 227 automated tests, including the
attacks that must fail, with none skipped (last full run: 9 December 2026).

**Confirmed on public Devnet (7 December 2026, build 3.5.0-rc6):** every required amendment is
enabled, and the 13 vault, Batch and escrow checks of `scripts/devnet_check.sh` pass: a vault
holding the issued token, escrows funded from the vault through an all-or-nothing Batch, wrong
secret refused, early cancel refused, third-party finish pays the survivor only, finish after
expiry refused, third-party cancel refunds the donor only, share accounting. As expected, Devnet
refuses a Batch that contains a Vault transaction (`LendingProtocolV1_2` is not enabled), so the
fallback is used: withdraw, then one Batch of escrows (`BATCH_MODE=escrows`, which `auto` selects).

**Full run on Devnet (same day), clean:** bootstrap, a 2 of 3 oracle attestation, 38 escrows for 15
households funded from the vault with none failed, a claim refused before the ID check, the credential
issued and accepted, 750 + 300 + 450 RLUSD released to the verified household, the 35 unclaimed escrows
returned to the pool at expiry, donor positions down by exactly the amount released, and the ledger-only
audit reporting 38 escrows checked with no finding. An earlier attempt exposed a real defect that the
audit caught by itself: expiry was computed when the run started, and creating the escrows took three
minutes on Devnet, so every escrow expired 48 seconds early. Each escrow's expiry is now stamped from the
ledger clock at the moment it is submitted.

**Not yet run on Devnet:** the review cycle (reviews after ground reports), offline claim, post-hoc fraud,
dashboard. These pass on the local node only.

| Part | State |
| --- | --- |
| Vault pool, Batch, token escrows | **Confirmed on Devnet** (13 checks) and locally |
| Keeper, disbursement engine, oracle attestation, credentials, audit | **Confirmed on Devnet** (full demo run) and locally |
| Review cycle: no change, top up, hold, chained on the ledger | Works locally, also through the dashboard's own routes |
| Hold council: agents' debate, 3 of 5 signatures, review under the decision, audit | Works locally with the scripted voice (ledger test run on 8 December 2026). The Claude voice has not been run for a hold on a ledger |
| Rules engine, three donor layers, caps and windows | Works locally |
| Oracle committee, 2 of 3 multisig attestation, four hazards | Works locally; sources are simulated |
| Fraud pre-check, Credentials, release gate | Works locally; the ID check is simulated |
| Offline claim, two-tier mesh, sealing, receipts, revocation | Works locally; both radios are simulated |
| Post-hoc fraud, freeze, clawback | Works locally |
| Ledger-only audit | Works locally |
| Dashboard | Works locally, also from the app container (non-root, read-only); `tests/test_dashboard_ledger.py` plays a whole demo through its routes on a node |

"Local node" is a standalone `xrpld` 3.4.0-rc1 with the development amendments on.
It is not Devnet: only what is listed above as confirmed has run there.

## Confirm on Devnet (two minutes)

```sh
sh scripts/devnet_check.sh
```

It needs Python 3.10 or newer (on macOS: `brew install python@3.12`); the script finds it and
rebuilds an older `.venv` by itself. It prints which amendments Devnet has and runs 13 checks with throwaway wallets.
The last line says which `BATCH_MODE` to use. One known difference between builds:
a Batch may only contain Vault transactions once `LendingProtocolV1_2` is enabled.
Without it the code withdraws from the vault first, then creates the escrows in one
all-or-nothing Batch, and re-deposits at once if that Batch does not apply.

## Run

```sh
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt   # Python 3.10 or newer
.venv/bin/python scripts/init_env.py devnet      # or: local
docker compose up -d db                          # add --profile local for a local XRPL node
.venv/bin/python scripts/bootstrap.py            # accounts, issuer flags, vault, registry, wallets
.venv/bin/python scripts/demo_flow.py            # disaster -> escrows -> claim -> expiry -> back in the vault
.venv/bin/python -m pytest -q                    # unit tests, plus ledger tests when the stack is up
```

Keep the tests and the demo on different ledgers. The ledger tests use their own rule file
(`tests/rules_fast.yaml`, windows of seconds) and create escrows that no attestation covers, on
purpose. On accounts that the tests have used, `scripts/audit.py` therefore reports hundreds of
findings, all of them true. For a demo that ends on a clean audit: a fresh local node, or a new
`.env` and keystore with a new bootstrap on Devnet, and no `pytest` after that.

Dashboard, once bootstrap has run:

```sh
.venv/bin/uvicorn app.api.main:app --host 127.0.0.1 --port 8000     # then open http://127.0.0.1:8000
```

Or everything in containers: `docker compose up --build` (the app container runs bootstrap on start).
The dashboard has no authentication; it is bound to 127.0.0.1 and must stay there.

`bootstrap.py` is idempotent. After a Devnet reset, run it again and everything is rebuilt.

## Audit it yourself

```sh
.venv/bin/python scripts/audit.py --export       # operator, once: writes addresses.<network>.json (public addresses only)
.venv/bin/python scripts/audit.py                # anyone: needs rules.yaml, that file and a public node
```

The audit re-reads every escrow the donor layers created and checks it against `rules.yaml`:
real 2 of 3 attestation, right tier for the attested score, right area, amount and cumulative
cap, expiry window, and no token leaving a donor account by any other road. It exits non-zero
on any finding. It cannot judge the off-chain ID check or the registry itself.

## Layout

```
rules.yaml               every threshold, amount and donor condition
app/xrpl_client.py       submit-and-wait, result checking, memos
app/conditions.py        PREIMAGE-SHA-256 conditions
app/secrets_store.py     encrypted keystore (seeds) and preimage encryption
app/rules/engine.py      pure allocate(household, zone_score, rules)
app/disburse/pool.py     Single Asset Vault pool, direct fallback
app/disburse/escrow.py   token escrows: create, finish, cancel, lookup
app/disburse/batch.py    Batch of withdraw + escrows, as atomic as the node allows
app/disburse/engine.py   attested disaster -> escrows
app/disburse/keeper.py   finish on claim, cancel on expiry, re-deposit
app/oracle/fusion.py     measure -> sub-score scales, robust weighted fusion
app/oracle/agents.py     the agents and their signed message protocol
app/oracle/attest.py     2 of 3 multisigned OracleSet attestation, strict read-back
app/oracle/review.py     the review cycle's decision rule: no change, top up, hold
app/oracle/cycle.py      runs a review, its record, the council's debate and signatures on a hold
app/oracle/council.py    the hold council: parties, brief, agents' debate, facilitator
app/oracle/council_llm.py  the same agents speaking through Claude, when a credential is set
app/oracle/simulate.py   fixture readings and fault scenarios
app/oracle/sources.py    the instrument data provider (wellbian): consensus and station record, wind and heat
app/identity/            Credentials (XLS-70) and the verification gate for releasing secrets
app/offline/packet.py    the claim a phone signs offline (Ticket, no expiry)
app/offline/sealed.py    end-to-end encryption of claims and receipts across relays
app/offline/mesh.py      framing and flooding over phones (BLE) and relay boxes (LoRa), simulated radios
app/offline/gateway.py   enrolment, verification, submission, revocation
app/offline/receipt.py   signed receipt sent back to the phone
app/fraud/precheck.py    duplicate identity, shared wallet, address stacking, denylist
app/fraud/posthoc.py     collector detection on ledger payments, freeze, clawback
app/api/main.py          dashboard and API; simulation routes only when DEMO_MODE=1
app/web/                 templates and static files (no third-party script)
app/registry.py          synthetic households and zones
db/init/                 schema, field reports table and the least-privilege application role
scripts/                 init_env, check_amendments, verify_vault, bootstrap, demo_flow, audit
docs/NOTE.md             assumptions, threat model, conditions for real deployment
dev/                     local xrpld config, ledger closer, pre-commit secret scan
```

## Security

- **Enforced by the ledger:** destination, release condition, expiry, refund to the funding donor.
  The keeper is not trusted: anyone can submit the same finish or cancel.
- **Disaster declaration:** the committee account's master key is disabled and its signer list
  needs 2 of 3 agents. The engine disburses only after re-reading a validated, multisigned
  attestation from the ledger, and refuses one made under a different rules file.
- **Release of the secret:** an escrow is finished only after an accepted, unexpired
  `RELIEF_VERIFIED` credential is read back from a validated ledger. A wrong id, a failed face
  check, an unaccepted credential or an unregistered delegate all leave the escrow locked.
- **Keys:** one account per role. Seeds and escrow preimages are encrypted at rest with a key
  that lives only in `.env`. `.env` and `.secrets/` are git-ignored, and `dev/hooks/pre-commit`
  refuses commits that contain something shaped like a secret (`git config core.hooksPath dev/hooks`).
- **Order of writes:** a preimage is stored before its escrow is created, and the database is
  updated only after the ledger validated a transaction with `tesSUCCESS`.
- **Database:** the app connects as a role that cannot create, alter or drop tables. Postgres is
  bound to `127.0.0.1` only. Raw national ids are never stored; only salted hashes are, and only
  the salted household hash goes on-chain.
- **Offline claims:** the gateway never decides who is verified. It only submits the survivor's
  own signed `CredentialAccept`, for a credential the bridge offered after an ID check at enrolment.
  Claims and receipts are encrypted end to end, so relay phones and boxes see only ciphertext.
- **Fraud response:** a scan only flags. Denylist, freeze and clawback need the coordinator's
  confirmation, and clawback is limited to the amount traced on the ledger.
- **Dashboard:** strict CSP, Host allowlist and same-origin check on every state-changing request.
- **Independent review:** a second model reviewed the code read-only; its eleven findings are fixed
  and covered by tests. The full threat model is in [docs/NOTE.md](docs/NOTE.md).
- **Network guard:** the code refuses any network other than Devnet or a local node.
- **Known limits of this proof of concept:** the backend holds every key; the identity check that
  gates the secret is off-chain; amounts are computed off-chain (but recomputable from public
  inputs); there is no real authentication yet.
