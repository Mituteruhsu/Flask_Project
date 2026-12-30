# forms/invoice_forms.py
from flask_wtf import FlaskForm
from wtforms import StringField, TextAreaField
from wtforms.validators import DataRequired, Length, Optional, ValidationError

from services.invoice_fields import to_iso_date, to_number

class InvoiceForm(FlaskForm):
    """ 與儲存發票 (/invoice/api/save_invoice) 相同的規則：號碼、日期、總金額必填，並轉成標準格式 """
    invoice_num = StringField("發票號碼", validators=[
        DataRequired("請填寫發票號碼"), Length(1, 50, "發票號碼最多 50 個字")])
    invoice_date = StringField("開立日期", validators=[DataRequired("請填寫開立日期")])
    total_amount = StringField("總金額", validators=[DataRequired("請填寫總金額")])
    buyer_invoice_num = StringField("買方統編", validators=[Optional(), Length(0, 20, "最多 20 個字")])
    seller_invoice_num = StringField("賣方統編", validators=[Optional(), Length(0, 20, "最多 20 個字")])
    items_detail = TextAreaField("品項明細", validators=[Optional()])

    def validate_invoice_num(self, field):
        field.data = normalize_invoice_num(field.data)
        if not field.data:
            raise ValidationError("請填寫發票號碼")

    def validate_invoice_date(self, field):
        iso = to_iso_date(field.data)
        if iso is None:
            raise ValidationError("日期格式不正確，例如 2026-01-06 或 115/1/6")
        field.data = iso

    def validate_total_amount(self, field):
        number = to_number(field.data)
        if number is None:
            raise ValidationError("總金額必須是數字，例如 379")
        field.data = str(number)

def normalize_invoice_num(value):
    """ 'ab-12345678' 轉成 'AB12345678' """
    return str(value or "").strip().upper().replace("-", "")
