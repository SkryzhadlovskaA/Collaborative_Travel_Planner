// Browser client. It only talks to localhost:8080 (Nginx). It never calls
// user-service:8000 etc. The JWT is stored in localStorage and sent as Bearer.

const KINDS = {
  destination: { label: "City", icon: "🗺️" },
  transport: { label: "Ride", icon: "🚆" },
  accommodation: { label: "Stay", icon: "🛏️" },
  activity: { label: "Plan", icon: "🎟️" },
};

const state = {
  token: localStorage.getItem("kompass_token") || "",
  user: JSON.parse(localStorage.getItem("kompass_user") || "null"),
  groups: [],
  group: null,
  proposals: [],
  votes: {},
  itinerary: [],
  messages: [],
  socket: null,
  chatLive: false,
};

const els = {
  login: document.getElementById("login-screen"),
  register: document.getElementById("register-screen"),
  app: document.getElementById("app-screen"),
  toast: document.getElementById("toast"),
  whoami: document.getElementById("whoami"),
  health: document.getElementById("health-pills"),
  groupList: document.getElementById("group-list"),
  groupName: document.getElementById("group-name"),
  groupMembers: document.getElementById("group-members"),
  boardKicker: document.getElementById("board-kicker"),
  inviteBox: document.getElementById("invite-box"),
  copyCode: document.getElementById("copy-code"),
  proposalList: document.getElementById("proposal-list"),
  itineraryList: document.getElementById("itinerary-list"),
  chatLog: document.getElementById("chat-log"),
  chatStatus: document.getElementById("chat-status"),
  chatBanner: document.getElementById("chat-banner"),
  proposalForm: document.getElementById("proposal-form"),
  chatForm: document.getElementById("chat-form"),
};

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function toast(message) {
  els.toast.hidden = false;
  els.toast.textContent = message;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => {
    els.toast.hidden = true;
  }, 3200);
}

function detailMessage(detail) {
  if (!detail) return "Request failed";
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) return detail.map((item) => item.msg || JSON.stringify(item)).join("; ");
  return "Request failed";
}

