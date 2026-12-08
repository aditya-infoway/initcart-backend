#pos/models/settings.py
from django.db import models
from pos.models.branch import Branch

class setting(models.Model):
    BP = models.CharField(max_length=50, blank=True, null=True, default="BP")
    CP = models.CharField(max_length=50, blank=True, null=True, default="CP")
    CR = models.CharField(max_length=50, blank=True, null=True, default="CR")
    BR = models.CharField(max_length=50, blank=True, null=True, default="BR")
    PI = models.CharField(max_length=50, blank=True, null=True, default="PI")
    SI = models.CharField(max_length=50, blank=True, null=True, default="SI")
    PR = models.CharField(max_length=50, blank=True, null=True, default="PR")
    SR = models.CharField(max_length=50, blank=True, null=True, default="SR")
    ST = models.CharField(max_length=50, blank=True, null=True, default="ST")
    branch = models.ForeignKey(Branch, on_delete=models.CASCADE, blank=True, null=True)
    JE = models.CharField(max_length=50, blank=True, null=True, default="JE")
    gst_toggle = models.BooleanField(blank=True, null=True, default=False)
    sales_gst_toggle = models.BooleanField(blank=True, null=True, default=False)
    stock_transfer_gst_toggle = models.BooleanField(max_length=50, blank=True, null=True, default=False)
    contra = models.CharField(max_length=50, blank=True, null=True, default="CT")

    # ── Sales A4 invoice: bank details + terms & conditions (per branch) ──
    sales_bank_account_holder = models.CharField(max_length=150, blank=True, null=True)
    sales_bank_name = models.CharField(max_length=100, blank=True, null=True)
    sales_bank_account_number = models.CharField(max_length=30, blank=True, null=True)
    sales_bank_ifsc = models.CharField(max_length=20, blank=True, null=True)
    sales_bank_branch = models.CharField(max_length=100, blank=True, null=True)
    sales_bank_upi_id = models.CharField(max_length=100, blank=True, null=True)
    sales_terms_conditions = models.TextField(blank=True, null=True)

    # ── Stock Transfer A4 invoice: bank details + terms & conditions ──
    stock_transfer_bank_account_holder = models.CharField(max_length=150, blank=True, null=True)
    stock_transfer_bank_name = models.CharField(max_length=100, blank=True, null=True)
    stock_transfer_bank_account_number = models.CharField(max_length=30, blank=True, null=True)
    stock_transfer_bank_ifsc = models.CharField(max_length=20, blank=True, null=True)
    stock_transfer_bank_branch = models.CharField(max_length=100, blank=True, null=True)
    stock_transfer_bank_upi_id = models.CharField(max_length=100, blank=True, null=True)
    stock_transfer_terms_conditions = models.TextField(blank=True, null=True)

    # ── B2B Sales A4 invoice: bank details + terms & conditions ──
    b2b_bank_account_holder = models.CharField(max_length=150, blank=True, null=True)
    b2b_bank_name = models.CharField(max_length=100, blank=True, null=True)
    b2b_bank_account_number = models.CharField(max_length=30, blank=True, null=True)
    b2b_bank_ifsc = models.CharField(max_length=20, blank=True, null=True)
    b2b_bank_branch = models.CharField(max_length=100, blank=True, null=True)
    b2b_bank_upi_id = models.CharField(max_length=100, blank=True, null=True)
    b2b_terms_conditions = models.TextField(blank=True, null=True)