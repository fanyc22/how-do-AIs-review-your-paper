const state = {
  config: null,
  session: null,
  file: null,
  job: null,
  selectedReviewUrl: null,
  pollTimer: null,
};

const $ = (selector) => document.querySelector(selector);
const elements = {
  configState: $("#configState"),
  accountControls: $("#accountControls"),
  accountEmail: $("#accountEmail"),
  logoutButton: $("#logoutButton"),
  authView: $("#authView"),
  showLoginButton: $("#showLoginButton"),
  showRegisterButton: $("#showRegisterButton"),
  loginForm: $("#loginForm"),
  loginEmail: $("#loginEmail"),
  loginPassword: $("#loginPassword"),
  registerForm: $("#registerForm"),
  registerEmail: $("#registerEmail"),
  registerPassword: $("#registerPassword"),
  registerPasswordConfirm: $("#registerPasswordConfirm"),
  authError: $("#authError"),
  configChips: $("#configChips"),
  uploadView: $("#uploadView"),
  workspace: $("#workspace"),
  dropzone: $("#dropzone"),
  fileInput: $("#fileInput"),
  browseButton: $("#browseButton"),
  selectedFile: $("#selectedFile"),
  fileName: $("#fileName"),
  fileSize: $("#fileSize"),
  removeFile: $("#removeFile"),
  jobOptions: $("#jobOptions"),
  consentRow: $("#consentRow"),
  consentInput: $("#consentInput"),
  saveDefaultsRow: $("#saveDefaultsRow"),
  saveDefaultsInput: $("#saveDefaultsInput"),
  saveDefaultsButton: $("#saveDefaultsButton"),
  defaultsStatus: $("#defaultsStatus"),
  metaReviewerEnabled: $("#metaReviewerEnabled"),
  formError: $("#formError"),
  submitButton: $("#submitButton"),
  newReviewButton: $("#newReviewButton"),
  jobFilename: $("#jobFilename"),
  progressList: $("#progressList"),
  jobSummary: $("#jobSummary"),
  reviewHeading: $("#reviewHeading"),
  reviewStatus: $("#reviewStatus"),
  reviewCount: $("#reviewCount"),
  downloadReviewsButton: $("#downloadReviewsButton"),
  jobError: $("#jobError"),
  jobErrorText: $("#jobErrorText"),
  loadingState: $("#loadingState"),
  reviewBrowser: $("#reviewBrowser"),
  reviewTabs: $("#reviewTabs"),
  reviewDocument: $("#reviewDocument"),
  metaReviewPanel: $("#metaReviewPanel"),
  metaReviewStatus: $("#metaReviewStatus"),
  scoreMatrix: $("#scoreMatrix"),
  metaSummary: $("#metaSummary"),
  metaReviewError: $("#metaReviewError"),
  downloadMetaReviewButton: $("#downloadMetaReviewButton"),
};

const providerIds = ["deepseek", "gemini", "openai", "claude", "glm"];
const poixeProviderIds = ["gemini", "openai", "claude"];
const providerInputs = Object.fromEntries(
  providerIds.map((id) => [
    id,
    {
      card: document.querySelector(`[data-provider="${id}"]`),
      enabled: $(`#${id}Enabled`),
      model: $(`#${id}Model`),
      apiKey: $(`#${id}ApiKey`),
      apiUrl: $(`#${id}ApiUrl`),
      replicates: $(`#${id}Replicates`),
      concurrency: $(`#${id}Concurrency`),
      usePoixe: $(`#${id}UsePoixe`),
      poixeApiKey: $(`#${id}PoixeApiKey`),
      officialApiKeyField: $(`#${id}OfficialApiKeyField`),
      poixeApiKeyField: $(`#${id}PoixeApiKeyField`),
      poixeRouteHint: $(`#${id}PoixeRouteHint`),
    },
  ])
);
const globalConcurrency = $("#globalConcurrency");

const SCORE_MEANINGS = Object.freeze({
  readability: Object.freeze({
    1: "Very clear: I had no trouble understanding the work",
    2: "Could be better: some non-trivial bits are missing or difficult to understand; the writing is rough in some places",
    3: "Below the bar: significant gaps in the presented ideas and/or poor writing in many places",
  }),
  novelty: Object.freeze({
    1: "High / significant novelty: introduces a clearly new idea or paradigm",
    2: "Moderate novelty: meaningful extension or combination of ideas",
    3: "Limited novelty: small tweak or incremental improvement",
    4: "Minimal / none: largely known ideas with little new contribution",
  }),
  evaluation_methodology: Object.freeze({
    1: "Strong: thorough methodology with convincing results",
    2: "Acceptable: reasonable methodology and results to demonstrate the value of the idea",
    3: "Fair: reasonable methodology, but more results are needed",
    4: "Poor: unacceptable methodology and/or results",
  }),
  overall_merit: Object.freeze({
    1: "Accept as it is: a high-quality paper bound to move the needle in at least one major dimension; must have in the program",
    2: "Accept with minor changes: a solid paper with concerns that can be easily addressed in rebuttal; should have in the program",
    3: "Minor revision: a reasonable paper with incremental improvement or deficiencies that could be addressed by revision",
    4: "Major revision: fair work with concerns; satisfactory revision is critical for acceptance",
    5: "Reject: serious problems entirely compromise the paper; revision will not help",
  }),
  reviewer_confidence: Object.freeze({
    1: "High confidence: I understand the key aspects of the paper to a great extent",
    2: "Medium confidence: I understand much of the paper, but not all of it",
    3: "Low confidence: I did not understand the key aspects of the paper",
  }),
});

