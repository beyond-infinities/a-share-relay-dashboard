import { createHash } from "node:crypto";
import { lstatSync, readdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { defineConfig, type Plugin } from "vite";
import react from "@vitejs/plugin-react";

// scripts/source_launcher.py uses the same file set and raw-byte digests.
// Keep the receipt outside assets so it is never served or shipped in the light ZIP.
function sourceReceipt(): Plugin {
  let root: string;
  let before: string;

  function snapshot() {
    const names = ["index.html", "package.json", "package-lock.json", "vite.config.ts",
                   "tsconfig.json", "tsconfig.app.json", "tsconfig.node.json"];
    function walk(dir: string) {
      if (!lstatSync(join(root, dir)).isDirectory()) throw new Error("源码目录不可用。");
      for (const entry of readdirSync(join(root, dir), { withFileTypes: true })) {
        const path = dir + "/" + entry.name;
        if (entry.isDirectory() && !entry.isSymbolicLink()) walk(path);
        else if (entry.isFile() && /\.(tsx?|css)$/.test(path)) names.push(path);
        else throw new Error("前端源码目录包含未登记类型或链接，无法核对构建。");
      }
    }
    walk("src");
    return digest(root, names);
  }

  function digest(dir: string, names: string[]) {
    const total = createHash("sha256");
    for (const name of names.sort()) {
      const file = join(dir, name);
      if (!/^[a-zA-Z0-9_./-]+$/.test(name) || !lstatSync(file).isFile()) {
        throw new Error("无法核对前端构建文件。");
      }
      const hash = createHash("sha256").update(readFileSync(file)).digest("hex");
      total.update(name + "\0" + hash + "\n");
    }
    return total.digest("hex");
  }

  return {
    name: "relay-source-receipt",
    apply: "build",
    configResolved(config) {
      root = config.root;
      before = snapshot();
    },
    writeBundle(options, bundle) {
      if (!options.dir) return;
      const names = Object.keys(bundle).filter(name => !name.endsWith(".map"));
      const assets = digest(options.dir, names);
      if (snapshot() !== before) this.error("构建中源码发生变化，请重新构建。");
      const target = join(options.dir, "relay-build.json");
      const temp = target + "." + process.pid;
      writeFileSync(temp, JSON.stringify({ version: 1, source: before, assets }), { flag: "wx" });
      renameSync(temp, target);
    },
  };
}

export default defineConfig({
  plugins: [react(), sourceReceipt()],
  publicDir: false,
  server: {
    host: "127.0.0.1",
    port: 5173,
    strictPort: true,
    headers: { "X-Frame-Options": "DENY" },
    proxy: { "/api": { target: "http://127.0.0.1:18765", changeOrigin: false } },
  },
  build: { outDir: "dist", sourcemap: true },
});
