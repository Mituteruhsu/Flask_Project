// static/js/record-form.js：單據表單，掃描頁與編輯頁共用（畫面在 templates/_record_form.html）
// 單據內容來自外部，一律用 textContent 或 value 放進畫面，不可使用 innerHTML
const recordTemplate = document.getElementById("recordForm");
const itemTemplate = document.getElementById("itemRow");
let csrfToken = recordTemplate.dataset.csrfToken;
let lastId = 0;

const newId = () => `record${++lastId}`;
const readNumber = (input) => (input.value === "" ? null : Number(input.value));
const formatMoney = (amount) =>
    `${amount < 0 ? "−" : ""}NT$ ${Math.abs(amount).toLocaleString("zh-TW", { maximumFractionDigits: 2 })}`;
const roundMoney = (amount) => Math.round(amount * 100) / 100;

function element(tag, text, className = "") {
    const node = document.createElement(tag);
    node.textContent = text;
    node.className = className;
    return node;
}

// ==================== 和伺服器溝通 ====================
// 重新登入後，這一頁原本的安全碼可能失效；重新讀取這一頁，換成新的
async function renewToken() {
    const { body } = await send(location.href);
    const page = new DOMParser().parseFromString(body, "text/html");
    const fresh = page.getElementById("recordForm")?.dataset.csrfToken;
    csrfToken = fresh ?? csrfToken;
    return Boolean(fresh);
}

async function send(url, options) {
    try {
        const response = await fetch(url, options);
        const isJson = Boolean(response.headers.get("Content-Type")?.includes("application/json"));
        return { response, isJson, body: await (isJson ? response.json() : response.text()) };
    } catch {
        throw new Error("網路中斷，沒有完成，請再試一次");
    }
}

// 回傳伺服器的 JSON；success 是 false 時由呼叫的人處理。沒有得到 JSON 就丟出可以直接顯示的錯誤
async function post(url, body, options = {}, mayRetry = true) {
    const { response, isJson, body: reply } = await send(url, {
        method: "POST", body, ...options, headers: { "X-CSRFToken": csrfToken, ...options.headers },
    });
    if (isJson) return reply;
    const expired = response.redirected || response.status === 400;      // 被帶到登入頁，或安全碼失效
    if (!expired) throw new Error("沒有成功，請稍後再試一次");
    if (mayRetry && await renewToken()) return post(url, body, options, false);
    throw new Error("登入已過期，請在新分頁登入後，回來再按一次");
}

// ==================== 表單 ====================
// 存好一張新的信用卡後，這一頁其他還沒存的單據也能選；填了同樣末四碼的，直接換成這張卡
function shareNewCard(label, last4) {
    for (const root of [recordTemplate.content, document]) {
        for (const select of root.querySelectorAll('[data-field="付款方式"]')) {
            const isListed = [...select.options].some((option) => option.value === label);
            if (!isListed) select.querySelector("[data-new-card]").before(new Option(label));
            const form = select.closest("form");
            if (select.selectedOptions[0]?.matches("[data-new-card]")
                && form.querySelector('[data-field="新卡末四碼"]').value === last4) {
                select.value = label;
                form.querySelector("[data-new-card-fields]").hidden = true;
            }
        }
    }
}

function linkLabels(root) {
    for (const label of root.querySelectorAll(".form-label:not(legend)")) {
        label.nextElementSibling.id = label.htmlFor = newId();
    }
}

/**
 * 建立一張單據的表單。
 * data：掃描結果，或編輯頁的 form_data；送出的 JSON 也用同樣的名稱，看不懂的欄位原樣送回。
 * 一開始和每次內容改變時，用 { kind, day, total, complete, tried, mismatch, name } 呼叫 onChange；
 * mismatch 是品項加起來和總金額不同，name 是店名或第一個品名。
 * 網站沒有接受時用 { needsConfirm, broken } 呼叫 onRefused。
 * saveText 是儲存鈕的字，網站問問題時會換成「照樣儲存」。外面也能呼叫 form.save()；開始和結束儲存時呼叫 onSaving。
 */
