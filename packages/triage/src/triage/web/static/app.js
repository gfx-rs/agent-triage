// The script of each page. Public pages show their content without it; each write needs it.
//
// Text goes into the page only as text (`textContent`), never as HTML. The one exception is a
// region of `live` or `activity`, or the text of `showReview`, which comes from a fetch of the same
// site, parsed by `DOMParser`.

// The time between two fetches of a page with live regions.
const LIVE_EVERY = 30000;
// The time between two fetches of the activity: while someone looks or a loop works, and else.
const ACTIVITY_FAST = 1000;
const ACTIVITY_SLOW = 5000;
// `YYYY-MM-DD HH:MM` and the zone abbreviation, in the time zone of the browser.
const TIME = new Intl.DateTimeFormat("en-US", {
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
  timeZoneName: "short",
});
// Compares text with the numbers in it as numbers, case ignored.
const COLLATOR = new Intl.Collator("en", { numeric: true, sensitivity: "base" });
// The qualifiers that a number alone also matches. They have no menu.
const NUMBERS = ["id", "pr"];

localTimes(document);
labelColors(document);
const updateLive = live();
const updateActivity = activity();
document.querySelectorAll("form.settings").forEach(autosave);
browserZone();
document.querySelector("select[name=theme]")?.addEventListener("change", showTheme);
dispatchButtons();
changeButtons();
postForm();
postState();
writeForm();
movable();
closeBoxes();
document.querySelector("[data-logout]")?.addEventListener("click", logout);
document.querySelectorAll("[data-filter]").forEach(filter);
document.querySelectorAll("table[data-filter], [data-filter] table").forEach(sortable);
addEventListener("keydown", slashKey);
copyButtons();
document.querySelectorAll("[data-find]").forEach(find);
sections();

/**
 * Sends a POST of `body`, an object of text values, with the CSRF token of the page. Gives the
 * answer, or throws if the server did not answer. The request continues if the user leaves the
 * page.
 */
function post(url, body = {}) {
  // The work that the request starts shows at once.
  if (updateActivity) setTimeout(updateActivity, 300);
  return fetch(url, {
    method: "POST",
    keepalive: true,
    headers: {
      "Content-Type": "application/json",
      "X-CSRF-Token": document.querySelector("meta[name=csrf]")?.content ?? "",
    },
    body: JSON.stringify(body),
  });
}

/** Gives the document at `url`. It is inert: it runs no script and loads nothing. */
async function load(url) {
  const answer = await fetch(url, { cache: "no-store" }).catch(() => null);
  if (!answer) throw new Error("the server did not answer");
  if (!answer.ok) {
    const error = new Error(`the server answered ${answer.status}`);
    error.status = answer.status;
    throw error;
  }
  return inert(await answer.text());
}

/** Gives the document of the HTML of an answer of this site. */
function inert(html) {
  return new DOMParser().parseFromString(html, "text/html");
}

/** The error text of a 422 answer: the message of each field, one on each line. */
async function errorText(answer) {
  return Object.values((await answer.json()).errors).join("\n");
}

async function logout() {
  try {
    await post("/logout");
  } finally {
    location.assign("/");
  }
}

/**
 * Shows each `<time datetime>` under `root` in the time zone of the browser. A `time.ago` keeps
 * its text, such as "5 min ago", and gets the time as its title. A `time.clock` shows the time of
 * day with the seconds.
 */
function localTimes(root) {
  for (const time of root.querySelectorAll("time[datetime]")) {
    const date = new Date(time.dateTime);
    if (Number.isNaN(date.getTime())) continue;
    const p = Object.fromEntries(TIME.formatToParts(date).map((x) => [x.type, x.value]));
    const text = `${p.year}-${p.month}-${p.day} ${p.hour}:${p.minute} ${p.timeZoneName}`;
    if (time.matches(".ago, .clock")) time.title = text;
    else time.textContent = text;
    if (time.matches(".clock")) time.textContent = date.toTimeString().slice(0, 8);
  }
}

/**
 * Gives each `[data-color]` chip under `root` the color of its label, 6 hex digits, with dark or
 * light text, whichever has the higher contrast (WCAG 2) with the color.
 */
function labelColors(root) {
  for (const chip of root.querySelectorAll("[data-color]")) {
    const hex = chip.dataset.color;
    if (!/^[0-9a-f]{6}$/.test(hex)) continue;
    const [r, g, b] = [0, 2, 4].map((i) => {
      const value = parseInt(hex.slice(i, i + 2), 16) / 255;
      return value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4;
    });
    // At this luminance, the two texts have the same contrast.
    const light = 0.2126 * r + 0.7152 * g + 0.0722 * b > 0.215;
    chip.style.setProperty("--label", `#${hex}`);
    chip.style.setProperty("--label-text", light ? "#1f2328" : "#ffffff");
  }
}

/**
 * Adds a search before `target` that hides each row that does not match, with a menu for each
 * qualifier of the rows, and the count of the rows. `data-filter` names the rows. `data-q-author` of
 * a row or its section has the values of `author:`, joined with `|`. `target` is a table, or an
 * element with a table in each child, whose `<h2>` counts as text of its rows. A table or child
 * with no match hides. A search opens the `<details>` children with a match. It is in the URL, as
 * `q`, or as `q2` for a second `target`. A `rows` event of `target` tells that its rows changed.
 */
