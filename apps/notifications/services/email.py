"""Provider-neutral, privacy-conscious email delivery."""

import logging
from dataclasses import dataclass, field
from decimal import Decimal
from smtplib import SMTPAuthenticationError, SMTPException, SMTPRecipientsRefused
from typing import Any, Protocol
from urllib.parse import quote, urljoin

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import BadHeaderError, EmailMultiAlternatives
from django.db import DatabaseError, transaction
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.utils.html import strip_tags

from apps.core.public_contacts import public_contact_email
from apps.core.templatetags.presentation import localized_money_text
from apps.notifications.email_design import COPY as DESIGN_COPY
from apps.notifications.models import EmailDelivery
from apps.reservations.references import booking_number
from apps.reservations.security import mask_email

logger = logging.getLogger(__name__)


class EmailProviderError(Exception):
    def __init__(self, code: str, *, permanent: bool = False) -> None:
        super().__init__(code)
        self.code = code
        self.permanent = permanent


@dataclass(frozen=True, slots=True)
class EmailMessageRequest:
    recipient: str
    subject: str
    template_name: str
    language: str
    context: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class EmailSendResult:
    sent: bool
    code: str
    provider_message_id: str | None = None


class EmailProvider(Protocol):
    name: str

    def send(self, request: EmailMessageRequest) -> EmailSendResult: ...


class DisabledEmailProvider:
    name = "disabled"

    def send(self, request: EmailMessageRequest) -> EmailSendResult:
        del request
        return EmailSendResult(sent=False, code="email_delivery_disabled")


class DjangoEmailProvider:
    name = "django"

    def send(self, request: EmailMessageRequest) -> EmailSendResult:
        try:
            message = build_guest_email(request)
            sent_count = message.send(fail_silently=False)
        except SMTPAuthenticationError as exc:
            raise EmailProviderError("email_authentication_failed", permanent=True) from exc
        except (BadHeaderError, SMTPRecipientsRefused, ValueError) as exc:
            raise EmailProviderError("invalid_email_message", permanent=True) from exc
        except (TimeoutError, OSError, SMTPException) as exc:
            raise EmailProviderError("email_provider_unavailable") from exc
        if sent_count != 1:
            raise EmailProviderError("email_not_accepted")
        return EmailSendResult(sent=True, code="sent")


def build_guest_email(request: EmailMessageRequest) -> EmailMultiAlternatives:
    """Render only; callers retain their own send/queue/idempotency semantics."""
    language = request.language if request.language in DESIGN_COPY else "ar"
    context = {**request.context, **_email_brand_context(language)}
    reservation_message = request.template_name in {
        "booking",
        "reservation",
        "modification",
        "invoice",
        "manual_guest_message",
    }
    context["support_email"] = public_contact_email(
        context["support_email"], reservations=reservation_message
    )
    reply_to = public_contact_email(settings.EMAIL_REPLY_TO, reservations=reservation_message)
    if request.template_name in {"invoice", "manual_guest_message"}:
        template_root = f"emails/shared/{request.template_name}"
        text_template = f"{template_root}.txt"
    else:
        template_root = f"emails/{language}/{request.template_name}"
        text_template = f"emails/{language}/message.txt"
    message = EmailMultiAlternatives(
        subject=request.subject,
        body=render_to_string(text_template, context),
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[request.recipient],
        reply_to=[reply_to] if reply_to else None,
    )
    message.attach_alternative(render_to_string(f"{template_root}.html", context), "text/html")
    return message


def _email_brand_context(language: str) -> dict[str, Any]:
    """Resolve public brand details at send time without storing them in queue rows."""
    language = language if language in {"ar", "en", "fr"} else "ar"
    site_setting = None
    try:
        from apps.core.branding import BRAND_NAME
        from apps.core.models import SiteSetting

        site_setting = SiteSetting.objects.order_by("pk").first()
    except DatabaseError:
        logger.warning("Email brand settings unavailable; using environment fallbacks")

    brand_name = BRAND_NAME
    contact_phone = settings.EMAIL_CONTACT_PHONE
    whatsapp_display = settings.WHATSAPP_CONTACT_NUMBER
    support_email = settings.SUPPORT_EMAIL
    tagline_defaults = {
        "ar": "إقامة ذكية بتفاصيل استثنائية",
        "en": "Smart stays, exceptional details",
        "fr": "Séjours intelligents, détails d’exception",
    }
    whatsapp_greetings = {
        "ar": "مرحبًا، أحتاج إلى مساعدة من فريق Luxury Smart Apartments.",
        "en": "Hello, I need help from the Luxury Smart Apartments team.",
        "fr": "Bonjour, j’ai besoin de l’aide de l’équipe Luxury Smart Apartments.",
    }
    tagline = tagline_defaults[language]
    office_hours = ""
    public_address = ""
    whatsapp_url = ""
    instagram_url = ""
    facebook_url = ""
    x_url = ""
    linkedin_url = ""
    if site_setting is not None:
        contact_phone = (
            site_setting.contact_phone or site_setting.whatsapp_display_number or contact_phone
        )
        whatsapp_display = (
            site_setting.whatsapp_display_number or site_setting.contact_phone or whatsapp_display
        )
        support_email = site_setting.contact_email or support_email
        tagline = getattr(site_setting, f"tagline_{language}") or tagline
        office_hours = getattr(site_setting, f"office_hours_{language}")
        public_address = getattr(site_setting, f"public_address_{language}")
        whatsapp_url = site_setting.whatsapp_url
        instagram_url = site_setting.instagram_url
        facebook_url = site_setting.facebook_url
        x_url = site_setting.x_url
        linkedin_url = site_setting.linkedin_url

    whatsapp_digits = "".join(character for character in whatsapp_display if character.isdigit())
    if whatsapp_digits.startswith("00"):
        whatsapp_digits = whatsapp_digits[2:]
    elif whatsapp_digits.startswith("0"):
        whatsapp_digits = f"{settings.WHATSAPP_DEFAULT_COUNTRY_CODE}{whatsapp_digits.lstrip('0')}"
    elif (
        whatsapp_digits
        and not whatsapp_digits.startswith(settings.WHATSAPP_DEFAULT_COUNTRY_CODE)
        and len(whatsapp_digits) <= 9
    ):
        whatsapp_digits = f"{settings.WHATSAPP_DEFAULT_COUNTRY_CODE}{whatsapp_digits}"
    if not whatsapp_url and whatsapp_digits:
        whatsapp_url = f"https://wa.me/{whatsapp_digits}?text={quote(whatsapp_greetings[language])}"

    site_url = f"{settings.SITE_BASE_URL.rstrip('/')}/"
    site_base_url = settings.SITE_BASE_URL.rstrip("/")
    # One approved horizontal PNG for email clients, never an SVG or account icon.
    logo_url = urljoin(site_url, "static/images/brand/luxury-living-lockup-light.png")
    return {
        "email_language": language,
        "email_direction": "rtl" if language == "ar" else "ltr",
        "email_alignment": "right" if language == "ar" else "left",
        "email_copy": DESIGN_COPY[language],
        "brand_name": brand_name,
        "tagline": tagline,
        "site_base_url": site_base_url,
        "site_url": site_url,
        "logo_url": logo_url,
        "contact_phone": contact_phone,
        "support_email": public_contact_email(support_email),
        "whatsapp_display": whatsapp_display,
        "whatsapp_url": whatsapp_url,
        "contact_url": f"{site_base_url}/contact/",
        "privacy_url": f"{site_base_url}/legal/privacy/",
        "terms_url": f"{site_base_url}/legal/terms/",
        "office_hours": office_hours,
        "public_address": public_address,
        "instagram_url": instagram_url,
        "facebook_url": facebook_url,
        "x_url": x_url,
        "linkedin_url": linkedin_url,
    }


