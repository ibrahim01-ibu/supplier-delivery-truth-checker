/**
 * Client-Side Voice Receiving & Accountability Controller.
 * Fully supports continuous Web Speech recognition in Tamil (ta-IN) & English (en-IN),
 * spoken text-to-speech feedback, state visualization, and zero-typing receiving.
 */

// State variables
let currentSessionId = null;
let currentLanguage = "en-IN";
let isRecognitionActive = false;
let speechRecognition = null;
let currentGRNId = null;

// ASR & Audio Pipeline State
let activeAsrEngine = "web_speech"; // "sarvam" or "web_speech"
let sarvamConfigured = false;
let isSystemSpeaking = false;
let mediaStream = null;
let audioContext = null;
let analyserNode = null;
let vadTimerId = null;
let mediaRecorder = null;
let recordedChunks = [];
let isRecordingUtterance = false;
let speechStartedAt = 0;
let lastSpeechAt = 0;
let sequenceCounter = 0;
const audioUploadQueue = [];
let isUploadingAudio = false;
let vadPaused = false;
let isSessionCompleted = false;
let activeUploadController = null;

// Noisy Hall Mode: when ON, ambient VAD auto-capture is disabled and the mic is
// strictly push-to-talk (press/hold or tap to start, release/tap to send).
let noisyHallMode = localStorage.getItem("sdtc_noisy_hall_ptt") === "true";
let _pttPointerDown = false;
let _pttPressStart = 0;
let _pttLastPointerActionAt = 0;
function _handsFreeVadActive() { return continuousVadEnabled && !noisyHallMode; }

// ----------------- Read-Only Voice Diagnostic Logger -----------------
const VOICE_DIAG_MAX_ENTRIES = 400;
const _voiceDiagEntries = [];
let _lastRmsDiagAt = 0;

function _diagLog(event, data = {}) {
  const entry = { ts: new Date().toISOString(), event, ...data };
  _voiceDiagEntries.push(entry);
  if (_voiceDiagEntries.length > VOICE_DIAG_MAX_ENTRIES) {
    _voiceDiagEntries.shift();
  }
  if (typeof console !== "undefined" && console.debug) {
    console.debug(`[voiceDiag] ${event}`, data);
  }
}

const _voiceTurnTelemetry = [];
let _audioAbortController = null;
let _copilotConfirmInFlight = false;

function _recordVoiceTurnTelemetry(entry) {
  if (!entry || typeof entry !== "object") return;
  if (entry.tts_ttfb_ms != null && _voiceTurnTelemetry.length > 0 && _voiceTurnTelemetry[_voiceTurnTelemetry.length - 1].tts_ttfb_ms == null) {
    _voiceTurnTelemetry[_voiceTurnTelemetry.length - 1].tts_ttfb_ms = entry.tts_ttfb_ms;
    return;
  }
  _voiceTurnTelemetry.push({ ts: new Date().toISOString(), ...entry });
  if (_voiceTurnTelemetry.length > 20) {
    _voiceTurnTelemetry.shift();
  }
}

function _percentile(sortedNums, p) {
  if (!sortedNums.length) return 0;
  const idx = Math.min(sortedNums.length - 1, Math.max(0, Math.ceil((p / 100) * sortedNums.length) - 1));
  return Math.round(sortedNums[idx]);
}

