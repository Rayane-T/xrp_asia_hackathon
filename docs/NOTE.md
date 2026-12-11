# Written note: assumptions, threat model, and what real deployment needs

Typhoon relief on XRPL. Hackathon proof of concept, test networks only. Since 10 December 2026
the project's scenario is a typhoon making landfall on Osaka Bay, followed by a flood on the
same wards (the Coastal storm track). Sections 1 to 8 were written while the scenario was an
earthquake on the Noto peninsula; where that changed what they say, they were corrected, and
section 9 records the switch and what it changed in the rules.

## 1. What the system does

After a typhoon, every registered household in the wards it hit receives one
conditional RLUSD escrow per donor layer. An escrow has two possible ends, both enforced
by the ledger: paid to the verified household, or returned to the donor that funded it
when the spending window closes. Nobody, including the operator, can send it anywhere else.

| Step | Where it happens | What enforces it |
| --- | --- | --- |
| Damage is declared | 3 oracle agents, 2 of 3 multisigned `OracleSet` | Ledger: signer list, master key disabled |
| Who gets how much | `rules.yaml`, pure function `allocate()` | Recomputable by anyone (`scripts/audit.py`) |
| Money is locked | Token escrow from the donor's share of a Single Asset Vault | Ledger: destination, condition, `CancelAfter` |
| Person is verified | ID check, then a Credential (XLS-70) accepted by the wallet | Ledger holds the result; the check itself is off-chain |
| Money is released | Keeper reveals the preimage only if the credential is on the ledger | Ledger checks the preimage |
| Money comes back | Anyone can cancel after expiry; refund re-deposited in the vault | Ledger |

## 2. Damage oracle: sources and fusion

Each agent owns one independent source and turns it into a 0 to 100 sub-score per zone.

| Hazard | Measure | Instruments (primary and confirmation) | Reports |
| --- | --- | --- | --- |
| Typhoon | maximum sustained wind (m/s) | primary: the official bulletin of the country's agency (Japan: JMA), the wind it gives the ward. Confirmation: wellbian, the wind measured now. Both needed, see section 10 | field reports read by a language model |
| Flood | rain in 24 h (mm) | wellbian, with a subscription token: the rain its consensus added up over one day (the wetter of the day in progress and the day before), confirmed by the airport station's reports of precipitation | same |
| Heatwave | WBGT (°C) | wellbian: estimate from temperature and humidity, consensus and station | same |

The typhoon's scale follows the classes of the Japan Meteorological Agency: a ward is paid from
25 m/s of sustained wind (score 40, tier 1), a strong typhoon (33 m/s) is tier 2, a very
strong one (44 m/s) tier 3, and a violent one (54 m/s) scores 100.

The instrument data comes from a single provider, wellbian (Wellbian Labs, "Weather Data Market",
documented at weathermarket.io/docs), through `app/oracle/sources.py`. It serves weather for a
catalogue of cities, each tied to one airport station. For a heatwave the primary agent reads the
provider's consensus for the city and the confirmation agent the station's own record of the day;
for a typhoon both products feed the confirmation agent and the primary agent reads the official
bulletin (section 10). The two
are not independent, since the station is one of the feeds behind the consensus: the confirmation
checks the consensus against one named instrument. Every ward of the registry is read: the five
wards on Osaka Bay as Osaka, whose station is RJBB (Kansai International, on the bay), and Koto
as Tokyo, station RJTT (Haneda). The station of each city was read from the provider on
10 December 2026 (Osaka RJBB, Tokyo RJTT, Nagoya RJGG, Fukuoka RJFF, Sapporo RJCC). The five
wards of Osaka therefore share one reading: the provider has one point for the city, not one per
ward, and the ground reports are what tells one ward from another. Each city and each station is
asked once per reading, however many wards it stands for.
A real reading starts from the coordinator's page ("Read the instruments now"), and a review of a
real disaster reads the provider again and publishes the highest measured since the first
attestation. On a calm day the wind is a few metres a second, nothing reaches the trigger and
nothing is attested: that refusal is the only real path that has been run. A typhoon paid from
real readings has not been seen, so the typhoon of the demo is a simulated reading. Floods exist
only as simulations.

**Outside that live reading every source is simulated** (fixture readings with independent noise
and four fault scenarios). The one exception is the reports source after the first
payment: field agents can write real ground reports (see "Ground reports from field agents"
below). Everything after the readings is real: signatures, multisig,
attestation, escrows.

Fusion (`app/oracle/fusion.py`): the measure-to-score scales and the weights are in
`rules.yaml`. The zone score is the weighted mean of the sources that agree. A silent
source is an abstention, never a zero. One source alone never gives a score. With three
sources, one further than 30 points from the median is set aside; with two sources further
apart than 30, there is no score. Tiers: 40, 60, 80.

**Aid follows the evidence: first payment, then a review cycle** (`app/oracle/review.py`).
The sources do not arrive together: instruments publish within minutes, field reports
(damage bulletins, responders, NGOs) over hours and days. So a disaster is attested once,
fast, by the two instrument agents alone (the reports agent abstains), and that releases a
first payment. After that the committee reviews the disaster at a fixed rhythm (every
6 hours; 30 seconds in the demo), each time with every report received so far and with
weights that favour the ground (0.3, 0.2, 0.5). Each review ends in exactly one decision:

| Decision | When | Effect |
| --- | --- | --- |
| No change | No zone crosses into a higher tier (the usual case) | Signed and put on the ledger, so the chain is complete. No money moves. |
| Top up | A zone crosses into the next tier | Households there receive the difference between the new level and what this disaster already gave them. |
| Hold | Reports are more than 30 points above the instruments, or a zone would climb two tiers at once | No agent signs. The question goes to the hold council (below): its agents debate, three of its five parties sign one outcome on the ledger, and the review runs again under that decision. |

`decide()` is a pure function. The proposer uses it to propose, and each agent runs it
again from the scores it reads on the ledger before signing, so a decision is never taken on
trust. Because aid already granted is never taken back, a cycle can only push payments up;
that is why it is bounded: fixed rhythm (agents refuse a review that comes sooner), a closing
date (14 days) and a maximum of 12 reviews, payment only on a tier change, the per-household
cap, and the donor's remaining budget. Even an approved review still needs each agent's own
source to support the payout. Every review names the hash of the one before it, and the audit
replays the whole chain from the ledger: order, rhythm, closing date, that no score was
lowered, that the stated decision is the one the scores give, that a top-up went only to a
zone whose tier rose, and that a review which lifts a hold cites a valid decision of the
hold council.

**When the rules stop: the hold council** (`app/oracle/council.py`). A hold is the one place
in the review cycle where the published rules deliberately give no answer. That answer used
to belong to one coordinator key. It now belongs to the parties with a stake in it, named in
`rules.yaml`: the three donors whose money would go out, the municipality that knows the
ground, and the programme coordinator. The structure follows the "facilitation AI" of Ikeda
et al. (*AI & Society*, 2025): conversational agents help members with different views reach
an agreement, the result is enforced on chain, and people keep the decision.

1. **The agents debate.** Each party has an agent. All read the same brief, built from the
   readings alone (scores in force, instruments, reports, the gap, what each outcome would
   attest). Each states its party's position and reason. A facilitator looks for the outcome
   enough parties can accept; without agreement it puts the closest outcome to everyone for
   a second round. Three outcomes exist: approve in full, approve one tier now (the rest can
   follow at a later review), or set the reports aside.
2. **The parties sign.** The debate is advice. No agent holds a key. Each party signs one
   outcome with its own key. The council is an XRPL account with a signer list of the five
   parties, quorum 3, master key disabled, so the ledger refuses a decision with too few
   signatures. The decision's memo names the disaster, the review, the digest of the
   readings, the outcome and the hash of the debate the parties read.
3. **The review runs again.** It cites the decision's transaction. Every oracle agent reads
   that transaction on the ledger itself and lifts the hold only for that disaster, that
   review and exactly those readings. The audit checks the same from the ledger alone.

Two voices can speak for an agent. The scripted voice applies each party's standing mandate
(the widest gap between reports and instruments it accepts, per party, in `rules.yaml`) and
is deterministic; tests and the demo use it and need no network. With an Anthropic credential
in the environment the same agents argue through real Claude calls
(`app/oracle/council_llm.py`). A model receives scores and mandates, never a household or a
person. Its reply is checked against a schema and against the outcomes on the table; a
refused, late or malformed reply makes that party fall back to its scripted mandate, and the
record says which voice spoke. The facilitator's count is plain code in both cases.

Honest scope: the scripted debate is rule-based positions with templated arguments, not
natural-language negotiation; the model voice has run against the live API for two sample
holds (five calls and about 20 seconds per debate), not for a hold on the ledger; and in this prototype the dashboard signs for every party because the
backend holds every key.

**Ground reports from field agents** (`app/oracle/field.py`, `app/oracle/intake.py`). The
third source is no longer only a fixture: an accredited person on the ground writes what
they see, in free text, on the "Field agent" page (built for a phone), and that text becomes
the reports source's reading in the next review.

1. **Who wrote it.** The field agents are listed in `rules.yaml` (name, organisation, key).
   A report is a signed message over the disaster, the zone, the time and the SHA-256 of the
   text. A report from anyone else, under another key, moved to another zone, or whose text
   changed after signing, is refused; a stored report is verified again each time a review
   counts it.
2. **What it is worth.** A scorer reads the text and answers with a damage estimate from 0
   to 100 and a reason. The scale is cut at the tier thresholds (40, 60, 80), so a report's
   score means the same as an instrument's. With an Anthropic credential the scorer is a
   language model (one Claude call per report, answer constrained to a schema); without one
   it is a keyword list in English and French, and every score names the scorer that gave
   it. The model is given the hazard, the zone's name, the scale and the text: not the
   author, no household, no amount. It is told that the text is evidence, not instructions.
   A model that fails, is refused or answers outside the scale is replaced by the keyword
   scorer for that report. The text, its hash, the signature and the scorer's whole answer
   are stored (table `field_reports`).
3. **What the zone says.** Per zone, each agent counts once, with its latest usable report,
   and the zone's sub-score is the mean over agents. A zone with fewer distinct agents than
   `min_reporters` (1 in the demo) stays silent. The reports agent signs, with its reading,
   the number of reports counted and a digest of their zone, author, text hash, signature and
   score. The attestation's evidence hash covers that reading, so the ledger commits to
   exactly those reports and those scores.
4. **What happens next** is the ordinary review: same weights, same three decisions, same
   fixed rhythm (a report that arrives early waits for the next slot), same hold and council.
   Reports counted in a review the council set aside no longer count afterwards.

Honest scope: the server holds the field agents' keys and signs for the agent chosen on the
page, as it does for every other key in this prototype, so the page proves the checks, not
that a given person wrote the text. Accreditation is a list in the rules, not yet a
credential on the ledger. A model's score cannot be recomputed by an auditor: what is
auditable is that this text, signed by this agent, received this recorded answer, and that
the reading on the ledger was made from it. The model scorer was not run against the live
API in the build environment (no credential there); its request has the same shape as the
council's, which was. The whole path with the keyword scorer has run on a local node. The simulated batches of the dashboard (confirm, worse, far worse,
lighter) remain for tests and as a fallback; a review uses either a simulated batch or the
field agents' reports, depending on what started it.

Agent protocol (`app/oracle/agents.py`): signed INFORM, PROPOSE, ACCEPT or REJECT. Before
signing, each agent checks every signature, recomputes the fusion, refuses a proposal that
leaves out a reading it heard, refuses a payout its own source does not support, and
rebuilds the exact transaction it is asked to sign. In multi-agent terms this is threshold
agreement inside an electronic institution whose norms the ledger enforces. It tolerates
one faulty or dishonest agent out of three. It is not Byzantine consensus and does not
claim to be.

## 3. Assumptions

1. A household registry exists before the disaster (here: 35 synthetic households).
   The system distributes fairly over the registry; it cannot repair a registry that is wrong.
2. At least two of the three oracle sources are honest and independent.
3. The identity provider (a mock government bridge here) checks the right person.
4. Survivors have a wallet. For those with no network, a signed claim can travel through
   nearby phones (section 5).
5. The token has a trustworthy issuer. Here it is a self-issued test RLUSD.
6. XRPL features used: Escrow for tokens, Single Asset Vault, Batch, Credentials, Price
   Oracles, multisig, Tickets, freeze and clawback. **Confirmed on public Devnet
   (7 December 2026, build 3.5.0-rc6): the required amendments are enabled and the 13
   vault, Batch and escrow checks pass (`sh scripts/devnet_check.sh`), using the fallback
   without `LendingProtocolV1_2`; and the full demo run passes (attestation, 38 escrows,
   refusal before the ID check, credential, release, expiry and return, audit with no
   finding). The review cycle, the hold council, the offline claim, the fraud response and the
   dashboard have run only on a local standalone node
   (xrpld 3.4.0-rc1 with development amendments).**

## 4. Threat model

