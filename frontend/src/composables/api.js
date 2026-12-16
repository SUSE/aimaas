import { alertStore } from "../composables/alert";
import { randomUUID } from "../utils";

// random ID of the OIDC login this tab started, see consumeOidcRedirect
const OIDC_PENDING_KEY = "aimaasOidcPending";
const LOGOUT_TIMEOUT_MS = 10000;
// page to return to after the IdP logout, which always comes back to the frontend root
const LOGOUT_RETURN_KEY = "aimaasLogoutReturn";

class API {
  constructor() {
    this.base = "/api";
    this.storageprefix = "aimaas";
    this.alerts = alertStore;
  }

  set token(val) {
    if (val) {
      window.localStorage.setItem(this.storageprefix + "Token", val);
    } else {
      window.localStorage.removeItem(this.storageprefix + "Token");
    }
  }

  get token() {
    return window.localStorage.getItem(this.storageprefix + "Token");
  }

  set loggedIn(val) {
    if (val) {
      window.localStorage.setItem(this.storageprefix + "User", val);
    } else {
      window.localStorage.removeItem(this.storageprefix + "User");
    }
  }

  get loggedIn() {
    return window.localStorage.getItem(this.storageprefix + "User");
  }

  set expires(val) {
    if (!(val instanceof Date)) {
      val = new Date(val);
    }
    if (val) {
      window.localStorage.setItem(this.storageprefix + "Expires", val);
    } else {
      window.localStorage.removeItem(this.storageprefix + "Expires");
    }
  }

  get expires() {
    let val = window.localStorage.getItem(this.storageprefix + "Expires");
    if (!(val instanceof Date)) {
      val = new Date(val);
    }
    return val;
  }

  async _error_to_alert(details) {
    const message = details?.message || "Failed to process request";
    if (this.alerts) {
      this.alerts.push("danger", message);
    }
    console.error(message);
  }

  async _is_response_ok(response) {
    if (response.ok && response.status < 400) {
      return null;
    }

    if (response.status === 401 && this.token) {
      // Token has expired or was revoked
      this._clearSession();
    }

    let detail;
    try {
      detail = await response.json();
    } catch (error) {
      if (error instanceof SyntaxError) {
        throw new Error(response.statusText);
      }
      throw error;
    }
    if (Array.isArray(detail.detail)) {
      throw new Error(
        detail.detail.map((d) => `${d.loc}: ${d.msg}`).join(", ")
      );
    } else if (typeof detail.detail === "string") {
      throw new Error(detail.detail);
    } else {
      console.error("Response indicates a problem", detail);
      throw new Error(
        "Failed to process request. See console for more details."
      );
    }
  }

  async _fetch({ url, headers, body, method, timeout_s = 10000 } = {}) {
    let allheaders = { "Content-Type": "application/json" };
    const token = this.token;
    if (token) {
      allheaders["Authorization"] = `Bearer ${token}`;
    }
    let encoded_body = null;
    allheaders = Object.assign(allheaders, headers || {});
    if (body instanceof FormData || typeof body === "string") {
      encoded_body = body;
    } else if (body) {
      encoded_body = JSON.stringify(body);
    }

    try {
      const controller = new AbortController();
      const timeout = setTimeout(() => controller.abort(), timeout_s);

      const response = await fetch(url, {
        method: method || "GET",
        body: encoded_body,
        headers: allheaders,
        signal: controller.signal,
      });

      clearTimeout(timeout);
      await this._is_response_ok(response);
      return await response.json();
    } catch (e) {
      if (e.name === "AbortError") {
        this._error_to_alert({ message: "Request timed out" });
        console.error("request timed out: %s", url);
      } else {
        this._error_to_alert(e);
      }
      return null;
    }
  }

  async getInfo() {
    return this._fetch({ url: `${this.base}/info` });
  }

  async getSchemas({ all = false, deletedOnly = false } = {}) {
    const params = new URLSearchParams();
    params.set("all", all);
    params.set("deleted_only", deletedOnly);
    return this._fetch({ url: `${this.base}/schema?${params.toString()}` });
  }

  async getSchema({ slugOrId } = {}) {
    return this._fetch({ url: `${this.base}/schema/${slugOrId}` });
  }

