"use strict";

const view = document.querySelector("#view");
const message = document.querySelector("#message");
const pageTitle = document.querySelector("#page-title");
const sessionLabel = document.querySelector("#session-label");
const pages = { discover: "Discover", theatres: "In theatres", history: "History", settings: "Settings" };
const numberFields = ["recent_days", "theatre_window_days", "max_history_items", "max_candidates", "question_limit"];
const secrets = ["trakt_client_secret", "ai_api_key", "tmdb_api_key"];

let state = null;
let settings = null;
let history = null;
let route = "";
let historyFilter = "All";
let theatreFilter = "All";
let working = false;
let closed = false;
let localMessage = "";
let localError = false;
let pollTimer;

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, character => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  })[character]);
}

async function request(action, data) {
  const options = data === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Next-Watch": "1" },
    body: JSON.stringify(data)
  };
  let response;
  try {
    response = await fetch("/api/" + action, options);
  } catch {
    throw new Error("The local app is unavailable. Open Next Watch again to reconnect.");
  }
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.error || "Next Watch could not complete the request.");
  return payload;
}

function button(action, label, style = "") {
  return `<button type="button" class="button ${style}" data-action="${action}" ${working || state?.job ? "disabled" : ""}>${label}</button>`;
}

function heading(title, description = "") {
  return `<div class="page-heading"><h1>${title}</h1>${description ? `<p>${description}</p>` : ""}</div>`;
}

function progress(title) {
  return `<section class="panel" aria-live="polite" aria-busy="true"><span class="spin" aria-hidden="true"></span>
    <h2>${escapeHtml(title)}</h2><p>This can take a few minutes.</p></section>`;
}

function updateMessage() {
  const text = localMessage || state?.error || state?.notice || "";
  const failure = localMessage ? localError : Boolean(state?.error);
  message.innerHTML = text ? `<p class="message ${failure ? "error" : ""}">${escapeHtml(text)}</p>` : "";
}


const previewPanel = document.querySelector("#media-preview");
const previewCache = new Map();
let previewAnchor = null;
let previewLocked = false;
let previewShowTimer;
let previewHideTimer;

function mediaName(item, asHeading = false) {
  const title = escapeHtml(item.title);
  if (!item.media) return asHeading ? `<h2>${title}</h2>` : title;
  const { kind, id, url } = item.media;
  const tag = asHeading ? "div" : "span";
  const link = `<a class="media-link" href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">${title}</a>`;
  return `<${tag} class="media-title" data-media="${escapeHtml(kind)}/${escapeHtml(id)}" data-title="${title}">
    ${asHeading ? `<h2>${link}</h2>` : link}
    <button class="media-info" type="button" aria-label="Preview ${title}" aria-controls="media-preview" aria-expanded="false"><span aria-hidden="true">i</span></button>
  </${tag}>`;
}

function closePreview() {
  clearTimeout(previewShowTimer);
  clearTimeout(previewHideTimer);
  if (previewAnchor) {
    previewAnchor.querySelector(".media-info").setAttribute("aria-expanded", "false");
    previewAnchor.querySelector(".media-link").removeAttribute("aria-describedby");
  }
  previewAnchor = null;
  previewLocked = false;
  previewPanel.hidden = true;
  previewPanel.replaceChildren();
}

function placePreview() {
  if (!previewAnchor || previewPanel.hidden) return;
  const anchor = previewAnchor.getBoundingClientRect();
  if (anchor.bottom < 0 || anchor.top > window.innerHeight) {
    closePreview();
    return;
  }
  const gap = 8;
  const width = previewPanel.offsetWidth;
  const height = previewPanel.offsetHeight;
  const left = Math.max(12, Math.min(anchor.left, window.innerWidth - width - 12));
  const below = anchor.bottom + gap;
  const above = anchor.top - height - gap;
  const top = below + height <= window.innerHeight - 12 ? below : Math.max(12, above);
  previewPanel.style.left = `${left}px`;
  previewPanel.style.top = `${top}px`;
}