function filter(target, index) {
  const outer = target.closest(".scroll") || target;
  const parts = target.matches("table") ? [outer] : [...target.children];
  const sections = parts.filter((part) => part.matches("details"));
  const box = document.createElement("form");
  box.className = "filter";
  box.setAttribute("role", "search");
  const input = document.createElement("input");
  input.type = "search";
  input.name = index ? `q${index + 1}` : "q";
  input.value = new URLSearchParams(location.search).get(input.name) ?? "";
  input.placeholder = `Filter ${target.dataset.filter}`;
  input.setAttribute("aria-label", input.placeholder);
  const count = document.createElement("span");
  count.className = "muted";
  count.setAttribute("aria-live", "polite");
  const side = document.createElement("div");
  side.append(count);
  box.append(input, side);
  const none = document.createElement("p");
  none.className = "empty";
  none.textContent = "Nothing matches the filter.";
  outer.before(box, none);
  // The qualifiers of the rows, and the select of each one that has a menu.
  let known = new Set();
  const menus = new Map();
  let items = [];
  // The sections that were open before the search.
  let opened = null;
  let timer = 0;

  function read() {
    items = parts.flatMap((part) => {
      const name = part.querySelector("h2")?.textContent ?? "";
      return [...part.querySelectorAll("tbody tr")].map((row) => ({
        part,
        row,
        text: `${name} ${row.textContent}`.toLowerCase(),
        values: qualifiers(part, row),
      }));
    });
    known = new Set(items.flatMap(({ values }) => [...values.keys()]));
    for (const name of known) {
      if (NUMBERS.includes(name)) continue;
      if (!menus.has(name)) menus.set(name, menu(name));
      const select = menus.get(name);
      // New options close an open menu.
      if (select === document.activeElement) continue;
      const values = new Set(items.flatMap((item) => item.values.get(name) ?? []));
      const title = name[0].toUpperCase() + name.slice(1);
      const options = [...values].sort(COLLATOR.compare).map((x) => new Option(x, x));
      select.replaceChildren(new Option(title, ""), ...options);
      select.setAttribute("aria-label", title);
      select.hidden = values.size < 2;
    }
    show();
  }

  function menu(name) {
    const select = document.createElement("select");
    count.before(select);
    select.addEventListener("change", () => {
      const { value } = select;
      const rest = input.value.replace(new RegExp(`(^|\\s)${name}:("[^"]*"?|\\S*)`, "gi"), "");
      const term = value && `${name}:${/\s/.test(value) ? `"${value}"` : value}`;
      input.value = `${rest.trim()} ${term}`.trim();
      search();
    });
    return select;
  }

  /** Applies the search. Gives true if it has a term. */
  function show() {
    const terms = parse(input.value, known);
    for (const item of items) {
      item.row.hidden = !terms.every((term) => matches(term, item) !== term.not);
    }
    for (const part of parts) {
      const own = items.filter((item) => item.part === part);
      const shown = own.filter(({ row }) => !row.hidden).length;
      if (terms.length && part.hidden && shown && sections.includes(part)) part.open = true;
      part.hidden = terms.length > 0 && !shown;
      if (sections.includes(part)) mark(part, terms.length ? `${shown} of ${own.length}` : "");
    }
    const shown = items.filter(({ row }) => !row.hidden).length;
    none.hidden = !terms.length || shown > 0;
    const total = `${items.length} ${target.dataset.filter}`;
    count.textContent = terms.length ? `${shown} of ${total}` : total;
    for (const [name, select] of menus) {
      const term = terms.find((x) => x.name === name && !x.not);
      const option = [...select.options].find((x) => term && same(x.value) === term.value);
      select.value = option?.value ?? "";
    }
    return terms.length > 0;
  }

  function search() {
    const active = show();
    opened ??= sections.filter((section) => section.open);
    for (const section of sections) {
      section.open = active ? !section.hidden : opened.includes(section);
    }
    if (!active) opened = null;
    // Safari allows 100 changes of the URL in 30 s.
    clearTimeout(timer);
    timer = setTimeout(() => {
      const url = new URL(location);
      if (input.value.trim()) url.searchParams.set(input.name, input.value.trim());
      else url.searchParams.delete(input.name);
      history.replaceState(null, "", url);
    }, 300);
  }

  input.addEventListener("input", search);
  target.addEventListener("rows", read);
  read();
  if (input.value) {
    reveal(box);
    search();
  }
}

/** The values of each `data-q-` attribute of `nodes`, by its qualifier. */
function qualifiers(...nodes) {
  const attributes = nodes.flatMap((node) => [...node.attributes]);
  return new Map(
    attributes
      .filter(({ name }) => name.startsWith("data-q-"))
      .map(({ name, value }) => [name.slice(7), value.split("|").filter(Boolean)]),
  );
}

/** Text as a qualifier compares it: `changes_requested` is the same as "Changes requested". */
function same(text) {
  return text.toLowerCase().replaceAll("_", " ");
}

/**
 * The terms of a search: words, `"quoted text"` and `name:value` for a `name` of `known`, each with
 * a minus to exclude. A number that is not in quotes is a term of `NUMBERS`. Another `name:` is text.
 */
function parse(text, known) {
  const terms = [];
  const pattern = /(-?)(?:([a-z]+):)?(?:"([^"]*)"?|(\S*))/g;
  for (const [, minus, name, quoted, word] of text.toLowerCase().matchAll(pattern)) {
    const not = minus === "-";
    const value = quoted ?? word;
    if (known.has(name)) {
      const last = name === "repo" ? value.split("/").pop() : value.replace(/^#/, "");
      if (value) terms.push({ name, value: same(last), not });
    } else if (!name && /^#?\d+$/.test(word)) {
      terms.push({ number: word.replace("#", ""), not });
    } else if (name || value) {
      terms.push({ text: name ? `${name}:${value}` : value, not });
    }
  }
  return terms;
}

/** True if a row of `filter` matches a term of `parse`. */
function matches({ name, value, number, text }, item) {
  if (name) return (item.values.get(name) ?? []).some((x) => same(x) === value);
  if (number) return NUMBERS.some((key) => item.values.get(key)?.includes(number));
  return item.text.includes(text);
}

/** Shows `text` after the name of a section, or removes it. */
function mark(section, text) {
  section.querySelector(".matches")?.remove();
  if (!text) return;
  const badge = document.createElement("span");
  badge.className = "badge info matches";
  badge.textContent = text;
  section.querySelector("h2").after(badge);
}