  async createSchema({ body } = {}) {
    const response = await this._fetch({
      url: `${this.base}/schema`,
      method: "POST",
      body: body,
    });
    if (response !== null) {
      this.alerts.push("success", `Schema created: ${body.name}`);
    }
    return response;
  }

  async updateSchema({ schemaSlug, body } = {}) {
    const response = await this._fetch({
      url: `${this.base}/schema/${schemaSlug}`,
      method: "PUT",
      body: body,
    });
    if (response !== null) {
      this.alerts.push("success", `Schema updated: ${schemaSlug}`);
    }
    return response;
  }

  async deleteSchema({ slugOrId } = {}) {
    const response = await this._fetch({
      url: `${this.base}/schema/${slugOrId}`,
      method: "DELETE",
    });
    if (response !== null) {
      this.alerts.push("success", `Schema deleted: ${response.name}`);
    }
    return response;
  }

  async getEntities({
    schemaSlug,
    page = 1,
    size = 10,
    all = false,
    deletedOnly = false,
    allFields = false,
    filters = {},
    orderBy = "name",
    ascending = true,
  } = {}) {
    const params = new URLSearchParams();
    params.set("page", page);
    params.set("size", size);
    params.set("all", all);
    params.set("all_fields", allFields);
    params.set("deletedOnly", deletedOnly);
    params.set("order_by", orderBy);
    params.set("ascending", ascending);
    for (const [filter, value] of Object.entries(filters)) {
      params.set(filter, value);
    }
    return this._fetch({
      url: `${this.base}/entity/${schemaSlug}?${params.toString()}`,
    });
  }

  async getEntity({ schemaSlug, entityIdOrSlug } = {}) {
    const params = new URLSearchParams();
    return this._fetch({
      url: `${this.base}/entity/${schemaSlug}/${entityIdOrSlug}?${params.toString()}`,
    });
  }

  async createEntity({ schemaSlug, body } = {}) {
    const response = await this._fetch({
      url: `${this.base}/entity/${schemaSlug}`,
      method: "POST",
      body: body,
    });
    if (response !== null) {
      this.alerts.push("success", `Entity created: ${body.name}`);
    }
    return response;
  }

  async updateEntity({ schemaSlug, entityIdOrSlug, body } = {}) {
    const response = await this._fetch({
      url: `${this.base}/entity/${schemaSlug}/${entityIdOrSlug}`,
      method: "PUT",
      body: body,
    });
    if (response !== null) {
      this.alerts.push("success", `Entity updated: ${entityIdOrSlug}`);
    }
    return response;
  }

  async deleteEntity({ schemaSlug, entityIdOrSlug } = {}) {
    const response = await this._fetch({
      url: `${this.base}/entity/${schemaSlug}/${entityIdOrSlug}`,
      method: "DELETE",
    });
    if (response !== null) {
      this.alerts.push("success", `Entity deleted: ${response.name}`);
    }
    return response;
  }

  async restoreEntity({ schemaSlug, entityIdOrSlug } = {}) {
    const response = await this._fetch({
      url: `${this.base}/entity/${schemaSlug}/${entityIdOrSlug}?restore=1`,
      method: "DELETE",
    });
    if (response !== null) {
      this.alerts.push("success", `Entity restored: ${response.name}`);
    }
    return response;
  }

  async getChangeRequests({
    page = 1,
    size = 10,
    schemaSlug,
    entityIdOrSlug,
  } = {}) {
    const params = new URLSearchParams();
    params.set("page", page);
    params.set("size", size);
    let url = `${this.base}/changes/schema/${schemaSlug}`;
    if (entityIdOrSlug) {
      url = `${this.base}/changes/entity/${schemaSlug}/${entityIdOrSlug}`;
    }
    return this._fetch({ url: `${url}?${params.toString()}` });
  }

  async getChangeRequestDetails({ objectType, changeId } = {}) {
    let url = `${this.base}/changes/detail/${objectType}/${changeId}`;
    return this._fetch({ url: url });
  }

  async getPendingChangeRequests({ page = 1, size = 50 } = {}) {
    const params = new URLSearchParams();
    params.set("page", page);
    params.set("size", size);
    let url = `${this.base}/changes/pending?${params.toString()}`;
    return this._fetch({ url: url });
  }

  async getCountOfPendingChangeRequests() {
    return this._fetch({ url: `${this.base}/changes/pending/count` });
  }

