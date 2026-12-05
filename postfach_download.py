#!/usr/bin/env python3
"""
Postfach-Downloader
-------------------
Öffnet ein Postfach im sichtbaren Browser, du loggst dich manuell ein (inkl. MFA),
danach lädt das Skript alle Dokumente der aktuellen Seite in den Zielordner.
Bereits bekannte Dokumente werden übersprungen.

Funktioniert mit normalen Links UND mit per JavaScript ausgelösten Downloads
(Klick auf Button/Icon/Zeile).

Aufruf:
    python postfach_download.py --list
    python postfach_download.py --record [name]         # NEUES Postfach aufzeichnen + in Config eintragen
    python postfach_download.py <postfach> --pause      # Playwright Inspector öffnen
    python postfach_download.py <postfach> --inspect    # Selektor-Kandidaten anzeigen
    python postfach_download.py <postfach> --dry-run    # nur zeigen, was geladen würde
    python postfach_download.py <postfach>              # echter Lauf
"""
import argparse
import hashlib
import json
import os
import re
import sys
import threading
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

import yaml

if getattr(sys, "frozen", False) and "PLAYWRIGHT_BROWSERS_PATH" not in os.environ:
    browser_cache = Path(
        os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")
    ) / "ms-playwright"
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(browser_cache)

from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

# Standard: klassische Links. Für JavaScript-Portale pro Postfach "link_selector" setzen.
DEFAULT_SELECTOR = (
    "a[href*='.pdf' i], a[download], a[href*='download' i], "
    "a[href*='dokument' i], a[href*='document' i]"
)
# Umgebendes Element eines Dokuments (Tabellenzeile/Listeneintrag), dessen Text
# (Datum + Titel) als stabiler Schlüssel zum Wiedererkennen dient.
DEFAULT_ROW_SELECTOR = "tr, li, [role='row'], article"
INSPECT_SELECTOR = "a, button, [role='button'], [role='link'], [onclick]"
INSPECT_WORDS = re.compile(
    r"pdf|download|herunter|dokument|document|öffnen|anzeigen|rechnung|brief|schreiben",
    re.I,
)
MANIFEST_NAME = ".postfach-manifest.json"


# ----------------------------------------------------------------- Hilfsfunktionen
def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def safe_name(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip().strip(".")
    return name or "dokument"


def unique_path(folder: Path, name: str) -> Path:
    path = folder / name
    n = 2
    while path.exists():
        path = folder / f"{Path(name).stem}_{n}{Path(name).suffix}"
        n += 1
    return path


def name_from_response(resp, url: str) -> str:
    cd = resp.headers.get("content-disposition", "")
    m = re.search(r"filename\*=(?:UTF-8'')?([^;]+)", cd, re.I)
    if m:
        name = unquote(m.group(1).strip().strip('"'))
    else:
        m = re.search(r'filename="?([^";]+)"?', cd, re.I)
        name = m.group(1) if m else unquote(Path(urlparse(url).path).name)
    name = safe_name(name or "dokument")
    if not Path(name).suffix and "pdf" in resp.headers.get("content-type", ""):
        name += ".pdf"
    return name


# ----------------------------------------------------------------- Manifest / Duplikate
def load_manifest(target: Path) -> dict:
    """Manifest = Quellen (Link/Zeilentext -> Datei) + Hashes (Inhalt -> Datei).
    Zusätzlich werden alle Dateien im Zielordner gehasht, damit auch Dokumente
    erkannt werden, die du früher manuell heruntergeladen hast."""
    path = target / MANIFEST_NAME
    manifest = {"sources": {}, "hashes": {}}
    if path.exists():
        manifest = json.loads(path.read_text(encoding="utf-8"))
    known = set(manifest["hashes"].values())
    for f in target.rglob("*"):
        if f.is_file() and not f.name.startswith(".") and f.name not in known:
            manifest["hashes"].setdefault(sha256(f.read_bytes()), f.name)
    return manifest


def save_manifest(target: Path, manifest: dict) -> None:
    (target / MANIFEST_NAME).write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )


def store(target: Path, manifest: dict, key: str, name: str, data: bytes) -> str:
    """Speichert die Datei, falls der Inhalt neu ist. Gibt 'neu' oder 'duplikat' zurück."""
    h = sha256(data)
    now = datetime.now().isoformat(timespec="seconds")
    if h in manifest["hashes"]:
        manifest["sources"][key] = {"file": manifest["hashes"][h], "sha256": h, "date": now}
        return "duplikat"
    path = unique_path(target, name)
    path.write_bytes(data)
    manifest["hashes"][h] = path.name
    manifest["sources"][key] = {"file": path.name, "sha256": h, "date": now}
    return "neu"