window.__voiceDiag = {
  get entries() {
    return _voiceDiagEntries.slice();
  },
  get turns() {
    return _voiceTurnTelemetry.slice();
  },
  summary() {
    const totals = _voiceTurnTelemetry
      .map((t) => Number(t.e2e_ms || t.total_ms || 0))
      .filter((n) => Number.isFinite(n) && n > 0)
      .sort((a, b) => a - b);
    return {
      count: _voiceTurnTelemetry.length,
      p50_ms: _percentile(totals, 50),
      p95_ms: _percentile(totals, 95),
      last_turn: _voiceTurnTelemetry.length ? _voiceTurnTelemetry[_voiceTurnTelemetry.length - 1] : null,
    };
  },
  clear() {
    _voiceDiagEntries.length = 0;
    _voiceTurnTelemetry.length = 0;
    _lastRmsDiagAt = 0;
  },
  exportJSON() {
    return JSON.stringify(_voiceDiagEntries, null, 2);
  },
  exportText() {
    return _voiceDiagEntries
      .map((e) => {
        const { ts, event, ...rest } = e;
        return `[${ts}] ${event} ${JSON.stringify(rest)}`;
      })
      .join("\n");
  },
  download(format = "json") {
    const isJson = format !== "text";
    const content = isJson ? this.exportJSON() : this.exportText();
    const blob = new Blob([content], { type: isJson ? "application/json" : "text/plain" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `voice-diag-${Date.now()}.${isJson ? "json" : "txt"}`;
    a.click();
    URL.revokeObjectURL(url);
  },
};

// ----------------- Mentor Telemetry Drawer (under-the-hood trace) -----------------
let _traceOpen = false;
let _traceLastTurn = null;
let _traceDbLabel = "Neon Postgres";
let _traceDbProbed = false;

function _traceFinish() {
  if (_traceOpen) _traceRender();
}

function _traceSetOpen(open) {
  _traceOpen = Boolean(open);
  const drawer = document.getElementById("trace-drawer");
  const btn = document.getElementById("btn-trace-toggle");
  if (drawer) drawer.classList.toggle("hidden", !_traceOpen);
  if (btn) {
    btn.classList.toggle("is-on", _traceOpen);
    btn.setAttribute("aria-pressed", String(_traceOpen));
  }
  if (_traceOpen) {
    _traceProbeDb();
    _traceRender();
  }
}

function _traceToggle() { _traceSetOpen(!_traceOpen); }

function _traceSetText(id, value) {
  const el = document.getElementById(id);
  if (el) el.textContent = value;
}

function _traceRender() {
  const last = _traceLastTurn || {};
  const summary = (window.__voiceDiag && typeof window.__voiceDiag.summary === "function")
    ? window.__voiceDiag.summary()
    : { p50_ms: 0, count: 0 };
  const lastMs = Number(last.latency_ms || 0);
  const p50 = Number(summary.p50_ms || 0);

  _traceSetText("trace-asr", last.asr_tier || "—");
  _traceSetText("trace-nlu", last.nlu_path || "—");
  _traceSetText("trace-lang", last.lang_mode || "—");
  _traceSetText("trace-draftgen", String(last.draft_generation ?? 0));
  _traceSetText("trace-turn", last.turn_id ? String(last.turn_id).slice(0, 12) : "—");
  _traceSetText("trace-latency", `${lastMs > 0 ? Math.round(lastMs) + " ms" : "—"} / ${p50 > 0 ? Math.round(p50) + " ms" : "—"}`);
  _traceSetText("trace-db", _traceDbLabel);
  _traceSetText("trace-math", "Python Deterministic (0 LLM)");
  _traceSetText(
    "trace-drawer-sub",
    summary.count > 0
      ? `${summary.count} turn${summary.count === 1 ? "" : "s"} · p95 ${Math.round(summary.p95_ms || 0)} ms`
      : "No turn yet — speak or type a command."
  );
}

function _traceNormalizeNluPath(data) {
  if (data && data.nlu_path) return data.nlu_path;
  const raw = String((data && data.timing_ms && data.timing_ms.path) || "").toLowerCase();
  return (raw.includes("groq") || raw.includes("llm")) ? "tier2_llm_fallback" : "deterministic";
}

function _traceUpdateFromTurn(data, turnId) {
  if (!data || typeof data !== "object") return;
  const telemetry = data.telemetry || {};
  const timing = data.timing_ms || {};
  _traceLastTurn = {
    asr_tier: data.asr_tier || data.asr_provider_used || telemetry.asr_provider_used || "text",
    nlu_path: _traceNormalizeNluPath(data),
    lang_mode: data.lang_mode || "—",
    draft_generation: data.draft_generation ?? 0,
    turn_id: data.turn_id || turnId || "",
    latency_ms: Number(telemetry.total_ms ?? timing.total_ms ?? 0),
  };
  _traceFinish();
}

async function _traceProbeDb() {
  if (_traceDbProbed) return;
  _traceDbProbed = true;
  try {
    const res = await fetch("/health", { cache: "no-store" });
    if (!res.ok) return;
    const health = await res.json();
    _traceDbLabel = health && health.db === "postgres" ? "Neon Postgres" : "SQLite (local)";
    _traceFinish();
  } catch (_e) {
    // Keep the Neon Postgres default label.
  }
}

let _traceTapCount = 0;
let _traceTapTimer = null;

function initTraceDrawer() {
  document.getElementById("btn-trace-toggle")?.addEventListener("click", _traceToggle);
  document.getElementById("btn-trace-close")?.addEventListener("click", () => _traceSetOpen(false));

  // Discreet shortcut: triple-tap the app header title toggles the drawer.
  document.querySelector(".top-bar-title")?.addEventListener("click", () => {
    _traceTapCount += 1;
    clearTimeout(_traceTapTimer);
    _traceTapTimer = setTimeout(() => { _traceTapCount = 0; }, 900);
    if (_traceTapCount >= 3) {
      _traceTapCount = 0;
      _traceToggle();
    }
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && _traceOpen) _traceSetOpen(false);
  });
}

// DOM Elements
const micBtn = document.getElementById("mic-btn");
const micStatusDot = document.getElementById("mic-status-dot");
const micStatusLabel = document.getElementById("mic-status-label");
const liveTranscriptEl = document.getElementById("live-transcript");
const promptMainEl = document.getElementById("prompt-main");
const promptSubEl = document.getElementById("prompt-sub");
const sessionBadgeEl = document.getElementById("session-badge");
const langSelectEl = document.getElementById("lang-select");

const emptyStateEl = document.getElementById("empty-state");
const orderDetailsEl = document.getElementById("order-details-container");
const metaSupplierEl = document.getElementById("meta-supplier");
const metaPOEl = document.getElementById("meta-po");
const metaProgressEl = document.getElementById("meta-progress");
const itemsTableBodyEl = document.getElementById("items-table-body");
const stepIndicatorEl = document.getElementById("step-indicator");

const metricAcceptedEl = document.getElementById("metric-accepted-val");
const metricDamagedEl = document.getElementById("metric-damaged-cost");
const metricShortageEl = document.getElementById("metric-shortage-cost");
const debitAmountEl = document.getElementById("debit-amount");
const debitReasonEl = document.getElementById("debit-reason");
const debitNoteBoxEl = document.getElementById("debit-note-box");
const reconciliationBadgeEl = document.getElementById("reconciliation-badge");
const voiceHudCardEl = document.getElementById("voice-hud-card");
const btnStartSession = document.getElementById("btn-start-session");
const btnViewGRN = document.getElementById("btn-view-grn");
const asrEngineBadgeEl = document.getElementById("asr-engine-badge");
const btnToggleText = document.getElementById("btn-toggle-text");
const textFallbackRowEl = document.getElementById("text-fallback-row");
const fallbackTextInputEl = document.getElementById("fallback-text-input");

function setVoiceState(stateKey, labelText) {
  if (voiceHudCardEl) {
    voiceHudCardEl.setAttribute("data-voice-state", stateKey);
  }
  document.querySelectorAll(".state-chip").forEach((chip) => {
    chip.classList.toggle("is-active", chip.getAttribute("data-state-chip") === stateKey);
  });
  const dotClassMap = {
    ready: "dot dot-idle",
    listening: "dot dot-listening",
    processing: "dot dot-speaking",
    clarification: "dot dot-clarification",
    verification: "dot dot-listening",
    completed: "dot dot-completed",
  };
  if (micStatusDot) micStatusDot.className = dotClassMap[stateKey] || "dot dot-idle";
  if (labelText && micStatusLabel) {
    micStatusLabel.textContent = labelText;
  }

  // Sync reusable global mic state
  const globalMap = {
    ready: isRecognitionActive ? "paused" : "idle",
    listening: "listening",
    processing: isSystemSpeaking ? "speaking" : "processing",
    clarification: "paused",
    verification: "listening",
    completed: "idle",
  };
  const globalLabelMap = {
    idle: "Idle",
    listening: "Listening",
    processing: "Processing",
    speaking: "Speaking",
    error: "Error",
    paused: "Paused",
  };
  const gState = globalMap[stateKey] || "idle";
  setGlobalMicState(gState, labelText && gState === "paused" ? labelText : globalLabelMap[gState]);
}

// ----------------- Global Voice State, Feedback & GRN Download -----------------

let currentPageName = "home";
const pageHistoryStack = ["home"];
let globalCommandModeActive = false;
let lastSpokenText = "";
let _lastFeedbackSpoken = "";
let _lastFeedbackAt = 0;

const GLOBAL_MIC_HINTS = {
  idle: "Tap to speak",
  listening: "Listening for a command",
  processing: "Understanding your request",
  speaking: "Speaking response",
  paused: "Microphone paused",
  error: "Microphone or voice error",
};

function setGlobalMicState(state, label) {
  const pill = document.getElementById("global-mic-btn");
  const labelEl = document.getElementById("global-mic-state-label");
  const hint = GLOBAL_MIC_HINTS[state] || GLOBAL_MIC_HINTS.idle;
  if (pill) {
    pill.setAttribute("data-global-state", state);
    pill.setAttribute("title", hint);
    pill.setAttribute("aria-label", `Global voice control: ${hint}`);
  }
  if (labelEl && label) labelEl.textContent = label;
}

function showGlobalVoiceBanner(tag, message) {
  const banner = document.getElementById("global-voice-banner");
  const tagEl = document.getElementById("global-voice-tag");
  const msgEl = document.getElementById("global-voice-msg");
  if (!banner || !msgEl) return;
  if (tagEl) tagEl.textContent = tag;
  msgEl.textContent = message;
  banner.classList.remove("hidden");
}

function speakFeedbackOnce(text) {
  if (!text) return;
  const now = Date.now();
  if (text === _lastFeedbackSpoken && now - _lastFeedbackAt < 1500) return;
  if (isSystemSpeaking || (window.speechSynthesis && window.speechSynthesis.speaking)) return;
  _lastFeedbackSpoken = text;
  _lastFeedbackAt = now;
  speakSystemPrompt(text);
}

async function downloadGRNReport(grnId, grnNumber) {
  if (!grnId) {
    showGlobalVoiceBanner("Report unavailable", "No GRN report is selected or available.");
    speakFeedbackOnce("Sorry, no GRN report is available to download.");
    return false;
  }
  try {
    const res = await fetch(`/api/grns/${encodeURIComponent(grnId)}/html?download=1`);
    if (!res.ok) {
      showGlobalVoiceBanner("Report unavailable", "Could not find the requested GRN report.");
      speakFeedbackOnce("Sorry, the requested GRN report is unavailable.");
      return false;
    }
    const html = await res.text();
    const fname = `${grnNumber || grnId}.html`;
    const blob = new Blob([html], { type: "text/html;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = fname;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
    showGlobalVoiceBanner("Download initiated", `Downloading ${fname}`);
    speakFeedbackOnce(`Your GRN ${grnNumber || ""} is ready. Downloading now.`.trim());
    return true;
  } catch (err) {
    setGlobalMicState("error", "Error");
    showGlobalVoiceBanner("Error", "Failed to download GRN report.");
    return false;
  }
}

async function executeGlobalCommandResponse(data) {
  const cmd = data?.command || {};
  const intent = cmd.intent;
  const transcript = data?.transcript || "";
  if (transcript) {
    liveTranscriptEl.textContent = `"${transcript}"`;
  }
  updateLatencyPill(data?.timing_ms);
  if (cmd.ui_action) {
    handleVoiceUiAction(cmd.ui_action);
    showGlobalVoiceBanner("Voice Action", cmd.response_text || "Action triggered");
    speakFeedbackOnce(cmd.response_text || "Done");
    return;
  }
  _diagLog("global_command_executed", {
    semanticIntent: cmd.semantic_intent || intent,
    confidence: cmd.confidence ?? null,
    method: cmd.classification_method || null,
    status: cmd.status || null,
    normalizedTranscript: cmd.normalized_transcript || null,
    timings: data?.timings || null,
  });

  if (intent === "empty") {
    setGlobalMicState(isRecognitionActive ? "listening" : "idle", isRecognitionActive ? "Listening" : "Idle");
    return;
  }

  if (intent === "navigate" && cmd.page) {
    navigateTo(cmd.page);
    showGlobalVoiceBanner("Navigation", cmd.response_text);
    speakFeedbackOnce(cmd.response_text);
    return;
  }

  if (intent === "go_back") {
    if (pageHistoryStack.length > 1) {
      pageHistoryStack.pop();
      const prev = pageHistoryStack[pageHistoryStack.length - 1];
      navigateTo(prev, false);
    }
    showGlobalVoiceBanner("Navigation", cmd.response_text);
    speakFeedbackOnce(cmd.response_text);
    return;
  }

  if (intent === "start_receiving") {
    navigateTo("receive");
    showGlobalVoiceBanner("Receiving", cmd.response_text);
    await startReceivingSession();
    return;
  }

  if (intent === "open_create_po" || intent === "open_create_invoice" || intent === "open_create_supplier") {
    showGlobalVoiceBanner("Voice Form", cmd.response_text);
    await startFormVoiceWorkflow(cmd.workflow_type, true);
    return;
  }

  if (intent === "open_grn" || intent === "print_grn") {
    if (cmd.status === "ok" && cmd.grn_id) {
      currentGRNId = cmd.grn_id;
      window.viewSpecificGRN(cmd.grn_id);
      showGlobalVoiceBanner("GRN Report", cmd.response_text);
      speakFeedbackOnce(cmd.response_text);
      if (intent === "print_grn") {
        setTimeout(() => { try { reportIframe.contentWindow.print(); } catch (e) {} }, 400);
      }
    } else {
      showGlobalVoiceBanner("Report unavailable", cmd.response_text);
      speakFeedbackOnce(cmd.response_text);
    }
    return;
  }

  if (intent === "download_grn") {
    if (cmd.status === "ok" && cmd.grn_id) {
      currentGRNId = cmd.grn_id;
      await downloadGRNReport(cmd.grn_id, cmd.grn_number);
    } else {
      showGlobalVoiceBanner(cmd.status === "ambiguous" ? "Clarify GRN" : "Report unavailable", cmd.response_text);
      speakFeedbackOnce(cmd.response_text);
    }
    return;
  }

  if (intent === "set_theme" && cmd.theme) {
    applyTheme(cmd.theme);
    showGlobalVoiceBanner("Theme", cmd.response_text);
    speakFeedbackOnce(cmd.response_text);
    return;
  }

  if (intent === "set_language" && cmd.language) {
    currentLanguage = cmd.language;
    if (langSelectEl) langSelectEl.value = cmd.language;
    if (speechRecognition) speechRecognition.lang = cmd.language;
    showGlobalVoiceBanner("Language", cmd.response_text);
    speakFeedbackOnce(cmd.response_text);
    return;
  }

  if (intent === "stop_listening") {
    globalCommandModeActive = false;
    if (isRecognitionActive) toggleSpeechRecognition();
    setGlobalMicState("paused", "Paused");
    showGlobalVoiceBanner("Paused", cmd.response_text);
    speakFeedbackOnce(cmd.response_text);
    return;
  }

  if (intent === "start_listening") {
    activateGlobalListening();
    return;
  }

  if (intent === "repeat") {
    const toSpeak = lastSpokenText || "Nothing to repeat yet.";
    showGlobalVoiceBanner("Repeat", toSpeak);
    speakFeedbackOnce(toSpeak);
    return;
  }

  if (intent === "help") {
    showGlobalVoiceBanner("Voice Help", cmd.response_text);
    speakFeedbackOnce(cmd.response_text);
    return;
  }

  if (intent === "cancel") {
    document.getElementById("global-voice-banner")?.classList.add("hidden");
    showGlobalVoiceBanner("Cancelled", cmd.response_text);
    return;
  }

  showGlobalVoiceBanner("Clarify", cmd.response_text || "Please repeat your command.");
  speakFeedbackOnce(cmd.response_text || "Sorry, please say Help for available commands.");
}

function activateGlobalListening() {
  if (!currentSessionId || isSessionCompleted) {
    if (isSessionCompleted) {
      currentSessionId = null;
      isSessionCompleted = false;
    }
    globalCommandModeActive = true;
  }
  if (!isRecognitionActive) {
    toggleSpeechRecognition();
  }
}

// ----------------- Voice-Controlled Form Workflows (Supplier, PO, Invoice) -----------------

let activeFormWorkflowId = null;
let activeFormWorkflowType = null;

function _getFormVoiceElements(workflowType) {
  if (workflowType === "po") {
    return {
      modal: document.getElementById("modal-po"),
      promptEl: document.getElementById("po-voice-prompt"),
      heardEl: document.getElementById("po-voice-heard"),
      formEl: document.getElementById("form-create-po"),
    };
  }
  if (workflowType === "invoice") {
    return {
      modal: document.getElementById("modal-invoice"),
      promptEl: document.getElementById("inv-voice-prompt"),
      heardEl: document.getElementById("inv-voice-heard"),
      formEl: document.getElementById("form-create-invoice"),
    };
  }
  return {
    modal: document.getElementById("modal-supplier"),
    promptEl: document.getElementById("supp-voice-prompt"),
    heardEl: document.getElementById("supp-voice-heard"),
    formEl: document.getElementById("form-create-supplier"),
  };
}

function _renderFormItemRows(containerEl, items, qtyField, pricePlaceholder) {
  if (!containerEl || !Array.isArray(items) || items.length === 0) return;
  containerEl.innerHTML = "";
  items.forEach((it) => {
    const div = document.createElement("div");
    div.className = "po-item-row";
    div.innerHTML = `
      <input type="text" placeholder="Item Name" class="item-name-input" required />
      <input type="number" placeholder="Qty" class="item-qty-input" min="1" step="any" required />
      <select class="item-unit-input">
        <option value="bag">bag / மூட்டை</option>
        <option value="kg">kg / கிலோ</option>
        <option value="box">box / பெட்டி</option>
        <option value="packet">packet / பாக்கெட்</option>
        <option value="litre">litre / லிட்டர்</option>
        <option value="piece">piece / எண்ணிக்கை</option>
      </select>
      <input type="number" placeholder="${pricePlaceholder}" class="item-price-input" min="0" step="any" required />
    `;
    div.querySelector(".item-name-input").value = it.item_name || "";
    div.querySelector(".item-qty-input").value = it[qtyField] ?? "";
    const unitSel = div.querySelector(".item-unit-input");
    if (it.unit) unitSel.value = it.unit;
    div.querySelector(".item-price-input").value = it.unit_price ?? "";
    containerEl.appendChild(div);
  });
}

function _populateFormFromWorkflow(workflowType, formData) {
  if (!formData) return;
  if (workflowType === "po") {
    const numEl = document.getElementById("po-input-number");
    const suppEl = document.getElementById("po-input-supplier");
    if (numEl && formData.po_number) numEl.value = formData.po_number;
    if (suppEl && formData.supplier_name) suppEl.value = formData.supplier_name;
    _renderFormItemRows(document.getElementById("po-items-list"), formData.items, "expected_qty", "Unit price (₹)");
  } else if (workflowType === "invoice") {
    const numEl = document.getElementById("inv-input-number");
    const poEl = document.getElementById("inv-input-po");
    const suppEl = document.getElementById("inv-input-supplier");
    if (numEl && formData.invoice_number) numEl.value = formData.invoice_number;
    if (poEl && formData.po_number) poEl.value = formData.po_number;
    if (suppEl && formData.supplier_name) suppEl.value = formData.supplier_name;
    _renderFormItemRows(document.getElementById("inv-items-list"), formData.items, "invoiced_qty", "Billed price (₹)");
  } else if (workflowType === "supplier") {
    const nameEl = document.getElementById("supp-input-name");
    const phoneEl = document.getElementById("supp-input-phone");
    const gstinEl = document.getElementById("supp-input-gstin");
    if (nameEl && formData.name) nameEl.value = formData.name;
    if (phoneEl && formData.contact_phone) phoneEl.value = formData.contact_phone;
    if (gstinEl && formData.gstin) gstinEl.value = formData.gstin;
  }
}

async function startFormVoiceWorkflow(workflowType, autoListen = true) {
  const els = _getFormVoiceElements(workflowType);
  if (els.modal) els.modal.classList.remove("hidden");
  try {
    const res = await fetch("/api/voice/workflow/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ workflow_type: workflowType, language: currentLanguage }),
    });
    if (!res.ok) return;
    const data = await res.json();
    activeFormWorkflowId = data.workflow_session_id;
    activeFormWorkflowType = data.workflow_type;
    if (els.promptEl) els.promptEl.textContent = data.prompt;
    if (els.heardEl) els.heardEl.textContent = "";
    speakSystemPrompt(data.prompt);
    if (autoListen) {
      activateGlobalListening();
    }
  } catch (err) {
    console.error("Failed to start form voice workflow:", err);
  }
}

function applyFormWorkflowResponse(data) {
  const wt = data.workflow_type || activeFormWorkflowType;
  const els = _getFormVoiceElements(wt);
  if (data.transcript && els.heardEl) {
    els.heardEl.textContent = `Heard: "${data.transcript}"`;
  }
  if (data.empty_asr) return;
  if (data.prompt && els.promptEl) {
    els.promptEl.textContent = data.prompt;
  }
  _populateFormFromWorkflow(wt, data.form_data);
  if (data.prompt) {
    speakSystemPrompt(data.prompt);
  }
  if (data.state === "COMPLETED" || data.state === "CANCELLED") {
    activeFormWorkflowId = null;
    activeFormWorkflowType = null;
    if (data.state === "COMPLETED") {
      if (els.modal) els.modal.classList.add("hidden");
      if (els.formEl) els.formEl.reset();
      showGlobalVoiceBanner("Saved", data.prompt);
    } else {
      globalCommandModeActive = false;
      if (isRecognitionActive) {
        if (activeAsrEngine === "sarvam") {
          stopSarvamAudioPipeline("ready", "Paused");
        } else if (speechRecognition) {
          isRecognitionActive = false;
          try { speechRecognition.stop(); } catch (e) {}
        }
      }
      if (els.modal) els.modal.classList.add("hidden");
      showGlobalVoiceBanner("Cancelled", data.prompt);
    }
  }
}

function clearActiveFormWorkflow() {
  activeFormWorkflowId = null;
  activeFormWorkflowType = null;
}

// ----------------- Shake-to-Activate Controller -----------------

const SHAKE_STORAGE_KEY = "sdtc_shake_enabled";
const SHAKE_THRESHOLD = 22.0; // m/s^2 acceleration magnitude threshold
const SHAKE_WINDOW_MS = 900;
const SHAKE_COOLDOWN_MS = 4000;
const SHAKE_REQUIRED_PEAKS = 2;

let shakeEnabled = false;
let shakeMotionAttached = false;
let lastShakeTriggeredAt = 0;
let _copilotShakeDebounceUntil = 0;
let shakePeakTimestamps = [];

function _updateShakeUI(statusText = null) {
  const toggle = document.getElementById("toggle-shake-activate");
  const toggleLabel = document.getElementById("shake-toggle-label");
  const rowDisable = document.getElementById("row-disable-shake");
  const badge = document.getElementById("shake-active-badge");
  const motionStatus = document.getElementById("motion-permission-status");

  if (toggle) toggle.checked = shakeEnabled;
  if (toggleLabel) toggleLabel.textContent = shakeEnabled ? "Enabled" : "Disabled";
  if (rowDisable) rowDisable.classList.toggle("hidden", !shakeEnabled);
  if (badge) badge.classList.toggle("hidden", !shakeEnabled);
  if (motionStatus && statusText) motionStatus.textContent = statusText;
}

function _handleDeviceMotion(event) {
  if (!shakeEnabled) return;
  if (typeof document !== "undefined" && document.hidden) return;
  if (isRecognitionActive || isRecordingUtterance || isSystemSpeaking) return;
  if (_copilotRecording) return;

  const acc = event.acceleration && event.acceleration.x != null
    ? event.acceleration
    : event.accelerationIncludingGravity;
  if (!acc) return;

  const x = acc.x || 0;
  const y = acc.y || 0;
  const z = acc.z || 0;
  const mag = Math.sqrt(x * x + y * y + z * z);
  const effectiveMag = event.acceleration && event.acceleration.x != null
    ? mag
    : Math.abs(mag - 9.81);

  if (effectiveMag < SHAKE_THRESHOLD) return;

  const now = Date.now();
  if (now < _copilotShakeDebounceUntil) return;
  shakePeakTimestamps = shakePeakTimestamps.filter((ts) => now - ts <= SHAKE_WINDOW_MS);
  shakePeakTimestamps.push(now);

  if (shakePeakTimestamps.length >= SHAKE_REQUIRED_PEAKS) {
    if (now - lastShakeTriggeredAt < SHAKE_COOLDOWN_MS) return;
    lastShakeTriggeredAt = now;
    _copilotShakeDebounceUntil = now + 1500;
    shakePeakTimestamps = [];
    showGlobalVoiceBanner("Shake detected", "Listening activated by shake gesture.");
    const onbFlow = document.getElementById("onboarding-flow");
    const onbStep2 = document.getElementById("onb-step-2");
    if ((onbFlow && !onbFlow.classList.contains("hidden") && onbStep2 && !onbStep2.classList.contains("hidden")) || currentPageName === "home") {
      if (ContinuousVoiceEngine.state === "PAUSED") {
        ContinuousVoiceEngine.arm();
      }
    } else {
      activateGlobalListening();
    }
  }
}

async function enableShakeActivation() {
  if (typeof window === "undefined" || !("DeviceMotionEvent" in window)) {
    shakeEnabled = false;
    localStorage.setItem(SHAKE_STORAGE_KEY, "false");
    _updateShakeUI("Unsupported motion sensor");
    showGlobalVoiceBanner("Unsupported motion sensor", "DeviceMotion is not supported on this device/browser. Use the microphone button.");
    return false;
  }

  if (typeof window.DeviceMotionEvent.requestPermission === "function") {
    try {
      const perm = await window.DeviceMotionEvent.requestPermission();
      if (perm !== "granted") {
        shakeEnabled = false;
        localStorage.setItem(SHAKE_STORAGE_KEY, "false");
        _updateShakeUI("Permission denied");
        showGlobalVoiceBanner("Permission denied", "Motion sensor permission was denied. Use the microphone button.");
        return false;
      }
      _updateShakeUI("Granted");
    } catch (err) {
      shakeEnabled = false;
      localStorage.setItem(SHAKE_STORAGE_KEY, "false");
      _updateShakeUI("Permission denied");
      showGlobalVoiceBanner("Permission denied", "Could not obtain motion sensor permission.");
      return false;
    }
  } else {
    _updateShakeUI("Available (browser)");
  }

  shakeEnabled = true;
  localStorage.setItem(SHAKE_STORAGE_KEY, "true");
  if (!shakeMotionAttached) {
    window.addEventListener("devicemotion", _handleDeviceMotion);
    shakeMotionAttached = true;
  }
  _updateShakeUI();
  const isTouchDevice = ("ontouchstart" in window) || (navigator.maxTouchPoints > 0);
  if (isTouchDevice) {
    showGlobalVoiceBanner("Shake enabled", "Shake activation enabled. Shake gently to start listening.");
  }
  return true;
}

function disableShakeActivation() {
  shakeEnabled = false;
  shakePeakTimestamps = [];
  localStorage.setItem(SHAKE_STORAGE_KEY, "false");
  if (shakeMotionAttached) {
    window.removeEventListener("devicemotion", _handleDeviceMotion);
    shakeMotionAttached = false;
  }
  _updateShakeUI("Disabled");
}

function initShakeController() {
  const supported = typeof window !== "undefined" && "DeviceMotionEvent" in window;
  if (!supported) {
    shakeEnabled = false;
    _updateShakeUI("Unsupported motion sensor");
    return;
  }
  const rawSaved = localStorage.getItem(SHAKE_STORAGE_KEY);
  const saved = rawSaved !== "false" && rawSaved !== "0";
  const needsExplicitPerm = typeof window.DeviceMotionEvent.requestPermission === "function";
  if (saved && !needsExplicitPerm) {
    shakeEnabled = true;
    if (!shakeMotionAttached) {
      window.addEventListener("devicemotion", _handleDeviceMotion);
      shakeMotionAttached = true;
    }
    _updateShakeUI("Available (browser)");
  } else if (saved && needsExplicitPerm) {
    // iOS Safari requires user gesture before DeviceMotionEvent.requestPermission()
    shakeEnabled = false;
    _updateShakeUI("Tap to grant motion");
    document.addEventListener("click", () => {
      if (localStorage.getItem(SHAKE_STORAGE_KEY) !== "false" && !shakeEnabled) {
        enableShakeActivation().catch(() => {});
      }
    }, { once: true });
  } else {
    shakeEnabled = false;
    _updateShakeUI(needsExplicitPerm ? "Prompt on enable" : "Available (browser)");
  }
}

window.__shakeController = {
  enable: enableShakeActivation,
  disable: disableShakeActivation,
  handleMotion: _handleDeviceMotion,
  isEnabled: () => shakeEnabled,
  resetCooldown: () => { lastShakeTriggeredAt = 0; shakePeakTimestamps = []; },
};

// ----------------- Theme, Onboarding & Navigation -----------------

const THEME_STORAGE_KEY = "sdtc_theme";
const ONBOARDING_STORAGE_KEY = "sdtc_onboarded_v2";
const ONBOARDING_VERSION = "2";
let _onbAutoEnterTimer = null;
let _onbSelectedLang = localStorage.getItem("sdtc_language") || "ta-IN";

const _ONB_SAMPLE_PHRASES = {
  "ta-IN": {
    quote: "“8 petti vandhirukku, 12 piece each, 2 damaged”",
    simulate: "8 petti vandhirukku, 12 piece each, 2 damaged",
    cue: "Say: 8 petti vandhirukku, 12 piece each, 2 damaged.",
  },
  "hi-IN": {
    quote: "“8 peti aaya, har peti mein 12 piece, 2 damaged”",
    simulate: "8 peti aaya, har peti mein 12 piece, 2 damaged",
    cue: "Say: 8 peti aaya, har peti mein 12 piece, 2 damaged.",
  },
  "en-IN": {
    quote: "“8 boxes arrived, 12 pieces each, 2 damaged”",
    simulate: "8 boxes arrived, 12 pieces each, 2 damaged",
    cue: "Say: 8 boxes, 12 pieces each, 2 damaged.",
  },
};

function applyTheme(themePref) {
  const pref = themePref || localStorage.getItem(THEME_STORAGE_KEY) || "system";
  localStorage.setItem(THEME_STORAGE_KEY, pref);
  let resolved = pref;
  if (pref === "system") {
    resolved = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  }
  document.documentElement.setAttribute("data-theme", resolved);
  document.querySelectorAll(".theme-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.getAttribute("data-theme-val") === pref);
  });
}

function showSoundcheckOnboarding(step = 1) {
  if (_onbAutoEnterTimer) {
    clearTimeout(_onbAutoEnterTimer);
    _onbAutoEnterTimer = null;
  }
  stopOnbOrbRecording();
  const statusEl = document.getElementById("onb-orb-status");
  if (statusEl) statusEl.textContent = "Tap orb or shake phone to test";
  document.getElementById("onboarding-flow")?.classList.remove("hidden");
  document.getElementById("app-shell")?.classList.add("hidden");
  document.getElementById("onb-result-card")?.classList.add("hidden");
  document.getElementById("onb-mic-hint")?.classList.add("hidden");
  _setOnboardingStep(step);
}

function _setOnboardingStep(step) {
  const s1 = document.getElementById("onb-step-1");
  const s2 = document.getElementById("onb-step-2");
  const d1 = document.getElementById("onb-dot-1");
  const d2 = document.getElementById("onb-dot-2");
  if (step === 2) {
    s1?.classList.add("hidden");
    s2?.classList.remove("hidden");
    d1?.classList.remove("is-active");
    d2?.classList.add("is-active");
  } else {
    s1?.classList.remove("hidden");
    s2?.classList.add("hidden");
    d1?.classList.add("is-active");
    d2?.classList.remove("is-active");
  }
}

let _onbEnterArmTimer = null;

function enterWorkspace(initialPage = "home", markOnboarded = true) {
  if (_onbAutoEnterTimer) {
    clearTimeout(_onbAutoEnterTimer);
    _onbAutoEnterTimer = null;
  }
  if (_onbEnterArmTimer) {
    clearTimeout(_onbEnterArmTimer);
    _onbEnterArmTimer = null;
  }
  stopAllTtsPlayback();
  stopOnbOrbRecording();
  stopAmplitudeMeter(document.getElementById("onb-orb-ring"));
  if (markOnboarded) {
    localStorage.setItem(ONBOARDING_STORAGE_KEY, "true");
    document.getElementById("whats-new-voice-card")?.classList.add("hidden");
  }
  const onbFlowEl = document.getElementById("onboarding-flow");
  const appShellEl = document.getElementById("app-shell");
  if (window.SDTCMotion && typeof window.SDTCMotion.transitionOnboardingToApp === "function") {
    window.SDTCMotion.transitionOnboardingToApp(onbFlowEl, appShellEl);
  } else {
    onbFlowEl?.classList.add("hidden");
    appShellEl?.classList.remove("hidden");
  }
  navigateTo(initialPage);
  if (initialPage === "home" && _handsFreeVadActive() && ContinuousVoiceEngine.state === "PAUSED") {
    _onbEnterArmTimer = setTimeout(() => {
      _onbEnterArmTimer = null;
      if (currentPageName === "home" && _handsFreeVadActive() && ContinuousVoiceEngine.state === "PAUSED") {
        ContinuousVoiceEngine.arm();
      }
    }, 300);
  } else {
    ContinuousVoiceEngine._syncUI();
  }
}

function navigateTo(pageName, recordHistory = true) {
  const validPages = ["home", "receive", "deliveries", "impact", "settings"];
  const target = validPages.includes(pageName) ? pageName : "home";
  currentPageName = target;
  if (recordHistory && pageHistoryStack[pageHistoryStack.length - 1] !== target) {
    pageHistoryStack.push(target);
  }

  validPages.forEach((p) => {
    const sec = document.getElementById(`section-${p}`);
    if (sec) sec.classList.toggle("hidden", p !== target);
  });
  window.scrollTo({ top: 0, behavior: "instant" });

  document.querySelectorAll("[data-nav]").forEach((el) => {
    el.classList.toggle("active", el.getAttribute("data-nav") === target);
  });

  const shell = document.getElementById("app-shell");
  if (shell) {
    shell.classList.toggle("nav-receive", target === "receive");
  }

  if (target === "deliveries" || target === "home") {
    loadGRNHistory();
  }
  if (target === "settings") {
    _updateMicPermissionDisplay();
  }
}

async function _updateMicPermissionDisplay() {
  const el = document.getElementById("mic-permission-status");
  if (!el) return;
  if (navigator.permissions && navigator.permissions.query) {
    try {
      const status = await navigator.permissions.query({ name: "microphone" });
      el.textContent = status.state.charAt(0).toUpperCase() + status.state.slice(1);
      return;
    } catch (e) {}
  }
  el.textContent = mediaStream ? "Granted" : "Prompt on start";
}

function _syncDockTranscript(text) {
  const dockEl = document.getElementById("dock-transcript");
  if (dockEl) dockEl.textContent = text;
}

function _syncMicButtonsActive(active) {
  if (micBtn) micBtn.classList.toggle("active", active);
  document.querySelectorAll(".mic-btn-dock").forEach((b) => b.classList.toggle("active", active));
}

// Modals
const modalPO = document.getElementById("modal-po");
const btnNewPO = document.getElementById("btn-new-po");
const btnCloseModal = document.getElementById("btn-close-modal");
const btnCancelPO = document.getElementById("btn-cancel-po");
const formCreatePO = document.getElementById("form-create-po");
const btnAddPORow = document.getElementById("btn-add-po-row");
const poItemsListEl = document.getElementById("po-items-list");

const modalReport = document.getElementById("modal-report");
const reportIframe = document.getElementById("report-iframe");
const btnCloseReport = document.getElementById("btn-close-report");
const btnPrintReport = document.getElementById("btn-print-report");

const grnTable = document.getElementById("grn-table");
const grnTableBody = document.getElementById("grn-table-body");
const grnListEmpty = document.getElementById("grn-list-empty");
const btnRefreshGRNs = document.getElementById("btn-refresh-grns");

// ----------------- Initialization -----------------

document.addEventListener("DOMContentLoaded", () => {
  applyTheme();
  if (window.matchMedia) {
    window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
      if ((localStorage.getItem(THEME_STORAGE_KEY) || "system") === "system") {
        applyTheme("system");
      }
    });
  }

  // Version-aware onboarding route
  const onboardedV2 = localStorage.getItem(ONBOARDING_STORAGE_KEY) === "true";
  if (onboardedV2) {
    enterWorkspace("home", true);
  } else {
    showSoundcheckOnboarding(1);
  }

  document.getElementById("btn-whats-new-settings")?.addEventListener("click", () => {
    localStorage.setItem(ONBOARDING_STORAGE_KEY, "true");
    document.getElementById("whats-new-voice-card")?.classList.add("hidden");
    navigateTo("settings");
    document.getElementById("settings-voice-controls")?.scrollIntoView({ behavior: "smooth" });
  });
  document.getElementById("btn-whats-new-dismiss")?.addEventListener("click", () => {
    localStorage.setItem(ONBOARDING_STORAGE_KEY, "true");
    document.getElementById("whats-new-voice-card")?.classList.add("hidden");
  });

  // 15-Second Live Soundcheck Onboarding Controls
  document.querySelectorAll(".onb-lang-card").forEach((card) => {
    card.addEventListener("click", async () => {
      const lang = card.getAttribute("data-onb-lang") || "ta-IN";
      _onbSelectedLang = lang;
      localStorage.setItem("sdtc_language", lang);
      currentLanguage = lang === "hi-IN" ? "ta-IN" : lang;
      const langSel = document.getElementById("setting-language");
      if (langSel && Array.from(langSel.options).some((o) => o.value === lang)) {
        langSel.value = lang;
      }
      document.querySelectorAll(".onb-lang-card").forEach((c) => c.classList.toggle("is-selected", c === card));
      const cfg = _ONB_SAMPLE_PHRASES[lang] || _ONB_SAMPLE_PHRASES["ta-IN"];
      const quoteEl = document.getElementById("onb-prompt-quote");
      if (quoteEl) quoteEl.textContent = cfg.quote;

      // Single-gesture hardware unlock: AudioContext + Neural Audio + Continuous VAD
      playEarcon("open");
      unlockNeuralAudio();
      _setOnboardingStep(2);
      if (_handsFreeVadActive()) {
        await ContinuousVoiceEngine.arm();
      }
      speakCopilotReply(cfg.cue, lang);
    });
  });

  document.getElementById("btn-onb-skip")?.addEventListener("click", () => enterWorkspace("home", true));
  document.getElementById("btn-onb-enter")?.addEventListener("click", () => enterWorkspace("home", true));
  document.getElementById("onb-orb-btn")?.addEventListener("click", () => ContinuousVoiceEngine.handleOrbTap());
  document.getElementById("btn-empty-scan-bill")?.addEventListener("click", () => openInAppCamera("invoice"));
  document.getElementById("btn-dock-camera")?.addEventListener("click", () => openInAppCamera("invoice"));
  document.getElementById("btn-dock-keyboard")?.addEventListener("click", () => {
    const form = document.getElementById("copilot-dictate-form");
    const btn = document.getElementById("btn-dock-keyboard");
    if (!form) return;
    const willShow = form.classList.contains("hidden");
    form.classList.toggle("hidden", !willShow);
    btn?.setAttribute("aria-expanded", String(willShow));
    if (willShow) document.getElementById("copilot-dictate-input")?.focus();
  });
  document.getElementById("btn-onb-simulate")?.addEventListener("click", () => {
    const cfg = _ONB_SAMPLE_PHRASES[_onbSelectedLang] || _ONB_SAMPLE_PHRASES["ta-IN"];
    runSoundcheckDryRun(cfg.simulate);
  });
  document.getElementById("btn-replay-onboarding")?.addEventListener("click", () => showSoundcheckOnboarding(1));

  // Navigation listeners
  document.querySelectorAll("[data-nav]").forEach((btn) => {
    btn.addEventListener("click", () => navigateTo(btn.getAttribute("data-nav")));
  });
  document.getElementById("btn-topbar-settings")?.addEventListener("click", () => navigateTo("settings"));
  document.getElementById("btn-dash-receive")?.addEventListener("click", () => navigateTo("receive"));
  document.getElementById("btn-dash-first")?.addEventListener("click", () => navigateTo("receive"));
  document.getElementById("btn-dash-all-deliveries")?.addEventListener("click", () => navigateTo("deliveries"));

  // Theme switcher
  document.querySelectorAll(".theme-btn").forEach((btn) => {
    btn.addEventListener("click", () => applyTheme(btn.getAttribute("data-theme-val")));
  });

  initAsrStatus();
  initSpeechRecognition();
  loadGRNHistory();
  initShakeController();

  // Global Voice Controls & Shake UI listeners
  document.getElementById("global-mic-btn")?.addEventListener("click", () => {
    if (noisyHallMode) {
      if (Date.now() - _pttLastPointerActionAt < 700) return;
      ContinuousVoiceEngine.handleOrbTap();
      return;
    }
    if (isRecognitionActive) {
      globalCommandModeActive = false;
      toggleSpeechRecognition();
      setGlobalMicState("paused", "Paused");
    } else {
      activateGlobalListening();
    }
  });
  document.getElementById("btn-settings-global-voice")?.addEventListener("click", activateGlobalListening);
  document.getElementById("btn-settings-voice-help")?.addEventListener("click", () => {
    const helpMsg = "You can say: Switch to dark mode, Switch to light mode, Change language to Tamil, or Open home.";
    showGlobalVoiceBanner("Voice Help", helpMsg);
    speakFeedbackOnce(helpMsg);
  });
  document.getElementById("btn-global-voice-close")?.addEventListener("click", () => {
    document.getElementById("global-voice-banner")?.classList.add("hidden");
  });
  document.getElementById("toggle-shake-activate")?.addEventListener("change", async (e) => {
    if (e.target.checked) {
      await enableShakeActivation();
    } else {
      disableShakeActivation();
    }
  });
  document.getElementById("btn-disable-shake")?.addEventListener("click", disableShakeActivation);
  document.getElementById("shake-active-badge")?.addEventListener("click", disableShakeActivation);
  document.getElementById("btn-download-report")?.addEventListener("click", () => {
    const grnId = reportIframe?.getAttribute("data-grn-id") || currentGRNId;
    const grnNum = reportIframe?.getAttribute("data-grn-number") || grnId;
    downloadGRNReport(grnId, grnNum);
  });
  document.getElementById("btn-export-report-erp")?.addEventListener("click", () => {
    const grnId = reportIframe?.getAttribute("data-grn-id") || currentGRNId;
    const grnNum = reportIframe?.getAttribute("data-grn-number") || grnId;
    if (grnId) exportGRNPackage(grnId, grnNum);
  });

  if (btnToggleText && textFallbackRowEl) {
    btnToggleText.addEventListener("click", () => {
      textFallbackRowEl.classList.toggle("hidden");
      if (!textFallbackRowEl.classList.contains("hidden") && fallbackTextInputEl) {
        fallbackTextInputEl.focus();
      }
    });
    textFallbackRowEl.addEventListener("submit", async (e) => {
      e.preventDefault();
      const val = fallbackTextInputEl.value.trim();
      if (!val) return;
      fallbackTextInputEl.value = "";
      liveTranscriptEl.textContent = `"${val}"`;
      _syncDockTranscript(`"${val}"`);
      await handleSpokenInput(val, "text_fallback");
    });
  }

  if (langSelectEl) {
    langSelectEl.addEventListener("change", (e) => {
      currentLanguage = e.target.value;
      if (speechRecognition) {
        speechRecognition.lang = currentLanguage;
        // Restart active recognizer so Chrome applies the new language without losing currentSessionId
        if (isRecognitionActive) {
          try {
            speechRecognition.stop();
          } catch (err) {
            console.warn("Language restart error:", err);
          }
        }
      }
    });
  }

  if (micBtn) {
    micBtn.addEventListener("click", toggleSpeechRecognition);
    new MutationObserver(() => _syncMicButtonsActive(micBtn.classList.contains("active")))
      .observe(micBtn, { attributes: true, attributeFilter: ["class"] });
  }
  if (liveTranscriptEl) {
    new MutationObserver(() => _syncDockTranscript(liveTranscriptEl.textContent))
      .observe(liveTranscriptEl, { childList: true, characterData: true, subtree: true });
  }
  document.querySelectorAll(".mic-btn-dock").forEach((b) => b.addEventListener("click", toggleSpeechRecognition));
  if (btnStartSession) btnStartSession.addEventListener("click", startReceivingSession);
  if (btnViewGRN) btnViewGRN.addEventListener("click", openCurrentGRNReport);

  document.getElementById("btn-po-voice")?.addEventListener("click", () => startFormVoiceWorkflow("po", true));
  document.getElementById("btn-inv-voice")?.addEventListener("click", () => startFormVoiceWorkflow("invoice", true));
  document.getElementById("btn-supp-voice")?.addEventListener("click", () => startFormVoiceWorkflow("supplier", true));

  // Modal voice/VAD isolation helpers
  let _modalPausedContinuousVoice = false;
  function _openFormModal(modalEl) {
    if (!modalEl) return;
    if (ContinuousVoiceEngine.state !== "PAUSED") {
      _modalPausedContinuousVoice = true;
      ContinuousVoiceEngine.pause();
    }
    modalEl.classList.remove("hidden");
  }
  function _closeFormModal(modalEl) {
    clearActiveFormWorkflow();
    modalEl?.classList.add("hidden");
    if (_modalPausedContinuousVoice || (_handsFreeVadActive() && currentPageName === "home")) {
      _modalPausedContinuousVoice = false;
      setTimeout(() => {
        if (currentPageName === "home" && _handsFreeVadActive() && ContinuousVoiceEngine.state === "PAUSED") {
          ContinuousVoiceEngine.arm().catch(() => {});
        }
      }, 150);
    }
  }

  // Supplier modal listeners
  const modalSupplier = document.getElementById("modal-supplier");
  const formCreateSupplier = document.getElementById("form-create-supplier");
  document.getElementById("btn-dash-add-supplier")?.addEventListener("click", () => _openFormModal(modalSupplier));
  document.getElementById("btn-close-supplier")?.addEventListener("click", () => _closeFormModal(modalSupplier));
  document.getElementById("btn-cancel-supplier")?.addEventListener("click", () => _closeFormModal(modalSupplier));
  formCreateSupplier?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const name = document.getElementById("supp-input-name").value.trim();
    const contact_phone = document.getElementById("supp-input-phone").value.trim() || null;
    const gstin = document.getElementById("supp-input-gstin").value.trim() || null;
    if (!name) return;
    try {
      const res = await fetch("/api/suppliers", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name, contact_phone, gstin }),
      });
      if (!res.ok) {
        const err = await res.json();
        alert(`Error: ${err.detail}`);
        return;
      }
      _closeFormModal(modalSupplier);
      formCreateSupplier.reset();
      showGlobalVoiceBanner("Saved", `Supplier ${name} saved.`);
    } catch (err) {
      alert("Failed to create supplier");
    }
  });

  // Modal listeners (header + dashboard quick actions)
  if (btnNewPO) btnNewPO.addEventListener("click", () => _openFormModal(modalPO));
  document.getElementById("btn-dash-add-po")?.addEventListener("click", () => _openFormModal(modalPO));
  if (btnCloseModal) btnCloseModal.addEventListener("click", () => _closeFormModal(modalPO));
  if (btnCancelPO) btnCancelPO.addEventListener("click", () => _closeFormModal(modalPO));
  if (btnAddPORow) btnAddPORow.addEventListener("click", addPORow);
  if (formCreatePO) formCreatePO.addEventListener("submit", handleCreatePO);

  if (btnCloseReport) btnCloseReport.addEventListener("click", () => modalReport.classList.add("hidden"));
  if (btnPrintReport) btnPrintReport.addEventListener("click", () => reportIframe.contentWindow.print());
  if (btnRefreshGRNs) btnRefreshGRNs.addEventListener("click", loadGRNHistory);

  // Invoice modal listeners
  const modalInvoice = document.getElementById("modal-invoice");
  const btnNewInvoice = document.getElementById("btn-new-invoice");
  const btnDashAddInvoice = document.getElementById("btn-dash-add-invoice");
  const btnCloseInvoice = document.getElementById("btn-close-invoice");
  const btnCancelInvoice = document.getElementById("btn-cancel-invoice");
  const formCreateInvoice = document.getElementById("form-create-invoice");
  const btnAddInvRow = document.getElementById("btn-add-inv-row");
  const invItemsListEl = document.getElementById("inv-items-list");

  if (modalInvoice && (btnNewInvoice || btnDashAddInvoice)) {
    if (btnNewInvoice) btnNewInvoice.addEventListener("click", () => _openFormModal(modalInvoice));
    if (btnDashAddInvoice) btnDashAddInvoice.addEventListener("click", () => _openFormModal(modalInvoice));
    btnCloseInvoice.addEventListener("click", () => _closeFormModal(modalInvoice));
    btnCancelInvoice.addEventListener("click", () => _closeFormModal(modalInvoice));
    btnAddInvRow.addEventListener("click", () => {
      const div = document.createElement("div");
      div.className = "po-item-row";
      div.innerHTML = `
        <input type="text" placeholder="Item Name" class="item-name-input" required />
        <input type="number" placeholder="Invoiced Qty" class="item-qty-input" min="1" step="any" required />
        <select class="item-unit-input">
          <option value="bag">bag / மூட்டை</option>
          <option value="kg">kg / கிலோ</option>
          <option value="box">box / பெட்டி</option>
          <option value="packet">packet / பாக்கெட்</option>
          <option value="litre">litre / லிட்டர்</option>
          <option value="piece">piece / எண்ணிக்கை</option>
        </select>
        <input type="number" placeholder="Billed Unit Price (₹)" class="item-price-input" min="0" step="any" required />
      `;
      invItemsListEl.appendChild(div);
    });

    formCreateInvoice.addEventListener("submit", async (e) => {
      e.preventDefault();
      const invNumber = document.getElementById("inv-input-number").value.trim();
      const poNumber = document.getElementById("inv-input-po").value.trim();
      const supplierName = document.getElementById("inv-input-supplier").value.trim();

      const rows = invItemsListEl.querySelectorAll(".po-item-row");
      const items = [];
      rows.forEach(r => {
        const name = r.querySelector(".item-name-input").value.trim();
        const qty = parseFloat(r.querySelector(".item-qty-input").value);
        const unit = r.querySelector(".item-unit-input").value;
        const price = parseFloat(r.querySelector(".item-price-input").value);
        if (name && qty > 0) {
          items.push({ item_name: name, invoiced_qty: qty, unit: unit, unit_price: price });
        }
      });

      if (items.length === 0) {
        alert("Please add at least one line item");
        return;
      }

      try {
        const res = await fetch("/api/invoices", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ invoice_number: invNumber, po_number: poNumber || null, supplier_name: supplierName, items: items })
        });
        if (!res.ok) {
          const err = await res.json();
          alert(`Error: ${err.detail}`);
          return;
        }
        if (activeFormWorkflowType === "invoice") {
          clearActiveFormWorkflow();
        }
        modalInvoice.classList.add("hidden");
        formCreateInvoice.reset();
        alert(`Supplier Invoice ${invNumber}${poNumber ? ` linked to ${poNumber}` : ""} saved successfully!`);
      } catch (err) {
        alert("Failed to create supplier invoice");
      }
    });
  }
});