function previewMarkup(title, overview, poster = null, meta = "") {
  return `<div class="preview-art">
    ${poster ? `<img src="${escapeHtml(poster)}" alt="" width="76" height="114">` : ""}
  </div>
  <div class="preview-copy"><strong>${escapeHtml(title)}</strong>
    ${meta ? `<div class="preview-meta">${escapeHtml(meta)}</div>` : ""}
    <p>${escapeHtml(overview)}</p>
  </div>`;
}

function fetchPreview(key) {
  if (!previewCache.has(key)) {
    if (previewCache.size >= 96) previewCache.delete(previewCache.keys().next().value);
    previewCache.set(key, request("media/" + key).catch(error => {
      previewCache.delete(key);
      throw error;
    }));
  }
  return previewCache.get(key);
}

async function openPreview(anchor, locked = false) {
  if (!anchor.isConnected) return;
  if (previewAnchor === anchor) {
    previewLocked ||= locked;
    clearTimeout(previewHideTimer);
    return;
  }
  closePreview();
  previewAnchor = anchor;
  previewLocked = locked;
  anchor.querySelector(".media-info").setAttribute("aria-expanded", "true");
  anchor.querySelector(".media-link").setAttribute("aria-describedby", previewPanel.id);
  previewPanel.innerHTML = previewMarkup(anchor.dataset.title, "Loading Trakt preview…");
  previewPanel.hidden = false;
  placePreview();
  try {
    const item = await fetchPreview(anchor.dataset.media);
    if (previewAnchor !== anchor) return;
    const meta = [item.kind === "show" ? "Series" : "Movie", item.year, "Trakt"].filter(Boolean).join(" · ");
    previewPanel.innerHTML = previewMarkup(item.title, item.overview || "No description on Trakt.", item.poster, meta);
    previewPanel.querySelector("img")?.addEventListener("error", event => event.target.remove(), { once: true });
  } catch (error) {
    if (previewAnchor === anchor) {
      previewPanel.innerHTML = previewMarkup(anchor.dataset.title, error.message);
    }
  }
  placePreview();
}

function schedulePreviewClose(target) {
  clearTimeout(previewHideTimer);
  if (previewLocked || !target || target !== previewAnchor || target.matches(":focus-within")) return;
  previewHideTimer = setTimeout(closePreview, 220);
}

document.addEventListener("pointerover", event => {
  if (event.pointerType !== "mouse" || previewLocked) return;
  const target = event.target.closest(".media-title");
  if (!target) return;
  clearTimeout(previewHideTimer);
  clearTimeout(previewShowTimer);
  previewShowTimer = setTimeout(() => openPreview(target), 160);
});

document.addEventListener("pointerout", event => {
  const target = event.target.closest(".media-title");
  if (!target || target.contains(event.relatedTarget) || previewPanel.contains(event.relatedTarget)) return;
  clearTimeout(previewShowTimer);
  schedulePreviewClose(target);
});

previewPanel.addEventListener("pointerenter", () => clearTimeout(previewHideTimer));
previewPanel.addEventListener("pointerleave", event => {
  if (!previewAnchor?.contains(event.relatedTarget)) schedulePreviewClose(previewAnchor);
});

document.addEventListener("focusin", event => {
  const anchor = event.target.closest(".media-link")?.closest(".media-title");
  if (anchor) openPreview(anchor);
  else if (previewAnchor && !previewAnchor.contains(event.target)) closePreview();
});

document.addEventListener("focusout", event => {
  const target = event.target.closest(".media-title");
  if (target && !target.contains(event.relatedTarget)) {
    requestAnimationFrame(() => schedulePreviewClose(target));
  }
});