# ----------------------------------------------------------------- Schlüssel
def item_key(el, row_selector: str, index: int) -> str:
    """Stabiler Schlüssel für Elemente ohne echten Link: Text der umgebenden Zeile
    (Datum, Titel ...) plus Beschriftung des Elements selbst."""
    try:
        row_text = el.evaluate(
            """(node, sel) => {
                const row = node.closest(sel) || node.parentElement || node;
                return row.innerText || '';
            }""",
            row_selector,
        )
        own = el.evaluate(
            "n => (n.innerText || n.getAttribute('aria-label') || n.getAttribute('title') || '')"
        )
    except Exception:
        return f"idx:{index}"
    row_text = re.sub(r"\s+", " ", row_text or "").strip()[:150]
    own = re.sub(r"\s+", " ", own or "").strip()[:40]
    if not row_text and not own:
        return f"idx:{index}"
    return f"row:{row_text}|{own}"


# ----------------------------------------------------------------- Download
def click_and_capture(context, page, el, wait_s: int):
    """Klickt das Element und fängt das Dokument ab: entweder als echter Download
    oder als PDF-/Attachment-Antwort (z. B. wenn das Portal es in einem neuen Tab öffnet)."""
    before_pages = set(context.pages)
    url_before = page.url
    captured = []

    def on_response(resp):
        h = resp.headers
        ct = h.get("content-type", "").lower()
        cd = h.get("content-disposition", "").lower()
        if "application/pdf" in ct or "octet-stream" in ct or "attachment" in cd:
            captured.append(resp)

    context.on("response", on_response)
    result = None
    try:
        try:
            with page.expect_download(timeout=wait_s * 1000) as dl:
                el.click()
            d = dl.value
            result = (safe_name(d.suggested_filename), Path(d.path()).read_bytes())
        except PWTimeout:
            # Kein Download-Event: vielleicht wurde das PDF im Viewer/neuen Tab geladen
            page.wait_for_timeout(1500)
            for resp in reversed(captured):
                try:
                    result = (name_from_response(resp, resp.url), resp.body())
                    break
                except Exception:
                    continue
    except Exception as e:
        print(f"    Klick fehlgeschlagen: {str(e).splitlines()[0]}")
    finally:
        context.remove_listener("response", on_response)
        for extra in context.pages:
            if extra not in before_pages:
                try:
                    extra.close()
                except Exception:
                    pass
        if page.url != url_before:  # Portal hat im selben Tab navigiert -> zurück zur Liste
            try:
                page.go_back(wait_until="domcontentloaded", timeout=10000)
                page.wait_for_timeout(1000)
            except Exception:
                pass
    return result


def fetch(context, page, el, href, wait_s: int):
    """Echte Links: direkter Abruf mit den Login-Cookies. Sonst (oder falls der Link
    nur eine HTML-Seite liefert): Klick und Abfangen des Downloads."""
    if href:
        try:
            resp = context.request.get(href)
            if resp.ok and "text/html" not in resp.headers.get("content-type", ""):
                return name_from_response(resp, href), resp.body()
        except Exception:
            pass
    return click_and_capture(context, page, el, wait_s)


def load_all_documents(page, links, selector: str, timeout_s: int) -> int:
    """Klickt einen „Weitere anzeigen“-Kontrollpunkt, bis keine Zeilen mehr dazukommen."""
    clicks = 0
    max_clicks = 100
    while True:
        more = page.locator(selector)
        count = more.count()
        if count == 0:
            if clicks == 0:
                print(
                    "  Hinweis: „Weitere anzeigen“ wurde nicht gefunden; "
                    "es wird angenommen, dass alle Dokumente bereits geladen sind."
                )
            break
        if count != 1:
            raise RuntimeError(
                f"Der Selektor für „Weitere anzeigen“ trifft {count} Elemente statt genau eines."
            )
        if not more.is_visible() or not more.is_enabled():
            break
        if clicks >= max_clicks:
            raise RuntimeError(
                f"„Weitere anzeigen“ ist nach {max_clicks} Klicks weiterhin verfügbar."
            )

        before = links.count()
        more.click(timeout=15000)
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            after = links.count()
            current_more = page.locator(selector)
            if after > before or current_more.count() == 0:
                break
            if not current_more.is_visible():
                break
            page.wait_for_timeout(250)

        after = links.count()
        current_more = page.locator(selector)
        if after == before:
            if current_more.count() == 0 or not current_more.is_visible():
                break
            raise RuntimeError(
                "„Weitere anzeigen“ wurde geklickt, aber es wurden keine zusätzlichen "
                "Dokumente erkannt. Prüfe den Selektor und die Ladezeit."
            )
        clicks += 1

    return clicks