// ----------------- ASR Engine Status & Coordination -----------------

async function initAsrStatus() {
  const providerEl = document.getElementById("settings-asr-provider");
  const modelEl = document.getElementById("settings-asr-model");
  const modeEl = document.getElementById("settings-asr-mode");
  try {
    const res = await fetch("/api/asr/status");
    if (!res.ok) throw new Error("ASR status check failed");
    const status = await res.json();
    sarvamConfigured = Boolean(status.sarvam_configured);
    activeAsrEngine = sarvamConfigured ? "sarvam" : "web_speech";
    if (providerEl) providerEl.textContent = sarvamConfigured ? "Sarvam AI" : "Browser Web Speech (Fallback)";
    if (modelEl) modelEl.textContent = status.model || "—";
    if (modeEl) modeEl.textContent = `${status.mode || "codemix"} (${status.language_code || "unknown"})`;
    if (asrEngineBadgeEl) {
      if (sarvamConfigured) {
        asrEngineBadgeEl.textContent = `ASR: Sarvam ${status.model} (${status.mode}, ${status.language_code || "unknown"})`;
        asrEngineBadgeEl.classList.remove("is-fallback");
      } else {
        asrEngineBadgeEl.textContent = `Fallback: Web Speech (${currentLanguage})`;
        asrEngineBadgeEl.classList.add("is-fallback");
      }
    }
  } catch (err) {
    console.warn("Could not fetch ASR status, using Web Speech fallback:", err);
    sarvamConfigured = false;
    activeAsrEngine = "web_speech";
    if (providerEl) providerEl.textContent = "Browser Web Speech (Fallback)";
    if (modelEl) modelEl.textContent = "Web Speech API";
    if (modeEl) modeEl.textContent = currentLanguage;
    if (asrEngineBadgeEl) {
      asrEngineBadgeEl.textContent = `Fallback: Web Speech (${currentLanguage})`;
      asrEngineBadgeEl.classList.add("is-fallback");
    }
  }
}

// ----------------- Speech Synthesis (System Voice) -----------------

let ttsResumeTimer = null;
let selectedTtsSpeaker = localStorage.getItem("sdtc_tts_speaker") || "aarti";
let handsFreeVoiceLoop = localStorage.getItem("sdtc_handsfree_loop") !== "false";
let _handsFreeAutoStopTimer = null;
let _earconCtx = null;

function playEarcon(type = "open") {
  try {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return;
    if (!_earconCtx || _earconCtx.state === "closed") _earconCtx = new AudioCtx();
    if (_earconCtx.state === "suspended") _earconCtx.resume().catch(() => {});
    const now = _earconCtx.currentTime;
    const osc = _earconCtx.createOscillator();
    const gain = _earconCtx.createGain();
    osc.type = "sine";
    if (type === "open") {
      osc.frequency.setValueAtTime(520, now);
      osc.frequency.linearRampToValueAtTime(780, now + 0.06);
      gain.gain.setValueAtTime(0.08, now);
      gain.gain.exponentialRampToValueAtTime(0.001, now + 0.065);
      osc.connect(gain);
      gain.connect(_earconCtx.destination);
      osc.start(now);
      osc.stop(now + 0.07);
    } else {
      osc.frequency.setValueAtTime(660, now);
      gain.gain.setValueAtTime(0.07, now);
      gain.gain.exponentialRampToValueAtTime(0.001, now + 0.05);
      osc.connect(gain);
      gain.connect(_earconCtx.destination);
      osc.start(now);
      osc.stop(now + 0.055);
    }
  } catch (e) {}
}

function updateLatencyPill(timingMs) {
  const pill = document.getElementById("voice-latency-pill");
  if (!pill || !timingMs) return;
  const ms = Math.round(Number(timingMs.total_ms ?? timingMs.nlu_ms ?? 0));
  const tag = timingMs.path === "fast_deterministic" ? "fast" : "NLU";
  pill.textContent = `⚡ ${ms}ms (${tag})`;
  pill.classList.remove("hidden");
}

function handleVoiceUiAction(action) {
  if (!action) return;
  if (action === "take_photo") {
    openInAppCamera("evidence");
  } else if (action === "scan_invoice") {
    openInAppCamera("invoice");
  } else if (action === "send_whatsapp") {
    const shareBtn = document.getElementById("btn-share-evidence-whatsapp");
    const waTextBtn = document.getElementById("btn-whatsapp-text-fallback");
    const targetBtn = (shareBtn && !shareBtn.disabled) ? shareBtn : waTextBtn;
    if (targetBtn) {
      targetBtn.scrollIntoView({ behavior: "smooth", block: "center" });
      targetBtn.classList.add("voice-action-highlight");
      targetBtn.focus();
      setTimeout(() => targetBtn.classList.remove("voice-action-highlight"), 2500);
      if (targetBtn === waTextBtn) targetBtn.click();
    }
  }
}

function _resumeMicAfterTts() {
  if (!isSystemSpeaking) return;
  isSystemSpeaking = false;
  vadPaused = false;
  if (ttsResumeTimer) {
    clearTimeout(ttsResumeTimer);
    ttsResumeTimer = null;
  }

  const receivingCompleted = isSessionCompleted || (currentSessionId && stepIndicatorEl && stepIndicatorEl.textContent.includes("COMPLETED"));
  const hasSecondaryVoiceMode = Boolean(globalCommandModeActive || activeFormWorkflowId);
  if (receivingCompleted && !hasSecondaryVoiceMode) {
    isSessionCompleted = true;
    setVoiceState("completed", "Completed");
    _diagLog("mic_resume_blocked_completed", { isSessionCompleted });
    return;
  }

  _diagLog("mic_resume", {
    activeAsrEngine,
    hasMediaStream: Boolean(mediaStream),
    isRecognitionActive,
    audioContextState: audioContext ? audioContext.state : null,
  });

  if (activeAsrEngine === "sarvam") {
    if (mediaStream) {
      setVoiceState("listening", "Listening");
    } else if (handsFreeVoiceLoop && currentPageName === "receive" && !receivingCompleted) {
      startSarvamAudioPipeline();
      if (_handsFreeAutoStopTimer) clearTimeout(_handsFreeAutoStopTimer);
      _handsFreeAutoStopTimer = setTimeout(() => {
        if (isRecognitionActive && !isRecordingUtterance && !isSystemSpeaking) {
          stopSarvamAudioPipeline("ready", "Ready");
        }
      }, 6000);
    } else {
      setVoiceState("ready", "Ready");
    }
  } else if (isRecognitionActive && speechRecognition) {
    setVoiceState("listening", "Listening");
    try { speechRecognition.start(); } catch (e) {}
  } else {
    setVoiceState("ready", "Ready");
  }
}

function speakSystemPrompt(text) {
  if (text) lastSpokenText = text;
  if (!("speechSynthesis" in window)) return;

  window.speechSynthesis.cancel();
  if (ttsResumeTimer) clearTimeout(ttsResumeTimer);

  // Pause microphone capture during TTS playback to prevent self-hearing feedback
  isSystemSpeaking = true;
  vadPaused = true;
  if (activeAsrEngine === "web_speech" && isRecognitionActive && speechRecognition) {
    try { speechRecognition.stop(); } catch (e) {}
  }

  const utterance = new SpeechSynthesisUtterance(text);
  utterance.lang = currentLanguage;
  utterance.rate = 1.0;

  const voices = window.speechSynthesis.getVoices();
  const matchedVoice = voices.find(v => v.lang.startsWith(currentLanguage.slice(0, 2)));
  if (matchedVoice) {
    utterance.voice = matchedVoice;
  }

  setVoiceState("processing", "Responding");
  _diagLog("tts_start", { lang: utterance.lang, textLength: text.length, isSystemSpeaking, vadPaused });

  utterance.onend = () => {
    _diagLog("tts_end", { isSystemSpeaking });
    setTimeout(_resumeMicAfterTts, 250);
  };
  utterance.onerror = (ev) => {
    _diagLog("tts_error", { error: ev?.error || "unknown" });
    setTimeout(_resumeMicAfterTts, 150);
  };
  // Safety fallback in case mobile browser misses onend
  const maxWaitMs = Math.min(12000, Math.max(2500, text.length * 90));
  ttsResumeTimer = setTimeout(() => {
    _diagLog("tts_safety_timeout", { maxWaitMs });
    _resumeMicAfterTts();
  }, maxWaitMs);

  window.speechSynthesis.speak(utterance);
}

// ----------------- Sarvam VAD + MediaRecorder Audio Pipeline -----------------

const VAD_SPEECH_THRESHOLD = 0.018;   // Sensitive enough for quieter Tamil speech
const VAD_SILENCE_THRESHOLD = 0.012;  // Preserves soft trailing Tamil syllables
const VAD_ONSET_FRAMES = 2;           // 2 x 80ms = 160ms sustained onset to filter mic bumps
const VAD_SILENCE_MS = 2000;          // 2.0s pause tolerance for natural mid-sentence pauses
const MIN_ACTIVE_SPEECH_MS = 350;     // Filters brief noise while keeping short words (Yes/No/சரி/ஆமாம்)
const MAX_UTTERANCE_MS = 25000;       // Strictly within Sarvam 30s REST limit
let vadConsecutiveActiveFrames = 0;
let activeSpeechMs = 0;

function _pickSupportedMimeType() {
  const candidates = ["audio/webm;codecs=opus", "audio/webm", "audio/mp4"];
  for (const mt of candidates) {
    if (window.MediaRecorder && MediaRecorder.isTypeSupported(mt)) return mt;
  }
  return "";
}

async function startSarvamAudioPipeline() {
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    liveTranscriptEl.textContent = "Microphone API unavailable. Switching to Web Speech / text fallback.";
    activeAsrEngine = "web_speech";
    toggleSpeechRecognition();
    return;
  }

  try {
    if (!mediaStream) {
      mediaStream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true }
      });
    }
    if (!audioContext) {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      audioContext = new AudioCtx();
    }
    if (audioContext.state === "suspended") {
      await audioContext.resume();
    }

    const source = audioContext.createMediaStreamSource(mediaStream);
    analyserNode = audioContext.createAnalyser();
    analyserNode.fftSize = 1024;
    source.connect(analyserNode);

    const audioTrack = mediaStream.getAudioTracks()[0] || null;
    _diagLog("mic_permission_granted", {
      trackReadyState: audioTrack ? audioTrack.readyState : "none",
      trackMuted: audioTrack ? audioTrack.muted : null,
      deviceLabel: audioTrack ? audioTrack.label : "",
      audioContextState: audioContext.state,
      sampleRate: audioContext.sampleRate,
    });

    isRecognitionActive = true;
    playEarcon("open");
    micBtn.classList.add("active");
    if (!isSystemSpeaking) {
      setVoiceState("listening", "Listening");
    }

    const dataArray = new Float32Array(analyserNode.fftSize);
    vadConsecutiveActiveFrames = 0;
    if (vadTimerId) clearInterval(vadTimerId);
    vadTimerId = setInterval(() => {
      const now = Date.now();
      const track = mediaStream ? mediaStream.getAudioTracks()[0] : null;
      if (!isRecognitionActive || vadPaused || isSystemSpeaking || isSessionCompleted) {
        vadConsecutiveActiveFrames = 0;
        if (now - _lastRmsDiagAt >= 200) {
          _lastRmsDiagAt = now;
          _diagLog("vad_paused_tick", {
            isSystemSpeaking,
            vadPaused,
            isRecognitionActive,
            isSessionCompleted,
            audioContextState: audioContext ? audioContext.state : null,
            trackReadyState: track ? track.readyState : "none",
          });
        }
        if (isRecordingUtterance && mediaRecorder && mediaRecorder.state === "recording") {
          mediaRecorder.stop();
        }
        return;
      }

      analyserNode.getFloatTimeDomainData(dataArray);
      let sum = 0;
      for (let i = 0; i < dataArray.length; i++) {
        sum += dataArray[i] * dataArray[i];
      }
      const rms = Math.sqrt(sum / dataArray.length);

      if (now - _lastRmsDiagAt >= 200) {
        _lastRmsDiagAt = now;
        _diagLog("vad_rms", {
          rms: Number(rms.toFixed(5)),
          speechThreshold: VAD_SPEECH_THRESHOLD,
          silenceThreshold: VAD_SILENCE_THRESHOLD,
          onsetFrames: vadConsecutiveActiveFrames,
          activeSpeechMs,
          isRecordingUtterance,
          isSystemSpeaking,
          vadPaused,
          isRecognitionActive,
          audioContextState: audioContext ? audioContext.state : null,
          trackReadyState: track ? track.readyState : "none",
        });
      }

      if (!isRecordingUtterance) {
        if (noisyHallMode) {
          vadConsecutiveActiveFrames = 0;
          return;
        }
        if (rms >= VAD_SPEECH_THRESHOLD) {
          vadConsecutiveActiveFrames += 1;
          if (vadConsecutiveActiveFrames >= VAD_ONSET_FRAMES) {
            vadConsecutiveActiveFrames = 0;
            _beginUtteranceRecording(now);
          }
        } else {
          vadConsecutiveActiveFrames = 0;
        }
      } else {
        if (rms >= VAD_SILENCE_THRESHOLD) {
          lastSpeechAt = now;
          activeSpeechMs += 80;
        }
        const silentFor = now - lastSpeechAt;
        const duration = now - speechStartedAt;
        if (!noisyHallMode && (silentFor >= VAD_SILENCE_MS || duration >= MAX_UTTERANCE_MS)) {
          _finishUtteranceRecording();
        }
      }
    }, 80);
  } catch (err) {
    console.warn("Sarvam microphone setup error:", err);
    _diagLog("mic_permission_error", { name: err?.name, message: err?.message });
    isRecognitionActive = false;
    micBtn.classList.remove("active");
    liveTranscriptEl.textContent = "Microphone permission denied or unavailable. Use text fallback or allow mic.";
    setVoiceState("ready", "Mic blocked");
  }
}

function _encodeMonoWav16k(floatSamples, sampleRate) {
  const targetRate = 16000;
  let samples = floatSamples;
  if (sampleRate !== targetRate) {
    const ratio = sampleRate / targetRate;
    const newLen = Math.max(1, Math.round(floatSamples.length / ratio));
    samples = new Float32Array(newLen);
    for (let i = 0; i < newLen; i++) {
      const idx = i * ratio;
      const i0 = Math.floor(idx);
      const i1 = Math.min(floatSamples.length - 1, i0 + 1);
      const frac = idx - i0;
      samples[i] = floatSamples[i0] * (1 - frac) + floatSamples[i1] * frac;
    }
  }

  // Trim leading & trailing silence (< 0.002) with 80ms padding, but skip if < 0.35s remains
  const padSamples = Math.round(targetRate * 0.08);
  const minKeepSamples = Math.round(targetRate * 0.35);
  let startIdx = 0;
  let endIdx = samples.length - 1;
  while (startIdx < samples.length && Math.abs(samples[startIdx]) < 0.002) startIdx++;
  while (endIdx > startIdx && Math.abs(samples[endIdx]) < 0.002) endIdx--;
  if (startIdx < endIdx) {
    startIdx = Math.max(0, startIdx - padSamples);
    endIdx = Math.min(samples.length - 1, endIdx + padSamples);
    if ((endIdx - startIdx + 1) >= minKeepSamples) {
      samples = samples.subarray(startIdx, endIdx + 1);
    }
  }

  const buffer = new ArrayBuffer(44 + samples.length * 2);
  const view = new DataView(buffer);
  const writeStr = (offset, str) => {
    for (let i = 0; i < str.length; i++) view.setUint8(offset + i, str.charCodeAt(i));
  };

  writeStr(0, "RIFF");
  view.setUint32(4, 36 + samples.length * 2, true);
  writeStr(8, "WAVE");
  writeStr(12, "fmt ");
  view.setUint32(16, 16, true); // PCM chunk size
  view.setUint16(20, 1, true); // PCM format
  view.setUint16(22, 1, true); // Mono
  view.setUint32(24, targetRate, true); // Sample rate 16000 Hz
  view.setUint32(28, targetRate * 2, true); // Byte rate
  view.setUint16(32, 2, true); // Block align
  view.setUint16(34, 16, true); // Bits per sample
  writeStr(36, "data");
  view.setUint32(40, samples.length * 2, true);

  let offset = 44;
  for (let i = 0; i < samples.length; i++, offset += 2) {
    const s = Math.max(-1, Math.min(1, samples[i]));
    view.setInt16(offset, s < 0 ? s * 0x8000 : s * 0x7fff, true);
  }
  return new Blob([buffer], { type: "audio/wav" });
}

async function _convertBlobToWav16k(rawBlob) {
  const arrayBuf = await rawBlob.arrayBuffer();
  const AudioCtx = window.AudioContext || window.webkitAudioContext;
  const ctx = audioContext || new AudioCtx();
  const decoded = await ctx.decodeAudioData(arrayBuf.slice(0));
  const numChannels = decoded.numberOfChannels || 1;
  const len = decoded.length;
  const mono = new Float32Array(len);
  for (let ch = 0; ch < numChannels; ch++) {
    const chData = decoded.getChannelData(ch);
    for (let i = 0; i < len; i++) {
      mono[i] += chData[i] / numChannels;
    }
  }
  return _encodeMonoWav16k(mono, decoded.sampleRate);
}

function _inspectWavHeader(wavBlob, sampleCount, peakAbs) {
  return {
    wavSize: wavBlob.size,
    mimeType: wavBlob.type,
    riff: "RIFF",
    wave: "WAVE",
    sampleRate: 16000,
    channels: 1,
    bitsPerSample: 16,
    sampleCount,
    peakAbs: Number(peakAbs.toFixed(5)),
    isSilent: peakAbs < 0.001,
  };
}

function _beginUtteranceRecording(now) {
  if (!mediaStream || isSessionCompleted || isRecordingUtterance) return;
  recordedChunks = [];
  const mimeType = _pickSupportedMimeType();
  mediaRecorder = mimeType ? new MediaRecorder(mediaStream, { mimeType }) : new MediaRecorder(mediaStream);
  speechStartedAt = now;
  lastSpeechAt = now;
  activeSpeechMs = VAD_ONSET_FRAMES * 80; // Count sustained onset frames (160ms)
  isRecordingUtterance = true;
  _diagLog("recorder_start", { mimeType: mimeType || "default", state: mediaRecorder.state });

  mediaRecorder.ondataavailable = (e) => {
    if (e.data && e.data.size > 0) recordedChunks.push(e.data);
  };
  mediaRecorder.onstop = async () => {
    const segmentSpeechMs = activeSpeechMs;
    const durationMs = Date.now() - speechStartedAt;
    isRecordingUtterance = false;
    activeSpeechMs = 0;
    const rawBlob = new Blob(recordedChunks, { type: mimeType || "audio/webm" });
    recordedChunks = [];
    _diagLog("recorder_stop", {
      state: mediaRecorder ? mediaRecorder.state : "stopped",
      durationMs,
      rawBlobSize: rawBlob.size,
      segmentSpeechMs,
    });

    // Discard tiny clicks/noise (< 1.5 KB or < 350ms active speech) or post-completion segments
    if (rawBlob.size < 1500 || segmentSpeechMs < MIN_ACTIVE_SPEECH_MS || isSessionCompleted) {
      const reason = isSessionCompleted
        ? "session_completed"
        : rawBlob.size < 1500
          ? "size_below_1500"
          : "below_min_active_speech_ms";
      _diagLog("segment_discarded", { reason, rawBlobSize: rawBlob.size, segmentSpeechMs, durationMs });
      return;
    }

    try {
      setVoiceState("processing", "Encoding WAV");
      const wavBlob = await _convertBlobToWav16k(rawBlob);
      // Inspect converted WAV header & peak amplitude without logging raw audio
      const hdrBuf = await wavBlob.slice(0, 44).arrayBuffer();
      const hdrView = new DataView(hdrBuf);
      const riff = String.fromCharCode(hdrView.getUint8(0), hdrView.getUint8(1), hdrView.getUint8(2), hdrView.getUint8(3));
      const wave = String.fromCharCode(hdrView.getUint8(8), hdrView.getUint8(9), hdrView.getUint8(10), hdrView.getUint8(11));
      const wavMeta = {
        riff,
        wave,
        channels: hdrView.getUint16(22, true),
        sampleRate: hdrView.getUint32(24, true),
        bitsPerSample: hdrView.getUint16(34, true),
        wavSize: wavBlob.size,
        mimeType: wavBlob.type,
        durationMs,
      };
      // Check non-silence on PCM samples
      const pcmBuf = await wavBlob.slice(44).arrayBuffer();
      const pcmView = new Int16Array(pcmBuf);
      let peakPcm = 0;
      for (let i = 0; i < pcmView.length; i += 4) {
        const a = Math.abs(pcmView[i]);
        if (a > peakPcm) peakPcm = a;
      }
      wavMeta.peakPcm = peakPcm;
      wavMeta.isSilent = peakPcm < 32;
      _diagLog("wav_converted", wavMeta);

      sequenceCounter += 1;
      enqueueAudioUpload(wavBlob, `seq_${sequenceCounter}`);
    } catch (convErr) {
      console.warn("Audio WAV conversion failed:", convErr);
      _diagLog("wav_conversion_failed", { error: convErr?.message || String(convErr) });
      liveTranscriptEl.textContent = "Audio conversion failed. Please speak again or use text fallback.";
      setVoiceState("clarification", "Audio error");
    }
  };
  mediaRecorder.start(200);
}

function _finishUtteranceRecording() {
  if (mediaRecorder && mediaRecorder.state === "recording") {
    mediaRecorder.stop();
  }
}

// Legacy receive-page push-to-talk (Noisy Hall Mode)
async function legacyPushToTalkBegin() {
  if (!noisyHallMode) return;
  if (activeAsrEngine !== "sarvam") {
    if (!isRecognitionActive && speechRecognition) {
      isRecognitionActive = true;
      speechRecognition.lang = currentLanguage;
      try { speechRecognition.start(); } catch (_e) {}
    }
    return;
  }
  if (!isRecognitionActive) await startSarvamAudioPipeline();
  if (!isRecognitionActive || isSessionCompleted) return;
  if (!isRecordingUtterance) {
    playEarcon("open");
    _beginUtteranceRecording(Date.now());
  }
}

function legacyPushToTalkEnd() {
  if (!noisyHallMode) return;
  if (activeAsrEngine !== "sarvam") {
    if (isRecognitionActive && speechRecognition) {
      isRecognitionActive = false;
      try { speechRecognition.stop(); } catch (_e) {}
    }
    return;
  }
  if (isRecordingUtterance) _finishUtteranceRecording();
}

function stopSarvamAudioPipeline(nextState = "ready", nextLabel = "Voice paused") {
  isRecognitionActive = false;
  if (_handsFreeAutoStopTimer) {
    clearTimeout(_handsFreeAutoStopTimer);
    _handsFreeAutoStopTimer = null;
  }
  playEarcon("blip");
  micBtn.classList.remove("active");
  if (vadTimerId) {
    clearInterval(vadTimerId);
    vadTimerId = null;
  }
  _finishUtteranceRecording();
  setVoiceState(nextState, nextLabel);
}

function stopAllVoiceCaptureOnComplete() {
  isSessionCompleted = true;
  audioUploadQueue.length = 0;
  if (activeUploadController) {
    try { activeUploadController.abort(); } catch (e) {}
    activeUploadController = null;
  }
  stopSarvamAudioPipeline("completed", "Completed");
  if (speechRecognition) {
    try { speechRecognition.stop(); } catch (e) {}
  }
  globalCommandModeActive = false;
}

