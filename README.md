# Iris

**Parametric disaster relief on the XRP Ledger.** When a disaster hits, every registered
household in the affected wards has its aid locked for it on the ledger within minutes. That
aid can only end in two ways: paid to the verified household, or returned to the donor that
funded it.

**[▶ Watch the demo video](https://youtu.be/wWbmaM4ahW4)**

Built for the XRP Asia hackathon (BCK26), played with 43 synthetic households in eight wards:
five on Osaka Bay, one in Tokyo, one in Paris and one in Sylhet, Bangladesh. It runs on Devnet,
and RLUSD here is a self-issued test token.

## The problem

After a disaster, aid moves slowly through intermediaries. Donors lose sight of their money,
nobody outside can check who was paid, unspent funds rarely come back, and the same event
attracts people who try to be paid twice.

## The idea

Iris removes the discretionary step. Nobody decides to pay: public data sources say whether
the disaster happened, a public rules file says who gets how much, and the ledger holds the
money under conditions that validators enforce. The operator cannot redirect a payment, and
anyone can audit every escrow from a public node with no database and no key.

## How it works

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/diagram/pipeline-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/diagram/pipeline.png">
    <img src="docs/diagram/pipeline.png" alt="The Iris pipeline: evidence off the ledger, the watch, the oracle committee, the disbursement engine, and the attestation, vault, escrows, credential and household wallet on the XRP Ledger" width="820">
  </picture>
</p>

Blue is evidence, purple the agents that read it, amber what runs off the ledger, and green
what lives on the XRP Ledger, with the objects that hold money in solid green. Thick arrows are
the main path; dashed arrows are reviews and refunds.

1. **Evidence.** Each hazard has an official agency source (JMA) and an independent
   measurement (wellbian or USGS). Signed reports from accredited field agents come later.
2. **Watch.** The watch reads the sources at a fixed interval. A ward qualifies only when both
   signals are current and above the trigger; a source that is too old is set aside.
3. **Attest.** Three software agents exchange signed messages and agree on one damage score
   per ward. The committee account needs two of three signatures and its master key is
   disabled, so the ledger itself enforces the quorum.
4. **Review.** As ground reports arrive, later reviews can top up an attestation, never take
   back. If the reports contradict the instruments, the review is held and goes to a council
   of five parties, three of whom must sign.
5. **Compute.** The engine re-reads the attestation from the ledger, runs the fraud pre-check
   and computes each amount from the public rules in `rules.yaml`.
6. **Lock.** Donors deposit into a shared vault. The engine creates one conditional escrow per
   household and per donor, funded from the vault in all-or-nothing batches.
7. **Verify.** After an identity check, the household's wallet accepts the `RELIEF_VERIFIED`
   credential on the ledger. Only then is the secret that opens its escrows released.
8. **Pay or return.** A verified household is paid. Every escrow carries an expiry, after which
   anyone can cancel it and the ledger refunds the donor that funded it, and nobody else.

## Four hazards, each needing two signals

| Hazard | First signal | Second signal |
| --- | --- | --- |
| Typhoon | JMA typhoon bulletin places the ward inside the storm area | Wind measured now by wellbian (Weather Data Market) |
| Earthquake | Seismic intensity JMA observed in the ward | The same earthquake located by the USGS |
| Flood | JMA heavy rain warning in force for the municipality | Rain measured over 24 hours by wellbian |
| Heatwave | Wet-bulb globe temperature, wellbian consensus | The same measure at the airport station |

One signal without the other pays nothing. Reports signed by accredited field agents are a
third source, used in later reviews. GDACS (United Nations and European Commission) is recorded
beside each live reading as evidence, and never decides a payment. A hazard is an entry in
`rules.yaml`, not code.

## Design choices

- **Layered donors.** A national, a prefecture and an NGO layer each set their own area,
  eligible households, minimum damage tier, amount, cap and spending window. A community pool
  takes gifts from private people at any time.
- **Amounts anyone can recompute.** An amount is a pure function of the attested score, the
  public rules and the household's recorded conditions. The hash of the rules file is in the
  attestation.
- **Aid that follows the evidence.** A first payment arrives within minutes from the
  instruments. Reviews then follow as ground reports come in and can top up, never take back.
- **People decide when the rules stop.** If ground reports contradict the instruments, the
  review is held and goes to a council of five parties, whose three of five signatures are
  also enforced by the ledger. Agents advise, people sign.
- **Paid once.** A fraud pre-check runs before any escrow (duplicate identity, shared wallet,
  address stacking, denylist). A household hit by two overlapping disasters receives the
  difference, not two payments. After payout, a scan of the payment graph can lead to a freeze
  and a clawback, only behind a human confirmation.
- **Claim with no network.** A claim signed offline travels phone to phone over Bluetooth and
  between relay boxes over LoRa to a gateway that submits it unchanged, encrypted end to end.

## XRPL features used

| Feature | Role in Iris |
| --- | --- |
| Single Asset Vault (XLS-65) | The shared pool that holds each donor's funds |
| Token Escrow (XLS-85) | One conditional RLUSD escrow per household and donor, with expiry and refund |
| Batch (XLS-56) | Escrows created in all-or-nothing groups, for volume |
| Credentials (XLS-70) | The `RELIEF_VERIFIED` credential that gates every release |
| Price Oracle (XLS-47) | Carries the multisigned damage attestation per ward |
| Clawback (XLS-39) and freeze | Fraud response after payout |
| Multi-signature | The 2 of 3 oracle committee and the 3 of 5 hold council |
| Tickets | Offline claims that do not expire with a sequence number |
| Memos | Conditions, rule hashes and evidence digests on each transaction |

Iris runs on Devnet because the Single Asset Vault is not on Mainnet yet.

## Architecture

| Part | Technology |
| --- | --- |
| Backend and dashboard | Python, FastAPI, Jinja2 templates, no third-party scripts |
| Ledger access | `xrpl-py` against Devnet or a local standalone `xrpld` |
| Off-ledger state | PostgreSQL, with salted hashes only and a least-privilege role |
| Rules | One public file, `rules.yaml`: hazards, tiers, donors, caps, windows |
| Agents | Signed message protocol in plain Python, with optional Claude voices for the council debate, the record check and the scoring of field reports |
| Identity check page | React, with Persona or Sumsub sandboxes as optional providers |
| Deployment | Docker Compose |

The dashboard has a coordinator view, which opens on a live tab showing an animated scene of
the disaster next to the ledger activity, plus survivor, donor, field agent and giving pages.

## What is real and what is simulated

- **Real, against an XRPL node:** signatures, both multisig quorums, attestations, the vault,
  batches, escrows, credentials, expiry and refund, freeze and clawback.
- **Read live from the real services:** the JMA, USGS, wellbian and GDACS formats. No disaster
  was under way when they were read, so none has been attested from a live reading.
- **Played for the demo:** four replays of real disasters, read from public archives and
  passed through the same watch: Typhoon Jebi in Osaka (4 September 2018), the Great East
  Japan Earthquake as felt in Tokyo (11 March 2011), the Sylhet floods (June 2022) and the
  Paris heatwave (25 July 2019). Outside Japan no agency warning is read: the two signals are
  a weather service gauge or the ERA5 reanalysis, and airport reports or the reanalysis. Such
  attestations are marked simulated on the ledger.
- **Simulated:** the identity check by default, both radios of the offline claim, and the
  households. Nothing has run on a phone or a relay box.
- **Confirmed on public Devnet:** vault, batch and escrow checks, a full run from attestation
  to audit, the Jebi replay and the community gifts. The review cycle, the hold council and the
  offline claim have run on a local node or in tests only. The earthquake, flood and heatwave
  replays have run in tests only, not yet against a ledger. The Paris and Sylhet wards, their
  households and wallets were created on Devnet on 11 December 2026.

Known limits of this proof of concept: the backend holds every key, the identity check is
off-ledger, and the dashboard has no login, so it must stay bound to `127.0.0.1`.

## Run it

Everything in containers:

```sh
python3 scripts/init_env.py devnet     # or: local
docker compose up --build              # then open http://127.0.0.1:8000
```

Or step by step, with Python 3.10 or newer:

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python scripts/init_env.py devnet
docker compose up -d db                # add --profile local for a local XRPL node
.venv/bin/python scripts/bootstrap.py  # accounts, vault, registry, wallets
.venv/bin/uvicorn app.api.main:app --host 127.0.0.1 --port 8000
```

Useful commands:

```sh
sh scripts/devnet_check.sh             # confirm the vault, batch and escrow behaviour on Devnet
.venv/bin/python scripts/demo_flow.py  # the whole flow from the command line
.venv/bin/python scripts/audit.py      # re-check every escrow from the ledger alone
.venv/bin/python -m pytest -q          # more than 330 tests, including the attacks that must fail
```

## Learn more

- [Demo video on YouTube](https://youtu.be/2PmkW1yaTso)
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): the architecture in one page.
- [docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md): the demo, step by step.
- [docs/NOTE.md](docs/NOTE.md): assumptions, threat model and what a real deployment needs.
- [docs/DECISIONS.md](docs/DECISIONS.md): every design decision, in order, with its reason.

Licensed under the terms of [LICENSE](LICENSE).
