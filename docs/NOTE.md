# Written note: assumptions, threat model, and what real deployment needs

Iris: parametric disaster relief on the XRP Ledger. Hackathon proof of concept, test networks
only. This note covers what the system does, how the damage oracle reads a disaster, the
assumptions, the threat model, claiming with no network, and what a real deployment needs.

The dated record of every design decision (sections 7 to 21, which this note sometimes refers
to) is in [DECISIONS.md](DECISIONS.md).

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