def process_bulk_page(context, page, mb, target, manifest, dry_run: bool) -> dict:
    """Markiert alle geladenen Dokumente und sammelt die ausgelösten Einzel-Downloads."""
    stats = {"neu": 0, "duplikat": 0, "übersprungen": 0, "fehler": 0}
    link_selector = mb.get("link_selector", DEFAULT_SELECTOR)
    row_selector = mb.get("row_selector", DEFAULT_ROW_SELECTOR)
    links = page.locator(link_selector)

    load_more_selector = mb.get("load_more_selector")
    if load_more_selector:
        expanded = load_all_documents(
            page,
            links,
            load_more_selector,
            int(mb.get("load_more_timeout", 30)),
        )
        if expanded:
            print(f"  Liste mit „Weitere anzeigen“ um {expanded} Schritt(e) erweitert.")

    count = links.count()
    print(f"  {count} Dokumente in der Liste")
    if count == 0:
        print("  Keine Dokumente gefunden.")
        return stats

    if dry_run:
        seen = set()
        for i in range(count):
            key = item_key(links.nth(i), row_selector, i)
            if key in seen or key in manifest["sources"]:
                stats["übersprungen"] += 1
                continue
            seen.add(key)
            print(f"  ? Sammel-Download: {key[:110]}")
            stats["neu"] += 1
        print("  --dry-run: Download-Button wird nicht geklickt; tatsächliche Dateien sind nicht prüfbar.")
        return stats

    select_all_selector = mb.get("select_all_selector")
    bulk_download_selector = mb.get("bulk_download_selector")
    if not select_all_selector or not bulk_download_selector:
        raise RuntimeError(
            "Für den Sammel-Download müssen select_all_selector und bulk_download_selector "
            "in der Mailbox-Konfiguration gesetzt sein."
        )

    select_all = page.locator(select_all_selector)
    if select_all.count() != 1:
        raise RuntimeError(
            f"Der Selektor für „Alle auswählen“ trifft {select_all.count()} Elemente statt genau eines."
        )
    select_all.check(timeout=10000)

    download_button = page.locator(bulk_download_selector)
    if download_button.count() != 1:
        raise RuntimeError(
            f"Der Sammel-Download-Selektor trifft {download_button.count()} Elemente statt genau eines."
        )
    if not download_button.is_visible() or not download_button.is_enabled():
        raise RuntimeError("Der Sammel-Download-Button ist nicht sichtbar oder nicht aktiviert.")

    downloads = []
    timeout_s = float(mb.get("bulk_download_timeout", 180))
    idle_timeout_s = float(mb.get("bulk_download_idle_timeout", 10))
    started_at = time.monotonic()
    last_download_at = started_at
    observed_downloads = 0

    def on_download(download):
        downloads.append(download)

    page.on("download", on_download)
    try:
        download_button.click(timeout=15000)
        deadline = started_at + timeout_s
        while time.monotonic() < deadline:
            page.wait_for_timeout(250)
            if len(downloads) > observed_downloads:
                observed_downloads = len(downloads)
                last_download_at = time.monotonic()
            quiet_for = time.monotonic() - last_download_at
            if downloads and len(downloads) >= count and quiet_for >= 2:
                break
            if downloads and quiet_for >= idle_timeout_s:
                break
    except PWTimeout:
        print("  ! Zeitüberschreitung beim Auslösen des Sammel-Downloads.")
        stats["fehler"] += 1
        return stats
    finally:
        page.remove_listener("download", on_download)

    if not downloads:
        print(f"  ! Innerhalb von {timeout_s:g} Sekunden wurde kein PDF-Download erkannt.")
        stats["fehler"] += 1
        return stats
    if len(downloads) < count:
        missing = count - len(downloads)
        print(
            f"  ! Nur {len(downloads)} von {count} erwarteten Downloads erkannt "
            f"({missing} fehlen möglicherweise)."
        )
        stats["fehler"] += missing

    for index, download in enumerate(downloads, 1):
        try:
            data = Path(download.path()).read_bytes()
        except OSError as exc:
            print(f"  ! Download-Datei {index} konnte nicht gelesen werden: {exc}")
            stats["fehler"] += 1
            continue
        name = safe_name(download.suggested_filename or f"dokument-{index}.pdf")
        key = f"bulk:{name}:{sha256(data)}"
        status = store(target, manifest, key, name, data)
        stats[status] += 1
        print(f"  {'+' if status == 'neu' else '='} {name} ({status})")
        save_manifest(target, manifest)
    return stats