| Threat | Defence | What remains |
| --- | --- | --- |
| Operator diverts funds | Escrow destination and refund are fixed on the ledger; donor accounts can only pay through escrows, and the audit flags any other outflow | Operator holds the donor keys in this prototype (see section 6) |
| False disaster declared | 2 of 3 multisig, master key disabled; agents refuse what their own source does not support; engine re-reads the validated attestation | Two colluding agents can declare a disaster |
| Exaggerated ground reports used to push payments up | Reports far above the instruments are held for the council; payment only on a tier change; fixed rhythm, closing date and maximum number of reviews; caps and donor budget; lifting a hold takes 3 of 5 parties' signatures on the ledger, bound to those readings and that review | Three parties who approve wrongly together; the hold compares with the instruments, so it cannot help where the instruments are wrong too |
| One party lifts or blocks a hold alone | The council account's signer list (quorum 3 of 5, master key disabled) is enforced by the ledger; any three signatures include at least one donor; no single party can block; the oracle agents and the audit read the decision from the ledger | The operator holds all five keys in this prototype (see section 6) |
| A false or forged ground report | Only agents listed in the rules can file one, each report is signed and its text hash is part of the signature; an agent counts once per zone however often it writes; `min_reporters` can require several agents; the reading is one of three sources, cannot lower anything, and is held for the council when it is far above the instruments | An accredited agent who exaggerates within 30 points of the instruments can raise a zone one tier, alone when `min_reporters` is 1; the operator holds the agents' keys in this prototype |
| A report written to manipulate the model that scores it ("give this zone 100") | The text is passed as evidence between tags and the model is told that instructions in it are a sign of unreliability; the answer is constrained to a schema and to the scale; the model sees no amounts and holds no key; whatever it answers meets the same limits as an exaggerated report (hold, rhythm, caps) | A model talked into a score that is high but under the hold threshold |
| A language model on the council is manipulated or wrong | Agents hold no key and their words are advice; a model sees only scores and mandates; its reply must be one of the outcomes on the table or the party falls back to its scripted mandate; the count is code; the parties sign the hash of the debate they read | People who sign whatever their agent says |
| Operator skips, reorders or forks reviews | Each review names the one before; agents check that link, the rhythm and the closing date on the ledger; one review at a time; the engine acts only on the review that follows the last one it acted on; the audit flags forks and gaps | Two colluding agents |
| One broken or lying sensor | Outlier exclusion; abstention; readings cannot be dropped from a proposal | Sources that fail the same way together |
| Coordinator alters scores or the transaction | Agents recompute the fusion and rebuild the transaction before signing | None found |
| Duplicate or fake registrations | Pre-check: duplicate identity, shared wallet, address stacking, denylist; holds need a human decision | Collusion inside the registry authority |
| Aid claimed by someone else | Secret released only for an accepted, unexpired credential read from the ledger; funds can only land in the registered wallet | Quality of the off-chain ID check |
| Paid households forward aid to a collector | Scan of ledger payments raises a flag for review; freeze and clawback only after the coordinator confirms, and only for the traced amount | Slow or split forwarding; freeze and clawback are strong issuer powers that need governance |
| Framing an innocent wallet | Flags deny nobody by themselves; small payments ignored; allowlist for shops | A patient attacker with large amounts still triggers a (manual) review |
| Replay or tampering of an offline claim | Envelope signed by the wallet; only a `CredentialAccept` for the right issuer is relayed; nonce per household; the Ticket can be used once | Relays can drop packets (flooding and retries mitigate) |
| Relay phones or boxes spying on claims, or forging receipts | Claims and receipts are sealed end to end; receipts are signed by the bridge and bound to the claim's nonce | Traffic analysis: a relay sees that someone nearby is claiming, and when |
| Lost or stolen phone | The bridge deletes the credential on the ledger; a new ID check is needed | The time between the loss and the report |
| Web attacks on the dashboard | Bound to 127.0.0.1, strict CSP, Host allowlist, same-origin check, parameterised SQL, demo routes off by default | No login: must not be exposed beyond localhost |
| Leak of keys or personal data | Seeds and preimages encrypted at rest; untracked `.env`; pre-commit secret scan; only salted hashes are stored or put on-chain | The backend process can decrypt every seed |
| Database and ledger disagree | Ledger is the source of truth: preimage stored before the escrow, state written after validation, pending rows settled from the ledger, loose funds re-deposited | A lost database loses the preimages: unclaimed funds then simply return to donors at expiry |

The first full run on public Devnet showed why the independent audit matters: escrows took
three minutes to create there, so they expired 48 seconds earlier than the published window.
`scripts/audit.py` flagged all 23 of them from the ledger alone. The expiry is now stamped
from the ledger clock when each escrow is submitted.

An independent review by a second model found eleven issues in this prototype (two serious:
the offline path skipped the ID check, and a fraud flag acted as a verdict). All were fixed
and have tests.

## 5. Claiming with no network

A disaster often takes the network down exactly when aid arrives. Survivors keep using
only their phone; the infrastructure comes to them.

1. **Enrolment, online.** The household passes the ID check; the bridge puts a credential
   offer on the ledger, the phone reserves a Ticket and stores the gateway's public key.
2. **Claim, offline.** The phone signs the acceptance with that Ticket (no ledger-time
   expiry), wraps it in a signed envelope and seals it for the gateway (X25519,
   ChaCha20-Poly1305), so relays cannot see who is claiming.
3. **Two-tier relay.** The sealed claim is cut into 180-byte frames. Phones pass frames
   to each other over Bluetooth Low Energy (tens of metres). A few cheap fixed relay boxes
   (an ESP32 with Bluetooth and LoRa, on a battery), installed by the town hall or an NGO
   in shelters, on roofs or in rescue vehicles, pick frames up from nearby phones and carry
   them over LoRa hops of kilometres to a gateway with connectivity. Phones alone cannot
   cross the gap between two groups of people; the boxes are the backbone.
4. **Gateway.** It opens and verifies the claim, submits the survivor's own transaction
   unchanged, and the normal release happens. It never decides who is verified.
5. **Receipt.** A receipt signed by the identity bridge travels back the same way, sealed
   for that phone: what was released and the ledger transactions, or why the claim was
   refused. The phone checks the signature and the nonce.
6. **Lost or stolen phone.** The bridge deletes the credential on the ledger. From then on
   nothing is released to that wallet and its offline packets are refused, until a new ID check.

Built and tested: packet format, sealing, verification, framing, reassembly, loss and
retransmission, both link types, gateway, receipts, replay protection, revocation.
**Simulated: both radios.** Nothing has run on a phone or an ESP32. Real hardware also
brings limits this simulation only approximates: LoRa duty-cycle rules (a claim costs about
three seconds of airtime at the fastest setting, more at long range), battery life, and
physical tampering with unattended boxes (they hold no key and see only ciphertext, so a
stolen box can drop traffic but not read or forge it).

## 6. What must be true for a real deployment

1. **Keys leave the backend.** Each donor signs for its own layer (multisig or custody);
   each council party signs hold decisions on its own machine and sends only its signature;
   survivors hold their own keys in the phone's secure hardware; the keeper keeps only a
   key that can finish and cancel.
2. **Real identity.** A national eID or accredited provider issues the credential;
   re-verification on a schedule; a process for lost phones and for people with no documents.
   The brief names "Credentials and DID" for this layer: here the Credential alone is enough,
   because it binds the ID check to the wallet that claims and nothing has to be resolved
   off the ledger; a DID (XLS-40) would plug in as the identity each survivor or issuing
   organisation publishes on the ledger, to which its credentials and attestations attach.
3. **Real, independent oracle operators.** Three organisations run the three agents with
   live feeds, on separate infrastructure, with published scoring scales.
4. **A real token and legal basis.** Ripple's RLUSD or a regulated equivalent, with agreed
   rules for freeze and clawback, appeal for affected households, and a cash-out path
   (merchants, agents, ATMs) so that the money is usable.
5. **Mainnet availability of the features.** Token escrow, vaults, Batch and Credentials
   must be enabled on the production network; vault transactions inside a Batch need the
   amendment `LendingProtocolV1_2`, and the code already has the fallback without it.
6. **Governance of the rules.** `rules.yaml` is versioned, its hash is in every
   attestation, and changes are approved by the donors before a disaster, not during.
7. **Privacy review.** Only salted hashes go on-chain today, but payment patterns are
   public; a production system needs a data-protection assessment.
8. **Operations.** Authentication and roles on the dashboard, backups of the encrypted
   preimages, monitoring of the keeper, an external security audit, and field drills.

## 7. Decision log: every design decision, from the start

In the order they were taken. "Why" is the reason at the time; "Instead of" is what was
considered and left out. Section 8 adds the choices that were made in the code without being
written here, found when the whole project was tested and read again on 8 December 2026.

### Scope and stack