document.addEventListener("click", event => {
  const button = event.target.closest(".media-info");
  if (button) {
    const anchor = button.closest(".media-title");
    if (previewAnchor === anchor && previewLocked) closePreview();
    else openPreview(anchor, true);
  } else if (previewAnchor && !previewAnchor.contains(event.target) && !previewPanel.contains(event.target)) {
    closePreview();
  }
});

document.addEventListener("keydown", event => {
  if (event.key === "Escape" && previewAnchor) closePreview();
});
window.addEventListener("resize", placePreview);
window.addEventListener("scroll", placePreview, { capture: true, passive: true });

function home() {
  const who = state.profile ? `Connected as ${escapeHtml(state.profile)}` : state.trakt_saved ? "Saved sign-in available" : "Connect your watch history";
  const services = Array.isArray(state.subscriptions) ? state.subscriptions : [];
  const providers = escapeHtml(services.slice(0, 3).join(", ")) + (services.length > 3 ? ` +${services.length - 3} more` : "");
  return `<section class="hero"><div class="hero-copy">
      <p class="eyebrow"><b aria-hidden="true">✦</b> Movies &amp; series</p>
      <h1>What should I <span>watch next?</span></h1>
      <p>Get five picks based on what you’ve watched, what you’re in the mood for, and where you stream.</p>
      <div class="actions">
        ${button("start", 'Find my next watch <span aria-hidden="true">→</span>', "primary")}
        ${button("demo", "Try demo", "quiet")}
      </div>
    </div></section>
    <section class="section" aria-labelledby="watch-setup">
      <div class="section-title"><h2 id="watch-setup">Your watch setup</h2>${state.location ? `<span>${escapeHtml(state.location)}</span>` : ""}</div>
      <div class="context-grid">
        <a class="context-card" href="#settings">
          <span class="tile-icon" aria-hidden="true">◈</span><span class="arrow" aria-hidden="true">↗</span>
          <h3>Trakt account</h3><p>${who}</p>
        </a>
        <a class="context-card" href="#settings">
          <span class="tile-icon green" aria-hidden="true">▷</span><span class="arrow" aria-hidden="true">↗</span>
          <h3>Streaming services</h3><p>${providers || "Add the services you use"}</p>
        </a>
        <a class="context-card" href="#theatres">
          <span class="tile-icon rose" aria-hidden="true">▣</span><span class="arrow" aria-hidden="true">↗</span>
          <h3>In theatres</h3><p>English, Hindi and Japanese releases</p>
        </a>
      </div>
    </section>`;
}

function questions(session) {
  const questions = session.questions || [];
  return heading("What are you in the mood for?",
    questions.length ? "Select as many options as you like, write your own, or skip any question." : "Your lineup can be based on your watch history alone.") +
    `<form id="preferences">
      <div class="question-list">
        ${questions.map(({ id, question, options }) => `<fieldset class="panel question">
          <legend>${escapeHtml(question)}</legend>
          ${options.length ? `<div class="chips">${options.map(option => `<label class="chip">
            <input name="${escapeHtml(id)}" type="checkbox" value="${escapeHtml(option)}">
            <span>${escapeHtml(option)}</span></label>`).join("")}</div>` : ""}
          <input class="text-field" name="${escapeHtml(id)}-custom" aria-label="Your own answer for ${escapeHtml(question)}" placeholder="Your own answer" maxlength="180">
        </fieldset>`).join("")}
      </div>
      <div class="actions"><button type="submit" class="button primary" ${working ? "disabled" : ""}>Get my picks <span aria-hidden="true">→</span></button>
        ${questions.length ? button("skip", "Skip all", "quiet") : ""}${button("reset", "Start over", "quiet")}</div>
    </form>`;
}

