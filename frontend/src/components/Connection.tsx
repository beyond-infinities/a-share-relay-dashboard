import { useState } from "react";

// Keep the choice in this tab only. Restricted browser storage still permits syncing.
let override: boolean | undefined;

export function network(initial: boolean) {
  if (override !== undefined) return override;
  try {
    return (sessionStorage.getItem("sync-direct") ?? String(initial)) === "true";
  } catch {
    return initial;
  }
}

export function Connection({ initial }: { initial: boolean }) {
  const [direct, setDirect] = useState(() => network(initial));
  return <label>本次会话的同步网络
    <select value={String(direct)} onChange={e => {
      override = e.target.value === "true";
      setDirect(override);
      try {
        sessionStorage.setItem("sync-direct", e.target.value);
      } catch {
        // Reloading will restore the configured default.
      }
    }}>
      <option value="true">直连，绕过代理</option>
      <option value="false">跟随系统代理</option>
    </select>
  </label>;
}