SUBJECTS: dict[str, dict[str, str]] = {
    "contact_reply": {
        "ar": "رد على رسالتك",
        "en": "A reply to your message",
        "fr": "Réponse à votre message",
    },
    "contact_confirmation": {
        "ar": "استلمنا رسالتك",
        "en": "We received your message",
        "fr": "Nous avons reçu votre message",
    },
    "contact_admin_alert": {
        "ar": "رسالة تواصل جديدة",
        "en": "New contact message",
        "fr": "Nouveau message de contact",
    },
    "booking_intent_created": {
        "ar": "تم إنشاء طلب حجز مبدئي",
        "en": "Your booking request was created",
        "fr": "Votre demande de réservation a été créée",
    },
    "booking_quote_expired": {
        "ar": "انتهت صلاحية عرض السعر",
        "en": "Your quote has expired",
        "fr": "Votre devis a expiré",
    },
    "booking_price_changed": {
        "ar": "تغير سعر طلب الحجز",
        "en": "Your booking price changed",
        "fr": "Le prix de votre réservation a changé",
    },
    "booking_unavailable": {
        "ar": "الوحدة لم تعد متاحة",
        "en": "The property is no longer available",
        "fr": "Le logement n’est plus disponible",
    },
    "booking_ready_for_payment": {
        "ar": "طلبك جاهز لمرحلة الدفع مستقبلًا",
        "en": "Your request is ready for the future payment step",
        "fr": "Votre demande est prête pour la future étape de paiement",
    },
    "extension_received": {
        "ar": "استلمنا طلب التمديد",
        "en": "Extension request received",
        "fr": "Demande de prolongation reçue",
    },
    "date_change_received": {
        "ar": "استلمنا طلب تغيير التواريخ",
        "en": "Date change request received",
        "fr": "Demande de changement de dates reçue",
    },
    "guest_change_received": {
        "ar": "استلمنا طلب تغيير الضيوف",
        "en": "Guest change request received",
        "fr": "Demande de modification des voyageurs reçue",
    },
    "cancellation_received": {
        "ar": "استلمنا طلب الإلغاء",
        "en": "Cancellation request received",
        "fr": "Demande d’annulation reçue",
    },
    "modification_approved": {
        "ar": "قُبل الطلب إداريًا",
        "en": "Request approved by operations",
        "fr": "Demande approuvée par les opérations",
    },
    "modification_rejected": {
        "ar": "رُفض الطلب",
        "en": "Request declined",
        "fr": "Demande refusée",
    },
    "modification_price_changed": {
        "ar": "تغير فرق السعر",
        "en": "Modification price difference changed",
        "fr": "La différence de prix de la modification a changé",
    },
    "payment_succeeded": {
        "ar": "تم استلام الدفع",
        "en": "Payment received",
        "fr": "Paiement reçu",
    },
    "reservation_confirmed": {
        "ar": "تم تأكيد الحجز",
        "en": "Reservation confirmed",
        "fr": "Réservation confirmée",
    },
    "reservation_creation_failed": {
        "ar": "تعذر إنشاء الحجز",
        "en": "Reservation creation failed",
        "fr": "Échec de la création de la réservation",
    },
    "reservation_unknown": {
        "ar": "حالة الحجز قيد المراجعة",
        "en": "Reservation status under review",
        "fr": "Statut de la réservation en cours d’examen",
    },
    "reservation_cancelled": {
        "ar": "تم إلغاء الحجز",
        "en": "Reservation cancelled",
        "fr": "Réservation annulée",
    },
    "refund_submitted": {
        "ar": "تم إرسال استردادك إلى وسيلة الدفع",
        "en": "Your refund was sent to your payment method",
        "fr": "Votre remboursement a été envoyé vers votre moyen de paiement",
    },
    "cancellation_refund_admin_alert": {
        "ar": "إلغاء حجز وطلب استرداد جديد",
        "en": "Booking cancellation and refund request",
        "fr": "Annulation et demande de remboursement",
    },
    "modification_refund_admin_alert": {
        "ar": "تعديل حجز وطلب استرداد فرق السعر",
        "en": "Booking change and price-difference refund request",
        "fr": "Modification de réservation et remboursement de la différence",
    },
    "reservation_modified": {
        "ar": "تم تعديل الحجز",
        "en": "Reservation updated",
        "fr": "Réservation mise à jour",
    },
    "reservation_access_link": {
        "ar": "رابط آمن لإدارة حجزك",
        "en": "Secure link to manage your booking",
        "fr": "Lien sécurisé pour gérer votre réservation",
    },
    "account_verify_email": {
        "ar": "أكّد بريدك الإلكتروني",
        "en": "Confirm your email address",
        "fr": "Confirmez votre adresse e-mail",
    },
    "account_password_reset": {
        "ar": "إعادة تعيين كلمة المرور",
        "en": "Reset your password",
        "fr": "Réinitialiser votre mot de passe",
    },
    "account_welcome": {
        "ar": "أهلًا بك في عائلتنا",
        "en": "Welcome to our family",
        "fr": "Bienvenue dans notre famille",
    },
    "daily_operations_summary": {
        "ar": "ملخص العمليات اليومي",
        "en": "Daily operations summary",
        "fr": "Résumé quotidien des opérations",
    },
}