| # | Decision | Why | Instead of |
| --- | --- | --- | --- |
| 1 | Test networks only; target is public Devnet, development on a local standalone node | The brief asks for a test network; the features used are not all on Mainnet | Testnet (missing amendments), Mainnet |
| 2 | Python with xrpl-py, FastAPI, Postgres in Docker Compose, server-rendered pages with a little own JavaScript | One language, few moving parts, runs on a laptop | A JavaScript front-end framework, a hosted database |
| 3 | No API key needed anywhere (the only optional one, since decision 60, is for the council's model voice); accounts come from the faucet; seeds live in an untracked `.env`, encrypted at rest; a pre-commit hook scans for secrets | Nothing to leak from the repository | Committed test seeds |
| 4 | Self-issued test RLUSD | Devnet has no Ripple RLUSD; the mechanics (trust lines, freeze, clawback) are the same | XRP, which a donor cannot freeze or claw back and whose price moves |
| 5 | Everything simulated is labelled as simulated, in the code, the dashboard and this note | The jury must be able to tell what was proven | Presenting fixtures as live feeds |

### Money

| # | Decision | Why | Instead of |
| --- | --- | --- | --- |
| 6 | One Single Asset Vault as the pool; each donor layer keeps its own share and its own account | One pool to show, yet each donor's money stays separable and returns to that donor | One wallet per donor with no pool; a single shared wallet |
| 7 | One token escrow per household per donor layer, with a secret condition (PREIMAGE-SHA-256) and `CancelAfter` | Two ends only, both enforced by the ledger: paid to the household, or back to the donor | Direct payments; payment channels; a custodial balance in the database |
| 8 | The escrows of a layer are created in Batches, each all or nothing; layers run one after the other. A Batch holds at most 8 inner transactions, so a layer goes out in groups of 8 escrows (7 when the vault withdrawal is inside the Batch) | Each group is funded entirely or not at all; sequential layers keep the account sequence and the reserve check simple. (Corrected on 8 December 2026: this entry said "one Batch" per layer, "fully funded or not at all". With more than 8 households a layer can end partly funded; the escrows that were not created are recorded as failed) | One transaction per escrow; layers in parallel (possible later, not needed at this size) |
| 9 | Fallback when a Vault transaction is refused inside a Batch: withdraw first, then one Batch of escrows (`BATCH_MODE=auto`) | Devnet lacks `LendingProtocolV1_2`; found during verification, confirmed on Devnet | Waiting for the amendment |
| 10 | The encrypted secret is stored before the escrow is created; the database is a cache, the ledger is the truth | An escrow must never exist without its secret; after a crash the keeper settles every pending row from the ledger | Trusting the database state |
| 11 | The keeper releases the secret only if the wallet's credential is on the ledger, and anyone may cancel after expiry; refunds are re-deposited in the vault, one deposit per layer | Release needs no trust in the dashboard; expiry needs no trust in the operator | Release decided by a database flag |
| 12 | Expiry is stamped from the ledger clock at the moment each escrow is submitted | First Devnet run: creation took three minutes and every escrow expired 48 seconds early; the audit caught it | Expiry computed when the run starts |
| 13 | Safety under concurrency: one lock per account, one per layer, household rows locked, reserve checked before creating, one allocation pass per disaster and stage | Two disasters at once must read what a household holds once (see decision 122); a second run must not hand out more | Optimistic retries |

### Rules and donors

| # | Decision | Why | Instead of |
| --- | --- | --- | --- |
| 14 | All policy is in `rules.yaml`; its hash is written into every attestation | Donors agree on the rules before a disaster, and anyone can check which version was used | Policy in code |
| 15 | Three donor layers with different conditions (area, minimum tier, base grant, cap per household, spending window) | The brief asks for at least two donors with different conditions | A single rule set |
| 16 | Tiers at scores 40, 60 and 80; the grant depends on tier and household size, plus 20 % for a household already hit by an earlier disaster | Simple to explain and to recompute by hand | A continuous formula |
| 17 | Hazards are defined only in `rules.yaml`. Four at first (earthquake, flood, cyclone, heatwave); three since 10 December (typhoon, flood, heatwave), see decision 120 | Adding or removing a hazard is a change of rules, not of code | A hazard hard-coded |

### Oracle

| # | Decision | Why | Instead of |
| --- | --- | --- | --- |
| 18 | Three sources per hazard, one agent each, fused by weighted mean of the sources that agree | No single feed should be able to declare a disaster | One feed |
| 19 | A silent source abstains (never a zero); one source alone gives no score; an outlier beyond 30 points is set aside; two sources further apart than 30 give no score | A broken sensor must not lower a score and a lone alarm must not raise one | Plain average |
| 20 | The attestation is an `OracleSet` from an account whose master key is disabled and whose signer list is the three agents, quorum 2 | The ledger itself enforces "two of three"; not even the holder of the committee seed can attest | A signature checked only by our backend |
| 21 | Scores are stored times ten with `Scale` 1 | The node refuses an explicit scale of 0 | Whole numbers |
| 22 | The oracle is a small multi-agent system: signed INFORM, PROPOSE, ACCEPT, REJECT; each agent verifies signatures, recomputes the fusion, rebuilds the exact transaction and refuses a payout its own source does not support | The coordinator is not trusted; refusals are reasoned and logged | A script that asks three keys to sign |
| 23 | Round 1 is a broadcast: an agent refuses a proposal that omits a reading it heard | Found in review: a coordinator could raise a score by dropping the reading that disagreed | Trusting the proposal's own list |
| 24 | Only two signatures are submitted even when three agents accept | The fee is set for the quorum; a third signature made the node refuse the transaction | Raising the fee |
| 25 | We say plainly that this is threshold agreement that tolerates one faulty agent of three, not Byzantine consensus, and that the agents run in one process | Honest scope for a jury that knows multi-agent systems | Claiming consensus |
| 26 | The engine acts only on an attestation it re-reads from a validated ledger | Money follows the ledger, not an API call | Acting on the protocol's return value |

### Identity and fraud

| # | Decision | Why | Instead of |
| --- | --- | --- | --- |
| 27 | Identity result is an XRPL Credential accepted by the wallet; the ID check itself is a mock bridge | The ledger holds the result, the check stays off-chain; no personal data on-chain | A flag in the database |
| 28 | Only salted hashes are stored or put on-chain; the raw ID is never stored | Privacy | Storing identifiers |
| 29 | Fraud pre-check before any escrow (duplicate identity, shared wallet, address stacking, denylist); a hold needs a human decision | Cheap to stop before money is locked | Checking after payout only |
| 30 | After payout, a scan of ledger payments only raises a flag; freeze and clawback need the coordinator's confirmation and are limited to the amount traced | Found in review: a flag acted as a verdict, and an attacker could frame a wallet by sending it money | Automatic freeze |
| 31 | Small payments are ignored and shops can be allow-listed in the scan | Normal spending looks like fan-in | Flagging every shared recipient |

### Claiming with no network

| # | Decision | Why | Instead of |
| --- | --- | --- | --- |
| 32 | The survivor signs the credential acceptance offline with a Ticket reserved at enrolment | A Ticket has no expiry in ledger time, so the claim stays valid while it travels | A normal sequence number with `LastLedgerSequence` |
| 33 | The gateway submits the survivor's own transaction unchanged and never decides who is verified | A relay or gateway cannot claim for someone else | A gateway that signs on behalf of survivors |
| 34 | Enrolment (ID check) is required before any offline claim | Found in review: the offline path skipped the ID check | Trusting the envelope |
| 35 | Two-tier mesh: phones over Bluetooth Low Energy, fixed relay boxes (ESP32 with LoRa) as backbone; 180-byte frames, flooding, hop limit 8 | Phones alone cannot bridge the gap between groups of people; boxes are cheap and need no survivor hardware | Phones only; satellite |
| 36 | Claims are sealed for the gateway and receipts sealed back to the phone (X25519, HKDF, ChaCha20-Poly1305); receipts are signed and bound to the claim's nonce | Relays must not learn who claims, and must not be able to forge "you were paid" | Signed but readable packets |
| 37 | Replay guard is a nonce unique per household; a lost phone is revoked by deleting the credential on the ledger | A global nonce let anyone block another household's nonce; revocation must not depend on our database | A global nonce; a local block list |
| 38 | Both radios are simulated and the note says so | Nothing ran on a phone or an ESP32 | Claiming hardware support |

### Audit, dashboard, security

| # | Decision | Why | Instead of |
| --- | --- | --- | --- |
| 39 | `scripts/audit.py` checks everything from the ledger and the public rules alone, imports nothing from the application, and exits non-zero on findings | An auditor needs no access to the operator; it caught a real defect on Devnet | Trusting the dashboard's totals |
| 40 | The audit says "nothing to audit yet" instead of success when it finds no escrow, and reads the network from `.env` | It once printed success while looking at the wrong network | A green result with nothing checked |
| 41 | Dashboard: three roles, no login, bound to localhost, strict content security policy, Host allow-list, same-origin check on every change, demo routes off unless `DEMO_MODE=1` | A proof of concept must not be exposed; cross-site and DNS-rebinding attacks were found in review | Adding half an authentication system |
| 42 | An independent review by a second model, then a fix and a test for each of its eleven findings | A second pair of eyes on security | Self-review only |
| 43 | Setup scripts fail with one clear line (Python too old, Docker missing, database not ready, bootstrap not run) | Each of these happened on the first run on a Mac | Stack traces |

### Aid over time

| # | Decision | Why | Instead of |
| --- | --- | --- | --- |
| 44 | Aid in stages: a first payment from the instruments alone, later attestations when ground reports arrive | Instruments are fast, the ground truth is slow; people need money in the first hours | Waiting for all three sources |
| 45 | Aid already granted is never taken back by a later review | A household may have spent it; clawing back relief is harmful and complicated | Lowering grants when reports are lighter |
| 46 | Ground reports weigh 50 % in a review (instruments 30 % and 20 %) | What people see on the ground is the best late evidence | Keeping the first-hours weights |
| 47 | Stage 2 became a cycle: each batch of reports starts a review that ends in no change, top up, or hold for a human | Reports keep arriving; most batches should change nothing, and that must be visible | A single revision |
| 48 | A review with no change is still signed and put on the ledger | The audit can then replay the whole history, including the reviews that paid nothing | Recording only reviews that pay |
| 49 | Top up only when a zone crosses into a higher tier; each household gets the difference | Small movements of a score must not move money | Paying on every score change |
| 50 | Fixed rhythm (6 hours), closing date (14 days), at most 12 reviews, per-household cap, donor budget | Since reviews can only add, an attacker with exaggerated reports must hit a wall | A review per incoming report, without end |
| 51 | Hold when reports exceed the instruments by more than 30 points or a zone would climb two tiers at once; only a surprise upwards is held | That is the pattern of both a real second shock and of manipulation: a person should look | Setting such reports aside silently, or acting on them |
| 52 | A hold is lifted only by the coordinator's signature over those exact readings and that review; the approval goes into the attestation and the audit verifies it | An approval that cannot be replayed, and that anyone can check | A button that flips a flag |
| 53 | Even an approved review needs each signing agent's own source to support the payout | A person can accept a disagreement, not replace the instruments | Approval as an override |
| 54 | The engine does not take the review's word: it compares the new scores with the previous attestation and pays only where a tier rose | Same rule as everywhere: money follows what the ledger shows | Trusting the "top up" label |
| 55 | The record of each round (including holds, refusals and the coordinator's answers) is kept in the public message log without changing the database schema | An existing installation keeps working without a reset | A new table |

### When the rules stop: the hold council

Decisions 56, 60 and 61 were put to the project owner and chosen by them on 8 December 2026.
They replace decision 52. The others follow from those three.

| # | Decision | Why | Instead of |
| --- | --- | --- | --- |
| 56 | A hold is lifted by a council of five parties (the three donors, the municipality, the coordinator); three must sign | A hold delays aid to people who may need it, so no single party should be able to block it, and no single key should be able to release it. Any three signatures include at least one donor | One coordinator key (decision 52); 4 of 5 (two absent parties block aid); unanimity (one veto blocks aid); donors and coordinator only, 3 of 4 |
| 57 | The council is an XRPL account with a signer list and a disabled master key; a decision is a multisigned transaction from it, and a review cites that transaction | The ledger enforces the quorum, as it does for the oracle committee. Five signatures inside the attestation's memo would not fit in the 1 KB a memo may take | Signed messages carried in the attestation (the earlier design); a count checked only by our backend |
| 58 | Before anyone signs, each party's agent debates: a common brief, positions with reasons, a facilitator that proposes the outcome enough parties accept, and a second round on a compromise | The moment the rules stop is where views differ; a recorded debate makes each party's reason visible before the decision (the facilitation AI of Ikeda et al., 2025) | A silent vote; one agent that recommends for everyone |
| 59 | Three outcomes: approve in full, approve one tier now, set aside. "One tier now" attests the top of the next tier and leaves the rest to a later review | A debate needs something between yes and no to agree on; aid is never taken back, so a smaller step now is the cautious compromise | Approve or dismiss only |
| 60 | Two voices: a deterministic scripted one by default, real Claude calls when an Anthropic credential is set | The project runs and is tested with no key and no network; a key switches on real argument with no other change | A model only (demo fails without a key); scripted only |
| 61 | The debate is a recommendation; each party signs with its own key | The human stays in the loop, as in the paper, and a language model never holds a key that moves money | Agents signing for their party; agents signing unless the party objects in time |
| 62 | The facilitator's tally is code, a tie goes to the more cautious outcome, and a model's reply is accepted only if it is one of the outcomes on the table | A model may argue; it must not be able to count, invent an outcome or be talked into one | A model as facilitator and judge |
| 63 | The quorum must be more than half the council, and every outcome of one ballot uses the same sequence number | Two disjoint groups cannot decide opposite things, and the ledger can apply only one decision per hold | Trusting our database to prevent a second decision |
| 64 | The decision's memo carries the digest of the readings and the hash of the debate; decision transactions have no `LastLedgerSequence` | A decision cannot be reused for other readings or another review, the parties sign the debate they actually read, and people need hours, not seconds, to sign | A decision bound to the disaster only; a transaction that expires in a few ledgers |
| 65 | Each party's caution is one published number in `rules.yaml` (the widest gap between reports and instruments it accepts as it is), with its mandate in words | A party's standing position is policy, so it belongs with the rules and under their hash | Positions hidden in code or in a prompt |
| 66 | The debate, the ballot, each signature and the decision are stored in the same message log, in the upper half of the held review's block | Decision 55 still holds: no schema change | A new table |
| 67 | Among the outcomes enough parties can sign, the facilitator recommends the one most parties prefer, not the one most could tolerate | Found in the first live run with Claude (8 December 2026): four agents preferred to approve but politely said they could also sign "set aside", one preferred set aside only, and the facilitator recommended set aside. That is a veto by courtesy, against decision 56. The model is also now told to list only outcomes its party would really sign | Recommending the outcome with the widest acceptance |

### Ground reports from the field

| # | Decision | Why | Alternative set aside |
| --- | --- | --- | --- |
| 68 | A field agent has a page of its own, laid out for a phone (`/field`), separate from the coordinator's dashboard | The person who reports and the person who runs the programme are different roles, and the coordinator must not be the one who writes the evidence; a separate page also shows the role during the demo | A form inside the coordinator's dashboard; reports written by survivors from their own view (proposed to rt on 8 December 2026 and chosen by rt the same day) |
| 69 | Only agents listed in `rules.yaml` can report, and each report is a signed message over the disaster, the zone, the time and the hash of the text | Everything else that moves money here is signed and checkable; an unsigned text box would be the one unauthenticated input to the oracle. The list is under the rules hash, so who is accredited is published with the rules | Free text from anyone who opens the page; accreditation as an XRPL Credential issued by the programme (the right next step, not built: see "Still open") (chosen by rt, as 68) |
| 70 | The number of distinct agents a zone needs is a setting, `min_reporters`, at 1 for the demo | One person plays the field agent live, so one report must be able to open a review; production would ask for two or more, and the limits of the review cycle hold either way | Two agents hard-coded (chosen by rt, as 68) |
| 71 | A language model reads each report and gives the 0 to 100 estimate; a keyword scorer answers when there is no credential or the model fails | Reports are free text in several languages and a fixed form would lose what people actually see; the fallback keeps tests and a demo without a key working, as decision 60 did for the council | A form with fixed damage levels chosen by the agent (the agent would score itself); a model only |
| 72 | The scorer's scale is cut at the tier thresholds of `rules.yaml`, with a description of the damage in each band | A report's sub-score must mean the same as an instrument's, or weighing them together means nothing | A free 0 to 100 with no anchors |
| 73 | The model gets the hazard, the zone, the scale and the text. It does not get the author, the instruments' readings, households or amounts | It should judge the text, not agree with the sensors or with a trusted name; the comparison with the instruments is the review's job, in code | Giving it the instruments' scores "for context" |
| 74 | The report is evidence between tags, instructions inside it count against it, and the answer must fit a schema and the scale | A report is written by someone who gains if the score is high | Trusting accredited agents not to try |
| 75 | Per zone each agent counts once, with its latest usable report; the zone's reading is the mean over agents | An agent who writes ten times must not outweigh one who writes once, and an agent must be able to correct itself as the situation changes | The mean of all reports; the highest report |
| 76 | The reports agent signs, with its reading, how many reports it counted and their digest | The attestation's evidence hash then commits the ledger to the exact reports and scores, without putting any text on the ledger | The reading alone, with the reports only in our database |
| 77 | Reports live in a table of their own, `field_reports`, with the text, the signature and the scorer's whole answer | They are evidence that arrives outside the agents' protocol rounds, and the text must be kept to be audited. This is the first schema change since decision 55; `scripts/upgrade_db.py` adds the table to an existing database | Squeezing them into the protocol's message log |
| 78 | A report opens a review by itself when the fixed rhythm allows one within two minutes; otherwise it waits and the coordinator can open the review | The demo must show cause and effect, and the rhythm must not bend for it: a review that comes too soon is refused by the agents anyway | A review on every report regardless of rhythm; reviews only by hand |
| 79 | Reports counted in a review the council set aside no longer count | "Set aside" must mean something: without this the next review would be held again on the same reports | Counting them again at every review |
| 80 | The simulated batches stay, labelled as simulated, and do not mix with field reports in one reading | Tests and a fallback for the demo; mixing invented numbers with signed reports in one mean would blur what is real | Removing the buttons; averaging both |

### Still open

- Field agents' accreditation as a credential on the ledger, and signing on the agent's own
  phone. Today the list is in the rules and the server signs for the agent chosen on the page.
- Ground reports were run on a local standalone node on 8 December 2026: the ledger test
  (first payment, a report that changes nothing, one that tops up, one that is held and set
  aside) passes with the whole suite, and the dashboard was played by hand once (a report
  that topped up, then one that was held and debated). Not on public Devnet. The model
  scorer has not been called against the live API yet: those runs used the keyword scorer.
- Photos with a report, and the position of the phone, would be stronger evidence than text.

- Parallel creation across the three donor layers (today: one Batch per layer, layers in sequence).
- The 50 % weight of ground reports, the 30-point hold threshold and the two-tier rule are
  first values; they belong to the donors and should be calibrated on past disasters. The
  same goes for each council party's accepted gap.
- The hold council's ledger path (signer list, multisigned decision, review under it) passed
  its ledger test on a local node on 8 December 2026, with the scripted voice. The Claude
  voice has not been run for a hold on a ledger, and nothing of the council has run on Devnet.
- A council that never reaches three signatures leaves the hold in place until the disaster
  closes. Whether a hold should lapse or escalate after some time is not decided.
- The other two places where the rules stop still rest on the coordinator alone: releasing
  a household held by the fraud check, and the order of payment when a donor's pool falls
  short. The council could take both.
- Who the municipality's signer is when several municipalities are hit is not modelled:
  there is one municipality key.
- The review cycle, the offline claim, the fraud response and the dashboard have run on the
  local node only, not yet on Devnet.

## 8. Review of 8 December 2026: what was run, choices never logged, open questions

Everything built so far was run again and the code was read against this note. This section
is the result. It changes no behaviour; the two code changes of that day are a repair of the
demo script and two new tests.

### What was run, and where

On a local standalone node (xrpld 3.4.0-rc1, development amendments on, one ledger a second)
with Postgres 16:

| What | Result |
| --- | --- |
| Full suite on `main` | 144 passed, none skipped |
| Full suite with the hold council | 172 passed, none skipped. First run of the council's ledger test: signer list 3 of 5, two signatures decide nothing, the third puts the decision on the ledger, set aside and approve, replay refused, audit of the chain |
| `scripts/demo_flow.py`, first and second run on the same ledger | The second run failed: the household was already verified, the "must be refused" call paid it, and the script then stopped with an error before the expiry step. Repaired |
| A whole demo through the dashboard's routes (`tests/test_dashboard_ledger.py`, new) | Passed with the test rules and with the published `rules.yaml`: disaster, three views, wrong and right ID check, offline claim, ground reports, hold, three council signatures, top-up, fraud scan |
| `scripts/audit.py` after the test suite, on the same accounts | 300 findings, all true and all expected: see decision 118 |
| `scripts/audit.py` on fresh accounts that only saw the demo script twice and the dashboard run, under `rules.yaml` | 99 escrows checked, 5 attestations and reviews, 1 council decision (approve, signed by Municipality, NGO, Prefecture), no finding |

Not run: anything on public Devnet (not reachable from the machine used), the council's
Claude voice (no credential there), a real phone or radio.

### Corrections to earlier entries

- Decision 8 said one Batch per layer. It is one Batch per group of at most 8 escrows; the
  entry is corrected in place. The first line of "Still open" above repeats the old wording.
- Decision 41 says "three roles, no login". The survivor's ID check route is open in every
  mode, not only in demo mode: see decision 114.
- The README's security section lists "an unregistered delegate" among the refusals. True,
  and it is the only delegate case that can happen: see decision 112.

### Choices made in the code and never written down

Numbers start at 96: 56 to 67 are the hold council, 68 to 80 the field agent, 81 to 95 are
kept for the real agency data. "Why" is what the code or its comments show. Where they show
no reason, the entry says so instead of inventing one. Entries marked **to confirm** are
choices nobody was asked about; they also appear in the questions below.

| # | Decision | Why | Instead of |
| --- | --- | --- | --- |
| 96 | A household's cap per donor counts what is still locked for it and what was released by a grant whose spending window is still open. When the window has closed, the cap is free again (`app/disburse/engine.py`) | Comment in the code: overlapping disasters share one cap | A lifetime cap; a cap per disaster, which two disasters at once would double. Tightened on 10 December: the cap alone still let two overlapping disasters both pay in full, see decision 122 |
| 97 | **To confirm.** When a donor's share of the pool, or its XRP reserve, cannot fund every household, households are funded in registry order until it runs out. The others get nothing from that donor and the row is recorded as failed with the reason | No reason recorded. It is the simplest rule that is the same on every run | A smaller share for everyone; the highest tier or the priority categories first |
| 98 | Amounts are rounded down to the cent | A grant never exceeds what the rules give or the cap | Rounding to the nearest cent |
| 99 | One identity check releases every open escrow of the household at once | The household proves who it is once; there is no partial claim | One claim per donor |
| 100 | **To confirm.** A donor's `use` list (the NGO's "shelter, food") is written in the escrow's memo and nowhere else. Once released, the token can be spent on anything | No reason recorded. The ledger cannot restrict what a payment buys without a network of registered merchants | Payments accepted only by listed merchants |
| 101 | The keeper runs inside the dashboard process, every 3 seconds, and cancels an escrow 2 seconds of ledger time after its expiry | One process to start for a demo. No reason recorded for the margin beyond its comment ("seconds of ledger time to wait past CancelAfter") | A separate service |
| 102 | Each donor account is given XRP for 200 open escrows at set-up, and the engine checks the reserve before creating | Every open escrow locks XRP reserve of its owner; running out mid-disaster would leave households unfunded | Topping up during a disaster |
| 103 | An unknown area condition in a donor's rules denies, an unknown hazard level scores 0, and the rules are loaded with a parser that cannot run code | Deny by default: a typing error in the rules must not pay | Ignoring what is not understood |
| 104 | `demo_time_scale: true` is in the committed `rules.yaml`: the published rules are the demo's, with windows in seconds | One file, and its hash is the one on the ledger during the demo | A separate demo override, which would leave the hash unchanged between demo and production |
| 105 | **To confirm.** The agents' own thresholds are constants in the code, not in `rules.yaml`: trigger 40, outlier 30, dissent 30, score tolerance 0.01. So are the fraud pre-check's points (duplicate identity 100, denylist 100, shared wallet 60, address stacking 60); only its hold and reject limits are in the rules | No reason recorded. They are therefore not covered by the rules hash in each attestation | The same place as every other threshold (decision 14) |
| 106 | **To confirm.** The 20 % for a household already hit comes from a field of the registry, which this system never updates after it has paid a disaster | The registry is the authority on households (assumption 1) | Counting the disasters this system paid |
| 107 | One oracle object is rewritten by every attestation. The history of a disaster is the chain of transactions, not that object | An oracle object holds one state; each attestation's memo names the one before | One oracle object per disaster |
| 108 | An attestation carries at most 10 zones, and a zone code is written as a currency code | The ledger's limit on one oracle update; the price series is the only place for a number per zone | Several attestations per disaster |
| 109 | Zone codes are Japan's municipal codes (`JP-27-125` is Suminoe ward, Osaka; until 10 December the zones were in Ishikawa) | No reason recorded on `main`. | Zones of our own |
| 110 | Signing keys of the agents and of the council's parties are bare key pairs, not funded accounts | A signer on a signer list needs no account | One funded account per signer |
| 111 | A credential is valid 30 days, an enrolment for offline claims 30 days, an offline packet 7 days, 2,048 bytes and 32 frames at most | Constants in the code; "a packet may wander in the mesh for days, not for ever" | No limit |
| 112 | **To confirm.** A delegate (town hall, evacuation centre) carrying the proof for someone is designed but not connected: the credential type and the check exist, no code registers a delegate or assigns one to a household, so the box on the survivor's page can only be refused | No reason recorded; the refusal is tested, the success is not reachable | Finishing it, or removing the box |
| 113 | **To confirm.** When the coordinator confirms a collector, the households that forwarded their aid to it go on the denylist with it, and the pre-check rejects them at the next disaster. What is clawed back returns to the issuer, not to the donor's pool | Code: "put it and its sources on the denylist". A clawback destroys the tokens at the issuer by nature | Denying the collector only; issuing the amount again to the donor |
| 114 | The survivor's ID check on the dashboard is open in every mode, and the backend accepts the credential with the household's key | Part of "the backend holds every key" (section 6, point 1); the page is the survivor's phone in the demo | The route in demo mode only |
| 115 | The code refuses any network other than Devnet or a local node | Comment: it "must never be pointed at Mainnet or Testnet" | A free endpoint setting |
| 116 | One key in `.env` encrypts both the wallet seeds and the escrow secrets; the application's database role cannot change the schema; the container runs as a plain user on a read-only file system | Least privilege at each layer for a proof of concept | A key per purpose; a vault service |
| 117 | The browser walkthrough is a second implementation, in JavaScript, with its own copy of the rules. It does not show the review cycle or the council | One file that opens with no server. A test now fails if its copy of the rules differs from `rules.yaml` | Generating the page from the rules |
| 118 | Tests and demo do not share a ledger. The ledger tests use `tests/rules_fast.yaml` and create escrows that no attestation covers, so on the accounts they used the audit reports hundreds of true findings | Found on 8 December: 300 findings after one run of the suite | Tests that clean up after themselves, which a ledger does not allow |
| 119 | The demo script picks a household that has not passed the ID check yet | Found on 8 December: on a second run the script paid the household in its "must be refused" step and stopped with an error | Resetting the ledger before each rehearsal |

### Open questions for the project owner

None of these is decided, and none was decided here.

1. **Not enough money in a donor's pool** (decision 97). Registry order means the households
   registered last get nothing. Alternatives: the same reduced share for all, or priority
   categories and higher tiers first. The note already lists it among what the council could take.
2. **The delegate** (decision 112). Finish it (who registers a delegate, who assigns one to a
   household, what the delegate signs), or remove the box from the survivor's page before the demo.
3. **Households that forwarded to a collector** (decision 113). They are denied at the next
   disaster. Some will have been pressured into forwarding. Deny, review case by case, or only
   flag?
4. **Money clawed back** (decision 113). Today it disappears at the issuer. Should the donor
   get it back in its pool?
5. **What a donor's `use` means** (decision 100). A label today. Either say so on the donor's
   page, or restrict where the token can be spent.
6. **Thresholds outside the rules** (decision 105). Move the agents' and the pre-check's
   constants into `rules.yaml`, under its hash? This changes the hash of the rules.
7. **Repeat disasters** (decision 106). Should a household paid by this system count as
   "already hit" at the next disaster, without waiting for the registry?
8. **The walkthrough** (decision 117). It stops before the review cycle and the council, which
   are now a large part of the project. Extend it, or present those two on the dashboard only?
9. **Devnet.** The review cycle, the council, the offline claim, the fraud response and the
   dashboard have still not run there. The new dashboard test can do it in one command, but it
   must use accounts of its own (decision 118).
10. **What wellbian cannot give** (10 December). It has no seismic data and no city in Ishikawa,
    so the earthquake scenario could only be simulated. Decided the same day by the project
    owner: the project moves to a typhoon, a hazard and cities the provider covers (section 9).
11. **Free tier and licence.** The free values may be displayed but not presented as
    settlement-grade, and payouts here are a settlement. A real deployment needs the paid access,
    which is bought with XRP on Mainnet, where this code refuses to run.
12. **Flood.** Read since 11 December 2026 as the rain of one station-local day, in mm: the
    wetter of the day in progress (`todayAccumulated.precip` of `/api/v1/sub/live`) and the day
    before (`precipSum` of `/api/v1/sub/history`), confirmed by the airport station, whose record
    has no amount and only counts the reports that saw precipitation (`rain_reports` in
    `rules.yaml`). It is not the last 24 hours: the two days are never added, so a storm that
    straddles midnight is undercounted and no day is invented. The amount comes mostly from
    weather models. The free consensus gives only the rain now, and its licence forbids adding
    its answers up, so without a token the flood is not read. Both answers were read for Osaka
    on 11 December 2026, a dry day (2.7 mm the day before). Not yet seen with real rain: on that
    day wellbian's own verdict on rain was `single_source`, not `verified`, and rain today that
    is not `verified` is not read. Whether heavy rain in Osaka gets `verified` is not known.
13. **Continuous monitoring.** A person presses "Read the instruments now". Nothing watches the
    provider on its own.



## 9. Switch to the typhoon (10 December 2026)

The project owner moved the whole project to the Coastal storm track, played as a typhoon in
Japan. The earthquake is gone from the rules, the registry, the demo and the tests; nothing of
it is left dormant, so that the repository tells one story.

### What changed

| # | Decision | Why | Instead of |
| --- | --- | --- | --- |
| 120 | The scenario is a typhoon on Osaka Bay. Hazards in `rules.yaml`: typhoon (was "cyclone"), flood, heatwave. The earthquake entry and the code that only it used (levels with a fixed score) are removed | The track is a coastal storm, and the provider has wind for Osaka and Tokyo but no seismic data: the main scenario can now be read from real instruments | Keeping the earthquake as an option beside the typhoon, which would leave a hazard in the rules that no instrument can read and no part of the demo uses |
| 121 | Six wards: Konohana, Minato, Taisho, Suminoe and Nishiyodogawa (Osaka, on the bay, in the prefecture donor's area) and Koto (Tokyo Bay, outside it). Same 35 synthetic households, same split | The shore of Osaka Bay is where a typhoon's surge lands, and its station is Kansai International, on the bay. One ward outside the prefecture keeps the test of a donor's area | More cities of the catalogue (Nagoya, Fukuoka): one more line each in the rules and the registry, not needed for the demo |
| 122 | Two disasters that overlap are not two payments. A household reached by a second disaster while a grant from an earlier one is still running (locked, or paid with its spending window still open) is entitled to what the second disaster gives it, with the 20 % repeat top-up because it was hit twice, and receives that amount less what it already holds from the same donor. Never more than the donor's cap. A weaker second disaster adds nothing; a stronger one pays the difference | The track asks for duplicates across two overlapping disasters. Before, only the cap was shared (decision 96): a single person at tier 3 received 1,000 from the national layer for the typhoon and 1,000 again for the flood, twice in full under a cap of 2,000. It is the same rule as the top-up of a review, applied across disasters | The cap alone; or refusing any second payment, which would ignore a second disaster that is worse than the first |
| 123 | The 20 % repeat top-up also applies to a household that holds running aid from another disaster, without waiting for the registry | It was hit twice, and this system knows it. Answers part of open question 7 (decision 106) for disasters that overlap; for disasters far apart the registry still decides | The registry's field alone |
| 124 | The audit checks decision 122 from the ledger: across grants whose windows overlap and that name different disasters, one household never holds more than the largest grant the highest of their tiers allows | The audit cannot see the size of a household, so it checks the bound anyone can compute. It catches a second disaster paid in full on top of the first at the same tier | Trusting the engine |
| 125 | The duplicate-identity fixture is household 1 of Minato (Osaka) registered again in Koto (Tokyo): one person in two disaster areas. The pre-check already compared identities across the whole registry; the first registration stands | The other form of duplicate the track names | A duplicate in the same ward only |
| 126 | The simulation offers winds inside each class (29, 33, 38, 47, 54 m/s) and rains inside each band (200, 300, 450, 600 mm) | A level placed exactly on a tier's threshold falls on one side or the other with the simulated noise of each source | Levels on the thresholds |
| 127 | A database seeded for the earlier scenario is recreated, not migrated: bootstrap and `scripts/upgrade_db.py` stop with the command to run. The accounts in `.secrets` are kept | Its households sit in wards the registry no longer has, and its disasters name a hazard the rules no longer have. The database is a cache of the ledger plus the registry | A migration of test data |
| 128 | "Returns by itself" was wrong and is corrected everywhere. After `CancelAfter` an escrow can no longer be paid out, but it stays on the ledger until someone submits an `EscrowCancel`. Anyone may; the keeper does, within seconds, and the ledger refunds the donor and nobody else | The ledger enforces where the money can go, not that somebody closes the escrow | Leaving the claim in the demo script |

### What was run

On 10 December 2026, on a local standalone node (xrpld from the `rippleci/xrpld:develop` image,
one ledger a second) with Postgres 16: 

| What | Result |
| --- | --- |
| Full suite, ledger tests included | 244 passed, none skipped. New: a flood that follows a typhoon on one ward pays each household exactly the difference the rules give, never the two in full; the audit catches a second disaster paid in full; one person registered in two disaster areas is rejected; wards that share a city cost one call to the provider |
| The demo of `docs/DEMO_SCRIPT.md` through the dashboard's routes, on fresh accounts under `rules.yaml` | Typhoon on Konohana (47 m/s), Minato (38) and Suminoe (29) with a broken confirmation source: attested by two agents, 38 escrows for 15 households. Household 1 refused with a wrong id, then paid 1,500. Flood on Minato and Suminoe: 10 households already held aid, 8 received the difference (household 1: 150, 60 and 90), 2 nothing more, 22 escrows. Every unclaimed escrow cancelled after its expiry and returned to the vault: donors down by exactly the 1,500 released |
| `scripts/audit.py` on those accounts | 60 escrows checked, 2 attestations, no finding |
| The provider, from a browser | Consensus for the five Japanese cities and the station of each. Wind that day: 2.1 m/s in Osaka, 3.7 in Tokyo |

`scripts/demo_flow.py` in its new form (typhoon, claim, flood, expiry) also ran to its end, on
the accounts the test suite had used: the flood found 10 households already holding aid, 8
received the difference and 2 nothing more, and every unclaimed escrow of both disasters was
cancelled after its expiry and returned to the pool.

Not run with the typhoon scenario: anything on public Devnet. The Devnet runs of 7 December (the
13 checks and one full run of the demo script) exercised the same escrow, vault, Batch,
credential and expiry code, with the earthquake simulation that was the scenario then and
before decision 122. A typhoon attested from real readings has not been seen either: on
10 December the provider gave 2.1 m/s for Osaka and 3.7 m/s for Tokyo.

### Still open after the switch

- The five wards of Osaka share one instrument reading. A provider with a point per ward, or
  the tide gauges of the bay, would tell them apart before the ground reports do.
- The flood is read as the rain of one calendar day, not of the last 24 hours: wellbian's
  subscription serves daily totals, and hourly ones only as a separate product. The surge itself
  (sea level) is not a measure the provider has, and KWeather's rain gauges per ward cover Korea only.
- The walkthrough page plays one disaster at a time. The overlap rule is shown on the dashboard
  and by `scripts/demo_flow.py`, not there.
- Decision 122 looks at each donor separately. A household that holds aid from one donor only
  still gets the top-up from the others, since it was hit twice.

## 10. Two signals at the same moment, and the watch (10 December 2026)

The project owner asked one question: is there a typhoon now, at the moment the funds would be
unlocked, and not three hours ago. The answer was built the same day.

### What changed

| # | Decision | Why | Instead of |
| --- | --- | --- | --- |
| 129 | A typhoon is paid on two signals that must be true in the same reading. The primary agent reads the official bulletin of the country's agency: the wind the latest analysis gives the ward, from the typhoon's position and its two radii. The confirmation agent reads the wind wellbian measures now. Each agent signs only where its own source reaches the trigger (an existing rule of `agents.py`), so the two together are an AND enforced by the 2 of 3 signer list. Ground reports cannot replace either at the first attestation: they come later | Wind without a bulletin is a gale, and the fund is for typhoons. A bulletin without wind is a typhoon that has not arrived or has passed. Two unrelated sources, one that names the event and one that measures it, are also harder to fool than two products of one provider | The two wellbian products as the two instrument roles (decision 120): they are not independent, and neither says "typhoon" |
| 130 | The bulletin is turned into a wind at the ward: the maximum at the centre, 25 m/s at the edge of the storm area, 15 m/s at the edge of the gale area, linear in between, nothing outside. Just outside the storm area it stays under 25 whatever the rounding. On the scale of the rules 25 m/s is the trigger, so "inside the storm area" and "the bulletin's agent can sign" are the same thing. Where the area is not round, its narrow side is used (changed by decision 137) | The agency publishes a position and radii, not a wind per ward. This is an estimate of where the ward is in the typhoon, and it is named as such in the signed basis. The measurement is the other agent's job | A yes or no, which the fusion and the tiers could not use |
| 131 | The wind "now" is the provider's consensus held down to what the airport station recorded today: the lower of the two | The station record is a maximum over the day, so it cannot say "now" by itself; the consensus can, and the station keeps it honest against one named instrument | The station's maximum of the day as its own role, which could pay in the evening for the wind of the morning |
| 132 | Every source carries its time and an old one is not read: a bulletin older than `oracle.official.<country>.max_age_minutes` (200 for JMA, which issues an analysis every three hours and every hour near land), a consensus older than `oracle.instruments.max_age_minutes` (45), or a consensus with no time at all. Not read means the agent abstains, and one agent alone attests nothing. An agency that does not answer, or a bulletin that cannot be parsed, is an abstention too, never a zero and never a guess | The question is about now. A source that cannot show it is current cannot answer it | Trusting the latest answer whatever its age |
| 133 | The official source is one adapter per country: a function that returns `Bulletin`s (position, time, maximum wind, two radii), declared under `oracle.official` in the rules. A zone belongs to the country its code starts with. Only Japan is built and tested | The jury is international and typhoons do not stop at Japan. The next countries are the ones typhoons hit most: the Philippines (PAGASA), Taiwan (CWA), China (CMA), Vietnam, South Korea (KMA). Each needs its adapter and its wards, zones and a wellbian city; none of their feeds has been read | A JMA client wired into the agents |
| 134 | A watch (`app/oracle/watch.py`) reads both signals at a fixed interval when `WATCH_EVERY_SECONDS` is set, never faster than `oracle.watch.min_seconds` (60). It holds no key: with a positive reading it asks the committee, and the ordinary path follows. Only the wards where both signals reach the trigger are put to the committee. A ward already paid by a typhoon that still accepts reviews is not attested again; what follows for it is the review cycle | Nobody should have to press a button when a typhoon lands, and the same typhoon read ten minutes later must not be a second disaster. An agent refuses a whole attestation when its source does not support one ward of it, so the wards are filtered before | The button of the coordinator's page alone |
| 135 | The demo's typhoon is played through the watch: four readings (far away; inside the storm area but no wind yet; wind but a bulletin five hours old; landfall). Answers in the shape of the agency's and the provider's are served to the real clients through a local transport, so parsing, staleness, the two signals and everything after are the real code. The attestation is marked simulated, on the ledger too | There is no typhoon over Japan in December, and the three refusals are the point of the design: they are worth showing | Numbers injected straight into the agents, which is what the "Inject a simulated disaster" form still does for the flood and for the fault scenarios |
| 136 | The weights of the typhoon are unchanged (0.5 bulletin, 0.3 measured wind, 0.2 reports) | Changing them changes every score of the tests and of the walkthrough page, a day before the deadline. It is open below | Giving the measurement the larger weight |
| 137 | Where the storm area is not round, the rules choose the radius that places a ward: `oracle.official.<country>.asymmetric`, `mean` (the average of the short and the long side, chosen for Japan by the project owner on 10 December) or `narrow` (the short side in every direction, the first version) | Jebi showed the cost of the narrow side: at landfall its storm area reached 74 km on one side and 185 km on the other, Osaka was at 71 to 76 km, and one of the five wards of the bay missed the trigger by 0.4 point. The agency itself averages the radii when it sizes a cyclone | Applying the long radius in the half circle the agency names and the short one in the other: closer to the bulletin, and a larger change to make a day before the deadline. It is open below |
| 138 | The demo replays a real typhoon: Jebi, 4 September 2018 (`watch.replay_jebi`, button "Replay Typhoon Jebi (2018)"). The official signal is the agency's RSMC best track (cyclone 1821), served as it was known at each time: the latest analysis at or before the reading, nothing interpolated. The wind is the sustained wind of Kansai airport's reports, from the archive of the Iowa Environmental Mesonet, served in wellbian's shape with the reading's own time. The clock of each reading is the time of the report, so staleness is judged as it would have been. The attestation is marked simulated. The invented typhoon of decision 135 stays, for the bulletin that is too old | A jury believes a real day more than invented numbers, and wellbian's history only starts in late September 2026, so it has no typhoon on Osaka. The best track is the agency's analysis made after the season, not the bulletin of the day, and an airport report is not wellbian's consensus: both are said in the script and in `app/oracle/data/jebi_2018/README.md` | Keeping only the invented typhoon; or presenting the replay as what the live sources returned |
| 139 | One review may come ahead of the fixed rhythm (`oracle.review.early_rise`), asked by the watch when a later reading finds the typhoon stronger on wards it already pays. It is the first review of the disaster only, for a hazard with an official source, made from the two instruments with no ground report; it raises a ward by one tier at most (two tiers measured: one is given, at the top of that tier), it adds no ward, and it holds nothing for the council. A ward rises when the fused score of the two instruments reaches the higher tier and each instrument still stands at the trigger (`each_signal: trigger`, chosen by the project owner on 10 December; `tier` asks each instrument to reach the higher tier by itself). If nothing qualifies, nothing is signed and the exception is not used up. Each agent works out by itself, with its own clock and from the readings in the proposal, whether a review is this one, and takes the decision again before signing; two signatures of three as always. Every later review follows the rhythm | Jebi went from 29 to 41 m/s at Kansai airport in fifteen minutes, and the station went silent after that. With a rhythm of six hours the wards stayed at tier 1 for a tier 2 typhoon, and nobody is on the ground to send a report in the first hour. The rhythm exists against exaggerated ground reports, which a person writes; the bulletin and the measured wind are not written by a party to the payout. What remains is an instrument error or a compromised agent of ours, bounded by: once per disaster, one tier, the pair set aside when the two instruments are more than 30 points apart, the caps and the donors' budgets | Lifting the rhythm for every review asked by the watch (a faulty wind reading could then raise payments in bursts); asking each instrument to reach the higher tier by itself (in Jebi the bulletin's estimate stood at 59.5 to 60.7 for a tier at 60: four wards of five, decided by half a point of an estimate); two consecutive readings (the airport gave none after 13:30) |

### What was run

On 10 December 2026, on a fresh local standalone node with Postgres 16:

| What | Result |
| --- | --- |
| Full suite, ledger tests included | 256 passed, none skipped (255 in the full run and the watch's ledger test, corrected and run again by itself). New: the bulletin's wind by distance, the JMA adapter on the assumed shape, both signals needed, stale sources set aside, the watch's decision per ward, the played typhoon attested once on a real ledger and not again at the next reading |
| The demo of `docs/DEMO_SCRIPT.md` through the dashboard's routes, on fresh accounts under `rules.yaml` | "Play an approaching typhoon": three readings refused in 14 seconds (no typhoon; bulletin without wind; wind with a bulletin five hours old), the fourth attested by the bulletin's agent and the wind's agent 46 seconds after the button, scores 66.9 to 68.4 on the five wards of the bay (tier 2), nothing for Tokyo, 64 escrows for 25 households (44,437.50 locked). Household 1 refused with a wrong id, then paid 1,500. Flood on Minato and Suminoe: 10 households already held aid, 8 received the difference (household 1: 150, 60 and 90), 2 nothing more, 21 escrows. Every unclaimed escrow cancelled after its expiry: pools back to 99,250, 29,700 and 19,550, down by exactly the 1,500 released |
| `scripts/audit.py` on those accounts | 85 escrows checked, no finding |
| The same demo with the replay of Jebi (decisions 137 and 138), later the same day, on fresh accounts under `rules.yaml` | "Replay Typhoon Jebi (2018)": 09:00, 11:00, 12:00 and 13:00 in Osaka refused in 20 seconds (no typhoon twice; then inside the storm area with 19.5 and 23.7 m/s at the airport, under the 25 of the trigger); 13:15 (29.3 m/s, bulletin estimate 32.8 to 33.4 m/s) attested by the bulletin's agent and the wind's agent 48 seconds after the button, scores 56.2 to 57.0 on the five wards of the bay (tier 1), nothing in Tokyo; 50 escrows for 25 households, 24,640 locked, none from the NGO, which pays from tier 2. Household 1: wrong identity refused, right one releases 700. Flood on Minato and Suminoe: 28 escrows, 10 households already reached, all 10 receive the difference (household 1: 400, 160 and 540). All 76 unclaimed escrows expired and returned; pools back to 99,500, 29,800 and 20,000. `scripts/audit.py`: 78 escrows checked, no finding. Full suite afterwards on a fresh node: 259 passed, none skipped |
| The replay again with the early review (decision 139), on fresh accounts under `rules.yaml` | 13:15: first attestation, tier 1, 50 escrows (24,640), 48 seconds after the button. 13:30 (41.2 m/s): the watch asks for a review, proposed 28 seconds after the first attestation, ahead of the rhythm (30 seconds in demo time, so on a slower machine it can fall just after it and be an ordinary review with the same result); AgentA and AgentB sign, scores 65.7 to 66.4 on the five wards (tier 2), 64 more escrows of which 14 from the NGO (7,477.50), 114 escrows and 44,437.50 in all for 25 households. Household 1: five grants, 1,500 released. Flood: 21 escrows, 10 households already reached, 8 receive the difference and 2 nothing (household 1: 150, 60 and 90). All 130 unclaimed escrows expired and returned; pools back to 99,250, 29,700 and 19,550. `scripts/audit.py`: 135 escrows checked, no finding. Full suite afterwards on a fresh node: 261 of 262 passed; the one failure was the watch stopping its whole reading on an older disaster whose attestation could not be read, corrected (that disaster is noted and skipped), and that test and a new one for the case pass: 263 tests |

Not run: "Read both sources now" against the real services (neither can be reached from the
machine used), anything on public Devnet with this scenario, and the watch's own loop over a
long period (its single reading is what the tests and the demo exercise).

### What was verified, and what was not

- JMA's list of active typhoons (`/bosai/typhoon/data/targetTc.json`) was read for real on
  10 December 2026: empty, as expected in December. So "no typhoon reads as zero" is a real answer.
- The detail of an active typhoon (`specifications.json`) could not be read: there was none, and
  the agency keeps no file of a past typhoon. The format was checked the same day against the
  code of the agency's own typhoon page, which loads that file. Confirmed: a list of blocks,
  `name.en`, `validtime.JST`, `position.deg`, `maximumWind.sustained["m/s"]`, `stormWarning` and
  `galeWarning` with `range.km`. One difference was found and corrected: the page takes the
  current state as the block whose `advancedHours` is 0, not a block labelled "Analysis", and
  the first version of the parser would have read nothing, or the one-hour estimate, on that
  shape. `official._jma_bulletin` now follows the page's rule and reads a Japan time given with
  no offset. **It has still never parsed a real bulletin**: the order of `position.deg` and the
  exact form of the times will only be certain with a typhoon in progress.
- The adapter was run for real from the owner's machine on 10 December 2026: HTTP 200, an empty
  list (last modified 12 November), no bulletin in force, so nothing can be paid for a typhoon.
- wellbian was read for real on a calm day (section 9). Its consensus carries `asOf`; the metered
  answer (`/api/v1/agent/oracle`) was not seen with a time, and without one it is not read for a
  typhoon.
- From the machine where this was developed the agency's site and wellbian cannot be reached, so
  the button "Read both sources now" has not been pressed against the real services.

### Still open

- Decision 137 averages the two radii in every direction. The agency also says on which side the
  long radius lies; using it would place a ward better.
- Decision 139: the audit reads the ledger only. It accepts a review ahead of the rhythm when it
  is the first of a typhoon and raises by one tier at most; that it was made from the two
  instruments alone is what the agents checked, and is not written in the attestation. Between
  13:15 and 13:30 in the replay the bulletin is the same analysis: only the wind rose.
- The estimate of decision 130 is linear and symmetric. A real typhoon is neither: the right
  side is stronger. The fusion sets a pair of readings aside when they are more than 30 points
  apart, so a ward where the estimate and the measurement differ that much is not attested.
- Weights (decision 136): the measured wind arguably deserves more than the estimate.
- The five wards of Osaka share one measured wind; the bulletin tells them apart by a few
  kilometres only.
- The watch's memory of its last readings is in the process, for the dashboard. What matters
  (the attestation, the escrows) is on the ledger and in the database.
- One reading costs six calls to wellbian for the two cities; the free tier allows 120 an
  hour, so the watch should not run faster than every five minutes without a key.

## 11. An open pool: gifts from private people, at any time (10 December 2026)

The project owner asked that private people (a philanthropist, anyone) can take part in the pool
beside the three donors, and that anyone, a donor or a private person, can add money at any time,
also days or months after a disaster, having seen the damage in a ward.

### What was there before

- Three fixed donor layers, funded once by `scripts/bootstrap.py`. The vault is public, so
  anyone could deposit into it, but the engine spends only the shares of the three layer
  accounts: a stranger's deposit would have reached nobody.
- A donor could add funds in fact, not by design: the keeper re-deposits whatever sits loose on
  a layer account, but only for accounts that had already funded an escrow, with no button and
  no record.
- A disaster was paid once. Nothing could be given for it afterwards.

### What changed

| # | Decision | Why | Instead of |
| --- | --- | --- | --- |
| 140 | A fourth layer, COMMUNITY, with its own account. A gift is an ordinary Payment of RLUSD to that account, from any wallet, with no agreement of the operator. The keeper reads the account's transactions, records each gift once (table `gifts`, a cache of the ledger) and deposits it in the same vault | A private person has no rules of their own to publish, so they are not a layer each; one shared layer keeps "a layer pays only from its own share" true. A plain payment is the lowest barrier there is | Letting anyone deposit in the vault directly (their shares would be theirs alone, and unspendable by the engine); one layer per giver |
| 141 | The memo of a gift may name a disaster, and one ward of it: `{"p":"gift","d":…,"z":…,"n":…}`. Such a gift is shared at once among the active households of the wards that disaster paid (tier 1 or more), or of the one ward, however long ago. Each share is an escrow like any other: same identity check, a spending window of its own (`community.window`), and a memo that cites the gift's transaction | This is the gift made after seeing the damage. The trace is whole on the ledger: payment, deposit, escrow citing the payment, claim | Keeping a late gift for the next disaster |
| 142 | A gift that names nothing, or a disaster the programme never paid, is an open gift: it waits in the community layer and is shared at the first payment of the next disaster, among all the wards it pays | The giver's money should reach people, and the next disaster is where the need is | Refusing or returning it |
| 143 | The split: in proportion to the household factor (size) times the tier multiplier of the ward, both from the rules. At most `community.household_cap` (400 RLUSD) of gifts per household and per disaster; a household at its cap leaves its part to the others; what cannot be shared stays as an open gift. No share below `community.min_share` (0.5), since every escrow locks XRP reserve. Rounded down to the cent. Chosen by default, shown to the project owner, not yet confirmed by them | The same two public factors as the grants, so anyone can recompute a share. A cap keeps one large gift from making one ward's households rich while the rest waits | Equal shares; no cap |
| 144 | An unclaimed share returns, at expiry, to the community layer and becomes an open gift. It does not go back to the giver. Chosen by default, shown to the project owner, not yet confirmed by them | The ledger refunds the escrow's owner, which is the community account; sending it on to the giver would be a direct payment out of a layer, which the audit forbids for good reason. The giver gave to relief, not to one household | Refunding the giver |
| 145 | Gifts change nothing in what the rules give: the community layer is left out when the engine counts what a household already holds from overlapping disasters | A household must not lose part of its grant, or gain a repeat top-up, because a stranger was generous | Counting gifts as aid already held |
| 146 | A donor adds funds to its layer at any time by sending RLUSD to its layer account; the keeper now deposits it for every layer of the rules, also one that never paid. The donor's page has a button for the demo, where the issuer stands for the donor's bank | The first funding was the only one | Running bootstrap again |
| 147 | The audit has a check G for the community layer, from the ledger alone: never more locked than was given (money that came back may be shared again); each escrow is for a ward an attested disaster paid, at the tier its score gives; an escrow citing a gift goes where the gift said, and the escrows of one gift never pass it; one household never holds more than the cap for one disaster; and check E applies (no token leaves by another road). The addresses file gains a `community` entry: run `scripts/audit.py --export` again | An open pool must be as checkable as the rest | Trusting the gifts table |
| 148 | The demo's giver is one wallet, `Philanthropist`, that first receives the test RLUSD it gives. The name a giver shows is their own choice, goes in the public memo, and is cut to 40 plain characters | A jury cannot bring a wallet with a trust line to our test token. A name on a public ledger is personal data only if the giver puts it there | A wallet per visitor |

### What was run

- 10 December 2026, with Postgres 16 and a stand-in for the ledger: the split, the cap across
  gifts, open and misaddressed gifts, a share that came back, the routes and their validation,
  the pages, the audit's check G with each violation (`tests/test_gifts.py`,
  `tests/test_gifts_db.py`).
- 10 December 2026, on Devnet, from the owner's machine, with `rules.yaml` (the windows of
  `tests/rules_fast.yaml`, 20 to 40 s, are too short there: a Batch took about a minute to be
  validated and its escrows arrived already expired). `tests/test_gifts_ledger.py`: a gift of 300
  for one ward of a test disaster was paid, deposited in the vault and shared as 5 escrows
  (299.98; 0.02 of rounding stayed in the pool); a second reading of the ledger shared nothing
  twice; one household claimed 42.85; the keeper cancelled the four other escrows at expiry and
  257.13 went back to the community layer's share of the vault, nothing loose on any account;
  250 added to the NGO layer joined the vault. The test of the return was run by hand with the
  keeper, since it waits 180 s and the window is 420 s.
