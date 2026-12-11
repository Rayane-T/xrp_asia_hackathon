# Typhoon relief on XRPL

When a typhoon makes landfall, every registered household in the wards it hit has its aid
locked for it on the XRP Ledger within minutes: payable only to that verified household,
and returned to the donor that funded it if nobody claims it in time.

Built for the Coastal storm track of the XRP Asia hackathon (BCK26), played as a typhoon on
Osaka Bay. Devnet only. RLUSD here is a self-issued test token; production would use Ripple's
issuer, and only the issuer address changes.

## The scenario

A typhoon comes up Osaka Bay. Five wards of Osaka on the shore (Konohana, Minato, Taisho,
Suminoe, Nishiyodogawa) and one ward on Tokyo Bay (Koto) are registered, with 35 synthetic
households. A ward is paid only when two signals are true at the same moment, each read by its
own agent: the official bulletin of the Japan Meteorological Agency puts the ward inside the
typhoon's storm area (25 m/s or more), and a weather data provider measures that wind in the
city right now. A bulletin without wind pays nothing; wind without a bulletin pays nothing. A
watch asks the question at a fixed interval and sets aside any source that is too old, so the
answer is about now. Three donors fund the aid under different
conditions. Then the rain and the surge follow, a second disaster on the same streets while the
first aid is still running, and people start trying to be paid twice.

| What the track asks | How it is done here | Where |
| --- | --- | --- |
| Eligibility | A registry of households (salted hashes only), a fraud pre-check before any escrow, and a `RELIEF_VERIFIED` Credential on the ledger before any release | `app/registry.py`, `app/fraud/precheck.py`, `app/identity/` |
| Programmable disbursement | A 2 of 3 multisigned attestation of the wind per ward triggers one conditional token escrow per household and per donor, created in all-or-nothing Batches from a Single Asset Vault | `app/oracle/`, `app/disburse/` |
| Layered donors | National, prefecture and NGO layers, each with its own area, people, minimum damage tier, amount, cap and spending window, all in one public file | `rules.yaml`, `app/rules/engine.py` |
| An open pool: private givers, at any time | Beside the three institutional donors, anyone can give by sending RLUSD to the community account, before a typhoon or months after it. A gift that names a disaster, or one ward of it, is shared at once among the households that disaster paid there, as escrows with the same identity check; an open gift is shared at the next disaster. In proportion to household size and damage tier, at most 400 RLUSD of gifts per household and per disaster. What nobody claims returns to the community layer. An institutional donor can also add funds to its layer at any time. Page `/give` | `app/disburse/gifts.py`, `rules.yaml` (`community`), `scripts/audit.py` (check G) |
| Expiry and return | Every escrow carries `CancelAfter`. After it, the keeper submits an `EscrowCancel` (anyone may), the ledger refunds the donor and nobody else, and the refund goes back into the vault. Shown live in the demo | `app/disburse/keeper.py` |
| High volume under fraud pressure | One Batch per group of escrows; duplicate identity, shared wallet, address stacking and denylist before payout; collector detection, freeze and clawback after it, behind a human confirmation | `app/disburse/batch.py`, `app/fraud/` |
| Duplicates across two overlapping disasters | One person registered in two disaster areas is rejected at the second registration. A household reached by a second disaster while aid from the first is still running is not paid twice: it receives what the second gives, with the 20 % repeat top-up, less what it already holds, and never more than the donor's cap. The ledger-only audit checks it | `app/rules/engine.py`, `app/disburse/engine.py`, `scripts/audit.py` |

