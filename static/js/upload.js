// static/js/upload.js：選照片 → 一張一張讀取 → 在各自的卡片核對 → 一張一張存，或一次儲存打勾的（表單在 record-form.js）
// 「自己填寫」的沒有照片，直接從核對開始。存好的卡片會消失，沒有存的留在畫面上，可以繼續修改或刪除
const MAX_UNSAVED = 10;
const READ_TIMEOUT = 90000;       // 毫秒；太久沒有回應就當作失敗，讓下一張繼續
const ROW_STATES = {
    waiting: ["等待中", ""], reading: ["讀取中…", ""], failed: ["讀取失敗", "problem"],
};
const photoInput = document.getElementById("photos");
const tooMany = document.getElementById("tooMany");
const progressText = document.getElementById("progress");
const cards = document.getElementById("cards");
const saveBar = document.getElementById("saveBar");
const chosenText = document.getElementById("chosen");
const chooseAll = document.getElementById("chooseAll");
const saveChosen = document.getElementById("saveChosen");
const deleteChosen = document.getElementById("deleteChosen");
const photos = [];                // 還沒儲存的；state：waiting → reading → ready 或 failed
let lastNumber = 0;
let savedCount = 0;
let isSaving = false;
let isDeleting = false;           // 一次刪除好幾張時，刪完才移動焦點

const readyPhotos = () => photos.filter(({ state }) => state === "ready");
// 按了「自己填寫」但什麼都沒填的卡片，不算沒儲存的東西
const unsavedPhotos = () => photos.filter(({ manual, touched }) => !manual || touched);
const chosenPhotos = () => readyPhotos().filter(({ pick }) => pick.checked);

function showProgress() {
    const done = savedCount ? `已儲存 ${savedCount} 張。` : "";
    const unsaved = unsavedPhotos().length;
    const left = unsaved ? `還有 ${unsaved} 張沒有儲存，離開這一頁就會不見。` : "";
    progressText.textContent = done + left;
    document.getElementById("savedLink").hidden = !savedCount;
    if (photos.length < MAX_UNSAVED && tooMany.textContent.startsWith("一次最多")) showTooMany("");   // 有空位了
    showChosen();
}

function showChosen() {
    const ready = readyPhotos(), chosen = chosenPhotos();
    const isBusy = isSaving || ready.some(({ root }) => root.inert);      // 同一張不能同時存兩次
    const total = roundMoney(chosen.reduce((sum, photo) => sum + (photo.total ?? 0), 0));
    // 只有一張時，直接按卡片裡固定在下方的「儲存這張」，不用打勾
    const single = ready.length === 1;
    cards.classList.toggle("single", single);
    saveBar.hidden = ready.length < 2;
    chosenText.textContent = isSaving ? "儲存中…"
        : chosen.length ? `已勾選 ${chosen.length} 張，共 ${formatMoney(total)}` : "核對好的單據請打勾";
    chooseAll.textContent = ready.length && chosen.length === ready.length ? "全部不選" : "全選";
    chooseAll.disabled = isBusy;
    saveChosen.disabled = isBusy || !chosen.length;
    deleteChosen.disabled = isBusy || !chosen.length;
    saveChosen.textContent = chosen.length ? `儲存 ${chosen.length} 張` : "儲存打勾的";
    deleteChosen.textContent = chosen.length ? `刪除 ${chosen.length} 張` : "刪除打勾的";
}

function button(text, onClick, style = "btn-outline-dark") {
    const node = element("button", text, `btn ${style}`);
    node.type = "button";
    node.addEventListener("click", onClick);
    return node;
}

// ==================== 卡片的樣子 ====================
function place(photo, templateId) {
    const root = document.getElementById(templateId).content.cloneNode(true).firstElementChild;
    root.querySelector(".photo-thumb").replaceWith(photo.thumb);
    root.querySelector(".photo-title").textContent = title(photo);
    if (photo.root) photo.root.replaceWith(root);
    else cards.append(root);
    photo.root = root;
}

// 卡片標題：第幾張，加上店名或第一個品名，收起來時才分得出是哪一張
const title = (photo) => `第 ${photo.number} 張${photo.name ? `・${photo.name}` : ""}`;

function setHead(photo, label, tone, parts) {
    photo.root.querySelector(".photo-title").textContent = title(photo);
    const state = photo.root.querySelector(".state");
    state.textContent = label;
    state.dataset.state = tone;
    photo.root.querySelector(".photo-sub").replaceChildren(
        ...parts.map((part, index) => element("span", index < parts.length - 1 ? `${part}・` : part)));
}