function recommendation(pick, index, demo) {
  const kind = ({ movie: "Movie", show: "Series", series: "Series" })[pick.kind.toLowerCase()] || pick.kind;
  const meta = [kind, pick.year].filter(Boolean).map(escapeHtml).join(" · ");
  const known = pick.availability && pick.availability !== "availability unknown";
  return `<article class="panel result">
    <span class="rank" aria-label="Rank ${index + 1}">${index + 1}</span>
    <div>${mediaName(pick, true)}
      ${meta ? `<p class="meta">${meta}</p>` : ""}
      ${pick.why ? `<p>${escapeHtml(pick.why)}</p>` : ""}
      ${known ? `<p class="avail"><strong>Streaming data</strong> · ${escapeHtml(pick.availability)}</p>` : ""}
      ${!known && pick.where_to_watch ? `<p class="avail"><strong>${demo ? "Example service" : "AI availability suggestion"}</strong> · ${escapeHtml(pick.where_to_watch)}</p>` : ""}
      ${!known && !pick.where_to_watch ? '<p class="avail">Availability unknown</p>' : ""}
      ${pick.reviews.length ? `<details><summary>Trakt reviews</summary>
        ${pick.reviews.map(review => `<p>“${escapeHtml(review.text)}” · ${escapeHtml(review.user)}</p>`).join("")}
      </details>` : ""}
    </div>
  </article>`;
}

function results(session) {
  const accepted = session.phase === "accepted";
  const description = session.demo ? "Fictional picks from the offline demo." :
    accepted ? "This round is saved in History." : "Save this round or ask for different titles.";
  return heading(accepted ? "Your saved lineup" : "Your next watches", description) +
    `<div class="section-title"><h2>${session.picks.length} ${session.picks.length === 1 ? "pick" : "picks"}</h2><span>Round ${session.round}</span></div>
      <div class="result-list">${session.picks.map((pick, index) => recommendation(pick, index, session.demo)).join("")}</div>
      <div class="actions">
        ${accepted ? button("reset", "New session", "primary") : button("accept", "Accept lineup", "primary")}
        ${accepted ? '<a class="button quiet" href="#theatres">See what’s in theatres</a>' :
          button("another", "Try another round") + button("end", "End session", "quiet")}
      </div>
      ${!session.demo && session.picks.some(pick => pick.availability && pick.availability !== "availability unknown") ?
        '<p class="footnote">Streaming data from Trakt and, when configured, TMDB / JustWatch. Availability can change.</p>' : ""}`;
}

function discover() {
  const session = state.session;
  if (!session) return home();
  if (state.job && ["preparing", "retry"].includes(session.phase)) {
    return heading(session.demo ? "Demo session" : "Finding your next watch") + progress(state.job);
  }
  if (session.phase === "questions") return questions(session);
  if (session.phase === "results" || session.phase === "accepted") return results(session);
  if (session.phase === "retry") {
    return heading("Your next watches") + `<section class="panel"><h2>Try the recommendation again</h2>
      <div class="actions">${button("retry", "Try again", "primary")}${button("reset", "New session", "quiet")}</div></section>`;
  }
  return heading("Finding your next watch") + `<section class="panel"><h2>Setup needs attention</h2>
    <div class="actions">${button(session.demo ? "demo" : "start", "Try again", "primary")}
      <a class="button" href="#settings">Open settings</a>${button("reset", "Back to Discover", "quiet")}</div></section>`;
}

function filters(kind, selected, choices) {
  return `<div class="filters" aria-label="${kind === "language" ? "Filter by language" : "Filter by outcome"}">
    ${choices.map(option => `<button class="button quiet" data-${kind}="${escapeHtml(option)}"
      aria-pressed="${option === selected}">${escapeHtml(option)}</button>`).join("")}</div>`;
}

function table(columns, rows) {
  return `<div class="panel table-panel"><div class="table-wrap"><table>
    <thead><tr>${columns.map(column => `<th scope="col">${column}</th>`).join("")}</tr></thead>
    <tbody>${rows.join("")}</tbody></table></div></div>`;
}

