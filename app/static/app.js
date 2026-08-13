(() => {
  "use strict";

  const page = document.body.dataset.page;
  const toast = document.getElementById("toast");

  function showToast(message, isError = false) {
    if (!toast) return;
    toast.textContent = message;
    toast.classList.toggle("is-error", isError);
    toast.hidden = false;
    window.clearTimeout(showToast.timer);
    showToast.timer = window.setTimeout(() => { toast.hidden = true; }, 4500);
  }

  async function responseError(response) {
    try {
      const body = await response.json();
      if (typeof body.detail === "string") return body.detail;
      if (Array.isArray(body.detail) && body.detail.length) return body.detail[0].msg;
    } catch (_) {
      // Use the status fallback below.
    }
    return `Request failed (${response.status})`;
  }

  const compressionElements = Array.from(document.querySelectorAll("[data-compression-course]"));
  if (compressionElements.length) {
    async function refreshCompression() {
      try {
        const response = await fetch("/api/compression", { cache: "no-store" });
        if (!response.ok) return;
        const payload = await response.json();
        const byCourse = new Map(payload.courses.map(item => [String(item.course_id), item]));
        compressionElements.forEach(element => {
          const status = byCourse.get(element.dataset.compressionCourse);
          if (!status) {
            element.hidden = true;
            return;
          }
          const remaining = status.pending + status.processing;
          if (remaining > 0) {
            const failed = status.failed ? ` · ${status.failed} failed` : "";
            element.textContent = `Optimizing ${status.finished} of ${status.total} · ${status.percent}%${failed}`;
            element.classList.toggle("has-error", status.failed > 0);
            element.hidden = false;
          } else if (status.failed > 0) {
            element.textContent = `${status.failed} video${status.failed === 1 ? "" : "s"} could not be optimized`;
            element.classList.add("has-error");
            element.hidden = false;
          } else {
            element.hidden = true;
          }
        });
      } catch (_) {
        // Compression is a background enhancement; a status refresh must never
        // interfere with browsing or playback.
      }
    }
    refreshCompression();
    const compressionTimer = window.setInterval(refreshCompression, 5000);
    window.addEventListener("pagehide", () => window.clearInterval(compressionTimer), { once: true });
  }

  if (page === "library") {
    const input = document.getElementById("folder-input");
    const choose = document.getElementById("choose-folder");
    const emptyChoose = document.getElementById("empty-upload");
    const dialog = document.getElementById("upload-dialog");
    const cancel = document.getElementById("cancel-upload");
    const progress = document.getElementById("upload-progress");
    const percent = document.getElementById("upload-percent");
    const status = document.getElementById("upload-status");
    const courseLabel = document.getElementById("upload-course-name");
    let currentXhr = null;
    let uploadId = null;
    let cancelled = false;

    const openPicker = () => input.click();
    choose?.addEventListener("click", openPicker);
    emptyChoose?.addEventListener("click", openPicker);

    function updateProgress(value, text) {
      const rounded = Math.max(0, Math.min(100, Math.round(value)));
      progress.value = rounded;
      percent.textContent = `${rounded}%`;
      if (text) status.textContent = text;
    }

    function uploadOneFile(id, relativePath, file, completedBytes, totalBytes, index, count) {
      return new Promise((resolve, reject) => {
        const query = new URLSearchParams({ path: relativePath });
        const xhr = new XMLHttpRequest();
        currentXhr = xhr;
        xhr.open("PUT", `/api/uploads/${id}/files?${query.toString()}`);
        xhr.setRequestHeader("Content-Type", "application/octet-stream");
        xhr.upload.addEventListener("progress", event => {
          const loaded = event.lengthComputable ? event.loaded : 0;
          const totalLoaded = completedBytes + loaded;
          updateProgress(totalBytes ? (totalLoaded / totalBytes) * 100 : 100,
            `Uploading file ${index + 1} of ${count}`);
        });
        xhr.addEventListener("load", async () => {
          currentXhr = null;
          if (xhr.status >= 200 && xhr.status < 300) {
            resolve();
            return;
          }
          let message = `Upload failed (${xhr.status})`;
          try { message = JSON.parse(xhr.responseText).detail || message; } catch (_) {}
          reject(new Error(message));
        });
        xhr.addEventListener("error", () => reject(new Error("The connection was interrupted.")));
        xhr.addEventListener("abort", () => reject(new Error("Upload cancelled.")));
        xhr.send(file);
      });
    }

    async function cancelSession() {
      cancelled = true;
      currentXhr?.abort();
      if (uploadId) {
        await fetch(`/api/uploads/${uploadId}`, { method: "DELETE" }).catch(() => {});
      }
      uploadId = null;
      if (dialog.open) dialog.close();
      input.value = "";
    }
    cancel?.addEventListener("click", cancelSession);

    input?.addEventListener("change", async () => {
      const files = Array.from(input.files || []);
      if (!files.length) return;
      const firstParts = files[0].webkitRelativePath.split("/");
      const courseName = firstParts[0];
      if (!courseName || files.some(file => file.webkitRelativePath.split("/")[0] !== courseName)) {
        showToast("Choose one course folder at a time.", true);
        input.value = "";
        return;
      }
      const entries = files.map(file => ({
        file,
        path: file.webkitRelativePath.split("/").slice(1).join("/")
      }));
      if (entries.some(entry => !entry.path)) {
        showToast("The browser did not provide valid relative file paths.", true);
        input.value = "";
        return;
      }

      cancelled = false;
      courseLabel.textContent = courseName;
      updateProgress(0, "Preparing files…");
      dialog.showModal();
      const totalBytes = entries.reduce((sum, entry) => sum + entry.file.size, 0);
      let completedBytes = 0;

      try {
        const createResponse = await fetch("/api/uploads", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            course_name: courseName,
            files: entries.map(entry => ({ path: entry.path, size: entry.file.size }))
          })
        });
        if (!createResponse.ok) throw new Error(await responseError(createResponse));
        uploadId = (await createResponse.json()).upload_id;

        for (let index = 0; index < entries.length; index += 1) {
          if (cancelled) throw new Error("Upload cancelled.");
          const entry = entries[index];
          await uploadOneFile(uploadId, entry.path, entry.file, completedBytes, totalBytes, index, entries.length);
          completedBytes += entry.file.size;
          updateProgress(totalBytes ? (completedBytes / totalBytes) * 100 : 100);
        }

        updateProgress(100, "Adding lessons to your library…");
        const finishResponse = await fetch(`/api/uploads/${uploadId}/complete`, { method: "POST" });
        if (!finishResponse.ok) throw new Error(await responseError(finishResponse));
        const result = await finishResponse.json();
        uploadId = null;
        window.location.assign(`/courses/${result.course_id}`);
      } catch (error) {
        if (uploadId) {
          await fetch(`/api/uploads/${uploadId}`, { method: "DELETE" }).catch(() => {});
          uploadId = null;
        }
        if (!cancelled) {
          dialog.close();
          showToast(error.message || "Upload failed.", true);
        }
        input.value = "";
      }
    });
  }

  if (page === "course") {
    const deleteButton = document.getElementById("delete-course");
    deleteButton?.addEventListener("click", async () => {
      if (!window.confirm("Delete this course, all of its files, and its playback progress? This cannot be undone.")) return;
      deleteButton.disabled = true;
      deleteButton.textContent = "Deleting…";
      const response = await fetch(`/api/courses/${deleteButton.dataset.courseId}`, { method: "DELETE" });
      if (response.ok) {
        window.location.assign("/");
        return;
      }
      showToast(await responseError(response), true);
      deleteButton.disabled = false;
      deleteButton.textContent = "Delete course";
    });
  }

  document.querySelectorAll(".completion-toggle").forEach(button => {
    button.addEventListener("click", async () => {
      const currentlyCompleted = button.dataset.completed === "true";
      button.disabled = true;
      const response = await fetch(`/api/lessons/${button.dataset.lessonId}/completion`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ completed: !currentlyCompleted })
      });
      if (response.ok) {
        window.location.reload();
        return;
      }
      showToast(await responseError(response), true);
      button.disabled = false;
    });
  });

  if (page === "watch") {
    const video = document.getElementById("course-video");
    const badge = document.getElementById("completion-badge");
    const fullscreenButton = document.getElementById("fullscreen-button");
    const playerStatus = document.getElementById("player-status");
    if (!video) return;
    const lessonId = video.dataset.lessonId;
    const resumeAt = Number(video.dataset.resumePosition || 0);
    let lastSent = -1;
    let saveInFlight = false;

    video.addEventListener("loadedmetadata", () => {
      fullscreenButton.disabled = false;
      playerStatus.hidden = true;
      if (Number.isFinite(resumeAt) && resumeAt > 0 && resumeAt < video.duration) {
        video.currentTime = resumeAt;
      }
    }, { once: true });

    video.addEventListener("waiting", () => {
      if (!video.paused) {
        playerStatus.textContent = "Loading video…";
        playerStatus.hidden = false;
      }
    });
    video.addEventListener("playing", () => { playerStatus.hidden = true; });
    video.addEventListener("error", () => {
      playerStatus.textContent = "This video could not be played. Its internal codec may not be supported by this device.";
      playerStatus.classList.add("is-error");
      playerStatus.hidden = false;
    });

    fullscreenButton.addEventListener("click", async () => {
      try {
        if (typeof video.webkitEnterFullscreen === "function") {
          video.webkitEnterFullscreen();
        } else if (typeof video.requestFullscreen === "function") {
          await video.requestFullscreen();
        } else if (typeof video.closest(".video-frame")?.requestFullscreen === "function") {
          await video.closest(".video-frame").requestFullscreen();
        } else {
          throw new Error("Fullscreen is not available in this browser.");
        }
      } catch (error) {
        showToast(error.message || "Could not enter full screen.", true);
      }
    });

    async function saveProgress(force = false) {
      const position = video.currentTime;
      const duration = video.duration;
      if (!Number.isFinite(position) || !Number.isFinite(duration) || duration <= 0) return;
      if (!force && (saveInFlight || Math.abs(position - lastSent) < 4)) return;
      saveInFlight = true;
      try {
        const response = await fetch(`/api/lessons/${lessonId}/progress`, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ position, duration }),
          keepalive: force
        });
        if (response.ok) {
          const result = await response.json();
          lastSent = position;
          if (result.completed) {
            badge.textContent = "✓ Completed · Unmark";
            badge.classList.add("is-complete");
            badge.dataset.completed = "true";
            badge.title = "Mark this lesson incomplete";
          }
        }
      } finally {
        saveInFlight = false;
      }
    }

    const timer = window.setInterval(() => {
      if (!video.paused && !video.ended) saveProgress();
    }, 5000);
    video.addEventListener("pause", () => saveProgress(true));
    video.addEventListener("seeked", () => saveProgress(true));
    video.addEventListener("ended", () => saveProgress(true));
    window.addEventListener("pagehide", () => saveProgress(true));
    window.addEventListener("beforeunload", () => window.clearInterval(timer));
  }
})();
