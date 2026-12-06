/* 멍뭉 플러스: subscription state, this month's points against the cap, free trial start and cancel.
   Payment (PG) is not connected yet, so the plan can only be started as a free trial. */
(function () {
    "use strict";

    const api = window.HelloPuppyAPI;
    const statusBox = document.getElementById("plusStatus");
    const meter = document.getElementById("plusMeterFill");
    const pointsText = document.getElementById("plusPointsText");

    const p = (value) => `${Number(value || 0).toLocaleString("ko-KR")}P`;
    const day = (iso) => {
        const date = new Date(iso);
        return `${date.getFullYear()}년 ${date.getMonth() + 1}월 ${date.getDate()}일`;
    };

    function el(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined) node.textContent = text;
        return node;
    }

    function render(state) {
        const points = state.points;
        meter.style.width = `${Math.min(100, (points.earned_this_month / Math.max(points.monthly_cap, 1)) * 100)}%`;
        pointsText.textContent = `${p(points.earned_this_month)} / ${p(points.monthly_cap)} 적립, 이번 달 ${p(points.remaining)} 더 받을 수 있어요.`
            + (state.plan === "plus" ? " (1.5배 적용 중)" : "");

        const children = [];
        if (state.plan === "plus") {
            children.push(el("p", "plus-state is-on", state.status === "trial" ? "🎉 멍뭉 플러스 무료 체험 중" : "🎉 멍뭉 플러스 이용 중"));
            children.push(el("p", "muted", `${day(state.expires_at)}까지 혜택이 적용돼요.`));
            const cancel = el("button", "health-secondary-btn plus-cancel", "구독 해지");
            cancel.type = "button";
            cancel.addEventListener("click", async () => {
                if (!window.confirm("멍뭉 플러스를 해지할까요? 해지하면 바로 무료 회원으로 바뀌어요.")) return;
                cancel.disabled = true;
                try { render(await api.request("/api/subscription/cancel", { method: "POST" })); }
                catch (error) { window.alert(error.message); cancel.disabled = false; }
            });
            children.push(cancel);
        } else {
            children.push(el("p", "plus-state", "지금은 무료 회원이에요"));
            if (state.trial_available) {
                const start = el("button", "btn plus-start", `${state.trial_days}일 무료 체험 시작`);
                start.type = "button";
                start.addEventListener("click", async () => {
                    start.disabled = true;
                    try { render(await api.request("/api/subscription/trial", { method: "POST" })); }
                    catch (error) { window.alert(error.message); start.disabled = false; }
                });
                children.push(start);
                children.push(el("p", "muted plus-note", "체험이 끝나도 자동으로 결제되지 않아요."));
            } else {
                children.push(el("p", "muted", "무료 체험은 이미 사용했어요."));
            }
        }
        children.push(el("p", "muted plus-note", "결제 연동 준비 중이에요. 지금은 무료 체험으로만 시작할 수 있어요."));
        statusBox.replaceChildren(...children);
    }

    async function load() {
        if (!api?.isLoggedIn()) {
            statusBox.innerHTML = '<p>멍뭉 플러스는 <a href="account.html">로그인</a> 후 시작할 수 있어요.</p>';
            pointsText.textContent = "로그인하면 이번 달 적립 현황을 볼 수 있어요.";
            return;
        }
        try { render(await api.request("/api/subscription")); }
        catch (error) { statusBox.replaceChildren(el("p", "muted", error.message)); }
    }

    load();
}());