function showRow(photo, state, parts, ...actions) {
    photo.state = state;
    place(photo, "photoRow");
    setHead(photo, ...ROW_STATES[state], parts);
    photo.root.querySelector(".photo-actions").append(...actions);
    showProgress();
}

// 付款方式大多和上一張一樣：記在這台裝置上，新的一張先帶入，還是可以改
const PAYMENT_KEY = "lastPaymentMethod";
function rememberPayment(method) {
    try {
        if (method) localStorage.setItem(PAYMENT_KEY, method);
    } catch { /* 無痕模式可能不能存，沒關係 */ }
}
function useLastPayment(form) {
    let method = null;
    try { method = localStorage.getItem(PAYMENT_KEY); } catch { return; }
    const select = form.querySelector('[data-field="付款方式"]');
    const option = method && [...select.options].find((item) => item.value === method && !item.matches("[data-new-card]"));
    if (!option) return;
    select.value = method;
    select.dispatchEvent(new Event("input", { bubbles: true }));
}

function showForm(photo, data, { manual = false } = {}) {
    const nothingOpen = !cards.querySelector(".photo-card[open]");
    place(photo, "photoForm");
    photo.card = photo.root.querySelector(".photo-card");
    photo.pick = photo.root.querySelector(".photo-pick input");
    photo.pick.setAttribute("aria-label", `要儲存第 ${photo.number} 張`);
    photo.pick.addEventListener("change", showChosen);
    photo.state = "ready";
    photo.manual = manual;
    const form = photo.form = createRecordForm(data, {
        saveText: "儲存這張", url: SAVE_URL, quietUntilSave: manual,
        onSaving: (isOn) => {
            photo.root.inert = isOn;                              // 儲存中不能修改這張
            showChosen();
        },
        onSaved: (reply) => {
            rememberPayment(reply["付款方式"] ?? form.querySelector('[data-field="付款方式"]').value);
            savedCount += 1;
            remove(photo, { openNext: true });
        },
        // 沒存成功的取消打勾，一次儲存時才不會一直重送；原因寫在卡片裡，標題旁也標出來
        onRefused: ({ needsConfirm = false, broken = false } = {}) => {
            photo.refusal = needsConfirm ? "confirm" : broken ? "broken" : "refused";
            if (!broken) photo.pick.checked = false;
            setHead(photo, needsConfirm ? "要確認" : "沒存成功", needsConfirm ? "check" : "problem", photo.parts);
            showChosen();
        },
        onChange: ({ kind, day, total, complete, tried, mismatch, name }) => {
            photo.total = total;
            photo.name = name;
            photo.parts = [kind ?? "還沒選種類", day || "沒有日期", total === null ? "沒有金額" : formatMoney(total)];
            const done = mismatch ? ["品項和總額不同", "check"] : manual ? ["填好了", "check"] : ["請核對", "check"];
            const head = complete ? done : tried ? ["要補資料", "problem"] : ["填寫中", ""];
            setHead(photo, ...head, photo.parts);
            showChosen();
        },
    });
    // 核對到一半按 Enter 不會存，要按「儲存這張」
    form.addEventListener("keydown", (event) => {
        if (event.key === "Enter" && !event.isComposing && event.target.matches("input")) event.preventDefault();
    });
    form.querySelector(".save-bar").append(button("刪除這張", () => drop(photo), "btn-outline-danger"));
    // 上一張的付款方式只帶入自己填的；照片讀出來的單據不知道怎麼付的，帶入反而容易存錯
    if (manual && !data["付款方式"]) useLastPayment(form);
    form.addEventListener("input", () => { photo.touched = true; });   // 帶入付款方式不算使用者動過

    const preview = photo.root.querySelector(".scan-preview");
    const image = preview.querySelector("img");
    preview.open = matchMedia("(min-width: 992px)").matches;      // 手機先收起來，寬螢幕放在表單旁邊
    image.addEventListener("error", () => preview.remove());      // 打不開的圖片不要留下破圖
    if (photo.url) {
        const link = preview.querySelector("a");
        image.src = link.href = photo.url;
        link.addEventListener("click", (event) => {
            event.preventDefault();
            openViewer(photo.url);
        });
    } else preview.remove();
    photo.root.querySelector(".photo-body").append(form);
    photo.card.open = nothingOpen;
    showProgress();
}

