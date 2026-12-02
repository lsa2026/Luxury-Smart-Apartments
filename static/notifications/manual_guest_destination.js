"use strict";
document.querySelectorAll("[data-manual-destination-form]").forEach((form) => {
  const channel = form.elements.namedItem("channel");
  if (!channel) return;
  const refresh = () => {
    ["recipient_phone_country", "recipient_phone", "recipient_email"].forEach((name) => {
      const field = form.elements.namedItem(name);
      if (!field) return;
      const active = name === "recipient_email" ? channel.value === "email" : channel.value === "whatsapp";
      field.disabled = !active;
      field.required = active && name === "recipient_email";
      const wrapper = field.closest("p");
      if (wrapper) wrapper.hidden = !active;
    });
  };
  channel.addEventListener("change", refresh);
  refresh();
});