/**
 * Makes each header of `table` a button that sorts the rows by the column, ascending first, then
 * descending. The key of a cell is its `data-sort`, else the `datetime` of its `<time>`, else its
 * text. Two keys that are numbers compare as numbers.
 */
function sortable(table) {
  const heads = [...table.tHead.rows[0].cells];
  const key = (cell) =>
    cell.dataset.sort ?? cell.querySelector("time")?.dateTime ?? cell.textContent.trim();
  const compare = (a, b) => {
    const x = a === "" ? NaN : Number(a);
    const y = b === "" ? NaN : Number(b);
    return Number.isNaN(x) || Number.isNaN(y) ? COLLATOR.compare(a, b) : x - y;
  };
  heads.forEach((head, i) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "sort";
    button.append(...head.childNodes);
    head.append(button);
    button.addEventListener("click", () => {
      const up = head.getAttribute("aria-sort") !== "ascending";
      for (const h of heads) h.removeAttribute("aria-sort");
      head.setAttribute("aria-sort", up ? "ascending" : "descending");
      const body = table.tBodies[0];
      const rows = [...body.rows];
      const keys = new Map(rows.map((row) => [row, key(row.cells[i])]));
      rows.sort((a, b) => compare(keys.get(a), keys.get(b)) * (up ? 1 : -1));
      body.append(...rows);
    });
  });
}

/** Puts the focus in the first filter or find box on "/", if the focus is not in a field. */
function slashKey(event) {
  if (event.key !== "/" || event.ctrlKey || event.metaKey || event.altKey) return;
  if (event.target.closest?.("input, select, textarea, [contenteditable]")) return;
  const box = document.querySelector(".filter input, .find input");
  if (!box) return;
  event.preventDefault();
  reveal(box);
  box.focus();
}

/**
 * While the tab is visible, fetches the page again when `/changes` names another state than the
 * `data-changes` of the page, and every `LIVE_EVERY` ms. Takes over the `[data-live]` regions and the
 * `[data-rows]` tables; one in use waits for the next fetch. `#updated` shows when all were last
 * updated. After an error it says "not live" and tries again, but not after a 4xx answer or a new
 * page that lacks a region, such as a PR page after the session ended. Gives a function that updates
 * now, or nothing if the page has no live region.
 */
function live() {
  const mark = document.getElementById("updated");
  if (!mark) return null;
  const clock = () => new Date().toTimeString().slice(0, 8);
  let updated = clock();
  let timer = 0;
  let busy = false;
  let again = false;
  let stopped = false;
  let last = Date.now();
  let known = document.body.dataset.changes;
  let events = null;
  show();
  next();
  listen();
  document.addEventListener("visibilitychange", () => {
    listen();
    if (!document.hidden && Date.now() - last >= LIVE_EVERY) update();
  });
  return update;

  // The first event comes at once, so a tab that shows again gets what changed in the meantime. A
  // hidden tab has no stream: over HTTP/1.1, a browser has few connections for all tabs of a site.
  function listen() {
    if (document.hidden || stopped) {
      events?.close();
      events = null;
    } else if (!events || events.readyState === EventSource.CLOSED) {
      events = new EventSource("/changes");
      events.onmessage = (event) => event.data !== known && update();
    }
  }

  // One timer at a time: each update sets the next one when it ends.
  function next() {
    clearTimeout(timer);
    if (!stopped) timer = setTimeout(update, LIVE_EVERY);
  }

  function show(error = "") {
    mark.classList.toggle("off", error !== "");
    mark.textContent = error ? "not live" : `updated ${updated}`;
    mark.title = error;
  }

  function stop(reason) {
    stopped = true;
    listen();
    show(`Updates stopped: ${reason}. Load the page again.`);
  }

  async function update() {
    again = busy;
    if (busy || stopped) return;
    busy = true;
    if (!document.hidden) await refresh();
    busy = false;
    if (again) return update();
    listen();
    next();
  }

  async function refresh() {
    last = Date.now();
    let page;
    try {
      page = await load(location.href);
    } catch (error) {
      return error.status < 500 ? stop(error.message) : show(error.message);
    }
    const pairs = [...document.querySelectorAll("[data-live]")].map((region) => [
      region,
      page.querySelector(`[data-live="${CSS.escape(region.dataset.live)}"]`),
    ]);
    if (pairs.some(([, fresh]) => !fresh)) return stop("the page changed");
    known = page.body.dataset.changes;
    let all = updateRows(page);
    for (const [region, fresh] of pairs) {
      localTimes(fresh);
      labelColors(fresh);
      for (const block of fresh.querySelectorAll("details.block")) {
        block.open = document.getElementById(block.id)?.open ?? block.open;
      }
      if (region.isEqualNode(fresh)) continue;
      if (inUse(region)) all = false;
      else swap(region, fresh);
    }
    if (all) updated = clock();
    show();
  }
}

/** Puts `fresh` in place of `old`. A link, button or `<summary>` that both have keeps the focus. */
function swap(old, fresh) {
  const focus = old.contains(document.activeElement) ? document.activeElement : null;
  old.replaceWith(fresh);
  if (!focus) return;
  const same = (x) =>
    x.href === focus.href &&
    x.dataset.act === focus.dataset.act &&
    x.dataset.dispatch === focus.dataset.dispatch &&
    x.parentNode.id === focus.parentNode.id &&
    (x.href || x.matches("summary") || x.textContent === focus.textContent);
  const twin = [...fresh.querySelectorAll(focus.localName)].find(same);
  twin?.focus({ preventScroll: true });
}

/**
 * Makes the rows of each `[data-rows]` table those of the same table of `page`. A row that stays, by
 * its `data-key`, gets only the cells that changed, so the filter, the order and the avatars stay.
 * Gives false if a row in use stays as it is.
 */