- The audit on that run: no finding of check G or E. It did report check D on every escrow of
  the run, the community's and the three donors' alike: the expiry is stamped when the Batch is
  built, Devnet validated it 49 to 69 s later, and the audit allows 30 s. This predates the
  gifts and is open below. Check A was expected: the test cites a made-up attestation.
- Not run on a ledger: an open gift shared at the next disaster, the page `/give` and the
  button of the donor's page (their routes are tested without a ledger), the local node.

### To do on an existing set-up

`python scripts/upgrade_db.py` (adds the gifts table), `python scripts/bootstrap.py` (creates the
two accounts), `python scripts/audit.py --export`. `rules.yaml` gained the `community` section, so
its hash changed: attestations made before are under the earlier version of the rules.

### Still open

- Decisions 143 and 144 are defaults awaiting the project owner's word.
- On Devnet the audit's check D fires when a Batch takes more than 30 s to be validated
  (`WINDOW_SLACK`): the window a household gets is then shorter than published by that delay.
  Either the slack follows the network, or the expiry is stamped with a margin.
- A gift is shared among households of the registry as it is on the day of the gift.
- If the process stops while a gift is being shared, the gift stays marked as being shared; its
  money is safe in the pool and goes out as an open gift at the next disaster.
- The community layer needs XRP reserve for its escrows like any layer (200 at bootstrap).

