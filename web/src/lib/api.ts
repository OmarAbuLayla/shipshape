// Thin, typed wrapper around the local Shipshape API.

import type {
  AgentState,
  CorpusItem,
  CorpusStatus,
  FixRun,
  Health,
  Lesson,
  Profile,
  Report,
  ScanSummary,
  SourceText,
  Verdict,
} from "./types";

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(path, init);
  } catch {
    throw new ApiError("Can't reach the Shipshape server. Is `shipshape-api` running?", 0);
  }
  if (!response.ok) {
    let detail = `Request failed (HTTP ${response.status}).`;
    try {
      const body = (await response.json()) as { detail?: unknown };
      if (typeof body.detail === "string") detail = body.detail;
    } catch {
      // keep the generic message
    }
    throw new ApiError(detail, response.status);
  }
  return response.status === 204 ? (undefined as T) : ((await response.json()) as T);
}

export const api = {
  health: () => request<Health>("/api/health"),
  scans: () => request<ScanSummary[]>("/api/scans"),
  scan: (id: string) => request<ScanSummary>(`/api/scans/${id}`),
  report: (id: string) => request<Report>(`/api/scans/${id}/report`),
  remove: (id: string) => request<void>(`/api/scans/${id}`, { method: "DELETE" }),
  scanPath: (path: string, explain: boolean, maxFindings: number) =>
    request<ScanSummary>("/api/scans", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path, explain, max_findings: maxFindings }),
    }),
  profile: () => request<Profile>("/api/profile"),
  lessons: () => request<Lesson[]>("/api/lessons"),
  lesson: (name: string) => request<Lesson>(`/api/lessons/${encodeURIComponent(name)}`),
  source: (id: string, path: string) =>
    request<SourceText>(`/api/scans/${id}/source?path=${encodeURIComponent(path)}`),
  fixes: (id: string) => request<FixRun>(`/api/scans/${id}/fixes`),
  applyFixes: (id: string, findings: number[]) =>
    request<FixRun>(`/api/scans/${id}/fixes`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ findings }),
    }),
  agent: (id: string) => request<AgentState>(`/api/scans/${id}/agent`),
  startAgent: (id: string) =>
    request<AgentState>(`/api/scans/${id}/agent`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    }),
  corpus: () => request<CorpusStatus>("/api/corpus"),
  corpusItem: (index: number) => request<CorpusItem>(`/api/corpus/items/${index}`),
  label: (index: number, verdict: Verdict, note: string) =>
    request<CorpusStatus>("/api/corpus/labels", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ index, verdict, note }),
    }),
  scanUpload: (file: File, explain: boolean, maxFindings: number) => {
    const form = new FormData();
    form.append("file", file);
    form.append("explain", String(explain));
    form.append("max_findings", String(maxFindings));
    return request<ScanSummary>("/api/scans/upload", { method: "POST", body: form });
  },
};
