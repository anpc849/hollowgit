import fs from "fs";
import path from "path";
import { fileURLToPath } from "url";
import esbuild from "esbuild";

const rootDir = path.dirname(fileURLToPath(import.meta.url));
const mediaDir = path.join(rootDir, "media");
fs.mkdirSync(mediaDir, { recursive: true });

// 1. Browser bundle for VS Code WebviewView (JS + Meta Astryx CSS)
await esbuild.build({
  entryPoints: [path.join(rootDir, "webview", "index.jsx")],
  bundle: true,
  minify: true,
  format: "iife",
  platform: "browser",
  target: ["chrome120"],
  jsx: "automatic",
  outfile: path.join(mediaDir, "sidebar.js"),
  define: {
    "process.env.NODE_ENV": '"production"',
  },
  loader: {
    ".woff2": "dataurl",
    ".woff": "dataurl",
    ".svg": "dataurl",
  },
});

// 2. Node SSR helper bundle so `node --test` verifies the real React 19 + Astryx tree
await esbuild.build({
  entryPoints: [path.join(rootDir, "webview", "ssr.jsx")],
  bundle: true,
  minify: false,
  format: "cjs",
  platform: "node",
  target: ["node20"],
  jsx: "automatic",
  outfile: path.join(mediaDir, "sidebar-ssr.cjs"),
  define: {
    "process.env.NODE_ENV": '"production"',
  },
});

const jsKb = (fs.statSync(path.join(mediaDir, "sidebar.js")).size / 1024).toFixed(1);
const cssKb = (fs.statSync(path.join(mediaDir, "sidebar.css")).size / 1024).toFixed(1);
console.log(`Built Astryx sidebar bundle: media/sidebar.js (${jsKb} KB), media/sidebar.css (${cssKb} KB)`);
