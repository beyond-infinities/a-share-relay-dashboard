// Private content is requested only by the lazy journal page.
export type Journal = { note: string; revision: string; brief: string };
type Section = { key: string; title: string; body: string };
export type Question = {
  id: string; title: string; section: string; thread: string; disposition: string; disposition_reason: string;
  pending: boolean | null; minutes: { summary: string; disagreement: string; pending: boolean }[];
};
export type Discussion = {
  status: string; revision: string; source: string; checked: boolean; thread: string; questions: Question[];
  current: string | null; next_question: string | null; stage_end: { can_switch: boolean; omissions: string[] } | null;
  decisions: { title: string; entries: string[] }[];
};
export type Draft = {
  status: string; revision: string; generated_at: string; sections: Section[]; codes: string[]; warnings: string[];
};
export type Review = { report: { status: string; sections: Section[] }; discussion: Discussion; draft: Draft };

export class Rejected extends Error {
  constructor(readonly status: number) { super("请求未完成"); }
}

const string = (v: unknown) => typeof v === "string";
const digest = (v: string) => string(v) && /^[a-f0-9]{64}$/.test(v);
const sections = (rows: Section[]) => Array.isArray(rows) && rows.length === 5 &&
  rows.every((r, i) => r.key === ["market", "relay", "themes", "trades", "outlook"][i] && string(r.body) && string(r.title));
const thread = (id: string) => string(id) && (!id || /^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$/.test(id));

export async function request(path: string, kind: string, date: string, signal?: AbortSignal, args?: object) {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), 45000);
  const cancel = () => controller.abort();
  signal?.addEventListener("abort", cancel);
  try {
    const response = await fetch("/api/v1/journal" + path + (args ? "" : "?date=" + date), {
      mode: "same-origin", cache: "no-store", redirect: "error", signal: controller.signal,
      headers: { "X-Relay-Journal": "1", ...(args && { "Content-Type": "application/json" }) },
      ...(args && { method: "POST", body: JSON.stringify({ date, ...args }) }),
    });
    if (!response.ok) throw new Rejected(response.status);
    const data = await response.json();
    if (data.schema_version !== 1 || data.kind !== kind || data.trade_date !== date ||
        (!args && data.status !== "ready")) throw new Error();
    return data;
  } finally {
    signal?.removeEventListener("abort", cancel);
    window.clearTimeout(timer);
  }
}

export async function fetchJournal(date: string, signal: AbortSignal): Promise<Journal> {
  const row = await request("", "journal", date, signal);
  if (!digest(row.revision) || !string(row.note) || !string(row.brief)) throw new Error();
  return row;
}

export async function saveNote(date: string, note: string, revision: string): Promise<string> {
  const result = await request("/note", "note", date, undefined, { note, revision });
  if (result.status !== "saved" || !digest(result.revision)) throw new Error();
  return result.revision;
}

export async function fetchReview(date: string, signal: AbortSignal): Promise<Review> {
  const result: Review = await request("/review", "review", date, signal);
  const { report, discussion: d, draft } = result;
  if ((report.status === "ready" && !sections(report.sections)) ||
      (draft.status === "ready" && (!sections(draft.sections) || !digest(draft.revision) || !string(draft.generated_at) ||
        !Array.isArray(draft.codes) || !draft.codes.every(c => string(c) && /^\d{6}$/.test(c)) ||
        !Array.isArray(draft.warnings) || !draft.warnings.every(string))) ||
      (d.status === "ready" && (report.status !== "ready" || !digest(d.revision) || !thread(d.thread) ||
        !string(d.source) || typeof d.checked !== "boolean" || !Array.isArray(d.questions) ||
        !d.questions.every(q => string(q.id) && /^[A-Za-z0-9_-]{1,36}$/.test(q.id) && thread(q.thread) &&
          report.sections.some(s => s.key === q.section) && [q.title, q.disposition, q.disposition_reason].every(string) &&
          Array.isArray(q.minutes) && q.minutes.every(m => string(m.summary) && string(m.disagreement) && typeof m.pending === "boolean")) ||
        !Array.isArray(d.decisions) || !d.decisions.every(x => string(x.title) && Array.isArray(x.entries) && x.entries.every(string)) ||
        (d.next_question != null && !string(d.next_question)) ||
        (d.stage_end && (typeof d.stage_end.can_switch !== "boolean" || !Array.isArray(d.stage_end.omissions) ||
          !d.stage_end.omissions.every(string)))))) throw new Error();
  return result;
}

export async function refreshDraft(date: string, intraday?: { revision: string; code: string; approval: string }) {
  const result = await request(intraday ? "/intraday" : "/draft", "draft", date, undefined, intraday || {});
  if (intraday && result.status === "approval_required" && string(result.approval) && /^[a-f0-9]{32}$/.test(result.approval))
    return { prompt: result.approval as string };
  if (result.status === "not_closed") return { message: "该交易日尚未收盘。" };
  if (!["created", "updated", "deduped"].includes(result.status) || !digest(result.revision)) throw new Error();
  return { revision: result.revision as string, message: result.status === "deduped" ? "输入未变，保留已有草稿。" : "本地草稿已更新。" };
}