function updateRows(page) {
  let all = true;
  const old = new Map(
    [...document.querySelectorAll("[data-rows] > tr")].map((row) => [row.dataset.key, row]),
  );
  for (const body of document.querySelectorAll("[data-rows]")) {
    const fresh = page.querySelector(`[data-rows="${CSS.escape(body.dataset.rows)}"]`);
    localTimes(fresh);
    labelColors(fresh);
    [...fresh.rows].forEach((row, i) => {
      const mine = old.get(row.dataset.key);
      if (mine?.parentNode !== body) return body.insertBefore(row, body.rows[i] ?? null);
      old.delete(row.dataset.key);
      if (inUse(mine)) return (all = false);
      Object.assign(mine.dataset, row.dataset);
      [...row.cells].forEach((cell, n) => {
        if (!mine.cells[n].isEqualNode(cell)) swap(mine.cells[n], cell);
      });
    });
  }
  for (const row of old.values()) row.remove();
  document.querySelector("[data-filter]")?.dispatchEvent(new Event("rows"));
  return all;
}

/**
 * Fetches `/activity` while the tab is visible: puts each `[data-activity]` region of it in place of
 * the region of the same name, and adds the new log lines at the top of each `[data-log]` list, which
 * keeps as many lines as its value. If the fetch fails, the header says so, and the next one tries
 * again, but not after a 4xx answer, such as when the session ended. Gives a function that updates now, or nothing if the page has no activity.
 */
function activity() {
  const panel = document.getElementById("activity");
  if (!panel) return null;
  const logs = [...document.querySelectorAll("[data-log]")];
  const page = logs.find((log) => log.closest("main"));
  const hide = page ? logFilter(page) : () => {};
  let timer = 0;
  let busy = false;
  next();
  document.addEventListener("visibilitychange", update);
  panel.addEventListener("toggle", update);
  return update;

  function next(failed = false) {
    const looks = page || panel.matches(":popover-open") || document.querySelector("[data-busy]");
    const fast = looks && !failed;
    clearTimeout(timer);
    timer = setTimeout(update, fast ? ACTIVITY_FAST : ACTIVITY_SLOW);
  }

  async function update() {
    // `visibilitychange` starts the updates again.
    if (busy || document.hidden) return;
    busy = true;
    let failed = false;
    try {
      const after = logs[0].firstElementChild?.dataset.id ?? 0;
      show(await load(`/activity?after=${after}`));
    } catch (error) {
      const chip = document.querySelector("[data-activity=chip]");
      chip.textContent = "Not connected";
      chip.title = error.message;
      delete chip.dataset.busy;
      // `busy` stays true: no update comes again.
      if (error.status < 500) return;
      failed = true;
    }
    busy = false;
    next(failed);
  }

  function show(fresh) {
    localTimes(fresh);
    for (const region of document.querySelectorAll("[data-activity]")) {
      if (inUse(region)) continue;
      const name = CSS.escape(region.dataset.activity);
      region.replaceWith(fresh.querySelector(`[data-activity="${name}"]`));
    }
    const lines = [...fresh.querySelectorAll("[data-log] > li")];
    if (!lines.length) return;
    for (const log of logs) {
      log.prepend(...lines.map((line) => line.cloneNode(true)));
      while (log.children.length > Number(log.dataset.log)) log.lastElementChild.remove();
    }
    hide();
  }
}

/** Adds a box before `log` that hides each line whose text does not hold each word of the box. Gives
    a function that applies the box to new lines. */
function logFilter(log) {
  const box = document.createElement("div");
  box.className = "filter";
  const input = document.createElement("input");
  input.type = "search";
  input.placeholder = "Filter lines";
  input.setAttribute("aria-label", input.placeholder);
  box.append(input);
  log.before(box);
  const hide = () => {
    const words = input.value.toLowerCase().split(/\s+/).filter(Boolean);
    for (const line of log.children) {
      const text = line.textContent.toLowerCase();
      line.hidden = !words.every((word) => text.includes(word));
    }
  };
  input.addEventListener("input", hide);
  return hide;
}

/** True if the user works in `region`: it has the focus in a field, a pressed button, an open menu
    or text that is cut, a choice or a comment that is not sent, selected text, or a change that waits for its
    second click or its answer, or that failed. The focus stays on a link, a button or the `<summary>`
    of a block after a click on it, so it does not count. */
function inUse(region) {
  const selection = getSelection();
  const focus = document.activeElement;
  const edited = (x) => x.value !== x.defaultValue;
  const chosen = (x) => x.value !== (x.querySelector("[selected]") ?? x.options[0])?.value;
  return (
    (region.contains(focus) && !focus.matches("a, button, .block > summary")) ||
    [...region.querySelectorAll("select:not(details select)")].some(chosen) ||
    [...region.querySelectorAll("textarea")].some(edited) ||
    region.querySelector(
      "dialog[open], details[open]:not(.block), a:active, button:active, button.confirm, [data-act]:disabled, .act-error:not(:empty)",
    ) !== null ||
    (!selection.isCollapsed && selection.containsNode(region, true))
  );
}

/** Makes each field of `form` save by itself. */
function autosave(form) {
  // Enter on a checkbox must not submit the form.
  form.addEventListener("submit", (event) => event.preventDefault());
  for (const field of form.querySelectorAll("[name]")) watch(form, field);
}

/**
 * Shows the `[data-zone]` button if the time zone of the browser is an option of the `timezone`
 * select and is not selected. The button selects it, and `autosave` saves it.
 */
function browserZone() {
  const button = document.querySelector("[data-zone]");
  const select = document.querySelector("select[name=timezone]");
  if (!button || !select) return;
  const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  if (![...select.options].some((option) => option.value === zone)) return;
  button.textContent = `Use ${zone}, the zone of this browser`;
  const update = () => (button.hidden = select.value === zone);
  button.addEventListener("click", () => {
    select.value = zone;
    select.dispatchEvent(new Event("change"));
  });
  select.addEventListener("change", update);
  update();
}

/** Shows the page in the theme of the select of `event`, as the server does on the next load. */
function showTheme(event) {
  const theme = event.target.value;
  document.querySelector("meta[name=color-scheme]").content =
    theme === "system" ? "light dark" : theme;
}

