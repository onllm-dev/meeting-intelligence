// SPDX-License-Identifier: AGPL-3.0-only
//
// Meet chat reader for Ollie's chat commands.
//
// Injected after meet_capture.js and published as window.ollieCapture.chat.
// Python opens the chat panel and calls attach(selectors) with the selectors
// from meet_selectors.py. One MutationObserver then watches the chat panel
// and reports each new message once as a ChatMessage control message on the
// capture socket. The observer only schedules a single short scan per burst
// of mutations, so a quiet chat costs nothing: no timers and no polling.
// Replies are typed by Python through the chat input, never from here.
(() => {
  "use strict";
  const capture = window.ollieCapture;
  if (!capture || capture.chat) return;

  const SCAN_DELAY_MS = 150;
  const MAX_TEXT = 2000;
  const MAX_SENDER = 120;
  // Text inside these never belongs to the message body: buttons carry icon
  // ligature names ("more_vert", "keep") and menus carry their own labels.
  const SKIP = 'button, [role="button"], [role="menu"], [aria-hidden="true"], ' +
    'i, svg, style, script, .google-material-icons, .material-icons-extended';
  const TIME_RE = /\s*\d{1,2}:\d{2}(?:\s*[AaPp]\.?\s?[Mm]\.?)?\s*$/;

  let root = null;
  let observer = null;
  let selectors = null;
  let scanTimer = 0;
  let reported = 0;
  let scans = 0;
  const seenIds = new Set();
  const seenNodes = new WeakSet();

  function config(raw) {
    const source = raw && typeof raw === "object" ? raw : {};
    return {
      input: String(source.input || ""),
      panel: String(source.panel || ""),
      message: String(source.message || ""),
      idAttribute: String(source.idAttribute || ""),
      sender: String(source.sender || ""),
      fallbackDepth: Math.max(1, Math.min(12, Number(source.fallbackDepth) || 6)),
    };
  }

  function bodyText(element) {
    const parts = [];
    const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT, {
      acceptNode(node) {
        const skip = node.parentElement ? node.parentElement.closest(SKIP) : null;
        if (skip && skip !== element && element.contains(skip)) {
          return NodeFilter.FILTER_REJECT;
        }
        return NodeFilter.FILTER_ACCEPT;
      },
    });
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      const value = node.nodeValue.replace(/\s+/g, " ").trim();
      if (value) parts.push(value);
    }
    return parts.join(" ").slice(0, MAX_TEXT);
  }

  function firstLine(element) {
    const text = String(element.innerText || element.textContent || "");
    for (const line of text.split("\n")) {
      const value = line.replace(TIME_RE, "").trim();
      if (value) return value.slice(0, MAX_SENDER);
    }
    return "";
  }

  // The sender label of a message. Meet groups consecutive messages under one
  // header holding the sender name and a time, so the nearest earlier sibling
  // (at this level or a few levels up) that holds no message is the header.
  function senderOf(message) {
    if (selectors.sender) {
      const group = message.closest(selectors.sender);
      if (group) {
        const named = group.getAttribute("data-sender-name");
        if (named) return named.slice(0, MAX_SENDER);
      }
    }
    let node = message;
    for (let depth = 0; depth < 5 && node && node !== root; depth++) {
      for (let sibling = node.previousElementSibling; sibling;
           sibling = sibling.previousElementSibling) {
        if (sibling.matches(selectors.message) || sibling.querySelector(selectors.message)) {
          break;
        }
        const text = firstLine(sibling);
        if (text && text.length <= MAX_SENDER) return text;
      }
      node = node.parentElement;
    }
    return "";
  }

  function scan(backlog) {
    scans += 1;
    if (!root || !root.isConnected) return 0;
    let count = 0;
    for (const node of root.querySelectorAll(selectors.message)) {
      if (node.querySelector(selectors.message)) continue;  // a group, not a message
      const id = selectors.idAttribute ? node.getAttribute(selectors.idAttribute) || "" : "";
      if (id ? seenIds.has(id) : seenNodes.has(node)) continue;
      const text = bodyText(node);
      if (!text) continue;  // filled in by a later mutation
      if (id) seenIds.add(id);
      seenNodes.add(node);
      count += 1;
      reported += 1;
      capture.sendJson({
        type: "ChatMessage",
        messageId: id,
        sender: senderOf(node),
        text,
        timestamp: Date.now(),
        backlog: !!backlog,
      });
    }
    return count;
  }

  function schedule() {
    if (scanTimer) return;
    scanTimer = setTimeout(() => {
      scanTimer = 0;
      try { scan(false); } catch (error) { /* a malformed node never stops the observer */ }
    }, SCAN_DELAY_MS);
  }

  function findRoot() {
    const input = selectors.input ? document.querySelector(selectors.input) : null;
    if (!input) return null;
    const panel = selectors.panel ? input.closest(selectors.panel) : null;
    if (panel) return panel;
    let node = input;
    for (let depth = 0; depth < selectors.fallbackDepth && node.parentElement; depth++) {
      node = node.parentElement;
    }
    return node;
  }

  function detach() {
    if (observer) observer.disconnect();
    observer = null;
    root = null;
    clearTimeout(scanTimer);
    scanTimer = 0;
  }

  // Messages already in the panel are reported once with backlog: true.
  function attach(raw) {
    try {
      selectors = config(raw);
      if (!selectors.input || !selectors.message) return {ok: false, reason: "no_selectors"};
      const found = findRoot();
      if (!found) return {ok: false, reason: "no_chat_input"};
      if (found === root && observer) return {ok: true, reason: "already_attached", backlog: 0};
      detach();
      root = found;
      observer = new MutationObserver(schedule);
      observer.observe(root, {childList: true, subtree: true, characterData: true});
      const backlog = scan(true);
      capture.sendJson({type: "ChatAttach", wall_ms: Date.now(), backlog,
                        root: root.tagName + (root.getAttribute("role") ? "[" + root.getAttribute("role") + "]" : "")});
      return {ok: true, reason: "attached", backlog};
    } catch (error) {
      detach();
      return {ok: false, reason: "error: " + (error && error.message ? error.message : String(error))};
    }
  }

  function attached() {
    return !!(observer && root && root.isConnected);
  }

  capture.chat = {
    attach,
    detach,
    attached,
    scanNow: () => scan(false),
    stats: () => ({attached: attached(), reported, scans, seen: seenIds.size}),
  };
})();