function canUploadVoiceAudio() {
  return !isSessionCompleted || Boolean(globalCommandModeActive) || Boolean(activeFormWorkflowId);
}

function enqueueAudioUpload(blob, sequenceId) {
  if (!canUploadVoiceAudio()) return;
  audioUploadQueue.push({ blob, sequenceId });
  if (!isUploadingAudio) {
    _drainAudioQueue();
  }
}

async function _drainAudioQueue() {
  isUploadingAudio = true;
  while (audioUploadQueue.length > 0 && canUploadVoiceAudio()) {
    const item = audioUploadQueue.shift();
    await uploadAudioWithRetry(item.blob, item.sequenceId, 2);
  }
  isUploadingAudio = false;
}

async function uploadAudioWithRetry(blob, sequenceId, retriesLeft) {
  if (!canUploadVoiceAudio()) return;

  if ((!currentSessionId || isSessionCompleted) && activeFormWorkflowId) {
    setVoiceState("processing", "Form Voice");
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), 12000);
    try {
      const formData = new FormData();
      formData.append("audio", blob, "utterance.wav");
      formData.append("workflow_session_id", activeFormWorkflowId);
      formData.append("sequence_id", sequenceId);
      formData.append("language", "unknown");
      const res = await fetch("/api/voice/workflow/audio", {
        method: "POST",
        body: formData,
        signal: controller.signal,
      });
      clearTimeout(timeoutId);
      if (res.ok) {
        const data = await res.json();
        applyFormWorkflowResponse(data);
        if (isRecognitionActive && !isSystemSpeaking) {
          setVoiceState("listening", "Listening");
        }
        return;
      }
      if (res.status === 503 || res.status === 400 || res.status === 413) {
        _switchToWebSpeechFallback(`Sarvam ASR error (HTTP ${res.status}).`);
        return;
      }
    } catch (err) {
      clearTimeout(timeoutId);
      setGlobalMicState("error", "Error");
      return;
    }
    return;
  }

  if ((!currentSessionId || isSessionCompleted) && globalCommandModeActive) {
    setVoiceState("processing", "Command");
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), 12000);
    try {
      const formData = new FormData();
      formData.append("audio", blob, "utterance.wav");
      formData.append("current_page", currentPageName);
      if (currentGRNId) formData.append("selected_grn_id", currentGRNId);
      formData.append("language", "unknown");
      const res = await fetch("/api/voice/command-audio", {
        method: "POST",
        body: formData,
        signal: controller.signal,
      });
      clearTimeout(timeoutId);
      if (res.ok) {
        const data = await res.json();
        if (data?.empty_asr || data?.command?.intent === "empty") {
          showGlobalVoiceBanner("No speech detected", "No speech detected — check mic/Bluetooth or tap to retry.");
        }
        await executeGlobalCommandResponse(data);
        if (isRecognitionActive && !isSystemSpeaking) {
          setVoiceState("listening", "Listening");
        }
        return;
      }
      if (res.status === 503 || res.status === 400 || res.status === 413) {
        _switchToWebSpeechFallback(`Sarvam ASR error (HTTP ${res.status}).`);
        return;
      }
    } catch (err) {
      clearTimeout(timeoutId);
      setGlobalMicState("error", "Error");
      showGlobalVoiceBanner("Network timeout", "Voice command timed out — tap Retry or use dictation input.");
      showVoiceRetryBanner("Voice command timed out over network.", () => {
        document.getElementById("fallback-text-input")?.focus();
      });
      return;
    }
    return;
  }

  if (!currentSessionId) {
    await startReceivingSession();
  }

  for (let attempt = 0; attempt <= retriesLeft; attempt++) {
    if (isSessionCompleted) return;
    setVoiceState("processing", attempt === 0 ? "Uploading" : "Retrying");
    const controller = new AbortController();
    activeUploadController = controller;
    const timeoutId = setTimeout(() => controller.abort(), 12000);

    try {
      const formData = new FormData();
      formData.append("audio", blob, "utterance.wav");
      formData.append("session_id", currentSessionId);
      formData.append("sequence_id", sequenceId);
      // Always use automatic code-mixed detection for Sarvam Saaras v4
      formData.append("language", "unknown");

      setVoiceState("processing", "Transcribing");
      _diagLog("upload_start", {
        sessionId: currentSessionId,
        sequenceId,
        attempt: attempt + 1,
        blobSize: blob.size,
        mimeType: blob.type,
      });
      const res = await fetch("/api/receiving/audio", {
        method: "POST",
        body: formData,
        signal: controller.signal,
      });
      clearTimeout(timeoutId);
      if (activeUploadController === controller) activeUploadController = null;

      if (isSessionCompleted) return;

      if (res.ok) {
        const data = await res.json();
        _diagLog("upload_complete", {
          status: res.status,
          sessionId: currentSessionId,
          sequenceId,
          emptyAsr: Boolean(data.empty_asr || data.transcript === ""),
          state: data.state,
          detectedLanguage: data.detected_language,
          latencyMs: data.latency_ms,
          backendTimings: data.timings || null,
        });
        if (isSessionCompleted) return;

        // Empty ASR transcript: show clear visible banner instead of silent failure
        if ((data.empty_asr || data.transcript === "") && data.state !== "COMPLETED") {
          liveTranscriptEl.textContent = "No speech detected — tap mic to retry";
          showGlobalVoiceBanner("No speech detected", "No speech detected — check mic/Bluetooth or tap to retry.");
          if (isRecognitionActive && !isSystemSpeaking) {
            setVoiceState("listening", "Listening");
          }
          return;
        }

        if (data.transcript) {
          liveTranscriptEl.textContent = `"${data.transcript}"`;
        }
        setVoiceState("processing", "Understanding Tamil/English speech...");
        processStateUpdate(data);
        return;
      }

      _diagLog("upload_http_error", { status: res.status, sessionId: currentSessionId, sequenceId, attempt: attempt + 1 });
      if ((res.status === 503 || res.status === 400 || res.status === 413) && attempt === retriesLeft) {
        let errDetail = `HTTP ${res.status}`;
        try {
          const errJson = await res.json();
          errDetail = errJson?.detail?.message || errJson?.detail || errDetail;
        } catch (e) {}
        _switchToWebSpeechFallback(`Sarvam ASR error (${errDetail}).`);
        return;
      }
    } catch (err) {
      clearTimeout(timeoutId);
      if (activeUploadController === controller) activeUploadController = null;
      if (isSessionCompleted || err?.name === "AbortError" && isSessionCompleted) return;
      console.warn(`Audio upload attempt ${attempt + 1} failed:`, err);
      if (attempt === retriesLeft) {
        showVoiceRetryBanner("Voice upload timed out over 4G/Wi-Fi.", () => {
          sendBlobToSarvam(blob, sequenceId, 0);
        });
        _switchToWebSpeechFallback("Network timeout during Sarvam transcription.");
        return;
      }
    }
  }
}

function _switchToWebSpeechFallback(reasonText = "Sarvam ASR unavailable.") {
  stopSarvamAudioPipeline();
  activeAsrEngine = "web_speech";
  const fallbackLang = currentLanguage || "ta-IN";
  if (asrEngineBadgeEl) {
    asrEngineBadgeEl.textContent = `Fallback: Web Speech (${fallbackLang})`;
    asrEngineBadgeEl.classList.add("is-fallback");
  }
  liveTranscriptEl.textContent = `${reasonText} Switched visibly to Web Speech (${fallbackLang}) — use Language selector or text fallback.`;
  setVoiceState("clarification", "Fallback active");
}

// ----------------- Web Speech Recognition (Fallback) -----------------

function initSpeechRecognition() {
  const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SpeechRecognition) {
    if (!sarvamConfigured) {
      liveTranscriptEl.textContent = "Speech recognition unavailable in this browser. Use text fallback.";
    }
    return;
  }

  speechRecognition = new SpeechRecognition();
  speechRecognition.continuous = true;
  speechRecognition.interimResults = true;
  speechRecognition.lang = currentLanguage;

  speechRecognition.onstart = () => {
    isRecognitionActive = true;
    playEarcon("open");
    micBtn.classList.add("active");
    if (!isSystemSpeaking) {
      setVoiceState("listening", "Listening");
    }
  };

  speechRecognition.onend = () => {
    if (isSystemSpeaking) {
      // Intentionally paused during TTS playback; _resumeMicAfterTts will restart
      return;
    }
    if (isRecognitionActive && activeAsrEngine === "web_speech") {
      try { speechRecognition.start(); } catch(e) {}
    } else {
      micBtn.classList.remove("active");
      setVoiceState("ready", "Voice paused");
    }
  };

  speechRecognition.onerror = (event) => {
    console.warn("Speech recognition error:", event.error);
    if (event.error === "not-allowed" || event.error === "service-not-allowed") {
      liveTranscriptEl.textContent = "Microphone access denied. Please allow microphone permission or use text fallback.";
      isRecognitionActive = false;
      micBtn.classList.remove("active");
      setVoiceState("ready", "Mic blocked");
    } else if (event.error === "audio-capture") {
      liveTranscriptEl.textContent = "No microphone detected. Check audio input device.";
      isRecognitionActive = false;
      micBtn.classList.remove("active");
      setVoiceState("ready", "No mic");
    } else if (event.error === "network") {
      liveTranscriptEl.textContent = "Speech network error. Retrying while keeping session...";
      setVoiceState("clarification", "Reconnecting");
    }
  };

  speechRecognition.onresult = (event) => {
    if (isSystemSpeaking || isSessionCompleted) return;
    let interim = "";
    let finalTranscript = "";

    for (let i = event.resultIndex; i < event.results.length; ++i) {
      if (event.results[i].isFinal) {
        finalTranscript += event.results[i][0].transcript;
      } else {
        interim += event.results[i][0].transcript;
      }
    }

    if (interim) {
      liveTranscriptEl.textContent = `"${interim}"`;
    }

    if (finalTranscript.trim()) {
      liveTranscriptEl.textContent = `"${finalTranscript.trim()}"`;
      handleSpokenInput(finalTranscript.trim(), "web_speech");
    }
  };
}

function toggleSpeechRecognition() {
  if (noisyHallMode && Date.now() - _pttLastPointerActionAt < 700) return;
  if (noisyHallMode) {
    const capturing = activeAsrEngine === "sarvam" ? isRecordingUtterance : isRecognitionActive;
    if (capturing) legacyPushToTalkEnd();
    else legacyPushToTalkBegin();
    return;
  }
  if (activeAsrEngine === "sarvam") {
    if (isRecognitionActive) {
      stopSarvamAudioPipeline();
    } else {
      startSarvamAudioPipeline();
    }
    return;
  }

  if (!speechRecognition) return;
  if (isRecognitionActive) {
    isRecognitionActive = false;
    speechRecognition.stop();
  } else {
    isRecognitionActive = true;
    speechRecognition.lang = currentLanguage;
    try {
      speechRecognition.start();
    } catch (e) {
      console.warn("Start error:", e);
    }
  }
}

// ----------------- Conversational Receiving Logic -----------------

async function startReceivingSession() {
  isSessionCompleted = false;
  currentGRNId = null;
  _resetEvidenceState();
  audioUploadQueue.length = 0;
  currentLanguage = langSelectEl.value;
  try {
    const res = await fetch("/api/receiving/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ language: currentLanguage })
    });
    const data = await res.json();
    currentSessionId = data.session_id;

    sessionBadgeEl.textContent = `Session ${currentSessionId}`;
    setVoiceState("listening", "Listening");
    updatePrompt(data.prompt, "System question");
    stepIndicatorEl.textContent = `${data.state}`;

    // Auto-engage mic once
    if (!isRecognitionActive && !noisyHallMode) {
      if (activeAsrEngine === "sarvam") {
        await startSarvamAudioPipeline();
      } else if (speechRecognition) {
        toggleSpeechRecognition();
      }
    }
  } catch (err) {
    console.error("Failed to start session:", err);
  }
}

async function handleSpokenInput(transcript, engineOverride = null) {
  if ((!currentSessionId || isSessionCompleted) && activeFormWorkflowId) {
    setVoiceState("processing", "Understanding Tamil/English speech...");
    sequenceCounter += 1;
    const seqId = `wf_txt_${sequenceCounter}`;
    try {
      const res = await fetch("/api/voice/workflow/utterance", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          workflow_session_id: activeFormWorkflowId,
          transcript: transcript,
          language: currentLanguage,
          sequence_id: seqId,
        }),
      });
      if (res.ok) {
        const data = await res.json();
        applyFormWorkflowResponse(data);
      }
    } catch (err) {
      setGlobalMicState("error", "Error");
    }
    if (isRecognitionActive && !isSystemSpeaking) {
      setVoiceState("listening", "Listening");
    }
    return;
  }

  if (!currentSessionId || isSessionCompleted) {
    setVoiceState("processing", "Understanding Tamil/English speech...");
    try {
      const res = await fetch("/api/voice/command", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          transcript: transcript,
          current_page: currentPageName,
          selected_grn_id: currentGRNId,
          language: currentLanguage,
        }),
      });
      if (res.ok) {
        const data = await res.json();
        if (data?.empty_asr || data?.command?.intent === "empty") {
          showGlobalVoiceBanner("No speech detected", "No speech detected — check mic/Bluetooth or tap to retry.");
        }
        await executeGlobalCommandResponse(data);
      }
    } catch (err) {
      setGlobalMicState("error", "Error");
      showGlobalVoiceBanner("Error", "Failed to execute voice command.");
    }
    if (isRecognitionActive && !isSystemSpeaking) {
      setVoiceState("listening", "Listening");
    }
    return;
  }

  setVoiceState("processing", "Understanding");
  const zlmHeard = document.getElementById("zlm-heard");
  if (zlmHeard && transcript) zlmHeard.textContent = `"${transcript}"`;
  sequenceCounter += 1;
  const seqId = `txt_${sequenceCounter}`;
  try {
    const res = await fetch("/api/receiving/utterance", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        session_id: currentSessionId,
        transcript: transcript,
        language: currentLanguage,
        asr_engine: engineOverride || activeAsrEngine,
        sequence_id: seqId
      })
    });
    const data = await res.json();
    processStateUpdate(data);
  } catch (err) {
    console.error("Utterance processing error:", err);
    setVoiceState(isRecognitionActive ? "listening" : "ready", isRecognitionActive ? "Listening" : "Ready");
  }
}

function processStateUpdate(data) {
  if (isSessionCompleted) return;
  updateLatencyPill(data?.timing_ms);
  if (data?.ui_action) {
    handleVoiceUiAction(data.ui_action);
    updatePrompt(data.prompt || "Action ready", "Voice Action");
    return;
  }
  if (data?.latency_path === "fast_deterministic") {
    playEarcon("blip");
  }

  updatePrompt(data.prompt, `System (${data.state})`);
  stepIndicatorEl.textContent = `${data.state}`;

  const stateMap = {
    IDLE: ["ready", "Ready"],
    SELECT_SUPPLIER: ["listening", "Listening"],
    CONFIRM_ORDER: ["clarification", "Clarification"],
    RECEIVING_ITEM: ["listening", "Listening"],
    CONFIRM_ITEM: ["verification", "Verification"],
    REVIEW_SUMMARY: ["verification", "Verification"],
    COMPLETED: ["completed", "Completed"],
  };
  const mapped = stateMap[data.state] || ["listening", "Listening"];
  setVoiceState(mapped[0], mapped[1]);

  if (data.transcript) {
    const zlmHeard = document.getElementById("zlm-heard");
    if (zlmHeard) zlmHeard.textContent = `"${data.transcript}"`;
  }
  if (data.unit_math) {
    const zlmExt = document.getElementById("zlm-extracted");
    if (zlmExt) {
      const m = data.unit_math;
      zlmExt.textContent = `${m.container_count || 0} × ${m.units_per_container || 0} + ${m.loose_units || 0} loose | ${m.damaged_units || 0} damaged`;
    }
  }

  if (data.session) {
    renderSessionState(data.session);
  }

  if (data.summary) {
    renderReconciliation(data.summary);
  }

  if (data.grn_id) {
    currentGRNId = data.grn_id;
    btnViewGRN.classList.remove("hidden");
    const exportBtn = document.getElementById("btn-export-erp-current");
    if (exportBtn) {
      exportBtn.disabled = false;
      exportBtn.title = "Export TallyPrime XML & Zoho/RazorpayX AP JSON";
    }
    loadGRNHistory();
  }

  if (data.state === "COMPLETED") {
    stopAllVoiceCaptureOnComplete();
    _diagLog("session_completed", { sessionId: currentSessionId, grnId: data.grn_id || null });
  }
}

function updatePrompt(text, sub = "System Directive") {
  promptMainEl.textContent = text;
  promptSubEl.textContent = sub;
  speakSystemPrompt(text);
}

function renderSessionState(sess) {
  if (sess.po_number) {
    emptyStateEl.classList.add("hidden");
    orderDetailsEl.classList.remove("hidden");
    metaSupplierEl.textContent = sess.supplier_name || "-";
    metaPOEl.textContent = sess.po_number || "-";
    metaProgressEl.textContent = `${sess.current_item_index} / ${sess.total_items} items`;

    // Render items table
    itemsTableBodyEl.innerHTML = "";
    sess.order_items.forEach((item, idx) => {
      const isInspecting = (idx === sess.current_item_index && sess.state.includes("ITEM"));
      const isDone = (idx < sess.current_item_index);
      const rec = sess.received_records[idx] || {};

      const row = document.createElement("tr");
      if (isInspecting) row.className = "active-item";

      let statusBadge = `<span class="status-badge badge-pending">PENDING</span>`;
      if (isInspecting) statusBadge = `<span class="status-badge badge-inspecting">INSPECTING</span>`;
      else if (isDone) {
        statusBadge = (rec.damaged_qty > 0 || rec.missing_qty > 0)
          ? `<span class="status-badge badge-discrepancy">DISCREPANCY</span>`
          : `<span class="status-badge badge-clean">VERIFIED</span>`;
      }

      const invoicedQty = item.invoiced_qty !== undefined ? item.invoiced_qty : item.expected_qty;
      row.innerHTML = `
        <td data-label="Status">${statusBadge}</td>
        <td data-label="Item"><strong>${item.item_name}</strong></td>
        <td class="num" data-label="Ordered">${item.expected_qty} ${item.unit}</td>
        <td class="num" data-label="Invoiced">${invoicedQty} ${item.unit}</td>
        <td class="num" data-label="Received">${rec.received_qty !== undefined ? `${rec.received_qty} ${item.unit}` : "-"}</td>
        <td class="num val-danger" data-label="Damaged">${rec.damaged_qty !== undefined ? rec.damaged_qty : "-"}</td>
        <td class="num val-warning" data-label="Missing">${rec.missing_qty !== undefined ? rec.missing_qty : "-"}</td>
        <td class="num" data-label="Unit price">₹${item.unit_price.toFixed(2)}</td>
      `;
      itemsTableBodyEl.appendChild(row);
    });
  }
}

function renderReconciliation(summary) {
  metricAcceptedEl.textContent = `₹${summary.total_accepted_value.toLocaleString("en-IN", {minimumFractionDigits: 2})}`;
  metricDamagedEl.textContent = `₹${summary.total_damage_cost.toLocaleString("en-IN", {minimumFractionDigits: 2})}`;
  metricShortageEl.textContent = `₹${summary.total_shortage_cost.toLocaleString("en-IN", {minimumFractionDigits: 2})}`;
  debitAmountEl.textContent = `₹${summary.suggested_debit_note_amount.toLocaleString("en-IN", {minimumFractionDigits: 2})}`;

  if (summary.suggested_debit_note_amount > 0) {
    if (debitNoteBoxEl) debitNoteBoxEl.classList.add("has-discrepancy");
    if (reconciliationBadgeEl) reconciliationBadgeEl.textContent = "Discrepancy";
    debitReasonEl.textContent = `Deduction applied for damaged goods (₹${summary.total_damage_cost.toFixed(2)}) and missing goods (₹${summary.total_shortage_cost.toFixed(2)})`;
  } else {
    if (debitNoteBoxEl) debitNoteBoxEl.classList.remove("has-discrepancy");
    if (reconciliationBadgeEl) reconciliationBadgeEl.textContent = "Clean";
    debitReasonEl.textContent = "Clean delivery with no supplier deductions";
  }

  const zlmRec = document.getElementById("zlm-reconcile");
  if (zlmRec) {
    const billedVal = (summary.total_accepted_value || 0) + (summary.total_damage_cost || 0) + (summary.total_shortage_cost || 0);
    const disputedVal = summary.suggested_debit_note_amount || 0;
    zlmRec.textContent = `Billed: ₹${billedVal.toLocaleString("en-IN", { minimumFractionDigits: 2 })} | Shortage: ₹${(summary.total_shortage_cost || 0).toFixed(2)} | Damaged: ₹${(summary.total_damage_cost || 0).toFixed(2)} | Disputed Value: ₹${disputedVal.toLocaleString("en-IN", { minimumFractionDigits: 2 })}`;
  }
}

// ----------------- Reports & PO Creation -----------------

function openCurrentGRNReport() {
  if (!currentGRNId) return;
  reportIframe.setAttribute("data-grn-id", currentGRNId);
  reportIframe.setAttribute("data-grn-number", currentGRNId);
  reportIframe.src = `/api/grns/${currentGRNId}/html`;
  modalReport.classList.remove("hidden");
}

let _ledgerFilter = "all";

window.setLedgerFilter = function(mode) {
  _ledgerFilter = mode === "credit_notes" ? "credit_notes" : "all";
  document.getElementById("btn-ledger-filter-all")?.classList.toggle("active", _ledgerFilter === "all");
  document.getElementById("btn-ledger-filter-credit")?.classList.toggle("active", _ledgerFilter === "credit_notes");
  loadGRNHistory();
};

window.settleGRN = async function(grnId) {
  if (!grnId) return;
  try {
    const res = await fetch(`/api/grns/${encodeURIComponent(grnId)}/settle`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    });
    if (!res.ok) {
      _setDockLiveCaption("Failed to settle credit note");
      return;
    }
    _setDockLiveCaption("Credit note settled");
    await loadGRNHistory();
  } catch (e) {
    _setDockLiveCaption("Settlement failed");
  }
};

window.remindGRN = async function(grnId) {
  if (!grnId) return;
  try {
    const res = await fetch(`/api/grns/${encodeURIComponent(grnId)}/remind`, { method: "POST" });
    if (!res.ok) {
      _setDockLiveCaption("Failed to send reminder");
      return;
    }
    const data = await res.json();
    if (data.wa_url) {
      window.open(data.wa_url, "_blank", "noopener");
    }
    _setDockLiveCaption(`Reminder #${data.reminder_count} logged`);
    await loadGRNHistory();
  } catch (e) {
    _setDockLiveCaption("Reminder failed");
  }
};

