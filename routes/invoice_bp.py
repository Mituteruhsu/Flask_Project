# routes/invoice_bp.py
import os
from dataclasses import asdict
from flask_login import current_user, login_required
from flask import Blueprint, Response, abort, current_app, flash, jsonify, redirect, render_template, request, url_for
from sqlalchemy.exc import SQLAlchemyError

from core.database import db
from database.models.family.family_member import FamilyMember, FamilyRole
from database.services.CRUD.services import invoice_service
from services.document_kinds import DOCUMENT_KINDS
from services.export_service import full_table, items_from_qr, read_items, to_csv, whole_category
from services.invoice_fields import to_iso_date, to_number
from services.image_service import UnreadableImage
from services.invoice_service import InvoiceService
from services.record_form import RecordError, parse_record, scan_originals
from services.stats_service import InvoiceFilter, filter_invoices, today
from utils.decorators import get_active_membership

invoice_bp = Blueprint("invoice", __name__, url_prefix="/invoice")

# 使用項目目錄下的 uploads 資料夾（解決 Windows /tmp 路徑問題）
PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_FOLDER = os.path.join(PROJECT_DIR, 'uploads')
os.makedirs(UPLOAD_FOLDER, exist_ok=True)  # 確保資料夾存在

# 路由 1：負責「圖片上傳與辨識」，不負責存入資料庫
@invoice_bp.route('/', methods=['GET', 'POST'])
def index():
    return render_template('index.html')

@invoice_bp.route('/scan', methods=['POST'])
@login_required
def scan():
    if request.method == 'POST':
        img_file = request.files.get('file')
        if not img_file or img_file.filename == '':
            return refuse("沒有收到照片，請重新選擇", 400)

        try:
            result = InvoiceService.recognize(img_file)
            # 前端的日期與金額欄位需要標準格式，辨識不到時留空讓使用者填寫
            result["開立日期"] = to_iso_date(result.get("開立日期"))
            result["推算總金額"] = to_number(result.get("推算總金額"))
            if result.get("發票號碼") == "未偵測到":
                result["發票號碼"] = None
            # 什麼都沒讀到時，使用者仍可自己填寫
            result.setdefault("辨識方法", "手動輸入")
            items = items_from_qr(result.get("77個字元後的資料"))
            result["品項"] = [asdict(item) for item in items]
            result["明細"] = InvoiceService.describe(
                items, result["推算總金額"], result.get("銷售額"),
                result.get("品項總筆數"), result.get("已讀右方QR"))
            if result.get("照片中發票數", 1) > 1:
                result["明細"]["提醒"].insert(
                    0, "照片裡不只一張發票，這裡只讀了其中一張，右邊 QR Code 的品項也沒有加入。請一次拍一張。")
            return jsonify(result)

        except UnreadableImage as error:
            return refuse(str(error), 400)

        except Exception:
            current_app.logger.exception("照片辨識失敗")
            return refuse("照片沒有讀成功，請稍後再試一次", 500)

def refuse(message, status, **details):
    """ 沒有成功時的回覆；message 會直接顯示給使用者 """
    return jsonify({"success": False, "message": message, **details}), status

def detail_url(invoice):
    """ 明細頁的網址；看不到的單據（例如已停用的成員）回傳 None """
    return url_for("invoice.invoice_detail", invoice_id=invoice.id) if _can_view(invoice) else None

# 路由 2：使用者核對後按下儲存，發送 POST 請求到這裡
@invoice_bp.route('/api/save_invoice', methods=['POST'])
@login_required
def save_invoice():
    """ 接收核對後的資料，檢查有沒有重複，再寫入資料庫 """
    membership = get_active_membership()
    if membership and membership.family_role == FamilyRole.VIEWER:
        return refuse("唯讀家人不能新增單據", 403)
    data = request.get_json(silent=True)
    try:
        record = parse_record(data)
    except RecordError as error:
        return refuse(str(error), 400)

    kind, number, day = record["document_kind"], record["invoice_num"], record["invoice_date"]
    try:
        duplicate = invoice_service.find_duplicate(current_user.id, kind, number, day)
        if duplicate:
            message = ("這張發票已經存過了" if duplicate.user_id == current_user.id
                       else "家人已經存過這張發票，不用再存一次")
            return refuse(message, 409, detail_url=detail_url(duplicate))
        if data.get("確認不是重複") is not True:
            similar = invoice_service.find_similar(
                current_user.id, membership, kind, number, day, record["total_amount"])
            if similar:
                return refuse(_ask_about(similar, membership), 409, needs_confirm=True, detail_url=detail_url(similar))
        saved = invoice_service.create(**record, **scan_originals(data), user_id=current_user.id)
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception("單據儲存失敗")
        return refuse("沒有存成功，請稍後再試一次", 500)
    return jsonify({"success": True, "message": "已儲存", "detail_url": detail_url(saved)})

def _ask_about(similar, membership):
    """ 可能重複時的說明：是哪一種單據、誰存的 """
    who = "你" if similar.user_id == current_user.id else next(
        member.nickname for member in membership.family.members if member.user_id == similar.user_id)
    return (f"{'家裡' if membership else '你'}已經有一張同一天、同金額的單據"
            f"（{DOCUMENT_KINDS[similar.document_kind].label}，{who}存的）。如果是另外一次花費，請按「照樣儲存」。")

@invoice_bp.route('/base', methods=['GET'])
def base_view():
    return render_template('base.html')

@invoice_bp.route('/upload', methods=['GET'])
@login_required
def upload_view():
    return render_template('upload.html', kinds=DOCUMENT_KINDS)

@invoice_bp.route('/<int:invoice_id>', methods=['GET'])
@login_required
def invoice_detail(invoice_id):
    """ 已儲存發票的明細：記錄人本人或同一個家庭的成員才看得到 """
    invoice = invoice_service.get_by_id(invoice_id)
    if not invoice or invoice.is_deleted or not _can_view(invoice):
        abort(404)
    detail = InvoiceService.describe(
        read_items(invoice), invoice.total_amount, invoice.sales_amount, invoice.total_item_count)
    return render_template('invoice_detail.html', invoice=invoice, detail=detail,
                           whole_category=whole_category(invoice))

def _can_view(invoice):
    if invoice.user_id == current_user.id:
        return True
    membership = get_active_membership()
    return membership is not None and FamilyMember.query.filter_by(
        family_id=membership.family_id, user_id=invoice.user_id).first() is not None

@invoice_bp.route('/export.csv', methods=['GET'])
@login_required
def export_csv():
    """ 下載 CSV：看得到的發票整張表，條件和「全部發票」相同，沒有條件就是全部 """
    membership = get_active_membership()
    if membership and membership.family_role == FamilyRole.VIEWER:
        abort(403)
    criteria = InvoiceFilter.from_args(request.args)
    found, _ = filter_invoices(invoice_service.get_visible_invoices(current_user.id, membership), criteria)
    if not found:
        flash("沒有符合條件的發票，所以沒有下載檔案", "warning")
        return redirect(url_for("user.user_invoices", **criteria.to_args()) if membership else url_for("join.start"))
    period = f"{criteria.start or 'first'}_{criteria.end or today()}" if criteria.start or criteria.end else f"all_{today()}"
    return Response(
        to_csv(full_table([entry.invoice for entry, _ in found])),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=invoices_{period}.csv"},
    )

# ===== ↑↑↑↑↑ 前端路由 與 API 串接 ↑↑↑↑↑ =====
