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
  initSpeechRecognition();
  loadGRNHistory();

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

// ----------------- Speech Synthesis (System Voice) -----------------

function speakSystemPrompt(text) {
  if (!("speechSynthesis" in window)) return;

  window.speechSynthesis.cancel();
  const utterance = new SpeechSynthesisUtterance(text);
  utterance.lang = currentLanguage;
  utterance.rate = 1.0;

  // Try to find native voices for Tamil or Indian English
  const voices = window.speechSynthesis.getVoices();
  const matchedVoice = voices.find(v => v.lang.startsWith(currentLanguage.slice(0, 2)));
  if (matchedVoice) {
    utterance.voice = matchedVoice;
  }

  setVoiceState("processing", "Speaking");

  utterance.onend = () => {
    if (currentSessionId && stepIndicatorEl.textContent.includes("COMPLETED")) {
      setVoiceState("completed", "Completed");
    } else if (isRecognitionActive) {
      setVoiceState("listening", "Listening");
    } else {
      setVoiceState("ready", "Ready");
    }
  };

  window.speechSynthesis.speak(utterance);
}

// ----------------- Web Speech Recognition (User Voice) -----------------

function initSpeechRecognition() {
  const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SpeechRecognition) {
    liveTranscriptEl.textContent = "Web Speech API not supported in this browser. Please use Chrome/Edge or type.";
    return;
  }

  speechRecognition = new SpeechRecognition();
  speechRecognition.continuous = true;
  speechRecognition.interimResults = true;
  speechRecognition.lang = currentLanguage;

  speechRecognition.onstart = () => {
    isRecognitionActive = true;
    micBtn.classList.add("active");
    setVoiceState("listening", "Listening");
  };

  speechRecognition.onend = () => {
    if (isRecognitionActive) {
      // Auto-restart continuous listening unless stopped explicitly
      try { speechRecognition.start(); } catch(e) {}
    } else {
      micBtn.classList.remove("active");
      setVoiceState("ready", "Voice paused");
    }
  };

  speechRecognition.onerror = (event) => {
    console.warn("Speech recognition error:", event.error);
    if (event.error === "not-allowed" || event.error === "service-not-allowed") {
      liveTranscriptEl.textContent = "Microphone access denied. Please allow microphone permission.";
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
      handleSpokenInput(finalTranscript.trim());
    }
  };
}

function toggleSpeechRecognition() {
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

    // Auto-engage mic
    if (!isRecognitionActive && speechRecognition) {
      toggleSpeechRecognition();
    }
  } catch (err) {
    console.error("Failed to start session:", err);
  }
}

async function handleSpokenInput(transcript) {
  // If session not started, auto start
  if (!currentSessionId) {
    await startReceivingSession();
  }

  setVoiceState("processing", "Processing");
  try {
    const res = await fetch("/api/receiving/utterance", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        session_id: currentSessionId,
        transcript: transcript,
        language: currentLanguage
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