TEMPLATE_GROUPS = {
    "contact_reply": "contact",
    "contact_confirmation": "contact",
    "contact_admin_alert": "contact",
    "booking_intent_created": "booking",
    "booking_quote_expired": "booking",
    "booking_price_changed": "booking",
    "booking_unavailable": "booking",
    "booking_ready_for_payment": "booking",
    "extension_received": "modification",
    "date_change_received": "modification",
    "guest_change_received": "modification",
    "cancellation_received": "modification",
    "modification_approved": "modification",
    "modification_rejected": "modification",
    "modification_price_changed": "modification",
    "payment_succeeded": "reservation",
    "reservation_confirmed": "reservation",
    "reservation_creation_failed": "reservation",
    "reservation_unknown": "reservation",
    "reservation_cancelled": "reservation",
    "refund_submitted": "reservation",
    "cancellation_refund_admin_alert": "operations",
    "modification_refund_admin_alert": "operations",
    "reservation_modified": "modification",
    "reservation_access_link": "account",
    "daily_operations_summary": "operations",
    "account_verify_email": "account",
    "account_password_reset": "account",
    "account_welcome": "account",
}

MESSAGES: dict[str, dict[str, str]] = {
    "contact_reply": {
        "ar": "شكرًا لتواصلك معنا. إليك رد فريق Luxury Smart Apartments على رسالتك:",
        "en": "Thank you for contacting us. Here is the Luxury Smart Apartments team's reply:",
        "fr": (
            "Merci de nous avoir contactés. Voici la réponse de l’équipe Luxury Smart Apartments :"
        ),
    },
    "contact_confirmation": {
        "ar": "شكرًا لتواصلك معنا. استلم فريقنا رسالتك وسيراجعها.",
        "en": "Thank you for contacting us. Our team has received your message.",
        "fr": "Merci de nous avoir contactés. Notre équipe a bien reçu votre message.",
    },
    "contact_admin_alert": {
        "ar": "توجد رسالة جديدة في صندوق التواصل. افتح لوحة الإدارة لمراجعتها.",
        "en": "A new message is available in the contact inbox.",
        "fr": "Un nouveau message est disponible dans la boîte de réception des contacts.",
    },
    "booking_intent_created": {
        "ar": "تم إنشاء طلبك المبدئي. هذا ليس حجزًا مؤكدًا ولم تُنفذ عملية دفع.",
        "en": "Your preliminary request was created. It is not confirmed or paid.",
        "fr": "Votre demande préliminaire a été créée. Elle n’est ni confirmée ni payée.",
    },
    "booking_quote_expired": {
        "ar": "انتهت صلاحية عرض السعر. أعد التحقق للحصول على سعر وتوافر حديثين.",
        "en": "Your quote expired. Recheck for current price and availability.",
        "fr": "Votre devis a expiré. Vérifiez à nouveau le prix et les disponibilités.",
    },
    "booking_price_changed": {
        "ar": "تغير السعر أثناء إعادة التحقق، ونحتاج إلى موافقتك على العرض الجديد.",
        "en": "The price changed during revalidation and requires your approval.",
        "fr": "Le prix a changé lors de la vérification et nécessite votre approbation.",
    },
    "booking_unavailable": {
        "ar": "لم تعد الوحدة متاحة للفترة المحددة. لم يُنشأ أي حجز.",
        "en": "The property is no longer available for those dates. No reservation was made.",
        "fr": "Le logement n’est plus disponible à ces dates. Aucune réservation n’a été créée.",
    },
    "booking_ready_for_payment": {
        "ar": "الطلب جاهز تقنيًا لمرحلة الدفع عند تفعيلها مستقبلًا، لكنه غير مؤكد.",
        "en": "The request is ready for the future payment step but is not confirmed.",
        "fr": (
            "La demande est prête pour la future étape de paiement, mais elle n’est pas confirmée."
        ),
    },
    "extension_received": {
        "ar": "استلمنا طلب تمديد الإقامة وهو قيد المراجعة. لم يتغير الحجز بعد.",
        "en": "We received the extension request. The reservation is unchanged.",
        "fr": "Nous avons reçu la demande de prolongation. La réservation reste inchangée.",
    },
    "date_change_received": {
        "ar": "استلمنا طلب تغيير التواريخ. لم يتغير الحجز بعد.",
        "en": "We received the date-change request. The reservation is unchanged.",
        "fr": "Nous avons reçu la demande de changement de dates. La réservation reste inchangée.",
    },
    "guest_change_received": {
        "ar": "استلمنا طلب تغيير عدد الضيوف. لم يتغير الحجز بعد.",
        "en": "We received the guest-change request. The reservation is unchanged.",
        "fr": (
            "Nous avons reçu la demande de modification des voyageurs. "
            "La réservation reste inchangée."
        ),
    },
    "cancellation_received": {
        "ar": "استلمنا طلب الإلغاء، لكن الحجز لم يُلغ بعد ولم يُنفذ استرداد.",
        "en": "We received the cancellation request; no cancellation or refund occurred.",
        "fr": (
            "Nous avons reçu la demande d’annulation ; aucune annulation "
            "ni aucun remboursement n’a encore eu lieu."
        ),
    },
    "modification_approved": {
        "ar": "وافق فريق العمليات على الطلب محليًا. لا يعني ذلك اكتمال تعديل Hostaway.",
        "en": "Operations approved the local request; Hostaway is not yet changed.",
        "fr": (
            "Les opérations ont approuvé la demande locale ; Hostaway n’a pas encore été modifié."
        ),
    },
    "modification_rejected": {
        "ar": "تعذر قبول طلب التعديل. بقي الحجز دون تغيير.",
        "en": "The modification request was declined. The reservation is unchanged.",
        "fr": "La demande de modification a été refusée. La réservation reste inchangée.",
    },
    "modification_price_changed": {
        "ar": "تغير فرق السعر أثناء إعادة التحقق ويحتاج إلى مراجعة جديدة.",
        "en": "The price difference changed and requires another review.",
        "fr": "La différence de prix a changé et nécessite un nouvel examen.",
    },
    "payment_succeeded": {
        "ar": "تم تسجيل نجاح الدفع. لا يُستخدم هذا القالب إلا بعد إثبات نجاح الدفع.",
        "en": "Payment succeeded. This template is only used after verified payment.",
        "fr": "Le paiement a réussi. Ce modèle n’est utilisé qu’après vérification du paiement.",
    },
    "reservation_confirmed": {
        "ar": "تم تأكيد الحجز بعد استلام معرف حجز Hostaway.",
        "en": "The reservation was confirmed after receiving a Hostaway reservation ID.",
        "fr": "La réservation a été confirmée après réception de l’identifiant Hostaway.",
    },
    "reservation_creation_failed": {
        "ar": "تعذر إنشاء الحجز ويحتاج فريق العمليات إلى المراجعة.",
        "en": "Reservation creation failed and requires operations review.",
        "fr": "La création de la réservation a échoué et nécessite l’examen des opérations.",
    },
    "reservation_unknown": {
        "ar": "حالة الحجز غير مؤكدة حاليًا وتخضع للمراجعة. لا تعاود الإجراء.",
        "en": "Reservation status is uncertain and under review. Do not retry.",
        "fr": "Le statut de la réservation est incertain et en cours d’examen. Ne réessayez pas.",
    },
    "reservation_cancelled": {
        "ar": "تم إلغاء الحجز بعد التحقق من الحالة النهائية.",
        "en": "The reservation was cancelled after final-state verification.",
        "fr": "La réservation a été annulée après vérification de son état final.",
    },
    "refund_submitted": {
        "ar": (
            "أرسلنا طلب الاسترداد إلى وسيلة الدفع الأصلية. قد يستغرق ظهور المبلغ "
            "في كشف البطاقة وقتًا وفق جهة الإصدار."
        ),
        "en": (
            "We sent the refund to the original payment method. It may take time "
            "to appear, depending on the card issuer."
        ),
        "fr": (
            "Nous avons envoyé le remboursement vers le moyen de paiement d’origine. "
            "Son affichage dépend du délai de votre émetteur de carte."
        ),
    },
    "cancellation_refund_admin_alert": {
        "ar": (
            "ألغى ضيف حجزه قبل الوصول وتم قبول طلب استرداد المبلغ. راجع التفاصيل في مركز التشغيل."
        ),
        "en": (
            "A guest cancelled before check-in and the refund request was accepted. "
            "Review the details in Operations."
        ),
        "fr": "Un client a annulé avant son arrivée et la demande de remboursement a été acceptée.",
    },
    "modification_refund_admin_alert": {
        "ar": (
            "نتج عن تعديل الحجز طلب استرداد لفرق السعر. "
            "راجع المبلغ وحالة الاسترداد في مركز التشغيل."
        ),
        "en": (
            "A booking change created a price-difference refund request. "
            "Review the amount and refund status in Operations."
        ),
        "fr": (
            "Une modification de réservation a créé une demande de remboursement "
            "de la différence de prix. Consultez le montant et le statut dans les opérations."
        ),
    },
    "reservation_modified": {
        "ar": "تم تعديل الحجز بعد التحقق من الحالة النهائية.",
        "en": "The reservation was updated after final-state verification.",
        "fr": "La réservation a été mise à jour après vérification de son état final.",
    },
    "reservation_access_link": {
        "ar": "استخدم هذا الرابط الآمن لفتح تفاصيل حجزك وإدارتها. الرابط مؤقت ويُستخدم مرة واحدة.",
        "en": (
            "Use this secure link to open and manage your booking. It is temporary and works once."
        ),
        "fr": (
            "Utilisez ce lien sécurisé pour ouvrir et gérer votre réservation. "
            "Il est temporaire et utilisable une seule fois."
        ),
    },
    "account_verify_email": {
        "ar": "أدخل رمز التحقق أدناه لتأكيد بريدك وحماية حسابك.",
        "en": "Enter the verification code below to confirm your email and protect your account.",
        "fr": (
            "Saisissez le code de vérification ci-dessous pour confirmer votre adresse "
            "e-mail et protéger votre compte."
        ),
    },
    "account_password_reset": {
        "ar": "وصلنا طلب لإعادة تعيين كلمة مرور حسابك.",
        "en": "We received a request to reset the password for your account.",
        "fr": "Nous avons reçu une demande de réinitialisation du mot de passe de votre compte.",
    },
    "account_welcome": {
        "ar": "حسابك جاهز. تابع حجوزاتك وعدّل تواريخك من مكان واحد.",
        "en": "Your account is ready. Follow your bookings and change your dates in one place.",
        "fr": (
            "Votre compte est prêt. Suivez vos réservations et modifiez vos dates au même endroit."
        ),
    },
    "daily_operations_summary": {
        "ar": "يتوفر ملخص العمليات اليومي في لوحة الإدارة دون بيانات شخصية.",
        "en": "The PII-free daily operations summary is available in the admin dashboard.",
        "fr": "Le résumé quotidien sans données personnelles est disponible dans l’administration.",
    },
}