  async reviewChanges({ changeId, verdict, comment = null } = {}) {
    const response = await this._fetch({
      url: `${this.base}/changes/review/${changeId}`,
      method: "POST",
      body: {
        result: verdict,
        comment: comment || null,
      },
    });
    if (response) {
      this.alerts.push(
        "success",
        `Change request ${changeId} successfully reviewed.`
      );
    }
    return response;
  }

  async login({ username, password } = {}) {
    const url = `${this.base}/login`;
    const body = new URLSearchParams({
      username: username,
      password: password,
    });
    const response = await this._fetch({
      url: url,
      method: "POST",
      body: body.toString(),
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
    });
    if (response !== null) {
      this.loggedIn = response.username;
      this.token = response.access_token;
      this.expires = response.expiration_date;
      this.alerts.push("success", `Welcome back, ${response.username}.`);
    }
    return response;
  }

  loginWithOidc(loginUrl) {
    // only this tab, and only this attempt, may accept the result, see consumeOidcRedirect
    const attempt = randomUUID();
    window.sessionStorage.setItem(OIDC_PENDING_KEY, attempt);
    const query = new URLSearchParams({
      next: window.location.pathname + window.location.search,
      attempt: attempt,
    });
    window.location.assign(`${this.base}${loginUrl}?${query}`);
  }

  // The backend sends the browser back with the outcome of an OIDC login in the URL fragment
  consumeOidcRedirect() {
    const params = new URLSearchParams(window.location.hash.slice(1));
    if (!params.has("oidc_token") && !params.has("oidc_error")) {
      return;
    }
    // keep the token out of the address bar and browser history
    window.history.replaceState(
      window.history.state, "", window.location.pathname + window.location.search
    );
    const attempt = window.sessionStorage.getItem(OIDC_PENDING_KEY);
    if (!attempt) {
      // not started here, e.g. a crafted link trying to log us into someone else's account
      console.warn("Ignoring OIDC login result that this tab did not ask for");
      return;
    }
    window.sessionStorage.removeItem(OIDC_PENDING_KEY);
    if (params.has("oidc_error")) {
      this.alerts.push("danger", params.get("oidc_error"));
      return;
    }
    if (params.get("oidc_attempt") !== attempt) {
      // e.g. a login abandoned at the IdP, then a crafted link with someone else's token
      console.warn("Ignoring OIDC login result of another login attempt");
      return;
    }
    this.token = params.get("oidc_token");
    this.loggedIn = params.get("username");
    this.expires = params.get("expires");
    this.alerts.push("success", `Welcome, ${this.loggedIn}.`);
  }

  _clearSession() {
    this.token = null;
    this.loggedIn = null;
    this.expires = null;
  }

  async logout() {
    const token = this.token;
    this._clearSession();
    let logoutUrl = null;
    let revoked = !token;
    if (token) {
      try {
        // plain fetch: a 401 here just means the session is already gone
        const response = await fetch(`${this.base}/logout`, {
          method: "POST",
          headers: { Authorization: `Bearer ${token}` },
          signal: AbortSignal.timeout(LOGOUT_TIMEOUT_MS),
        });
        revoked = response.ok || response.status === 401;
        if (response.ok) {
          logoutUrl = (await response.json()).logout_url;
        }
      } catch (error) {
        console.error("Logout request failed", error);
      }
    }
    if (logoutUrl) {
      window.sessionStorage.setItem(
        LOGOUT_RETURN_KEY, window.location.pathname + window.location.search
      );
      window.location.assign(logoutUrl);
    } else if (revoked) {
      this.alerts.push("success", "You are logged out.");
    } else {
      this.alerts.push(
        "warning",
        "You are logged out in this browser, but the server could not confirm it. Your session " +
          "ends when it expires."
      );
    }
  }

  // Back from the IdP logout: show the page the user logged out on
  restoreAfterLogout() {
    const path = window.sessionStorage.getItem(LOGOUT_RETURN_KEY);
    window.sessionStorage.removeItem(LOGOUT_RETURN_KEY);
    // "//host" would be another origin, which replaceState refuses with an exception
    if (path?.startsWith("/") && !path.startsWith("//") && window.location.pathname === "/") {
      window.history.replaceState(window.history.state, "", path);
      this.alerts.push("success", "You are logged out.");
    }
  }