async function loadGRNHistory() {
  const dashRecentEl = document.getElementById("dash-recent-grns");
  try {
    const [res, cnRes] = await Promise.all([
      fetch("/api/grns", { cache: "no-store" }),
      fetch("/api/credit-notes/summary", { cache: "no-store" }).catch(() => null),
    ]);
    const grns = await res.json();
    if (cnRes && cnRes.ok) {
      const cn = await cnRes.json();
      const cnTotalEl = document.getElementById("ledger-credit-total");
      const cnCountEl = document.getElementById("ledger-credit-count");
      if (cnTotalEl) {
        cnTotalEl.textContent = `₹${Number(cn.total_pending_inr || 0).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
      }
      if (cnCountEl) {
        cnCountEl.textContent = String(cn.pending_count ?? 0);
      }
    }

    // Populate Dockside Overview KPIs & compact 3-row Recent Receipts
    const disputedEl = document.getElementById("dockside-disputed-total");
    const openClaimsEl = document.getElementById("dockside-open-claims");
    const dockRecentEl = document.getElementById("dockside-recent-list");
    const openGrns = grns.filter((g) => (g.dispute_status || (g.total_discrepancy_value > 0 ? "OPEN" : "NONE")) === "OPEN");
    const totalPendingDisputed = openGrns.reduce((acc, g) => acc + Number(g.total_discrepancy_value || 0), 0);
    if (disputedEl) {
      disputedEl.textContent = `₹${totalPendingDisputed.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
    }
    if (openClaimsEl) {
      openClaimsEl.textContent = String(openGrns.length);
    }
    if (dockRecentEl) {
      if (grns.length === 0) {
        dockRecentEl.innerHTML = `<div class="dockside-recent-empty">No receipts recorded yet.</div>`;
      } else {
        dockRecentEl.innerHTML = grns.slice(0, 3).map((g) => {
          const dispVal = Number(g.total_discrepancy_value || 0);
          const isClean = dispVal === 0;
          const status = g.dispute_status || (isClean ? "CLEAN" : "OPEN");
          const badgeClass = isClean ? "badge-clean" : "badge-discrepancy";
          const safeId = String(g.id || "").replace(/'/g, "\\'");
          const safeNum = String(g.grn_number || "").replace(/'/g, "\\'");
          return `
            <button type="button" class="dockside-recent-row" onclick="viewSpecificGRN('${safeId}', '${safeNum}')">
              <span class="dockside-row-main">
                <span class="dockside-row-supplier">${g.supplier_name || "Supplier"}</span>
                <span class="dockside-row-sub">${g.grn_number || ""}</span>
              </span>
              <span class="dockside-row-right">
                <span class="status-badge ${badgeClass}">${status}</span>
                <span class="dockside-row-amt ${isClean ? "" : "val-danger"}">₹${dispVal.toLocaleString("en-IN", { minimumFractionDigits: 2 })}</span>
              </span>
            </button>
          `;
        }).join("");
      }
    }
    if (dashRecentEl) {
      if (grns.length === 0) {
        dashRecentEl.innerHTML = `
          <div class="empty-state-compact">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>
            <p>No deliveries recorded yet.</p>
            <button class="btn btn-sm btn-primary" id="btn-dash-first-dyn" type="button">Start your first delivery</button>
          </div>
        `;
        document.getElementById("btn-dash-first-dyn")?.addEventListener("click", () => navigateTo("receive"));
      } else {
        dashRecentEl.innerHTML = grns.slice(0, 5).map((g) => {
          const isClean = g.total_discrepancy_value === 0;
          const badge = isClean
            ? `<span class="status-badge badge-clean">CLEAN</span>`
            : `<span class="status-badge badge-discrepancy">DISCREPANCY MEMO</span>`;
          return `
            <div class="dash-grn-item">
              <div class="dash-grn-left">
                <span class="dash-grn-num">${g.grn_number} · ${g.po_number}</span>
                <span class="dash-grn-supplier">${g.supplier_name}</span>
              </div>
              <div class="dash-grn-right">
                ${badge}
                <div class="dash-grn-date">${g.received_date}</div>
              </div>
            </div>
          `;
        }).join("");
      }
    }

    const visibleGrns = _ledgerFilter === "credit_notes"
      ? grns.filter((g) => Number(g.total_discrepancy_value || 0) > 0 && ((g.dispute_status || "OPEN") === "OPEN" || (g.supplier_ack_status || "PENDING") !== "ACKNOWLEDGED"))
      : grns;

    if (visibleGrns.length === 0) {
      grnListEmpty.classList.remove("hidden");
      grnTable.classList.add("hidden");
      return;
    }

    grnListEmpty.classList.add("hidden");
    grnTable.classList.remove("hidden");
    grnTableBody.innerHTML = "";

    visibleGrns.forEach(g => {
      const tr = document.createElement("tr");
      const isClean = g.total_discrepancy_value === 0;
      const disputeSt = g.dispute_status || (isClean ? "NONE" : "OPEN");
      const isSettled = disputeSt === "SETTLED";
      const ackSt = (g.supplier_ack_status || "PENDING").toUpperCase();
      const claimRaw = (g.claim_type || "SHORTAGE").toUpperCase();
      const claimShort = claimRaw === "EXPIRED_RETURN" ? "EXPIRED" : (claimRaw === "DAMAGED_RETURN" ? "DAMAGED" : "SHORTAGE");
      const claimCls = claimRaw === "EXPIRED_RETURN" ? "claim-expired" : (claimRaw === "DAMAGED_RETURN" ? "claim-damaged" : "claim-shortage");
      const claimPill = !isClean ? `<span class="claim-type-pill ${claimCls}">${claimShort}</span>` : "";
      const isUnacked = !isClean && !isSettled && ackSt !== "ACKNOWLEDGED" && disputeSt !== "RESOLVED";
      const canSettle = !isClean && !isSettled && disputeSt !== "RESOLVED";
      const daysPending = Number(g.days_pending || 0);
      const agingPill = isUnacked ? `<span class="aging-pill">${daysPending === 0 ? "0d" : `${daysPending}d pending`}</span>` : "";
      const remindBtn = `${isUnacked ? `<button class="btn btn-sm btn-remind" type="button" onclick="remindGRN('${g.id}')">Remind${g.reminder_count ? ` (${g.reminder_count})` : ""}</button>` : ""}${canSettle ? `<button class="btn btn-sm btn-settle" type="button" onclick="settleGRN('${g.id}')">Settle</button>` : ""}`;
      const statusBadge = isClean
        ? `<span class="status-badge badge-clean">CLEAN</span>`
        : (isSettled
          ? `<span class="status-badge badge-clean">SETTLED</span>`
          : `<button type="button" class="status-badge badge-discrepancy dispute-toggle-btn" onclick="toggleGRNDispute('${g.id}', '${disputeSt === "OPEN" ? "RESOLVED" : "OPEN"}')" title="Tap to toggle OPEN / RESOLVED">${disputeSt}</button>${agingPill}`);

      tr.innerHTML = `
        <td data-label="GRN number"><strong>${g.grn_number}</strong> ${claimPill}</td>
        <td class="mono" data-label="PO number">${g.po_number}</td>
        <td data-label="Supplier">${g.supplier_name}</td>
        <td data-label="Date">${g.received_date}</td>
        <td class="num val-positive" data-label="Accepted value">₹${g.total_accepted_value.toLocaleString('en-IN', {minimumFractionDigits: 2})}</td>
        <td class="num ${isClean ? '' : 'val-danger'}" data-label="Discrepancy">₹${g.total_discrepancy_value.toLocaleString('en-IN', {minimumFractionDigits: 2})}</td>
        <td data-label="Status">${statusBadge}</td>
        <td data-label="Action">
          <div class="grn-action-group">
            ${remindBtn}
            <button class="btn btn-sm btn-secondary" type="button" onclick="viewSpecificGRN('${g.id}', '${g.grn_number}')">View GRN</button>
            <button class="btn btn-sm btn-ghost" type="button" onclick="exportGRNPackage('${g.id}', '${g.grn_number}')">Export Tally / AP JSON</button>
            <button class="btn btn-sm btn-ghost" type="button" onclick="downloadGRNReport('${g.id}', '${g.grn_number}')">Download</button>
            <button class="btn btn-sm btn-ghost" type="button" onclick="printSpecificGRN('${g.id}', '${g.grn_number}')">Print</button>
          </div>
        </td>
      `;
      grnTableBody.appendChild(tr);
    });
  } catch (e) {
    console.error("Failed to load GRNs:", e);
  }
}

window.viewSpecificGRN = function(grnId, grnNumber = "") {
  currentGRNId = grnId;
  const exportBtn = document.getElementById("btn-export-erp-current");
  if (exportBtn) exportBtn.disabled = !grnId;
  reportIframe.setAttribute("data-grn-id", grnId);
  reportIframe.setAttribute("data-grn-number", grnNumber || grnId);
  reportIframe.src = `/api/grns/${grnId}/html`;
  modalReport.classList.remove("hidden");
};
window.printSpecificGRN = function(grnId, grnNumber = "") {
  window.viewSpecificGRN(grnId, grnNumber);
  setTimeout(() => { try { reportIframe.contentWindow.print(); } catch (e) {} }, 450);
};
window.downloadGRNReport = downloadGRNReport;

function _triggerExportDownload(url, filename) {
  const a = document.createElement("a");
  a.href = url;
  if (filename) a.download = filename;
  a.style.display = "none";
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
}

function exportGRNPackage(grnId, grnNumber = "") {
  if (!grnId) return;
  const safeRef = String(grnNumber || grnId).replace(/[^A-Za-z0-9_-]/g, "_");
  const encodedId = encodeURIComponent(grnId);
  _triggerExportDownload(`/api/grns/${encodedId}/export?format=tally_xml`, `${safeRef}_tally.xml`);
  setTimeout(() => {
    _triggerExportDownload(`/api/grns/${encodedId}/export?format=zoho_json`, `${safeRef}_zoho_ap.json`);
  }, 150);
  if (typeof showGlobalVoiceBanner === "function") {
    showGlobalVoiceBanner("ERP Export", `Downloaded Tally XML & AP JSON for ${grnNumber || grnId}.`);
  }
}
window.exportGRNPackage = exportGRNPackage;

function addPORow() {
  const div = document.createElement("div");
  div.className = "po-item-row";
  div.innerHTML = `
    <input type="text" placeholder="Item Name (e.g. Toor Dal)" class="item-name-input" required />
    <input type="number" placeholder="Qty" class="item-qty-input" min="1" step="any" required />
    <select class="item-unit-input">
      <option value="bag">bag / மூட்டை</option>
      <option value="kg">kg / கிலோ</option>
      <option value="box">box / பெட்டி</option>
      <option value="packet">packet / பாக்கெட்</option>
      <option value="litre">litre / லிட்டர்</option>
      <option value="piece">piece / எண்ணிக்கை</option>
    </select>
    <input type="number" placeholder="Unit Price (₹)" class="item-price-input" min="0" step="any" required />
  `;
  poItemsListEl.appendChild(div);
}

async function handleCreatePO(e) {
  e.preventDefault();
  const poNumber = document.getElementById("po-input-number").value.trim();
  const supplierName = document.getElementById("po-input-supplier").value.trim();

  const rows = poItemsListEl.querySelectorAll(".po-item-row");
  const items = [];
  rows.forEach(r => {
    const name = r.querySelector(".item-name-input").value.trim();
    const qty = parseFloat(r.querySelector(".item-qty-input").value);
    const unit = r.querySelector(".item-unit-input").value;
    const price = parseFloat(r.querySelector(".item-price-input").value);
    if (name && qty > 0) {
      items.push({ item_name: name, expected_qty: qty, unit: unit, unit_price: price });
    }
  });

  if (items.length === 0) {
    alert("Please add at least one line item");
    return;
  }

  try {
    const res = await fetch("/api/purchase-orders", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ po_number: poNumber, supplier_name: supplierName, items: items })
    });
    if (!res.ok) {
      const err = await res.json();
      alert(`Error: ${err.detail}`);
      return;
    }
    if (activeFormWorkflowType === "po") {
      clearActiveFormWorkflow();
    }
    modalPO.classList.add("hidden");
    formCreatePO.reset();
    alert(`Purchase Order ${poNumber} created successfully! You can now receive it via voice.`);
  } catch (err) {
    alert("Failed to create PO");
  }
}

// ============================================================
// PHASE 3: Invoice OCR Scan, Unit Math Card, Canvas Stamp,
// Dual WhatsApp Share & Supplier Reliability Ledger
// ============================================================
let latestEvidenceBlob = null;
let latestEvidenceFilename = "sdtc_evidence.jpg";
let latestEvidenceTimestamp = "";
let latestDiscrepancySummaryText = "";
let latestEvidenceDeliveryId = null;
let _pendingStartInvoiceId = null;
let _pendingRetryAction = null;
let _lastScanFile = null;

function _resetEvidenceState() {
  latestEvidenceBlob = null;
  latestEvidenceDeliveryId = null;
  latestEvidenceTimestamp = "";
  latestEvidenceFilename = "sdtc_evidence.jpg";
  const shareBtn = document.getElementById("btn-share-evidence-whatsapp");
  if (shareBtn) shareBtn.disabled = true;
  const exportBtn = document.getElementById("btn-export-erp-current");
  if (exportBtn) exportBtn.disabled = !currentGRNId;
  document.getElementById("evidence-preview-row")?.classList.add("hidden");
  const metaTxt = document.getElementById("evidence-meta-text");
  if (metaTxt) metaTxt.textContent = "";
}

function showVoiceRetryBanner(msg, retryFn) {
  const banner = document.getElementById("voice-retry-banner");
  const msgEl = document.getElementById("voice-retry-msg");
  if (!banner) return;
  if (msgEl) msgEl.textContent = msg;
  _pendingRetryAction = typeof retryFn === "function" ? retryFn : null;
  banner.classList.remove("hidden");
}

function compressImageForOCR(file, maxDim = 1400, quality = 0.82) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    const url = URL.createObjectURL(file);
    img.onload = async () => {
      URL.revokeObjectURL(url);
      let w = img.naturalWidth || img.width;
      let h = img.naturalHeight || img.height;
      if (w > maxDim || h > maxDim) {
        const scale = Math.min(maxDim / w, maxDim / h);
        w = Math.round(w * scale);
        h = Math.round(h * scale);
      }
      const canvas = document.createElement("canvas");
      canvas.width = w;
      canvas.height = h;
      const ctx = canvas.getContext("2d");
      ctx.drawImage(img, 0, 0, w, h);

      const toJpegBlob = (q) => new Promise((res) => canvas.toBlob(res, "image/jpeg", q));
      let q = quality;
      let blob = await toJpegBlob(q);
      while (blob && blob.size > 400 * 1024 && q > 0.5) {
        q -= 0.08;
        blob = await toJpegBlob(q);
      }
      if (!blob) return reject(new Error("OCR compression failed"));
      resolve({ blob, sizeKB: Math.max(1, Math.round(blob.size / 1024)) });
    };
    img.onerror = () => {
      URL.revokeObjectURL(url);
      reject(new Error("Failed to read image for compression"));
    };
    img.src = url;
  });
}

function _formatISTTimestamp(date = new Date()) {
  const ist = new Date(date.getTime() + 5.5 * 3600 * 1000);
  const yyyy = ist.getUTCFullYear();
  const mm = String(ist.getUTCMonth() + 1).padStart(2, "0");
  const dd = String(ist.getUTCDate()).padStart(2, "0");
  const hh = String(ist.getUTCHours()).padStart(2, "0");
  const mi = String(ist.getUTCMinutes()).padStart(2, "0");
  return `${yyyy}-${mm}-${dd} ${hh}:${mi} IST`;
}

let lastCommittedGRN = null;
let lastEvidencePhotoFile = null;
let lastEvidenceSha256 = null;

function _stampImageOnCanvas(file, userName, refCode) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    const url = URL.createObjectURL(file);
    img.onload = () => {
      URL.revokeObjectURL(url);
      const maxDim = 1024;
      let w = img.naturalWidth || img.width;
      let h = img.naturalHeight || img.height;
      if (w > maxDim || h > maxDim) {
        const scale = Math.min(maxDim / w, maxDim / h);
        w = Math.round(w * scale);
        h = Math.round(h * scale);
      }
      const canvas = document.createElement("canvas");
      canvas.width = w;
      canvas.height = h;
      const ctx = canvas.getContext("2d");
      ctx.drawImage(img, 0, 0, w, h);

      const barH = Math.max(36, Math.round(h * 0.08));
      ctx.fillStyle = "rgba(15, 23, 42, 0.85)";
      ctx.fillRect(0, h - barH, w, barH);
      const ts = _formatISTTimestamp();
      const stampText = `${ts} | By: ${userName} | Ref: ${refCode}`;
      ctx.fillStyle = "#ffffff";
      ctx.font = `bold ${Math.max(14, Math.round(barH * 0.42))}px sans-serif`;
      ctx.textBaseline = "middle";
      ctx.fillText(stampText, 12, h - barH / 2, w - 24);

      canvas.toBlob((blob) => {
        if (!blob) return reject(new Error("Canvas compression failed"));
        resolve({ blob, timestamp: ts, dataUrl: canvas.toDataURL("image/jpeg", 0.72) });
      }, "image/jpeg", 0.72);
    };
    img.onerror = () => { URL.revokeObjectURL(url); reject(new Error("Failed to load image")); };
    img.src = url;
  });
}

function _formatMemoFromSource(src) {
  const supp = src.supplier_name || "Supplier";
  const ref = src.invoice_ref || src.grn_number || src.grn_id || "Delivery";
  const dispAmt = Number(src.disputed_value || 0);
  const discStr = `₹${dispAmt.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  let details = src.shortage_summary || "";
  if (!details) {
    const parts = [];
    if (Number(src.received_qty || 0) > 0) parts.push(`${src.received_qty} received`);
    if (Number(src.missing_qty || 0) > 0) parts.push(`${src.missing_qty} short`);
    if (Number(src.damaged_qty || 0) > 0) parts.push(`${src.damaged_qty} damaged`);
    details = parts.length ? `${src.item_name || "Goods"}: ${parts.join(", ")}` : "Discrepancy logged";
  }
  const ts = latestEvidenceTimestamp || _formatISTTimestamp();
  const gid = src.grn_id || currentGRNId;
  const verifyLine = gid
    ? `\nProof & Acknowledge (0 app install): ${window.location.origin}/verify/${encodeURIComponent(gid)}`
    : "";
  const sha = src.evidence_sha256 || lastEvidenceSha256;
  const shaLine = sha ? `\nEvidence SHA-256: ${String(sha).slice(0, 16)}` : "";
  return `SDTC Commercial Discrepancy Memo\nSupplier: ${supp}\nRef: ${ref}\nDisputed Value: ${discStr}\nDetails: ${details}\nRecorded: ${ts}${verifyLine}${shaLine}`;
}

function _buildWhatsAppSummaryText() {
  if (lastCommittedGRN) {
    return _formatMemoFromSource(lastCommittedGRN);
  }
  if (_inspectionSheetState && _inspectionSheetState.active && (_inspectionSheetState.receivedQty > 0 || _inspectionSheetState.supplierName)) {
    const s = _inspectionSheetState;
    return _formatMemoFromSource({
      grn_id: s.grnId || currentGRNId,
      grn_number: s.grnNumber,
      supplier_name: s.supplierName || "Supplier",
      invoice_ref: s.invoiceNumber || s.grnNumber || s.grnId || currentGRNId,
      disputed_value: Number(s.discrepancyCost || 0),
      item_name: s.itemName || "Goods",
      received_qty: s.receivedQty,
      missing_qty: s.missingQty,
      damaged_qty: s.damagedQty,
      evidence_sha256: lastEvidenceSha256,
    });
  }
  const domSupp = (document.getElementById("meta-supplier")?.textContent || "").trim();
  const domRef = (document.getElementById("meta-po")?.textContent || "").trim();
  const domDisc = (document.getElementById("debit-amount")?.textContent || "").trim();
  const domReason = (document.getElementById("debit-reason")?.textContent || "").trim();
  if (domSupp && domSupp !== "-") {
    const ts = latestEvidenceTimestamp || _formatISTTimestamp();
    const verifyLine = currentGRNId
      ? `\nProof & Acknowledge (0 app install): ${window.location.origin}/verify/${encodeURIComponent(currentGRNId)}`
      : "";
    const shaLine = lastEvidenceSha256 ? `\nEvidence SHA-256: ${String(lastEvidenceSha256).slice(0, 16)}` : "";
    return `SDTC Commercial Discrepancy Memo\nSupplier: ${domSupp}\nRef: ${domRef && domRef !== "-" ? domRef : (currentGRNId || "Delivery")}\nDisputed Value: ${domDisc || "₹0.00"}\nDetails: ${domReason}${verifyLine}${shaLine}\nRecorded: ${ts}`;
  }
  return _formatMemoFromSource({
    grn_id: currentGRNId,
    supplier_name: "Supplier",
    invoice_ref: currentGRNId || "Delivery",
    disputed_value: 0,
  });
}

async function _resolveWhatsAppMemoText() {
  if (lastCommittedGRN || (_inspectionSheetState && _inspectionSheetState.active && (_inspectionSheetState.receivedQty > 0 || _inspectionSheetState.supplierName))) {
    return _buildWhatsAppSummaryText();
  }
  const domSupp = (document.getElementById("meta-supplier")?.textContent || "").trim();
  if (domSupp && domSupp !== "-") {
    return _buildWhatsAppSummaryText();
  }
  if (currentGRNId) {
    try {
      const res = await fetch("/api/grns", { cache: "no-store" });
      if (res.ok) {
        const list = await res.json();
        const found = Array.isArray(list) ? list.find((g) => g.id === currentGRNId) : null;
        if (found) {
          return _formatMemoFromSource({
            grn_id: found.id,
            grn_number: found.grn_number,
            supplier_name: found.supplier_name,
            invoice_ref: found.invoice_number || found.po_number || found.grn_number,
            disputed_value: found.total_discrepancy_value,
            evidence_sha256: found.evidence_sha256,
          });
        }
      }
    } catch (_e) {}
  }
  return _buildWhatsAppSummaryText();
}

async function _shareDiscrepancyOnWhatsApp() {
  const memoText = await _resolveWhatsAppMemoText();
  const shareFile = lastEvidencePhotoFile
    || (latestEvidenceBlob ? new File([latestEvidenceBlob], latestEvidenceFilename || "evidence.jpg", { type: "image/jpeg" }) : null);
  if (shareFile && typeof navigator.share === "function" && typeof navigator.canShare === "function" && navigator.canShare({ files: [shareFile] })) {
    try {
      await navigator.share({ title: "SDTC Discrepancy Memo", text: memoText, files: [shareFile] });
      return;
    } catch (e) {
      if (e && e.name === "AbortError") return;
    }
  }
  window.open(`https://wa.me/?text=${encodeURIComponent(memoText)}`, "_blank", "noopener");
}

function _updateUnitMathCardUI() {
  const c = Math.max(0, parseInt(document.getElementById("math-containers")?.value || "0", 10));
  const u = Math.max(0, parseInt(document.getElementById("math-per-container")?.value || "0", 10));
  const l = Math.max(0, parseInt(document.getElementById("math-loose")?.value || "0", 10));
  const d = Math.max(0, parseInt(document.getElementById("math-damaged")?.value || "0", 10));
  const rec = (c > 0 && u > 0) ? (c * u + l) : l;
  const usable = Math.max(0, rec - d);
  const formula = (c > 0 && u > 0) ? `${c} × ${u}${l > 0 ? ` + ${l}` : ""} = ${rec}` : `${rec}`;
  const fEl = document.getElementById("unit-math-formula");
  const sEl = document.getElementById("unit-math-summary");
  if (fEl) fEl.textContent = formula;
  if (sEl) sEl.textContent = `${formula} received | ${d} damaged | ${usable} usable`;
}

window.toggleGRNDispute = async function(grnId, nextStatus) {
  try {
    const res = await fetch(`/api/grns/${encodeURIComponent(grnId)}/dispute-status`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ dispute_status: nextStatus }),
    });
    if (res.ok) {
      await loadGRNHistory();
      await loadSupplierReliabilityCard();
    }
  } catch (e) {
    console.warn("Failed to toggle dispute status:", e);
  }
};

async function loadSupplierReliabilityCard() {
  const card = document.getElementById("supplier-reliability-card");
  const sel = document.getElementById("sup-rel-select");
  if (!card || !sel) return;
  try {
    const sups = await (await fetch("/api/suppliers", { cache: "no-store" })).json();
    if (!sups.length) {
      card.classList.add("hidden");
      return;
    }
    card.classList.remove("hidden");
    const prevVal = sel.value;
    sel.innerHTML = sups.map((s) => `<option value="${s.id}">${s.name}</option>`).join("");
    if (prevVal && sups.some((s) => s.id === prevVal)) sel.value = prevVal;
    const activeId = sel.value;
    const sum = await (await fetch(`/api/suppliers/${encodeURIComponent(activeId)}/summary`, { cache: "no-store" })).json();
    document.getElementById("sup-rel-name").textContent = `${sum.supplier_name} — Reliability`;
    document.getElementById("sup-rel-deliveries").textContent = String(sum.total_deliveries);
    document.getElementById("sup-rel-discrepancies").textContent = String(sum.discrepancy_count);
    document.getElementById("sup-rel-disputed").textContent = `₹${Number(sum.total_disputed_value || 0).toLocaleString("en-IN", { minimumFractionDigits: 2 })}`;
    document.getElementById("sup-rel-open").textContent = String(sum.open_claims_count);
  } catch (e) {}
}

let _inappCameraStream = null;
let _inappCameraMode = "invoice";
let _inappCameraOpening = false;
let _inappCameraCapturing = false;
let _inappVoiceWasActive = false;
let _activeInvoiceScanHandler = null;
let _activeEvidencePhotoHandler = null;

function _stopInAppCameraStream() {
  const stream = _inappCameraStream;
  _inappCameraStream = null;
  const videoEl = document.getElementById("inapp-camera-video");
  if (videoEl) {
    try { videoEl.pause(); } catch (_) {}
    videoEl.srcObject = null;
  }
  if (stream) {
    stream.getTracks().forEach((track) => {
      try { track.stop(); } catch (_) {}
    });
  }
}

function _closeInAppCameraModal({ rearmVoice = true } = {}) {
  try {
    _stopInAppCameraStream();
    const modal = document.getElementById("inapp-camera-modal");
    if (window.SDTCMotion && typeof window.SDTCMotion.animateCameraModal === "function") {
      window.SDTCMotion.animateCameraModal(modal, false);
    } else {
      modal?.classList.add("hidden");
    }
  } finally {
    if (rearmVoice && (_inappVoiceWasActive || (_handsFreeVadActive() && currentPageName === "home"))) {
      _inappVoiceWasActive = false;
      setTimeout(() => {
        ContinuousVoiceEngine.arm().catch(() => {});
      }, 150);
    }
  }
}

let _pendingGalleryMode = null;
let _inspectionDraftGen = 0;
let _activeLabelScanPromise = null;

