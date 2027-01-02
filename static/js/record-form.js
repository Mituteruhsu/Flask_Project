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

// ==================== 明細（油錢的公升、里程，水電瓦斯的度數） ====================
// 家裡的車、地點和分類規則（services/trackers.py form_state）；唯讀家人沒有這一塊
const detailsScript = document.getElementById("formDetails");
const detailState = detailsScript ? JSON.parse(detailsScript.textContent) : null;
const formatNumber = (number, digits = 1) => number.toLocaleString("zh-TW", { maximumFractionDigits: digits });
const NUMBER = String.raw`(\d+(?:\.\d+)?)`;
const FUEL_PATTERNS = {
    trip_km: new RegExp(`${NUMBER}\\s*(?:KM|公里)`, "i"),
    liters: new RegExp(`${NUMBER}\\s*(?:L|公升)(?![A-Z])`, "i"),
    posted_price: new RegExp(String.raw`\$\s*${NUMBER}`),
};

// 交易內容（店名）讀得到的數字，和 services/trackers.py 的 parse_fuel_text / parse_bill_text 一樣的規則
function parseShopText(kind, text) {
    const normal = (text ?? "").normalize("NFKC");
    if (kind === "fuel") {
        const colon = normal.indexOf(":");
        const rest = colon >= 0 ? normal.slice(colon + 1) : normal;
        const found = {};
        for (const [key, pattern] of Object.entries(FUEL_PATTERNS)) {
            const match = rest.match(pattern);
            if (match) found[key] = Number(match[1]);
        }
        return found;
    }
    if (kind === "bill") {
        const found = {};
        const dates = [...normal.matchAll(/(\d{4})[/.](\d{1,2})[/.](\d{1,2})/g)]
            .map(([, year, month, day]) => `${year}-${month.padStart(2, "0")}-${day.padStart(2, "0")}`);
        if (dates.length >= 2 && dates[0] <= dates[1]) [found.period_start, found.period_end] = dates;
        const company = normal.split(/[(（\-－]/)[0];
        found.kind = company.includes("瓦斯") ? "瓦斯" : company.includes("電") ? "電" : company.includes("水") ? "水" : null;
        return found;
    }
    return {};
}

// 帳單店名括號裡的地點（「某電力公司(租屋處)-2026/01/01-…」→「租屋處」），和 services/trackers.py 的 _BILL_HEAD 一樣
function billLabel(text) {
    const normal = (text ?? "").normalize("NFKC").split(/\s+/).filter(Boolean).join(" ");
    const match = normal.match(/^\s*([^(（\-－]*?)\s*(?:[(（]([^)）]*)[)）])?\s*(?:[-－]|$)/);
    return match?.[2]?.trim().slice(0, 40) || null;
}

// 油錢店名最後一段的車子代號（「…/30L/$30/車A」→「車A」），和 services/trackers.py 的 parse_fuel_text 一樣
function fuelAlias(text) {
    const normal = (text ?? "").normalize("NFKC").trim();
    const colon = normal.indexOf(":");
    const segments = (colon >= 0 ? normal.slice(colon + 1) : normal).split("/").map((part) => part.trim());
    const last = segments.length > 1 ? segments[segments.length - 1] : "";
    const whole = (pattern) => new RegExp(`^(?:${pattern.source})$`, pattern.flags).test(last);
    if (!last || whole(FUEL_PATTERNS.trip_km) || whole(FUEL_PATTERNS.liters) || last.startsWith("$")
        || /^\d+(?:\.\d+)?\s*元\s*\/\s*(?:L|公升)$/i.test(last) || !/[\p{L}\p{N}_]/u.test(last)) return null;
    return last.toUpperCase().slice(0, 20);
}

// 帳單要預選的地點：店名括號寫的和地點名字或記過的括號一樣的那個；找不到（或沒有括號）時 null＝「依店名自動分」
function placeFor(places, shop) {
    const label = billLabel(shop);
    return (label && (places ?? []).find((item) => item.name === label || (item.labels ?? []).includes(label))?.id) ?? null;
}

// 油錢、保養要預選的車：油錢店名最後的代號對得到就選那台，不然是 fallback（這個人上次選的車）
function carFor(cars, shop, kind, fallback) {
    const alias = kind === "fuel" ? fuelAlias(shop) : null;
    return (alias && (cars ?? []).find((item) => (item.aliases ?? []).includes(alias))?.id) ?? fallback ?? null;
}

// 帳單沒有選地點（「依店名自動分」）時，伺服器會存到哪裡，和 services/trackers.py save_details 一樣的規則：
// 括號寫的地點找得到 → 那個地點；括號是新的 → 新增（名字有數字時改叫「地點二」之類）；
// 沒有括號 → 編輯時原本的地點，不然是家裡第一個地點。回傳 { name, isNew }
const CHINESE_NUMBERS = "一二三四五六七八九十";
function newPlaceName(places, label) {
    const names = new Set((places ?? []).map((item) => item.name));
    if (label && !/\d/.test(label) && label.length <= 40 && !names.has(label)) return label;
    let count = 1;
    const numbered = () => (count <= CHINESE_NUMBERS.length ? `地點${CHINESE_NUMBERS[count - 1]}` : `地點${count}`);
    while (names.has(numbered())) count += 1;
    return numbered();
}
function autoPlace(places, shop, savedId = null) {
    const label = billLabel(shop);
    const list = places ?? [];
    if (label) {
        const found = list.find((item) => item.name === label || (item.labels ?? []).includes(label));
        return found ? { name: found.name, isNew: false } : { name: newPlaceName(list, label), isNew: true };
    }
    const saved = list.find((item) => item.id === savedId);
    if (saved) return { name: saved.name, isNew: false };
    return list[0] ? { name: list[0].name, isNew: false } : { name: newPlaceName(list, null), isNew: true };
}

// 帳單預選的地點：括號找得到的那個；有括號但是新的 → null（「依店名自動分」，會新增）；沒有括號 → 家裡第一個地點
function defaultPlace(places, shop) {
    return placeFor(places, shop) ?? (billLabel(shop) ? null : (places ?? [])[0]?.id ?? null);
}

// 車、地點選單要不要跟著店名自動換：只有新的單據、而且使用者還沒自己選過時才換。
// 編輯舊單據時留在原本存的車、地點（只改日期、店名不會被偷偷搬走）；要重新分請自己選「依店名自動分」
function autoPickAllowed({ isEditing, pickedByHand }) {
    return !isEditing && !pickedByHand;
}

// 洗車套票要不要勾：使用者自己勾過、取消過（touched）就一直照他的，不會再自動改；
// 還沒動過時，編輯照原本有沒有用，新的單據金額是 0 才預先勾（改金額只改這個預設）
function passChecked({ touched, current, chosenId, linkedPass, isEditing, amount }) {
    if (touched) return current;
    return chosenId === linkedPass || (!isEditing && amount === 0);
}

// 四捨五入到小數 digits 位（.5 一律進位、負數對稱），和 services/trackers.py 的 round_half_up 一樣，
// 表單和車輛頁的偏差 % 才會一樣
function roundHalfUp(value, digits = 1) {
    const factor = 10 ** digits;
    const result = Math.floor(Math.abs(value) * factor + 0.5 + 1e-9) / factor;
    return result === 0 ? 0 : Math.sign(value) * result;
}

// 洗車（用套票的那一次），不是買套票；和 services/trackers.py 的 is_wash 一樣：
// 「廠商-項目」的項目有「洗車」、沒有「套票」，而且不是「洗車13」這種有付錢的（買 13 次）
function isWash(text, amount) {
    const normal = (text ?? "").normalize("NFKC").split(/\s+/).filter(Boolean).join(" ");
    const dash = normal.search(/[-－]/);
    const item = dash >= 0 ? normal.slice(dash + 1).trim() : normal;
    if (!item.includes("洗車") || item.includes("套票")) return false;
    return !(/洗車\D{0,4}?\d{1,3}(?!\d)/.test(item) && (amount ?? 0) > 0);
}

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

// 存好油錢、保養後，這個人的預設車換成剛剛選的那台：之後新開的表單、這一頁其他還沒自己選過車的表單都跟著換
function rememberCar(detail, savedForm) {
    if (!detailState || !detail || !["fuel", "maint"].includes(detail.kind) || !detail.tracker_id) return;
    if (detailState["預設車"] === detail.tracker_id) return;
    detailState["預設車"] = detail.tracker_id;
    for (const option of recordTemplate.content.querySelectorAll("[data-vehicle-pick] option")) {
        option.toggleAttribute("selected", option.value === String(detail.tracker_id));
    }
    for (const other of document.querySelectorAll("form.record-form")) {
        if (other !== savedForm) other.useDefaultCar?.();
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
        refreshDetails();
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

    // ---------- 明細 ----------
    // 分類與分類小項是「交通・油錢」「交通・維修保養」「居住・水電／瓦斯」時才出現；交易內容讀得到的數字放灰字
    const detailArea = find("[data-detail-area]");
    const autoFilled = new Set();                  // 從店名帶入的日期（店名改了就跟著改）
    const detailKind = () => {
        if (!detailState) return null;
        const category = subCategory();
        const sub = field("細項").value.trim();
        return Object.entries(detailState["規則"] ?? {})
            .find(([, rule]) => rule.category === category && rule.subs.includes(sub))?.[0] ?? null;
    };
    const detailBlock = (kind) => find(`[data-detail-kind="${kind}"]`);
    const detailInput = (kind, key) => detailBlock(kind)?.querySelector(`[data-detail="${key}"]`);

    // 填的數字，沒有填時用店名讀到的（灰字）
    function detailNumber(kind, key) {
        const input = detailInput(kind, key);
        if (!input) return null;
        if (input.value !== "") return Number(input.value);
        return input.placeholder && !Number.isNaN(Number(input.placeholder)) ? Number(input.placeholder) : null;
    }

    function liveText(kind) {
        const amount = readNumber(field("推算總金額"));
        const parts = [];
        if (kind === "fuel") {
            const [liters, trip, computer] = ["liters", "trip_km", "tm_kml"].map((key) => detailNumber(kind, key));
            const price = detailNumber(kind, "posted_price") ?? (amount > 0 && liters > 0 ? amount / liters : null);
            const actual = trip > 0 && liters > 0 ? trip / liters : null;
            parts.push(actual ? `實際 ${formatNumber(actual, 2)} km/L` : "實際油耗：填公升和這次里程就算得出來");
            if (computer > 0) {
                const gap = actual ? roundHalfUp((computer - actual) / actual * 100, 1) : null;
                parts.push(`電腦 ${formatNumber(computer, 2)}${gap === null ? "" : `（${gap > 0 ? "+" : ""}${formatNumber(gap)}%）`}`);
            }
            if (price) parts.push(`單價 ${formatNumber(price, 2)} 元/L`);
        } else if (kind === "bill") {
            const [usage, shared, lastYear] = ["usage", "shared_usage", "last_year_usage"].map((key) => detailNumber(kind, key));
            if (amount > 0 && usage > 0) parts.push(`每度 ${formatNumber(amount / (usage + (shared ?? 0)), 2)} 元`);
            if (usage !== null && lastYear > 0) {
                const change = Math.round((usage - lastYear) / lastYear * 100);
                parts.push((change === 0 ? "和去年同期一樣" : `比去年同期${change > 0 ? "多" : "少"} ${Math.abs(change)}%`)
                    + (shared > 0 ? "（不含分攤度數）" : ""));
            }
        }
        return parts.join("｜");
    }

    const NOTES = {
        fuel: "實際油耗＝這次里程 ÷ 公升，是我們自己算的；車上電腦的數字和實際有落差，所以兩個都列給你對照。",
        maint: "保養項目從店名讀（例如「某保養廠-30000公里保養」）。洗車有套票時，勾「用洗車套票」就會扣一次，改單據、刪單據會還回去。",
        bill: "每度＝金額 ÷（度數＋分攤度數）。計費期間從店名讀得到時會自動帶入。",
    };
    const FROM_TEXT_NOTE = "灰字是從店名讀到的，不用再打。";

    function refreshDetails() {
        if (!detailArea) return;
        const kind = detailKind();
        detailArea.hidden = !kind;
        for (const block of form.querySelectorAll("[data-detail-kind]")) block.hidden = block.dataset.detailKind !== kind;
        if (!kind) return;
        const parsed = parseShopText(kind, field("店名")?.value);
        for (const input of detailBlock(kind).querySelectorAll("[data-detail]")) {
            const key = input.dataset.detail;
            if (input.type === "number") input.placeholder = parsed[key] ?? input.dataset.serverHint ?? "可以不填";
            else if (input.type === "date" && (input.value === "" || autoFilled.has(key))) {
                input.value = parsed[key] ?? (autoFilled.has(key) ? "" : input.value);
                if (parsed[key]) autoFilled.add(key); else autoFilled.delete(key);
            } else if (input.tagName === "SELECT" && key === "kind") {
                input.options[0].textContent = parsed.kind ? `看店名（${parsed.kind}）` : "看店名";
            }
        }
        refreshTracker(kind);
        refreshPlaceNote(kind);
        find("[data-detail-live]").textContent = liveText(kind);
        // 店名真的讀到數字（灰字）時才說「灰字是從店名讀到的」
        const readSomething = [...detailBlock(kind).querySelectorAll('input[type="number"][data-detail]')]
            .some((input) => input.placeholder !== "" && input.placeholder !== "可以不填");
        find("[data-detail-note]").textContent = NOTES[kind] + (readSomething ? FROM_TEXT_NOTE : "");
        refreshPass(kind);
    }

    // 車和地點：新的單據店名改了就重新預選；使用者自己選過的（pickedByHand）就不再動。
    // 編輯舊單據（editingRecord）時一律不自動換：預選原本存的車、地點，要重新分請自己選「依店名自動分」
    // 地點：括號寫的地點找得到就選它；括號是新的選「依店名自動分」（伺服器會新增）；沒有括號選家裡第一個地點。
    //       選單下面一直寫「會存到：…」，和伺服器真的存的地方一樣（autoPlace）
    // 車：油錢店名最後的代號對得到就選那台，不然是這個人上次選的車（預設車，存好一張就換成那台）
    const trackerShop = {};
    const pickedByHand = {};
    const editingRecord = Boolean(data && "版本" in data);   // 編輯頁才有「版本」
    let savedPlaceId = null;                      // 編輯：原本存的地點
    for (const select of form.querySelectorAll("[data-detail-tracker]")) {
        select.addEventListener("change", () => {
            pickedByHand[select.closest("[data-detail-kind]").dataset.detailKind] = true;
        });
    }
    function refreshTracker(kind, force = false) {
        const select = detailBlock(kind)?.querySelector("[data-detail-tracker]");
        if (!select || !autoPickAllowed({ isEditing: editingRecord, pickedByHand: pickedByHand[kind] })) return;
        const shop = field("店名")?.value ?? "";
        if (trackerShop[kind] === shop && !force) return;
        trackerShop[kind] = shop;
        if (kind === "bill") {
            const placeId = defaultPlace(detailState["地點"], shop);
            select.value = placeId === null ? "" : String(placeId);
            return;
        }
        const wanted = String(carFor(detailState["車"], shop, kind, detailState["預設車"]) ?? "");
        if ([...select.options].some((option) => option.value === wanted)) select.value = wanted;
    }
    // 存好一張後，還沒自己選過車的表單改用剛剛那台
    form.useDefaultCar = () => {
        for (const kind of ["fuel", "maint"]) refreshTracker(kind, true);
        refresh();
    };

    function refreshPlaceNote(kind) {
        const note = detailBlock(kind)?.querySelector("[data-place-note]");
        const select = detailBlock(kind)?.querySelector("[data-detail-tracker]");
        if (!note || !select) return;
        const shop = field("店名")?.value ?? "";
        const label = billLabel(shop);
        if (select.value === "") {
            const place = autoPlace(detailState["地點"], shop, savedPlaceId);
            note.textContent = place.isNew ? `會新增地點「${place.name}」` : `會存到：${place.name}`;
        } else if (!label) {
            note.textContent = `會存到：${select.selectedOptions[0]?.textContent ?? ""}（店名沒有寫地點）`;
        } else if (editingRecord && !(detailState?.["地點"] ?? []).some((item) => String(item.id) === select.value
                && (item.name === label || (item.labels ?? []).includes(label)))) {
            note.textContent = `會存到：${select.selectedOptions[0]?.textContent ?? ""}。店名寫的是「${label}」，要跟著店名換地點請選「依店名自動分」`;
        } else {
            note.textContent = "";
        }
        note.hidden = !note.textContent;
    }

    // 洗車：這台車有還沒用完的套票時，出現「用洗車套票（剩 N 次）」；新的單據金額是 0 時預先勾好
    const passChoice = find("[data-pass-choice]");
    let linkedPass = null;                         // 編輯：這張單據已經用了哪張套票
    let isEditing = false;
    let passTouched = false;
    // 勾選時的順序是 click → input → change；表單的 input 會重算畫面，所以在勾選框自己身上先記下「使用者動過」，
    // 之後就不會被預設值蓋回去（以前只聽 change，要按兩次才勾得起來）
    for (const type of ["click", "input", "change"]) {
        passChoice?.querySelector("[data-use-pass]").addEventListener(type, () => { passTouched = true; });
    }

    function refreshPass(kind) {
        if (!passChoice) return;
        const amount = readNumber(field("推算總金額"));
        const select = detailBlock("maint").querySelector("[data-detail-tracker]");
        const vehicleId = select ? Number(select.value) : (detailState["預設車"] ?? detailState["車"]?.[0]?.id ?? null);
        const passes = (detailState["套票"] ?? []).filter((item) => vehicleId === null || item.vehicle_id === vehicleId);
        const chosen = passes.find((item) => item.id === linkedPass) ?? passes.find((item) => item.remaining > 0);
        passChoice.hidden = !(kind === "maint" && chosen && isWash(field("店名")?.value, amount));
        if (passChoice.hidden) return;
        passChoice.dataset.passId = chosen.id;
        const checkbox = passChoice.querySelector("[data-use-pass]");
        checkbox.checked = passChecked({ touched: passTouched, current: checkbox.checked, chosenId: chosen.id,
            linkedPass, isEditing, amount });
        passChoice.querySelector("[data-pass-label]").textContent = `用洗車套票（剩 ${chosen.remaining} 次）`;
        passChoice.querySelector("[data-pass-note]").textContent =
            `${chosen.name}${chosen.last_used ? `・上次用 ${chosen.last_used}` : ""}。次數不對的話，家長可以到車輛頁改。`;
    }

    // 送出的「明細」：不是這三種時不送（伺服器就不會動）
    function detailValue() {
        const kind = detailKind();
        if (!kind) return undefined;
        const values = {};
        for (const input of detailBlock(kind).querySelectorAll("[data-detail]")) {
            values[input.dataset.detail] = input.type === "number" ? readNumber(input)
                : input.type === "checkbox" ? (input.checked || null) : (input.value || null);
        }
        const tracker = detailBlock(kind).querySelector("[data-detail-tracker]");
        const payload = { kind, tracker_id: tracker && tracker.value ? Number(tracker.value) : null, values };
        if (kind === "maint" && passChoice && !passChoice.hidden) {   // 沒有出現時不送：伺服器照舊
            payload.use_pass = passChoice.querySelector("[data-use-pass]").checked ? Number(passChoice.dataset.passId) : null;
        }
        return payload;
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
            ...(detailArea && detailKind() ? { 明細: detailValue() } : {}),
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
        const badDetail = [...form.querySelectorAll("[data-detail]")].find((input) =>
            !input.closest("[hidden]") && input.validity.badInput);
        if (!missing && !badItem && badDetail) {
            showMessage("明細的數字看不懂，請再檢查一次");
            badDetail.closest("details")?.setAttribute("open", "");
            badDetail.focus();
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
            const sent = values();
            const reply = await post(url, JSON.stringify({ ...data, ...sent, 已確認: isConfirmed }),
                { headers: { "Content-Type": "application/json" } });
            if (reply.success) {
                rememberCar(sent["明細"], form);      // 下一張預設剛剛用的車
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
    const saved = data["明細"];                     // 編輯：原本的明細；店名讀到的（from_text）放灰字，不放進格子
    if (detailArea && saved && detailBlock(saved.kind)) {
        if (saved.kind === "bill") savedPlaceId = saved.tracker_id ?? null;
        const fromText = new Set(saved.from_text ?? []);
        for (const input of detailBlock(saved.kind).querySelectorAll("[data-detail]")) {
            const value = saved.values?.[input.dataset.detail];
            if (value === undefined || value === null) continue;
            if (fromText.has(input.dataset.detail)) {
                if (input.type === "number") input.dataset.serverHint = value;
                else if (input.type === "date") { input.value = value; autoFilled.add(input.dataset.detail); }
            } else if (input.type === "checkbox") input.checked = value === true;
            else input.value = value;
        }
        isEditing = true;
        linkedPass = saved.use_pass ?? null;
        const tracker = detailBlock(saved.kind).querySelector("[data-detail-tracker]");
        if (tracker && saved.tracker_id) {
            // 原本存的地點、車不在選單裡（例如已經封存）時補一個，才不會被換成別的
            if (![...tracker.options].some((option) => option.value === String(saved.tracker_id))) {
                tracker.append(Object.assign(document.createElement("option"),
                    { value: String(saved.tracker_id), textContent: saved.tracker_name ?? "原本的" }));
            }
            tracker.value = String(saved.tracker_id);
            trackerShop[saved.kind] = field("店名")?.value ?? "";
        }
    }
    showSaveButton(saveText);
    form.refreshPicks();
    refresh();
    return form;
}