def process_page(context, page, mb, target, manifest, dry_run: bool) -> dict:
    if mb.get("bulk_download_selector"):
        return process_bulk_page(context, page, mb, target, manifest, dry_run)

    selector = mb.get("link_selector", DEFAULT_SELECTOR)
    row_selector = mb.get("row_selector", DEFAULT_ROW_SELECTOR)
    wait_s = int(mb.get("click_timeout", 10))
    stats = {"neu": 0, "duplikat": 0, "übersprungen": 0, "fehler": 0}

    links = page.locator(selector)
    count = links.count()
    print(f"  {count} Kandidaten auf {page.url}")
    if count == 0:
        print("  Nichts gefunden. Mit --inspect nach einem passenden link_selector suchen.")
        return stats

    seen = Counter()
    for i in range(count):
        el = links.nth(i)
        try:
            raw_href = el.get_attribute("href", timeout=2000)
        except Exception:
            raw_href = None
        href = (
            urljoin(page.url, raw_href)
            if raw_href and not raw_href.lower().startswith(("javascript:", "#", "mailto:"))
            else None
        )
        key = href or item_key(el, row_selector, i)
        seen[key] += 1
        if href and seen[key] > 1:
            continue  # derselbe Link mehrfach auf der Seite
        if not href and seen[key] > 1:
            key = f"{key}#{seen[key]}"  # gleicher Titel+Datum, aber anderes Dokument

        if key in manifest["sources"]:
            stats["übersprungen"] += 1
            continue
        if dry_run:
            print(f"  ? NEU: {key[:110]}")
            stats["neu"] += 1
            continue

        result = fetch(context, page, el, href, wait_s)
        if result is None:
            print(f"  ! Kein Dokument erhalten: {key[:90]}")
            stats["fehler"] += 1
            continue
        name, data = result
        status = store(target, manifest, key, name, data)
        stats[status] += 1
        print(f"  {'+' if status == 'neu' else '='} {name} ({status})")
        save_manifest(target, manifest)  # nach jedem Dokument sichern
    return stats


# ----------------------------------------------------------------- Inspect
def inspect_page(page) -> None:
    """Listet klickbare Elemente mit dokumenttypischen Begriffen und schlägt Selektoren vor."""
    els = page.locator(INSPECT_SELECTOR)
    suggestions = Counter()
    examples = {}
    for i in range(els.count()):
        try:
            info = els.nth(i).evaluate(
                """n => ({
                    tag: n.tagName.toLowerCase(),
                    text: (n.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 50),
                    aria: n.getAttribute('aria-label') || '',
                    title: n.getAttribute('title') || '',
                    cls: (n.className && n.className.toString) ? n.className.toString() : '',
                    id: n.id || '',
                    onclick: (n.getAttribute('onclick') || '').slice(0, 60),
                })""",
                timeout=2000,
            )
        except Exception:
            continue
        if not INSPECT_WORDS.search(" ".join(info.values())):
            continue
        classes = [c for c in info["cls"].split() if re.fullmatch(r"[A-Za-z_][\w-]*", c)]
        if classes:
            sel = info["tag"] + "".join("." + c for c in classes[:2])
        elif info["aria"]:
            sel = f'{info["tag"]}[aria-label="{info["aria"]}"]'
        elif info["title"]:
            sel = f'{info["tag"]}[title="{info["title"]}"]'
        else:
            sel = info["tag"]
        suggestions[sel] += 1
        examples.setdefault(sel, info)

    if not suggestions:
        print("  Keine Kandidaten gefunden. Tipp: Im Browser Rechtsklick auf das Dokument "
              "-> Untersuchen -> Rechtsklick auf das Element -> Copy -> Copy selector.")
        return
    print("  Selektor-Kandidaten (Anzahl | Selektor | Beispieltext):")
    for sel, n in suggestions.most_common(15):
        ex = examples[sel]
        label = ex["text"] or ex["aria"] or ex["title"] or ex["onclick"]
        print(f"   {n:3} | {sel} | {label}")
    print("  Passenden Selektor als link_selector in die config.yaml eintragen.")


# ----------------------------------------------------------------- Schritte (Makro)
def run_steps(context, steps: list) -> None:
    """Läuft nach dem manuellen Login den in der Config hinterlegten Weg zur
    Dokumentenliste ab. Schlägt ein Schritt fehl, navigierst du von Hand weiter."""
    for n, step in enumerate(steps, 1):
        page = context.pages[-1]
        try:
            if "goto" in step:
                page.goto(step["goto"])
            elif "click" in step:
                page.locator(step["click"]).first.click(timeout=15000)
            elif "wait_for" in step:
                page.locator(step["wait_for"]).first.wait_for(timeout=30000)
            elif "wait" in step:
                page.wait_for_timeout(int(float(step["wait"]) * 1000))
            else:
                raise ValueError(f"unbekannter Schritt: {step}")
            page.wait_for_timeout(500)
            print(f"  Schritt {n}/{len(steps)} ok: {step}")
        except Exception as e:
            print(f"  Schritt {n} fehlgeschlagen ({step}): {str(e).splitlines()[0]}")
            input("  Bitte von Hand zur Dokumentenliste navigieren, dann Enter ... ")
            return
    context.pages[-1].wait_for_timeout(1000)