function _escapeHtml(val) {
  return String(val ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function _triggerGalleryFallback(mode) {
  _pendingGalleryMode = mode || "evidence";
  const targetId = mode === "invoice" ? "inv-scan-file" : "evidence-photo-input";
  document.getElementById(targetId)?.click();
}

async function runReturnLabelScan(file) {
  if (!file) return;
  const startGen = _inspectionDraftGen;
  _setDockLiveCaption("Reading batch & expiry label...");
  const scanPromise = (async () => {
    try {
      const fd = new FormData();
      fd.append("file", file, file.name || "label.jpg");
      if (typeof copilotSessionId === "string" && copilotSessionId) {
        fd.append("session_id", copilotSessionId);
      }
      const res = await fetch("/api/returns/scan-label", { method: "POST", body: fd });
      if (startGen !== _inspectionDraftGen) return;
      if (res.ok) {
        const data = await res.json();
        if (startGen !== _inspectionDraftGen) return;
        if (data.batch_code) _inspectionSheetState.batchCode = data.batch_code;
        if (data.expiry_date) _inspectionSheetState.expiryDate = data.expiry_date;
        if (data.batch_code || data.expiry_date) {
          _setDockLiveCaption(`Label read: ${[data.batch_code, data.expiry_date].filter(Boolean).join(" · ")}`);
          renderLiveInspectionSheet();
        } else {
          _setDockLiveCaption("Label captured (no batch/expiry text detected)");
        }
      }
    } catch (e) {
      if (startGen === _inspectionDraftGen) _setDockLiveCaption("Label scan skipped");
    } finally {
      if (_activeLabelScanPromise === scanPromise) _activeLabelScanPromise = null;
    }
  })();
  _activeLabelScanPromise = scanPromise;
  await scanPromise;
}

async function openInAppCamera(mode = "invoice") {
  if (_inappCameraOpening) return;
  _inappCameraOpening = true;
  _inappCameraMode = mode === "evidence" ? "evidence" : (mode === "label" ? "label" : "invoice");
  _inappVoiceWasActive = ContinuousVoiceEngine.state !== "PAUSED";
  ContinuousVoiceEngine.pause();

  const modal = document.getElementById("inapp-camera-modal");
  const videoEl = document.getElementById("inapp-camera-video");
  const titleEl = document.getElementById("inapp-camera-title");
  const subEl = document.getElementById("inapp-camera-subtitle");
  const shutterBtn = document.getElementById("btn-inapp-shutter");

  if (titleEl) {
    titleEl.textContent = _inappCameraMode === "invoice"
      ? "Scan Paper Invoice"
      : (_inappCameraMode === "label" ? "Scan Batch & Expiry Label" : "Capture Evidence Photo");
  }
  if (subEl) {
    subEl.textContent = _inappCameraMode === "invoice"
      ? "Align the supplier bill inside the guide"
      : (_inappCameraMode === "label" ? "Frame printed Batch # and Expiry date" : "Frame the damaged goods or shortage");
  }
  if (shutterBtn) shutterBtn.disabled = false;

  try {
    if (!modal || !videoEl || !navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      throw new Error("getUserMedia unavailable");
    }
    const stream = await navigator.mediaDevices.getUserMedia({
      video: {
        facingMode: { ideal: "environment" },
        width: { ideal: 1280, max: 1600 },
        height: { ideal: 960, max: 1200 },
      },
      audio: false,
    });
    _inappCameraStream = stream;
    videoEl.srcObject = stream;
    if (window.SDTCMotion && typeof window.SDTCMotion.animateCameraModal === "function") {
      window.SDTCMotion.animateCameraModal(modal, true);
    } else {
      modal.classList.remove("hidden");
    }
    await videoEl.play().catch(() => {});
  } catch (err) {
    _closeInAppCameraModal({ rearmVoice: false });
    _triggerGalleryFallback(_inappCameraMode);
  } finally {
    _inappCameraOpening = false;
  }
}

async function _captureInAppCameraFrame() {
  if (_inappCameraCapturing || !_inappCameraStream) return;
  _inappCameraCapturing = true;
  const shutterBtn = document.getElementById("btn-inapp-shutter");
  if (shutterBtn) shutterBtn.disabled = true;

  const mode = _inappCameraMode;
  let capturedFile = null;

  try {
    const videoEl = document.getElementById("inapp-camera-video");
    const rawW = (videoEl && videoEl.videoWidth) || 1280;
    const rawH = (videoEl && videoEl.videoHeight) || 960;
    const scale = rawW > 1024 ? 1024 / rawW : 1;
    const targetW = Math.max(1, Math.round(rawW * scale));
    const targetH = Math.max(1, Math.round(rawH * scale));

    const canvas = document.createElement("canvas");
    canvas.width = targetW;
    canvas.height = targetH;
    const ctx = canvas.getContext("2d");
    if (ctx && videoEl) {
      ctx.drawImage(videoEl, 0, 0, targetW, targetH);
    }

    const blob = await new Promise((resolve) => canvas.toBlob(resolve, "image/jpeg", 0.72));
    if (blob) {
      const filename = mode === "invoice" ? "invoice_capture.jpg" : "evidence_capture.jpg";
      try {
        capturedFile = new File([blob], filename, { type: "image/jpeg" });
      } catch (_) {
        capturedFile = blob;
      }
    }
  } finally {
    _closeInAppCameraModal({ rearmVoice: true });
    _inappCameraCapturing = false;
    if (shutterBtn) shutterBtn.disabled = false;
  }

  if (capturedFile) {
    if (mode === "invoice" && typeof _activeInvoiceScanHandler === "function") {
      await _activeInvoiceScanHandler(capturedFile);
    } else if (mode === "label") {
      await runReturnLabelScan(capturedFile);
    } else if (mode === "evidence" && typeof _activeEvidencePhotoHandler === "function") {
      await _activeEvidencePhotoHandler(capturedFile);
    }
  }
}

document.addEventListener("DOMContentLoaded", () => {
  document.getElementById("btn-inapp-shutter")?.addEventListener("click", _captureInAppCameraFrame);
  document.getElementById("btn-inapp-close")?.addEventListener("click", () => {
    _closeInAppCameraModal({ rearmVoice: true });
  });
  document.getElementById("btn-inapp-gallery")?.addEventListener("click", () => {
    const mode = _inappCameraMode;
    _closeInAppCameraModal({ rearmVoice: false });
    _triggerGalleryFallback(mode);
  });
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") {
      const camModal = document.getElementById("inapp-camera-modal");
      if (camModal && !camModal.classList.contains("hidden")) {
        _closeInAppCameraModal({ rearmVoice: true });
      }
    }
  });
  // 1. Invoice Camera Scan + PO-Optional Save & Receive
  const invScanBtn = document.getElementById("btn-scan-invoice");
  const invScanInput = document.getElementById("inv-scan-file");
  const invScanStatus = document.getElementById("inv-scan-status");
  const invScanRetryRow = document.getElementById("inv-scan-retry-row");
  const dashScanBtn = document.getElementById("btn-dash-scan-invoice");
  const heroScanBtn = document.getElementById("btn-hero-scan-receive");
  const heroQuickBtn = document.getElementById("btn-hero-quick-receive");

  if (heroScanBtn) {
    heroScanBtn.addEventListener("click", () => {
      openInAppCamera("invoice");
    });
  }
  if (heroQuickBtn) {
    heroQuickBtn.addEventListener("click", () => {
      navigateTo("receive");
      document.getElementById("fallback-text-input")?.focus();
    });
  }

  document.getElementById("btn-voice-retry")?.addEventListener("click", () => {
    document.getElementById("voice-retry-banner")?.classList.add("hidden");
    if (typeof _pendingRetryAction === "function") _pendingRetryAction();
  });
  document.getElementById("btn-voice-edit-manual")?.addEventListener("click", () => {
    document.getElementById("voice-retry-banner")?.classList.add("hidden");
    document.getElementById("fallback-text-input")?.focus();
  });

  if (dashScanBtn) {
    dashScanBtn.addEventListener("click", () => {
      openInAppCamera("invoice");
    });
  }

  async function runInvoiceOCRScan(file) {
    if (!file) return;
    _lastScanFile = file;
    invScanRetryRow?.classList.add("hidden");
    if (invScanStatus) invScanStatus.textContent = "Compressing invoice photo...";
    invScanBtn.disabled = true;
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), 15000);
    try {
      const { blob, sizeKB } = await compressImageForOCR(file, 1400, 0.82);
      if (invScanStatus) invScanStatus.textContent = `Scanning invoice (${sizeKB} KB)...`;
      const fd = new FormData();
      fd.append("file", blob, "invoice_scan.jpg");
      const res = await fetch("/api/invoices/scan", { method: "POST", body: fd, signal: controller.signal });
      clearTimeout(timeoutId);
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        _openFormModal(document.getElementById("modal-invoice"));
        if (invScanStatus) invScanStatus.textContent = `Scan unavailable: ${err.detail || res.status}`;
        invScanRetryRow?.classList.remove("hidden");
        return;
      }
      const data = await res.json();
      if (data.invoice_number) document.getElementById("inv-input-number").value = data.invoice_number;
      if (data.supplier_name) document.getElementById("inv-input-supplier").value = data.supplier_name;
      const listEl = document.getElementById("inv-items-list");
      if (listEl && Array.isArray(data.items) && data.items.length > 0) {
        listEl.innerHTML = "";
        data.items.forEach((it) => {
          const div = document.createElement("div");
          div.className = "po-item-row";
          div.innerHTML = `
            <input type="text" class="item-name-input" value="${String(it.name || "").replace(/"/g, "&quot;")}" required />
            <input type="number" class="item-qty-input" min="1" step="any" value="${Number(it.billed_qty || 1)}" required />
            <select class="item-unit-input">
              <option value="piece" ${it.unit === "piece" ? "selected" : ""}>piece</option>
              <option value="bag" ${it.unit === "bag" ? "selected" : ""}>bag</option>
              <option value="box" ${it.unit === "box" ? "selected" : ""}>box</option>
              <option value="kg" ${it.unit === "kg" ? "selected" : ""}>kg</option>
              <option value="packet" ${it.unit === "packet" ? "selected" : ""}>packet</option>
              <option value="litre" ${it.unit === "litre" ? "selected" : ""}>litre</option>
            </select>
            <input type="number" class="item-price-input" min="0" step="any" value="${Number(it.unit_price || 0)}" required />
          `;
          listEl.appendChild(div);
        });
      }
      if (invScanStatus) invScanStatus.textContent = `Pre-filled from ${sizeKB} KB scan. Review and tap Save & Start Receiving.`;
      if (_copilotScanMode || currentPageName === "home") {
        _copilotScanMode = false;
        try {
          const injRes = await fetch("/api/copilot/inject-invoice", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ session_id: copilotSessionId, scanned: data }),
          });
          if (injRes.ok) {
            const injData = await injRes.json();
            document.getElementById("modal-invoice")?.classList.add("hidden");
            renderCopilotResponse(injData);
            return;
          }
        } catch (e) {}
      }
      _openFormModal(document.getElementById("modal-invoice"));
    } catch (e) {
      clearTimeout(timeoutId);
      _openFormModal(document.getElementById("modal-invoice"));
      if (invScanStatus) {
        invScanStatus.textContent = e?.name === "AbortError"
          ? "Scan timed out (15s) — tap Retry or enter fields manually."
          : "Scan failed — tap Retry or enter fields manually.";
      }
      invScanRetryRow?.classList.remove("hidden");
    } finally {
      invScanBtn.disabled = false;
      if (invScanInput) invScanInput.value = "";
    }
  }

  _activeInvoiceScanHandler = runInvoiceOCRScan;

  document.getElementById("btn-scan-retry")?.addEventListener("click", () => {
    if (_lastScanFile) runInvoiceOCRScan(_lastScanFile);
    else openInAppCamera("invoice");
  });
  document.getElementById("btn-scan-manual")?.addEventListener("click", () => {
    invScanRetryRow?.classList.add("hidden");
    document.getElementById("inv-input-number")?.focus();
  });

  if (invScanBtn && invScanInput) {
    invScanBtn.addEventListener("click", () => openInAppCamera("invoice"));
    invScanInput.addEventListener("change", () => {
      const file = invScanInput.files?.[0];
      if (file) runInvoiceOCRScan(file);
      if (_handsFreeVadActive() && currentPageName === "home") {
        setTimeout(() => ContinuousVoiceEngine.arm().catch(() => {}), 150);
      }
    });
  }

  const btnReceiveFromInv = document.getElementById("btn-receive-from-invoice");
  if (btnReceiveFromInv) {
    btnReceiveFromInv.addEventListener("click", async () => {
      const invNumber = document.getElementById("inv-input-number")?.value.trim();
      const poNumber = document.getElementById("inv-input-po")?.value.trim() || null;
      const supplierName = document.getElementById("inv-input-supplier")?.value.trim();
      const rows = document.querySelectorAll("#inv-items-list .po-item-row");
      const items = [];
      rows.forEach((r) => {
        const name = r.querySelector(".item-name-input")?.value.trim();
        const qty = parseFloat(r.querySelector(".item-qty-input")?.value || "0");
        const unit = r.querySelector(".item-unit-input")?.value || "piece";
        const price = parseFloat(r.querySelector(".item-price-input")?.value || "0");
        if (name && qty > 0) items.push({ item_name: name, invoiced_qty: qty, unit, unit_price: price });
      });
      if (!invNumber || !supplierName || !items.length) {
        alert("Invoice number, supplier name, and at least one item are required.");
        return;
      }
      const saveRes = await fetch("/api/invoices", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ invoice_number: invNumber, po_number: poNumber, supplier_name: supplierName, items }),
      });
      if (!saveRes.ok) {
        const err = await saveRes.json().catch(() => ({}));
        alert(`Error: ${err.detail || saveRes.status}`);
        return;
      }
      const saved = await saveRes.json();
      _pendingStartInvoiceId = saved.id;
      document.getElementById("modal-invoice")?.classList.add("hidden");
      navigateTo("receive");
      currentGRNId = null;
      _resetEvidenceState();

      async function _tryStartInvoiceReceiving(invoiceId) {
        try {
          const startRes = await fetch("/api/receiving/start", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ language: currentLanguage, invoice_id: invoiceId }),
          });
          if (!startRes.ok) {
            const err = await startRes.json().catch(() => ({}));
            showVoiceRetryBanner(
              `Invoice saved, but receiving failed to start (${err.detail || startRes.status}).`,
              () => _tryStartInvoiceReceiving(invoiceId),
            );
            return;
          }
          _pendingStartInvoiceId = null;
          const sData = await startRes.json();
          currentSessionId = sData.session_id;
          isSessionCompleted = false;
          updatePrompt(sData.prompt, "Invoice receiving");
          stepIndicatorEl.textContent = sData.state;
          processStateUpdate(sData);
        } catch (e) {
          showVoiceRetryBanner(
            "Invoice saved, but network error prevented starting receiving.",
            () => _tryStartInvoiceReceiving(invoiceId),
          );
        }
      }
      await _tryStartInvoiceReceiving(_pendingStartInvoiceId);
    });
  }

  // 2. Unit Math Card steppers
  document.querySelectorAll("[data-math-adj]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const [field, deltaStr] = btn.getAttribute("data-math-adj").split(":");
      const map = {
        container_count: "math-containers",
        units_per_container: "math-per-container",
        loose_units: "math-loose",
        damaged_units: "math-damaged",
      };
      const inp = document.getElementById(map[field]);
      if (inp) {
        inp.value = String(Math.max(0, parseInt(inp.value || "0", 10) + parseInt(deltaStr, 10)));
        _updateUnitMathCardUI();
      }
    });
  });
  ["math-containers", "math-per-container", "math-loose", "math-damaged"].forEach((id) => {
    document.getElementById(id)?.addEventListener("input", _updateUnitMathCardUI);
  });
  document.getElementById("btn-apply-unit-math")?.addEventListener("click", async () => {
    const c = parseInt(document.getElementById("math-containers")?.value || "0", 10);
    const u = parseInt(document.getElementById("math-per-container")?.value || "0", 10);
    const l = parseInt(document.getElementById("math-loose")?.value || "0", 10);
    const d = parseInt(document.getElementById("math-damaged")?.value || "0", 10);
    const rec = (c > 0 && u > 0) ? (c * u + l) : l;
    await handleSpokenInput(`${rec} received, ${d} damaged`, "manual");
    document.getElementById("unit-math-card")?.classList.add("hidden");
  });

  // 3. Evidence Photo Canvas Watermark + Dual WhatsApp Share
  const evBtn = document.getElementById("btn-capture-evidence");
  const evInput = document.getElementById("evidence-photo-input");
  const shareBtn = document.getElementById("btn-share-evidence-whatsapp");
  const waTextBtn = document.getElementById("btn-whatsapp-text-fallback");

  async function _handleEvidencePhotoFile(file) {
    if (!file) return;
    const targetGrnId = currentGRNId || _inspectionSheetState.grnId || (lastCommittedGRN && lastCommittedGRN.grn_id) || null;
    if (targetGrnId && !currentGRNId) currentGRNId = targetGrnId;
    const targetSessionId = currentSessionId;
    const refCode = (lastCommittedGRN && lastCommittedGRN.grn_number) || _inspectionSheetState.grnNumber || document.getElementById("meta-po")?.textContent || targetGrnId || "SDTC-GRN";
    const safeRef = String(refCode).replace(/[^A-Za-z0-9_-]/g, "_");
    const metaTxt = document.getElementById("evidence-meta-text");
    const previewRow = document.getElementById("evidence-preview-row");
    if (metaTxt) metaTxt.textContent = "Stamping evidence photo...";
    previewRow?.classList.remove("hidden");
    try {
      const stamped = await _stampImageOnCanvas(file, "Receiving Officer", refCode);
      if (currentGRNId !== targetGrnId || currentSessionId !== targetSessionId) {
        if (metaTxt) metaTxt.textContent = "Delivery changed — photo discarded.";
        return;
      }
      latestEvidenceBlob = stamped.blob;
      latestEvidenceDeliveryId = targetGrnId;
      latestEvidenceTimestamp = stamped.timestamp;
      latestEvidenceFilename = `evidence_${safeRef}.jpg`;
      lastEvidencePhotoFile = new File([stamped.blob], latestEvidenceFilename, { type: "image/jpeg" });

      const previewImg = document.getElementById("evidence-preview-img");
      if (previewImg) previewImg.src = stamped.dataUrl;
      if (metaTxt) metaTxt.textContent = `Stamped ${stamped.timestamp}`;

      if (targetGrnId) {
        const fd = new FormData();
        fd.append("file", stamped.blob, latestEvidenceFilename);
        fd.append("recorded_by", "Receiving Officer");
        fd.append("captured_at", new Date().toISOString());
        const upRes = await fetch(`/api/grns/${encodeURIComponent(targetGrnId)}/evidence`, { method: "POST", body: fd });
        if (upRes.ok) {
          const upData = await upRes.json();
          lastEvidenceSha256 = upData.evidence_sha256 || upData.sha256_hash || null;
          if (lastCommittedGRN && lastCommittedGRN.grn_id === targetGrnId) {
            lastCommittedGRN.evidence_sha256 = lastEvidenceSha256;
          }
          if (currentGRNId === targetGrnId && metaTxt) {
            metaTxt.textContent = `Saved (${stamped.timestamp}) · SHA-256: ${upData.sha256_hash.slice(0, 12)}...`;
          }
        }
      }
      if (shareBtn && currentGRNId === targetGrnId) {
        const testFile = new File([latestEvidenceBlob], latestEvidenceFilename, { type: "image/jpeg" });
        const canNativeShare = typeof navigator.canShare === "function" && navigator.canShare({ files: [testFile] });
        shareBtn.disabled = !canNativeShare;
        if (!canNativeShare) shareBtn.title = "Image file sharing unsupported in this browser — use Open WhatsApp (Text)";
      }
    } catch (e) {
      showGlobalVoiceBanner("Evidence error", "Could not stamp evidence photo.");
    } finally {
      if (evInput) evInput.value = "";
    }
  }
  _activeEvidencePhotoHandler = _handleEvidencePhotoFile;

  if (evBtn && evInput) {
    evBtn.addEventListener("click", () => openInAppCamera("evidence"));
    evInput.addEventListener("change", async () => {
      const file = evInput.files?.[0];
      const pickMode = _pendingGalleryMode;
      _pendingGalleryMode = null;
      if (file) {
        if (pickMode === "label") {
          await runReturnLabelScan(file);
        } else {
          await _handleEvidencePhotoFile(file);
        }
      }
      if (_handsFreeVadActive() && currentPageName === "home") {
        setTimeout(() => ContinuousVoiceEngine.arm().catch(() => {}), 150);
      }
    });
  }

  if (shareBtn) {
    shareBtn.addEventListener("click", _shareDiscrepancyOnWhatsApp);
  }

  if (waTextBtn) {
    waTextBtn.addEventListener("click", _shareDiscrepancyOnWhatsApp);
  }

  document.getElementById("btn-export-erp-current")?.addEventListener("click", () => {
    if (currentGRNId) exportGRNPackage(currentGRNId);
  });

  // 4. Supplier Reliability Card & Post-Share Scorecard Jump
  document.getElementById("sup-rel-select")?.addEventListener("change", loadSupplierReliabilityCard);
  document.getElementById("btn-view-supplier-scorecard")?.addEventListener("click", async () => {
    const activeSuppName = (document.getElementById("meta-supplier")?.textContent || "").trim().toLowerCase();
    navigateTo("deliveries");
    await loadSupplierReliabilityCard();
    const sel = document.getElementById("sup-rel-select");
    if (sel && activeSuppName && activeSuppName !== "-") {
      const opt = Array.from(sel.options).find((o) => o.textContent.trim().toLowerCase() === activeSuppName);
      if (opt) {
        sel.value = opt.value;
        await loadSupplierReliabilityCard();
      }
    }
    document.getElementById("supplier-reliability-card")?.scrollIntoView({ behavior: "smooth", block: "start" });
  });
  loadSupplierReliabilityCard();

  // 5. 1-Click Reset Demo Data & Hands-Free Loop Toggle
  const vadToggle = document.getElementById("toggle-continuous-vad");
  const vadLabel = document.getElementById("continuous-vad-label");
  if (vadToggle) {
    vadToggle.checked = continuousVadEnabled;
    if (vadLabel) vadLabel.textContent = continuousVadEnabled ? "Enabled" : "Disabled";
    vadToggle.addEventListener("change", () => {
      continuousVadEnabled = vadToggle.checked;
      localStorage.setItem("sdtc_continuous_vad", String(continuousVadEnabled));
      if (vadLabel) vadLabel.textContent = continuousVadEnabled ? "Enabled" : "Disabled";
      if (!continuousVadEnabled) {
        ContinuousVoiceEngine.pause();
      } else if (currentPageName === "home" && !noisyHallMode) {
        ContinuousVoiceEngine.arm();
      }
    });
  }
  const speakerSelect = document.getElementById("select-tts-speaker");
  if (speakerSelect) {
    speakerSelect.value = selectedTtsSpeaker === "aayan" ? "aayan" : "aarti";
    speakerSelect.addEventListener("change", () => {
      selectedTtsSpeaker = speakerSelect.value === "aayan" ? "aayan" : "aarti";
      localStorage.setItem("sdtc_tts_speaker", selectedTtsSpeaker);
      showGlobalVoiceBanner("Voice Persona", `Speaker set to ${selectedTtsSpeaker === "aayan" ? "Aayan (Conversational)" : "Aarti (Customer)"}`);
    });
  }
  const hfToggle = document.getElementById("toggle-handsfree-loop");
  const hfLabel = document.getElementById("handsfree-toggle-label");
  if (hfToggle) {
    hfToggle.checked = handsFreeVoiceLoop;
    if (hfLabel) hfLabel.textContent = handsFreeVoiceLoop ? "Enabled" : "Disabled";
    hfToggle.addEventListener("change", () => {
      handsFreeVoiceLoop = hfToggle.checked;
      localStorage.setItem("sdtc_handsfree_loop", String(handsFreeVoiceLoop));
      if (hfLabel) hfLabel.textContent = handsFreeVoiceLoop ? "Enabled" : "Disabled";
    });
  }
  document.getElementById("btn-reset-demo")?.addEventListener("click", async () => {
    if (!confirm("Reset all deliveries, invoices, and suppliers to the clean demo dataset?")) return;
    const btn = document.getElementById("btn-reset-demo");
    if (btn) { btn.disabled = true; btn.textContent = "Resetting…"; }
    try {
      const res = await fetch("/api/demo/reset", {
        method: "POST",
        cache: "no-store",
      });
      if (res.ok) {
        const data = await res.json().catch(() => ({}));
        currentSessionId = null;
        currentGRNId = null;
        isSessionCompleted = false;
        lastCommittedGRN = null;
        lastEvidencePhotoFile = null;
        lastEvidenceSha256 = null;
        _knownSuppliersCache = [];
        _traceLastTurn = null;
        if (typeof resetInspectionSheet === "function") resetInspectionSheet();
        await loadGRNHistory();
        await loadSupplierReliabilityCard();
        const supCount = data.suppliers ?? 2;
        const grnCount = data.grns ?? 6;
        showGlobalVoiceBanner("Demo Reset", `Demo reset: ${supCount} suppliers, ${grnCount} deliveries loaded`);
        if (_traceOpen) _traceRender();
      } else {
        const err = await res.json().catch(() => ({}));
        alert(`Failed to reset demo data: ${err.detail || res.status}`);
      }
    } catch (e) {
      alert("Failed to reset demo data.");
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "Reset Demo Data"; }
    }
  });

  // 6. Voice-First Copilot Orb, Dictation & Inline Cards
  initNoisyHallControls();
  initTraceDrawer();
  initVoiceCopilot();
});

const copilotSessionId = `copilot-${Math.random().toString(36).slice(2, 10)}`;
let _copilotScanMode = false;
let _copilotRecording = false;
let _copilotRecorder = null;
let _copilotChunks = [];
let _copilotStream = null;
let _copilotRearmTimer = null;

const neuralAudio = new Audio();
let _neuralAudioUnlocked = false;
let _activeNeuralUrl = null;
let _ttsAbortController = null;

function unlockNeuralAudio() {
  if (_neuralAudioUnlocked) return;
  try {
    neuralAudio.muted = true;
    neuralAudio.src = "data:audio/wav;base64,UklGRiQAAABXQVZFZm10IBAAAAABAAEARKwAAIhYAQACABAAZGF0YQAAAAA=";
    const p = neuralAudio.play();
    if (p && typeof p.then === "function") {
      p.then(() => {
        neuralAudio.pause();
        neuralAudio.muted = false;
        _neuralAudioUnlocked = true;
      }).catch(() => {
        neuralAudio.muted = false;
      });
    } else {
      neuralAudio.muted = false;
      _neuralAudioUnlocked = true;
    }
  } catch (e) {
    neuralAudio.muted = false;
  }
}

function stopAllTtsPlayback() {
  if (_ttsAbortController) {
    try { _ttsAbortController.abort(); } catch (e) {}
    _ttsAbortController = null;
  }
  try {
    neuralAudio.onended = null;
    neuralAudio.onerror = null;
    neuralAudio.pause();
    neuralAudio.currentTime = 0;
  } catch (e) {}
  if (_activeNeuralUrl) {
    URL.revokeObjectURL(_activeNeuralUrl);
    _activeNeuralUrl = null;
  }
  if ("speechSynthesis" in window) {
    try { window.speechSynthesis.cancel(); } catch (e) {}
  }
}

function _fallbackBrowserSpeech(text, lang, onEnd) {
  if (!("speechSynthesis" in window)) {
    if (typeof onEnd === "function") onEnd();
    return;
  }
  let settled = false;
  const settle = () => {
    if (settled) return;
    settled = true;
    clearTimeout(guardTimer);
    if (typeof onEnd === "function") onEnd();
  };
  const guardMs = Math.min(9000, Math.max(2500, String(text || "").length * 85));
  const guardTimer = setTimeout(settle, guardMs);
  try {
    window.speechSynthesis.cancel();
    const utt = new SpeechSynthesisUtterance(text);
    const hasTamil = /[\u0B80-\u0BFF]/.test(text);
    utt.lang = lang || (hasTamil ? "ta-IN" : "en-IN");
    const voices = window.speechSynthesis.getVoices();
    const match = voices.find((v) => v.lang.startsWith(utt.lang.slice(0, 2))) || voices.find((v) => v.lang.startsWith("en"));
    if (match) utt.voice = match;
    utt.onend = settle;
    utt.onerror = settle;
    window.speechSynthesis.speak(utt);
  } catch (e) {
    settle();
  }
}

