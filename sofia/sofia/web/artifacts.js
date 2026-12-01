"use strict";

const artifactDialog = el("artifact-dialog");
let artifactObjectUrl,
  artifactRevision = 0;
function releasePreview() {
  if (artifactObjectUrl) URL.revokeObjectURL(artifactObjectUrl);
  artifactObjectUrl = null;
}
artifactDialog.onclose = () => {
  artifactRevision++;
  releasePreview();
};
el("artifact-close").onclick = () => artifactDialog.close();
async function openArtifacts(chat, mid, target) {
  const search = new URLSearchParams({ chat, mid });
  const entries = await request("artifacts?" + search);
  const list = el("artifact-list"),
    preview = el("artifact-preview");
  list.replaceChildren();
  preview.replaceChildren();
  artifactDialog.showModal();
  async function show(entry) {
    const sequence = ++artifactRevision;
    releasePreview();
    const url =
      "/api/artifacts?" + new URLSearchParams({ chat, mid, file: entry.file });
    const save = node("a", "Скачать " + entry.name);
    save.href = url;
    save.download = entry.name;
    preview.replaceChildren(node("h3", entry.name), save);
    if (entry.size > 2 * 1024 * 1024 || entry.type === "application/pdf")
      return;
    const resp = await fetch(url);
    if (!resp.ok) throw Error("Файл больше недоступен.");
    const blob = await resp.blob();
    if (sequence !== artifactRevision) return;
    if (entry.type === "text") {
      const text = await blob.text();
      if (sequence === artifactRevision) preview.append(node("pre", text));
    } else {
      artifactObjectUrl = URL.createObjectURL(
        new Blob([blob], { type: entry.type }),
      );
      const img = node("img");
      img.alt = entry.name;
      img.src = artifactObjectUrl;
      preview.append(img);
    }
  }
  for (const entry of entries)
    list.append(graphButton(entry.name, () => show(entry)));
  if (entries.length)
    await show(
      entries.find((e) => e.file === target || e.name === target) || entries[0],
    );
  else
    preview.append(
      node("p", "В рабочей папке больше нет файлов из этого ответа."),
    );
}