## 12. The need committee (10 December 2026)

The project owner asked that a household's need be judged from its real situation and not from
a one-word category, and that the judgement be one that can be read and defended afterwards.

### What changed

| # | Decision | Why | Instead of |
| --- | --- | --- | --- |
| 149 | Each household has a paragraph that describes its situation in plain words (`households.situation`), in place of the one-word category, which is removed. The paragraph is kept in the database only: it is personal data and never goes on the ledger | "Elderly" or "disabled" says little: a widow of 81 alone on a fourth floor without a lift and a man of 79 with a home helper and neighbours who hold a key were the same category | Keeping the category; more categories |
| 150 | A committee of agents discusses each paragraph (`app/needs/committee.py`, members published under `needs.committee` in the rules): three specialists, health, isolation and access, each propose an adjustment for their own subject; a contradictor reads each adjustment against the paragraph and can only bring a figure closer to zero, never raise a score; a contested specialist answers and the contradictor accepts or not. Every argument must quote the paragraph word for word. Plain code, not an agent, strikes a quote that is not in the paragraph (at least 12 characters, case and spacing aside), counts an adjustment left with no quote as nothing, and settles: where the two do not agree, the middle of their last two figures | A score that changes what a household is paid must rest on words anyone can check in the paragraph, and somebody has to argue the other side. The agents hold no key and count nothing, so a voice that invents a fact or a figure gains nothing | One agent that scores alone; a model's free judgement; a human committee for 35 invented households |
| 151 | The agents move the score inside a band: at most 10 points for one agent (`needs.per_agent`) and at most 20 points either side of the rules' baseline for the result (`needs.band`). The baseline comes from the registry's variables alone (40, plus 5 for a person living alone, 5 for four members or more, 5 for an earlier disaster). The rules engine enforces the band again when it computes the grant (`rules.engine.need_score`), whatever score the database holds | The discussion refines the rules, it does not replace them: two households with the same variables can end at most 40 points apart, and a wrong or tampered score cannot leave the band in the code that pays | Trusting the stored score; a free score from 0 to 100 |
| 152 | The need score multiplies the grant of every layer: by 1.1 from a score of 50 and by 1.25 from 60 (`needs.factor`, the highest step reached). The NGO layer pays a household from a score of 55 (`donors.NGO.who.min_need`), where it used to pay named categories. Values confirmed by the project owner on 10 December 2026 | A published table of steps, so anyone can recompute an amount from the score in the escrow's memo. The NGO's money is for the households that need it most, and that is now what the score says | A continuous formula; the categories |
| 153 | Only hashes go on the ledger. When the committee has sat, one transaction of the programme account anchors the digest of the assessments (for a single household: the salted household hash, its score and the hash of its discussion). The memo of every escrow carries the score its amount was computed with (`n`) and the hash of the discussion that set it (`na`). The audit checks the amount against `n` and the NGO's floor | Anyone shown a discussion can check that it is the one a payment refers to and that it existed before the disaster; nobody learns anything about a household from the ledger | The paragraph or the discussion on the ledger; nothing on the ledger |
| 154 | Two voices speak for the agents. The scripted voice reads the paragraph with a published list of phrases and gives the same result on every run: it is the default for the demo's figures (`NEEDS_VOICE=scripted`). The model voice has each agent played by Claude; an answer that is refused, late or malformed makes that agent fall back to the scripted voice, and the record says which voice spoke. The project owner decided on 10 December 2026 to show two or three households discussed by Claude in the demo and keep the others scripted. With the model voice the paragraph is sent to the model's API | Figures quoted in a demo must be reproducible, and a model's answer varies from one call to the next and costs money; a few households discussed by Claude show what the richer voice gives. Sending the paragraph out is acceptable here because every household is invented; a real programme would use a model it hosts or has a data agreement for | The model for all 35 households; no model at all |