async function api(path, { method = "GET", body } = {}) {
  // Every API call goes through Nginx. 401 = token expired → back to login.
  const headers = { "Content-Type": "application/json" };
  if (state.token) headers.Authorization = `Bearer ${state.token}`;
  const response = await fetch(path, {
    method,
    headers,
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await response.json().catch(() => ({}));
  if (response.status === 401) {
    logout(false);
    throw new Error("Please sign in again");
  }
  if (!response.ok) throw new Error(detailMessage(data.detail));
  return data;
}

function setShown(el, shown) {
  el.hidden = !shown;
  el.toggleAttribute("inert", !shown);
  el.setAttribute("aria-hidden", shown ? "false" : "true");
}

function showScreen(name) {
  setShown(els.login, name === "login");
  setShown(els.register, name === "register");
  setShown(els.app, name === "app");
  if (name === "app" && state.user) {
    els.whoami.textContent = `${state.user.display_name} · ${state.user.email}`;
  }
  if (name !== "app") {
    const hash = name === "register" ? "#register" : "#login";
    if (location.hash !== hash) history.replaceState(null, "", hash);
  } else if (location.hash !== "#app") {
    history.replaceState(null, "", "#app");
  }
}

function syncAuthHash() {
  if (state.token && state.user) {
    showScreen("app");
    return;
  }
  showScreen(location.hash === "#register" ? "register" : "login");
}

function saveSession(token, user) {
  state.token = token;
  state.user = user;
  localStorage.setItem("kompass_token", token);
  localStorage.setItem("kompass_user", JSON.stringify(user));
  showScreen("app");
}

function logout(redirect = true) {
  state.token = "";
  state.user = null;
  state.group = null;
  state.groups = [];
  state.proposals = [];
  state.itinerary = [];
  state.messages = [];
  localStorage.removeItem("kompass_token");
  localStorage.removeItem("kompass_user");
  if (state.socket) {
    state.socket._manualClose = true;
    state.socket.close();
    state.socket = null;
  }
  if (redirect) showScreen("login");
}

function setBoardEnabled(enabled) {
  [...els.proposalForm.elements].forEach((el) => {
    el.disabled = !enabled;
  });
  [...els.chatForm.elements].forEach((el) => {
    el.disabled = !enabled;
  });
}

async function loadGroups() {
  state.groups = await api("/api/groups");
  if (!state.groups.length) {
    els.groupList.innerHTML = `<p class="muted">No trips yet. Start one above, or join with a code from a friend.</p>`;
    return;
  }
  els.groupList.innerHTML = state.groups
    .map((group) => {
      const active = state.group && state.group.id === group.id;
      const count = group.member_count ?? group.members?.length ?? 0;
      return `
      <button type="button" class="trip-ticket ${active ? "active" : ""}" data-id="${group.id}">
        <small>Group ticket · ${count} traveller${count === 1 ? "" : "s"}</small>
        <strong>${escapeHtml(group.name)}</strong>
      </button>`;
    })
    .join("");
}

async function openGroup(group) {
  state.group = group;
  await loadGroups();
  await loadBoard();
  connectChat();
}

async function loadBoard() {
  if (!state.group) {
    renderBoard();
    return;
  }
  const groupId = state.group.id;
  const [group, proposals, itinerary, messages] = await Promise.all([
    api(`/api/groups/${groupId}`),
    api(`/api/proposals?group_id=${groupId}`),
    api(`/api/itinerary?group_id=${groupId}`),
    api(`/api/messages?group_id=${groupId}`).catch(() => []),
  ]);
  state.group = group;
  state.proposals = proposals;
  state.itinerary = itinerary;
  state.messages = messages;
  const tallies = await Promise.all(
    proposals.map((proposal) => api(`/api/votes?proposal_id=${proposal.id}`).catch(() => null))
  );
  state.votes = {};
  proposals.forEach((proposal, index) => {
    if (tallies[index]) state.votes[proposal.id] = tallies[index];
  });
  renderBoard();
}

function renderBoard() {
  const group = state.group;
  setBoardEnabled(Boolean(group));
  if (!group) {
    els.boardKicker.textContent = "Shared board";
    els.groupName.textContent = "Your trip board";
    els.groupMembers.textContent =
      "Trips, ideas, the route, and chat all live here. Start or join a group on the left to fill them in.";
    els.inviteBox.hidden = true;
    els.proposalList.innerHTML = `
      <div class="empty-note"><span>Propose a city, a night train, a hostel, or a museum once a trip is open.</span></div>`;
    els.itineraryList.innerHTML = `<li class="muted">The route stays empty until the group accepts an idea.</li>`;
    els.chatLog.innerHTML = `<p class="chat-empty">Open a trip to talk in the group carriage.</p>`;
    return;
  }

  els.boardKicker.textContent = "Now boarding";
  els.groupName.textContent = group.name;
  els.groupMembers.textContent = (group.members || []).map((member) => member.display_name).join(" · ") || "Travellers";
  els.inviteBox.hidden = false;
  els.copyCode.textContent = group.invite_code;

  els.proposalList.innerHTML = state.proposals.length
    ? state.proposals
        .map((proposal) => {
          const meta = KINDS[proposal.kind] || { label: proposal.kind, icon: "✈️" };
          const tally = state.votes[proposal.id] || { yes: 0, no: 0, my_vote: null };
          const accepted = proposal.status === "accepted";
          return `
        <article class="card">
          <span class="badge">${meta.icon} ${escapeHtml(meta.label)}</span>
          <h3>${escapeHtml(proposal.title)}</h3>
          <p class="muted">${escapeHtml(proposal.description || "No extra detail")} · ${escapeHtml(proposal.author_name)}</p>
          <div class="votes">
            <button type="button" data-vote="yes" data-id="${proposal.id}" class="${tally.my_vote === "yes" ? "chosen" : ""}" ${accepted ? "disabled" : ""}>Yes ${tally.yes}</button>
            <button type="button" data-vote="no" data-id="${proposal.id}" class="${tally.my_vote === "no" ? "chosen" : ""}" ${accepted ? "disabled" : ""}>No ${tally.no}</button>
            ${accepted ? "<span class='muted'>Packed on the route</span>" : `<button type="button" data-add="${proposal.id}">Add to route</button>`}
          </div>
        </article>`;
        })
        .join("")
    : `<div class="empty-note"><span>No ideas yet. Suggest a destination or a ride for ${escapeHtml(group.name)}.</span></div>`;

  els.itineraryList.innerHTML = state.itinerary.length
    ? state.itinerary
        .map((item) => {
          const meta = KINDS[item.kind] || { label: item.kind, icon: "📍" };
          return `<li><strong>${meta.icon} ${escapeHtml(item.title)}</strong><div class="muted">${escapeHtml(meta.label)}${item.description ? " · " + escapeHtml(item.description) : ""}</div></li>`;
        })
        .join("")
    : `<li class="muted">Nothing packed yet. Vote yes, or add an idea to the route.</li>`;

  els.chatLog.innerHTML = state.messages.length
    ? state.messages
        .map(
          (message) => `
      <div class="bubble">
        <strong>${escapeHtml(message.author_name)}</strong>
        <span>${escapeHtml(message.content)}</span>
      </div>`
        )
        .join("")
    : `<p class="chat-empty">Say hi to the group. This is the live carriage chat.</p>`;
  els.chatLog.scrollTop = els.chatLog.scrollHeight;
}

function connectChat() {
  // Live updates. If this fails, loadBoard() still runs on a timer (graceful degradation).
  if (state.socket) {
    state.socket._manualClose = true;
    state.socket.close();
    state.socket = null;
  }
  if (!state.group || !state.token) return;
  const groupId = state.group.id;
  const protocol = location.protocol === "https:" ? "wss" : "ws";
  const socket = new WebSocket(
    `${protocol}://${location.host}/ws?group_id=${groupId}&token=${encodeURIComponent(state.token)}`
  );
  state.socket = socket;
  socket.addEventListener("open", () => {
    state.chatLive = true;
    els.chatStatus.textContent = "live";
    els.chatStatus.className = "status live";
    els.chatBanner.hidden = true;
  });
  socket.addEventListener("close", () => {
    state.chatLive = false;
    els.chatStatus.textContent = "offline";
    els.chatStatus.className = "status down";
    els.chatBanner.hidden = false;
    if (socket._manualClose) return;
    setTimeout(() => {
      if (state.token && state.group?.id === groupId) connectChat();
    }, 4000);
  });
  socket.addEventListener("message", (event) => {
    const payload = JSON.parse(event.data);
    if (payload.type === "chat" && payload.message) {
      state.messages.push(payload.message);
      renderBoard();
    } else if (payload.type === "event") {
      // vote.completed / itinerary.updated arrived — reload the board
      loadBoard().catch((error) => toast(error.message));
    }
  });
}

async function checkHealth() {
  // Coloured pills: each /health/* is proxied to one microservice.
  const services = [
    ["user", "/health/user"],
    ["groups", "/health/groups"],
    ["itinerary", "/health/itinerary"],
    ["votes", "/health/votes"],
    ["chat", "/health/chat"],
  ];
  const results = await Promise.all(
    services.map(async ([name, path]) => {
      try {
        const response = await fetch(path);
        return [name, response.ok];
      } catch {
        return [name, false];
      }
    })
  );
  els.health.innerHTML = results
    .map(([name, ok]) => `<span class="pill ${ok ? "up" : "down"}">${name} ${ok ? "up" : "down"}</span>`)
    .join("");
  const chatUp = results.find(([name]) => name === "chat")?.[1];
  if (!chatUp) {
    els.chatStatus.textContent = "offline";
    els.chatStatus.className = "status down";
    els.chatBanner.hidden = false;
  }
}

window.addEventListener("hashchange", () => {
  if (state.token && state.user) {
    showScreen("app");
    return;
  }
  showScreen(location.hash === "#register" ? "register" : "login");
});

async function loginWith(email, password) {
  const data = await api("/api/auth/login", {
    method: "POST",
    body: { email, password },
  });
  saveSession(data.token, data.user);
  await loadGroups();
  if (state.groups[0]) await openGroup(state.groups[0]);
  else renderBoard();
}

document.getElementById("login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = new FormData(event.target);
  try {
    await loginWith(form.get("email"), form.get("password"));
  } catch (error) {
    toast(error.message);
  }
});

document.getElementById("register-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = new FormData(event.target);
  try {
    const data = await api("/api/auth/register", {
      method: "POST",
      body: {
        email: form.get("email"),
        password: form.get("password"),
        display_name: form.get("display_name"),
      },
    });
    saveSession(data.token, data.user);
    await loadGroups();
    renderBoard();
  } catch (error) {
    toast(error.message);
  }
});