What is on the ledger and what is not: destination, release condition, expiry and refund of
every escrow are enforced by validators, and so are the two quorums (oracle committee 2 of 3,
hold council 3 of 5). Amounts are computed off the ledger by a pure function of public inputs
(the attested score and `rules.yaml`, whose hash is in the attestation), so anyone can
recompute them: `scripts/audit.py` does, with no database and no key.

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
  One review may come ahead of the rhythm: when a typhoon strengthens on wards it already pays,
  the watch asks for it from the two instruments alone, once per typhoon and for one tier.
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
- **Two signals at the same moment**: one agent reads the official typhoon bulletin of the
  country's agency (Japan: JMA, `app/oracle/official.py`), the other the wind wellbian (Weather
  Data Market) measures now: the consensus for the city, held down to what its airport station
  recorded. Each agent signs only where its own source reaches the trigger, so both are needed.
  The official source is one adapter per country: another country is one function and one line
  of `rules.yaml`. Only Japan is built.
- **A watch, not a button**: `app/oracle/watch.py` reads both signals at a fixed interval
  (`WATCH_EVERY_SECONDS`), with the time of each source, and puts a ward to the committee only
  when both are current and both reach the trigger. A ward already in a running typhoon is not
  attested twice. There is no typhoon in December, so the dashboard replays a real one:
  Typhoon Jebi, 4 September 2018, from the agency's best track and the wind Kansai airport
  reported that morning (public archive of the Iowa Environmental Mesonet), each reading at its
  real time (`app/oracle/besttrack.py`, `app/oracle/data/jebi_2018/`). Four readings are
  refused; the fifth, 13:15 in Osaka, is attested at tier 1; at the sixth, 13:30, the wind has
  risen from 29 to 41 m/s and the wards go to tier 2. That rise is the one review the rules
  allow ahead of the fixed rhythm (`oracle.review.early_rise`): once per typhoon, one tier,
  from the two instruments only, signed by two agents like any other. An invented approaching typhoon can also be
  played, to show a bulletin that is too old being set aside. Where a storm area is not round
  the rules say which radius places a ward (`oracle.official.JP.asymmetric`: the mean of its
  two sides, as the agency sizes a cyclone, or the narrow side).
- **Hazards are rules, not code**: typhoon, flood and heatwave are each defined in `rules.yaml`
  only. The flood is what follows the typhoon in the demo; it has no instrument yet and is
  simulated.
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
- **From the storm to the wallet, animated**: open `demo/relief-flow.html` in a browser, full screen. Two and a half
  minutes, no node and no server: the wind of Typhoon Jebi over the map, a mark where each source reports, the two
  signatures out of three, the attested wards crossed with the registry, then the money from the vault into Batches
  of escrows, the identity check, and each escrow paid to its household or returned to its donor. The readings,
  scores, households and amounts are the ones the code produces; who claims is scripted. Space pauses, the arrow
  keys change chapter.
- **Interactive walkthrough**: open `demo/index.html` in a browser. It is a simulation of the
  protocol (no node, no server) with a guided demo. See also the
  [demo script](docs/DEMO_SCRIPT.md) (four and a half minutes) and the [one-page architecture](docs/ARCHITECTURE.md).

## Status

Everything below passes on a local standalone node. The suite has 334 automated tests,
including the attacks that must fail. Last full run: 11 December 2026, with the typhoon scenario,
the two signals, the watch, the replay of Typhoon Jebi, the early review, the need score from
published conditions and the open pool. On a fresh node, all at once: 327 passed, none failed and
7 were skipped. The 7 are `tests/test_gifts_db.py`: it writes gifts and escrows that have no
ledger behind them, so it now leaves itself out of a database that mirrors a real ledger and no
longer disturbs the ledger tests. Its 7 tests passed the same day on a database with no ledger
behind it, with the other tests that need none (295 passed; see section 13 of
[docs/NOTE.md](docs/NOTE.md)).

