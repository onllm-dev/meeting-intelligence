// SPDX-License-Identifier: AGPL-3.0-only
//
// Ollie's camera tile: 1280x720 Canvas 2D, self contained, no dependencies.
//
// The layout is authored in a 640x360 logical space and drawn at 2x, so Meet
// upscales a sharp 720p frame instead of a soft 360p one. Idle and command
// screens morph (Dynamic Island style): the panel rect and the shared
// icon/wordmark/timer interpolate, event bodies slide in. rAF runs only during
// a transition, throttled to about 30 fps, and the at-rest redraw is one frame
// per second (the timer). Nothing here uses shadows, blur or filters: it has
// to stay cheap while a call runs.
//
// window.createTile(canvas, {onFrame}) -> {setState, tick, destroy,
// isRunning}. tick(elapsedSeconds, {bookmarks, actions}) carries the
// meeting-relative clock and the running command counts.
(() => {
  "use strict";
  if (window.createTile) return;

  var W = 640, H = 360, SCALE = 2, DUR = 400, HOLD = 4000;
  // The idle group (icon row, timer, counts) is 144 logical px tall; centring
  // it in the 260 px panel puts its top at (260 - 144) / 2.
  var IDLE_H = 144;
  var FONT = '-apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif';
  var INK = '#F4F3FA', SOFT = '#B9B6CE', WHITE = '#FFFFFF';
  var PANEL = '#131320';
  var CARD = '#1B1B2B', CARD_EDGE = '#6353F9';
  // The app icon, 96x96, embedded so the page needs no fetch.
  var ICON_DATA_URL = 'data:image/png;base64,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';

  var SIZE = {
    idle: { w: 520, h: 260, r: 18 },
    bookmark: { w: 468, h: 248, r: 20 },
    action: { w: 536, h: 292, r: 20 },
    screenshot: { w: 344, h: 280, r: 20 }
  };

  function lerp(a, b, t) { return a + (b - a) * t; }
  function clamp(v, a, b) { return v < a ? a : v > b ? b : v; }
  function ease(t) { t = clamp(t, 0, 1); return t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2; }
  function easeOut(t) { t = clamp(t, 0, 1); return 1 - Math.pow(1 - t, 3); }
  function seg(t, a, b) { return clamp((t - a) / (b - a), 0, 1); }
  /* timer travel: shrinking reaches 70 percent by 0.4 so the big timer is
     clear of incoming text; growing back to idle happens mostly in the
     second half. dir is 1 collapsing, -1 expanding, 0 no change. */
  function timerEase(t, dir) {
    t = clamp(t, 0, 1);
    if (dir > 0) {
      return t <= 0.4 ? 0.7 * easeOut(t / 0.4) : 0.7 + 0.3 * easeOut((t - 0.4) / 0.6);
    }
    return t <= 0.4 ? 0.3 * ease(t / 0.4) : 0.3 + 0.7 * ease((t - 0.4) / 0.6);
  }
  function pad2(n) { return n < 10 ? '0' + n : '' + n; }
  function fmt(s) {
    s = Math.max(0, Math.floor(s || 0));
    var h = Math.floor(s / 3600), m = Math.floor(s / 60) % 60, x = s % 60;
    return h ? h + ':' + pad2(m) + ':' + pad2(x) : pad2(m) + ':' + pad2(x);
  }
  function rectOf(k) { var s = SIZE[k] || SIZE.idle; return { x: (W - s.w) / 2, y: (H - s.h) / 2, w: s.w, h: s.h, r: s.r }; }
  function lerpRect(a, b, t) {
    return { x: lerp(a.x, b.x, t), y: lerp(a.y, b.y, t), w: lerp(a.w, b.w, t), h: lerp(a.h, b.h, t), r: lerp(a.r, b.r, t) };
  }
  function collapseOf(k) { return k === 'idle' ? 0 : 1; }

  window.createTile = function (canvas, opts) {
    opts = opts || {};
    var onFrame = opts.onFrame || function () {};
    // Opaque canvas: no alpha channel to composite, and text stays crisp.
    var ctx = canvas.getContext('2d', {alpha: false});
    canvas.width = W * SCALE; canvas.height = H * SCALE;
    // Draw in the 640x360 logical space at 2x device pixels.
    ctx.setTransform(SCALE, 0, 0, SCALE, 0, 0);
    var HAS_LS = 'letterSpacing' in ctx;
    ctx.imageSmoothingQuality = 'high';

    function rr(x, y, w, h, r) {
      ctx.beginPath();
      ctx.roundRect(x, y, Math.max(0, w), Math.max(0, h), Math.max(0, Math.min(r, Math.min(w, h) / 2)));
    }
    function setFont(size, weight, ls) {
      ctx.font = weight + ' ' + size + 'px ' + FONT;
      if (HAS_LS) ctx.letterSpacing = ls + 'px';
    }
    // Snap a logical coordinate to a whole device pixel so glyphs land on the
    // pixel grid instead of being resampled.
    function snap(v) { return Math.round(v * SCALE) / SCALE; }
    function text(str, x, y, size, weight, color, align, ls) {
      setFont(size, weight, ls || 0);
      ctx.fillStyle = color; ctx.textAlign = align || 'left'; ctx.textBaseline = 'middle';
      ctx.fillText(str, snap(x), snap(y));
    }

    /* --- fake captured slide, drawn once at 2x --- */
    var slide = (function () {
      var cv = document.createElement('canvas');
      cv.width = 336; cv.height = 190;
      var s = cv.getContext('2d');
      s.setTransform(2, 0, 0, 2, 0, 0);
      function bar(x, y, w, h, r, color) {
        s.fillStyle = color; s.beginPath(); s.roundRect(x, y, w, h, r); s.fill();
      }
      bar(0, 0, 168, 95, 5, '#EFEDF7');
      bar(12, 11, 26, 3, 1.5, '#4A3FB0');
      bar(12, 21, 106.6, 8, 2, '#241C68');
      bar(12, 35, 86.4, 3, 1.5, '#A9A3C4');
      bar(12, 44, 69.1, 3, 1.5, '#A9A3C4');
      bar(12, 53, 49, 3, 1.5, '#A9A3C4');
      bar(129, 72, 6, 12, 1, '#3A2F92');
      bar(139, 62, 6, 22, 1, '#4A3FB0');
      bar(149, 54, 6, 30, 1, '#6353F9');
      return cv;
    })();

    var icon = new Image();
    var iconReady = false;
    icon.onload = icon.onerror = function () { iconReady = true; drawFrame(); };
    icon.src = ICON_DATA_URL;

    var elapsed = 0;
    var counts = { bookmarks: 0, actions: 0 };
    var data = {};
    var kind = 'idle';
    var bodies = [{ kind: 'idle', u: 1, u0: 1, u1: 1, w0: 0, w1: 1 }];
    var from = { rect: rectOf('idle'), collapse: 0 };
    var to = { rect: rectOf('idle'), collapse: 0 };
    var start = 0, active = false, tdir = 0;
    var raf = 0, lastDraw = 0, lastSec = -1;
    var holdTimer = 0, iv = 0;
    var current = { kind: 'idle' };
    var renders = 0;
    var destroyed = false;

    function countsText() {
      var b = (counts && counts.bookmarks) || 0, a = (counts && counts.actions) || 0;
      return b + ' bookmark' + (b === 1 ? '' : 's') + ' \u00b7 ' + a + ' action' + (a === 1 ? '' : 's');
    }

    /* --- glyphs, drawn in a normalized 20x20 box --- */
    function glyph(g, x, y, s, color) {
      ctx.save();
      ctx.translate(x - s / 2, y - s / 2);
      ctx.scale(s / 20, s / 20);
      ctx.strokeStyle = color; ctx.lineJoin = 'round'; ctx.lineCap = 'round';
      ctx.beginPath();
      if (g === 'bookmark') {
        ctx.lineWidth = 1.7;
        ctx.moveTo(6, 3.2); ctx.lineTo(14, 3.2);
        ctx.quadraticCurveTo(15, 3.2, 15, 4.2); ctx.lineTo(15, 16.8);
        ctx.lineTo(10, 13.2); ctx.lineTo(5, 16.8); ctx.lineTo(5, 4.2);
        ctx.quadraticCurveTo(5, 3.2, 6, 3.2); ctx.closePath();
      } else if (g === 'check') {
        ctx.lineWidth = 1.9;
        ctx.moveTo(4.5, 10.4); ctx.lineTo(8.2, 14.1); ctx.lineTo(15.8, 6.2);
      } else {
        ctx.lineWidth = 1.7;
        ctx.arc(10, 10, 6.4, 0, Math.PI * 2);
        ctx.moveTo(12.3, 10); ctx.arc(10, 10, 2.3, 0, Math.PI * 2);
      }
      ctx.stroke();
      ctx.restore();
    }
    function eventLabel(p, top, g, name) {
      setFont(13, 400, 2.86);
      var gx = p.x + p.w / 2 - (23 + ctx.measureText(name).width) / 2 + 7.5;
      glyph(g, gx, top, 15, SOFT);
      text(name, gx + 15.5, top, 13, 400, SOFT, 'left', 2.86);
      return gx;
    }

    /* --- bodies --- */
    function drawIdleBody(p, a, off) {
      var top = p.y + (p.h - IDLE_H) / 2 + off, cx = p.x + p.w / 2;
      ctx.globalAlpha = a;
      text(countsText(), cx, top + 134, 20, 400, SOFT, 'center', 0);
    }

    function drawBookmarkBody(p, d, a, off) {
      var cx = p.x + p.w / 2, region = p.h - 78;
      var top = p.y + 52 + (region - 106) / 2 + off;
      ctx.globalAlpha = a;
      eventLabel(p, top + 7.5, 'bookmark', 'BOOKMARK');
      var hy = top + 50.5;
      var head = 'Bookmarked ', time = String(d.time || '00:00');
      setFont(44, 600, -0.35);
      var hw = ctx.measureText(head).width, tw = ctx.measureText(time).width;
      var left = cx - (hw + tw) / 2;
      ctx.fillStyle = INK; ctx.textAlign = 'left'; ctx.textBaseline = 'middle';
      ctx.fillText(head, left, hy);
      // odometer: the time rolls up into place as the body fades in
      var roll = clamp(a, 0, 1);
      ctx.save();
      ctx.beginPath();
      if (roll < 0.999) { ctx.rect(left + hw - 3, hy - 26, tw + 8, 52); ctx.clip(); }
      else { ctx.rect(left + hw - 3, hy - 30, tw + 8, 60); }
      ctx.fillText(time, left + hw, hy + 24 * (1 - roll));
      ctx.restore();
      if (d.by) text('by ' + d.by, cx, top + 96, 20, 400, SOFT, 'center', 0);
    }

    function wrap(str, maxW) {
      var words = String(str || '').split(/\s+/), out = [], cur = '';
      for (var i = 0; i < words.length; i++) {
        var t = cur ? cur + ' ' + words[i] : words[i];
        if (ctx.measureText(t).width > maxW && cur) { out.push(cur); cur = words[i]; }
        else cur = t;
      }
      if (cur) out.push(cur);
      return out.length ? out : [''];
    }

    function drawActionBody(p, d, a, off) {
      var cx = p.x + p.w / 2, region = p.h - 78;
      var cardW = Math.max(180, Math.min(420, p.w - 60));
      setFont(26, 600, -0.1);
      var lines = wrap(d.text || 'Action saved', cardW - 36);
      var cardH = lines.length * 34 + 30;
      var top = p.y + 52 + (region - (15 + 14 + cardH + 12 + 24)) / 2 + off;
      ctx.globalAlpha = a;
      eventLabel(p, top + 7.5, 'check', 'ACTION');
      var cardX = cx - cardW / 2, cardY = top + 29;
      rr(cardX, cardY, cardW, cardH, 12); ctx.fillStyle = CARD; ctx.fill();
      ctx.save();
      rr(cardX, cardY, cardW, cardH, 12); ctx.clip();
      ctx.fillStyle = CARD_EDGE; ctx.fillRect(cardX, cardY, 3, cardH);
      ctx.restore();
      setFont(26, 600, -0.1);
      ctx.fillStyle = INK; ctx.textAlign = 'left'; ctx.textBaseline = 'middle';
      for (var i = 0; i < lines.length; i++) ctx.fillText(lines[i], cardX + 18, cardY + 32 + i * 34);
      if (d.by) text('by ' + d.by, cx, cardY + cardH + 24, 20, 400, SOFT, 'center', 0);
    }

    var lastRing = null;
    function drawScreenshotBody(p, d, a, off) {
      var cx = p.x + p.w / 2, region = p.h - 78;
      var tw = p.w * 0.605, th = tw * 117 / 208;
      var top = p.y + 52 + (region - (15 + 12 + 28 + 14 + th)) / 2 + off;
      ctx.globalAlpha = a;
      setFont(13, 400, 2.86);
      var lx = cx - (23 + ctx.measureText('SCREENSHOT').width) / 2 + 7.5;
      if (a > 0.006 && a < 0.994) {
        lastRing = { r: 8 + a * 14, alpha: Math.sin(Math.PI * a) };
        ctx.save();
        ctx.globalAlpha = lastRing.alpha;
        ctx.strokeStyle = WHITE; ctx.lineWidth = 1.6;
        ctx.beginPath(); ctx.arc(lx, top + 7.5, lastRing.r, 0, Math.PI * 2); ctx.stroke();
        ctx.restore();
      }
      eventLabel(p, top + 7.5, 'target', 'SCREENSHOT');
      text('Screenshot saved ' + (d.time || '00:00'), cx, top + 41, 26, 600, INK, 'center', 0);
      var ty = top + 69;
      var settle = 0.9 + 0.1 * clamp(a, 0, 1);
      var dw = tw * settle, dh = th * settle;
      var dx = cx - dw / 2, dy = ty + (th - dh) / 2;
      ctx.save();
      rr(dx, dy, dw, dh, 5 * settle); ctx.clip();
      ctx.drawImage((d.image && d.image.complete && d.image.naturalWidth) ? d.image : slide, dx, dy, dw, dh);
      ctx.restore();
    }

    function drawBody(b, p) {
      var a = clamp(b.u, 0, 1);
      if (a <= 0.002) return;
      /* incoming rises from 10px below, outgoing slides up 8px as it leaves */
      var off = b.u1 > b.u0 ? 10 * (1 - a) : -8 * (1 - a);
      var d = data[b.kind] || {};
      ctx.save();
      if (b.kind === 'idle') drawIdleBody(p, a, off);
      else if (b.kind === 'bookmark') drawBookmarkBody(p, d, a, off);
      else if (b.kind === 'action') drawActionBody(p, d, a, off);
      else drawScreenshotBody(p, d, a, off);
      ctx.restore();
      ctx.globalAlpha = 1;
    }
    /* stagger: outgoing content leaves in 0 to 0.35, incoming arrives in
       0.45 to 1, so the two never coexist visibly */
    function updateBodies(t) {
      bodies.forEach(function (b) {
        b.u = lerp(b.u0, b.u1, easeOut(seg(t, b.w0, b.w1)));
      });
    }

    /* --- shared chrome: icon, wordmark, timer --- */
    function drawChrome(p, collapse, tcollapse) {
      var c = 1 - Math.pow(1 - clamp(collapse, 0, 1), 2.6);
      var tc = clamp(tcollapse, 0, 1);
      var cx = p.x + p.w / 2, top = p.y + (p.h - IDLE_H) / 2;
      var timerText = fmt(elapsed);
      setFont(26, 600, 0.26);
      var iIconX = cx - (44 + ctx.measureText('Ollie').width) / 2, iRowY = top + 17;
      setFont(60, 600, -0.9);
      var iTimerX = cx - ctx.measureText(timerText).width / 2;
      setFont(13, 600, -0.195);
      var hTimerX = p.x + p.w - 22 - ctx.measureText(timerText).width;
      var hRowY = p.y + 29;
      var ix = lerp(iIconX, p.x + 22, c), iy = lerp(iRowY - 17, p.y + 20, c), isz = lerp(34, 18, c);
      ctx.save();
      rr(ix, iy, isz, isz, isz * 0.22); ctx.clip();
      if (iconReady) ctx.drawImage(icon, ix, iy, isz, isz);
      else { ctx.fillStyle = '#241C68'; ctx.fillRect(ix, iy, isz, isz); }
      ctx.restore();
      text('Ollie', lerp(iIconX + 44, p.x + 48, c), lerp(iRowY, hRowY, c),
        lerp(26, 13, c), 600, INK, 'left', lerp(0.26, 0.13, c));
      text(timerText, lerp(iTimerX, hTimerX, tc), lerp(top + 78, hRowY, tc),
        lerp(60, 13, tc), 600, INK, 'left', lerp(-0.9, -0.195, tc));
    }

    /* --- one frame --- */
    function paint(panel, collapse, list, tcollapse) {
      ctx.globalAlpha = 1;
      lastRing = null;
      // One full-frame background; the panel rect only drives content layout.
      var g = ctx.createLinearGradient(0, 0, W, H);
      g.addColorStop(0, '#17172A'); g.addColorStop(1, PANEL);
      ctx.fillStyle = g; ctx.fillRect(0, 0, W, H);
      list.slice().sort(function (x, y) { return x.u1 - y.u1; }).forEach(function (b) { drawBody(b, panel); });
      drawChrome(panel, collapse, tcollapse);
      ctx.globalAlpha = 1;
    }

    function liveAt(now) {
      if (!active) return { rect: to.rect, collapse: to.collapse, t: 1, tcollapse: to.collapse };
      var p = clamp((now - start) / DUR, 0, 1);
      var e = ease(p);
      return {
        rect: lerpRect(from.rect, to.rect, e),
        collapse: lerp(from.collapse, to.collapse, e),
        t: p,
        tcollapse: lerp(from.collapse, to.collapse, timerEase(p, tdir))
      };
    }
    function drawFrame() {
      if (destroyed) return;
      var live = liveAt(performance.now());
      updateBodies(live.t);
      paint(live.rect, live.collapse, bodies, live.tcollapse);
      lastSec = Math.floor(elapsed);
      renders += 1;
      onFrame();
    }
    function step() {
      raf = 0;
      var now = performance.now();
      if (lastDraw && now - lastDraw < 33) { raf = requestAnimationFrame(step); return; }
      lastDraw = now;
      if (active && now - start >= DUR) {
        active = false;
        bodies = bodies.filter(function (b) { return b.u1 > 0; });
        bodies.forEach(function (b) { b.u = 1; b.u0 = 1; b.u1 = 1; b.w0 = 0; b.w1 = 1; });
      }
      drawFrame();
      if (active) raf = requestAnimationFrame(step);
      else { raf = 0; lastDraw = 0; }
    }
    function startLoop() {
      if (raf) return;
      lastDraw = 0;
      raf = requestAnimationFrame(step);
    }
    /* retarget mid-transition: freeze each body at its current value, then
       re-aim. Incoming bodies keep their window, outgoing ones leave fast. */
    function retarget(next) {
      var found = false;
      bodies.forEach(function (b) {
        if (b.kind === next) found = true;
        b.u0 = b.u;
        b.u1 = b.kind === next ? 1 : 0;
        b.w0 = 0;
        b.w1 = b.u1 > b.u0 ? 1 : 0.35;
      });
      if (!found) bodies.push({ kind: next, u: 0, u0: 0, u1: 1, w0: 0.45, w1: 1 });
    }
    function scheduleHold() {
      clearTimeout(holdTimer);
      if (kind === 'idle') return;
      holdTimer = setTimeout(function () { setState({ kind: 'idle' }); }, HOLD);
    }
    function setState(obj) {
      if (destroyed) return Object.assign({}, current);
      obj = (obj && obj.kind) ? obj : { kind: 'idle' };
      var next = obj.kind;
      data[next] = obj;
      current = Object.assign({}, obj);
      if (!active && next === kind) { drawFrame(); scheduleHold(); return Object.assign({}, current); }
      var now = performance.now();
      var live = liveAt(now);
      updateBodies(live.t);
      from = { rect: live.rect, collapse: live.collapse };
      to = { rect: rectOf(next), collapse: collapseOf(next) };
      tdir = collapseOf(next) > live.collapse ? 1 : collapseOf(next) < live.collapse ? -1 : 0;
      start = now; active = true; kind = next;
      retarget(next);
      scheduleHold();
      startLoop();
      return Object.assign({}, current);
    }
    function tick(elapsedSeconds, nextCounts) {
      if (typeof elapsedSeconds === 'number' && isFinite(elapsedSeconds)) elapsed = elapsedSeconds;
      if (nextCounts) counts = nextCounts;
    }
    iv = setInterval(function () {
      if (active) return;
      if (Math.floor(elapsed) !== lastSec) drawFrame();
    }, 1000);
    drawFrame();
    return {
      setState: setState,
      tick: tick,
      destroy: function () {
        destroyed = true;
        if (raf) cancelAnimationFrame(raf);
        raf = 0;
        clearTimeout(holdTimer);
        clearInterval(iv);
      },
      isRunning: function () { return !!raf; },
      state: function () { return Object.assign({}, current); },
      renders: function () { return renders; }
    };
  };
})();