async function speakCopilotReply(text, langOrAutoRearm = false, onEndCallback = null) {
  if (!text) return;
  let autoRearm = false;
  let lang = _onbSelectedLang || currentLanguage || "ta_en";
  if (typeof langOrAutoRearm === "boolean") {
    autoRearm = langOrAutoRearm;
  } else if (typeof langOrAutoRearm === "string" && langOrAutoRearm.trim()) {
    lang = langOrAutoRearm.trim();
  }

  const wasPaused = ContinuousVoiceEngine.state === "PAUSED";
  if (!wasPaused) {
    ContinuousVoiceEngine.setState("SPEAKING");
  }
  const finish = () => {
    if (typeof onEndCallback === "function") onEndCallback();
    if (!wasPaused && _handsFreeVadActive() && handsFreeVoiceLoop) {
      setTimeout(() => {
        const onbFlow = document.getElementById("onboarding-flow");
        const onbActive = onbFlow && !onbFlow.classList.contains("hidden");
        if (onbActive || ["home", "deliveries", "settings"].includes(currentPageName)) {
          ContinuousVoiceEngine.arm();
        }
      }, 180);
    } else if (ContinuousVoiceEngine.state === "SPEAKING") {
      ContinuousVoiceEngine.setState("PAUSED");
    }
  };

  stopAllTtsPlayback();
  const ctrl = new AbortController();
  _ttsAbortController = ctrl;
  const timeoutId = setTimeout(() => ctrl.abort(), 4000);
  const ttsStart = performance.now();

  try {
    const res = await fetch("/api/tts", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text, lang, speaker: selectedTtsSpeaker }),
      signal: ctrl.signal,
    });
    const ttsTtfbMs = Math.round(performance.now() - ttsStart);
    _recordVoiceTurnTelemetry({
      tts_ttfb_ms: ttsTtfbMs,
      tts_provider: res.headers.get("X-TTS-Provider") || undefined,
      tts_speaker: res.headers.get("X-TTS-Speaker") || undefined,
    });
    clearTimeout(timeoutId);
    if (!res.ok) {
      _fallbackBrowserSpeech(text, lang, finish);
      return;
    }
    const blob = await res.blob();
    const objUrl = URL.createObjectURL(blob);
    _activeNeuralUrl = objUrl;
    neuralAudio.src = objUrl;
    neuralAudio.onended = () => {
      if (_activeNeuralUrl === objUrl) {
        URL.revokeObjectURL(objUrl);
        _activeNeuralUrl = null;
      }
      finish();
    };
    neuralAudio.onerror = () => {
      if (_activeNeuralUrl === objUrl) {
        URL.revokeObjectURL(objUrl);
        _activeNeuralUrl = null;
      }
      _fallbackBrowserSpeech(text, lang, finish);
    };
    await neuralAudio.play();
  } catch (e) {
    clearTimeout(timeoutId);
    if (e?.name === "AbortError" && _ttsAbortController !== ctrl) return;
    _fallbackBrowserSpeech(text, lang, finish);
  }
}

function _scheduleCopilotRearm() {
  if (_copilotRearmTimer) clearTimeout(_copilotRearmTimer);
  const orb = document.getElementById("btn-copilot-orb");
  if (!orb || _copilotRecording) return;
  startCopilotOrbRecording();
  _copilotRearmTimer = setTimeout(() => {
    if (_copilotRecording) stopCopilotOrbRecording();
  }, 6000);
}

let _knownSuppliersCache = [];
const _inspectionSheetState = {
  active: false,
  mode: "receive",
  supplierName: "",
  itemName: "",
  invoiceNumber: "",
  formula: "",
  receivedQty: 0,
  missingQty: 0,
  damagedQty: 0,
  discrepancyCost: 0,
  acceptedValue: 0,
  grnId: null,
  grnNumber: "",
  disputeStatus: "",
  statusBadge: "IN PROGRESS",
  heardTranscript: "",
  systemReply: "",
  openClaimsCount: 0,
  totalDeliveries: 0,
};

async function _ensureKnownSuppliersLoaded() {
  if (_knownSuppliersCache.length > 0) return _knownSuppliersCache;
  try {
    const res = await fetch("/api/suppliers", { cache: "no-store" });
    if (res.ok) {
      const list = await res.json();
      if (Array.isArray(list)) _knownSuppliersCache = list;
    }
  } catch (_) {}
  return _knownSuppliersCache;
}

function resetInspectionSheet() {
  _inspectionDraftGen += 1;
  _activeLabelScanPromise = null;
  lastCommittedGRN = null;
  lastEvidencePhotoFile = null;
  lastEvidenceSha256 = null;
  Object.assign(_inspectionSheetState, {
    active: false,
    mode: "receive",
    supplierName: "",
    itemName: "",
    invoiceNumber: "",
    formula: "",
    receivedQty: 0,
    missingQty: 0,
    damagedQty: 0,
    discrepancyCost: 0,
    acceptedValue: 0,
    grnId: null,
    grnNumber: "",
    disputeStatus: "",
    statusBadge: "IN PROGRESS",
    claimType: "SHORTAGE",
    batchCode: "",
    expiryDate: "",
    heardTranscript: "",
    systemReply: "",
    openClaimsCount: 0,
    totalDeliveries: 0,
  });
  const sheet = document.getElementById("live-inspection-sheet");
  if (sheet) {
    sheet.classList.add("hidden");
    sheet.innerHTML = "";
  }
  const caption = document.getElementById("dock-live-caption");
  if (caption) {
    caption.textContent = "";
    caption.classList.add("hidden");
  }
  document.getElementById("copilot-context-chip")?.classList.add("hidden");
  document.getElementById("copilot-empty-prompts")?.classList.remove("hidden");
}

function _setDockLiveCaption(text) {
  const caption = document.getElementById("dock-live-caption");
  if (!caption || !text) return;
  caption.textContent = text;
  caption.classList.remove("hidden");
}

function renderLiveInspectionSheet() {
  const sheet = document.getElementById("live-inspection-sheet");
  if (!sheet) return;
  if (!_inspectionSheetState.active) {
    sheet.classList.add("hidden");
    return;
  }
  document.getElementById("copilot-empty-prompts")?.classList.add("hidden");
  sheet.classList.remove("hidden");

  const s = _inspectionSheetState;
  const ctxChip = document.getElementById("copilot-context-chip");
  if (ctxChip && s.supplierName) {
    ctxChip.textContent = s.supplierName;
    ctxChip.classList.remove("hidden");
  }

  if (s.mode === "supplier_risk") {
    const netRows = s.netPayable != null
      ? `
        <div class="sheet-row">
          <span class="sheet-label">Gross Bill</span>
          <span class="sheet-val sheet-mono">₹${Number(s.grossAmount || 0).toLocaleString("en-IN", { minimumFractionDigits: 2 })}</span>
        </div>
        <div class="sheet-row sheet-row-total">
          <span class="sheet-label">Net Payable (After Deductions)</span>
          <span class="sheet-val sheet-mono val-positive">₹${Number(s.netPayable || 0).toLocaleString("en-IN", { minimumFractionDigits: 2 })}</span>
        </div>
      `
      : `
        <div class="sheet-row">
          <span class="sheet-label">Deliveries</span>
          <span class="sheet-val sheet-mono">${s.totalDeliveries ?? "—"}</span>
        </div>
      `;
    sheet.innerHTML = `
      <div class="sheet-header">
        <span class="sheet-title">${_escapeHtml(s.supplierName || "Supplier Risk Ledger")}</span>
        <div class="sheet-header-right">
          <span class="badge">${s.openClaimsCount} OPEN</span>
          <button type="button" class="btn-sheet-cancel" id="btn-sheet-cancel">Cancel / New</button>
        </div>
      </div>
      <div class="sheet-rows">
        ${netRows}
        <div class="sheet-row">
          <span class="sheet-label">Pending Credit Notes</span>
          <span class="sheet-val sheet-mono val-danger">₹${Number((s.pendingCreditNotesTotal != null ? s.pendingCreditNotesTotal : s.discrepancyCost) || 0).toLocaleString("en-IN", { minimumFractionDigits: 2 })}</span>
        </div>
      </div>
    `;
    document.getElementById("btn-sheet-cancel")?.addEventListener("click", resetInspectionSheet);
    return;
  }

  const supplierChipsHtml = (!s.supplierName && _knownSuppliersCache.length > 0)
    ? `<div class="sheet-supplier-chips">${_knownSuppliersCache.slice(0, 4).map((sup) => {
        const safe = String(sup.name || "").replace(/"/g, "&quot;");
        return `<button type="button" class="sheet-sup-chip" data-sup-name="${safe}">${safe}</button>`;
      }).join("")}</div>`
    : "";

  const supplierHtml = s.supplierName
    ? `<span class="sheet-val">${_escapeHtml(s.supplierName)}</span>`
    : `<span class="sheet-val sheet-placeholder">Listening for supplier name...</span>${supplierChipsHtml}`;

  const itemHtml = s.itemName
    ? `<span class="sheet-val">${s.invoiceNumber ? `${_escapeHtml(s.invoiceNumber)} · ` : ""}${_escapeHtml(s.itemName)}</span>`
    : `<button type="button" class="btn-hairline sheet-inline-scan" id="btn-sheet-scan">Scan Paper Bill</button>`;

  const countText = s.receivedQty > 0
    ? `${_escapeHtml(s.formula || s.receivedQty)} = ${_escapeHtml(s.receivedQty)} · ${_escapeHtml(s.missingQty)} short · ${_escapeHtml(s.damagedQty)} damaged`
    : (s.heardTranscript ? `Heard: “${_escapeHtml(s.heardTranscript)}”` : "Waiting for physical count...");

  const disputedAmt = Number(s.discrepancyCost || 0);
  const isReturnClaim = s.claimType === "EXPIRED_RETURN" || s.claimType === "DAMAGED_RETURN";
  const labelScanAction = (isReturnClaim && !s.grnId)
    ? `<button type="button" class="btn btn-sm btn-secondary copilot-scan-label-btn">Scan Batch Label</button>`
    : "";
  const actionsHtml = s.grnId
    ? `
      <button type="button" class="btn btn-sm btn-secondary copilot-ev-btn">Capture Evidence Photo</button>
      <button type="button" class="btn btn-sm btn-primary copilot-wa-btn">Open WhatsApp</button>
      <button type="button" class="btn btn-sm btn-ghost copilot-export-btn">Export Tally / AP JSON</button>
    `
    : (s.receivedQty > 0
      ? `
        <button type="button" class="btn btn-sm btn-primary copilot-confirm-btn">Confirm &amp; Save GRN</button>
        ${labelScanAction}
        <button type="button" class="btn btn-sm btn-secondary copilot-photo-btn">Take Evidence Photo</button>
      `
      : "");

  const claimBadgeHtml = isReturnClaim
    ? `<span class="sheet-claim-badge ${s.claimType === "EXPIRED_RETURN" ? "claim-expired" : "claim-damaged"}">${s.claimType === "EXPIRED_RETURN" ? "EXPIRED RETURN" : "DAMAGED RETURN"}</span>`
    : `<span class="badge">${s.statusBadge || "IN PROGRESS"}</span>`;
  const batchMetaParts = [];
  if (s.batchCode) batchMetaParts.push(`Batch ${_escapeHtml(s.batchCode)}`);
  if (s.expiryDate) batchMetaParts.push(`Exp ${_escapeHtml(s.expiryDate)}`);
  const batchMetaRow = batchMetaParts.length
    ? `<div class="sheet-row"><span class="sheet-label">Batch / Expiry</span><span class="sheet-val sheet-mono">${batchMetaParts.join(" · ")}</span></div>`
    : "";

  sheet.innerHTML = `
    <div class="sheet-header">
      <span class="sheet-title">Live Inspection</span>
      <div class="sheet-header-right">
        ${claimBadgeHtml}
        <button type="button" class="btn-sheet-cancel" id="btn-sheet-cancel">Cancel / New</button>
      </div>
    </div>
    <div class="sheet-rows">
      <div class="sheet-row sheet-row-stack">
        <span class="sheet-label">Supplier</span>
        ${supplierHtml}
      </div>
      <div class="sheet-row">
        <span class="sheet-label">Invoice / Item</span>
        ${itemHtml}
      </div>
      ${batchMetaRow}
      <div class="sheet-row">
        <span class="sheet-label">Physical Count &amp; Damage</span>
        <span class="sheet-val sheet-mono">${countText}</span>
      </div>
      <div class="sheet-row sheet-row-total">
        <span class="sheet-label">${s.grnId ? `Saved ${s.grnNumber || "GRN"} · Disputed` : (isReturnClaim ? "Credit Note Due" : "Disputed Total")}</span>
        <span class="sheet-val sheet-total-val sheet-mono val-danger">₹${disputedAmt.toLocaleString("en-IN", { minimumFractionDigits: 2 })}</span>
      </div>
    </div>
    ${actionsHtml ? `<div class="sheet-actions">${actionsHtml}</div>` : ""}
  `;

  document.getElementById("btn-sheet-cancel")?.addEventListener("click", resetInspectionSheet);
  document.getElementById("btn-sheet-scan")?.addEventListener("click", () => openInAppCamera("invoice"));
  sheet.querySelectorAll(".sheet-sup-chip").forEach((btn) => {
    btn.addEventListener("click", () => sendCopilotTurn(btn.getAttribute("data-sup-name") || ""));
  });
  const confirmBtn = sheet.querySelector(".copilot-confirm-btn");
  confirmBtn?.addEventListener("click", async () => {
    if (_copilotConfirmInFlight) return;
    _copilotConfirmInFlight = true;
    confirmBtn.disabled = true;
    try {
      if (_activeLabelScanPromise) {
        await Promise.race([_activeLabelScanPromise, new Promise((r) => setTimeout(r, 2500))]);
      }
      await sendCopilotTurn("confirm");
    } finally {
      _copilotConfirmInFlight = false;
      confirmBtn.disabled = false;
    }
  });
  sheet.querySelector(".copilot-scan-label-btn")?.addEventListener("click", () => openInAppCamera("label"));
  sheet.querySelector(".copilot-photo-btn")?.addEventListener("click", () => openInAppCamera("evidence"));
  sheet.querySelector(".copilot-ev-btn")?.addEventListener("click", () => {
    currentGRNId = s.grnId || currentGRNId;
    openInAppCamera("evidence");
  });
  sheet.querySelector(".copilot-wa-btn")?.addEventListener("click", _shareDiscrepancyOnWhatsApp);
  sheet.querySelector(".copilot-export-btn")?.addEventListener("click", () => {
    if (s.grnId) exportGRNPackage(s.grnId, s.grnNumber || s.grnId);
  });
}

