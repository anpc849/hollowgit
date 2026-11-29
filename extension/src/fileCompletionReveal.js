"use strict";

const DURATION_MS = 1250;
const EXPAND_MS = 760;
const FRAME_MS = 32;
const FADE_STEPS = 12;
const MAX_COLUMNS_FROM_CURSOR = 240;

// Darker tints keep the same cream, gold and mint hues legible on light themes.
const COLORS = [
  { dark: "255, 241, 208", light: "180, 135, 71", alpha: 0.15, radius: 0.64 },
  { dark: "252, 211, 116", light: "201, 133, 23", alpha: 0.21, radius: 0.86 },
  { dark: "134, 239, 172", light: "22, 141, 79", alpha: 0.26, radius: 1 },
];

class FileCompletionReveal {
  constructor(vscode) {
    this.vscode = vscode;
    this.palettes = new Map();
    this.stop = null;
  }

  play(editor) {
    if (!editor || !editor.selection || !editor.visibleRanges?.length) return null;
    const { workspace, window } = this.vscode;
    const motion = workspace.getConfiguration("workbench").get("reduceMotion");
    const theme = window.activeColorTheme?.kind;
    const kinds = this.vscode.ColorThemeKind;
    if (motion === "on" || (kinds && (theme === kinds.HighContrast || theme === kinds.HighContrastLight))) {
      return null;
    }

    const { document } = editor;
    const config = workspace.getConfiguration("editor", document.uri);
    const fontSize = config.get("fontSize", 14);
    const lineHeight = config.get("lineHeight", 0) || 1.4;
    const rowHeight = (lineHeight < 8 ? lineHeight * fontSize : lineHeight) / (fontSize * 0.6);
    const cursor = editor.selection.active;
    const rows = [];
    for (const visible of editor.visibleRanges) {
      for (let line = visible.start.line; line <= visible.end.line; line += 1) {
        rows.push({ line, length: document.lineAt(line).text.length });
      }
    }
    const cursorRow = rows.findIndex(({ line }) => line === cursor.line);
    const originRow = cursorRow >= 0 ? cursorRow : Math.floor(rows.length / 2);
    const originX = Math.min(cursor.character, rows[originRow].length);
    const leftLimit = Math.max(0, originX - MAX_COLUMNS_FROM_CURSOR);
    let maxRadius = 0;
    for (const [index, row] of rows.entries()) {
      row.right = Math.min(row.length, originX + MAX_COLUMNS_FROM_CURSOR);
      row.y = (index - originRow) * rowHeight;
      if (row.right <= leftLimit) continue;
      maxRadius = Math.max(maxRadius, Math.hypot(Math.max(originX - leftLimit, row.right - originX), row.y));
    }
    if (maxRadius === 0) return null;

    this.stop?.();
    const version = document.version;
    const started = performance.now();
    let palette = [];
    let timer;
    return new Promise((resolve) => {
      const stop = () => {
        clearTimeout(timer);
        for (const decoration of palette) editor.setDecorations(decoration, []);
        this.stop = null;
        resolve();
      };
      this.stop = stop;

      const render = () => {
        const elapsed = performance.now() - started;
        if (elapsed >= DURATION_MS || document.version !== version
          || (window.visibleTextEditors && !window.visibleTextEditors.includes(editor))) {
          stop();
          return;
        }
        const expansion = Math.min(1, elapsed / EXPAND_MS);
        const radius = 1 + maxRadius * (1 - (1 - expansion) ** 2);
        const fade = Math.max(0, (elapsed - EXPAND_MS) / (DURATION_MS - EXPAND_MS));
        const nextPalette = this.getPalette(Math.max(1, Math.round(FADE_STEPS * (1 - fade))));
        if (palette !== nextPalette) {
          for (const decoration of palette) editor.setDecorations(decoration, []);
          palette = nextPalette;
        }

        const ranges = COLORS.map(() => []);
        for (const { line, right, y } of rows) {
          const addRange = (from, to, color) => {
            const start = Math.max(leftLimit, Math.round(originX + from));
            const end = Math.min(right, Math.round(originX + to));
            if (start < end) {
              ranges[color].push(new this.vscode.Range(
                new this.vscode.Position(line, start),
                new this.vscode.Position(line, end),
              ));
            }
          };

          let inner = 0;
          for (const [color, band] of COLORS.entries()) {
            const edge = radius * band.radius;
            const outer = Math.sqrt(Math.max(0, edge ** 2 - y ** 2));
            if (inner === 0) {
              addRange(-outer, outer, color);
            } else {
              addRange(-outer, -inner, color);
              addRange(inner, outer, color);
            }
            inner = outer;
          }
        }
        for (const [index, decoration] of palette.entries()) {
          editor.setDecorations(decoration, ranges[index]);
        }
        timer = setTimeout(render, Math.min(FRAME_MS, DURATION_MS - elapsed));
      };
      render();
    });
  }

  getPalette(level) {
    if (!this.palettes.has(level)) {
      const opacity = level / FADE_STEPS;
      this.palettes.set(level, COLORS.map(({ dark, light, alpha }) => (
        this.vscode.window.createTextEditorDecorationType({
          backgroundColor: `rgba(${dark}, ${alpha * opacity})`,
          light: { backgroundColor: `rgba(${light}, ${alpha * opacity * 0.7})` },
        })
      )));
    }
    return this.palettes.get(level);
  }

  dispose() {
    this.stop?.();
    for (const palette of this.palettes.values()) {
      for (const decoration of palette) decoration.dispose();
    }
    this.palettes.clear();
  }
}

module.exports = { FileCompletionReveal };
