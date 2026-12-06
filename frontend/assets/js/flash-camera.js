/* In-app camera for walk and feeding verification: the photo must be taken right now, inside the app, with the flash on.

   - Phones whose browser can turn the flash (torch) on (most Android phones in Chrome): the shutter only works once the
     flash is actually on.
   - Browsers that cannot control the flash at all (iPhone Safari/Chrome, most computers): the photo is still taken live
     in the app, without flash, and the screen says so.
   Gallery uploads are not offered on these pages. */
(function () {
    "use strict";

    const captured = {};  // activity -> File taken in the camera
    let stream = null;
    let overlay = null;

    function el(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined) node.textContent = text;
        return node;
    }

    function buildOverlay() {
        overlay = el("div", "flash-camera");
        overlay.setAttribute("role", "dialog");
        overlay.setAttribute("aria-modal", "true");
        overlay.setAttribute("aria-label", "인증 사진 촬영");
        overlay.hidden = true;
        const video = el("video", "flash-camera-video");
        video.setAttribute("playsinline", "");
        video.muted = true;
        const status = el("p", "flash-camera-status", "카메라를 켜는 중이에요…");
        status.setAttribute("role", "status");
        const bar = el("div", "flash-camera-bar");
        const cancel = el("button", "flash-camera-cancel", "취소");
        cancel.type = "button";
        const shutter = el("button", "flash-camera-shutter");
        shutter.type = "button";
        shutter.setAttribute("aria-label", "촬영");
        shutter.disabled = true;
        const retry = el("button", "flash-camera-retry", "플래시 다시 켜기");
        retry.type = "button";
        retry.hidden = true;
        bar.append(cancel, shutter, retry);
        overlay.append(video, status, bar);
        document.body.append(overlay);
        return { video, status, cancel, shutter, retry };
    }

    function stop() {
        if (stream) stream.getTracks().forEach((track) => track.stop());  // also turns the flash off
        stream = null;
        if (overlay) overlay.hidden = true;
        document.body.classList.remove("flash-camera-open");
    }

    const wait = (ms) => new Promise((resolve) => window.setTimeout(resolve, ms));

    // Some Android phones report the torch only a moment after the camera starts, so ask a few times.
    async function torchSupported(track) {
        for (let attempt = 0; attempt < 4; attempt += 1) {
            const caps = typeof track.getCapabilities === "function" ? track.getCapabilities() : {};
            if (caps && "torch" in caps) return Boolean(caps.torch);
            await wait(250);
        }
        return false;
    }

    async function turnTorchOn(track) {
        try {
            await track.applyConstraints({ advanced: [{ torch: true }] });
        } catch (_) {
            return false;
        }
        await wait(150);
        const settings = typeof track.getSettings === "function" ? track.getSettings() : {};
        return settings.torch === true;
    }

    async function open(activity, onCaptured) {
        if (!navigator.mediaDevices?.getUserMedia) {
            window.alert("이 브라우저에서는 카메라를 열 수 없어요. 휴대폰의 크롬이나 사파리로 접속해 주세요.");
            return;
        }
        const ui = overlay ? {
            video: overlay.querySelector("video"), status: overlay.querySelector(".flash-camera-status"),
            cancel: overlay.querySelector(".flash-camera-cancel"), shutter: overlay.querySelector(".flash-camera-shutter"),
            retry: overlay.querySelector(".flash-camera-retry"),
        } : buildOverlay();
        overlay.hidden = false;
        document.body.classList.add("flash-camera-open");
        ui.shutter.disabled = true;
        ui.retry.hidden = true;
        ui.status.textContent = "카메라를 켜는 중이에요…";
        ui.status.className = "flash-camera-status";

        try {
            stream = await navigator.mediaDevices.getUserMedia({
                video: { facingMode: { ideal: "environment" }, width: { ideal: 1920 }, height: { ideal: 1440 } }, audio: false,
            });
        } catch (error) {
            stop();
            window.alert(error?.name === "NotAllowedError"
                ? "카메라 권한이 꺼져 있어요. 브라우저 설정에서 이 사이트의 카메라를 허용해 주세요."
                : "카메라를 켜지 못했어요. 다른 앱이 카메라를 쓰고 있는지 확인해 주세요.");
            return;
        }
        ui.video.srcObject = stream;
        ui.video.play().catch(() => {});  // do not wait: some browsers resolve play() late or never
        const track = stream.getVideoTracks()[0];

        const tryTorch = async () => {
            ui.retry.hidden = true;
            ui.status.textContent = "플래시를 켜는 중이에요…";
            if (await turnTorchOn(track)) {
                ui.status.textContent = "⚡ 플래시가 켜졌어요. 촬영 버튼을 눌러 주세요.";
                ui.status.className = "flash-camera-status is-on";
                ui.shutter.disabled = false;
                overlay.dataset.flash = "on";
            } else {
                ui.status.textContent = "플래시를 켜지 못했어요. 플래시가 켜져야 촬영할 수 있어요.";
                ui.status.className = "flash-camera-status is-error";
                ui.shutter.disabled = true;
                ui.retry.hidden = false;
            }
        };

        if (await torchSupported(track)) {
            await tryTorch();
        } else {
            // iPhone and most computers: the browser has no flash control, so the live photo is taken without it
            ui.status.textContent = "이 기기는 웹에서 플래시를 켤 수 없어 플래시 없이 촬영해요. 밝은 곳에서 찍어 주세요.";
            ui.status.className = "flash-camera-status is-info";
            ui.shutter.disabled = false;
            overlay.dataset.flash = "unsupported";
        }

        ui.retry.onclick = tryTorch;
        ui.cancel.onclick = stop;
        ui.shutter.onclick = () => {
            const width = ui.video.videoWidth;
            const height = ui.video.videoHeight;
            if (!width || !height) return;
            const canvas = document.createElement("canvas");
            canvas.width = width;
            canvas.height = height;
            canvas.getContext("2d").drawImage(ui.video, 0, 0, width, height);
            const flash = overlay.dataset.flash;
            canvas.toBlob((blob) => {
                stop();
                if (!blob) return;
                const file = new File([blob], `${activity}-${Date.now()}.jpg`, { type: "image/jpeg", lastModified: Date.now() });
                captured[activity] = file;
                onCaptured?.(file, flash);
            }, "image/jpeg", 0.92);
        };
    }

    window.HelloPuppyCamera = {
        open,
        take: (activity) => captured[activity] || null,
        clear: (activity) => { delete captured[activity]; },
    };
    window.addEventListener("pagehide", stop);
}());
