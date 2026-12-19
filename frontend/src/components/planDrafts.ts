import { useSyncExternalStore } from "react";
import type { Fields } from "../api/plans";

// Tab lifetime only. A pending POST may outlive the editor that started it.
export type Draft = { fields: Fields; revision: string; busy?: boolean; error?: boolean };
let drafts = new Map<string, Draft>();
let saved = new Map<string, number>();
const listeners = new Set<() => void>();

function warn(event: BeforeUnloadEvent) {
  event.preventDefault();
  event.returnValue = true;
}
function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

export function updateDraft(key: string, draft?: Draft, savedDay?: string) {
  drafts = new Map(drafts);
  if (draft) drafts.set(key, draft);
  else drafts.delete(key);
  if (savedDay) saved = new Map(saved).set(savedDay, (saved.get(savedDay) ?? 0) + 1);
  if (drafts.size) window.addEventListener("beforeunload", warn);
  else window.removeEventListener("beforeunload", warn);
  listeners.forEach(listener => listener());
}

export function useDrafts() {
  return useSyncExternalStore(subscribe, () => drafts);
}

export function useSaveCounter(date: string) {
  return useSyncExternalStore(subscribe, () => saved.get(date) ?? 0);
}