The same day the demo of [docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md) was played through the
dashboard on a fresh node, with the need score computed from the recorded conditions and the
record check in its scripted voice: the watch replays
Jebi, attests it at the fifth reading (13:15 in Osaka, tier 1, 50 escrows, 27,200.25 locked) and
raises it to tier 2 at the sixth (62 more, 12 of them from the NGO), 112 escrows and 47,820.37
for 25 households, a claim refused with a wrong identity then 1,650 released to household 1, a
flood on two of the same wards (18 escrows, 10 households already reached, 8 paid the
difference, 2 nothing more), live expiry and return of the 125 unclaimed escrows, and the
ledger-only audit reporting 130 escrows checked with no finding.

The Devnet runs below date from 7 December, when the scenario was still a simulated earthquake.
They exercised the same vault, Batch, escrow, credential and expiry code. The typhoon scenario
and the overlap rule have not been run on Devnet yet.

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
| Need score from published conditions; agents check each record against its paragraph and flag mismatches; conditions and check hash on the ledger | Works locally: on 11 December 2026 the bootstrap, the demo and the audit ran on a local node with every score computed from the recorded conditions (55 for household 1, 69 for household 6, 47 for household 8; 12 of the 25 households of the bay reach 55), and the amounts quoted above are the ones the conditions give. The record check ran in its scripted voice, flagged households 10 and 15 and no other, and its 35 hashes were anchored in one transaction. On Devnet, the database of the demo accounts was upgraded the same day and its 35 records were checked with the scripted voice (the same two flags); the checks were run again and their 35 hashes anchored on Devnet on 11 December 2026 in transaction 43F8450BA751D7BA189D49FE41E075E85AEAA3FE173192FEC4426EEAC0F305D9, validated. Not run: a disaster paid on Devnet since the score follows from the conditions, the audit on Devnet with the condition codes, and the record check through Claude |
| Rules engine, three donor layers, caps and windows, overlapping disasters paid once | Works locally (ledger test and dashboard run of 10 December 2026) |
| Gifts from private people, funds added by a donor at any time | **Confirmed on Devnet** on 10 December 2026 with the real rules file: a gift of 300 for one ward, deposited, shared as 5 escrows, one claimed, four returned to the community layer at expiry, funds added to a donor's layer, audit checks G and E clean (`tests/test_gifts_ledger.py`). The split, the cap, open gifts, the routes and the audit are also tested with a stand-in for the ledger. `tests/test_gifts_ledger.py` also passed on the local node on 10 December 2026 with the short windows of the tests; an open gift shared at the next disaster was not run on a ledger |
| Oracle committee, 2 of 3 multisig attestation, three hazards | Works locally. The typhoon needs two signals at once, the JMA bulletin and wellbian's wind: the logic and the watch are tested locally with answers in the shape of both services. wellbian was read for real on a calm day. JMA's list of active typhoons was read for real and was empty; the format of the bulletin of an active typhoon was checked against the code of JMA's own page, but no real bulletin has ever been parsed. The typhoon and the flood of the demo are simulated |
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
.venv/bin/python scripts/demo_flow.py            # typhoon -> escrows -> claim -> overlapping flood -> expiry -> back in the vault
.venv/bin/python -m pytest -q                    # unit tests, plus ledger tests when the stack is up
```

Keep the tests and the demo on different ledgers. The ledger tests use their own rule file
(`tests/rules_fast.yaml`, windows of seconds) and create escrows that no attestation covers, on
purpose. On accounts that the tests have used, `scripts/audit.py` therefore reports hundreds of
findings, all of them true. For a demo that ends on a clean audit: a fresh local node, or a new
`.env` and keystore with a new bootstrap on Devnet, and no `pytest` after that.

A database created before the need score followed from recorded conditions still has a
one-word category, or the scores of the earlier need committee. `.venv/bin/python scripts/upgrade_db.py`
adds each household's paragraph and recorded conditions and the table of record checks, and
drops the committee's table and scores; `.venv/bin/python scripts/assess.py` then checks every
record against its paragraph (bootstrap does it too).

A database created before 10 December 2026 holds the wards of the earlier scenario. Bootstrap
stops and says so; recreate it with `docker compose down -v && docker compose up -d db`, then
run bootstrap again. The accounts in `.secrets` are kept.

Dashboard, once bootstrap has run:

```sh
.venv/bin/uvicorn app.api.main:app --host 127.0.0.1 --port 8000     # then open http://127.0.0.1:8000
```

Or everything in containers: `docker compose up --build` (the app container runs bootstrap on start).
The dashboard has no authentication; it is bound to 127.0.0.1 and must stay there.

`bootstrap.py` is idempotent. After a Devnet reset, run it again and everything is rebuilt.

## Identity check with Persona or Sumsub (optional)

By default the identity check is simulated (a national id and a box to tick). With a sandbox
account at Persona or Sumsub it becomes a document photo and a selfie on the survivor's phone,
at `/verify/<household>` (linked from the survivor's page):

1. The page (React, `verify-app/`) opens a check; the bridge creates it at the provider under a
   random session id. The provider never learns which household it is.
2. The provider's own flow (Persona's embedded flow, or Sumsub's WebSDK) takes the document and
   the selfie. Photos and personal data stay at the provider.
3. The bridge reads the verdict from the provider's API. Green: the identity bridge issues
   `RELIEF_VERIFIED` to the household's wallet, the wallet accepts it and the escrows are
   released, exactly as after the simulated check. Red: nothing is issued and the refusal is
   recorded.

Set up with Persona: in the dashboard's Sandbox environment, copy the API key and the id of an
inquiry template (the "KYC" solution: government id and selfie) into `.env` as
`PERSONA_API_KEY` and `PERSONA_TEMPLATE_ID`. With Sumsub: switch on "Sandbox mode", create an
app token with its secret key and a verification level, and set `SUMSUB_APP_TOKEN`,
`SUMSUB_SECRET_KEY` and `SUMSUB_LEVEL_NAME`. Then `python scripts/upgrade_db.py` (adds the
`kyc_sessions` table to a database that already exists) and `docker compose up -d --build app`.
Without keys the same page shows the simulated check.

- **No tunnel needed.** The page asks the bridge for the verdict every few seconds. Signed
  webhooks (`POST /webhooks/persona`, `POST /webhooks/sumsub`) are also accepted, but a provider
  only calls a public HTTPS address; a webhook is only a hint to read the verdict from the API,
  so a forged one releases nothing.
- **What counts as verified.** Persona: the inquiry's status `approved`, which the KYC solution's
  workflow sets by itself after a passed inquiry (`PERSONA_GREEN_STATUSES=approved,completed`
  for a template without that workflow). Sumsub: a completed review answered `GREEN`.
- **Sandbox limits.** A sandbox runs no real check and returns mock document data, so the
  document number is not compared with the registry unless `KYC_MATCH_REGISTRY=1` (the
  production behaviour: the number must hash to the registry's national id). In Persona's
  sandbox the "Pass verifications" switch at the bottom of the flow decides the outcome; for
  Sumsub's, the page has two buttons in demo mode that set the verdict by hand.
- **Camera.** A browser gives the camera only to `localhost` or an HTTPS address: to use a real
  phone, open the page through an HTTPS tunnel and add its host name to `ALLOWED_HOSTS`.
- **Status.** Tested with stand-ins for both providers and for the ledger (`tests/test_kyc.py`)
  and in a browser. Not yet run against a real Persona or Sumsub account, nor on a ledger.

The page's build is committed in `app/web/static/verify/`, so Node is not needed to run the
demo. To change the page: `cd verify-app && npm ci && npm run build`.

## Audit it yourself

```sh
.venv/bin/python scripts/audit.py --export       # operator, once: writes addresses.<network>.json (public addresses only)
.venv/bin/python scripts/audit.py                # anyone: needs rules.yaml, that file and a public node
```

The audit re-reads every escrow the donor layers created and checks it against `rules.yaml`:
real 2 of 3 attestation, right tier for the attested score, right area, amount and cumulative
cap, expiry window, and no token leaving a donor account by any other road. It exits non-zero
on any finding. It cannot judge the off-chain ID check or the registry itself.

The community layer, funded by private people, has its own check (G): it locked no more than it
was given, each of its escrows is for a household of a ward an attested disaster paid, an escrow
that cites a gift went where the gift said, and one household never holds more than the cap of
gifts for one disaster.

## Layout

```
rules.yaml               every threshold, amount and donor condition
app/xrpl_client.py       submit-and-wait, result checking, memos
app/conditions.py        PREIMAGE-SHA-256 conditions
app/secrets_store.py     encrypted keystore (seeds) and preimage encryption
app/rules/engine.py      pure allocate(household, zone_score, rules, what it already holds)
app/needs/check.py       the record check: agents compare a household's recorded conditions with its paragraph, quotes checked; they set no score
app/needs/check_llm.py   the same agents speaking through Claude, when a credential is set
app/needs/assess.py      runs the check, stores it, anchors its hash on the ledger
app/disburse/pool.py     Single Asset Vault pool, direct fallback
app/disburse/escrow.py   token escrows: create, finish, cancel, lookup
app/disburse/batch.py    Batch of withdraw + escrows, as atomic as the node allows
app/disburse/engine.py   attested disaster -> escrows
app/disburse/keeper.py   finish on claim, cancel on expiry, re-deposit
app/disburse/gifts.py    gifts from private people: received from the ledger, pooled, shared out; funds a donor adds
app/oracle/fusion.py     measure -> sub-score scales, robust weighted fusion
app/oracle/agents.py     the agents and their signed message protocol
app/oracle/attest.py     2 of 3 multisigned OracleSet attestation, strict read-back
app/oracle/review.py     the review cycle's decision rule: no change, top up, hold
app/oracle/cycle.py      runs a review, its record, the council's debate and signatures on a hold
app/oracle/council.py    the hold council: parties, brief, agents' debate, facilitator
app/oracle/council_llm.py  the same agents speaking through Claude, when a credential is set
app/oracle/simulate.py   fixture readings and fault scenarios
app/oracle/sources.py    the two signals of a typhoon, and the instrument provider (wellbian): wind and heat
app/oracle/official.py   the official typhoon bulletin, one adapter per country (Japan: JMA)
app/oracle/watch.py      the typhoon watch: both signals at a fixed interval, the replay of Jebi and the played typhoon
app/oracle/besttrack.py  a past typhoon read from the JMA best track, for the replay (data in app/oracle/data/)
app/identity/            Credentials (XLS-70) and the verification gate for releasing secrets
app/offline/packet.py    the claim a phone signs offline (Ticket, no expiry)
app/offline/sealed.py    end-to-end encryption of claims and receipts across relays
app/offline/mesh.py      framing and flooding over phones (BLE) and relay boxes (LoRa), simulated radios
app/offline/gateway.py   enrolment, verification, submission, revocation
app/offline/receipt.py   signed receipt sent back to the phone
app/fraud/precheck.py    duplicate identity (also across two disaster areas), shared wallet, address stacking, denylist
app/fraud/posthoc.py     collector detection on ledger payments, freeze, clawback
app/api/main.py          dashboard and API; simulation routes only when DEMO_MODE=1
app/identity/kyc.py      identity providers (Persona, Sumsub): API calls, sessions, verdict, webhook signature
app/api/verify_app.py    routes of the identity check page; the only page with a wider Content-Security-Policy
verify-app/              React source of the identity check page (built into app/web/static/verify/)
app/web/                 templates and static files (no third-party script outside the identity check page)
app/registry.py          synthetic households, the paragraph on each one's situation, and the six wards (Osaka Bay, Tokyo Bay)
db/init/                 schema, field reports, identity check and need record check tables, and the least-privilege application role
scripts/                 init_env, check_amendments, verify_vault, bootstrap, assess, demo_flow, audit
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