SUBJECTS["integration_attention"] = {
    "ar": "تنبيه: عملية مزامنة تحتاج إلى مراجعة",
    "en": "Integration needs attention",
    "fr": "Une synchronisation nécessite votre attention",
}
TEMPLATE_GROUPS["integration_attention"] = "attention"
MESSAGES["integration_attention"] = {
    "ar": (
        "تعثر تحديث أو توثيق محاسبي. راجع التنبيهات وسجل المزامنة في لوحة الإدارة. "
        "لا تُعد تنفيذ عملية دفع أو استرداد بسبب هذا التنبيه."
    ),
    "en": (
        "A refresh or accounting record needs attention. Review dashboard alerts and sync history. "
        "Do not repeat a payment or refund because of this alert."
    ),
    "fr": (
        "Une mise à jour ou une écriture comptable nécessite un examen. "
        "Consultez les alertes et l’historique. "
        "Ne répétez aucun paiement ni remboursement à cause de cette alerte."
    ),
}
SUBJECTS["website_message_delivery_unconfirmed"] = {
    "ar": "التسليم غير مؤكد",
    "en": "Message delivery unconfirmed",
    "fr": "Livraison du message non confirmée",
}
TEMPLATE_GROUPS["website_message_delivery_unconfirmed"] = "attention"
MESSAGES["website_message_delivery_unconfirmed"] = {
    "ar": "لم يتأكد تسليم الرسالة بعد التحقق. ابحث عن مرجع الرسالة في لوحة الإدارة.",
    "en": "Delivery is unconfirmed. Look up the message reference in the dashboard.",
    "fr": "Livraison non confirmée. Consultez la référence dans le tableau de bord.",
}
SUBJECTS["hostaway_refund_accounting_attention"] = {
    "ar": "استرداد مؤكد: سجل Hostaway المحاسبي يحتاج إلى تحديث",
    "en": "Confirmed refund: Hostaway accounting update required",
    "fr": "Remboursement confirmé : mise à jour comptable Hostaway requise",
}
TEMPLATE_GROUPS["hostaway_refund_accounting_attention"] = "attention"
MESSAGES["hostaway_refund_accounting_attention"] = {
    "ar": (
        "أكد HyperPay الاسترداد. لم يُسجل الاسترداد تلقائيًا في السجل المالي لـHostaway؛ "
        "راجع طلب الاسترداد المشار إليه ووثّق المبلغ محاسبيًا في Hostaway. "
        "لا تنفذ استردادًا ثانيًا ولا تخصم أي مبلغ من الضيف."
    ),
    "en": (
        "HyperPay confirmed the refund. It has not been automatically recorded in Hostaway's "
        "financial ledger. Review the referenced refund request and document it in Hostaway. "
        "Do not issue another refund or charge the guest."
    ),
    "fr": (
        "HyperPay a confirmé le remboursement. Il n’a pas été enregistré automatiquement "
        "dans le registre financier Hostaway. Examinez la demande indiquée et comptabilisez-la "
        "dans Hostaway. Ne remboursez pas une seconde fois et ne débitez pas le voyageur."
    ),
}
SUBJECTS["paid_booking_needs_review"] = {
    "ar": "استلمنا دفعتك؛ تأكيد الحجز يحتاج إلى مراجعة",
    "en": "Payment received; booking confirmation needs review",
    "fr": "Paiement reçu ; confirmation de réservation en cours d’examen",
}
TEMPLATE_GROUPS["paid_booking_needs_review"] = "attention"
MESSAGES["paid_booking_needs_review"] = {
    "ar": (
        "استلمنا دفعتك، لكن لم نتمكن من تأكيد إنشاء الحجز. "
        "أُبلغ فريقنا لمراجعة الحجز والمبلغ المدفوع والتواصل معك. "
        "لا تُنشئ حجزًا جديدًا ولا تدفع مرة أخرى قبل أن نؤكد لك نتيجة المراجعة. "
        "لم يُنفذ استرداد تلقائي بسبب هذا التنبيه."
    ),
    "en": (
        "We received your payment but could not confirm reservation creation. "
        "Our team has been alerted to review the booking and payment and contact you. "
        "Do not create another booking or pay again until we confirm the outcome. "
        "This notice does not mean a refund has been issued."
    ),
    "fr": (
        "Votre paiement a été reçu, mais la création de la réservation n’a pas pu être confirmée. "
        "Notre équipe examinera la réservation et le paiement et vous contactera. "
        "Ne réservez pas à nouveau et ne payez pas une seconde fois avant notre confirmation. "
        "Ce message ne signifie pas qu’un remboursement a été effectué."
    ),
}


