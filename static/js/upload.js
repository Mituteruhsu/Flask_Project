// static/js/upload.js：選照片 → 一張一張讀取 → 在各自的卡片核對、儲存（表單在 record-form.js）
const MAX_UNSAVED = 10;
const READ_TIMEOUT = 90000;       // 毫秒；太久沒有回應就當作失敗，讓下一張繼續
const ROW_STATES = {
    waiting: ["等待中", ""], reading: ["讀取中…", ""], failed: ["讀取失敗", "problem"], saved: ["已儲存", "saved"],
};
const photoInput = document.getElementById("photos");
const tooMany = document.getElementById("tooMany");
const progressText = document.getElementById("progress");
const cards = document.getElementById("cards");
const photos = [];                // state：waiting → reading → ready 或 failed → saved
let lastNumber = 0;

const unsaved = () => photos.filter(({ state }) => state !== "saved");

function showProgress() {
    const left = unsaved().length;
    const done = photos.length - left;
    progressText.textContent = !photos.length ? ""
        : left ? `共 ${photos.length} 張，已儲存 ${done} 張。還有 ${left} 張沒有儲存，離開這一頁就會不見。`
            : `${done} 張都存好了。`;
}

function button(text, onClick) {
    const node = element("button", text, "btn btn-outline-dark");
    node.type = "button";
    node.addEventListener("click", onClick);
    return node;
}

// ==================== 卡片的樣子 ====================
function place(photo, templateId) {
    const root = document.getElementById(templateId).content.cloneNode(true).firstElementChild;
    root.querySelector(".photo-thumb").replaceWith(photo.thumb);
    root.querySelector(".photo-title").textContent = `第 ${photo.number} 張`;
    if (photo.root) photo.root.replaceWith(root);
    else cards.append(root);
    photo.root = root;
}

function setHead(photo, label, tone, parts) {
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

function showForm(photo, data) {
    const nothingOpen = !cards.querySelector(".photo-card[open]");
    photo.state = "ready";
    place(photo, "photoForm");
    const form = createRecordForm(data, {
        saveText: "儲存這張",
        url: SAVE_URL,
        onSaved: (reply) => showSaved(photo, reply),
        onChange: ({ kind, day, total, complete }) => {
            photo.parts = [kind ?? "還沒選種類", day || "沒有日期", total === null ? "沒有金額" : formatMoney(total)];
            setHead(photo, ...(complete ? ["請核對", "check"] : ["要補資料", "problem"]), photo.parts);
        },
    });
    form.querySelector(".save-bar").append(button("不存這張", () => drop(photo)));

    const preview = photo.root.querySelector(".scan-preview");
    const image = preview.querySelector("img");
    preview.open = matchMedia("(min-width: 992px)").matches;      // 手機先收起來，寬螢幕放在表單旁邊
    image.addEventListener("error", () => preview.remove());      // 打不開的圖片不要留下破圖
    image.src = preview.querySelector("a").href = photo.url;
    photo.root.querySelector(".photo-body").append(form);
    photo.root.open = nothingOpen;
    showProgress();
}

// ==================== 儲存、不存 ====================
// 打開下一張可以核對的卡片；後面沒有了就從頭找，都沒有時回傳 false
function openNext(photo) {
    const at = photos.indexOf(photo);
    const next = [...photos.slice(at + 1), ...photos.slice(0, at)].find(({ state }) => state === "ready");
    if (!next) return false;
    next.root.open = true;
    next.root.scrollIntoView({ block: "start" });
    next.root.querySelector("summary").focus({ preventScroll: true });
    return true;
}

function showSaved(photo, reply) {
    const link = element("a", "看明細", "btn btn-outline-dark");
    Object.assign(link, { href: reply.detail_url, target: "_blank" });       // 開新分頁，其他卡片才不會不見
    showRow(photo, "saved", photo.parts, link);
    URL.revokeObjectURL(photo.url);
    if (!openNext(photo)) link.focus();
}

function drop(photo) {
    photo.root.remove();
    if (!cards.querySelector(".photo-card[open]") && !openNext(photo)) photoInput.focus();
    photos.splice(photos.indexOf(photo), 1);
    URL.revokeObjectURL(photo.url);
    showProgress();
}

// ==================== 讀取：一次只送一張 ====================
function wait(photo) {
    showRow(photo, "waiting", ["前面的照片讀完就輪到這張"]);
}

function showFailed(photo, message) {
    const retry = button("再試一次", () => {
        wait(photo);
        readNext();
    });
    const fillIn = button("自己填寫", () => {
        showForm(photo, {});
        photo.root.open = true;
        photo.root.querySelector(".record-form input").focus();
    });
    showRow(photo, "failed", [message], retry, fillIn, button("不存這張", () => drop(photo)));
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

photoInput.addEventListener("change", () => {
    const files = [...photoInput.files];
    const room = MAX_UNSAVED - unsaved().length;
    photoInput.value = "";                                        // 同一張照片可以再選一次
    files.slice(0, room).forEach(addPhoto);
    tooMany.hidden = files.length <= room;
    tooMany.textContent = tooMany.hidden ? "" : `一次最多 ${MAX_UNSAVED} 張，後面 ${files.length - room} 張沒有加入。`;
    readNext();
});

window.addEventListener("beforeunload", (event) => {
    if (!unsaved().length) return;
    event.preventDefault();
    event.returnValue = true;                                     // 舊版瀏覽器要設定這個才會詢問
});