/** The value of a field as the server takes it; a checkbox gives "1" or "0". */
function read(field) {
  return field.type === "checkbox" ? (field.checked ? "1" : "0") : field.value;
}

/** Saves `field` of `form` on change (for a text field, when the focus leaves it) and on Enter. */
function watch(form, field) {
  const row = field.closest(".field");
  // The state of the last save: "Saving…", then "Saved", which fades; empty after an error.
  const mark = document.createElement("span");
  mark.className = "mark";
  mark.setAttribute("role", "status");
  field.parentElement.append(mark);
  // The last value sent. A value that the server refused waits for an edit; after a failure of
  // the network or the session, the same value can be sent again.
  let sent = read(field);
  let busy = false;
  let again = false;

  async function save() {
    if (busy) {
      again = true;
      return;
    }
    const value = read(field);
    if (value === sent) return;
    busy = true;
    sent = value;
    mark.classList.remove("saved");
    mark.textContent = "Saving…";
    let error = "";
    try {
      const answer = await post(form.action, { [field.name]: value });
      if (answer.status === 422) {
        error = await errorText(answer);
      } else if (!answer.ok) {
        error = "Not saved. Load the page again.";
        sent = null;
      }
    } catch {
      error = "Not saved. The server did not answer.";
      sent = null;
    }
    show(error);
    busy = false;
    // A saved setting can change a chart of the page.
    if (!error) updateLive?.();
    if (again) {
      again = false;
      save();
    }
  }

  function show(error) {
    const id = `e-${field.name}`;
    let message = document.getElementById(id);
    row.classList.toggle("invalid", Boolean(error));
    mark.classList.remove("saved");
    if (error) {
      if (!message) {
        message = document.createElement("p");
        message.className = "field-error";
        message.id = id;
        row.append(message);
      }
      message.setAttribute("role", "alert");
      message.textContent = error;
      field.setAttribute("aria-invalid", "true");
      field.setAttribute("aria-describedby", id);
      mark.textContent = "";
      return;
    }
    message?.remove();
    field.removeAttribute("aria-invalid");
    field.removeAttribute("aria-describedby");
    mark.textContent = "Saved";
    // Read the layout so that the animation starts again.
    void mark.offsetWidth;
    mark.classList.add("saved");
  }

  field.addEventListener("change", save);
  field.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && field.tagName === "INPUT") {
      event.preventDefault();
      save();
    }
  });
}

/**
 * Makes each `[data-dispatch]` button POST to its URL, also a button that a live region update
 * adds. The dialog of the page then shows the picks or the error. The live regions update.
 */
function dispatchButtons() {
  const dialog = document.querySelector("dialog.dispatch");
  // The padding is inside the dialog, so only a click on the backdrop is outside its box.
  dialog?.addEventListener("click", (event) => {
    const box = dialog.getBoundingClientRect();
    const inside =
      event.clientX >= box.left &&
      event.clientX <= box.right &&
      event.clientY >= box.top &&
      event.clientY <= box.bottom;
    if (event.target === dialog && !inside) dialog.close();
  });
  document.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-dispatch]");
    if (!button || button.disabled) return;
    button.disabled = true;
    try {
      const answer = await post(button.dataset.dispatch);
      if (answer.ok) {
        showDispatch(dialog, await answer.json());
      } else {
        const text =
          answer.status === 422 ? await errorText(answer) : "Load the page again.";
        showDialog(dialog, "No dispatch", text);
      }
    } catch {
      showDialog(dialog, "No dispatch", "The server did not answer.");
    }
    button.disabled = false;
    updateLive?.();
  });
}

/**
 * Makes each `[data-act]` button POST to its URL. It sends the reviewer of its `data-reviewer` or of
 * the `select` of its `.act` box, if any. With a `data-order`, it sends the order of the rows of the
 * list with that id. A button with `data-confirm` first shows that text, and sends on a second click
 * within 3 s, but not on the second click of a double-click. A button with
 * `data-ask` asks that text in a dialog. The page then loads again, or the one of `data-to` loads, or
 * the box shows the error. The listener is on the document, so it also works for the buttons of a new
 * live region.
 */
function changeButtons() {
  document.addEventListener("click", async (event) => {
    const button = event.target.closest?.("[data-act]");
    if (!button || button.disabled || event.detail > 1) return;
    if (button.dataset.confirm && !button.classList.contains("confirm")) {
      const text = button.textContent;
      button.style.minWidth = `${button.offsetWidth}px`;
      button.classList.add("confirm");
      button.textContent = button.dataset.confirm;
      setTimeout(() => {
        button.classList.remove("confirm");
        button.textContent = text;
        button.style.minWidth = "";
      }, 3000);
      return;
    }
    if (button.dataset.ask && !window.confirm(button.dataset.ask)) return;
    const box = button.closest(".act");
    const error = box.querySelector(".act-error");
    const reviewer = button.dataset.reviewer ?? box.querySelector("select")?.value;
    const list = document.getElementById(button.dataset.order);
    const order = list && [...list.children].map((row) => row.dataset.number).join(" ");
    const body = order ? { order } : reviewer ? { reviewer } : {};
    const done = await change(button, error, button.dataset.act, body);
    if (!done) return;
    if (done.token) return showToken(done.token);
    if (button.dataset.to) location.assign(button.dataset.to);
    else location.reload();
  });
}

/** Sends the change of a pressed button. Gives the answer, or shows the error and gives null. */
async function change(button, error, url, body) {
  button.disabled = true;
  error.textContent = "";
  try {
    const answer = await post(url, body);
    if (answer.ok) return await answer.json();
    if (answer.status === 422) error.textContent = await errorText(answer);
    else if (answer.status === 429) error.textContent = "Too many changes. Try again later.";
    else error.textContent = "Not changed. Load the page again.";
  } catch {
    error.textContent = "Not changed. The server did not answer.";
  }
  button.disabled = false;
  return null;
}

