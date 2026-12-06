// Runs on app.slack.com: marks messages that signalbox scored as needs-you / worth-a-look.
// Read-only, like content.js on Gmail: it never clicks, posts, or reads message text. It only adds
// a class, a badge and a tooltip to message rows whose ts is in the local server's feed.
(function () {
  "use strict";
  const { buildSlackIndex, forChannel, slackLookup, tooltip } = globalThis.SignalMatch;
  const REFRESH_MS = 60 * 1000;
  const CLASSES = { needs_you: "signal-slack-needs-you", worth_a_look: "signal-slack-worth-a-look" };
  // Where the badge goes: the sender's name, or (for a follow-up message with no name shown) the text.
  const BADGE_TARGETS = '[data-qa="message_sender_name"], [data-qa="message-text"], .c-message_kit__blocks';

  let index = buildSlackIndex([]);
  let scheduled = false;

  function clear(row) {
    row.classList.remove(...Object.values(CLASSES));
    row.querySelectorAll(".signal-badge").forEach((b) => b.remove());
    if (row.dataset.signalTitle) {
      row.removeAttribute("title");
      delete row.dataset.signalTitle;
    }
    delete row.dataset.signalKey;
  }

  function decorate() {
    scheduled = false;
    // Slack's message list (channel, DM and thread panes) is a virtual list whose rows carry the
    // message ts as data-item-key. If Slack renames that, this quietly does nothing.
    for (const row of document.querySelectorAll("[data-item-key]")) {
      const hit = slackLookup(index, row.getAttribute("data-item-key"));
      const key = hit ? `${hit.item.tier}:${hit.item.id}:${hit.inThread}` : "";
      if ((row.dataset.signalKey || "") === key) continue; // unchanged: don't touch the DOM (no observer loop)
      clear(row);
      if (!hit) continue;
      row.dataset.signalKey = key;
      row.classList.add(CLASSES[hit.item.tier]);
      row.title = tooltip(hit.item) + (hit.inThread ? " (a reply in this thread)" : "");
      row.dataset.signalTitle = "1";
      const target = row.querySelector(BADGE_TARGETS);
      if (target) {
        const badge = document.createElement("span");
        badge.className = "signal-badge";
        badge.textContent = hit.item.tier === "needs_you" ? (hit.inThread ? "needs you · thread" : "needs you") : "look";
        target.prepend(badge);
      }
    }
  }

  function schedule() {
    if (scheduled) return;
    scheduled = true;
    requestAnimationFrame(decorate);
  }

  function refresh() {
    chrome.runtime.sendMessage({ type: "signal:needs-you" }, (resp) => {
      if (chrome.runtime.lastError || !resp) return;
      if (!resp.ok) {
        console.debug("[Signal]", resp.error);
        return;
      }
      index = buildSlackIndex(forChannel(resp.items, "slack"));
      schedule();
    });
  }

  new MutationObserver(schedule).observe(document.body, { childList: true, subtree: true });
  refresh();
  setInterval(refresh, REFRESH_MS);
})();
