#!/usr/bin/env python3

# DT Mini Browser Server
# Copyright (C) 2026 DanlTech
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""
DT Mini Browser Server - Server-seitig rendernder Browser-Server (Playwright + aiohttp)

Der Server laedt Seiten in einem echten Chromium (inkl. JS/CSS), liest das fertige
Layout aus und schickt dem Client eine kompakte "Display List" als gzip-JSON.
Der Client (Android) zeichnet sie nur noch.

Endpunkte (alle GET, Antwort = JSON "Seitenzustand", ausser /img und /ping):
  /ping
  /load?url=..&w=360&h=640&dpr=1.5[&sid=..]   Seite laden (legt Sitzung an, falls sid fehlt)
  /tap?sid=..&x=..&y=..                       Tap an Seitenkoordinate (CSS-px)
  /type?sid=..&t=text[&enter=1]               Text ins fokussierte Feld (ersetzt Inhalt)
  /back?sid=..                                Zurueck
  /state?sid=..                               Aktuellen Zustand neu auslesen (z.B. nach JS-Updates)
  /img?sid=..&id=..&tw=320&q=40               Bild verkleinert als JPEG/PNG (204 = nicht darstellbar)

Seitenzustand:
  {"v":1,"sid":"..","url":"..","title":"..","w":360,"h":4200,"bg":4294967295,
   "items":[...],"focus":null|{"type":"text","value":"..","ph":".."}, "err":".." (optional)}

Display-List-Items (Koordinaten in CSS-px, Seitenkoordinaten; Farben = ARGB als unsigned int):
  ["r", x,y,w,h, argb, radius]                         gefuelltes Rechteck (auch Rahmenlinien)
  ["t", x,y,w,h, text, argb, fontPx, flags, blockId]   eine Textzeile; flags: 1 fett, 2 kursiv,
                                                        4 unterstrichen, 8 durchgestrichen, 16 monospace;
                                                        blockId: gleiche Zahl = gleicher Absatz/Block
                                                        (damit der Client beim Kopieren richtig umbricht)
  ["i", x,y,w,h, imgId, mode(0 strecken,1 cover) [,[cx,cy,cw,ch]]]   Bild (optional mit Clip-Rechteck)
  ["a", x,y,w,h, href, linkText]                       Link-Bereich (linkText = sichtbarer Linktext)
  ["f", x,y,w,h, kind, text, checked, isPlaceholder, argb, fontPx]   Formularfeld
Reihenfolge = Zeichenreihenfolge (spaetere Items liegen oben).

Umgebungsvariablen: MINI_PORT, MINI_HOST, MINI_CHROME (Pfad zu chromium), MINI_LOCALE,
                    MINI_FALLBACK_LANG (en|de, default en), MINI_SHOT=0 (kein Referenz-Screenshot),
                    MINI_ALLOW_PRIVATE=1 (interne Adressen erlauben),
                    MINI_TOKEN (Auth-Token), MINI_SSL=1 (HTTPS), MINI_SETUP=1 (Zertifikat/Token/QR in minifiles/),
                    MINI_FILES (Ordner fuer Zertifikat/QR, default minifiles)
