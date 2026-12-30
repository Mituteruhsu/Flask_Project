// static/js/landing.js：首頁試玩區
const fileInput = document.getElementById("invoiceFileInput");
const dropzone = document.getElementById("dropzone");
const preview = document.getElementById("demoImage");
const samples = [...document.querySelectorAll(".pick")];
const sampleResults = new Map();
const ALLOWED_TYPES = ["image/jpeg", "image/png", "image/webp"];
const MAX_FILE_SIZE = 10 * 1024 * 1024;
let scanning = false;

function setText(id, value) {
    document.getElementById(id).textContent = value ?? "—";
}

function formatMoney(value) {
    const number = Number(String(value ?? "").replace(/,/g, ""));
    return Number.isFinite(number) ? "$" + number.toLocaleString("zh-TW") : "—";
}

function setScanning(active) {
    scanning = active;
    document.getElementById("laserLine").hidden = !active;
    fileInput.disabled = active;
    samples.forEach((button) => { button.disabled = active; });
}

function showPreview(file) {
    if (preview.src) URL.revokeObjectURL(preview.src);
    preview.src = URL.createObjectURL(file);
    preview.hidden = false;
    document.getElementById("dropzoneText").hidden = true;
}

async function loadRemaining() {
    const response = await fetch("/demo/");
    if (response.ok) setText("remainingScans", (await response.json()).remaining);
}

async function requestScan(file) {
    const body = new FormData();
    body.append("file", file);
    const response = await fetch("/demo/scan", { method: "POST", body });
    const data = await response.json();
    if (!response.ok || data.success === false || data["成功"] === false) {
        throw new Error(data.message || data["訊息"] || "辨識失敗，請換一張照片再試");
    }
    return data;
}

function renderItems(items) {
    const rows = items.map((item) => {
        const row = document.createElement("li");
        const name = document.createElement("span");
        const tag = document.createElement("span");
        const amount = document.createElement("b");
        name.textContent = item["數量"] > 1 ? `${item["品項"]} × ${item["數量"]}` : item["品項"];
        tag.textContent = tag.dataset.category = item["分類"];
        tag.className = "tag";
        amount.textContent = formatMoney(item["小計"] ?? "—");
        row.append(name, tag, amount);
        return row;
    });
    if (!rows.length) {
        const empty = document.createElement("li");
        empty.className = "empty";
        empty.textContent = "這張沒有讀到品項";
        rows.push(empty);
    }
    document.getElementById("itemsResult").replaceChildren(...rows);
}

function renderResult(data) {
    setText("resultAmount", formatMoney(data["推算總金額"]));
    setText("invoiceNumber", data["發票號碼"]);
    setText("invoiceDate", data["開立日期"]);
    setText("sellerId", data["賣方統編"]);
    setText("recognitionMethod", data["辨識方法"] === "QR Code" ? "QR Code" : "文字辨識");
    renderItems(data["品項列表"]);
    setText("statusText", data["辨識方法"] === "QR Code"
        ? "讀好了，每個品項都分類完成。"
        : "沒有讀到 QR Code，這是文字辨識的結果，金額可能有誤。");
}

function clearResult() {
    for (const id of ["resultAmount", "invoiceNumber", "invoiceDate", "sellerId", "recognitionMethod"]) setText(id, "—");
    document.getElementById("itemsResult").replaceChildren();
}

async function scan(getFile, sampleUrl) {
    if (scanning) return;
    samples.forEach((button) => button.setAttribute("aria-pressed", button.dataset.sample === sampleUrl));
    if (sampleResults.has(sampleUrl)) {
        renderResult(sampleResults.get(sampleUrl));
        return;
    }
    setScanning(true);
    clearResult();
    setText("statusText", "正在讀發票…");
    try {
        const file = await getFile();
        if (!ALLOWED_TYPES.includes(file.type)) throw new Error("請選 JPG、PNG 或 WEBP 圖片");
        if (file.size > MAX_FILE_SIZE) throw new Error("圖片不可超過 10MB");
        if (!sampleUrl) showPreview(file);
        const data = await requestScan(file);
        if (sampleUrl) sampleResults.set(sampleUrl, data);
        renderResult(data);
    } catch (error) {
        setText("statusText", error.message);
    } finally {
        setScanning(false);
        fileInput.value = "";
        loadRemaining().catch(console.error);
    }
}

samples.forEach((button) => button.addEventListener("click", () => {
    const url = button.dataset.sample;
    scan(async () => {
        const blob = await (await fetch(url)).blob();
        return new File([blob], url.split("/").pop(), { type: "image/webp" });
    }, url);
}));

fileInput.addEventListener("change", () => {
    const file = fileInput.files[0];
    if (file) scan(async () => file);
});

for (const type of ["dragenter", "dragover", "dragleave", "drop"]) {
    dropzone.addEventListener(type, (event) => {
        event.preventDefault();
        dropzone.classList.toggle("dragover", type === "dragenter" || type === "dragover");
    });
}
dropzone.addEventListener("drop", (event) => {
    const file = event.dataTransfer.files[0];
    if (file) scan(async () => file);
});

loadRemaining().catch(console.error);
