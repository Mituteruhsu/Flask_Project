// 送出前先確認：<form data-confirm="要問的話">。
// 問句放在屬性裡、由這裡讀出來，不放進 onsubmit 的 JS 字串，名字裡有引號也不會變成程式碼
document.addEventListener("submit", (event) => {
  const form = event.target.closest("form[data-confirm]");
  if (form && !window.confirm(form.dataset.confirm)) {
    event.preventDefault();
    event.stopImmediatePropagation();
  }
}, true);
