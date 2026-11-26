import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { LLM_LANGUAGES, LLM_PROVIDERS, SidebarApp } from "./SidebarApp.jsx";

export { LLM_LANGUAGES, LLM_PROVIDERS };

export function renderSidebarHtml(state = {}) {
  return renderToStaticMarkup(<SidebarApp state={state} colorMode="dark" />);
}