# ----------------------------------------------------------------- Aufzeichnung (Wizard)
# Wird per Init-Script in jede Seite des Browsers eingeschleust. Meldet Klicks (Weg zur
# Liste) bzw. gewählte Dokumente (Pick-Modus) an Python. Tastatureingaben (Passwörter!)
# werden nie erfasst.
RECORDER_JS = r"""
(() => {
  if (window.__pfInstalled) return;
  window.__pfInstalled = true;
  const CLICKABLE = 'a,button,[role=button],[role=link],[role=menuitem],[role=tab],summary,input[type=submit],[onclick]';
  const norm = s => (s || '').replace(/\s+/g, ' ').trim();
  const stable = c => /^[A-Za-z_][\w-]*$/.test(c) && !/\d{3,}/.test(c) && !/^ng-/.test(c);
  const classesOf = el => [...el.classList].filter(stable);
  const roleOf = c => {
    const tag = c.tagName.toLowerCase();
    return c.getAttribute('role') || (tag === 'a' ? 'link' : tag === 'button' ? 'button' : '');
  };
  function selectorFor(c) {
    const tag = c.tagName.toLowerCase();
    const role = roleOf(c);
    const name = norm(c.getAttribute('aria-label') || c.innerText || c.getAttribute('title') || c.value);
    if (role && name && name.length <= 50)
      return `role=${role}[name='${name.replace(/\\/g, '\\\\').replace(/'/g, "\\'")}']`;
    if (c.id && !/\d{3,}/.test(c.id)) return '#' + CSS.escape(c.id);
    return tag + classesOf(c).slice(0, 2).map(x => '.' + x).join('');
  }
  document.addEventListener('click', e => {
    const t = e.target;
    const c = (t && t.closest) ? (t.closest(CLICKABLE) || t) : t;
    try {
      if (window.__pfMode === 'pick') {
        e.preventDefault(); e.stopPropagation(); e.stopImmediatePropagation();
        c.setAttribute('data-pf-picked', '1');
        const anc = [];
        let p = c.parentElement;
        for (let i = 0; i < 4 && p && p !== document.body; i++) {
          anc.push({tag: p.tagName.toLowerCase(), classes: classesOf(p)});
          p = p.parentElement;
        }
        window.__pf_pick({
          tag: c.tagName.toLowerCase(), role: roleOf(c), classes: classesOf(c),
          aria: c.getAttribute('aria-label') || '', title: c.getAttribute('title') || '',
          text: norm(c.innerText).slice(0, 150), anc: anc,
        });
        return;
      }
      window.__pf_record({sel: selectorFor(c)});
    } catch (err) {}
  }, true);
})();
"""


def common_tokens(strings) -> list:
    """Wörter (>= 5 Buchstaben), die in allen Texten vorkommen, längste zuerst."""
    sets = [set(re.findall(r"[A-Za-zÄÖÜäöüß]{5,}", s.lower())) for s in strings]
    common = set.intersection(*sets) if sets else set()
    common -= {"megabyte", "kilobyte", "gigabyte", "bytes", "kbyte", "mbyte"}
    return sorted(common, key=len, reverse=True)


def common_ancestors(picks) -> list:
    """Pro Ebene über dem Element: (Tag, gemeinsame Klassen) aller gewählten Dokumente."""
    depth = min(len(p["anc"]) for p in picks)
    levels = []
    for j in range(depth):
        tags = {p["anc"][j]["tag"] for p in picks}
        classes = [c for c in picks[0]["anc"][j]["classes"]
                   if all(c in p["anc"][j]["classes"] for p in picks[1:])]
        levels.append((tags.pop() if len(tags) == 1 else "", classes[:2]))
    return levels


def build_candidates(picks) -> list:
    """Leitet aus den gewählten Dokumenten allgemeine Selektoren ab: nur was bei
    ALLEN gleich ist (Klassen, Wörter im aria-label/Text), nicht der Titel."""
    tags = {p["tag"] for p in picks}
    tag = tags.pop() if len(tags) == 1 else ""
    common_cls = [c for c in picks[0]["classes"] if all(c in p["classes"] for p in picks[1:])]
    bases = []
    if tag or common_cls:
        bases.append(tag + "".join("." + c for c in common_cls[:3]))
    for field, attr in (("aria", "aria-label"), ("title", "title")):
        if all(p[field] for p in picks):
            for tok in common_tokens([p[field] for p in picks])[:3]:
                bases.append(f"{tag}[{attr}*='{tok}' i]")
    if all(p["text"] for p in picks):
        for tok in common_tokens([p["text"] for p in picks])[:2]:
            bases.append(f"{tag or '*'}:has-text('{tok}')")
    prefixes = ["".join("." + c for c in classes)
                for _, classes in common_ancestors(picks) if classes]
    cands = list(bases) + [f"{pre} {b}" for pre in prefixes for b in bases]
    return list(dict.fromkeys(c for c in cands if c.strip()))


ACTION_WORDS = re.compile(r"herunterlad|download|dokument|document|öffnen|anzeigen", re.I)


def evaluate_candidates(page, cands) -> list:
    """Nur Selektoren behalten, die ALLE gewählten Dokumente treffen; sortiert nach Trefferzahl."""
    marked = page.locator("[data-pf-picked]").count()
    out = []
    for c in cands:
        try:
            total = page.locator(c).count()
            hits = page.locator(c).and_(page.locator("[data-pf-picked]")).count()
        except Exception:
            continue
        if marked and hits == marked:
            out.append((total, c))
    out.sort(key=lambda t: (t[0], 0 if ACTION_WORDS.search(t[1]) else 1, len(t[1])))
    return out


