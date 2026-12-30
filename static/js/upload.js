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
let scanned = {};

async function post(url, body, headers = {}) {
    const response = await fetch(url, {
        method: "POST",
        headers: { "X-CSRFToken": CSRF_TOKEN, ...headers },
        body,
    });
    const isJson = response.headers.get("Content-Type")?.includes("application/json");
    if (!isJson) throw new Error("登入已過期，請重新整理頁面後再試");
    const data = await response.json();
    if (!response.ok) throw new Error(data.message || "處理失敗，請稍後再試");
    return data;
}

fileInput.addEventListener("change", async () => {
    const file = fileInput.files[0];
    if (!file) return;
    form.hidden = true;
    fileInput.disabled = true;
    statusText.textContent = "辨識中，請稍候…";
    const body = new FormData();
    body.append("file", file);
    try {
        scanned = await post(SCAN_URL, body);
        for (const [key, input] of Object.entries(fields)) input.value = scanned[key] ?? "";
        form.hidden = false;
        statusText.textContent = scanned["辨識方法"] === "QR Code"
            ? "已讀取 QR Code，請核對後儲存。"
            : "沒有讀到 QR Code，以下是文字辨識的結果，金額常會出錯，請務必對照紙本修改。";
    } catch (error) {
        statusText.textContent = error.message;
    } finally {
        fileInput.disabled = false;
    }
});

form.addEventListener("submit", async (event) => {
    event.preventDefault();
    saveButton.disabled = true;
    const invoice = { ...scanned };
    for (const [key, input] of Object.entries(fields)) invoice[key] = input.value;
    try {
        const data = await post(SAVE_URL, JSON.stringify(invoice), { "Content-Type": "application/json" });
        form.hidden = true;
        fileInput.value = "";
        statusText.textContent = data.message;
    } catch (error) {
        statusText.textContent = error.message;
    } finally {
        saveButton.disabled = false;
    }
});