Client kann ?lang=de|en senden; sonst MINI_FALLBACK_LANG.
"""

import asyncio
import re
import base64
import hmac
import gzip
import io
import ipaddress
import json
import logging
import os
import socket
import textwrap
import time
import uuid
from pathlib import Path
from urllib.parse import quote, unquote_to_bytes, urlparse, urlsplit, urlunsplit

from aiohttp import web
from PIL import Image
from playwright.async_api import async_playwright

from i18n import t, normalize_lang, FALLBACK_LANG

HOST = os.environ.get("MINI_HOST", "0.0.0.0")
PORT = int(os.environ.get("MINI_PORT", "8080"))
CHROME = os.environ.get("MINI_CHROME", "")
LOCALE = os.environ.get("MINI_LOCALE", "en-US")
# Debug-Modus (Standard: aus): ausfuehrliche Logs mit URLs + Debug-Dateien in debug/
MINI_DEBUG = os.environ.get("MINI_DEBUG", "0") == "1"
SHOT = MINI_DEBUG and os.environ.get("MINI_SHOT", "1") != "0"
# Cookie-Banner automatisch ablehnen/ausblenden (0 = aus)
MINI_COOKIES = os.environ.get("MINI_COOKIES", "1") != "0"
# Automatisch App-Banner/Popups mit "Nein, danke"-Knopf wegklicken (0 = aus).
MINI_AUTOCLOSE = os.environ.get("MINI_AUTOCLOSE", "1") != "0"
# Komma-getrennte Hosts (Suffix-Match), "*" = alle Seiten
MINI_AUTOCLOSE_HOSTS = [h.strip().lower() for h in os.environ.get("MINI_AUTOCLOSE_HOSTS", "willhaben.at").split(",") if h.strip()]
# MINI_ALLOW_PRIVATE=1 erlaubt private/interne Zieladressen (Standard: blockiert)
ALLOW_PRIVATE = os.environ.get("MINI_ALLOW_PRIVATE") == "1"
MAX_SESSIONS = 4
IDLE_SECONDS = 600
DEBUG_DIR = Path("debug")
DEBUG_DIR.mkdir(exist_ok=True)
STATES_DIR = Path("states")
STATES_DIR.mkdir(exist_ok=True)
DOWNLOADS_DIR = Path("downloads")
DOWNLOADS_DIR.mkdir(exist_ok=True)
MAX_DOWNLOAD_MB = 80

# Sicherheit: Token + optionales TLS (Zertifikat in minifiles/)
# MINI_TOKEN: wenn gesetzt, muss Client Header X-Mini-Token oder ?token= mitschicken
# MINI_SSL=1: HTTPS mit server.crt/server.key (werden ggf. auto-generiert)
# MINI_SETUP=1 (default): Token/Zertifikat/QR in minifiles/ anlegen falls fehlend
MINI_FILES = Path(os.environ.get("MINI_FILES", "minifiles"))
MINI_TOKEN = os.environ.get("MINI_TOKEN", "").strip()
MINI_SSL = os.environ.get("MINI_SSL", "0") == "1"
MINI_SETUP = os.environ.get("MINI_SETUP", "1") != "0"
# Oeffentliche Adresse fuer QR/Setup (Host-LAN-IP oder Domain). In Docker sonst nur Container-IP!
# Beispiel: MINI_PUBLIC_HOST=192.168.1.50   oder   MINI_PUBLIC_URL=https://192.168.1.50:8080
MINI_PUBLIC_HOST = os.environ.get("MINI_PUBLIC_HOST", "").strip()
MINI_PUBLIC_URL = os.environ.get("MINI_PUBLIC_URL", "").strip().rstrip("/")
SSL_CERT_FILE = MINI_FILES / "server.crt"
SSL_KEY_FILE = MINI_FILES / "server.key"
TOKEN_FILE = MINI_FILES / "token.txt"
SETUP_FILE = MINI_FILES / "setup.txt"

# Fallback, wird beim Start durch echte Chromium-Version ersetzt
CHROME_VER = "156.0.0.0"
UA_PRODUCT = "DTMiniBrowser-Beta/1.0-r4"
DTMB_VER = "beta1.0-r4"

def build_ua(android_ver="13", model="Pixel 7"):
    """Baut einen Mobile-Chrome-UA mit echter Chrome-Version + Client-Gerätedaten."""
    model = (model or "Pixel 7").replace(";", " ").strip()[:40] or "Pixel 7"
    android_ver = (android_ver or "13").strip()[:12] or "13"
    return (f"Mozilla/5.0 (Linux; Android {android_ver}; {model}) "
            f"AppleWebKit/537.36 (KHTML, like Gecko) "
            f"Chrome/{CHROME_VER} Mobile Safari/537.36 {UA_PRODUCT}")

def google_ua():
    """Konsistenter, moderner UA nur fuer Google-Seiten (ohne Zusatz-Token, aktuelles Android)."""
    return (f"Mozilla/5.0 (Linux; Android 14; Pixel 7) AppleWebKit/537.36 "
            f"(KHTML, like Gecko) Chrome/{CHROME_VER} Mobile Safari/537.36")

def is_google_host(host):
    return bool(re.search(r"(^|\.)(google\.[a-z.]+|gstatic\.com|googleapis\.com|youtube\.com)$", host or ""))

UA = build_ua()  # Default bis Client-Daten kommen
BLOCK_HOSTS = ("doubleclick.net", "googlesyndication.com", "google-analytics.com",
               "googletagmanager.com", "googleadservices.com", "adservice.google.",
               "facebook.net", "taboola.com", "outbrain.com", "scorecardresearch.com",
               "hotjar.com", "criteo.", "adnxs.com", "amazon-adsystem.com")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("mini")
log.setLevel(logging.DEBUG if MINI_DEBUG else logging.INFO)

# --------------------------------------------------------------------------- JS im Browser

INIT_JS = r"""
(() => {
  document.addEventListener('click', e => {
    const a = e.target && e.target.closest && e.target.closest('a[target]');
    if (a) a.target = '_self';
  }, true);
  window.open = (u) => { if (u) location.href = u; return null; };
})();
"""

COOKIE_JS = r"""
(() => {
  const REJ = /^(alle )?(ablehnen|nur (notwendige|erforderliche|essenzielle)|notwendige( cookies)? (akzeptieren|zulassen)|reject( all)?|decline|deny|refuse|only (necessary|essential)|necessary only|continue without accepting|weiter ohne zustimmung|ohne zustimmung fortfahren)\b/i;
  const SEL = '#onetrust-reject-all-handler,#CybotCookiebotDialogBodyButtonDecline,.fc-cta-do-not-consent,#didomi-notice-disagree-button,.cmp-button-reject,[data-testid="uc-deny-all-button"],button[id*="reject" i],button[class*="reject" i],button[aria-label*="reject" i],button[aria-label*="ablehnen" i]';
  const BOX = '[id*="cookie" i],[class*="cookie" i],[id*="consent" i],[class*="consent" i],[id*="onetrust" i],[id*="cmp" i],[class*="cmp-" i],[id*="sp_message" i],[id*="didomi" i],[id*="usercentrics" i],[role="dialog"],[aria-modal="true"]';
  const tryReject = () => {
    try {
      let b = document.querySelector(SEL);
      if (!b) {
        for (const box of document.querySelectorAll(BOX)) {
          const cs = getComputedStyle(box);
          if (cs.display === 'none' || cs.visibility === 'hidden') continue;
          for (const el of box.querySelectorAll('button,a,[role=button],input[type=button],input[type=submit]')) {
            const t = (el.innerText || el.value || el.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim();
            if (t.length < 40 && REJ.test(t)) { b = el; break; }
          }
          if (b) break;
        }
      }
      if (b) { b.click(); return true; }
    } catch (e) {}
    return false;
  };
  let n = 0;
  const iv = setInterval(() => { if (tryReject() || ++n > 12) clearInterval(iv); }, 700);
  document.addEventListener('DOMContentLoaded', tryReject);
})();
"""

POPUP_JS = r"""
(() => {
  const HOSTS = %s;
  const host = location.hostname.toLowerCase();
  if (!HOSTS.includes('*') && !HOSTS.some(h => host === h || host.endsWith('.' + h))) return;
  const NO = /^(nein,? ?danke!?|no,? ?thanks!?|not now|nicht jetzt|vielleicht sp[aä]ter|maybe later)$/i;
  const fixedRoot = (el) => {
    for (let e = el; e && e !== document.body; e = e.parentElement) {
      const p = getComputedStyle(e).position;
      if (p === 'fixed' || p === 'sticky') return e;
    }
    return null;
  };
  const tick = () => {
    try {
      for (const el of document.querySelectorAll('a,button,[role=button],div,span,p')) {
        if (el.children.length > 1) continue;
        const t = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
        if (!t || t.length > 20 || !NO.test(t)) continue;
        const root = fixedRoot(el);
        if (!root) continue;
        if (root.dataset.miniClosed) {
          root.style.setProperty('display', 'none', 'important');   // Klick wirkungslos -> ausblenden
          continue;
        }
        root.dataset.miniClosed = '1';
        (el.closest('a,button,[role=button]') || el).click();
      }
    } catch (e) {}
  };
  let n = 0;
  const iv = setInterval(() => { tick(); if (++n > 40) clearInterval(iv); }, 500);
})();
"""

EXTRACT_JS = r"""
async () => {
  let items = [];
  const sx = scrollX, sy = scrollY, R = Math.round;
  const VW = innerWidth, VH = innerHeight;
  // Zu kleine fixed/sticky-Overlays (willhaben-App-Banner: weisser Kasten mit festem height/max-height
  // und overflow:hidden, Inhalt wie Knopf und "Nein, danke" ragt raus): Begrenzung aufheben.
  try {
    const fx = [];
    for (const e of document.body.querySelectorAll('*')) {
      const ps = getComputedStyle(e).position;
      if (ps === 'fixed' || ps === 'sticky') fx.push(e);
    }
    for (const root of fx) {
      for (const e of [root, ...root.querySelectorAll('*')]) {
        const c = getComputedStyle(e);
        if ((c.overflowY === 'hidden' || c.overflowY === 'clip') && c.display !== 'inline' &&
            e.scrollHeight > e.clientHeight + 2 && e.clientHeight > 0) {
          e.style.setProperty('height', 'auto', 'important');
          e.style.setProperty('max-height', 'none', 'important');
          e.style.setProperty('overflow', 'visible', 'important');
        }
      }
    }
  } catch (err) {}
  // Overflow-Vollinhalt-Fix hilft Wikipedia, zerlegt aber Amazon-Layout → nur nicht-Amazon
  const expandScrollOverflow = !/amazon\./i.test(location.hostname || '');
  const SKIP = new Set(['script','style','noscript','template','iframe','video','audio',
                        'canvas','object','embed','head','link','meta','title']);

  // Block-ID: Text im selben Block-Element (Absatz, Listenpunkt, ...) bekommt dieselbe Nummer.
  let blk = 0, blkN = 0;

  const cache = new Map();
  const cv = document.createElement('canvas'); cv.width = cv.height = 1;
  const cx = cv.getContext('2d', {willReadFrequently: true});
  const col = (s) => {
    if (!s || s === 'transparent' || s === 'rgba(0, 0, 0, 0)') return 0;
    let v = cache.get(s);
    if (v !== undefined) return v;
    cx.clearRect(0, 0, 1, 1); cx.fillStyle = '#000'; cx.fillStyle = s; cx.fillRect(0, 0, 1, 1);
    const d = cx.getImageData(0, 0, 1, 1).data;
    v = ((d[3] << 24) | (d[0] << 16) | (d[1] << 8) | d[2]) >>> 0;
    cache.set(s, v);
    return v;
  };
  const inter = (a, c) => {
    if (!c) return a;
    const x1 = Math.max(a[0], c[0]), y1 = Math.max(a[1], c[1]);
    const x2 = Math.min(a[0] + a[2], c[0] + c[2]), y2 = Math.min(a[1] + a[3], c[1] + c[3]);
    return (x2 > x1 && y2 > y1) ? [x1, y1, x2 - x1, y2 - y1] : null;
  };
  const box = (el) => { const b = el.getBoundingClientRect(); return [b.x + sx, b.y + sy, b.width, b.height]; };
  const rect = (bx, clip, argb, rad) => {
    const v = inter(bx, clip);
    if (!v) return;
    items.push(['r', R(v[0]), R(v[1]), Math.max(1, R(v[2])), Math.max(1, R(v[3])), argb, R(rad || 0)]);
  };

  const absUrl = (u) => {
    if (!u || u.startsWith('data:') || u.startsWith('blob:') || u.startsWith('http')) return u;
    try { return new URL(u, document.baseURI).href; } catch (e) { return u; }
  };

  // ---- Hilfsfunktionen fuer CSS-Werte (Hintergrundbilder, object-position, ...)
  const splitTop = (s) => {            // an Kommas auf oberster Ebene trennen
    const out = []; let depth = 0, q = '', cur = '';
    s = s || '';
    for (let i = 0; i < s.length; i++) {
      const ch = s[i];
      if (q) { cur += ch; if (ch === '\\') cur += s[++i] || ''; else if (ch === q) q = ''; continue; }
      if (ch === '"' || ch === "'") { q = ch; cur += ch; continue; }
      if (ch === '(') depth++; else if (ch === ')') depth--;
      if (ch === ',' && depth === 0) { out.push(cur.trim()); cur = ''; } else cur += ch;
    }
    if (cur.trim()) out.push(cur.trim());
    return out;
  };
  const tokens = (s) => {              // an Leerzeichen auf oberster Ebene trennen
    const out = []; let depth = 0, cur = '';
    for (const ch of (s || '').trim()) {
      if (ch === '(') depth++; else if (ch === ')') depth--;
      if (/\s/.test(ch) && depth === 0) { if (cur) out.push(cur); cur = ''; } else cur += ch;
    }
    if (cur) out.push(cur);
    return out;
  };
  const evalLen = (tok, base) => {     // px / % / calc(..) -> px; null bei auto/unbekannt
    if (!tok || tok === 'auto') return null;
    const re = /([+-]?)\s*(\d*\.?\d+(?:e[+-]?\d+)?)(%|px)?/gi;
    let m, tot = 0, any = false;
    while ((m = re.exec(tok))) {
      let v = parseFloat(m[2]); if (m[1] === '-') v = -v;
      tot += m[3] === '%' ? base * v / 100 : v; any = true;
    }
    return any ? tot : null;
  };
  const pick = (arr, i) => arr[i % arr.length];
  const inset = (bx, mode, cs) => {    // border-/padding-/content-box eines Elements
    if (!mode || mode === 'border-box' || mode === 'text') return bx;
    const pf = (p) => parseFloat(cs[p]) || 0;
    let l = pf('borderLeftWidth'), t = pf('borderTopWidth'), r = pf('borderRightWidth'), b = pf('borderBottomWidth');
    if (mode === 'content-box') {
      l += pf('paddingLeft'); t += pf('paddingTop'); r += pf('paddingRight'); b += pf('paddingBottom');
    }
    return [bx[0] + l, bx[1] + t, Math.max(0, bx[2] - l - r), Math.max(0, bx[3] - t - b)];
  };

  // Natuerliche Bildgroesse (fuer Sprites): sofort, wenn im Cache; sonst nachladen + zweiter Durchlauf
  const nat = new Map();
  const pendingImgs = new Map();
  const natural = (u) => {
    if (nat.has(u)) return nat.get(u);
    if (pendingImgs.has(u)) return null;
    const im = new Image();
    im.src = u;
    if (im.complete) {
      const v = im.naturalWidth > 0 && im.naturalHeight > 0 ? [im.naturalWidth, im.naturalHeight] : null;
      nat.set(u, v);
      return v;
    }
    pendingImgs.set(u, im);
    return null;
  };

  // Bild-Item; Clip nur wenn das Bild ueber den sichtbaren Bereich hinausragt
  const pushImg = (u, x, y, w, h, mode, vis) => {
    const it = ['i', R(x), R(y), Math.max(1, R(w)), Math.max(1, R(h)), absUrl(u), mode];
    const inside = vis[0] <= x + 0.5 && vis[1] <= y + 0.5 &&
                   x + w <= vis[0] + vis[2] + 0.5 && y + h <= vis[1] + vis[3] + 0.5;
    if (!inside) it.push([R(vis[0]), R(vis[1]), R(vis[2]), R(vis[3])]);
    items.push(it);
  };

  // (Ggf. gekacheltes) Bild platzieren. orig = Positionierungsbereich, vis = sichtbarer Bereich
  const placeTiles = (u, orig, vis, tw, th, px, py, rx, ry) => {
    const rng = (p, t, lo, hi, rep) => {
      if (!rep) return [p];
      const k0 = Math.floor((lo - p) / t), k1 = Math.ceil((hi - p) / t) - 1;
      const out = [];
      for (let k = k0; k <= k1; k++) { out.push(p + k * t); if (out.length > 40) break; }
      return out;
    };
    const xr = rng(px, tw, vis[0] - orig[0], vis[0] + vis[2] - orig[0], rx);
    const yr = rng(py, th, vis[1] - orig[1], vis[1] + vis[3] - orig[1], ry);
    if (xr.length * yr.length > 36) return;   // feine Muster-Kacheln: nicht darstellbar -> weglassen
    for (const yy of yr) for (const xx of xr) {
      const X = orig[0] + xx, Y = orig[1] + yy;
      if (X + tw <= vis[0] + 0.5 || X >= vis[0] + vis[2] - 0.5 ||
          Y + th <= vis[1] + 0.5 || Y >= vis[1] + vis[3] - 0.5) continue;
      pushImg(u, X, Y, tw, th, 0, vis);
    }
  };

  // ---- Icons: Inline-SVG -> data:-URL (Server rastert), Icon-Fonts -> per Canvas zeichnen
  try { await Promise.race([document.fonts.ready, new Promise(r => setTimeout(r, 1500))]); } catch (e) {}
  const extSvg = new Map(), pendingSvg = new Set();
  const PROPS = ['fill','fill-opacity','fill-rule','stroke','stroke-width','stroke-opacity','stroke-linecap',
                 'stroke-linejoin','stroke-dasharray','opacity','display','visibility','stop-color','stop-opacity'];
  const svgItem = (el, cs, bx, clip) => {
    const v = inter(bx, clip);
    if (!v || bx[2] < 4 || bx[3] < 4) return;
    const c = el.cloneNode(true);
    const src = [el, ...el.querySelectorAll('*')], dst = [c, ...c.querySelectorAll('*')];
    for (let i = 0; i < src.length; i++) {
      if (src[i] !== el && src[i].closest('defs,symbol')) continue;
      const st = getComputedStyle(src[i]);
      for (const p of PROPS) dst[i].style.setProperty(p, st.getPropertyValue(p));
    }
    // <use>-Ziele ausserhalb dieses SVG (Spritesheet im Dokument oder externe Datei) mit einbetten
    const defs = document.createElementNS('http://www.w3.org/2000/svg', 'defs');
    const seen = new Set();
    const addRefs = (root, doc, base) => {
      for (const u of root.querySelectorAll('use')) {
        const href = u.getAttribute('href') || u.getAttribute('xlink:href') || '';
        const k = href.indexOf('#');
        if (k < 0) continue;
        const file = k > 0 ? absUrl(href.slice(0, k)) : base, id = href.slice(k + 1);
        let d = doc;
        if (file !== base) {
          d = extSvg.get(file);
          if (d === undefined) { pendingSvg.add(file); continue; }
        }
        u.removeAttribute('xlink:href'); u.setAttribute('href', '#' + id);
        if (!d || seen.has(id)) continue;
        const target = d.getElementById(id);
        if (!target || el.contains(target)) continue;
        seen.add(id);
        const tc = target.cloneNode(true);
        defs.appendChild(tc);
        addRefs(tc, d, file);
      }
    };
    addRefs(c, document, '');
    if (defs.firstChild) c.insertBefore(defs, c.firstChild);
    if (!c.getAttribute('viewBox')) c.setAttribute('viewBox', '0 0 ' + bx[2] + ' ' + bx[3]);
    c.setAttribute('width', bx[2]); c.setAttribute('height', bx[3]);
    c.style.color = cs.color;
    const xml = new XMLSerializer().serializeToString(c);
    if (xml.length > 100000) return;
    pushImg('data:image/svg+xml,' + encodeURIComponent(xml), bx[0], bx[1], bx[2], bx[3], 0, v);
  };

  const PUA = /^[\uE000-\uF8FF\u{F0000}-\u{10FFFD}]+$/u;
  const LIGA = /material ?(icons|symbols)/i;
  const glyph = (ch, st, bx, clip) => {
    const v = inter(bx, clip);
    if (!v || bx[2] < 4 || bx[3] < 4 || bx[2] > 200 || bx[3] > 200) return;
    const g = document.createElement('canvas');
    g.width = Math.ceil(bx[2] * 3); g.height = Math.ceil(bx[3] * 3);
    const gx = g.getContext('2d');
    gx.font = st.fontStyle + ' ' + st.fontWeight + ' ' + (parseFloat(st.fontSize) || 16) * 3 + 'px ' + st.fontFamily;
    gx.fillStyle = st.color; gx.textAlign = 'center'; gx.textBaseline = 'middle';
    gx.fillText(ch, g.width / 2, g.height / 2);
    pushImg(g.toDataURL(), bx[0], bx[1], bx[2], bx[3], 0, v);
  };
  const pseudoIcons = (el, bx, clip) => {
    for (const p of ['::before', '::after']) {
      const st = getComputedStyle(el, p);
      const m = /^["'](.*)["']$/.exec(st.content || '');
      if (!m || !PUA.test(m[1])) continue;
      const s = parseFloat(st.fontSize) || 16;
      // Position des Pseudo-Elements ist nicht abfragbar: am Anfang/Ende des Elements zentrieren
      const w = el.textContent.trim() ? Math.min(s, bx[2]) : bx[2];
      glyph(m[1], st, [p === '::before' ? bx[0] : bx[0] + bx[2] - w, bx[1], w, bx[3]], clip);
    }
  };

  // Alle url()-Hintergrundebenen eines Elements (background-size/-position/-repeat/-origin/-clip)
  const bgImages = (cs, bx, clip) => {
    const bi = cs.backgroundImage;
    if (!bi || bi === 'none' || !bi.includes('url(')) return;
    const layers = splitTop(bi), n = layers.length;
    const sizes = splitTop(cs.backgroundSize || 'auto'), poss = splitTop(cs.backgroundPosition || '0% 0%'),
          reps = splitTop(cs.backgroundRepeat || 'repeat'), origins = splitTop(cs.backgroundOrigin || 'padding-box'),
          clips = splitTop(cs.backgroundClip || 'border-box');
    for (let i = n - 1; i >= 0; i--) {          // letzte Ebene liegt ganz unten
      const m = /url\(\s*(["']?)(.*?)\1\s*\)/.exec(layers[i]);
      if (!m || !m[2]) continue;
      const u = absUrl(m[2]);
      const orig = inset(bx, pick(origins, i), cs);
      const vis = inter(inset(bx, pick(clips, i), cs), clip);
      if (!vis || orig[2] < 1 || orig[3] < 1) continue;
      const st = tokens(pick(sizes, i));
      const pt = tokens(pick(poss, i));
      const pxTok = pt[0] || '0%', pyTok = pt[1] || '50%';
      const kw = (st[0] === 'cover' || st[0] === 'contain') ? st[0] : '';
      const big = orig[2] >= 16 && orig[3] >= 16;
      let tw, th;
      if (kw) {
        if (kw === 'cover' && pxTok === '50%' && pyTok === '50%') {   // zentriert: Client macht Cover selbst
          pushImg(u, orig[0], orig[1], orig[2], orig[3], 1, vis);
          continue;
        }
        const nz = natural(u);
        if (!nz) { if (big) pushImg(u, orig[0], orig[1], orig[2], orig[3], kw === 'cover' ? 1 : 0, vis); continue; }
        const s = kw === 'cover' ? Math.max(orig[2] / nz[0], orig[3] / nz[1])
                                 : Math.min(orig[2] / nz[0], orig[3] / nz[1]);
        tw = nz[0] * s; th = nz[1] * s;
      } else {
        let sw = evalLen(st[0], orig[2]), sh = evalLen(st[1] || 'auto', orig[3]);
        if (sw === null || sh === null) {
          const nz = natural(u);
          if (!nz) { if (big) pushImg(u, orig[0], orig[1], orig[2], orig[3], 0, vis); continue; }
          if (sw === null && sh === null) { sw = nz[0]; sh = nz[1]; }
          else if (sw === null) sw = sh * nz[0] / nz[1];
          else sh = sw * nz[1] / nz[0];
        }
        tw = sw; th = sh;
      }
      if (!(tw >= 1 && th >= 1)) continue;
      const px = evalLen(pxTok, orig[2] - tw) ?? 0, py = evalLen(pyTok, orig[3] - th) ?? 0;
      const rt = tokens(pick(reps, i));
      let rx, ry;
      if (rt[0] === 'repeat-x') { rx = true; ry = false; }
      else if (rt[0] === 'repeat-y') { rx = false; ry = true; }
      else { rx = rt[0] !== 'no-repeat'; ry = (rt[1] || rt[0]) !== 'no-repeat'; }
      placeTiles(u, orig, vis, tw, th, px, py, rx, ry);
    }
  };

  const text = (node, cs, clip) => {
    const raw = node.nodeValue;
    if (!raw || !raw.trim()) return;
    const color = col(cs.color);
    if (!(color >>> 24)) return;
    const word = raw.trim();
    if (PUA.test(word) || LIGA.test(cs.fontFamily)) {
      const r = document.createRange(); r.selectNodeContents(node);
      const b = r.getBoundingClientRect();
      glyph(word, cs, [b.x + sx, b.y + sy, b.width, b.height], clip);
      return;
    }
    const fs = parseFloat(cs.fontSize) || 16;
    let flags = 0;
    if (parseInt(cs.fontWeight) >= 600 || cs.fontWeight === 'bold') flags |= 1;
    if (cs.fontStyle === 'italic' || cs.fontStyle === 'oblique') flags |= 2;
    const td = cs.textDecorationLine || '';
    if (td.includes('underline')) flags |= 4;
    if (td.includes('line-through')) flags |= 8;
    if (/mono|courier|consolas/i.test(cs.fontFamily)) flags |= 16;
    const tt = cs.textTransform;
    const fixCase = (s) => {
      if (tt === 'uppercase') return s.toUpperCase();
      if (tt === 'lowercase') return s.toLowerCase();
      if (tt === 'capitalize') return s.replace(/(^|\s)(\S)/g, (a, b, c) => b + c.toUpperCase());
      return s;
    };
    // Wichtig: Box = exakt von erstem bis letztem WORT. Die Range-Rects enthalten sonst
    // Leerzeichen am Rand (vor/nach <b>, <a>, ...) und der Client wuerde den (getrimmten)
    // Text auf diese zu breite Box strecken -> Woerter kleben aneinander. Der Client skaliert
    // die Textbreite selbst auf die Box, daher darf hier KEIN Extra-Padding drauf.
    const range = document.createRange();
    range.selectNodeContents(node);
    let rects = [];
    try { rects = Array.from(range.getClientRects()); } catch (e) {}
    const words = [];
    const re = /\S+/g; let m;
    while ((m = re.exec(raw))) {
      range.setStart(node, m.index); range.setEnd(node, m.index + m[0].length);
      const rr = range.getBoundingClientRect();
      if (rr.width >= 0.5 && rr.height >= 1)
        words.push({t: m[0], top: rr.top, left: rr.left, right: rr.right, bottom: rr.bottom, used: false});
    }
    if (!words.length) return;
    const emit = (left, top, right, height, lw) => {
      const bl = [left + sx, top + sy, right - left, height];
      if (!inter(bl, clip)) return;
      const s = fixCase(lw.map(w => w.t).join(' '));
      items.push(['t', R(bl[0]), R(bl[1]), Math.max(1, R(bl[2])), R(bl[3]), s, color, Math.round(fs * 10) / 10, flags, blk]);
    };
    if (rects.length > 0 && rects.length <= 40) {
      for (const r of rects) {
        if (r.width < 0.5 || r.height < 1) continue;
        const midY = r.top + r.height * 0.5;
        const lw = words.filter(w => !w.used && w.top < midY && w.bottom > midY &&
                                     w.left < r.right + 2 && w.right > r.left - 2);
        if (!lw.length) continue;
        lw.sort((a, b) => a.left - b.left);
        let right = -Infinity;
        for (const w of lw) { w.used = true; if (w.right > right) right = w.right; }
        emit(lw[0].left, r.top, right, r.height, lw);
      }
    } else {
      // Fallback: Woerter zu Zeilen gruppieren
      const lines = [];
      for (const w of words) {
        const L = lines.length ? lines[lines.length - 1] : null;
        const tol = Math.min(w.bottom - w.top, L ? (L.bottom - L.top) : (w.bottom - w.top)) * 0.35;
        if (L && Math.abs(w.top - L.top) < tol && w.left >= L.left - 1) {
          L.words.push(w); L.right = Math.max(L.right, w.right); L.bottom = Math.max(L.bottom, w.bottom);
        } else {
          lines.push({top: w.top, left: w.left, right: w.right, bottom: w.bottom, words: [w]});
        }
      }
      for (const L of lines) emit(L.left, L.top, L.right, L.bottom - L.top, L.words);
    }
  };

  const decorate = (el, cs, bx, clip) => {
    const ln = el.localName;
    const bg = col(cs.backgroundColor);
    const rad = parseFloat(cs.borderTopLeftRadius) || 0;
    // Icons per mask-image (z.B. Wikipedia): Der Client kann nicht maskieren, die einfarbige
    // Flaeche waere nur ein schwarzes Quadrat -> weglassen.
    const mk = (cs.webkitMaskImage || cs.maskImage || '');
    const masked = mk.includes('url(');
    if ((bg >>> 24) && !masked) rect(bx, clip, bg, rad);
    if (masked && (bg >>> 24)) {
      const mm = /url\(\s*(["']?)(.*?)\1\s*\)/.exec(mk), v = inter(bx, clip);
      if (mm && v && bx[2] <= 200 && bx[3] <= 200)
        pushImg('mask:' + bg + ':' + Math.max(1, R(bx[2])) + 'x' + Math.max(1, R(bx[3])) + ':' +
                absUrl(mm[2].replace(/\\(["'])/g, '$1')), bx[0], bx[1], bx[2], bx[3], 0, v);
    }
    pseudoIcons(el, bx, clip);

    bgImages(cs, bx, clip);

    for (const side of ['Top', 'Right', 'Bottom', 'Left']) {
      const bw = parseFloat(cs['border' + side + 'Width']);
      const st = cs['border' + side + 'Style'];
      if (bw > 0 && st !== 'none' && st !== 'hidden') {
        const bc = col(cs['border' + side + 'Color']);
        if (bc >>> 24) {
          const t = Math.max(1, R(bw));
          const r = side === 'Top' ? [bx[0], bx[1], bx[2], t]
                  : side === 'Bottom' ? [bx[0], bx[1] + bx[3] - t, bx[2], t]
                  : side === 'Left' ? [bx[0], bx[1], t, bx[3]]
                  : [bx[0] + bx[2] - t, bx[1], t, bx[3]];
          rect(r, clip, bc, 0);
        }
      }
    }

    if (ln === 'img') {
      let u = el.currentSrc || el.src || '';
      if (!u) u = el.getAttribute('data-src') || el.getAttribute('data-lazy-src') || el.getAttribute('data-original') || '';
      if (!u && el.srcset) {
        const first = (el.srcset || '').split(',')[0].trim().split(/\s+/)[0];
        if (first) u = first;
      }
      u = absUrl(u);
      const v = inter(bx, clip);
      if (u && v && bx[2] >= 1 && bx[3] >= 1) {
        const fit = (cs.objectFit || '').toLowerCase();
        const nw = el.naturalWidth, nh = el.naturalHeight;
        const op = tokens(cs.objectPosition || '50% 50%');
        const oxT = op[0] || '50%', oyT = op[1] || '50%';
        const centered = oxT === '50%' && oyT === '50%';
        let done = false;
        if (nw > 0 && nh > 0 && (fit === 'contain' || fit === 'none' || fit === 'scale-down' ||
                                  (fit === 'cover' && !centered))) {
          let s = fit === 'none' ? 1
                : fit === 'cover' ? Math.max(bx[2] / nw, bx[3] / nh)
                : Math.min(bx[2] / nw, bx[3] / nh);
          if (fit === 'scale-down') s = Math.min(1, s);
          const tw = nw * s, th = nh * s;
          const px = evalLen(oxT, bx[2] - tw) ?? 0, py = evalLen(oyT, bx[3] - th) ?? 0;
          pushImg(u, bx[0] + px, bx[1] + py, tw, th, 0, v);
          done = true;
        }
        if (!done) pushImg(u, bx[0], bx[1], bx[2], bx[3], (fit === 'cover' || fit === 'none') ? 1 : 0, v);
      }
    } else if (ln === 'input' || ln === 'textarea' || ln === 'select') {
      let kind = ln === 'input' ? (el.type || 'text') : ln;
      if (kind === 'hidden' || !inter(bx, clip)) return;
      let txt = '', chk = 0, ph = 0;
      if (ln === 'select') {
        const o = el.selectedOptions && el.selectedOptions[0]; txt = o ? o.text : '';
      } else if (kind === 'checkbox' || kind === 'radio') {
        chk = el.checked ? 1 : 0;
      } else {
        txt = el.value || '';
        if (kind === 'password') txt = '\u2022'.repeat(txt.length);
        if (!txt && el.placeholder) { txt = el.placeholder; ph = 1; }
      }
      items.push(['f', R(bx[0]), R(bx[1]), R(bx[2]), R(bx[3]), kind, txt, chk, ph,
                  col(cs.color), parseFloat(cs.fontSize) || 16]);
    } else if (ln === 'a' && el.href && typeof el.href === 'string' && !el.href.startsWith('javascript')) {
      let lt = '';
      try {
        lt = (el.innerText || el.textContent || el.getAttribute('aria-label') || el.title || '')
               .replace(/\s+/g, ' ').trim().slice(0, 300);
      } catch (e) {}
      for (const r of el.getClientRects()) {
        if (r.width >= 4 && r.height >= 4) {
          // Von Overlay (Dialog/Banner) verdeckte Links nicht antippbar machen
          const mx = r.x + r.width / 2, my = r.y + r.height / 2;
          if (mx >= 0 && my >= 0 && mx < VW && my < VH) {
            const t = document.elementFromPoint(mx, my);
            if (t && t !== el && !el.contains(t) && !t.contains(el)) continue;
          }
          items.push(['a', R(r.x + sx), R(r.y + sy), R(r.width), R(r.height), el.href, lt]);
        }
      }
    }
  };

  // fixed/sticky-Ebenen und hoch gestapelte Elemente (Dialoge, Banner, Cookie-Consent) liegen im
  // DOM oft vor dem Seiteninhalt, werden aber darueber gemalt -> deren Items ans Ende der
  // Anzeigeliste, nach z-index sortiert (Zeichenreihenfolge = Stapelreihenfolge).
  let topItems = [];
  const walk = (el, clip) => {
    const cs0 = getComputedStyle(el);
    const ps = cs0.position;
    const z = parseInt(cs0.zIndex, 10);
    const hi = ps !== 'static' && z >= 100;
    if (ps !== 'fixed' && ps !== 'sticky' && !hi) return walk0(el, clip);
    const st = items.length;
    walk0(el, clip);
    const zz = isNaN(z) ? 0 : z;
    for (const it of items.splice(st)) topItems.push([zz, topItems.length, it]);
  };
  const walk0 = (el, clip) => {
    const ln = el.localName;
    if (ln === 'svg') {
      const st = getComputedStyle(el);
      if (st.display !== 'none' && st.visibility === 'visible' && parseFloat(st.opacity) !== 0)
        svgItem(el, st, box(el), clip);
      return;
    }
    if (SKIP.has(ln)) return;
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || parseFloat(cs.opacity) === 0) return;
    // content-visibility:auto ueberspringt Layout fuer Offscreen-Inhalt -> Platzhaltergroesse
    // statt echter Hoehe, Inhalt ueberlappt. Echtes Layout erzwingen.
    if (cs.contentVisibility === 'auto') el.style.setProperty('content-visibility', 'visible', 'important');
    const bx = box(el);
    // fixed-Overlays (Cookie-Banner etc.) absichtlich mitnehmen
    const vis = cs.visibility === 'visible';
    const hasBox = bx[2] >= 1 && bx[3] >= 1;
    if (vis && hasBox) decorate(el, cs, bx, clip);
    if (ln === 'input' || ln === 'textarea' || ln === 'select' || ln === 'img') return;
    // Nicht gerenderter Inhalt (zugeklappte Wikipedia-Abschnitte = hidden=until-found bzw.
    // content-visibility:hidden): Chromium liefert dort trotzdem (uebereinanderliegende)
    // Boxen -> komplett ueberspringen. Geschlossenes <details>: nur das <summary> zeigen.
    if (cs.contentVisibility === 'hidden') return;
    const onlySummary = ln === 'details' && !el.open;
    let cclip = clip;
    if (cs.overflowX !== 'visible' || cs.overflowY !== 'visible') {
      const v = inter(bx, clip);
      if (!v) return;
      const oy = cs.overflowY, ox = cs.overflowX;
      const scrollable = oy === 'auto' || oy === 'scroll' || ox === 'auto' || ox === 'scroll';
      // Nur außerhalb von Amazon: scrollbare Container voll mitnehmen (Wikipedia etc.)
      if (expandScrollOverflow && scrollable) {
        const fullW = Math.max(bx[2], el.scrollWidth || 0);
        const fullH = Math.max(bx[3], el.scrollHeight || 0);
        cclip = inter([bx[0], bx[1], fullW, fullH], clip) || v;
      } else {
        cclip = v;
      }
    }
    const pb = blk;
    if (cs.display !== 'inline') blk = ++blkN;
    const root = el.shadowRoot || el;
    for (let n = root.firstChild; n; n = n.nextSibling) {
      if (n.nodeType === 1) {
        if (onlySummary && n.localName !== 'summary') continue;
        walk(n, cclip);
      } else if (n.nodeType === 3 && vis && !onlySummary) text(n, cs, cclip);
    }
    blk = pb;
  };

  const runWalk = () => { items = []; topItems = []; blk = 0; blkN = 0; walk(document.body, null); topItems.sort((p, q) => p[0] - q[0] || p[1] - q[1]); for (const t of topItems) items.push(t[2]); };
  runWalk();
  // Sprites/Hintergrundbilder, deren Groesse noch unbekannt war: kurz nachladen, dann neu extrahieren
  if (pendingImgs.size || pendingSvg.size) {
    await Promise.all(Array.from(pendingSvg).map(async (u) => {
      let d = null;
      try {
        const r = await fetch(u, {signal: AbortSignal.timeout(2500)});
        if (r.ok) d = new DOMParser().parseFromString(await r.text(), 'image/svg+xml');
      } catch (e) {}
      extSvg.set(u, d);
    }));
    await Promise.all(Array.from(pendingImgs.entries()).map(([u, im]) => new Promise(res => {
      const done = () => {
        nat.set(u, im.naturalWidth > 0 && im.naturalHeight > 0 ? [im.naturalWidth, im.naturalHeight] : null);
        res();
      };
      if (im.complete) return done();
      im.onload = done; im.onerror = done;
      setTimeout(() => { if (!nat.has(u)) nat.set(u, null); res(); }, 2500);
    })));
    pendingImgs.clear();
    runWalk();
  }

  const de = document.documentElement;
  let pbg = col(getComputedStyle(de).backgroundColor);
  if (!(pbg >>> 24)) pbg = col(getComputedStyle(document.body).backgroundColor);
  if (!(pbg >>> 24)) pbg = 0xFFFFFFFF;

  let focus = null;
  const a = document.activeElement;
  if (a && (a.localName === 'input' || a.localName === 'textarea')) {
    const t = a.type || 'text';
    if (!['button','submit','checkbox','radio','image','reset','file','hidden','range','color'].includes(t))
      focus = {type: t, value: a.value || '', ph: a.placeholder || ''};
  }
  // Hoehe: scrollHeight, aber nicht sinnlos groesser als der tatsaechliche Inhalt
  let contentBottom = 0;
  for (const it of items) {
    const bottom = (it[2] || 0) + (it[4] || 0); // y + h
    if (bottom > contentBottom) contentBottom = bottom;
  }
  const sh = de.scrollHeight || VH;
  // Wenn kaum Inhalt extrahiert wurde, scrollHeight trotzdem nehmen (Seite noch am Laden)
  // Wenn Inhalt da ist, Hoehe an Inhalt anlehnen + Puffer, damit kein riesiger Leerraum entsteht
  let pageH = sh;
  if (contentBottom > 80) {
    // Inhalt bestimmt die Hoehe, scrollHeight nur als Obergrenze wenn aehnlich
    pageH = Math.max(contentBottom + 24, Math.min(sh, contentBottom + 400));
  }
  return {w: Math.max(de.scrollWidth, VW), h: pageH, title: document.title,
          bg: pbg, items: items, focus: focus};
}
"""


# Wikimedia-Seiten (mobil) liefern alle Abschnitte zugeklappt (hidden=until-found).
# Wir klappen sie einmal pro Dokument auf; danach laesst sich per Tippen wieder zuklappen.
EXPAND_JS = r"""
() => {
  if (window.__dtExpanded) return 0;
  if (!/(^|\.)(wikipedia|wikimedia|wiktionary|wikibooks|wikiquote|wikisource|wikivoyage|wikinews|wikiversity|mediawiki)\.org$/i
        .test(location.hostname || '')) return 0;
  window.__dtExpanded = 1;
  let n = 0;
  // 1) wie ein Nutzer: Ueberschrift antippen (aktualisiert auch Pfeil-Icon und Zustand der Seite)
  document.querySelectorAll('.collapsible-heading:not(.open-block)').forEach(h => {
    try { h.click(); n++; } catch (e) {}
  });
  // 2) Rest (z.B. falls die Seiten-JS noch nicht bereit war): Attribut direkt entfernen
  document.querySelectorAll('[hidden="until-found"]').forEach(e => { e.removeAttribute('hidden'); n++; });
  return n;
}
"""

# --------------------------------------------------------------------------- Hilfsfunktionen

_dns_cache = {}


async def url_allowed(url):
    """Blockt interne/private Adressen (Schutz fuers Heimnetz)."""
    if ALLOW_PRIVATE:
        return True
    try:
        u = urlparse(url)
    except Exception:
        return False
    if u.scheme in ("data", "blob", "about"):
        return True
    if u.scheme not in ("http", "https"):
        return False
    host = u.hostname
    if not host:
        return False
    ok, stamp = _dns_cache.get(host, (None, 0))
    if ok is None or time.time() - stamp > 60:
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
            ok = all(ipaddress.ip_address(i[4][0].split("%")[0]).is_global for i in infos)
        except Exception:
            ok = False
        _dns_cache[host] = (ok, time.time())
    return ok


async def _pipe(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except Exception:
        pass
    finally:
        writer.close()


async def proxy_client(reader, writer):
    """Lokaler Proxy fuer Chromium: prueft JEDE Verbindung (auch Redirects, WebSockets,
    Service Worker) und verbindet genau mit der geprueften IP (gegen DNS-Rebinding)."""
    up_writer = None
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
        line, _, rest = head.partition(b"\r\n")
        method, target, version = line.decode("latin-1").split(" ", 2)
        connect = method == "CONNECT"
        u = urlsplit("//" + target if connect else target)
        port = u.port or (443 if connect else 80)
        infos = await asyncio.get_running_loop().getaddrinfo(u.hostname, port, type=socket.SOCK_STREAM)
        ips = [i[4][0] for i in infos]
        if not ips or not all(ipaddress.ip_address(ip.split("%")[0]).is_global for ip in ips):
            raise PermissionError("internal address")
        for n, ip in enumerate(ips):
            try:
                up_reader, up_writer = await asyncio.wait_for(asyncio.open_connection(ip, port), 10)
                break
            except Exception:
                if n == len(ips) - 1:
                    raise
        if connect:
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        else:
            # eine Anfrage pro Verbindung, damit kein zweiter Host durchrutscht
            path = urlunsplit(("", "", u.path or "/", u.query, ""))
            keep = [h for h in rest.split(b"\r\n")
                    if h and not h.lower().startswith((b"connection:", b"proxy-connection:"))]
            up_writer.write(b"\r\n".join([f"{method} {path} {version}".encode("latin-1"), *keep,
                                           b"Connection: close", b"", b""]))
        await asyncio.gather(_pipe(reader, up_writer), _pipe(up_reader, writer))
    except PermissionError:
        writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
    except Exception as e:
        log.debug("Proxy: %s", short(e))
    finally:
        writer.close()
        if up_writer:
            up_writer.close()


def normalize(u):
    u = (u or "").strip()
    if not u:
        return "about:blank"
    if "://" in u:
        return u
    if " " in u or "." not in u:
        return "https://html.duckduckgo.com/html/?q=" + quote(u)
    return "https://" + u


def clampi(v, default, lo, hi):
    try:
        return max(lo, min(hi, int(float(v))))
    except Exception:
        return default


def clampf(v, default, lo, hi):
    try:
        return max(lo, min(hi, float(v)))
    except Exception:
        return default


def json_response(data, status=200):
    body = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    resp = web.Response(body=body, status=status, content_type="application/json", charset="utf-8")
    resp.enable_compression()
    return resp


def short(e):
    return str(e).strip().splitlines()[0][:200] if str(e).strip() else e.__class__.__name__


# --------------------------------------------------------------------------- Sitzungen

class Session:
    def __init__(self, sid, ctx, w, h, dpr, cid=None, lang=None):
        self.sid, self.ctx, self.w, self.h, self.dpr = sid, ctx, w, h, dpr
        self.cid = cid or ""
        self.lang = normalize_lang(lang)
        self.page = None
        self.lock = asyncio.Lock()
        self.last = time.time()
        self.img_urls, self.img_ids, self.cache = [], {}, {}
        self.pending_download = None  # dict or None
        self.download_files = {}      # id -> path
        self.dl_tasks = set()         # laufende Downloads

    def img_id(self, url):
        i = self.img_ids.get(url)
        if i is None:
            i = len(self.img_urls)
            self.img_urls.append(url)
            self.img_ids[url] = i
        return i

    def state_path(self):
        if not self.cid:
            return None
        # nur sichere Zeichen erlauben
        safe = "".join(c for c in self.cid if c.isalnum() or c in "-_")[:64]
        if not safe:
            return None
        return STATES_DIR / (safe + ".json")

    async def save_state(self):
        path = self.state_path()
        if not path:
            return
        try:
            await self.ctx.storage_state(path=str(path))
            log.debug("State gespeichert fuer cid=%s", self.cid[:12])
        except Exception as e:
            log.warning("State speichern fehlgeschlagen: %s", short(e))

    async def close(self):
        try:
            await self.save_state()
            await self.ctx.close()
        except Exception:
            pass
        for p in self.download_files.values():
            p.unlink(missing_ok=True)


async def wait_downloads(s):
    if s.dl_tasks:
        await asyncio.wait(list(s.dl_tasks), timeout=60)


def attach(s, page):
    s.page = page
    page.on("dialog", lambda d: asyncio.ensure_future(d.dismiss()))

    async def on_download(download):
        try:
            suggested = download.suggested_filename or "download.bin"
            # sicherer Dateiname
            safe = "".join(c if c.isalnum() or c in "._- " else "_" for c in suggested)[:120].strip() or "download.bin"
            did = uuid.uuid4().hex[:10]
            dest = DOWNLOADS_DIR / f"{s.sid}_{did}_{safe}"
            await download.save_as(str(dest))
            size = dest.stat().st_size if dest.is_file() else 0
            if size > MAX_DOWNLOAD_MB * 1024 * 1024:
                dest.unlink(missing_ok=True)
                log.warning("Download zu gross, verworfen (%d bytes)", size)
                return
            s.download_files[did] = dest
            s.pending_download = {
                "id": did,
                "name": suggested,
                "size": size,
                "url": download.url or "",
            }
            log.debug("Download bereit: %s (%d KB) id=%s", suggested, size // 1024, did)
        except Exception as e:
            log.warning("Download-Handler: %s", short(e))

    def start_download(d):
        task = asyncio.ensure_future(on_download(d))
        s.dl_tasks.add(task)
        task.add_done_callback(s.dl_tasks.discard)

    page.on("download", start_download)


async def new_session(app, sid, w, h, dpr, cid=None, android_ver=None, model=None, lang=None):
    ua = build_ua(android_ver or "13", model or "Pixel 7") if (android_ver or model) else UA
    kw = dict(viewport={"width": w, "height": h}, device_scale_factor=1,
              user_agent=ua, locale=LOCALE)
    if cid:
        safe = "".join(c for c in cid if c.isalnum() or c in "-_")[:64]
        path = STATES_DIR / (safe + ".json") if safe else None
        if path and path.is_file():
            kw["storage_state"] = str(path)
            log.debug("Lade gespeicherten State fuer cid=%s", cid[:12])
    ctx = await app["browser"].new_context(**kw)
    await ctx.add_init_script(INIT_JS)
    await ctx.add_init_script(
        "if (/(^|\\.)(google\\.[a-z.]+|youtube\\.com)$/.test(location.hostname)) "
        "Object.defineProperty(Navigator.prototype,'userAgent',{get:()=>%r});" % google_ua())
    if MINI_AUTOCLOSE and MINI_AUTOCLOSE_HOSTS:
        await ctx.add_init_script(POPUP_JS % json.dumps(MINI_AUTOCLOSE_HOSTS))
    if MINI_COOKIES:
        await ctx.add_init_script(COOKIE_JS)

    async def guard(route):
        try:
            req = route.request
            host = urlparse(req.url).hostname or ""
            if req.resource_type == "media" or any(b in host for b in BLOCK_HOSTS):
                return await route.abort()
            if not await url_allowed(req.url):
                log.debug("blockiert (intern): %s", req.url)
                return await route.abort()
            if is_google_host(host):
                h = dict(req.headers)
                h["user-agent"] = google_ua()
                return await route.continue_(headers=h)
            await route.continue_()
        except Exception:
            pass

    await ctx.route("**/*", guard)
    s = Session(sid, ctx, w, h, dpr, cid=cid, lang=lang)
    attach(s, await ctx.new_page())
    ctx.on("page", lambda p: attach(s, p))  # Popups uebernehmen
    return s


async def _get_session(app, sid, w, h, dpr, cid=None, android_ver=None, model=None, lang=None):
    ss = app["sessions"]
    s = ss.get(sid) if sid else None
    if s and (s.w != w or (cid and s.cid and s.cid != cid)):
        ss.pop(sid, None)
        await s.close()
        s = None
    if not s:
        if len(ss) >= MAX_SESSIONS:
            idle = [x for x in ss.values() if not x.lock.locked()] or list(ss.values())
            old = min(idle, key=lambda x: x.last)
            ss.pop(old.sid, None)
            await old.close()
        sid = sid or uuid.uuid4().hex[:12]
        s = await new_session(app, sid, w, h, dpr, cid=cid,
                              android_ver=android_ver, model=model, lang=lang)
        ss[sid] = s
    s.dpr, s.h, s.last = dpr, h, time.time()
    if cid and not s.cid:
        s.cid = cid
    if lang:
        s.lang = normalize_lang(lang)
    return s


async def get_session(app, *args, **kw):
    async with app["session_lock"]:  # keine doppelten Sitzungen bei parallelen Anfragen
        return await _get_session(app, *args, **kw)


def find_session(req):
    s = req.app["sessions"].get(req.query.get("sid"))
    if s:
        s.last = time.time()
        lang = (req.query.get("lang") or "").strip()
        if lang:
            s.lang = normalize_lang(lang)
    return s


async def reaper(app):
    while True:
        await asyncio.sleep(60)
        now = time.time()
        for sid, s in list(app["sessions"].items()):
            if now - s.last > IDLE_SECONDS and not s.lock.locked():
                app["sessions"].pop(sid, None)
                await s.close()
                log.info("Sitzung %s wegen Inaktivitaet geschlossen", sid)


# --------------------------------------------------------------------------- Seitenzustand

async def settle(page, extra=0.4):
    """Wartet bis die Seite halbwegs ruhig ist. networkidle ist bei Amazon/Wiki oft langsam."""
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=10000)
    except Exception:
        pass
    try:
        # Laenger warten – viele Seiten feuern noch Tracking/Lazy-Requests
        await page.wait_for_load_state("networkidle", timeout=10000)
    except Exception:
        pass
    await asyncio.sleep(extra)


async def lazy_scroll(page):
    """Mehrfach durchscrollen, damit Lazy-Load-Bilder und Infinite-Content nachladen."""
    try:
        vh = page.viewport_size["height"] or 640
        y, steps = 0, 0
        h = await page.evaluate("document.documentElement.scrollHeight")
        while y < min(h, 50000) and steps < 28:
            y += max(vh // 2, 180)
            steps += 1
            await page.evaluate("y => scrollTo(0, y)", y)
            await asyncio.sleep(0.28)
            h = await page.evaluate("document.documentElement.scrollHeight")
        await page.evaluate("scrollTo(0, 0)")
        try:
            await page.wait_for_load_state("networkidle", timeout=6000)
        except Exception:
            pass
        await asyncio.sleep(0.5)
    except Exception:
        pass


def error_state(s, msg, lang=None):
    lang = normalize_lang(lang or getattr(s, "lang", None))
    prefix = t("error_prefix", lang)
    title = t("error_title", lang)
    lines = textwrap.wrap(prefix + msg, width=max(10, (s.w - 20) // 9)) or [title]
    items = [["t", 10, 10 + i * 24, s.w - 20, 22, ln, 0xFFCC0000, 16, 0] for i, ln in enumerate(lines)]
    return {"v": 1, "sid": s.sid, "url": "", "title": title, "w": s.w,
            "h": 20 + 24 * len(lines), "bg": 0xFFFFFFFF, "items": items, "focus": None, "err": msg}


async def snapshot(s, lazy=False, error=None, cert=None):
    if error:
        return error_state(s, error)
    page, t0, data = s.page, time.time(), None
    for attempt in range(2):
        try:
            try:
                if await page.evaluate(EXPAND_JS):
                    await asyncio.sleep(0.3)  # Layout nach dem Aufklappen setzen lassen
            except Exception as e:
                log.warning("Aufklappen fehlgeschlagen: %s", short(e))
            if lazy:
                await lazy_scroll(page)
            else:
                await page.evaluate("scrollTo(0, 0)")
            # Laufende CSS-/Web-Animationen (Banner/Dialoge fahren oft ein oder wachsen) auf den
            # Endzustand setzen, sonst wird ein halbfertiges Layout extrahiert (zu kleine Boxen).
            try:
                await page.evaluate("document.getAnimations().forEach(a => { try { a.finish(); } catch (e) {} })")
                await asyncio.sleep(0.1)
            except Exception:
                pass
            data = await page.evaluate(EXTRACT_JS)
            break
        except Exception as e:
            log.warning("Extraktion fehlgeschlagen (%s), Versuch %d", short(e), attempt + 1)
            await settle(page)
    if data is None:
        return error_state(s, t("page_read_failed", getattr(s, "lang", None)))

    for it in data["items"]:
        if it[0] == "i":
            it[5] = s.img_id(it[5])
    # Leerraum unten vermeiden: Hoehe an den tiefsten Inhalt anpassen
    if data["items"]:
        bottom = 0
        for it in data["items"]:
            try:
                b = float(it[2]) + float(it[4])
                if b > bottom:
                    bottom = b
            except Exception:
                pass
        if bottom > 80:
            # nicht viel groesser als der Inhalt (+ kleiner Puffer)
            data["h"] = max(bottom + 32, min(float(data.get("h") or bottom), bottom + 480))
    data.update({"v": 1, "sid": s.sid, "url": page.url})
    if cert is not None:
        data["cert"] = cert
    elif page.url.startswith("https://"):
        data["cert"] = {"ok": True, "https": True}
    elif page.url.startswith("http://"):
        data["cert"] = {"ok": False, "https": False}
    await wait_downloads(s)
    if s.pending_download:
        data["download"] = s.pending_download
        s.pending_download = None  # nur einmal melden
    if MINI_DEBUG:
        raw = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        log.debug("%s | %d Items | %.0f KB roh | %.0f KB gzip | %.1fs Extraktion | %d Bilder",
                  page.url[:90], len(data["items"]), len(raw) / 1024,
                  len(gzip.compress(raw)) / 1024, time.time() - t0, len(s.img_urls))
        try:
            (DEBUG_DIR / "last_page.json").write_bytes(raw)
            if SHOT:
                await page.screenshot(path=str(DEBUG_DIR / "last_page.png"), full_page=True, timeout=8000)
        except Exception as e:
            log.warning("Debug-Ausgabe fehlgeschlagen: %s", short(e))
    return data


# --------------------------------------------------------------------------- Bilder

def shrink(raw, tw, quality):
    """Verkleinern. Mit Transparenz -> PNG (Icons/Sprites), sonst JPEG."""
    try:
        im = Image.open(io.BytesIO(raw))
        im.draft("RGB", (tw * 2, tw * 2))  # beschleunigt JPEG-Decode, sonst ohne Wirkung
        alpha = im.mode in ("RGBA", "LA", "PA") or "transparency" in im.info
        im = im.convert("RGBA" if alpha else "RGB")
        if alpha and im.getextrema()[3][0] == 255:
            alpha, im = False, im.convert("RGB")
        if im.width > tw:
            im = im.resize((tw, max(1, round(im.height * tw / im.width))), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        if alpha:
            im.save(out, "PNG", optimize=True)
        else:
            im.save(out, "JPEG", quality=quality, optimize=True)
        return out.getvalue()
    except Exception:
        return None


def is_svg(raw):
    head = raw[:2000].lstrip()
    return head.startswith(b"<") and b"<svg" in head


async def rasterize_svg(app, raw, width):
    """SVG in Chromium zu transparentem PNG rendern (als <img>, also ohne Skripte)."""
    try:
        ctx = app.get("raster")
        if ctx is None:
            ctx = app["raster"] = await app["browser"].new_context(viewport={"width": 1000, "height": 1000})
            await ctx.route("**/*", lambda route: route.abort())
        # ohne viewBox skaliert Chromium das SVG nicht
        tag = re.search(rb"<svg\b[^>]*>", raw)
        if tag and b"viewBox" not in tag.group(0):
            w = re.search(rb"\swidth=[\"']([\d.]+)(?:px)?[\"']", tag.group(0))
            h = re.search(rb"\sheight=[\"']([\d.]+)(?:px)?[\"']", tag.group(0))
            if w and h:
                raw = raw.replace(b"<svg", b'<svg viewBox="0 0 %s %s"' % (w.group(1), h.group(1)), 1)
        page = await ctx.new_page()
        try:
            src = "data:image/svg+xml;base64," + base64.b64encode(raw).decode()
            await page.set_content(f'<body style="margin:0"><img style="display:block;width:{width}px" src="{src}">',
                                   timeout=5000)
            return await page.locator("img").screenshot(omit_background=True, timeout=5000)
        finally:
            await page.close()
    except Exception as e:
        log.warning("SVG nicht darstellbar: %s", short(e))
        return None


def tint_mask(raw, argb, w, h, tw):
    """mask-image nachbilden: Alpha der Maske mit der Hintergrundfarbe fuellen."""
    try:
        mask = Image.open(io.BytesIO(raw)).convert("RGBA")
        size = (tw, max(1, round(tw * h / w)))
        k = min(size[0] / mask.width, size[1] / mask.height)
        a = mask.getchannel("A").resize((max(1, round(mask.width * k)), max(1, round(mask.height * k))))
        full = Image.new("L", size, 0)
        full.paste(a, ((size[0] - a.width) // 2, (size[1] - a.height) // 2))
        im = Image.new("RGB", size, ((argb >> 16) & 255, (argb >> 8) & 255, argb & 255))
        im.putalpha(full.point(lambda v: v * (argb >> 24) // 255))
        out = io.BytesIO()
        im.save(out, "PNG", optimize=True)
        return out.getvalue()
    except Exception:
        return None


async def render_image(app, s, url, tw, quality):
    mask = None
    if url.startswith("mask:"):
        _, argb, size, url = url.split(":", 3)
        mask = (int(argb), *map(int, size.split("x")))
    raw = await fetch_image(s, url)
    if raw is None:
        return None
    if is_svg(raw):
        raw = await rasterize_svg(app, raw, tw)
        if raw is None:
            return None
    if mask:
        return await asyncio.to_thread(tint_mask, raw, *mask, tw)
    return await asyncio.to_thread(shrink, raw, tw, quality)


async def fetch_image(s, url):
    if not url:
        return None
    if url.startswith("data:"):
        try:
            head, _, payload = url.partition(",")
            return base64.b64decode(payload) if ";base64" in head else unquote_to_bytes(payload)
        except Exception:
            return None
    # Resolve relative / protocol-relative URLs against the page
    if url.startswith("//"):
        url = "https:" + url
    elif not url.startswith(("http://", "https://")):
        try:
            from urllib.parse import urljoin
            url = urljoin(s.page.url if s.page else "", url)
        except Exception:
            return None
    if not await url_allowed(url):
        return None
    try:
        r = await s.ctx.request.get(url, headers={"Referer": s.page.url if s.page else url}, timeout=15000)
        if not r.ok:
            return None
        body = await r.body()
        return body if len(body) < 15_000_000 else None
    except Exception:
        return None


# --------------------------------------------------------------------------- HTTP-Handler

def api(fn):
    async def wrapper(req):
        try:
            return await fn(req)
        except web.HTTPException:
            raise
        except Exception as e:
            log.exception("Fehler in %s", fn.__name__)
            return json_response({"error": short(e)}, 500)
    return wrapper


def no_session():
    return json_response({"error": "session"}, 404)


@api
async def h_ping(req):
    return web.Response(text="ok")


@api
async def h_load(req):
    q = req.query
    w = clampi(q.get("w"), 360, 200, 1600)
    h = clampi(q.get("h"), 640, 200, 3000)
    dpr = clampf(q.get("dpr"), 1.0, 0.5, 4.0)
    url = normalize(q.get("url"))
    cid = (q.get("cid") or "").strip() or None
    android_ver = (q.get("av") or "").strip() or None
    model = (q.get("model") or "").strip() or None
    lang = (q.get("lang") or "").strip() or None
    s = await get_session(req.app, q.get("sid"), w, h, dpr, cid=cid,
                          android_ver=android_ver, model=model, lang=lang)
    async with s.lock:
        err = None
        cert = None
        if not await url_allowed(url) and url != "about:blank":
            err = t("address_not_allowed", getattr(s, "lang", None))
        else:
            try:
                # "load" wartet auf window.load; Fallback auf domcontentloaded bei Timeout
                try:
                    resp = await s.page.goto(url, wait_until="load", timeout=30000)
                except Exception as e:
                    if "Download is starting" in str(e):
                        raise
                    resp = await s.page.goto(url, wait_until="domcontentloaded", timeout=15000)
                if resp:
                    try:
                        sd = await resp.security_details()
                        if sd:
                            cert = {
                                "ok": True,
                                "https": True,
                                "subject": sd.get("subjectName") or "",
                                "issuer": sd.get("issuer") or "",
                                "protocol": sd.get("protocol") or "",
                                "validFrom": sd.get("validFrom"),
                                "validTo": sd.get("validTo"),
                            }
                        elif (resp.url or "").startswith("https"):
                            cert = {"ok": True, "https": True}
                        else:
                            cert = {"ok": False, "https": False}
                    except Exception as e:
                        log.warning("security_details: %s", short(e))
                        cert = {"ok": url.startswith("https"), "https": url.startswith("https")}
            except Exception as e:
                if "Download is starting" in str(e):
                    await asyncio.sleep(0.5)  # Download-Event abwarten
                else:
                    err = short(e)
        await settle(s.page, extra=0.8)
        data = await snapshot(s, lazy=True, error=err, cert=cert)
        # Manche Seiten (Amazon-Suche etc.) liefern Inhalt erst sehr spaet.
        # Wenn wenig Items da sind, nochmal warten und erneut extrahieren.
        if not err and data and "download" not in data and len(data.get("items") or []) < 40:
            log.debug("Wenige Items (%d) – warte nach und extrahiere erneut", len(data.get("items") or []))
            try:
                await settle(s.page, extra=2.0)
                await lazy_scroll(s.page)
                data2 = await snapshot(s, lazy=False, error=None, cert=cert)
                if data2 and len(data2.get("items") or []) > len(data.get("items") or []):
                    data = data2
                    log.debug("Nach-Extraktion: jetzt %d Items", len(data["items"]))
            except Exception as e:
                log.warning("Nach-Extraktion fehlgeschlagen: %s", short(e))
        await s.save_state()
        return json_response(data)


def is_external_scheme(url):
    u = (url or "").strip().lower()
    if u.startswith(("market:", "intent:", "tel:", "mailto:", "sms:", "geo:", "whatsapp:",
                     "tg:", "vnd.", "fdroid.app:", "fdroidrepo:", "fdroidrepos:")):
        return True
    p = urlsplit(u)
    return p.hostname == "play.google.com" and p.path.startswith("/store")


@api
async def h_tap(req):
    s = find_session(req)
    if not s:
        return no_session()
    cid = (req.query.get("cid") or "").strip()
    if cid and not s.cid:
        s.cid = cid
    x = clampf(req.query.get("x"), 0, 0, 100000)
    y = clampf(req.query.get("y"), 0, 0, 100000)
    href = (req.query.get("href") or "").strip()
    async with s.lock:
        page = s.page
        before = page.url
        # Externe Schemas (Play Store etc.) – nicht im Browser oeffnen
        if href and is_external_scheme(href):
            data = await snapshot(s)
            data["external"] = href
            return json_response(data)
        try:
            fixed = await page.evaluate("""([x, y]) => {
                const vx = x - scrollX, vy = y - scrollY;
                if (vx < 0 || vy < 0 || vx > innerWidth || vy > innerHeight) return false;
                let el = document.elementFromPoint(vx, vy);
                while (el && el !== document.body) {
                    const p = getComputedStyle(el).position;
                    if (p === 'fixed' || p === 'sticky') return true;
                    el = el.parentElement;
                }
                return false;
        }""", [x, y])
            # Fixed-Elemente, die (teilweise) ausserhalb des Viewports liegen (z.B. "Nein, danke"-Leiste
            # unter dem Banner): Mausklick/elementFromPoint gehen dort nicht -> per JS direkt klicken.
            ofs = await page.evaluate("""([x, y]) => {
                const vx = x - scrollX, vy = y - scrollY;
                if (vx >= 0 && vy >= 0 && vx <= innerWidth && vy <= innerHeight) return false;
                let best = null, ba = Infinity;
                const ok = (e) => { const c = getComputedStyle(e);
                    return c.display !== 'none' && c.visibility === 'visible' && c.pointerEvents !== 'none'; };
                for (const root of document.body.querySelectorAll('*')) {
                    const ps = getComputedStyle(root).position;
                    if ((ps !== 'fixed' && ps !== 'sticky') || !ok(root)) continue;
                    for (const e of [root, ...root.querySelectorAll('*')]) {
                        const r = e.getBoundingClientRect();
                        if (r.width < 1 || r.height < 1 || !ok(e)) continue;
                        if (vx < r.left || vx > r.right || vy < r.top || vy > r.bottom) continue;
                        if (r.width * r.height < ba) { ba = r.width * r.height; best = e; }
                    }
                }
                if (!best) return false;
                const t = best.closest('a[href],button,[role=button],[onclick]') || best;
                t.click();
                return true;
            }""", [x, y])
            # Links in fixed/sticky-Overlays (Banner, Dialoge: "Nein, danke") per echtem Klick, nicht per
            # goto: sie haben oft JS-Handler mit preventDefault, ein goto laedt die Seite nur neu.
            if ofs:
                pass
            elif href and not fixed and href.startswith(("http://", "https://", "/")):
                # Direkte Navigation zum Link (zuverlaessiger als Mausklick auf Buttons)
                target = href
                if href.startswith("/"):
                    from urllib.parse import urljoin
                    target = urljoin(page.url, href)
                if not await url_allowed(target):
                    log.debug("Tap-href blockiert: %s", target)
                else:
                    try:
                        await page.goto(target, wait_until="domcontentloaded", timeout=25000)
                    except Exception as e:
                        log.debug("Tap-href goto: %s", short(e))
            else:
                if not fixed:
                    await page.evaluate("([x, y, w]) => scrollTo(Math.max(0, x - w / 2), Math.max(0, y - 150))",
                                        [x, y, s.w])
                sx, sy = await page.evaluate("[scrollX, scrollY]")
                vx, vy = x - sx, y - sy
                await page.mouse.click(vx, vy, delay=40)
                try:
                    if fixed:
                        raise RuntimeError("skip js click")  # Mausklick genuegt; Zweitklick wuerde ggf. das Element dahinter treffen
                    await page.evaluate("""([x, y]) => {
                        const el = document.elementFromPoint(x, y);
                        if (!el) return;
                        const a = el.closest && el.closest("a[href]");
                        if (a && a.href && !String(a.href).startsWith("javascript:")) { a.click(); return; }
                        const b = el.closest && el.closest("button,[role=button],input[type=submit],input[type=button]");
                        if (b) b.click(); else el.click();
                    }""", [vx, vy])
                except Exception:
                    pass
        except Exception as e:
            log.warning("Tap fehlgeschlagen: %s", short(e))
        await settle(s.page, extra=0.7)
        data = await snapshot(s, lazy=(s.page.url != before))
        # Falls Navigation auf externes Schema landete
        if is_external_scheme(s.page.url):
            data["external"] = s.page.url
        await s.save_state()
        return json_response(data)


@api
async def h_type(req):
    s = find_session(req)
    if not s:
        return no_session()
    cid = (req.query.get("cid") or "").strip()
    if cid and not s.cid:
        s.cid = cid
    text = req.query.get("t", "")
    enter = req.query.get("enter") == "1"
    async with s.lock:
        page = s.page
        before = page.url
        try:
            await page.keyboard.press("Control+A")
            if text:
                if len(text) > 40 or "\n" in text or "\t" in text:
                    # eingefuegter/langer Text: in einem Rutsch (schnell, kein Enter bei Zeilenumbruch)
                    await page.keyboard.insert_text(text)
                else:
                    await page.keyboard.type(text)
            else:
                await page.keyboard.press("Backspace")
            if enter:
                await page.keyboard.press("Enter")
        except Exception as e:
            log.warning("Tippen fehlgeschlagen: %s", short(e))
        await settle(s.page, extra=0.5 if enter else 0.25)
        data = await snapshot(s, lazy=(s.page.url != before))
        await s.save_state()
        return json_response(data)


@api
async def h_back(req):
    s = find_session(req)
    if not s:
        return no_session()
    cid = (req.query.get("cid") or "").strip()
    if cid and not s.cid:
        s.cid = cid
    async with s.lock:
        try:
            await s.page.go_back(wait_until="domcontentloaded", timeout=15000)
        except Exception as e:
            log.warning("Zurueck fehlgeschlagen: %s", short(e))
        await settle(s.page, extra=0.4)
        data = await snapshot(s, lazy=True)
        await s.save_state()
        return json_response(data)


@api
async def h_state(req):
    s = find_session(req)
    if not s:
        return no_session()
    cid = (req.query.get("cid") or "").strip()
    if cid and not s.cid:
        s.cid = cid
    async with s.lock:
        return json_response(await snapshot(s))


@api
async def h_img(req):
    s = find_session(req)
    if not s:
        return web.Response(status=404)
    try:
        url = s.img_urls[int(req.query["id"])]
    except Exception:
        return web.Response(status=404)
    tw = clampi(req.query.get("tw"), 320, 16, 2000)
    quality = clampi(req.query.get("q"), 40, 10, 90)
    key = (url, tw, quality)
    data = s.cache.get(key)
    if data is None:
        data = await render_image(req.app, s, url, tw, quality)
        if data is None:
            return web.Response(status=204)
        if len(s.cache) > 300:
            s.cache.clear()
        s.cache[key] = data
    return web.Response(body=data, content_type="image/png" if data[:4] == b"\x89PNG" else "image/jpeg",
                        headers={"Cache-Control": "max-age=600"})



@api
async def h_download(req):
    """Datei ausliefern, die zuvor per page.on(\"download\") empfangen wurde."""
    s = find_session(req)
    if not s:
        return web.Response(status=404, text="session")
    did = (req.query.get("id") or "").strip()
    path = s.download_files.get(did)
    if not path or not path.is_file():
        return web.Response(status=404, text="not found")
    name = path.name
    # originalen Namen aus dem Dateinamen extrahieren (nach sid_id_)
    parts = name.split("_", 2)
    filename = parts[2] if len(parts) >= 3 else name
    # Datei bleibt bis zum Ende der Sitzung liegen (erneuter Versuch moeglich)
    return web.FileResponse(path, headers={
        "Content-Type": "application/octet-stream",
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Cache-Control": "no-store",
    })



# --------------------------------------------------------------------------- Sicherheit: Token, TLS, QR-Setup

def _dir_writable(d: Path) -> bool:
    """True wenn Verzeichnis existiert/angelegt werden kann und beschreibbar ist."""
    try:
        d.mkdir(parents=True, exist_ok=True)
        probe = d / ".write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def _ensure_minifiles():
    """Waehlt ein beschreibbares minifiles-Verzeichnis (Bind-Mount oft root-owned)."""
    global MINI_FILES, SSL_CERT_FILE, SSL_KEY_FILE, TOKEN_FILE, SETUP_FILE
    preferred = Path(os.environ.get("MINI_FILES", "minifiles"))
    # /tmp liegt im Container und ist fuer User mini immer schreibbar
    candidates = [preferred, Path("/tmp/minifiles"), Path("minifiles_local")]
    # Duplikate entfernen, Reihenfolge behalten
    seen = set()
    ordered = []
    for c in candidates:
        key = str(c.resolve()) if c.exists() else str(c)
        if key in seen:
            continue
        seen.add(key)
        ordered.append(c)
    chosen = None
    for d in ordered:
        if _dir_writable(d):
            chosen = d
            break
    if chosen is None:
        raise RuntimeError(
            "Kein beschreibbares minifiles-Verzeichnis. "
            "Auf dem Host z.B.: mkdir -p minifiles && sudo chown -R 10001:10001 minifiles"
        )
    if chosen != preferred:
        log.warning(
            "minifiles nicht beschreibbar (%s) – nutze %s. "
            "QR/Token liegen sonst nicht im Host-Mount. Fix: "
            "mkdir -p minifiles && sudo chown -R 10001:10001 minifiles",
            preferred, chosen,
        )
    MINI_FILES = chosen
    SSL_CERT_FILE = MINI_FILES / "server.crt"
    SSL_KEY_FILE = MINI_FILES / "server.key"
    TOKEN_FILE = MINI_FILES / "token.txt"
    SETUP_FILE = MINI_FILES / "setup.txt"


def _gen_token(n=32):
    import secrets
    return secrets.token_urlsafe(n)


def _collect_advertise_hosts():
    """Hosts/IPs die ins Zertifikat und in die Setup-URL gehoeren."""
    hosts = []
    if MINI_PUBLIC_HOST:
        hosts.append(MINI_PUBLIC_HOST)
    if MINI_PUBLIC_URL:
        try:
            u = urlparse(MINI_PUBLIC_URL if "://" in MINI_PUBLIC_URL else "https://" + MINI_PUBLIC_URL)
            if u.hostname:
                hosts.append(u.hostname)
        except Exception:
            pass
    try:
        ip = lan_ip()
        if ip:
            hosts.append(ip)
    except Exception:
        pass
    hosts.extend(["localhost", "127.0.0.1"])
    # unique, order preserved
    out, seen = [], set()
    for h in hosts:
        h = (h or "").strip().strip("[]")
        if not h or h in seen:
            continue
        seen.add(h)
        out.append(h)
    return out


def _is_probably_docker_bridge(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
        # Docker default bridges often 172.16/12; still could be real LAN – only warn
        return a.is_private and ip.startswith("172.")
    except Exception:
        return False


def public_base_url(use_ssl: bool) -> str:
    """URL die Handys erreichen koennen (nicht die Docker-interne IP)."""
    if MINI_PUBLIC_URL:
        return MINI_PUBLIC_URL
    scheme = "https" if use_ssl else "http"
    host = MINI_PUBLIC_HOST or lan_ip()
    return f"{scheme}://{host}:{PORT}"


def _gen_self_signed_cert(cert_path: Path, key_path: Path, cn: str = "dt-mini-browser"):
    """Erzeugt selbstsigniertes Zertifikat (cryptography oder openssl)."""
    try:
        from cryptography import x509
        from cryptography.x509.oid import NameOID
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        import datetime as _dt

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = issuer = x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, cn),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "DT Mini Browser"),
        ])
        # SAN: oeffentliche Hosts + localhost
        sans = []
        for h in _collect_advertise_hosts():
            try:
                sans.append(x509.IPAddress(ipaddress.ip_address(h)))
            except ValueError:
                sans.append(x509.DNSName(h))
        if not sans:
            sans = [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(_dt.datetime.utcnow() - _dt.timedelta(minutes=1))
            .not_valid_after(_dt.datetime.utcnow() + _dt.timedelta(days=825))
            .add_extension(x509.SubjectAlternativeName(sans), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .sign(key, hashes.SHA256())
        )
        key_path.write_bytes(
            key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.TraditionalOpenSSL,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        return
    except ImportError:
        pass
    # Fallback: openssl CLI
    import subprocess
    cmd = [
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
        "-keyout", str(key_path), "-out", str(cert_path),
        "-days", "825", "-subj", f"/CN={cn}/O=DT Mini Browser",
    ]
    subprocess.check_call(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _cert_fingerprint_sha256(cert_path: Path) -> str:
    """SHA-256 Fingerprint des Zertifikats (Hex, klein)."""
    pem = cert_path.read_bytes()
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        cert = x509.load_pem_x509_certificate(pem)
        return cert.fingerprint(hashes.SHA256()).hex()
    except Exception:
        pass
    # openssl fallback
    import subprocess, hashlib
    try:
        der = subprocess.check_output(
            ["openssl", "x509", "-in", str(cert_path), "-outform", "DER"],
            stderr=subprocess.DEVNULL,
        )
        return hashlib.sha256(der).hexdigest()
    except Exception:
        # roher PEM-Hash (nicht ideal, aber besser als nichts)
        return hashlib.sha256(pem).hexdigest()


def _write_qr_png(path: Path, data: str, box=6):
    """QR-Code als PNG schreiben (qrcode+PIL optional)."""
    try:
        import qrcode
        img = qrcode.make(data, border=2)
        img.save(path)
        return True
    except Exception as e:
        log.warning("QR konnte nicht erzeugt werden (%s). setup.txt enthaelt den Text.", e)
        return False


def prepare_security():
    """Token/Zertifikat anlegen, QR und setup.txt schreiben. Gibt (token, ssl_ctx_or_None, setup_uri) zurueck."""
    global MINI_TOKEN
    _ensure_minifiles()
    token = MINI_TOKEN
    if MINI_SETUP and not token and TOKEN_FILE.is_file():
        token = TOKEN_FILE.read_text(encoding="utf-8").strip()
        MINI_TOKEN = token
    if MINI_SETUP and not token:
        token = _gen_token()
        MINI_TOKEN = token
        TOKEN_FILE.write_text(token + "\n", encoding="utf-8")
        log.info("Auth-Token erzeugt und in %s gespeichert", TOKEN_FILE)
    elif token and MINI_SETUP:
        TOKEN_FILE.write_text(token + "\n", encoding="utf-8")

    use_ssl = MINI_SSL or (SSL_CERT_FILE.is_file() and SSL_KEY_FILE.is_file())
    if use_ssl and MINI_SETUP and (not SSL_CERT_FILE.is_file() or not SSL_KEY_FILE.is_file()):
        log.info("Erzeuge selbstsigniertes Zertifikat in %s …", MINI_FILES)
        _gen_self_signed_cert(SSL_CERT_FILE, SSL_KEY_FILE)
    if use_ssl and not (SSL_CERT_FILE.is_file() and SSL_KEY_FILE.is_file()):
        log.error("MINI_SSL aktiv, aber Zertifikat fehlt und konnte nicht erzeugt werden.")
        use_ssl = False

    fp = ""
    if use_ssl and SSL_CERT_FILE.is_file():
        fp = _cert_fingerprint_sha256(SSL_CERT_FILE)
        (MINI_FILES / "fingerprint.txt").write_text(fp + "\n", encoding="utf-8")

    base = public_base_url(use_ssl)
    # Warnung: Docker-Container-IP ist vom Handy nicht erreichbar
    try:
        host_only = urlparse(base).hostname or ""
        if not MINI_PUBLIC_HOST and not MINI_PUBLIC_URL and _is_probably_docker_bridge(host_only):
            log.warning(
                "Setup-URL nutzt vermutlich Docker-IP %s – vom Handy nicht erreichbar. "
                "Setze MINI_PUBLIC_HOST auf deine LAN-IP (z.B. 192.168.1.50) und "
                "loesche minifiles/server.crt + server.key, dann neu starten.",
                host_only,
            )
    except Exception:
        pass
    # Kompaktes Setup-Payload fuer QR / Zwischenablage (App parst dtmini:1|…)
    parts = ["dtmini:1", base]
    if token:
        parts.append(token)
    else:
        parts.append("")
    if fp:
        parts.append(fp)
    setup_uri = "|".join(parts)
    SETUP_FILE.write_text(setup_uri + "\n", encoding="utf-8")
    (MINI_FILES / "url.txt").write_text(base + "\n", encoding="utf-8")

    _write_qr_png(MINI_FILES / "qr-setup.png", setup_uri)
    if token:
        _write_qr_png(MINI_FILES / "qr-token.png", f"dtmini:token|{token}")
    if fp:
        # Nur Zertifikat-Fingerprint (+ URL-Schema-Hinweis)
        _write_qr_png(MINI_FILES / "qr-cert.png", f"dtmini:cert|{fp}|{base}")

    ssl_ctx = None
    if use_ssl:
        import ssl
        # Android 4.1 (API 16) kann oft nur TLS 1.0/1.1 – OpenSSL 3 default ist TLS 1.2+.
        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        try:
            ssl_ctx.minimum_version = ssl.TLSVersion.TLSv1
        except Exception:
            pass
        try:
            # SECLEVEL=0: alte Cipher (AES128-SHA etc.) fuer Android 4.x freigeben
            ssl_ctx.set_ciphers("DEFAULT:@SECLEVEL=0")
        except Exception:
            try:
                ssl_ctx.set_ciphers(
                    "ECDHE+AESGCM:ECDHE+CHACHA20:ECDHE+AES:RSA+AESGCM:RSA+AES:!aNULL:!eNULL:!MD5:!DSS"
                )
            except Exception:
                pass
        ssl_ctx.load_cert_chain(str(SSL_CERT_FILE), str(SSL_KEY_FILE))
        log.info("TLS: Minimum TLSv1 (Kompatibilitaet Android 4.1 / TLS 1.0+1.1)")

    log.debug("Setup-String (QR/App): %s", setup_uri)
    log.info("Dateien in %s: setup.txt, qr-setup.png%s%s",
             MINI_FILES,
             ", token.txt" if token else "",
             ", server.crt/key" if use_ssl else "")
    return token, ssl_ctx, setup_uri


@web.middleware
async def token_middleware(request, handler):
    """Wenn MINI_TOKEN gesetzt: X-Mini-Token Header oder ?token= erforderlich (ausser /ping)."""
    token = MINI_TOKEN
    if not token:
        return await handler(request)
    path = request.path
    if path in ("/ping",):
        return await handler(request)
    got = request.headers.get("X-Mini-Token") or request.rel_url.query.get("token") or ""
    if not hmac.compare_digest(got.encode(), token.encode()):
        return web.Response(status=401, text="unauthorized: missing or bad token")
    return await handler(request)


@web.middleware
async def debug_log_middleware(request, handler):
    resp = await handler(request)
    # nur Pfad, nie die Query (Token, getippte Texte)
    log.debug("%s %s -> %s", request.method, request.path, resp.status)
    return resp


async def h_setup(request):
    """Liefert setup.txt / Hinweis (nur aus privatem Netz sinnvoll; Token steht in der Datei)."""
    if SETUP_FILE.is_file():
        body = SETUP_FILE.read_text(encoding="utf-8")
    else:
        body = "no setup yet"
    return web.Response(text=body, content_type="text/plain; charset=utf-8")


async def h_qr(request):
    """PNG des Setup-QR (qr-setup.png)."""
    path = MINI_FILES / "qr-setup.png"
    kind = request.rel_url.query.get("t", "setup")
    if kind == "token":
        path = MINI_FILES / "qr-token.png"
    elif kind == "cert":
        path = MINI_FILES / "qr-cert.png"
    if not path.is_file():
        raise web.HTTPNotFound(text="qr not found")
    data = path.read_bytes()
    return web.Response(body=data, content_type="image/png", headers={"Cache-Control": "no-store"})


# --------------------------------------------------------------------------- Start

async def on_start(app):
    global CHROME_VER, UA
    app["pw"] = await async_playwright().start()
    kw = {"headless": True, "args": ["--disable-dev-shm-usage"]}
    if os.environ.get("MINI_NO_SANDBOX") == "1":
        kw["args"].append("--no-sandbox")
    if CHROME:
        kw["executable_path"] = CHROME
    app["session_lock"] = asyncio.Lock()
    for old in DOWNLOADS_DIR.iterdir():  # Reste vom letzten Lauf
        if old.is_file():
            old.unlink(missing_ok=True)
    if not ALLOW_PRIVATE:
        app["proxy"] = await asyncio.start_server(proxy_client, "127.0.0.1", 0, limit=262144)
        port = app["proxy"].sockets[0].getsockname()[1]
        kw["proxy"] = {"server": f"http://127.0.0.1:{port}"}
        kw["args"].append("--force-webrtc-ip-handling-policy=disable_non_proxied_udp")
    app["browser"] = await app["pw"].chromium.launch(**kw)
    try:
        ver = app["browser"].version
        # z.B. "130.0.6723.58" -> für UA oft major.0.0.0 üblich, wir nehmen die echte
        CHROME_VER = ver.split()[0] if ver else CHROME_VER
        UA = build_ua()
        log.info("Started Chromium, Version %s", CHROME_VER)
        log.info("DTMiniBrowserServer, Version %s", DTMB_VER)
    except Exception as e:
        log.warning("Chrome-Version could not be read: %s", short(e))
        log.info("Started Chromium")
    app["reaper"] = asyncio.create_task(reaper(app))


async def on_stop(app):
    app["reaper"].cancel()
    for s in list(app["sessions"].values()):
        await s.close()
    await app["browser"].close()
    await app["pw"].stop()
    if "proxy" in app:
        app["proxy"].close()


def lan_ip():
    try:
        sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sk.connect(("10.255.255.255", 1))
        ip = sk.getsockname()[0]
        sk.close()
        return ip
    except Exception:
        return "127.0.0.1"


def main():
    # lange (eingefuegte) Texte kommen per GET-URL: Zeilenlimit erhoehen
    token, ssl_ctx, setup_uri = prepare_security()
    app = web.Application(
        middlewares=[debug_log_middleware, token_middleware],
        handler_args={"max_line_size": 65536, "max_field_size": 65536},
    )
    app["sessions"] = {}
    app["setup_uri"] = setup_uri
    app.on_startup.append(on_start)
    app.on_cleanup.append(on_stop)
    app.add_routes([
        web.get("/ping", h_ping),
        web.get("/load", h_load),
        web.get("/tap", h_tap),
        web.get("/type", h_type),
        web.get("/back", h_back),
        web.get("/state", h_state),
        web.get("/img", h_img),
        web.get("/download", h_download),
        web.get("/setup", h_setup),
        web.get("/qr", h_qr),
    ])
    base = public_base_url(ssl_ctx is not None)
    log.info("Oeffentliche URL (QR/App): %s", base)
    log.info("Container/lokal: %s://%s:%d   |   Emulator: %s://10.0.2.2:%d",
             "https" if ssl_ctx else "http", lan_ip(), PORT,
             "https" if ssl_ctx else "http", PORT)
    if token:
        log.info("Token-Auth aktiv (Header X-Mini-Token oder ?token=)")
    if ssl_ctx:
        log.info("TLS aktiv – Zertifikat: %s", SSL_CERT_FILE)
    web.run_app(app, host=HOST, port=PORT, ssl_context=ssl_ctx, print=None, access_log=None)


if __name__ == "__main__":
    main()
    