def append_mailbox(config_path: Path, name: str, mb: dict) -> None:
    """Hängt das Postfach als Text an die Config an (Kommentare bleiben erhalten)."""
    block = yaml.safe_dump({name: mb}, allow_unicode=True, sort_keys=False, width=1000)
    block = "".join(("  " + line) if line.strip() else line for line in block.splitlines(True))
    if config_path.exists():
        text = config_path.read_text(encoding="utf-8")
        if not text.endswith("\n"):
            text += "\n"
    else:
        text = "state_dir: ~/.postfach-downloader\n\nmailboxes:\n"
    config_path.write_text(text + "\n" + block, encoding="utf-8")


def record_mailbox(cfg: dict, config_path: Path, name=None) -> None:
    """Wizard: fragt Name, URL und Zielordner ab, zeichnet den Weg zur Dokumentenliste auf,
    leitet aus zwei angeklickten Dokumenten den link_selector ab und schreibt alles in die Config."""
    existing = cfg.get("mailboxes") or {}
    while True:
        name = (name or input("Name des Postfachs (z. B. nuernberger): ")).strip()
        if not re.fullmatch(r"[\w-]+", name):
            print("  Bitte nur Buchstaben, Ziffern, - und _ verwenden.")
            name = None
        elif name in existing:
            print(f"  '{name}' gibt es schon in der Config. Bitte anderen Namen wählen.")
            name = None
        else:
            break
    url = ""
    while not url.startswith(("http://", "https://")):
        url = input("URL der Postfach- oder Login-Seite: ").strip()
    default_target = f"~/Dokumente/Verträge/{name.capitalize()}"
    target = input(f"Zielordner [{default_target}]: ").strip() or default_target

    state = Path(cfg.get("state_dir", "~/.postfach-downloader")).expanduser()
    profile = state / "profiles" / name
    profile.mkdir(parents=True, exist_ok=True)

    recorded, picks = [], []
    rec = {"on": False, "last": ("", 0.0)}
    link_selector = row_selector = None

    def on_click(source, info):
        if not rec["on"]:
            return
        now = time.monotonic()
        if info["sel"] == rec["last"][0] and now - rec["last"][1] < 0.5:
            return  # doppelte Klick-Events desselben Elements
        rec["last"] = (info["sel"], now)
        recorded.append(info["sel"])
        print(f"    + click: {info['sel']}")

    def on_pick(source, info):
        picks.append(info)
        label = info.get("aria") or info.get("text") or info.get("tag")
        print(f"    Dokument gewählt: {label[:70]}")

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            str(profile), headless=False, accept_downloads=True
        )
        context.expose_binding("__pf_record", on_click)
        context.expose_binding("__pf_pick", on_pick)
        context.add_init_script(RECORDER_JS)

        def wait_enter(prompt: str) -> str:
            """Wartet auf Enter im Terminal und lässt dabei Playwright Browser-Ereignisse
            verarbeiten (sonst kämen die aufgezeichneten Klicks erst verspätet an)."""
            result, done = {}, threading.Event()

            def reader():
                result["line"] = input(prompt)
                done.set()

            threading.Thread(target=reader, daemon=True).start()
            while not done.is_set():
                try:
                    context.pages[-1].wait_for_timeout(200)
                except Exception:
                    time.sleep(0.2)
            return result.get("line", "")

        page = context.pages[0] if context.pages else context.new_page()
        page.goto(url)

        wait_enter("\n[1/3] Bitte einloggen (inkl. MFA). Das wird NICHT aufgezeichnet.\n"
                   "      Danach hier Enter ... ")
        rec["on"] = True
        wait_enter("\n[2/3] Klicke dich jetzt zur Dokumentenliste. Jeder Klick wird als Schritt notiert.\n"
                   "      Sobald die Liste sichtbar ist, hier Enter ... ")
        rec["on"] = False

        # Pick-Modus: Klicks werden abgefangen (nichts wird geöffnet/geladen) und gemeldet
        context.add_init_script("window.__pfMode = 'pick';")
        for pg in context.pages:
            try:
                pg.evaluate("window.__pfMode = 'pick'")
            except Exception:
                pass
        print("\n[3/3] Klicke jetzt ZWEI verschiedene Dokumente in der Liste an.\n"
              "      Es wird nichts geöffnet oder geladen, sie werden nur markiert.")
        manual = False
        while True:
            line = wait_enter("      Danach Enter ... (oder 's' = Selektor selbst eintragen) ")
            if line.strip().lower() == "s":
                manual = True
                break
            doc_page = context.pages[-1]
            if doc_page.locator("[data-pf-picked]").count() >= 2:
                break
            print("      Bitte mindestens zwei verschiedene Dokumente anklicken.")

        doc_page = context.pages[-1]
        if not manual:
            cands = evaluate_candidates(doc_page, build_candidates(picks))
            if not cands:
                print("  Kein gemeinsamer Selektor gefunden.")
                manual = True
            else:
                n = input("\nWie viele Dokumente siehst du in der Liste? (Zahl, Enter = weiß nicht): ").strip()
                chosen = None
                if n.isdigit():
                    exact = [(t, c) for t, c in cands if t == int(n)]
                    if exact:
                        chosen = exact[0]
                if chosen is None:
                    print("  Kandidaten (Treffer | Selektor):")
                    for i, (t, c) in enumerate(cands[:8], 1):
                        print(f"   {i}) {t:3} | {c}")
                    pick = input("  Nummer wählen (Enter = 1) oder eigenen Selektor eingeben: ").strip()
                    if not pick:
                        chosen = cands[0]
                    elif pick.isdigit() and 1 <= int(pick) <= min(8, len(cands)):
                        chosen = cands[int(pick) - 1]
                    else:
                        link_selector = pick
                if chosen:
                    total, link_selector = chosen
                    for tag, classes in common_ancestors(picks):
                        if classes:
                            sel = tag + "".join("." + c for c in classes)
                            if doc_page.locator(sel).count() == total:
                                row_selector = sel  # eine Karte/Zeile pro Dokument
                                break
        if manual and not link_selector:
            link_selector = input("link_selector (CSS-/Playwright-Selektor, Enter = Standard): ").strip() or None
        try:
            doc_page.evaluate(
                "document.querySelectorAll('[data-pf-picked]').forEach(e => e.removeAttribute('data-pf-picked'))"
            )
        except Exception:
            pass
        context.close()

    if recorded:
        print("\nAufgezeichnete Schritte:")
        for i, s in enumerate(recorded, 1):
            print(f"  {i}. click: {s}")
        ans = input("Nummern zum Löschen (z. B. 2,3), Enter = alle übernehmen: ")
        drop = {int(x) for x in re.findall(r"\d+", ans)}
        recorded = [s for i, s in enumerate(recorded, 1) if i not in drop]

    mb = {"url": url, "target": target}
    if recorded:
        mb["steps"] = [{"click": s} for s in recorded]
    if link_selector:
        mb["link_selector"] = link_selector
    if row_selector:
        mb["row_selector"] = row_selector
    append_mailbox(config_path, name, mb)

    print(f"\n'{name}' wurde in {config_path} eingetragen:")
    print("  " + yaml.safe_dump(mb, allow_unicode=True, sort_keys=False, width=1000).rstrip().replace("\n", "\n  "))
    if not link_selector:
        print("Hinweis: Kein link_selector gesetzt, es gilt die Standard-Heuristik. Findet sie "
              f"nichts, hilft:  python postfach_download.py {name} --inspect")
    print(f"Prüfen mit:  python postfach_download.py {name} --dry-run")