let activeScoreTooltipTarget = null;
let scoreTooltipElement = null;

function scoreMeaning(fieldId, value) {
  return SCORE_MEANINGS[fieldId]?.[value] || "";
}

function ensureScoreTooltip() {
  if (scoreTooltipElement) return scoreTooltipElement;
  scoreTooltipElement = document.createElement("div");
  scoreTooltipElement.id = "scoreTooltip";
  scoreTooltipElement.className = "score-tooltip";
  scoreTooltipElement.setAttribute("role", "tooltip");
  scoreTooltipElement.hidden = true;
  document.body.append(scoreTooltipElement);
  return scoreTooltipElement;
}

function hideScoreTooltip(target = null) {
  if (target && activeScoreTooltipTarget !== target) return;
  if (activeScoreTooltipTarget) {
    activeScoreTooltipTarget.removeAttribute("aria-describedby");
  }
  activeScoreTooltipTarget = null;
  if (scoreTooltipElement) scoreTooltipElement.hidden = true;
}

function showScoreTooltip(target, text) {
  const tooltip = ensureScoreTooltip();
  hideScoreTooltip();
  activeScoreTooltipTarget = target;
  target.setAttribute("aria-describedby", tooltip.id);
  tooltip.textContent = text;
  tooltip.hidden = false;
  tooltip.style.left = "0px";
  tooltip.style.top = "0px";

  const targetRect = target.getBoundingClientRect();
  const tooltipRect = tooltip.getBoundingClientRect();
  const edge = 8;
  const gap = 8;
  const centered = targetRect.left + targetRect.width / 2 - tooltipRect.width / 2;
  const left = Math.min(
    window.innerWidth - tooltipRect.width - edge,
    Math.max(edge, centered)
  );
  let top = targetRect.top - tooltipRect.height - gap;
  let placement = "above";
  if (top < edge) {
    top = targetRect.bottom + gap;
    placement = "below";
  }
  tooltip.dataset.placement = placement;
  tooltip.style.left = Math.round(left) + "px";
  tooltip.style.top = Math.round(top) + "px";
}

function attachScoreTooltip(target, text) {
  target.classList.add("has-score-tooltip");
  target.tabIndex = 0;
  target.setAttribute("aria-label", text);
  target.addEventListener("mouseenter", () => showScoreTooltip(target, text));
  target.addEventListener("mouseleave", () => hideScoreTooltip(target));
  target.addEventListener("focus", () => showScoreTooltip(target, text));
  target.addEventListener("blur", () => hideScoreTooltip(target));
  target.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      hideScoreTooltip(target);
      target.blur();
    }
  });
}