// ==================== 放大看照片 ====================
const viewer = document.getElementById("photoViewer");
const viewerStage = viewer.querySelector(".viewer-stage");
const viewerImage = viewerStage.querySelector("img");

function openViewer(url) {
    viewerImage.src = url;
    viewerStage.classList.remove("zoomed");
    viewer.showModal();
}

// 點一下放大到點的位置，再點一下縮回整張
viewerImage.addEventListener("click", (event) => {
    const x = event.offsetX / viewerImage.clientWidth;
    const y = event.offsetY / viewerImage.clientHeight;
    if (!viewerStage.classList.toggle("zoomed")) return;
    viewerStage.scrollLeft = x * viewerImage.clientWidth - viewerStage.clientWidth / 2;
    viewerStage.scrollTop = y * viewerImage.clientHeight - viewerStage.clientHeight / 2;
});
viewer.querySelector("[data-close]").addEventListener("click", () => viewer.close());
viewer.addEventListener("close", () => viewerImage.removeAttribute("src"));

// ==================== 儲存、刪除 ====================
function openCard(photo) {
    photo.card.open = true;
    photo.root.scrollIntoView({ block: "start" });
    photo.card.querySelector("summary").focus({ preventScroll: true });
}

// 刪除後其他卡片維持原樣，只把焦點放在下一張的標題；存好一張後才打開下一張繼續核對
function remove(photo, { openNext = false } = {}) {
    photo.root.remove();
    photos.splice(photos.indexOf(photo), 1);
    if (photo.url) URL.revokeObjectURL(photo.url);
    showProgress();
    if (isSaving || isDeleting) return;
    if (openNext) focusNext();
    else focusHeading();
}

function focusHeading() {
    const [next] = photos;
    (next?.root.querySelector("summary") ?? photoInput).focus({ preventScroll: true });
}

function closeOthers(photo) {
    for (const other of photos) if (other !== photo && other.card) other.card.open = false;
}

// 一張處理完後，讓鍵盤和螢幕閱讀器停在下一個能用的地方
function focusNext() {
    const [next] = readyPhotos();
    if (next && !cards.querySelector(".photo-card[open]")) openCard(next);
    else if (!next) photoInput.focus();
}

function drop(photo) {
    if (confirm(`要刪除第 ${photo.number} 張嗎？這張還沒有儲存，刪除後要重新${photo.url ? "選照片" : "填寫"}。`)) remove(photo);
}

// 打勾的一張一張存：存好的消失，沒存成功的留著並說明原因
async function saveAllChosen() {
    const chosen = chosenPhotos();
    const problems = [], untried = [];
    isSaving = cards.inert = true;                                // 儲存中不能修改
    showChosen();
    for (const [index, photo] of chosen.entries()) {
        photo.refusal = null;
        const result = await photo.form.save();
        if (result !== "saved") problems.push(photo);
        if (result === "broken") {                                // 其他張也會失敗，先不試
            untried.push(...chosen.slice(index + 1));
            break;
        }
    }
    isSaving = cards.inert = false;
    showProgress();
    if (problems.length) {
        const numbers = (list) => list.map(({ number }) => number).join("、");
        const asking = problems.filter(({ refusal }) => refusal === "confirm");
        const failed = problems.filter(({ refusal }) => refusal !== "confirm");
        progressText.textContent += [
            asking.length ? `第 ${numbers(asking)} 張可能重複，請打開卡片看說明，確定要存再按卡片裡的「照樣儲存」。` : "",
            failed.length ? `第 ${numbers(failed)} 張沒有存成功，原因寫在卡片裡。` : "",
            untried.length ? `第 ${numbers(untried)} 張還沒送出，網路恢復後再按一次儲存。` : "",
        ].join("");
        openCard(problems[0]);
        // 原因在卡片裡面，捲到看得見的地方
        problems[0].root.querySelector(".save-message:not([hidden]), .field-error:not([hidden])")
            ?.scrollIntoView({ block: "center" });
    } else {
        focusNext();
    }
}

saveChosen.addEventListener("click", saveAllChosen);
deleteChosen.addEventListener("click", () => {
    const chosen = chosenPhotos();
    if (!chosen.length || !confirm(`要刪除打勾的 ${chosen.length} 張嗎？這些還沒有儲存，刪除後要重新選照片或填寫。`)) return;
    isDeleting = true;
    for (const photo of chosen) remove(photo);
    isDeleting = false;
    showProgress();
    progressText.textContent = `已刪除 ${chosen.length} 張。` + progressText.textContent;
    focusHeading();                                               // 剩下的卡片維持原本收起或打開的樣子
});
chooseAll.addEventListener("click", () => {
    const ready = readyPhotos();
    const checked = !ready.every(({ pick }) => pick.checked);
    for (const { pick } of ready) pick.checked = checked;
    showChosen();
});