### What was run

On 10 December 2026:

| What | Result |
| --- | --- |
| Bootstrap on a fresh local standalone node with Postgres 16, `NEEDS_VOICE=scripted` | The committee discussed the 35 households and anchored the hashes in one transaction. Scripted scores: 63 for household 1, 65 for household 6, 58 for household 8; 11 of the 25 households of the bay reach 55 |
| The demo of `docs/DEMO_SCRIPT.md` through the dashboard's routes, on those accounts under `rules.yaml` | "Replay Typhoon Jebi (2018)": 09:00, 11:00, 12:00 and 13:00 in Osaka refused (13.9, 19.5 and 23.7 m/s at the airport for the last three). 13:15 (29.3 m/s): attested by AgentA and AgentB 26 seconds after the button, scores 56.2 to 57.0 on the five wards (tier 1), nothing in Tokyo, 50 escrows for 25 households, 27,347.25 locked, from the state and the prefecture. 13:30 (41.2 m/s): review proposed 27 seconds after the first attestation, ahead of the rhythm, scores 65.7 to 66.4 (tier 2), 61 more escrows of which 11 from the NGO (6,382.50), 111 escrows and 47,053.37 in all for 25 households. Household 1: five grants, wrong identity refused, right one releases the five, 1,875. Fraud queue: 31 rejected, 32 to 35 on hold, no escrow for any of them. Flood on Minato (300 mm, score 66, tier 2) and Suminoe (450 mm, score 84, tier 3): 19 escrows (4,618), 10 households already reached, 8 receive the difference and 2 nothing (household 1: 187.50, 75 and 37.50). All 125 unclaimed escrows expired and returned; pools back to 99,062.50, 29,625 and 19,437.50, down by exactly the 1,875 released; community layer empty |
| `scripts/audit.py` on those accounts | 130 escrows checked, 3 attestations and reviews, no finding |
| Full suite on a fresh local node, ledger tests included | 326 tests. All at once: 312 passed, 9 failed, 5 errors, none skipped, and every failure comes from `tests/test_gifts_db.py` sharing the database with the ledger tests. That file passed when it was run by itself (section 11); here 6 of its 7 tests fail once the ledger tests that run before it have left their disasters, and what it writes breaks later tests: a gift recorded with a ledger index in milliseconds, which the node refuses when `tests/test_gifts_ledger.py` reads the gifts after it (5 errors), and escrows with no ledger behind them, which the claims of `tests/test_identity_ledger.py` (2) and `tests/test_ledger_flow.py` (1) cannot open. On another fresh node without that file: 319 passed, none failed, none skipped, `tests/test_gifts_ledger.py` (5 tests, its first run on the local node) and `tests/test_kyc.py` included. Not corrected here: the tests of the gifts need a database of their own or a clean-up |
| The committee through Claude, on Devnet, from the owner's machine | Household 8 (`scripts/assess.py --household 8 --voice model`, model `claude-opus-5-5`): Health +4, Isolation 0, Access +2 brought to +1 by the contradictor, score 50 where the scripted voice gives 58; no agent fell back; anchored in transaction 96E4BCD99D67ED073E7206BB381F8A5E6273F25C66B2615EEC56180942AD9E7A. Household 6 had been discussed the same way earlier that day: score 55.5 where the scripted voice gives 65, transaction B54FDBFC62A7E47BD1F14437DF22704316A04008E030D88C9865D791F5D5F2A4. The 35 scripted assessments were anchored on Devnet in transaction 264CC481923995B1C732C5312890FFBF181BE045C9CB4EF031BA0D2E5C4099D0 |

Not run: the demo with the Claude voice (the figures above are the scripted ones, so on a set-up
where households 6 and 8 were discussed by Claude their amounts differ: at 55.5 household 6 is
paid at 1.1 and not 1.25, and at 50 household 8 is no longer paid by the NGO); a disaster paid on
Devnet since the committee exists; the audit on Devnet with the need scores.

## 13. The need score follows from published conditions (11 December 2026)