/**
 * Makes each `[data-open]` button open the dialog with that id. The form of a `dialog.post` shows the
 * text of the review for the findings that are checked, and sends them, with each text that is not
 * the one of the page. The `[data-undo]` button of such a text puts back the one of the page. The
 * listeners are on the document, as in `changeButtons`.
 */
function postForm() {
  let timer = 0;
  document.addEventListener("click", (event) => {
    const button = event.target.closest?.("[data-open]");
    if (!button) return;
    const dialog = document.getElementById(button.dataset.open);
    dialog.showModal();
    showReview(dialog.querySelector("form"));
  });
  document.addEventListener("input", (event) => {
    const form = event.target.closest("dialog.post form");
    if (!form) return;
    for (const undo of form.querySelectorAll("[data-undo]")) {
      const text = form.elements[undo.dataset.undo];
      undo.hidden = text.value === text.defaultValue;
    }
    clearTimeout(timer);
    timer = setTimeout(showReview, 300, form);
  });
  document.addEventListener("click", (event) => {
    const undo = event.target.closest?.("[data-undo]");
    if (!undo) return;
    const text = undo.form.elements[undo.dataset.undo];
    text.value = text.defaultValue;
    text.dispatchEvent(new Event("input", { bubbles: true }));
    text.focus();
  });
  document.addEventListener("submit", async (event) => {
    const form = event.target;
    const button = event.submitter ?? form.querySelector("button.primary");
    if (!form.matches("dialog.post form") || button.formMethod === "dialog") return;
    event.preventDefault();
    const body = chosenFindings(form);
    const error = form.querySelector(".act-error");
    lockForm(form, true);
    if (await change(button, error, form.action, body)) {
      await showPost(form, button, Number(body.findings.split(" ")[0]));
    } else {
      lockForm(form, false);
    }
  });
}

/** The body of a post of the findings that are checked in `form`. */
function chosenFindings(form) {
  const findings = [...form.querySelectorAll("[name=finding]:checked")].map((x) => x.value);
  const body = { run: form.dataset.run, findings: findings.join(" ") };
  for (const n of findings) {
    const text = form.elements[`text-${n}`];
    if (text && text.value !== text.defaultValue) body[text.name] = text.value;
  }
  return body;
}

/** Lets the user change nothing in `form` while its post is on the way. */
function lockForm(form, on) {
  for (const x of form.querySelectorAll("input, textarea, [data-undo]")) x.disabled = on;
  if (!on) showReview(form);
}

/** Shows the text of the review that `form` posts, or why there is none. */
async function showReview(form) {
  const locked = () => form.querySelector("[name=finding]:disabled") !== null;
  if (locked()) return;
  const box = form.querySelector(".review-text");
  const body = chosenFindings(form);
  const answer = await post(`${form.action}/preview`, body).catch(() => null);
  // A later change has its own answer, and a finding that is sent has no preview.
  const now = chosenFindings(form);
  if (locked() || JSON.stringify(now) !== JSON.stringify(body)) return;
  if (answer?.ok) {
    box.replaceChildren(...inert((await answer.json()).html).body.childNodes);
  } else {
    box.textContent = answer?.status === 422 ? await errorText(answer) : "No preview.";
  }
}

/**
 * Waits until the post of `form` is on GitHub, and then shows the link to it. `button` sent it, and
 * `n` is one of its findings. If the post fails, the user can send it again. The page loads again
 * when the dialog closes.
 */
async function showPost(form, button, n) {
  const dialog = form.closest("dialog");
  if (!dialog.open) return location.reload();
  const status = form.querySelector("[role=status]");
  dialog.addEventListener("close", () => location.reload(), { once: true });
  form.querySelector("[formmethod=dialog]").textContent = "Close";
  status.textContent = "Posting…";
  let error = "";
  while (dialog.open && !error) {
    await new Promise((resolve) => setTimeout(resolve, 2 * ACTIVITY_FAST));
    let page = null;
    try {
      page = await load(location.href);
    } catch (e) {
      if (e.status === 429 || !(e.status < 500)) continue;
    }
    const list = page?.querySelector(`ul.findings[data-run="${form.dataset.run}"]`);
    const state = list?.children[n]?.dataset;
    if (state?.post === "posted") {
      const link = form.querySelector("a[hidden]");
      link.href = state.review;
      link.hidden = false;
      button.hidden = true;
      status.textContent = "";
      link.focus();
      return;
    }
    if (state?.post === "failed") error = state.error;
    else if (!state?.post) error = "The state of the post is not known. Load the page again.";
  }
  status.textContent = "";
  form.querySelector(".act-error").textContent = error;
  button.disabled = false;
  lockForm(form, false);
}

/** Fetches the findings of a page with no live regions again until no post of them waits. */
async function postState() {
  const box = document.getElementById("findings");
  if (updateLive || !box?.querySelector("[data-waits]")) return;
  await new Promise((resolve) => setTimeout(resolve, ACTIVITY_SLOW));
  try {
    const fresh = (await load(location.href)).getElementById("findings");
    if (!fresh) return;
    localTimes(fresh);
    if (!inUse(box)) box.replaceWith(fresh);
  } catch (error) {
    if (error.status < 500) return;
  }
  postState();
}

/**
 * Makes the form that turns on a GitHub write send the typed text, which must be `data-text`, with the
 * version of the changes that the page shows. If the server refuses, because the list is
 * different now, the page shows the new changes and `error`.
 */
function writeForm(error = "") {
  const section = document.querySelector("section.write");
  const input = section?.querySelector("form input");
  if (!input) return;
  const { form } = input;
  const button = form.querySelector("button");
  const message = section.querySelector(".field-error");
  message.textContent = error;
  if (error) section.scrollIntoView();
  input.addEventListener("input", () => (button.disabled = input.value !== form.dataset.text));
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    button.disabled = true;
    const { version } = form.dataset;
    try {
      const answer = await post(form.action, { version, text: input.value });
      if (answer.ok) return location.assign("/settings");
      if (answer.status !== 422) throw new Error("Not turned on. Load the page again.");
      const text = await errorText(answer);
      const fresh = (await load(location.href)).querySelector("section.write");
      labelColors(fresh);
      section.replaceWith(fresh);
      writeForm(text);
    } catch (failure) {
      message.textContent = failure.message;
      message.scrollIntoView();
    }
  });
}

