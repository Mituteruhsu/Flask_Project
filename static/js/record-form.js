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

// ==================== 常用選項（給誰用、分類小項） ====================
// 按鈕從 formChoices（routes/invoice_bp.py form_choices_state）畫出來；拿掉、放回、存好單據後，
// 伺服器回傳新的 formChoices，這一頁所有打開的表單一起重畫
const choicesScript = document.getElementById("formChoices");
let formChoices = choicesScript ? JSON.parse(choicesScript.textContent) : null;
formChoices ??= { 常用給誰用: ["全家", "父母", "小孩"], 常用細項: {}, 給誰用: [], 細項: {}, 已拿掉: { 給誰用: [], 細項: {} } };
const WHOLE_FAMILY = "全家";
const UNDO_SECONDS = 5;

// ==================== 追蹤項目（「記到：我的車」） ====================
// 家裡的追蹤項目與範本的分類規則（services/trackers.py form_state）；沒有追蹤項目時表單不出現這一塊
const trackersScript = document.getElementById("formTrackers");
const trackerState = trackersScript ? JSON.parse(trackersScript.textContent) : { 項目: [], 範本: {} };
const UTILITY_KINDS = ["電", "水", "瓦斯"];
const formatNumber = (number, digits = 1) => number.toLocaleString("zh-TW", { maximumFractionDigits: digits });
// 分類小項猜水電瓦斯的種類；「水電」兩個都有時猜不出來
const guessKind = (sub) => {
    const found = UTILITY_KINDS.filter((kind) => sub.includes(kind));
    return found.length === 1 ? found[0] : null;
};

function fillDatalist(id, names, before) {
    let list = document.getElementById(id);
    if (!list) {
        list = document.createElement("datalist");
        list.id = id;
        before.after(list);
    }
    list.replaceChildren(...names.map((name) => Object.assign(document.createElement("option"), { value: name })));
    return list;
}

