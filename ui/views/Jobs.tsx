/**
 * Jobs.tsx — Port React fidèle de `public/src/jobs/view.js` +
 * `jobs/constants.js` : configuration en mémoire (sources de JS à analyser,
 * classes, lot), lancement du scan et du juge, suivi du travail en cours et
 * du dernier terminé (poll tant qu'un travail tourne). Même sémantique et
 * mêmes noms de classes CSS que la version vanilla.
 */
import { useEffect, useRef, useState } from "react";
import type { ParagoneApi } from "../api/client";
import { formatDate, formatDuration } from "../format";
import { Badge, ClsTag, ErrorMessage, KvGrid, Message, Section } from "../components/widgets";
import { FolderBrowser, type RestFn } from "../components/FolderBrowser";
import { Modal } from "../components/Modal";
import type { Vocabulary } from "../triage/types";

const JOBS_POLL_MS = 1500;
const JUDGE_CONFIRMATION =
  "Le juge dépense des tokens sur tous les leads sans jugement des classes configurées. Lancer ?";

export type Job = {
  id: string;
  kind: string;
  state: string;
  started_at: number;
  ended_at: number | null;
  classes: string[];
  campaign_id: number | null;
  progress: { done: number; total: number } | null;
  scan: {
    files: number;
    scanned: number;
    unchanged: number;
    notJs: number;
    parseErrors: number;
    addedLeads: number;
  } | null;
  usage: Record<
    string,
    { input: number; cacheRead: number; cacheWrite: number; output: number; total: number; cost: number }
  > | null;
  error: string | null;
};

type SourceKey = "analyzeDir" | "analyzeJxscout" | "analyzeKatana";
type Config = Record<SourceKey, string[]> & { classes: string[]; batch: number };

/** Les trois sources de JS, dans l'ordre d'affichage . */
const SOURCES: { key: SourceKey; label: string; hint: string }[] = [
  { key: "analyzeDir", label: "Dossiers de JS", hint: "un chemin absolu par ligne : dossier ou fichier JS" },
  { key: "analyzeJxscout", label: "Bases jxscout", hint: "un chemin absolu par ligne : db.sql" },
  { key: "analyzeKatana", label: "Sorties katana", hint: "un chemin absolu par ligne : fichier JSONL" },
];

const toLines = (paths: string[] | undefined) => (paths ?? []).join("\n");
const fromLines = (text: string) =>
  text
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean);

