import { useCallback, useEffect, useRef, useState } from "react";
import SumsubWebSdk from "@sumsub/websdk-react";
import { Client as PersonaClient } from "persona";
import { api, householdId, type Launch, type State } from "./api";

const POLL_MS = 4000;
const POLL_FOR_MS = 15 * 60 * 1000;

function Steps({ state }: { state: State }) {
  const released = state.grants.filter((g) => g.state === "released");
  const steps = [
    { label: "Identity check", done: state.verified || state.check?.state === "approved" },
    { label: "Credential on the ledger", done: state.verified },
    { label: "Aid released", done: state.verified && released.length > 0 },
  ];
  return (
    <ol className="steps">
      {steps.map((s) => (
        <li key={s.label} className={s.done ? "done" : ""}>
          <span className="dot">{s.done ? "✓" : ""}</span>
          {s.label}
        </li>
      ))}
    </ol>
  );
}

function Grants({ state }: { state: State }) {
  if (state.grants.length === 0) return <p className="muted">No aid is waiting for this household.</p>;
  return (
    <ul className="grants">
      {state.grants.map((g, i) => (
        <li key={i}>
          <span>
            {g.layer.charAt(0) + g.layer.slice(1).toLowerCase()} <span className="muted">{g.disaster_id}</span>
          </span>
          <span className="amount">{g.amount.toLocaleString("en", { minimumFractionDigits: 2 })} RLUSD</span>
          <span className={`tag ${g.state}`}>{g.state}</span>
          {g.finish_hash && (
            <a className="tx" href={`${state.explorer}/transactions/${g.finish_hash}`} target="_blank" rel="noreferrer">
              {g.finish_hash.slice(0, 8)}…
            </a>
          )}
        </li>
      ))}
    </ul>
  );
}

function Simulated({ state, busy, onSubmit }: { state: State; busy: boolean; onSubmit: (id: string, face: boolean) => void }) {
  const [nationalId, setNationalId] = useState(state.demoId);
  const [face, setFace] = useState(true);
  return (
    <form
      className="card"
      onSubmit={(e) => {
        e.preventDefault();
        onSubmit(nationalId, face);
      }}
    >
      <h2>
        Identity check <span className="sim">simulated</span>
      </h2>
      <p className="muted">No identity provider is configured on this server, so the check is the simulated one.</p>
      <label>
        National id
        <input type="text" value={nationalId} maxLength={64} required onChange={(e) => setNationalId(e.target.value)} />
      </label>
      <label className="row">
        <input type="checkbox" checked={face} onChange={(e) => setFace(e.target.checked)} /> Face matched (simulated)
      </label>
      <button type="submit" disabled={busy}>
        {busy ? "Checking…" : "Verify and claim"}
      </button>
    </form>
  );
}