def recipient_hmac(email: str) -> str:
    normalized = email.strip().casefold()
    return salted_hmac("email-recipient.v1", normalized).hexdigest()


def _provider_name() -> str:
    if not settings.EMAIL_DELIVERY_ENABLED:
        return DisabledEmailProvider.name
    return DjangoEmailProvider.name


def _dispatch_email_delivery(delivery_id: object) -> None:
    """Dispatch immediately; the periodic queue remains the recovery path."""
    from apps.notifications.tasks import send_email_delivery_task

    send_email_delivery_task.delay(str(delivery_id))


def queue_email(
    *,
    message_type: str,
    recipient: str,
    recipient_source: str,
    recipient_reference: str,
    language: str,
    idempotency_key: str,
) -> EmailDelivery:
    _register_loyalty_copy(message_type)
    normalized_language = language if language in {"ar", "en", "fr"} else "ar"
    subject = strip_tags(SUBJECTS[message_type][normalized_language]).strip()
    status = (
        EmailDelivery.Status.QUEUED
        if settings.EMAIL_DELIVERY_ENABLED
        else EmailDelivery.Status.DISABLED
    )
    delivery, created = EmailDelivery.objects.get_or_create(
        idempotency_key=idempotency_key,
        defaults={
            "message_type": message_type,
            "recipient_hash": recipient_hmac(recipient),
            "recipient_masked": mask_email(recipient),
            "recipient_source": recipient_source,
            "recipient_reference": str(recipient_reference),
            "language": normalized_language,
            "subject": subject,
            "template_name": TEMPLATE_GROUPS[message_type],
            "status": status,
            "provider": _provider_name(),
            "queued_at": timezone.now(),
            "last_error_code": (
                "" if settings.EMAIL_DELIVERY_ENABLED else "email_delivery_disabled"
            ),
        },
    )
    if created and delivery.status == EmailDelivery.Status.QUEUED:
        transaction.on_commit(
            lambda: _dispatch_email_delivery(delivery.pk),
            robust=True,
        )
    return delivery