function describeValue(value: unknown): string {
  if (value === null || value === undefined) return "";
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

/** Grille des champs d'un objet de bilan (progression, scan, usage), sans les valeurs vides. */
function ObjectGrid({ object }: { object: Record<string, unknown> | null }) {
  if (!object) return null;
  return <KvGrid pairs={Object.entries(object).map(([key, value]) => [key, describeValue(value)])} />;
}

function JobCard({ title, job }: { title: string; job: Job | null }) {
  if (!job)
    return (
      <Section title={title}>
        <div className="card muted">Aucun travail.</div>
      </Section>
    );
  const state = job.state === "error" ? "REJECT" : job.state === "running" ? "MEDIUM" : "CONFIRMED";
  return (
    <Section title={title} aside={job.id}>
      <div className="card">
        <KvGrid
          pairs={[
            ["nature", job.kind],
            ["état", <Badge value={state} text={job.state} />],
            ["début", formatDate(job.started_at)],
            ["durée", formatDuration(job.started_at, job.ended_at)],
            [
              "classes",
              <span>
                {job.classes.map((c) => (
                  <ClsTag key={c} cls={c} />
                ))}
              </span>,
            ],
            ["campagne", job.campaign_id === null ? null : `#${job.campaign_id}`],
            ["erreur", job.error ? <span className="bad">{job.error}</span> : null],
          ]}
        />
        {job.progress ? <h4>avancement</h4> : null}
        <ObjectGrid object={job.progress} />
        {job.scan ? <h4>bilan du scan</h4> : null}
        <ObjectGrid object={job.scan} />
        {job.usage ? <h4>usage du juge</h4> : null}
        <ObjectGrid object={job.usage} />
      </div>
    </Section>
  );
}

function ConfigForm({
  config,
  vocabulary,
  onSave,
  fsRest,
  fsNs,
  cwd,
}: {
  config: Config;
  vocabulary: Vocabulary;
  onSave: (config: Config) => Promise<void>;
  /** Navigateur de dossiers/fichiers pour les sources à analyser -- Hermes
   * seulement (dépend du proxy `_fs/list`) ; absent en standalone, où le
   * champ reste un texte libre, comme avant. */
  fsRest?: RestFn;
  fsNs?: string;
  cwd?: string;
}) {
  const [paths, setPaths] = useState<Record<SourceKey, string>>({
    analyzeDir: toLines(config.analyzeDir),
    analyzeJxscout: toLines(config.analyzeJxscout),
    analyzeKatana: toLines(config.analyzeKatana),
  });
  const [batch, setBatch] = useState(config.batch);
  const [browsing, setBrowsing] = useState<SourceKey | null>(null);
  const chosen = new Set(config.classes.map((c) => c.toUpperCase()));
  const [checked, setChecked] = useState<Set<string>>(
    new Set(vocabulary.impactClasses.filter((cls) => chosen.has(cls) || chosen.has("ALL"))),
  );
  const [status, setStatus] = useState<{ kind: "ok" | "bad"; text: string } | null>(null);

  const toggle = (cls: string) => {
    setChecked((prev) => {
      const next = new Set(prev);
      if (next.has(cls)) next.delete(cls);
      else next.add(cls);
      return next;
    });
  };

  const pick = (key: SourceKey, path: string) => {
    setPaths((prev) => ({ ...prev, [key]: [...fromLines(prev[key]), path].join("\n") }));
    setBrowsing(null);
  };

  const save = async () => {
    try {
      const lists = {
        analyzeDir: fromLines(paths.analyzeDir),
        analyzeJxscout: fromLines(paths.analyzeJxscout),
        analyzeKatana: fromLines(paths.analyzeKatana),
      };
      await onSave({ ...lists, classes: [...checked], batch });
      setError(null);
      const count = Object.values(lists).reduce((sum, list) => sum + list.length, 0);
      setStatus({ kind: "ok", text: `✓ enregistré : ${count} source(s) · ${[...checked].join(", ")} · lot ${batch}` });
    } catch (error) {
      setStatus(null);
      setError(error);
    }
  };

  const [error, setError] = useState<unknown>(null);

  return (
    <div className="card form">
      {SOURCES.map(({ key, label, hint }) => (
        <label key={key}>
          {label}
          <div className="flex items-start gap-2">
            <textarea
              rows={2}
              value={paths[key]}
              onChange={(e) => setPaths((prev) => ({ ...prev, [key]: e.target.value }))}
              placeholder={hint}
              className="flex-1"
            />
            {fsRest && fsNs !== undefined ? (
              <button type="button" onClick={() => setBrowsing(key)}>
                Parcourir…
              </button>
            ) : null}
          </div>
        </label>
      ))}
      {browsing && fsRest && fsNs !== undefined ? (
        <Modal
          title={SOURCES.find((source) => source.key === browsing)?.label ?? ""}
          subtitle="le chemin choisi s'ajoute à la liste"
          onClose={() => setBrowsing(null)}
        >
          <FolderBrowser
            rest={fsRest}
            ns={fsNs}
            start={fromLines(paths[browsing]).at(-1) ?? cwd}
            includeFiles
            onPickFile={(path) => pick(browsing, path)}
            onChoose={(listing) => pick(browsing, listing.path)}
          />
          <div className="actions">
            <button type="button" onClick={() => setBrowsing(null)}>
              Annuler
            </button>
          </div>
        </Modal>
      ) : null}
      <div className="classes">
        {vocabulary.impactClasses.map((cls) => (
          <label key={cls} className="inline">
            <input type="checkbox" checked={checked.has(cls)} onChange={() => toggle(cls)} />
            <ClsTag cls={cls} />
          </label>
        ))}
      </div>
      <label>
        Leads envoyés en parallèle au juge
        <input type="number" min={1} value={batch} onChange={(e) => setBatch(Number(e.target.value))} />
      </label>
      <button type="button" className="decide keep" onClick={save}>
        Enregistrer la configuration
      </button>
      <div className="status">
        {error ? <ErrorMessage error={error} /> : status ? <Message kind={status.kind} text={status.text} /> : null}
      </div>
    </div>
  );
}

export function JobsView({
  api,
  vocabulary,
  fsRest,
  fsNs,
  cwd,
}: {
  api: ParagoneApi;
  vocabulary: Vocabulary | null;
  fsRest?: RestFn;
  fsNs?: string;
  cwd?: string;
}) {
  const [config, setConfig] = useState<Config | null>(null);
  const [configError, setConfigError] = useState<unknown>(null);
  const [current, setCurrent] = useState<Job | null>(null);
  const [last, setLast] = useState<Job | null>(null);
  const [jobsError, setJobsError] = useState<unknown>(null);
  const [actionStatus, setActionStatus] = useState<{ kind: "ok" | "bad"; text: string } | null>(null);
  const timer = useRef(0);
  const destroyed = useRef(false);

  const pollJobs = async () => {
    clearTimeout(timer.current);
    try {
      const { current: c, last: l } = (await api.getJobs()) as { current: Job | null; last: Job | null };
      setCurrent(c);
      setLast(l);
      setJobsError(null);
      if (c && !destroyed.current) timer.current = window.setTimeout(pollJobs, JOBS_POLL_MS);
    } catch (error) {
      setJobsError(error);
    }
  };

  useEffect(() => {
    destroyed.current = false;
    api
      .getConfig()
      .then((c) => setConfig(c as Config))
      .catch((error) => setConfigError(error));
    pollJobs();
    return () => {
      destroyed.current = true;
      clearTimeout(timer.current);
    };
    // Only on mount: `pollJobs` re-schedules itself through the ref-held timer.
  }, [api]);

  const save = async (next: Config) => {
    const saved = (await api.putConfig(next)) as Config;
    setConfig(saved);
  };

  const launch = async (start: () => Promise<unknown>) => {
    try {
      const job = (await start()) as Job;
      setActionStatus({ kind: "ok", text: `✓ ${job.kind} lancé (${job.id})` });
    } catch (error) {
      setActionStatus(null);
      setJobsError(error);
    }
    await pollJobs();
  };

  return (
    <div className="page">
      <h2>Scan &amp; Juge</h2>
      <Section title="Configuration" aside="en mémoire, le temps du service">
        {configError ? (
          <ErrorMessage error={configError} />
        ) : !config || !vocabulary ? (
          <div>chargement…</div>
        ) : (
          <ConfigForm config={config} vocabulary={vocabulary} onSave={save} fsRest={fsRest} fsNs={fsNs} cwd={cwd} />
        )}
      </Section>
      <Section title="Lancer" aside="un seul travail à la fois">
        <div className="card">
          <div className="tools">
            <button type="button" className="decide other" onClick={() => launch(api.startScan)}>
              Lancer le scan
            </button>
            <button
              type="button"
              className="decide escalate"
              onClick={() => confirm(JUDGE_CONFIRMATION) && launch(api.startJudge)}
            >
              Lancer le juge
            </button>
            <button type="button" onClick={pollJobs}>
              Actualiser
            </button>
          </div>
          <div className="status">
            {actionStatus ? <Message kind={actionStatus.kind} text={actionStatus.text} /> : null}
          </div>
        </div>
      </Section>
      {jobsError ? <ErrorMessage error={jobsError} /> : null}
      <JobCard title="Travail en cours" job={current} />
      <JobCard title="Dernier travail terminé" job={last} />
    </div>
  );
}
