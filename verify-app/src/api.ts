export type Grant = { disaster_id: string; layer: string; amount: number; state: string; finish_hash: string | null };

export type State = {
  household: { id: number; zone: string; wallet: string };
  provider: "sumsub" | "persona" | "simulated";
  verified: boolean;
  check: { state: "started" | "pending" | "approved" | "rejected"; detail: string } | null;
  grants: Grant[];
  registryMatch: boolean;
  demo: boolean;
  demoId: string;
  explorer: string;
  network: string;
  message: string;
};

// What the page needs to show the provider's check: a token for Sumsub's WebSDK, or an inquiry
// (created by the bridge) for Persona's embedded flow.
export type Launch = { token?: string; inquiryId?: string; sessionToken?: string; environmentId?: string };

async function call<T>(path: string, body?: unknown): Promise<T> {
  const response = await fetch(path, {
    method: body === undefined ? "GET" : "POST",
    headers: body === undefined ? undefined : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
    cache: "no-store",
  });
  if (!response.ok) {
    let why = `The server answered ${response.status}.`;
    try {
      const detail = (await response.json()).detail;
      if (typeof detail === "string") why = detail;
    } catch {
      /* not JSON: keep the status */
    }
    throw new Error(why);
  }
  return response.json() as Promise<T>;
}

export const householdId = (): number | null => {
  const match = window.location.pathname.match(/\/verify\/(\d+)/);
  return match ? Number(match[1]) : null;
};

export const api = (id: number) => ({
  state: () => call<State>(`/api/verify/${id}`),
  session: () => call<Launch>(`/api/verify/${id}/session`, {}),
  check: () => call<State>(`/api/verify/${id}/check`, {}),
  sandboxVerdict: (answer: "GREEN" | "RED") => call<State>(`/api/verify/${id}/sandbox-verdict`, { answer }),
  simulated: (national_id: string, face_ok: boolean) =>
    call<State>(`/api/verify/${id}/simulated`, { national_id, face_ok }),
});