# ----------------------------------------------------------------- Ablauf
def run(name: str, cfg: dict, dry_run: bool, inspect: bool, pause: bool = False) -> None:
    mb = cfg["mailboxes"][name]
    target = Path(mb["target"]).expanduser()
    target.mkdir(parents=True, exist_ok=True)
    state = Path(cfg.get("state_dir", "~/.postfach-downloader")).expanduser()
    profile = state / "profiles" / name
    profile.mkdir(parents=True, exist_ok=True)

    manifest = None
    if not (inspect or pause):
        print(f"Prüfe vorhandene Dateien in {target} ...")
        manifest = load_manifest(target)
    total = {"neu": 0, "duplikat": 0, "übersprungen": 0, "fehler": 0}

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            str(profile),
            headless=False,
            accept_downloads=True,
            channel=mb.get("channel"),  # z. B. "chrome", falls ein Portal Chromium blockt
        )
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(mb["url"])
        if pause:
            input("\nBitte einloggen (inkl. MFA) - das NICHT aufzeichnen. Danach Enter, "
                  "dann öffnet sich der Playwright Inspector ... ")
            print("Im Inspector oben auf 'Record' klicken und im Browser zur Dokumentenliste "
                  "klicken. Den erzeugten Code im Inspector kopieren/auswerten, mit 'Pick locator' "
                  "kannst du außerdem einzelne Elemente anwählen. Zum Beenden Inspector schließen.")
            context.pages[-1].pause()
            context.close()
            return

        steps = mb.get("steps")
        if steps:
            input("\nBitte einloggen (inkl. MFA). Danach Enter - der Weg zur "
                  "Dokumentenliste wird automatisch abgelaufen ... ")
            run_steps(context, steps)
            if mb.get("bulk_download_selector"):
                input("Bitte „Weitere Anzeigen“ so oft anklicken, bis alle gewünschten "
                      "Dokumente sichtbar sind. Danach Enter ... ")
        else:
            prompt = ("\nBitte einloggen (inkl. MFA) und zur Dokumentenliste navigieren. ")
            if mb.get("bulk_download_selector"):
                prompt += "Bei Barmenia außerdem „Weitere Anzeigen“ so oft anklicken, "
                prompt += "bis alle gewünschten Dokumente sichtbar sind. "
            input(prompt + "Dann Enter ... ")

        while True:
            page = context.pages[-1]  # zuletzt geöffneter Tab
            if inspect:
                inspect_page(page)
            else:
                stats = process_page(context, page, mb, target, manifest, dry_run)
                for k, v in stats.items():
                    total[k] += v
            answer = input("\nNächste Seite/Ansicht öffnen und Enter drücken "
                           "(oder 'q' zum Beenden): ")
            if answer.strip().lower() == "q":
                break
        context.close()

    if not inspect:
        if not dry_run:
            save_manifest(target, manifest)
        label = "Würde laden" if dry_run else "Fertig"
        print(f"\n{label}: {total['neu']} neu, {total['duplikat']} Duplikate, "
              f"{total['übersprungen']} bereits bekannt, {total['fehler']} Fehler.")


