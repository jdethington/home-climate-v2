// Show/hide password toggle (issue #60, Phase 2).
const passwordInput = document.getElementById("password");
const toggleBtn = document.getElementById("togglePassword");

if (passwordInput && toggleBtn) {
  toggleBtn.addEventListener("click", () => {
    const showing = passwordInput.type === "text";
    passwordInput.type = showing ? "password" : "text";
    toggleBtn.textContent = showing ? "Show" : "Hide";
    toggleBtn.setAttribute(
      "aria-label",
      showing ? "Show password" : "Hide password",
    );
    passwordInput.focus();
  });
}
