"use strict";

// Saved guides can contain the original separate rationale.
function mentorGoal(teaching = {}) {
  const parts = [teaching.goal, teaching.why_here].map((part) => String(part || "").trim()).filter(Boolean);
  return [...new Set(parts)].join(" ");
}

module.exports = { mentorGoal };
