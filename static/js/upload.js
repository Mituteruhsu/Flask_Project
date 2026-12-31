// static/js/upload.js：掃描發票 → 確認欄位 → 儲存
const fileInput = document.getElementById("invoiceFile");
const form = document.getElementById("invoiceForm");
const statusText = document.getElementById("scanStatus");
const saveButton = document.getElementById("saveButton");
const fields = {
    "發票號碼": document.getElementById("invoiceNum"),
    "開立日期": document.getElementById("invoiceDate"),
    "推算總金額": document.getElementById("totalAmount"),
    "賣方統編": document.getElementById("sellerNum"),
};
const documentKind = document.getElementById("documentKind");
const savedLink = document.getElementById("savedLink");
const preview = document.getElementById("preview");
const previewImage = document.getElementById("previewImage");
const reminders = document.getElementById("reminders");
const METHODS = { "QR Code": "QR Code", "AI-OCR": "文字辨識", "手動輸入": "沒有讀到，自己填寫" };
let scanned = {};

// 發票內容來自外部，一律用 textContent 放進畫面，不可使用 innerHTML
function element(tag, text, className = "") {
    const node = document.createElement(tag);
    node.textContent = text;
    node.className = className;
    return node;
}

// 直接顯示手機或電腦裡的照片，不用等上傳；沒有照片時傳入 null
function showPreview(file) {
    if (previewImage.src) URL.revokeObjectURL(previewImage.src);
    preview.hidden = true;
    previewImage.removeAttribute("src");
    if (file) previewImage.src = document.getElementById("previewLink").href = URL.createObjectURL(file);
}
// 打得開的圖片才顯示，不會出現破圖
previewImage.addEventListener("load", () => {
    preview.open = true;
    preview.hidden = false;
});

function amount(value) {
    return value === null || value === undefined ? "沒有讀到" : value.toLocaleString("zh-TW");
}

function showResult() {
    const detail = scanned["明細"];
    documentKind.value = scanned["單據種類"] ?? "";
    for (const [key, input] of Object.entries(fields)) {
        input.value = scanned[key] ?? "";
        input.nextElementSibling.hidden = input.value !== "";
    }

    reminders.replaceChildren(...detail["提醒"].map((text) => element("li", text)));
    reminders.hidden = detail["提醒"].length === 0;

    const facts = [
        ["讀取方式", METHODS[scanned["辨識方法"]]],
        ["隨機碼", scanned["隨機碼"] || "沒有讀到"],
        ["買方統編", scanned["買方統編"] || "沒有讀到"],
    ];
    if (scanned["辨識方法"] === "QR Code") {
        facts.push(["銷售額（未稅）", detail["銷售額"] === null ? "發票沒有分開列出" : amount(detail["銷售額"])]);
        if (detail["稅額"] !== null) facts.push(["稅額", amount(detail["稅額"])]);
    }
    document.getElementById("facts").replaceChildren(...facts.flatMap(([name, value]) => [
        element("dt", name, "col-5 col-md-3"), element("dd", value, "col-7 col-md-9 text-break"),
    ]));

    document.getElementById("itemsBlock").hidden = detail["品項"].length === 0;
    document.getElementById("itemsTotal").textContent = amount(detail["品項合計"]);
    document.getElementById("itemRows").replaceChildren(...detail["品項"].map((item) => {
        const row = document.createElement("tr");
        const name = element("td", item["品項"], "text-break");
        name.append(element("div", item["分類"], "small text-muted"));
        row.append(name, ...["數量", "單價", "小計"].map((key) => element("td", amount(item[key]), "text-end")));
        return row;
    }));

    document.getElementById("ocrBlock").hidden = !scanned["OCR文字"];
    document.getElementById("ocrText").textContent = scanned["OCR文字"] || "";
    form.hidden = false;
}

async function post(url, body, headers = {}) {
    const response = await fetch(url, {
        method: "POST",
        headers: { "X-CSRFToken": CSRF_TOKEN, ...headers },
        body,
    });
    const isJson = response.headers.get("Content-Type")?.includes("application/json");
    if (!isJson) throw new Error("登入已過期，請重新整理頁面後再試");
    const data = await response.json();
    if (data.needs_confirm && confirm(data.message.replace("照樣儲存", "確定"))) {
        return post(url, JSON.stringify({ ...JSON.parse(body), 確認不是重複: true }), headers);
    }
    if (!response.ok) throw new Error(data.message || "處理失敗，請稍後再試");
    return data;
}

fileInput.addEventListener("change", async () => {
    const file = fileInput.files[0];
    if (!file) return;
    form.hidden = true;
    showPreview(file);
    savedLink.hidden = true;
    fileInput.disabled = true;
    statusText.textContent = "辨識中，請稍候…";
    const body = new FormData();
    body.append("file", file);
    try {
        scanned = await post(SCAN_URL, body);
        showResult();
        statusText.textContent = {
            "QR Code": "已讀取 QR Code，請核對後儲存。",
            "AI-OCR": "沒有讀到 QR Code，以下是文字辨識的結果，金額常會出錯，請務必對照紙本修改。",
        }[scanned["辨識方法"]] ?? "這張照片讀不到內容，請換一張清楚的照片，或直接自己填寫。";
    } catch (error) {
        statusText.textContent = error.message;
    } finally {
        fileInput.disabled = false;
    }
});

form.addEventListener("submit", async (event) => {
    event.preventDefault();
    saveButton.disabled = true;
    const invoice = { ...scanned, 單據種類: documentKind.value };
    for (const [key, input] of Object.entries(fields)) invoice[key] = input.value;
    try {
        const data = await post(SAVE_URL, JSON.stringify(invoice), { "Content-Type": "application/json" });
        form.hidden = true;
        showPreview(null);
        fileInput.value = "";
        statusText.textContent = data.message;
        savedLink.href = data.detail_url;
        savedLink.hidden = false;
    } catch (error) {
        statusText.textContent = error.message;
    } finally {
        saveButton.disabled = false;
    }
});
