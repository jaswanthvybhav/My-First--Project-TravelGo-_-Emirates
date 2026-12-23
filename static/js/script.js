/**
 * TravelGo — Frontend Interaction & API Controller
 */
const TravelGo = (() => {
  const formatINR = (val) => {
    const num = Number(val || 0);
    return "₹" + num.toLocaleString("en-IN", { maximumFractionDigits: num % 1 === 0 ? 0 : 2 });
  };

  const escapeHtml = (str) =>
    String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");

  const modeLabel = (t) =>
    ({ flight: "Flight", train: "Train", bus: "Bus", hotel: "Hotel Stay" }[t] || t);

  const eventLabel = (ev) =>
    ({
      BOOKING_CONFIRMED: { text: "Confirmed", cls: "pill-emerald" },
      BOOKING_CANCELLED: { text: "Cancelled", cls: "pill-danger" },
      ACCOUNT_REGISTERED: { text: "Welcome", cls: "pill-teal" },
      TEST_ALERT: { text: "Test Alert", cls: "pill-amber" },
    }[ev] || { text: ev, cls: "pill-teal" });

  async function api(url, options = {}) {
    const opts = {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      credentials: "same-origin",
      ...options,
    };
    const res = await fetch(url, opts);
    let data = {};
    try {
      data = await res.json();
    } catch (_) {
      data = { ok: false, error: `Unexpected server response (${res.status}).` };
    }
    if (!res.ok) {
      const err = new Error(data.error || `Request failed (${res.status})`);
      err.status = res.status;
      err.data = data;
      throw err;
    }
    return data;
  }

  function toast(message, type = "info", duration = 3800) {
    let stack = document.getElementById("toast-stack");
    if (!stack) {
      stack = document.createElement("div");
      stack.id = "toast-stack";
      stack.className = "toast-stack";
      document.body.appendChild(stack);
    }
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.innerHTML = `<span>${escapeHtml(message)}</span>`;
    stack.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transform = "translateY(8px)";
      setTimeout(() => el.remove(), 220);
    }, duration);
  }

  async function refreshNotificationsBadge() {
    const badge = document.getElementById("notif-badge");
    if (!badge) return;
    try {
      const data = await api("/api/notifications");
      const count = data.count || 0;
      badge.textContent = count > 9 ? "9+" : String(count);
      badge.classList.toggle("hidden", count === 0);
    } catch (_) {
      badge.classList.add("hidden");
    }
  }

  async function openNotifDrawer() {
    const drawer = document.getElementById("notif-drawer");
    const backdrop = document.getElementById("drawer-backdrop");
    const body = document.getElementById("drawer-body");
    if (!drawer || !body) return;
    drawer.classList.add("open");
    backdrop.classList.add("open");
    body.innerHTML = `<div class="skeleton" style="height:90px;margin-bottom:12px;"></div><div class="skeleton" style="height:90px;"></div>`;

    try {
      const data = await api("/api/notifications");
      if (!data.notifications.length) {
        body.innerHTML = `<div class="empty-state" style="padding:32px 18px;"><h3>No alerts yet</h3><p>Booking confirmations and cancellation updates published via SNS will appear here.</p></div>`;
        return;
      }
      body.innerHTML = data.notifications
        .map((n) => {
          const ev = eventLabel(n.event_type);
          const time = n.created_at ? new Date(n.created_at).toLocaleString("en-IN", { dateStyle: "medium", timeStyle: "short" }) : "";
          return `
            <article class="notif-item">
              <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
                <span class="pill ${ev.cls}">${escapeHtml(ev.text)}</span>
                <span style="font-size:0.72rem;color:var(--text-muted);">${escapeHtml(n.delivery_status)}</span>
              </div>
              <h4>${escapeHtml(n.subject)}</h4>
              <p>${escapeHtml(n.message)}</p>
              <div style="margin-top:8px;font-size:0.72rem;color:var(--text-muted);display:flex;justify-content:space-between;gap:6px;">
                <span>${escapeHtml(n.channel)}</span>
                <span>${escapeHtml(time)}</span>
              </div>
            </article>`;
        })
        .join("");
    } catch (err) {
      if (err.status === 401) {
        body.innerHTML = `<div class="empty-state" style="padding:32px 18px;"><h3>Sign in for live alerts</h3><p>Create an account or sign in to view real-time SNS booking and cancellation emails.</p><a href="/auth" class="btn btn-primary btn-sm" style="margin-top:12px;">Sign in</a></div>`;
      } else {
        body.innerHTML = `<div class="alert-banner error">${escapeHtml(err.message)}</div>`;
      }
    }
  }

  function closeNotifDrawer() {
    document.getElementById("notif-drawer")?.classList.remove("open");
    document.getElementById("drawer-backdrop")?.classList.remove("open");
  }

  function openModal(id) {
    document.getElementById(id)?.classList.add("open");
  }

  function closeModal(id) {
    document.getElementById(id)?.classList.remove("open");
  }

  async function logout() {
    try {
      await api("/api/auth/logout", { method: "POST" });
      toast("Signed out safely.", "success");
      setTimeout(() => (window.location.href = "/"), 350);
    } catch (err) {
      toast(err.message, "error");
    }
  }

  function initGlobal() {
    // Mobile nav toggle
    const mobileBtn = document.getElementById("mobile-menu-btn");
    const navLinks = document.getElementById("nav-links");
    mobileBtn?.addEventListener("click", () => navLinks?.classList.toggle("open"));

    // Notification drawer triggers
    document.getElementById("open-notif-btn")?.addEventListener("click", openNotifDrawer);
    document.getElementById("close-notif-btn")?.addEventListener("click", closeNotifDrawer);
    document.getElementById("drawer-backdrop")?.addEventListener("click", closeNotifDrawer);

    // Logout button
    document.getElementById("logout-btn")?.addEventListener("click", (e) => {
      e.preventDefault();
      logout();
    });

    // Modal backdrop close
    document.querySelectorAll(".modal-backdrop").forEach((backdrop) => {
      backdrop.addEventListener("click", (e) => {
        if (e.target === backdrop) backdrop.classList.remove("open");
      });
    });

    // Refresh notification count for signed-in users
    if (document.body.dataset.authenticated === "1") {
      refreshNotificationsBadge();
    }

    // Close modals with Escape
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        document.querySelectorAll(".modal-backdrop.open").forEach((m) => m.classList.remove("open"));
        closeNotifDrawer();
      }
    });
  }

  document.addEventListener("DOMContentLoaded", initGlobal);

  return {
    api,
    toast,
    formatINR,
    escapeHtml,
    modeLabel,
    eventLabel,
    openNotifDrawer,
    closeNotifDrawer,
    refreshNotificationsBadge,
    openModal,
    closeModal,
  };
})();