function createRecordForm(data, { saveText, url, onSaved, onSaving, onChange, onRefused, quietUntilSave }) {
    const form = recordTemplate.content.cloneNode(true).firstElementChild;
    const find = (selector) => form.querySelector(selector);
    const field = (name) => find(`[data-field="${name}"]`);
    const saveButton = find("[type=submit]");
    const message = find(".save-message");
    const kindInputs = [...form.querySelectorAll(".kind-picker input")];
    const itemRows = () => [...form.querySelectorAll(".item-row")];
    const chosenKind = () => kindInputs.find((input) => input.checked);
    let confirmed = false;        // 使用者看過網站問的事（可能重複、日期很久以前、別人也改過）了
    let tried = !quietUntilSave;  // 自己從頭填的表單，按儲存之前不先顯示紅字
    linkLabels(form);

    // 沒填的必填欄位，照畫面上的順序
    const missingFields = () => [
        ["單據種類", kindInputs[0], !chosenKind()],
        ["開立日期", field("開立日期"), !field("開立日期").value],
        ["推算總金額", field("推算總金額"), readNumber(field("推算總金額")) === null],
    ].filter(([, , missing]) => missing);

    function showMessage(text, link) {
        message.replaceChildren(text);
        if (link) {
            const anchor = element("a", "看那一張（開新分頁）");
            Object.assign(anchor, { href: link, target: "_blank" });
            message.append(" ", anchor);
        }
        message.hidden = !text;
    }

    function readItem(row) {
        const input = (name) => row.querySelector(`[data-item="${name}"]`);
        return {
            name: input("name").value, quantity: readNumber(input("quantity")), price: readNumber(input("price")),
            category: input("category").value || null,
        };
    }

    function refreshItem(row) {
        const { name, quantity, price } = readItem(row);
        const select = row.querySelector("select");
        const subtotal = quantity === null || price === null ? null : roundMoney(quantity * price);
        const isDiscount = price !== null && price * (quantity ?? 1) < 0;
        const label = isDiscount ? "折扣" : select.selectedOptions[0].text;
        row.querySelector(".item-name").textContent = name.trim() || "（還沒填品名）";
        const category = row.querySelector(".item-category");
        category.dataset.category = label;
        category.lastElementChild.textContent =
            label + (subtotal !== null && quantity !== 1 ? `・${quantity} × ${price.toLocaleString("zh-TW")}` : "");
        const amount = row.querySelector(".amount");
        amount.textContent = subtotal === null ? "沒有讀到" : formatMoney(subtotal);
        amount.classList.toggle("unreadable", subtotal === null);
        return subtotal;
    }

    function describeGap(sum, unread, total) {
        const gap = roundMoney(total - sum);
        const start = unread ? `有 ${unread} 項沒有數量或單價。` : "";
        if (Math.abs(gap) < 1) return `${start}和總金額一樣。`;
        return start + (gap > 0
            ? `比總金額少 ${formatMoney(gap)}，這個差額會算在「未分類」。可能是稅，或有品項沒讀到。`
            : `比總金額多 ${formatMoney(-gap)}，這個差額會算在「折扣與差額」。`);
    }

    function refresh() {
        const subtotals = itemRows().map(refreshItem);
        const known = subtotals.filter((subtotal) => subtotal !== null);
        const sum = roundMoney(known.reduce((total, subtotal) => total + subtotal, 0));
        const total = readNumber(field("推算總金額"));
        const hasItems = subtotals.length > 0;
        find("[data-whole]").hidden = hasItems;
        // 分類小項的建議跟著分類換；沒有選分類時不給建議
        // 有品項時，分類小項的建議用第一個品項的分類
        const category = hasItems ? (itemRows().map(readItem)[0]?.category ?? "") : field("整張分類").value;
        if (document.getElementById(`subChoices-${category}`)) field("細項").setAttribute("list", `subChoices-${category}`);
        else field("細項").removeAttribute("list");
        for (const button of form.querySelectorAll("[data-for-whom]")) {
            const chosen = (field("給誰用").value.trim() || "全家") === button.dataset.forWhom;
            button.classList.toggle("active", chosen);
            button.setAttribute("aria-pressed", chosen);
        }
        find(".items-sum").hidden = !hasItems;
        find("[data-sum]").textContent = formatMoney(sum);
        find(".items-note").hidden = !hasItems || total === null;
        find("[data-new-card-fields]").hidden = !find("[data-new-card]").selected;
        find(".items-note").textContent = describeGap(sum, subtotals.length - known.length, total);

        const kind = chosenKind();
        const isInvoice = !kind || kind.value === "invoice";
        find("[data-number-label]").textContent = isInvoice ? "發票號碼" : "單據號碼";
        find("[data-number-hint]").textContent = isInvoice ? "找不到就留空，會記成 NA" : "沒有就留空，會記成 NA";

        const missing = missingFields().map(([name]) => name);
        for (const error of form.querySelectorAll("[data-error]")) error.hidden = !tried || !missing.includes(error.dataset.error);
        find(".kind-picker").classList.toggle("is-invalid", tried && !kind);
        const firstItem = itemRows().map(readItem).find((item) => item.name.trim())?.name.trim();
        onChange?.({
            kind: kind?.nextElementSibling.firstElementChild.textContent, day: field("開立日期").value, total,
            complete: missing.length === 0, tried,
            mismatch: hasItems && total !== null && known.length === subtotals.length && roundMoney(sum) !== roundMoney(total),
            name: field("店名")?.value.trim() || firstItem || "",
        });
    }

    function showSaveButton(text) {
        saveButton.textContent = text;
    }

    // 改過內容後，之前的說明與「照樣儲存」就不算數
    function changed() {
        confirmed = false;
        showSaveButton(saveText);
        showMessage("");
        refresh();
    }

    function addItem(item, open) {
        const row = itemTemplate.content.cloneNode(true).firstElementChild;
        for (const name of ["name", "quantity", "price", "category"]) {
            row.querySelector(`[data-item="${name}"]`).value = item[name] ?? "";
        }
        linkLabels(row);
        row.open = open;
        row.querySelector("[data-remove]").addEventListener("click", () => {
            row.remove();
            changed();
            find("[data-add]").focus();
        });
        find(".item-list").append(row);
        return row;
    }

    function values() {
        const fields = [...form.querySelectorAll("[data-field]")].map((input) => [input.dataset.field, input.value]);
        return {
            ...Object.fromEntries(fields), 單據種類: chosenKind()?.value,
            推算總金額: readNumber(field("推算總金額")), 品項: itemRows().map(readItem),
        };
    }

    // 儲存中，表單下方的按鈕都不能按
    function setSaving(isSaving) {
        for (const button of form.querySelectorAll(".save-bar button")) button.disabled = isSaving;
        onSaving?.(isSaving);
    }

    // 有沒填好的欄位時，把游標移過去並回傳 true；關起來的品項要先打開，游標才放得進去
    function focusFirstProblem() {
        const [missing] = missingFields();
        const badItem = [...form.querySelectorAll("[data-item]")].find((input) =>
            input.validity.badInput || (input.dataset.item === "name" && !input.value.trim()));
        if (!missing && !badItem) return false;
        if (!missing) {
            badItem.closest(".item-row").open = true;
            showMessage(badItem.dataset.item === "name" ? "有品項還沒填品名，不需要的話請刪除" : "有品項的數字看不懂，請再檢查一次");
        }
        (missing?.[1] ?? badItem).focus();
        return true;
    }

    // 回傳 "saved"、"refused"（要修改或確認）或 "broken"（網路中斷、登入過期，其他張也存不了）
    async function save(isConfirmed) {
        if (!tried) {
            tried = true;
            refresh();
        }
        if (focusFirstProblem()) return "refused";
        setSaving(true);
        showMessage("");
        try {
            const reply = await post(url, JSON.stringify({ ...data, ...values(), 已確認: isConfirmed }),
                { headers: { "Content-Type": "application/json" } });
            if (reply.success) {
                if (find("[data-new-card]").selected && reply["付款方式"]) {
                    shareNewCard(reply["付款方式"], field("新卡末四碼").value);
                }
                onSaved(reply);
                return "saved";
            }
            if (reply.needs_confirm) {
                confirmed = true;
                if ("版本" in reply) data["版本"] = reply["版本"];
                showSaveButton("照樣儲存");
            }
            showMessage(reply.message, reply.detail_url);
            onRefused?.({ needsConfirm: Boolean(reply.needs_confirm) });
            return "refused";
        } catch (error) {
            showMessage(error.message);
            onRefused?.({ broken: true });
            return "broken";
        } finally {
            setSaving(false);
        }
    }

    form.save = () => save(false);                  // 一次存好幾張時，每個問題都要重新問
    form.addEventListener("submit", (event) => {
        event.preventDefault();
        save(confirmed);
    });
    form.addEventListener("input", changed);
    for (const button of form.querySelectorAll("[data-for-whom]")) {
        button.addEventListener("click", () => {
            field("給誰用").value = button.dataset.forWhom === "全家" ? "" : button.dataset.forWhom;
            changed();
        });
    }
    find("[data-add]").addEventListener("click", () => {
        const row = addItem({ quantity: 1 }, true);
        changed();
        row.querySelector("input").focus();
    });
    // 在品項裡按 Enter 是填完這一項，不是儲存整張單據
    find(".item-list").addEventListener("keydown", (event) => {
        if (event.key !== "Enter" || event.isComposing || !event.target.matches("input")) return;
        event.preventDefault();
        const row = event.target.closest(".item-row");
        row.open = false;
        row.querySelector("summary").focus();
    });

    // ---------- 放進資料 ----------
    const kindName = newId();
    for (const input of kindInputs) {
        input.id = input.nextElementSibling.htmlFor = newId();
        input.name = kindName;
        input.checked = input.value === data["單據種類"];
    }
    for (const input of form.querySelectorAll("[data-field]")) {
        input.value = data[input.dataset.field] ?? input.dataset.default ?? "";
    }
    for (const error of form.querySelectorAll("[data-error]")) {
        error.id = newId();
        (field(error.dataset.error) ?? find("fieldset")).setAttribute("aria-describedby", error.id);
    }
    for (const [name, original] of Object.entries(data["看不懂的原文"] ?? {})) {
        const note = find(`[data-original="${name}"]`);
        note.textContent = `原本記的是「${original}」`;
        note.hidden = false;
    }
    if (data["以前寫的品項"]) {
        find("[data-old-items]").textContent = `以前寫的品項：${data["以前寫的品項"]}`;
        find("[data-old-items]").hidden = false;
    }
    const reminders = data["提醒"] ?? [];
    find("[data-reminders]").replaceChildren(...reminders.map((text) => element("li", text)));
    find("[data-reminders]").hidden = reminders.length === 0;
    find("[data-facts]").replaceChildren(...(data["更多資料"] ?? []).flatMap(([name, value]) => [
        element("dt", name, "col-5 col-md-3"), element("dd", value, "col-7 col-md-9 text-break"),
    ]));
    for (const item of data["品項"] ?? []) addItem(item, item.quantity === null || item.price === null);
    showSaveButton(saveText);
    refresh();
    return form;
}