// 換成伺服器回傳的新選項，所有表單、打字提示一起更新
function applyChoices(state) {
    if (!state) return;
    formChoices = state;
    const whom = fillDatalist("forWhomChoices", state["給誰用"] ?? [], recordTemplate);
    for (const list of document.querySelectorAll('datalist[id^="subChoices-"]')) {
        if (!(list.id.slice("subChoices-".length) in (state["細項"] ?? {}))) list.remove();
    }
    let last = whom;
    for (const [key, names] of Object.entries(state["細項"] ?? {})) last = fillDatalist(`subChoices-${key}`, names, last);
    for (const form of document.querySelectorAll("form.record-form")) form.refreshPicks?.();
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
        if (subCategory() !== shownCategory) renderPicks("sub");
        else linkSubList();
        markChosen();
        refreshTrack();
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

    // ---------- 常用選項按鈕 ----------
    const managing = { for_whom: false, sub: false };   // 是不是在「整理」
    const toastTimers = {};
    let shownCategory = null;                           // 分類小項按鈕目前是哪一類
    let changing = false;

    // 分類小項跟著分類；有品項時用第一個品項的分類
    const subCategory = () => (itemRows().length ? (itemRows().map(readItem)[0]?.category ?? "") : field("整張分類").value);
    const area = (kind) => find(`[data-pick-area="${kind}"]`);

    function linkSubList() {
        const category = subCategory();
        if (category && document.getElementById(`subChoices-${category}`)) field("細項").setAttribute("list", `subChoices-${category}`);
        else field("細項").removeAttribute("list");
    }

    function markChosen() {
        const whom = field("給誰用").value.trim() || WHOLE_FAMILY;
        const sub = field("細項").value.trim();
        for (const button of form.querySelectorAll("[data-picks] [data-value]")) {
            const kind = button.closest("[data-pick-area]").dataset.pickArea;
            const chosen = !managing[kind] && button.dataset.value === (kind === "for_whom" ? whom : sub);
            button.classList.toggle("active", chosen);
            if (!managing[kind]) button.setAttribute("aria-pressed", chosen);
        }
    }

    function pickButton(kind, name) {
        const button = element("button", name, "btn btn-outline-dark btn-sm");
        button.type = "button";
        button.dataset.value = name;
        button.dataset[kind === "for_whom" ? "forWhom" : "sub"] = name;
        if (managing[kind]) {
            button.removeAttribute("aria-pressed");
            if (name === WHOLE_FAMILY) {
                button.classList.add("locked");
                button.setAttribute("aria-disabled", "true");
                button.setAttribute("aria-label", "全家是預設，不能拿掉");
            } else {
                button.setAttribute("aria-label", `從常用拿掉「${name}」`);
            }
        }
        return button;
    }

    function renderPicks(kind) {
        const box = area(kind);
        if (!box) return;
        const category = kind === "sub" ? subCategory() : "";
        if (kind === "sub") shownCategory = category;
        const names = kind === "for_whom" ? formChoices["常用給誰用"] ?? [] : formChoices["常用細項"]?.[category] ?? [];
        const removedNames = kind === "for_whom" ? formChoices["已拿掉"]?.["給誰用"] ?? []
            : formChoices["已拿掉"]?.["細項"]?.[category] ?? [];
        const canManage = Boolean(formChoices["可以整理"]) && (kind === "for_whom" || !!category)
            && (names.some((name) => name !== WHOLE_FAMILY) || removedNames.length > 0);
        if (!canManage) managing[kind] = false;

        const picks = box.querySelector("[data-picks]");
        picks.classList.toggle("managing", managing[kind]);
        picks.replaceChildren(...names.map((name) => pickButton(kind, name)));
        if (canManage) {
            const toggle = element("button", managing[kind] ? "完成" : "整理", "btn btn-link btn-sm pick-manage");
            Object.assign(toggle, { type: "button" });
            toggle.dataset.manage = "";
            toggle.setAttribute("aria-pressed", managing[kind]);
            picks.append(toggle);
        }
        picks.hidden = picks.childElementCount === 0;

        const help = box.querySelector("[data-picks-help]");
        if (kind === "sub" && !category) {
            help.textContent = Object.keys(formChoices["常用細項"] ?? {}).length ? "先選分類，就會出現常用小項" : "";
        }
        else if (managing[kind]) {
            help.textContent = formChoices["整理範圍"] === "family"
                ? "點一下就從常用拿掉，全家都不會再看到。舊單據不會改。"
                : "點一下就從你的常用拿掉，家裡其他人還是看得到。舊單據不會改。";
        } else help.textContent = "";
        help.hidden = !help.textContent;

        const removed = box.querySelector("[data-removed]");
        removed.replaceChildren(
            element("span", "拿掉的（點一下放回來）", "removed-label"),
            ...removedNames.map((name) => {
                const button = element("button", name, "btn btn-outline-secondary btn-sm hidden-choice");
                button.type = "button";
                button.dataset.restore = name;
                button.setAttribute("aria-label", `放回「${name}」`);
                return button;
            }));
        removed.hidden = !managing[kind] || removedNames.length === 0;
        if (kind === "sub") linkSubList();
        markChosen();
    }

    function showToast(kind, text, undo) {
        const toast = area(kind).querySelector("[data-toast]");
        clearTimeout(toastTimers[kind]);
        toast.replaceChildren(text);
        if (undo) {
            const button = element("button", "復原", "btn btn-link btn-sm");
            button.type = "button";
            button.addEventListener("click", () => {
                toast.hidden = true;
                undo();
            });
            toast.append(" ", button);
        }
        toast.hidden = false;
        toastTimers[kind] = setTimeout(() => { toast.hidden = true; }, UNDO_SECONDS * 1000);
    }

    // action 是「拿掉」或「放回」；成功後所有表單一起重畫
    async function changeChoice(action, kind, value, category = kind === "sub" ? subCategory() : "") {
        if (changing) return;
        changing = true;
        try {
            const reply = await post(formChoices["網址"]?.[action] ?? "", JSON.stringify({ kind, category, value }),
                { headers: { "Content-Type": "application/json" } });
            if (!reply.success) {
                showToast(kind, reply.message);
                return;
            }
            applyChoices(reply["常用選項"]);
            if (action === "拿掉") showToast(kind, `已拿掉「${value}」`, () => changeChoice("放回", kind, value, category));
            else showToast(kind, `已放回「${value}」`);
            (area(kind).querySelector("[data-manage]") ?? field(kind === "for_whom" ? "給誰用" : "細項")).focus();
        } catch (error) {
            showToast(kind, error.message);
        } finally {
            changing = false;
        }
    }

    // ---------- 追蹤項目 ----------
    // 分類與分類小項對得上範本（例如交通・油錢）時才出現「記到：我的車」；對不上時只有一個小連結「記到追蹤項目」
    const trackArea = find("[data-track-area]");
    const trackerList = trackerState["項目"] ?? [];
    const track = { on: false, offered: false, id: null };
    const trackerById = (id) => trackerList.find((item) => String(item.id) === String(id));
    const chosenTracker = () => trackerById(track.id);
    const trackGroup = (template) => find(`[data-track-template="${template}"]`);
    const trackInput = (key) => trackGroup(chosenTracker()?.template)?.querySelector(`[data-track="${key}"]`);

    function fittingTrackers() {
        const category = subCategory();
        const sub = field("細項").value;
        return trackerList.filter((item) => {
            const rule = trackerState["範本"]?.[item.template];
            return rule && rule.category === category && rule.words.some((word) => sub.includes(word));
        });
    }

    // 剛打開或換了追蹤項目：水電瓦斯先用分類小項猜種類
    function presetTracker() {
        const tracker = chosenTracker();
        const kind = tracker && trackInput("kind");
        if (kind) kind.value = guessKind(field("細項").value) ?? tracker.kind ?? UTILITY_KINDS[0];
    }

    function readTrack(key) {
        const input = trackInput(key);
        if (!input) return null;
        if (input.type === "checkbox") return input.checked;
        if (input.type === "number") return input.value === "" ? null : Number(input.value);
        return input.value || null;
    }

    function trackHint(tracker) {
        const amount = readNumber(field("推算總金額"));
        const parts = [];
        if (tracker.template === "fuel") {
            const [trip, liters, full] = [readTrack("trip_km"), readTrack("liters"), readTrack("full_tank")];
            if (!full) parts.push("沒加滿，這次不算油耗");
            else if (trip > 0 && liters > 0) parts.push(`這次 ${formatNumber(trip / liters)} 公里/公升`);
            else if (liters > 0) parts.push("沒填公里數，這次算不出油耗");
            if (amount > 0 && liters > 0) parts.push(`每公升 ${formatNumber(amount / liters)} 元`);
            if (amount > 0 && trip > 0) parts.push(`每公里 ${formatNumber(amount / trip, 2)} 元`);
        } else {
            const [usage, lastYear] = [readTrack("usage"), readTrack("last_year_usage")];
            if (amount > 0 && usage > 0) parts.push(`每度 ${formatNumber(amount / usage, 2)} 元`);
            if (usage !== null && lastYear > 0) {
                const change = Math.round((usage - lastYear) / lastYear * 100);
                parts.push(change === 0 ? "和去年同期一樣" : `比去年同期${change > 0 ? "多" : "少"} ${Math.abs(change)}%`);
            }
        }
        return parts.join("・");
    }

    function refreshTrack() {
        if (!trackArea) return;
        const fitting = fittingTrackers();
        const choices = track.on || track.offered ? trackerList : fitting;
        if (!choices.some((item) => item.id === chosenTracker()?.id)) track.id = choices[0]?.id ?? null;
        const tracker = chosenTracker();
        if (!tracker) track.on = false;
        trackArea.hidden = false;
        trackArea.classList.toggle("is-on", track.on);
        const toggle = find("[data-track-toggle]");
        toggle.hidden = !tracker;
        toggle.setAttribute("aria-pressed", track.on);
        toggle.setAttribute("aria-expanded", track.on);
        find("[data-track-name]").textContent = tracker?.name ?? "";
        find("[data-track-mark]").textContent = track.on ? "✓" : "＋";
        find("[data-track-offer]").hidden = Boolean(tracker);
        find("[data-track-fields]").hidden = !track.on;
        find("[data-track-choose]").hidden = !track.on || trackerList.length < 2;
        find("[data-track-tracker]").value = track.id ?? "";
        for (const group of form.querySelectorAll("[data-track-template]")) {
            group.hidden = !track.on || group.dataset.trackTemplate !== tracker?.template;
        }
        find("[data-track-hint]").textContent = track.on && tracker ? trackHint(tracker) : "";
    }

    // 送出的「追蹤」：沒有記是 null；沒有追蹤項目的家庭不送（伺服器就不會動）
    function trackValue() {
        const tracker = chosenTracker();
        if (!track.on || !tracker) return null;
        const values = {};
        for (const input of trackGroup(tracker.template).querySelectorAll("[data-track]")) {
            values[input.dataset.track] = readTrack(input.dataset.track);
        }
        return { tracker_id: tracker.id, values };
    }

    if (trackArea) {
        find("[data-track-toggle]").addEventListener("click", () => {
            track.on = !track.on;
            if (track.on) presetTracker();
            changed();
            if (track.on) trackGroup(chosenTracker().template).querySelector("input:not([type=checkbox]), select")?.focus();
        });
        find("[data-track-offer]").addEventListener("click", () => {
            track.offered = track.on = true;
            track.id = trackerList[0]?.id ?? null;
            presetTracker();
            changed();
            find("[data-track-toggle]").focus();
        });
        // 選單自己的事件比表單的 input 先到，換好追蹤項目才重畫
        find("[data-track-tracker]").addEventListener("input", (event) => {
            track.id = event.target.value;
            presetTracker();
        });
    }

    form.refreshPicks = () => {
        renderPicks("for_whom");
        renderPicks("sub");
    };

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
            ...(trackArea ? { 追蹤: trackValue() } : {}),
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
        const badTrack = track.on && [...form.querySelectorAll("[data-track]")].find((input) =>
            !input.closest("[hidden]") && input.validity.badInput);
        if (!missing && !badItem && badTrack) {
            showMessage("追蹤項目的數字看不懂，請再檢查一次");
            badTrack.focus();
            return true;
        }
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
                applyChoices(reply["常用選項"]);        // 新打的名字變成按鈕，其他還沒存的表單也看得到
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
    form.addEventListener("click", (event) => {
        const button = event.target.closest(".pick-area [data-picks] button, .pick-area [data-removed] button");
        if (!button || button.disabled) return;
        const kind = button.closest("[data-pick-area]").dataset.pickArea;
        if (button.matches("[data-manage]")) {
            managing[kind] = !managing[kind];
            renderPicks(kind);
            form.querySelector(`[data-pick-area="${kind}"] [data-manage]`)?.focus();
        } else if (button.matches("[data-restore]")) {
            changeChoice("放回", kind, button.dataset.restore);
        } else if (managing[kind]) {
            if (button.dataset.value !== WHOLE_FAMILY) changeChoice("拿掉", kind, button.dataset.value);
        } else if (kind === "for_whom") {
            field("給誰用").value = button.dataset.value === WHOLE_FAMILY ? "" : button.dataset.value;
            changed();
        } else {                                          // 分類小項：再點一次選到的就清掉
            field("細項").value = field("細項").value.trim() === button.dataset.value ? "" : button.dataset.value;
            changed();
        }
    });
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
    const saved = data["追蹤"];                     // 編輯：原本記到的追蹤項目
    if (trackArea && saved && trackerById(saved.tracker_id)) {
        Object.assign(track, { on: true, offered: true, id: trackerById(saved.tracker_id).id });
        for (const input of trackGroup(chosenTracker().template).querySelectorAll("[data-track]")) {
            const value = saved.values?.[input.dataset.track];
            if (input.type === "checkbox") input.checked = value !== false;
            else input.value = value ?? "";
        }
    }
    showSaveButton(saveText);
    form.refreshPicks();
    refresh();
    return form;
}