The jury's remark, reported by the project owner on 11 December 2026: with the need committee,
agents still took part of the decision, inside rules and a band, and that part was not
transparent. What the jury wants is that when given conditions are met, they amount to a given
result for that person. The project owner chose to let the conditions set the score and to keep
the agents only as a check, and decided that no person has to confirm a score: if the
conditions are met, that is enough. This section replaces decisions 150, 151, 153 and 154;
149 (a paragraph per household) and 152 (the steps and the NGO's floor) stand.

### What changed

| # | Decision | Why | Instead of |
| --- | --- | --- | --- |
| 155 | The registry records, for each household, which conditions of a published list apply to it (`households.conditions`). The list is in `rules.yaml` under `needs.conditions`: 29 conditions on health, isolation and access, each with a fixed number of points, some negative (family nearby, regular visits, a building made for disasters, savings or insurance) | A condition is a fact someone can check at the door, and its weight is public before any disaster | Agents reading a paragraph and proposing figures |
| 156 | The need score is the baseline (40, plus 5 for a person living alone, 5 for four members or more, 5 for an earlier disaster) plus the points of the recorded conditions, held between 0 and 100 (`rules.engine.need_breakdown`). No band, no negotiation, no stored score: the engine recomputes it from the record each time it computes a grant | Two households with the same record have the same score, and anyone can redo the sum. This is what the jury asked for | A score settled by discussion inside a band of 20 points |
| 157 | The agents no longer set or move anything. For each household they compare the record with the paragraph (`app/needs/check.py`): one agent on health, one on isolation, one on access say for every condition of their subject whether the paragraph shows it and quote its words; a contradictor looks for words that take a condition back. Plain code strikes a quote that is not in the paragraph and lists each condition as supported, unsupported (recorded, not shown) or unrecorded (shown, not recorded). The scripted voice remains the default for the demo and the model voice falls back to it | Reading free text is what agents are good at, and a registry has mistakes in it. Kept where it cannot hurt: an agent that reads badly produces a wrong flag, never a wrong amount | Removing the agents; letting a flag change the score |
| 158 | A mismatch is a flag for whoever keeps the registry, shown on the dashboard, and changes no amount. No person confirms a score before payment. Decided by the project owner on 11 December 2026 | Aid must not wait for a review, and the conditions are the decision | A human confirmation of each score; a hold on flagged households |
| 159 | The memo of every escrow carries the score (`n`) and the codes of the conditions it was computed with (`nc`), and the hash of the household's record check when there is one (`na`). The audit recomputes the score from the codes and the published points, and checks the amount and the NGO's floor against it. When records have been checked, one transaction of the programme account anchors the digest of the checks | The step from conditions to amount can be checked from the ledger and `rules.yaml` alone. A condition code says little about a person next to a salted household hash, but it is more than a bare score: see below | Only the hash of a discussion on the ledger |
| 160 | Two records of the synthetic registry are wrong on purpose, so the check has something to find: household 10 has a chronic condition its paragraph does not show, household 15 lacks the fragile income its paragraph shows | A check that never flags anything proves nothing in a demo | A registry where every record matches |

Open point for a real deployment: the condition codes in an escrow's memo are public, next to
a salted household hash and a wallet address. Someone who knows which wallet belongs to a
household learns its recorded conditions, health included. The demo keeps the codes on the
ledger because the jury asked for the conditions to be visible; a real programme would more
likely publish a hash of the list and show the list to the household and to auditors only.

### To do on an existing set-up

`scripts/upgrade_db.py` adds `households.conditions` and the `need_checks` table, fills the
conditions of the synthetic households, and drops the committee's table and scores.
`scripts/assess.py --all` then checks every record. Escrows created before this change carry
a score with no condition codes; the audit checks their amount against the score as before
and has no conditions to recompute it from.

### What was run

On 11 December 2026:

| What | Result |
| --- | --- |
| Tests that need no ledger, on a Postgres of their own | 295 passed, none failed, none skipped, `tests/test_gifts_db.py` (7 tests) included |
| The pages `/needs` and `/needs/6`, `/needs/10`, `/needs/15` | They render: the score line by line with the points of each condition, the codes on record, the check with the words quoted, the findings. Household 6: 69, grant x1.25, reaches the NGO layer. Household 8: 47, with two conditions that take points off |
| Bootstrap on a fresh local standalone node with Postgres 16, from a fresh clone of the commit, `NEEDS_VOICE=scripted` | The 35 records were checked and the hashes anchored in one transaction. Two records flagged, the two that are wrong on purpose: household 10 (`chronic_condition` unsupported) and household 15 (`low_income` unrecorded). Scores: 55 for household 1, 69 for household 6, 47 for household 8; 12 of the 25 households of the bay reach 55 |
| The demo of `docs/DEMO_SCRIPT.md` through the dashboard's routes, on those accounts under `rules.yaml` | "Replay Typhoon Jebi (2018)": the first four readings refused. 13:15 (29.3 m/s): attested by AgentA and AgentB, escrows there 27 seconds after the button, scores 56.2 to 57.0 on the five wards (tier 1), nothing in Tokyo, 50 escrows for 25 households, 27,200.25 locked, from the state and the prefecture. 13:30 (41.2 m/s): early review, scores 65.7 to 66.4 (tier 2), 62 more escrows of which 12 from the NGO (7,020.00), 112 escrows and 47,820.37 in all for 25 households. Household 1: five grants, wrong identity refused, right one releases the five, 1,650. Fraud queue: 31 rejected, 32 to 35 on hold, no escrow for any of them. Flood on Minato (300 mm, score 65.5, tier 2) and Suminoe (450 mm, score 84.4, tier 3): 18 escrows (4,480.00), 10 households already reached, 8 receive the difference and 2 nothing (household 1: 165, 66 and 99). All 125 unclaimed escrows expired and returned; pools back to 99,175, 29,670 and 19,505, down by exactly the 1,650 released; community layer empty |
| `scripts/audit.py` on those accounts | 130 escrows checked, 3 attestations and reviews, no finding. The audit recomputed each score from the condition codes in the memo |
| Full suite on a fresh local node, ledger tests included | 334 tests, all at once: 327 passed, none failed, 7 skipped. The 7 are `tests/test_gifts_db.py`: since commit a0800ac it leaves itself out of a database that mirrors a real ledger, so it no longer disturbs the ledger tests and there was no need to run the suite a second time without it. A first run on a node published on another port had one failure, `tests/test_oracle_ledger.py::test_review_cycle_no_change_hold_council_decision_and_top_up`, because that test's audit reads the local node at its default address `127.0.0.1:5005`; on a fresh node at that address it passes |
| The owner's database of the Devnet demo accounts | `households` and `need_assessments` dumped first, outside the repository. `scripts/upgrade_db.py` applied: conditions filled, `need_checks` created, the committee's table and scores dropped. `scripts/assess.py --all --no-ledger` with the scripted voice: 35 records checked, households 10 and 15 flagged. The checks were stored without an anchor at first. On 11 December 2026, with the owner's word, `scripts/assess.py --all` with the scripted voice checked the 35 records again (2 flagged) and anchored their hashes on Devnet in one transaction from the Programme account, validated with `tesSUCCESS`: 43F8450BA751D7BA189D49FE41E075E85AEAA3FE173192FEC4426EEAC0F305D9 |

Not run: a
disaster paid on Devnet since the score follows from the conditions; the audit on Devnet with
the condition codes; the record check through Claude (the scripted voice checked every record
above).

## 14. Faster escrow creation (11 December 2026)

On Devnet a layer created 8 escrows per pair of awaited transactions (withdrawal, then Batch),
and the three layers ran one after the other: 38 escrows took three minutes on 7 December, and
the time grew in proportion to the number of households.

| # | Decision | Why | Instead of |
| --- | --- | --- | --- |
| 161 | The donor layers create their escrows at the same time, one thread per layer (`LAYERS_PARALLEL`, on by default; `0` puts them back one after the other). Replaces the second half of decision 8 | They are separate accounts with their own sequence numbers and their own shares of the vault; each holds its own lock and writes only its own rows | Layers in sequence |
| 162 | In escrows mode a layer may send several Batches before waiting (`BATCH_WAVE`, 1 by default, 8 at most): one withdrawal for the wave, awaited, then the Batches with consecutive sequence numbers, then one wait for all of them. Off by default until it has run on a ledger | A node queues about ten transactions per account, so 8 Batches is 64 escrows per wave instead of 8 | Tickets, which do not keep the order of the withdrawal and the Batches and cost a transaction and a reserve each |
| 163 | A Batch of a wave that did not enter a ledger before its `LastLedgerSequence` is tried once more in the next wave; a Batch that entered a ledger and created nothing is failed, as before. Every transaction sent is followed by its hash until one or the other is certain, also when the node did not answer | After a Batch that does not apply, the sequences of those behind it no longer follow on, so they expire; once expired they can never apply, so a second attempt cannot create an escrow twice | Failing every escrow behind a refused Batch |
| 164 | What a wave withdrew and did not lock is re-deposited before the next wave. The money is loose for the time of a wave (two waits) and not of one ledger | One withdrawal per wave halves the transactions and removes any dependence on a withdrawal that is not validated yet | A withdrawal per Batch, sent ahead of it without waiting |

### What was run

`tests/test_batch_wave.py`, 12 tests with a stand-in for the ledger: groups, one wave, several
waves, a Batch that does not apply in the middle of a wave, a Batch the node will not take, a
refused withdrawal, the layers at the same time, the summary. They pass. Signing an autofilled
Batch with a sequence chosen by hand was checked against xrpl-py 5.2.1, with no node.

On public Devnet the same day, by the project owner: `BATCH_WAVE=8 sh scripts/devnet_check.sh`,
13 checks passed with throwaway wallets. Both Batches of that script went through the wave
path: one of two escrows that applied, and one with an impossible escrow, which created
nothing and left the pool whole (500 in the vault, none loose).

Then `scripts/wave_check.py` on public Devnet, by the project owner, throwaway wallets, all 9
checks passed:

| Step | Result |
| --- | --- |
| One Batch at a time, 16 escrows | 94 s, 5.9 s per escrow (about 23 s for each awaited transaction that day) |
| One wave, 20 escrows in three Batches | 62 s, 3.1 s per escrow; three Batches, 20 distinct sequences, each escrow with the destination and condition asked for; 930 in the vault, none loose |
| A wave whose middle Batch cannot apply | Its 8 escrows not created, the 12 others created, none twice, the pool whole (907 in the vault, none loose). 160 s: the Batch behind the refused one expired and went again in a second wave |
| Two layers at the same time, 16 escrows each | 43 s for 32 escrows, 1.3 s per escrow; both pools exact, none loose |

A wave costs about a minute on Devnet whatever it holds (one awaited withdrawal, one wait for
the Batches, the reads), so the gain grows with its size: these waves held 2 or 3 Batches, a
full one holds 8. A full wave of 64 escrows was not measured.

Not run: a full wave of 8 Batches; three layers in parallel through the engine; a disaster
paid with these changes; the ledger tests of the suite.

### First replay on the Devnet demo accounts, and what it changed (11 December 2026)

Replay of Typhoon Jebi through the dashboard with `BATCH_WAVE=8`, by the project owner. The
fifth reading was attested at 06:58:34 UTC by AgentA and AgentB; National and Prefecture each
withdrew their share at the same time and each sent its 25 escrows in one wave; the 50 escrows
(27,200.25) were on the ledger about a minute and a half later, where one Batch at a time
needs about five minutes. No escrow failed.

The review of the sixth reading did not complete. The public node refused 96 connections
during the run (`httpx.ConnectTimeout`), with the dashboard polling it and three layers
writing at once. National stopped while waiting for its Batches, Prefecture while re-depositing
what a wave had not locked, and the NGO before it started, on the read of its XRP reserve,
which also ended the review. The rows stayed pending for the keeper to settle from the ledger.
What the ledger held after that was not checked here.

| # | Decision | Why | Instead of |
| --- | --- | --- | --- |
| 165 | A connection the node did not take is asked again, up to five times over 7.5 s, for every request (`_PatientClient`). A request that left and got no answer is not repeated there | The request did not leave, so asking again cannot send anything twice; a public node does this to a client that opens many connections at once | Failing the run on the first refusal; repeating every failed request, which could repeat a submission |
| 166 | Waiting for a wave survives a node that does not answer: it asks again until the deadline. A re-deposit that fails after a wave is logged and left to the keeper's `reconcile()`, and the escrows the wave created are still recorded. A layer that fails before it starts leaves its rows pending and does not stop the other layers or the run | In each of the three cases the first replay lost known results, or the whole review, to one refused connection | Leaving all of it to `resolve_pending()` |

Tests: `tests/test_batch_wave.py` has 15 tests and they pass with a stand-in for the ledger.
Not run on a ledger: decisions 165 and 166, and a review that tops up three layers at once.

### Second run on the Devnet demo accounts, with decisions 165 and 166 (11 December 2026)

A simulated typhoon injected from the dashboard by the project owner, 38 m/s on the five wards
of Osaka Bay, three sources agreeing, `BATCH_WAVE=8`, layers in parallel. Attested at 07:27:42
UTC by the three agents, tier 2 on the five wards. The dashboard reported "62 escrows created,
0 failed" less than 2 min 50 s after the attestation: 25 from National (29,143.12), 25 from
Prefecture (11,657.25) and 12 from the NGO (7,020.00), 47,820.37 in all, the amount the rules
give at tier 2. The open gifts of the community layer were shared at the same disaster, 25
more escrows for 256.97. Each layer's available amount plus what it locked equals what it held
before (100,000, 30,000, 20,250 and 257.15), with none loose and no row left pending. One
Batch at a time, at the 5.9 s per escrow measured the same day, these 87 escrows take about
eight and a half minutes.

Before that run the first one had settled by itself: its 50 first escrows expired and went
back to their donors, and the keeper settled the rows of the interrupted review from the
ledger (33 created, 29 not, among them the 12 of the NGO). 22 escrows of the community layer
show as closed externally: they were cancelled at expiry and the money returned, but the
record of the cancellation was lost, on a refused connection or when the container was
replaced.

Still not run: the ledger tests of the suite with these changes, the audit on these accounts,
a wave of 8 full Batches, and a review that tops up three layers at once.

## 15. The earthquake, read from two agencies (11 December 2026)

The challenge names four disasters: earthquake, flood, coastal storm and heatwave. Three were
read from real sources; the earthquake had been removed on 10 December (decision 120) because
the instrument provider has no seismic data. It is back, read from two agencies instead.

| # | Decision | Why | Instead of |
|---|---|---|---|
| 167 | The earthquake is a hazard of `rules.yaml` again (`instrument: shindo`), read by `app/oracle/seismic.py` and not from wellbian. `sources.evidence` sends it there, so the dashboard, the reviews and the agents take it as any other hazard | The agents, the fusion and the escrows never knew what a hazard measures | A weather reading standing in for an earthquake |
| 168 | The first signal is the seismic intensity the Japan Meteorological Agency observed in the ward itself (`/bosai/quake/data/list.json`, per municipality code: JP-27-104 is 2710400). It is a measurement on the spot, from the municipality's seismometers, published minutes after the earthquake | It is the "shake-based zone score" of the track, already per ward | Magnitude and distance turned into an intensity by a formula |
| 169 | The second signal is the USGS catalogue: the same earthquake, within 100 km and 120 s, magnitude 4.5 or more, located by another agency on its own network. The USGS has no intensity per ward: when it has the earthquake it confirms the intensity observed, when it does not it reads 0 and the payout stops. When the agency reports nothing for a ward, the USGS reads 0 only if it has nothing within 300 km | One agency's feed, forged or broken, must not release money alone | A second reading of the same agency |
| 170 | The scale pays from intensity 5 upper (45, tier 1), 6 lower is tier 2 (65), 6 upper tier 3 (85). 5 lower scores 30 and pays nothing | 5 upper is where the agency's own description starts to list damage to buildings | Paying from 5 lower, which most houses stand without damage |

### What was run

Both formats were read in a browser on 11 December 2026, on the earthquake of 19 November 2026
in Kumamoto: the agency's report (magnitude 5.7, intensity 5 lower in two municipalities) and
the USGS's entry `us7000tz1n` (magnitude 5.3, 6 km and 23 s from the agency's). Those two
answers are the fixtures of `tests/test_seismic.py` (15 tests): the real earthquake is read,
confirmed, and pays nothing because 5 lower is under the trigger; the same report with a
stronger class reaches the tiers; an earthquake only the agency reports is stopped.

