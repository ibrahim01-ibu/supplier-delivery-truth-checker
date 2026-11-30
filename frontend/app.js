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

window.__voiceDiag = {
  get entries() {
    return _voiceDiagEntries.slice();
  },
  clear() {
    _voiceDiagEntries.length = 0;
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
  shakePeakTimestamps = shakePeakTimestamps.filter((ts) => now - ts <= SHAKE_WINDOW_MS);
  shakePeakTimestamps.push(now);

  if (shakePeakTimestamps.length >= SHAKE_REQUIRED_PEAKS) {
    if (now - lastShakeTriggeredAt < SHAKE_COOLDOWN_MS) return;
    lastShakeTriggeredAt = now;
    shakePeakTimestamps = [];
    showGlobalVoiceBanner("Shake detected", "Listening activated by shake gesture.");
    activateGlobalListening();
  }
}

async function enableShakeActivation() {
  if (typeof window === "undefined" || !("DeviceMotionEvent" in window)) {
    shakeEnabled = false;
    localStorage.setItem(SHAKE_STORAGE_KEY, "0");
    _updateShakeUI("Unsupported motion sensor");
    showGlobalVoiceBanner("Unsupported motion sensor", "DeviceMotion is not supported on this device/browser. Use the microphone button.");
    return false;
  }

  if (typeof window.DeviceMotionEvent.requestPermission === "function") {
    try {
      const perm = await window.DeviceMotionEvent.requestPermission();
      if (perm !== "granted") {
        shakeEnabled = false;
        localStorage.setItem(SHAKE_STORAGE_KEY, "0");
        _updateShakeUI("Permission denied");
        showGlobalVoiceBanner("Permission denied", "Motion sensor permission was denied. Use the microphone button.");
        return false;
      }
      _updateShakeUI("Granted");
    } catch (err) {
      shakeEnabled = false;
      localStorage.setItem(SHAKE_STORAGE_KEY, "0");
      _updateShakeUI("Permission denied");
      showGlobalVoiceBanner("Permission denied", "Could not obtain motion sensor permission.");
      return false;
    }
  } else {
    _updateShakeUI("Available (browser)");
  }

  shakeEnabled = true;
  localStorage.setItem(SHAKE_STORAGE_KEY, "1");
  if (!shakeMotionAttached) {
    window.addEventListener("devicemotion", _handleDeviceMotion);
    shakeMotionAttached = true;
  }
  _updateShakeUI();
  showGlobalVoiceBanner("Shake enabled", "Shake activation enabled. Shake gently to start listening.");
  return true;
}

function disableShakeActivation() {
  shakeEnabled = false;
  shakePeakTimestamps = [];
  localStorage.setItem(SHAKE_STORAGE_KEY, "0");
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
  const saved = localStorage.getItem(SHAKE_STORAGE_KEY) === "1";
  const needsExplicitPerm = typeof window.DeviceMotionEvent.requestPermission === "function";
  if (saved && !needsExplicitPerm) {
    shakeEnabled = true;
    if (!shakeMotionAttached) {
      window.addEventListener("devicemotion", _handleDeviceMotion);
      shakeMotionAttached = true;
    }
    _updateShakeUI("Available (browser)");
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
const ONBOARDING_STORAGE_KEY = "sdtc_onboarded";
let currentOnboardingSlide = 0;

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

function showWelcomeScreen() {
  document.getElementById("page-welcome")?.classList.remove("hidden");
  document.getElementById("page-onboarding")?.classList.add("hidden");
  document.getElementById("app-shell")?.classList.add("hidden");
}

function showOnboardingScreen(startSlide = 0) {
  currentOnboardingSlide = startSlide;
  document.getElementById("page-welcome")?.classList.add("hidden");
  document.getElementById("page-onboarding")?.classList.remove("hidden");
  document.getElementById("app-shell")?.classList.add("hidden");
  _renderOnboardingSlide();
}

function _renderOnboardingSlide() {
  const slides = document.querySelectorAll(".onboarding-slide");
  const dots = document.querySelectorAll(".onboarding-dot");
  const btnBack = document.getElementById("btn-onboard-back");
  const btnNext = document.getElementById("btn-onboard-next");

  slides.forEach((s, i) => s.classList.toggle("active", i === currentOnboardingSlide));
  dots.forEach((d, i) => d.classList.toggle("active", i === currentOnboardingSlide));
  if (btnBack) btnBack.disabled = currentOnboardingSlide === 0;
  if (btnNext) {
    btnNext.textContent = currentOnboardingSlide >= slides.length - 1
      ? "Continue to Demo Workspace"
      : "Continue";
  }
}

const ONBOARDING_VERSION = "2";

function enterWorkspace(initialPage = "home", hideWhatsNew = true) {
  if (hideWhatsNew) {
    localStorage.setItem(ONBOARDING_STORAGE_KEY, ONBOARDING_VERSION);
    document.getElementById("whats-new-voice-card")?.classList.add("hidden");
  }
  document.getElementById("page-welcome")?.classList.add("hidden");
  document.getElementById("page-onboarding")?.classList.add("hidden");
  document.getElementById("app-shell")?.classList.remove("hidden");
  navigateTo(initialPage);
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
  const onboardVersion = localStorage.getItem(ONBOARDING_STORAGE_KEY);
  if (onboardVersion === ONBOARDING_VERSION) {
    enterWorkspace("home", true);
  } else if (onboardVersion === "1") {
    enterWorkspace("home", false);
    document.getElementById("whats-new-voice-card")?.classList.remove("hidden");
  } else {
    showWelcomeScreen();
  }

  document.getElementById("btn-whats-new-settings")?.addEventListener("click", () => {
    localStorage.setItem(ONBOARDING_STORAGE_KEY, ONBOARDING_VERSION);
    document.getElementById("whats-new-voice-card")?.classList.add("hidden");
    navigateTo("settings");
    document.getElementById("settings-voice-controls")?.scrollIntoView({ behavior: "smooth" });
  });
  document.getElementById("btn-whats-new-dismiss")?.addEventListener("click", () => {
    localStorage.setItem(ONBOARDING_STORAGE_KEY, ONBOARDING_VERSION);
    document.getElementById("whats-new-voice-card")?.classList.add("hidden");
  });
  document.getElementById("btn-onboard-configure-voice")?.addEventListener("click", () => {
    enterWorkspace("settings", true);
    document.getElementById("settings-voice-controls")?.scrollIntoView({ behavior: "smooth" });
  });

  // Welcome & Onboarding controls
  document.getElementById("btn-welcome-start")?.addEventListener("click", () => showOnboardingScreen(0));
  document.getElementById("btn-welcome-how")?.addEventListener("click", () => showOnboardingScreen(0));
  document.getElementById("btn-onboard-back")?.addEventListener("click", () => {
    if (currentOnboardingSlide > 0) {
      currentOnboardingSlide -= 1;
      _renderOnboardingSlide();
    }
  });
  document.getElementById("btn-onboard-next")?.addEventListener("click", () => {
    const slides = document.querySelectorAll(".onboarding-slide");
    if (currentOnboardingSlide < slides.length - 1) {
      currentOnboardingSlide += 1;
      _renderOnboardingSlide();
    } else {
      enterWorkspace("home");
    }
  });
  document.getElementById("btn-onboard-skip")?.addEventListener("click", () => enterWorkspace("home"));
  document.getElementById("btn-replay-onboarding")?.addEventListener("click", () => showOnboardingScreen(0));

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

  // Supplier modal listeners
  const modalSupplier = document.getElementById("modal-supplier");
  const formCreateSupplier = document.getElementById("form-create-supplier");
  document.getElementById("btn-dash-add-supplier")?.addEventListener("click", () => modalSupplier?.classList.remove("hidden"));
  document.getElementById("btn-close-supplier")?.addEventListener("click", () => { clearActiveFormWorkflow(); modalSupplier?.classList.add("hidden"); });
  document.getElementById("btn-cancel-supplier")?.addEventListener("click", () => { clearActiveFormWorkflow(); modalSupplier?.classList.add("hidden"); });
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
      clearActiveFormWorkflow();
      modalSupplier?.classList.add("hidden");
      formCreateSupplier.reset();
      showGlobalVoiceBanner("Saved", `Supplier ${name} saved.`);
    } catch (err) {
      alert("Failed to create supplier");
    }
  });

  // Modal listeners (header + dashboard quick actions)
  if (btnNewPO) btnNewPO.addEventListener("click", () => modalPO.classList.remove("hidden"));
  document.getElementById("btn-dash-add-po")?.addEventListener("click", () => modalPO.classList.remove("hidden"));
  if (btnCloseModal) btnCloseModal.addEventListener("click", () => { clearActiveFormWorkflow(); modalPO.classList.add("hidden"); });
  if (btnCancelPO) btnCancelPO.addEventListener("click", () => { clearActiveFormWorkflow(); modalPO.classList.add("hidden"); });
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
    if (btnNewInvoice) btnNewInvoice.addEventListener("click", () => modalInvoice.classList.remove("hidden"));
    if (btnDashAddInvoice) btnDashAddInvoice.addEventListener("click", () => modalInvoice.classList.remove("hidden"));
    btnCloseInvoice.addEventListener("click", () => { clearActiveFormWorkflow(); modalInvoice.classList.add("hidden"); });
    btnCancelInvoice.addEventListener("click", () => { clearActiveFormWorkflow(); modalInvoice.classList.add("hidden"); });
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
          body: JSON.stringify({ invoice_number: invNumber, po_number: poNumber, supplier_name: supplierName, items: items })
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
        alert(`Supplier Invoice ${invNumber} linked to ${poNumber} saved successfully!`);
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
        if (silentFor >= VAD_SILENCE_MS || duration >= MAX_UTTERANCE_MS) {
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

function stopSarvamAudioPipeline(nextState = "ready", nextLabel = "Voice paused") {
  isRecognitionActive = false;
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
    const timeoutId = setTimeout(() => controller.abort(), 18000);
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
    const timeoutId = setTimeout(() => controller.abort(), 18000);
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
      showGlobalVoiceBanner("Error", "Could not process voice command.");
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
    const timeoutId = setTimeout(() => controller.abort(), 18000);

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

        // Empty ASR transcript must NOT trigger interruptive TTS; quietly resume listening
        if ((data.empty_asr || data.transcript === "") && data.state !== "COMPLETED") {
          liveTranscriptEl.textContent = "Listening...";
          if (isRecognitionActive && !isSystemSpeaking) {
            setVoiceState("listening", "Listening");
          }
          return;
        }

        if (data.transcript) {
          liveTranscriptEl.textContent = `"${data.transcript}"`;
        }
        setVoiceState("processing", "Understanding");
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
    if (!isRecognitionActive) {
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
    setVoiceState("processing", "Understanding");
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
    setVoiceState("processing", "Understanding");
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

  if (data.session) {
    renderSessionState(data.session);
  }

  if (data.summary) {
    renderReconciliation(data.summary);
  }

  if (data.grn_id) {
    currentGRNId = data.grn_id;
    btnViewGRN.classList.remove("hidden");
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
}

// ----------------- Reports & PO Creation -----------------

function openCurrentGRNReport() {
  if (!currentGRNId) return;
  reportIframe.setAttribute("data-grn-id", currentGRNId);
  reportIframe.setAttribute("data-grn-number", currentGRNId);
  reportIframe.src = `/api/grns/${currentGRNId}/html`;
  modalReport.classList.remove("hidden");
}

async function loadGRNHistory() {
  const dashRecentEl = document.getElementById("dash-recent-grns");
  try {
    const res = await fetch("/api/grns");
    const grns = await res.json();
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
            : `<span class="status-badge badge-discrepancy">DEBIT NOTE</span>`;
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

    if (grns.length === 0) {
      grnListEmpty.classList.remove("hidden");
      grnTable.classList.add("hidden");
      return;
    }

    grnListEmpty.classList.add("hidden");
    grnTable.classList.remove("hidden");
    grnTableBody.innerHTML = "";

    grns.forEach(g => {
      const tr = document.createElement("tr");
      const isClean = g.total_discrepancy_value === 0;
      const statusBadge = isClean
        ? `<span class="status-badge badge-clean">CLEAN</span>`
        : `<span class="status-badge badge-discrepancy">DEBIT NOTE</span>`;

      tr.innerHTML = `
        <td data-label="GRN number"><strong>${g.grn_number}</strong></td>
        <td class="mono" data-label="PO number">${g.po_number}</td>
        <td data-label="Supplier">${g.supplier_name}</td>
        <td data-label="Date">${g.received_date}</td>
        <td class="num val-positive" data-label="Accepted value">₹${g.total_accepted_value.toLocaleString('en-IN', {minimumFractionDigits: 2})}</td>
        <td class="num ${isClean ? '' : 'val-danger'}" data-label="Discrepancy">₹${g.total_discrepancy_value.toLocaleString('en-IN', {minimumFractionDigits: 2})}</td>
        <td data-label="Status">${statusBadge}</td>
        <td data-label="Action">
          <div class="grn-action-group">
            <button class="btn btn-sm btn-secondary" type="button" onclick="viewSpecificGRN('${g.id}', '${g.grn_number}')">View GRN</button>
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