def _account_links(delivery: EmailDelivery) -> tuple[str, dict[str, Any]]:
    """Resolve an account recipient and add its short-lived verification code."""
    from django.contrib.auth import get_user_model
    from django.contrib.auth.tokens import default_token_generator
    from django.utils.encoding import force_bytes
    from django.utils.http import urlsafe_base64_encode

    from apps.accounts.models import profile_for
    from apps.accounts.tokens import make_verification_code

    user = get_user_model().objects.filter(pk=int(delivery.recipient_reference)).first()
    if user is None or not user.email:
        raise EmailProviderError("recipient_not_available", permanent=True)

    base = settings.SITE_BASE_URL.rstrip("/")
    context: dict[str, Any] = {
        "reference": "",
        "first_name": user.first_name,
        "dashboard_url": f"{base}/my-bookings/",
    }
    if delivery.message_type == "account_verify_email":
        profile = profile_for(user)
        if profile.verification_sent_at is None:
            raise EmailProviderError("verification_not_available", permanent=True)
        context["verification_code"] = make_verification_code(
            user.pk,
            user.email,
            profile.verification_sent_at,
        )
        context["expires_in_minutes"] = int(
            settings.ACCOUNT_EMAIL_VERIFICATION_CODE_MAX_AGE_SECONDS / 60
        )
    elif delivery.message_type == "account_password_reset":
        uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
        token = default_token_generator.make_token(user)
        context["action_url"] = f"{base}/account/reset/{uidb64}/{token}/"
        context["expires_in_hours"] = int(settings.PASSWORD_RESET_TIMEOUT / 3600)
    else:
        context["action_url"] = context["dashboard_url"]
    return user.email, context