  async getUsers() {
    return await this._fetch({ url: `${this.base}/users` });
  }

  async getUserMemberships({ username }) {
    return await this._fetch({
      url: `${this.base}/users/${username}/memberships`,
    });
  }

  async activate_user({ username }) {
    const response = await this._fetch({
      url: `${this.base}/users/${username}`,
      method: "PATCH",
    });
    if (response !== null) {
      if (response) {
        this.alerts.push("success", `User activated: ${username}`);
      } else {
        this.alerts.push("success", `User already activated: ${username}`);
      }
    }
    return response;
  }

  async deactivate_user({ username }) {
    const response = await this._fetch({
      url: `${this.base}/users/${username}`,
      method: "DELETE",
    });
    if (response !== null) {
      if (response) {
        this.alerts.push("success", `User deactivated: ${username}`);
      } else {
        this.alerts.push("success", `User already deactivated: ${username}`);
      }
    }
    return response;
  }

  async getGroups() {
    return await this._fetch({ url: `${this.base}/groups` });
  }

  async getMembers({ groupId }) {
    return await this._fetch({ url: `${this.base}/groups/${groupId}/members` });
  }

  async createGroup({ body }) {
    
    const response = await this._fetch({
      url: `${this.base}/groups`,
      body: body,
      method: "POST",
    });
    if (response !== null) {
      this.alerts.push("success", `Created new group: ${response.name}`);
    }
    return response;
  }

  async updateGroup({ groupId, body }) {
    const response = await this._fetch({
      url: `${this.base}/groups/${groupId}`,
      body: body,
      method: "PUT",
    });
    if (response !== null) {
      this.alerts.push(
        "success",
        `Changes to group have been saved: ${body.name}`
      );
    }
    return response;
  }

  async deleteGroup({ groupId }) {
    const response = await this._fetch({
      url: `${this.base}/groups/${groupId}`,
      method: "DELETE",
    });
    if (response !== null) {
      this.alerts.push("success", "Group has been deleted");
    }
    return response;
  }

  async addMembers({ groupId, userIds }) {
    const response = await this._fetch({
      url: `${this.base}/groups/${groupId}/members`,
      body: userIds,
      method: "PATCH",
    });
    if (response !== null) {
      if (response) {
        this.alerts.push("success", "New members were added to group.");
      } else {
        this.alerts.push(
          "warning",
          "No new members added to group because requested users are already members."
        );
      }
    }
    return response;
  }

  async removeMembers({ groupId, userIds }) {
    const response = await this._fetch({
      url: `${this.base}/groups/${groupId}/members`,
      body: userIds,
      method: "DELETE",
    });
    if (response !== null) {
      if (response) {
        this.alerts.push("success", "Members were removed from group.");
      } else {
        this.alerts.push(
          "warning",
          "No members were removed from group because requested users were no members."
        );
      }
    }
    return response;
  }

  async getPermissions({
    recipientType = null,
    recipientId = null,
    objType = null,
    objId = null,
  }) {
    const params = new URLSearchParams();
    if (recipientId) {
      params.set("recipient_id", recipientId);
    }
    if (recipientType) {
      params.set("recipient_type", recipientType);
    }
    if (objType) {
      params.set("obj_type", objType);
    }
    if (objId) {
      params.set("obj_id", objId);
    }
    return await this._fetch({
      url: `${this.base}/permissions?${params.toString()}`,
    });
  }

  async grantPermission({
    recipientType,
    recipientName,
    objType,
    objId,
    permission,
  }) {
    const response = await this._fetch({
      url: `${this.base}/permissions`,
      method: "POST",
      body: {
        recipient_type: recipientType,
        recipient_name: recipientName,
        obj_type: objType,
        obj_id: objId,
        permission: permission,
      },
    });
    if (response) {
      this.alerts.push("success", "Permission granted.");
    } else {
      this.alerts.push("warning", "Granting of permission not possible.");
    }
  }

  async revokePermissions({ permissionIds }) {
    const response = this._fetch({
      url: `${this.base}/permissions`,
      body: permissionIds,
      method: "DELETE",
    });
    if (response != null) {
      this.alerts.push("success", "Selected permissions revoked.");
    } else {
      this.alerts.push("warning", "Not able to revoke selected permissions.");
    }
    return response;
  }
}

export const api = new API();
