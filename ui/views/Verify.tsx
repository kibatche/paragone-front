/**
 * Verify.tsx — Vérification live des leads : le formulaire d'une campagne, l'état de son travail, ses runs
 * relus tant qu'elle tourne, son arrêt. Tout passe par l'API de paragone (`/verify`, `/jobs`, `/campaigns`).
 */
import { useEffect, useRef, useState } from "react";
import type { ParagoneApi } from "../api/client";
import { Badge, DataTable, ErrorMessage, Section } from "../components/widgets";
import { formatDate } from "../format";
import type { Job } from "./Jobs";

const POLL_MS = 1500;

type Run = {
  id: number;
  lead_id: number;
  class: string;
  status: string;
  verdict: string | null;
  reason: string | null;
  iterations: number | null;
  cost: number | null;
};

type Campaign = { id: number; origin: string; created_at: number; runs: Run[] };

/** Classe CSS d'un badge, empruntée à la palette existante : l'état d'un run ou son verdict. */
const BADGE: Record<string, string> = {
  running: "MEDIUM",
  done: "unjudged",
  error: "parse_error",
  budget: "INCOMPLETE",
  environment: "parse_error",
  CONFIRMED: "CONFIRMED",
  INCONCLUSIVE: "INCOMPLETE",
  DISMISSED: "REJECT",
};

function StatusBadge({ value }: { value: string }) {
  return <Badge value={BADGE[value] ?? value} text={value} />;
}

function RunsTable({ runs }: { runs: Run[] }) {
  if (runs.length === 0) return <div className="card muted">Aucun run ouvert pour l'instant.</div>;
  return (
    <DataTable
      rows={runs}
      columns={[
        { title: "lead", cell: (r) => `#${r.lead_id}` },
        { title: "agent", cell: (r) => r.class },
        { title: "état", cell: (r) => <StatusBadge value={r.status} /> },
        { title: "verdict", cell: (r) => (r.verdict ? <StatusBadge value={r.verdict} /> : "—") },
        { title: "itérations", cell: (r) => r.iterations ?? "—" },
        { title: "coût", cell: (r) => (r.cost === null ? "—" : `$${r.cost.toFixed(4)}`) },
        { title: "motif", cell: (r) => r.reason ?? "" },
      ]}
    />
  );
}

function CampaignForm({
  busy,
  onStart,
}: {
  busy: boolean;
  onStart: (limit: number, jobs: number | undefined, incomplete: boolean) => void;
}) {
  const [limit, setLimit] = useState("");
  const [jobs, setJobs] = useState("");
  const [incomplete, setIncomplete] = useState(false);
  const max = Number(limit);
  const valid = Number.isInteger(max) && max >= 1;
  const launch = () => {
    const spend = `Dépense des tokens du modèle des agents sur ${max} lead(s) au plus. Lancer ?`;
    if (confirm(spend)) onStart(max, jobs ? Number(jobs) : undefined, incomplete);
  };
  return (
    <div className="card form">
      <label>
        Nombre maximal de leads (obligatoire : il borne la dépense)
        <input type="number" min={1} value={limit} onChange={(e) => setLimit(e.target.value)} />
      </label>
      <label>
        Agents simultanés
        <input
          type="number"
          min={1}
          value={jobs}
          placeholder="réglage des agents"
          onChange={(e) => setJobs(e.target.value)}
        />
      </label>
      <label className="inline">
        <input type="checkbox" checked={incomplete} onChange={(e) => setIncomplete(e.target.checked)} />
        inclure les leads INCOMPLETE
      </label>
      <div className="actions">
        <button type="button" disabled={busy || !valid} onClick={launch}>
          Lancer la campagne
        </button>
      </div>
    </div>
  );
}

export function VerifyView({ api }: { api: ParagoneApi }) {
  const [job, setJob] = useState<Job | null>(null);
  const [campaign, setCampaign] = useState<Campaign | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const timer = useRef(0);
  const destroyed = useRef(false);

  const refresh = async () => {
    clearTimeout(timer.current);
    try {
      const { current, last } = (await api.getJobs()) as { current: Job | null; last: Job | null };
      const verify = [current, last].find((j) => j?.kind === "verify") ?? null;
      setJob(verify);
      setCampaign(verify?.campaign_id == null ? null : ((await api.getCampaign(verify.campaign_id)) as Campaign));
      setError(null);
      if (current?.kind === "verify" && !destroyed.current) timer.current = window.setTimeout(refresh, POLL_MS);
    } catch (e) {
      setError(e);
    }
  };

  useEffect(() => {
    destroyed.current = false;
    refresh();
    return () => {
      destroyed.current = true;
      clearTimeout(timer.current);
    };
    // Au montage seulement : `refresh` se replanifie par le minuteur tenu en ref.
  }, [api]);

  const act = async (action: () => Promise<unknown>) => {
    setBusy(true);
    try {
      await action();
      setError(null);
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
    await refresh();
  };

  const running = job?.state === "running";
  return (
    <div>
      <Section title="Campagne" aside="un agent testeur par lead, dans le conteneur de sa classe">
        <CampaignForm
          busy={busy || running}
          onStart={(limit, jobs, incomplete) => act(() => api.startVerify({ limit, jobs, incomplete }))}
        />
      </Section>
      {error ? <ErrorMessage error={error} /> : null}
      {job ? (
        <Section
          title={campaign ? `Campagne #${campaign.id}` : "Campagne"}
          aside={`${job.state} · ${formatDate(job.started_at)}`}
        >
          {job.error ? <div className="card bad">{job.error}</div> : null}
          <div className="actions">
            <button type="button" disabled={!running || busy} onClick={() => act(() => api.stopJob())}>
              {running ? "Arrêter" : "Terminée"}
            </button>
            {job.progress ? (
              <span>
                {job.progress.done} / {job.progress.total} runs clos
              </span>
            ) : running ? (
              <span>démarrage du conteneur…</span>
            ) : null}
          </div>
          {campaign ? <RunsTable runs={campaign.runs} /> : null}
        </Section>
      ) : null}
    </div>
  );
}