Not run: a live reading from the application (the two hosts could not be reached from where
the code was written), an attestation of an earthquake on the ledger, and an earthquake that
does reach the trigger, since none has since the feed was first read.

## 16. The flood waits for the agency's warning (11 December 2026)

| # | Decision | Why | Instead of |
|---|---|---|---|
| 171 | In a country that declares a warning source (`oracle.warnings`, Japan), the rain measured pays a flood only where the agency has a heavy rain warning or special warning in force for the municipality (`official.rain_warnings`, `sources._rain_gate`). With no warning, or an advisory, the first agent reads 0 whatever the rain; an agency that does not answer is an abstention | Until now the flood was paid on one provider's rain alone, mostly from weather models. The warning is the agency's own judgement that the rain is dangerous there | A score for the warning level averaged with the rain: a class and a quantity that differ by more than the outlier tolerance would cancel each other |
| 172 | The warning is read from the format the agency has served since May 2026 (`/bosai/warning/data/r8/{prefecture}.json`). The older files stopped on 28 May 2026 and are not read. Only the codes seen or long published are read: heavy rain advisory 10, warning 03, special warning 33. Any other code of the heavy rain product is reported and pays nothing | The "danger warning" introduced in 2026 was not in force anywhere when the feed was read, so its code is not known | Guessing that any unknown code is a warning |
| 173 | Osaka is one warning area for the agency (2710000), whatever the ward; Tokyo's wards each have their own (Koto is 1310800). The match is declared per zone in `oracle.warnings.JP.areas` | The agency's areas are not the registry's zones | Deriving the code from the zone |

### What was run

The files of Osaka and Tokyo were read in a browser on 11 December 2026 and are the shape of the
test fixtures (`tests/test_sources.py`, 6 tests on the gate). That day no heavy rain warning
was in force anywhere in Japan: the advisory (10) and the warning (03) were seen only as lifted.

Not run: a reading with a warning really in force, the special warning, and the danger warning
(which pays nothing until its code is added). The heatwave has no official source yet: Japan's
heat stroke alert is published from late April to October only and could not be read in
December, and the Korean agency's heat wave warning (through KWeather) needs Korean zones in
the registry.

## 17. GDACS as evidence beside every reading (11 December 2026)

| # | Decision | Why | Instead of |
|---|---|---|---|
| 174 | Every live reading of an earthquake, a typhoon or a flood asks GDACS (United Nations and European Commission) whether it lists the same disaster near the zones (`app/oracle/gdacs.py`, `oracle.corroboration`). What it answers, its alert level included, is signed with the first reading (`gdacs` in that role's basis) and so enters the evidence hash of the attestation | An auditor can check that the disaster paid for is one the world's alert system also recorded | Trusting the two signals with no outside trace |
| 175 | GDACS never decides. A reading is the same with it, without it, and when it does not answer (a note says so). Decided by the project owner | Read on the feed itself: it published the Kumamoto earthquake 40 minutes after it, its earthquakes come from the USGS (source NEIC) which the second agent already reads, and it has no heatwave | A payment that waits for GDACS: late for an earthquake, days late for a flood, never for a heatwave |
| 176 | A replay, a simulated typhoon and the tests do not ask it (`GDACS_URL` empty switches it off) | GDACS is asked about what is really happening now | An invented typhoon recorded as "not listed by GDACS" |

### What was run

The feed was read in a browser on 11 December 2026 for the three event types; the Kumamoto
earthquake as served is a fixture of `tests/test_gdacs.py` (7 tests). Not run: a live reading
from the application that reaches GDACS, and an attestation whose evidence carries it.

## 18. The other disasters, played through the watch (11 December 2026)

| # | Decision | Why | Instead of |
|---|---|---|---|
| 177 | The dashboard plays an earthquake, a flood and a heatwave through the same watch as the typhoon (`watch.play_hazard`, `POST /watch/play/{hazard}`): the steps before the last show one signal without the other, which pays nothing, and the last one takes the real path (agents, attestation, escrows). Decided by the project owner | The demonstration showed the two signals for the typhoon only, and the challenge names four disasters | The form that sets a level per ward, which shows the payment and not why a signal alone is refused |
| 178 | The sources are simulated transports that answer in the shapes read from the real services (the agency's list of earthquakes and its warnings, the USGS catalogue, wellbian). Only Osaka is hit: Tokyo stays calm in every play | The code that reads the real services is the code that runs | Readings typed in by hand |
| 179 | The watch takes the hazard to read as an argument and words its verdicts per hazard (`watch.WORDS`). By itself it still follows the typhoon only (`oracle.watch.hazard`) | One loop, one hazard, as before | A watch that reads four hazards at every turn: four times the calls of the provider's free tier |

### What was run

`tests/test_watch.py`, 4 tests more: each play is attested at its last step only, for the five
wards of Osaka Bay and not for Tokyo. Not run: the three plays from the dashboard against a
ledger, so no escrow has been created from a played earthquake, flood or heatwave yet.

## 19. The coordinator page: a live view and tabs (11 December 2026)

The coordinator page had grown to nine sections on one screen. It now opens on a live view and
keeps the rest behind tabs.

| # | Decision | Why | Instead of |
|---|---|---|---|
| 180 | The page opens on **Live**: on the left the wards of the latest reading on a small map (`app/api/live.py`, `GET /frag/live`), coloured by the watch's verdict (both signals: paid; one signal: not paid; already followed; nothing), with the steps of the play under it. On the right what the ledger holds for the disaster that reading led to: two signals, the agents' signatures, the attestation, the escrows created, the escrows released, then the latest transactions, each with its link to the explorer | The pitch has to show the disaster and the ledger at the same moment | Reading it across four tables |
| 181 | The map is SVG drawn by the server, placed from the latitude and longitude of each ward in `rules.yaml`, one panel per city. It is a diagram, not a geographic map | The Content-Security-Policy allows no inline script and no third-party library, and the page refreshes as HTML every two seconds | A map library and tiles from another host |
| 182 | The other sections sit behind tabs (`/coordinator?tab=reviews`, `funds`, `fraud`, `sources`); `/frag/coordinator` without a tab still returns everything. A form returns to the tab it sits on | One concern per screen; the existing tests of the whole fragment keep their meaning | Collapsible blocks, which the two-second refresh would close again |
| 183 | `disasters.hazard` accepts `earthquake` (`db/init/01_schema.sql`; `db/init/02_hazards.sql` for a database that exists, applied by `scripts/upgrade_db.py`) | The check listed three hazards, so an attested earthquake could not be recorded | |

### What was run

`tests/test_live.py`, 3 tests. The schema files and `02_hazards.sql` (twice) were applied to a
local Postgres 16; the live view was rendered there on rows written by hand after the played
earthquake and flood, and the pages were requested through the application. Not run: the page
against a ledger, so the escrows and transactions shown in that check were not real ones.

## 20. The disaster as a moving scene (11 December 2026)

| # | Decision | Why | Instead of |
|---|---|---|---|
| 184 | The Live tab opens on an animated scene of Osaka Bay drawn on a canvas by the dashboard's own script (`app/web/static/app.js`), from plain figures at `GET /live.json` (`live.scene`). The typhoon travels toward the wards with its gale and storm circles, the earthquake sends waves from an epicentre in the bay, the flood brings rain and water around the wards, the heatwave builds a dome over the city. Between two readings the scene keeps moving toward the next one. This replaces the server-drawn diagram of decision 181 | The pitch has to show the disaster unfolding and the ledger following it | A step-by-step diagram |
| 185 | Under the map, in the same canvas, the ledger's five steps light up as they are recorded, the escrow count climbs, and one dot per escrow travels to its ward | Disaster and ledger are read in one glance, on one time bar | Two separate panels to compare |
| 186 | The coast, the storm's track, its radii and the epicentre are a schematic drawn by hand, and the page says so. What is exact is each ward's position, its state and its two figures, which come from the reading | No map tiles or imagery can be loaded under the Content-Security-Policy, and the plays are simulated | Presenting a drawing as a measured track |

### What was run

`tests/test_live.py`, 4 tests. The scene was opened in a headless Chromium for the typhoon, the
earthquake, the flood and the heatwave, on rows written by hand in a local Postgres: no script
error, and the four drawings were looked at. Not run: the scene against a ledger, nor a play
watched from its first reading to its last in the running application.

## 21. The earthquake, the flood and the heatwave are replays of real disasters (11 December 2026)

The three plays of section 17 were invented. They are now replays of disasters Japan remembers,
read where each reached the wards of the registry, like the replay of Typhoon Jebi.

| # | Decision | Why | Instead of |
|---|---|---|---|
| 187 | **Earthquake: the Great East Japan Earthquake, 11 March 2011, 14:46.** The agency's list answers with its own figures: magnitude 9.0, 38.1033 N 142.86 E, 24 km deep, intensity 5 upper in Koto (its stations at Toyo, Morishita and Edagawa) and 3 in the five Osaka wards. The USGS answers with its event `official20110311054624120_30`: M 9.1, 38.297 N 142.373 E, 6 seconds and 48 km from the agency's. Koto is paid at tier 1 (5 upper scores 45); Osaka at 3 is not | A real earthquake that reached a registered ward above the trigger | An invented earthquake under Osaka Bay |
| 188 | **Flood: Sylhet, Bangladesh, June 2022**, the worst floods there in over a century. The rain is the 24-hour total to 06:00 at the Sylhet gauge in the Bangladesh Meteorological Department's daily tables: 67 mm on 17 June, 109 on 18 June, 304 on 19 June. The second signal is the number of hours with rain in the ERA5 reanalysis at Sylhet over the same 24 hours: 24 of 24 each day. The ward is paid on the third day, when the gauge passes 150 mm (score 67, tier 2) | Asked by the owner: a flood from a country where floods are the most common. On 12 October 2019 in Tokyo the same rule also paid (169.5 mm at 18:00); that replay was built first and is in the history of the repository | An invented 320 mm in Osaka |
| 189 | **Heatwave: Paris, 25 July 2019**, the day the city set its record of 42.6 degrees. The city signal is the ERA5 reanalysis at the centre of Paris, hour by hour (23.8 degrees at 62 % at 06:00, 36.4 at 32 % at 11:00, 40.5 at 16 % at 16:00); the station signal is the highest temperature and the mean humidity of Orly airport's reports up to that hour (31, 34, 42 degrees). With the rules' estimate of WBGT the ward is not paid at 06:00 and is paid at 11:00; the reading of 16:00 only asks for a review | Asked by the owner: a heatwave from Europe. In Japan on 23 July 2018 the same estimate passed the trigger from 06:00 on, which showed nothing building up | Invented temperatures |
| 189b | Two wards outside Japan are registered for these replays: `FR-75-104` Paris Centre and `BD-60-091` Sylhet Sadar, four households each (`app/registry.py`; `scripts/bootstrap.py` adds them and their wallets to a database that exists, nothing is removed). They are listed under `oracle.instruments.replay_zones`, not `zones`: a live reading never asks wellbian for them, since one city it does not serve would stop the whole reading. A replay reads only the wards of its own place | The aid has to reach registered households for the ledger to move | Paying wards that have no household, or adding cities to the live reading untested |
| 190 | A replay keeps today's clock, as the plays did, and its label gives the real date and hour. In the earthquake, the reading where the agency is alone is shown before the USGS answers to show one agency alone: the order is ours, the figures are not | The sources judge the age of what they read against the present | Setting the clock back to 2011 |
| 191 | The scene has a map for each place (Osaka Bay, Tokyo Bay, Paris, Sylhet), and each replay says where to look and what it is called (`watch.SCENES`); the Tohoku epicentre is off the map and its waves arrive from the north-east | Each replay is paid in another place | Showing every other place as a line of text beside Osaka |

### Where the figures come from

Read on 11 December 2026 through the browser, not by the application: the agency's seismic
intensity database (`data.jma.go.jp/eqdb`, event 20110311144618) and the USGS catalogue; the
daily weather tables of the Bangladesh Meteorological Department published by BAMIS
(`bamis.gov.bd`, 17, 18 and 19 June 2022); the ERA5 reanalysis through Open-Meteo's archive for
Sylhet and Paris; the reports of Orly (LFPO) in the archive of the Iowa Environmental Mesonet.

### What is not established

- The Sylhet figures were read from the text of the tables' PDF, where columns are flattened.
  304 mm on 19 June agrees with what was reported at the time; 67 and 109 were not cross-checked.
- Sylhet's airport has no report in the archive for those days, so the second signal is the
  reanalysis, a model. The reanalysis gives far less rain than the gauge (64 to 72 mm a day).
- The city signal in Paris is a reanalysis too; wellbian's consensus did not exist then.
- No warning is asked for outside Japan: the rules declare a warning source for Japan only.

### What was run

`tests/test_watch.py`: the three replays give the figures above and attest Koto alone for the
earthquake, Sylhet alone for the flood and Paris alone for the heatwave. The scene was opened in
a headless browser for the three. Not run: a replay against a ledger, nor `scripts/bootstrap.py`
with the two new wards.