/**
 * Makes the rows of a list with a `data-order` button movable: by a drag of the `.drag` handle, by
 * the arrow keys on it, and to the top by the `.top` button. The `data-order` button is enabled while
 * the order is not the one of the page load, and then the browser asks before it leaves the page.
 * A move of a row moves its neighbor in the DOM, as a row that moves loses the focus and the pointer.
 */
function movable() {
  const up = (row) => row.previousElementSibling && row.after(row.previousElementSibling);
  const down = (row) => row.nextElementSibling && row.before(row.nextElementSibling);
  const middle = (row) => {
    const { top, height } = row.getBoundingClientRect();
    return top + height / 2;
  };
  for (const save of document.querySelectorAll("[data-order]")) {
    const list = document.getElementById(save.dataset.order);
    const loaded = [...list.children];
    const moved = () => (save.disabled = loaded.every((row, i) => row === list.children[i]));
    let dragged = null;
    let y = null;

    // Moves the dragged row to the pointer.
    function place() {
      const { previousElementSibling: previous, nextElementSibling: next } = dragged;
      if (previous && y < middle(previous)) up(dragged);
      else if (next && y > middle(next)) down(dragged);
      else return;
      place();
    }

    // Runs for each frame of a drag, so that the page scrolls while the pointer stays at an edge.
    function follow() {
      if (!dragged) return;
      const edge = 80;
      if (y < edge) scrollBy(0, (y - edge) / 8);
      if (y > innerHeight - edge) scrollBy(0, (y - innerHeight + edge) / 8);
      place();
      requestAnimationFrame(follow);
    }

    list.addEventListener("pointerdown", (event) => {
      const handle = event.target.closest(".drag");
      if (!handle || event.button || dragged) return;
      handle.setPointerCapture(event.pointerId);
      dragged = handle.closest("li");
      dragged.classList.add("dragged");
      y = null;
      handle.onpointermove = (move) => {
        const first = y === null;
        y = move.clientY;
        if (first) follow();
      };
      handle.onlostpointercapture = () => {
        handle.onpointermove = handle.onlostpointercapture = null;
        if (y !== null) place();
        dragged.classList.remove("dragged");
        dragged = null;
        moved();
      };
    });
    list.addEventListener("keydown", (event) => {
      const move = { ArrowUp: up, ArrowDown: down }[event.key];
      if (!move || !event.target.closest(".drag")) return;
      event.preventDefault();
      const row = event.target.closest("li");
      move(row);
      row.scrollIntoView({ block: "nearest" });
      moved();
    });
    list.addEventListener("click", (event) => {
      const button = event.target.closest(".top");
      if (!button) return;
      const row = button.closest("li");
      list.prepend(row);
      button.focus({ preventScroll: true });
      row.scrollIntoView({ block: "nearest" });
      moved();
    });
  }
  addEventListener("beforeunload", (event) => {
    if (document.querySelector("[data-order]:enabled")) event.preventDefault();
  });
}

/** Shows a new API token, which no later answer has. The page loads again after it. */
function showToken(token) {
  const dialog = document.getElementById("new-token");
  document.getElementById("token").textContent = token;
  dialog.addEventListener("close", () => location.reload());
  dialog.showModal();
}

/** Closes each open `details.change` box when a click or the focus goes outside it, and on Escape. */
function closeBoxes() {
  const close = (keep) => {
    for (const box of document.querySelectorAll("details.change[open]")) {
      if (box === keep) continue;
      // The focus must not be lost with the box.
      if (box.contains(document.activeElement)) box.querySelector("summary").focus();
      box.open = false;
    }
  };
  for (const type of ["click", "focusin"]) {
    document.addEventListener(type, (event) => close(event.target.closest("details.change")));
  }
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") close();
  });
}

/** A GitHub user with its avatar, as the `user` macro. */
function user(login) {
  const span = document.createElement("span");
  span.className = "login";
  const avatar = document.createElement("img");
  avatar.src = `https://avatars.githubusercontent.com/${encodeURIComponent(login)}?s=64`;
  avatar.alt = "";
  span.append(avatar, login);
  return span;
}

/** Opens `dialog` with the heading `title`, a close button and `content`. */
function showDialog(dialog, title, ...content) {
  const header = document.createElement("header");
  const heading = document.createElement("h2");
  heading.textContent = title;
  const close = document.createElement("button");
  close.type = "button";
  close.className = "btn small";
  close.textContent = "Close";
  close.addEventListener("click", () => dialog.close());
  header.append(heading, close);
  dialog.replaceChildren(header, ...content);
  dialog.setAttribute("aria-label", title);
  dialog.showModal();
}

/**
 * Shows the dispatch `answer` in `dialog`: a box for each dispatch (of `answer.dispatches`, if it
 * has them) that has picks, with a line for each pick.
 */
function showDispatch(dialog, answer) {
  const dispatches = answer.dispatches ?? [answer];
  const boxes = document.createElement("div");
  boxes.className = "picks";
  let count = 0;
  for (const one of dispatches) {
    if (!one.picks.length) continue;
    count += one.picks.length;
    const box = document.createElement("section");
    const head = document.createElement("h3");
    const link = document.createElement("a");
    link.href = `/dispatches/${one.dispatch}`;
    link.append(one.reviewer ? user(one.reviewer) : `Dispatch ${one.dispatch}`);
    head.append(link);
    const list = document.createElement("ul");
    for (const pick of one.picks) {
      const line = document.createElement("li");
      const a = document.createElement("a");
      a.className = "pr-link";
      a.href = `/pr/${pick.repo}/${pick.number}`;
      const ref = document.createElement("span");
      ref.className = "pr-ref";
      ref.textContent = pick.ref;
      const title = document.createElement("span");
      title.className = "pr-title";
      title.textContent = pick.title;
      a.append(ref, " ", title);
      line.append(a);
      list.append(line);
    }
    box.append(head, list);
    boxes.append(box);
  }
  const title = count ? `${count} ${count === 1 ? "pick" : "picks"}` : "No pick";
  showDialog(dialog, title, ...(count ? [boxes] : []));
}

