#pos/serializer/settings_serializers.py
import re
from html import escape
from html.parser import HTMLParser

from rest_framework import serializers
from pos.models.settings import setting


# ─────────────────────────────────────────────────────────────────────────────
# Terms & Conditions HTML sanitizer (whitelist) — script/attributes sab hat jaate hain
# ─────────────────────────────────────────────────────────────────────────────
_ALLOWED_TAGS = {"b", "strong", "i", "em", "u", "p", "div", "ul", "ol", "li", "span"}


class _TermsSanitizer(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out = []
        self.stack = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
            return
        if tag == "br":
            self.out.append("<br>")
        elif tag in _ALLOWED_TAGS:
            self.out.append(f"<{tag}>")
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        if tag == "br":
            self.out.append("<br>")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip = max(0, self.skip - 1)
            return
        if tag in _ALLOWED_TAGS and tag in self.stack:
            while self.stack:
                t = self.stack.pop()
                self.out.append(f"</{t}>")
                if t == tag:
                    break

    def handle_data(self, data):
        if not self.skip:
            self.out.append(escape(data, quote=False))

    def result(self):
        while self.stack:
            self.out.append(f"</{self.stack.pop()}>")
        return "".join(self.out)


def sanitize_terms_html(value):
    if not value:
        return ""
    parser = _TermsSanitizer()
    parser.feed(value)
    parser.close()
    return parser.result().strip()


# Jin prefixes ke liye bank details + terms store hote hain
INVOICE_PREFIXES = ("sales", "stock_transfer", "b2b")

_IFSC_RE = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")
_ACC_RE = re.compile(r"^\d{9,18}$")
_UPI_RE = re.compile(r"^[\w.\-]{2,256}@[A-Za-z]{2,64}$")


class SettingSerializers(serializers.ModelSerializer):
    class Meta:
        model = setting
        fields = "__all__"
        read_only_fields = ["branch"]

    def create(self, validated_data):
        branch = self.context.get("branch")
        if branch:
            validated_data["branch"] = branch
        return super().create(validated_data)

    def validate(self, attrs):
        errors = {}

        for p in INVOICE_PREFIXES:
            k = f"{p}_bank_ifsc"
            if k in attrs:
                v = (attrs[k] or "").strip().upper()
                if v and not _IFSC_RE.match(v):
                    errors[k] = "Invalid IFSC code (e.g. SBIN0001234)"
                attrs[k] = v

            k = f"{p}_bank_account_number"
            if k in attrs:
                v = (attrs[k] or "").strip().replace(" ", "")
                if v and not _ACC_RE.match(v):
                    errors[k] = "Account number must be 9 to 18 digits"
                attrs[k] = v

            k = f"{p}_bank_upi_id"
            if k in attrs:
                v = (attrs[k] or "").strip()
                if v and not _UPI_RE.match(v):
                    errors[k] = "Invalid UPI ID (e.g. name@bank)"
                attrs[k] = v

            k = f"{p}_terms_conditions"
            if k in attrs:
                clean = sanitize_terms_html(attrs[k] or "")
                if len(clean) > 5000:
                    errors[k] = "Terms & Conditions too long (max 5000 characters)"
                attrs[k] = clean

        if errors:
            raise serializers.ValidationError(errors)
        return attrs