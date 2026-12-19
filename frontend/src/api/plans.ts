import { request } from "./journal";

export const assumptions = { subject: "标的或范围", market: "市场判断", reason: "计划理由", invalidation: "可观察的失效条件" };
export const observations = { judgment: "判断是否被推翻", opportunity: "符合手法的可参与机会", execution: "实际执行", outcome: "实际结果" };
export type Fields = Record<string, string>;
export type Entry = { id: string; at: string; plan: Fields; reviews: { at: string; day: string; notes: Fields }[] };
export type Book = { date: string; revision: string; items: Entry[]; next: string };
export type Plans = { today: Book; previous: Book | null };

const digest = (s: string) => /^[a-f0-9]{64}$/.test(s);
const fields = (obj: Fields, labels: Fields) => Object.keys(labels).every(key => typeof obj[key] === "string");
function check(book: Book) {
  return /^\d{8}$/.test(book.date) && digest(book.revision) && Array.isArray(book.items) &&
    book.items.every(item => /^[a-f0-9]{32}$/.test(item.id) && typeof item.at === "string" &&
      ["空仓", "买入", "卖出"].includes(item.plan.action) && fields(item.plan, assumptions) &&
      Array.isArray(item.reviews) && item.reviews.every(r => /^\d{8}$/.test(r.day) &&
        r.day > book.date && typeof r.at === "string" && fields(r.notes, observations)));
}

export async function loadPlans(date: string, signal: AbortSignal) {
  const result: Plans = await request("/plans", "plans", date, signal);
  const { today, previous } = result;
  if (!check(today) || today.date !== date || (previous !== null &&
    (!check(previous) || previous.date >= date || previous.next !== date))) throw new Error();
  return result;
}

export async function savePlan(date: string, source: string, revision: string, data: Fields, id?: string) {
  const change = id ? { id, notes: data, next_confirmed: true } : { plan: data };
  const receipt = await request("/plan", "plan", date, undefined, { source, revision, change });
  if (receipt.status !== "saved" || receipt.source !== source || !digest(receipt.revision) ||
      !/^[a-f0-9]{32}$/.test(receipt.id) || (id && receipt.id !== id)) throw new Error();
}
