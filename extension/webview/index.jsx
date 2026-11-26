import React, { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import "./styles.css";
import { SidebarApp } from "./SidebarApp.jsx";

const vscode = typeof window !== "undefined" && typeof window.acquireVsCodeApi === "function"
  ? window.acquireVsCodeApi()
  : { postMessage() {} };

function detectVsCodeMode() {
  if (typeof document === "undefined" || !document.body) return "dark";
  const cls = document.body.classList;
  if (cls.contains("vscode-light") || cls.contains("vscode-high-contrast-light")) {
    return "light";
  }
  return "dark";
}

function Root() {
  const [state, setState] = useState(() => (
    (typeof window !== "undefined" && window.__HOLLOWGIT_INITIAL_STATE__) || {}
  ));
  const [colorMode, setColorMode] = useState(detectVsCodeMode);

  useEffect(() => {
    const onMessage = (event) => {
      const msg = event.data;
      if (msg && msg.type === "state" && msg.state) {
        setState(msg.state);
      }
    };
    window.addEventListener("message", onMessage);

    let observer = null;
    if (typeof MutationObserver !== "undefined" && document.body) {
      observer = new MutationObserver(() => setColorMode(detectVsCodeMode()));
      observer.observe(document.body, { attributes: true, attributeFilter: ["class"] });
    }

    vscode.postMessage({ type: "ready" });
    return () => {
      window.removeEventListener("message", onMessage);
      if (observer) observer.disconnect();
    };
  }, []);

  return (
    <SidebarApp
      state={state}
      colorMode={colorMode}
      onAction={(msg) => vscode.postMessage(msg)}
    />
  );
}

const mount = document.getElementById("root");
if (mount) {
  createRoot(mount).render(<Root />);
}