function theatresPage() {
  const listings = state.theatres;
  const demo = state.session?.demo;
  const subtitle = demo ? "Example listings from the offline demo." :
    "Recent theatrical releases from Trakt in English, Hindi and Japanese. Check your local cinema for showtimes.";
  const title = heading("Now in theatres", subtitle);
  if (state.job && !listings) return title + progress(state.job);
  if (!listings) return title + `<section class="panel"><h2>Load theatrical releases</h2>
    <p>Connect Trakt to look up recent releases and weekend box-office titles.</p>
    <div class="actions">${button("theatres", "Load releases", "primary")}<a class="button quiet" href="#settings">Settings</a></div></section>`;
  const visible = listings.filter(item => theatreFilter === "All" || item.language === theatreFilter);
  return title + filters("language", theatreFilter, ["All", "English", "Hindi", "Japanese"]) +
    (visible.length ? table(["Title", "Language", "Release details", "Trakt rating"], visible.map(item =>
      `<tr><td>${mediaName(item)}${item.year ? ` <small>(${escapeHtml(item.year)})</small>` : ""}</td>
        <td>${escapeHtml(item.language)}</td><td>${escapeHtml(item.detail)}</td>
        <td>${typeof item.rating === "number" ? item.rating.toFixed(1) : "—"}</td></tr>`))
      : '<section class="panel"><p>No theatrical releases found for this selection.</p></section>') +
    (!demo ? `<div class="actions">${button("theatres", "Refresh releases", "quiet")}</div>` : "");
}

function historyPage() {
  const title = heading("Recommendation history", "See which lineups you accepted or passed on.");
  if (!history) return title + '<section class="panel"><p>Loading your history…</p></section>';
  if (!history.length) return title + '<section class="panel"><h2>No saved rounds yet</h2><p>Accepted and rejected lineups appear here.</p><div class="actions"><a class="button primary" href="#discover">Find something to watch</a></div></section>';
  const visible = history.filter(item => historyFilter === "All" || item.outcome === historyFilter.toLowerCase());
  return title + filters("outcome", historyFilter, ["All", "Accepted", "Rejected"]) +
    (visible.length ? table(["Title", "Date", "Outcome"], visible.map(item => `<tr>
      <td>${escapeHtml(item.title)}${item.year ? ` <small>(${escapeHtml(item.year)})</small>` : ""}</td>
      <td>${escapeHtml(item.date || "—")}</td>
      <td><span class="badge ${item.outcome === "accepted" ? "accepted" : "rejected"}">
        ${item.outcome === "accepted" ? "Accepted" : item.outcome === "rejected" ? "Rejected" : escapeHtml(item.outcome || "Recorded")}
      </span></td></tr>`)) : '<section class="panel"><p>No rounds match this outcome.</p></section>');
}

function field(key, label, attributes = "", style = "") {
  return `<label class="field-label ${style}">${label}
    <input class="text-field" name="${key}" value="${escapeHtml(settings.values[key])}" ${attributes}></label>`;
}

function secretField(key, label, style = "") {
  const saved = settings.saved[key];
  const placeholder = saved ? "Saved · leave blank to keep" : "Enter a key";
  return `<div class="${style}"><label class="field-label">${label}
    <input class="text-field" name="${key}" type="password" placeholder="${placeholder}" autocomplete="new-password" maxlength="2048"></label>
    ${saved ? `<label class="clear-secret"><input type="checkbox" name="clear" value="${key}">Remove saved credential</label>` : ""}</div>`;
}

