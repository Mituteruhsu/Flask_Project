// static/js/upload.js：選照片 → 讀取 → 在表單核對 → 儲存（表單在 record-form.js）
const photoInput = document.getElementById("photo");
const statusText = document.getElementById("scanStatus");
const savedLink = document.getElementById("savedLink");
const preview = document.getElementById("preview");
const previewImage = document.getElementById("previewImage");
const editor = document.getElementById("editor");

// 直接顯示手機或電腦裡的照片，不用等上傳；沒有照片時傳入 null
function showPreview(file) {
    if (previewImage.src) URL.revokeObjectURL(previewImage.src);
    preview.hidden = true;
    previewImage.removeAttribute("src");
    if (file) previewImage.src = document.getElementById("previewLink").href = URL.createObjectURL(file);
}
// 打得開的圖片才顯示，不會出現破圖
previewImage.addEventListener("load", () => { preview.hidden = false; });

function showSaved(reply) {
    editor.replaceChildren();
    showPreview(null);
    photoInput.value = "";
    statusText.textContent = reply.message;
    savedLink.href = reply.detail_url;
    savedLink.hidden = false;
}

photoInput.addEventListener("change", async () => {
    const file = photoInput.files[0];
    if (!file) return;
    editor.replaceChildren();
    savedLink.hidden = true;
    showPreview(file);
    photoInput.disabled = true;
    statusText.textContent = "讀取中…";
    const body = new FormData();
    body.append("file", file);
    try {
        const scan = await post(SCAN_URL, body);
        statusText.textContent = scan.success === false ? scan.message : "讀好了，請核對後儲存。";
        if (scan.success !== false) {
            editor.append(createRecordForm(scan, { saveText: "儲存這張", url: SAVE_URL, onSaved: showSaved }));
        }
    } catch (error) {
        statusText.textContent = error.message;
    } finally {
        photoInput.disabled = false;
    }
});