function _handleVoiceOsCommand(transcript) {
  const low = String(transcript || "").toLowerCase().trim();
  if (!low) return false;

  const hasNegation = /\b(don't|dont|do not|never|vendam|venam)\b/.test(low);
  if (hasNegation) return false;

  const respondOs = (reply, rearm = true) => {
    _setDockLiveCaption(reply);
    speakCopilotReply(reply, rearm);
    return true;
  };

  if (/\b(ledger kaatu|ledger paakanum|open ledger|show ledger|ledger|deliveries|delivery history|history)\b/.test(low)) {
    navigateTo("deliveries");
    return respondOs("Opened Ledger", true);
  }
  if (/\b(settings-ku po|settings ku po|open settings|settings)\b/.test(low)) {
    navigateTo("settings");
    return respondOs("Opened Settings", true);
  }
  if (/\b(home-ku po|home ku po|back to inspect|inspect|home)\b/.test(low)) {
    navigateTo("home");
    return respondOs("Back to Inspect", true);
  }
  if (/\b(scan bill|bill scan pannu|open camera|scan invoice)\b/.test(low)) {
    _setDockLiveCaption("Opening camera...");
    openInAppCamera("invoice");
    return true;
  }
  if (/\b(dark mode|dark mode maathu|dark theme)\b/.test(low)) {
    applyTheme("dark");
    return respondOs("Dark mode enabled", true);
  }
  if (/\b(light mode|light mode podu|light mode maathu|light theme)\b/.test(low)) {
    applyTheme("light");
    return respondOs("Light mode enabled", true);
  }
  if (/\b(enable shake|shake on pannu)\b/.test(low)) {
    const tgl = document.getElementById("toggle-shake-activate");
    if (tgl) tgl.checked = true;
    enableShakeActivation();
    return respondOs("Shake enabled", true);
  }
  if (/\b(disable shake|shake off pannu)\b/.test(low)) {
    const tgl = document.getElementById("toggle-shake-activate");
    if (tgl) tgl.checked = false;
    disableShakeActivation();
    return respondOs("Shake disabled", true);
  }
  if (/\b(reset demo|demo reset pannu)\b/.test(low)) {
    document.getElementById("btn-reset-demo")?.click();
    return respondOs("Demo data reset", true);
  }
  if (/\b(stop listening|pause mic|mic off pannu)\b/.test(low)) {
    ContinuousVoiceEngine.pause();
    _setDockLiveCaption("Mic paused");
    speakCopilotReply("Mic paused", false);
    return true;
  }
  return false;
}

function _appendCopilotBubble(role, text) {
  if (!text) return;
  if (role === "user") {
    _setDockLiveCaption(`You: ${text}`);
    _inspectionSheetState.active = true;
    _inspectionSheetState.heardTranscript = text;
    _ensureKnownSuppliersLoaded().then(() => renderLiveInspectionSheet());
    renderLiveInspectionSheet();
  } else {
    _inspectionSheetState.systemReply = text;
    _setDockLiveCaption(text);
  }
}

function renderCopilotResponse(data, turnId = null) {
  if (!data) return;
  _traceUpdateFromTurn(data, turnId);
  if (data.transcript && _handleVoiceOsCommand(data.transcript)) {
    return;
  }

  const pill = document.getElementById("copilot-latency-pill");
  if (pill && data.timing_ms) {
    const ms = Math.round(Number(data.timing_ms.total_ms ?? data.timing_ms.nlu_ms ?? 0));
    const tag = data.timing_ms.path === "fast_deterministic" ? "fast" : "AI";
    pill.textContent = `⚡ ${ms}ms (${tag})`;
    pill.classList.remove("hidden");
  }
  if (data.reply_text) {
    _setDockLiveCaption(data.reply_text);
    _inspectionSheetState.systemReply = data.reply_text;
  }

  if (data.ui_command === "show_reconciliation_card" && data.card_data) {
    const c = data.card_data;
    if (_inspectionSheetState.grnId) {
      lastCommittedGRN = null;
      lastEvidencePhotoFile = null;
      lastEvidenceSha256 = null;
    }
    Object.assign(_inspectionSheetState, {
      active: true,
      mode: "receive",
      supplierName: c.supplier_name || _inspectionSheetState.supplierName,
      itemName: c.item_name || _inspectionSheetState.itemName,
      invoiceNumber: c.invoice_number || _inspectionSheetState.invoiceNumber,
      formula: c.formula || "",
      receivedQty: Number(c.received_qty || 0),
      missingQty: Number(c.missing_qty || 0),
      damagedQty: Number(c.damaged_qty || 0),
      discrepancyCost: Number(c.discrepancy_cost || 0),
      statusBadge: c.discrepancy_type || "READY",
      claimType: c.claim_type || "SHORTAGE",
      batchCode: c.batch_code || "",
      expiryDate: c.expiry_date || "",
      heardTranscript: c.heard_transcript || data.transcript || _inspectionSheetState.heardTranscript,
      grnId: null,
    });
    renderLiveInspectionSheet();
    window.SDTCMotion?.animateRupeeValue(
      document.querySelector("#live-inspection-sheet .sheet-total-val"),
      Number(c.discrepancy_cost || 0)
    );
  } else if (data.ui_command === "show_evidence_share_card" && data.card_data) {
    _inspectionDraftGen += 1;
    _activeLabelScanPromise = null;
    const c = data.card_data;
    const committedId = c.grn_id || currentGRNId;
    if (committedId) currentGRNId = committedId;
    lastCommittedGRN = {
      grn_id: committedId,
      grn_number: c.grn_number || "GRN",
      supplier_name: c.supplier_name || _inspectionSheetState.supplierName || "Supplier",
      invoice_ref: c.invoice_number || _inspectionSheetState.invoiceNumber || c.grn_number || committedId,
      disputed_value: Number(c.total_discrepancy_value ?? _inspectionSheetState.discrepancyCost ?? 0),
      received_qty: Number(c.received_qty ?? _inspectionSheetState.receivedQty ?? 0),
      missing_qty: Number(c.missing_qty ?? _inspectionSheetState.missingQty ?? 0),
      damaged_qty: Number(c.damaged_qty ?? _inspectionSheetState.damagedQty ?? 0),
      item_name: c.item_name || _inspectionSheetState.itemName || "Goods",
      shortage_summary: c.shortage_summary || "",
      evidence_sha256: lastEvidenceSha256 || null,
      verify_url: c.verify_url || (committedId ? `/verify/${committedId}` : null),
    };
    Object.assign(_inspectionSheetState, {
      active: true,
      mode: "receive",
      supplierName: c.supplier_name || _inspectionSheetState.supplierName,
      grnId: c.grn_id || currentGRNId,
      grnNumber: c.grn_number || "GRN",
      disputeStatus: c.dispute_status || "SAVED",
      statusBadge: c.dispute_status || "SAVED",
      claimType: c.claim_type || _inspectionSheetState.claimType || "SHORTAGE",
      batchCode: c.batch_code || _inspectionSheetState.batchCode || "",
      expiryDate: c.expiry_date || _inspectionSheetState.expiryDate || "",
      acceptedValue: Number(c.total_accepted_value || 0),
      discrepancyCost: Number(c.total_discrepancy_value || 0),
    });
    renderLiveInspectionSheet();
    loadGRNHistory();
    loadSupplierReliabilityCard();
  } else if (data.ui_command === "open_credit_notes_ledger") {
    setLedgerFilter("credit_notes");
    navigateTo("deliveries");
  } else if (data.ui_command === "show_supplier_card" && data.card_data) {
    const c = data.card_data;
    Object.assign(_inspectionSheetState, {
      active: true,
      mode: "supplier_risk",
      supplierName: c.supplier_name || "Supplier Risk Ledger",
      openClaimsCount: Number(c.open_claims_count || 0),
      totalDeliveries: c.total_deliveries ?? "—",
      discrepancyCost: Number(c.total_disputed_value || 0),
      pendingCreditNotesTotal: c.pending_credit_notes_inr != null ? Number(c.pending_credit_notes_inr) : Number(c.total_disputed_value || 0),
      grossAmount: c.gross_amount != null ? Number(c.gross_amount) : null,
      netPayable: c.net_payable != null ? Number(c.net_payable) : null,
    });
    renderLiveInspectionSheet();
  } else if (data.transcript && _inspectionSheetState.active) {
    _ensureKnownSuppliersLoaded().then(() => renderLiveInspectionSheet());
  }

  if (data.ui_command === "open_invoice_scan") {
    _copilotScanMode = true;
    openInAppCamera("invoice");
  } else if (data.ui_command === "open_evidence_camera") {
    openInAppCamera("evidence");
  } else if (data.ui_command === "trigger_whatsapp_share") {
    document.getElementById("btn-whatsapp-text-fallback")?.click();
  }

  const ttsLang = data.lang_mode || (_onbSelectedLang || currentLanguage || "en");
  speakCopilotReply(data.reply_text, ttsLang);
}

function _newTurnId() {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `turn-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
}

async function sendCopilotTurn(transcript, turnId = null) {
  const clean = (transcript || "").trim();
  if (!clean) return;
  if (_handleVoiceOsCommand(clean)) return;
  const tid = turnId || _newTurnId();
  const t0 = performance.now();
  _appendCopilotBubble("user", clean);
  playEarcon("blip");
  for (let attempt = 0; attempt < 2; attempt++) {
    try {
      const res = await fetch("/api/copilot/turn", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Idempotency-Key": tid,
        },
        body: JSON.stringify({
          session_id: copilotSessionId,
          transcript: clean,
          turn_id: tid,
          ui_context: { current_page: currentPageName },
        }),
      });
      if (res.ok) {
        const data = await res.json();
        _recordVoiceTurnTelemetry({
          turn_id: tid,
          mode: "text",
          e2e_ms: Math.round(performance.now() - t0),
          ...(data.telemetry || {}),
        });
        renderCopilotResponse(data, tid);
        return;
      }
      if (attempt === 0 && res.status >= 500) continue;
      return;
    } catch (e) {
      if (attempt === 0) continue;
      _appendCopilotBubble("ai", "Network slow — please retry or edit manually.");
    }
  }
}

let _ampRafId = null;
let _ampCtx = null;
let _ampSource = null;

function startAmplitudeMeter(stream, targetEl) {
  stopAmplitudeMeter(targetEl);
  if (!stream || !targetEl) return;
  try {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return;
    _ampCtx = _earconCtx && _earconCtx.state !== "closed" ? _earconCtx : new AudioCtx();
    if (_ampCtx.state === "suspended") _ampCtx.resume().catch(() => {});
    const analyser = _ampCtx.createAnalyser();
    analyser.fftSize = 256;
    _ampSource = _ampCtx.createMediaStreamSource(stream);
    _ampSource.connect(analyser);
    const data = new Uint8Array(analyser.frequencyBinCount);
    const tick = () => {
      analyser.getByteTimeDomainData(data);
      let sum = 0;
      for (let i = 0; i < data.length; i++) {
        const v = (data[i] - 128) / 128;
        sum += v * v;
      }
      const rms = Math.min(1, Math.sqrt(sum / data.length) * 3.0);
      targetEl.style.transform = `scale(${(1 + rms * 0.65).toFixed(3)})`;
      _ampRafId = requestAnimationFrame(tick);
    };
    _ampRafId = requestAnimationFrame(tick);
  } catch (e) {}
}

function stopAmplitudeMeter(targetEl) {
  if (_ampRafId) {
    cancelAnimationFrame(_ampRafId);
    _ampRafId = null;
  }
  if (_ampSource) {
    try { _ampSource.disconnect(); } catch (e) {}
    _ampSource = null;
  }
  if (targetEl) targetEl.style.transform = "scale(1)";
}

let _onbRecording = false;
let _onbStarting = false;
let _onbRecorder = null;
let _onbChunks = [];
let _onbStream = null;
let _copilotStarting = false;

function _renderSoundcheckResult(data) {
  const card = document.getElementById("onb-result-card");
  const heardEl = document.getElementById("onb-res-heard");
  const mathEl = document.getElementById("onb-res-math");
  const latEl = document.getElementById("onb-res-latency");
  const statusEl = document.getElementById("onb-orb-status");
  if (!data || !card) return;

  const c = data.card_data || {};
  const recQty = Number(c.received_qty ?? 0);
  const transcript = String(c.heard_transcript || data.transcript || "").trim();
  if (data.empty_asr || !transcript) {
    if (statusEl) statusEl.textContent = "No speech detected — speak clearly or tap Skip";
    return;
  }

  if (heardEl) heardEl.textContent = `"${transcript}"`;
  if (mathEl) {
    if (recQty > 0) {
      const disputedVal = Number(c.discrepancy_cost ?? c.disputed_value ?? 0);
      const disputedSuffix = disputedVal > 0
        ? ` · ₹${disputedVal.toLocaleString("en-IN", { maximumFractionDigits: 2 })} disputed`
        : "";
      mathEl.textContent = `${c.formula || recQty} received · ${c.missing_qty ?? 0} short · ${c.damaged_qty ?? 0} damaged${disputedSuffix}`;
    } else {
      mathEl.textContent = `${data.action || "INTENT"} · ${data.reply_text || "Understood"}`;
    }
  }
  if (latEl && data.timing_ms) {
    latEl.textContent = `⚡ ${Math.round(Number(data.timing_ms.total_ms ?? data.timing_ms.nlu_ms ?? 0))}ms`;
  }
  if (statusEl) statusEl.textContent = "Calibration verified";
  card.classList.remove("hidden");
  playEarcon("blip");
  const ttsLang = /[\u0B80-\u0BFF]/.test(String(data.reply_text || "")) ? "ta-IN" : "en-IN";
  speakCopilotReply(data.reply_text, ttsLang);

  if (_onbAutoEnterTimer) clearTimeout(_onbAutoEnterTimer);
  _onbAutoEnterTimer = setTimeout(() => {
    const flow = document.getElementById("onboarding-flow");
    if (flow && !flow.classList.contains("hidden")) {
      enterWorkspace("home", true);
    }
  }, 2500);
}

async function runSoundcheckDryRun(transcript) {
  const statusEl = document.getElementById("onb-orb-status");
  if (statusEl) statusEl.textContent = "Checking with AI...";
  try {
    const res = await fetch("/api/copilot/turn", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        session_id: "onb-dry-run",
        transcript,
        dry_run: true,
      }),
    });
    if (res.ok) _renderSoundcheckResult(await res.json());
  } catch (e) {
    if (statusEl) statusEl.textContent = "Network slow — tap Simulate or Skip";
  }
}

let continuousVadEnabled = localStorage.getItem("sdtc_continuous_vad") !== "false";

class _ContinuousVoiceEngine {
  constructor() {
    this.state = "PAUSED"; // PAUSED | ARMED | CAPTURING | PROCESSING | SPEAKING
    this.stream = null;
    this.ctx = null;
    this.source = null;
    this.bandpass = null;
    this.processor = null;
    this.silentGain = null;
    this.sampleRate = 48000;
    this.noiseFloor = 0.012;
    this.preRollChunks = [];
    this.preRollSamples = 0;
    this.capturedChunks = [];
    this.capturedSamples = 0;
    this.onsetMs = 0;
    this.speechDurationMs = 0;
    this.trailingSilenceMs = 0;
    this._arming = false;
    this.pttHolding = false;
    this.pttCancelPending = false;
  }

  setState(nextState) {
    this.state = nextState;
    this._syncUI();
  }

  _syncUI() {
    const onbBtn = document.getElementById("onb-orb-btn");
    const onbRing = document.getElementById("onb-orb-ring");
    const onbStatus = document.getElementById("onb-orb-status");
    const copOrb = document.getElementById("btn-copilot-orb");
    const copRing = document.getElementById("copilot-orb-ring");
    const copLabel = document.getElementById("copilot-orb-label");

    const states = ["is-armed", "is-capturing", "is-processing", "is-paused", "recording"];
    [onbBtn, onbRing, copOrb, copRing].forEach((el) => {
      if (!el) return;
      states.forEach((c) => el.classList.remove(c));
    });

    const cls = this.state === "ARMED" ? "is-armed"
      : this.state === "CAPTURING" ? "is-capturing"
      : this.state === "PROCESSING" ? "is-processing"
      : this.state === "SPEAKING" ? "is-armed"
      : "is-paused";

    [onbBtn, onbRing, copOrb, copRing].forEach((el) => el?.classList.add(cls));
    if (onbRing) onbRing.style.transform = "";
    if (copRing) copRing.style.transform = "";
    if (copOrb) copOrb.style.transform = "";

    const msgMap = {
      ARMED: noisyHallMode ? "Push-to-talk — hold the mic" : "Listening — speak naturally",
      CAPTURING: noisyHallMode ? "Push-to-talk — release to send" : "Hearing you...",
      PROCESSING: "Processing...",
      SPEAKING: "Speaking reply...",
      PAUSED: noisyHallMode ? "Push-to-talk — tap mic to speak" : "Mic paused — tap mic to resume",
    };
    const msg = msgMap[this.state] || msgMap.PAUSED;
    if (onbStatus && this.state !== "PROCESSING") onbStatus.textContent = msg;
    if (copLabel) copLabel.textContent = msg;

    const topVoiceState = document.getElementById("top-voice-state");
    if (topVoiceState) {
      topVoiceState.textContent =
        this.state === "ARMED" || this.state === "CAPTURING" ? "Listening"
        : this.state === "PROCESSING" ? "Processing"
        : "Ready";
      topVoiceState.setAttribute("data-state", this.state.toLowerCase());
    }
    const onbBtnSpan = onbBtn?.querySelector("span");
    if (onbBtnSpan) {
      onbBtnSpan.textContent = this.state === "PAUSED" ? "Mic Paused" : "Mic Active";
    }
    if (this.state === "PAUSED" || this.state === "PROCESSING") {
      ["top-audio-meter-fill", "dock-audio-meter-fill", "onb-live-meter-fill"].forEach((id) => {
        const el = document.getElementById(id);
        if (el) el.style.transform = "scaleX(0.08)";
      });
    }

    // Sync topbar Global Mic Pill with ContinuousVoiceEngine when on Home
    if (currentPageName === "home" && !globalCommandModeActive && !activeFormWorkflowId) {
      const globalBtn = document.getElementById("global-mic-btn");
      const globalLbl = document.getElementById("global-mic-state-label");
      const gStateMap = {
        ARMED: ["listening", "Hands-free"],
        CAPTURING: ["listening", "Hearing..."],
        PROCESSING: ["processing", "Thinking..."],
        SPEAKING: ["speaking", "Speaking"],
        PAUSED: ["idle", "Idle"],
      };
      const [gState, gText] = gStateMap[this.state] || gStateMap.PAUSED;
      if (globalBtn) globalBtn.setAttribute("data-global-state", gState);
      if (globalLbl) globalLbl.textContent = gText;
    }
  }

  async arm() {
    if (this._arming || this.state === "CAPTURING" || this.state === "PROCESSING") return true;
    this._arming = true;
    try {
      unlockNeuralAudio();
      if (!this.stream || this.stream.getAudioTracks().every((t) => t.readyState !== "live")) {
        if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
          this.setState("PAUSED");
          document.getElementById("onb-mic-hint")?.classList.remove("hidden");
          return false;
        }
        this.stream = await navigator.mediaDevices.getUserMedia({
          audio: {
            channelCount: 1,
            sampleRate: 16000,
            echoCancellation: true,
            noiseSuppression: true,
            autoGainControl: true,
          },
        });
      }
      if (!this.ctx || this.ctx.state === "closed") {
        const AudioCtx = window.AudioContext || window.webkitAudioContext;
        this.ctx = new AudioCtx();
      }
      if (this.ctx.state === "suspended") {
        await this.ctx.resume();
      }
      this.sampleRate = this.ctx.sampleRate || 48000;

      if (!this.processor) {
        this.source = this.ctx.createMediaStreamSource(this.stream);
        this.bandpass = this.ctx.createBiquadFilter();
        this.bandpass.type = "bandpass";
        this.bandpass.frequency.value = 1200;
        this.bandpass.Q.value = 0.7;

        this.processor = this.ctx.createScriptProcessor(2048, 1, 1);
        this.silentGain = this.ctx.createGain();
        this.silentGain.gain.value = 0;

        this.processor.onaudioprocess = (ev) => this._onAudioFrame(ev);
        this.source.connect(this.bandpass);
        this.bandpass.connect(this.processor);
        this.processor.connect(this.silentGain);
        this.silentGain.connect(this.ctx.destination);
      }

      document.getElementById("onb-mic-hint")?.classList.add("hidden");
      this.onsetMs = 0;
      this.speechDurationMs = 0;
      this.trailingSilenceMs = 0;
      this.capturedChunks = [];
      this.capturedSamples = 0;
      this.setState("ARMED");
      return true;
    } catch (e) {
      this.setState("PAUSED");
      document.getElementById("onb-mic-hint")?.classList.remove("hidden");
      return false;
    } finally {
      this._arming = false;
    }
  }

  pause() {
    this.pttHolding = false;
    this.pttCancelPending = false;
    this.onsetMs = 0;
    this.speechDurationMs = 0;
    this.trailingSilenceMs = 0;
    this.capturedChunks = [];
    this.capturedSamples = 0;
    this.preRollChunks = [];
    this.preRollSamples = 0;
    this.setState("PAUSED");
  }

  handleOrbTap() {
    if (noisyHallMode) {
      // Pointer handlers already resolved this gesture (hold-to-talk / tap-to-stop).
      if (Date.now() - _pttLastPointerActionAt < 700) return;
      if (this.state === "CAPTURING") this.endPushToTalk();
      else if (this.state === "SPEAKING") { stopAllTtsPlayback(); this.beginPushToTalk(); }
      else if (this.state === "ARMED" || this.state === "PAUSED") this.beginPushToTalk();
      return;
    }
    if (this.state === "CAPTURING") {
      this.forceCommit();
    } else if (this.state === "SPEAKING") {
      stopAllTtsPlayback();
      this.arm();
    } else if (this.state === "ARMED") {
      this.pause();
    } else if (this.state === "PAUSED") {
      this.arm();
    }
  }

  async beginPushToTalk() {
    if (!noisyHallMode) return false;
    if (this.state === "CAPTURING") {
      // Second tap while capturing = stop & send.
      this.endPushToTalk();
      return true;
    }
    if (this.state === "PROCESSING" || this._arming) return false;
    if (this.state === "SPEAKING") stopAllTtsPlayback();

    this.pttCancelPending = false;
    this.pttHolding = true;
    const ok = await this.arm();
    if (!ok) {
      this.pttHolding = false;
      return false;
    }
    if (this.pttCancelPending || !this.pttHolding) {
      this.pttCancelPending = false;
      this.pttHolding = false;
      return false;
    }
    this.capturedChunks = [];
    this.capturedSamples = 0;
    this.preRollChunks = [];
    this.preRollSamples = 0;
    this.onsetMs = 0;
    this.speechDurationMs = 0;
    this.trailingSilenceMs = 0;
    this.setState("CAPTURING");
    setVoiceState("listening", "Listening — release to send");
    _diagLog("ptt_capture_start", { sessionId: currentSessionId, page: currentPageName });
    return true;
  }

  endPushToTalk() {
    this.pttHolding = false;
    if (this.state === "CAPTURING") {
      _diagLog("ptt_capture_end", {
        capturedMs: Math.round((this.capturedSamples / (this.sampleRate || 48000)) * 1000),
        speechMs: Math.round(this.speechDurationMs || 0),
      });
      if (this.capturedSamples === 0) {
        this.setState(_handsFreeVadActive() ? "ARMED" : "PAUSED");
        return;
      }
      this._sealAndSubmit(true);
      return;
    }
    // Release arrived while the async arm() was still resolving: drop this press.
    this.pttCancelPending = true;
  }

  forceCommit() {
    if (this.state !== "CAPTURING") return;
    this._sealAndSubmit(true);
  }

  _pushPreRoll(frameCopy) {
    const maxSamples = Math.round(this.sampleRate * 0.32);
    this.preRollChunks.push(frameCopy);
    this.preRollSamples += frameCopy.length;
    while (this.preRollSamples > maxSamples && this.preRollChunks.length > 1) {
      const dropped = this.preRollChunks.shift();
      this.preRollSamples -= dropped.length;
    }
  }

  _onAudioFrame(ev) {
    if (this.state !== "ARMED" && this.state !== "CAPTURING" && this.state !== "SPEAKING") return;
    const input = ev.inputBuffer.getChannelData(0);
    const frameCopy = new Float32Array(input.length);
    frameCopy.set(input);
    const frameMs = (input.length / this.sampleRate) * 1000.0;

    let sumSq = 0;
    for (let i = 0; i < input.length; i++) sumSq += input[i] * input[i];
    const frameRms = Math.sqrt(sumSq / input.length);

    if (this.state === "SPEAKING") {
      this._pushPreRoll(frameCopy);
      const bargeInThresh = Math.max(0.032, this.noiseFloor * 4.2);
      if (frameRms > bargeInThresh) {
        this.bargeInMs = (this.bargeInMs || 0) + frameMs;
        if (this.bargeInMs >= 45) {
          this.bargeInMs = 0;
          stopAllTtsPlayback();
          if (_audioAbortController) {
            try { _audioAbortController.abort(); } catch (_e) {}
            _audioAbortController = null;
          }
          this.capturedChunks = this.preRollChunks.slice();
          this.capturedSamples = this.preRollSamples;
          this.preRollChunks = [];
          this.preRollSamples = 0;
          this.speechDurationMs = 45;
          this.trailingSilenceMs = 0;
          this.onsetMs = 0;
          this.setState("CAPTURING");
        }
      } else {
        this.bargeInMs = 0;
      }
      return;
    }
    this.bargeInMs = 0;

    const meterPct = Math.min(1, Math.max(0.08, frameRms * 12.0)).toFixed(3);
    ["top-audio-meter-fill", "dock-audio-meter-fill", "onb-live-meter-fill"].forEach((id) => {
      const el = document.getElementById(id);
      if (el) el.style.transform = `scaleX(${meterPct})`;
    });

    const onsetThresh = Math.max(0.012, this.noiseFloor * 2.6);
    const holdThresh = Math.max(0.009, this.noiseFloor * 1.9);

    if (this.state === "ARMED") {
      this._pushPreRoll(frameCopy);
      // Noisy Hall Mode: ambient noise must never auto-start a recording.
      if (noisyHallMode) {
        this.noiseFloor = Math.min(0.045, Math.max(0.004, this.noiseFloor * 0.94 + frameRms * 0.06));
        return;
      }
      if (frameRms > onsetThresh) {
        this.onsetMs += frameMs;
        if (this.onsetMs >= 120) {
          this.capturedChunks = this.preRollChunks.slice();
          this.capturedSamples = this.preRollSamples;
          this.preRollChunks = [];
          this.preRollSamples = 0;
          this.speechDurationMs = this.onsetMs;
          this.trailingSilenceMs = 0;
          this.onsetMs = 0;
          this.setState("CAPTURING");
        }
      } else {
        this.onsetMs = 0;
        this.noiseFloor = Math.min(0.045, Math.max(0.004, this.noiseFloor * 0.94 + frameRms * 0.06));
      }
      return;
    }

    // CAPTURING
    this.capturedChunks.push(frameCopy);
    this.capturedSamples += frameCopy.length;

    if (frameRms >= holdThresh) {
      this.speechDurationMs += frameMs;
      this.trailingSilenceMs = 0;
    } else {
      this.trailingSilenceMs += frameMs;
    }

    const totalCapturedMs = (this.capturedSamples / this.sampleRate) * 1000.0;
    if (noisyHallMode) {
      // Push-to-talk stops strictly on release/tap; only a safety cap closes a stuck hold.
      if (totalCapturedMs >= MAX_UTTERANCE_MS) this._sealAndSubmit(true);
      return;
    }
    if (this.trailingSilenceMs >= 1100 || totalCapturedMs >= 15000) {
      this._sealAndSubmit(false);
    }
  }

  _sealAndSubmit(forced) {
    const chunks = this.capturedChunks;
    const totalSamples = this.capturedSamples;
    const speechMs = this.speechDurationMs;
    this.capturedChunks = [];
    this.capturedSamples = 0;
    this.onsetMs = 0;
    this.speechDurationMs = 0;
    this.trailingSilenceMs = 0;

    if (!forced && speechMs < 380) {
      this.setState(_handsFreeVadActive() ? "ARMED" : "PAUSED");
      return;
    }
    if (!chunks.length || totalSamples === 0) {
      this.setState(_handsFreeVadActive() ? "ARMED" : "PAUSED");
      return;
    }

    playEarcon("blip");
    this.setState("PROCESSING");

    const merged = new Float32Array(totalSamples);
    let offset = 0;
    for (const c of chunks) {
      merged.set(c, offset);
      offset += c.length;
    }
    const wavBlob = _encodeMonoWav16k(merged, this.sampleRate);
    const onbFlow = document.getElementById("onboarding-flow");
    if (onbFlow && !onbFlow.classList.contains("hidden")) {
      submitOnboardingSoundcheckAudio(wavBlob);
    } else {
      submitCopilotAudio(wavBlob);
    }
  }
}

const ContinuousVoiceEngine = new _ContinuousVoiceEngine();

// ----------------- Noisy Hall Mode (Push-to-Talk) controls -----------------
function _applyNoisyHallMode(next, { persist = true } = {}) {
  noisyHallMode = Boolean(next);
  if (persist) {
    try { localStorage.setItem("sdtc_noisy_hall_ptt", String(noisyHallMode)); } catch (_e) {}
  }
  const toggle = document.getElementById("toggle-noisy-hall");
  if (toggle) toggle.checked = noisyHallMode;
  const label = document.getElementById("noisy-hall-label");
  if (label) label.textContent = noisyHallMode ? "Enabled" : "Disabled";
  const quick = document.getElementById("btn-ptt-quick");
  if (quick) {
    quick.classList.toggle("is-on", noisyHallMode);
    quick.setAttribute("aria-pressed", String(noisyHallMode));
    quick.textContent = noisyHallMode ? "PTT ON" : "PTT";
  }
  _diagLog("noisy_hall_mode", { enabled: noisyHallMode });
  ContinuousVoiceEngine._syncUI();

  if (!persist) return;

  if (noisyHallMode) {
    // Park ambient capture: the next recording starts only from a press/tap.
    if (ContinuousVoiceEngine.state !== "PAUSED") ContinuousVoiceEngine.pause();
    if (isRecordingUtterance) _finishUtteranceRecording();
  } else if (currentPageName === "home" && continuousVadEnabled) {
    ContinuousVoiceEngine.arm().catch(() => {});
  }
  showGlobalVoiceBanner(
    "Noisy Hall",
    noisyHallMode ? "Push-to-talk ON — hold or tap the mic to speak" : "Hands-free voice resumed"
  );
}

function _bindPushToTalkButton(el, { legacy = false } = {}) {
  if (!el) return;
  el.addEventListener("pointerdown", (e) => {
    if (!noisyHallMode) return;
    if (e.pointerType === "mouse" && e.button !== 0) return;
    _pttPointerDown = true;
    _pttPressStart = Date.now();
    _pttLastPointerActionAt = Date.now();
    try { el.setPointerCapture(e.pointerId); } catch (_e) {}
    if (legacy) legacyPushToTalkBegin();
    else ContinuousVoiceEngine.beginPushToTalk();
  });
  const release = () => {
    if (!noisyHallMode || !_pttPointerDown) return;
    _pttPointerDown = false;
    _pttLastPointerActionAt = Date.now();
    // Short tap leaves capture running (tap again to stop); a hold sends on release.
    if (Date.now() - _pttPressStart >= 280) {
      if (legacy) legacyPushToTalkEnd();
      else ContinuousVoiceEngine.endPushToTalk();
    }
  };
  el.addEventListener("pointerup", release);
  el.addEventListener("pointercancel", release);
}

function initNoisyHallControls() {
  _applyNoisyHallMode(noisyHallMode, { persist: false });
  document.getElementById("btn-ptt-quick")?.addEventListener("click", () => _applyNoisyHallMode(!noisyHallMode));
  const settingsToggle = document.getElementById("toggle-noisy-hall");
  settingsToggle?.addEventListener("change", () => _applyNoisyHallMode(settingsToggle.checked));

  // Copilot voice bar + onboarding orb: push-to-talk through the copilot engine.
  _bindPushToTalkButton(document.getElementById("btn-copilot-orb"));
  _bindPushToTalkButton(document.getElementById("onb-orb-btn"));
  _bindPushToTalkButton(document.getElementById("global-mic-btn"));

  // Legacy receive-page mic controls: push-to-talk through the Sarvam/Web-Speech pipeline.
  _bindPushToTalkButton(document.getElementById("mic-btn"), { legacy: true });
  document.querySelectorAll(".mic-btn-dock").forEach((el) => _bindPushToTalkButton(el, { legacy: true }));
}


async function submitOnboardingSoundcheckAudio(wavBlob) {
  const statusEl = document.getElementById("onb-orb-status");
  if (statusEl) statusEl.textContent = "Listening complete — transcribing...";
  const stageTimer = setTimeout(() => {
    if (ContinuousVoiceEngine.state === "PROCESSING" && statusEl) {
      statusEl.textContent = "Understanding Tamil/English & checking math...";
    }
  }, 900);
  try {
    if (!wavBlob || wavBlob.size <= 44) {
      if (statusEl) statusEl.textContent = "Mic captured silence — check Chrome mic permission or Bluetooth";
      ContinuousVoiceEngine.arm();
      return;
    }
    const fd = new FormData();
    fd.append("audio", wavBlob, "soundcheck.wav");
    fd.append("session_id", "onb-dry-run");
    fd.append("dry_run", "true");
    const res = await fetch("/api/copilot/audio", { method: "POST", body: fd });
    if (res.ok) {
      _renderSoundcheckResult(await res.json());
    } else {
      const errJson = await res.json().catch(() => ({}));
      const detail = errJson?.detail?.message || errJson?.detail || `HTTP ${res.status}`;
      if (statusEl) statusEl.textContent = `Voice check error (${detail}) — tap Simulate or Skip`;
      if (_handsFreeVadActive()) ContinuousVoiceEngine.arm();
    }
  } catch (err) {
    if (statusEl) statusEl.textContent = `Upload failed (${err?.message || "network"}) — tap Simulate or Skip`;
    if (_handsFreeVadActive()) ContinuousVoiceEngine.arm();
  } finally {
    clearTimeout(stageTimer);
  }
}

function _runWebSpeechFallbackToCopilot(turnId) {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR) return false;
  try {
    const rec = new SR();
    rec.lang = currentLanguage || "en-IN";
    rec.interimResults = false;
    rec.maxAlternatives = 1;
    let handled = false;
    const label = document.getElementById("copilot-orb-label");
    if (label) label.textContent = "Browser speech fallback — speak again...";
    rec.onresult = (ev) => {
      handled = true;
      const text = ev?.results?.[0]?.[0]?.transcript || "";
      if (text.trim()) {
        sendCopilotTurn(text.trim(), turnId);
      } else if (_handsFreeVadActive()) {
        ContinuousVoiceEngine.arm();
      }
    };
    rec.onerror = () => {
      if (!handled && _handsFreeVadActive()) ContinuousVoiceEngine.arm();
    };
    rec.onend = () => {
      if (!handled && _handsFreeVadActive()) ContinuousVoiceEngine.arm();
    };
    rec.start();
    return true;
  } catch (_e) {
    return false;
  }
}

async function submitCopilotAudio(wavBlob) {
  const label = document.getElementById("copilot-orb-label");
  if (label) label.textContent = "Transcribing...";
  const stageTimer = setTimeout(() => {
    if (ContinuousVoiceEngine.state === "PROCESSING" && label) {
      label.textContent = "Understanding & checking math...";
    }
  }, 900);
  const tid = _newTurnId();
  const t0 = performance.now();
  const ctrl = new AbortController();
  _audioAbortController = ctrl;
  try {
    const fd = new FormData();
    fd.append("audio", wavBlob, "copilot.wav");
    fd.append("session_id", copilotSessionId);
    fd.append("turn_id", tid);
    fd.append("ui_context", JSON.stringify({ current_page: currentPageName }));
    const res = await fetch("/api/copilot/audio", {
      method: "POST",
      headers: { "X-Idempotency-Key": tid },
      body: fd,
      signal: ctrl.signal,
    });
    if (res.ok) {
      const data = await res.json();
      _recordVoiceTurnTelemetry({
        turn_id: tid,
        mode: "audio",
        e2e_ms: Math.round(performance.now() - t0),
        ...(data.telemetry || {}),
      });
      if (data.transcript && _handleVoiceOsCommand(data.transcript)) {
        return;
      }
      if (data.transcript) _appendCopilotBubble("user", data.transcript);
      renderCopilotResponse(data, tid);
    } else if (res.status === 503 && _runWebSpeechFallbackToCopilot(tid)) {
      return;
    } else if (_handsFreeVadActive()) {
      ContinuousVoiceEngine.arm();
    }
  } catch (err) {
    if (err?.name === "AbortError") return;
    if (_runWebSpeechFallbackToCopilot(tid)) {
      return;
    }
    _appendCopilotBubble("ai", "Audio upload failed — use Wispr Flow dictation or retry.");
    if (_handsFreeVadActive()) ContinuousVoiceEngine.arm();
  } finally {
    if (_audioAbortController === ctrl) _audioAbortController = null;
    clearTimeout(stageTimer);
    if (ContinuousVoiceEngine.state === "PROCESSING") {
      ContinuousVoiceEngine.setState(_handsFreeVadActive() ? "ARMED" : "PAUSED");
    }
  }
}

async function startOnbOrbRecording() { ContinuousVoiceEngine.handleOrbTap(); }
function stopOnbOrbRecording() { ContinuousVoiceEngine.pause(); }
async function startCopilotOrbRecording() { ContinuousVoiceEngine.handleOrbTap(); }
function stopCopilotOrbRecording() { ContinuousVoiceEngine.pause(); }

function initVoiceCopilot() {
  document.getElementById("btn-ledger-filter-all")?.addEventListener("click", () => window.setLedgerFilter("all"));
  document.getElementById("btn-ledger-filter-credit")?.addEventListener("click", () => window.setLedgerFilter("credit_notes"));
  document.getElementById("btn-copilot-orb")?.addEventListener("click", () => ContinuousVoiceEngine.handleOrbTap());
  document.getElementById("copilot-dictate-form")?.addEventListener("submit", (e) => {
    e.preventDefault();
    const inp = document.getElementById("copilot-dictate-input");
    const val = inp?.value.trim();
    if (val) {
      inp.value = "";
      sendCopilotTurn(val);
    }
  });
  document.querySelectorAll(".copilot-prompt-chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      unlockNeuralAudio();
      const p = btn.getAttribute("data-prompt");
      if (p) sendCopilotTurn(p);
    });
  });
  // Pre-warm onboarding greeting neural TTS cache silently
  try {
    const defCue = (_ONB_SAMPLE_PHRASES[_onbSelectedLang] || _ONB_SAMPLE_PHRASES["ta-IN"]).cue;
    fetch("/api/tts", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text: defCue, lang: _onbSelectedLang || "ta-IN", speaker: selectedTtsSpeaker }),
    }).catch(() => {});
  } catch (e) {}
}