document.getElementById("logout").addEventListener("click", () => logout());

document.getElementById("create-group-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = new FormData(event.target);
  try {
    const group = await api("/api/groups", { method: "POST", body: { name: form.get("name") } });
    event.target.reset();
    await openGroup(group);
  } catch (error) {
    toast(error.message);
  }
});

document.getElementById("join-group-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = new FormData(event.target);
  try {
    const group = await api("/api/groups/join", {
      method: "POST",
      body: { invite_code: form.get("invite_code") },
    });
    event.target.reset();
    await openGroup(group);
  } catch (error) {
    toast(error.message);
  }
});

els.groupList.addEventListener("click", async (event) => {
  const button = event.target.closest("[data-id]");
  if (!button) return;
  const group = state.groups.find((item) => item.id === button.dataset.id);
  if (group) await openGroup(group);
});

els.proposalForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!state.group) return;
  const form = new FormData(event.target);
  try {
    await api("/api/proposals", {
      method: "POST",
      body: {
        group_id: state.group.id,
        kind: form.get("kind"),
        title: form.get("title"),
        description: form.get("description") || "",
      },
    });
    event.target.reset();
    await loadBoard();
  } catch (error) {
    toast(error.message);
  }
});

els.proposalList.addEventListener("click", async (event) => {
  const voteButton = event.target.closest("[data-vote]");
  const addButton = event.target.closest("[data-add]");
  try {
    if (voteButton) {
      await api("/api/votes", {
        method: "POST",
        body: { proposal_id: voteButton.dataset.id, value: voteButton.dataset.vote },
      });
      setTimeout(() => loadBoard(), 400);
      await loadBoard();
    }
    if (addButton) {
      await api("/api/itinerary", {
        method: "POST",
        body: { group_id: state.group.id, proposal_id: addButton.dataset.add },
      });
      await loadBoard();
    }
  } catch (error) {
    toast(error.message);
  }
});

els.copyCode.addEventListener("click", async () => {
  if (!state.group) return;
  await navigator.clipboard.writeText(state.group.invite_code);
  toast("Invite code copied");
});

els.chatForm.addEventListener("submit", (event) => {
  event.preventDefault();
  const input = event.target.content;
  const content = input.value.trim();
  if (!content) return;
  if (!state.socket || state.socket.readyState !== WebSocket.OPEN) {
    toast("Chat is offline");
    return;
  }
  state.socket.send(JSON.stringify({ content }));
  input.value = "";
});

async function boot() {
  if (state.token && state.user) {
    showScreen("app");
    try {
      state.user = await api("/api/users/me");
      els.whoami.textContent = `${state.user.display_name} · ${state.user.email}`;
      await loadGroups();
      if (state.groups[0]) await openGroup(state.groups[0]);
      else renderBoard();
    } catch {
      logout();
    }
  } else {
    syncAuthHash();
    renderBoard();
  }
  checkHealth();
  setInterval(checkHealth, 5000);
  // Backup if WebSocket is down: refresh the board every 8 seconds
  setInterval(() => {
    if (state.group) loadBoard().catch(() => {});
  }, 8000);
}

boot();