EPILOG = """\
Typischer Ablauf
  1. Neues Postfach anlegen:        python postfach_download.py --record
  2. Prüfen (lädt nichts):          python postfach_download.py <name> --dry-run
  3. Dokumente laden:               python postfach_download.py <name>
  Alle Postfächer anzeigen:         python postfach_download.py --list

Pro Lauf wird EIN Postfach bearbeitet: Browser öffnet sich, du loggst dich manuell ein
(inkl. MFA), danach lädt das Skript die Dokumente der sichtbaren Seite. Danach kannst du
die nächste Seite öffnen und Enter drücken, oder mit 'q' beenden. Bereits bekannte
Dokumente (per Link/Zeilentext und Datei-Hash) werden nicht erneut geladen.

Optionen pro Postfach in der config.yaml
  url             Postfach- oder Login-Seite (Pflicht)
  target          Zielordner (Pflicht)
  steps           Klickfolge zur Dokumentenliste nach dem Login, z. B.
                    - click: "role=link[name='Postfach']"
                    - goto: https://...    - wait_for: ".row"    - wait: 2
  link_selector   Selektor des Elements, das ein Dokument lädt (Link oder JS-Button)
  row_selector    Umgebendes Element eines Dokuments (Zeile/Karte); dessen Text dient
                  als Schlüssel zum Wiedererkennen
  load_more_selector   Optionaler Selektor für „Weitere anzeigen“; wird bis zum Listenende geklickt
  select_all_selector  Checkbox zum Markieren aller geladenen Dokumente
  bulk_download_selector Button für den Sammel-Download mehrerer einzelner Dateien
  bulk_download_timeout Maximale Wartezeit auf die Download-Ereignisse (180 Sekunden)
  bulk_download_idle_timeout Ruhezeit zwischen Downloads, bevor der Batch endet (10 Sekunden)
  click_timeout   Sekunden, die nach einem Klick auf den Download gewartet wird (10)
  channel         z. B. chrome, falls ein Portal das mitgelieferte Chromium blockt

Hilfsmodi für Selektoren
  --inspect       listet klickbare Elemente mit Selektor-Vorschlägen
  --pause         öffnet den Playwright Inspector (manuelles Aufzeichnen/Picken)
"""


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Dokumente aus Online-Postfächern in lokale Ordner laden.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    default_config = (
        Path(sys.executable).resolve().parent / "config.yaml"
        if getattr(sys, "frozen", False)
        else Path(__file__).resolve().parent / "config.yaml"
    )
    ap.add_argument("mailbox", nargs="?",
                    help="Name des Postfachs aus der Config (bei --record: Name des neuen Postfachs)")
    ap.add_argument(
        "--config",
        default=str(default_config),
        help="Pfad zur Config (Standard: config.yaml neben Skript/Executable)",
    )
    ap.add_argument("--list", action="store_true", help="Postfächer der Config anzeigen")
    ap.add_argument("--dry-run", action="store_true", help="Nur anzeigen, was geladen würde")
    ap.add_argument("--record", action="store_true",
                    help="Neues Postfach aufzeichnen (fragt Name, URL, Zielordner ab) und in die Config eintragen")
    ap.add_argument("--pause", action="store_true",
                    help="Playwright Inspector öffnen (manuelles Aufzeichnen/Selektoren picken)")
    ap.add_argument("--inspect", action="store_true",
                    help="Klickbare Elemente analysieren und Selektoren vorschlagen")
    args = ap.parse_args()

    config_path = Path(args.config).expanduser()
    if args.record:
        cfg = (yaml.safe_load(config_path.read_text(encoding="utf-8")) if config_path.exists() else None) or {}
        record_mailbox(cfg, config_path, args.mailbox)
        return
    cfg = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if args.list or not args.mailbox:
        for n, mb in cfg["mailboxes"].items():
            print(f"{n:20} {mb['url']}  ->  {mb['target']}")
        return
    if args.mailbox not in cfg["mailboxes"]:
        sys.exit(f"Unbekanntes Postfach '{args.mailbox}'. Mit --list anzeigen.")
    run(args.mailbox, cfg, args.dry_run, args.inspect, args.pause)


if __name__ == "__main__":
    main()