export default function App() {
  const id = householdId();
  const [state, setState] = useState<State | null>(null);
  const [launch, setLaunch] = useState<Launch | null>(null);
  const persona = useRef<PersonaClient | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const client = useRef(id === null ? null : api(id)).current;

  const run = useCallback(async (work: () => Promise<State>) => {
    setBusy(true);
    setError("");
    try {
      setState(await work());
    } catch (e) {
      setError(e instanceof Error ? e.message : "Something went wrong.");
    } finally {
      setBusy(false);
    }
  }, []);

  useEffect(() => {
    if (client) void run(client.state);
  }, [client, run]);

  // While the provider's check is open, ask the bridge for the verdict. The bridge reads it
  // from the provider itself; nothing this page says can approve anyone.
  const open = launch !== null && state !== null && !state.verified && state.check?.state !== "rejected";
  useEffect(() => {
    if (!client || !open) return;
    const started = Date.now();
    const timer = window.setInterval(() => {
      if (Date.now() - started > POLL_FOR_MS) return window.clearInterval(timer);
      client.check().then(setState).catch(() => undefined);
    }, POLL_MS);
    return () => window.clearInterval(timer);
  }, [client, open]);

  // Once the credential is on the ledger the provider's window has nothing left to show.
  const verified = state?.verified === true;
  useEffect(() => {
    if (verified) persona.current?.destroy();
  }, [verified]);

  if (id === null || !client) return <main className="phone"><p className="msg bad">No household in this address.</p></main>;
  if (state === null)
    return <main className="phone">{error ? <p className="msg bad">{error}</p> : <p className="muted">Loading…</p>}</main>;

  const openPersona = (how: Launch) => {
    persona.current?.destroy();
    const flow = new PersonaClient({
      inquiryId: how.inquiryId,
      sessionToken: how.sessionToken,
      environmentId: how.environmentId,
      onReady: () => flow.open(),
      // What the flow reports is only a reason to ask the bridge, which reads Persona's API itself.
      onComplete: () => void client.check().then(setState).catch(() => undefined),
      onCancel: () => undefined,
      onError: () => setError("The identity provider's page reported an error."),
    });
    persona.current = flow;
  };

  const start = async () => {
    setBusy(true);
    setError("");
    try {
      const how = await client.session();
      setLaunch(how);
      if (how.inquiryId) openPersona(how);
      setState(await client.state());
    } catch (e) {
      setError(e instanceof Error ? e.message : "Something went wrong.");
    } finally {
      setBusy(false);
    }
  };
  const rejected = !state.verified && state.check?.state === "rejected";

  return (
    <main className="phone">
      <header>
        <strong>Typhoon relief</strong>
        <span className="muted">
          Household #{state.household.id} · {state.household.zone} · {state.network}
        </span>
      </header>
      <section className="card">
        <h1>{state.verified ? "You are verified" : "Verify your identity to receive your aid"}</h1>
        <Steps state={state} />
        {state.message && <p className={`msg ${state.message.startsWith("Refused") ? "bad" : "ok"}`}>{state.message}</p>}
        {error && <p className="msg bad">{error}</p>}
        {rejected && <p className="msg bad">The check was refused: {state.check?.detail}. You can start a new one.</p>}
      </section>

      {!state.verified && state.provider === "simulated" && (
        <Simulated state={state} busy={busy} onSubmit={(nid, face) => void run(() => client.simulated(nid, face))} />
      )}

      {!state.verified && state.provider !== "simulated" && (
        <section className="card">
          <h2>Identity check</h2>
          {launch === null || rejected ? (
            <>
              <p>
                You will photograph an identity document and take a short selfie video. The photos go to the identity
                provider ({state.provider === "persona" ? "Persona" : "Sumsub"}) and stay there. The relief programme only learns whether the check passed.
              </p>
              <button type="button" disabled={busy} onClick={() => void start()}>
                {busy ? "Opening…" : rejected ? "Start a new check" : "Start the identity check"}
              </button>
            </>
          ) : launch.inquiryId ? (
            <>
              <p className="muted">
                The check opens on top of this page. Waiting for the provider's verdict: this page updates by itself.
              </p>
              <button type="button" className="ghost" disabled={busy} onClick={() => void start()}>
                Open the check again
              </button>
            </>
          ) : (
            <>
              <SumsubWebSdk
                accessToken={launch.token ?? ""}
                expirationHandler={() => client.session().then((s) => s.token ?? "")}
                config={{ lang: "en" }}
                options={{ adaptIframeHeight: true }}
                onMessage={(type: string) => {
                  if (type === "idCheck.onApplicantStatusChanged" || type === "idCheck.onApplicantSubmitted")
                    client.check().then(setState).catch(() => undefined);
                }}
                onError={() => setError("The identity provider's page reported an error.")}
              />
              <p className="muted">Waiting for the provider's verdict. This page updates by itself.</p>
            </>
          )}
          {state.demo && state.provider === "sumsub" && launch !== null && !rejected && (
            <div className="sandbox">
              <span className="sim">sandbox</span> Set the provider's verdict by hand:
              <button type="button" className="ghost" disabled={busy} onClick={() => void run(() => client.sandboxVerdict("GREEN"))}>
                Approve
              </button>
              <button type="button" className="ghost" disabled={busy} onClick={() => void run(() => client.sandboxVerdict("RED"))}>
                Reject
              </button>
            </div>
          )}
          {state.demo && state.provider === "persona" && launch !== null && !rejected && (
            <p className="sandbox">
              <span className="sim">sandbox</span> In Persona's sandbox, the "Pass verifications" switch at the bottom of
              the check decides whether it passes or fails.
            </p>
          )}
          {!state.registryMatch && (
            <p className="muted">
              Sandbox: the provider returns mock document data, so the document number is not compared with the registry.
              The check is tied to this household by the session it was opened for.
            </p>
          )}
        </section>
      )}

      <section className="card">
        <h2>Your aid</h2>
        <Grants state={state} />
        <p className="muted">
          Wallet {state.household.wallet.slice(0, 8)}…{state.household.wallet.slice(-4)}. The money can only arrive in
          this household's own wallet. Nothing personal is written on the ledger.
        </p>
        <a href={`/survivor/${state.household.id}`}>Back to the household's page</a>
      </section>
    </main>
  );
}
