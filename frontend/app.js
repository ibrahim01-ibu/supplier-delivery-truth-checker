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
  micStatusDot.className = dotClassMap[stateKey] || "dot dot-idle";
  if (labelText) {
    micStatusLabel.textContent = labelText;
  }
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
  initAsrStatus();
  initSpeechRecognition();
  loadGRNHistory();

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
      await handleSpokenInput(val, "text_fallback");
    });
  }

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

  micBtn.addEventListener("click", toggleSpeechRecognition);
  btnStartSession.addEventListener("click", startReceivingSession);
  btnViewGRN.addEventListener("click", openCurrentGRNReport);

  // Modal listeners
  btnNewPO.addEventListener("click", () => modalPO.classList.remove("hidden"));
  btnCloseModal.addEventListener("click", () => modalPO.classList.add("hidden"));
  btnCancelPO.addEventListener("click", () => modalPO.classList.add("hidden"));
  btnAddPORow.addEventListener("click", addPORow);
  formCreatePO.addEventListener("submit", handleCreatePO);

  btnCloseReport.addEventListener("click", () => modalReport.classList.add("hidden"));
  btnPrintReport.addEventListener("click", () => reportIframe.contentWindow.print());
  btnRefreshGRNs.addEventListener("click", loadGRNHistory);

  // Invoice modal listeners
  const modalInvoice = document.getElementById("modal-invoice");
  const btnNewInvoice = document.getElementById("btn-new-invoice");
  const btnCloseInvoice = document.getElementById("btn-close-invoice");
  const btnCancelInvoice = document.getElementById("btn-cancel-invoice");
  const formCreateInvoice = document.getElementById("form-create-invoice");
  const btnAddInvRow = document.getElementById("btn-add-inv-row");
  const invItemsListEl = document.getElementById("inv-items-list");

  if (btnNewInvoice) {
    btnNewInvoice.addEventListener("click", () => modalInvoice.classList.remove("hidden"));
    btnCloseInvoice.addEventListener("click", () => modalInvoice.classList.add("hidden"));
    btnCancelInvoice.addEventListener("click", () => modalInvoice.classList.add("hidden"));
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
  try {
    const res = await fetch("/api/asr/status");
    if (!res.ok) throw new Error("ASR status check failed");
    const status = await res.json();
    sarvamConfigured = Boolean(status.sarvam_configured);
    activeAsrEngine = sarvamConfigured ? "sarvam" : "web_speech";
    if (asrEngineBadgeEl) {
      if (sarvamConfigured) {
        asrEngineBadgeEl.textContent = `ASR: Sarvam ${status.model} (${status.mode})`;
        asrEngineBadgeEl.classList.remove("is-fallback");
      } else {
        asrEngineBadgeEl.textContent = "Fallback: Web Speech";
        asrEngineBadgeEl.classList.add("is-fallback");
      }
    }
  } catch (err) {
    console.warn("Could not fetch ASR status, using Web Speech fallback:", err);
    sarvamConfigured = false;
    activeAsrEngine = "web_speech";
    if (asrEngineBadgeEl) {
      asrEngineBadgeEl.textContent = "Fallback: Web Speech";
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

  if (currentSessionId && stepIndicatorEl.textContent.includes("COMPLETED")) {
    setVoiceState("completed", "Completed");
    return;
  }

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

  utterance.onend = () => {
    setTimeout(_resumeMicAfterTts, 250);
  };
  utterance.onerror = () => {
    setTimeout(_resumeMicAfterTts, 150);
  };
  // Safety fallback in case mobile browser misses onend
  const maxWaitMs = Math.min(12000, Math.max(2500, text.length * 90));
  ttsResumeTimer = setTimeout(_resumeMicAfterTts, maxWaitMs);

  window.speechSynthesis.speak(utterance);
}

// ----------------- Sarvam VAD + MediaRecorder Audio Pipeline -----------------

const VAD_SPEECH_THRESHOLD = 0.025;
const VAD_SILENCE_THRESHOLD = 0.016;
const VAD_SILENCE_MS = 1100;
const MAX_UTTERANCE_MS = 25000; // Strictly within Sarvam 30s REST limit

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

    isRecognitionActive = true;
    micBtn.classList.add("active");
    if (!isSystemSpeaking) {
      setVoiceState("listening", "Listening");
    }

    const dataArray = new Float32Array(analyserNode.fftSize);
    if (vadTimerId) clearInterval(vadTimerId);
    vadTimerId = setInterval(() => {
      if (!isRecognitionActive || vadPaused || isSystemSpeaking) {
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
      const now = Date.now();

      if (!isRecordingUtterance && rms >= VAD_SPEECH_THRESHOLD) {
        _beginUtteranceRecording(now);
      } else if (isRecordingUtterance) {
        if (rms >= VAD_SILENCE_THRESHOLD) {
          lastSpeechAt = now;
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
    isRecognitionActive = false;
    micBtn.classList.remove("active");
    liveTranscriptEl.textContent = "Microphone permission denied or unavailable. Use text fallback or allow mic.";
    setVoiceState("ready", "Mic blocked");
  }
}

function _beginUtteranceRecording(now) {
  if (!mediaStream) return;
  recordedChunks = [];
  const mimeType = _pickSupportedMimeType();
  mediaRecorder = mimeType ? new MediaRecorder(mediaStream, { mimeType }) : new MediaRecorder(mediaStream);
  speechStartedAt = now;
  lastSpeechAt = now;
  isRecordingUtterance = true;

  mediaRecorder.ondataavailable = (e) => {
    if (e.data && e.data.size > 0) recordedChunks.push(e.data);
  };
  mediaRecorder.onstop = () => {
    isRecordingUtterance = false;
    const blob = new Blob(recordedChunks, { type: mimeType || "audio/webm" });
    recordedChunks = [];
    // Ignore tiny accidental clicks (< 1.5 KB)
    if (blob.size >= 1500) {
      sequenceCounter += 1;
      enqueueAudioUpload(blob, `seq_${sequenceCounter}`);
    }
  };
  mediaRecorder.start(200);
}

function _finishUtteranceRecording() {
  if (mediaRecorder && mediaRecorder.state === "recording") {
    mediaRecorder.stop();
  }
}

function stopSarvamAudioPipeline() {
  isRecognitionActive = false;
  micBtn.classList.remove("active");
  if (vadTimerId) {
    clearInterval(vadTimerId);
    vadTimerId = null;
  }
  _finishUtteranceRecording();
  setVoiceState("ready", "Voice paused");
}

function enqueueAudioUpload(blob, sequenceId) {
  audioUploadQueue.push({ blob, sequenceId });
  if (!isUploadingAudio) {
    _drainAudioQueue();
  }
}

async function _drainAudioQueue() {
  isUploadingAudio = true;
  while (audioUploadQueue.length > 0) {
    const item = audioUploadQueue.shift();
    await uploadAudioWithRetry(item.blob, item.sequenceId, 2);
  }
  isUploadingAudio = false;
}

async function uploadAudioWithRetry(blob, sequenceId, retriesLeft) {
  if (!currentSessionId) {
    await startReceivingSession();
  }

  for (let attempt = 0; attempt <= retriesLeft; attempt++) {
    setVoiceState("processing", attempt === 0 ? "Uploading" : "Retrying");
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), 18000);

    try {
      const formData = new FormData();
      formData.append("audio", blob, "utterance.webm");
      formData.append("session_id", currentSessionId);
      formData.append("sequence_id", sequenceId);
      formData.append("language", currentLanguage || "unknown");

      setVoiceState("processing", "Transcribing");
      const res = await fetch("/api/receiving/audio", {
        method: "POST",
        body: formData,
        signal: controller.signal,
      });
      clearTimeout(timeoutId);

      if (res.ok) {
        const data = await res.json();
        if (data.transcript) {
          liveTranscriptEl.textContent = `"${data.transcript}"`;
        }
        setVoiceState("processing", "Understanding");
        processStateUpdate(data);
        return;
      }

      if (res.status === 503 && attempt === retriesLeft) {
        liveTranscriptEl.textContent = "Sarvam ASR unavailable. Switching to Web Speech fallback.";
        _switchToWebSpeechFallback();
        return;
      }
    } catch (err) {
      clearTimeout(timeoutId);
      console.warn(`Audio upload attempt ${attempt + 1} failed:`, err);
      if (attempt === retriesLeft) {
        liveTranscriptEl.textContent = "Network timeout during transcription. Switched to Web Speech / text fallback.";
        _switchToWebSpeechFallback();
        return;
      }
    }
  }
}

function _switchToWebSpeechFallback() {
  stopSarvamAudioPipeline();
  activeAsrEngine = "web_speech";
  if (asrEngineBadgeEl) {
    asrEngineBadgeEl.textContent = "Fallback: Web Speech";
    asrEngineBadgeEl.classList.add("is-fallback");
  }
  if (speechRecognition) {
    toggleSpeechRecognition();
  }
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
    if (isSystemSpeaking) return;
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
  // If session not started, auto start
  if (!currentSessionId) {
    await startReceivingSession();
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
  reportIframe.src = `/api/grns/${currentGRNId}/html`;
  modalReport.classList.remove("hidden");
}

async function loadGRNHistory() {
  try {
    const res = await fetch("/api/grns");
    const grns = await res.json();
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
        <td data-label="Action"><button class="btn btn-sm btn-secondary" type="button" onclick="viewSpecificGRN('${g.id}')">View GRN</button></td>
      `;
      grnTableBody.appendChild(tr);
    });
  } catch (e) {
    console.error("Failed to load GRNs:", e);
  }
}

window.viewSpecificGRN = function(grnId) {
  reportIframe.src = `/api/grns/${grnId}/html`;
  modalReport.classList.remove("hidden");
};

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
    modalPO.classList.add("hidden");
    formCreatePO.reset();
    alert(`Purchase Order ${poNumber} created successfully! You can now receive it via voice.`);
  } catch (err) {
    alert("Failed to create PO");
  }
}