/**
 * Makes each `[data-copy]` button copy the text of the element whose id it names. Without the
 * clipboard API (a page over http that is not on localhost), it selects the text instead.
 */
function copyButtons() {
  for (const button of document.querySelectorAll("[data-copy]")) {
    const name = button.textContent;
    button.addEventListener("click", async (event) => {
      // A button in a `<summary>` does not open or close its `<details>`.
      event.preventDefault();
      const target = document.getElementById(button.dataset.copy);
      if (!target) return;
      try {
        await navigator.clipboard.writeText(target.textContent);
        button.textContent = "Copied";
      } catch {
        target.closest("details")?.setAttribute("open", "");
        getSelection().selectAllChildren(target);
        button.textContent = "Selected";
      }
      setTimeout(() => (button.textContent = name), 1500);
    });
  }
}

/** Opens each closed `<details>` that holds `node`. */
function reveal(node) {
  for (let d = node.parentElement?.closest("details"); d; d = d.parentElement?.closest("details")) {
    d.open = true;
  }
}

/**
 * Adds a find box before `region`: it marks each match of its text in the region, case ignored,
 * with the CSS highlights `find` and `find-current`, shows the count, and goes to the next or the
 * previous match on Enter, Shift+Enter or the buttons. It also adds buttons that open or close
 * each `<details>` of the region.
 */
function find(region) {
  const bar = document.createElement("div");
  bar.className = "find";
  const input = document.createElement("input");
  input.type = "search";
  input.placeholder = `Find in ${region.dataset.find}`;
  input.setAttribute("aria-label", input.placeholder);
  const count = document.createElement("span");
  count.className = "muted";
  count.setAttribute("aria-live", "polite");
  const button = (text, action) => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "btn small";
    b.textContent = text;
    b.addEventListener("click", action);
    return b;
  };
  const all = (open) => region.querySelectorAll("details").forEach((d) => (d.open = open));
  bar.append(
    input,
    button("↑", () => go(-1)),
    button("↓", () => go(1)),
    count,
    button("Open all", () => all(true)),
    button("Close all", () => all(false)),
  );
  region.before(bar);
  const marks = window.Highlight && CSS.highlights;
  let ranges = [];
  let at = -1;
  let timer = 0;
  // The text of the last search.
  let searched = "";

  function search() {
    searched = input.value;
    const text = searched.toLowerCase();
    ranges = [];
    at = -1;
    if (text) {
      // The text of the copy buttons is not part of the input.
      const skip = (node) =>
        node.parentElement.closest("button") ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT;
      const walker = document.createTreeWalker(region, NodeFilter.SHOW_TEXT, { acceptNode: skip });
      for (let node = walker.nextNode(); node; node = walker.nextNode()) {
        const value = node.data.toLowerCase();
        for (let i = value.indexOf(text); i >= 0; i = value.indexOf(text, i + text.length)) {
          const range = new Range();
          range.setStart(node, i);
          range.setEnd(node, i + text.length);
          ranges.push(range);
        }
      }
    }
    if (marks) {
      // One argument for each range can go past the limit of arguments of a call.
      const all = new Highlight();
      for (const range of ranges) all.add(range);
      marks.set("find", all);
    }
    show();
  }

  function go(step) {
    if (!ranges.length) return;
    at = (at + step + ranges.length) % ranges.length;
    const range = ranges[at];
    reveal(range.startContainer);
    // The text can be in a box that scrolls, such as a `<pre>`: scroll the box to the match.
    const box = range.startContainer.parentElement;
    box.scrollIntoView({ block: "center" });
    const match = range.getBoundingClientRect();
    const edge = box.getBoundingClientRect();
    box.scrollTop += match.top - edge.top - box.clientHeight / 2;
    box.scrollLeft += match.left - edge.left - box.clientWidth / 2;
    show();
  }

  function show() {
    if (marks) marks.set("find-current", new Highlight(...(at >= 0 ? [ranges[at]] : [])));
    if (!input.value) count.textContent = "";
    else if (!ranges.length) count.textContent = "no match";
    else count.textContent = `${at >= 0 ? at + 1 : "–"} of ${ranges.length}`;
  }

  input.addEventListener("input", () => {
    clearTimeout(timer);
    timer = setTimeout(search, 200);
  });
  input.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    event.preventDefault();
    clearTimeout(timer);
    if (input.value !== searched) search();
    go(event.shiftKey ? -1 : 1);
  });
}

/**
 * Closes the table of contents of a run on a narrow screen, opens the section of the URL fragment,
 * also when it changes, and puts a category that the user opens in the URL.
 */
function sections() {
  const toc = document.querySelector("details.toc");
  if (toc && matchMedia("(max-width: 900px)").matches) toc.open = false;
  for (const summary of document.querySelectorAll(".category > summary")) {
    const category = summary.parentNode;
    const hash = `#${category.id}`;
    summary.addEventListener("click", () => {
      // At the click, the category still has its old state.
      if (!category.open) history.replaceState(null, "", hash);
      else if (location.hash === hash)
        history.replaceState(null, "", location.pathname + location.search);
    });
  }
  const open = () => {
    const target = location.hash && document.getElementById(location.hash.slice(1));
    if (!target) return;
    if (target.tagName === "DETAILS") target.open = true;
    reveal(target);
    target.scrollIntoView();
  };
  addEventListener("hashchange", open);
  open();
}
