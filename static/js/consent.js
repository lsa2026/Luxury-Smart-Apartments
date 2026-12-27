"use strict";

(function initializeConsent() {
    const body = document.body;
    const consentEnabled = body.dataset.cookieConsentEnabled === "true";
    const consentModeEnabled = body.dataset.consentModeEnabled === "true";
    const googleEnabled = body.dataset.googleIntegrationsEnabled === "true";
    const version = Number(body.dataset.cookieConsentVersion || "1");
    const maxAge = Number(body.dataset.cookieConsentMaxAge || "15552000");
    const secure = body.dataset.cookieConsentSecure === "true";
    const cookieName = "lsa_cookie_consent";
    const providedDataVersion = 2;

    window.dataLayer = window.dataLayer || [];
    window.gtag = window.gtag || function gtag() {
        window.dataLayer.push(arguments);
    };

    const defaultConsent = {
        analytics_storage: body.dataset.consentDefaultAnalytics || "denied",
        ad_storage: body.dataset.consentDefaultAd || "denied",
        ad_user_data: body.dataset.consentDefaultAdUserData || "denied",
        ad_personalization: body.dataset.consentDefaultAdPersonalization || "denied",
        wait_for_update: 500,
    };
    if (consentModeEnabled) {
        window.gtag("consent", "default", defaultConsent);
    }

    function providedDataChoiceAt(choice) {
        // Version 1 recorded a distinct affirmative choice with the cookie's timestamp.
        const legacy = choice?.userProvidedDataVersion === 1 && choice.userProvidedData === true;
        if (!legacy && choice?.userProvidedDataVersion !== providedDataVersion) {
            return null;
        }
        const value = legacy ? choice.timestamp : choice.userProvidedDataAt;
        if (typeof value !== "string") {
            return null;
        }
        const stamp = Date.parse(value);
        return Number.isFinite(stamp) && new Date(stamp).toISOString() === value ? value : null;
    }

    function parseConsent() {
        const prefix = `${cookieName}=`;
        const part = document.cookie.split(";").map((item) => item.trim()).find(
            (item) => item.startsWith(prefix),
        );
        if (!part) {
            return null;
        }
        try {
            const parsed = JSON.parse(decodeURIComponent(part.slice(prefix.length)));
            if (
                parsed.version !== version
                || typeof parsed.analytics !== "boolean"
                || typeof parsed.marketing !== "boolean"
            ) {
                return null;
            }
            // Require a recorded, purpose-specific affirmative choice for identity sharing.
            parsed.userProvidedData = parsed.userProvidedData === true
                && parsed.analytics && parsed.marketing && providedDataChoiceAt(parsed) !== null;
            // Existing Google choices are not permission for the new Meta destination.
            parsed.metaMeasurement = parsed.metaMeasurement === true;
            // Existing choices are not permission for the new recording destination.
            parsed.clarityMeasurement = parsed.analytics === true && parsed.clarityMeasurement === true;
            return parsed;
        } catch {
            return null;
        }
    }

    function writeConsent(choice) {
        const prior = parseConsent();
        const timestamp = new Date().toISOString();
        const explicitProvidedDataChoice = typeof choice.userProvidedData === "boolean";
        const providedData = choice.analytics && choice.marketing
            && (explicitProvidedDataChoice ? choice.userProvidedData : prior?.userProvidedData === true);
        let providedDataAt = providedDataChoiceAt(prior);
        if ((explicitProvidedDataChoice || prior?.userProvidedData === true)
            && (!providedDataAt || prior.userProvidedData !== providedData)) {
            providedDataAt = timestamp;
        }
        const value = {
            version,
            analytics: Boolean(choice.analytics),
            marketing: Boolean(choice.marketing),
            userProvidedData: providedData,
            userProvidedDataVersion: providedDataVersion,
            userProvidedDataAt: providedDataAt,
            metaMeasurement: choice.marketing === true
                && (choice.metaMeasurement ?? prior?.metaMeasurement) === true,
            clarityMeasurement: choice.analytics === true
                && (choice.clarityMeasurement ?? prior?.clarityMeasurement) === true,
            timestamp,
        };
        const explicitClickChoice = typeof choice.whatsappClick === "boolean";
        if (explicitClickChoice || prior?.whatsappClickConsentVersion === 1) {
            const previouslyGranted = prior?.ad_storage === true && prior?.ad_user_data === true;
            const granted = value.analytics && value.marketing
                && (explicitClickChoice ? choice.whatsappClick : previouslyGranted);
            value.whatsappClickConsentVersion = 1;
            value.ad_storage = granted;
            value.ad_user_data = granted;
            value.whatsappClickConsentAt = previouslyGranted === granted && prior?.whatsappClickConsentAt
                ? prior.whatsappClickConsentAt : value.timestamp;
        }
        const attributes = [
            `${cookieName}=${encodeURIComponent(JSON.stringify(value))}`,
            "path=/",
            `max-age=${maxAge}`,
            "samesite=lax",
        ];
        if (secure) {
            attributes.push("secure");
        }
        document.cookie = attributes.join("; ");
        return value;
    }

    let tagManagerAttempts = 0;
    let tagManagerStarted = false;
    let gatewayFailed = false;
    let purchaseTrackerRequested = false;
    function loadTagManager() {
        window.LSAMeasurementPrivacy?.apply();
        const gtmEnabled = body.dataset.gtmEnabled === "true";
        if (
            !googleEnabled
            || !gtmEnabled
            || !/^GTM-[A-Z0-9]{4,}$/.test(body.dataset.gtmContainerId || "")
        ) {
            return false;
        }
        const id = body.dataset.gtmContainerId;
        if (!document.querySelector("script[data-lsa-google-script='gtm']")) {
            if (tagManagerAttempts >= 3) {
                return false;
            }
            tagManagerAttempts += 1;
            if (!tagManagerStarted) {
                window.dataLayer.push({"gtm.start": Date.now(), event: "gtm.js"});
                tagManagerStarted = true;
            }
            const script = document.createElement("script");
            script.async = true;
            script.dataset.lsaGoogleScript = "gtm";
            const useGateway = !gatewayFailed && !purchaseTrackerRequested
                && body.dataset.gtmGatewayEnabled === "true"
                && window.location?.hostname === "luxurysmartapartments.com";
            const url = useGateway ? "/0s68/" : "https://www.googletagmanager.com/gtm.js";
            script.src = `${url}?id=${encodeURIComponent(id)}`;
            if (useGateway) script.referrerPolicy = "no-referrer";
            script.onerror = () => {
                script.remove();
                if (useGateway) gatewayFailed = true;
                if (tagManagerAttempts < 3) {
                    window.setTimeout(() => {
                        const choice = parseConsent();
                        if (purchaseTrackerRequested || choice?.analytics || choice?.marketing) {
                            loadTagManager();
                        }
                    }, tagManagerAttempts * 2000);
                }
            };
            document.head.append(script);
        }
        return true;
    }

    function loadPurchaseTracker() {
        // A denied visitor reaches this path only after a verified purchase.
        purchaseTrackerRequested = true;
        return loadTagManager();
    }

    function loadGoogle(choice) {
        if (!googleEnabled) {
            return;
        }
        if (!choice.analytics && !choice.marketing) {
            return;
        }
        // The optimized container owns both Google destinations. Its bounded
        // retries keep the same dataLayer; never switch to a separate Google tag.
        loadTagManager();
    }

    function applyConsent(choice, emitUpdate) {
        if (consentModeEnabled) {
            window.gtag("consent", "update", {
                analytics_storage: choice.analytics ? "granted" : "denied",
                ad_storage: choice.marketing ? "granted" : "denied",
                ad_user_data: choice.marketing ? "granted" : "denied",
                ad_personalization: choice.marketing ? "granted" : "denied",
            });
        }
        loadGoogle(choice);
        if (emitUpdate) {
            document.dispatchEvent(new CustomEvent("lsa:consent-updated", {detail: choice}));
        }
    }

    const banner = document.querySelector("[data-consent-banner]");
    const dialog = document.querySelector("[data-consent-dialog]");
    const analyticsInput = dialog?.querySelector("[data-consent-analytics]");
    const marketingInput = dialog?.querySelector("[data-consent-marketing]");
    const clarityInput = dialog?.querySelector("[data-consent-clarity]");
    const whatsappClickInput = dialog?.querySelector("[data-consent-whatsapp-click]");
    const providedDataInput = dialog?.querySelector("[data-consent-upd]");
    let returnFocus = null;

    function isUserProvidedDataAllowed() {
        return googleEnabled && consentEnabled && parseConsent()?.userProvidedData === true;
    }

    function openSettings() {
        if (!(dialog instanceof HTMLDialogElement)) {
            return;
        }
        const current = parseConsent() || {analytics: false, marketing: false};
        analyticsInput.checked = current.analytics;
        marketingInput.checked = current.marketing;
        if (clarityInput) clarityInput.checked = current.clarityMeasurement === true;
        if (whatsappClickInput) {
            whatsappClickInput.checked = current.whatsappClickConsentVersion === 1
                && current.ad_storage === true && current.ad_user_data === true;
        }
        if (providedDataInput) providedDataInput.checked = current.userProvidedData === true;
        syncDependentChoices();
        returnFocus = document.activeElement;
        dialog.showModal();
        analyticsInput.focus();
    }

    function closeSettings() {
        if (dialog instanceof HTMLDialogElement && dialog.open) {
            dialog.close();
            returnFocus?.focus();
        }
    }

    function syncDependentChoices() {
        const enabled = analyticsInput.checked && marketingInput.checked;
        for (const input of [providedDataInput, whatsappClickInput]) {
            if (input) {
                input.disabled = !enabled;
                if (!enabled) input.checked = false;
            }
        }
    }

    analyticsInput?.addEventListener("change", syncDependentChoices);
    marketingInput?.addEventListener("change", syncDependentChoices);

    function choose(analytics, marketing, options = {}) {
        const choice = writeConsent({analytics, marketing, ...options});
        applyConsent(choice, true);
        if (banner) {
            banner.hidden = true;
        }
        closeSettings();
    }

    document.querySelectorAll("[data-consent-settings]").forEach((button) => {
        button.addEventListener("click", openSettings);
    });
    banner?.querySelector("[data-consent-accept]")?.addEventListener(
        "click",
        // The short notice doesn't disclose separate providers or identity sharing.
        () => choose(true, true),
    );
    const reject = () => choose(false, false, {userProvidedData: false});
    banner?.querySelector("[data-consent-reject]")?.addEventListener("click", reject);
    dialog?.querySelector("[data-consent-settings-reject]")?.addEventListener("click", reject);
    banner?.querySelector("[data-consent-customize]")?.addEventListener(
        "click",
        openSettings,
    );
    dialog?.querySelector("[data-consent-close]")?.addEventListener("click", closeSettings);
    dialog?.querySelector("[data-consent-save]")?.addEventListener(
        "click",
        () => choose(analyticsInput.checked, marketingInput.checked, {
            userProvidedData: providedDataInput?.checked,
            clarityMeasurement: clarityInput?.checked,
            metaMeasurement: marketingInput.checked,
            whatsappClick: whatsappClickInput?.checked,
        }),
    );
    dialog?.addEventListener("cancel", (event) => {
        event.preventDefault();
        closeSettings();
    });
    dialog?.addEventListener("keydown", (event) => {
        if (event.key !== "Tab") {
            return;
        }
        const controls = [...dialog.querySelectorAll("button,a[href],input:not([disabled])")];
        const first = controls[0];
        const last = controls[controls.length - 1];
        if (event.shiftKey && document.activeElement === first) {
            event.preventDefault();
            last.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
            event.preventDefault();
            first.focus();
        }
    });

    function firstBannerView() {
        // This session marker dismisses repeated notices without recording consent.
        try {
            const key = "lsa:privacy-banner-seen";
            if (window.sessionStorage.getItem(key)) {
                return false;
            }
            window.sessionStorage.setItem(key, "1");
        } catch {
            // If storage is unavailable, keep the privacy controls accessible.
        }
        return true;
    }

    const stored = parseConsent();
    if (stored) {
        applyConsent(stored, false);
    } else if (consentEnabled && banner && firstBannerView()) {
        banner.hidden = false;
    }
    window.LSAConsent = {
        applyConsent, loadPurchaseTracker, parseConsent, openSettings, isUserProvidedDataAllowed,
    };
}());