function formatBytes(bytes) {
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function setError(message = "") {
  elements.formError.textContent = message;
  elements.formError.hidden = !message;
}

function setAuthError(message = "") {
  elements.authError.textContent = message;
  elements.authError.hidden = !message;
}

function setAuthMode(mode) {
  const isLogin = mode === "login";
  elements.loginForm.hidden = !isLogin;
  elements.registerForm.hidden = isLogin;
  elements.showLoginButton.classList.toggle("active", isLogin);
  elements.showRegisterButton.classList.toggle("active", !isLogin);
  setAuthError();
  (isLogin ? elements.loginEmail : elements.registerEmail).focus();
}

function showSignedOut(message = "") {
  clearTimeout(state.pollTimer);
  state.session = null;
  state.config = null;
  state.file = null;
  state.job = null;
  state.selectedReviewUrl = null;
  elements.fileInput.value = "";
  elements.selectedFile.hidden = true;
  elements.dropzone.classList.remove("has-file");
  elements.jobOptions.hidden = true;
  elements.consentRow.hidden = true;
  elements.saveDefaultsRow.hidden = true;
  elements.consentInput.checked = false;
  providerIds.forEach((id) => {
    providerInputs[id].apiKey.value = "";
    if (providerInputs[id].poixeApiKey) {
      providerInputs[id].poixeApiKey.value = "";
    }
  });
  elements.authView.hidden = false;
  elements.uploadView.hidden = true;
  elements.workspace.hidden = true;
  elements.accountControls.hidden = true;
  elements.configState.innerHTML =
    '<span class="status-dot is-muted"></span>Sign in required';
  setAuthError(message);
}

async function parseResponse(response) {
  let payload = {};
  try {
    payload = await response.json();
  } catch (_error) {
    payload = {};
  }
  if (!response.ok) {
    const error = new Error(payload.error || `Request failed (${response.status})`);
    error.status = response.status;
    throw error;
  }
  return payload;
}

async function submitAccountForm(mode) {
  setAuthError();
  const isLogin = mode === "login";
  const form = isLogin ? elements.loginForm : elements.registerForm;
  if (!form.reportValidity()) return;
  const email = isLogin ? elements.loginEmail.value : elements.registerEmail.value;
  const password = isLogin
    ? elements.loginPassword.value
    : elements.registerPassword.value;
  if (!isLogin && password !== elements.registerPasswordConfirm.value) {
    setAuthError("Passwords do not match.");
    return;
  }
  const button = form.querySelector('button[type="submit"]');
  const label = button.querySelector("span");
  const originalLabel = label.textContent;
  button.disabled = true;
  label.textContent = isLogin ? "Signing in…" : "Creating account…";
  try {
    const response = await fetch(`/api/auth/${isLogin ? "login" : "register"}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email, password }),
    });
    const session = await parseResponse(response);
    elements.loginForm.reset();
    elements.registerForm.reset();
    await enterApplication(session);
  } catch (error) {
    setAuthError(error.message || "Account request failed.");
  } finally {
    button.disabled = false;
    label.textContent = originalLabel;
  }
}

async function loadSession() {
  try {
    const response = await fetch("/api/session", { cache: "no-store" });
    const session = await parseResponse(response);
    if (session.authenticated) {
      await enterApplication(session);
    } else {
      showSignedOut();
    }
  } catch (error) {
    showSignedOut(error.message || "Unable to read the account session.");
  }
}

async function enterApplication(session) {
  state.session = session;
  elements.authView.hidden = true;
  elements.accountControls.hidden = false;
  elements.accountEmail.textContent = session.email;
  elements.uploadView.hidden = false;
  elements.jobOptions.hidden = false;
  elements.configState.innerHTML =
    '<span class="status-dot is-muted"></span>Loading service';
  await loadConfig();
}

async function logout() {
  if (!state.session) return;
  elements.logoutButton.disabled = true;
  try {
    const response = await fetch("/api/auth/logout", {
      method: "POST",
      headers: { "X-CSRF-Token": state.session.csrfToken },
    });
    await parseResponse(response);
    window.location.hash = "";
    showSignedOut();
  } catch (error) {
    if (error.status === 401) {
      showSignedOut("Your session has expired. Sign in again.");
    } else {
      setError(error.message || "Unable to sign out.");
    }
  } finally {
    elements.logoutButton.disabled = false;
  }
}

function hasUsableKey(fields) {
  const input = fields.usePoixe?.checked ? fields.poixeApiKey : fields.apiKey;
  return input.value.trim() || input.dataset.hasSavedKey === "true";
}

function providerSettingsValid(id) {
  const fields = providerInputs[id];
  return (
    fields.model.value.trim() &&
    fields.apiUrl.value.trim() &&
    fields.apiUrl.validity.valid &&
    fields.replicates.value &&
    fields.replicates.validity.valid &&
    fields.concurrency.value &&
    fields.concurrency.validity.valid
  );
}

function canSaveDefaults() {
  if (!state.config || !state.session) return false;
  return providerIds.every((id) => {
    const fields = providerInputs[id];
    return providerSettingsValid(id) && (!fields.enabled.checked || hasUsableKey(fields));
  }) &&
    (!elements.metaReviewerEnabled.checked || hasUsableKey(providerInputs.deepseek)) &&
    globalConcurrency.value &&
    globalConcurrency.validity.valid;
}

function canSubmit() {
  if (!state.file || !state.config || !state.session || !elements.consentInput.checked) {
    return false;
  }
  const enabledProviders = providerIds.filter((id) => providerInputs[id].enabled.checked);
  if (!enabledProviders.length) return false;
  return enabledProviders.every((id) => {
    const fields = providerInputs[id];
    return providerSettingsValid(id) && hasUsableKey(fields);
  }) &&
    (!elements.metaReviewerEnabled.checked || hasUsableKey(providerInputs.deepseek)) &&
    globalConcurrency.value &&
    globalConcurrency.validity.valid;
}

function updateSubmitState() {
  elements.submitButton.disabled = !canSubmit();
  elements.saveDefaultsButton.disabled = !canSaveDefaults();
}

function markDefaultsChanged() {
  elements.defaultsStatus.textContent = "Unsaved changes.";
  updateSubmitState();
}

function selectFile(file) {
  setError();
  if (!file) return;
  if (!file.name.toLowerCase().endsWith(".pdf")) {
    setError("Choose a PDF file.");
    return;
  }
  if (state.config && file.size > state.config.maxUploadBytes) {
    setError(`The file exceeds the ${formatBytes(state.config.maxUploadBytes)} limit.`);
    return;
  }
  state.file = file;
  elements.fileName.textContent = file.name;
  elements.fileSize.textContent = `${formatBytes(file.size)} · Ready to upload`;
  elements.selectedFile.hidden = false;
  elements.dropzone.classList.add("has-file");
  elements.jobOptions.hidden = false;
  elements.consentRow.hidden = false;
  elements.saveDefaultsRow.hidden = false;
  updateSubmitState();
}

function clearFile() {
  state.file = null;
  elements.fileInput.value = "";
  elements.selectedFile.hidden = true;
  elements.dropzone.classList.remove("has-file");
  elements.consentRow.hidden = true;
  elements.saveDefaultsRow.hidden = true;
  elements.consentInput.checked = false;
  updateSubmitState();
}

async function loadConfig() {
  try {
    const response = await fetch("/api/config", { cache: "no-store" });
    if (response.status === 401) {
      showSignedOut("Your session has expired. Sign in again.");
      return;
    }
    state.config = await parseResponse(response);
    configureJobForm();
    elements.defaultsStatus.textContent = "Account defaults loaded.";
    elements.configState.innerHTML =
      '<span class="status-dot"></span>Review service ready';
    elements.configChips.textContent =
      `Maximum file size ${formatBytes(state.config.maxUploadBytes)} · Account defaults loaded`;
    updateSubmitState();
    restoreJobFromHash();
  } catch (error) {
    elements.configState.textContent = "Review service unavailable";
    setError(error.message || "Unable to load review settings.");
  }
}

function configureJobForm() {
  providerIds.forEach((id) => {
    const defaults = state.config.providers[id];
    const fields = providerInputs[id];
    fields.enabled.checked = defaults.enabled;
    fields.model.value = defaults.model;
    fields.apiUrl.value = defaults.apiUrl;
    fields.replicates.value = defaults.replicates;
    fields.replicates.max = state.config.limits.replicates;
    fields.concurrency.value = defaults.concurrency;
    fields.concurrency.max = state.config.limits.providerConcurrency;
    fields.apiKey.value = "";
    fields.apiKey.dataset.hasSavedKey = String(defaults.hasApiKey);
    fields.apiKey.placeholder = defaults.hasApiKey
      ? "Saved key — leave blank to keep"
      : poixeProviderIds.includes(id)
        ? "Required for direct access"
        : "Required when enabled";
    if (poixeProviderIds.includes(id)) {
      fields.usePoixe.checked = Boolean(defaults.usePoixe);
      fields.poixeApiKey.value = "";
      fields.poixeApiKey.dataset.hasSavedKey = String(defaults.hasPoixeApiKey);
      fields.poixeApiKey.placeholder = defaults.hasPoixeApiKey
        ? "Saved Poixe key — leave blank to keep"
        : "Required when relay is enabled";
      fields.poixeRouteHint.title = defaults.poixeApiUrl || "https://api.poixe.com";
      updatePoixeState(id);
    }
    updateProviderState(id);
  });
  globalConcurrency.value = state.config.globalConcurrency;
  globalConcurrency.max = state.config.limits.globalConcurrency;
  elements.metaReviewerEnabled.checked = state.config.metaReviewerEnabled;
}

function updateProviderState(id) {
  const fields = providerInputs[id];
  fields.card.classList.toggle("is-disabled", !fields.enabled.checked);
  updateSubmitState();
}

function updatePoixeState(id) {
  const fields = providerInputs[id];
  if (!fields.usePoixe) return;
  const usePoixe = fields.usePoixe.checked;
  fields.officialApiKeyField.hidden = usePoixe;
  fields.poixeApiKeyField.hidden = !usePoixe;
  fields.apiUrl.readOnly = usePoixe;
  fields.poixeRouteHint.hidden = !usePoixe;
  fields.card.classList.toggle("uses-poixe", usePoixe);
  updateSubmitState();
}

function profilePayload() {
  return {
    globalConcurrency: Number(globalConcurrency.value),
    metaReviewerEnabled: elements.metaReviewerEnabled.checked,
    providers: Object.fromEntries(
      providerIds.map((id) => {
        const fields = providerInputs[id];
        return [
          id,
          {
            enabled: fields.enabled.checked,
            model: fields.model.value.trim(),
            apiKey: fields.apiKey.value.trim(),
            apiUrl: fields.apiUrl.value.trim(),
            replicates: Number(fields.replicates.value),
            concurrency: Number(fields.concurrency.value),
            ...(fields.usePoixe
              ? {
                  usePoixe: fields.usePoixe.checked,
                  poixeApiKey: fields.poixeApiKey.value.trim(),
                }
              : {}),
          },
        ];
      })
    ),
  };
}

async function saveAccountDefaults() {
  if (!canSaveDefaults()) return;
  setError();
  const label = elements.saveDefaultsButton.querySelector("span");
  elements.saveDefaultsButton.disabled = true;
  label.textContent = "Saving…";
  elements.defaultsStatus.textContent = "Saving account defaults…";
  try {
    const response = await fetch("/api/profile", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-CSRF-Token": state.session.csrfToken,
      },
      body: JSON.stringify(profilePayload()),
    });
    if (response.status === 401) {
      showSignedOut("Your session has expired. Sign in again.");
      return;
    }
    state.config = await parseResponse(response);
    configureJobForm();
    elements.defaultsStatus.textContent = "Account defaults saved.";
  } catch (error) {
    elements.defaultsStatus.textContent = "Defaults were not saved.";
    setError(error.message || "Unable to save account defaults.");
  } finally {
    label.textContent = "Save account defaults";
    updateSubmitState();
  }
}

async function submitJob() {
  if (!canSubmit()) return;
  setError();
  elements.submitButton.disabled = true;
  elements.submitButton.querySelector("span").textContent = "Uploading…";
  const form = new FormData();
  form.append("pdf", state.file);
  form.append("acknowledge_upload", String(elements.consentInput.checked));
  form.append("save_defaults", String(elements.saveDefaultsInput.checked));
  form.append("global_concurrency", globalConcurrency.value);
  form.append("meta_reviewer_enabled", String(elements.metaReviewerEnabled.checked));
  const submittedKeys = {};
  const submittedPoixeKeys = {};
  providerIds.forEach((id) => {
    const fields = providerInputs[id];
    submittedKeys[id] = fields.apiKey.value.trim();
    submittedPoixeKeys[id] = fields.poixeApiKey?.value.trim() || "";
    form.append(`${id}_enabled`, String(fields.enabled.checked));
    form.append(`${id}_model`, fields.model.value.trim());
    form.append(`${id}_api_key`, submittedKeys[id]);
    form.append(`${id}_api_url`, fields.apiUrl.value.trim());
    form.append(`${id}_replicates`, fields.replicates.value);
    form.append(`${id}_concurrency`, fields.concurrency.value);
    if (fields.usePoixe) {
      form.append(`${id}_use_poixe`, String(fields.usePoixe.checked));
      form.append(`${id}_poixe_api_key`, submittedPoixeKeys[id]);
    }
  });
  try {
    const response = await fetch("/api/jobs", {
      method: "POST",
      headers: { "X-CSRF-Token": state.session.csrfToken },
      body: form,
    });
    if (response.status === 401) {
      showSignedOut("Your session has expired. Sign in again.");
      return;
    }
    const payload = await parseResponse(response);
    if (elements.saveDefaultsInput.checked) {
      providerIds.forEach((id) => {
        if (submittedKeys[id]) {
          providerInputs[id].apiKey.dataset.hasSavedKey = "true";
          providerInputs[id].apiKey.placeholder = "Saved key — leave blank to keep";
        }
        if (submittedPoixeKeys[id]) {
          providerInputs[id].poixeApiKey.dataset.hasSavedKey = "true";
          providerInputs[id].poixeApiKey.placeholder =
            "Saved Poixe key — leave blank to keep";
        }
      });
      elements.defaultsStatus.textContent = "Account defaults saved with this review.";
    }
    state.job = { id: payload.id, status: payload.status, reviews: [] };
    elements.jobFilename.textContent = state.file.name;
    elements.uploadView.hidden = true;
    elements.workspace.hidden = false;
    window.location.hash = `job-${payload.id}`;
    providerIds.forEach((id) => {
      providerInputs[id].apiKey.value = "";
      if (providerInputs[id].poixeApiKey) {
        providerInputs[id].poixeApiKey.value = "";
      }
    });
    await pollJob();
  } catch (error) {
    setError(error.message || "Unable to create the review job.");
    updateSubmitState();
  } finally {
    elements.submitButton.querySelector("span").textContent = "Start review";
  }
}

function stageRank(status) {
  return {
    queued: 1,
    preflight: 2,
    running: 3,
    meta_review: 4,
    complete: 4,
    complete_with_failures: 4,
    failed: 3,
  }[status] || 1;
}

// Adapted from HotCRP's scorechart1_s1 and default sv score palette.
// This review rubric uses lower numbers for stronger ratings, so the palette is reversed.
function hotcrpScoreIndex(value, scaleSize) {
  if (scaleSize <= 1) return 9;
  const bounded = Math.max(1, Math.min(scaleSize, Number(value)));
  return 9 - Math.round(((bounded - 1) * 8) / (scaleSize - 1));
}

function distributionText(distribution) {
  return distribution
    .map((item) => "score " + item.score + ": " + item.count)
    .join("; ");
}

function svgElement(name, attributes = {}) {
  const element = document.createElementNS("http://www.w3.org/2000/svg", name);
  Object.entries(attributes).forEach(([key, value]) => {
    element.setAttribute(key, value);
  });
  return element;
}

function renderScoreDistribution(field) {
  const counts = field.distribution.map((item) => item.count);
  const maximum = Math.max(0, ...counts);
  const maximumRows = 12;
  const compressed = maximum > maximumRows;
  const displayedCounts = counts.map((count) => {
    if (!compressed || count === 0) return count;
    return Math.max(1, Math.round((count * maximumRows) / maximum));
  });
  const blockSize = 3;
  const blockGap = 2;
  const blockFull = blockSize + blockGap;
  const chartRows = Math.max(3, ...displayedCounts);
  const width = blockFull * counts.length + blockGap + 1;
  const height = blockFull * chartRows + blockGap + 1;
  const label = "Score distribution: " + distributionText(field.distribution) +
    (compressed ? "; chart height normalized" : "");
  const figure = document.createElement("figure");
  figure.className = "scorechart";
  figure.title = label;
  const svg = svgElement("svg", {
    class: "scorechart-s1",
    width,
    height,
    viewBox: "0 0 " + width + " " + height,
    role: "img",
    "aria-label": label,
  });
  const title = svgElement("title");
  title.textContent = label;
  svg.append(title);
  svg.append(
    svgElement("path", {
      class: "scorechart-axis",
      d: "M0.5 " + (height - blockFull - 1) +
        "v" + (blockFull + 0.5) +
        "h" + (width - 1) +
        "v-" + (blockFull + 0.5),
    })
  );
  if (!counts[0]) {
    const low = svgElement("text", { x: blockGap, y: height - 2 });
    low.textContent = field.distribution[0]?.score ?? 1;
    svg.append(low);
  }
  if (!counts[counts.length - 1]) {
    const high = svgElement("text", {
      x: width - 1.75,
      y: height - 2,
      "text-anchor": "end",
    });
    high.textContent = field.distribution[counts.length - 1]?.score ?? counts.length;
    svg.append(high);
  }
  displayedCounts.forEach((count, scoreOffset) => {
    const scoreValue = scoreOffset + 1;
    const colorIndex = hotcrpScoreIndex(scoreValue, counts.length);
    const originalCount = counts[scoreOffset];
    const meaning = scoreMeaning(field.id, scoreValue);
    const group = svgElement("g", {
      "aria-label": field.label + " " + scoreValue + ": " + originalCount +
        (originalCount === 1 ? " review. " : " reviews. ") + meaning,
    });
    const groupTitle = svgElement("title");
    groupTitle.textContent = field.label + " " + scoreValue + ": " + meaning +
      " (" + originalCount + (originalCount === 1 ? " review)" : " reviews)");
    group.append(groupTitle);
    for (let row = 1; row <= count; row += 1) {
      group.append(
        svgElement("rect", {
          class: "sv sv" + colorIndex,
          x: blockFull * scoreOffset + blockGap,
          y: height - 1 - blockFull * row,
          width: blockSize + 1,
          height: blockSize + 1,
        })
      );
    }
    svg.append(group);
  });
  figure.append(svg);
  return figure;
}

function renderScoreMatrix(statistics) {
  elements.scoreMatrix.replaceChildren();
  const table = document.createElement("table");
  table.className = "score-matrix";
  const thead = document.createElement("thead");
  const header = document.createElement("tr");
  const headings = [
    "Score field",
    ...statistics.reviewers.map((item) => item.label),
    "Mean",
    "Distribution",
  ];
  headings.forEach((text, index) => {
    const cell = document.createElement("th");
    cell.scope = "col";
    cell.textContent = text;
    if (index === 0) cell.className = "score-field-column";
    header.append(cell);
  });
  thead.append(header);
  const tbody = document.createElement("tbody");
  statistics.fields.forEach((field) => {
    const row = document.createElement("tr");
    const label = document.createElement("th");
    label.scope = "row";
    label.textContent = field.label;
    row.append(label);
    statistics.reviewers.forEach((reviewer) => {
      const cell = document.createElement("td");
      const value = reviewer.scores[field.id];
      if (value !== undefined) {
        const score = document.createElement("span");
        const colorIndex = hotcrpScoreIndex(value, field.distribution.length);
        score.className = "score-value sv sv" + colorIndex;
        score.textContent = value;
        attachScoreTooltip(
          score,
          field.label + " " + value + ": " + scoreMeaning(field.id, value)
        );
        cell.append(score);
      } else {
        cell.textContent = "—";
        cell.className = "score-missing";
      }
      row.append(cell);
    });
    const average = document.createElement("td");
    average.className = "score-average";
    if (field.average === null || field.average === undefined) {
      average.textContent = "—";
    } else {
      const mean = document.createElement("span");
      const colorIndex = hotcrpScoreIndex(
        Math.round(field.average),
        field.distribution.length
      );
      mean.className = "score-mean sv sv" + colorIndex;
      mean.textContent = Number(field.average).toFixed(2).replace(/\.00$/, "");
      attachScoreTooltip(
        mean,
        field.label + " mean: " + field.average + ". Lower scores are better."
      );
      average.append(mean);
    }
    row.append(average);
    const distribution = document.createElement("td");
    distribution.className = "score-distribution";
    distribution.append(renderScoreDistribution(field));
    row.append(distribution);
    tbody.append(row);
  });
  table.append(thead, tbody);
  elements.scoreMatrix.append(table);
}

function appendMetaSection(container, headingText, value) {
  if (!value || (Array.isArray(value) && !value.length)) return;
  const section = document.createElement("section");
  const heading = document.createElement("h3");
  heading.textContent = headingText;
  section.append(heading);
  if (Array.isArray(value)) {
    const list = document.createElement("ul");
    value.forEach((text) => {
      const item = document.createElement("li");
      item.textContent = text;
      list.append(item);
    });
    section.append(list);
  } else {
    const paragraph = document.createElement("p");
    paragraph.textContent = value;
    section.append(paragraph);
  }
  container.append(section);
}

function renderMetaReview(metaReview) {
  const statistics = metaReview?.statistics;
  elements.metaReviewPanel.hidden = !statistics;
  if (!statistics) return;
  renderScoreMatrix(statistics);
  const statusMessages = {
    pending: "Score aggregation will run after the individual reviews finish.",
    running: "DeepSeek is synthesizing the reviews.",
    complete: "DeepSeek Meta review complete" +
      (metaReview.model ? " · " + metaReview.model : "") + ".",
    failed: "Scores were aggregated locally, but the DeepSeek Meta review failed.",
    no_reviews: "No schema-valid reviews were available to aggregate.",
    statistics_only: "Scores were aggregated locally. DeepSeek Meta reviewer was not enabled.",
  };
  elements.metaReviewStatus.textContent =
    statusMessages[metaReview.status] || "Reviewer scores aggregated locally.";
  elements.downloadMetaReviewButton.href = metaReview.textUrl || "#";
  elements.downloadMetaReviewButton.hidden = !metaReview.textUrl;
  elements.metaReviewError.textContent = metaReview.error || "";
  elements.metaReviewError.hidden = !metaReview.error;
  elements.metaSummary.replaceChildren();
  const summary = metaReview.summary;
  elements.metaSummary.hidden = !summary;
  if (summary) {
    const title = document.createElement("h2");
    title.textContent = "Meta review";
    elements.metaSummary.append(title);
    appendMetaSection(elements.metaSummary, "Overall summary", summary.summary);
    appendMetaSection(elements.metaSummary, "Consensus", summary.consensus);
    appendMetaSection(
      elements.metaSummary,
      "Reviewer disagreements",
      summary.disagreements
    );
    appendMetaSection(elements.metaSummary, "Recommendation", summary.recommendation);
    appendMetaSection(elements.metaSummary, "Confidence", summary.confidence);
  }
}

function updateProgress(job) {
  const rank = stageRank(job.status);
  const terminal = ["complete", "complete_with_failures", "failed"].includes(job.status);
  elements.progressList.querySelectorAll("li").forEach((item, index) => {
    item.classList.toggle("done", index + 1 < rank || job.status === "complete");
    item.classList.toggle("active", index + 1 === rank && !terminal);
    item.classList.toggle(
      "failed",
      (job.status === "failed" && index + 1 === rank) ||
      (job.status === "complete_with_failures" && index === 3)
    );
    const marker = item.querySelector(":scope > span");
    marker.textContent = item.classList.contains("done") ? "✓" : String(index + 1);
  });
  if (job.status === "complete") {
    const last = elements.progressList.querySelector('[data-stage="complete"]');
    last.classList.add("done");
    last.querySelector(":scope > span").textContent = "✓";
  }
}

function updateSummary(job) {
  elements.jobSummary.replaceChildren();
  if (!job.summary) return;
  const entries = [
    ["Planned", job.summary.planned],
    ["Valid", job.summary.valid],
    ["Failed", job.summary.not_valid],
  ];
  entries.forEach(([label, value]) => {
    if (value === undefined) return;
    const item = document.createElement("div");
    const strong = document.createElement("strong");
    const small = document.createElement("small");
    strong.textContent = value;
    small.textContent = label;
    item.append(strong, small);
    elements.jobSummary.append(item);
  });
}

function friendlyReviewName(name, index) {
  const provider = name.split("-")[0];
  const match = name.match(/review-(\d+)\.txt$/);
  const number = match ? Number(match[1]) : index + 1;
  const providerNames = {
    deepseek: "DeepSeek",
    gemini: "Gemini",
    openai: "GPT",
    claude: "Claude",
    glm: "GLM",
  };
  return `${providerNames[provider] || provider} · Review ${number}`;
}

function updateReviewTabs(reviews) {
  const knownUrls = new Set(
    [...elements.reviewTabs.children].map((item) => item.dataset.url)
  );
  reviews.forEach((review, index) => {
    if (knownUrls.has(review.url)) return;
    const button = document.createElement("button");
    button.type = "button";
    button.dataset.url = review.url;
    button.textContent = friendlyReviewName(review.name, index);
    button.addEventListener("click", () => loadReview(review.url));
    elements.reviewTabs.append(button);
  });
}

async function loadReview(url) {
  state.selectedReviewUrl = url;
  elements.reviewTabs.querySelectorAll("button").forEach((button) => {
    button.classList.toggle("active", button.dataset.url === url);
  });
  elements.reviewDocument.innerHTML =
    '<div class="document-loading">Loading review text…</div>';
  try {
    const response = await fetch(url, { cache: "no-store" });
    if (response.status === 401) {
      showSignedOut("Your session has expired. Sign in again.");
      return;
    }
    if (!response.ok) throw new Error("Unable to load the review text.");
    renderReview(await response.text());
  } catch (error) {
    elements.reviewDocument.textContent = error.message;
  }
}

function renderReview(content) {
  elements.reviewDocument.replaceChildren();
  const sections = content
    .split(/^==\*==\s*/m)
    .map((chunk) => chunk.trim())
    .filter(Boolean);
  sections.forEach((section, index) => {
    const lines = section.split(/\r?\n/);
    const title = lines.shift().trim();
    const instructionLines = [];
    const answerLines = [];
    lines.forEach((line) => {
      if (line.startsWith("==-==")) {
        instructionLines.push(line.replace(/^==-==\s?/, ""));
      } else {
        answerLines.push(line);
      }
    });
    const card = document.createElement("section");
    card.className = "review-section";
    const label = document.createElement("div");
    label.className = "review-field-label";
    const number = document.createElement("span");
    number.className = "section-number";
    number.textContent = `${index + 1}.`;
    const heading = document.createElement("h3");
    heading.textContent = title;
    label.append(number, heading);
    const answer = document.createElement("div");
    answer.className = "section-answer";
    renderAnswer(answer, answerLines.join("\n").trim());
    card.append(label, answer);
    const instructions = instructionLines.join("\n").trim();
    if (instructions) {
      const details = document.createElement("details");
      const summary = document.createElement("summary");
      const pre = document.createElement("pre");
      summary.textContent = "Review guidance and choices";
      pre.textContent = instructions;
      details.append(summary, pre);
      card.append(details);
    }
    elements.reviewDocument.append(card);
  });
  if (!sections.length) {
    const raw = document.createElement("pre");
    raw.className = "raw-review";
    raw.textContent = content;
    elements.reviewDocument.append(raw);
  }
}

function renderAnswer(container, text) {
  if (!text) {
    const empty = document.createElement("p");
    empty.className = "empty-answer";
    empty.textContent = "No response";
    container.append(empty);
    return;
  }
  const lines = text.split(/\r?\n/);
  let list = null;
  lines.forEach((line) => {
    if (line.startsWith("- ")) {
      if (!list) {
        list = document.createElement("ul");
        container.append(list);
      }
      const item = document.createElement("li");
      item.textContent = line.slice(2);
      list.append(item);
      return;
    }
    list = null;
    if (!line.trim()) return;
    const paragraph = document.createElement("p");
    paragraph.textContent = line;
    if (/^\d+$/.test(line.trim())) paragraph.className = "choice-answer";
    container.append(paragraph);
  });
}

function renderJob(job) {
  state.job = job;
  elements.jobFilename.textContent = job.filename;
  elements.reviewStatus.textContent = job.message;
  elements.reviewHeading.textContent = job.reviews.length
    ? "Review results"
    : "Review in progress";
  updateProgress(job);
  updateSummary(job);
  renderMetaReview(job.metaReview);
  elements.jobError.hidden = !job.error;
  elements.jobErrorText.textContent = job.error || "";

  if (job.reviews.length) {
    elements.loadingState.hidden = true;
    elements.reviewBrowser.hidden = false;
    elements.reviewCount.hidden = false;
    elements.reviewCount.textContent = `${job.reviews.length} ${job.reviews.length === 1 ? "review" : "reviews"}`;
    elements.downloadReviewsButton.href = job.reviewsDownloadUrl;
    elements.downloadReviewsButton.hidden = !job.reviewsDownloadUrl;
    updateReviewTabs(job.reviews);
    const available = job.reviews.some(
      (review) => review.url === state.selectedReviewUrl
    );
    if (!available) loadReview(job.reviews[0].url);
  } else {
    elements.reviewCount.hidden = true;
    elements.downloadReviewsButton.hidden = true;
    elements.loadingState.hidden = job.status === "failed";
  }
}

async function pollJob() {
  if (!state.job || !state.session) return;
  clearTimeout(state.pollTimer);
  try {
    const response = await fetch(`/api/jobs/${state.job.id}`, { cache: "no-store" });
    if (response.status === 401) {
      showSignedOut("Your session has expired. Sign in again.");
      return;
    }
    const payload = await response.json();
    if (!response.ok) {
      if (response.status === 404) {
        resetWorkspace();
        setError("This review job is not available for the current account.");
        return;
      }
      throw new Error(payload.error || "Unable to read the job status.");
    }
    renderJob(payload);
    if (!["complete", "complete_with_failures", "failed"].includes(payload.status)) {
      state.pollTimer = setTimeout(pollJob, 1800);
    }
  } catch (error) {
    elements.reviewStatus.textContent = error.message || "Status update failed; retrying.";
    state.pollTimer = setTimeout(pollJob, 3500);
  }
}

function restoreJobFromHash() {
  if (state.job || !state.session) return;
  const match = window.location.hash.match(/^#job-([0-9a-f]{32})$/);
  if (!match) return;
  state.job = { id: match[1], status: "queued", reviews: [] };
  elements.uploadView.hidden = true;
  elements.workspace.hidden = false;
  pollJob();
}

function resetWorkspace() {
  clearTimeout(state.pollTimer);
  state.job = null;
  state.selectedReviewUrl = null;
  elements.reviewTabs.replaceChildren();
  elements.reviewDocument.replaceChildren();
  elements.reviewBrowser.hidden = true;
  elements.downloadReviewsButton.hidden = true;
  elements.metaReviewPanel.hidden = true;
  elements.scoreMatrix.replaceChildren();
  elements.metaSummary.replaceChildren();
  elements.loadingState.hidden = false;
  elements.jobError.hidden = true;
  elements.workspace.hidden = true;
  elements.uploadView.hidden = false;
  clearFile();
  window.location.hash = "";
}

elements.showLoginButton.addEventListener("click", () => setAuthMode("login"));
elements.showRegisterButton.addEventListener("click", () => setAuthMode("register"));
elements.loginForm.addEventListener("submit", (event) => {
  event.preventDefault();
  submitAccountForm("login");
});
elements.registerForm.addEventListener("submit", (event) => {
  event.preventDefault();
  submitAccountForm("register");
});
elements.logoutButton.addEventListener("click", logout);
elements.browseButton.addEventListener("click", (event) => {
  event.stopPropagation();
  elements.fileInput.click();
});
elements.dropzone.addEventListener("click", () => elements.fileInput.click());
elements.dropzone.addEventListener("keydown", (event) => {
  if (event.key === "Enter" || event.key === " ") {
    event.preventDefault();
    elements.fileInput.click();
  }
});
elements.fileInput.addEventListener("change", () => {
  selectFile(elements.fileInput.files[0]);
});
elements.removeFile.addEventListener("click", clearFile);
elements.consentInput.addEventListener("change", updateSubmitState);
elements.saveDefaultsButton.addEventListener("click", saveAccountDefaults);
elements.submitButton.addEventListener("click", submitJob);
elements.newReviewButton.addEventListener("click", resetWorkspace);
providerIds.forEach((id) => {
  const fields = providerInputs[id];
  fields.enabled.addEventListener("change", () => updateProviderState(id));
  if (fields.usePoixe) {
    fields.usePoixe.addEventListener("change", () => {
      updatePoixeState(id);
      markDefaultsChanged();
    });
  }
  Object.values(fields).forEach((element) => {
    if (element instanceof HTMLInputElement && element !== fields.usePoixe) {
      element.addEventListener("input", markDefaultsChanged);
    }
  });
});
globalConcurrency.addEventListener("input", markDefaultsChanged);
elements.metaReviewerEnabled.addEventListener("change", markDefaultsChanged);

["dragenter", "dragover"].forEach((name) => {
  elements.dropzone.addEventListener(name, (event) => {
    event.preventDefault();
    elements.dropzone.classList.add("is-dragging");
  });
});
["dragleave", "drop"].forEach((name) => {
  elements.dropzone.addEventListener(name, (event) => {
    event.preventDefault();
    elements.dropzone.classList.remove("is-dragging");
  });
});
elements.dropzone.addEventListener("drop", (event) => {
  selectFile(event.dataTransfer.files[0]);
});
window.addEventListener("resize", () => hideScoreTooltip());
window.addEventListener("scroll", () => hideScoreTooltip(), true);

loadSession();
