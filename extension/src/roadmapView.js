"use strict";

const STATUS_ICON = {
  passed: "pass-filled",
  unlocked: "play-circle",
  milestone_pending: "beaker",
  regressed: "error",
  locked: "lock",
};

class RoadmapTreeProvider {
  constructor(vscode) {
    this.vscode = vscode;
    this.roadmap = null;
    this._onDidChangeTreeData = new vscode.EventEmitter();
    this.onDidChangeTreeData = this._onDidChangeTreeData.event;
  }

  setRoadmap(roadmap) {
    this.roadmap = roadmap;
    this._onDidChangeTreeData.fire();
  }

  getTreeItem(element) {
    if (element.kind === "phase") {
      const item = new this.vscode.TreeItem(
        `${element.phase.order}. ${element.phase.name} (${element.tasks.length})`,
        this.vscode.TreeItemCollapsibleState.Expanded,
      );
      item.description = element.phase.summary;
      return item;
    }
    const t = element.task;
    const item = new this.vscode.TreeItem(
      `${t.order}. ${t.title}`,
      this.vscode.TreeItemCollapsibleState.None,
    );
    item.description = `${t.path} L${t.start_line}-${t.end_line} [${t.status}]`;
    item.iconPath = new this.vscode.ThemeIcon(STATUS_ICON[t.status] || "circle-outline");
    item.command = {
      command: "hollowgit.showTask",
      title: "Show Task",
      arguments: [t.id],
    };
    return item;
  }

  getChildren(element) {
    if (!this.roadmap) return [];
    if (!element) {
      const byPhase = new Map();
      for (const task of this.roadmap.tasks || []) {
        const pid = task.phase.id;
        if (!byPhase.has(pid)) byPhase.set(pid, []);
        byPhase.get(pid).push(task);
      }
      return (this.roadmap.phases || [])
        .map((phase) => ({ kind: "phase", phase, tasks: byPhase.get(phase.id) || [] }))
        .filter((group) => group.tasks.length > 0);
    }
    if (element.kind === "phase") {
      return element.tasks.map((task) => ({ kind: "task", task }));
    }
    return [];
  }
}

module.exports = { RoadmapTreeProvider };