// ==================== 讀取：一次只送一張 ====================
function wait(photo) {
    showRow(photo, "waiting", ["前面的照片讀完就輪到這張"], button("不讀這張", () => remove(photo), "btn-outline-danger"));
}

function showFailed(photo, message) {
    const retry = button("再試一次", () => {
        wait(photo);
        readNext();
    });
    const fillIn = button("自己填寫", () => {
        showForm(photo, { 開立日期: TODAY }, { manual: true });
        closeOthers(photo);
        photo.card.open = true;
        photo.root.querySelector('[data-field="推算總金額"]').focus();
    });
    showRow(photo, "failed", [message], retry, fillIn, button("刪除這張", () => drop(photo), "btn-outline-danger"));
}

async function readNext() {
    if (photos.some(({ state }) => state === "reading")) return;
    const photo = photos.find(({ state }) => state === "waiting");
    if (!photo) return;
    showRow(photo, "reading", ["大約需要幾秒鐘"]);
    const body = new FormData();
    body.append("file", photo.file);
    try {
        const scan = await post(SCAN_URL, body, { signal: AbortSignal.timeout?.(READ_TIMEOUT) });
        if (scan.success === false) showFailed(photo, scan.message);
        else showForm(photo, scan);
    } catch (error) {
        showFailed(photo, error.message);
    }
    readNext();
}

function addPhoto(file) {
    const photo = { file, number: ++lastNumber, url: URL.createObjectURL(file), thumb: new Image() };
    Object.assign(photo.thumb, { className: "photo-thumb", alt: "" });
    photo.thumb.addEventListener("error", () => { photo.thumb.style.visibility = "hidden"; });
    photo.thumb.src = photo.url;
    photos.push(photo);
    wait(photo);
}

function showTooMany(text) {
    tooMany.textContent = text;
    tooMany.hidden = !text;
}

document.getElementById("fillIn").addEventListener("click", () => {
    const isFull = photos.length >= MAX_UNSAVED;
    showTooMany(isFull ? `一次最多 ${MAX_UNSAVED} 張，請先儲存或刪除幾張。` : "");
    if (isFull) return;
    const thumb = element("span", "✎", "photo-thumb");
    thumb.setAttribute("aria-hidden", "true");
    const photo = { number: ++lastNumber, thumb };
    photos.push(photo);
    showForm(photo, { 開立日期: TODAY }, { manual: true });
    closeOthers(photo);                                           // 一次只開正在填的這張，頁面才不會太長
    photo.card.open = true;
    photo.root.scrollIntoView({ block: "start" });
    photo.root.querySelector('[data-field="推算總金額"]').focus({ preventScroll: true });
});

// 從相簿選和直接拍照都走同一條路
for (const input of [photoInput, document.getElementById("camera")]) {
    input.addEventListener("change", () => {
        const files = [...input.files];
        const room = MAX_UNSAVED - photos.length;
        input.value = "";                                         // 同一張照片可以再選一次
        files.slice(0, room).forEach(addPhoto);
        showTooMany(files.length <= room ? "" : `一次最多 ${MAX_UNSAVED} 張，後面 ${files.length - room} 張沒有加入。`);
        readNext();
    });
}

// iPhone 的 Safari 離開前不會詢問，所以點任何會離開這一頁的連結時先問一次
const leavesNothing = (link) => link.target === "_blank" || link.hasAttribute("download")
    || link.getAttribute("href").startsWith("#");
let leaving = false;
document.addEventListener("click", (event) => {
    const link = event.target.closest("a[href]");
    const unsaved = unsavedPhotos().length;
    if (!link || !unsaved || leavesNothing(link)) return;
    if (confirm(`還有 ${unsaved} 張沒有儲存，離開這一頁就會不見。確定要離開嗎？`)) leaving = true;
    else event.preventDefault();
});

window.addEventListener("beforeunload", (event) => {
    if (!unsavedPhotos().length || leaving) return;
    event.preventDefault();
    event.returnValue = true;                                     // 舊版瀏覽器要設定這個才會詢問
});