def _resolve_recipient(delivery: EmailDelivery) -> tuple[str, dict[str, Any]]:
    if delivery.recipient_source == "contact_reply":
        from apps.accounts.access import is_operations_owner
        from apps.core.models import ContactReply

        try:
            reply = (
                ContactReply.objects.select_related("contact", "created_by")
                .filter(pk=delivery.recipient_reference)
                .first()
            )
        except (ValidationError, ValueError) as exc:
            raise EmailProviderError("contact_reply_not_available", permanent=True) from exc
        if (
            reply is None
            or delivery.message_type != "contact_reply"
            or reply.delivery_id != delivery.pk
            or not is_operations_owner(reply.created_by)
            or recipient_hmac(reply.recipient_email) != recipient_hmac(reply.contact.email)
        ):
            raise EmailProviderError("contact_reply_not_available", permanent=True)
        return reply.recipient_email, {"reply_body": reply.body}
    if delivery.recipient_source.startswith("loyalty_"):
        from apps.loyalty.notifications import resolve_recipient

        return resolve_recipient(delivery)
    if delivery.recipient_source == "account":
        return _account_links(delivery)
    if delivery.recipient_source == "contact":
        from apps.core.models import ContactMessage

        message = ContactMessage.objects.get(pk=int(delivery.recipient_reference))
        return message.email, {"reference": str(message.pk)}
    if delivery.recipient_source == "booking_intent":
        from apps.reservations.models import BookingIntent

        intent = BookingIntent.objects.select_related("property").get(
            public_reference=delivery.recipient_reference
        )
        return intent.guest_email, {
            "reference": booking_number(intent),
            "property_name": _localized_property_name(intent.property, delivery.language),
            "check_in": intent.check_in.strftime("%d/%m/%Y"),
            "check_out": intent.check_out.strftime("%d/%m/%Y"),
            "guests": intent.guests,
            "total_price": intent.total_price,
            "currency": intent.currency,
        }
    if delivery.recipient_source == "modification":
        from apps.payments.models import PaymentAttempt
        from apps.reservations.models import BookingModificationRequest

        modification = BookingModificationRequest.objects.select_related(
            "reservation__booking_intent",
            "reservation__property",
        ).get(public_reference=delivery.recipient_reference)
        intent = modification.reservation.booking_intent
        if intent is None:
            raise EmailProviderError("recipient_not_available", permanent=True)
        is_completed_modification = delivery.message_type == "reservation_modified"
        paid_amount = None
        if is_completed_modification and modification.price_difference > 0:
            paid_amount = (
                PaymentAttempt.objects.filter(
                    modification_request=modification,
                    status=PaymentAttempt.Status.SUCCEEDED,
                    amount=modification.price_difference,
                    currency=modification.currency,
                    verified_at__isnull=False,
                )
                .order_by("-verified_at")
                .values_list("amount", flat=True)
                .first()
            )
        request_type_labels = {
            "ar": {
                BookingModificationRequest.RequestType.EXTEND_STAY: "تمديد الإقامة",
                BookingModificationRequest.RequestType.CHANGE_DATES: "تغيير التواريخ",
                BookingModificationRequest.RequestType.CHANGE_GUESTS: "تغيير عدد الضيوف",
                BookingModificationRequest.RequestType.CANCEL_RESERVATION: "إلغاء الحجز",
            },
            "en": {
                BookingModificationRequest.RequestType.EXTEND_STAY: "Stay extension",
                BookingModificationRequest.RequestType.CHANGE_DATES: "Date change",
                BookingModificationRequest.RequestType.CHANGE_GUESTS: "Guest-count change",
                BookingModificationRequest.RequestType.CANCEL_RESERVATION: "Booking cancellation",
            },
            "fr": {
                BookingModificationRequest.RequestType.EXTEND_STAY: "Prolongation du séjour",
                BookingModificationRequest.RequestType.CHANGE_DATES: "Changement de dates",
                BookingModificationRequest.RequestType.CHANGE_GUESTS: "Modification des voyageurs",
                BookingModificationRequest.RequestType.CANCEL_RESERVATION: (
                    "Annulation de la réservation"
                ),
            },
        }
        language = delivery.language if delivery.language in request_type_labels else "ar"
        return intent.guest_email, {
            "reference": booking_number(modification.reservation),
            "request_reference": "",
            "booking_reference": booking_number(modification.reservation),
            "property_name": (
                _localized_property_name(
                    modification.reservation.property,
                    delivery.language,
                )
                if modification.reservation.property
                else ""
            ),
            "check_in": (modification.new_check_in or modification.reservation.check_in).strftime(
                "%d/%m/%Y"
            ),
            "check_out": (
                modification.new_check_out or modification.reservation.check_out
            ).strftime("%d/%m/%Y"),
            "guests": modification.new_guests or modification.reservation.guests,
            "total_price": (
                modification.new_total
                if modification.new_total is not None
                else modification.reservation.total_price
            ),
            "currency": modification.currency,
            "is_completed_modification": is_completed_modification,
            "modification_type": request_type_labels[language][modification.request_type],
            "old_check_in": modification.old_check_in.strftime("%d/%m/%Y"),
            "old_check_out": modification.old_check_out.strftime("%d/%m/%Y"),
            "old_guests": modification.old_guests,
            "old_total": _format_money(
                modification.old_total,
                modification.currency,
                language,
            ),
            "new_total": _format_money(
                modification.new_total
                if modification.new_total is not None
                else modification.reservation.total_price,
                modification.currency,
                language,
            ),
            "amount_paid": (
                _format_money(paid_amount, modification.currency, language)
                if paid_amount is not None
                else ""
            ),
            "refund_amount": (
                _format_money(modification.refund_amount, modification.currency, language)
                if is_completed_modification and modification.refund_amount > 0
                else ""
            ),
            "manage_url": f"{settings.SITE_BASE_URL}/reservations/manage/",
        }
    if delivery.recipient_source == "reservation":
        from apps.reservations.models import Reservation

        reservation = Reservation.objects.select_related(
            "booking_intent",
            "property",
        ).get(public_reference=delivery.recipient_reference)
        intent = reservation.booking_intent
        if intent is None:
            raise EmailProviderError("recipient_not_available", permanent=True)
        context = {
            "reference": booking_number(reservation),
            "property_name": (
                _localized_property_name(reservation.property, delivery.language)
                if reservation.property
                else ""
            ),
            "manage_url": f"{settings.SITE_BASE_URL}/reservations/manage/",
            "check_in": reservation.check_in.strftime("%d/%m/%Y"),
            "check_out": reservation.check_out.strftime("%d/%m/%Y"),
            "guests": reservation.guests,
            "total_price": reservation.total_price,
            "currency": reservation.currency,
        }
        if delivery.message_type == "reservation_access_link":
            from apps.reservations.access_tokens import make_access_link_token

            token = make_access_link_token(reservation.public_reference, intent.guest_email)
            context.update(
                {
                    "action_url": f"{settings.SITE_BASE_URL}/reservations/manage/access/{token}/",
                    "action_label": {
                        "ar": "فتح حجزي بأمان",
                        "en": "Open my booking securely",
                        "fr": "Ouvrir ma réservation en sécurité",
                    }.get(delivery.language, "Open my booking securely"),
                    "eyebrow": {
                        "ar": "إدارة الحجز",
                        "en": "Booking management",
                        "fr": "Gestion de réservation",
                    }.get(delivery.language, "Booking management"),
                    "expires_in_minutes": int(
                        settings.BOOKING_MANAGEMENT_ACCESS_LINK_MAX_AGE_SECONDS / 60
                    ),
                }
            )
        return intent.guest_email, context
    if delivery.recipient_source == "refund":
        from apps.reservations.models import RefundObligation

        refund = RefundObligation.objects.select_related(
            "reservation__booking_intent",
            "reservation__property",
        ).get(public_reference=delivery.recipient_reference)
        reservation = refund.reservation
        intent = reservation.booking_intent
        if intent is None:
            raise EmailProviderError("recipient_not_available", permanent=True)
        return intent.guest_email, {
            "reference": booking_number(reservation),
            "property_name": (
                _localized_property_name(reservation.property, delivery.language)
                if reservation.property
                else ""
            ),
            "check_in": reservation.check_in.strftime("%d/%m/%Y"),
            "check_out": reservation.check_out.strftime("%d/%m/%Y"),
            "guests": reservation.guests,
            "refund_amount": _format_money(refund.amount, refund.currency, delivery.language),
            "refund_status": refund.get_status_display(),
            "manage_url": f"{settings.SITE_BASE_URL}/reservations/manage/",
        }
    if delivery.recipient_source == "operations":
        if not settings.OPERATIONS_EMAIL:
            raise EmailProviderError("operations_email_not_configured", permanent=True)
        if delivery.message_type == "contact_admin_alert":
            from apps.core.models import ContactMessage

            # Resolve private content only for the operations recipient at send time.
            # Legacy notices without a message ID can still open the inbox.
            reference = delivery.recipient_reference
            path = reverse("admin:core_contactmessage_changelist")
            contact = None
            if reference.isdecimal() and int(reference) > 0:
                contact = ContactMessage.objects.filter(pk=int(reference)).first()
            if contact is not None:
                path = reverse("admin:core_contactmessage_change", args=[contact.pk])
            labels = {
                "ar": {
                    "name": "المرسل",
                    "email": "البريد الإلكتروني",
                    "phone": "رقم الجوال",
                    "subject": "الموضوع",
                    "body": "نص الرسالة",
                },
                "en": {
                    "name": "Sender",
                    "email": "Email",
                    "phone": "Phone",
                    "subject": "Subject",
                    "body": "Message",
                },
                "fr": {
                    "name": "Expéditeur",
                    "email": "Adresse e-mail",
                    "phone": "Téléphone",
                    "subject": "Objet",
                    "body": "Message",
                },
            }
            return settings.OPERATIONS_EMAIL, {
                "contact_message": (
                    {
                        "name": contact.name,
                        "email": contact.email,
                        "phone": contact.phone,
                        "subject": contact.subject,
                        "body": contact.message,
                    }
                    if contact is not None
                    else None
                ),
                "contact_labels": labels.get(delivery.language, labels["ar"]),
                "action_url": f"{settings.SITE_BASE_URL.rstrip('/')}{path}",
                "action_label": {
                    "ar": "عرض رسالة التواصل",
                    "en": "View contact message",
                    "fr": "Voir le message de contact",
                }.get(delivery.language, "عرض رسالة التواصل"),
            }
        if delivery.message_type in {
            "integration_attention",
            "website_message_delivery_unconfirmed",
            "hostaway_refund_accounting_attention",
        }:
            return settings.OPERATIONS_EMAIL, {"reference": delivery.recipient_reference}
        if delivery.message_type in {
            "cancellation_refund_admin_alert",
            "modification_refund_admin_alert",
        }:
            from apps.reservations.models import RefundObligation

            refund = RefundObligation.objects.select_related("reservation__booking_intent").get(
                public_reference=delivery.recipient_reference
            )
            intent = refund.reservation.booking_intent
            return settings.OPERATIONS_EMAIL, {
                "reservation_reference": booking_number(refund.reservation),
                "guest_name": (
                    f"{intent.guest_first_name} {intent.guest_last_name}".strip() if intent else ""
                ),
                "refund_amount": _format_money(refund.amount, refund.currency, delivery.language),
            }
        return settings.OPERATIONS_EMAIL, {}
    if delivery.recipient_source == "support":
        if not settings.SUPPORT_EMAIL:
            raise EmailProviderError("support_email_not_configured", permanent=True)
        return settings.SUPPORT_EMAIL, {}
    raise EmailProviderError("unsupported_recipient_source", permanent=True)