function settingsPage() {
  const title = heading("Settings", "Manage the accounts and streaming services Next Watch uses for recommendations.");
  if (!settings) return title + '<section class="panel"><p>Loading settings…</p></section>';
  const provider = state.profile ? `Connected as ${escapeHtml(state.profile)}.` : state.trakt_saved ? "A saved Trakt sign-in is available." : "Connect Trakt after saving your client ID.";
  const services = settings.values.ott_subscriptions;
  return title + `<form class="settings-list" id="settings-form" autocomplete="off">
    <fieldset ${state.job || working ? "disabled" : ""}>
      <section class="panel"><h2>Trakt</h2><p>${provider}</p>
        <div class="fields">${field("trakt_client_id", "Client ID", 'maxlength="1000"')}
          ${secretField("trakt_client_secret", "Client secret (optional)")}</div>
        <p class="hint">Set the redirect URI in your <a class="badge" href="https://app.trakt.tv/settings/apps" target="_blank" rel="noreferrer">Trakt application settings ↗</a> to <code>http://localhost:8123/callback</code>.</p>
        <div class="actions">${button("trakt", state.trakt_saved ? "Reconnect Trakt" : "Connect Trakt")}</div>
      </section>
      <section class="panel"><h2>AI provider</h2><p>Your watch history and preferences are sent to this endpoint when you request a personalized lineup.</p>
        <div class="fields">
          ${field("ai_url", "Chat Completions endpoint", 'type="url" maxlength="1000" required', "wide")}
          ${field("ai_model", "Model", 'maxlength="1000"')}
          ${secretField("ai_api_key", "API key")}
        </div>
        ${settings.environment_key ? '<p class="hint">The AI_API_KEY environment variable takes precedence over a saved key.</p>' : ""}
      </section>
      <section class="panel"><h2>Streaming and location</h2><p>Used to prioritize services you already have and look up regional availability.</p>
        <div class="fields">${field("location", "City or location", 'maxlength="1000"')}
          ${field("region", "Country code", 'maxlength="2" pattern="[A-Za-z]{2}" required')}
          <label class="field-label wide">Streaming subscriptions <small>One service per line</small>
            <textarea name="ott_subscriptions" rows="4">${escapeHtml(Array.isArray(services) ? services.join("\n") : "")}</textarea>
          </label>
          ${secretField("tmdb_api_key", "TMDB API key (optional)", "wide")}
        </div>
      </section>
      <details class="panel"><summary>Recommendation limits</summary><div class="fields">
        ${field("recent_days", "Recent release window in days", 'type="number" min="1" max="3650" required')}
        ${field("theatre_window_days", "Theatre window in days", 'type="number" min="1" max="365" required')}
        ${field("max_history_items", "Maximum Trakt history entries", 'type="number" min="1" max="10000" required')}
        ${field("max_candidates", "Maximum new-release candidates", 'type="number" min="1" max="100" required')}
        ${field("question_limit", "Maximum preference questions", 'type="number" min="0" max="10" required')}
      </div></details>
      <div><button class="button primary" type="submit">Save settings</button></div>
      <p class="footnote">Next Watch uses Trakt but is not endorsed or certified by Trakt.</p>
    </fieldset></form>${state.job ? `<p class="hint" role="status">${escapeHtml(state.job)}…</p>` : ""}`;
}

