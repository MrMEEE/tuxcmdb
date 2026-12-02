(function () {
  "use strict";

  // Delegated on document (not #live-root) so it keeps working after
  // live-updates.js swaps page content via innerHTML, which never executes
  // inline <script> tags from the swapped-in markup.

  function getCookie(name) {
    const cookies = document.cookie ? document.cookie.split("; ") : [];
    for (const cookie of cookies) {
      if (cookie.startsWith(name + "=")) {
        return decodeURIComponent(cookie.slice(name.length + 1));
      }
    }
    return null;
  }

  document.addEventListener("click", async function (event) {
    const button = event.target.closest("#discoverLdapAttributesBtn");
    if (!button) {
      return;
    }
    event.preventDefault();
    const form = button.closest("form");
    if (!form) {
      return;
    }

    const statusEl = document.getElementById("ldapAttributeDiscoveryStatus");
    const datalist = document.getElementById("ldapAttributeOptions");
    const sourceIdField = form.querySelector("[name='ldap_source_id']");

    const payload = {
      ldap_source_id: sourceIdField && sourceIdField.value ? sourceIdField.value : null,
      ldap_hostname: (form.querySelector("[name='ldap_hostname']") || {}).value || null,
      ldap_port: (form.querySelector("[name='ldap_port']") || {}).value || null,
      ldap_protocol: (form.querySelector("[name='ldap_protocol']") || {}).value || null,
      ldap_verify_certs: !!(form.querySelector("[name='ldap_verify_certs']") || {}).checked,
      ldap_bind_dn: (form.querySelector("[name='ldap_bind_dn']") || {}).value || null,
      ldap_bind_password: (form.querySelector("[name='ldap_bind_password']") || {}).value || null,
      ldap_base_dn: (form.querySelector("[name='ldap_base_dn']") || {}).value || null,
      ldap_filter: (form.querySelector("[name='ldap_filter']") || {}).value || null,
    };

    button.disabled = true;
    if (statusEl) {
      statusEl.hidden = false;
      statusEl.textContent = "Discovering attributes...";
      statusEl.className = "form-text text-muted";
    }

    try {
      const csrfToken = getCookie("csrftoken");
      const response = await fetch("/external-datasources/ldap-attributes/", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Requested-With": "XMLHttpRequest",
          ...(csrfToken ? { "X-CSRFToken": csrfToken } : {}),
        },
        credentials: "same-origin",
        body: JSON.stringify(payload),
      });
      const data = await response.json();
      if (!response.ok) {
        throw new Error(data.error || "Discovery failed");
      }
      const found = data.attributes || [];
      if (datalist) {
        datalist.innerHTML = "";
        found.forEach(function (name) {
          const opt = document.createElement("option");
          opt.value = name;
          datalist.appendChild(opt);
        });
      }
      if (statusEl) {
        statusEl.textContent = found.length
          ? "Found " + found.length + " attribute(s): " + found.join(", ")
          : "No attributes found.";
        statusEl.className = "form-text text-muted";
      }
    } catch (err) {
      if (statusEl) {
        statusEl.hidden = false;
        statusEl.textContent = err.message || "Discovery failed";
        statusEl.className = "form-text text-danger";
      }
    } finally {
      button.disabled = false;
    }
  });
})();