def _format_money(value: Decimal, currency: str, language: str) -> str:
    """Render supported booking currencies with stable, human-readable precision."""
    return localized_money_text(value, currency, language=language)


def _localized_property_name(property_obj: object, language: str) -> str:
    order = {
        "ar": ("name_ar", "name_en", "hostaway_name", "name_fr"),
        "en": ("name_en", "hostaway_name", "name_fr", "name_ar"),
        "fr": ("name_fr", "name_en", "hostaway_name", "name_ar"),
    }.get(language, ("name_ar", "name_en", "hostaway_name", "name_fr"))
    for field_name in order:
        value = getattr(property_obj, field_name, "")
        if value:
            return str(value)
    return ""


def _register_loyalty_copy(message_type):
    if message_type.startswith("loyalty_"):
        from apps.loyalty.notifications import MESSAGES as loyalty_messages
        from apps.loyalty.notifications import SUBJECTS as loyalty_subjects

        SUBJECTS.update(loyalty_subjects)
        MESSAGES.update(loyalty_messages)
        TEMPLATE_GROUPS.update({key: "loyalty" for key in loyalty_subjects})


def send_queued_email(
    delivery_id: object,
    *,
    provider: EmailProvider | None = None,
) -> EmailSendResult:
    owned_type = (
        EmailDelivery.objects.filter(
            pk=delivery_id,
            message_type__in={
                "manual_payment_link_request",
                "modification_payment_link_request",
                "manual_guest_message",
            },
        )
        .values_list("message_type", flat=True)
        .first()
    )
    if owned_type:
        # These owners commit a one-shot SMTP fence themselves. A generic
        # retry task or manually requeued status must never repeat that send.
        return EmailSendResult(
            False,
            "manual_delivery_owned"
            if owned_type == "manual_guest_message"
            else "accounting_delivery_owned",
        )
    if not settings.EMAIL_DELIVERY_ENABLED:
        EmailDelivery.objects.filter(pk=delivery_id).exclude(
            status=EmailDelivery.Status.SENT
        ).update(
            status=EmailDelivery.Status.DISABLED,
            last_error_code="email_delivery_disabled",
        )
        return EmailSendResult(False, "email_delivery_disabled")

    with transaction.atomic():
        delivery = EmailDelivery.objects.select_for_update().get(pk=delivery_id)
        if delivery.status == EmailDelivery.Status.SENT:
            return EmailSendResult(False, "already_sent", delivery.provider_message_id)
        if delivery.status == EmailDelivery.Status.SENDING:
            return EmailSendResult(False, "already_sending")
        if delivery.status in {
            EmailDelivery.Status.CANCELLED,
            EmailDelivery.Status.SKIPPED,
            EmailDelivery.Status.DISABLED,
        }:
            return EmailSendResult(False, "not_sendable")
        if delivery.attempt_count >= settings.EMAIL_MAX_RETRIES:
            return EmailSendResult(False, "retry_limit_reached")
        delivery.status = EmailDelivery.Status.SENDING
        delivery.attempt_count += 1
        delivery.save(update_fields=["status", "attempt_count", "updated_at"])

    try:
        recipient, context = _resolve_recipient(delivery)
        _register_loyalty_copy(delivery.message_type)
        if recipient_hmac(recipient) != delivery.recipient_hash:
            raise EmailProviderError("recipient_integrity_failed", permanent=True)
        request = EmailMessageRequest(
            recipient=recipient,
            subject=delivery.subject,
            template_name=delivery.template_name,
            language=delivery.language,
            context={
                **context,
                "heading": delivery.subject,
                "message": MESSAGES[delivery.message_type][delivery.language],
            },
        )
        result = (provider or DjangoEmailProvider()).send(request)
    except EmailProviderError as exc:
        now = timezone.now()
        EmailDelivery.objects.filter(pk=delivery.pk).update(
            status=EmailDelivery.Status.FAILED,
            last_error_code=("permanent_" if exc.permanent else "transient_") + exc.code,
            failed_at=now,
            updated_at=now,
        )
        logger.warning("Email delivery failed code=%s delivery=%s", exc.code, delivery.pk)
        return EmailSendResult(False, exc.code)

    now = timezone.now()
    EmailDelivery.objects.filter(pk=delivery.pk).update(
        status=EmailDelivery.Status.SENT,
        provider_message_id=result.provider_message_id,
        sent_at=now,
        failed_at=None,
        last_error_code="",
        updated_at=now,
    )
    return result