function paint() {
  closePreview();
  const current = route || "discover";
  pageTitle.textContent = pages[current];
  document.title = pages[current] + " · Next Watch";
  sessionLabel.lastChild.textContent = state?.session?.demo ? "Demo session" : state?.job ? "Working…" : "Local workspace";
  for (const link of document.querySelectorAll("[data-page]")) {
    if (link.dataset.page === current) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  const quit = document.querySelector('[data-action="quit"]');
  quit.disabled = working || Boolean(state?.job) || closed;
  updateMessage();
  if (closed) {
    view.innerHTML = '<section class="panel"><h1>Next Watch is closed</h1><p>Open Next Watch to start again.</p></section>';
  } else if (state) {
    view.innerHTML = ({ discover, theatres: theatresPage, history: historyPage, settings: settingsPage })[current]();
  }
}

async function refresh() {
  const fresh = await request("state");
  if (JSON.stringify(fresh) !== JSON.stringify(state)) {
    state = fresh;
    paint();
  }
  clearTimeout(pollTimer);
  if (state.job && !closed) {
    pollTimer = setTimeout(async () => {
      try {
        await refresh();
      } catch (error) {
        show(error.message, true);
      }
    }, 900);
  }
}

function show(text, isError = false) {
  localMessage = text;
  localError = isError;
  updateMessage();
}

async function navigate() {
  if (closed) return;
  const hash = location.hash.slice(1);
  const selected = Object.hasOwn(pages, hash) ? hash : "discover";
  if (selected === route) return;
  route = selected;
  document.querySelector("#main").focus({ preventScroll: true });
  window.scrollTo(0, 0);
  try {
    const needsState = !state;
    if (needsState) await refresh();
    if (route !== selected) return;
    if (selected === "settings") {
      settings = await request("settings");
    } else if (selected === "history") {
      history = (await request("history")).rows;
    } else if (needsState) {
      return;
    }
    if (route === selected) paint();
  } catch (error) {
    show(error.message, true);
  }
}

function settingsData(form) {
  const data = new FormData(form);
  const result = Object.fromEntries(data.entries());
  for (const key of numberFields) result[key] = Number(data.get(key));
  for (const key of secrets) result[key] = data.get(key).trim();
  result.clear = data.getAll("clear");
  result.ott_subscriptions = data.get("ott_subscriptions").split(/\r?\n/).map(item => item.trim()).filter(Boolean);
  return result;
}

function preferenceData(form) {
  const data = new FormData(form);
  return Object.fromEntries((state.session.questions || []).map(({ id }) => {
    const values = data.getAll(id);
    const custom = data.get(id + "-custom")?.trim();
    if (custom) values.push(custom);
    return [id, values];
  }));
}

async function run(action, body = {}) {
  if (working || closed) return;
  working = true;
  let rerender = false;
  show("");
  try {
    if ((action === "start" || action === "theatres") && !body.demo &&
        (!state.trakt_saved || (action === "start" && state.missing.length))) {
      const missing = action === "start" ? state.missing : [];
      const details = [...missing, ...(!state.trakt_saved ? ["Trakt sign-in"] : [])];
      show("Complete setup to continue · " + details.join(", "));
      if (route !== "settings") location.hash = "settings";
      return;
    }
    const response = await request(action, body);
    if (action === "quit") {
      closed = true;
      clearTimeout(pollTimer);
      state = null;
      paint();
      return;
    }
    if (action === "trakt") {
      window.location.assign(response.url);
      return;
    }
    rerender = true;
    if (action === "settings") settings = await request("settings");
    await refresh();
    paint();
  } catch (error) {
    show(error.message, true);
  } finally {
    working = false;
    if (rerender || closed) paint();
  }
}

document.addEventListener("click", event => {
  if (event.target.closest(".skip-link")) {
    event.preventDefault();
    document.querySelector("#main").focus();
    return;
  }
  const filter = event.target.closest("[data-language], [data-outcome]");
  if (filter) {
    if (filter.dataset.language) theatreFilter = filter.dataset.language;
    else historyFilter = filter.dataset.outcome;
    paint();
    document.querySelector('.filters [aria-pressed="true"]')?.focus();
    return;
  }
  const control = event.target.closest("[data-action]");
  if (!control) {
    if (event.target.closest('a[href^="#"]')) show("");
    return;
  }
  const action = control.dataset.action;
  if (action === "start" || action === "demo") {
    run("start", { demo: action === "demo" });
  } else if (["accept", "another", "end"].includes(action)) {
    run("feedback", { decision: action, round_id: state.session.round_id });
  } else if (action === "skip" || action === "retry") {
    run("recommend", { answers: {} });
  } else {
    run(action);
  }
});

document.addEventListener("submit", event => {
  event.preventDefault();
  if (event.target.id === "preferences") run("recommend", { answers: preferenceData(event.target) });
  if (event.target.id === "settings-form") run("settings", settingsData(event.target));
});
window.addEventListener("hashchange", navigate);
navigate();
