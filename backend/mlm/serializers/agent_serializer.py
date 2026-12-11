from django.db import transaction
from rest_framework import serializers
from mlm.models.agent import Agent
from mlm.models.mlm_settings import MLMSettings
from users.models import User
from users.utils.permissions import IsSuperAdmin
from users.utils.mobile import mobile_in_use


class AgentRegistrationSerializer(serializers.ModelSerializer):

    password = serializers.CharField(write_only=True)
    email = serializers.EmailField(required=True)   # write_only hata diya
    created_by = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = Agent
        fields = "__all__"
        read_only_fields = ["status", "user", "created_by"]

    def get_created_by(self, obj):
        if obj.created_by:
            return {"id": obj.created_by.id, "username": obj.created_by.username}
        return None

    def validate(self, data):
        agent_type = data.get("agent_type")
        contact_number = data.get("contact_number")
        email = data.get("email")

        if contact_number and mobile_in_use(contact_number):
            raise serializers.ValidationError(
                {"contact_number": "This mobile number is already registered. Please use a different number."}
            )

        # ✅ Duplicate email check (login by email ke liye zaroori)
        if email and User.objects.filter(email__iexact=email).exists():
            raise serializers.ValidationError(
                {"email": "This email is already registered. Please use a different email."}
            )

        if agent_type in ["pos", "society"]:
            if not data.get("gst_certificate"):
                raise serializers.ValidationError({"gst_certificate": "GST certificate required"})
            if not data.get("business_license"):
                raise serializers.ValidationError({"business_license": "Business license required"})

        referral_code = self.context["request"].data.get("referral_code")

        if referral_code:
            try:
                parent_user = User.objects.get(referral_code=referral_code)
                try:
                    parent_agent = Agent.objects.get(user=parent_user, status="approved")

                    settings = MLMSettings.objects.first()
                    if not settings:
                        raise serializers.ValidationError(
                            {"referral_code": "MLM settings not configured. Please contact admin."}
                        )

                    skip_min_check = (
                        parent_agent.agent_type == "pos"
                        and getattr(parent_agent, "is_pos_branch_agent", False)
                    )

                    if not skip_min_check and parent_agent.total_sales < settings.minimum_sale_amount:
                        raise serializers.ValidationError(
                            {"referral_code": f"This agent has not completed the minimum sales requirement (₹{settings.minimum_sale_amount}) to refer new agents."}
                        )

                    if not parent_agent.is_active_agent:
                        raise serializers.ValidationError(
                            {"referral_code": "This agent is not active to refer new agents."}
                        )

                except Agent.DoesNotExist:
                    raise serializers.ValidationError(
                        {"referral_code": "Invalid referral code. The user is not an approved agent."}
                    )
            except User.DoesNotExist:
                raise serializers.ValidationError(
                    {"referral_code": "Invalid referral code. Please check and try again."}
                )

        return data

    def _is_admin(self, request):
        """Sirf super admin ke liye True (aapki IsSuperAdmin class reuse ho rahi hai)"""
        try:
            return bool(
                request
                and request.user
                and request.user.is_authenticated
                and IsSuperAdmin().has_permission(request, None)
            )
        except Exception:
            return False

    @transaction.atomic
    def create(self, validated_data):
        password = validated_data.pop("password")
        email = validated_data.pop("email").strip().lower()
        request = self.context.get("request")
        referral_code = request.data.get("referral_code") if request else None

        sponsor = None
        if referral_code:
            sponsor = User.objects.filter(referral_code=referral_code).first()

        user = User.objects.create_user(
            username=validated_data["contact_number"],
            password=password,
            email=email,
            role="both",
            user_type="both",
            referred_by=sponsor,
        )

        # ✅ Admin panel se bana agent seedha approved (login ho sakega)
        # Website registration wala pending hi rahega
        extra = {}
        if self._is_admin(request):
            extra["status"] = "approved"

        agent = Agent.objects.create(
            user=user,
            email=email,
            created_by=request.user if request and request.user.is_authenticated else None,
            **extra,
            **validated_data,
        )
        return agent


class AgentUpdateSerializer(serializers.ModelSerializer):
    """Admin edit ke liye"""

    password = serializers.CharField(write_only=True, required=False, allow_blank=True)

    class Meta:
        model = Agent
        fields = "__all__"
        read_only_fields = ["status", "user", "created_by", "created_at"]

    def validate_contact_number(self, value):
        if self.instance and mobile_in_use(value, exclude_user_id=self.instance.user_id):
            raise serializers.ValidationError("This mobile number is already registered with another agent.")
        return value

    def validate_email(self, value):
        if self.instance and User.objects.filter(email__iexact=value).exclude(id=self.instance.user_id).exists():
            raise serializers.ValidationError("This email is already used by another user.")
        return value.strip().lower()

    @transaction.atomic
    def update(self, instance, validated_data):
        password = validated_data.pop("password", None)
        user = instance.user

        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        # ✅ User table bhi sync karo (login isi se hota hai)
        if "contact_number" in validated_data:
            user.username = validated_data["contact_number"]
        if "email" in validated_data:
            user.email = validated_data["email"]
        if password:
            user.set_password(password)
        user.save()

        return instance